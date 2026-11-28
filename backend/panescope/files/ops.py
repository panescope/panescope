"""Blocking file operations for the file API (D49, D51–D55). Run them in the executor.

Every function takes a client path that is validated here (D48, ``PathError`` → 422)
and raises ``FileOpError(status, detail, extra)`` for everything the router turns into
an HTTP error. Nothing here knows about HTTP otherwise.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import hashlib
import os
import secrets
import stat as stat_mod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import config, slowio
from .paths import (PathError, is_git_internal, last_component, name_ok, parent_rel, projects_root,
                    resolve, validate_rel)

DEFAULT_TEXT_MAX = 2 * 1024 * 1024         # D51: 2 MiB
DEFAULT_UPLOAD_MAX = 200 * 1024 * 1024     # D54: 200 MiB (= nginx client_max_body_size)
RAW_MAX = 20 * 1024 * 1024                 # D56
LIST_MAX = 5000
BINARY_PROBE = 8192
_CHUNK = 1 << 20

LANGUAGES = {
    ".py": "python", ".pyi": "python", ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".jsx": "javascript", ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript",
    ".json": "json", ".md": "markdown", ".markdown": "markdown", ".css": "css", ".html": "html",
    ".htm": "html", ".yml": "yaml", ".yaml": "yaml", ".sh": "shell", ".bash": "shell", ".zsh": "shell",
    ".toml": "toml", ".ini": "ini", ".cfg": "ini", ".txt": "text", ".rst": "text", ".csv": "text",
    ".sql": "sql", ".xml": "xml", ".svg": "xml", ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp",
    ".rs": "rust", ".go": "go", ".java": "java", ".tex": "latex", ".r": "r", ".ipynb": "json",
}
LANGUAGE_NAMES = {"Makefile": "makefile", "Dockerfile": "dockerfile", ".bashrc": "shell", ".zshrc": "shell",
                  ".env": "shell", ".gitignore": "text"}

# D56: inline-only raster images, and SVG by extension only (never sniffed).
RAW_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".bmp": "image/bmp", ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
}
# Video and audio a browser plays, by extension only. No size cap: the player asks for ranges, and
# ``/download`` already serves any file whole, so nothing new becomes readable.
RAW_MEDIA_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/ogg",
}


class FileOpError(Exception):
    def __init__(self, status: int, detail: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.extra = extra or {}


def text_max() -> int:
    return config.value("files.text_max") or DEFAULT_TEXT_MAX


def upload_max() -> int:
    return config.value("files.upload_max") or DEFAULT_UPLOAD_MAX


def version_of(data: bytes) -> str:
    """D52: first 32 hex chars of SHA-256."""
    return hashlib.sha256(data).hexdigest()[:32]


def _os_error(e: OSError, what: str = "") -> FileOpError:
    pre = f"{what}: " if what else ""
    if isinstance(e, FileNotFoundError):
        return FileOpError(404, f"{pre}not found")
    if isinstance(e, PermissionError):
        return FileOpError(403, f"{pre}permission denied")
    if isinstance(e, FileExistsError):
        return FileOpError(409, f"{pre}already exists")
    if isinstance(e, NotADirectoryError):
        return FileOpError(404, f"{pre}not found (a parent is not a directory)")
    if e.errno == errno.EXDEV:
        return FileOpError(409, "different disk; move it in a terminal")
    if e.errno == errno.ENAMETOOLONG:
        return FileOpError(422, f"{pre}name too long")
    if e.errno == errno.ELOOP:
        return FileOpError(422, f"{pre}too many levels of symbolic links")
    if e.errno == errno.ENOSPC:
        return FileOpError(507, f"{pre}no space left on device")
    return FileOpError(500, f"{pre}{e.strerror or e}")


def _valid(rel: str) -> str:
    try:
        return validate_rel(rel)
    except PathError as e:
        raise FileOpError(422, str(e)) from None


def _real_root() -> str:
    return slowio.realpath(os.fspath(projects_root()))


def _inside(real: str) -> bool:
    root = _real_root()
    return real == root or real.startswith(root.rstrip("/") + "/")


def _real_if_differs(rel: str, real: str) -> str | None:
    """The absolute real path when a symlink led elsewhere than ``<real root>/<rel>``."""
    expected = os.path.join(_real_root(), rel) if rel else _real_root()
    return None if real == expected else real


def _real_is_git_internal(real: str) -> bool:
    """D49 on the real path too: a link inside the root must not lead into a ``.git`` dir."""
    root = _real_root()
    if real == root:
        return False
    if real.startswith(root.rstrip("/") + "/"):
        return ".git" in real[len(root.rstrip("/")) + 1:].split("/")
    return ".git" in Path(real).parts


def _refuse_git(rel: str, *reals: str) -> None:
    if is_git_internal(rel) or any(_real_is_git_internal(r) for r in reals):
        raise FileOpError(403, "git internals are read-only")


def _refuse_root(rel: str) -> None:
    if rel == "":
        raise FileOpError(403, "the projects root is not a valid target")


def _owned(st: os.stat_result) -> bool:
    return st.st_uid == os.geteuid()


# --- entries ---------------------------------------------------------------------------

def _type_of(mode: int) -> str:
    if stat_mod.S_ISREG(mode):
        return "file"
    if stat_mod.S_ISDIR(mode):
        return "dir"
    if stat_mod.S_ISLNK(mode):
        return "symlink"
    return "other"


def entry_of(path: str, name: str) -> dict[str, Any]:
    """The D48 ``Entry`` of one path (lstat; links described, not followed)."""
    lst = os.lstat(path)
    kind = _type_of(lst.st_mode)
    out: dict[str, Any] = {"name": name, "type": kind, "size": None, "mtime": lst.st_mtime,
                           "mode": stat_mod.filemode(lst.st_mode)[1:], "hidden": name.startswith(".")}
    if kind == "symlink":
        try:
            out["target"] = os.readlink(path)
        except OSError:
            out["target"] = ""
        try:
            tst = os.stat(path)
            ttype = _type_of(tst.st_mode)
            out["target_type"] = ttype if ttype in ("file", "dir") else "other"
        except OSError:
            out["target_type"] = "missing"
        out["outside"] = not _inside(slowio.realpath(path))
        out["size"] = lst.st_size
    elif kind == "file":
        out["size"] = lst.st_size
    elif kind == "other":
        out["size"] = lst.st_size
    return out


@dataclass
class SlowChildren:
    """A listing of a folder some of whose entries lead onto a drive marked as slow (a mount point of it, a
    link into it): those were not touched. The caller describes them in that drive's pool
    (:func:`describe`) and ends the listing with :func:`list_finish`."""
    rel: str
    path: str
    keys: list[tuple[int, str, str]]
    slow: list[tuple[str, str, bool, str]]   # (name, marked drive, is a link, the path its walk reached)


def list_dir(rel: str, mk: Any = None, real: str | None = None) -> dict[str, Any] | SlowChildren:
    """The folder's entries. With ``mk`` (``slowio.Marked``) and the folder's ``real`` path, an entry that
    leads onto a marked drive is left untouched, and a :class:`SlowChildren` is returned when there is one."""
    _valid(rel)
    p = os.fspath(resolve(rel))
    try:
        st = os.stat(p)
    except OSError as e:
        raise _os_error(e) from None
    if not stat_mod.S_ISDIR(st.st_mode):
        raise FileOpError(422, "not a directory")
    keys: list[tuple[int, str, str]] = []
    slow: list[tuple[str, str, bool, str]] = []
    try:
        with os.scandir(p) as it:
            for de in it:
                if mk is not None and (hit := _slow_child(de, mk, real or p)) is not None:
                    slow.append((de.name, *hit))
                    continue
                try:
                    is_dir = de.is_dir()  # follows links: a link to a dir sorts with the dirs
                except OSError:
                    is_dir = False
                keys.append((0 if is_dir else 1, de.name.casefold(), de.name))
    except OSError as e:
        raise _os_error(e) from None
    if slow:
        return SlowChildren(rel, p, keys, slow)
    return list_finish(SlowChildren(rel, p, keys, []), {})


def _slow_child(de: os.DirEntry, mk: Any, real: str) -> tuple[str, bool, str] | None:
    """(drive, is a link, path reached) when the entry leads onto a marked drive: by its path's text (a mount
    point of the drive), else, for a link, by its walk (``slowio.walk``). The entry's own type comes from
    the folder's listing; a link is read with ``lstat`` and ``readlink`` only. A link whose walk meets a loop
    and no drive stays an ordinary entry: the kernel gives up on it (``ELOOP``) within the steps the walk
    took, and ``entry_of`` resolves it by ``slowio.realpath`` only."""
    child = f"{real.rstrip('/')}/{de.name}"
    if (d := mk.test(child)) is not None:
        return d, False, child
    try:
        if not de.is_symlink():
            return None
    except OSError:
        return None
    w = slowio.walk(child, mk)
    return None if w.drive is None else (w.drive, True, w.real)


def describe(path: str, names: list[str]) -> dict[str, tuple[bool, dict[str, Any]]]:
    """``{name: (sorts as a folder, entry)}`` for entries of the folder ``path`` (run in their drive's pool)."""
    out: dict[str, tuple[bool, dict[str, Any]]] = {}
    for name in names:
        p = os.path.join(path, name)
        try:
            is_dir = stat_mod.S_ISDIR(os.stat(p).st_mode)
        except OSError:
            is_dir = False
        try:
            out[name] = (is_dir, entry_of(p, name))
        except OSError:
            continue  # vanished meanwhile
    return out


def _no_answer_entry(path: str, name: str, drive: str, link: bool, reached: str) -> dict[str, Any]:
    """The entry of a mount point or link whose drive did not answer: nothing on that drive is touched (a
    link is read where it lies); ``no_answer`` names the drive."""
    out: dict[str, Any] = {"name": name, "type": "dir", "size": None, "mtime": None, "mode": "",
                           "hidden": name.startswith("."), "no_answer": drive}
    if link:
        lst = os.lstat(path)
        try:
            target = os.readlink(path)
        except OSError:
            target = ""
        out.update(type="symlink", size=lst.st_size, mtime=lst.st_mtime, mode=stat_mod.filemode(lst.st_mode)[1:],
                   target=target, target_type="other", outside=not _inside(reached))
    return out


def list_finish(part: SlowChildren, described: dict[str, tuple[bool, dict[str, Any]] | None]) -> dict[str, Any]:
    """The listing from ``part``, with ``described`` (by :func:`describe`, or ``None`` for a drive that did
    not answer) for its slow entries."""
    keys = list(part.keys)
    known: dict[str, dict[str, Any]] = {}
    for name, drive, link, reached in part.slow:
        got = described.get(name)
        if got is None and name not in described:
            continue  # vanished meanwhile
        if got is None:
            try:
                e = _no_answer_entry(os.path.join(part.path, name), name, drive, link, reached)
            except OSError:
                continue
            is_dir = e["type"] == "dir"
        else:
            is_dir, e = got
        known[name] = e
        keys.append((0 if is_dir else 1, name.casefold(), name))
    keys.sort()
    truncated = len(keys) > LIST_MAX
    entries = []
    for _, _, name in keys[:LIST_MAX]:
        if name in known:
            entries.append(known[name])
            continue
        try:
            entries.append(entry_of(os.path.join(part.path, name), name))
        except OSError:
            continue  # vanished meanwhile
    return {"path": part.rel, "real": _real_if_differs(part.rel, slowio.realpath(part.path)), "entries": entries,
            "truncated": truncated}


def stat_path(rel: str) -> dict[str, Any]:
    _valid(rel)
    p = os.fspath(resolve(rel))
    try:
        e = entry_of(p, last_component(rel) if rel else "")
    except OSError as err:
        raise _os_error(err) from None
    e["path"] = rel
    return e


# --- reading ---------------------------------------------------------------------------

def language_of(name: str) -> str | None:
    if name in LANGUAGE_NAMES:
        return LANGUAGE_NAMES[name]
    if name.startswith("README") and "." not in name:
        return "text"
    return LANGUAGES.get(os.path.splitext(name)[1].lower())


def is_binary(data: bytes) -> bool:
    """D51: NUL in the first 8 KiB, or not valid UTF-8 (strict)."""
    if b"\0" in data[:BINARY_PROBE]:
        return True
    try:
        data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return True
    return False


def _open_regular(path: str, flags: int = 0) -> tuple[int, os.stat_result]:
    """Open for reading without blocking on FIFOs; refuse anything but a regular file."""
    try:
        st = os.stat(path)
    except OSError as e:
        raise _os_error(e) from None
    if stat_mod.S_ISDIR(st.st_mode):
        raise FileOpError(422, "is a directory")
    if not stat_mod.S_ISREG(st.st_mode):
        raise FileOpError(415, "not a regular file")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | flags)
    except OSError as e:
        raise _os_error(e) from None
    st = os.fstat(fd)
    if not stat_mod.S_ISREG(st.st_mode):
        os.close(fd)
        raise FileOpError(415, "not a regular file")
    return fd, st


def _read_fd(fd: int, limit: int) -> bytes:
    """Read up to ``limit + 1`` bytes (so the caller can tell 'more than limit')."""
    parts = []
    left = limit + 1
    while left > 0:
        b = os.read(fd, min(left, _CHUNK))
        if not b:
            break
        parts.append(b)
        left -= len(b)
    return b"".join(parts)


def read_text(rel: str) -> dict[str, Any]:
    _valid(rel)
    p = os.fspath(resolve(rel))
    cap = text_max()
    fd, st = _open_regular(p)
    try:
        if st.st_size > cap:
            raise FileOpError(413, f"too large for the editor (> {cap} bytes); download it instead")
        data = _read_fd(fd, cap)
    finally:
        os.close(fd)
    if len(data) > cap:
        raise FileOpError(413, f"too large for the editor (> {cap} bytes); download it instead")
    if is_binary(data):
        raise FileOpError(415, "binary file; download it instead")
    realp = slowio.realpath(p)
    return {"path": rel, "content": data.decode("utf-8"), "version": version_of(data), "size": len(data),
            "mtime": st.st_mtime, "real": _real_if_differs(rel, realp),
            "writable": _owned(st) and not is_git_internal(rel) and not _real_is_git_internal(realp),
            "language": language_of(last_component(rel))}


def download_info(rel: str) -> tuple[str, int]:
    """(path to serve, size) for ``/download``: a regular file (links followed)."""
    _valid(rel)
    p = os.fspath(resolve(rel))
    fd, st = _open_regular(p)
    os.close(fd)
    return p, st.st_size


def download_open(rel: str) -> tuple[int, os.stat_result]:
    """``/download`` on a drive marked as slow: the open file itself (served from the descriptor, never the
    path again); the caller closes it."""
    _valid(rel)
    return _open_regular(os.fspath(resolve(rel)))


def open_input(rel: str, limit: int) -> tuple[int, os.stat_result]:
    """An open regular file for a converter (the same confinement as ``/download``) of at most
    ``limit`` bytes; the caller closes the descriptor."""
    _valid(rel)
    fd, st = _open_regular(os.fspath(resolve(rel)))
    if st.st_size > limit:
        os.close(fd)
        raise FileOpError(413, f"larger than {limit} bytes; download it instead", {"why": "too-large", "limit": limit})
    return fd, st


def raw_info(rel: str) -> tuple[str, str]:
    """(path, media type) for ``/raw`` (D56, widened): images ≤ 20 MiB, and video and audio of
    any size, by extension only (never sniffed)."""
    fd, _st, media = raw_open(rel)
    os.close(fd)
    return os.fspath(resolve(rel)), media


def raw_open(rel: str) -> tuple[int, os.stat_result, str]:
    """``/raw``'s checks, and the open file with its media type (the caller closes it)."""
    _valid(rel)
    ext = os.path.splitext(last_component(rel))[1].lower() if rel else ""
    image = RAW_TYPES.get(ext)
    media = image or RAW_MEDIA_TYPES.get(ext)
    fd, st = _open_regular(os.fspath(resolve(rel)))
    if media is None or (image and st.st_size > RAW_MAX):
        os.close(fd)
    if media is None:
        raise FileOpError(415, "not an image, video or audio file")
    if image and st.st_size > RAW_MAX:
        raise FileOpError(413, f"image larger than {RAW_MAX} bytes; download it instead")
    return fd, st, media


# --- atomic writes (D53) ------------------------------------------------------------------

def _temp_name(name: str) -> str:
    stem = name.encode("utf-8")[:200].decode("utf-8", "ignore")
    return f".{stem}.panescope-{secrets.token_hex(4)}.tmp"


def _mktemp(real_dir: str, name: str, mode: int) -> tuple[int, str]:
    """Create the temp file exclusively, never through a planted link (D49)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    for _ in range(16):
        tmp = os.path.join(real_dir, _temp_name(name))
        try:
            return os.open(tmp, flags, mode), tmp
        except FileExistsError:
            continue
    raise FileOpError(500, "could not create a temp file")


def _fsync_dir(real_dir: str) -> None:
    try:
        dfd = os.open(real_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError:
        pass
    finally:
        os.close(dfd)


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _write_all(fd: int, data: bytes | memoryview) -> None:
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _hash_file(fd: int) -> str:
    h = hashlib.sha256()
    while True:
        b = os.read(fd, _CHUNK)
        if not b:
            break
        h.update(b)
    return h.hexdigest()[:32]


def _write_target(rel: str) -> str:
    """The real path a save of ``rel`` writes to (D49: a symlinked final component → its target)."""
    p = os.fspath(resolve(rel))
    if os.path.islink(p):
        return slowio.realpath(p)
    parent = os.fspath(resolve(parent_rel(rel)))
    try:
        pst = os.stat(parent)
    except OSError:
        raise FileOpError(404, "parent directory missing") from None
    if not stat_mod.S_ISDIR(pst.st_mode):
        raise FileOpError(404, "parent is not a directory")
    return os.path.join(slowio.realpath(parent), last_component(rel))


def _current(target: str) -> tuple[dict[str, Any] | None, int | None]:
    """(FileVersion of the existing target or None, its permission bits). Refuses non-files."""
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None, None
    except OSError as e:
        if e.errno == errno.ELOOP:  # the real path's final component became a link meanwhile
            raise FileOpError(409, "the target changed while saving; retry") from None
        if isinstance(e, IsADirectoryError):
            raise FileOpError(422, "is a directory") from None
        raise _os_error(e) from None
    try:
        st = os.fstat(fd)
        if stat_mod.S_ISDIR(st.st_mode):
            raise FileOpError(422, "is a directory")
        if not stat_mod.S_ISREG(st.st_mode):
            raise FileOpError(415, "not a regular file")
        if not _owned(st):
            raise FileOpError(403, "file is not owned by the panel's user")
        ver = _hash_file(fd)
    finally:
        os.close(fd)
    return {"version": ver, "size": st.st_size, "mtime": st.st_mtime}, stat_mod.S_IMODE(st.st_mode)


def write_text(rel: str, content: str, base: str | None, force: bool = False) -> dict[str, Any]:
    """D52/D53 save. Returns ``FileVersion`` plus ``real``/``created`` for the audit line."""
    _valid(rel)
    _refuse_root(rel)
    _refuse_git(rel)
    data = content.encode("utf-8")
    cap = text_max()
    if len(data) > cap:
        raise FileOpError(413, f"content larger than {cap} bytes")
    target = _write_target(rel)
    _refuse_git(rel, target)
    real_dir, name = os.path.split(target)
    if not os.path.isdir(real_dir):
        raise FileOpError(404, "parent directory missing")
    cur, mode = _current(target)
    if not force:
        if base is None and cur is not None:
            raise FileOpError(409, "changed", {"current": cur})
        if base is not None and (cur is None or cur["version"] != base):
            raise FileOpError(409, "changed", {"current": cur})
    _atomic_replace(real_dir, name, target, data, mode)
    st = os.stat(target)
    return {"version": version_of(data), "size": len(data), "mtime": st.st_mtime,
            "real": _real_if_differs(rel, target), "created": cur is None}


def _atomic_replace(real_dir: str, name: str, target: str, data: bytes, mode: int | None) -> None:
    try:
        fd, tmp = _mktemp(real_dir, name, 0o600 if mode is not None else 0o666)
    except OSError as e:
        raise _os_error(e) from None
    try:
        try:
            _write_all(fd, data)
            if mode is not None:
                os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)
    except BaseException as e:
        _unlink_quiet(tmp)
        if isinstance(e, OSError):
            raise _os_error(e) from None
        raise
    _fsync_dir(real_dir)


# --- uploads (D54) -------------------------------------------------------------------------

_RENAME_NOREPLACE = 1
_AT_FDCWD = -100
_libc = None


def _renameat2_noreplace(src: str, dst: str) -> None:
    """``renameat2(RENAME_NOREPLACE)``; raises OSError (ENOSYS/EINVAL when unsupported)."""
    global _libc
    if _libc is None:
        _libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6", use_errno=True)
    fn = getattr(_libc, "renameat2", None)
    if fn is None:
        raise OSError(errno.ENOSYS, "renameat2 unavailable")
    rc = fn(_AT_FDCWD, os.fsencode(src), _AT_FDCWD, os.fsencode(dst), _RENAME_NOREPLACE)
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _commit_noclobber(tmp: str, final: str) -> None:
    """Move ``tmp`` to ``final`` only if ``final`` does not exist (atomically when possible)."""
    try:
        os.link(tmp, final, follow_symlinks=False)
    except FileExistsError:
        raise
    except OSError as e:
        if e.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EMLINK, errno.ENOSYS):
            raise
        try:
            _renameat2_noreplace(tmp, final)
            return
        except FileExistsError:
            raise
        except OSError as e2:
            if e2.errno not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
                raise
        if os.path.lexists(final):
            raise FileExistsError(errno.EEXIST, "exists", final) from None
        os.replace(tmp, final)
        return
    os.unlink(tmp)


@dataclass
class UploadSink:
    """A temp file in the destination's real directory, filled chunk by chunk (D54).

    ``open()`` validates and checks the name; ``write()`` appends; ``commit()`` fsyncs and
    moves it into place (no clobber unless ``overwrite``); ``abort()`` removes the temp.
    All methods are blocking (executor).
    """
    dir_rel: str
    name: str
    overwrite: bool = False
    rel: str = ""
    real_dir: str = ""
    final: str = ""
    tmp: str | None = None
    fd: int | None = None
    mode: int | None = None
    size: int = 0

    def open(self) -> None:
        _valid(self.dir_rel)
        try:
            name_ok(self.name)
        except PathError as e:
            raise FileOpError(422, str(e)) from None
        self.rel = f"{self.dir_rel}/{self.name}" if self.dir_rel else self.name
        _valid(self.rel)
        _refuse_git(self.rel)
        d = os.fspath(resolve(self.dir_rel))
        try:
            st = os.stat(d)
        except OSError:
            raise FileOpError(404, "directory missing") from None
        if not stat_mod.S_ISDIR(st.st_mode):
            raise FileOpError(422, "not a directory")
        self.real_dir = slowio.realpath(d)
        self.final = os.path.join(self.real_dir, self.name)
        _refuse_git(self.rel, self.final)
        self._check_existing()
        try:
            self.fd, self.tmp = _mktemp(self.real_dir, self.name, 0o600 if self.mode is not None else 0o666)
        except OSError as e:
            raise _os_error(e) from None
        self._hash = hashlib.sha256()

    def _check_existing(self) -> None:
        try:
            lst = os.lstat(self.final)
        except FileNotFoundError:
            self.mode = None
            return
        except OSError as e:
            raise _os_error(e) from None
        if not self.overwrite:
            raise FileOpError(409, "already exists")
        if not stat_mod.S_ISREG(lst.st_mode):
            raise FileOpError(409, "only a regular file can be overwritten (not a directory or symlink)")
        if not _owned(lst):
            raise FileOpError(403, "file is not owned by the panel's user")
        self.mode = stat_mod.S_IMODE(lst.st_mode)

    def write(self, chunk: bytes) -> None:
        assert self.fd is not None
        try:
            _write_all(self.fd, chunk)
        except OSError as e:
            raise _os_error(e) from None
        self._hash.update(chunk)
        self.size += len(chunk)

    def commit(self) -> dict[str, Any]:
        assert self.fd is not None and self.tmp is not None
        try:
            try:
                if self.mode is not None:
                    os.fchmod(self.fd, self.mode)
                os.fsync(self.fd)
            finally:
                os.close(self.fd)
                self.fd = None
            if self.overwrite:
                try:
                    lst = os.lstat(self.final)
                    if not stat_mod.S_ISREG(lst.st_mode):
                        raise FileOpError(409, "only a regular file can be overwritten (not a directory or symlink)")
                except FileNotFoundError:
                    pass
                os.replace(self.tmp, self.final)
            else:
                try:
                    _commit_noclobber(self.tmp, self.final)
                except FileExistsError:
                    raise FileOpError(409, "already exists") from None
            self.tmp = None
        except OSError as e:
            self.abort()
            raise _os_error(e) from None
        except BaseException:
            self.abort()
            raise
        _fsync_dir(self.real_dir)
        st = os.stat(self.final)
        return {"path": self.rel, "version": self._hash.hexdigest()[:32], "size": self.size, "mtime": st.st_mtime}

    def abort(self) -> None:
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.tmp is not None:
            _unlink_quiet(self.tmp)
            self.tmp = None


# --- mkdir, rename, delete (D55) -----------------------------------------------------------

def mkdir(rel: str) -> dict[str, Any]:
    _valid(rel)
    _refuse_root(rel)
    try:
        name_ok(last_component(rel))
    except PathError as e:
        raise FileOpError(422, str(e)) from None
    _refuse_git(rel)
    parent = os.fspath(resolve(parent_rel(rel)))
    try:
        pst = os.stat(parent)
    except OSError:
        raise FileOpError(404, "parent directory missing") from None
    if not stat_mod.S_ISDIR(pst.st_mode):
        raise FileOpError(404, "parent is not a directory")
    real_parent = slowio.realpath(parent)
    target = os.path.join(real_parent, last_component(rel))
    _refuse_git(rel, target)
    try:
        os.mkdir(target)  # never follows / replaces an existing link: EEXIST
    except OSError as e:
        raise _os_error(e) from None
    _fsync_dir(real_parent)
    return {"path": rel}


def _link_path(rel: str) -> tuple[str, str]:
    """(real parent dir, last component): the entry itself, its final link never followed."""
    parent = os.fspath(resolve(parent_rel(rel)))
    try:
        pst = os.stat(parent)
    except OSError:
        raise FileOpError(404, "parent directory missing") from None
    if not stat_mod.S_ISDIR(pst.st_mode):
        raise FileOpError(404, "parent is not a directory")
    return slowio.realpath(parent), last_component(rel)


def rename(src_rel: str, dst_rel: str) -> dict[str, Any]:
    _valid(src_rel)
    _valid(dst_rel)
    _refuse_root(src_rel)
    _refuse_root(dst_rel)
    _refuse_git(src_rel)
    _refuse_git(dst_rel)
    try:
        name_ok(last_component(dst_rel))
    except PathError as e:
        raise FileOpError(422, str(e)) from None
    sdir, sname = _link_path(src_rel)
    src = os.path.join(sdir, sname)
    try:
        os.lstat(src)
    except OSError as e:
        raise _os_error(e) from None
    ddir, dname = _link_path(dst_rel)
    dst = os.path.join(ddir, dname)
    _refuse_git(src_rel, src)
    _refuse_git(dst_rel, dst)
    if src == dst:
        raise FileOpError(409, "target exists")
    if dst.startswith(src.rstrip("/") + "/"):
        raise FileOpError(422, "cannot move a directory into itself")
    try:
        _renameat2_noreplace(src, dst)
    except FileExistsError:
        raise FileOpError(409, "target exists") from None
    except OSError as e:
        if e.errno not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP, errno.ENOTSUP):
            if e.errno in (errno.ENOTEMPTY,):
                raise FileOpError(409, "target exists") from None
            raise _os_error(e) from None
        if os.path.lexists(dst):
            raise FileOpError(409, "target exists") from None
        try:
            os.rename(src, dst)
        except OSError as e2:
            raise _os_error(e2) from None
    _fsync_dir(sdir)
    if ddir != sdir:
        _fsync_dir(ddir)
    return {"path": dst_rel}


def _rmtree_count(dirfd_parent: int, name: str) -> int:
    """Remove ``name`` (a real directory, not a link) under ``dirfd_parent``, fd-based, never
    following links. Returns the number of entries removed (including the dir itself).
    On error, raises ``_PartialDelete`` with the count so far."""
    count = 0
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd_parent)
    except OSError as e:
        raise _PartialDelete(count, e) from None
    try:
        with os.scandir(fd) as it:
            children = list(it)
        for de in children:
            try:
                is_dir = de.is_dir(follow_symlinks=False)
            except OSError:
                is_dir = False
            if is_dir:
                try:
                    count += _rmtree_count(fd, de.name)
                except _PartialDelete as p:
                    raise _PartialDelete(count + p.count, p.error) from None
            else:
                try:
                    os.unlink(de.name, dir_fd=fd)
                except FileNotFoundError:
                    continue
                except OSError as e:
                    raise _PartialDelete(count, e) from None
                count += 1
    finally:
        os.close(fd)
    try:
        os.rmdir(name, dir_fd=dirfd_parent)
    except OSError as e:
        raise _PartialDelete(count, e) from None
    return count + 1


class _PartialDelete(Exception):
    def __init__(self, count: int, error: OSError) -> None:
        super().__init__(str(error))
        self.count = count
        self.error = error


def delete(rel: str, confirm: str) -> dict[str, Any]:
    """D55: permanent. ``confirm`` must equal the last component. Links are unlinked, never followed."""
    _valid(rel)
    _refuse_root(rel)
    _refuse_git(rel)
    if confirm != last_component(rel):
        raise FileOpError(422, "confirm must equal the name being deleted")
    pdir, name = _link_path(rel)
    target = os.path.join(pdir, name)
    _refuse_git(rel, target)
    try:
        lst = os.lstat(target)
    except OSError as e:
        raise _os_error(e) from None
    kind = _type_of(lst.st_mode)
    if kind != "dir":
        try:
            os.unlink(target)
        except OSError as e:
            raise _os_error(e) from None
        _fsync_dir(pdir)
        return {"deleted": rel, "entries": 1, "type": kind, "recursive": False}
    pfd = os.open(pdir, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        n = _rmtree_count(pfd, name)
    except _PartialDelete as p:
        raise FileOpError(500 if not isinstance(p.error, FileNotFoundError) else 404,
                          f"delete stopped part-way: {p.error.strerror or p.error}",
                          {"entries": p.count}) from None
    finally:
        os.close(pfd)
    _fsync_dir(pdir)
    return {"deleted": rel, "entries": n, "type": "dir", "recursive": True}
