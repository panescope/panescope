"""P54: a tmux server the panel has to start lives in its own systemd scope, so a restart of the
service cannot end it. systemd-run is faked here (a script that records its argv and runs what follows ``--``);
a real scope is proven only in the test VM (deploy/test-vm/run.sh). Every server here is on a private socket of
this module and is ended with ``kill-server`` on that socket, never by PID.
"""
import asyncio
import secrets
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.tmux import cli
from tests.conftest import ORIGIN, SECRET

FAKE = """#!/bin/sh
printf '%s\\n' "$*" >> "{log}"
{body}
while [ "$1" != "--" ]; do shift; done
shift
exec "$@"
"""


@pytest.fixture
def sock(monkeypatch):
    """A private tmux socket of this test, with no server; killed at the end."""
    name = f"pstest-p54-{secrets.token_hex(4)}"
    monkeypatch.setattr(cli, "TMUX_SOCKET", name)
    yield name
    subprocess.run([cli.TMUX_BIN, "-L", name, "kill-server"], capture_output=True, env=cli.child_env())


def fake_systemd_run(tmp_path: Path, monkeypatch, body: str = "") -> Path:
    log = tmp_path / "systemd-run.log"
    f = tmp_path / "systemd-run"
    f.write_text(FAKE.format(log=log, body=body))
    f.chmod(0o755)
    monkeypatch.setattr(cli, "SYSTEMD_RUN", str(f))
    return log


def has_session(sock: str, name: str) -> bool:
    return subprocess.run([cli.TMUX_BIN, "-L", sock, "has-session", "-t", name], capture_output=True,
                          env=cli.child_env()).returncode == 0


def new(name: str) -> bytes:
    return asyncio.run(cli.new_session("-d", "-s", name, "-P", "-F", "#{session_id}"))


@pytest.mark.parametrize("text,inside", [
    ("0::/user.slice/user-2000.slice/user@2000.service/app.slice/panescope.service\n", True),
    ("0::/user.slice/user-2000.slice/user@2000.service/app.slice/other.service/\n", True),
    ("0::/user.slice/user-2000.slice/session-3.scope\n", False),
    ("0::/\n", False),
    ("12:pids:/system.slice/other.service\n1:name=systemd:/system.slice/other.service\n0::/\n", True),
])
def test_in_service_unit(tmp_path, text, inside):
    f = tmp_path / "cgroup"
    f.write_text(text)
    assert cli.in_service_unit(str(f)) is inside


def test_in_service_unit_without_proc(tmp_path):
    assert cli.in_service_unit(str(tmp_path / "missing")) is False


def test_no_server_in_a_service_starts_it_through_a_scope(sock, tmp_path, monkeypatch):
    log = fake_systemd_run(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "in_service_unit", lambda: True)
    assert new("p54-a").decode().startswith("$")
    line = log.read_text()
    assert line.startswith(" ".join(cli.SCOPE_ARGV) + f" {cli.TMUX_BIN} -L {sock} new-session -d -s p54-a")
    assert has_session(sock, "p54-a")
    # a server runs now: a further new-session needs no scope
    new("p54-b")
    assert len(log.read_text().splitlines()) == 1 and has_session(sock, "p54-b")


def test_outside_a_service_no_scope(sock, tmp_path, monkeypatch):
    log = fake_systemd_run(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "in_service_unit", lambda: False)
    new("p54-c")
    assert not log.exists() and has_session(sock, "p54-c")


def test_missing_systemd_run_is_a_clear_error_and_starts_nothing(sock, monkeypatch):
    """Decided: no silent fallback to a server inside the unit; the user gets the reason and the way out."""
    monkeypatch.setattr(cli, "SYSTEMD_RUN", "/nonexistent/systemd-run")
    monkeypatch.setattr(cli, "in_service_unit", lambda: True)
    with pytest.raises(cli.TmuxError) as e:
        new("p54-d")
    msg = str(e.value)
    assert "/nonexistent/systemd-run" in msg and "systemd-run --user --scope" in msg
    assert "Start tmux once from a shell" in msg
    assert not asyncio.run(cli.server_running())


def test_failing_systemd_run_is_a_clear_error_and_starts_nothing(sock, tmp_path, monkeypatch):
    fake_systemd_run(tmp_path, monkeypatch, body="echo 'Failed to connect to bus: No medium found' >&2; exit 1")
    monkeypatch.setattr(cli, "in_service_unit", lambda: True)
    with pytest.raises(cli.TmuxError) as e:
        new("p54-e")
    assert "Failed to connect to bus" in str(e.value) and "Start tmux once from a shell" in str(e.value)
    assert not asyncio.run(cli.server_running())


@pytest.mark.parametrize("scope", [True, False], ids=["through-scope", "plain"])
def test_a_server_we_start_never_holds_the_secret(sock, tmp_path, monkeypatch, scope):
    """The backend's environment may carry the secret (under both names); a tmux server it starts
    inherits the client's environment and hands it to every pane, so neither name may reach it."""
    fake_systemd_run(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "in_service_unit", lambda: scope)
    monkeypatch.setenv("PANESCOPE_SECRET", "s" * 40)
    monkeypatch.setenv("PANEL_SECRET", "o" * 40)
    out = tmp_path / "pane.env"
    asyncio.run(cli.new_session("-d", "-s", "p54-env", f"env > {out}; sleep 30"))
    deadline = time.time() + 5
    while not (out.exists() and out.read_text()):
        assert time.time() < deadline
        time.sleep(0.05)
    pane = out.read_text()
    assert "PATH=" in pane  # the pane really ran with an environment
    assert "PANESCOPE_SECRET" not in pane and "PANEL_SECRET" not in pane and "s" * 40 not in pane
    glob = subprocess.run([cli.TMUX_BIN, "-L", sock, "show-environment", "-g"], capture_output=True, text=True,
                          env=cli.child_env()).stdout
    assert "PATH=" in glob and "SECRET" not in glob


@pytest.fixture
def app_client(monkeypatch):
    monkeypatch.setenv("PANESCOPE_TMUX_SCOPE", "^p54-")
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


MUT = {"X-Panescope-Secret": SECRET, "Origin": ORIGIN}


def test_route_starts_the_server_through_the_scope(sock, app_client, tmp_path, monkeypatch):
    log = fake_systemd_run(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "in_service_unit", lambda: True)
    r = app_client.post("/api/sessions", json={"name": "p54-route"}, headers=MUT)
    assert r.status_code == 201, r.text
    assert "new-session" in log.read_text() and has_session(sock, "p54-route")


def test_route_reports_a_failing_systemd_run(sock, app_client, monkeypatch):
    monkeypatch.setattr(cli, "SYSTEMD_RUN", "/nonexistent/systemd-run")
    monkeypatch.setattr(cli, "in_service_unit", lambda: True)
    r = app_client.post("/api/sessions", json={"name": "p54-route2"}, headers=MUT)
    assert r.status_code == 500 and "Start tmux once from a shell" in r.json()["detail"]
    assert not has_session(sock, "p54-route2")


# ---- uvloop (the service's loop): a server forked by the client kept an output pipe open, so new-session
# timed out with no server running (500 in the VM, session created anyway). Output now goes to files.

uvloop = pytest.importorskip("uvloop")


@pytest.mark.parametrize("scoped", [False, True])
def test_new_session_under_uvloop_returns_at_once(sock, tmp_path, monkeypatch, scoped):
    fake_systemd_run(tmp_path, monkeypatch)
    monkeypatch.setattr(cli, "in_service_unit", lambda: scoped)
    t = time.monotonic()
    out = uvloop.run(cli.new_session("-d", "-s", "p54-uv", "-P", "-F", "#{session_id}"))
    assert out.decode().startswith("$") and time.monotonic() - t < 3
    assert has_session(sock, "p54-uv")


def test_errors_still_come_through_the_files(sock, monkeypatch):
    monkeypatch.setattr(cli, "in_service_unit", lambda: False)
    new("p54-f")
    with pytest.raises(cli.TmuxError, match="duplicate session"):
        uvloop.run(cli.new_session("-d", "-s", "p54-f"))


# ---- paths that must never start a server: the control attach and the terminal bridge. The user's tmux.conf
# here creates a session, so a server they started would stay (in the service's cgroup, dying at its restart).

@pytest.fixture
def conf_creates_session(sock, tmp_path, monkeypatch):
    """base_argv with a tmux.conf that creates a session on server start; no server runs."""
    conf = tmp_path / "tmux.conf"
    conf.write_text("new-session -d -s fromconf\n")
    argv = [cli.TMUX_BIN, "-L", sock, "-f", str(conf)]
    monkeypatch.setattr(cli, "base_argv", lambda: list(argv))
    assert not has_session(sock, "fromconf")
    return argv


def test_control_attach_starts_no_server(sock, conf_creates_session):
    """The server died between the listing and the attach: the attach fails, as for a gone session."""
    from panescope.tmux.control import ControlClient
    c = ControlClient("$0", lambda *a: None, lambda *a: None, pause_after=None)
    rc = asyncio.run(asyncio.wait_for(c.run(), 10))
    assert rc != 0 and not c.ready.is_set()
    assert not asyncio.run(cli.server_running()) and not has_session(sock, "fromconf")


def test_terminal_bridge_starts_no_server(sock, conf_creates_session, monkeypatch):
    """A stale terminal click arrives after the server is gone (resolve answered just before it died)."""
    from panescope.term import bridge as tb
    monkeypatch.setattr(tb, "TMUX", tuple(conf_creates_session))

    async def stale(pane_n):
        return tb.Target(pane=f"%{pane_n}", session_id="$0", session="gone", window="@0", display="gone:0.0")
    monkeypatch.setattr(tb, "resolve", stale)
    with pytest.raises(tb.TermError, match="new-session failed"):
        asyncio.run(tb.TermBridge(0, 80, 24).open())
    assert not asyncio.run(cli.server_running()) and not has_session(sock, "fromconf")
    assert tb.active_count() == 0
