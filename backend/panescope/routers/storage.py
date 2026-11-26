"""Storage REST (D41–D45).

All routes under ``/api/storage`` need the D8 secret; POSTs also the D24 Origin + JSON
rules (middleware) and are audited. Everything blocking (SQLite, tree parsing,
``statvfs``, mountinfo) runs in the default executor. The API never touches the
filesystem with client input (D44): ``mount`` must be a configured mount (exact
string) and ``path`` is only looked up in stored trees.

Settings: ``[storage]`` in panescope.toml (P18); ``enabled = false`` disables the
scheduler (reads still work).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import config
from ..security import audit
from ..storage import mounts as mounts_mod
from ..storage import scan as scan_mod
from ..storage import tree as tree_mod
from ..storage.lane import SlowLane
from ..storage.scheduler import (LEFT_REASON, AlreadyQueued, NothingToCancel, Scheduler, StatvfsCache,
                                 df_public)
from ..storage.store import DEFAULT_CAP, Store, public_scan, slug
from .procs import resolve_range

log = logging.getLogger("panescope.storage")

TREND_DEFAULT_AFTER = -365 * 86400
NETDATA_TTL = 60.0
NETDATA_WAIT = 3.0
ID_RE = re.compile(r"[0-9]{1,15}")
COMPARE_SPECS = ("prev", "1d", "7d", "30d")
ANSWER_EVERY = 600   # drive_state.answered is rewritten at most this often


StorageConfigError = mounts_mod.StorageConfigError
_mount_list = mounts_mod.normalize


def slow_mounts() -> list[str]:
    """``[storage] slow``: the mount paths of drives marked as slow (they may stop answering)."""
    return _mount_list(config.value("storage.slow"), "storage.slow")


def _unmarked(paths: list[str], slow: list[str], text: str | None = None) -> list[str]:
    """``paths`` without those on a drive marked as slow (the path test: text and mount table only)."""
    marked = mounts_mod.slow_test(slow, text)
    return [m for m in paths if marked(m) is None]


def detect_mounts(weekly: list[str], slow: list[str] = ()) -> list[str]:
    """P20 auto-detection with ``[storage] include/exclude``; weekly mounts are never daily, and a drive
    marked as slow is in neither list.
    A marked drive is dropped before detection stats any mount point (a drive that does not answer would
    hang the start or the nightly run).
    Detected paths that fail the D44 normalization are skipped, configured ones refuse."""
    include = _mount_list(config.value("storage.include"), "storage.include")
    exclude = _mount_list(config.value("storage.exclude"), "storage.exclude")
    text = mounts_mod.read_mountinfo() if slow else None
    marked = mounts_mod.slow_test(list(slow), text) if slow else None
    out = []
    for m in mounts_mod.detect(text, include=include, exclude=exclude + list(weekly) + list(slow), skip=marked):
        try:
            out += _mount_list([m], "detected")
        except StorageConfigError:
            log.warning("storage: skipping mount %r (not a normalized path)", m)
    return [m for m in out if marked(m) is None] if marked else out


@dataclass(frozen=True)
class StorageConfig:
    enabled: bool
    dir: Path
    mounts: list[str]
    weekly: list[str]
    hour: int
    cap_bytes: int
    auto: bool = False   # P20: mounts were auto-detected (re-detected nightly)
    slow: tuple[str, ...] = ()   # [storage] slow: in neither list, never re-detected into one

    @classmethod
    def from_env(cls) -> "StorageConfig":
        explicit = config.value("storage.mounts")
        slow = slow_mounts()
        text = mounts_mod.read_mountinfo() if slow else ""
        if explicit is not None:
            mounts = _unmarked(_mount_list(explicit, "storage.mounts"), slow, text)
            weekly = [m for m in _mount_list(config.value("storage.weekly"), "storage.weekly") if m not in mounts]
        else:
            weekly = _mount_list(config.value("storage.weekly"), "storage.weekly")
            mounts = detect_mounts(weekly, slow)
        weekly = _unmarked(weekly, slow, text)
        return cls(enabled=config.value("storage.enabled"), dir=config.state_path("storage.dir", "storage"),
                   mounts=mounts, weekly=weekly, hour=config.value("storage.hour"),
                   cap_bytes=config.value("storage.cap_bytes") or DEFAULT_CAP, auto=explicit is None,
                   slow=tuple(slow))


class StorageState:
    """Held on ``app.state.storage``; the router lifespan opens the store and starts the scheduler."""

    def __init__(self, config: StorageConfig | None = None, *, store: Store | None = None,
                 scheduler: Scheduler | None = None, lane: SlowLane | None = None) -> None:
        self.config = config or StorageConfig.from_env()
        self.store = store or Store(self.config.dir, cap_bytes=self.config.cap_bytes)
        self.scheduler = scheduler
        if scheduler is None and self.config.enabled:
            self.scheduler = Scheduler(self.store, mounts=self.config.mounts, weekly=self.config.weekly,
                                       hour=self.config.hour,
                                       redetect=partial(detect_mounts, self.config.weekly, list(self.config.slow))
                                       if self.config.auto else None)
        # The lane of the drives marked as slow: made even when the scheduler is off (the routes read its
        # stored state), started only with the scheduler.
        self.lane = lane
        if lane is None and self.config.slow:
            self.lane = SlowLane(self.store, list(self.config.slow))
        self.statvfs = self.scheduler.statvfs if self.scheduler else StatvfsCache()
        self._netdata: tuple[float, set[str]] | None = None

    @property
    def slow(self) -> list[str]:
        return self.lane.mounts if self.lane is not None else []

    @property
    def ordinary_mounts(self) -> list[str]:
        if self.scheduler is not None:   # its daily list follows nightly re-detection (P20)
            return self.scheduler.all_mounts
        return self.config.mounts + [m for m in self.config.weekly if m not in self.config.mounts]

    @property
    def all_mounts(self) -> list[str]:
        return self.ordinary_mounts + [m for m in self.slow if m not in self.ordinary_mounts]

    def schedule_of(self, mount: str) -> str:
        if mount in self.slow:
            return "slow"
        daily = self.scheduler.mounts if self.scheduler is not None else self.config.mounts
        return "daily" if mount in daily else "weekly"

    def queue_of(self, mount: str) -> Scheduler | SlowLane | None:
        """The queue that scans ``mount``: the lane for a marked drive, else the scheduler (None: off)."""
        if self.scheduler is None:
            return None
        return self.lane if mount in self.slow else self.scheduler


def get_state(app) -> StorageState:
    st = getattr(app.state, "storage", None)
    if st is None:
        st = app.state.storage = StorageState()
    return st


@contextlib.asynccontextmanager
async def lifespan(app):
    st = get_state(app)
    try:
        await asyncio.to_thread(st.store.open)
        if st.scheduler is not None:
            n = await asyncio.to_thread(st.store.recover)
            if n:
                log.warning("storage: %d scan(s) left running by a previous backend marked failed", n)
            await st.scheduler.start()
    except Exception:
        log.exception("storage: cannot start (the API will answer 503)")
    try:
        if st.lane is not None:
            await asyncio.to_thread(st.lane.load)
            if st.scheduler is not None:
                await st.lane.start()
    except Exception:
        log.exception("storage: the slow-drive lane cannot start")
    try:
        yield
    finally:   # side by side: neither stop waits for the other
        await asyncio.gather(*(x.stop() for x in (st.lane, st.scheduler) if x is not None),
                             return_exceptions=True)
        await asyncio.to_thread(st.store.close)


api = APIRouter(prefix="/api/storage", tags=["storage"], lifespan=lifespan)


async def _run(fn, *args, **kw):
    try:
        return await asyncio.get_running_loop().run_in_executor(None, partial(fn, *args, **kw))
    except sqlite3.Error as e:
        log.warning("storage query failed: %s", e)
        raise HTTPException(503, "storage database unavailable") from None


def _mount(st: StorageState, mount: str | None) -> str:
    if mount is None or mount not in st.all_mounts:
        raise HTTPException(422, "unknown mount")
    return mount


def _path(mount: str, path: str | None) -> str:
    try:
        return tree_mod.validate_path(mount, path)
    except tree_mod.InvalidPath as e:
        raise HTTPException(422, str(e)) from None


# --- /mounts ---------------------------------------------------------------------------------

async def _netdata_charts(request: Request, st: StorageState) -> set[str]:
    now = time.monotonic()
    c = st._netdata
    if c and now - c[0] < NETDATA_TTL:
        return c[1]
    ids: set[str] = set()
    try:
        from ..system import netdata as nd
        charts = await asyncio.wait_for(nd.get_netdata(request.app).charts(), NETDATA_WAIT)
        ids = {k for k in charts if k.startswith("disk_space.")}
    except Exception as e:   # Netdata down: the cards just have no sparkline
        log.debug("netdata charts unavailable: %s", e)
        ids = c[1] if c else set()
    st._netdata = (now, ids)
    return ids


def _now() -> int:
    return int(time.time())


def _silent_since(store: Store, mounts: list[str], seen: dict[str, tuple[dict | None, bool]],
                  now: int) -> dict[str, int | None]:
    """Since when each drive's ``statvfs`` does not answer (None while it answers or is not mounted), kept in
    ``drive_state`` so that it survives a restart. Written only when it changes, and ``answered`` at most
    every ``ANSWER_EVERY`` seconds."""
    rows = store.drive_states()
    out: dict[str, int | None] = {}
    for m in mounts:
        row = rows.get(m) or {}
        was = row.get("silent_since")
        if m not in seen:                      # not mounted: no hang to report
            if was is not None:
                store.set_drive_state(m, silent_since=None)
            out[m] = None
        elif seen[m][1]:
            if was is not None or (row.get("answered") or 0) <= now - ANSWER_EVERY:
                store.set_drive_state(m, answered=now, silent_since=None)
            out[m] = None
        else:
            if was is None:
                was = now
                store.set_drive_state(m, silent_since=now)
            out[m] = int(was)
    return out


def _suggest_slow(last: dict | None, silent_since: int | None) -> bool:
    """Whether the card suggests marking the drive as slow: it does not answer now, or its last scan was
    given up on a drive that did not answer (stalled, the probe unanswered, an earlier scanner stuck)."""
    if silent_since is not None:
        return True
    if not last:
        return False
    reason = last.get("reason") or ""
    return ((last["status"] == "failed" and reason.startswith("stalled"))
            or (last["status"] == "skipped" and reason in ("unreadable", LEFT_REASON)))


def _mounts_blocking(st: StorageState) -> list[dict]:
    last, ok = st.store.last_by_mount()
    points = scan_mod.mount_points()
    mounts = st.ordinary_mounts
    present = {m: m == "/" or m in points for m in mounts}
    seen = st.statvfs.lookup([m for m in mounts if present[m]])   # side by side: one wait for all
    since = _silent_since(st.store, mounts, seen, _now())
    out = []
    for m in mounts:
        df = df_public(seen[m][0]) if present[m] else None
        out.append({"mount": m, "slug": slug(m), "schedule": st.schedule_of(m), "present": present[m], "df": df,
                    "last": public_scan(last.get(m)), "last_ok": public_scan(ok.get(m)),
                    "silent_since": since[m], "suggest_slow": _suggest_slow(last.get(m), since[m]), "slow": None})
    lane = st.lane
    for m in st.slow:
        if m in mounts:
            continue
        # A marked drive: what the lane stored (its last probe's sizes, since when it does not answer), and
        # whether the mount table shows it. Nothing here touches the drive.
        info = lane.info(m)
        d = lane.drives[m]
        out.append({"mount": m, "slug": slug(m), "schedule": "slow", "present": m in points,
                    "df": df_public(d.sizes) if m in points else None,
                    "last": public_scan(last.get(m)), "last_ok": public_scan(ok.get(m)),
                    "silent_since": info["silent_since"], "suggest_slow": False, "slow": info})
    return out


@api.get("/mounts")
async def mounts(request: Request) -> dict:
    st = get_state(request.app)
    rows = await _run(_mounts_blocking, st)
    charts = await _netdata_charts(request, st)
    sch = st.scheduler
    for r in rows:
        q = st.queue_of(r["mount"])
        r["scan"] = q.state(r["mount"]) if q else {"state": "idle"}
        cid = f"disk_space.{r['mount']}"
        r["netdata_chart"] = cid if cid in charts else None
    return {"ts": int(time.time()), "mounts": rows, "queue": sch.queue_list() if sch else []}


# --- /tree -----------------------------------------------------------------------------------

def _scan_with_tree(store: Store, mount: str, spec: str) -> dict:
    if spec == "latest":
        row = store.last(mount, ok=True, with_tree=True)
        if row is None:
            raise HTTPException(404, "no successful scan yet")
        return row
    row = store.get_scan(int(spec))
    if row is None or row["mount"] != mount or row["status"] != "ok" or not row["tree_file"]:
        raise HTTPException(404, "unknown scan")
    return row


def _docker(row: dict | None) -> dict | None:
    if not row or not row.get("docker"):
        return None
    try:
        return json.loads(row["docker"])
    except ValueError:
        return None


def _tree_blocking(store: Store, mount: str, path: str, scan: str, compare: str, depth: int) -> dict:
    row = _scan_with_tree(store, mount, scan)
    cmp_row = None
    comparing = compare != "none"
    if compare.isdigit():
        cmp_row = _scan_with_tree(store, mount, compare)
    elif comparing:
        cmp_row = store.compare_scan(row, compare)
    try:
        tree = store.load_tree(row)
    except (FileNotFoundError, ValueError, OSError):
        raise HTTPException(404, "scan tree no longer stored") from None
    old_tree = None
    if cmp_row is not None:
        try:
            old_tree = store.load_tree(cmp_row)
        except (FileNotFoundError, ValueError, OSError):
            cmp_row = None
    res = tree_mod.build(mount, path, tree, depth, _docker(row), old_tree, _docker(cmp_row),
                         comparing=cmp_row is not None)
    if res is None:
        raise HTTPException(404, "path not in this scan")
    node, removed = res
    return {"mount": mount, "scan": public_scan(row), "compare": public_scan(cmp_row), "node": node,
            "removed": removed, "crumbs": tree_mod.crumbs(mount, path)}


@api.get("/tree")
async def tree(request: Request, mount: str = Query(..., max_length=tree_mod.PATH_MAX),
               path: str | None = Query(None, max_length=tree_mod.PATH_MAX), scan: str = "latest",
               compare: str = "none", depth: int = Query(1, ge=1, le=2)) -> dict:
    st = get_state(request.app)
    mount = _mount(st, mount)
    path = _path(mount, path)
    if scan != "latest" and not ID_RE.fullmatch(scan):
        raise HTTPException(422, "scan must be 'latest' or a scan id")
    if compare != "none" and compare not in COMPARE_SPECS and not ID_RE.fullmatch(compare):
        raise HTTPException(422, "compare must be none, prev, 1d, 7d, 30d or a scan id")
    return await _run(_tree_blocking, st.store, mount, path, scan, compare, depth)


# --- /trend, /scans --------------------------------------------------------------------------

@api.get("/trend")
async def trend(request: Request, mount: str = Query(..., max_length=tree_mod.PATH_MAX),
                path: str | None = Query(None, max_length=tree_mod.PATH_MAX),
                after: int | None = None, before: int | None = None) -> dict:
    st = get_state(request.app)
    mount = _mount(st, mount)
    path = _path(mount, path)
    a, b = resolve_range(TREND_DEFAULT_AFTER if after is None else after, before)
    points = await _run(st.store.trend, mount, path, a, b)
    return {"path": path, "points": points}


@api.get("/scans")
async def scans(request: Request, mount: str | None = Query(None, max_length=tree_mod.PATH_MAX),
                limit: int = Query(50, ge=1, le=500)) -> dict:
    st = get_state(request.app)
    if mount is not None:
        mount = _mount(st, mount)
    rows = await _run(st.store.scans, mount, limit)
    return {"scans": [public_scan(r) for r in rows]}


# --- POST /scan, /scan/cancel ----------------------------------------------------------------

class MountBody(BaseModel):
    mount: str = Field(..., max_length=tree_mod.PATH_MAX)


@api.post("/scan", status_code=202)
async def scan_now(request: Request, body: MountBody):
    st = get_state(request.app)
    mount = _mount(st, body.mount)
    q = st.queue_of(mount)
    if q is None:
        raise HTTPException(503, "storage scheduler disabled")
    who = getattr(request.state, "identity", "unknown")
    try:
        pos = q.enqueue(mount, who)
    except AlreadyQueued:
        raise HTTPException(409, "already queued or running") from None
    audit(request, "storage.scan", mount=mount, position=pos)
    return JSONResponse({"queued": True, "position": pos}, status_code=202)


@api.post("/scan/cancel")
async def scan_cancel(request: Request, body: MountBody) -> dict:
    st = get_state(request.app)
    mount = _mount(st, body.mount)
    q = st.queue_of(mount)
    if q is None:
        raise HTTPException(503, "storage scheduler disabled")
    try:
        q.cancel(mount)
    except NothingToCancel:
        raise HTTPException(409, "nothing to cancel") from None
    audit(request, "storage.cancel", mount=mount)
    return {"cancelled": True}
