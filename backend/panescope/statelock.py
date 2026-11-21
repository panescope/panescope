"""One server per state directory.

Two servers on one resolved state directory share its sqlite files and its tmux tag, so each start would collect
the other's terminal sessions and restore its pinned windows. A server takes an exclusive ``flock`` on
``<state>/instance.lock`` before anything else starts (``guard``: before the first lifespan) and holds it while it
runs; a second server on the same directory refuses to start with one line naming the holder's pid, and a state
directory that cannot be created or written refuses with one line naming it and the system's reason.

The kernel drops a ``flock`` when its holder exits, however it exits, so a crash leaves no stale lock and a
restart (``systemctl restart``, the deploy's restart) starts once the old process is gone. Within one process
the lock is counted, so several apps in one process (tests) share it. CLI commands never take it: they do not
serve.
"""
from __future__ import annotations

import fcntl
import logging
import os
from pathlib import Path

from . import config

log = logging.getLogger("panescope")

LOCK_FILE = "instance.lock"

_HELD: dict[str, tuple[int, int]] = {}   # resolved path -> (fd, count)


class StateLockError(RuntimeError):
    """The server cannot take its state directory; the message is the one line it prints."""


class StateDirInUse(StateLockError):
    pass


class StateDirUnusable(StateLockError):
    pass


class StateLockNotTaken(StateLockError):
    pass


def _path(state: Path | None) -> Path:
    d = Path(os.path.expanduser(str(state if state is not None else config.state_dir())))
    return d.resolve() / LOCK_FILE


def acquire(state: Path | None = None) -> Path:
    """Take the lock (or count one more holder in this process). Raises ``StateDirInUse`` or
    ``StateDirUnusable``."""
    p = _path(state)
    key = str(p)
    if key in _HELD:
        fd, n = _HELD[key]
        _HELD[key] = (fd, n + 1)
        return p
    try:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(p, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as e:
        raise StateDirUnusable(f"refused: the state directory {p.parent} cannot be used "
                               f"({e.strerror or e}); set [paths] state_dir to a directory this user "
                               f"can write") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            holder = os.pread(fd, 32, 0).decode(errors="replace").strip() or "?"
        finally:
            os.close(fd)
        raise StateDirInUse(f"refused: another Panescope server (pid {holder}) uses the state directory "
                            f"{p.parent}; give this one its own [paths] state_dir") from None
    except OSError:
        os.close(fd)
        raise
    os.ftruncate(fd, 0)
    os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
    _HELD[key] = (fd, 1)
    return p


def release(p: Path) -> None:
    key = str(p)
    if key not in _HELD:
        return
    fd, n = _HELD[key]
    if n > 1:
        _HELD[key] = (fd, n - 1)
        return
    del _HELD[key]
    os.close(fd)   # drops the flock; the file stays (removing it would race a new holder)


def require_held(state: Path | None = None) -> None:
    """Raise unless this process holds the lock. ``guard`` relies on the framework calling ``router.lifespan``;
    should a later framework release start the app another way, the start fails here instead of running
    unguarded."""
    if str(_path(state)) not in _HELD:
        raise StateLockNotTaken("refused: the state directory lock was not taken before the start "
                                "(the web framework no longer calls the guard); this server will not run unguarded")


def held_router():
    """A router whose lifespan is ``require_held``; included first, it runs before every other router's start."""
    from contextlib import asynccontextmanager

    from fastapi import APIRouter

    @asynccontextmanager
    async def lifespan(_app):
        require_held()
        yield

    return APIRouter(lifespan=lifespan)


class QuietRefusal:
    """Wraps the router's ASGI app (not a user middleware: the gate stays the only one): a ``StateLockError`` that
    fails the start prints as its one line, not as the traceback the router's lifespan handler puts into
    ``lifespan.startup.failed``. It only changes what is printed: the start fails either way. Only the start is
    quieted: once ``lifespan.startup.complete`` went out, a lock error passes through as the router reports it.
    Any other failure passes through unchanged."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "lifespan":
            await self.app(scope, receive, send)
            return
        held: list[dict] = []
        started = False

        async def hold(message) -> None:
            nonlocal started
            if message.get("type") == "lifespan.startup.failed":
                held.append(message)          # sent below, once we know why it failed
            else:
                started = started or message.get("type") == "lifespan.startup.complete"
                await send(message)
        try:
            await self.app(scope, receive, hold)
        except StateLockError as e:
            if started:                       # not a refusal to start: shown as the router shows it
                raise
            log.error("%s", e)
            await send({"type": "lifespan.startup.failed", "message": ""})
            return
        except BaseException:
            for m in held:
                await send(m)
            raise
        for m in held:
            await send(m)


def guard(router) -> None:
    """Wrap ``router.lifespan`` (the ASGI lifespan handler of the app's router) so the lock is taken before any
    lifespan of the app starts and dropped after the last one ends. A refusal is logged as one line and answered
    with ``lifespan.startup.failed`` without a message: the router's own handler would send a traceback, which
    the server prints."""
    inner = router.lifespan

    async def lifespan(scope, receive, send) -> None:
        first = await receive()                  # lifespan.startup
        try:
            p = acquire()
        except StateLockError as e:
            log.error("%s", e)
            await send({"type": "lifespan.startup.failed", "message": ""})
            return
        pending = [first]

        async def replay():
            return pending.pop() if pending else await receive()
        try:
            await inner(scope, replay, send)
        finally:
            release(p)

    router.lifespan = lifespan
