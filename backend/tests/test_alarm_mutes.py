"""Alarm mutes: the state file, the mute and unmute routes, and the alarms answer with mutes laid over it.

Netdata is the fixtures' fake (``test_system_netdata.FakeNetdata``) with invented alarms.
"""
from __future__ import annotations

import json
import logging
import os

import pytest

from panescope.system import mutes
from tests.conftest import ORIGIN
from tests.test_system_netdata import GOOD, FakeNetdata, make_client  # noqa: F401 (fixtures below)
from tests.test_system_netdata import Clock

MUT = {**GOOD, "Origin": ORIGIN, "X-Auth-Email": "op@example.test"}
T0 = 1_800_000_000


def _alarm(i: int, name: str, chart: str, status: str, since: int = T0 - 60) -> dict:
    return {"id": i, "name": name, "chart": chart, "status": status, "value_string": "99%",
            "summary": f"{name} summary", "last_status_change": since}


class Wall:
    def __init__(self) -> None:
        self.t = float(T0)

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def wall(monkeypatch) -> Wall:
    w = Wall()
    monkeypatch.setattr(mutes, "now", w)
    return w


@pytest.fixture
def state(tmp_path, monkeypatch):
    p = tmp_path / "state" / mutes.FILE_NAME
    monkeypatch.setattr(mutes, "state_path", lambda: p)
    return p


@pytest.fixture
def fake() -> FakeNetdata:
    f = FakeNetdata()
    f.active = {**f.active, "now": T0, "alarms": {
        "system.ram.ram_in_use": _alarm(3, "ram_in_use", "system.ram", "CRITICAL"),
        "disk_space._.disk_full": _alarm(4, "disk_full", "disk_space./", "WARNING"),
        "system.cpu.cpu_hot": _alarm(5, "cpu_hot", "system.cpu", "WARNING"),
    }}
    return f


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(fake, clock, state, wall):
    return make_client(fake, clock)


def alarms(client) -> dict:
    r = client.get("/api/system/alarms", headers=GOOD)
    assert r.status_code == 200, r.text
    return r.json()


def mute(client, name, chart, duration=None):
    body = {"name": name, "chart": chart}
    if duration is not None:
        body["duration"] = duration
    return client.post("/api/system/alarms/mute", json=body, headers=MUT)


def unmute(client, name, chart):
    return client.post("/api/system/alarms/unmute", json={"name": name, "chart": chart}, headers=MUT)


def by_name(body: dict) -> dict:
    return {a["name"]: a for a in body["active"]}


def test_no_mutes_answer(client, state):
    body = alarms(client)
    assert body["counts"] == {"warning": 2, "critical": 1, "muted": 0}
    assert body["mutes"] == [] and body["mutes_warning"] is None
    assert all(a["mute"] is None for a in body["active"])
    assert not state.exists()   # a read never writes


def test_muted_critical_raises_neither_count_nor_critical(client, state, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    r = mute(client, "ram_in_use", "system.ram")
    assert r.status_code == 200, r.text
    assert r.json()["mutes"] == [{"name": "ram_in_use", "chart": "system.ram", "until": None, "at": T0}]
    body = alarms(client)
    assert body["counts"] == {"warning": 2, "critical": 0, "muted": 1}
    a = by_name(body)
    assert a["ram_in_use"]["mute"] == {"until": None} and a["ram_in_use"]["status"] == "CRITICAL"  # stays listed
    assert a["cpu_hot"]["mute"] is None
    audit = [x.getMessage() for x in caplog.records if x.name == "panescope.audit"]
    assert any(m.startswith("op@example.test alarms.mute ") and '"name": "ram_in_use"' in m
               and '"duration": "until_unmuted"' in m for m in audit), audit
    # kept on the server, in the state file
    assert json.loads(state.read_text())["mutes"][0]["name"] == "ram_in_use"


def test_unmute_restores_and_is_audited(client, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    assert mute(client, "ram_in_use", "system.ram").status_code == 200
    r = unmute(client, "ram_in_use", "system.ram")
    assert r.status_code == 200 and r.json() == {"mutes": []}
    assert alarms(client)["counts"] == {"warning": 2, "critical": 1, "muted": 0}
    audit = [x.getMessage() for x in caplog.records if x.name == "panescope.audit"]
    assert any(m.startswith("op@example.test alarms.unmute ") for m in audit), audit
    assert unmute(client, "ram_in_use", "system.ram").status_code == 200   # unmuting twice is no error


def test_timed_mute_runs_out(client, wall, state):
    r = mute(client, "ram_in_use", "system.ram", "1h")
    assert r.json()["mutes"][0]["until"] == T0 + 3600
    wall.t = T0 + 3599
    assert alarms(client)["counts"]["critical"] == 0
    wall.t = T0 + 3600
    body = alarms(client)
    assert body["counts"] == {"warning": 2, "critical": 1, "muted": 0} and body["mutes"] == []
    mute(client, "cpu_hot", "system.cpu", "8h")   # the next write drops the expired one
    assert [m["name"] for m in json.loads(state.read_text())["mutes"]] == ["cpu_hot"]


@pytest.mark.parametrize("duration,secs", [("1h", 3600), ("8h", 8 * 3600), ("1d", 86400)])
def test_durations(client, duration, secs):
    assert mute(client, "cpu_hot", "system.cpu", duration).json()["mutes"][0]["until"] == T0 + secs


def test_remute_replaces_the_time(client):
    mute(client, "cpu_hot", "system.cpu", "1h")
    r = mute(client, "cpu_hot", "system.cpu")
    assert r.json()["mutes"] == [{"name": "cpu_hot", "chart": "system.cpu", "until": None, "at": T0}]


def test_matched_by_name_and_chart_not_id(client, fake):
    mute(client, "disk_full", "disk_space./")
    # Netdata restarts: new ids; another chart with the same alarm name is not muted
    fake.active = {**fake.active, "alarms": {
        "a": _alarm(77, "disk_full", "disk_space./", "CRITICAL"),
        "b": _alarm(78, "disk_full", "disk_space./home", "WARNING")}}
    client.app.state.netdata._alarms = None   # drop the 10 s cache
    body = alarms(client)
    assert body["counts"] == {"warning": 1, "critical": 0, "muted": 1}


def test_mute_of_an_alarm_not_active_is_listed(client):
    mute(client, "gone_alarm", "system.gone")
    body = alarms(client)
    assert body["mutes"][0]["name"] == "gone_alarm" and body["counts"]["muted"] == 0


def test_cached_answer_is_not_changed(client):
    mute(client, "ram_in_use", "system.ram")
    alarms(client)
    cached = client.app.state.netdata._alarms[1]
    assert "mute" not in cached["active"][0] and cached["counts"] == {"warning": 2, "critical": 1}


@pytest.mark.parametrize("raw", [b"{not json", b"\xff\xfe", b"[]", b'{"mutes": 3}', b"null"])
def test_broken_state_file_means_no_mutes_and_a_warning(client, state, raw, caplog):
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_bytes(raw)
    caplog.set_level(logging.WARNING, logger="panescope.system.mutes")
    body = alarms(client)
    assert body["counts"] == {"warning": 2, "critical": 1, "muted": 0}
    assert body["mutes"] == [] and "no alarm is muted" in body["mutes_warning"]
    alarms(client)
    assert sum("no alarm is muted" in r.getMessage() for r in caplog.records) == 1   # logged once, not per poll
    # the next mute keeps the broken file aside and starts a clean one
    assert mute(client, "cpu_hot", "system.cpu").status_code == 200
    assert state.with_name(state.name + ".broken").read_bytes() == raw
    assert alarms(client)["mutes_warning"] is None


def test_unreadable_state_file_is_a_warning(client, state):
    state.mkdir(parents=True)   # a folder where the file should be
    body = alarms(client)
    assert body["mutes"] == [] and body["mutes_warning"]


DEEP = 100_000
ENTRY = '{"name": "cpu_hot", "chart": "system.cpu", "until": null, "at": 1}'


@pytest.mark.parametrize("raw", [
    pytest.param(b'{"v": 1, "mutes": ' + b"[" * DEEP + b"]" * DEEP + b"}", id="nested-at-the-top"),
    pytest.param(('{"v": 1, "mutes": [' + ENTRY + ', {"name": "a", "chart": "b", "x": '
                  + "[" * DEEP + "]" * DEEP + "}]}").encode(), id="nested-inside-an-entry"),
    pytest.param(b'{"v": 1, "mutes": [' + b'{"a": ' * DEEP + b"1" + b"}" * DEEP + b"]}", id="nested-objects"),
    pytest.param(b'{"v": 2, "mutes": [' + ENTRY.encode() + b'], "more": 1}', id="unknown-format"),
    pytest.param(b'{"mutes": [' + ENTRY.encode() + b"]}", id="no-format"),
    pytest.param(b'{"v": true, "mutes": [' + ENTRY.encode() + b"]}", id="format-true"),
    pytest.param(b'{"v": 1, "mutes": [' + b",".join([ENTRY.encode()] * (mutes.MAX_MUTES + 1)) + b"]}",
                 id="more-than-max-mutes"),
])
def test_any_content_is_a_warning_never_a_failed_call(client, state, raw):
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_bytes(raw)
    for _ in range(2):
        body = alarms(client)   # 200, with the real alarms still counted
        assert body["counts"] == {"warning": 2, "critical": 1, "muted": 0}
        assert body["mutes"] == [] and "no alarm is muted" in body["mutes_warning"]
    # the next mute sets the file aside and starts a clean one; so does the next unmute
    assert mute(client, "ram_in_use", "system.ram").status_code == 200
    assert state.with_name(state.name + ".broken").read_bytes() == raw
    assert json.loads(state.read_text())["v"] == 1
    body = alarms(client)
    assert body["mutes_warning"] is None and body["counts"]["critical"] == 0
    state.write_bytes(raw)
    assert client.post("/api/system/alarms/unmute", json={"name": "a", "chart": "b"}, headers=MUT).status_code == 200
    assert alarms(client)["mutes_warning"] is None


def test_a_file_too_large_is_not_read(client, state, monkeypatch):
    monkeypatch.setattr(mutes, "MAX_BYTES", 1000)
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"v": 1, "mutes": [{"name": "cpu_hot", "chart": "system.cpu",
                                                     "until": None, "at": 1, "pad": "x" * 1000}]}))
    body = alarms(client)
    assert body["mutes"] == [] and "larger than 1000 bytes" in body["mutes_warning"]
    assert mute(client, "cpu_hot", "system.cpu").status_code == 200
    assert state.with_name(state.name + ".broken").exists()


def test_the_largest_file_the_writer_makes_fits_the_cap(client, state):
    long = "\U0001f525" * mutes.MAX_LEN   # each one written as a 12-byte escape pair
    assert mutes.valid_text(long)
    mutes._write(state, [{"name": f"{i:03d}" + long[3:], "chart": long, "until": 2**53, "at": 2**53}
                         for i in range(mutes.MAX_MUTES)])
    assert state.stat().st_size <= mutes.MAX_BYTES
    assert len(alarms(client)["mutes"]) == mutes.MAX_MUTES


def test_a_fifo_in_place_of_the_file_does_not_hang(client, state):
    state.parent.mkdir(parents=True)
    os.mkfifo(state)
    body = alarms(client)
    assert body["mutes"] == [] and "not a regular file" in body["mutes_warning"]
    assert mute(client, "cpu_hot", "system.cpu").status_code == 200
    assert alarms(client)["mutes_warning"] is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes anywhere")
def test_unwritable_state_folder_answers_a_plain_reason(client, state):
    state.parent.mkdir(parents=True)
    state.parent.chmod(0o500)
    try:
        for route in ("mute", "unmute"):
            r = client.post(f"/api/system/alarms/{route}", json={"name": "cpu_hot", "chart": "system.cpu"},
                            headers=MUT)
            assert r.status_code == 503
            assert "cannot be written" in r.json()["detail"] and "Permission denied" in r.json()["detail"]
        body = alarms(client)   # the alarms call is untouched
        assert body["counts"] == {"warning": 2, "critical": 1, "muted": 0} and body["mutes_warning"] is None
    finally:
        state.parent.chmod(0o700)


@pytest.mark.parametrize("bad", ["a\u0085b", "a‮b", "a​b", "a b", "a b", "a\ud800b"])
def test_controls_and_bidi_are_not_printable(bad):
    assert not mutes.valid_text(bad)
    assert mutes.valid_text("disk_space./ hot")


@pytest.mark.parametrize("stamp", [-1, 2**53 + 1, 10**400, 1.5])
def test_times_outside_what_a_browser_holds_are_skipped(client, state, stamp):
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"v": 1, "mutes": [
        {"name": "cpu_hot", "chart": "system.cpu", "until": stamp, "at": 1},
        {"name": "ram_in_use", "chart": "system.ram", "until": None, "at": stamp},
    ]}))
    assert alarms(client)["mutes"] == [{"name": "ram_in_use", "chart": "system.ram", "until": None, "at": 0}]


def test_entries_that_do_not_fit_are_skipped(client, state):
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"v": 1, "mutes": [
        {"name": "ram_in_use", "chart": "system.ram", "until": None, "at": 1},
        {"name": "cpu_hot", "chart": "system.cpu", "until": "soon"},
        {"name": "x\nforged", "chart": "system.cpu", "until": None},
        {"name": "", "chart": "system.cpu"},
        "junk",
        {"name": "ram_in_use", "chart": "system.ram", "until": T0 - 1},   # a duplicate key: the first wins
    ]}))
    body = alarms(client)
    assert [m["name"] for m in body["mutes"]] == ["ram_in_use"] and body["mutes_warning"] is None


@pytest.mark.parametrize("body", [
    {"name": "cpu_hot"},
    {"name": "cpu_hot", "chart": ""},
    {"name": "cpu_hot", "chart": "system.cpu", "duration": "2h"},
    {"name": "cpu_hot", "chart": "system.cpu", "duration": 3600},
    {"name": "cpu_hot", "chart": "system.cpu", "extra": 1},
    {"name": "x" * 256, "chart": "system.cpu"},
    {"name": "cpu\x00hot", "chart": "system.cpu"},
    {"name": "cpu_hot", "chart": "system\x7fcpu"},
    {"name": ["cpu_hot"], "chart": "system.cpu"},
])
def test_bad_bodies_422(client, state, body):
    assert client.post("/api/system/alarms/mute", json=body, headers=MUT).status_code == 422
    assert not state.exists()


def test_bad_unmute_body_422(client):
    assert client.post("/api/system/alarms/unmute", json={"name": "a", "chart": "b", "duration": "1h"},
                       headers=MUT).status_code == 422


def test_cap_on_the_number_of_mutes(client, monkeypatch):
    monkeypatch.setattr(mutes, "MAX_MUTES", 2)
    assert mute(client, "a", "c").status_code == 200
    assert mute(client, "b", "c").status_code == 200
    assert mute(client, "c", "c").status_code == 409
    assert mute(client, "a", "c", "1h").status_code == 200   # re-muting one held is fine


def test_mutes_need_the_gates(client, state):
    body = {"name": "cpu_hot", "chart": "system.cpu"}
    assert client.post("/api/system/alarms/mute", json=body, headers={"Origin": ORIGIN}).status_code == 401
    assert client.post("/api/system/alarms/mute", json=body, headers=GOOD).status_code == 403   # no Origin
    r = client.post("/api/system/alarms/mute", content=json.dumps(body),
                    headers={**MUT, "Content-Type": "text/plain"})
    assert r.status_code in (403, 415)
    assert not state.exists()


def test_mutes_work_while_netdata_is_down(client, fake):
    fake.down = RuntimeError("down")
    assert mute(client, "cpu_hot", "system.cpu").status_code == 200
