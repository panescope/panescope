"""``?server=`` on every sessions route, ``/ws/term`` and ``/ws/events`` with several tmux servers.

Two throwaway tmux 3.8 servers live in the run's private socket folder (conftest's TMUX_TMPDIR); their first
panes are both ``%0``, so a mix-up between servers shows. Only ``pstest-ev-*`` sessions (the app's scope).
Servers are ended with ``kill-server`` on their own socket, never a tmux process by pid.
"""
import asyncio
import base64
import json
import logging
import os
import secrets
import subprocess
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from panescope.config import Settings
from panescope.main import create_app
from panescope.tmux import cli, get_registry, servers
from panescope.tmux.hub import Conn, Hub
from tests.conftest import ORIGIN, SECRET

pytestmark = pytest.mark.tmux

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
MUT = {**GOOD, "Origin": ORIGIN}


def _tmux(name, *args):
    return subprocess.run([cli.TMUX_BIN, "-L", name, *args], capture_output=True, text=True,
                          env=cli.child_env(), timeout=10)


def _wait(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.1)
    return cond()


def _control_clients(name):
    r = _tmux(name, "-N", "list-clients", "-F", "#{client_control_mode}")
    return [ln for ln in r.stdout.split() if ln == "1"]


def _end(name):
    """kill-server on our own throwaway server, then remove its socket file once nothing listens there: tmux
    leaves it behind, and in the private folder it would count against the cap of a later listing."""
    _tmux(name, "kill-server")
    path = os.path.join(servers.socket_dir(), name)
    assert _wait(lambda: servers.Probe().check(path).reason == "not running", 5)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


@pytest.fixture
def two():
    """Two servers A and B, each with sessions pstest-ev-a (pane %0) and pstest-ev-keep."""
    os.makedirs(servers.socket_dir(), mode=0o700, exist_ok=True)
    names = [f"psx-{secrets.token_hex(4)}" for _ in range(2)]
    for n in names:
        r = _tmux(n, "-f", "/dev/null", "new-session", "-d", "-s", "pstest-ev-a", "-x", "80", "-y", "24",
                  ";", "new-session", "-d", "-s", "pstest-ev-keep")
        assert r.returncode == 0, r.stderr
        assert _tmux(n, "display-message", "-p", "-t", "pstest-ev-a:", "#{pane_id}").stdout.strip() == "%0"
    yield names
    for n in names:
        _end(n)


@pytest.fixture
def hidden_server():
    os.makedirs(servers.socket_dir(), mode=0o700, exist_ok=True)
    n = f"pstest-hid-{secrets.token_hex(4)}"
    assert _tmux(n, "-f", "/dev/null", "new-session", "-d", "-s", "pstest-ev-h").returncode == 0
    yield n
    _end(n)


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("PANESCOPE_TMUX_SCOPE", "^pstest-ev-")
    return create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))


def _screen(name, target="pstest-ev-a:"):
    return _tmux(name, "capture-pane", "-p", "-J", "-t", target).stdout


def _audit(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]


# --- every route, with and without server ---------------------------------------------------

def test_every_route_on_a_second_server(app, two, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    a, b = two
    dflt = servers.default_name()
    c = TestClient(app)
    # read: the sessions of the named server only, each carrying it
    snap = c.get(f"/api/sessions?server={a}", headers=GOOD).json()
    assert {s["name"] for s in snap["sessions"]} == {"pstest-ev-a", "pstest-ev-keep"}
    assert all(s["server"] == a for s in snap["sessions"])
    names = [s["name"] for s in snap["servers"]]
    assert names[0] == dflt and a in names and b in names
    plain = c.get("/api/sessions", headers=GOOD).json()
    assert all(s["server"] == dflt for s in plain["sessions"])
    assert not any(s["name"] == "pstest-ev-keep" for s in plain["sessions"])
    pane = next(s for s in snap["sessions"] if s["name"] == "pstest-ev-a")["windows"][0]["panes"][0]
    assert pane["id"] == "%0"
    # keys: %0 on A, never %0 on B
    assert _wait(lambda: _screen(a).strip())
    r = c.post(f"/api/panes/0/keys?server={a}", json={"text": "echo ON_A_$((1+1))", "enter": True}, headers=MUT)
    assert r.status_code == 200, r.text
    assert _wait(lambda: "ON_A_2" in _screen(a))
    assert "ON_A_2" not in _screen(b)
    assert c.post(f"/api/panes/0/keys?server={a}", json={"keys": ["C-u"]}, headers=MUT).status_code == 200
    cap_a = c.get(f"/api/panes/0/capture?server={a}", headers=GOOD).json()
    cap_b = c.get(f"/api/panes/0/capture?server={b}", headers=GOOD).json()
    assert "ON_A_2" in cap_a["data"] and "ON_A_2" not in cap_b["data"] and cap_a["server"] == a
    # new session, renames, kills, all on A
    r = c.post(f"/api/sessions?server={a}", json={"name": "pstest-ev-new"}, headers=MUT)
    assert r.status_code == 201, r.text
    sess = r.json()["session"]
    assert sess["server"] == a and _tmux(a, "has-session", "-t", "=pstest-ev-new").returncode == 0
    assert r.json()["pane"] == sess["windows"][0]["panes"][0]["id"]   # the new pane, for the toast's link
    assert _tmux(b, "has-session", "-t", "=pstest-ev-new").returncode != 0
    sid, wid = sess["id"][1:], sess["windows"][0]["id"][1:]
    assert c.patch(f"/api/windows/{wid}?server={a}", json={"name": "w-a"}, headers=MUT).status_code == 200
    assert _tmux(a, "display-message", "-p", "-t", f"@{wid}", "#{window_name}").stdout.strip() == "w-a"
    assert c.patch(f"/api/sessions/{sid}?server={a}", json={"name": "pstest-ev-keep"},
                   headers=MUT).status_code == 409          # taken on A
    assert c.patch(f"/api/sessions/{sid}?server={a}", json={"name": "pstest-ev-new2"}, headers=MUT).status_code == 200
    assert _tmux(a, "has-session", "-t", "=pstest-ev-new2").returncode == 0
    new_pane = _tmux(a, "split-window", "-t", f"${sid}", "-P", "-F", "#{pane_id}").stdout.strip()
    assert c.delete(f"/api/panes/{new_pane[1:]}?server={a}", headers=MUT).status_code == 200
    new_win = _tmux(a, "new-window", "-t", f"${sid}", "-P", "-F", "#{window_id}").stdout.strip()
    assert c.delete(f"/api/windows/{new_win[1:]}?server={a}", headers=MUT).status_code == 200
    assert new_win not in _tmux(a, "list-windows", "-t", f"${sid}", "-F", "#{window_id}").stdout.split()
    assert c.delete(f"/api/sessions/{sid}?server={a}", headers=MUT).status_code == 200
    assert _tmux(a, "has-session", "-t", "=pstest-ev-new2").returncode != 0
    # B's %0 is still there, and every action was audited with A's name
    assert _tmux(b, "display-message", "-p", "-t", "%0", "#{pane_id}").stdout.strip() == "%0"
    audit = _audit(caplog)
    for action in ("tmux.keys", "tmux.new_session", "tmux.rename_window", "tmux.rename_session",
                   "tmux.kill_pane", "tmux.kill_window", "tmux.kill_session"):
        assert any(action in x and f'"server": "{a}"' in x for x in audit), action


def test_without_server_audits_the_default(app, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    c = TestClient(app)
    name = f"pstest-ev-d{secrets.token_hex(3)}"
    try:
        r = c.post("/api/sessions", json={"name": name}, headers=MUT)
        assert r.status_code == 201
        pane = r.json()["pane"]
        owner = subprocess.run([*cli.base_argv(), "display-message", "-p", "-t", pane, "#{session_name}"],
                               capture_output=True, text=True, env=cli.child_env()).stdout.strip()
        assert pane.startswith("%") and owner == name
        assert any("tmux.new_session" in x and f'"server": "{servers.default_name()}"' in x for x in _audit(caplog))
    finally:
        subprocess.run([*cli.base_argv(), "kill-session", "-t", name], capture_output=True, env=cli.child_env())


BAD = ["nope-not-there", "..%2Fdefault", "a%20b", "", "x" * 65, "%25zz", "default%00", "nope%0A"]


@pytest.mark.parametrize("method,path,body", [
    ("GET", "/api/sessions", None),
    ("GET", "/api/panes/0/capture", None),
    ("POST", "/api/panes/0/keys", {"keys": ["C-c"]}),
    ("POST", "/api/sessions", {"name": "pstest-ev-bad"}),
    ("PATCH", "/api/sessions/0", {"name": "pstest-ev-y"}),
    ("PATCH", "/api/windows/0", {"name": "w"}),
    ("DELETE", "/api/sessions/0", None),
    ("DELETE", "/api/windows/0", None),
    ("DELETE", "/api/panes/0", None),
])
def test_bad_and_hidden_names_404_without_echo(app, hidden_server, method, path, body):
    c = TestClient(app)
    for raw in BAD + [hidden_server]:
        r = c.request(method, f"{path}?server={raw}", headers=MUT, **({"json": body} if body else {}))
        assert r.status_code == 404, (raw, r.status_code, r.text)
        assert r.json() == {"detail": "not found"}
        decoded = raw.replace("%2F", "/").replace("%20", " ").replace("%25", "%").replace("%0A", "")
        if decoded:
            assert decoded not in r.text
    assert _tmux(hidden_server, "has-session", "-t", "=pstest-ev-h").returncode == 0


def test_old_tmux_name_is_404(app, monkeypatch, two):
    """A listed server that fails its version check at the moment of the call gets a 404, nothing sent."""
    a, _ = two
    c = TestClient(app)
    assert c.get(f"/api/sessions?server={a}", headers=GOOD).status_code == 200

    async def refuse(server, probe=None):
        raise cli.ServerRefused(server.name if server else "default", "tmux 3.2a — not watched, it could crash")
    monkeypatch.setattr(servers, "gate", refuse)
    r = c.post(f"/api/panes/0/keys?server={a}", json={"keys": ["C-c"]}, headers=MUT)
    assert r.status_code == 404 and a not in r.text
    assert c.get(f"/api/sessions?server={a}", headers=GOOD).status_code == 404


def test_term_server_parameter(app, hidden_server, two):
    c = TestClient(app)
    for raw in ("nope", hidden_server):   # another server's terminal: tests/test_term_servers.py
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect(f"/ws/term/0?server={raw}", headers=MUT) as ws:
                ws.receive_text()
        assert e.value.code == 4404 and raw not in (e.value.reason or "")


# --- /ws/events ---------------------------------------------------------------------------------

def _recv_until(ws, pred, timeout=15.0):
    end = time.monotonic() + timeout
    seen = []
    while time.monotonic() < end:
        m = ws.receive_json()
        seen.append(m["t"])
        if pred(m):
            return m
    raise AssertionError(f"not seen; got {seen[-20:]}")


def test_events_two_servers_sharing_pane_0(app, two):
    a, b = two
    dflt = servers.default_name()
    with TestClient(app) as c, c.websocket_connect("/ws/events", headers=MUT) as ws:
        reg = get_registry(app)
        first = ws.receive_json()
        assert first["t"] == "snapshot" and all(s["server"] == dflt for s in first["sessions"])
        assert first["servers"][0]["name"] == dflt and first["servers"][0]["default"]
        assert reg.service(a) is None and _control_clients(a) == []    # nobody picked it yet
        ws.send_json({"t": "servers", "names": [a, b, "nope", "../x", 5]})
        snap = _recv_until(ws, lambda m: m["t"] == "snapshot" and {s["server"] for s in m["sessions"]} == {a, b}
                           and len(m["sessions"]) == 4)
        listed = {s["name"]: s for s in snap["servers"]}
        assert listed[a]["watchable"] and listed[a]["control"] is not None
        assert reg.service(a) is not None and reg.service(b) is not None
        assert _wait(lambda: bool(_control_clients(a)) and bool(_control_clients(b)))
        ws.send_json({"t": "subscribe", "panes": [f"{a}/%0", f"{b}/%0"]})
        got = set()
        _recv_until(ws, lambda m: m["t"] == "reset" and got.add(m["server"]) is None and got == {a, b})
        assert c.post(f"/api/panes/0/keys?server={b}", json={"text": "echo ON_B_$((3+4))", "enter": True},
                      headers=MUT).status_code == 200
        buf = {a: bytearray(), b: bytearray()}

        def out(m):
            if m["t"] == "output" and m["pane"] == "%0":
                buf[m["server"]].extend(base64.b64decode(m["data"]))
            return b"ON_B_7" in buf[b]
        _recv_until(ws, out)
        assert b"ON_B_7" not in buf[a]
        # leaving B: its panes are dropped, its pick is given back
        ws.send_json({"t": "servers", "names": [a]})
        snap = _recv_until(ws, lambda m: m["t"] == "snapshot" and {s["server"] for s in m["sessions"]} == {a})
        assert b not in reg._picks and a in reg._picks
    # the connection closed: no picks left
    assert reg._picks == {}


def test_events_bare_subscribe_and_all(app, two):
    a, b = two
    dflt = servers.default_name()
    name = f"pstest-ev-bare{secrets.token_hex(3)}"
    subprocess.run([*cli.base_argv(), "new-session", "-d", "-s", name], env=cli.child_env(), check=True)
    try:
        pid = subprocess.run([*cli.base_argv(), "display-message", "-p", "-t", f"{name}:", "#{pane_id}"],
                             capture_output=True, text=True, env=cli.child_env()).stdout.strip()
        with TestClient(app) as c, c.websocket_connect("/ws/events", headers=MUT) as ws:
            ws.receive_json()
            ws.send_json({"t": "subscribe", "panes": [pid, f"{a}/%0"]})   # A not looked at: dropped
            m = _recv_until(ws, lambda m: m["t"] == "reset")
            assert m["pane"] == pid and m["server"] == dflt
            ws.send_json({"t": "servers", "names": "all"})
            snap = _recv_until(ws, lambda m: m["t"] == "snapshot" and {a, b} <= {s["server"] for s in m["sessions"]})
            assert dflt in {s["server"] for s in snap["sessions"]}
    finally:
        subprocess.run([*cli.base_argv(), "kill-session", "-t", name], capture_output=True, env=cli.child_env())


def test_picked_watcher_stops_after_the_last_browser_leaves(app, two):
    a, _ = two
    with TestClient(app) as c:
        reg = get_registry(app)
        reg.IDLE_STOP = 0.0
        with c.websocket_connect("/ws/events", headers=MUT) as ws:
            ws.receive_json()
            ws.send_json({"t": "servers", "names": [a]})
            _recv_until(ws, lambda m: m["t"] == "snapshot" and any(s["server"] == a for s in m["sessions"]))
            assert _wait(lambda: bool(_control_clients(a)))
        assert _wait(lambda: reg.service(a) is None, 12)          # the next scan stops it
        assert _wait(lambda: _control_clients(a) == [])


# --- the hub on its own -----------------------------------------------------------------------

class _Picker:
    def __init__(self, ok):
        self.ok, self.picks, self.log = set(ok), {}, []

    def servers(self):
        return [{"name": "default", "default": True, "running": True, "version": "3.8", "watchable": True,
                 "reason": None}] + [{"name": n, "default": False, "running": True, "version": "3.8",
                                      "watchable": True, "reason": None} for n in sorted(self.ok)]

    async def pick(self, name, who):
        if name not in self.ok:
            raise LookupError("no such server")
        self.picks.setdefault(name, set()).add(who)
        self.log.append(("pick", name))

    def unpick(self, name, who):
        self.picks.get(name, set()).discard(who)
        self.log.append(("unpick", name))

    def unpick_all(self, who):
        for n in list(self.picks):
            self.unpick(n, who)


def _hub():
    captures = []

    async def capture(pane, server=None):
        captures.append((pane, server))
        return {"data": "", "width": 80, "height": 24, "cursor": {"x": 0, "y": 0}}
    h = Hub(capture=capture, default="default")
    ref_b = cli.Server("b", "/found/by/discovery/b")
    h.attach("default", lambda: {"ts": 1, "control": "ok", "sessions": [{"id": "$0", "name": "d", "windows": []}]},
             None)
    h.attach("b", lambda: {"ts": 1, "control": "polling", "sessions": [{"id": "$0", "name": "x", "windows": []}]},
             ref_b)
    return h, captures, ref_b


def _drain(c):
    out = []
    while not c.queue.empty():
        out.append(json.loads(c.queue.get_nowait()))
    return out


def test_hub_keys_panes_by_server():
    h, captures, ref_b = _hub()
    both = Conn(None, h.clock, ("default", "b"))
    only = Conn(None, h.clock, ("default",))
    h.conns |= {both, only}
    h.subscribe(both, ["%0", "b/%0", "default/%1", "c/%0", "../b/%0", "b/%x", "b/", "/%0", "b/%0/x", "%3\n",
                       "b\n/%0"])
    assert both.subs == {"%0", "b/%0", "%1"}
    h.subscribe(only, ["%0", "b/%0"])
    assert only.subs == {"%0"}                         # b is not among its servers
    asyncio.run(h.flush_once())
    assert sorted(captures, key=str) == sorted([("%0", None), ("%1", None), ("%0", ref_b)], key=str)
    assert h.subscribed_panes() == {"%0", "%1"} and h.view("b").subscribed_panes() == {"%0"}
    _drain(both), _drain(only)
    h.on_output("%0", b"from-default")
    h.view("b").on_output("%0", b"from-b")
    h.view("b").publish_delta("%0", {"title": "t"})
    h._snapshot_pending.clear()
    asyncio.run(h.flush_once())
    msgs_both, msgs_only = _drain(both), _drain(only)
    outs = {(m["server"], base64.b64decode(m["data"])) for m in msgs_both if m["t"] == "output"}
    assert outs == {("default", b"from-default"), ("b", b"from-b")}
    assert [m for m in msgs_both if m["t"] == "panes"] == [{"t": "panes", "panes": [
        {"id": "%0", "server": "b", "title": "t"}]}]
    assert [(m["t"], m.get("server")) for m in msgs_only] == [("output", "default")]   # no delta of b


def test_hub_snapshot_carries_the_server():
    h, _, _ = _hub()
    snap = h.snapshot(("default", "b"))
    assert [(s["server"], s["name"]) for s in snap["sessions"]] == [("default", "d"), ("b", "x")]
    assert snap["control"] == "ok"
    assert [(s["name"], s["control"]) for s in snap["servers"]] == [("default", "polling"), ("b", "polling")]
    assert [s["server"] for s in h.snapshot()["sessions"]] == ["default"]


def test_hub_servers_message_picks_and_unpicks():
    h, _, _ = _hub()
    p = h.picker = _Picker({"b"})
    c = Conn(None, h.clock, ("default",))
    h.conns.add(c)

    async def go():
        await h.set_servers(c, ["b", "zz", "default", 7, "a/b"])
        assert c.servers == ("b", "default") and p.picks == {"b": {c}}
        h.subscribe(c, ["b/%0", "%2"])
        await h.set_servers(c, ["default"])
        assert c.servers == ("default",) and c.subs == {"%2"} and p.picks == {"b": set()}
        await h.set_servers(c, "all")
        assert c.servers == ("default", "b")
        await h.set_servers(c, {"bad": 1})              # ignored
        assert c.servers == ("default", "b")
        h._remove(c)
        assert p.picks == {"b": set()}
    asyncio.run(go())
    snaps = [m for m in _drain(c) if m["t"] == "snapshot"]
    assert [sorted({s["server"] for s in m["sessions"]}) for m in snaps] == [["b", "default"], ["default"],
                                                                           ["b", "default"]]


def test_hub_never_captures_an_unwatched_server():
    h, captures, _ = _hub()
    c = Conn(None, h.clock, ("default", "b"))
    h.conns.add(c)
    h.subscribe(c, ["b/%0"])
    h.detach("b")
    asyncio.run(h.flush_once())
    assert captures == []
