"""End to end through the app (lifespan running): /ws/events and every REST action.
Only throwaway ``pstest-ev-*`` sessions; PANESCOPE_TMUX_SCOPE confines the app to them."""
import base64
import logging
import subprocess
import time
import uuid

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.files.paths import projects_root
from panescope.main import create_app
from panescope.routers import sessions as sessions_router
from panescope.tmux import cli
from panescope.tmux.cli import child_env
from tests.conftest import ORIGIN, SECRET

pytestmark = pytest.mark.tmux

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
MUT = {**GOOD, "Origin": ORIGIN}
WS = {**GOOD, "Origin": ORIGIN}


def tm(*a):
    return subprocess.run([*cli.base_argv(), *a], capture_output=True, text=True, env=child_env())


def wait_prompt(target, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if tm("capture-pane", "-p", "-t", target).stdout.strip():
            return
        time.sleep(0.1)


def wait_screen(target, needle, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        out = tm("capture-pane", "-p", "-J", "-t", target).stdout
        if needle in out:
            return out
        time.sleep(0.1)
    return tm("capture-pane", "-p", "-J", "-t", target).stdout


@pytest.fixture
def names():
    made: list[str] = []

    def new(prefix):
        n = f"pstest-ev-{prefix}-{uuid.uuid4().hex[:6]}"
        made.append(n)
        return n
    yield new
    for n in made:
        tm("kill-session", "-t", n)
    # sessions renamed by the tests
    for ln in tm("list-sessions", "-F", "#{session_name}").stdout.splitlines():
        if ln.startswith("pstest-ev-") and any(ln.startswith(m[:-7]) for m in made):
            tm("kill-session", "-t", ln)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("PANESCOPE_TMUX_SCOPE", "^pstest-ev-")
    return create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))


class ClientModel:
    """What a browser reconstructs from the stream: snapshot replaces, ``panes`` merges."""

    def __init__(self):
        self.panes: dict[str, dict] = {}
        self.control = None

    def apply(self, msg):
        if msg["t"] == "snapshot":
            self.control = msg["control"]
            self.panes = {p["id"]: dict(p) for s in msg["sessions"] for w in s["windows"] for p in w["panes"]}
        elif msg["t"] == "panes":
            for d in msg["panes"]:
                if d["id"] in self.panes:
                    self.panes[d["id"]].update(d)
        elif msg["t"] == "control":
            self.control = msg["state"]


def recv_until(ws, pred, timeout=15.0, model=None):
    """Receive events until pred(msg) is true (panes deltas/pings keep the loop moving).
    Every message is applied to ``model`` (if given) before ``pred`` sees it."""
    end = time.monotonic() + timeout
    seen = []
    while time.monotonic() < end:
        msg = ws.receive_json()
        seen.append(msg["t"])
        if model is not None:
            model.apply(msg)
        if pred(msg):
            return msg
    raise AssertionError(f"condition not met; saw {seen[-20:]}")


def find_session(snap, name):
    return next((s for s in snap["sessions"] if s["name"] == name), None)


def test_events_snapshot_subscribe_output_structure(app, names):
    name = names("evt")
    # the pane's cwd is a project inside the throwaway projects root (conftest), never ~/Projects
    proj = projects_root() / "evproj"
    proj.mkdir(exist_ok=True)
    (proj / "Makefile").write_text("")
    tm("new-session", "-d", "-s", name, "-c", str(proj))
    wait_prompt(name)
    model = ClientModel()
    with TestClient(app) as c, c.websocket_connect("/ws/events", headers=WS) as ws:
        first = ws.receive_json()
        model.apply(first)
        # the first message already reflects tmux (not an empty pre-refresh model)
        assert first["t"] == "snapshot" and find_session(first, name), first
        snap = first
        assert snap["control"] in ("ok", "polling")
        assert all(s["name"].startswith("pstest-ev-") for s in snap["sessions"])
        s = find_session(snap, name)
        assert s["id"].startswith("$") and s["attached"] == 0 and len(s["windows"]) == 1
        pane = s["windows"][0]["panes"][0]
        assert pane["id"].startswith("%") and pane["target"] == f"{name}:" + tm(
            "display-message", "-p", "-t", pane["id"], "#{window_index}.#{pane_index}").stdout.strip()
        assert pane["cwd"] == str(proj)
        assert pane["project"] == {"name": "evproj", "path": str(proj), "root": projects_root().name}
        # control mode is up once the client attached
        recv_until(ws, lambda m: model.control == "ok", model=model)
        ws.send_json({"t": "subscribe", "panes": [pane["id"]]})
        reset = recv_until(ws, lambda m: m["t"] == "reset" and m["pane"] == pane["id"], model=model)
        assert reset["width"] == pane["width"] and "x" in reset["cursor"]
        assert base64.b64decode(reset["data"]).startswith(b"\x1b[0m")
        n = pane["id"][1:]
        r = c.post(f"/api/panes/{n}/keys", json={"text": "echo EV_$((2+3))_OK", "enter": True}, headers=MUT)
        assert r.status_code == 200
        buf = bytearray()

        def got_output(m):
            if m["t"] == "output" and m["pane"] == pane["id"]:
                buf.extend(base64.b64decode(m["data"]))
            return b"EV_5_OK" in buf
        recv_until(ws, got_output, model=model)
        # kind/proc arrive via the snapshot or panes deltas (whenever the sampler ran)
        if model.panes[pane["id"]].get("kind") != "shell" or not model.panes[pane["id"]].get("proc"):
            recv_until(ws, lambda m: model.panes[pane["id"]].get("kind") == "shell"
                       and model.panes[pane["id"]].get("proc"), model=model)
        assert model.panes[pane["id"]]["proc"]["name"] in ("bash", "zsh", "sh", "fish", "dash")
        # structural change -> new snapshot
        tm("new-window", "-t", name, "-n", "second")
        snap2 = recv_until(ws, lambda m: m["t"] == "snapshot" and find_session(m, name)
                           and len(find_session(m, name)["windows"]) == 2, model=model)
        assert find_session(snap2, name)["windows"][1]["name"] == "second"
        # unsubscribe -> no more output for that pane
        ws.send_json({"t": "subscribe", "panes": []})
        rest = c.get("/api/sessions", headers=GOOD).json()
        assert find_session(rest, name) is not None


def test_rest_actions_end_to_end(app, names, monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.DEBUG)  # every logger, every level: P56 checks all of them
    name = names("act")
    other = names("act2")
    monkeypatch.setitem(sessions_router.PRESETS, "claude", "echo PRESET_$((6*7))")  # don't launch a real agent
    home = tmp_path.resolve() / "home"   # a home of its own: the test never depends on where the checkout lives
    (home / "proj").mkdir(parents=True)
    monkeypatch.setattr(sessions_router, "HOME", home)
    repo = str(home / "proj")            # a real dir under the home directory (D61)
    with TestClient(app) as c:
        # create
        r = c.post("/api/sessions", json={"name": name, "cwd": repo, "preset": "shell"},
                   headers={**MUT, "X-Auth-Email": "tester@example.com"})
        assert r.status_code == 201, r.text
        sess = r.json()["session"]
        assert sess["name"] == name and sess["windows"][0]["panes"][0]["cwd"] == repo
        sid, wid = sess["id"][1:], sess["windows"][0]["id"][1:]
        pid = sess["windows"][0]["panes"][0]["id"][1:]
        assert c.post("/api/sessions", json={"name": name}, headers=MUT).status_code == 409
        # preset: typed into a shell in the cwd
        r = c.post("/api/sessions", json={"name": other, "preset": "claude"}, headers=MUT)
        assert r.status_code == 201
        assert "PRESET_42" in wait_screen(other, "PRESET_42")
        assert tm("display-message", "-p", "-t", other, "#{pane_current_path}").stdout.strip() == str(home)
        wait_prompt(name)
        # keys: literal text that tmux's argv parser would mangle (lone ';' and trailing '\;')
        tricky = "echo 'K1 \\; ; $HOME end' ;"
        r = c.post(f"/api/panes/{pid}/keys", json={"text": tricky, "enter": True}, headers=MUT)
        assert r.status_code == 200
        assert "K1 \\; ; $HOME end" in wait_screen(name, "K1 \\; ; $HOME end\n")
        assert c.post(f"/api/panes/{pid}/keys", json={"text": "", "enter": True}, headers=MUT).status_code == 200
        # P56: a pasted secret reaches the pane and no log record
        marker = f"PASTED-SECRET-{uuid.uuid4().hex}"
        r = c.post(f"/api/panes/{pid}/keys", json={"text": f"# {marker}", "enter": True}, headers=MUT)
        assert r.status_code == 200
        assert marker in wait_screen(name, marker)
        assert c.post(f"/api/panes/{pid}/keys", json={"text": "sleep 100"}, headers=MUT).status_code == 200
        assert c.post(f"/api/panes/{pid}/keys", json={"keys": ["C-u", "C-c"]}, headers=MUT).status_code == 200
        # capture
        cap = c.get(f"/api/panes/{pid}/capture?lines=100", headers=GOOD).json()
        assert cap["pane"] == f"%{pid}" and "K1 \\; ; $HOME end" in cap["data"] and cap["width"] > 0
        assert "sleep 100" not in cap["data"].splitlines()[-1] if cap["data"] else True
        # rename window / session
        assert c.patch(f"/api/windows/{wid}", json={"name": "renamed-w"}, headers=MUT).status_code == 200
        assert tm("display-message", "-p", "-t", f"@{wid}", "#{window_name}").stdout.strip() == "renamed-w"
        assert c.patch(f"/api/sessions/{sid}", json={"name": other}, headers=MUT).status_code == 409
        assert c.patch(f"/api/sessions/{sid}", json={"name": name + "-r"}, headers=MUT).status_code == 200
        assert tm("has-session", "-t", f"={name}-r").returncode == 0
        # kill pane / window / session
        new_pane = tm("split-window", "-t", f"${sid}", "-P", "-F", "#{pane_id}").stdout.strip()
        assert c.delete(f"/api/panes/{new_pane[1:]}", headers=MUT).status_code == 200
        assert new_pane not in tm("list-panes", "-s", "-t", f"${sid}", "-F", "#{pane_id}").stdout.split()
        new_win = tm("new-window", "-t", f"${sid}", "-P", "-F", "#{window_id}").stdout.strip()
        assert c.delete(f"/api/windows/{new_win[1:]}", headers=MUT).status_code == 200
        assert new_win not in tm("list-windows", "-t", f"${sid}", "-F", "#{window_id}").stdout.split()
        assert c.delete(f"/api/sessions/{sid}", headers=MUT).status_code == 200
        assert tm("has-session", "-t", f"={name}-r").returncode != 0
        assert c.delete(f"/api/sessions/{sid}", headers=MUT).status_code == 404
    audit = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert any("tester@example.com tmux.new_session" in a for a in audit)
    keys = [a for a in audit if "tmux.keys" in a and "text_len" in a]
    assert '"enter": true' in keys[0] and '"text_len": %d' % len(tricky) in keys[0]
    assert any('"text_len": %d' % len(f"# {marker}") in a for a in keys)
    for rec in caplog.records:  # P56: nowhere, in no logger, at no level, formatted or raw
        for text in (rec.getMessage(), str(rec.msg), repr(rec.args), str(rec.__dict__)):
            assert marker not in text and "K1" not in text, (rec.name, text)
    for action in ("tmux.rename_window", "tmux.rename_session", "tmux.kill_pane", "tmux.kill_window",
                   "tmux.kill_session"):
        assert any(action in a for a in audit), action
