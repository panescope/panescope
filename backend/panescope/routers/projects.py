"""Projects view REST (D57–D59).

* ``GET /api/projects?hidden=0|1`` → ``ProjectsList`` (every root's entries, each with
  ``root``: its name, P19).
* ``GET /api/projects/detail?path=&root=`` → ``ProjectDetail``; ``path`` must be an exact
  entry of the classification (else 404): the client string is only used as a key.
* ``PUT /api/projects/override`` ``{path, kind}`` → fresh ``ProjectsList``; 404 for a
  path that is not an entry, 422 for a kind not allowed at that level. Origin + JSON
  are enforced by the security middleware (D24); audited as ``projects.override``.
"""
from __future__ import annotations

import asyncio
import logging
from functools import partial
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..files.paths import UnknownRoot, root_named
from ..projects import classify, overrides, service
from ..security import audit

log = logging.getLogger("panescope.projects")

api = APIRouter(prefix="/api/projects", tags=["projects"])


class OverrideBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    root: str | None = Field(default=None, max_length=255)   # P19; None = the first root
    path: str = Field(max_length=4096)
    kind: Literal["auto", "project", "collection", "hidden"]


def _hidden(v: str) -> bool:
    if v not in ("0", "1", "true", "false"):
        raise HTTPException(422, "hidden must be 0 or 1")
    return v in ("1", "true")


@api.get("")
async def projects_list(request: Request, hidden: str = Query("0")) -> dict:
    return await service.build_list(service.sources_from_app(request.app), hidden=_hidden(hidden))


@api.get("/detail")
async def project_detail(request: Request, path: str = Query(..., max_length=4096),
                         root: str | None = Query(None, max_length=255)) -> dict:
    try:
        return await service.build_detail(service.sources_from_app(request.app), path, root)
    except service.NotFound:
        raise HTTPException(404, "not a project entry") from None


@api.put("/override")
async def project_override(request: Request, body: OverrideBody, hidden: str = Query("0")) -> dict:
    show_hidden = _hidden(hidden)
    try:
        r = root_named(body.root)
    except UnknownRoot:
        raise HTTPException(404, "unknown projects root") from None
    cls = await asyncio.to_thread(classify.classification, Path(r["path"]))
    ent = cls.by_path.get(body.path)
    if ent is None:
        raise HTTPException(404, "not a project entry")
    allowed = ("auto", *classify.TOP_KINDS) if ent.parent is None else ("auto", *classify.CHILD_KINDS)
    if body.kind not in allowed:
        raise HTTPException(422, f"kind {body.kind!r} not allowed for a "
                                 f"{'top-level entry' if ent.parent is None else 'collection child'}")
    await asyncio.to_thread(partial(overrides.set_override, body.path, body.kind, name=r["name"]))
    extra = {"root": r["name"]} if body.root else {}
    audit(request, "projects.override", path=body.path, kind=body.kind, **extra)
    return await service.build_list(service.sources_from_app(request.app), hidden=show_hidden)
