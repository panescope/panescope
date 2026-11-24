"""One server per state directory (``panescope/statelock.py``).

A second server on the same resolved state directory refuses to start with one line and leaves the first alone;
a crash leaves no stale lock and a restart starts again. Real uvicorn processes on a private tmux server
(``shared_tmux`` of test_two_instances.py), side ports on 127.0.0.1.
"""
from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import pytest

from panescope import config, statelock
from panescope.term import bridge as tb
from tests.conftest import SECRET
from tests.test_two_instances import BACKEND, shared_tmux, wait_for  # noqa: F401  (fixture)

pytestmark = pytest.mark.tmux


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# A server whose guard is never called, as if a framework release stopped calling ``router.lifespan``.
UNGUARDED = ("import sys, uvicorn; from panescope import statelock; statelock.guard = lambda router: None; "
             "sys.argv[0] = 'uvicorn'; uvicorn.main()")


class Server:
    def __init__(self, state_home: Path, sock: str, unguarded: bool = False) -> None:
        self.port = _port()
        env = {**os.environ, "PANESCOPE_TMUX_SOCKET": sock, "XDG_STATE_HOME": str(state_home)}
        launch = ["-c", UNGUARDED] if unguarded else ["-m", "uvicorn"]
        self.proc = subprocess.Popen(
            [sys.executable, *launch, "panescope.main:app", "--host", "127.0.0.1", "--port", str(self.port),
             "--log-level", "warning", "--timeout-graceful-shutdown", "5"],
            cwd=BACKEND, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def up(self) -> bool:
        try:
            return httpx.get(f"http://127.0.0.1:{self.port}/api/health", headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"},
                             timeout=1).status_code == 200
        except httpx.HTTPError:
            return False

    def stop(self, sig=signal.SIGTERM) -> None:
        if self.proc.poll() is None:
            self.proc.send_signal(sig)   # our own uvicorn process, never a tmux one
            try:
                self.proc.wait(15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


def test_second_server_on_one_state_dir_refuses_crash_and_restart_start(shared_tmux, tmp_path):
    sock, _ = shared_tmux
    home = tmp_path / "state"
    home.mkdir()
    first = Server(home, sock)
    servers = [first]
    try:
        assert wait_for(first.up, 20), "first did not start"
        second = Server(home, sock)
        servers.append(second)
        assert second.proc.wait(20) != 0
        err = second.proc.stderr.read()
        line = f"another Panescope server (pid {first.proc.pid}) uses the state directory {home / 'panescope'}"
        assert line in err and "Traceback" not in err, err
        assert first.up() and first.proc.poll() is None                      # the first is left alone

        first.stop(signal.SIGKILL)                                            # a crash: no clean release
        again = Server(home, sock)
        servers.append(again)
        assert wait_for(again.up, 20), "start after a crash refused: " + (again.proc.stderr.read()
                                                                        if again.proc.poll() is not None else "")
        again.stop()                                                          # a restart: stop, then start
        last = Server(home, sock)
        servers.append(last)
        assert wait_for(last.up, 20), "restart refused"
        assert (home / "panescope" / statelock.LOCK_FILE).read_text().strip() == str(last.proc.pid)
    finally:
        for s in servers:
            s.stop()


def test_other_state_dir_starts_beside(shared_tmux, tmp_path):
    sock, _ = shared_tmux
    a, b = Server(tmp_path / "a", sock), Server(tmp_path / "b", sock)
    try:
        assert wait_for(a.up, 20) and wait_for(b.up, 20)
    finally:
        a.stop()
        b.stop()


def test_in_process_holders_are_counted_and_another_process_is_refused(tmp_path):
    d = tmp_path / "s"
    p = statelock.acquire(d)
    assert statelock.acquire(d) == p                     # a second app in this process (tests) shares it
    probe = textwrap.dedent(f"""
        import sys
        from pathlib import Path
        from panescope import statelock
        try:
            statelock.acquire(Path({str(d)!r}))
        except statelock.StateDirInUse as e:
            print(e); sys.exit(7)
    """)

    def other() -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-c", probe], cwd=BACKEND, capture_output=True, text=True, timeout=30)
    r = other()
    assert r.returncode == 7 and f"(pid {os.getpid()})" in r.stdout
    statelock.release(p)
    assert other().returncode == 7                       # one holder left
    statelock.release(p)
    assert other().returncode == 0                       # all released


def test_unusable_state_dir_is_one_plain_line(tmp_path):
    f = tmp_path / "a-file"
    f.write_text("x")
    with pytest.raises(statelock.StateDirUnusable) as e:
        statelock.acquire(f / "state")
    assert str(e.value).startswith(f"refused: the state directory {f / 'state'} cannot be used (")
    assert "\n" not in str(e.value)


def test_server_on_an_unusable_state_dir_exits_with_one_line_and_no_traceback(shared_tmux, tmp_path):
    sock, _ = shared_tmux
    f = tmp_path / "a-file"
    f.write_text("x")
    s = Server(f, sock)                                  # XDG_STATE_HOME is a file: <file>/panescope cannot exist
    try:
        assert s.proc.wait(20) != 0
        err = s.proc.stderr.read()
        assert f"refused: the state directory {f / 'panescope'} cannot be used (Not a directory)" in err, err
        assert "Traceback" not in err, err
    finally:
        s.stop()


def test_lock_file_is_not_data_for_the_legacy_claim(tmp_path):
    d = tmp_path / "new"
    p = statelock.acquire(d)
    try:
        assert tb.claim_legacy(d) is False and (d / tb.LEGACY_FILE).read_text() == "none\n"
    finally:
        statelock.release(p)


def test_start_fails_loudly_when_the_guard_is_not_called(tmp_path, monkeypatch):
    """Should the framework stop calling ``router.lifespan``, no router may start without the lock."""
    import asyncio

    monkeypatch.setattr(config, "state_dir", lambda: tmp_path / "unguarded")
    router = statelock.held_router()

    async def enter():
        async with router.lifespan_context(None):
            pass

    with pytest.raises(RuntimeError, match="lock was not taken"):
        asyncio.run(enter())
    p = statelock.acquire()
    try:
        asyncio.run(enter())
    finally:
        statelock.release(p)


def test_unguarded_server_refuses_with_one_line_and_no_traceback(shared_tmux, tmp_path):
    """The fallback refusal (no guard called, so no lock taken) reads like every other refusal: one line."""
    sock, _ = shared_tmux
    s = Server(tmp_path / "state", sock, unguarded=True)
    try:
        assert s.proc.wait(20) == 3                       # uvicorn's exit code for a failed start
        err = s.proc.stderr.read()
        assert "refused: the state directory lock was not taken before the start" in err, err
        assert "Traceback" not in err, err
        assert sum("refused:" in ln for ln in err.splitlines()) == 1, err
    finally:
        s.stop()


def test_quiet_refusal_quiets_the_start_only():
    """A lock error after the start completed passes through as Starlette shows it: shutdown.failed with its
    traceback, then raised. Before that, it is answered as a quiet startup.failed."""
    import asyncio
    from contextlib import asynccontextmanager

    from starlette.routing import Router

    def run(fail_at: str):
        @asynccontextmanager
        async def lifespan(_app):
            if fail_at == "startup":
                raise statelock.StateLockError("refused: at start")
            yield
            raise statelock.StateLockError("refused: at shutdown")

        app = statelock.QuietRefusal(Router(lifespan=lifespan))
        incoming = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]
        sent: list[dict] = []

        async def receive():
            return incoming.pop(0)

        async def send(m):
            sent.append(m)

        async def go():
            try:
                await app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, receive, send)
            except statelock.StateLockError as e:
                return e
        return asyncio.run(go()), sent

    raised, sent = run("startup")
    assert raised is None and sent == [{"type": "lifespan.startup.failed", "message": ""}]
    raised, sent = run("shutdown")
    assert isinstance(raised, statelock.StateLockError)
    assert [m["type"] for m in sent] == ["lifespan.startup.complete", "lifespan.shutdown.failed"]
    assert "refused: at shutdown" in sent[1]["message"] and "Traceback" in sent[1]["message"]
