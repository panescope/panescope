"""``/ws/events`` hub.

Per connection: a bounded send queue drained by its own sender task, so a slow
browser never blocks the hub or other browsers. When a queue overflows it is
emptied and the connection is resynchronised (snapshot + reset of every
subscribed pane) instead of replaying the backlog.

Output: bytes from control mode are appended per (connection, pane) and flushed
every 100 ms as base64 ``output`` events. Rate cap: 256 KiB per pane per
connection per 1-s window; excess is dropped and a ``reset`` (capture) follows
at the end of the window (≤1 s). ``panes`` deltas are merged and sent ≤1/s.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable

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
MAX_CLIENT_MSG = 64 * 1024
RESET_HISTORY = 200          # preview scrollback lines (D25)
PANE_ID = re.compile(r"^%\d{1,9}$")


def _dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


class Conn:
    def __init__(self, ws: Any, clock: Callable[[], float]) -> None:
        self.ws = ws
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=QUEUE_MAX)
        self.subs: set[str] = set()
        self.pending: dict[str, bytearray] = {}
        self.window: dict[str, list[float]] = {}     # pane -> [window start, bytes in window]
        self.reset_due: dict[str, float] = {}        # pane -> monotonic time the reset is due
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


class Hub:
    def __init__(self, *, snapshot: Callable[[], dict] | None = None,
                 capture: Callable[[str], Awaitable[dict | None]] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 rate_cap: int = RATE_CAP) -> None:
        self._snapshot = snapshot or (lambda: {"ts": time.time(), "control": "polling", "sessions": []})
        self._capture = capture or capture_reset
        self.clock = clock
        self.rate_cap = rate_cap
        self.conns: set[Conn] = set()
        self._by_pane: dict[str, set[Conn]] = {}
        self._deltas: dict[str, dict] = {}
        self._snapshot_pending = False
        self._last_delta = 0.0
        self._last_ping = clock()
        self._wake = asyncio.Event()    # set when a connection arrives (the loop idles without any)

    # -- model -> hub ------------------------------------------------------------
    def subscribed_panes(self) -> set[str]:
        return set(self._by_pane)

    def on_output(self, pane: str, data: bytes) -> None:
        conns = self._by_pane.get(pane)
        if not conns or not data:
            return
        now = self.clock()
        for c in conns:
            if pane in c.reset_due:
                continue  # a capture will replace this output anyway
            w = c.window.get(pane)
            if w is None or now - w[0] >= 1.0:
                w = c.window[pane] = [now, 0.0]
            if w[1] + len(data) > self.rate_cap:
                c.pending.pop(pane, None)
                c.reset_due[pane] = w[0] + 1.0
                c.dropped_bytes += len(data)
                continue
            w[1] += len(data)
            c.pending.setdefault(pane, bytearray()).extend(data)

    def request_reset(self, pane: str) -> None:
        now = self.clock()
        for c in self._by_pane.get(pane, ()):
            c.reset_due[pane] = min(c.reset_due.get(pane, now), now)
            c.pending.pop(pane, None)

    def publish_snapshot(self) -> None:
        self._snapshot_pending = True

    def publish_delta(self, pane: str, changes: dict) -> None:
        self._deltas.setdefault(pane, {}).update(changes)

    def set_control(self, state: str) -> None:
        self.broadcast(_dumps({"t": "control", "state": state}))

    def broadcast(self, msg: str) -> None:
        for c in list(self.conns):
            c.send(msg)

    # -- subscriptions -------------------------------------------------------------
    def subscribe(self, c: Conn, panes: list[str]) -> None:
        new = {p for p in panes if isinstance(p, str) and PANE_ID.match(p)}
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

    def _remove(self, c: Conn) -> None:
        self.subscribe(c, [])
        c.closed = True
        self.conns.discard(c)

    # -- flushing ----------------------------------------------------------------
    def snapshot_msg(self) -> str:
        return _dumps({"t": "snapshot", **self._snapshot()})

    async def flush_once(self) -> None:
        now = self.clock()
        if self._snapshot_pending:
            self._snapshot_pending = False
            self._deltas.clear()  # the snapshot carries the newest values
            if self.conns:
                self.broadcast(self.snapshot_msg())
        if not self.conns:
            self._deltas.clear()
        if self._deltas and now - self._last_delta >= DELTA_EVERY:
            self._last_delta = now
            msg = _dumps({"t": "panes", "panes": [{"id": k, **v} for k, v in self._deltas.items()]})
            self._deltas.clear()
            self.broadcast(msg)
        if now - self._last_ping >= PING_EVERY:
            self._last_ping = now
            self.broadcast('{"t":"ping"}')
        captures: dict[str, asyncio.Task] = {}
        jobs: list[tuple[Conn, str]] = []
        for c in list(self.conns):
            if c.resync:
                c.resync = False
                c.send(self.snapshot_msg())
                for p in c.subs:
                    c.reset_due[p] = now
            for p, buf in list(c.pending.items()):
                if buf:
                    c.send(_dumps({"t": "output", "pane": p, "data": base64.b64encode(bytes(buf)).decode()}))
            c.pending.clear()
            for p, due in list(c.reset_due.items()):
                if due <= now:
                    del c.reset_due[p]
                    c.window.pop(p, None)
                    if p not in captures:
                        captures[p] = asyncio.ensure_future(self._capture(p))
                    jobs.append((c, p))
        if captures:
            await asyncio.gather(*captures.values(), return_exceptions=True)
            for c, p in jobs:
                t = captures[p]
                res = None if t.exception() else t.result()
                if res is not None and not c.closed and p in c.subs:
                    c.send(_dumps({"t": "reset", "pane": p, **res}))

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
        c = Conn(ws, self.clock)
        self.conns.add(c)
        self._wake.set()
        snap = self._snapshot()
        c.send(_dumps({"t": "snapshot", **snap}))
        # the current control state right after the first snapshot, so a client that
        # connected after the last transition does not wait for a change that already
        # happened (the snapshot carries it too; this makes the state explicit)
        c.send(_dumps({"t": "control", "state": snap.get("control", "polling")}))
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
                if isinstance(obj, dict) and obj.get("t") == "subscribe" and isinstance(obj.get("panes"), list):
                    self.subscribe(c, obj["panes"])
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


async def capture_reset(pane: str) -> dict | None:
    """Capture for a ``reset`` event: base64 terminal bytes + size + cursor."""
    try:
        cap = await cli.capture(pane, lines=RESET_HISTORY, escapes=True, join=False)
    except cli.TmuxError:
        return None
    return {"data": base64.b64encode(cli.reset_bytes(cap)).decode(), "width": cap.width,
            "height": cap.height, "cursor": {"x": cap.cursor_x, "y": cap.cursor_y}}
