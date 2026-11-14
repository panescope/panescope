"""System view REST: catalog, Netdata data, alarms (D32/D33).

All ``GET``, all behind the D8 secret (middleware). Input is validated here
(422) before anything reaches Netdata; ``panescope/system/netdata.py`` builds the
upstream requests from the validated values only.
"""
from __future__ import annotations

import contextlib
import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ..system import netdata as nd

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
        return await nd.get_netdata(request.app).catalog()
    except nd.NetdataUnreachable:
        raise HTTPException(503, UNREACHABLE)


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
        return await nd.get_netdata(request.app).alarms()
    except nd.NetdataUnreachable:
        raise HTTPException(503, UNREACHABLE)
