"""Old Office files shown through LibreOffice in the sandbox (``panescope/sandbox.py``).

No browser reads ``.doc`` or ``.xls``, so ``GET /api/files/convert`` has LibreOffice turn them into
the formats the page already shows with care for untrusted content: ``.doc`` into ``.docx`` (the Word
viewer) and ``.xls`` into ``.xlsx`` (the sheet viewer). LibreOffice runs headless, with a throwaway
profile that switches macros off, inside the sandbox, never outside it. It sees the one file, as
``/in/input.doc`` or ``/in/input.xls``.

Limits: the input up to ``INPUT_MAX``, a run up to ``Limits.wall`` seconds and ``LIMITS.total_memory``
of memory for the whole sandbox (past it the run is "broken"), the output up to
``OUTPUT_MAX`` (the viewers' own limit), one conversion at a time with a short queue. Converted copies
are kept in the service's own folder (mode 0700, ``<state>/convert``), keyed by the file's root,
path, device, inode, size and time, at most ``CACHE_MAX`` bytes with the least recently used removed
first; the folder is emptied at service start.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import shutil
import stat as stat_mod
import time
from dataclasses import dataclass
from typing import Callable

from .. import config, sandbox

INPUT_MAX = 50 * 1024 * 1024
OUTPUT_MAX = 20 * 1024 * 1024
CACHE_MAX = 500 * 1024 * 1024
# The whole sandbox: 1 GiB and 256 tasks (a 1.4 MB .doc peaked at 158 MiB and 32 tasks).
LIMITS = sandbox.Limits(wall=60.0, cpu=60, memory=2 << 30, file_size=256 << 20, disk=512 << 20, entries=10_000,
                        total_memory=1 << 30, tasks=256)
SLOTS, QUEUE = 1, 4


@dataclass(frozen=True)
class Format:
    to: str          # the output's extension
    filter: str      # LibreOffice's export filter
    part: str        # the LibreOffice part that reads it
    lib: str         # that part's library in LibreOffice's program folder
    media: str       # the output's media type


FORMATS = {
    ".doc": Format("docx", "MS Word 2007 XML", "Writer", "libswlo.so",
                   "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".xls": Format("xlsx", "Calc MS Excel 2007 XML", "Calc", "libsclo.so",
                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
}
# LibreOffice reads these from /etc besides /usr (fonts, its own configuration).
OFFICE_ETC = ("/etc/fonts", "/etc/libreoffice")
# A throwaway profile: macros never run, no Java, no OpenCL.
PROFILE = b"""<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry" xmlns:xs="http://www.w3.org/2001/XMLSchema" \
xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="MacroSecurityLevel" \
oor:op="fuse"><value>3</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Security/Scripting"><prop oor:name="DisableMacrosExecution" \
oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Java/VirtualMachine"><prop oor:name="Enable" oor:op="fuse">\
<value>false</value></prop></item>
<item oor:path="/org.openoffice.Office.Common/Misc"><prop oor:name="UseOpenCL" oor:op="fuse">\
<value>false</value></prop></item>
</oor:items>
"""


class ConvertError(Exception):
    """Why a conversion gives nothing: ``status`` for the route, ``why`` for the page."""

    def __init__(self, status: int, why: str, detail: str, **extra) -> None:
        super().__init__(detail)
        self.status, self.why, self.detail, self.extra = status, why, detail, extra


# --- LibreOffice ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Office:
    soffice: str       # the real path of LibreOffice's start script
    program: str       # its program folder
    root: str          # its install folder (bound into the sandbox when it is not under /usr)
    parts: frozenset[str]


def find_office() -> Office | None:
    """LibreOffice on ``PATH`` (``soffice``, then ``libreoffice``), with the parts it has."""
    for name in ("soffice", "libreoffice"):
        p = shutil.which(name)
        if not p:
            continue
        real = os.path.realpath(p)
        program = os.path.dirname(real)
        if not os.path.exists(os.path.join(program, "soffice.bin")):
            continue
        parts = frozenset(f.part for f in FORMATS.values() if os.path.exists(os.path.join(program, f.lib)))
        return Office(real, program, os.path.dirname(program), parts)
    return None


async def probe() -> dict:
    office = await asyncio.to_thread(find_office)
    if office is None:
        return {"ok": False, "detail": "LibreOffice (soffice) not found"}
    can = [ext for ext, f in FORMATS.items() if f.part in office.parts]
    out: dict = {"ok": bool(can), "bin": office.soffice, "formats": can}
    lost = [f"{f.part} ({ext})" for ext, f in FORMATS.items() if f.part not in office.parts]
    if lost:
        note = "LibreOffice " + " and ".join(lost) + " not installed"
        out["detail" if not can else "note"] = note
    return out


# LibreOffice starts a worker thread per CPU; on a machine with ~100 of them their stacks pass the address
# limit above and Calc's export aborts. Four threads convert any file the viewer takes.
ENV = (("MAX_CONCURRENCY", "4"),)


def _job(office: Office, ext: str) -> sandbox.Job:
    fmt = FORMATS[ext]
    binds = OFFICE_ETC if office.root.startswith("/usr/") else (*OFFICE_ETC, office.root)
    return sandbox.Job(
        argv=(office.soffice, "-env:UserInstallation=file:///tmp/profile", "--headless", "--invisible",
              "--norestore", "--nologo", "--nodefault", "--nolockcheck", "--nofirststartwizard",
              "--convert-to", f"{fmt.to}:{fmt.filter}", "--outdir", "/out", f"/in/input{ext}"),
        input_name=f"input{ext}", ro_binds=binds,
        tmp_files=(("profile/user/registrymodifications.xcu", PROFILE),), limits=LIMITS, env=ENV)


# --- the cache ---------------------------------------------------------------------------------------

def work_dir() -> str:
    return os.fspath(config.state_dir() / "convert")


def reset() -> None:
    """Service start: empty the folder (converted copies and leftovers of killed runs)."""
    d = work_dir()
    if os.path.lexists(d):
        if os.path.islink(d) or not os.path.isdir(d):
            os.unlink(d)
        else:
            for name in os.listdir(d):
                p = os.path.join(d, name)
                if os.path.isdir(p) and not os.path.islink(p):
                    sandbox._remove_tree(p)
                else:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(p)
    os.makedirs(d, mode=0o700, exist_ok=True)
    os.chmod(d, 0o700)


def _own_dir(d: str) -> str:
    os.makedirs(d, mode=0o700, exist_ok=True)
    if stat_mod.S_IMODE(os.stat(d).st_mode) != 0o700:
        os.chmod(d, 0o700)
    return d


def _cache_dir() -> str:
    _own_dir(work_dir())
    return _own_dir(os.path.join(work_dir(), "cache"))


def cache_key(root: str, rel: str, st: os.stat_result, ext: str) -> str:
    raw = "\0".join([root, rel, str(st.st_dev), str(st.st_ino), str(st.st_size), str(st.st_mtime_ns), ext])
    return hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()


def cache_get(key: str, to: str) -> str | None:
    p = os.path.join(_cache_dir(), f"{key}.{to}")
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return None
    if not stat_mod.S_ISREG(st.st_mode):
        return None
    with contextlib.suppress(OSError):
        os.utime(p)  # least recently used goes first
    return p


def cache_put(key: str, to: str, data: bytes, cap: int = CACHE_MAX) -> str:
    d = _cache_dir()
    final = os.path.join(d, f"{key}.{to}")
    tmp = os.path.join(d, f".{key}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, final)
    _trim(d, cap, keep=final)
    return final


def _trim(d: str, cap: int, keep: str) -> None:
    files = []
    for e in os.scandir(d):
        with contextlib.suppress(FileNotFoundError):
            st = e.stat(follow_symlinks=False)
            files.append((st.st_mtime, st.st_size, e.path))
    total = sum(s for _, s, _ in files)
    for _, size, p in sorted(files):
        if total <= cap:
            break
        if p == keep:
            continue
        with contextlib.suppress(FileNotFoundError):
            os.unlink(p)
            total -= size


# --- converting ---------------------------------------------------------------------------------------

def target(name: str) -> tuple[str, Format]:
    ext = os.path.splitext(name)[1].lower()
    fmt = FORMATS.get(ext)
    if fmt is None:
        raise ConvertError(415, "kind", "not an old Office file (.doc or .xls)")
    return ext, fmt


def _read_cached(key: str, to: str) -> bytes | None:
    p = cache_get(key, to)
    if p is None:
        return None
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as f:
        data = f.read(OUTPUT_MAX + 1)
    return data if len(data) <= OUTPUT_MAX else None


async def convert(ext: str, fd: int, key: str, slots: sandbox.Slots, on_start: Callable[[], None]) -> bytes:
    """The converted copy of ``fd`` (an open regular file of the kind ``ext``): from the cache, or
    converted now. ``on_start`` is called once a converter really starts."""
    fmt = FORMATS[ext]
    if (hit := await asyncio.to_thread(_read_cached, key, fmt.to)) is not None:
        return hit
    try:
        sandbox.tools()
    except sandbox.Missing as e:
        raise ConvertError(503, "missing", str(e), missing="bwrap") from None
    office = await asyncio.to_thread(find_office)
    if office is None:
        raise ConvertError(503, "missing", "LibreOffice (soffice) not found", missing="libreoffice")
    if fmt.part not in office.parts:
        raise ConvertError(503, "missing", f"LibreOffice {fmt.part} is not installed (it reads {ext} files)",
                           missing="libreoffice")
    try:
        async with slots.take():
            if (hit := await asyncio.to_thread(_read_cached, key, fmt.to)) is not None:  # made while this one waited
                return hit
            on_start()
            async with sandbox.run(_job(office, ext), fd, work_dir()) as run:
                data = await asyncio.to_thread(run.read_output, f"input.{fmt.to}", OUTPUT_MAX)
    except sandbox.Busy:
        raise ConvertError(503, "busy", "another conversion is running; try again shortly") from None
    except sandbox.Missing as e:
        raise ConvertError(503, "missing", str(e), missing="bwrap") from None
    except sandbox.Failed as e:
        if e.why == "slow":
            raise ConvertError(422, "slow", f"the conversion took longer than {LIMITS.wall:g} s") from None
        if e.why == "output" and "larger" in e.detail:
            raise ConvertError(422, "output-too-large", f"the converted file is larger than {OUTPUT_MAX} bytes",
                               limit=OUTPUT_MAX) from None
        raise ConvertError(422, "broken", "LibreOffice could not convert this file") from None
    await asyncio.to_thread(cache_put, key, fmt.to, data)
    return data
