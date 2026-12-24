"""A revoke, or the end of a Google session, cuts HTTP responses in flight in standalone mode.

As P40 (3) does for websockets: a download being sent, a proxied ``/code`` response being sent
and one whose upstream has not answered yet stop within about 2 s. The cut ends the task serving
the response: started responses are left unfinished (the server drops the connection), others
get a 403. A response that completed is never touched. Proxy mode has no watcher.

ASGI-level tests drive ``GateMiddleware`` with fake scopes; the real-TLS tests run uvicorn on
127.0.0.1:<ephemeral> (the ``_Serve`` of test_revoke_ws.py) with devices ``alice`` and ``bob``.
"""
from __future__ import annotations

import asyncio
import io
import os
import socket
import threading
import time

import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, StreamingResponse
from starlette.routing import Route

from panescope import oidc
from panescope.cli import cert
from panescope.code.proxy import CodeProxy
from panescope.config import Settings
from panescope.main import create_app
from panescope.revocation import Revocation, SocketWatcher
from panescope.security import GateMiddleware
from tests.conftest import ORIGIN, SECRET
from tests.test_code import _manager, sock, systemctl  # noqa: F401  (fixtures)
from tests.test_google_login import ALICE, CLIENT_ID, CLIENT_SECRET, FakeGoogle
from tests.test_revoke_ws import _Serve, two  # noqa: F401  (fixture)
from tests.test_security import PROXY, cert_headers, px  # noqa: F401
from tests.test_standalone_auth import STANDALONE, _connect, sa  # noqa: F401
from tests.test_tls_server import _client, ca, home, pki, toml  # noqa: F401  (fixtures)

LIMIT = 2.5  # an HTTP cut: the sweep runs every 0.5 s, then what is buffered on the way
CHUNK = 16 * 1024


# ------------------------------------------------------------------ a slow /code upstream

class SlowUpstream:
    """The VS Code server's place on a unix socket: ``/code/slow`` streams forever,
    ``/code/stall`` never answers; each notes when the proxy drops its connection."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.released: list[str] = []
        self.ending = False  # ends the streams (the proxy keeps reading for a client that left)

        async def slow(request: Request):
            async def gen():
                try:
                    while not self.ending:
                        yield b"s" * CHUNK
                        await asyncio.sleep(0.02)
                finally:
                    self.released.append("slow")
            return StreamingResponse(gen(), media_type="application/octet-stream")

        async def stall(request: Request):
            while not await request.is_disconnected():
                await asyncio.sleep(0.05)
            self.released.append("stall")

        app = Starlette(routes=[Route("/code/slow", slow), Route("/code/stall", stall)])
        self.server = uvicorn.Server(uvicorn.Config(app, uds=path, log_level="critical", lifespan="off",
                                                    timeout_graceful_shutdown=2))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> "SlowUpstream":
        self.thread.start()
        deadline = time.time() + 10
        while not os.path.exists(self.path):
            assert time.time() < deadline, "slow upstream did not start"
            time.sleep(0.02)
        return self

    def __exit__(self, *exc) -> None:
        self.ending = True
        self.server.should_exit = True
        self.thread.join(5)


# ------------------------------------------------------------------ ASGI level

def _http_scope(path: str, leaf: str | None = None, headers=()) -> dict:
    chain = [leaf] if leaf else []
    return {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": b"",
            "client": ("127.0.0.1", 1), "headers": [(b"host", b"localhost"), *headers],
            "extensions": {"tls": {"client_cert_chain": chain, "client_cert_error": None}}}


class _Peer:
    """The server side of one request: ``receive`` gives the request then blocks (the client
    stays connected); ``send`` records each message with the time it went out, and blocks for
    good after ``block_after`` body messages (a client that stopped reading)."""

    def __init__(self, block_after: int | None = None) -> None:
        self.sent: list[tuple[float, dict]] = []
        self._first = True
        self._block_after = block_after

    async def receive(self):
        if self._first:
            self._first = False
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()

    async def send(self, msg):
        self.sent.append((time.monotonic(), msg))
        bodies = sum(1 for _, m in self.sent if m["type"] == "http.response.body")
        if self._block_after is not None and bodies >= self._block_after:
            await asyncio.Event().wait()

    def types(self) -> list[str]:
        return [m["type"] for _, m in self.sent]

    def status(self) -> int | None:
        return next((m["status"] for _, m in self.sent if m["type"] == "http.response.start"), None)

    def completed(self) -> bool:
        return any(m["type"] == "http.response.body" and not m.get("more_body", False) for _, m in self.sent)


async def _cut(mw, scope, peer, end, caplog=None) -> float:
    """Run one request, call ``end`` once it streams (or stalls); seconds until the task ends."""
    task = asyncio.create_task(mw(scope, peer.receive, peer.send))
    await asyncio.sleep(0.3)
    assert not task.done()
    t0 = time.monotonic()
    await end()
    await asyncio.wait_for(task, LIMIT + 2)
    assert task.cancelling() == 0 and not task.cancelled()
    return time.monotonic() - t0


def test_revoke_cuts_a_file_download_mid_body(sa, tmp_path):
    big = tmp_path / "big.bin"
    with open(big, "wb") as f:
        f.truncate(64 * 1024 * 1024)
    leaf = (sa["device"] / "cert.pem").read_text()

    async def app(scope, receive, send):
        await FileResponse(big)(scope, receive, send)

    async def go():
        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config())
        peer = _Peer(block_after=3)  # the browser reads slowly: the third chunk waits on it

        async def revoke():
            cert.revoke("alice", out=io.StringIO())

        took = await _cut(mw, _http_scope("/api/files/download", leaf), peer, revoke)
        assert took <= LIMIT
        assert peer.status() == 200 and not peer.completed()  # left unfinished: a failed download
        assert len(mw._watcher) == 0

    asyncio.run(go())


def test_revoke_cuts_a_stalled_code_response_with_403(sa, sock, systemctl, tmp_path, caplog):  # noqa: F811
    leaf = (sa["device"] / "cert.pem").read_text()
    with SlowUpstream(sock) as up:
        proxy = CodeProxy(_manager(sock, systemctl, tmp_path))

        async def go():
            mw = GateMiddleware(proxy, STANDALONE, revocation=Revocation.from_config())
            peer = _Peer()

            async def revoke():
                assert peer.sent == []  # the upstream has not answered
                cert.revoke("alice", out=io.StringIO())

            took = await _cut(mw, _http_scope("/code/stall", leaf), peer, revoke)
            assert took <= LIMIT
            assert peer.status() == 403 and peer.completed()
            await proxy.close()

        with caplog.at_level("INFO"):
            asyncio.run(go())
        deadline = time.monotonic() + 3
        while "stall" not in up.released:  # the upstream request is dropped too
            assert time.monotonic() < deadline, up.released
            time.sleep(0.02)
    assert any(r.name == "panescope.audit" and "cert:alice http.revoked" in r.getMessage()
               and "/code/stall" in r.getMessage() for r in caplog.records)


def test_revoke_cuts_a_streaming_code_response(sa, sock, systemctl, tmp_path, monkeypatch):  # noqa: F811
    leaf = (sa["device"] / "cert.pem").read_text()
    cut_at: list[float] = []
    real_revoke = SocketWatcher._revoke

    def revoke_noted(self, s, why):  # the moment of the cut: no body may follow it
        cut_at.append(time.monotonic())
        real_revoke(self, s, why)

    monkeypatch.setattr(SocketWatcher, "_revoke", revoke_noted)
    with SlowUpstream(sock) as up:
        proxy = CodeProxy(_manager(sock, systemctl, tmp_path))

        async def go():
            mw = GateMiddleware(proxy, STANDALONE, revocation=Revocation.from_config())
            peer = _Peer()

            async def revoke():
                cert.revoke("alice", out=io.StringIO())

            took = await _cut(mw, _http_scope("/code/slow", leaf), peer, revoke)
            assert took <= LIMIT
            assert peer.status() == 200 and not peer.completed()
            assert cut_at and not [t for t, m in peer.sent if t > cut_at[0]]  # not one byte after the cut
            await proxy.close()

        asyncio.run(go())
        deadline = time.monotonic() + 3
        while "slow" not in up.released:
            assert time.monotonic() < deadline, up.released
            time.sleep(0.02)


def test_google_sign_out_cuts_the_sessions_response(sa):
    fake = FakeGoogle()
    g = oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList([ALICE]), fake.provider)
    cookie = (b"cookie", f"{oidc.SESSION_COOKIE}={g._new_session(ALICE)}".encode())

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            await send({"type": "http.response.body", "body": b"g" * CHUNK, "more_body": True})
            await asyncio.sleep(0.02)

    async def go():
        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config(), google=g)
        peer = _Peer()

        async def sign_out():
            out = _Peer()
            scope = {**_http_scope("/auth/logout", headers=[cookie, (b"origin", ORIGIN.encode())]),
                     "method": "POST"}
            await mw(scope, out.receive, out.send)
            assert out.status() == 200

        took = await _cut(mw, _http_scope("/api/files/download", headers=[cookie]), peer, sign_out)
        assert took <= LIMIT
        assert peer.status() == 200 and not peer.completed()

    asyncio.run(go())


def test_a_completed_response_is_released_and_never_cut(sa):
    """Short answers are registered only while they run; work after the response (a background
    task) is not cancelled by a later revoke."""
    leaf = (sa["device"] / "cert.pem").read_text()
    seen: dict = {}

    async def go():
        after = asyncio.Event()
        finished = asyncio.Event()

        async def app(scope, receive, send):
            seen["registered"] = len(mw._watcher)
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})
            seen["after_complete"] = len(mw._watcher)
            await after.wait()  # a background task's work
            finished.set()

        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config())
        peer = _Peer()
        task = asyncio.create_task(mw(_http_scope("/api/whoami", leaf), peer.receive, peer.send))
        await asyncio.sleep(0.05)
        cert.revoke("alice", out=io.StringIO())
        await asyncio.sleep(1.2)  # two sweeps
        assert not task.done()
        after.set()
        await asyncio.wait_for(task, 2)
        assert finished.is_set() and peer.status() == 200 and peer.completed()

    asyncio.run(go())
    assert seen == {"registered": 1, "after_complete": 0}


def test_proxy_mode_http_passes_through_without_a_watcher():
    seen: dict = {}

    async def app(scope, receive, send):
        seen["receive"], seen["send"] = receive, send
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.request", "body": b""}

    async def send(msg):
        pass

    mw = GateMiddleware(app, Settings(secret=SECRET, allowed_origin=ORIGIN))
    assert mw._watcher is None
    scope = {"type": "http", "method": "GET", "path": "/api/whoami", "client": ("127.0.0.1", 1),
             "headers": [(b"x-panescope-secret", SECRET.encode()), (b"x-auth-email", b"op@example.test")]}
    asyncio.run(mw(scope, receive, send))
    assert seen == {"receive": receive, "send": send}


# ------------------------------------------------------------------ real TLS uvicorn

def _get(s, path: str) -> None:
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())


def _read_until_closed(s, since: float, limit: float, until: bytes | None = None) -> tuple[float, bytes]:
    """Read until the server closes (or ``until`` arrives); (seconds from ``since``, everything read)."""
    s.settimeout(0.1)
    buf = b""
    while time.monotonic() - since < limit + 3:
        try:
            chunk = s.recv(65536)
        except (TimeoutError, socket.timeout):
            continue
        except OSError:
            break
        if not chunk:
            break
        buf += chunk
        if until is not None and buf.endswith(until):
            break
    else:
        return float("inf"), buf
    return time.monotonic() - since, buf


def _read_some(s, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = s.recv(65536)
        assert chunk, "closed early"
        buf += chunk
    return buf


def test_real_tls_revoke_cuts_download_and_code_responses_of_that_device_only(
        two, sock, systemctl, tmp_path, monkeypatch):  # noqa: F811
    root = tmp_path / "root"
    root.mkdir()
    size = 256 * 1024 * 1024
    with open(root / "big.bin", "wb") as f:
        f.truncate(size)
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    alice, bob = _client(two, "device"), _client(two, "bob")
    with SlowUpstream(sock) as up:
        app = create_app(STANDALONE)
        mgr = _manager(sock, systemctl, tmp_path)
        app.state.code_manager = mgr
        app.state.code_proxy.mgr = mgr
        with _Serve(app) as s:
            dl = _connect(s.port, alice)
            slow = _connect(s.port, alice)
            stall = _connect(s.port, alice)
            other = _connect(s.port, bob)
            try:
                _get(dl, "/api/files/download?path=big.bin")
                _get(slow, "/code/slow")
                _get(stall, "/code/stall")
                _get(other, "/code/slow")
                head = _read_some(dl, 1024)  # then not read: the server's sends wait on this client
                assert head.startswith(b"HTTP/1.1 200"), head[:80]
                assert _read_some(slow, 1024).startswith(b"HTTP/1.1 200")
                assert _read_some(other, 1024).startswith(b"HTTP/1.1 200")
                time.sleep(0.5)

                t0 = time.monotonic()
                cert.revoke("alice", out=io.StringIO())  # crl.pem changes; no restart, no signal
                t_dl, got = _read_until_closed(dl, t0, LIMIT)
                t_slow, body = _read_until_closed(slow, t0, LIMIT)
                t_stall, answer = _read_until_closed(stall, t0, LIMIT, until=b'{"detail": "forbidden"}')
                assert t_dl <= LIMIT and len(head) + len(got) < size
                assert t_slow <= LIMIT and not body.endswith(b"0\r\n\r\n")  # no last chunk: unfinished
                assert t_stall <= LIMIT and answer.startswith(b"HTTP/1.1 403"), answer[:80]

                other.settimeout(2)
                assert len(_read_some(other, 256 * 1024)) >= 256 * 1024  # bob's response still flows
            finally:
                up.ending = True
                for c in (dl, slow, stall, other):
                    c.close()


# ------------------------------------------------------------------ behind a proxy (X-Auth-Cert)

def test_behind_a_proxy_a_revoke_cuts_download_and_code_responses_of_that_certificate_only(
        px, sock, systemctl, tmp_path, monkeypatch):  # noqa: F811
    root = tmp_path / "root"
    root.mkdir()
    size = 256 * 1024 * 1024
    with open(root / "big.bin", "wb") as f:
        f.truncate(size)
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    alice = cert_headers(px["alice"])
    email = cert_headers(None, None, email="op@example.test")

    def get(s, path: str, headers: dict):
        c = socket.create_connection(("127.0.0.1", s.port), timeout=5)
        lines = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
        c.sendall(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n{lines}\r\n".encode())
        return c

    with SlowUpstream(sock) as up:
        app = create_app(PROXY)
        mgr = _manager(sock, systemctl, tmp_path)
        app.state.code_manager = mgr
        app.state.code_proxy.mgr = mgr
        with _Serve(app, ws="auto") as s:
            conns = [get(s, "/api/files/download?path=big.bin", alice), get(s, "/code/slow", alice),
                     get(s, "/code/stall", alice), get(s, "/code/slow", email)]
            dl, slow, stall, other = conns
            try:
                head = _read_some(dl, 1024)
                assert head.startswith(b"HTTP/1.1 200"), head[:80]
                assert _read_some(slow, 1024).startswith(b"HTTP/1.1 200")
                assert _read_some(other, 1024).startswith(b"HTTP/1.1 200")
                time.sleep(0.5)

                t0 = time.monotonic()
                cert.revoke("alice", out=io.StringIO())  # crl.pem changes; no restart, no signal
                t_dl, got = _read_until_closed(dl, t0, LIMIT)
                t_slow, body = _read_until_closed(slow, t0, LIMIT)
                t_stall, answer = _read_until_closed(stall, t0, LIMIT, until=b'{"detail": "forbidden"}')
                assert t_dl <= LIMIT and len(head) + len(got) < size
                assert t_slow <= LIMIT and not body.endswith(b"0\r\n\r\n")
                assert t_stall <= LIMIT and answer.startswith(b"HTTP/1.1 403"), answer[:80]

                other.settimeout(2)
                assert len(_read_some(other, 256 * 1024)) >= 256 * 1024  # the email's response still flows
            finally:
                up.ending = True
                for c in conns:
                    c.close()
