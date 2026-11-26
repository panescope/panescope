"""/api/storage routes for a drive marked as slow: listed from stored values only (never statvfs), scanned
and cancelled through the lane, its scans, tree and trend like any other drive's."""
import logging
import os
import time

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.routers import storage as mounts_router
from panescope.routers.storage import StorageConfig, StorageState
from panescope.storage import scan as scan_mod
from panescope.storage.lane import SlowLane
from panescope.storage.scheduler import Scheduler, StatvfsCache
from panescope.storage.store import Store, dir_size_rows
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
POST_OK = {**GOOD, "Origin": ORIGIN}
SLOW = "/mnt/slowtest"
MOUNTS = ["/", "/scratch"]
SIZES = {"total": 4000, "used": 3000, "free": 900, "inodes_used": 7}


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        return os.statvfs("/")


def make(tmp_path, monkeypatch, *, enabled=True, mounted=True):
    st = Store(tmp_path / "st")
    st.open()
    monkeypatch.setattr(mounts_router.scan_mod, "mount_points",
                        lambda *a: {"/scratch", SLOW} if mounted else {"/scratch"})
    cfg = StorageConfig(enabled=enabled, dir=st.dir, mounts=MOUNTS, weekly=[], hour=4, cap_bytes=1 << 30,
                        slow=(SLOW,))
    vfs = Recorder()
    sch = Scheduler(st, mounts=MOUNTS, weekly=[], scanner_argv=lambda *a: ["true"],
                    statvfs=StatvfsCache(statvfs=vfs, ttl=0)) if enabled else None
    lane = SlowLane(st, [SLOW], present=lambda m: True, scope=lambda: ())
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.storage = StorageState(cfg, store=st, scheduler=sch, lane=lane)
    if not enabled:
        app.state.storage.statvfs = StatvfsCache(statvfs=vfs, ttl=0)
    return TestClient(app), st, lane, vfs


def rows(api):
    r = api.get("/api/storage/mounts", headers=GOOD)
    assert r.status_code == 200
    return {m["mount"]: m for m in r.json()["mounts"]}


def test_a_marked_drive_is_listed_from_stored_values_only(tmp_path, monkeypatch):
    api, st, lane, vfs = make(tmp_path, monkeypatch)
    st.set_drive_state(SLOW, answered=1_000, silent_since=2_000)
    st.set_lane(SLOW, next_round=9_000, sizes='{"total": 4000, "used": 3000, "free": 900, "inodes_used": 7}',
                sizes_at=1_000, hung_row=1, outcome="gave up on /mnt/slowtest/x", outcome_at=1_500)
    st.start_round(SLOW)
    lane.load()
    t0 = time.monotonic()
    ms = rows(api)
    assert time.monotonic() - t0 < 1.0
    assert list(ms) == MOUNTS + [SLOW]
    r = ms[SLOW]
    assert SLOW not in vfs.calls and vfs.calls                       # the other drives were asked, not this one
    assert r["schedule"] == "slow" and r["present"] is True and r["slug"] == "_mnt_slowtest"
    assert r["df"] == {"total": 4000, "used": 3000, "free": 900}
    assert r["silent_since"] == 2_000 and r["suggest_slow"] is False and r["netdata_chart"] is None
    s = r["slow"]
    assert s["state"] == "not answering" and s["answered"] == 1_000 and s["silent_since"] == 2_000
    assert s["sizes_at"] == 1_000 and s["hung_in_row"] == 1 and s["outcome"].startswith("gave up")
    assert s["round"] == {"started": s["round"]["started"], "level": 0, "read": 0, "left": 1, "gave_up": 0,
                          "parts": 0}
    assert s["next_round"] is None                                   # a round is in progress
    assert r["scan"]["state"] == "running" and r["scan"]["dirs"] == 0 and r["scan"]["by"] == "schedule"
    assert set(r["scan"]) == {"state", "started", "dirs", "files", "bytes", "path", "by"}   # today's SPA shape


def test_an_unmounted_marked_drive(tmp_path, monkeypatch):
    api, st, lane, vfs = make(tmp_path, monkeypatch, mounted=False)
    st.set_lane(SLOW, next_round=9_000, sizes='{"total": 4000, "used": 3000, "free": 900, "inodes_used": 7}')
    lane.load()
    r = rows(api)[SLOW]
    assert r["present"] is False and r["df"] is None and r["scan"] == {"state": "idle"}
    assert r["slow"]["next_round"] == 9_000 and r["slow"]["round"] is None and SLOW not in vfs.calls


def test_scan_and_cancel_go_to_the_lane(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    api, st, lane, vfs = make(tmp_path, monkeypatch)
    lane.load()
    body = {"mount": SLOW}
    r = api.post("/api/storage/scan", json=body, headers=POST_OK)
    assert r.status_code == 202 and r.json() == {"queued": True, "position": 1}
    assert lane.drives[SLOW].requested and lane.drives[SLOW].by == "op@example.test"
    assert api.post("/api/storage/scan", json=body, headers=POST_OK).status_code == 409
    assert rows(api)[SLOW]["scan"] == {"state": "queued", "position": 0, "by": "op@example.test"}
    assert api.app.state.storage.scheduler.queue_list() == []        # not in the ordinary queue
    r = api.post("/api/storage/scan/cancel", json=body, headers=POST_OK)
    assert r.status_code == 200 and not lane.drives[SLOW].requested
    assert api.post("/api/storage/scan/cancel", json=body, headers=POST_OK).status_code == 409
    audit = [x.getMessage() for x in caplog.records if x.name == "panescope.audit"]
    assert any("storage.scan" in a and SLOW in a for a in audit) and any("storage.cancel" in a for a in audit)


def test_disabled_scheduler_lists_but_refuses(tmp_path, monkeypatch):
    api, st, lane, vfs = make(tmp_path, monkeypatch, enabled=False)
    lane.load()
    assert rows(api)[SLOW]["schedule"] == "slow"
    assert api.post("/api/storage/scan", json={"mount": SLOW}, headers=POST_OK).status_code == 503
    assert api.post("/api/storage/scan/cancel", json={"mount": SLOW}, headers=POST_OK).status_code == 503


def test_tree_trend_and_scans_of_a_marked_drive(tmp_path, monkeypatch):
    api, st, lane, vfs = make(tmp_path, monkeypatch)
    q = {"mount": SLOW}
    assert api.get("/api/storage/tree", params=q, headers=GOOD).status_code == 404    # known, no scan yet
    assert api.get("/api/storage/scans", params=q, headers=GOOD).json() == {"scans": []}
    root = {"n": SLOW, "k": "d", "s": 300 << 20, "f": 2, "d": 2, "t": 1,
            "c": [{"n": "data", "k": "d", "s": 300 << 20, "f": 2, "d": 0, "t": 1},
                  {"n": "stuck", "k": "g", "s": 0, "f": 0, "d": 0, "t": 1}]}
    now = int(time.time())
    sid = st.insert_scan(SLOW, "schedule", status="ok", started=now - 100, finished=now - 10, scanned=root["s"],
                         reason="gave up on 1 folder")
    rel = st.tree_rel(SLOW, sid)
    scan_mod.write_tree(str(st.tree_abs(rel)), SLOW, sid, root, [], [f"{SLOW}/stuck"])
    st.update_scan(sid, tree_file=rel)
    st.insert_dir_sizes(sid, dir_size_rows(root, SLOW))
    t = api.get("/api/storage/tree", params=q, headers=GOOD).json()
    kinds = {c["name"]: c["kind"] for c in t["node"]["children"]}
    assert kinds == {"data": "dir", "stuck": "gave_up"} and t["scan"]["reason"] == "gave up on 1 folder"
    tr = api.get("/api/storage/trend", params={**q, "path": f"{SLOW}/data"}, headers=GOOD).json()
    assert [p["size"] for p in tr["points"]] == [300 << 20]
    assert api.get("/api/storage/scans", params=q, headers=GOOD).json()["scans"][0]["id"] == sid
    assert rows(api)[SLOW]["last_ok"]["id"] == sid
    assert api.get("/api/storage/tree", params={"mount": "/mnt/other"}, headers=GOOD).status_code == 422


def test_lifespan_loads_and_stops_the_lane(tmp_path, monkeypatch):
    api, st, lane, vfs = make(tmp_path, monkeypatch)
    lane.part_argv = lambda m, db: ["true"]
    lane.probe_argv = lambda m: ["false"]
    with api:
        assert lane.loaded and lane._task is not None
    assert lane._task is None
