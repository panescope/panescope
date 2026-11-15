"""tmux sessions cockpit: model + control mode + events hub, one per watched server.

``TmuxService`` wires the model and the hub together for one server; ``routers/sessions.py``
starts/stops the default one in its (merged) lifespan and reaches it via ``get_service(app)``.

``Registry`` (``get_registry(app)``) knows every server of the user (``servers.discover``, every
``SCAN_EVERY`` seconds; nothing is sent to a server for that) and keeps one ``TmuxService`` per server:
the default server's always, any other only while some browser has picked it, and until
``IDLE_STOP`` seconds after the last one left. So a server nobody looks at has no client of ours.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Hashable

from . import cli, servers
from .hub import Hub
from .model import TmuxModel

log = logging.getLogger("panescope.tmux")


class TmuxService:
    def __init__(self, server: cli.Server | None = None) -> None:
        self.server = server   # None: the default server
        self.hub = Hub()
        self.model = TmuxModel(self.hub, server=server)
        self.hub._snapshot = self.model.snapshot
        self._tasks: list[asyncio.Task] = []

    @property
    def running(self) -> bool:
        return any(not t.done() for t in self._tasks)

    async def start(self) -> None:
        if self.running:
            return
        self._tasks = [asyncio.create_task(self.model.run(), name="tmux-model"),
                       asyncio.create_task(self.hub.run(), name="tmux-hub")]

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.model.control.stop()  # kill control clients even if the model task died early

    async def ensure_fresh(self, max_age: float = 2.5) -> None:
        """For requests served without the background loops (tests, early startup)."""
        if not self.running or time.monotonic() - self.model.refreshed_at > max_age:
            await self.model.refresh()


class NotWatchable(LookupError):
    """The name is not a listed, not hidden, watchable server. The message never repeats the name."""


class Registry:
    SCAN_EVERY = 5.0
    IDLE_STOP = 60.0

    def __init__(self, default: TmuxService, *, clock: Callable[[], float] = time.monotonic,
                 probe: servers.Probe | None = None,
                 service_factory: Callable[[cli.Server], TmuxService] = TmuxService) -> None:
        self.default = default
        self._clock = clock
        self._probe = probe or servers.PROBE
        self._factory = service_factory
        self._infos: list[servers.ServerInfo] = []
        self._services: dict[str, TmuxService] = {}      # name -> watcher of a non-default server
        self._picks: dict[str, set[Hashable]] = {}       # name -> who picked it
        self._idle_since: dict[str, float] = {}          # name -> when the last pick left
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self.scanned_at = 0.0

    # -- what is known --
    @property
    def default_name(self) -> str:
        return servers.default_name()

    def servers(self) -> list[dict]:
        """Every server found: name, default, running, version, watchable, reason; the default first."""
        return [i.api() for i in self._infos]

    def lookup(self, name: str | None) -> servers.ServerInfo | None:
        """A listed server by name (None or the default's name: the default). Hidden ones are never listed."""
        if name is None:
            name = self.default_name
        for i in self._infos:
            if i.name == name:
                return i
        return None

    def service(self, name: str | None) -> TmuxService | None:
        """The running watcher of a server; the default's always."""
        if name is None or name == self.default_name:
            return self.default
        return self._services.get(name)

    def watched(self) -> dict[str, TmuxService]:
        """Name -> watcher, for every server watched now (the default first)."""
        return {self.default_name: self.default, **self._services}

    # -- discovery --
    async def scan(self) -> None:
        """Re-list the servers (nothing sent to any), then start, keep or stop the watchers to match."""
        infos = await asyncio.to_thread(servers.discover, self._probe)
        async with self._lock:
            self._infos = infos
            self.scanned_at = self._clock()
            await self._reconcile()

    async def _reconcile(self) -> None:
        now = self._clock()
        for name in list(self._services):
            info = self.lookup(name)
            gone = info is None or not info.watchable or info.default
            idle = not self._picks.get(name) and now - self._idle_since.get(name, now) >= self.IDLE_STOP
            if gone or idle:
                await self._stop(name, "gone or not watchable" if gone else "nobody picked it")
        for name, who in self._picks.items():
            if who and name not in self._services:
                info = self.lookup(name)
                if info is not None and info.watchable and not info.default:
                    await self._start(info)

    async def _start(self, info: servers.ServerInfo) -> TmuxService:
        svc = self._factory(info.ref)
        self._services[info.name] = svc
        log.info("tmux server %s: watching (tmux %s)", info.name, info.version)
        await svc.start()
        return svc

    async def _stop(self, name: str, why: str) -> None:
        svc = self._services.pop(name, None)
        if svc is not None:
            log.info("tmux server %s: not watched any more (%s)", name, why)
            await svc.stop()

    # -- picks --
    async def pick(self, name: str | None, who: Hashable) -> TmuxService:
        """``who`` (a browser connection) looks at ``name``: start its watcher if needed. NotWatchable when the
        name is not listed, hidden, or fails the version check now."""
        if name is None or name == self.default_name:
            return self.default
        async with self._lock:
            info = self.lookup(name)
            if info is None or info.default:
                raise NotWatchable("no such server")
            verdict = await asyncio.to_thread(self._probe.check, info.path)
            if not verdict.ok:
                raise NotWatchable("server not watchable")
            self._picks.setdefault(name, set()).add(who)
            self._idle_since.pop(name, None)
            svc = self._services.get(name)
            if svc is None:
                svc = await self._start(info)
            return svc

    def unpick(self, name: str | None, who: Hashable) -> None:
        """``who`` stopped looking at ``name``; the watcher stops IDLE_STOP seconds after the last one left."""
        if name is None or name == self.default_name:
            return
        who_set = self._picks.get(name)
        if who_set is None:
            return
        who_set.discard(who)
        if not who_set:
            del self._picks[name]
            self._idle_since[name] = self._clock()

    def unpick_all(self, who: Hashable) -> None:
        for name in [n for n, s in self._picks.items() if who in s]:
            self.unpick(name, who)

    async def reap(self) -> None:
        """Stop the watchers nobody picked for IDLE_STOP seconds (also part of every scan)."""
        async with self._lock:
            await self._reconcile()

    # -- lifecycle --
    async def start(self) -> None:
        """Start the default watcher (as before) and the scan loop."""
        await self.default.start()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="tmux-servers")

    async def _loop(self) -> None:
        while True:
            try:
                await self.scan()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("tmux server scan failed")
            await asyncio.sleep(self.SCAN_EVERY)

    async def stop(self) -> None:
        t, self._task = self._task, None
        if t is not None:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        async with self._lock:
            for name in list(self._services):
                await self._stop(name, "shutting down")
        await self.default.stop()


def get_service(app) -> TmuxService:
    svc = getattr(app.state, "tmux", None)
    if svc is None:
        svc = app.state.tmux = TmuxService()
    return svc


def get_registry(app) -> Registry:
    reg = getattr(app.state, "tmux_servers", None)
    if reg is None:
        reg = app.state.tmux_servers = Registry(get_service(app))
    return reg
