"""P23 — the backend serves the built SPA from ``spa_dir()``: ``[web] static_dir`` if set,
else (P30) the SPA packaged in the wheel at ``panescope/web/dist`` when ``[web] spa`` is on
and ``dist/index.html`` exists (the wheel build copies it there; a source tree has none).

* Any GET/HEAD path not under ``/api/``, ``/ws/``, ``/code/`` is looked up in the
  directory; a file inside it (after resolving symlinks) is served.
* ``assets/*`` (content-hashed by Vite) get ``Cache-Control: public, max-age=31536000,
  immutable``; everything else ``no-cache``.
* An unknown path that looks like an app route (no file extension, not under
  ``assets/``) gets ``index.html`` (client-side routing); an unknown file → 404.
* The D8 middleware still covers every response (proxy modes add the secret; standalone
  checks the certificate). A relay may leave ``static_dir`` unset and set ``spa = false``: nginx
  then serves the SPA (D3).
"""
from __future__ import annotations

import os
from pathlib import PurePosixPath

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .. import config

RESERVED = ("api", "ws", "code")
IMMUTABLE = "public, max-age=31536000, immutable"
NO_CACHE = "no-cache"


PACKAGED = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dist")  # package data, not state


def spa_dir() -> str | None:
    """The directory to serve the SPA from, or None (P23, P30)."""
    static_dir = config.value("web.static_dir")
    if static_dir:
        return static_dir
    if config.value("web.spa") and os.path.isfile(os.path.join(PACKAGED, "index.html")):
        return PACKAGED
    return None


def _inside(real: str, root: str) -> bool:
    return real == root or real.startswith(root.rstrip("/") + "/")


def make_router(static_dir: str) -> APIRouter:
    root = os.path.realpath(static_dir)
    index = os.path.join(root, "index.html")
    if not os.path.isfile(index):
        raise RuntimeError(f"web.static_dir {static_dir}: no index.html (build the frontend first)")
    router = APIRouter()

    def serve_index() -> FileResponse:
        return FileResponse(index, media_type="text/html; charset=utf-8", headers={"Cache-Control": NO_CACHE})

    @router.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def spa_root() -> FileResponse:
        return serve_index()

    @router.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def spa(path: str) -> FileResponse:
        parts = PurePosixPath(path).parts
        if parts and parts[0] in RESERVED:
            raise HTTPException(404)
        if any(p in ("..", ".") or p.startswith(".") or "\0" in p for p in parts) or "\\" in path:
            raise HTTPException(404)
        real = os.path.realpath(os.path.join(root, *parts)) if parts else root
        if _inside(real, root) and os.path.isfile(real):
            if real == index:
                return serve_index()
            cache = IMMUTABLE if parts and parts[0] == "assets" else NO_CACHE
            return FileResponse(real, headers={"Cache-Control": cache})
        if (parts and parts[0] == "assets") or "." in (parts[-1] if parts else ""):
            raise HTTPException(404)
        return serve_index()

    return router
