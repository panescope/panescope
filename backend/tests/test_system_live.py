"""Read-only checks against the real local Netdata + NVML (``-m live``; run by default here).

Skipped when Netdata does not answer on PANESCOPE_NETDATA_URL / 127.0.0.1:19999.
"""
from __future__ import annotations

import getpass
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.system import netdata as nd
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
URL = os.environ.get("PANESCOPE_NETDATA_URL", nd.DEFAULT_URL)


def _netdata_up() -> bool:
    try:
        return httpx.get(f"{URL}/api/v1/info", timeout=2, trust_env=False).status_code == 200
    except httpx.HTTPError:
        return False


pytestmark = [pytest.mark.live, pytest.mark.skipif(not _netdata_up(), reason="no local Netdata")]


@pytest.fixture(scope="module")
def live():
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.netdata = nd.Netdata(URL)
    return TestClient(app)


@pytest.fixture(scope="module")
def catalog(live):
    r = live.get("/api/system/catalog", headers=GOOD)
    assert r.status_code == 200, r.text
    return r.json()


def _catalog_ids(cat) -> list[str]:
    return [*cat["system"].values(), *(c for g in cat["gpus"] for c in g["charts"].values()),
            *(d["id"] for d in cat["disks"]), *(m["id"] for m in cat["mounts"]), *(i["id"] for i in cat["ifaces"]),
            *(c for x in cat["containers"] for c in x["charts"].values()),
            *(c for u in cat["users"] for c in u["charts"].values())]


def test_live_catalog(catalog):
    assert catalog["gpus"], "NVML should see the GPUs"
    assert [g["index"] for g in catalog["gpus"]] == list(range(len(catalog["gpus"])))
    assert all(g["mem_total"] > 1 << 30 for g in catalog["gpus"])
    assert any(d["label"] == "root" for d in catalog["disks"])
    mounts = {m["mount"]: m for m in catalog["mounts"]}
    assert "/" in mounts and not any(m.startswith(("/run", "/var/snap", "/boot/efi")) for m in mounts)
    root = mounts["/"]
    assert root["total"] > 100 << 30 and 0 < root["used"] < root["total"] and 0 <= root["avail"] < root["total"]
    assert all(nd.chart_allowed(c) for c in _catalog_ids(catalog))
    assert getpass.getuser() in {u["name"] for u in catalog["users"]}


def test_live_typical_system_view_request(live, catalog):
    ids = _catalog_ids(catalog)[:30]
    t0 = time.monotonic()
    r = live.get("/api/system/data", params={"charts": ",".join(ids), "after": -900, "points": 300}, headers=GOOD)
    took = time.monotonic() - t0
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["errors"] == {}, body["errors"]
    assert set(body["charts"]) == set(ids)
    for c in body["charts"].values():
        assert c["data"], c["id"]
        ts = [row[0] for row in c["data"]]
        assert ts == sorted(ts)
        assert len(c["labels"]) == len(c["data"][0]) - 1 and "time" not in c["labels"]
        assert len(c["data"]) <= 300 and c["update_every"] >= 1
        assert c["before"] > c["after"] and c["before"] > time.time() - 120
    assert took < 5


def test_live_gpu_chart_ids_exist(live, catalog):
    ids = [c for g in catalog["gpus"] for c in g["charts"].values()]
    body = live.get("/api/system/data", params={"charts": ",".join(ids), "after": -60, "points": 10},
                    headers=GOOD).json()
    assert body["errors"] == {} and set(body["charts"]) == set(ids)


def test_live_long_range_and_rejects(live):
    r = live.get("/api/system/data", params={"charts": "system.load", "after": -34560000, "points": 600,
                                             "group": "max"}, headers=GOOD)
    assert r.status_code == 200 and len(r.json()["charts"]["system.load"]["data"]) <= 600
    for bad in ("disk_space./run", "system.uptime", "system.cpu&format=csv"):
        assert live.get("/api/system/data", params={"charts": bad}, headers=GOOD).status_code == 422


def test_live_alarms(live):
    r = live.get("/api/system/alarms", headers=GOOD)
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"ts", "active", "log", "counts", "mutes", "mutes_warning"}
    c = body["counts"]
    assert c["warning"] + c["critical"] + c["muted"] == len(body["active"])
    assert len(body["log"]) <= 100
    assert all(e["when"] >= body["ts"] - 24 * 3600 for e in body["log"])
