"""A drive that does not answer, faked for the tests: the ``os`` calls that touch one folder wait.

``HungDrive(path)`` wraps the ``os`` functions the backend touches files with. A call whose path (or open
descriptor) lies in ``path`` after every link is followed (the last part not followed for ``lstat`` and
``readlink``) is recorded with the name of the thread it ran in; while ``hung`` is set, it waits until
``release`` (``reads_only``: only reads of open files wait). A waiting call gives up by itself after ``CAP``
seconds, so a test of code that does wait on the drive (the code before the limited pool) ends, failing.
``DirEntry`` methods of a listing elsewhere are not seen (they run in C).

``bounded(seconds)`` is a hard time bound for one test, so code that waits without end fails instead of
hanging the suite: after ``seconds`` the test's main thread gets ``BoundPassed``; ``EXIT_AFTER`` seconds
later (a teardown that hangs as well) the run ends with the tracebacks of every thread.
"""
from __future__ import annotations

import contextlib
import faulthandler
import os
import posixpath
import signal
import stat
import sys
import threading
import time

EXIT_AFTER = 30.0


class BoundPassed(Exception):
    pass


@contextlib.contextmanager
def bounded(seconds: float):
    def ring(_sig, _frame):
        raise BoundPassed(f"the test passed its hard bound of {seconds:g} s (something waits without end)")
    old = signal.signal(signal.SIGALRM, ring)
    t0, (outer, _) = time.monotonic(), signal.setitimer(signal.ITIMER_REAL, seconds)
    faulthandler.dump_traceback_later(seconds + EXIT_AFTER, exit=True, file=sys.__stderr__)
    try:
        yield
    finally:
        left = outer - (time.monotonic() - t0) if outer else 0.0   # an outer bound keeps its time
        signal.setitimer(signal.ITIMER_REAL, max(left, 0.001) if outer else 0.0)
        signal.signal(signal.SIGALRM, old)
        faulthandler.cancel_dump_traceback_later()
        if outer:
            faulthandler.dump_traceback_later(max(left, 0.001) + EXIT_AFTER, exit=True, file=sys.__stderr__)


class HungDrive:
    CAP = 8.0

    def __init__(self, path: str) -> None:
        self.path = path
        self.hung = False
        self.reads_only = False
        self.release = threading.Event()
        self.calls: list[tuple[str, str]] = []
        self.fds: set[int] = set()
        self.lock = threading.Lock()
        self.waiting = 0
        self.max_waiting = 0
        self._off = threading.local()
        self._orig: dict[str, object] = {}

    # --- the check -------------------------------------------------------------------------------
    def _real(self, path, follow: bool, dir_fd=None) -> str:
        p = os.fsdecode(path)
        if dir_fd is not None and not p.startswith("/"):
            p = self._orig["readlink"](f"/proc/self/fd/{dir_fd}") + "/" + p
        p = posixpath.abspath(p)
        real = self._realpath   # the one of this Python at install, though a test replaces os.path.realpath
        if follow:
            return real(p)
        d, b = posixpath.split(p)
        return posixpath.join(real(d), b)

    def _hits(self, path=None, fd=None, follow=True, dir_fd=None) -> bool:
        if fd is not None:
            return fd in self.fds
        if isinstance(path, int):
            return path in self.fds
        self._off.on = True
        try:
            real = self._real(path, follow, dir_fd)
        finally:
            self._off.on = False
        return real == self.path or real.startswith(self.path + "/")

    def _touch(self, fn: str, read: bool = False, **where) -> None:
        if getattr(self._off, "on", False) or not self._hits(**where):
            return
        with self.lock:
            self.calls.append((fn, threading.current_thread().name))
        if self.hung and (read or not self.reads_only):
            with self.lock:
                self.waiting += 1
                self.max_waiting = max(self.max_waiting, self.waiting)
            try:
                self.release.wait(self.CAP)
            finally:
                with self.lock:
                    self.waiting -= 1

    def threads(self) -> set[str]:
        with self.lock:
            return {t for _, t in self.calls}

    # --- the wrappers ----------------------------------------------------------------------------
    def install(self, monkeypatch) -> "HungDrive":
        for name in ("lstat", "stat", "open", "scandir", "listdir", "readlink", "pread", "read", "close",
                     "fstat", "mkdir", "rename", "replace", "unlink", "rmdir", "link", "statvfs", "access"):
            self._orig[name] = getattr(os, name)
        o = self._orig
        me = self
        self._realpath = posixpath.realpath

        def lstat(path, *, dir_fd=None):
            me._touch("lstat", path=path, follow=False, dir_fd=dir_fd)
            return o["lstat"](path, dir_fd=dir_fd)

        def stat(path, *, dir_fd=None, follow_symlinks=True):
            me._touch("stat", path=path, follow=follow_symlinks, dir_fd=dir_fd)
            return o["stat"](path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

        def open_(path, flags, mode=0o777, *, dir_fd=None):
            hit = not getattr(me._off, "on", False) and me._hits(path=path, follow=not flags & os.O_NOFOLLOW,
                                                                  dir_fd=dir_fd)
            me._touch("open", path=path, follow=not flags & os.O_NOFOLLOW, dir_fd=dir_fd)
            fd = o["open"](path, flags, mode, dir_fd=dir_fd)
            if hit:
                with me.lock:
                    me.fds.add(fd)
            return fd

        def scandir(path="."):
            me._touch("scandir", path=path)
            return o["scandir"](path)

        def listdir(path="."):
            me._touch("listdir", path=path)
            return o["listdir"](path)

        def readlink(path, *, dir_fd=None):
            me._touch("readlink", path=path, follow=False, dir_fd=dir_fd)
            return o["readlink"](path, dir_fd=dir_fd)

        def pread(fd, n, off):
            me._touch("pread", read=True, fd=fd)
            return o["pread"](fd, n, off)

        def read(fd, n):
            me._touch("read", read=True, fd=fd)
            return o["read"](fd, n)

        def close(fd):
            me._touch("close", fd=fd)
            with me.lock:
                me.fds.discard(fd)
            return o["close"](fd)

        def fstat(fd):
            me._touch("fstat", fd=fd)
            return o["fstat"](fd)

        def plain(name, follow=True):
            def f(path, *a, **kw):
                me._touch(name, path=path, follow=follow, dir_fd=kw.get("dir_fd"))
                return o[name](path, *a, **kw)
            return f

        def two(name):
            def f(src, dst, *a, **kw):
                me._touch(name, path=src, follow=False)
                me._touch(name, path=dst, follow=False)
                return o[name](src, dst, *a, **kw)
            return f

        for name, fn in (("lstat", lstat), ("stat", stat), ("open", open_), ("scandir", scandir),
                         ("listdir", listdir), ("readlink", readlink), ("pread", pread), ("read", read),
                         ("close", close), ("fstat", fstat), ("mkdir", plain("mkdir", False)),
                         ("unlink", plain("unlink", False)), ("rmdir", plain("rmdir", False)),
                         ("statvfs", plain("statvfs")), ("access", plain("access")),
                         ("rename", two("rename")), ("replace", two("replace")), ("link", two("link"))):
            monkeypatch.setattr(os, name, fn)
        return self

    def end(self) -> None:
        self.hung = False
        self.release.set()


def realpath_311(filename, *, strict=False):
    """``os.path.realpath`` as Python 3.11 has it (its ``posixpath``), to run under any Python: at a link
    loop it stops and joins the rest as text, which ``abspath`` then folds (3.13 keeps the loop as text and
    walks on). Only for the tests, which put it in place of the running Python's own."""
    filename = os.fspath(filename)
    path, _ok = _joinrealpath_311(filename[:0], filename, strict, {})
    return posixpath.abspath(path)


def _joinrealpath_311(path, rest, strict, seen):
    if posixpath.isabs(rest):
        rest = rest[1:]
        path = "/"
    while rest:
        name, _, rest = rest.partition("/")
        if not name or name == ".":
            continue
        if name == "..":
            if path:
                path, name = posixpath.split(path)
                if name == "..":
                    path = posixpath.join(path, "..", "..")
            else:
                path = ".."
            continue
        newpath = posixpath.join(path, name)
        try:
            st = os.lstat(newpath)
        except OSError:
            if strict:
                raise
            is_link = False
        else:
            is_link = stat.S_ISLNK(st.st_mode)
        if not is_link:
            path = newpath
            continue
        if newpath in seen:
            path = seen[newpath]
            if path is not None:
                continue
            if strict:
                os.stat(newpath)
            else:
                return posixpath.join(newpath, rest), False
        seen[newpath] = None
        path, ok = _joinrealpath_311(path, os.readlink(newpath), strict, seen)
        if not ok:
            return posixpath.join(path, rest), False
        seen[newpath] = path
    return path, True


def resolve_311(self, strict=False):
    """``Path.resolve`` as Python 3.11 has it: 3.11's realpath, then (not strict) a ``stat`` of the result to
    find a loop, which touches where the result lies."""
    import errno
    p = type(self)(realpath_311(self, strict=strict))
    if not strict:
        try:
            p.stat()
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise RuntimeError(f"Symlink loop from {e.filename!r}") from None
    return p
