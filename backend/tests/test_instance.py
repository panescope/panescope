"""P21 ``/api/instance`` and the P22 per-view tmux gate."""
import asyncio
import os

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from panescope import instance as inst_mod
from panescope.config import Settings
from panescope.instance import Instance
from panescope.main import create_app
from panescope.tmux import cli
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
WS = {**GOOD, "Origin": ORIGIN}


def _fake_tmux(tmp_path, out: str, rc: int = 0) -> str:
    p = tmp_path / "tmux"
    p.write_text(f"#!/bin/sh\necho '{out}'\nexit {rc}\n")
    p.chmod(0o755)
    return str(p)


# --- tmux_status ---------------------------------------------------------------------

@pytest.mark.parametrize("out, ok, version", [
    ("tmux 3.8", True, "3.8"),
    ("tmux 3.10a", True, "3.10a"),
    ("tmux next-3.9", True, "next-3.9"),
    ("tmux 3.7", False, "3.7"),
    ("tmux 3.2a", False, "3.2a"),
    ("garbage", False, "garbage"),
])
def test_probe_versions(tmp_path, monkeypatch, out, ok, version):
    monkeypatch.setattr(cli, "TMUX_BIN", _fake_tmux(tmp_path, out))
    st = cli._probe_tmux()
    assert st["ok"] is ok and st["version"] == version and st["need"] == "3.8"
    assert (st["detail"] is None) is ok


def test_probe_missing_binary(monkeypatch):
    monkeypatch.setattr(cli, "TMUX_BIN", "/nonexistent/tmux")
    st = cli._probe_tmux()
    assert not st["ok"] and "not found" in st["detail"]


def test_refresh_never_changes_the_gate(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "_status", None)
    monkeypatch.setattr(cli, "TMUX_BIN", _fake_tmux(tmp_path, "tmux 3.2a"))
    assert not cli.tmux_status()["ok"]
    (tmp_path / "new").mkdir()
    monkeypatch.setattr(cli, "TMUX_BIN", _fake_tmux(tmp_path / "new", "tmux 3.8"))
    assert cli.tmux_status(refresh=True)["ok"]   # display: fixed
    assert not cli.tmux_status()["ok"]            # gate: still closed until restart
    with pytest.raises(cli.TmuxUnsupported, match=r"3\.2a.*\[tmux\] bin"):
        cli.require_supported_tmux()


# --- the gate in the app ----------------------------------------------------------------

@pytest.fixture
def old_tmux_app(tmp_path, monkeypatch):
    bad = {"ok": False, "version": "3.2a", "need": "3.8", "bin": "/usr/bin/tmux",
           "detail": "/usr/bin/tmux is tmux 3.2a; tmux >= 3.8 is required"}
    monkeypatch.setattr(cli, "_status", bad)
    calls = []

    async def no_tmux(*a, **k):  # nothing may run tmux behind a closed gate
        calls.append(a)
        raise AssertionError("tmux was run")

    monkeypatch.setattr(cli, "run", no_tmux)
    monkeypatch.setattr(cli, "TMUX_BIN", _fake_tmux(tmp_path, "tmux 3.2a"))
    with TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))) as c:
        yield c
    assert calls == []


def test_old_tmux_backend_still_starts(old_tmux_app):
    c = old_tmux_app
    assert c.get("/api/health", headers=GOOD).status_code == 200
    for path in ("/api/sessions", "/api/panes/1/capture"):
        r = c.get(path, headers=GOOD)
        assert r.status_code == 503, path
        d = r.json()["detail"]
        assert d["code"] == "tmux_unsupported" and d["version"] == "3.2a" and d["need"] == "3.8"
    r = c.post("/api/sessions", headers={**GOOD, "Origin": ORIGIN}, json={"name": "x"})
    assert r.status_code == 503


@pytest.mark.parametrize("path", ["/ws/events", "/ws/term/1"])
def test_old_tmux_websockets_close_4503(old_tmux_app, path):
    with old_tmux_app.websocket_connect(path, headers=WS) as ws:
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_text()
    assert e.value.code == 4503


def test_secret_still_checked_before_gate(old_tmux_app):
    assert old_tmux_app.get("/api/sessions").status_code == 401


# --- Instance -----------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _counting(result):
    n = {"calls": 0}

    async def probe():
        n["calls"] += 1
        return dict(result)
    return probe, n


def test_cache_and_recheck_limits():
    clock = Clock()
    p, n = _counting({"ok": True})
    inst = Instance({"x": p}, clock=clock)
    run = asyncio.run
    assert run(inst.features()) == {"x": {"ok": True}} and n["calls"] == 1
    run(inst.features())
    clock.t += 3
    run(inst.features(recheck=True))      # < RECHECK_MIN: cached
    assert n["calls"] == 1
    clock.t += 3
    run(inst.features(recheck=True))      # >= RECHECK_MIN: re-probed
    assert n["calls"] == 2
    clock.t += inst_mod.CACHE_TTL
    run(inst.features())                  # TTL expired
    assert n["calls"] == 3


def test_failing_probe_is_reported_not_raised():
    async def boom():
        raise RuntimeError("x")
    p, _ = _counting({"ok": True})
    f = asyncio.run(Instance({"bad": boom, "good": p}).features())
    assert f["bad"] == {"ok": False, "detail": "check failed (RuntimeError)"} and f["good"]["ok"]


def test_endpoint_shape(monkeypatch):
    p, _ = _counting({"ok": False, "detail": "nope"})
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.instance = Instance({k: p for k in inst_mod.PROBES})
    c = TestClient(app)
    assert c.get("/api/instance").status_code == 401
    d = c.get("/api/instance", headers=GOOD).json()
    assert set(d) == {"name", "hostname", "user", "home", "version", "roots", "features", "checked", "warnings",
                      "timezone", "memory_actions"}
    assert d["memory_actions"]["state"] == "off"  # the switch's default
    assert d["timezone"] == inst_mod.server_timezone()
    assert d["warnings"] == []  # proxy mode (P58)
    assert d["home"] == os.path.expanduser("~")
    assert d["roots"] == [{"name": os.path.basename(os.environ["PANESCOPE_PROJECTS_ROOT"]),
                           "path": os.environ["PANESCOPE_PROJECTS_ROOT"]}]
    assert set(d["features"]) == {"tmux", "netdata", "gpu", "docker", "vscode", "git", "bwrap", "libreoffice",
                                 "poppler", "ffmpeg"}
    assert c.get("/api/instance?recheck=1", headers=GOOD).status_code == 200
    assert c.get("/api/instance?recheck=maybe", headers=GOOD).status_code == 422


# --- the server's time zone ------------------------------------------------------------

def _etc(tmp_path, link: str | None = None, timezone: str | None = None) -> str:
    etc = tmp_path / "etc"
    etc.mkdir()
    if link is not None:
        os.symlink(link, etc / "localtime")      # the target need not exist: only the link is read
    if timezone is not None:
        (etc / "timezone").write_text(timezone)
    return str(etc)


@pytest.mark.parametrize("tz, want", [
    ("Asia/Tokyo", "Asia/Tokyo"),
    (":Europe/Berlin", "Europe/Berlin"),
    (":/usr/share/zoneinfo/America/St_Johns", "America/St_Johns"),
    ("UTC", "UTC"),
])
def test_timezone_from_tz(tmp_path, tz, want):
    assert inst_mod.server_timezone({"TZ": tz}, _etc(tmp_path, "/usr/share/zoneinfo/Asia/Baku")) == want


@pytest.mark.parametrize("link, want", [
    ("/usr/share/zoneinfo/Asia/Baku", "Asia/Baku"),
    ("../usr/share/zoneinfo/Etc/UTC", "Etc/UTC"),
    ("/usr/share/zoneinfo/posix/Asia/Kolkata", "Asia/Kolkata"),
])
def test_timezone_from_localtime_link(tmp_path, link, want):
    assert inst_mod.server_timezone({}, _etc(tmp_path, link)) == want


@pytest.mark.parametrize("tz", ["", "<+04>-4", "Nowhere/Nothing", "../../etc/passwd", "Asia/Baku\nx", "A" * 200])
def test_timezone_unreadable_tz_falls_back(tmp_path, tz):
    assert inst_mod.server_timezone({"TZ": tz}, _etc(tmp_path, "/usr/share/zoneinfo/Asia/Baku")) == "Asia/Baku"


def test_timezone_from_etc_timezone(tmp_path):
    etc = _etc(tmp_path, timezone="Europe/Paris\n")
    assert inst_mod.server_timezone({}, etc) == "Europe/Paris"
    (tmp_path / "etc" / "localtime").write_text("TZif-copy")  # a copied file, not a link
    assert inst_mod.server_timezone({}, etc) == "Europe/Paris"


@pytest.mark.parametrize("link, timezone", [
    (None, None),
    ("/somewhere/else", "not a zone"),
    ("/usr/share/zoneinfo/../../../etc/passwd", "../../etc/shadow"),
])
def test_timezone_is_utc_when_nothing_names_one(tmp_path, link, timezone):
    assert inst_mod.server_timezone({}, _etc(tmp_path, link, timezone)) == "UTC"


# --- individual probes -----------------------------------------------------------------

def test_probe_docker_missing(monkeypatch):
    async def missing(*a, **k):
        raise FileNotFoundError
    monkeypatch.setattr(inst_mod, "_run", missing)
    assert asyncio.run(inst_mod.probe_docker()) == {"ok": False, "detail": "docker is not installed"}
    assert asyncio.run(inst_mod.probe_git()) == {"ok": False, "detail": "git is not installed"}


def test_probe_docker_permission(monkeypatch):
    async def denied(*a, **k):
        return 1, "", "permission denied while trying to connect to the Docker daemon socket\nmore"
    monkeypatch.setattr(inst_mod, "_run", denied)
    d = asyncio.run(inst_mod.probe_docker())
    assert not d["ok"] and d["detail"].startswith("permission denied") and "more" not in d["detail"]


def test_probe_netdata_unreachable(monkeypatch):
    monkeypatch.setenv("PANESCOPE_NETDATA_URL", "http://127.0.0.1:9")  # discard port: refused
    d = asyncio.run(inst_mod.probe_netdata())
    assert d["ok"] is False and "no Netdata at http://127.0.0.1:9" in d["detail"]


def test_probe_vscode(monkeypatch, tmp_path):
    monkeypatch.setenv("PANESCOPE_CODE", "0")
    assert asyncio.run(inst_mod.probe_vscode())["enabled"] is False
    monkeypatch.setenv("PANESCOPE_CODE", "1")
    monkeypatch.setenv("PANESCOPE_CODE_INSTALL_DIR", str(tmp_path))
    d = asyncio.run(inst_mod.probe_vscode())
    assert not d["ok"] and "not installed" in d["detail"]
    (tmp_path / "code-abc123").mkdir()
    (tmp_path / "current").symlink_to("code-abc123")
    assert asyncio.run(inst_mod.probe_vscode()) == {"ok": True, "enabled": True, "commit": "abc123"}


def test_vscode_answers_fresh_inside_the_cache(monkeypatch, tmp_path):
    """After `code install` the next load shows VS Code, not the cached "not installed"; others stay cached."""
    monkeypatch.setenv("PANESCOPE_CODE", "1")
    monkeypatch.setenv("PANESCOPE_CODE_INSTALL_DIR", str(tmp_path))
    clock = Clock()
    other, n = _counting({"ok": True})
    inst = Instance({"vscode": inst_mod.probe_vscode, "other": other}, clock=clock)
    assert asyncio.run(inst.features())["vscode"]["ok"] is False
    (tmp_path / "code-abc123").mkdir()
    (tmp_path / "current").symlink_to("code-abc123")
    clock.t += 1
    f = asyncio.run(inst.features())
    assert f["vscode"] == {"ok": True, "enabled": True, "commit": "abc123"} and n["calls"] == 1


def test_probe_tmux_reports_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_status", {"ok": False})
    monkeypatch.setattr(cli, "TMUX_BIN", _fake_tmux(tmp_path, "tmux 3.8"))
    d = asyncio.run(inst_mod.probe_tmux())
    assert d["ok"] is True and d["active"] is False
