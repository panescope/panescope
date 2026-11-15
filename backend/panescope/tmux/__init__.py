"""tmux sessions cockpit: model + control mode + events hub, one per watched server.

``TmuxService`` wires the model and the hub together for one server. ``routers/sessions.py`` starts/stops the
registry (and with it the default server's service, ``get_service(app)``) in its (merged) lifespan; every server's
model feeds the registry's one hub (``tmux/hub.py``), which ``/ws/events`` serves.

``Registry`` (``get_registry(app)``) knows every server of the user (``servers.discover``, every
``SCAN_EVERY`` seconds; nothing is sent to a server for that) and keeps one ``TmuxService`` per server:
the default server's always, any other only while some browser has picked it, and until
``IDLE_STOP`` seconds after the last one left. So a server nobody looks at has no client of ours.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Awaitable, Callable, Hashable

from . import cli, servers
from . import hub as hub_mod
from .hub import Hub
from .model import TmuxModel

log = logging.getLogger("panescope.tmux")


class TmuxService:
    """One server's watcher: its model (and control clients), feeding ``hub`` through the server's view.

    Without ``hub`` it makes and runs a hub of its own (one server, as before); a registry passes its shared
    hub, which the default server's service runs."""

    def __init__(self, server: cli.Server | None = None, *, hub: Hub | None = None,
                 name: str | None = None) -> None:
        self.server = server   # None: the default server; else the registry's ServerInfo.ref
        self.name = name or (server.name if server is not None else servers.default_name())
        self._owns_hub = hub is None
        self.hub = hub if hub is not None else Hub(default=self.name if server is None else None)
        self.model = TmuxModel(self.hub.view(self.name), server=server)
        if server is None:
            self._attach()   # the default server's sessions are served before its loops run (tests, startup)
        self._tasks: list[asyncio.Task] = []

    def _attach(self) -> None:
        self.hub.attach(self.name, self.model.snapshot, self.server)

    @property
    def running(self) -> bool:
        return any(not t.done() for t in self._tasks)

    async def start(self) -> None:
        if self.running:
            return
        self._attach()
        self._tasks = [asyncio.create_task(self.model.run(), name="tmux-model")]
        if self._owns_hub:
            self._tasks.append(asyncio.create_task(self.hub.run(), name="tmux-hub"))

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
        if self.server is not None:
            self.hub.detach(self.name)

    async def ensure_fresh(self, max_age: float = 2.5) -> None:
        """For requests served without the background loops (tests, early startup)."""
        if not self.running or time.monotonic() - self.model.refreshed_at > max_age:
            await self.model.refresh()


class NotWatchable(LookupError):
    """The name is not a listed, not hidden, watchable server. The message never repeats the name."""


class Registry:
    SCAN_EVERY = 5.0
    IDLE_STOP = 60.0
    RESCAN_AFTER = 1.0

    def __init__(self, default: TmuxService, *, clock: Callable[[], float] = time.monotonic,
                 probe: servers.Probe | None = None,
                 service_factory: Callable[[cli.Server], TmuxService] | None = None) -> None:
        self.default = default
        self.hub = default.hub          # one hub for every server (the default service runs it)
        self.hub.picker = self
        self._clock = clock
        self._probe = probe or servers.PROBE
        self._factory = service_factory or (lambda ref: TmuxService(ref, hub=self.hub))
        self._infos: list[servers.ServerInfo] = []
        self._services: dict[str, TmuxService] = {}      # name -> watcher of a non-default server
        self._picks: dict[str, set[Hashable]] = {}       # name -> who picked it
        self._idle_since: dict[str, float] = {}          # name -> when the last pick left
        self._lock = asyncio.Lock()
        # awaited when a non-default server's watcher starts (the terminal bridge's gc and restore, D23)
        self.on_start: list[Callable[[cli.Server], Awaitable[None]]] = []
        self._task: asyncio.Task | None = None
        self.scanned_at = 0.0
        self._rescanned_at = float("-inf")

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

    async def find(self, name: str) -> servers.ServerInfo | None:
        """``lookup``, and when the name is not listed, one fresh scan first (at most every RESCAN_AFTER seconds,
        so unknown names cannot make it scan in a loop): a server started a moment ago is found at once."""
        info = self.lookup(name)
        if info is None and self._clock() - self._rescanned_at >= self.RESCAN_AFTER:
            self._rescanned_at = self._clock()
            try:
                await self.scan()
            except Exception:
                log.exception("tmux server scan failed")
            info = self.lookup(name)
        return info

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
            if [i.api() for i in infos] != [i.api() for i in self._infos]:
                self.hub.publish_snapshot(hub_mod.ALL)   # every browser gets the new list of servers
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
        for hook in list(self.on_start):
            try:
                await hook(info.ref)
            except Exception:
                log.exception("tmux server %s: a start hook failed", info.name)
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
        try:
            await self.scan()   # the first list of servers is there for the first browser
        except Exception:
            log.exception("tmux server scan failed")
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="tmux-servers")

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.SCAN_EVERY)
            try:
                await self.scan()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("tmux server scan failed")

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


def watched_models(app) -> list[tuple[str | None, object]]:
    """[(server, TmuxModel)] of every running watcher: the default server's first (server None), then each
    other server's by name. Without a registry: the default model only.

    Read from another thread: the registry's dict of watchers changes on the event loop, so a copy that races
    a change is taken again (a few tries, then the default model alone)."""
    svc = getattr(app.state, "tmux", None)
    out: list[tuple[str | None, object]] = [(None, getattr(svc, "model", None))]
    reg = getattr(app.state, "tmux_servers", None)
    others = getattr(reg, "_services", None)
    if others:
        for _ in range(3):
            try:
                items = list(others.items())
                break
            except RuntimeError:   # changed size during the copy
                continue
        else:
            items = []
        out += [(name, getattr(s, "model", None)) for name, s in sorted(items, key=lambda kv: kv[0])]
    return [(name, m) for name, m in out if m is not None]
