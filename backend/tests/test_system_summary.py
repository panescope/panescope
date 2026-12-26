"""``GET /api/system/summary``: this machine in one small answer, also with a drive that hangs, no GPU, no
Netdata, no tmux, and over a member's link with ``sessions`` refused."""
import asyncio
import errno
import json
import os
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope.config import Settings
from panescope.main import create_app
from panescope.member import groups
from panescope.procs.gpu import Gpus
from panescope.routers import storage as storage_routes
from panescope.routers.storage import StorageConfig, StorageState
from panescope.storage.lane import SlowLane, lane_sizes_max_age
from panescope.storage.scheduler import StatvfsCache
from panescope.storage.store import Store
from panescope.system import mutes, summary
from panescope.system import netdata as nd
from tests.conftest import ORIGIN, SECRET
from tests.procfake import FakeNv
from tests.slowfake import HungDrive, bounded
from tests.test_member_serve import World, http

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
URL = "/api/system/summary"
KEYS = {"ts", "cpu", "memory", "gpus", "disks", "alarms", "refuses", "sessions"}
SLOW = "/mnt/slowtest"
GIB = 1 << 30


@pytest.fixture(autouse=True)
def _hard_bound():
    with bounded(30):
        yield


class Vfs:
    """statvfs by table: {path: (blocks, bfree, bavail)} in GiB; the paths in ``hung`` wait on ``gate``."""

    def __init__(self, sizes, hung=(), errors=None):
        self.sizes, self.hung, self.gate, self.calls = sizes, set(hung), threading.Event(), []
        self.errors = errors or {}

    def __call__(self, path):
        self.calls.append(path)
        if path in self.hung:
            self.gate.wait(20)
        if path in self.errors:
            raise OSError(self.errors[path], "statvfs")
        blocks, bfree, bavail = self.sizes.get(path, (100, 50, 50))
        return os.statvfs_result((GIB, GIB, blocks, bfree, bavail, 10, 5, 5, 0, 255))


def alarm(name, status):
    return {"id": 1, "name": name, "chart": "system.cpu", "status": status, "value_string": "1", "last_status_change": 5}


def netdata(handler):
    return nd.Netdata("http://127.0.0.1:1", transport=httpx.MockTransport(handler), gpu_probe=None)


def refused(request):
    raise httpx.ConnectError("refused")


def alarms_answer(*active):
    def handler(request):
        if request.url.path == "/api/v1/alarms":
            return httpx.Response(200, json={"now": int(time.time()), "latest_alarm_log_unique_id": 1,
                                             "alarms": {a["name"]: a for a in active}})
        return httpx.Response(200, json=[])
    return handler


def build(tmp_path, monkeypatch, *, mounts=("/", "/data"), vfs=None, slow=(), handler=refused, nv=None, wait=0.4):
    """An app whose storage, Netdata and NVML are fakes; ``app.vfs``, ``app.lane`` for the test."""
    monkeypatch.setattr(storage_routes.scan_mod, "mount_points", lambda *a: {*mounts, *slow} - {"/"})
    st = Store(tmp_path / "st")
    st.open()
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    lane = SlowLane(st, list(slow), present=lambda m: True, scope=lambda: ()) if slow else None
    cfg = StorageConfig(enabled=False, dir=st.dir, mounts=list(mounts), weekly=[], hour=4, cap_bytes=1 << 30,
                        slow=tuple(slow))
    app.state.storage = StorageState(cfg, store=st, lane=lane)
    app.vfs = vfs or Vfs({})
    app.state.storage.statvfs = StatvfsCache(statvfs=app.vfs, ttl=0, wait=wait)
    app.state.netdata = netdata(handler)
    app.lane = lane
    from panescope.routers.system import get_summary
    s = get_summary(app)
    s.gpus.fn = summary.GpuReader(nv or FakeNv(fail=True))
    return app


def get(app):
    r = TestClient(app).get(URL, headers=GOOD)
    assert r.status_code == 200, r.text
    return r.json()


def timed(fn):
    t = time.monotonic()
    return fn(), time.monotonic() - t


# --- the numbers -----------------------------------------------------------------------------------

def test_the_answers_shape_and_basic_numbers(tmp_path, monkeypatch):
    d = get(build(tmp_path, monkeypatch))
    assert set(d) == KEYS and abs(d["ts"] - time.time()) < 5
    assert set(d["cpu"]) == {"percent", "cores", "load"} and 0 <= d["cpu"]["percent"] <= 100
    assert d["cpu"]["cores"] == os.cpu_count() and len(d["cpu"]["load"]) == 3
    m = d["memory"]
    assert m["total"] == m["used"] + m["available"] and m["total"] > 0
    assert d["refuses"] == []


def test_the_processor_percentage_is_since_the_last_reading(tmp_path):
    def stat(user, idle, iowait):
        (tmp_path / "stat").write_text(f"cpu  {user} 0 10 {idle} {iowait} 0 0 0 500 0\ncpu0 1 1 1 1\n")
    clock, slept = [100.0], []
    stat(100, 800, 90)
    cpu = summary.Cpu(str(tmp_path), clock=lambda: clock[0],
                      sleep=lambda s: (slept.append(s), stat(130, 860, 100)))
    assert cpu()["percent"] == 30.0 and slept == [summary.CPU_SAMPLE]    # 30 of 100; iowait is idle, guest not twice
    clock[0] += 10
    stat(205, 885, 100)
    assert cpu()["percent"] == 75.0 and len(slept) == 1                  # since the last reading, no wait
    cpu()
    assert len(slept) == 2                                               # too soon after it: two readings again
    clock[0] += summary.CPU_MAX + 1
    cpu()
    assert len(slept) == 3                                               # and too long after it


def test_memory_from_meminfo(tmp_path):
    (tmp_path / "meminfo").write_text("MemTotal: 1000 kB\nMemFree: 10 kB\nMemAvailable: 400 kB\n")
    assert summary.read_memory(str(tmp_path)) == {"total": 1024000, "used": 614400, "available": 409600}


def test_a_part_that_fails_is_null_and_the_others_stay(tmp_path, monkeypatch, caplog):
    app = build(tmp_path, monkeypatch)
    app.state.summary.memory.fn = lambda: summary.read_memory(str(tmp_path / "gone"))
    monkeypatch.setattr(summary, "TTL", 0)
    d = get(app)
    assert get(app)["memory"] is None and d["memory"] is None and d["cpu"] and d["disks"]
    assert len([r for r in caplog.records if "summary: memory" in r.message]) == 1     # logged once


# --- GPUs ------------------------------------------------------------------------------------------

class Nv(FakeNv):
    nvmlMemory_v2 = 2
    NVML_TEMPERATURE_GPU = 0

    def __init__(self, v2=True, lost=False, error=None):
        super().__init__()
        self.v2, self.lost, self.error, self.inits, self.downs = v2, lost, error, 0, 0

    def nvmlInit(self):
        self.inits += 1
        if self.error is not None:
            raise self.error

    def nvmlShutdown(self):
        self.downs += 1

    def nvmlDeviceGetMemoryInfo(self, h, version=None):
        if self.lost or (version and not self.v2):
            raise RuntimeError("no")
        m = self.Mem()
        m.used = (h + 1) * GIB + (0 if version else 7)
        return m

    def nvmlDeviceGetUtilizationRates(self, h):
        if h == 1:
            raise RuntimeError("not supported")
        return type("U", (), {"gpu": 42})()

    def nvmlDeviceGetTemperature(self, h, sensor):
        return 30 + h


def nvml_error(value):
    e = RuntimeError("nvml")
    e.value = value
    return e


def test_gpu_figures(tmp_path, monkeypatch):
    d = get(build(tmp_path, monkeypatch, nv=Nv()))
    name = "NVIDIA Demo GPU 24GB"
    assert d["gpus"] == [
        {"index": 0, "name": name, "util": 42, "mem_used": GIB, "mem_total": 24 * GIB, "temp": 30},
        {"index": 1, "name": name, "util": None, "mem_used": 2 * GIB, "mem_total": 24 * GIB, "temp": 31}]
    assert Gpus(Nv(v2=False)).usage()[0]["mem_used"] == GIB + 7      # an old driver: the first form


@pytest.mark.parametrize("error, want", [(ImportError("pynvml"), []), (nvml_error(12), []), (nvml_error(9), []),
                                         (nvml_error(18), None), (RuntimeError("odd"), None)])
def test_no_gpu_is_an_empty_list_and_a_broken_nvml_is_null(tmp_path, monkeypatch, error, want):
    nv = Nv(error=error)
    app = build(tmp_path, monkeypatch, nv=nv)
    monkeypatch.setattr(summary, "TTL", 0)
    assert get(app)["gpus"] == want and get(app)["gpus"] == want
    assert nv.inits == 1                                             # not tried again at every ask


def test_nvml_that_lost_its_devices_is_opened_again_later():
    clock, nv = [0.0], Nv()
    read = summary.GpuReader(nv, clock=lambda: clock[0])
    assert len(read()) == 2
    nv.lost = True
    assert read() is None and nv.downs == 1
    nv.lost = False
    assert read() is None and nv.inits == 1
    clock[0] += summary.GPU_RETRY + 1
    assert len(read()) == 2 and nv.inits == 2


def test_a_stuck_nvml_costs_one_thread_and_no_later_wait(tmp_path, monkeypatch):
    app = build(tmp_path, monkeypatch)
    gate, calls = threading.Event(), []
    s = app.state.summary
    s.gpus.fn = lambda: (calls.append(1), gate.wait(20), [])[2]
    s.gpus.wait = 0.3
    monkeypatch.setattr(summary, "TTL", 0)
    monkeypatch.setattr(summary, "CPU_SAMPLE", 0.01)
    with TestClient(app) as c:
        d, dt = timed(lambda: c.get(URL, headers=GOOD).json())
        assert d["gpus"] is None and d["memory"] and dt < 1.5
        d, dt = timed(lambda: c.get(URL, headers=GOOD).json())
        assert d["gpus"] is None and dt < 0.3 and len(calls) == 1
        gate.set()
        time.sleep(0.1)
        assert c.get(URL, headers=GOOD).json()["gpus"] == []         # it came back


# --- disks -----------------------------------------------------------------------------------------

def test_the_fullest_disks_first_and_only_mounted_ones(tmp_path, monkeypatch):
    mounts = ["/", "/a", "/b", "/c", "/d", "/e", "/f\udcff"]
    vfs = Vfs({"/": (100, 50, 50), "/a": (100, 1, 1), "/b": (0, 0, 0), "/c": (100, 40, 0), "/d": (100, 90, 90),
               "/e": (100, 80, 80), "/f\udcff": (100, 5, 5)})
    app = build(tmp_path, monkeypatch, mounts=mounts, vfs=vfs)
    app.state.storage.config.mounts.append("/gone")                 # configured, not mounted: never asked
    d = get(app)["disks"]
    assert [r["mount"] for r in d["fullest"]] == ["/c", "/a", "/f?", "/", "/e"]     # /c: nothing left for users
    assert d["count"] == 6 and d["silent"] == [] and "/gone" not in vfs.calls
    r = d["fullest"][1]
    assert (r["total"], r["used"], r["free"]) == (100 * GIB, 99 * GIB, GIB) and abs(r["updated"] - time.time()) < 5


def test_a_hung_mount_leaves_the_rest_and_is_named(tmp_path, monkeypatch):
    vfs = Vfs({}, hung={"/data"})
    app = build(tmp_path, monkeypatch, vfs=vfs)
    monkeypatch.setattr(summary, "TTL", 0)
    monkeypatch.setattr(summary, "CPU_SAMPLE", 0.01)
    try:
        d, dt = timed(lambda: get(app))
        assert dt < 1.5 and d["disks"]["silent"] == ["/data"] and d["disks"]["count"] == 2
        assert [r["mount"] for r in d["disks"]["fullest"]] == ["/"] and d["cpu"] and d["memory"]
        d, dt = timed(lambda: get(app))
        assert dt < 0.35 and d["disks"]["silent"] == ["/data"]       # no second wait, no second thread
        assert vfs.calls.count("/data") == 1
    finally:
        vfs.gate.set()


def test_a_mounted_disk_that_answers_with_an_error_is_named(tmp_path, monkeypatch):
    vfs = Vfs({"/zero": (0, 0, 0)}, errors={"/data": errno.EIO, "/nfs": errno.ESTALE})
    d = get(build(tmp_path, monkeypatch, mounts=["/", "/data", "/nfs", "/zero"], vfs=vfs))["disks"]
    assert d["silent"] == ["/data", "/nfs"] and [r["mount"] for r in d["fullest"]] == ["/"] and d["count"] == 3


def slow_app(tmp_path, monkeypatch, **state):
    app = build(tmp_path, monkeypatch, mounts=["/", "/data"], slow=[SLOW])
    st = app.state.storage.store
    st.set_lane(SLOW, sizes='{"total": 4000, "used": 3000, "free": 900, "inodes_used": 7}',
                sizes_at=state.pop("sizes_at", int(time.time()) - 60))
    if state:
        st.set_drive_state(SLOW, **state)
    app.lane.load()
    return app


def test_a_marked_drive_shows_its_stored_sizes_and_is_never_asked(tmp_path, monkeypatch):
    at = int(time.time()) - 60
    app = slow_app(tmp_path, monkeypatch, sizes_at=at)
    d = get(app)["disks"]
    assert d["fullest"][0] == {"mount": SLOW, "total": 4000, "used": 3000, "free": 900, "updated": at}
    assert SLOW not in app.vfs.calls and d["count"] == 3


def test_a_marked_drives_old_or_silent_sizes_are_not_shown(tmp_path, monkeypatch):
    app = slow_app(tmp_path, monkeypatch, answered=1_000, silent_since=2_000)
    d = get(app)["disks"]
    assert d["silent"] == [SLOW] and SLOW not in [r["mount"] for r in d["fullest"]]
    app.lane.drives[SLOW].silent_since = None
    app.lane.drives[SLOW].sizes_at = time.time() - lane_sizes_max_age(app.lane) - 5
    app.state.summary._have = None
    d = get(app)["disks"]
    assert d["silent"] == [] and SLOW not in [r["mount"] for r in d["fullest"]] and SLOW not in app.vfs.calls


def test_a_mount_that_lies_on_a_marked_drive_is_not_touched(tmp_path, monkeypatch):
    """A drive marked as slow hangs, and a path on it is among the ordinary mounts all the same: every ``os``
    call on it is watched, and none is made."""
    m = tmp_path / "slowdrive"
    (m / "part").mkdir(parents=True)
    real = os.path.realpath(m)
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", real)
    app = build(tmp_path, monkeypatch, mounts=["/", f"{real}/part"], slow=[real])
    hang = HungDrive(real).install(monkeypatch)
    app.state.storage.statvfs = StatvfsCache(ttl=0, wait=0.4, statvfs=lambda p: os.statvfs(p))
    hang.hung = True
    try:
        d, dt = timed(lambda: get(app))
        assert dt < 1.5 and [r["mount"] for r in d["disks"]["fullest"]] == ["/"] and d["disks"]["silent"] == []
        assert hang.calls == []
    finally:
        hang.end()


# --- alarms ----------------------------------------------------------------------------------------

def test_no_netdata_is_no_alarms_source_and_is_logged_once(tmp_path, monkeypatch, caplog):
    app = build(tmp_path, monkeypatch)
    monkeypatch.setattr(summary, "TTL", 0)
    for _ in range(3):
        assert get(app)["alarms"] == {"state": "none", "critical": None, "warning": None, "muted": None}
    assert len([r for r in caplog.records if r.name == "panescope.netdata"]) == 1


def test_alarms_by_level_without_the_muted_ones(tmp_path, monkeypatch):
    active = [alarm("a", "CRITICAL"), alarm("b", "CRITICAL"), alarm("c", "WARNING")]
    monkeypatch.setattr(mutes, "load", lambda *a: ([{"name": "b", "chart": "system.cpu", "until": None}], None))
    d = get(build(tmp_path, monkeypatch, handler=alarms_answer(*active)))
    assert d["alarms"] == {"state": "ok", "critical": 1, "warning": 1, "muted": 1}


def test_a_netdata_with_its_alarms_switched_off_is_no_source(tmp_path, monkeypatch):
    status = [False]

    def handler(request):
        r = alarms_answer(alarm("a", "CRITICAL"))(request)
        return httpx.Response(200, json={**r.json(), "status": status[0]}) if request.url.path == "/api/v1/alarms" else r
    app = build(tmp_path, monkeypatch, handler=handler)
    monkeypatch.setattr(summary, "TTL", 0)
    monkeypatch.setattr(nd, "ALARMS_TTL", 0)
    assert get(app)["alarms"] == {"state": "none", "critical": None, "warning": None, "muted": None}
    status[0] = True                                                 # switched on again
    assert get(app)["alarms"]["state"] == "ok" and get(app)["alarms"]["critical"] == 1


def test_a_stuck_alarms_question_is_not_asked_twice(tmp_path, monkeypatch):
    app = build(tmp_path, monkeypatch)
    calls = []

    async def go():
        gate = asyncio.Event()

        async def stuck(_netdata):
            calls.append(1)
            await gate.wait()
            return {"state": "ok", "critical": 0, "warning": 0, "muted": 0}
        monkeypatch.setattr(summary, "read_alarms", stuck)
        monkeypatch.setattr(summary, "PART_WAIT", 0.05)
        s = app.state.summary
        for _ in range(3):
            assert (await s._alarm_counts())["state"] == "no-answer"
        assert calls == [1]
        gate.set()
        await asyncio.sleep(0.01)
        assert (await s._alarm_counts())["state"] == "ok" and calls == [1, 1]     # it ended: a new one may start
    asyncio.run(go())


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(500), lambda r: httpx.Response(200, text="<html>"), lambda r: httpx.Response(200, json=[1])])
def test_a_netdata_with_no_usable_answer_is_not_no_source(tmp_path, monkeypatch, handler):
    assert get(build(tmp_path, monkeypatch, handler=handler))["alarms"]["state"] == "no-answer"


def test_a_slow_netdata_is_not_waited_for_and_its_answer_is_there_later(tmp_path, monkeypatch):
    answer = alarms_answer(alarm("a", "CRITICAL"))

    async def slow(request):
        await asyncio.sleep(0.4)
        return answer(request)
    app = build(tmp_path, monkeypatch, handler=slow)
    monkeypatch.setattr(summary, "PART_WAIT", 0.3)
    monkeypatch.setattr(summary, "TTL", 0)
    monkeypatch.setattr(summary, "CPU_SAMPLE", 0.01)
    with TestClient(app) as c:
        d, dt = timed(lambda: c.get(URL, headers=GOOD).json())
        assert d["alarms"]["state"] == "no-answer" and d["alarms"]["critical"] is None and dt < 0.8
        time.sleep(0.8)
        assert c.get(URL, headers=GOOD).json()["alarms"] == {"state": "ok", "critical": 1, "warning": 0, "muted": 0}


# --- sessions and what the link refuses --------------------------------------------------------------

def seen(app, n, age=0.0):
    """The default server's watcher as if it had looked ``age`` seconds ago and seen ``n`` sessions."""
    from panescope.tmux import get_service
    model = get_service(app).model
    model.refreshed_at = time.monotonic() - age
    model.sessions = [{"id": f"${i}", "name": f"s{i}"} for i in range(n)]


def test_the_session_count_is_what_the_watcher_saw_lately(tmp_path, monkeypatch):
    app = build(tmp_path, monkeypatch)
    assert get(app)["sessions"] is None                              # no tmux: nothing ever looked
    seen(app, 3)
    assert get(app)["sessions"] == 3
    seen(app, 0)
    assert get(app)["sessions"] == 0
    seen(app, 3, age=summary.SESSIONS_AGE + 1)
    assert get(app)["sessions"] is None                              # tmux stopped answering


def test_without_a_usable_tmux_the_rest_is_there(tmp_path, monkeypatch):
    from panescope.tmux import cli
    monkeypatch.setattr(cli, "_status", {"ok": False, "version": None, "need": "3.8", "bin": "tmux", "detail": "tmux not found"})
    with TestClient(build(tmp_path, monkeypatch)) as c:
        assert c.get("/api/sessions", headers=GOOD).status_code == 503
        d = c.get(URL, headers=GOOD).json()
        assert d["sessions"] is None and d["cpu"] and d["memory"] and d["disks"]


def over_link(app, refuse):
    app.middleware_stack = app.build_middleware_stack()

    async def go():
        async with World(app, refuse=refuse) as w:
            head, body = await http(w, path=URL)
            assert head["status"] == 200
            return json.loads(body)
    return asyncio.run(asyncio.wait_for(go(), 20))


def test_over_the_link_the_count_is_left_out_when_sessions_is_refused(tmp_path, monkeypatch):
    app = build(tmp_path, monkeypatch)
    seen(app, 3)
    assert get(app)["sessions"] == 3                                 # measured for the machine's own page first
    d = over_link(app, ["system-actions", "sessions"])
    assert set(d) == KEYS - {"sessions"} and d["refuses"] == ["sessions", "system-actions"]
    d = over_link(app, ["code"])
    assert d["sessions"] == 3 and d["refuses"] == ["code"]
    assert groups.classify("GET", URL) == groups.ALWAYS
    assert over_link(app, config.REFUSE_GROUPS)["refuses"] == sorted(config.REFUSE_GROUPS)


def test_the_machines_own_page_keeps_the_count_and_names_the_refused_groups(tmp_path, monkeypatch):
    cfg = tmp_path / "panescope.toml"
    cfg.write_text('[member]\nrefuse = ["sessions"]\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    try:
        app = build(tmp_path, monkeypatch)
        seen(app, 2)
        d = get(app)
        assert d["refuses"] == ["sessions"] and d["sessions"] == 2
    finally:
        monkeypatch.undo()
        config.reload()


def test_a_header_does_not_make_a_request_one_with_nothing_refused(tmp_path, monkeypatch):
    app = build(tmp_path, monkeypatch)
    r = TestClient(app).get(URL, headers={**GOOD, "panescope.link_refused": "code"})
    assert r.json()["refuses"] == []
    assert TestClient(app).get(URL).status_code == 401


# --- many callers ----------------------------------------------------------------------------------

def test_callers_share_one_measurement_and_one_that_leaves_does_not_end_it(tmp_path, monkeypatch):
    app = build(tmp_path, monkeypatch)
    calls = []
    s = app.state.summary
    s.memory.fn = lambda: (calls.append(1), time.sleep(0.2), {"total": 1})[2]

    async def go():
        first = asyncio.create_task(s.measure())
        await asyncio.sleep(0.05)
        rest = [asyncio.create_task(s.measure()) for _ in range(20)]
        await asyncio.sleep(0)
        first.cancel()
        got = await asyncio.gather(*rest)
        assert first.cancelled() and all(g["memory"] == {"total": 1} for g in got)
        assert (await s.measure()) is got[0] and calls == [1]
    asyncio.run(go())
