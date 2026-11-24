"""/api/storage routes: shapes, validation (D44), compare (D45), POSTs, security (D8/D24) and audit."""
import json
import logging
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.routers.storage import StorageConfig, StorageState
from panescope.storage import scan as scan_mod
from panescope.storage.scheduler import Scheduler, parse_docker_df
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
    assert set(root) == {"mount", "slug", "schedule", "present", "df", "last", "last_ok", "scan", "netdata_chart"}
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
