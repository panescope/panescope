"""Integration tests against the real tmux server, on throwaway ``pstest-ev-*`` sessions only."""
import asyncio
import fcntl
import os
import pty
import select
import struct
import subprocess
import termios
import time
import uuid

import pytest

from panescope.tmux import cli
from panescope.tmux.control import ControlClient, ControlManager

pytestmark = pytest.mark.tmux


def tm(*a, check=False):
    return subprocess.run([*cli.base_argv(), *a], capture_output=True, text=True, env=cli.child_env(), check=check)


async def until(cond, timeout=10.0, step=0.1):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(step)
    return cond()


def wait_prompt(target, timeout=10.0):
    """Wait until the new shell has drawn its prompt (bash + conda init can take ~1 s)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if tm("capture-pane", "-p", "-t", target).stdout.strip():
            return
        time.sleep(0.1)


@pytest.fixture
def sess():
    created = []

    def make(prefix="t", *extra):
        name = f"pstest-ev-{prefix}-{uuid.uuid4().hex[:6]}"
        tm("new-session", "-d", "-s", name, "-x", "120", "-y", "30", *extra, check=True)
        created.append(name)
        wait_prompt(name)
        return name
    yield make
    for n in created:
        tm("kill-session", "-t", n)


class PtyClient:
    """A real ``tmux attach`` in a PTY of a fixed size (the user's own client)."""

    def __init__(self, session: str, cols: int, rows: int) -> None:
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            env = cli.child_env()
            env["TERM"] = "xterm-256color"
            os.execvpe(cli.TMUX_BIN, [*cli.base_argv(), "attach-session", "-t", session], env)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.drain(1.0)

    def drain(self, secs: float) -> None:
        end = time.time() + secs
        while time.time() < end:
            r, _, _ = select.select([self.fd], [], [], 0.05)
            if r:
                try:
                    os.read(self.fd, 65536)
                except OSError:
                    return

    def close(self) -> None:
        # never signal a tmux process by PID: ask our private server to detach the client
        for ln in tm("list-clients", "-F", "#{client_pid} #{client_name}").stdout.splitlines():
            pid, _, cname = ln.partition(" ")
            if pid == str(self.pid):
                tm("detach-client", "-t", cname)
        end = time.time() + 5
        while time.time() < end:
            self.drain(0.1)
            try:
                if os.waitpid(self.pid, os.WNOHANG)[0]:
                    break
            except ChildProcessError:
                break
        os.close(self.fd)


def wsize(target: str) -> str:
    return tm("display-message", "-p", "-t", target, "#{window_width}x#{window_height}").stdout.strip()


def test_no_resize(sess):
    """D18: our control client never changes the window size a user client sees."""
    name = sess("size")
    alone_before = wsize(name)
    outputs: list[tuple[str, bytes]] = []

    async def scenario():
        # 1. control client alone on a detached session
        c1 = ControlClient(tm("display-message", "-p", "-t", name, "#{session_id}").stdout.strip(),
                           lambda p, d: outputs.append((p, d)), lambda s, n: None)
        t1 = asyncio.create_task(c1.run())
        await asyncio.wait_for(c1.ready.wait(), 5)
        await asyncio.sleep(0.5)
        alone_after = wsize(name)
        # 2. a real 150x40 client attaches next to it
        tty = PtyClient(name, 150, 40)
        try:
            with_tty = wsize(name)
            # 3. output flows through the control client
            tm("send-keys", "-t", name, "seq 1 2000; echo DONE-$((1+1))-MARK", "Enter")
            await until(lambda: b"DONE-2-MARK" in b"".join(d for _, d in outputs))
            tty.drain(0.2)
            after_output = wsize(name)
            # 4. a second control client attaches while the tty client is there
            c2 = ControlClient(c1.session_id, lambda p, d: None, lambda s, n: None)
            t2 = asyncio.create_task(c2.run())
            await asyncio.wait_for(c2.ready.wait(), 5)
            await asyncio.sleep(0.5)
            after_second = wsize(name)
            clients = tm("list-clients", "-t", name, "-F", "#{client_control_mode}").stdout.split()
            attached_fmt = tm("display-message", "-p", "-t", name, "#{session_attached}").stdout.strip()
            await c2.close(); await c1.close()
            await asyncio.gather(t1, t2, return_exceptions=True)
            tty.drain(0.5)
            after_close = wsize(name)
        finally:
            tty.close()
        return alone_after, with_tty, after_output, after_second, after_close, clients, attached_fmt

    alone_after, with_tty, after_output, after_second, after_close, clients, attached_fmt = asyncio.run(scenario())
    assert alone_after == alone_before
    assert with_tty == "150x39"           # status line takes one row
    assert after_output == after_second == after_close == "150x39"
    # other test runs (apps started with the default test scope) may add control clients of their own
    assert clients.count("0") == 1 and clients.count("1") >= 2
    assert attached_fmt == str(len(clients))  # tmux counts control clients in session_attached ...
    raw = cli.user_attached(cli.parse_clients(tm(
        "list-clients", "-F", cli.CLIENT_FORMAT).stdout.encode()))
    assert raw.get(name) is None             # ... and after they left nobody is attached
    data = b"".join(d for _, d in outputs)
    assert b"DONE-2-MARK" in data and b"2000\r\n" in data


def test_output_scope_is_own_session(sess):
    a, b = sess("a"), sess("b")
    sid_a = tm("display-message", "-p", "-t", a, "#{session_id}").stdout.strip()
    got: list[bytes] = []

    async def go():
        c = ControlClient(sid_a, lambda p, d: got.append(d), lambda s, n: None)
        t = asyncio.create_task(c.run())
        await asyncio.wait_for(c.ready.wait(), 5)
        tm("send-keys", "-t", b, "echo FROM_B_$((40+2))", "Enter")
        tm("send-keys", "-t", a, "echo FROM_A_$((40+2))", "Enter")
        await until(lambda: b"FROM_A_42" in b"".join(got))
        await asyncio.sleep(0.5)
        await c.close()
        await t
    asyncio.run(go())
    data = b"".join(got)
    assert b"FROM_A_42" in data and b"FROM_B_42" not in data


def test_manager_follows_sessions_and_state(sess, monkeypatch):
    events = {"structure": 0, "states": []}
    out: dict[str, bytearray] = {}

    async def go():
        mgr = ControlManager(lambda p, d: out.setdefault(p, bytearray()).extend(d),
                             lambda: events.__setitem__("structure", events["structure"] + 1),
                             lambda p: None, lambda s: events["states"].append(s),
                             session_filter=lambda n: n.startswith("pstest-ev-mgr"))
        mgr.RECONCILE_EVERY = 0.5
        task = asyncio.create_task(mgr.run())
        name = sess("mgr")
        await asyncio.sleep(1.5)
        assert mgr.state == "ok" and len(mgr._clients) == 1
        pane = tm("display-message", "-p", "-t", name, "#{pane_id}").stdout.strip()
        tm("send-keys", "-t", name, "echo HELLO_$((1+1))", "Enter")
        tm("new-window", "-t", name)
        await until(lambda: b"HELLO_2" in out.get(pane, b""))
        assert b"HELLO_2" in out.get(pane, b"")
        assert events["structure"] >= 1
        pids = mgr.client_pids()
        tm("kill-session", "-t", name)
        await asyncio.sleep(1.5)
        assert mgr._clients == {} and mgr.state == "ok"
        for pid in pids:      # control client process is gone
            assert not os.path.exists(f"/proc/{pid}") or open(f"/proc/{pid}/stat").read().split()[2] == "Z"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
    assert "ok" in events["states"]


def test_capture_and_lists(sess):
    name = sess("cap")
    tm("send-keys", "-t", name, "clear; printf '\\033[31mRED\\033[0m %s\\n' plain", "Enter")
    for _ in range(50):
        if "RED plain" in tm("capture-pane", "-p", "-t", name).stdout:
            break
        time.sleep(0.1)

    async def go():
        rows = [r for r in await cli.list_panes() if r.session_name == name]
        assert len(rows) == 1 and rows[0].width > 0
        cap = await cli.capture(rows[0].pane_id, lines=50)
        lines = await cli.capture_screen_lines(rows[0].pane_id)
        return rows[0], cap, lines
    row, cap, lines = asyncio.run(go())
    assert b"\x1b[31mRED" in cap.data and cap.width == row.width
    assert any("RED plain" in ln for ln in lines) and not any("\x1b" in ln for ln in lines)
    assert 0 <= cap.cursor_y < cap.height


def test_attached_counts_only_tty_clients(sess):
    """Session.attached: a real client counts; control clients and clients of the
    terminal bridge's linked ``panescope-*`` session do not (tmux 3.8)."""
    from panescope.tmux.model import TmuxModel
    import re as _re
    name = sess("att")
    linked = f"panescope-{uuid.uuid4().hex[:12]}"
    tm("new-session", "-d", "-t", name, "-s", linked, check=True)
    tty = browser = None

    async def go():
        sid = tm("display-message", "-p", "-t", name, "#{session_id}").stdout.strip()
        c = ControlClient(sid, lambda p, d: None, lambda s, n: None)
        t = asyncio.create_task(c.run())
        await asyncio.wait_for(c.ready.wait(), 5)
        model = TmuxModel(None, scope=_re.compile("^" + _re.escape(name) + "$"))
        await model.refresh()
        snap = model.snapshot()
        raw_attached = tm("display-message", "-p", "-t", name, "#{session_attached}").stdout.strip()
        await c.close()
        await t
        return snap, raw_attached
    try:
        tty = PtyClient(name, 100, 30)
        browser = PtyClient(linked, 80, 24)
        snap, raw_attached = asyncio.run(go())
    finally:
        for cl in (tty, browser):
            if cl:
                cl.close()
        tm("kill-session", "-t", linked)
    assert [s["name"] for s in snap["sessions"]] == [name]
    assert int(raw_attached) >= 2          # tmux itself counts the control client
    assert snap["sessions"][0]["attached"] == 1
