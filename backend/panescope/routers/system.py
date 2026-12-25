"""System view REST: catalog, Netdata data, alarms (D32/D33), alarm mutes, "Clear RAM cache".

The reads are ``GET``; the two mute routes and "Clear RAM cache" are ``POST`` with a JSON body under the same gates
(Origin + JSON, D24) and audited with the identity. All behind the D8 secret (middleware).
Input is validated here (422) before anything reaches Netdata; ``panescope/system/netdata.py``
builds the upstream requests from the validated values only.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from functools import partial
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import config
from ..instance import get_instance
from ..security import LINK_AUTH, LINK_REFUSED, audit
from ..storage import scan as scan_mod
from ..storage.lane import lane_sizes_max_age
from ..system import memory, mutes
from ..system import netdata as nd
from ..system.summary import Summary
from ..tmux import get_service
from .storage import get_state

log = logging.getLogger("panescope.system")


@contextlib.asynccontextmanager
async def lifespan(app):
    """Merged into the app lifespan by include_router: open/close the shared httpx client."""
    svc = nd.get_netdata(app)
    await svc.start()
    log.info("netdata proxy: %s", svc.base_url)
    try:
        yield
    finally:
        await svc.close()


api = APIRouter(prefix="/api/system", tags=["system"], lifespan=lifespan)

UNREACHABLE = "netdata unreachable"


@api.get("/catalog")
async def catalog(request: Request):
    try:
        cat = await nd.get_netdata(request.app).catalog()
    except nd.NetdataUnreachable:
        raise HTTPException(503, UNREACHABLE)
    lane = getattr(getattr(request.app.state, "storage", None), "lane", None)
    if lane is None or not lane.mounts:
        return cat
    points = await asyncio.to_thread(scan_mod.mount_points)   # /proc/self/mountinfo, never the drive
    return with_slow_drives(cat, lane, points)


def with_slow_drives(cat: dict, lane, points: set[str]) -> dict:
    """The catalog with each marked (slow) drive's disk row taken from the lane's stored sizes:
    Netdata is told to leave such a drive alone, and a row it still has would freeze when the drive hangs.
    A drive the mount table does not show has no row, as in Netdata. Stored values only: nothing here
    touches the drive. ``updated`` is the lane's last size probe; ``stale`` while the drive does not answer,
    has no sizes yet, or its sizes are older than ``lane_sizes_max_age``. A new dict: the cached catalog keeps
    Netdata's rows."""
    marked = set(lane.mounts)
    rows = [m for m in cat["mounts"] if m["mount"] not in marked]
    now = lane.clock()
    for m in lane.mounts:
        if m not in points:
            continue
        d = lane.drives[m]
        sizes = d.sizes or {}
        old = d.sizes_at is None or now - d.sizes_at > lane_sizes_max_age(lane)
        rows.append({"id": f"lane:{m}", "mount": m, "total": int(sizes.get("total", 0)),
                     "used": int(sizes.get("used", 0)), "avail": int(sizes.get("free", 0)),
                     "updated": d.sizes_at if d.sizes else None,
                     "stale": not d.sizes or old or d.silent_since is not None, "source": "lane"})
    rows.sort(key=lambda r: r["mount"])
    return {**cat, "mounts": rows}


@api.get("/data")
async def data(
    request: Request,
    charts: str = Query(..., min_length=1, max_length=nd.MAX_CHARTS * (nd.MAX_ID_LEN + 1)),
    after: int = Query(-900),
    before: int = Query(0),
    points: int = Query(300, ge=1, le=nd.MAX_POINTS),
    group: Literal["average", "max"] = Query("average"),
):
    try:
        ids = nd.parse_charts(charts)
        nd.validate_range(after, before)
    except ValueError as e:
        raise HTTPException(422, str(e))
    try:
        # Plain JSONResponse: ~30 charts x 300 rows; FastAPI's jsonable_encoder walk would
        # cost more CPU than everything else in the request.
        return JSONResponse(await nd.get_netdata(request.app).data(ids, after, before, points, group))
    except nd.NetdataUnreachable:
        raise HTTPException(503, UNREACHABLE)


@api.get("/alarms")
async def alarms(request: Request):
    try:
        result = await nd.get_netdata(request.app).alarms()
    except nd.NetdataUnreachable:
        raise HTTPException(503, UNREACHABLE)
    held, warning = await asyncio.to_thread(mutes.load)
    return mutes.apply(result, held, warning)


def get_summary(app) -> Summary:
    s = getattr(app.state, "summary", None)
    if s is None:
        s = app.state.summary = Summary(storage=lambda: get_state(app), netdata=lambda: nd.get_netdata(app),
                                        model=lambda: get_service(app).model)
    return s


@api.get("/summary")
async def summary(request: Request) -> JSONResponse:
    """This machine in one small answer (``system/summary.py``). Served over a member's link whatever is
    refused; the session count is left out there when the ``sessions`` group is. ``refuses`` names what the
    link refuses: what it was started with for a request that came over it, else the config."""
    refused = request.scope.get(LINK_REFUSED)
    if refused is None:
        refused = config.value("member.refuse")
    over_link = getattr(request.state, "auth", None) == LINK_AUTH
    return JSONResponse(await get_summary(request.app).answer(
        refuses=sorted(refused), sessions=not (over_link and "sessions" in refused)))


class MuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=mutes.MAX_LEN)
    chart: str = Field(min_length=1, max_length=mutes.MAX_LEN)
    duration: Literal["1h", "8h", "1d"] | None = None   # None = until unmuted


class UnmuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=mutes.MAX_LEN)
    chart: str = Field(min_length=1, max_length=mutes.MAX_LEN)


def _check_text(*values: str) -> None:
    if not all(mutes.valid_text(v) for v in values):
        raise HTTPException(422, "alarm name and chart must be printable text")


def _sorted(held: list[dict]) -> list[dict]:
    return sorted(held, key=lambda m: (m["name"], m["chart"]))


def _unsaved(e: OSError) -> HTTPException:
    log.warning("could not save the alarm mutes: %s", e)
    return HTTPException(503, f"the change was not saved: the alarm mutes file in the state folder "
                              f"cannot be written ({e.strerror or e})")


@api.post("/alarms/mute")
async def alarm_mute(request: Request, body: MuteBody) -> dict:
    """Mute one alarm for the whole instance (by Netdata name and chart); audited."""
    _check_text(body.name, body.chart)
    try:
        held = await asyncio.to_thread(partial(mutes.mute, body.name, body.chart, body.duration))
    except mutes.TooMany as e:
        raise HTTPException(409, str(e)) from None
    except OSError as e:
        raise _unsaved(e) from None
    until = next(m["until"] for m in held if (m["name"], m["chart"]) == (body.name, body.chart))
    audit(request, "alarms.mute", name=body.name, chart=body.chart,
          duration=body.duration or "until_unmuted", until=until)
    return {"mutes": _sorted(held)}


class NoBody(BaseModel):
    """The action takes nothing from the request: ``{}`` and nothing else (any field is a 422)."""
    model_config = ConfigDict(extra="forbid")


@api.post("/memory/drop-caches")
async def memory_drop_caches(request: Request, body: NoBody) -> dict:
    """"Clear RAM cache": runs the root helper's one action with a fixed command line
    (``system/memory.py``). Every outcome is answered with 200 and its ``result`` (done, busy,
    too_soon, refused, timed_out, error, off, missing) and audited with the identity."""
    state = await get_instance(request.app).memory_actions()

    async def run_and_audit() -> dict:
        out = await memory.drop_caches(state)
        audit(request, "system.drop_caches", result=out["result"], detail=out["detail"][:200],
              cached_before=out["cached_before"], cached_after=out["cached_after"],
              retry_after_s=out["retry_after_s"])
        return out

    # A browser that goes away mid-run cancels this handler, never the run or its audit line.
    task = asyncio.ensure_future(run_and_audit())
    _actions.add(task)
    task.add_done_callback(_actions.discard)
    return await asyncio.shield(task)


_actions: set[asyncio.Task] = set()


@api.post("/alarms/unmute")
async def alarm_unmute(request: Request, body: UnmuteBody) -> dict:
    """Remove one alarm's mute (no error when it had none); audited."""
    _check_text(body.name, body.chart)
    try:
        held = await asyncio.to_thread(partial(mutes.unmute, body.name, body.chart))
    except OSError as e:
        raise _unsaved(e) from None
    audit(request, "alarms.unmute", name=body.name, chart=body.chart)
    return {"mutes": _sorted(held)}
