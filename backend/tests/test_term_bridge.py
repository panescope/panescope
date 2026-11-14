"""Integration tests for WS /ws/term/{n} (D23) against real tmux (>= 3.8).

The bridge is a per-terminal control-mode client scoped to one pane. Only
``pstest-term-*`` sessions (and their ``panescope-*`` linked sessions) are created
and touched, on the per-run private server from conftest. The GC and size tests
use an extra private server (``-L pstest-term-<hex>``): GC would kill every
``panescope-*`` session on its server, and the size test needs a server without any
user client.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import signal
import socket
import struct
import subprocess
import termios
import threading
import time

import psutil
import pytest
import uvicorn
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from panescope.config import Settings
from panescope.main import create_app
from panescope.term import bridge as tb
from panescope.tmux import cli
from tests.conftest import ORIGIN, SECRET

pytestmark = pytest.mark.tmux

PREFIX = "C-b"  # tmux's default prefix


# ---------------------------------------------------------------- helpers
def tmux(*args: str, check: bool = True) -> str:
    r = subprocess.run([*tb.TMUX, *args], capture_output=True, text=True, env=tb._child_env())
    if check and r.returncode:
        raise RuntimeError(f"tmux {args}: {r.stderr.strip()}")
    return r.stdout.strip()


class TtyClient:
    """A normal tmux client (`tmux attach`) in a PTY — the user's own client."""

    def __init__(self, session: str, cols: int, rows: int) -> None:
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.proc = subprocess.Popen(["setsid", "-c", *tb.TMUX, "attach-session", "-t", f"={session}"],
                                     stdin=slave, stdout=slave, stderr=slave,
                                     env={"TERM": "xterm-256color", **tb._child_env()})  # CI runners set no TERM
        os.close(slave)
        self.fd = master
        threading.Thread(target=self._drain, daemon=True).start()

    def _drain(self) -> None:
        while True:
            try:
                if not os.read(self.fd, 65536):
                    return
            except OSError:
                return

    def keys(self, data: bytes) -> None:
        os.write(self.fd, data)

    def resize(self, cols: int, rows: int) -> None:
        """The client's terminal window changes size (the kernel sends SIGWINCH to the client)."""
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGHUP)
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        try:
            os.close(self.fd)
        except OSError:
            pass


def wait_for(pred, timeout: float = 5.0, interval: float = 0.05):
    end = time.monotonic() + timeout
    while True:
        v = pred()
        if v:
            return v
        if time.monotonic() > end:
            return v
        time.sleep(interval)


def own_sessions(group: str | None = None) -> list[str]:
    out = tmux("list-sessions", "-F", "#{session_name}\t#{session_group}", check=False)
    res = []
    for line in out.splitlines():
        name, _, grp = line.partition("\t")
        if name.startswith("panescope-") and (group is None or grp == group):
            res.append(name)
    return res


class Term:
    def __init__(self, base: str, pane: str, cols: int = 80, rows: int = 24, headers=None, origin=ORIGIN):
        n = pane.lstrip("%")
        self.ws = connect(f"{base}/ws/term/{n}?cols={cols}&rows={rows}", origin=origin,
                          additional_headers=headers if headers is not None else {"X-Panescope-Secret": SECRET},
                          open_timeout=5, compression=None).__enter__()
        self.buf = bytearray()
        self.texts: list[dict] = []

    def ready(self) -> dict:
        msg = self.ws.recv(timeout=5)
        assert isinstance(msg, str), msg
        obj = json.loads(msg)
        assert obj["t"] == "ready"
        return obj

    def sizes(self) -> list[tuple[int, int]]:
        return [(m["cols"], m["rows"]) for m in self.texts if m.get("t") == "size"]

    def send(self, data: bytes) -> None:
        self.ws.send(data)

    def resize(self, cols: int, rows: int) -> None:
        self.ws.send(json.dumps({"t": "resize", "cols": cols, "rows": rows}))

    def pump(self, timeout: float = 0.2) -> None:
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            try:
                msg = self.ws.recv(timeout=left)
            except TimeoutError:
                return
            if isinstance(msg, bytes):
                self.buf.extend(msg)
            else:
                self.texts.append(json.loads(msg))

    def read_until(self, needle: bytes, timeout: float = 5.0) -> bool:
        end = time.monotonic() + timeout
        while needle not in self.buf and time.monotonic() < end:
            self.pump(0.1)
        return needle in self.buf

    def close_code(self, timeout: float = 5.0) -> int | None:
        end = time.monotonic() + timeout
        try:
            while time.monotonic() < end:
                self.pump(0.2)
        except ConnectionClosed as e:
            return e.rcvd.code if e.rcvd else None
        return None

    def close(self) -> None:
        self.ws.close()


# --------------------------------------------------------------- fixtures
@pytest.fixture(scope="module")
def server():
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                        lifespan="off", ws="auto"))  # no GC here: it would kill other runs' (and production's) panescope-* sessions
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    assert wait_for(lambda: srv.started, 10)
    yield f"ws://127.0.0.1:{port}"
    srv.should_exit = True
    th.join(10)


def make_session(cols=200, rows=50) -> tuple[str, list[str]]:
    name = f"pstest-term-{secrets.token_hex(4)}"
    tmux("new-session", "-d", "-s", name, "-x", str(cols), "-y", str(rows))
    tmux("split-window", "-h", "-t", f"={name}:")
    tmux("new-window", "-d", "-t", f"={name}:")
    panes = tmux("list-panes", "-s", "-t", f"={name}", "-F", "#{pane_id}").split()
    tmux("select-pane", "-t", panes[0])  # by id: base-index/pane-base-index come from ~/.tmux.conf, if any
    return name, panes  # [w1.p1 (active), w1.p2, w2.p1]


def kill_session_and_links(name: str) -> None:
    for p in own_sessions(group=name):
        tmux("kill-session", "-t", f"={p}", check=False)
    tmux("kill-session", "-t", f"={name}", check=False)


@pytest.fixture
def tsession():
    name, panes = make_session()
    tty = None
    try:
        tty = TtyClient(name, 200, 50)
        assert wait_for(lambda: f"{name}\n" in tmux("list-clients", "-F", "#{client_session}") + "\n")
        # Shells ready (typeahead during shell init can be lost).
        assert wait_for(lambda: all(captured(p).strip() for p in panes), 10)
        # Visit window 2 once so both windows already have the tty client's size.
        tty.keys(b"\x02n")
        time.sleep(0.2)
        tty.keys(b"\x02p")
        time.sleep(0.3)
        yield name, panes, tty
    finally:
        if tty:
            tty.close()
        kill_session_and_links(name)


def user_view(session: str) -> dict:
    """What the tty client sees: window sizes, its current window, each window's active pane, zoom."""
    wins = tmux("list-windows", "-t", f"={session}", "-F",
                "#{window_id} #{window_width}x#{window_height} #{pane_id} #{window_zoomed_flag}").splitlines()
    # control-mode clients (D18, possibly from a concurrently running backend) are not the tty client
    clients = tmux("list-clients", "-t", f"={session}", "-F",
                   "#{?client_control_mode,,#{client_name} #{window_id} #{client_width}x#{client_height}}")
    return {"windows": sorted(wins), "clients": sorted(c for c in clients.splitlines() if c)}


def window_size(session: str, window: str) -> str:
    return tmux("display-message", "-p", "-t", f"={session}:{window}", "#{window_width}x#{window_height}")


def captured(pane: str) -> str:
    return tmux("capture-pane", "-p", "-J", "-t", pane)


def pane_size(pane: str) -> tuple[int, int]:
    w, h = tmux("display-message", "-p", "-t", pane, "#{pane_width} #{pane_height}").split()
    return int(w), int(h)


def run_in(pane: str, cmd: str, marker: str) -> None:
    """Type a command into a pane (as the user would) and wait until ``marker`` shows."""
    tmux("send-keys", "-t", pane, "-l", cmd)
    tmux("send-keys", "-t", pane, "Enter")
    assert wait_for(lambda: marker in captured(pane)), captured(pane)


# ------------------------------------------------------------------ tests
def test_roundtrip_typing_goes_to_requested_pane(server, tsession):
    name, panes, _ = tsession
    target, other = panes[1], panes[0]
    # Wider than the tty client's 200x50 window: with ignore-size a smaller browser only
    # sees the part of the window around the cursor (tmux pans), see D23.
    t = Term(server, target, 220, 60)
    try:
        ready = t.ready()
        assert ready["pane"] == target and tb.own_session_re().match(ready["session"])
        assert (ready["cols"], ready["rows"]) == pane_size(target)  # browser follows the pane
        t.pump(0.3)
        t.send(b"echo tok-$((40+2))\r")
        assert t.read_until(b"tok-42"), bytes(t.buf[-400:])
        assert wait_for(lambda: "tok-42" in captured(target))
        assert "tok-42" not in captured(other)
    finally:
        t.close()


@pytest.mark.parametrize("size", [(80, 24), (300, 80)])
def test_browser_never_changes_tty_client_view(server, tsession, size):
    """D23 key property: window size, current window and active pane of the tty client stay put."""
    name, panes, tty = tsession
    before = user_view(name)
    assert "200x49" in before["windows"][0]
    t = Term(server, panes[1], *size)
    try:
        t.ready()
        t.pump(0.3)
        assert user_view(name) == before
        t.send(b"echo hi\r")
        t.resize(size[0] // 2 + 10, size[1] // 2 + 5)
        t.pump(0.3)
        assert user_view(name) == before
        t.resize(*size)
        t.send(b"\x02n")          # browser: next window (its own session only)
        t.pump(0.3)
        t.send(b"\x02p\x02o")     # back, then other pane (client-local with active-pane)
        t.pump(0.4)
        assert user_view(name) == before
        # The browser is a control-mode client (takes no part in sizing), not a normal one.
        cl = tmux("list-clients", "-F", "#{client_session} #{client_control_mode}")
        mine = [c for c in cl.splitlines() if c.startswith("panescope-")]
        assert mine and all(c.endswith(" 1") for c in mine), cl
    finally:
        t.close()
    assert user_view(name) == before


def test_two_tty_clients_window_size_latest(server, tsession):
    """window-size latest with two user clients: the browser attaching never resizes."""
    name, panes, _ = tsession
    second = TtyClient(name, 150, 40)
    try:
        assert wait_for(lambda: "150x39" in " ".join(user_view(name)["windows"])), user_view(name)
        time.sleep(0.3)
        before = user_view(name)
        t = Term(server, panes[0])
        try:
            t.ready()
            t.send(b"echo two-$((1+1))\r")
            assert t.read_until(b"two-2")
            t.pump(0.3)
            assert user_view(name) == before
        finally:
            t.close()
        time.sleep(0.2)
        assert user_view(name) == before
    finally:
        second.close()


def test_user_zoom_preserved(server, tsession):
    name, panes, _ = tsession
    tmux("resize-pane", "-Z", "-t", panes[0])
    try:
        before = user_view(name)
        assert [w for w in before["windows"] if f" {panes[0]} " in w][0].endswith(" 1")  # zoomed
        t = Term(server, panes[1])
        try:
            ready = t.ready()
            assert (ready["cols"], ready["rows"]) == pane_size(panes[1])  # its own, unzoomed size
            t.pump(0.4)
            assert user_view(name) == before  # still zoomed on the user's pane
            # The hidden pane still gets the browser's input and its output reaches the browser.
            t.send(b"echo zz-$((6*7))\r")
            assert t.read_until(b"zz-42"), bytes(t.buf[-400:])
            assert wait_for(lambda: "zz-42" in captured(panes[1]))
            assert "zz-42" not in captured(panes[0])
            assert user_view(name) == before
        finally:
            t.close()
    finally:
        tmux("resize-pane", "-Z", "-t", panes[0], check=False)


def test_size_follows_pane(server, tsession):
    """Browser resize frames change nothing; the pane's size (incl. zoom) is pushed as size events."""
    name, panes, _ = tsession
    before = user_view(name)
    t = Term(server, panes[1], 90, 30)
    try:
        ready = t.ready()
        w, h = pane_size(panes[1])
        assert (ready["cols"], ready["rows"]) == (w, h)
        t.resize(132, 43)
        t.resize(0, 9999)
        t.pump(0.4)
        assert user_view(name) == before and not t.sizes()
        tmux("resize-pane", "-t", panes[1], "-x", str(w - 20))
        assert wait_for(lambda: (t.pump(0.1), t.sizes())[1] and t.sizes()[-1] == pane_size(panes[1])), t.texts
        tmux("resize-pane", "-Z", "-t", panes[1])  # the user zooms the browser's pane
        assert wait_for(lambda: (t.pump(0.1), t.sizes())[1] and t.sizes()[-1] == (200, 49)), t.texts
        tmux("resize-pane", "-Z", "-t", panes[1])
        assert wait_for(lambda: (t.pump(0.1), t.sizes())[1] and t.sizes()[-1] == pane_size(panes[1])), t.texts
    finally:
        t.close()


def test_snapshot_paints_existing_screen(server, tsession):
    name, panes, _ = tsession
    run_in(panes[1], "printf 'snap-\\033[31m%s\\033[0m\\n' red", "snap-red")
    t = Term(server, panes[1])
    try:
        t.ready()
        assert t.read_until(b"snap-"), bytes(t.buf[:400])
        assert t.buf.startswith(b"\x1bc")                      # fresh terminal
        assert b"snap-\x1b[31mred" in t.buf                     # colours kept (capture-pane -e)
        y, x = (int(v) for v in tmux("display-message", "-p", "-t", panes[1], "#{cursor_y} #{cursor_x}").split())
        assert b"\x1b[%d;%dH" % (y + 1, x + 1) in t.buf        # cursor restored
    finally:
        t.close()


def test_snapshot_alternate_screen(server, tsession):
    name, panes, _ = tsession
    run_in(panes[1], "echo normal-$((1+1))", "normal-2")
    run_in(panes[1], "printf '\\033[?1049h\\033[Halt-%s' screen; sleep 60", "alt-screen")
    t = Term(server, panes[1])
    try:
        t.ready()
        assert t.read_until(b"alt-screen"), bytes(t.buf[:600])
        i_alt = t.buf.index(b"\x1b[?1049h")
        assert t.buf.index(b"normal-2") < i_alt < t.buf.index(b"alt-screen")  # normal under alt
    finally:
        t.close()
        tmux("send-keys", "-t", panes[1], "C-c")


def test_other_panes_output_not_forwarded(server, tsession):
    name, panes, _ = tsession
    t = Term(server, panes[1])
    try:
        t.ready()
        t.pump(0.3)
        for i in range(2):  # the second round is after the bridge switched %other off
            run_in(panes[0], f"echo other-{i}-$((2*3))", f"other-{i}-6")
            run_in(panes[2], f"echo third-{i}-$((2*3))", f"third-{i}-6")
            t.pump(0.3)
        assert b"other-" not in t.buf and b"third-" not in t.buf
        t.send(b"echo mine-$((3*3))\r")
        assert t.read_until(b"mine-9")
    finally:
        t.close()


def test_cleanup_after_close_no_leaks(server, tsession):
    name, panes, _ = tsession
    me = psutil.Process()
    # warm up once (lazy imports/threads), then measure
    t = Term(server, panes[1])
    t.ready()
    t.close()
    assert wait_for(lambda: not own_sessions(group=name) and tb.active_count() == 0)
    fds_before = me.num_fds()
    for _ in range(5):
        t = Term(server, panes[1])
        t.ready()
        t.send(b"true\r")
        t.pump(0.1)
        t.close()
    assert wait_for(lambda: not own_sessions(group=name) and tb.active_count() == 0), own_sessions(group=name)
    time.sleep(0.3)
    assert me.num_fds() <= fds_before + 2, (fds_before, me.num_fds())
    kids = me.children(recursive=True)
    assert not [k for k in kids if k.status() == psutil.STATUS_ZOMBIE]
    assert not [k for k in kids if "=panescope-" in " ".join(k.cmdline())]
    # the user's panes are untouched
    assert set(panes) <= set(tmux("list-panes", "-s", "-t", f"={name}", "-F", "#{pane_id}").split())


def test_exit_when_pane_moved_out(server, tsession, monkeypatch):
    from panescope.routers import term as term_router
    monkeypatch.setattr(term_router, "WATCH_INTERVAL", 0.2)
    name, panes, _ = tsession
    other = f"pstest-term-{secrets.token_hex(4)}"
    tmux("new-session", "-d", "-s", other)
    try:
        t = Term(server, panes[1])
        t.ready()
        tmux("break-pane", "-d", "-s", panes[1], "-t", f"={other}:")
        assert t.close_code() == 1000
        assert {"t": "exit", "reason": "pane moved"} in t.texts
        assert wait_for(lambda: not own_sessions(group=name))
    finally:
        tmux("kill-session", "-t", f"={other}", check=False)


def test_session_dies_with_its_client(tsession):
    """destroy-unattached: if the backend dies (control client's stdin closes), the panescope-* session goes."""
    import asyncio
    name, panes, _ = tsession
    before = user_view(name)

    async def go() -> str:
        b = tb.TermBridge(int(panes[1].lstrip("%")), 80, 24)
        await b.open()
        b.proc.stdin.close()            # no kill-session: only the client goes away
        await asyncio.wait_for(b.proc.wait(), 5)
        tb._ACTIVE.discard(b)
        b._closed = True
        return b.session

    sess = asyncio.run(go())
    assert wait_for(lambda: sess not in tmux("list-sessions", "-F", "#{session_name}").split())
    assert user_view(name) == before


def test_exit_when_pane_killed(server, tsession, monkeypatch):
    from panescope.routers import term as term_router
    monkeypatch.setattr(term_router, "WATCH_INTERVAL", 0.2)
    name, panes, _ = tsession
    t = Term(server, panes[1])
    t.ready()
    tmux("kill-pane", "-t", panes[1])
    code = t.close_code()
    assert code == 1000
    assert {"t": "exit", "reason": "pane gone"} in t.texts
    assert wait_for(lambda: not own_sessions(group=name))


def test_unknown_pane_4404(server):
    for n in ("999999", "abc"):
        t = Term(server, n)
        assert t.close_code() == 4404


def test_own_session_target_4403(server):
    name = f"panescope-{secrets.token_hex(6)}"  # a pane that lives only in a panescope-* session
    tmux("new-session", "-d", "-s", name)
    try:
        pane = tmux("display-message", "-p", "-t", f"={name}:", "#{pane_id}")
        assert pane.startswith("%")
        t = Term(server, pane)
        assert t.close_code() == 4403
    finally:
        tmux("kill-session", "-t", f"={name}", check=False)


def test_max_concurrent(server, tsession, monkeypatch):
    monkeypatch.setattr(tb, "MAX_TERMINALS", 2)
    name, panes, _ = tsession
    a, b = Term(server, panes[0]), Term(server, panes[1])
    try:
        a.ready()
        b.ready()
        c = Term(server, panes[2])
        assert c.close_code() == 4403
    finally:
        a.close()
        b.close()
    assert wait_for(lambda: tb.active_count() == 0)
    d = Term(server, panes[2])  # slot is free again
    d.ready()
    d.close()


def test_rejects_bad_auth_at_handshake(server, tsession):
    _, panes, _ = tsession
    for headers, origin in [({}, ORIGIN), ({"X-Panescope-Secret": "nope"}, ORIGIN),
                            ({"X-Panescope-Secret": SECRET}, "https://evil.example")]:
        with pytest.raises(InvalidStatus) as exc:
            Term(server, panes[0], headers=headers, origin=origin)
        assert exc.value.response.status_code == 403
    assert not own_sessions(group=tsession[0])


def _state(monkeypatch, tmp_path, name: str, owner: bool) -> str:
    """Point this process at its own state dir (so its own tag); ``owner``: it held data before the tag."""
    home = tmp_path / name
    (home / "panescope").mkdir(parents=True)
    if owner:
        (home / "panescope" / "recorder.sqlite").write_text("")
    monkeypatch.setenv("XDG_STATE_HOME", str(home))
    return tb.instance_tag()


@pytest.mark.parametrize("owner", [False, True])
def test_gc_on_start(private_tmux, monkeypatch, tmp_path, owner):
    """Start kills its own stale sessions; another instance's are kept; the names from before the tag only
    by the instance that owns them."""
    from fastapi.testclient import TestClient
    other = _state(monkeypatch, tmp_path, "other", False)
    tag = _state(monkeypatch, tmp_path, "me", owner)
    assert tag != other
    stale = f"panescope-{tag}-{secrets.token_hex(6)}"
    theirs = f"panescope-{other}-{secrets.token_hex(6)}"
    legacy = f"panescope-{secrets.token_hex(6)}"
    keep = f"pstest-term-{secrets.token_hex(4)}"
    tmux("new-session", "-d", "-s", keep)
    for s in (stale, theirs, legacy):
        tmux("new-session", "-d", "-t", keep, "-s", s)
    try:
        with TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))):
            pass  # lifespan startup ran
        names = tmux("list-sessions", "-F", "#{session_name}").split()
        assert stale not in names and keep in names and theirs in names
        assert (legacy in names) is not owner
        assert (tmp_path / "me" / "panescope" / tb.LEGACY_FILE).read_text() == ("owner\n" if owner else "none\n")
    finally:
        for s in (stale, theirs, legacy, keep):
            tmux("kill-session", "-t", f"={s}", check=False)


@pytest.fixture
def private_tmux(monkeypatch):
    sock = f"pstest-term-{secrets.token_hex(4)}"
    monkeypatch.setattr(tb, "TMUX", (cli.TMUX_BIN, "-L", sock))
    try:
        yield sock
    finally:
        subprocess.run([cli.TMUX_BIN, "-L", sock, "kill-server"], capture_output=True, env=tb._child_env())
        try:
            os.unlink(os.path.join(os.environ["TMUX_TMPDIR"], f"tmux-{os.getuid()}", sock))
        except OSError:
            pass


def test_browser_never_sizes_even_alone(server, private_tmux):
    """No normal client left -> the window keeps its size; tty client back -> its size, pushed to the browser."""
    name, panes = make_session()
    tty = TtyClient(name, 200, 50)
    win = tmux("display-message", "-p", "-t", panes[0], "#{window_id}")
    try:
        assert wait_for(lambda: window_size(name, win) == "200x49")
        t = Term(server, panes[0], 120, 40)
        try:
            t.ready()
            t.pump(0.3)
            assert window_size(name, win) == "200x49"
            tty.keys(b"\x02d")
            assert wait_for(lambda: not [c for c in tmux("list-clients", "-F", "#{client_control_mode}").split()
                                         if c == "0"])
            t.resize(100, 30)
            t.pump(0.5)
            assert window_size(name, win) == "200x49"  # the browser alone still sizes nothing
            tty.close()
            tty = TtyClient(name, 180, 45)
            assert wait_for(lambda: window_size(name, win) == "180x44"), window_size(name, win)
            assert wait_for(lambda: (t.pump(0.1), t.sizes())[1] and t.sizes()[-1] == pane_size(panes[0])), t.texts
        finally:
            t.close()
    finally:
        tty.close()


# ------------------------------------------------- explicit window size (the user's choice)
def _win_of(pane: str) -> str:
    return tmux("display-message", "-p", "-t", pane, "#{window_id}")


def _win(pane: str) -> str:
    return tmux("display-message", "-p", "-t", pane,
                "#{window_width}x#{window_height} #{window-size} [#{" + tb.pin_opt() + "}]")


def _set_size(t: Term, cols, rows) -> dict:
    t.ws.send(json.dumps({"t": "set_size", "cols": cols, "rows": rows}))
    assert wait_for(lambda: (t.pump(0.1), [m for m in t.texts if m.get("t") in ("pinned", "error")])[1]), t.texts
    return [m for m in t.texts if m.get("t") in ("pinned", "error")][-1]


def test_set_size_pins_window_and_restores_on_close(server, tsession):
    """set_size resizes the window for everyone (explicit choice); closing gives it back."""
    name, panes, tty = tsession
    assert _win(panes[1]) == "200x49 latest []"
    t = Term(server, panes[1])
    try:
        t.ready()
        assert _set_size(t, 100, 30) == {"t": "pinned", "cols": 100, "rows": 30}
        assert wait_for(lambda: _win(panes[1]) == "100x30 manual [-]"), _win(panes[1])
        # the browser follows the pane's new size
        assert wait_for(lambda: (t.pump(0.1), t.sizes())[1] and t.sizes()[-1] == pane_size(panes[1])), t.texts
        tty.resize(180, 45)  # the tty client no longer sizes the pinned window
        time.sleep(0.4)
        assert _win(panes[1]) == "100x30 manual [-]"
    finally:
        t.close()
    assert wait_for(lambda: _win(panes[1]) == "180x44 latest []"), _win(panes[1])


def test_auto_size_releases_and_clamps(server, tsession):
    name, panes, _ = tsession
    t = Term(server, panes[0])
    try:
        t.ready()
        assert _set_size(t, 5, 9999) == {"t": "pinned", "cols": 20, "rows": 200}  # clamped
        assert wait_for(lambda: _win(panes[0]).startswith("20x200 manual"))
        t.ws.send(json.dumps({"t": "auto_size"}))
        assert wait_for(lambda: (t.pump(0.1), t.texts[-1:] == [{"t": "pinned", "cols": None, "rows": None}])[1]), t.texts
        assert wait_for(lambda: _win(panes[0]) == "200x49 latest []"), _win(panes[0])
    finally:
        t.close()


def test_two_terminals_share_a_pin(server, tsession):
    """The window reverts only when the last terminal holding it lets go."""
    name, panes, _ = tsession
    a, b = Term(server, panes[0]), Term(server, panes[1])  # same window
    try:
        a.ready(); b.ready()
        _set_size(a, 120, 40)
        _set_size(b, 90, 30)
        assert wait_for(lambda: _win(panes[0]).startswith("90x30 manual"))
        a.close()
        time.sleep(0.5)
        assert _win(panes[0]).startswith("90x30 manual")
    finally:
        a.close()
        b.close()
    assert wait_for(lambda: _win(panes[0]) == "200x49 latest []"), _win(panes[0])


def test_previous_local_window_size_restored(server, tsession):
    """A window's own window-size comes back; a hidden window resizes when it is shown."""
    name, panes, tty = tsession
    w = _win_of(panes[2])
    tmux("set-option", "-w", "-t", w, "window-size", "largest")
    t = Term(server, panes[2])
    try:
        t.ready()
        _set_size(t, 80, 24)
        assert wait_for(lambda: _win(panes[2]) == "80x24 manual [largest]"), _win(panes[2])
    finally:
        t.close()
    assert wait_for(lambda: _win(panes[2]).endswith(" largest []")), _win(panes[2])
    tty.keys(b"\x02n")  # the tty client shows that window: tmux sizes it then
    assert wait_for(lambda: _win(panes[2]) == "200x49 largest []"), _win(panes[2])
    tty.keys(b"\x02p")


@pytest.mark.parametrize("legacy", [False, True])
def test_pinned_windows_restored_on_start(private_tmux, monkeypatch, tmp_path, legacy):
    """A backend that died while holding a size: the next start restores the window (its own mark, or the
    mark from before the tag when it owns those)."""
    from fastapi.testclient import TestClient
    _state(monkeypatch, tmp_path, "me", legacy)
    opt = tb.PIN_BASE if legacy else tb.pin_opt()
    keep = f"pstest-term-{secrets.token_hex(4)}"
    tmux("new-session", "-d", "-s", keep, "-x", "150", "-y", "40")
    w = tmux("display-message", "-p", "-t", f"={keep}:", "#{window_id}")
    tmux("set-option", "-w", "-t", w, opt, "-")
    tmux("resize-window", "-t", w, "-x", "60", "-y", "20")
    try:
        assert tmux("show-options", "-w", "-v", "-t", w, "window-size") == "manual"
        with TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))):
            pass  # lifespan startup ran
        assert tmux("show-options", "-w", "-v", "-t", w, "window-size") == ""
        assert tmux("show-options", "-w", "-v", "-t", w, opt, check=False) == ""
    finally:
        tmux("kill-session", "-t", f"={keep}", check=False)


def test_start_leaves_other_instances_pins(private_tmux, monkeypatch, tmp_path):
    """Another instance's pin, and the mark from before the tag when not the owner, stay on start."""
    from fastapi.testclient import TestClient
    _state(monkeypatch, tmp_path, "other", False)
    theirs = tb.pin_opt()
    _state(monkeypatch, tmp_path, "me", False)
    keep = f"pstest-term-{secrets.token_hex(4)}"
    tmux("new-session", "-d", "-s", keep, "-x", "150", "-y", "40")
    w = tmux("display-message", "-p", "-t", f"={keep}:", "#{window_id}")
    tmux("set-option", "-w", "-t", w, theirs, "largest")
    tmux("set-option", "-w", "-t", w, tb.PIN_BASE, "largest")
    tmux("resize-window", "-t", w, "-x", "60", "-y", "20")
    try:
        with TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))):
            pass
        assert tmux("show-options", "-w", "-v", "-t", w, "window-size") == "manual"
        assert tmux("show-options", "-w", "-v", "-t", w, theirs) == "largest"
        assert tmux("show-options", "-w", "-v", "-t", w, tb.PIN_BASE) == "largest"
    finally:
        tmux("kill-session", "-t", f"={keep}", check=False)


def test_two_instances_pin_one_window(private_tmux, monkeypatch, tmp_path):
    """Both pin the same window: the second copies the window's own value from the first's mark, and only
    the last to let go restores it, in either order."""
    import asyncio
    for first_out in ("a", "b"):
        keep = f"pstest-term-{secrets.token_hex(4)}"
        tmux("new-session", "-d", "-s", keep, "-x", "150", "-y", "40")
        w = tmux("display-message", "-p", "-t", f"={keep}:", "#{window_id}")
        pane = tmux("display-message", "-p", "-t", f"={keep}:", "#{pane_id}")
        tmux("set-option", "-w", "-t", w, "window-size", "largest")
        try:
            bridges = {}
            for name in ("a", "b"):
                _state(monkeypatch, tmp_path / first_out, name, False)
                b = tb.TermBridge(int(pane[1:]), 80, 24)
                tb._PINS.clear()   # each instance has its own process (and its own _PINS)
                asyncio.run(b.set_window_size(90, 30))
                bridges[name] = (b, tb.pin_opt())
            for name in ("a", "b"):
                assert tmux("show-options", "-w", "-v", "-t", w, bridges[name][1]) == "largest"
            order = ["a", "b"] if first_out == "a" else ["b", "a"]
            b, opt = bridges[order[0]]
            monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / first_out / order[0]))
            tb._PINS.clear(); tb._PINS[w] = {b}
            asyncio.run(b.release_size())
            assert tmux("show-options", "-w", "-v", "-t", w, "window-size") == "manual"   # the other holds it
            assert tmux("show-options", "-w", "-v", "-t", w, opt, check=False) == ""
            b, opt = bridges[order[1]]
            monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / first_out / order[1]))
            tb._PINS.clear(); tb._PINS[w] = {b}
            asyncio.run(b.release_size())
            assert tmux("show-options", "-w", "-v", "-t", w, "window-size") == "largest"
            assert tmux("show-options", "-w", "-v", "-t", w, opt, check=False) == ""
        finally:
            tb._PINS.clear()
            tmux("kill-session", "-t", f"={keep}", check=False)


def test_instance_tag_and_legacy_claim(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    assert tb.instance_tag(a) == tb.instance_tag(a) != tb.instance_tag(b)
    assert len(tb.instance_tag(a)) == 8
    (tmp_path / "link").symlink_to(a)
    a.mkdir()
    assert tb.instance_tag(tmp_path / "link") == tb.instance_tag(a)   # resolved
    assert tb.claim_legacy(b) is False and not b.joinpath(tb.LEGACY_FILE).read_text().startswith("owner")
    (b / "recorder.sqlite").write_text("")
    assert tb.claim_legacy(b) is False          # decided once: data written later does not make it the owner
    (a / "recorder.sqlite").write_text("")
    assert tb.claim_legacy(a) is True and tb.claim_legacy(a) is True
    (a / tb.LEGACY_FILE).write_text("garbage\n")
    assert tb.claim_legacy(a) is False


def test_bridge_child_env_drops_both_names_of_the_secret(monkeypatch):
    """The bridge's tmux clients (and so any pane a server they start runs) never get the secret, under
    its name or the name of versions before 0.1; TMUX/TMUX_PANE go too."""
    monkeypatch.setenv("PANESCOPE_SECRET", "s" * 40)
    monkeypatch.setenv("PANEL_SECRET", "o" * 40)
    monkeypatch.setenv("TMUX", "/tmp/x,1,2")
    env = tb._child_env()
    assert not {"PANESCOPE_SECRET", "PANEL_SECRET", "TMUX", "TMUX_PANE"} & env.keys()
