"""``/ws/events`` hub: one for every watched tmux server.

Every watcher (one ``TmuxModel`` per server) feeds the same hub through its own ``view(name)``; panes are kept
by (server, pane), since ``%N`` repeats across servers. A pane's key is ``%N`` on the default server and
``<server>/%N`` on any other, the same form the client subscribes with.

Per connection: the servers it looks at (``{"t": "servers", "names": [...] | "all"}``; the default server
until it says otherwise), its subscribed panes, and a bounded send queue drained by its own sender task, so a
slow browser never blocks the hub or other browsers. When a queue overflows it is emptied and the connection is
resynchronised (snapshot + reset of every subscribed pane) instead of replaying the backlog. Looking at a server
other than the default one picks it in the registry (its watcher runs only while someone looks); leaving it or
closing the connection unpicks it.

Output: bytes from control mode are appended per (connection, pane) and flushed every 100 ms as base64
``output`` events. Rate cap: 256 KiB per pane per connection per 1-s window; excess is dropped and a ``reset``
(capture) follows at the end of the window (≤1 s). ``panes`` deltas are merged and sent ≤1/s. Output, resets,
deltas and control states carry ``server``; a snapshot carries ``server`` on each session and the list of every
server found (``servers``).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Protocol

from starlette.websockets import WebSocket, WebSocketDisconnect

from ..aio import wait_event
from . import cli

log = logging.getLogger("panescope.tmux.hub")

FLUSH_EVERY = 0.1
DELTA_EVERY = 1.0
PING_EVERY = 25.0
RATE_CAP = 256 * 1024
QUEUE_MAX = 256
MAX_SUBS = 256
MAX_SERVERS = 16
MAX_CLIENT_MSG = 64 * 1024
RESET_HISTORY = 200          # preview scrollback lines (D25)
PANE_ID = re.compile(r"^%\d{1,9}$")
SERVER_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ALL = "*"                    # publish_snapshot(ALL): the list of servers changed


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


class Picker(Protocol):
    """What the hub needs from the registry of servers (``tmux.Registry``)."""
    def servers(self) -> list[dict]: ...
    async def pick(self, name: str | None, who: Any) -> Any: ...
    def unpick(self, name: str | None, who: Any) -> None: ...
    def unpick_all(self, who: Any) -> None: ...


class _Source:
    def __init__(self, snapshot: Callable[[], dict], ref: cli.Server | None) -> None:
        self.snapshot = snapshot
        self.ref = ref      # what the tmux calls take (ServerInfo.ref): None for the default server
        self.control: str | None = None


class Conn:
    def __init__(self, ws: Any, clock: Callable[[], float], servers: tuple[str, ...] = ()) -> None:
        self.ws = ws
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.servers: tuple[str, ...] = servers        # the servers this browser looks at, in its order
        self.subs: set[str] = set()                    # pane keys: "%N" (default) or "<server>/%N"
        self.pending: dict[str, bytearray] = {}
        self.window: dict[str, list[float]] = {}       # pane key -> [window start, bytes in window]
        self.reset_due: dict[str, float] = {}          # pane key -> monotonic time the reset is due
        self.resync = False
        self.closed = False
        self.clock = clock
        self.dropped_bytes = 0

    def send(self, msg: str) -> bool:
        if self.closed:
            return False
        try:
            self.queue.put_nowait(msg)
            return True
        except asyncio.QueueFull:
            # slow client: forget the backlog, resynchronise on the next flush
            while not self.queue.empty():
                self.queue.get_nowait()
            self.pending.clear()
            self.resync = True
            return False


class HubView:
    """One server's side of the hub: what its ``TmuxModel`` calls (``model.HubLike``), with bare pane ids."""

    def __init__(self, hub: "Hub", server: str) -> None:
        self.hub = hub
        self.server = server

    def subscribed_panes(self) -> set[str]:
        return self.hub.subscribed_panes(self.server)

    def on_output(self, pane: str, data: bytes) -> None:
        self.hub.on_output(pane, data, self.server)

    def request_reset(self, pane: str) -> None:
        self.hub.request_reset(pane, self.server)

    def publish_snapshot(self) -> None:
        self.hub.publish_snapshot(self.server)

    def publish_delta(self, pane: str, changes: dict) -> None:
        self.hub.publish_delta(pane, changes, self.server)

    def set_control(self, state: str) -> None:
        self.hub.set_control(state, self.server)


class Hub:
    def __init__(self, *, snapshot: Callable[[], dict] | None = None,
                 capture: Callable[..., Awaitable[dict | None]] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 rate_cap: int = RATE_CAP, default: str | None = None) -> None:
        if default is None:
            from .servers import default_name
            default = default_name()
        self.default = default
        self._capture = capture or capture_reset
        self.clock = clock
        self.rate_cap = rate_cap
        self.picker: Picker | None = None     # the registry, when there is one (set by tmux.Registry)
        self.conns: set[Conn] = set()
        self._sources: dict[str, _Source] = {}
        self._by_pane: dict[str, set[Conn]] = {}
        self._deltas: dict[str, dict] = {}                 # pane key -> merged changes
        self._snapshot_pending: set[str] = set()           # servers whose structure changed, or ALL
        self._last_delta = 0.0
        self._last_ping = clock()
        self._wake = asyncio.Event()    # set when a connection arrives (the loop idles without any)
        if snapshot is not None:
            self.attach(default, snapshot, None)
            self._snapshot_pending.clear()

    # -- keys --------------------------------------------------------------------
    def key(self, pane: str, server: str | None = None) -> str:
        return pane if server is None or server == self.default else f"{server}/{pane}"

    def split(self, key: str) -> tuple[str, str]:
        """(server, pane) of a key."""
        server, sep, pane = key.rpartition("/")
        return (server, pane) if sep else (self.default, key)

    def parse(self, item: Any) -> str | None:
        """A client's pane id -> key: ``%N`` (the default server) or ``<server>/%N``; None when malformed."""
        if not isinstance(item, str) or len(item) > 80:
            return None
        server, sep, pane = item.partition("/")
        if not sep:
            return item if PANE_ID.fullmatch(item) else None
        if not SERVER_NAME.fullmatch(server) or not PANE_ID.fullmatch(pane):
            return None
        return self.key(pane, server)

    # -- sources (one per watched server) -------------------------------------------
    def attach(self, server: str, snapshot: Callable[[], dict], ref: cli.Server | None) -> HubView:
        """A watcher starts feeding the hub. ``ref`` is the registry's ``ServerInfo.ref`` (None: the default)."""
        self._sources[server] = _Source(snapshot, ref)
        self.publish_snapshot(server)
        return HubView(self, server)

    def detach(self, server: str) -> None:
        if self._sources.pop(server, None) is not None:
            for k in [k for k in self._deltas if self.split(k)[0] == server]:
                del self._deltas[k]
            self.publish_snapshot(server)

    def view(self, server: str | None = None) -> HubView:
        return HubView(self, server or self.default)

    # -- model -> hub ------------------------------------------------------------
    def subscribed_panes(self, server: str | None = None) -> set[str]:
        server = server or self.default
        return {p for s, p in (self.split(k) for k in self._by_pane) if s == server}

    def on_output(self, pane: str, data: bytes, server: str | None = None) -> None:
        key = self.key(pane, server)
        conns = self._by_pane.get(key)
        if not conns or not data:
            return
        now = self.clock()
        for c in conns:
            if key in c.reset_due:
                continue  # a capture will replace this output anyway
            w = c.window.get(key)
            if w is None or now - w[0] >= 1.0:
                w = c.window[key] = [now, 0.0]
            if w[1] + len(data) > self.rate_cap:
                c.pending.pop(key, None)
                c.reset_due[key] = w[0] + 1.0
                c.dropped_bytes += len(data)
                continue
            w[1] += len(data)
            c.pending.setdefault(key, bytearray()).extend(data)

    def request_reset(self, pane: str, server: str | None = None) -> None:
        key = self.key(pane, server)
        now = self.clock()
        for c in self._by_pane.get(key, ()):
            c.reset_due[key] = min(c.reset_due.get(key, now), now)
            c.pending.pop(key, None)

    def publish_snapshot(self, server: str | None = None) -> None:
        """A server's structure changed (None: the default server; ALL: the list of servers changed)."""
        self._snapshot_pending.add(server or self.default)

    def publish_delta(self, pane: str, changes: dict, server: str | None = None) -> None:
        self._deltas.setdefault(self.key(pane, server), {}).update(changes)

    def set_control(self, state: str, server: str | None = None) -> None:
        server = server or self.default
        src = self._sources.get(server)
        if src is not None:
            src.control = state
        msg = _dumps({"t": "control", "state": state, "server": server})
        for c in list(self.conns):
            if server in c.servers:
                c.send(msg)

    def broadcast(self, msg: str) -> None:
        for c in list(self.conns):
            c.send(msg)

    # -- subscriptions -------------------------------------------------------------
    def _may(self, c: Conn, key: str) -> bool:
        server = self.split(key)[0]
        return server == self.default or server in c.servers

    def subscribe(self, c: Conn, panes: list) -> None:
        """Replace ``c``'s panes. A bare ``%N`` is the default server's; ``<server>/%N`` needs that server among
        the connection's servers. Anything else is dropped."""
        new = {k for k in (self.parse(p) for p in panes) if k is not None and self._may(c, k)}
        if len(new) > MAX_SUBS:
            new = set(sorted(new)[:MAX_SUBS])
        now = self.clock()
        for p in c.subs - new:
            s = self._by_pane.get(p)
            if s:
                s.discard(c)
                if not s:
                    del self._by_pane[p]
            c.pending.pop(p, None)
            c.reset_due.pop(p, None)
            c.window.pop(p, None)
        for p in new - c.subs:
            self._by_pane.setdefault(p, set()).add(c)
            c.reset_due[p] = now
        c.subs = new

    async def set_servers(self, c: Conn, names: Any) -> None:
        """``c`` now looks at ``names`` (a list, or ``"all"``): pick the new ones, unpick the ones it left, drop
        its panes on servers it left, and send it a fresh snapshot. A name that is not listed, hidden or not
        watchable is left out (the snapshot's list of servers says what exists)."""
        if names == "all":
            want = [s["name"] for s in self.server_list() if s.get("watchable")]
        elif isinstance(names, list):
            want = []
            for n in names[:MAX_SERVERS * 2]:
                if isinstance(n, str) and SERVER_NAME.fullmatch(n) and n not in want:
                    want.append(n)
        else:
            return
        got: list[str] = []
        for n in want[:MAX_SERVERS]:
            if n == self.default:
                got.append(n)
            elif self.picker is not None:
                try:
                    await self.picker.pick(n, c)
                except LookupError:
                    continue
                except Exception:
                    log.exception("picking a tmux server failed")
                    continue
                got.append(n)
            elif n in self._sources:
                got.append(n)
        if c.closed:      # the connection went away while a watcher started: give its picks back
            if self.picker is not None:
                self.picker.unpick_all(c)
            return
        left = [n for n in c.servers if n not in got]
        c.servers = tuple(got)
        if self.picker is not None:
            for n in left:
                self.picker.unpick(n, c)
        self.subscribe(c, list(c.subs))
        c.send(self.snapshot_msg(c.servers))

    def _remove(self, c: Conn) -> None:
        self.subscribe(c, [])
        c.closed = True
        self.conns.discard(c)
        if self.picker is not None:
            self.picker.unpick_all(c)

    # -- snapshots -----------------------------------------------------------------
    def server_list(self) -> list[dict]:
        """Every server found (the registry's list), each with its watcher's control state (None: not watched)."""
        if self.picker is not None:
            found = self.picker.servers()
        else:
            found = [{"name": n, "default": n == self.default, "running": True, "version": None,
                      "watchable": True, "reason": None} for n in self._sources]
        out = []
        for s in found:
            src = self._sources.get(s["name"])
            out.append({**s, "control": None if src is None else (src.control or "polling")})
        return out

    def snapshot(self, servers: tuple[str, ...] | list[str] | None = None) -> dict:
        """The sessions of ``servers`` (None: the default server), each carrying its ``server``; ``control`` is
        the first watched one's state (the default server's for a client that never named servers)."""
        names = list(servers) if servers is not None else [self.default]
        sessions: list[dict] = []
        control = None
        ts = None
        for n in names:
            src = self._sources.get(n)
            if src is None:
                continue
            snap = src.snapshot()
            ts = snap.get("ts") if ts is None else ts
            if control is None:
                control = snap.get("control")
            sessions += [{**s, "server": n} for s in snap.get("sessions", [])]
        return {"ts": time.time() if ts is None else ts, "control": control or "polling", "sessions": sessions,
                "servers": self.server_list()}

    def snapshot_msg(self, servers: tuple[str, ...] | None = None) -> str:
        return _dumps({"t": "snapshot", **self.snapshot(servers)})

    # -- flushing ----------------------------------------------------------------
    async def flush_once(self) -> None:
        now = self.clock()
        if self._snapshot_pending:
            pending, self._snapshot_pending = self._snapshot_pending, set()
            for k in [k for k in self._deltas if ALL in pending or self.split(k)[0] in pending]:
                del self._deltas[k]   # the snapshot carries the newest values
            snaps: dict[tuple[str, ...], str] = {}
            for c in list(self.conns):
                if ALL in pending or pending.intersection(c.servers):
                    if c.servers not in snaps:
                        snaps[c.servers] = self.snapshot_msg(c.servers)
                    c.send(snaps[c.servers])
        if not self.conns:
            self._deltas.clear()
        if self._deltas and now - self._last_delta >= DELTA_EVERY:
            self._last_delta = now
            by_server: dict[str, list[dict]] = {}
            for k, v in self._deltas.items():
                s, p = self.split(k)
                by_server.setdefault(s, []).append({"id": p, "server": s, **v})
            self._deltas.clear()
            msgs: dict[tuple[str, ...], str] = {}
            for c in list(self.conns):
                if c.servers not in msgs:
                    panes = [d for s in c.servers for d in by_server.get(s, ())]
                    msgs[c.servers] = _dumps({"t": "panes", "panes": panes}) if panes else ""
                if msgs[c.servers]:
                    c.send(msgs[c.servers])
        if now - self._last_ping >= PING_EVERY:
            self._last_ping = now
            self.broadcast('{"t":"ping"}')
        captures: dict[str, asyncio.Future] = {}
        jobs: list[tuple[Conn, str]] = []
        for c in list(self.conns):
            if c.resync:
                c.resync = False
                c.send(self.snapshot_msg(c.servers))
                for p in c.subs:
                    c.reset_due[p] = now
            for k, buf in list(c.pending.items()):
                if buf:
                    s, p = self.split(k)
                    c.send(_dumps({"t": "output", "pane": p, "server": s,
                                   "data": base64.b64encode(bytes(buf)).decode()}))
            c.pending.clear()
            for k, due in list(c.reset_due.items()):
                if due <= now:
                    del c.reset_due[k]
                    c.window.pop(k, None)
                    if k not in captures:
                        captures[k] = asyncio.ensure_future(self._capture_key(k))
                    jobs.append((c, k))
        if captures:
            await asyncio.gather(*captures.values(), return_exceptions=True)
            for c, k in jobs:
                t = captures[k]
                res = None if t.exception() else t.result()
                if res is not None and not c.closed and k in c.subs:
                    s, p = self.split(k)
                    c.send(_dumps({"t": "reset", "pane": p, "server": s, **res}))

    async def _capture_key(self, key: str) -> dict | None:
        """Capture a pane on its own server. Another server is captured from only while its watcher runs, with
        the socket the registry found (never one built from the client's text)."""
        server, pane = self.split(key)
        if server == self.default:
            return await self._capture(pane, server=None)
        src = self._sources.get(server)
        if src is None or src.ref is None:
            return None
        return await self._capture(pane, server=src.ref)

    async def run(self) -> None:
        while True:
            t0 = self.clock()
            try:
                await self.flush_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("hub flush failed")
            if not self.conns:
                # nobody connected: no 10-Hz ticking (idle CPU); serve() wakes us up
                self._wake.clear()
                await wait_event(self._wake, PING_EVERY)
                continue
            await asyncio.sleep(max(0.01, FLUSH_EVERY - (self.clock() - t0)))

    # -- websocket endpoint --------------------------------------------------------
    async def serve(self, ws: WebSocket) -> None:
        """Run one accepted ``/ws/events`` connection until it closes."""
        c = Conn(ws, self.clock, (self.default,))
        self.conns.add(c)
        self._wake.set()
        snap = self.snapshot(c.servers)
        c.send(_dumps({"t": "snapshot", **snap}))
        # the current control state right after the first snapshot, so a client that
        # connected after the last transition does not wait for a change that already
        # happened (the snapshot carries it too; this makes the state explicit)
        c.send(_dumps({"t": "control", "state": snap.get("control", "polling"), "server": self.default}))
        sender = asyncio.create_task(self._sender(c))
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                text = msg.get("text")
                if text is None or len(text) > MAX_CLIENT_MSG:
                    continue
                try:
                    obj = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("t") == "subscribe" and isinstance(obj.get("panes"), list):
                    self.subscribe(c, obj["panes"])
                elif obj.get("t") == "servers" and "names" in obj:
                    await self.set_servers(c, obj["names"])
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            self._remove(c)
            sender.cancel()
            try:
                await sender
            except (asyncio.CancelledError, Exception):
                pass

    async def _sender(self, c: Conn) -> None:
        try:
            while True:
                msg = await c.queue.get()
                await c.ws.send_text(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            c.closed = True
            try:
                await c.ws.close()
            except Exception:
                pass


async def capture_reset(pane: str, server: cli.Server | None = None) -> dict | None:
    """Capture for a ``reset`` event, on the pane's own server: base64 terminal bytes + size + cursor."""
    try:
        cap = await cli.capture(pane, lines=RESET_HISTORY, escapes=True, join=False, server=server)
    except cli.TmuxError:
        return None
    return {"data": base64.b64encode(cli.reset_bytes(cap)).decode(), "width": cap.width,
            "height": cap.height, "cursor": {"x": cap.cursor_x, "y": cap.cursor_y}}
