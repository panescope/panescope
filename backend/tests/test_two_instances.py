"""Two backends (separate processes, separate state dirs, side ports) on ONE private tmux server.

Each instance tags its terminal sessions and its pin marks with a tag derived from its state dir
(``term/bridge.py``); a start, a restart, a crash and a stop of one must leave the other's terminal sessions
and pinned windows alone. The tmux server is a private ``-L`` socket under the run's private ``TMUX_TMPDIR``.
"""
from __future__ import annotations

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from websockets.sync.client import connect

from panescope.term import bridge as tb
from panescope.tmux import cli
from tests.conftest import ORIGIN, SECRET

pytestmark = pytest.mark.tmux
BACKEND = Path(__file__).resolve().parent.parent


def wait_for(pred, timeout: float = 10.0, interval: float = 0.05):
    end = time.monotonic() + timeout
    while True:
        v = pred()
        if v or time.monotonic() > end:
            return v
        time.sleep(interval)


class Instance:
    def __init__(self, name: str, state_home: Path, sock: str) -> None:
        self.name, self.sock = name, sock
        self.state_home = state_home
        state_home.mkdir(parents=True, exist_ok=True)
        self.tag = tb.instance_tag(state_home / "panescope")
        self.proc: subprocess.Popen | None = None
        self.port = 0

    def start(self) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        env = {**os.environ, "PANESCOPE_TMUX_SOCKET": self.sock, "XDG_STATE_HOME": str(self.state_home)}
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "panescope.main:app", "--host", "127.0.0.1",
             "--port", str(self.port), "--log-level", "warning", "--timeout-graceful-shutdown", "5"],
            cwd=BACKEND, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def up():
            try:
                return httpx.get(f"http://127.0.0.1:{self.port}/api/health",
                                 headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}, timeout=1).status_code == 200
            except httpx.HTTPError:
                return False
        assert wait_for(up, 20), f"{self.name} did not start"

    def stop(self, sig=signal.SIGTERM) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.send_signal(sig)   # our own uvicorn process, never a tmux one
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None

    def terminal(self, pane: str, pin: tuple[int, int] | None = None):
        ws = connect(f"ws://127.0.0.1:{self.port}/ws/term/{pane.lstrip('%')}?cols=80&rows=24", origin=ORIGIN,
                     additional_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}, open_timeout=5, compression=None).__enter__()
        ready = None
        end = time.monotonic() + 5
        while ready is None and time.monotonic() < end:
            m = ws.recv(timeout=5)
            if isinstance(m, str) and json.loads(m).get("t") == "ready":
                ready = json.loads(m)
        assert ready and ready["session"].startswith(f"panescope-{self.tag}-"), ready
        if pin:
            ws.send(json.dumps({"t": "set_size", "cols": pin[0], "rows": pin[1]}))
            end = time.monotonic() + 5
            while time.monotonic() < end:
                m = ws.recv(timeout=5)
                if isinstance(m, str) and json.loads(m).get("t") == "pinned":
                    break
        return ws, ready["session"]


@pytest.fixture
def shared_tmux():
    sock = f"pstest-two-{secrets.token_hex(4)}"
    base = [cli.TMUX_BIN, "-L", sock]

    def tmux(*args: str, check: bool = True) -> str:
        r = subprocess.run([*base, *args], capture_output=True, text=True, env=tb._child_env(), timeout=10)
        if check and r.returncode:
            raise RuntimeError(f"tmux {args}: {r.stderr.strip()}")
        return r.stdout.strip()

    tmux("-f", "/dev/null", "new-session", "-d", "-s", f"pstest-two-{secrets.token_hex(3)}", "-x", "200", "-y", "50")
    path = tmux("display-message", "-p", "#{socket_path}")
    assert path.startswith(os.environ["TMUX_TMPDIR"] + "/"), path   # never the user's own server
    try:
        yield sock, tmux
    finally:
        subprocess.run([*base, "kill-server"], capture_output=True, env=tb._child_env(), timeout=10)
        try:
            os.unlink(path)
        except OSError:
            pass


def test_two_instances_leave_each_other_alone(shared_tmux, tmp_path):
    sock, tmux = shared_tmux
    user = tmux("list-sessions", "-F", "#{session_name}").split()[0]
    tmux("new-window", "-d", "-t", f"={user}:")
    wins = tmux("list-windows", "-t", f"={user}", "-F", "#{window_id} #{pane_id}").splitlines()
    (wa, pa), (wb, pb) = (w.split() for w in wins)
    a = Instance("a", tmp_path / "a", sock)
    b = Instance("b", tmp_path / "b", sock)
    assert a.tag != b.tag
    pin_a, pin_b = f"{tb.PIN_BASE}_{a.tag}", f"{tb.PIN_BASE}_{b.tag}"

    def sessions() -> set[str]:
        return set(tmux("list-sessions", "-F", "#{session_name}").split())

    def opt(w: str, o: str) -> str:
        return tmux("show-options", "-w", "-v", "-t", w, o, check=False)

    def b_intact(sb: str) -> None:
        assert sb in sessions(), "b's terminal session was killed"
        assert opt(wb, pin_b) == "-" and opt(wb, "window-size") == "manual", "b's pin was cleared"
        assert tmux("display-message", "-p", "-t", wb, "#{window_width}x#{window_height}") == "70x20"

    # stale leftovers of each instance: each start collects only its own
    stale_a, stale_b = f"panescope-{a.tag}-{secrets.token_hex(6)}", f"panescope-{b.tag}-{secrets.token_hex(6)}"
    for s in (stale_a, stale_b):
        tmux("new-session", "-d", "-t", f"={user}", "-s", s)
    socks = []
    try:
        a.start()
        assert stale_a not in sessions() and stale_b in sessions()
        b.start()
        assert stale_b not in sessions()

        ws_b, sb = b.terminal(pb, pin=(70, 20))
        socks.append(ws_b)
        assert wait_for(lambda: opt(wb, pin_b) == "-")
        b_intact(sb)

        # a: open + pin, then a graceful restart -> a's own session and pin go, b's stay
        ws_a, sa = a.terminal(pa, pin=(60, 18))
        socks.append(ws_a)
        assert wait_for(lambda: opt(wa, pin_a) == "-") and sa in sessions()
        a.stop()
        assert wait_for(lambda: sa not in sessions() and opt(wa, pin_a) == "")
        assert opt(wa, "window-size") == ""
        b_intact(sb)
        a.start()
        b_intact(sb)

        # a crashes while holding a pin -> its next start restores it; b untouched throughout
        ws_a, sa = a.terminal(pa, pin=(60, 18))
        socks.append(ws_a)
        assert wait_for(lambda: opt(wa, pin_a) == "-")
        a.stop(signal.SIGKILL)
        assert opt(wa, pin_a) == "-"   # the crash left its mark
        b_intact(sb)
        a.start()
        assert wait_for(lambda: opt(wa, pin_a) == "" and opt(wa, "window-size") == "")
        assert wait_for(lambda: sa not in sessions())
        b_intact(sb)

        # b restarts and stops while a holds a terminal and a pin: a's stay
        ws_a, sa = a.terminal(pa, pin=(60, 18))
        socks.append(ws_a)
        assert wait_for(lambda: opt(wa, pin_a) == "-")
        b.stop()
        assert wait_for(lambda: sb not in sessions() and opt(wb, pin_b) == "")
        b.start()
        b.stop()
        assert sa in sessions() and opt(wa, pin_a) == "-" and opt(wa, "window-size") == "manual"
        assert tmux("display-message", "-p", "-t", wa, "#{window_width}x#{window_height}") == "60x18"
        # neither instance owned the names from before the tag (both state dirs were new)
        for inst in (a, b):
            assert (inst.state_home / "panescope" / tb.LEGACY_FILE).read_text() == "none\n"
    finally:
        for ws in socks:
            try:
                ws.close()
            except Exception:
                pass
        a.stop()
        b.stop()
