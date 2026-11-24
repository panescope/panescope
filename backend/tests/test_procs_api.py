"""History queries + /api/system process routes: validation, SQL-ish input, series switch, security."""
import time

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.procs import history
from panescope.procs.recorder import DAY, ProcsState, Recorder
from panescope.routers.procs import resolve_range
from tests.conftest import ORIGIN, SECRET
from tests.procfake import BOOT_ID
from tests.test_procs_recorder import mkrow

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
NOW = (int(time.time()) // 300) * 300
WEIRD = "bash -c 'echo ünïcødé'; DROP TABLE procs; --"


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = tmp_path_factory.mktemp("hist") / "rec.sqlite"
    r = Recorder(path, gpus=None)
    r.open()
    old = NOW - 40 * DAY
    for k in range(0, 3600, 30):   # an old run, 40 days ago (only aggregates survive)
        r.write(old + k, [mkrow(13, start_ticks=5, cmd="python train.py --lr 1e-3", cpu=10, rss=500,
                                project="solo")], BOOT_ID)
    for k in range(-7200, 0, 30):  # the last 2 hours
        rows = [mkrow(10, cmd="python train.py --lr 1e-3", cpu=50, rss=2000 + (k % 600), gpu_mem=1 << 30,
                      gpus=[0], project="solo", cwd="/home/alice/Projects/solo", io=(1000.0, 10.0)),
                mkrow(11, user="bob", cmd="python eval_100%_done.py", cpu=5, rss=9000, gpu_mem=2 << 30,
                      gpus=[1], project="coll/a", guessed=True, container="web"),
                mkrow(12, user="root", cmd=WEIRD, cpu=1, rss=10)]
        r.write(NOW + k, rows, BOOT_ID)
    r.housekeeping(NOW - 600)   # last 10 min stay raw-only (not rolled up yet)
    r.close()
    return path


@pytest.fixture
def api(db):
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.procs = ProcsState(enabled=True, db_path=db)
    return TestClient(app)


def get(api, path, **params):
    return api.get(path, params=params, headers=GOOD)


# --- validation helpers --------------------------------------------------------------------

def test_resolve_range_rules():
    now = 1_790_000_000
    assert resolve_range(None, None, now) == (now - 86400, now)
    assert resolve_range(-900, 0, now) == (now - 900, now)
    assert resolve_range(-900, -60, now) == (now - 900, now - 60)
    assert resolve_range(1_600_000_000, 1_600_000_100, now) == (1_600_000_000, 1_600_000_100)
    assert resolve_range(1_600_000_000, None, now) == (1_600_000_000, now)
    for a, b in [(-34_560_001, 0), (5, 0), (1_000_000, 0), (-60, -900), (0, 0), (-60, -60),
                 (1_600_000_100, 1_600_000_000), (-900, 7)]:
        with pytest.raises(Exception) as e:
            resolve_range(a, b, now)
        assert e.value.status_code == 422


def test_like_pattern_escapes():
    assert history.like_pattern("100%_x\\") == "%100\\%\\_x\\\\%"


# --- search -----------------------------------------------------------------------------------

def test_search_default_range_and_sort(api):
    r = get(api, "/api/system/history/search")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 3                              # the 40-day-old run is outside 24 h
    assert [p["pid"] for p in body["procs"]] == [10, 11, 12]   # by cpu_avg
    p10 = body["procs"][0]
    assert p10["cpu_avg"] == 50.0 and p10["samples"] == 240 and p10["gpus"] == [0]
    assert p10["gpu_mem_max"] == 1 << 30 and p10["alive"] is False and p10["project"] == "solo"
    assert p10["io_read"] == 1000 * 30 * 240 and p10["io_write"] == 10 * 30 * 240
    assert body["procs"][2]["io_read"] is None
    assert [p["pid"] for p in get(api, "/api/system/history/search", sort="rss").json()["procs"]] == [11, 10, 12]
    assert [p["pid"] for p in get(api, "/api/system/history/search", sort="gpu").json()["procs"]] == [11, 10, 12]
    page = get(api, "/api/system/history/search", limit=1, offset=1).json()
    assert page["total"] == 3 and [p["pid"] for p in page["procs"]] == [11]


@pytest.mark.parametrize("q,pids", [
    ("TRAIN.PY", [10]),               # case-insensitive
    ("100%", [11]),                   # % is literal
    ("%", [11]),
    ("_", [11]),                      # _ is literal (only "eval_100%_done" has one)
    ("'; DROP", [12]),
    ("'; DROP TABLE procs; --", [12]),
    ("ünïcødé", [12]),
    ('"', []),
    ("\\", []),
    ("x" * 200, []),
])
def test_search_q_sqlish_values(api, q, pids):
    r = get(api, "/api/system/history/search", q=q)
    assert r.status_code == 200, r.text
    assert sorted(p["pid"] for p in r.json()["procs"]) == pids
    # the DB is intact afterwards
    assert get(api, "/api/system/history/search").json()["total"] == 3


def test_search_filters(api):
    s = lambda **kw: sorted(p["pid"] for p in get(api, "/api/system/history/search", **kw).json()["procs"])
    assert s(user="bob") == [11]
    assert s(project="coll/a") == [11]
    assert s(container="web") == [11]
    assert s(gpu="0") == [10] and s(gpu="1") == [11] and s(gpu="any") == [10, 11]
    assert s(user="nobody") == []
    assert s(user="' OR 1=1 --") == []


def test_search_long_range_mixes_raw_and_aggregates(api):
    r = get(api, "/api/system/history/search", after=-45 * DAY, q="train.py").json()
    assert sorted(p["pid"] for p in r["procs"]) == [10, 13]
    p13 = next(p for p in r["procs"] if p["pid"] == 13)
    assert p13["samples"] == 120 and p13["cpu_avg"] == 10.0     # from samples_5m only
    p10 = next(p for p in r["procs"] if p["pid"] == 10)
    assert p10["samples"] == 240                                # raw + rolled, no double count


@pytest.mark.parametrize("params", [
    {"q": "x" * 201}, {"user": "u" * 65}, {"project": "p" * 65}, {"container": "c" * 65},
    {"gpu": "2"}, {"gpu": "all"}, {"sort": "name"}, {"limit": 0}, {"limit": 201}, {"offset": -1},
    {"offset": 100_001}, {"after": 5}, {"after": "abc"}, {"after": -60, "before": -120},
    {"after": -34_560_001}, {"before": 12},
])
def test_search_invalid_422(api, params):
    assert get(api, "/api/system/history/search", **params).status_code == 422


# --- proc detail / series ---------------------------------------------------------------------------

def _pid_id(api, pid, **kw):
    return next(p["id"] for p in get(api, "/api/system/history/search", after=-45 * DAY, **kw).json()["procs"]
                if p["pid"] == pid)


def test_proc_detail_raw_series(api):
    pid = _pid_id(api, 10)
    r = get(api, f"/api/system/history/proc/{pid}", after=-3 * 3600)
    assert r.status_code == 200
    body = r.json()
    s = body["series"]
    assert s["resolution"] == 30 and len(s["ts"]) == 240 and "cpu_max" not in s
    assert s["ts"] == sorted(s["ts"]) and set(s["cpu"]) == {50.0} and s["io_read"][0] == 1000.0
    assert body["proc"]["pid"] == 10 and body["proc"]["samples"] == 240


def test_proc_detail_agg_series_over_3_days(api):
    pid = _pid_id(api, 10)
    s = get(api, f"/api/system/history/proc/{pid}", after=-4 * DAY).json()["series"]
    assert s["resolution"] == 300
    assert len(s["ts"]) == 24 and all(t % 300 == 0 for t in s["ts"])   # 2 h of buckets, incl. the raw tail
    assert s["ts"] == sorted(s["ts"]) and len(set(s["ts"])) == 24
    assert set(s["cpu"]) == {50.0} and set(s["cpu_max"]) == {50.0} and len(s["rss_max"]) == 24


def test_proc_detail_agg_series_outside_raw_retention(api):
    pid = _pid_id(api, 13)
    s = get(api, f"/api/system/history/proc/{pid}", after=NOW - 41 * DAY, before=NOW - 39 * DAY).json()["series"]
    assert s["resolution"] == 300 and len(s["ts"]) == 12 and set(s["cpu"]) == {10.0}


def test_proc_detail_without_range_uses_process_lifetime(api):
    # A run that ended 40 days ago must not open on an empty last-24 h window.
    pid = _pid_id(api, 13)
    body = get(api, f"/api/system/history/proc/{pid}").json()
    s = body["series"]
    assert s["resolution"] == 300 and len(s["ts"]) == 12 and set(s["cpu"]) == {10.0}
    assert body["proc"]["samples"] > 0


def test_proc_unknown_404_and_bad_id_422(api):
    assert get(api, "/api/system/history/proc/999999").status_code == 404
    assert get(api, "/api/system/history/proc/abc").status_code == 422


# --- runs / facets / recorder ---------------------------------------------------------------------------

def test_runs(api):
    r = get(api, "/api/system/history/runs", cmd_key="python train.py --lr 1e-3", after=-45 * DAY).json()
    assert [p["pid"] for p in r["runs"]] == [10, 13]           # newest first
    assert get(api, "/api/system/history/runs", cmd_key="python train.py --lr 1e-3").json()["runs"][0]["pid"] == 10
    assert get(api, "/api/system/history/runs", cmd_key=WEIRD).json()["runs"][0]["pid"] == 12
    assert get(api, "/api/system/history/runs", cmd_key="%").json() == {"runs": []}
    assert get(api, "/api/system/history/runs").status_code == 422
    assert get(api, "/api/system/history/runs", cmd_key="x" * 301).status_code == 422


def test_facets(api):
    r = get(api, "/api/system/history/facets").json()
    assert r == {"users": ["alice", "bob", "root"], "projects": ["coll/a", "solo"], "containers": ["web"]}


def test_recorder_status(api, db):
    r = get(api, "/api/system/recorder").json()
    assert r["enabled"] is True and r["db_path"] == str(db) and r["cap_bytes"] == 2 << 30
    assert {"db_bytes", "oldest_raw", "oldest_agg", "last_sample", "last_duration_ms", "rows_raw",
            "rows_agg", "procs"} <= r.keys()


def test_history_503_when_disabled_or_missing(tmp_path):
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.procs = ProcsState(enabled=False, db_path=tmp_path / "none.sqlite")
    c = TestClient(app)
    for path in ("/api/system/history/search", "/api/system/history/proc/1", "/api/system/history/facets",
                 "/api/system/history/runs?cmd_key=x"):
        assert c.get(path, headers=GOOD).status_code == 503
    assert c.get("/api/system/recorder", headers=GOOD).json()["enabled"] is False
    app.state.procs = ProcsState(enabled=True, db_path=tmp_path / "none.sqlite")   # not created yet
    assert c.get("/api/system/history/search", headers=GOOD).status_code == 503
    assert not (tmp_path / "none.sqlite").exists()   # read-only open never creates it


# --- live processes --------------------------------------------------------------------------------------

class FakeLive:
    def __init__(self):
        self.calls = []

    def get(self, sort="cpu", limit=50, user=None):
        self.calls.append((sort, limit, user))
        return {"ts": 1.0, "interval": 2.0, "procs": []}


def test_processes_route(api):
    fake = api.app.state.procs.live = FakeLive()
    assert get(api, "/api/system/processes").json() == {"ts": 1.0, "interval": 2.0, "procs": []}
    get(api, "/api/system/processes", sort="gpu", limit=200, user="bob")
    assert fake.calls == [("cpu", 50, None), ("gpu", 200, "bob")]
    for bad in ({"sort": "name"}, {"limit": 0}, {"limit": 201}, {"user": "u" * 65}):
        assert get(api, "/api/system/processes", **bad).status_code == 422


def test_live_top_on_fake_proc(tmp_path):
    from panescope.procs import scan
    from panescope.procs.recorder import LiveTop
    from tests.procfake import FakeNv, FakeProc
    from panescope.procs.gpu import Gpus
    from panescope.procs.scan import GIB
    fp = FakeProc(tmp_path / "proc")
    fp.add(10, comm="big", rss=3 * GIB, argv=["python", "x" * 400])
    fp.add(11, comm="gpu", rss=GIB)
    fp.add(12, comm="kw", ppid=2, argv=[])
    nv = FakeNv(compute={0: [(11, 5 << 30)], 1: [(11, 1 << 30)]})
    live = LiveTop(scanner_factory=lambda: scan.Scanner(str(fp.root)),
                   enricher=scan.Enricher(proc_root=str(fp.root), containers=scan.ContainerResolver(lambda: "")),
                   gpus=lambda: Gpus(nv), prime_wait=0, pane_source=lambda: {11: ("%2", "s:1.0")})
    out = live.get(sort="gpu", limit=5)
    assert [p["pid"] for p in out["procs"]] == [11, 10]
    p11, p10 = out["procs"]
    assert p11["gpu_mem"] == 6 << 30 and p11["gpus"] == [0, 1] and p11["pane"] == {"id": "%2", "target": "s:1.0"}
    assert len(p10["cmdline"]) == 300 and p10["cwd"] is None and p10["project"] is None
    assert [p["pid"] for p in live.get(sort="rss", limit=1)["procs"]] == [10]
    assert live.get(user="no-such-user-xyz")["procs"] == []



def test_live_pane_of_another_server_and_panes_from_every_watcher(tmp_path):
    """a process in a pane of another server links to that server's pane; the default's carry no server."""
    from types import SimpleNamespace
    from panescope.procs import scan
    from panescope.procs.recorder import LiveTop, panes_from_app
    from tests.procfake import FakeProc
    pane = lambda pid, pp, t, dead=False: {"id": pid, "target": t, "pane_pid": pp, "dead": dead}
    app = SimpleNamespace(state=SimpleNamespace(
        tmux=SimpleNamespace(model=SimpleNamespace(panes={"%0": pane("%0", 10, "d:0.0")})),
        tmux_servers=SimpleNamespace(_services={
            "other": SimpleNamespace(model=SimpleNamespace(panes={"%0": pane("%0", 11, "o:0.0"),
                                                                  "%1": pane("%1", 12, "o:1.0", dead=True)}))})))
    panes = panes_from_app(app)
    assert panes == {10: ("%0", "d:0.0", None), 11: ("%0", "o:0.0", "other")}
    fp = FakeProc(tmp_path / "proc")
    fp.add(10, comm="sh")
    fp.add(11, comm="sh")
    fp.add(20, comm="python", ppid=11)
    live = LiveTop(scanner_factory=lambda: scan.Scanner(str(fp.root)),
                   enricher=scan.Enricher(proc_root=str(fp.root), containers=scan.ContainerResolver(lambda: "")),
                   gpus=lambda: None, prime_wait=0, pane_source=lambda: panes)
    by = {p["pid"]: p["pane"] for p in live.get(limit=10)["procs"]}
    assert by[20] == {"id": "%0", "target": "o:0.0", "server": "other"}
    assert by[10] == {"id": "%0", "target": "d:0.0"}


# --- security ------------------------------------------------------------------------------------------------

ROUTES = ["/api/system/processes", "/api/system/history/search", "/api/system/history/proc/1",
          "/api/system/history/runs?cmd_key=x", "/api/system/history/facets", "/api/system/recorder"]


@pytest.mark.parametrize("path", ROUTES)
def test_routes_need_secret(client: TestClient, path):
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"X-Panescope-Secret": "nope"}).status_code == 403


@pytest.mark.parametrize("path", ROUTES)
def test_routes_are_get_only(api, path):
    r = api.post(path, headers={**GOOD, "Origin": ORIGIN, "Content-Type": "application/json"}, json={})
    assert r.status_code == 405
