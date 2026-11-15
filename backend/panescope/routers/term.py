"""``WS /ws/term/{n}?cols=&rows=&server=`` — interactive terminal on pane ``%n`` (D23).

``server``: the tmux server (omitted: the default one); a name that is not a listed, not hidden, watchable
server closes 4404 without repeating it (``sessions.resolve_server``). A terminal on another server picks that
server in the registry while it is open (so its watcher runs, and the bridge's gc and restore ran there when it
started), and every tmux command to it runs the version check first (``servers.gate``); a refusal sends nothing.

Binary frames both ways are raw terminal bytes of that one pane. Server text
frames: ``ready`` (with the pane's cols/rows) once attached, ``size`` when the
pane's size changes, ``exit`` before a server-side close. The browser follows the
pane's size; client ``{"t":"resize",…}`` frames are accepted and ignored. Close codes: 1000 normal,
4404 unknown pane, 4403 forbidden (panescope-* target, terminal limit), 4503 tmux missing or
too old (P22), 1011 internal.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketState

from ..security import audit
from .sessions import On, resolve_server
from ..term import bridge as tb
from ..tmux import NotWatchable, cli, get_registry

log = logging.getLogger("panescope.term")
WATCH_INTERVAL = 2.0


@contextlib.asynccontextmanager
async def lifespan(_app):
    """Merged into the app lifespan by include_router: GC on start, close on stop."""
    if not cli.tmux_status()["ok"]:  # P22: no terminals, no tmux calls at all on an old tmux
        yield
        return
    try:
        tb.claim_legacy()  # once per state directory: does this instance own the names from before the tag?
        await tb.gc_stale_sessions()
        await tb.restore_pinned_windows()
    except Exception:  # never block startup on tmux trouble
        log.exception("term gc failed")
    hooks = get_registry(_app).on_start   # another server: gc and restore when its watcher starts
    if tb.on_watcher_start not in hooks:
        hooks.append(tb.on_watcher_start)
    yield
    await tb.close_all()


ws = APIRouter(prefix="/ws", tags=["term"], lifespan=lifespan)


@ws.websocket("/term/{n}")
async def term(websocket: WebSocket, n: str) -> None:
    await websocket.accept()
    if not cli.tmux_status()["ok"]:
        await websocket.close(code=4503, reason="tmux_unsupported")  # P22
        return
    if not n.isdigit() or len(n) > 9:
        await websocket.close(code=4404)
        return
    q = websocket.query_params
    on = await resolve_server(websocket.app, q.get("server"))
    if on is None:
        await websocket.close(code=4404)
        return
    reg = get_registry(websocket.app)
    if on.ref is not None:
        try:   # an open terminal is a look at its server: its watcher runs until the terminal ends
            await reg.pick(on.name, websocket)
        except NotWatchable:
            await websocket.close(code=4404)
            return
    try:
        await _serve(websocket, n, on)
    finally:
        if on.ref is not None:
            reg.unpick(on.name, websocket)


async def _serve(websocket: WebSocket, n: str, on: On) -> None:
    q = websocket.query_params
    cols, rows = tb.clamp_dim(q.get("cols"), 120), tb.clamp_dim(q.get("rows"), 40)
    bridge = tb.TermBridge(int(n), cols, rows, server=on.ref)
    try:
        await bridge.open()
    except tb.TermError as e:
        log.warning("term %%%s refused (%s): %s", n, e.code, e)
        audit(websocket, "term.refused", server=on.name, pane=f"%{n}", code=e.code, reason=str(e))
        await _close(websocket, e.code, str(e))
        return
    except Exception:
        log.exception("term %%%s open failed", n)
        await _close(websocket, 1011, "internal error")
        return

    t = bridge.target
    started = time.monotonic()
    audit(websocket, "term.open", server=on.name, pane=t.pane, target=t.display, session=bridge.session,
          cols=cols, rows=rows)
    reason, code = "client closed", 1000
    try:
        await websocket.send_text(json.dumps({"t": "ready", "session": bridge.session, "pane": t.pane,
                                                "server": on.name, "cols": bridge.pane_cols,
                                                "rows": bridge.pane_rows}))
        tasks = {
            asyncio.create_task(_pump_out(websocket, bridge), name="out"),
            asyncio.create_task(_pump_in(websocket, bridge, on.name), name="in"),
            asyncio.create_task(_watch(bridge), name="watch"),
        }
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        first = done.pop()
        try:
            result = first.result()
        except Exception:
            log.exception("term %s: %s task failed", bridge.session, first.get_name())
            result, code = "internal error", 1011
        if first.get_name() != "in" and result is not None:  # server-side end: tell the client why
            reason = result
            await _close(websocket, code, reason)
    finally:
        await bridge.close()
        audit(websocket, "term.close", server=on.name, pane=t.pane, target=t.display, session=bridge.session,
              reason=reason, seconds=round(time.monotonic() - started, 1))


async def _pump_out(websocket: WebSocket, bridge: tb.TermBridge) -> str | None:
    while True:
        data = await bridge.read()
        if data is None:
            return "tmux exited"
        try:
            if isinstance(data, dict):
                await websocket.send_text(json.dumps(data))
            else:
                await websocket.send_bytes(data)  # awaits the transport: a slow client slows reads
        except Exception:  # client went away mid-send (disconnect races the receive side)
            return None


async def _pump_in(websocket: WebSocket, bridge: tb.TermBridge, server: str) -> str:
    while True:
        msg = await websocket.receive()
        if msg["type"] == "websocket.disconnect":
            return "client closed"
        data = msg.get("bytes")
        if data is not None:
            if len(data) > tb.MAX_INPUT:
                log.warning("term %s: dropped %d-byte input frame", bridge.session, len(data))
                continue
            await bridge.write(data)
            continue
        text = msg.get("text")
        if text:
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            kind = obj.get("t")
            if kind == "resize":
                bridge.resize(tb.clamp_dim(obj.get("cols"), bridge.cols), tb.clamp_dim(obj.get("rows"), bridge.rows))
            elif kind == "set_size":
                size = tb.clamp_pin(obj.get("cols"), obj.get("rows"))
                if size is None:
                    continue
                try:
                    await bridge.set_window_size(*size)
                except tb.TermError as e:
                    await _send(websocket, {"t": "error", "msg": str(e)})
                    continue
                audit(websocket, "term.set_size", server=server, pane=bridge.pane, window=bridge.pinned,
                      cols=size[0], rows=size[1])
                await _send(websocket, {"t": "pinned", "cols": size[0], "rows": size[1]})
            elif kind == "auto_size":
                window = bridge.pinned
                await bridge.release_size()
                audit(websocket, "term.auto_size", server=server, pane=bridge.pane, window=window)
                await _send(websocket, {"t": "pinned", "cols": None, "rows": None})


async def _send(websocket: WebSocket, obj: dict) -> None:
    try:
        await websocket.send_text(json.dumps(obj))
    except Exception:  # client gone: the receive side ends the terminal
        pass


async def _watch(bridge: tb.TermBridge) -> str:
    while True:
        await asyncio.sleep(WATCH_INTERVAL)
        reason = await bridge.alive_reason()
        if reason:
            return reason


async def _close(websocket: WebSocket, code: int, reason: str | None) -> None:
    if websocket.client_state != WebSocketState.CONNECTED:
        return
    with contextlib.suppress(Exception):
        if reason and code not in (4403, 4404):  # refusals are told by the close code
            await websocket.send_text(json.dumps({"t": "exit", "reason": reason}))
        await websocket.close(code=code, reason=(reason or "")[:120])
