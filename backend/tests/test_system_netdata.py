"""System routes + Netdata proxy (D32/D33) against recorded fixtures (no real Netdata).

Fixtures in ``tests/fixtures/netdata/`` keep the shape of Netdata's API (v1 endpoints) for an invented
machine (P57: host ``demo``); ``generate.py`` there writes them from a fixed seed, and a test below checks
that the files are its output. Netdata is reached through ``httpx.MockTransport``.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.system import netdata as nd
from tests.conftest import ORIGIN, SECRET

FIX = Path(__file__).parent / "fixtures" / "netdata"
GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
GPU_0 = "00000000-0000-4000-8000-00000000000a"   # NVML index 0
GPU_1 = "00000000-0000-4000-8000-00000000000b"   # NVML index 1
DM0 = "disk.dm-0"
GPU_MEM = 24 << 30
FAKE_GPUS = [{"index": i, "uuid": f"GPU-{u}", "name": "NVIDIA Demo GPU 24GB", "mem_total": GPU_MEM}
             for i, u in ((1, GPU_1), (0, GPU_0))]     # NVML order is not index order


def load(name: str):
    return json.loads((FIX / name).read_text())


CHARTS = load("charts.json")
DATA_FIX = {"system.load": load("data_system_load.json"), "system.cpu": load("data_system_cpu.json"),
            "net.eth0": load("data_net_eth0.json"), "disk_space./": load("data_disk_space_root.json")}
T = DATA_FIX["system.load"]["before"]   # the fixtures' "now", rounded to a 10 s row
NOW = T + 4                              # generate.py's NOW: the wall clock of every client below
STOPPED_AT = NOW - 3600                  # generate.py's STOPPED_AT: when /srv/archive and nvme1n1 stopped
STOPPED_FIX = load("data_disk_space_stopped.json")
DATA_FIX["disk_space./srv/archive"] = STOPPED_FIX


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeNetdata:
    """MockTransport handler serving the fixtures; records every upstream request."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.down: Exception | None = None
        self.active = load("alarms_active.json")
        self.log = load("alarm_log.json")
        self.allmetrics = load("allmetrics.json")
        self.status: dict[str, int] = {}   # chart -> forced HTTP status
        self.delay = 0.0
        self.inflight = 0
        self.max_inflight = 0

    def paths(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down is not None:
            raise self.down
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            return self._route(request)
        finally:
            self.inflight -= 1

    def _route(self, request: httpx.Request) -> httpx.Response:
        p, q = request.url.path, request.url.params
        if p == "/api/v1/charts":
            return httpx.Response(200, json=CHARTS)
        if p == "/api/v1/allmetrics":
            return httpx.Response(200, json=self.allmetrics)
        if p == "/api/v1/alarms":
            return httpx.Response(200, json=self.active)
        if p == "/api/v1/alarm_log":
            after = int(q.get("after", 0))
            return httpx.Response(200, json=[e for e in self.log if e["unique_id"] > after])
        if p == "/api/v1/data":
            chart = q["chart"]
            if chart in self.status:
                return httpx.Response(self.status[chart], text="No metrics where matched to query.")
            if chart in DATA_FIX:
                return httpx.Response(200, json=DATA_FIX[chart])
            if chart not in CHARTS["charts"]:
                return httpx.Response(404, text="No metrics where matched to query.")
            dims = [d["name"] for d in CHARTS["charts"][chart]["dimensions"].values()]
            rows = [[T - 10 * i, *[float(i)] * len(dims)] for i in range(3)]  # newest first
            return httpx.Response(200, json={"view_update_every": 10, "update_every": 1, "after": T - 20,
                                             "before": T, "result": {"labels": ["time", *dims], "data": rows}})
        return httpx.Response(404)


@pytest.fixture
def fake() -> FakeNetdata:
    return FakeNetdata()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make_client(fake: FakeNetdata, clock: Clock, gpus=FAKE_GPUS) -> TestClient:
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.netdata = nd.Netdata("http://netdata.test", transport=httpx.MockTransport(fake),
                                   gpu_probe=(lambda: gpus), clock=clock)
    app.state.netdata.wall = lambda: NOW + (clock.t - 1000.0)   # the fixtures' time, moving with the clock
    return TestClient(app)


@pytest.fixture
def client(fake, clock) -> TestClient:
    return make_client(fake, clock)


def get_data(client: TestClient, charts, **params):
    if not isinstance(charts, str):
        charts = ",".join(charts)
    return client.get("/api/system/data", params={"charts": charts, **params}, headers=GOOD)


# --- allow-list ------------------------------------------------------------------------

CONTRACT_IDS = [
    "system.cpu", "system.load", "system.ram", "system.io", "system.net", "system.cpu_some_pressure",
    "system.io_some_pressure", "system.memory_some_pressure", "mem.available", "mem.swap",
    "disk.sda", "disk.sdb", "disk.sdq", DM0, "disk.dm-3-vg1", "disk.nvme0n1", "disk.nvme1n1",
    "disk_space./", "disk_space./boot", "disk_space./data", "disk_space./srv",
    "disk_space./srv/media", "disk_space./mnt/backup",
    "net.eno5", "net.eno12", "net.tailscale0", "net.docker0", "net.eth0", "net.eth3",
    *[f"nvidia_smi.gpu_gpu-{u}_{m}" for u in (GPU_0, GPU_1) for m in (
        "gpu_utilization", "memory_utilization", "frame_buffer_memory_usage", "temperature", "power_draw",
        "clock_freq", "pcie_bandwidth_usage")],
    *[f"nvidia_smi.nvidia_smi_gpu_{m}_GPU-{u}" for u in (GPU_0, GPU_1) for m in (
        "utilization", "memory_utilization", "frame_buffer_memory_usage", "temperature", "power_draw",
        "clock_freq", "pcie_bandwidth_usage")],
    "cgroup_build-box.cpu", "cgroup_pg-main.mem_usage", "cgroup_shop-api-1.io",
    "cgroup_build-box.net_eth0", "cgroup_build-box.pids_current",
    "docker_local.container_pg-main_state", "docker_local.container_shop-api-1_state",
    "docker_local.containers_state",
    "user.alice_cpu_utilization", "user.www-data_mem_usage", "user.systemd-network_disk_physical_io",
    "user.root_cpu_utilization",
]

REJECTED_IDS = [
    "system.uptime", "system.cpu_full_pressure", "disk.loop3",
    "disk_space./run", "disk_space./run/user/2000", "disk_space./var/snap/demo/common/ns", "disk_space./var/snap",
    "disk_space./boot/efi", "disk_space./../etc", "disk_space./mnt/../../etc", "disk_space./mnt/./sdb",
    "disk_space.//etc", "disk_space./mnt/sdb/", "disk_space.", "disk_space.mnt",
    "disk_space./mnt/%2F..%2Fetc", "disk_space./mnt%2Fsdb", "disk_space./mnt/sdé",
    "system.cpu&options=raw", "system.cpu&format=csv", "system.cpu?format=csv", "system.cpu?options=jsonwrap",
    "net.", "net.a..b", "net.-x", "net.a/b", "net." + "a" * 16, "net.wg0 ", "net.eth0&x=1",
    "system.cpu#x", "system.cpu ", " system.cpu x", "system.cpu\n", "system.cpu\x00",
    "http://evil.example/api/v1/data", "//evil.example/system.cpu", "/api/v1/info", "system.cpu/../../api/v1/info",
    "SYSTEM.CPU", "user.Alice_cpu_utilization", "user.alice_processes", "cgroup_x.cpu_limit", "cgroup_x;y.cpu",
    "nvidia_smi.gpu_gpu-xyz_gpu_utilization", "app.agents_disk_physical_io", "docker_local.images_size",
    "nvidia_smi.nvidia_smi_gpu_utilization_GPU-xyz", f"nvidia_smi.nvidia_smi_gpu_bar1_memory_usage_GPU-{GPU_0}",
    f"nvidia_smi.nvidia_smi_gpu_utilization_GPU-{GPU_0}&x=1",
    f"nvidia_smi.nvidia_smi_gpu_utilization_GPU-{GPU_0.upper()}",
    "app.agents_cpu_utilization", "app.agents_mem_usage", "app.python_cpu_utilization",
    "", "a" * 300, "disk_space./" + "a" * 250,
]


@pytest.mark.parametrize("cid", CONTRACT_IDS)
def test_allow_list_accepts_contract_ids(cid):
    assert nd.chart_allowed(cid)


@pytest.mark.parametrize("cid", REJECTED_IDS)
def test_allow_list_rejects(cid):
    assert not nd.chart_allowed(cid)


@pytest.fixture
def interfaces(tmp_path, monkeypatch):
    """Point the config at a toml with ``[netdata] interfaces`` (the default list is empty)."""
    from panescope import config

    path = tmp_path / "panescope.toml"

    def write(names: str):
        path.write_text(f"[netdata]\ninterfaces = {names}\n")
        config.reload()

    monkeypatch.setenv("PANESCOPE_CONFIG", str(path))
    yield write
    monkeypatch.undo()
    config.reload()


def _iface_charts(**ifaces) -> bytes:
    """A Netdata chart list with one ``net.<name>`` bandwidth chart per interface, labelled as given."""
    return json.dumps({"charts": {f"net.{n}": {"context": "net.net", "chart_labels": {"interface_type": t}}
                                  for n, t in ifaces.items()}}).encode()


def test_real_interfaces_charted_without_a_setting():
    charts = nd.compact_chart_list(_iface_charts(enp3s0="real", wlan0="real", eno1="real", **{
        "veth4c5d6e7": "virtual", "br-5d6e7f8091a2": "virtual", "lo": "virtual", "docker0": "virtual"}))
    assert sorted(charts) == ["net.eno1", "net.enp3s0", "net.wlan0"]


def test_unlabelled_or_wrong_context_interface_not_charted():
    doc = {"charts": {"net.eth9": {"context": "net.net"},                                     # no label
                      "net.eth8": {"context": "net.net", "chart_labels": {"interface_type": "REAL"}},
                      "net.eth7": {"context": "net.packets", "chart_labels": {"interface_type": "real"}},
                      "net.eth6": {"chart_labels": {"interface_type": "real"}}}}              # no context
    assert nd.compact_chart_list(json.dumps(doc).encode()) == {}


def test_virtual_interface_only_from_the_config(interfaces):
    raw = _iface_charts(wg0="virtual", wg1="virtual", lo="virtual", eno1="real", **{"eth0.100": "virtual"})
    assert sorted(nd.compact_chart_list(raw)) == ["net.eno1"]   # no VPN or bridge by default
    interfaces('["wg0", "eth0.100", "lo"]')
    assert sorted(nd.compact_chart_list(raw)) == ["net.eno1", "net.eth0.100", "net.lo", "net.wg0"]


def test_the_interface_path_lets_in_no_other_chart(interfaces):
    """A name the setting lists or a "real" label never opens a chart outside ``net.<interface>``."""
    interfaces('["cpu", "uptime", "wg0"]')
    doc = {"charts": {cid: {"context": "net.net", "chart_labels": {"interface_type": "real"}} for cid in (
        "system.uptime", "net_packets.eno1", "net_drops.wg0", "cgroup_x.net_eth0x", "netdata.cpu", "nets.wg0",
        "system.wg0", "wg0", "net.eno1.x/../y", "net.eno1&chart=system.uptime")}}
    assert nd.compact_chart_list(json.dumps(doc).encode()) == {}
    for cid in doc["charts"]:
        assert not nd.chart_allowed(cid)


@pytest.mark.parametrize("names", ['["a/b"]', '["has space"]', f'["{"a" * 16}"]', '[".."]', '["eth0..1"]',
                                   '["-x"]', '[3]'])
def test_bad_interface_names_refused(interfaces, names):
    from panescope import config

    interfaces(names)
    with pytest.raises(config.ConfigError, match="netdata.interfaces"):
        config.value("netdata.interfaces")


def test_fixtures_are_the_generators_output():
    """The Netdata fixtures are made up, not captured: they are exactly what generate.py writes."""
    import subprocess
    import sys
    r = subprocess.run([sys.executable, str(FIX / "generate.py"), "--check"], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr


def test_compacted_chart_list_is_only_allow_listed():
    charts = nd.compact_chart_list((FIX / "charts.json").read_bytes())
    assert "system.cpu" in charts and DM0 in charts and "disk_space./srv/media" in charts
    for bad in ("system.uptime", "disk_space./run", "disk_space./boot/efi", "net.br-5d6e7f8091a2", "net.lxcbr0",
                "disk.loop3", "user.alice_processes", "cgroup_build-box.mem", "docker_local.images_size"):
        assert bad in CHARTS["charts"] and bad not in charts
    assert charts["system.load"]["title"] == "System Load Average"
    assert charts["cgroup_build-box.cpu"]["title"] == "CPU Usage (100% = 1 core)"
    assert charts["disk_space./"]["labels"] == ["avail", "used", "reserved for root"]


# --- /data validation ------------------------------------------------------------------

@pytest.mark.parametrize("raw", [
    "system.uptime", "system.cpu,system.uptime", "disk_space./run", "disk_space./var/snap/demo/common/ns",
    "disk_space./../etc", "system.cpu&options=raw", "system.cpu?format=csv", "http://evil.example/x",
    ",,,", " ", "disk_space.%2Fmnt",
])
def test_data_rejects_bad_ids_422(client, fake, raw):
    r = get_data(client, raw)
    assert r.status_code == 422, r.text
    assert fake.paths("/api/v1/data") == []


@pytest.mark.parametrize("qs", [
    "charts=system.cpu%26options%3Draw",          # decodes to an id carrying &options=
    "charts=system.cpu%3Fformat%3Dcsv",           # ... ?format=
    "charts=disk_space.%252Fmnt%252F..",          # double-encoded slashes
    "charts=disk_space.%2F..%2Fetc",              # encoded slashes + ..
    "charts=http%3A%2F%2Fevil.example%2Fapi",     # absolute URL
    "charts=system.cpu%00",
])
def test_data_rejects_encoded_tricks_422(client, fake, qs):
    r = client.get(f"/api/system/data?{qs}", headers=GOOD)
    assert r.status_code == 422, r.text
    assert fake.paths("/api/v1/data") == []


def test_data_encoded_slashes_of_a_real_mount_are_just_the_id(client, fake):
    r = client.get("/api/system/data?charts=disk_space.%2Fsrv%2Fmedia", headers=GOOD)
    assert r.status_code == 200 and "disk_space./srv/media" in r.json()["charts"]


@pytest.mark.parametrize("params", [
    {"points": 0}, {"points": 601}, {"points": 10**9}, {"points": "1e3"}, {"points": "abc"}, {"points": -5},
    {"after": 1}, {"after": -34560001}, {"after": 1577836799}, {"after": "-900.5"}, {"after": 10**30},
    {"after": -900, "before": -900}, {"after": -900, "before": -1000}, {"after": -900, "before": 5},
    {"after": 1794131000, "before": 1794130000}, {"after": -60, "before": -34560001},
    {"group": "min"}, {"group": "sum"}, {"group": "average&options=raw"}, {"group": ""},
])
def test_data_param_validation_422(client, fake, params):
    r = get_data(client, "system.cpu", **params)
    assert r.status_code == 422, (params, r.text)
    assert fake.paths("/api/v1/data") == []


def test_data_missing_charts_param_422(client):
    assert client.get("/api/system/data", headers=GOOD).status_code == 422


def test_data_too_many_charts_422(client):
    ids = [c for c in nd.compact_chart_list((FIX / "charts.json").read_bytes())]
    assert len(ids) > 40
    assert get_data(client, ids[:41]).status_code == 422
    r = get_data(client, ids[:40])
    assert r.status_code == 200 and len(r.json()["charts"]) == 40


@pytest.mark.parametrize("params", [
    {"after": -34560000}, {"after": 0}, {"points": 1}, {"points": 600}, {"group": "max"},
    {"after": -3600, "before": -1800}, {"after": 1794131000, "before": 1794131900}, {"after": 1794131000},
    {"after": -3600, "before": int(time.time()) - 60}, {"after": 1577836800, "before": -60},
])
def test_data_param_edges_ok(client, params):
    assert get_data(client, "system.cpu", **params).status_code == 200, params


def test_data_duplicate_ids_are_queried_once(client, fake):
    r = get_data(client, "system.load,system.load, system.load")
    assert r.status_code == 200 and list(r.json()["charts"]) == ["system.load"]
    assert len(fake.paths("/api/v1/data")) == 1


def test_data_upstream_params_are_exactly_the_validated_ones(client, fake):
    r = client.get("/api/system/data", params={
        "charts": "disk_space./srv/media", "after": -600, "before": -60, "points": 120, "group": "max",
        "options": "raw", "format": "csv", "chart": "system.uptime", "dimensions": "x", "filter": "*"}, headers=GOOD)
    assert r.status_code == 200
    (req,) = fake.paths("/api/v1/data")
    assert req.url.host == "netdata.test" and req.url.path == "/api/v1/data"
    assert dict(req.url.params) == {"chart": "disk_space./srv/media", "after": "-600", "before": "-60",
                                    "points": "120", "group": "max", "format": "json", "options": "jsonwrap"}
    assert "%2F" in str(req.url)  # the id travels as an encoded query value, never as a path


# --- /data shaping -----------------------------------------------------------------------

def test_data_shaping(client):
    r = get_data(client, "system.load,system.cpu,net.eth0", after=-60, points=6)
    assert r.status_code == 200
    body = r.json()
    assert body["errors"] == {}
    load_ = body["charts"]["system.load"]
    src = DATA_FIX["system.load"]
    assert load_["id"] == "system.load" and load_["title"] == "System Load Average" and load_["units"] == "load"
    assert load_["labels"] == ["load1", "load5", "load15"]
    assert load_["data"] == src["result"]["data"][::-1]           # oldest first
    ts = [row[0] for row in load_["data"]]
    assert ts == sorted(ts) and len(ts) == 6
    assert load_["update_every"] == src["view_update_every"]
    assert (load_["after"], load_["before"]) == (src["after"], src["before"])
    cpu = body["charts"]["system.cpu"]
    assert "time" not in cpu["labels"] and len(cpu["labels"]) == len(cpu["data"][0]) - 1
    assert body["charts"]["net.eth0"]["units"] == "kilobits/s"


def test_data_unknown_but_allowed_chart_goes_to_errors(client, fake):
    r = get_data(client, "system.load,disk.sdz,cgroup_nosuch.cpu")
    assert r.status_code == 200
    body = r.json()
    assert list(body["charts"]) == ["system.load"]
    assert body["errors"] == {"disk.sdz": "unknown chart", "cgroup_nosuch.cpu": "unknown chart"}
    assert [r.url.params["chart"] for r in fake.paths("/api/v1/data")] == ["system.load"]


def test_data_no_data_in_range_is_empty_not_error(client, fake):
    fake.status["system.ram"] = 404
    fake.status["system.io"] = 500
    r = get_data(client, "system.ram,system.io,system.load")
    body = r.json()
    assert body["charts"]["system.ram"]["data"] == [] and body["charts"]["system.ram"]["labels"]
    assert body["errors"] == {"system.io": "netdata HTTP 500"}


def test_data_concurrency_is_capped_at_8(client, fake):
    fake.delay = 0.02
    ids = [c for c in nd.compact_chart_list((FIX / "charts.json").read_bytes())][:30]
    r = get_data(client, ids)
    assert r.status_code == 200 and len(r.json()["charts"]) == 30
    assert 1 < fake.max_inflight <= 8


def test_chart_list_cache_60s(client, fake, clock):
    for _ in range(3):
        assert get_data(client, "system.load").status_code == 200
    assert len(fake.paths("/api/v1/charts")) == 1
    clock.t += 59
    get_data(client, "system.load")
    assert len(fake.paths("/api/v1/charts")) == 1
    clock.t += 2
    get_data(client, "system.load")
    assert len(fake.paths("/api/v1/charts")) == 2


# --- Netdata down ----------------------------------------------------------------------------

@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"),
                                 httpx.ConnectTimeout("slow")])
@pytest.mark.parametrize("path", ["/api/system/catalog", "/api/system/alarms",
                                  "/api/system/data?charts=system.cpu"])
def test_netdata_down_503(client, fake, exc, path):
    fake.down = exc
    r = client.get(path, headers=GOOD)
    assert r.status_code == 503 and r.json() == {"detail": "netdata unreachable"}


def test_netdata_down_after_chart_list_cached_503(client, fake):
    assert get_data(client, "system.load").status_code == 200
    fake.down = httpx.ConnectError("refused")
    r = get_data(client, "system.load,system.cpu")
    assert r.status_code == 503 and r.json() == {"detail": "netdata unreachable"}


def test_netdata_error_status_503(client, fake):
    fake.active = None  # alarms endpoint answers "null" -> unexpected shape
    orig = fake._route

    def broken(req):
        return httpx.Response(502, text="bad gateway") if req.url.path == "/api/v1/charts" else orig(req)

    fake._route = broken
    assert client.get("/api/system/catalog", headers=GOOD).status_code == 503


def test_netdata_url_must_be_http():
    with pytest.raises(ValueError):
        nd.Netdata("file:///etc/passwd")


def test_netdata_url_from_env(monkeypatch):
    monkeypatch.setenv("PANESCOPE_NETDATA_URL", "http://10.1.2.3:19999/")
    assert nd.Netdata().base_url == "http://10.1.2.3:19999"
    monkeypatch.delenv("PANESCOPE_NETDATA_URL")
    assert nd.Netdata().base_url == "http://127.0.0.1:19999"


# --- alarms -----------------------------------------------------------------------------------

def test_alarms_shaping(client, fake):
    r = client.get("/api/system/alarms", headers=GOOD)
    assert r.status_code == 200
    body = r.json()
    src = load("alarms_active.json")
    assert body["ts"] == src["now"]
    assert len(body["active"]) == len(src["alarms"]) >= 1
    a = body["active"][0]
    raw = next(iter(src["alarms"].values()))
    assert a == {"id": raw["id"], "name": raw["name"], "chart": raw["chart"], "status": raw["status"],
                 "value": raw["value_string"], "info": raw["summary"], "since": raw["last_status_change"],
                 "mute": None}
    assert body["counts"] == {"warning": 1, "critical": 0, "muted": 0}
    assert body["mutes"] == [] and body["mutes_warning"] is None
    # the log keeps only transitions into/out of WARNING/CRITICAL, newest first
    log_ = body["log"]
    assert log_ and all({"WARNING", "CRITICAL"} & {e["status"], e["old_status"]} for e in log_)
    assert [e["when"] for e in log_] == sorted((e["when"] for e in log_), reverse=True)
    assert set(log_[0]) == {"unique_id", "name", "chart", "when", "status", "old_status", "value", "info"}
    assert len(log_) == sum(1 for e in fake.log if {"WARNING", "CRITICAL"} & {e["status"], e["old_status"]})


def _event(uid: int, when: int, status: str, old: str, name="cpu_hot") -> dict:
    return {"unique_id": uid, "when": when, "status": status, "old_status": old, "name": name,
            "chart": "system.cpu", "value_string": "99%", "summary": "CPU hot", "info": "long info"}


def test_alarms_cache_and_incremental_log(client, fake, clock):
    client.get("/api/system/alarms", headers=GOOD)
    assert len(fake.paths("/api/v1/alarms")) == 1
    (first_log,) = fake.paths("/api/v1/alarm_log")
    assert "after" not in first_log.url.params           # full log once
    clock.t += 5
    client.get("/api/system/alarms", headers=GOOD)
    assert len(fake.paths("/api/v1/alarms")) == 1        # cached 10 s
    clock.t += 6
    client.get("/api/system/alarms", headers=GOOD)
    assert len(fake.paths("/api/v1/alarms")) == 2
    assert len(fake.paths("/api/v1/alarm_log")) == 1     # latest id unchanged -> no log request

    last = fake.active["latest_alarm_log_unique_id"]
    now = fake.active["now"]
    fake.log = [_event(last + 2, now + 5, "CRITICAL", "WARNING"), _event(last + 1, now + 1, "CLEAR", "REMOVED"),
                *fake.log]
    fake.active = {**fake.active, "latest_alarm_log_unique_id": last + 2, "now": now + 10,
                   "alarms": {**fake.active["alarms"], "system.cpu.cpu_hot": {
                       "id": 7, "name": "cpu_hot", "chart": "system.cpu", "status": "CRITICAL",
                       "value_string": "99%", "summary": "CPU hot", "last_status_change": now + 5}}}
    clock.t += 11
    body = client.get("/api/system/alarms", headers=GOOD).json()
    incr = fake.paths("/api/v1/alarm_log")[-1]
    assert incr.url.params["after"] == str(last)
    assert body["log"][0]["unique_id"] == last + 2 and body["log"][0]["status"] == "CRITICAL"
    assert all(e["unique_id"] != last + 1 for e in body["log"])  # churn filtered
    assert body["counts"] == {"warning": 1, "critical": 1, "muted": 0}
    assert body["active"][0]["status"] == "CRITICAL"            # critical first


def test_alarms_log_window_and_cap(client, fake):
    now = fake.active["now"]
    last = fake.active["latest_alarm_log_unique_id"]
    old = [_event(10, now - 25 * 3600, "WARNING", "CLEAR")]
    many = [_event(last - i, now - i, "WARNING", "CLEAR") for i in range(150)]
    fake.log = many + old
    body = client.get("/api/system/alarms", headers=GOOD).json()
    assert len(body["log"]) == 100
    assert all(e["when"] >= now - 24 * 3600 for e in body["log"])


def test_alarms_log_resets_when_ids_go_backwards(client, fake, clock):
    client.get("/api/system/alarms", headers=GOOD)
    now = fake.active["now"]
    fake.log = [_event(5, now, "WARNING", "CLEAR", name="fresh")]
    fake.active = {**fake.active, "latest_alarm_log_unique_id": 5}
    clock.t += 11
    body = client.get("/api/system/alarms", headers=GOOD).json()
    assert "after" not in fake.paths("/api/v1/alarm_log")[-1].url.params
    assert [e["name"] for e in body["log"]] == ["fresh"]


# --- catalog ----------------------------------------------------------------------------------

def test_catalog(client, fake):
    r = client.get("/api/system/catalog", headers=GOOD)
    assert r.status_code == 200
    cat = r.json()
    known = set(CHARTS["charts"])
    assert set(cat) == {"ts", "gpus", "disks", "mounts", "ifaces", "containers", "users", "system"}

    assert [g["index"] for g in cat["gpus"]] == [0, 1]
    g0 = cat["gpus"][0]
    assert g0["uuid"] == f"GPU-{GPU_0}" and g0["mem_total"] == GPU_MEM and g0["name"].startswith("NVIDIA")
    assert g0["charts"]["util"] == f"nvidia_smi.gpu_gpu-{GPU_0}_gpu_utilization"
    for g in cat["gpus"]:
        assert set(g["charts"]) == {"util", "mem", "temp", "power"}
        assert all(c in known and nd.chart_allowed(c) for c in g["charts"].values())
        # NVML index matches Netdata's own label for the same UUID
        assert CHARTS["charts"][g["charts"]["util"]]["chart_labels"]["index"] == str(g["index"])

    disks = {d["id"]: d["label"] for d in cat["disks"]}
    assert disks[DM0] == "root" and disks["disk.sda"] == "sda" and disks["disk.nvme1n1"] == "nvme1n1"
    assert len(disks) == 5 and "disk.loop3" not in disks

    mounts = {m["mount"]: m for m in cat["mounts"]}
    assert set(mounts) == {"/", "/boot", "/data", "/srv/media", "/srv/archive"}
    am = load("allmetrics.json")["disk_space./"]["dimensions"]
    gib = 1 << 30
    root = mounts["/"]
    assert root["id"] == "disk_space./"
    assert root["used"] == int(am["used"]["value"] * gib) and root["avail"] == int(am["avail"]["value"] * gib)
    assert root["total"] == int((am["used"]["value"] + am["avail"]["value"] + am["reserved_for_root"]["value"]) * gib)
    assert 4.8e11 < root["total"] < 5.0e11   # the 457.6 GiB root, in bytes

    assert [i["name"] for i in cat["ifaces"]] == ["eth0", "eth1"]   # docker0 is virtual: not by default

    cont = {c["name"]: c for c in cat["containers"]}
    assert len(cont) == 5
    assert cont["build-box"]["state"] == "running" and cont["nightly-etl"]["state"] == "exited"
    assert cont["jovial_hopper"]["state"] == "created"
    assert cont["build-box"]["charts"] == {"cpu": "cgroup_build-box.cpu", "mem": "cgroup_build-box.mem_usage",
                                          "net": "cgroup_build-box.net_eth0", "io": "cgroup_build-box.io"}
    assert cont["nightly-etl"]["charts"] == {}   # no cgroup charts in the fixture
    assert all(c["state"] in ("running", "exited", "paused", "created", "restarting", "removing", "dead")
               for c in cat["containers"])

    users = {u["name"]: u["charts"] for u in cat["users"]}
    assert set(users) == {"alice", "carol", "postgres", "root"}
    assert users["postgres"] == {"cpu": "user.postgres_cpu_utilization", "mem": "user.postgres_mem_usage",
                                 "io": "user.postgres_disk_physical_io"}

    assert cat["system"] == {"cpu": "system.cpu", "load": "system.load", "ram": "system.ram", "io": "system.io",
                             "net": "system.net", "mem_available": "mem.available"}
    # every chart id the catalog hands out passes the allow-list
    ids = [*cat["system"].values(), *(d["id"] for d in cat["disks"]), *(m["id"] for m in cat["mounts"]),
           *(i["id"] for i in cat["ifaces"]), *(c for x in cat["containers"] for c in x["charts"].values()),
           *(c for u in cat["users"] for c in u["charts"].values())]
    assert all(nd.chart_allowed(c) for c in ids)


def test_catalog_names_the_swap_chart_only_when_netdata_has_it(client, monkeypatch):
    assert "swap" not in client.get("/api/system/catalog", headers=GOOD).json()["system"]   # fixture: no swap
    monkeypatch.setitem(CHARTS["charts"], "mem.swap", {
        "id": "mem.swap", "title": "System Swap (mem.swap)", "units": "MiB", "update_every": 1,
        "context": "mem.swap", "dimensions": {"free": {"name": "free"}, "used": {"name": "used"}}})
    other = make_client(FakeNetdata(), Clock())
    cat = other.get("/api/system/catalog", headers=GOOD).json()
    assert cat["system"]["swap"] == "mem.swap"
    r = get_data(other, "mem.swap")
    assert r.status_code == 200 and r.json()["charts"]["mem.swap"]["labels"] == ["free", "used"]


def test_catalog_cached_60s(client, fake, clock):
    client.get("/api/system/catalog", headers=GOOD)
    client.get("/api/system/catalog", headers=GOOD)
    assert len(fake.paths("/api/v1/allmetrics")) == 1
    clock.t += 61
    client.get("/api/system/catalog", headers=GOOD)
    assert len(fake.paths("/api/v1/allmetrics")) == 2
    (req,) = fake.paths("/api/v1/allmetrics")[:1]
    assert dict(req.url.params) == {"format": "json", "filter": nd.ALLMETRICS_FILTER}


def test_catalog_without_nvml_falls_back_to_netdata_labels(fake, clock):
    client = make_client(fake, clock, gpus=None)
    cat = client.get("/api/system/catalog", headers=GOOD).json()
    assert [(g["index"], g["uuid"]) for g in cat["gpus"]] == [(0, f"GPU-{GPU_0}"), (1, f"GPU-{GPU_1}")]
    assert all(g["mem_total"] == GPU_MEM for g in cat["gpus"])  # free+used+reserved, bytes


def _v2_gpu_names(doc: dict) -> dict:
    """The fixture's GPU charts renamed to Netdata's newer form (2.13.0.680 nightly):
    ``nvidia_smi.gpu_gpu-<uuid>_<metric>`` → ``nvidia_smi.nvidia_smi_gpu_<metric>_GPU-<uuid>``."""
    out = {}
    for cid, c in doc.items():
        if cid.startswith("nvidia_smi.gpu_gpu-"):
            uuid, metric = cid[len("nvidia_smi.gpu_gpu-"):].split("_", 1)
            metric = "utilization" if metric == "gpu_utilization" else metric
            cid = f"nvidia_smi.nvidia_smi_gpu_{metric}_GPU-{uuid}"
        out[cid] = c
    return out


@pytest.mark.parametrize("gpus", [FAKE_GPUS, None], ids=["nvml", "labels"])
def test_catalog_reads_the_newer_gpu_chart_names(gpus):
    charts = _v2_gpu_names(CHARTS["charts"])
    latest = _v2_gpu_names(load("allmetrics.json"))
    assert not any(k.startswith("nvidia_smi.gpu_") for k in charts)
    cat = nd.build_catalog(charts, latest, gpus, now=NOW)
    assert [(g["index"], g["uuid"]) for g in cat["gpus"]] == [(0, f"GPU-{GPU_0}"), (1, f"GPU-{GPU_1}")]
    g0 = cat["gpus"][0]
    assert g0["charts"] == {m: f"nvidia_smi.nvidia_smi_gpu_{n}_GPU-{GPU_0}" for m, n in (
        ("util", "utilization"), ("mem", "frame_buffer_memory_usage"), ("temp", "temperature"),
        ("power", "power_draw"))}
    for g in cat["gpus"]:
        assert g["mem_total"] == GPU_MEM
        assert all(c in charts and nd.chart_allowed(c) for c in g["charts"].values())


def test_catalog_lists_a_gpu_once_when_netdata_has_both_names():
    charts = {**CHARTS["charts"], **_v2_gpu_names(CHARTS["charts"])}
    cat = nd.build_catalog(charts, load("allmetrics.json"), None, now=NOW)
    assert [g["uuid"] for g in cat["gpus"]] == [f"GPU-{GPU_0}", f"GPU-{GPU_1}"]


def test_newer_gpu_memory_charts_pass_the_allmetrics_filter():
    import fnmatch
    pats = nd.ALLMETRICS_FILTER.split()
    assert any(fnmatch.fnmatchcase(f"nvidia_smi.nvidia_smi_gpu_frame_buffer_memory_usage_GPU-{GPU_0}", p)
               for p in pats)


def test_gpu_probe_runs_off_the_event_loop(fake, clock):
    import threading
    seen = []

    def probe():
        seen.append(threading.current_thread() is threading.main_thread())
        return FAKE_GPUS

    client = make_client(fake, clock)
    client.app.state.netdata._gpu_probe = probe
    client.get("/api/system/catalog", headers=GOOD)
    assert seen == [False]


# --- security -----------------------------------------------------------------------------------

ROUTES = ["/api/system/catalog", "/api/system/data?charts=system.cpu", "/api/system/alarms"]


@pytest.mark.parametrize("path", ROUTES)
def test_missing_secret_401(client, fake, path):
    assert client.get(path).status_code == 401
    assert fake.requests == []


@pytest.mark.parametrize("path", ROUTES)
def test_wrong_secret_403(client, fake, path):
    assert client.get(path, headers={"X-Panescope-Secret": "nope"}).status_code == 403
    assert fake.requests == []


@pytest.mark.parametrize("path", ROUTES)
def test_routes_are_get_only(client, path):
    r = client.post(path.split("?")[0], headers={**GOOD, "Origin": ORIGIN, "Content-Type": "application/json"},
                    content="{}")
    assert r.status_code == 405


def test_lifespan_opens_and_closes_client(fake, clock):
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    svc = app.state.netdata = nd.Netdata("http://netdata.test", transport=httpx.MockTransport(fake),
                                         gpu_probe=lambda: FAKE_GPUS, clock=clock)
    from panescope.routers import system as system_routes

    async def run():
        async with system_routes.lifespan(app):
            assert svc._client is not None
            assert (await svc.data(["system.load"], -60, 0, 6, "average"))["charts"]
        assert svc._client is None

    asyncio.run(run())


def test_encoded_query_is_not_reflected_unsafely(client):
    r = get_data(client, "system.cpu&options=" + quote("<script>"))
    assert r.status_code == 422


@pytest.mark.parametrize("after,before,points,ue,want", [
    (-900, 0, 600, 1, 450),      # 1.5 s/point would make Netdata return raw rows with holes
    (-900, 0, 300, 1, 300),
    (-3600, 0, 600, 1, 600),
    (-60, 0, 600, 1, 30),        # a short zoom: still ≥ 2 values per point
    (-60, 0, 600, 5, 6),
    (-1, 0, 600, 1, 1),
    (1_794_000_000, 1_794_000_900, 600, 1, 450),   # absolute range
])
def test_effective_points_keeps_two_values_per_point(after, before, points, ue, want):
    from panescope.system.netdata import Netdata
    assert Netdata.effective_points(after, before, points, ue, now=1_794_100_000) == want


# --- charts that stopped ----------------------------------------------------------------------------

@pytest.mark.parametrize("raw,every,now,want", [
    (NOW - 1, 1, NOW, (NOW - 1, False)),
    (NOW - 30, 1, NOW, (NOW - 30, False)),         # 30 s: the floor, still current
    (NOW - 31, 1, NOW, (NOW - 31, True)),
    (NOW - 50, 10, NOW, (NOW - 50, False)),        # 5 intervals of a 10 s chart
    (NOW - 51, 10, NOW, (NOW - 51, True)),
    (STOPPED_AT, 1, NOW, (STOPPED_AT, True)),
    (0, 1, NOW, (None, True)),                     # Netdata's "never collected"
    (None, 1, NOW, (None, False)),                 # no age given (an older Netdata): not claimed stopped
    ("x", 1, NOW, (None, False)),
    (True, 1, NOW, (None, False)),
])
def test_freshness_threshold(raw, every, now, want):
    assert nd.freshness(raw, every, now) == want


def test_catalog_says_which_disk_and_mount_stopped(client):
    cat = client.get("/api/system/catalog", headers=GOOD).json()
    mounts = {m["mount"]: m for m in cat["mounts"]}
    arch = mounts["/srv/archive"]
    assert (arch["updated"], arch["stale"], arch["source"]) == (STOPPED_AT, True, "netdata")
    assert arch["used"] > 0                                    # the last numbers are kept, marked as old
    for m in ("/", "/boot", "/data", "/srv/media"):
        assert (mounts[m]["updated"], mounts[m]["stale"]) == (NOW - 1, False), m
    disks = {d["id"]: d for d in cat["disks"]}
    assert (disks["disk.nvme1n1"]["updated"], disks["disk.nvme1n1"]["stale"]) == (STOPPED_AT, True)
    assert all(not d["stale"] and d["updated"] == NOW - 1 for k, d in disks.items() if k != "disk.nvme1n1")


def test_catalog_ages_come_from_one_fresh_allmetrics_request(client, fake, clock):
    """The chart list is cached; a later catalog must not call a chart stopped only because its list is
    old: the ages come from the same allmetrics request as the values."""
    get_data(client, "system.load")                            # the list, read at NOW
    clock.t += 59                                              # the list is 59 s old, still cached
    for cid, v in fake.allmetrics.items():                     # allmetrics, read now: 59 s on, but /data
        if v["last_updated"] != STOPPED_AT and cid != "disk_space./data":   # stopped just after the list
            v["last_updated"] += 59
    cat = client.get("/api/system/catalog", headers=GOOD).json()
    assert len(fake.paths("/api/v1/charts")) == 1
    assert {m["mount"] for m in cat["mounts"] if m["stale"]} == {"/srv/archive", "/data"}
    assert {d["id"] for d in cat["disks"] if d["stale"]} == {"disk.nvme1n1"}
    assert set(nd.ALLMETRICS_FILTER.split()) >= {"disk_space.*", "disk.*"}
    # an answer without last_entry falls back to the cached list, measured when the list was read
    r = get_data(client, "disk.sdb,disk.nvme1n1").json()["charts"]
    assert (r["disk.sdb"]["stale"], r["disk.nvme1n1"]["stale"]) == (False, True)


def test_catalog_falls_back_to_the_chart_list_measured_when_it_was_read():
    charts = nd.compact_chart_list(json.dumps(CHARTS).encode())
    latest = {k: {kk: vv for kk, vv in v.items() if kk != "last_updated"}
              for k, v in load("allmetrics.json").items()}      # no last_updated at all
    cat = nd.build_catalog(charts, latest, None, now=NOW + 59, charts_at=NOW)
    assert {m["mount"] for m in cat["mounts"] if m["stale"]} == {"/srv/archive"}
    assert {d["id"] for d in cat["disks"] if d["stale"]} == {"disk.nvme1n1"}
    assert cat["ts"] == NOW + 59


def test_data_says_a_chart_stopped(client):
    body = get_data(client, "disk_space./srv/archive,system.load,system.cpu").json()
    arch = body["charts"]["disk_space./srv/archive"]
    assert (arch["updated"], arch["stale"]) == (STOPPED_AT, True)
    assert arch["data"][-1][0] < STOPPED_AT and arch["before"] < STOPPED_AT   # Netdata's rows end there
    load_ = body["charts"]["system.load"]
    assert (load_["updated"], load_["stale"]) == (DATA_FIX["system.load"]["last_entry"], False)


def test_data_without_last_entry_uses_the_chart_list(client, fake):
    """The generic answer of the fake has no last_entry (as an older Netdata): the chart list's age is used,
    measured when the list was read; a 404 (no data in range) also says whether the chart stopped."""
    fake.status["disk.sda"] = 404
    r = get_data(client, "disk.nvme1n1,disk.sdb,disk.sda").json()["charts"]
    assert (r["disk.nvme1n1"]["updated"], r["disk.nvme1n1"]["stale"]) == (STOPPED_AT, True)
    assert (r["disk.sdb"]["updated"], r["disk.sdb"]["stale"]) == (NOW - 1, False)
    assert r["disk.sda"]["data"] == [] and (r["disk.sda"]["updated"], r["disk.sda"]["stale"]) == (NOW - 1, False)


def test_data_measures_the_answers_last_entry_against_now(client, clock):
    """The answer's own last_entry is measured when the answer is read, not when the cached chart list was."""
    get_data(client, "system.load")                            # the chart list, read at NOW
    clock.t += 59                                              # still cached; system.load's answer is unchanged
    r = get_data(client, "system.load").json()["charts"]["system.load"]
    assert r["updated"] == DATA_FIX["system.load"]["last_entry"] and r["stale"] is True


def test_cached_catalog_does_not_outlive_a_current_mount(client, fake, clock):
    """A mount current when the catalog was built (its last value 29 s old) stops: the cached catalog is not
    served once that value would count as stopped; a new allmetrics read says so."""
    fake.allmetrics["disk_space./data"]["last_updated"] = NOW - 29
    cat = client.get("/api/system/catalog", headers=GOOD).json()
    assert not {m["mount"]: m for m in cat["mounts"]}["/data"]["stale"]
    clock.t += 1                                               # 30 s: still current, still the cached catalog
    client.get("/api/system/catalog", headers=GOOD)
    assert len(fake.paths("/api/v1/allmetrics")) == 1
    clock.t += 1                                               # 31 s
    cat = client.get("/api/system/catalog", headers=GOOD).json()
    assert len(fake.paths("/api/v1/allmetrics")) == 2
    mounts = {m["mount"]: m for m in cat["mounts"]}
    assert (mounts["/data"]["updated"], mounts["/data"]["stale"]) == (NOW - 29, True)
    assert not mounts["/"]["stale"]


def test_catalog_ages_from_the_chart_list_keep_the_cache(client, fake, clock):
    """Without allmetrics' last_updated a new read would tell nothing new: the catalog stays cached 60 s."""
    for v in fake.allmetrics.values():
        v.pop("last_updated", None)
    client.get("/api/system/catalog", headers=GOOD)
    clock.t += 59
    client.get("/api/system/catalog", headers=GOOD)
    assert len(fake.paths("/api/v1/allmetrics")) == 1
    assert nd.catalog_fresh_until({}, {}, NOW) == float("inf")


# --- a marked (slow) drive's row comes from the lane --------------------------------------------------

LANE_SIZES = {"total": 4000 << 30, "used": 3000 << 30, "free": 900 << 30, "inodes_used": 7}


def with_lane(client, tmp_path, monkeypatch, mounted=True):
    from panescope.routers.storage import StorageConfig, StorageState
    from panescope.storage import scan as scan_mod
    from panescope.storage.lane import SlowLane
    from panescope.storage.store import Store
    st = Store(tmp_path / "st")
    st.open()
    monkeypatch.setattr(scan_mod, "mount_points", lambda *a: {"/srv/archive"} if mounted else set())
    cfg = StorageConfig(enabled=False, dir=st.dir, mounts=["/"], weekly=[], hour=4, cap_bytes=1 << 30,
                        slow=("/srv/archive",))
    lane = SlowLane(st, ["/srv/archive"], present=lambda m: True, scope=lambda: (), clock=lambda: NOW)
    client.app.state.storage = StorageState(cfg, store=st, scheduler=None, lane=lane)
    return st, lane


def test_a_marked_drive_row_is_the_lanes_sizes(client, tmp_path, monkeypatch):
    st, lane = with_lane(client, tmp_path, monkeypatch)
    st.set_lane("/srv/archive", next_round=9_000, sizes=json.dumps(LANE_SIZES), sizes_at=NOW - 300)
    lane.load()
    mounts = [m for m in client.get("/api/system/catalog", headers=GOOD).json()["mounts"]
              if m["mount"] == "/srv/archive"]
    assert mounts == [{"id": "lane:/srv/archive", "mount": "/srv/archive", "total": 4000 << 30,
                       "used": 3000 << 30, "avail": 900 << 30, "updated": NOW - 300, "stale": False,
                       "source": "lane"}]                        # Netdata's frozen row is gone


def test_a_marked_drive_that_does_not_answer_is_stale(client, tmp_path, monkeypatch):
    st, lane = with_lane(client, tmp_path, monkeypatch)
    st.set_drive_state("/srv/archive", answered=NOW - 900, silent_since=NOW - 600)
    st.set_lane("/srv/archive", next_round=9_000, sizes=json.dumps(LANE_SIZES), sizes_at=NOW - 900)
    lane.load()
    cat = client.get("/api/system/catalog", headers=GOOD).json()
    (row,) = [m for m in cat["mounts"] if m["mount"] == "/srv/archive"]
    assert (row["updated"], row["stale"], row["source"]) == (NOW - 900, True, "lane")
    # the cached catalog itself keeps Netdata's rows: the lane's row is added per request
    assert any(m["source"] == "netdata" and m["mount"] == "/srv/archive"
               for m in client.app.state.netdata._catalog[1]["mounts"])


def test_a_marked_drive_without_sizes_says_no_data(client, tmp_path, monkeypatch):
    st, lane = with_lane(client, tmp_path, monkeypatch)
    lane.load()
    (row,) = [m for m in client.get("/api/system/catalog", headers=GOOD).json()["mounts"]
              if m["mount"] == "/srv/archive"]
    assert (row["updated"], row["stale"], row["total"], row["used"], row["avail"]) == (None, True, 0, 0, 0)


def test_a_marked_drive_time_without_sizes_is_no_time(client, tmp_path, monkeypatch):
    """A probe time with no sizes gives no "updated": there is no number it would date."""
    st, lane = with_lane(client, tmp_path, monkeypatch)
    lane.load()
    lane.drives["/srv/archive"].sizes_at = NOW - 300
    (row,) = [m for m in client.get("/api/system/catalog", headers=GOOD).json()["mounts"]
              if m["mount"] == "/srv/archive"]
    assert (row["updated"], row["stale"]) == (None, True)


def test_a_marked_drive_with_old_sizes_is_stale(client, tmp_path, monkeypatch):
    """Sizes a probe gave long ago are not current, though the drive is not silent."""
    from panescope.routers.system import lane_sizes_max_age
    st, lane = with_lane(client, tmp_path, monkeypatch)
    bound = lane_sizes_max_age(lane)
    assert bound == 2 * lane.sizes_every + lane.probe_timeout
    for age, stale in ((int(bound), False), (int(bound) + 1, True), (7 * 24 * 3600, True)):
        st.set_lane("/srv/archive", next_round=9_000, sizes=json.dumps(LANE_SIZES), sizes_at=NOW - age)
        lane.load()
        (row,) = [m for m in client.get("/api/system/catalog", headers=GOOD).json()["mounts"]
                  if m["mount"] == "/srv/archive"]
        assert (row["updated"], row["stale"]) == (NOW - age, stale), age


def test_an_unmounted_marked_drive_has_no_row(client, tmp_path, monkeypatch):
    st, lane = with_lane(client, tmp_path, monkeypatch, mounted=False)
    st.set_lane("/srv/archive", next_round=9_000, sizes=json.dumps(LANE_SIZES), sizes_at=NOW - 300)
    lane.load()
    cat = client.get("/api/system/catalog", headers=GOOD).json()
    assert "/srv/archive" not in {m["mount"] for m in cat["mounts"]}
    assert "/" in {m["mount"] for m in cat["mounts"]}
