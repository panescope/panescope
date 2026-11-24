"""PDFs shown as pictures drawn on the server: poppler (``pdfinfo``, ``pdftoppm``) in the sandbox.

A PDF is untrusted, and parsing it in the panel's own page would let a small crafted file freeze or
crash the tab the terminals live in. So the page never reads a PDF: ``GET /api/files/pdf`` gives the
page count and the first page's size (``pdfinfo``), and ``GET /api/files/pdf/page`` one page as a PNG
picture (``pdftoppm``), its longer side one of ``SIZES`` pixels. Both programs run only inside the
sandbox of ``panescope/sandbox.py`` (no network, the one file as ``/in/input.pdf``, caps on time,
memory, processes and output), never outside it; without the sandbox or poppler the routes say
"missing" and nothing runs. Scripts, links, forms and actions inside a PDF never reach the page: it
only ever gets pixels.

The picture a run leaves is checked before it is sent: a PNG whose size is within the size asked for,
with no animation chunks (a converter that was taken over cannot hand the tab a decoding bomb).

"Open original" (``GET /api/files/pdf/open``) is the one exception, and it is not the page either: the
file goes whole to a tab of its own, for the browser's own viewer, with a CSP ``sandbox`` (the
router's ``PDF_OPEN_HEADERS``, which says what holds in Chromium). Only a file whose first ``HEADER_WINDOW`` bytes hold ``%PDF-`` is sent
(:func:`looks_like_pdf`).

Results are kept in the service's own folder (``<state>/pdf``, mode 0700), keyed by the file's root,
path, device, inode, size and time: the page count in memory, pictures on disk up to ``CACHE_MAX``
bytes, the least recently used removed first; the folder is emptied at service start.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import shutil
import stat as stat_mod
import struct
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable

from .. import config, sandbox
from . import convert

INPUT_MAX = 200 * 1024 * 1024
# The longer side of a page picture, in pixels: the page asks for one of these (the next one up from
# what it draws), so pictures are cached at a few sizes only, and none is larger than 3200 × 3200.
SIZES = (400, 600, 800, 1000, 1200, 1600, 2000, 2400, 3200)
PICTURE_MAX = 32 * 1024 * 1024   # bytes of one page picture
INFO_MAX = 1024 * 1024           # bytes of pdfinfo's answer
PAGES_MAX = 10_000_000           # a page count past this is not believed
CACHE_MAX = 256 * 1024 * 1024
INFO_KEEP = 256                  # page counts kept in memory
# One program at a time per run; its wall clock first, its CPU time a little later (so a slow page
# says "slow"); 1 GiB for the whole sandbox.
INFO_LIMITS = sandbox.Limits(wall=15.0, cpu=20, memory=2 << 30, file_size=64 << 20, disk=128 << 20, entries=100,
                             total_memory=1 << 30, tasks=16)
PAGE_LIMITS = sandbox.Limits(wall=20.0, cpu=25, memory=2 << 30, file_size=64 << 20, disk=128 << 20, entries=100,
                             total_memory=1 << 30, tasks=16)
SLOTS, QUEUE = 2, 8
# Folders poppler reads besides /usr: the fonts' configuration and their cache (no rescan per run).
POPPLER_ETC = ("/etc/fonts", "/var/cache/fontconfig")
# Poppler is taken from the system's own folders only (they are what the sandbox shows).
SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin"
# pdfinfo writes to standard output, which the sandbox does not keep: a fixed shell line puts its
# answer, its first error lines and its exit code in /out. Nothing in it comes from the user.
INFO_SCRIPT = ('"$0" /in/input.pdf >/out/info.txt 2>/out/err.txt; echo $? >/out/code')


class PdfError(Exception):
    """Why a PDF or a page gives nothing: ``status`` for the route, ``why`` for the page."""

    def __init__(self, status: int, why: str, detail: str, **extra) -> None:
        super().__init__(detail)
        self.status, self.why, self.detail, self.extra = status, why, detail, extra


@dataclass(frozen=True)
class Poppler:
    pdfinfo: str
    pdftoppm: str


def find_poppler() -> Poppler | None:
    """``pdfinfo`` and ``pdftoppm`` in the system's folders, by real path under ``/usr``."""
    found = {}
    for name in ("pdfinfo", "pdftoppm"):
        p = shutil.which(name, path=SYSTEM_PATH)
        if not p:
            return None
        real = os.path.realpath(p)
        if not real.startswith("/usr/"):
            return None
        found[name] = real
    return Poppler(**found)


async def probe() -> dict:
    pop = await asyncio.to_thread(find_poppler)
    if pop is None:
        return {"ok": False, "detail": "pdftoppm and pdfinfo (poppler) not found in /usr/local/bin, /usr/bin or /bin"}
    return {"ok": True, "bin": pop.pdftoppm}


HEADER_WINDOW = 1024  # a PDF's header may sit anywhere in its first 1 KiB (as readers accept it)


def looks_like_pdf(head: bytes) -> bool:
    """Whether a file's first bytes carry a PDF header: anything else is never sent as a PDF."""
    return b"%PDF-" in head[:HEADER_WINDOW]


def target(name: str) -> None:
    if os.path.splitext(name)[1].lower() != ".pdf":
        raise PdfError(415, "kind", "not a PDF file")


def page_size(text: str | None) -> int:
    """The picture size a request names: one of ``SIZES``, else :class:`PdfError`."""
    if text is None or not re.fullmatch(r"[0-9]{3,4}", text) or int(text) not in SIZES:
        raise PdfError(422, "size", f"size must be one of {', '.join(map(str, SIZES))}")
    return int(text)


def page_number(text: str | None) -> int:
    """A page number as the request writes it: plain digits, from 1; else :class:`PdfError`."""
    if text is None or not re.fullmatch(r"[1-9][0-9]{0,7}", text):
        raise PdfError(422, "page", "page must be a whole number from 1")
    return int(text)


# --- the jobs -------------------------------------------------------------------------------------

def info_job(pop: Poppler) -> sandbox.Job:
    return sandbox.Job(argv=("/bin/sh", "-c", INFO_SCRIPT, pop.pdfinfo), input_name="input.pdf",
                       ro_binds=POPPLER_ETC, limits=INFO_LIMITS)


def page_job(pop: Poppler, page: int, size: int) -> sandbox.Job:
    n = str(page)
    return sandbox.Job(argv=(pop.pdftoppm, "-f", n, "-l", n, "-singlefile", "-cropbox", "-png",
                             "-scale-to", str(size), "/in/input.pdf", "/out/page"),
                       input_name="input.pdf", ro_binds=POPPLER_ETC, limits=PAGE_LIMITS)


_NUM = r"([-+0-9.eE]+|nan|inf)"


def parse_info(text: str) -> dict:
    """The page count and the first page's size in points, as shown (rotation applied), from
    ``pdfinfo``'s answer. The last line of each kind counts (the document's own text, its title for
    one, comes before them). :class:`PdfError` ``broken`` when there is no believable page count."""
    pages = None
    w = h = None
    rot = 0
    for line in text.splitlines():
        if m := re.fullmatch(r"Pages:\s+([0-9]{1,12})\s*", line):
            pages = int(m.group(1))
        elif m := re.fullmatch(r"Page(?:\s+1)? size:\s+" + _NUM + r" x " + _NUM + r" pts.*", line):
            try:
                w, h = float(m.group(1)), float(m.group(2))
            except ValueError:
                w = h = None
        elif m := re.fullmatch(r"Page(?:\s+1)? rot:\s+(-?[0-9]{1,6})\s*", line):
            rot = int(m.group(1)) % 360
    if pages is None or not 1 <= pages <= PAGES_MAX:
        raise PdfError(422, "broken", "poppler could not read a page count from this file")
    ok = lambda v: v is not None and v == v and 0 < v < 1e7  # noqa: E731 (finite, positive)
    if not (ok(w) and ok(h)):
        w, h = 612.0, 792.0  # US Letter when the first page has no usable size
    if rot in (90, 270):
        w, h = h, w
    return {"pages": pages, "width": round(w, 3), "height": round(h, 3)}


def check_png(data: bytes, size: int) -> None:
    """A PNG of at most ``size`` × ``size`` pixels with no animation: else :class:`sandbox.Failed`."""
    if data[:8] != b"\x89PNG\r\n\x1a\n" or len(data) < 33 or data[12:16] != b"IHDR":
        raise sandbox.Failed("output", "not a PNG picture")
    w, h = struct.unpack(">II", data[16:24])
    if not (0 < w <= size and 0 < h <= size):
        raise sandbox.Failed("output", f"picture of {w} x {h} pixels, past {size}")
    i = 8
    while i + 8 <= len(data):
        (n,) = struct.unpack(">I", data[i:i + 4])
        kind = data[i + 4:i + 8]
        if kind in (b"acTL", b"fcTL", b"fdAT"):
            raise sandbox.Failed("output", "an animated picture")
        i += 12 + n
        if kind == b"IEND":
            return
    raise sandbox.Failed("output", "a cut-off picture")


# --- the cache ------------------------------------------------------------------------------------

def work_dir() -> str:
    return os.fspath(config.state_dir() / "pdf")


def reset() -> None:
    """Service start: empty the folder (pictures and leftovers of killed runs)."""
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
    _INFO.clear()


def _cache_dir() -> str:
    convert._own_dir(work_dir())
    return convert._own_dir(os.path.join(work_dir(), "cache"))


def file_key(root: str, rel: str, st: os.stat_result) -> str:
    raw = "\0".join([root, rel, str(st.st_dev), str(st.st_ino), str(st.st_size), str(st.st_mtime_ns), "pdf"])
    return hashlib.sha256(raw.encode("utf-8", "surrogateescape")).hexdigest()


def _picture_name(key: str, page: int, size: int) -> str:
    return os.path.join(_cache_dir(), f"{key}-{page}-{size}.png")


def cache_get(key: str, page: int, size: int) -> bytes | None:
    p = _picture_name(key, page, size)
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        if not stat_mod.S_ISREG(os.fstat(f.fileno()).st_mode):
            return None
        data = f.read(PICTURE_MAX + 1)
    if len(data) > PICTURE_MAX:
        return None
    with contextlib.suppress(OSError):
        os.utime(p)  # least recently used goes first
    return data


def cache_put(key: str, page: int, size: int, data: bytes, cap: int = CACHE_MAX) -> None:
    final = _picture_name(key, page, size)
    d = os.path.dirname(final)
    tmp = os.path.join(d, f".{key}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, final)
    convert._trim(d, cap, keep=final)


_INFO: OrderedDict[str, dict] = OrderedDict()


def _remember(key: str, info: dict) -> None:
    _INFO[key] = info
    _INFO.move_to_end(key)
    while len(_INFO) > INFO_KEEP:
        _INFO.popitem(last=False)


# --- running --------------------------------------------------------------------------------------

def _poppler() -> Poppler:
    try:
        sandbox.tools()
    except sandbox.Missing as e:
        raise PdfError(503, "missing", str(e), missing="bwrap") from None
    pop = find_poppler()
    if pop is None:
        raise PdfError(503, "missing", "pdftoppm and pdfinfo (poppler) not found", missing="poppler")
    return pop


def _failed(e: sandbox.Failed, limits: sandbox.Limits, what: str) -> PdfError:
    if e.why == "slow":
        return PdfError(422, "slow", f"{what} took longer than {limits.wall:g} s")
    if e.why == "memory":
        return PdfError(422, "memory", f"{what} needed more than {limits.total_memory >> 20} MiB")
    return PdfError(422, "broken", f"poppler could not read this file ({e.why})")


async def _sandboxed(slots: sandbox.Slots, job: sandbox.Job, fd: int, read: Callable[[sandbox.Run], object],
                     on_start: Callable[[], None], what: str):
    try:
        async with slots.take():
            on_start()
            async with sandbox.run(job, fd, work_dir()) as run:
                return await asyncio.to_thread(read, run)
    except sandbox.Busy:
        raise PdfError(503, "busy", "the server is drawing other pages; try again shortly") from None
    except sandbox.Missing as e:
        raise PdfError(503, "missing", str(e), missing="bwrap") from None
    except sandbox.Failed as e:
        raise _failed(e, job.limits, what) from None


def _read_info(run: sandbox.Run) -> dict:
    code = run.read_output("code", 16).strip()
    try:
        err = run.read_output("err.txt", 65536)
    except sandbox.Failed:
        err = b""
    if code != b"0":
        if b"Incorrect password" in err:
            raise PdfError(422, "encrypted", "this PDF is protected with a password")
        raise PdfError(422, "broken", "poppler could not read this file")
    try:
        text = run.read_output("info.txt", INFO_MAX).decode("utf-8", "replace")
    except sandbox.Failed:
        raise PdfError(422, "broken", "poppler's answer about this file was too large") from None
    return parse_info(text)


async def info(fd: int, key: str, slots: sandbox.Slots, on_start: Callable[[], None]) -> dict:
    """The page count and first page's size of the open PDF ``fd``: remembered, or read now."""
    if (hit := _INFO.get(key)) is not None:
        _INFO.move_to_end(key)
        return hit
    pop = _poppler()
    res = await _sandboxed(slots, info_job(pop), fd, _read_info, on_start, "reading the file")
    _remember(key, res)  # type: ignore[arg-type]
    return res  # type: ignore[return-value]


async def picture(fd: int, key: str, page: int, size: int, slots: sandbox.Slots,
                  on_info: Callable[[], None], on_start: Callable[[], None]) -> bytes:
    """Page ``page`` of the open PDF ``fd`` as a PNG whose longer side is ``size`` pixels at most:
    from the cache, or drawn now. A page past the document's count is :class:`PdfError` 416."""
    doc = await info(fd, key, slots, on_info)
    if page > doc["pages"]:
        raise PdfError(416, "page", f"page {page} is past the last page ({doc['pages']})", pages=doc["pages"])
    if (hit := await asyncio.to_thread(cache_get, key, page, size)) is not None:
        return hit

    def read(run: sandbox.Run) -> bytes:
        data = run.read_output("page.png", PICTURE_MAX)
        check_png(data, size)
        return data
    pop = _poppler()
    data = await _sandboxed(slots, page_job(pop, page, size), fd, read, on_start, f"drawing page {page}")
    await asyncio.to_thread(cache_put, key, page, size, data)  # type: ignore[arg-type]
    return data  # type: ignore[return-value]
