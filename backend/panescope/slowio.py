"""Calls that may touch a drive marked as slow (``[storage] slow``) run here, never in the shared thread pool or
on the event loop.

Whether a path leads onto a marked drive is decided first, by :func:`reach`: the path's text and the mount
table say whether a part of it lies on a marked drive (``storage.mounts.slow_test``), and the parts that do
not are walked as ``os.path.realpath`` would (``lstat``, ``readlink``; the kernel's walk is a part of it), so
a symbolic link from elsewhere into the drive is found without touching the drive itself. A path that does
not lead there is handled as before (the rule: :func:`reach`).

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

    def below(self, path: str) -> str | None:
        """A marked drive entered at or below the real path ``path`` (a walk of the tree there reaches it)."""
        base = path.rstrip("/")
        for root, m in self.roots:
            if base == "" or root == base or root.startswith(base + "/"):
                return m
        return None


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
    mk = Marked(mounts.slow_test(slow, text), tuple(mounts.slow_roots(slow, text)))
    with _test_lock:
        _test_cache = (key, now + TEST_TTL, mk)
    return mk


def _rest(path: str, todo: list) -> str:
    return "/".join([path, *(c for c in reversed(todo) if isinstance(c, str) and c)])


def _walk(path: str, mk: Marked) -> tuple[str | None, str]:
    """``reach``'s walk of one form of ``path``: the steps of ``os.path.realpath`` (not strict), with the
    marked drives looked for by text before each ``lstat``."""
    todo: list = path.split("/")[::-1]   # a stack: the next part is last; a tuple marks a link resolved
    cur, seen, steps = "", {}, 0         # the walked path so far ("" is "/"); link -> its walked target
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
            return hit, _rest(nxt, todo)
        steps += 1
        if steps > MAX_STEPS:   # never reached by a real tree; a drive is named so that nothing goes unguarded
            return (mk.roots[0][1] if mk.roots else None), _rest(nxt, todo)
        try:
            if not stat_mod.S_ISLNK(os.lstat(nxt).st_mode):
                cur = nxt
                continue
            if nxt in seen:   # resolved before: its target; still being resolved: a loop, kept as text
                cur = seen[nxt] if seen[nxt] is not None else nxt
                continue
            target = os.readlink(nxt)
        except (OSError, ValueError):   # a part that does not exist (or cannot be read): kept as text
            cur = nxt
            continue
        if target.startswith("/"):
            cur = ""
        seen[nxt] = None
        todo.append((nxt,))
        todo.extend(target.split("/")[::-1])
    return None, cur or "/"


def reach(path: str, mk: Marked) -> tuple[str | None, str]:
    """Where the absolute ``path`` leads, every symbolic link followed, without touching a marked drive:
    ``(the marked mount path the walk enters, or None; the path walked)``. The walked path is
    ``os.path.realpath(path)`` when no drive is entered; else real up to the drive, the rest as given.

    The rule: when the answer is ``None``, none of these touches a marked drive for ``path``: a kernel call
    (``open``, ``stat``, ``lstat``, ``scandir``, ``is_dir``, ``exists``, ...), ``os.path.realpath`` and
    ``Path.resolve`` (strict or not), and the same after text handling (``os.path.normpath``,
    ``os.path.abspath``). For that the walk takes realpath's steps, which hold the kernel's: a part that does
    not exist, a file with parts after it and a link loop are kept as text and the walk goes on (realpath
    goes on there; the kernel stops); and a path with a ``..`` part is walked a second time in its
    ``normpath`` form (``link/..`` is the link's folder there, the target's parent for the kernel)."""
    if not path.startswith("/"):
        raise ValueError("an absolute path is required")
    if (hit := mk.test("/")) is not None:
        return hit, path
    got = _walk(path, mk)
    if got[0] is None and ".." in path.split("/"):
        if (hit := _walk(os.path.normpath(path), mk)[0]) is not None:
            return hit, got[1]
    return got


def drive_of(*paths: str) -> str | None:
    """The marked drive the first of the absolute ``paths`` that leads onto one reaches, else ``None``."""
    mk = marked()
    if mk is None:
        return None
    for p in paths:
        if (hit := reach(p, mk)[0]) is not None:
            return hit
    return None


def realpath(path: str) -> str:
    """``os.path.realpath(path)``, except that an absolute ``path`` that leads onto a marked drive gives its
    walked form (``reach``: real up to the drive, the rest as given): realpath would touch the drive."""
    mk = marked()
    if mk is not None and path.startswith("/"):
        hit, walked = reach(path, mk)
        if hit is not None:
            return walked
    return os.path.realpath(path)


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
