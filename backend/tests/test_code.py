"""D76–D84: VS Code proxy, lifecycle, audit.

A fake VS Code server (Starlette on uvicorn) listens on a unix socket in tmp_path; a
fake ``systemctl`` script records its arguments. The real unit is never touched
(conftest sets PANESCOPE_CODE_SYSTEMCTL=false and a nonexistent socket for every other test).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from panescope.code.manager import CodeConfig, CodeManager
from panescope.config import Settings
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}


# ── fake upstream ────────────────────────────────────────────────────────────
async def _echo(request: Request):
    body = await request.body()
    return JSONResponse({
        "method": request.method,
        "path": request.url.path,
        "query": request.url.query,
        "headers": {k: v for k, v in request.headers.items()},
        "body": body.decode("latin-1"),
    })


async def _workbench(request: Request):
    return HTMLResponse("<html>workbench</html>", headers={"x-frame-options": "SAMEORIGIN"})


async def _big(request: Request):
    return Response(b"x" * (3 * 1024 * 1024), media_type="application/octet-stream")


async def _ws(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes") is not None:
                await ws.send_bytes(msg["bytes"][::-1])
            else:
                text = msg.get("text") or ""
                if text == "close-me":
                    await ws.close(code=4001)
                    return
                if text == "headers":
                    await ws.send_text(json.dumps(dict(ws.headers.items())))
                else:
                    await ws.send_text(text.upper())
    except WebSocketDisconnect:
        return


fake_app = Starlette(routes=[
    Route("/code/", _workbench),
    Route("/code/big", _big),
    Route("/code/{rest:path}", _echo, methods=["GET", "POST", "PUT", "DELETE"]),
    WebSocketRoute("/code/stable-x", _ws),
])


class Upstream:
    def __init__(self, path: str) -> None:
        self.path = path
        self.server = uvicorn.Server(uvicorn.Config(fake_app, uds=path, log_level="warning", lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> "Upstream":
        self.thread.start()
        deadline = time.time() + 10
        while not os.path.exists(self.path):
            assert time.time() < deadline, "fake upstream did not start"
            time.sleep(0.02)
        return self

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(5)


@pytest.fixture
def sock(tmp_path):
    d = tmp_path / "rt"
    d.mkdir(mode=0o700)
    return str(d / "code.sock")


@pytest.fixture
def systemctl(tmp_path):
    """Fake systemctl: logs argv to a file; ``show`` prints properties."""
    log = tmp_path / "systemctl.log"
    script = tmp_path / "systemctl"
    script.write_text(f"""#!/bin/sh
echo "$@" >> {log}
case "$1" in show) echo ActiveEnterTimestampMonotonic=1000000; echo MemoryCurrent=123456 ;; esac
exit 0
""")
    script.chmod(0o755)
    return str(script), log


def _manager(sock, systemctl, tmp_path, idle_s=7200, clock=time.monotonic, enabled=True) -> CodeManager:
    inst = tmp_path / "opt"
    inst.mkdir(exist_ok=True)
    if not (inst / "current").exists():
        os.symlink("code-" + "a" * 40, inst / "current")
    cfg = CodeConfig(enabled=enabled, socket_path=sock, install_dir=str(inst), idle_s=idle_s,
                     systemctl=[systemctl[0]])
    return CodeManager(cfg, clock=clock)


@pytest.fixture
def rig(sock, systemctl, tmp_path):
    """(client, manager, upstream) with the fake server running."""
    up = Upstream(sock).start()
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    mgr = _manager(sock, systemctl, tmp_path)
    app.state.code_manager = mgr
    app.state.code_proxy.mgr = mgr
    yield TestClient(app), mgr, up
    up.stop()


# ── HTTP proxy ───────────────────────────────────────────────────────────────
def test_http_forwarded_with_path_query_and_body(rig):
    client, _, _ = rig
    r = client.post("/code/some/path%20x?folder=/home/a%20b&x=1", content=b"\x00raw-body",
                    headers={**GOOD, "Origin": ORIGIN, "Content-Type": "application/octet-stream"})
    assert r.status_code == 200
    j = r.json()
    assert j["method"] == "POST"
    assert j["path"] == "/code/some/path x"
    assert j["query"] == "folder=/home/a%20b&x=1"
    assert j["body"] == "\x00raw-body"


def test_gate_headers_not_forwarded(rig):
    client, _, _ = rig
    r = client.get("/code/echo", headers={**GOOD, "X-Auth-Cert-Subject": "O=panescope,CN=alice-laptop",
                                          "X-Panel-Secret": "old-name", "Cookie": "a=1; vscode-cli-secret-half=k"})
    h = r.json()["headers"]
    assert "x-panescope-secret" not in h and "x-auth-email" not in h and "x-auth-cert-subject" not in h
    assert "x-panel-secret" not in h  # the name of versions before 0.1 too: a proxy may send both
    assert h["cookie"] == "a=1; vscode-cli-secret-half=k"  # other cookies pass through untouched
    assert h["host"] == "testserver"  # Host is kept: VS Code builds its URLs from it


def test_http_requires_secret(rig):
    client, _, _ = rig
    assert client.get("/code/echo").status_code == 401
    assert client.get("/code/echo", headers={"X-Panescope-Secret": "nope"}).status_code == 403


def test_non_json_post_allowed_under_code_but_not_elsewhere(rig):
    client, _, _ = rig
    h = {**GOOD, "Origin": ORIGIN, "Content-Type": "text/plain"}
    assert client.post("/code/x", content=b"hi", headers=h).status_code == 200
    assert client.post("/api/code/stop", content=b"hi", headers=h).status_code == 415


def test_post_under_code_still_needs_origin(rig):
    client, _, _ = rig
    r = client.post("/code/x", content=b"hi", headers={**GOOD, "Content-Type": "text/plain"})
    assert r.status_code == 403
    r = client.post("/code/x", content=b"hi", headers={**GOOD, "Origin": "https://evil.example",
                                                       "Content-Type": "text/plain"})
    assert r.status_code == 403


def test_code_requests_not_audited_per_request(rig, caplog):
    client, _, _ = rig
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        client.post("/code/x", content=b"hi", headers={**GOOD, "Origin": ORIGIN, "Content-Type": "text/plain"})
    assert not [r for r in caplog.records if r.name == "panescope.audit"]


def test_html_gets_upgrade_insecure_requests_and_open_is_audited(rig, caplog):
    client, mgr, _ = rig
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = client.get("/code/?folder=/home/alice/Projects/webapp", headers=GOOD)
    assert r.status_code == 200 and r.text == "<html>workbench</html>"
    assert "upgrade-insecure-requests" in r.headers.get_list("content-security-policy")
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    lines = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert lines == ['op@example.test code.open {"folder": "/home/alice/Projects/webapp", "via": "google"}']
    assert mgr.folders == ["/home/alice/Projects/webapp"]


def test_large_response_streams(rig):
    client, _, _ = rig
    r = client.get("/code/big", headers=GOOD)
    assert r.status_code == 200 and len(r.content) == 3 * 1024 * 1024


# ── not running → on-demand start ────────────────────────────────────────────
def test_not_running_navigation_gets_starting_page_and_starts(sock, systemctl, tmp_path, caplog):
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    mgr = _manager(sock, systemctl, tmp_path)
    app.state.code_manager = app.state.code_proxy.mgr = mgr
    up = Upstream(sock)
    with TestClient(app) as client, caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = client.get("/code/?folder=/p", headers={**GOOD, "Accept": "text/html"})
        assert r.status_code == 200 and "Starting VS Code" in r.text
        assert r.headers["cache-control"] == "no-store"
        up.start()  # "the unit came up"
        deadline = time.time() + 10
        while "code.start" not in " ".join(x.getMessage() for x in caplog.records):
            assert time.time() < deadline
            client.get("/api/code/status", headers=GOOD)  # keeps the loop turning
            time.sleep(0.05)
        r = client.get("/code/?folder=/p", headers={**GOOD, "Accept": "text/html"})
        assert r.text == "<html>workbench</html>"
    up.stop()
    assert "start panescope-code.service" in systemctl[1].read_text()
    msgs = [x.getMessage() for x in caplog.records if x.name == "panescope.audit"]
    assert msgs[0].startswith('op@example.test code.start {"commit": "' + "a" * 40 + '", "reason": "on-demand"}')


def test_not_running_xhr_gets_503(sock, systemctl, tmp_path):
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    mgr = _manager(sock, systemctl, tmp_path)
    app.state.code_manager = app.state.code_proxy.mgr = mgr
    r = TestClient(app).get("/code/static/x.js", headers=GOOD)
    assert r.status_code == 503 and r.headers["retry-after"] == "2"


def test_stale_socket_is_not_running_and_is_removed_on_start(sock, systemctl, tmp_path):
    import socket as so
    s = so.socket(so.AF_UNIX)
    s.bind(sock)
    s.close()  # a socket file nobody listens on
    mgr = _manager(sock, systemctl, tmp_path)
    assert stat.S_ISSOCK(os.stat(sock).st_mode) and not mgr.running()

    async def go():
        mgr.cfg.systemctl = [systemctl[0]]
        task = asyncio.create_task(mgr._start("op"))
        await asyncio.sleep(0.3)
        assert not os.path.exists(sock)  # removed before systemctl start
        task.cancel()
    asyncio.run(go())


# ── websockets ───────────────────────────────────────────────────────────────
def test_ws_roundtrip_text_and_binary(rig):
    client, mgr, _ = rig
    with client.websocket_connect("/code/stable-x?type=Management&reconnectionToken=t",
                                  headers={**GOOD, "Origin": ORIGIN}) as ws:
        ws.send_text("hello")
        assert ws.receive_text() == "HELLO"
        ws.send_bytes(b"\x01\x02\x03")
        assert ws.receive_bytes() == b"\x03\x02\x01"
        assert mgr.connections == 1
        assert client.get("/api/code/status", headers=GOOD).json()["idle_s"] is None  # in use
    deadline = time.time() + 5
    while mgr.connections:
        assert time.time() < deadline
        time.sleep(0.02)


def test_ws_upstream_headers_clean(rig):
    client, _, _ = rig
    with client.websocket_connect("/code/stable-x", headers={**GOOD, "Origin": ORIGIN,
                                                             "X-Panel-Secret": "old-name"}) as ws:
        ws.send_text("headers")
        h = json.loads(ws.receive_text())
    assert "x-panescope-secret" not in h and "x-auth-email" not in h
    assert "x-panel-secret" not in h  # the name of versions before 0.1 too
    assert h["origin"] == ORIGIN


def test_ws_upstream_close_code_passed_on(rig):
    client, _, _ = rig
    with client.websocket_connect("/code/stable-x", headers={**GOOD, "Origin": ORIGIN}) as ws:
        ws.send_text("close-me")
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_text()
    assert exc.value.code == 4001


@pytest.mark.parametrize("headers", [
    {"Origin": ORIGIN},
    {"X-Panescope-Secret": SECRET},
    {"X-Panescope-Secret": SECRET, "Origin": "https://evil.example"},
])
def test_ws_rejected_without_secret_or_origin(rig, headers):
    client, mgr, _ = rig
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/code/stable-x", headers=headers) as ws:
            ws.receive_text()
    assert mgr.connections == 0


def test_ws_when_not_running_closes_and_starts(sock, systemctl, tmp_path):
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    mgr = _manager(sock, systemctl, tmp_path)
    app.state.code_manager = app.state.code_proxy.mgr = mgr
    with TestClient(app) as client:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("/code/stable-x", headers={**GOOD, "Origin": ORIGIN}) as ws:
                ws.receive_text()
        assert exc.value.code == 1013
        time.sleep(0.3)
    assert "start panescope-code.service" in systemctl[1].read_text()


def test_close_audit_lists_folders(rig, caplog):
    client, mgr, _ = rig
    client.get("/code/?folder=/a", headers=GOOD)
    client.get("/code/?folder=/b", headers=GOOD)
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        with client.websocket_connect("/code/stable-x?type=Management", headers={**GOOD, "Origin": ORIGIN}) as ws:
            ws.send_text("x")
            ws.receive_text()
        deadline = time.time() + 5
        while mgr.connections:
            assert time.time() < deadline
            time.sleep(0.02)
    close = [r.getMessage() for r in caplog.records if "code.close" in r.getMessage()]
    assert len(close) == 1
    assert close[0].startswith("op@example.test code.close ")
    assert json.loads(close[0].split(" ", 2)[2])["folders"] == ["/a", "/b"]
    assert mgr.folders == []


# ── idle stop (D79) ──────────────────────────────────────────────────────────
class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_idle_stop_after_timer(sock, systemctl, tmp_path, caplog):
    up = Upstream(sock).start()
    clock = Clock()
    mgr = _manager(sock, systemctl, tmp_path, idle_s=7200, clock=clock)
    try:
        with caplog.at_level(logging.INFO, logger="panescope.audit"):
            assert asyncio.run(mgr.check_idle()) is False      # just started
            clock.t += 7199
            assert asyncio.run(mgr.check_idle()) is False      # not yet
            cid = mgr.ws_opened("op")
            clock.t += 10_000
            assert asyncio.run(mgr.check_idle()) is False      # a tab is open
            mgr.ws_closed(cid)                                 # closing counts as activity
            clock.t += 7199
            assert asyncio.run(mgr.check_idle()) is False
            clock.t += 2
            assert asyncio.run(mgr.check_idle()) is True
    finally:
        up.stop()
    assert "stop panescope-code.service" in systemctl[1].read_text()
    stops = [r.getMessage() for r in caplog.records if "code.stop" in r.getMessage()]
    assert stops == ['panescope code.stop {"connections": 0, "reason": "idle"}']


def test_idle_does_nothing_when_not_running(sock, systemctl, tmp_path):
    clock = Clock()
    mgr = _manager(sock, systemctl, tmp_path, clock=clock)
    clock.t += 10 ** 6
    assert asyncio.run(mgr.check_idle()) is False
    assert not systemctl[1].exists()


# ── status / stop API (D83) ──────────────────────────────────────────────────
def test_status_and_stop(rig, systemctl, caplog):
    client, _, _ = rig
    s = client.get("/api/code/status", headers=GOOD).json()
    assert s["running"] is True and s["rss"] == 123456 and s["commit"] == "a" * 40
    assert s["connections"] == 0 and s["folders"] == [] and s["idle_stop_s"] == 7200
    assert isinstance(s["idle_s"], int) and s["idle_s"] >= 0
    assert isinstance(s["since"], int)
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = client.post("/api/code/stop", json={}, headers={**GOOD, "Origin": ORIGIN})
    assert r.json() == {"stopped": True}
    assert "stop panescope-code.service" in systemctl[1].read_text()
    assert any('code.stop {"connections": 0, "reason": "user"}' in x.getMessage() for x in caplog.records)


def test_stop_requires_origin_and_json(rig):
    client, _, _ = rig
    assert client.post("/api/code/stop", json={}, headers=GOOD).status_code == 403
    assert client.post("/api/code/stop", content=b"x", headers={**GOOD, "Origin": ORIGIN,
                                                                "Content-Type": "text/plain"}).status_code == 415


def test_status_when_stopped(sock, systemctl, tmp_path):
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    mgr = _manager(sock, systemctl, tmp_path)
    app.state.code_manager = app.state.code_proxy.mgr = mgr
    s = TestClient(app).get("/api/code/status", headers=GOOD).json()
    assert s["running"] is False and s["since"] is None and s["rss"] is None


# ── disabled: nothing reaches the unit or the socket ─────────────────────────
# A second instance on the machine (the beside one) runs with VS Code off; the default socket and the unit are then
# the other instance's. Here the fake server runs and answers, so a refusal is not just "nothing there".
@pytest.fixture
def off_rig(sock, systemctl, tmp_path):
    up = Upstream(sock).start()
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    mgr = _manager(sock, systemctl, tmp_path, enabled=False)
    app.state.code_manager = app.state.code_proxy.mgr = mgr
    hits = []
    orig = mgr.running
    mgr.running = lambda: hits.append("running") or orig()   # any look at the socket is recorded
    yield TestClient(app), mgr, hits
    up.stop()


def test_disabled_status_says_so_without_looking(off_rig, systemctl):
    client, _, hits = off_rig
    s = client.get("/api/code/status", headers=GOOD).json()
    assert s["enabled"] is False and s["running"] is False and s["commit"] is None and s["rss"] is None
    assert hits == [] and not systemctl[1].exists()


def test_enabled_status_says_enabled(rig):
    client, _, _ = rig
    assert client.get("/api/code/status", headers=GOOD).json()["enabled"] is True


def test_disabled_stop_refuses_and_never_runs_systemctl(off_rig, systemctl, caplog):
    client, _, hits = off_rig
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        r = client.post("/api/code/stop", json={}, headers={**GOOD, "Origin": ORIGIN})
    assert r.status_code == 409 and "enabled = false" in r.json()["detail"]
    assert hits == [] and not systemctl[1].exists()
    assert not any("code.stop" in x.getMessage() for x in caplog.records)


@pytest.mark.parametrize("method,path,accept", [("GET", "/code/", "text/html"), ("GET", "/code/x", "*/*"),
                                                ("POST", "/code/stable-x/upload", "*/*")])
def test_disabled_proxy_http_refuses(off_rig, systemctl, method, path, accept):
    client, _, hits = off_rig
    r = client.request(method, path, content=b"x", headers={**GOOD, "Origin": ORIGIN, "Accept": accept,
                                                            "Content-Type": "application/octet-stream"})
    assert r.status_code == 404 and b"enabled = false" in r.content and "workbench" not in r.text
    assert hits == [] and not systemctl[1].exists()


def test_disabled_proxy_ws_refuses(off_rig, systemctl):
    from starlette.websockets import WebSocketDisconnect as Gone
    client, _, hits = off_rig
    with pytest.raises(Gone) as e:
        with client.websocket_connect("/code/stable-x", headers={**GOOD, "Origin": ORIGIN}) as ws:
            ws.send_text("hi")
            ws.receive_text()
    assert e.value.code == 1008
    assert hits == [] and not systemctl[1].exists()


def test_disabled_manager_never_starts_or_stops(sock, systemctl, tmp_path):
    up = Upstream(sock).start()
    try:
        clock = Clock()
        mgr = _manager(sock, systemctl, tmp_path, clock=clock, enabled=False)
        clock.t += 10 ** 6

        async def go():
            assert await mgr.check_idle() is False
            await mgr.stop("x", "user")
            assert await mgr._start("x") is False
            mgr.ensure_started("x")
            assert mgr._starting is None
            mgr.start_background()
            assert mgr._idle_task is None
        asyncio.run(go())
        assert not systemctl[1].exists()
    finally:
        up.stop()


def test_disabled_from_the_config_refuses(monkeypatch):
    """The real path: [vscode] enabled = false (conftest sets PANESCOPE_CODE=0) builds a disabled manager."""
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    client = TestClient(app)
    assert client.get("/api/code/status", headers=GOOD).json()["enabled"] is False
    assert client.post("/api/code/stop", json={}, headers={**GOOD, "Origin": ORIGIN}).status_code == 409
    assert client.get("/code/", headers={**GOOD, "Accept": "text/html"}).status_code == 404
