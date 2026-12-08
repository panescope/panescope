"""Calls that may touch a drive marked as slow (``[storage] slow``) run here, never in the shared thread pool or
on the event loop.

Whether a path leads onto a marked drive is decided first, by :func:`walk` and :func:`reach`: the path's text
and the mount table say whether a part of it lies on a marked drive (``storage.mounts.slow_test``), and the
parts that do not are resolved by this module's own rule (``lstat``, ``readlink``; written in :func:`walk`),
so a symbolic link from elsewhere into the drive is found without touching the drive itself. The code that
handles such paths uses the walked path (:func:`realpath`) and never resolves one again with the standard
library, so no Python version's resolver decides where a path goes. A path that does not lead there is
handled as before.

Each marked drive has a pool of its own of at most :data:`WORKERS` threads. A call there may take
:data:`LIMIT` seconds, waiting for a free thread included; then the caller gets :class:`NoAnswer`
("the drive does not answer", 503 in the routes) and goes on. A thread stuck in the kernel cannot be killed:
it keeps its place until its call returns, so a drive that hangs holds at most :data:`WORKERS` threads. When
every thread of the drive is busy and one of them has passed the limit, a call is refused at once instead of
waiting. What a call returns after its caller gave up (an open file) is handed to ``discard`` in the drive's
pool, never on the event loop.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import queue
import stat as stat_mod
import threading
import time
from dataclasses import dataclass
from functools import partial
from typing import Any, Callable

from . import config
from .aio import wait_event
from .storage import mounts

log = logging.getLogger("panescope.slowio")

LIMIT = 10.0       # seconds a call on a marked drive may take, the wait for a thread included
WORKERS = 4        # threads per marked drive at most
IDLE = 30.0        # an idle thread ends after this many seconds
SLOT_POLL = 0.05   # seconds between looks for a free thread
TEST_TTL = 2.0     # the path test is built again from the config and the mount table at most this often
MAX_STEPS = 100_000  # lstat calls in one walk at most (realpath has no bound)
STATUS = 503
DETAIL = "the drive does not answer"


class NoAnswer(Exception):
    """The marked drive ``drive`` did not answer within the limit, or all its threads are stuck."""

    def __init__(self, drive: str) -> None:
        super().__init__(DETAIL)
        self.drive = drive


def error_body(drive: str) -> dict[str, str]:
    """The routes' answer body for :class:`NoAnswer` (status :data:`STATUS`)."""
    return {"detail": DETAIL, "why": "no-answer", "drive": drive}


# --- which paths lead onto a marked drive ---------------------------------------------------

@dataclass(frozen=True)
class Marked:
    test: Callable[[str], str | None]      # the path test of storage.mounts.slow_test
    roots: tuple[tuple[str, str], ...]     # storage.mounts.slow_roots
    magic: tuple[str, ...] = ()            # mount points of proc file systems (their links are not text)

    def below(self, path: str) -> str | None:
        """A marked drive entered at or below the real path ``path`` (a walk of the tree there reaches it)."""
        base = path.rstrip("/")
        for root, m in self.roots:
            if base == "" or root == base or root.startswith(base + "/"):
                return m
        return None

    def assumed(self) -> str | None:
        """The drive a walk names when it cannot tell where a path leads (it fails closed)."""
        return self.roots[0][1] if self.roots else None


_test_lock = threading.Lock()
_test_cache: tuple[tuple[str, ...], float, Marked] | None = None


def marked() -> Marked | None:
    """The path test for the configured marked drives, or ``None`` when no drive is marked (then nothing
    here is used and every path is handled as before)."""
    global _test_cache
    raw = config.value("storage.slow")
    if not raw:
        return None
    try:
        slow = mounts.normalize(raw, "storage.slow")
    except mounts.StorageConfigError:   # refused at start by the storage config; fenced here all the same
        slow = [m.rstrip("/") or "/" for m in raw if m.startswith("/")]
    key, now = tuple(slow), time.monotonic()
    with _test_lock:
        if _test_cache is not None and _test_cache[0] == key and now < _test_cache[1]:
            return _test_cache[2]
    text = mounts.read_mountinfo()
    magic = tuple(e.mountpoint for e in mounts.parse_mountinfo(text) if e.fstype == "proc")
    mk = Marked(mounts.slow_test(slow, text), tuple(mounts.slow_roots(slow, text)), magic)
    with _test_lock:
        _test_cache = (key, now + TEST_TTL, mk)
    return mk


@dataclass(frozen=True)
class Walk:
    """What :func:`walk` found: ``drive`` the marked drive the path leads onto (or the one it names when it
    cannot tell), ``real`` the walked path, ``loop`` whether a link loop was met."""
    drive: str | None
    real: str
    loop: bool = False


def _rest(path: str, todo: list) -> str:
    return "/".join([path, *(c for c in reversed(todo) if isinstance(c, str) and c)])


def _on(path: str, points: tuple[str, ...]) -> bool:
    return any(p == "/" or path == p or path.startswith(p + "/") for p in points)


def walk(path: str, mk: Marked) -> Walk:
    """Resolve the absolute ``path`` by this module's own rule, never touching a marked drive.

    The rule. The path is cut at ``/`` and its parts are taken from the left, starting at ``/``; the walked
    path holds what was taken so far. ``""`` and ``.`` are skipped. ``..`` drops the walked path's last
    part (the walked path is real, so this is the kernel's ``..``). Any other part is added to the walked
    path, then:

    1. the walked path is tested by its text against the marked drives (``mk.test``): a hit ends the walk,
       with that drive, and the walked path followed by the parts not yet taken, as given;
    2. else it is looked at with ``lstat``. Not a link: kept. A link: replaced by its target's parts (an
       absolute target starts again at ``/``); a link this walk has resolved before gives the same result
       again (its cache); a link met again while its own target is still being taken is a loop: it is kept
       as text, ``loop`` is set and the walk goes on. ``lstat`` fails (the part does not exist, a file has
       parts after it, no permission): the part is kept as text and the walk goes on, so a later ``..``
       comes back from it.

    Failing closed: after :data:`MAX_STEPS` calls of ``lstat``, or at a link on a proc file system (its
    text is not where the kernel goes: ``/proc/<pid>/root``, ``/proc/self/fd/<n>``), the walk stops and
    names a marked drive (``Marked.assumed``) as if the path led onto it.

    What it guarantees: no part on a marked drive is looked at; without a loop, the walked path is what
    ``os.path.realpath`` gives on Python 3.11 and 3.13 (the walk takes its steps); and the kernel, resolving
    ``path``, takes only steps this walk took (it stops at the first part that fails, and at a loop goes
    round the same links again until it gives up with ``ELOOP``). With ``drive`` None the walked path holds
    no link, except parts that did not exist when they were looked at."""
    if not path.startswith("/"):
        raise ValueError("an absolute path is required")
    if (hit := mk.test("/")) is not None:
        return Walk(hit, path)
    todo: list = path.split("/")[::-1]   # a stack: the next part is last; a tuple marks a link resolved
    cur, seen, steps, loop = "", {}, 0, False   # the walked path ("" is "/"); link -> its walked target
    while todo:
        c = todo.pop()
        if isinstance(c, tuple):
            seen[c[0]] = cur
            continue
        if c in ("", "."):
            continue
        if c == "..":
            cur = cur.rsplit("/", 1)[0]
            continue
        nxt = f"{cur}/{c}"
        if (hit := mk.test(nxt)) is not None:
            return Walk(hit, _rest(nxt, todo), loop)
        steps += 1
        if steps > MAX_STEPS:   # never reached by a real tree
            return Walk(mk.assumed(), _rest(nxt, todo), loop)
        try:
            if not stat_mod.S_ISLNK(os.lstat(nxt).st_mode):
                cur = nxt
                continue
        except (OSError, ValueError):
            cur = nxt
            continue
        if nxt in seen:
            if seen[nxt] is not None:
                cur = seen[nxt]
            else:
                cur, loop = nxt, True
            continue
        if mk.magic and _on(nxt, mk.magic):
            return Walk(mk.assumed(), _rest(nxt, todo), loop)
        try:
            target = os.readlink(nxt)
        except (OSError, ValueError):
            cur = nxt
            continue
        if target.startswith("/"):
            cur = ""
        seen[nxt] = None
        todo.append((nxt,))
        todo.extend(target.split("/")[::-1])
    return Walk(None, cur or "/", loop)


def reach(path: str, mk: Marked) -> tuple[str | None, str]:
    """``(the marked drive the absolute path leads onto, or None; the walked path)`` (:func:`walk`), failing
    closed for the routes: a path whose walk met a loop names a drive too (``Marked.assumed``), and so does
    a path with a ``..`` part whose ``normpath`` form leads onto one or meets a loop (``link/..`` is the
    link's folder there). Such a path is then handled in that drive's pool, as before but bounded."""
    w = walk(path, mk)
    if w.drive is None and w.loop:
        return mk.assumed(), w.real
    if w.drive is None and ".." in path.split("/"):
        n = walk(os.path.normpath(path), mk)
        if n.drive is not None or n.loop:
            return n.drive or mk.assumed(), w.real
    return w.drive, w.real


def drive_of(*paths: str) -> str | None:
    """The marked drive the first of the absolute ``paths`` that leads onto one reaches (:func:`reach`), else
    ``None``."""
    mk = marked()
    if mk is None:
        return None
    for p in paths:
        if (hit := reach(p, mk)[0]) is not None:
            return hit
    return None


def _pool_drive() -> str | None:
    t = threading.current_thread()
    return t.pool.drive if isinstance(t, _Worker) else None


def realpath(path: str) -> str:
    """Where ``path`` leads, for the code that would call ``os.path.realpath``: with no drive marked,
    ``os.path.realpath`` itself (as before); else :func:`reach`'s walked path, which is realpath's answer
    for any path without a loop, and never touches a marked drive. Only in a drive's own pool, for a path
    that leads onto that drive, ``os.path.realpath`` is called (it may wait there, under the pool's bound);
    in one drive's pool, a path onto another marked drive is resolved in that drive's pool, or
    :class:`NoAnswer` for it."""
    mk = marked()
    if mk is None:
        return os.path.realpath(path)
    if not path.startswith("/"):
        path = os.path.join(os.getcwd(), path)
    d, real = reach(path, mk)
    if d is not None and d == _pool_drive():
        return os.path.realpath(path)
    if d is not None and _pool_drive() is not None:
        # in another marked drive's pool (a rename from one drive onto another): resolved in its own pool,
        # under its limit, never left as text a check (D49) could read wrong
        fut = submit(d, os.path.realpath, path)
        if fut is None:
            raise NoAnswer(d)
        try:
            return fut.result(timeout=LIMIT)
        except concurrent.futures.TimeoutError:
            raise NoAnswer(d) from None
    return real


# --- git: where a git started in a working tree may go ------------------------------------------

GIT_READ_MAX = 65536   # bytes read of a git file (.git, commondir, alternates, config) at most


def _read_small(path: str, mk: Marked) -> tuple[str | None, str | None]:
    """``(drive, None)`` when ``path`` leads onto a marked drive, else ``(None, its text or None)``: the
    file is opened by its walked path (no link left to follow), at most :data:`GIT_READ_MAX` bytes."""
    d, real = reach(path, mk)
    if d is not None:
        return d, None
    try:
        fd = os.open(real, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None, None
    try:
        if not stat_mod.S_ISREG(os.fstat(fd).st_mode):
            return None, None
        return None, os.read(fd, GIT_READ_MAX).decode("utf-8", "replace")
    except OSError:
        return None, None
    finally:
        os.close(fd)


def _tree(path: str, mk: Marked) -> tuple[str | None, str]:
    """A folder git reads as a whole: ``(drive, walked path)``; a drive mounted anywhere below counts."""
    d, real = reach(path, mk)
    return d or mk.below(real), real


def git_drive(worktree: str) -> str | None:
    """The marked drive a git started in the folder ``worktree`` could touch, found without touching it,
    or ``None``. Looked at: the working tree (its path, and a marked drive mounted anywhere below it);
    ``.git`` (a link, or a ``gitdir:`` file, and the folder it names, with a drive mounted below it); that
    folder's ``commondir`` and ``objects/info/alternates``; every value in its ``config`` (as a path, and
    any text in it naming a marked drive); a link anywhere in those folders (:func:`_links_in`). What git
    reads beyond these (the user's own config, an included file's contents, a submodule's own repository,
    a git folder past :data:`GIT_SCAN_MAX` entries) is covered by ``projects.git``'s bounded wait only."""
    mk = marked()
    if mk is None:
        return None
    if not worktree.startswith("/"):
        worktree = os.path.join(os.getcwd(), worktree)
    d, wt = _tree(worktree, mk)
    if d is not None:
        return d
    dot = f"{wt.rstrip('/')}/.git"
    d, gd = _tree(dot, mk)
    if d is not None:
        return d
    d, text = _read_small(dot, mk)
    if d is not None:
        return d
    if text is not None:   # a file: "gitdir: <folder>", relative to the folder that holds it
        line = text.split("\n", 1)[0].strip()
        if not line.startswith("gitdir:"):
            return None
        d, gd = _tree(os.path.join(wt, line[len("gitdir:"):].strip()), mk)
        if d is not None:
            return d
    dirs = [gd]
    d, common = _read_small(f"{gd}/commondir", mk)
    if d is not None:
        return d
    if common and common.strip():
        d, cd = _tree(os.path.join(gd, common.strip().split("\n", 1)[0]), mk)
        if d is not None:
            return d
        dirs.append(cd)
    for g in dirs:
        d, alt = _read_small(f"{g}/objects/info/alternates", mk)
        if d is not None:
            return d
        for line in (alt or "").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                if (d := _tree(os.path.join(f"{g}/objects", line), mk)[0]) is not None:
                    return d
        d, conf = _read_small(f"{g}/config", mk)
        if d is not None:
            return d
        for v in _config_values(conf or ""):
            for root, m in mk.roots:   # named anywhere in the value (a command, a list)
                if root != "/" and (root in v or m in v):
                    return m
            v = os.path.expanduser(v)
            for p in ([v] if v.startswith("/") else [os.path.join(wt, v), os.path.join(g, v)]):
                if (d := _tree(p, mk)[0]) is not None:
                    return d
        if (d := _links_in(g, mk)) is not None:
            return d
    return None


def _config_values(text: str) -> list[str]:
    """Every value of a git config file, whatever its key or section: as git reads it (quoted parts joined,
    escapes, a comment after it, a continued line), and, to fail closed, the raw text after the ``=``."""
    out: list[str] = []
    for line in text.replace("\\\r\n", "").replace("\\\n", "").splitlines():
        _k, eq, raw = line.partition("=")
        if not eq:
            continue
        v: list[str] = []
        quoted, i = False, 0
        while i < len(raw):
            ch = raw[i]
            if ch == '"':
                quoted = not quoted
            elif ch == "\\" and i + 1 < len(raw):
                i += 1
                v.append({"n": "\n", "t": "\t", "b": "\b"}.get(raw[i], raw[i]))
            elif ch in ";#" and not quoted:
                break
            else:
                v.append(ch)
            i += 1
        out += [s for s in (raw.strip(), "".join(v).strip()) if s]
    return out


GIT_SCAN_MAX = 20_000   # entries of a git folder looked at for links at most; past it the bounded wait covers it


def _links_in(gdir: str, mk: Marked) -> str | None:
    """The marked drive a link inside the git folder ``gdir`` leads onto (``HEAD``, ``index``, ``refs`` or a
    ref, any file or folder of it; loose object folders by their own entry only), or ``None``. The folder
    is listed, never followed through a link."""
    todo, seen = [gdir], 0
    while todo:
        cur = todo.pop()
        loose = os.path.basename(cur) == "objects"
        try:
            it = os.scandir(cur)
        except OSError:
            continue
        with it:
            for de in it:
                seen += 1
                if seen > GIT_SCAN_MAX:
                    return None
                try:
                    if de.is_symlink():
                        if (d := _tree(de.path, mk)[0]) is not None:
                            return d
                    elif de.is_dir(follow_symlinks=False) and not (loose and len(de.name) == 2):
                        todo.append(de.path)
                except OSError:
                    continue
    return None


# --- the pools ------------------------------------------------------------------------------

class _Worker(threading.Thread):
    def __init__(self, pool: "DrivePool", n: int) -> None:
        super().__init__(name=f"panescope-slow-{n}", daemon=True)
        self.pool, self.jobs, self.since = pool, queue.SimpleQueue(), None

    def run(self) -> None:
        pool = self.pool
        while True:
            try:
                job = self.jobs.get(timeout=IDLE)
            except queue.Empty:
                with pool.lock:
                    if self in pool.idle:
                        pool.idle.remove(self)
                        pool.count -= 1
                        return
                continue   # handed a job just now
            while job is not None:
                try:
                    job()
                except BaseException as e:   # a job's own errors go to its future; this is a "later" one
                    log.warning("a call on the slow drive %s failed: %s", pool.drive, e)
                with pool.lock:
                    job = pool.left.pop(0) if pool.left else None
                    self.since = time.monotonic() if job is not None else None
                    if job is None:
                        pool.busy.discard(self)
                        pool.idle.append(self)


class DrivePool:
    """The threads of one marked drive: at most ``workers``, no queue (a call waits for a free thread)."""

    def __init__(self, drive: str, workers: int = WORKERS) -> None:
        self.drive, self.workers = drive, workers
        self.lock = threading.Lock()
        self.idle: list[_Worker] = []
        self.busy: set[_Worker] = set()
        self.left: list[Callable[[], Any]] = []   # "later" jobs: run by the next thread that is free
        self.count = self._n = 0

    def _take(self) -> _Worker | None:   # under the lock
        if self.idle:
            w = self.idle.pop()
        elif self.count < self.workers:
            self.count += 1
            self._n += 1
            w = _Worker(self, self._n)
            w.start()
        else:
            return None
        w.since = time.monotonic()
        self.busy.add(w)
        return w

    def submit(self, fn: Callable[..., Any], *args: Any, **kw: Any) -> concurrent.futures.Future | None:
        """Start ``fn`` on a free thread; its future, or ``None`` when every thread is busy."""
        with self.lock:
            w = self._take()
        if w is None:
            return None
        fut: concurrent.futures.Future = concurrent.futures.Future()
        fut.set_running_or_notify_cancel()
        fut.since, fut.drive = time.monotonic(), self.drive   # for callers deciding whether to wait (``young``)

        def job() -> None:
            try:
                r = fn(*args, **kw)
            except BaseException as e:
                fut.set_exception(e)
            else:
                fut.set_result(r)
        w.jobs.put(job)
        return fut

    def later(self, fn: Callable[..., Any], *args: Any) -> None:
        """Run ``fn`` on this drive's next free thread, never waited for (closing a file the caller gave up)."""
        with self.lock:
            self.left.append(partial(fn, *args))
            w = self._take()
        if w is not None:
            w.jobs.put(lambda: None)   # the thread then takes the "later" jobs

    def stuck(self) -> bool:
        """Every thread busy and one of them past the limit: the drive does not answer."""
        now = time.monotonic()
        with self.lock:
            return self.count >= self.workers and not self.idle and any(
                w.since is not None and now - w.since >= LIMIT for w in self.busy)


_pools_lock = threading.Lock()
_pools: dict[str, DrivePool] = {}


def pool_for(drive: str) -> DrivePool:
    with _pools_lock:
        p = _pools.get(drive)
        if p is None:
            p = _pools[drive] = DrivePool(drive)
        return p


def submit(drive: str, fn: Callable[..., Any], *args: Any, **kw: Any) -> concurrent.futures.Future | None:
    """:meth:`DrivePool.submit` on ``drive``'s pool, for callers that are threads themselves."""
    return pool_for(drive).submit(fn, *args, **kw)


def later(drive: str, fn: Callable[..., Any], *args: Any) -> None:
    pool_for(drive).later(fn, *args)


def close(fd: int, drive: str | None) -> None:
    """Close ``fd``: at once when it is not on a marked drive, else in that drive's pool (a close on a network
    drive that does not answer can wait)."""
    if drive is None:
        os.close(fd)
    else:
        later(drive, os.close, fd)


def young(futs: list[concurrent.futures.Future]) -> tuple[list[concurrent.futures.Future], float]:
    """Of the pool calls ``futs``, those worth waiting for: started less than :data:`LIMIT` ago on a drive whose
    pool is not stuck; with the seconds until the newest of them has had its limit (0 when none is left)."""
    now = time.monotonic()
    out = [f for f in futs if hasattr(f, "since") and now - f.since < LIMIT and not pool_for(f.drive).stuck()]
    return out, (LIMIT - (now - max(f.since for f in out))) if out else 0.0


async def wait_all(futs: list[concurrent.futures.Future], timeout: float) -> None:
    """Wait on the event loop, at most ``timeout`` seconds, for the pool calls ``futs`` to end."""
    loop = asyncio.get_running_loop()
    done = asyncio.Event()
    left = [len(futs)]

    def one(_f: concurrent.futures.Future) -> None:
        def count() -> None:
            left[0] -= 1
            if left[0] <= 0:
                done.set()
        try:
            loop.call_soon_threadsafe(count)
        except RuntimeError:   # the loop has ended
            pass
    for f in futs:
        f.add_done_callback(one)
    if futs:
        await wait_event(done, timeout)


async def run(drive: str, fn: Callable[..., Any], *args: Any, limit: float | None = None,
              discard: Callable[[Any], Any] | None = None, **kw: Any) -> Any:
    """``fn(*args, **kw)`` in ``drive``'s pool; its result, or :class:`NoAnswer` once ``limit`` (default
    :data:`LIMIT`) seconds have passed, the wait for a free thread included. When the caller gives up (the
    limit, or a cancel), a result that comes later is passed to ``discard`` in the same pool."""
    pool = pool_for(drive)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (LIMIT if limit is None else limit)
    while (cf := pool.submit(fn, *args, **kw)) is None:
        if pool.stuck() or loop.time() >= deadline:
            raise NoAnswer(drive)
        await asyncio.sleep(SLOT_POLL)
    done = asyncio.Event()

    def wake(_f: concurrent.futures.Future) -> None:
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:   # the loop has ended
            pass
    cf.add_done_callback(wake)
    try:
        if not await wait_event(done, max(0.0, deadline - loop.time())):
            log.info("the slow drive %s did not answer within the limit", drive)
            raise NoAnswer(drive)
    except BaseException:
        if discard is not None:
            cf.add_done_callback(lambda f: f.exception() is None and pool.later(discard, f.result()))
        raise
    return cf.result()
