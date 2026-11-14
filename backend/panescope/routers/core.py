from __future__ import annotations

import socket
import time

from fastapi import APIRouter, Query, Request, WebSocket, WebSocketDisconnect

from .. import __version__
from ..instance import get_instance

try:  # written into the wheel by backend/hatch_build.py; absent in a checkout
    from .._build import GIT_HASH as _BUILD
except ImportError:
    _BUILD = None

api = APIRouter(prefix="/api", tags=["core"])
ws = APIRouter(prefix="/ws", tags=["core"])

_STARTED = time.monotonic()
_HOST = socket.gethostname()


@api.get("/health")
def health() -> dict:
    """``build``: the git commit of the installed wheel, None when running from a checkout."""
    return {"ok": True, "host": _HOST, "uptime_s": round(time.monotonic() - _STARTED, 1), "version": __version__,
            "build": _BUILD}


@api.get("/whoami")
def whoami(request: Request) -> dict:
    """``email`` is the audit identity (an address, ``cert:<device>`` or ``unknown``);
    ``via`` = ``google`` | ``cert`` | ``unknown`` (D71); ``mode`` = ``proxy`` | ``standalone``
    (P37): with ``standalone`` + ``google`` the SPA offers logout (``POST /auth/logout``, P43)."""
    settings = getattr(request.app.state, "settings", None)
    return {"email": getattr(request.state, "identity", "unknown"),
            "via": getattr(request.state, "auth", "unknown"),
            "mode": getattr(settings, "auth_mode", "proxy")}


@api.get("/instance")
async def instance(request: Request, recheck: bool = Query(False)) -> dict:
    """P21: name, user, home, roots and the optional dependencies (``features``)."""
    return await get_instance(request.app).info(recheck)


@ws.websocket("/echo")
async def echo(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        while True:
            msg = await websocket.receive_text()
            await websocket.send_text(msg)
    except WebSocketDisconnect:
        pass
