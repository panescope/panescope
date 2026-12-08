"""Security + validation of the sessions REST routes and /ws/events (D8, D24).

Most cases are decided before tmux is touched; the panescope-* case uses a
throwaway ``panescope-pstest-ev-*`` session (named so the terminal bridge's GC
pattern does not match it).
"""
import os
import subprocess
import uuid

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from panescope.config import Settings
from panescope.main import create_app
from panescope.tmux import cli
from panescope.tmux.cli import child_env
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
MUT = {**GOOD, "Origin": ORIGIN}

ROUTES = [
    ("GET", "/api/sessions", None),
    ("GET", "/api/sessions/dirs?path=~/", None),
    ("GET", "/api/panes/1/capture", None),
    ("POST", "/api/panes/1/keys", {"keys": ["C-c"]}),
    ("POST", "/api/sessions", {"name": "pstest-ev-x"}),
    ("PATCH", "/api/sessions/1", {"name": "pstest-ev-y"}),
    ("PATCH", "/api/windows/1", {"name": "w"}),
    ("DELETE", "/api/sessions/1", None),
    ("DELETE", "/api/windows/1", None),
    ("DELETE", "/api/panes/1", None),
]
MUTATING = [r for r in ROUTES if r[0] != "GET"]


@pytest.fixture
def app_client(monkeypatch):
    monkeypatch.setenv("PANESCOPE_TMUX_SCOPE", "^pstest-ev-")
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def call(c, method, path, body, headers):
    return c.request(method, path, json=body, headers=headers) if body is not None else \
        c.request(method, path, headers=headers)


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_missing_secret_401(app_client, method, path, body):
    assert call(app_client, method, path, body, {"Origin": ORIGIN}).status_code == 401


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_wrong_secret_403(app_client, method, path, body):
    assert call(app_client, method, path, body, {"X-Panescope-Secret": "x" * 40, "Origin": ORIGIN}).status_code == 403


@pytest.mark.parametrize("method,path,body", MUTATING)
@pytest.mark.parametrize("origin", [None, "https://evil.example", ORIGIN + ".evil", "null"])
def test_mutating_bad_origin_403(app_client, method, path, body, origin):
    h = dict(GOOD)
    if origin:
        h["Origin"] = origin
    r = call(app_client, method, path, body, h)
    assert r.status_code == 403 and "origin" in r.json()["detail"]


@pytest.mark.parametrize("method,path,body", [r for r in MUTATING if r[2] is not None])
def test_mutating_needs_json_content_type(app_client, method, path, body):
    import json
    r = app_client.request(method, path, content=json.dumps(body),
                           headers={**MUT, "Content-Type": "text/plain"})
    assert r.status_code == 415
    r = app_client.request(method, path, content=b"name=x",
                           headers={**MUT, "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 415


def test_get_needs_no_origin(app_client):
    assert app_client.get("/api/sessions", headers=GOOD).status_code == 200


@pytest.mark.parametrize("body", [
    {}, {"text": "a", "keys": ["C-c"]}, {"keys": ["rm -rf /"]}, {"keys": []}, {"keys": ["C-c"], "enter": True},
    {"text": "x" * (64 * 1024 + 1)}, {"text": "é" * (33 * 1024)}, {"text": ""}, {"text": "a", "extra": 1},
])
def test_keys_validation_422(app_client, body):
    assert app_client.post("/api/panes/1/keys", json=body, headers=MUT).status_code == 422


@pytest.mark.parametrize("body", [
    {"name": "panescope-abc"}, {"name": "bad name"}, {"name": "a:b"}, {"name": ""}, {"name": "x" * 65},
    {"name": "pstest-ev-ok", "preset": "bash -c evil"}, {"name": "pstest-ev-ok", "cmd": "x"},
])
def test_new_session_validation_422(app_client, body):
    assert app_client.post("/api/sessions", json=body, headers=MUT).status_code == 422


@pytest.mark.parametrize("cwd", ["/etc", "/home/alice/../../etc", "/home/alice/definitely-missing-dir-xyz"])
def test_new_session_cwd_422(app_client, cwd):
    r = app_client.post("/api/sessions", json={"name": "pstest-ev-cwd", "cwd": cwd}, headers=MUT)
    assert r.status_code == 422


def test_rename_validation_422(app_client):
    assert app_client.patch("/api/sessions/1", json={"name": "panescope-x"}, headers=MUT).status_code == 422
    assert app_client.patch("/api/windows/1", json={"name": "a b"}, headers=MUT).status_code == 422


def test_capture_lines_bounds(app_client):
    assert app_client.get("/api/panes/1/capture?lines=2001", headers=GOOD).status_code == 422
    assert app_client.get("/api/panes/1/capture?lines=-1", headers=GOOD).status_code == 422


@pytest.mark.parametrize("headers", [
    {"Origin": ORIGIN}, {"X-Panescope-Secret": "bad", "Origin": ORIGIN}, {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"},
    {"X-Panescope-Secret": SECRET, "Origin": "https://evil.example"},
])
def test_ws_events_rejected(app_client, headers):
    with pytest.raises(WebSocketDisconnect) as exc:
        with app_client.websocket_connect("/ws/events", headers=headers) as ws:
            ws.receive_text()
    assert exc.value.code == 1008


def tm(*a):
    return subprocess.run([*cli.base_argv(), *a], capture_output=True, text=True, env=child_env())


@pytest.mark.tmux
def test_own_and_out_of_scope_targets_403(app_client):
    name = f"panescope-pstest-ev-{uuid.uuid4().hex[:6]}"
    tm("new-session", "-d", "-s", name)
    try:
        ids = tm("list-panes", "-t", name, "-F", "#{session_id} #{window_id} #{pane_id}").stdout.split()
        s, w, p = (x[1:] for x in ids[:3])
        assert app_client.get(f"/api/panes/{p}/capture", headers=GOOD).status_code == 403
        assert app_client.post(f"/api/panes/{p}/keys", json={"keys": ["C-c"]}, headers=MUT).status_code == 403
        assert app_client.patch(f"/api/sessions/{s}", json={"name": "pstest-ev-z"}, headers=MUT).status_code == 403
        assert app_client.patch(f"/api/windows/{w}", json={"name": "z"}, headers=MUT).status_code == 403
        assert app_client.delete(f"/api/panes/{p}", headers=MUT).status_code == 403
        assert app_client.delete(f"/api/windows/{w}", headers=MUT).status_code == 403
        assert app_client.delete(f"/api/sessions/{s}", headers=MUT).status_code == 403
        assert tm("has-session", "-t", name).returncode == 0
        snap = app_client.get("/api/sessions", headers=GOOD).json()
        assert all(not x["name"].startswith("panescope-") for x in snap["sessions"])
        # a session outside PANESCOPE_TMUX_SCOPE (here: the user's, read-only lookup) is refused too
        others = [l.split() for l in tm("list-sessions", "-F", "#{session_id} #{session_name}").stdout.splitlines()]
        foreign = [sid for sid, n in others if not n.startswith(("pstest-ev-", "panescope-"))]
        if foreign:
            assert app_client.delete(f"/api/sessions/{foreign[0][1:]}", headers=MUT).status_code == 403
        # creating a session outside the scope is refused before tmux is called
        assert app_client.post("/api/sessions", json={"name": "notmine"}, headers=MUT).status_code == 403
    finally:
        tm("kill-session", "-t", name)


@pytest.mark.tmux
def test_unknown_ids_404(app_client):
    big = 987654321
    assert app_client.get(f"/api/panes/{big}/capture", headers=GOOD).status_code == 404
    assert app_client.post(f"/api/panes/{big}/keys", json={"keys": ["C-c"]}, headers=MUT).status_code == 404
    assert app_client.patch(f"/api/sessions/{big}", json={"name": "pstest-ev-q"}, headers=MUT).status_code == 404
    assert app_client.patch(f"/api/windows/{big}", json={"name": "q"}, headers=MUT).status_code == 404
    assert app_client.delete(f"/api/sessions/{big}", headers=MUT).status_code == 404
    assert app_client.delete(f"/api/windows/{big}", headers=MUT).status_code == 404
    assert app_client.delete(f"/api/panes/{big}", headers=MUT).status_code == 404


@pytest.mark.tmux
@pytest.mark.parametrize("folder", ["n#{session_name}x", "n#(true)x", "n##x", "n#x", "#{pane_id}", "n#[bold]x",
                                    "n##[x", "n###[y]", "#[", "####[#(true)]", "#(true)##[#{pane_id}","n#", "#", "##", "#(true)#{pane_id}#[fg=red]#"])
def test_a_folder_name_is_never_a_tmux_format(tmp_path, monkeypatch, folder):
    """tmux expands formats in ``new-session -c``: a folder named ``#(...)`` must start no command, and the
    pane must open in that very folder (an expanded name is another path)."""
    root = tmp_path / "root"
    (root / folder).mkdir(parents=True)
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    monkeypatch.setenv("PANESCOPE_TMUX_SCOPE", "^pstest-ev-")
    c = TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))
    name = f"pstest-ev-{uuid.uuid4().hex[:6]}"
    try:
        r = c.post("/api/sessions", json={"name": name, "cwd": f"{root}/{folder}"}, headers=MUT)
        assert r.status_code == 201, r.text
        got = tm("display-message", "-p", "-t", f"{name}:", "#{pane_current_path}").stdout.strip()
        assert got == os.path.realpath(root / folder)
    finally:
        tm("kill-session", "-t", name)
