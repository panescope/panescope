"""The terminal bridge and the other views on a tmux server other than the default one.

Two throwaway tmux 3.8 servers in the run's private socket folder (``two`` from test_sessions_servers: each has
``pstest-ev-a`` with pane ``%0`` in window ``@0``, so a mix-up between servers shows). Servers are ended with
``kill-server`` on their own socket, never a tmux process by pid.
"""
import asyncio
import os
import secrets

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from panescope.config import Settings
from panescope.main import create_app
from panescope.procs.recorder import panes_from_app
from panescope.projects.service import sources_from_app
from panescope.term import bridge as tb
from panescope.tmux import cli, get_registry, servers
from tests.conftest import ORIGIN, SECRET
from tests.test_sessions_servers import MUT, _recv_until, _screen, _tmux, _wait, two  # noqa: F401 (fixture)

pytestmark = pytest.mark.tmux


def _ref(name: str) -> cli.Server:
    return cli.Server(name, os.path.join(servers.socket_dir(), name))


def _sessions(name: str) -> list[str]:
    return _tmux(name, "list-sessions", "-F", "#{session_name}").stdout.split()


def _opt(name: str, window: str, opt: str) -> str:
    return _tmux(name, "show-options", "-w", "-v", "-t", window, opt).stdout.strip()


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("PANESCOPE_TMUX_SCOPE", "^pstest-ev-")
    return create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))


@pytest.fixture
def owner_state(monkeypatch, tmp_path):
    """This process's own state directory, one that held data before the tag: it owns the untagged names."""
    home = tmp_path / "me"
    (home / "panescope").mkdir(parents=True)
    (home / "panescope" / "recorder.sqlite").write_text("")
    monkeypatch.setenv("XDG_STATE_HOME", str(home))
    return tb.instance_tag()


# --- a terminal on a second server -------------------------------------------------------------

def test_terminal_on_a_second_server(app, two):
    a, b = two
    with TestClient(app) as c:
        reg = get_registry(app)
        assert _wait(lambda: _screen(a).strip() and _screen(b).strip())
        with c.websocket_connect(f"/ws/term/0?server={a}", headers=MUT) as ws:
            ready = ws.receive_json()
            assert ready["t"] == "ready" and ready["pane"] == "%0" and ready["server"] == a
            linked = ready["session"]
            assert linked.startswith(tb.session_prefix())
            assert linked in _sessions(a) and linked not in _sessions(b)
            assert reg.service(a) is not None            # an open terminal keeps its server watched
            ws.send_bytes(b"echo T_ON_A_$((2+3))\r")
            assert _wait(lambda: "T_ON_A_5" in _screen(a))
            assert "T_ON_A_5" not in _screen(b)
        assert _wait(lambda: linked not in _sessions(a))
        assert not [s for s in _sessions(b) if s.startswith("panescope-")]


def test_terminal_refused_by_the_version_check_sends_nothing(app, two, monkeypatch):
    a, _ = two
    with TestClient(app) as c:
        before = _sessions(a)

        async def refuse(server, probe=None):
            raise cli.ServerRefused(server.name if server else "default", "tmux 3.2a — not watched, it could crash")
        monkeypatch.setattr(servers, "gate", refuse)
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect(f"/ws/term/0?server={a}", headers=MUT) as ws:
                ws.receive_text()
        assert e.value.code == 4404 and a not in (e.value.reason or "")
        assert _sessions(a) == before


# --- pins keyed by (server, window) ------------------------------------------------------------

def test_pins_of_the_same_window_on_two_servers(two):
    a, b = two
    ra, rb = _ref(a), _ref(b)
    w = "@0"
    assert _tmux(a, "display-message", "-p", "-t", "%0", "#{window_id}").stdout.strip() == w
    assert _tmux(b, "display-message", "-p", "-t", "%0", "#{window_id}").stdout.strip() == w
    tb._PINS.clear()
    try:
        ba, bb = tb.TermBridge(0, 80, 24, server=ra), tb.TermBridge(0, 80, 24, server=rb)
        asyncio.run(ba.set_window_size(60, 20))
        asyncio.run(bb.set_window_size(70, 22))
        assert set(tb._PINS) == {(ra, w), (rb, w)}
        size = lambda n: _tmux(n, "display-message", "-p", "-t", w, "#{window_width}x#{window_height}").stdout.strip()
        assert (size(a), size(b)) == ("60x20", "70x22")
        asyncio.run(ba.release_size())
        assert _opt(a, w, "window-size") == "" and _opt(a, w, tb.pin_opt()) == ""
        assert _opt(b, w, "window-size") == "manual" and _opt(b, w, tb.pin_opt()) == "-"   # B still held
        asyncio.run(bb.release_size())
        assert _opt(b, w, "window-size") == "" and not tb._PINS
    finally:
        tb._PINS.clear()


# --- gc and restore when a second server's watcher starts --------------------------------------

def test_gc_and_restore_on_a_second_server(app, two, owner_state, tmp_path):
    """Its watcher starts (a browser picks it): this instance's stale sessions and pins there are collected;
    the untagged names from before the tag stay, though this instance owns them on the default server."""
    a, b = two
    other_tag = tb.instance_tag(tmp_path / "other")
    stale = f"{tb.session_prefix()}{secrets.token_hex(6)}"
    legacy = f"panescope-{secrets.token_hex(6)}"
    theirs = f"panescope-{other_tag}-{secrets.token_hex(6)}"
    for n in (a, b):
        for s in (stale, legacy, theirs):
            assert _tmux(n, "new-session", "-d", "-t", "pstest-ev-a", "-s", s).returncode == 0
    # pins left by a dead run: this instance's on window @0, the untagged one on a new window
    for n in (a, b):
        _tmux(n, "set-option", "-w", "-t", "@0", tb.pin_opt(), "-")
        _tmux(n, "resize-window", "-t", "@0", "-x", "50", "-y", "15")
    w2 = _tmux(a, "new-window", "-d", "-P", "-F", "#{window_id}", "-t", "pstest-ev-keep:").stdout.strip()
    _tmux(a, "set-option", "-w", "-t", w2, tb.PIN_BASE, "-")
    _tmux(a, "resize-window", "-t", w2, "-x", "50", "-y", "15")
    with TestClient(app) as c:
        assert tb._LEGACY is True                   # the lifespan's claim: this instance owns the untagged names
        assert stale in _sessions(a)                # nothing collected before the watcher starts
        with c.websocket_connect("/ws/events", headers=MUT) as ws:
            ws.receive_json()
            ws.send_json({"t": "servers", "names": [a]})
            _recv_until(ws, lambda m: m["t"] == "snapshot" and any(s["server"] == a for s in m["sessions"]))
            names = _sessions(a)
            assert stale not in names and legacy in names and theirs in names
            assert _opt(a, "@0", "window-size") == "" and _opt(a, "@0", tb.pin_opt()) == ""
            assert _opt(a, w2, "window-size") == "manual" and _opt(a, w2, tb.PIN_BASE) == "-"
    # B was never picked: nothing touched there
    assert {stale, legacy, theirs} <= set(_sessions(b))
    assert _opt(b, "@0", "window-size") == "manual"


# --- the other views: panes from every running watcher ------------------------------------------

def test_pane_links_from_a_second_server(app, two):
    a, b = two
    with TestClient(app) as c:
        reg = get_registry(app)
        with c.websocket_connect("/ws/events", headers=MUT) as ws:
            ws.receive_json()
            ws.send_json({"t": "servers", "names": [a]})
            assert _wait(lambda: reg.service(a) is not None and reg.service(a).model.panes)
            pid_a = int(_tmux(a, "display-message", "-p", "-t", "%0", "#{pane_pid}").stdout)
            pid_b = int(_tmux(b, "display-message", "-p", "-t", "%0", "#{pane_pid}").stdout)
            assert _wait(lambda: pid_a in panes_from_app(app))
            got = panes_from_app(app)
            assert (got[pid_a][0], got[pid_a][2]) == ("%0", a)
            assert pid_b not in got                      # B is not watched: not shown
            assert all(v[2] in (None, a) for v in got.values())
            mine = [p for p in sources_from_app(app).panes() if p.get("server") == a]
            assert {p["id"] for p in mine} >= {"%0"}
            assert all("server" not in p for p in sources_from_app(app).panes() if p not in mine)
