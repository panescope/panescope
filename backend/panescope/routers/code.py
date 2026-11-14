"""VS Code status/stop REST (D83). The editor itself is the
``/code/`` proxy mounted in ``main.py``."""
from __future__ import annotations

import contextlib

from fastapi import APIRouter, HTTPException, Request

from ..code.manager import get_manager
from ..security import identity_from_scope


@contextlib.asynccontextmanager
async def lifespan(app):
    """Merged into the app lifespan: idle-stop loop (D79), proxy client cleanup."""
    mgr = get_manager(app)
    mgr.start_background()
    try:
        yield
    finally:
        await mgr.close()
        proxy = getattr(app.state, "code_proxy", None)
        if proxy is not None:
            await proxy.close()


api = APIRouter(prefix="/api/code", tags=["code"], lifespan=lifespan)


@api.get("/status")
async def status(request: Request):
    return await get_manager(request.app).status()


DISABLED = "VS Code is off in panescope.toml ([vscode] enabled = false)"


@api.post("/stop")
async def stop(request: Request):
    mgr = get_manager(request.app)
    if not mgr.cfg.enabled:  # never the unit: another instance on this machine may own it
        raise HTTPException(409, detail=DISABLED)
    was = mgr.running()
    if was:
        await mgr.stop(identity_from_scope(request.scope), "user")
    return {"stopped": was}
