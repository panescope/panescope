"""/api/storage routes: shapes, validation (D44), compare (D45), POSTs, security (D8/D24) and audit."""
import json
import logging
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.routers import storage as mounts_router
from panescope.routers.storage import StorageConfig, StorageState
from panescope.storage import scan as scan_mod
from panescope.storage.scheduler import LEFT_REASON, Scheduler, StatvfsCache, parse_docker_df
from panescope.storage.store import Store, dir_size_rows
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
POST_OK = {**GOOD, "Origin": ORIGIN, "X-Auth-Email": "op@example.test"}
MIB = 1 << 20
NOW = int(time.time())
FIXTURES = Path(__file__).parent / "fixtures" / "storage"
MOUNTS = ["/", "/scratch", "/srv/media"]


def n(name, size, kids=(), k="d", t=100):
    node = {"n": name, "k": k, "s": size, "f": 1, "d": len(kids), "t": t}
    if kids:
        node["c"] = sorted(kids, key=lambda c: -c["s"])
    return node


def root_tree(home):
    return n("/", 1000 * MIB + home, [n("home", home, [n("alice", home)]),
                                      n("var", 1000 * MIB, [n("lib", 1000 * MIB, [n("docker", 0, k="x")])]),
                                      n("mnt", 0, k="m")])


def add(st, mount, root, ts, docker=None):
    sid = st.insert_scan(mount, "schedule", status="ok", started=ts - 100, finished=ts, scanned=root["s"],
                         files=root["f"], dirs=root["d"], denied=0, df_used=root["s"] * 2, df_total=root["s"] * 4,
                         docker=json.dumps(docker) if docker else None,
                         docker_total=docker["total"] if docker else None)
    rel = st.tree_rel(mount, sid)
    scan_mod.write_tree(str(st.tree_abs(rel)), mount, sid, root, [])
    st.update_scan(sid, tree_file=rel)
    st.insert_dir_sizes(sid, dir_size_rows(root, mount))
    return sid


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    st = Store(tmp_path_factory.mktemp("storage"))
    st.open()
    docker = parse_docker_df((FIXTURES / "docker_df.json").read_text(), "/var/lib/docker")
    ids = [add(st, "/", root_tree(h * MIB), NOW - (3 - i) * 86400, docker)
           for i, h in enumerate((200, 300, 500))]
    st.insert_scan("/", "op@example.test", status="failed", reason="exit 1: x", started=NOW - 10, finished=NOW - 5)
    st.ids = ids
    return st


def make_app(store, *, enabled=True):
    cfg = StorageConfig(enabled=enabled, dir=store.dir, mounts=MOUNTS, weekly=["/mnt/backup"], hour=4,
                        cap_bytes=1 << 30)
    sch = None
    if enabled:
        sch = Scheduler(store, mounts=MOUNTS, weekly=["/mnt/backup"], scanner_argv=lambda *a: ["true"])
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.storage = StorageState(cfg, store=store, scheduler=sch)
    return app


@pytest.fixture
def api(store):
    return TestClient(make_app(store))


def get(api, url, **params):
    return api.get(url, params=params, headers=GOOD)


# --- /mounts ----------------------------------------------------------------------------------

def test_mounts_shape(api, store):
    r = get(api, "/api/storage/mounts")
    assert r.status_code == 200
    body = r.json()
    assert body["queue"] == [] and isinstance(body["ts"], int)
    ms = {m["mount"]: m for m in body["mounts"]}
    assert list(ms) == MOUNTS + ["/mnt/backup"]
    root = ms["/"]
    assert set(root) == {"mount", "slug", "schedule", "present", "df", "last", "last_ok", "scan", "netdata_chart",
                         "silent_since", "suggest_slow", "slow"}
    assert root["silent_since"] is None and root["suggest_slow"] is False and root["slow"] is None
    assert root["slug"] == "root" and root["schedule"] == "daily" and root["present"] is True
    assert set(root["df"]) == {"total", "used", "free"} and root["df"]["total"] > 0
    assert root["last"]["status"] == "failed" and root["last_ok"]["id"] == store.ids[-1]
    assert "docker" not in root["last_ok"] and "tree_file" not in root["last_ok"]
    assert root["scan"] == {"state": "idle"}
    weekly = ms["/mnt/backup"]
    assert weekly["schedule"] == "weekly" and weekly["last"] is None and weekly["last_ok"] is None
    if not weekly["present"]:
        assert weekly["df"] is None
    assert ms["/scratch"]["slug"] == "_scratch"


# --- /mounts: drives that do not answer --------------------------------------------------------

class GatedVfs:
    """statvfs that waits on a gate for the paths in ``hung`` (a drive that does not answer)."""

    def __init__(self, hung):
        self.hung, self.gate, self.calls = set(hung), threading.Event(), []

    def __call__(self, path):
        self.calls.append(path)
        if path in self.hung:
            self.gate.wait(30)
        return os.statvfs("/")


def hung_app(tmp_path, monkeypatch, hung, wait=0.5):
    st = Store(tmp_path / "st")
    st.open()
    monkeypatch.setattr(mounts_router.scan_mod, "mount_points", lambda *a: {"/scratch", "/srv/media"})
    vfs = GatedVfs(hung)
    cfg = StorageConfig(enabled=False, dir=st.dir, mounts=MOUNTS, weekly=[], hour=4, cap_bytes=1 << 30)
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.storage = StorageState(cfg, store=st)
    app.state.storage.statvfs = StatvfsCache(wait=wait, ttl=0, statvfs=vfs)
    return TestClient(app), st, vfs


def rows(api):
    return {m["mount"]: m for m in get(api, "/api/storage/mounts").json()["mounts"]}


def test_mounts_ask_statvfs_side_by_side(tmp_path, monkeypatch):
    api, st, vfs = hung_app(tmp_path, monkeypatch, MOUNTS, wait=0.5)
    try:
        t = time.monotonic()
        ms = rows(api)
        took = time.monotonic() - t
        assert took < 1.2, took                       # three drives that hang cost one wait, not three
        assert all(ms[m]["df"] is None and ms[m]["present"] for m in MOUNTS)
    finally:
        vfs.gate.set()


def test_mounts_store_since_when_a_drive_does_not_answer(tmp_path, monkeypatch):
    api, st, vfs = hung_app(tmp_path, monkeypatch, {"/scratch"}, wait=0.3)
    clock = [1_000_000]
    monkeypatch.setattr(mounts_router, "_now", lambda: clock[0])
    try:
        ms = rows(api)
        assert ms["/scratch"]["silent_since"] == 1_000_000 and ms["/scratch"]["suggest_slow"] is True
        assert ms["/scratch"]["df"] is None
        assert ms["/"]["silent_since"] is None and ms["/"]["suggest_slow"] is False and ms["/"]["df"]
        assert ms["/srv/media"]["silent_since"] is None
        row = st.drive_state("/scratch")
        assert row["silent_since"] == 1_000_000 and row["answered"] is None
        assert st.drive_state("/")["answered"] == 1_000_000 and st.drive_state("/")["silent_since"] is None
        clock[0] += 120
        assert rows(api)["/scratch"]["silent_since"] == 1_000_000      # the first moment stays
        # a restart (a new store and cache on the same database, the drive still hung) keeps it
        st2 = Store(st.dir)
        st2.open()
        app2 = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
        app2.state.storage = StorageState(api.app.state.storage.config, store=st2)
        app2.state.storage.statvfs = StatvfsCache(wait=0.3, ttl=0, statvfs=vfs)
        assert rows(TestClient(app2))["/scratch"]["silent_since"] == 1_000_000
        st2.close()
        vfs.gate.set()
        for _ in range(100):                                          # the stuck call ends
            if not any(t.is_alive() for t in api.app.state.storage.statvfs._stuck.values()):
                break
            time.sleep(0.02)
        clock[0] += 60
        ms = rows(api)
        assert ms["/scratch"]["silent_since"] is None and ms["/scratch"]["suggest_slow"] is False
        assert ms["/scratch"]["df"] is not None
        assert st.drive_state("/scratch") == {"mount": "/scratch", "answered": 1_000_180, "silent_since": None,
                                              "scanner_pid": None, "scanner_start": None}
    finally:
        vfs.gate.set()


def test_mounts_answered_is_written_at_most_every_ten_minutes(tmp_path, monkeypatch):
    api, st, vfs = hung_app(tmp_path, monkeypatch, set())
    clock = [2_000_000]
    monkeypatch.setattr(mounts_router, "_now", lambda: clock[0])
    rows(api)
    assert st.drive_state("/")["answered"] == 2_000_000
    clock[0] += mounts_router.ANSWER_EVERY - 1
    rows(api)
    assert st.drive_state("/")["answered"] == 2_000_000
    clock[0] += 1
    rows(api)
    assert st.drive_state("/")["answered"] == 2_000_000 + mounts_router.ANSWER_EVERY


def test_mounts_since_cleared_when_the_drive_is_unmounted(tmp_path, monkeypatch):
    api, st, vfs = hung_app(tmp_path, monkeypatch, set())
    st.set_drive_state("/scratch", silent_since=5)
    monkeypatch.setattr(mounts_router.scan_mod, "mount_points", lambda *a: set())
    ms = rows(api)
    assert ms["/scratch"]["present"] is False and ms["/scratch"]["silent_since"] is None
    assert st.drive_state("/scratch")["silent_since"] is None


@pytest.mark.parametrize("status,reason,want", [
    ("failed", "stalled: no progress for 10 min", True), ("skipped", "unreadable", True),
    ("skipped", LEFT_REASON, True), ("failed", "exit 1: x", False), ("skipped", "absent", False),
    ("ok", None, False), ("failed", "timeout after 10800 s", False)])
def test_mounts_suggest_marking_after_a_scan_given_up_on_the_drive(tmp_path, monkeypatch, status, reason, want):
    api, st, vfs = hung_app(tmp_path, monkeypatch, set())
    st.insert_scan("/srv/media", "schedule", status=status, reason=reason, started=NOW - 10, finished=NOW - 5)
    ms = rows(api)
    assert ms["/srv/media"]["suggest_slow"] is want and ms["/srv/media"]["silent_since"] is None
    assert ms["/scratch"]["suggest_slow"] is False


# --- /tree ------------------------------------------------------------------------------------

def test_tree_root_depth1(api, store):
    r = get(api, "/api/storage/tree", mount="/")
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["mount"] == "/" and b["scan"]["id"] == store.ids[-1] and b["compare"] is None
    assert b["removed"] == [] and b["crumbs"] == [{"name": "/", "path": "/"}]
    node = b["node"]
    assert node["name"] == "/" and node["path"] == "/" and node["kind"] == "dir"
    assert [c["name"] for c in node["children"]] == ["var", "home", "mnt"]
    assert all("children" not in c for c in node["children"])
    assert "delta" not in node


def test_tree_docker_and_depth2(api):
    b = get(api, "/api/storage/tree", mount="/", path="/var/lib", depth=2).json()
    d = b["node"]["children"][0]
    assert d["kind"] == "denied" and d["size"] > 90 * 10 ** 9
    assert {c["name"] for c in d["children"]} == {"containers", "images", "build cache"}
    assert b["crumbs"][-1] == {"name": "lib", "path": "/var/lib"}


def test_tree_compare(api, store):
    b = get(api, "/api/storage/tree", mount="/", path="/home", compare="prev").json()
    assert b["compare"]["id"] == store.ids[1]
    assert b["node"]["delta"] == 200 * MIB and b["node"]["children"][0]["delta"] == 200 * MIB
    b = get(api, "/api/storage/tree", mount="/", path="/home", compare="1d").json()
    assert b["compare"]["id"] == store.ids[1]
    b = get(api, "/api/storage/tree", mount="/", path="/home", compare="7d").json()
    assert b["compare"] is None and "delta" not in b["node"]
    b = get(api, "/api/storage/tree", mount="/", path="/home", compare=str(store.ids[0])).json()
    assert b["compare"]["id"] == store.ids[0] and b["node"]["delta"] == 300 * MIB
    b = get(api, "/api/storage/tree", mount="/", scan=str(store.ids[0]), compare="prev").json()
    assert b["scan"]["id"] == store.ids[0] and b["compare"] is None


@pytest.mark.parametrize("params,status", [
    ({"mount": "/nope"}, 422),
    ({"mount": "/scratch/"}, 422),
    ({"mount": "/", "path": "/home/../etc"}, 422),
    ({"mount": "/", "path": "/home/.."}, 422),
    ({"mount": "/", "path": "//home"}, 422),
    ({"mount": "/", "path": "/home/./alice"}, 422),
    ({"mount": "/", "path": "/home\0x"}, 422),
    ({"mount": "/scratch", "path": "/home"}, 422),            # another mount's path
    ({"mount": "/scratch", "path": "/scratchx"}, 422),
    ({"mount": "/", "path": "/" + "a" * 5000}, 422),
    ({"mount": "/", "path": "/nope"}, 404),
    ({"mount": "/", "path": "/mnt/inner"}, 404),
    ({"mount": "/", "path": "/%2e%2e"}, 404),                 # a literal name, never decoded twice
    ({"mount": "/", "scan": "abc"}, 422),
    ({"mount": "/", "scan": "-1"}, 422),
    ({"mount": "/", "scan": "999999"}, 404),
    ({"mount": "/", "compare": "2d"}, 422),
    ({"mount": "/", "compare": "999999"}, 404),
    ({"mount": "/", "depth": 3}, 422),
    ({"mount": "/", "depth": 0}, 422),
    ({"mount": "/scratch"}, 404),                              # no scan yet
    ({}, 422),
])
def test_tree_validation(api, params, status):
    assert get(api, "/api/storage/tree", **params).status_code == status


def test_tree_url_encoded_traversal(api):
    r = api.get("/api/storage/tree?mount=%2F&path=%2Fhome%2F%2E%2E%2Fetc", headers=GOOD)
    assert r.status_code == 422
    r = api.get("/api/storage/tree?mount=%2F&path=%2Fhome%2Falice", headers=GOOD)
    assert r.status_code == 200 and r.json()["node"]["name"] == "alice"


def test_tree_scan_of_other_mount_is_404(api, store):
    assert get(api, "/api/storage/tree", mount="/scratch", scan=str(store.ids[0])).status_code == 404


# --- /trend, /scans -----------------------------------------------------------------------------

def test_trend(api):
    b = get(api, "/api/storage/trend", mount="/", path="/home/alice").json()
    assert b["path"] == "/home/alice" and [p["size"] for p in b["points"]] == [200 * MIB, 300 * MIB, 500 * MIB]
    assert get(api, "/api/storage/trend", mount="/", path="/home/nope").json()["points"] == []
    b = get(api, "/api/storage/trend", mount="/", path="/home/alice", after=-86400 - 3600).json()
    assert len(b["points"]) == 1
    assert get(api, "/api/storage/trend", mount="/", after=5).status_code == 422
    assert get(api, "/api/storage/trend", mount="/", path="/../x").status_code == 422
    assert get(api, "/api/storage/trend", mount="/x").status_code == 422


def test_scans(api, store):
    b = get(api, "/api/storage/scans", mount="/").json()
    assert [s["status"] for s in b["scans"]] == ["failed", "ok", "ok", "ok"]
    assert "docker" not in b["scans"][0] and b["scans"][1]["docker_total"] > 0
    assert len(get(api, "/api/storage/scans", limit=2).json()["scans"]) == 2
    assert get(api, "/api/storage/scans", mount="/scratch").json() == {"scans": []}
    for p in ({"limit": 0}, {"limit": 501}, {"mount": "/etc"}):
        assert get(api, "/api/storage/scans", **p).status_code == 422


# --- POSTs ------------------------------------------------------------------------------------

def post(api, url, body, headers=POST_OK):
    return api.post(url, json=body, headers=headers)


def test_scan_queue_conflict_cancel(api, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    r = post(api, "/api/storage/scan", {"mount": "/scratch"})
    assert r.status_code == 202 and r.json() == {"queued": True, "position": 1}
    assert post(api, "/api/storage/scan", {"mount": "/srv/media"}).json()["position"] == 2
    assert post(api, "/api/storage/scan", {"mount": "/scratch"}).status_code == 409
    m = {x["mount"]: x for x in get(api, "/api/storage/mounts").json()["mounts"]}
    assert m["/scratch"]["scan"] == {"state": "queued", "position": 1, "by": "op@example.test"}
    assert get(api, "/api/storage/mounts").json()["queue"] == ["/scratch", "/srv/media"]
    assert post(api, "/api/storage/scan/cancel", {"mount": "/scratch"}).json() == {"cancelled": True}
    assert post(api, "/api/storage/scan/cancel", {"mount": "/scratch"}).status_code == 409
    audit = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert any("op@example.test storage.scan" in a and '"mount": "/scratch"' in a for a in audit)
    assert any("op@example.test storage.cancel" in a for a in audit)


@pytest.mark.parametrize("body", [{"mount": "/etc"}, {"mount": "/scratch/x"}, {}, {"mount": 5},
                                  {"mount": "/" * 5000}])
def test_scan_unknown_mount_422(api, body):
    assert post(api, "/api/storage/scan", body).status_code == 422
    assert post(api, "/api/storage/scan/cancel", body).status_code == 422


def test_scan_disabled_503(store):
    api = TestClient(make_app(store, enabled=False))
    assert post(api, "/api/storage/scan", {"mount": "/"}).status_code == 503
    assert post(api, "/api/storage/scan/cancel", {"mount": "/"}).status_code == 503
    assert post(api, "/api/storage/scan", {"mount": "/etc"}).status_code == 422
    assert get(api, "/api/storage/tree", mount="/").status_code == 200     # reads still work
    assert get(api, "/api/storage/mounts").json()["queue"] == []


# --- security ---------------------------------------------------------------------------------

GETS = ["/api/storage/mounts", "/api/storage/tree?mount=/", "/api/storage/trend?mount=/",
        "/api/storage/scans"]
POSTS = ["/api/storage/scan", "/api/storage/scan/cancel"]


@pytest.mark.parametrize("path", GETS + POSTS)
def test_secret_required(api, path):
    for headers, status in (({}, 401), ({"X-Panescope-Secret": "wrong"}, 403)):
        if path in POSTS:
            r = api.post(path, json={"mount": "/"}, headers={**headers, "Origin": ORIGIN})
        else:
            r = api.get(path, headers=headers)
        assert r.status_code == status


@pytest.mark.parametrize("path", POSTS)
def test_post_origin_and_json(api, path, caplog):
    caplog.set_level(logging.WARNING, logger="panescope.security")
    assert api.post(path, json={"mount": "/"}, headers=GOOD).status_code == 403
    assert api.post(path, json={"mount": "/"}, headers={**GOOD, "Origin": "https://evil.example"}).status_code == 403
    assert api.post(path, content=b"mount=/", headers={**GOOD, "Origin": ORIGIN,
                                                        "Content-Type": "application/x-www-form-urlencoded"}
                    ).status_code == 415
    assert api.post(path, headers={**GOOD, "Origin": ORIGIN}).status_code == 415
    assert any("bad origin" in r.getMessage() for r in caplog.records)


def test_gets_need_no_origin(api):
    for p in GETS:
        assert api.get(p, headers=GOOD).status_code in (200, 404)
