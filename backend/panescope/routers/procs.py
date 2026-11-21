"""Processes, recorder history and status (D29–D32).

All routes are ``GET`` under ``/api/system`` behind the D8 secret (middleware).
Everything blocking (``/proc`` scan, NVML, SQLite) runs in the default executor.
History routes answer 503 when the recorder is disabled or its DB is not there yet.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
import time
from functools import partial
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request

from ..procs import history
from ..procs.recorder import get_state

log = logging.getLogger("panescope.procs")

REL_MIN = -34_560_000          # 400 days (D32)
ABS_MIN = 1_577_836_800        # 2020-01-01
DEFAULT_AFTER = -86_400
NAME_MAX = 64
Q_MAX = 200
LIMIT_MAX = 200
OFFSET_MAX = 100_000


@contextlib.asynccontextmanager
async def lifespan(app):
    """Merged into the app lifespan by include_router: start/stop the scanner thread."""
    state = get_state(app)
    await asyncio.to_thread(state.start)
    try:
        yield
    finally:
        await asyncio.to_thread(state.stop)


api = APIRouter(prefix="/api/system", tags=["procs"], lifespan=lifespan)


async def _run(fn, *args, **kw):
    return await asyncio.get_running_loop().run_in_executor(None, partial(fn, *args, **kw))


def resolve_range(after: int | None, before: int | None, now: int | None = None) -> tuple[int, int]:
    """D32 rules → absolute [after, before). ``after``: relative in [-400 d, 0] or a unix
    timestamp ≥ 2020-01-01; ``before``: 0, a relative value > after, or a timestamp > after."""
    now = int(time.time()) if now is None else now
    if after is None:
        after = DEFAULT_AFTER
    if before is None:
        before = 0

    def ok(v: int) -> bool:
        return REL_MIN <= v <= 0 or v >= ABS_MIN

    if not ok(after) or not ok(before):
        raise HTTPException(422, "after/before out of range")
    a = now + after if after <= 0 else after
    b = now + before if before <= 0 else before
    if b <= a:
        raise HTTPException(422, "before must be later than after")
    return a, b


def _name(v: str | None, what: str) -> str | None:
    if v is None or v == "":
        return None
    if len(v) > NAME_MAX or "\0" in v:
        raise HTTPException(422, f"{what} too long")
    return v


def _db(request: Request):
    st = get_state(request.app)
    if st.recorder is None:
        raise HTTPException(503, "recorder disabled")
    return st.db_path   # a DB that does not exist yet → OperationalError in _query → 503


async def _query(fn, *args, **kw):
    try:
        return await _run(fn, *args, **kw)
    except sqlite3.OperationalError as e:   # DB missing/locked/corrupt: not a client error
        log.warning("history query failed: %s", e)
        raise HTTPException(503, "recorder database unavailable") from None


@api.get("/processes")
async def processes(request: Request, sort: Literal["cpu", "rss", "gpu"] = "cpu",
                    limit: int = Query(50, ge=1, le=LIMIT_MAX), user: str | None = None) -> dict:
    user = _name(user, "user")
    return await _run(get_state(request.app).live.get, sort=sort, limit=limit, user=user)


@api.get("/swap")
async def swap_view(request: Request) -> dict:
    """Swap total and used (``/proc/meminfo``) and the processes that hold swap, largest first (no Netdata)."""
    return await _run(get_state(request.app).swap.get)


@api.get("/history/search")
async def history_search(request: Request, q: str | None = Query(None, max_length=Q_MAX),
                         user: str | None = None, project: str | None = None,
                         gpu: Literal["0", "1", "any"] | None = None, container: str | None = None,
                         after: int | None = None, before: int | None = None,
                         sort: Literal["cpu", "rss", "gpu", "last"] = "cpu",
                         limit: int = Query(50, ge=1, le=LIMIT_MAX),
                         offset: int = Query(0, ge=0, le=OFFSET_MAX)) -> dict:
    a, b = resolve_range(after, before)
    if q is not None and "\0" in q:
        raise HTTPException(422, "invalid q")
    db = _db(request)
    return await _query(history.search, db, after=a, before=b, q=q or None, user=_name(user, "user"),
                        project=_name(project, "project"), gpu=gpu, container=_name(container, "container"),
                        sort=sort, limit=limit, offset=offset)


@api.get("/history/proc/{proc_id}")
async def history_proc(request: Request, proc_id: int, after: int | None = None,
                       before: int | None = None) -> dict:
    now = int(time.time())
    a, b = resolve_range(after, before, now)
    db = _db(request)
    try:
        return await _query(history.proc_detail, db, proc_id, after=a, before=b, now=now,
                            own_range=after is None and before is None)
    except history.NotFound:
        raise HTTPException(404, "unknown process") from None


@api.get("/history/runs")
async def history_runs(request: Request, cmd_key: str = Query(..., min_length=1, max_length=history.scan.CMD_KEY_MAX),
                       after: int | None = None, before: int | None = None,
                       limit: int = Query(50, ge=1, le=LIMIT_MAX)) -> dict:
    a, b = resolve_range(after, before)
    db = _db(request)
    return await _query(history.runs, db, cmd_key=cmd_key, after=a, before=b, limit=limit)


@api.get("/history/facets")
async def history_facets(request: Request, after: int | None = None, before: int | None = None) -> dict:
    a, b = resolve_range(after, before)
    db = _db(request)
    return await _query(history.facets, db, after=a, before=b)


@api.get("/recorder")
async def recorder_status(request: Request) -> dict:
    return await _run(get_state(request.app).status)
