"""P40 (3): open websockets of a revoked certificate are closed within 2 s.

A real TLS uvicorn on 127.0.0.1:<ephemeral> (never 0.0.0.0 or a LAN address), devices ``alice`` and
``bob`` from a temp CA (temp $HOME, the fixtures of test_tls_server.py). ``cert.revoke`` only
rewrites ``crl.pem``: no restart, no signal. Terminals use throwaway ``pstest-rv-*``
sessions on the private tmux server of conftest; the ``/code`` proxy talks to the fake
upstream of test_code.py on a unix socket.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import secrets
import socket
import ssl
import subprocess
import threading
import time

import pytest
import uvicorn
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.protocol import State
from websockets.sync.client import connect as ws_connect

from panescope import tls, tlsctx, wscap
from panescope.cli import cert
from panescope.config import Settings
from panescope.main import create_app
from panescope.revocation import Revocation, SocketWatcher
from panescope.security import GateMiddleware
from panescope.tmux import cli
from tests.conftest import ORIGIN, SECRET
from tests.test_code import Upstream, _manager, sock, systemctl  # noqa: F401  (fixtures)
from tests.test_security import ALICE_DN, PROXY, at_length, big_leaf, cert_headers, px  # noqa: F401
from tests.test_standalone_auth import ENDED, STANDALONE, _connect, _dated_ca, _request, sa  # noqa: F401
from tests.test_tls_server import _client, ca, home, pki, toml  # noqa: F401  (fixtures)

LIMIT = 2.0  # P40 (3)


class _Serve:
    """``app`` under uvicorn with the standalone TLS context and the P39 protocols."""

    def __init__(self, app, **plain):
        """``plain``: uvicorn's settings for a server without TLS, as behind a proxy."""
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        if not plain:
            http, ws = tls.protocol_classes()
            plain = {"http": http, "ws": ws, "ssl_context_factory": tlsctx.uvicorn_factory()}
        cfg = uvicorn.Config(app, lifespan="off", log_level="critical", **plain)
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self.sock]}, daemon=True)

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert self.thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        return self

    def __exit__(self, *exc):
        self.server.should_exit = True
        self.thread.join(10)
        self.sock.close()

    def ws(self, ctx, path):
        return ws_connect(f"wss://localhost:{self.port}{path}", ssl=ctx, origin=ORIGIN, open_timeout=5,
                          compression=None).__enter__()


@pytest.fixture
def two(sa):
    """sa plus a second device ``bob``."""
    bob = cert.new("bob", out=io.StringIO())
    return {**sa, "bob": bob["dir"]}


def _closed_within(w, limit: float) -> tuple[float, int | None]:
    """Read (and drop) messages until the server closes; (seconds, close code)."""
    t0 = time.monotonic()
    while time.monotonic() - t0 < limit + 3:
        try:
            w.recv(timeout=0.1)
        except TimeoutError:
            continue
        except ConnectionClosed as e:
            return time.monotonic() - t0, (e.rcvd.code if e.rcvd else None)
    return float("inf"), None


def _still_open(w, seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            w.recv(timeout=0.1)
        except TimeoutError:
            pass
        except ConnectionClosed:
            return False
    return w.protocol.state is State.OPEN


def _tmux(*args: str) -> str:
    r = subprocess.run([*cli.base_argv(), *args], capture_output=True, text=True, env=cli.child_env(), timeout=10)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


@pytest.fixture
def panes():
    """Two panes of a throwaway session on the private tmux server."""
    name = f"pstest-rv-{secrets.token_hex(4)}"
    _tmux("new-session", "-d", "-s", name, "-x", "100", "-y", "30")
    _tmux("split-window", "-h", "-t", f"={name}:")
    ids = _tmux("list-panes", "-s", "-t", f"={name}", "-F", "#{pane_id}").split()
    yield ids
    out = subprocess.run([*cli.base_argv(), "list-sessions", "-F", "#{session_name}\t#{session_group}"],
                         capture_output=True, text=True, env=cli.child_env(), timeout=10).stdout
    for line in out.splitlines():
        s, _, grp = line.partition("\t")
        if grp == name and s.startswith("panescope-"):
            subprocess.run([*cli.base_argv(), "kill-session", "-t", f"={s}"], env=cli.child_env(), timeout=10)
    subprocess.run([*cli.base_argv(), "kill-session", "-t", f"={name}"], env=cli.child_env(), timeout=10)


def _ready(w) -> dict:
    obj = json.loads(w.recv(timeout=5))
    assert obj["t"] == "ready", obj
    return obj


@pytest.mark.tmux
def test_revoke_closes_events_and_terminal_of_that_device_only(two, panes):
    alice, bob = _client(two, "device"), _client(two, "bob")
    alice12 = _client(two, "device", maximum_version=ssl.TLSVersion.TLSv1_2)
    with _Serve(create_app(STANDALONE)) as s:
        keep = _connect(s.port, alice)
        old12 = _connect(s.port, alice12)
        ev_a, ev_b = s.ws(alice, "/ws/events"), s.ws(bob, "/ws/events")
        n = panes[0].lstrip("%")
        term_a = s.ws(alice, f"/ws/term/{n}?cols=80&rows=24")
        term_b = s.ws(bob, f"/ws/term/{panes[1].lstrip('%')}?cols=80&rows=24")
        try:
            assert _request(keep)[0] == 200 and _request(old12)[0] == 200
            session12 = old12.session
            assert json.loads(ev_a.recv(timeout=5))["t"] == "snapshot"
            assert json.loads(ev_b.recv(timeout=5))["t"] == "snapshot"
            _ready(term_a), _ready(term_b)

            cert.revoke("alice", out=io.StringIO())  # crl.pem changes; no restart, no signal
            t_ev, code_ev = _closed_within(ev_a, LIMIT)
            t_term, code_term = _closed_within(term_a, LIMIT)
            assert t_ev <= LIMIT and code_ev == 1008
            assert t_term <= LIMIT and code_term == 1008

            assert _request(keep)[0] == 403  # the same keep-alive connection
            with _connect(s.port, alice12, session=session12) as resumed:  # TLS 1.2 session-ID resumption
                assert resumed.session_reused
                assert _request(resumed)[0] == 403
            with pytest.raises(InvalidStatus) as e:
                s.ws(alice, "/ws/events")
            assert e.value.response.status_code == 403

            assert _still_open(ev_b, 1.0) and _still_open(term_b, 0.1)
            term_b.send(b"echo rv-bob-ok\r")
            deadline, buf = time.monotonic() + 5, b""
            while b"rv-bob-ok" not in buf and time.monotonic() < deadline:
                try:
                    m = term_b.recv(timeout=0.2)
                except TimeoutError:
                    continue
                buf += m if isinstance(m, bytes) else b""
            assert b"rv-bob-ok" in buf  # bob's terminal still works
        finally:
            for w in (ev_a, ev_b, term_a, term_b):
                w.close()
            keep.close()
            old12.close()


def test_revoke_closes_code_proxy_websocket(two, sock, systemctl, tmp_path):  # noqa: F811
    up = Upstream(sock).start()
    try:
        app = create_app(STANDALONE)
        mgr = _manager(sock, systemctl, tmp_path)
        app.state.code_manager = mgr
        app.state.code_proxy.mgr = mgr
        with _Serve(app) as s:
            a = s.ws(_client(two, "device"), "/code/stable-x")
            b = s.ws(_client(two, "bob"), "/code/stable-x")
            try:
                a.send("hi"), b.send("hi")
                assert a.recv(timeout=5) == "HI" and b.recv(timeout=5) == "HI"
                assert mgr.connections == 2
                cert.revoke("alice", out=io.StringIO())
                t, code = _closed_within(a, LIMIT)
                assert t <= LIMIT and code == 1008
                deadline = time.monotonic() + 3
                while mgr.connections != 1:  # alice's upstream connection is released
                    assert time.monotonic() < deadline, mgr.connections
                    time.sleep(0.02)
                b.send("still")
                assert b.recv(timeout=5) == "STILL"
            finally:
                a.close()
                b.close()
    finally:
        up.stop()


# ------------------------------------------------------------------ ASGI level

def _ws_scope(leaf: str) -> dict:
    return {"type": "websocket", "path": "/ws/x", "client": ("127.0.0.1", 1),
            "headers": [(b"origin", ORIGIN.encode())],
            "extensions": {"tls": {"client_cert_chain": [leaf], "client_cert_error": None}}}


def test_no_frame_reaches_the_app_after_revoke(sa):
    """A frame queued after the revoke is replaced by a disconnect; the app's sends raise."""
    leaf = (sa["device"] / "cert.pem").read_text()
    got: list = []
    sent: list = []

    async def go():
        inbox: asyncio.Queue = asyncio.Queue()
        await inbox.put({"type": "websocket.connect"})
        accepted = asyncio.Event()

        async def app(scope, receive, send):
            await receive()
            await send({"type": "websocket.accept"})
            accepted.set()
            while True:
                m = await receive()
                got.append(m)
                if m["type"] == "websocket.disconnect":
                    break
            with pytest.raises(OSError):
                await send({"type": "websocket.send", "text": "after"})

        async def send(msg):
            sent.append(msg)
            if msg["type"] == "websocket.close":  # a frame already in flight, then uvicorn's disconnect
                await inbox.put({"type": "websocket.receive", "text": "typed after revoke"})
                await inbox.put({"type": "websocket.disconnect", "code": msg["code"]})

        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config())
        task = asyncio.create_task(mw(_ws_scope(leaf), inbox.get, send))
        await accepted.wait()
        await inbox.put({"type": "websocket.receive", "text": "before"})
        await asyncio.sleep(0.05)
        cert.revoke("alice", out=io.StringIO())
        await asyncio.wait_for(task, 3)
        assert len(mw._watcher) == 0

    asyncio.run(go())
    assert got[0] == {"type": "websocket.receive", "text": "before"}
    assert [m["type"] for m in got[1:]] == ["websocket.disconnect"]
    assert sent == [{"type": "websocket.accept"}, {"type": "websocket.close", "code": 1008}]


def test_app_that_ignores_the_close_is_cancelled(sa, monkeypatch, caplog):
    monkeypatch.setattr(SocketWatcher, "GRACE", 0.3)
    leaf = (sa["device"] / "cert.pem").read_text()
    sent: list = []

    async def go():
        cleaned = asyncio.Event()

        async def app(scope, receive, send):
            await send({"type": "websocket.accept"})
            try:
                await asyncio.Event().wait()  # never reads, never sends
            finally:
                cleaned.set()

        async def receive():
            return {"type": "websocket.connect"}

        async def send(msg):
            sent.append(msg)

        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config())
        task = asyncio.create_task(mw(_ws_scope(leaf), receive, send))
        await asyncio.sleep(0.05)
        cert.revoke("alice", out=io.StringIO())
        await asyncio.wait_for(task, 3)  # returns normally: our cancel is not the server's
        assert cleaned.is_set() and not task.cancelled()
        assert task.cancelling() == 0

    with caplog.at_level("INFO"):
        asyncio.run(go())
    assert sent[-1] == {"type": "websocket.close", "code": 1008}
    assert any("ws.revoked" in r.getMessage() and r.name == "panescope.audit" for r in caplog.records)


def test_a_ca_that_ends_closes_the_open_websocket(sa, monkeypatch):
    """Only the clock moves, as for a list that runs out: the periodic full check closes it."""
    monkeypatch.setattr(SocketWatcher, "INTERVAL", 0.05)
    monkeypatch.setattr(SocketWatcher, "RECHECK", 0.1)
    (sa["ca"] / "ca.crt").write_bytes(_dated_ca(-1, 10))
    leaf = (sa["device"] / "cert.pem").read_text()
    clock = [dt.datetime.now(dt.timezone.utc)]
    sent: list = []

    async def go():
        inbox: asyncio.Queue = asyncio.Queue()

        async def app(scope, receive, send):
            await send({"type": "websocket.accept"})
            while (await receive())["type"] != "websocket.disconnect":
                pass

        async def send(msg):
            sent.append(msg["type"])
            if msg["type"] == "websocket.close":
                await inbox.put({"type": "websocket.disconnect", "code": msg["code"]})

        rev = Revocation(sa["ca"] / "crl.pem", sa["ca"] / "ca.crt", now=lambda: clock[0])
        task = asyncio.create_task(GateMiddleware(app, STANDALONE, revocation=rev)(_ws_scope(leaf), inbox.get, send))
        await asyncio.sleep(0.4)
        assert sent == ["websocket.accept"]  # several full checks went by with the CA in date
        clock[0] += dt.timedelta(days=11)
        await asyncio.wait_for(task, 3)

    asyncio.run(go())
    assert sent == ["websocket.accept", "websocket.close"]


def test_an_ended_ca_closes_the_websocket_of_a_real_server(sa):
    with _Serve(create_app(STANDALONE)) as s:
        w = s.ws(_client(sa, "device"), "/ws/events")
        try:
            assert json.loads(w.recv(timeout=5))["t"] == "snapshot"
            (sa["ca"] / "ca.crt").write_bytes(_dated_ca(*ENDED))
            t, code = _closed_within(w, LIMIT)
            assert t <= LIMIT and code == 1008
        finally:
            w.close()


def test_server_cancel_still_propagates(sa):
    leaf = (sa["device"] / "cert.pem").read_text()

    async def go():
        async def app(scope, receive, send):
            await send({"type": "websocket.accept"})
            await asyncio.Event().wait()

        async def receive():
            return {"type": "websocket.connect"}

        async def send(msg):
            pass

        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config())
        task = asyncio.create_task(mw(_ws_scope(leaf), receive, send))
        await asyncio.sleep(0.05)
        assert len(mw._watcher) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(mw._watcher) == 0

    asyncio.run(go())


def test_watcher_task_ends_with_the_last_socket(sa, monkeypatch):
    monkeypatch.setattr(SocketWatcher, "INTERVAL", 0.05)
    leaf = (sa["device"] / "cert.pem").read_text()

    async def go():
        release = asyncio.Event()

        async def app(scope, receive, send):
            await send({"type": "websocket.accept"})
            await release.wait()

        async def receive():
            return {"type": "websocket.connect"}

        async def send(msg):
            pass

        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config())
        task = asyncio.create_task(mw(_ws_scope(leaf), receive, send))
        await asyncio.sleep(0.1)
        watcher = mw._watcher._tasks[asyncio.get_running_loop()]
        assert not watcher.done()
        release.set()
        await task
        await asyncio.wait_for(watcher, 1)
        assert mw._watcher._tasks == {}

    asyncio.run(go())


def test_proxy_mode_has_no_watcher_and_passes_receive_send_through():
    seen: dict = {}

    async def app(scope, receive, send):
        seen["receive"], seen["send"] = receive, send
        await send({"type": "websocket.accept"})

    async def receive():
        return {"type": "websocket.connect"}

    async def send(msg):
        pass

    mw = GateMiddleware(app, Settings(secret=SECRET, allowed_origin=ORIGIN))
    assert mw._watcher is None
    scope = {"type": "websocket", "path": "/ws/x", "client": ("127.0.0.1", 1),
             "headers": [(b"x-panescope-secret", SECRET.encode()), (b"origin", ORIGIN.encode()),
                         (b"x-auth-email", b"op@example.test")]}
    asyncio.run(mw(scope, receive, send))
    assert seen == {"receive": receive, "send": send}


def test_close_that_cannot_be_sent_cancels_at_once(sa, monkeypatch):
    """A peer that stops reading blocks uvicorn's send: the app is cancelled after CLOSE_TIMEOUT."""
    monkeypatch.setattr(SocketWatcher, "CLOSE_TIMEOUT", 0.2)
    leaf = (sa["device"] / "cert.pem").read_text()

    async def go():
        async def app(scope, receive, send):
            await send({"type": "websocket.accept"})
            await asyncio.Event().wait()

        async def receive():
            return {"type": "websocket.connect"}

        async def send(msg):
            if msg["type"] == "websocket.close":
                await asyncio.Event().wait()  # not writable, forever

        mw = GateMiddleware(app, STANDALONE, revocation=Revocation.from_config())
        task = asyncio.create_task(mw(_ws_scope(leaf), receive, send))
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        cert.revoke("alice", out=io.StringIO())
        await asyncio.wait_for(task, 3)
        assert time.monotonic() - t0 < LIMIT

    asyncio.run(go())


# ------------------------------------------------------------------ behind a proxy (X-Auth-Cert)

def _proxied(s, headers: dict, path: str):
    """A websocket as the reverse proxy opens it: plain, on loopback, with its headers."""
    h = {k: v for k, v in headers.items() if k != "Origin"}
    return ws_connect(f"ws://127.0.0.1:{s.port}{path}", origin=ORIGIN, additional_headers=h, open_timeout=5,
                      compression=None).__enter__()


@pytest.mark.tmux
def test_behind_a_proxy_a_revoke_closes_the_terminals_of_that_certificate_only(px, panes):  # noqa: F811
    bob = (cert.new("bob", out=io.StringIO())["dir"] / "cert.pem").read_text()
    mine = cert_headers(px["alice"])
    logins = {"alice": mine, "alice and email": cert_headers(px["alice"], email="op@example.test"),
              "bob": cert_headers(bob, "CN=bob,O=panescope"),
              "email": cert_headers(None, None, email="op@example.test")}
    with _Serve(create_app(PROXY), ws="auto") as s:
        terms = {}
        try:
            for i, (who, h) in enumerate(logins.items()):
                terms[who] = _proxied(s, h, f"/ws/term/{panes[i % 2].lstrip('%')}?cols=80&rows=24")
                _ready(terms[who])
            cert.revoke("alice", out=io.StringIO())  # crl.pem changes; no restart, no signal
            for who in ("alice", "alice and email"):
                t, code = _closed_within(terms[who], LIMIT)
                assert t <= LIMIT and code == 1008, who
            with pytest.raises(InvalidStatus) as e:
                _proxied(s, mine, "/ws/events")
            assert e.value.response.status_code == 403
            assert _still_open(terms["bob"], 1.0) and _still_open(terms["email"], 0.1)
        finally:
            for w in terms.values():
                w.close()


@pytest.mark.parametrize("breakage", ["no list", "CA ended"])
def test_behind_a_proxy_a_list_that_breaks_closes_certificates_and_no_email(px, breakage):  # noqa: F811
    with _Serve(create_app(PROXY), ws="auto") as s:
        a = _proxied(s, cert_headers(px["alice"]), "/ws/echo")
        g = _proxied(s, cert_headers(None, None, email="op@example.test"), "/ws/echo")
        try:
            if breakage == "no list":
                (px["ca"] / "crl.pem").unlink()
            else:
                (px["ca"] / "ca.crt").write_bytes(_dated_ca(*ENDED))
            t, code = _closed_within(a, LIMIT)
            assert t <= LIMIT and code == 1008
            g.send("still")
            assert g.recv(timeout=5) == "still"
        finally:
            a.close()
            g.close()


@pytest.mark.parametrize("ws", ["auto", *(c for c in (wscap.CAPPED_SANSIO, wscap.CAPPED_WSPROTO) if c)],
                         ids=lambda c: c if isinstance(c, str) else c.__name__)
@pytest.mark.parametrize("http", ["httptools", "h11"])
def test_a_real_server_opens_a_websocket_with_a_large_certificate(px, http, ws):  # noqa: F811
    """RSA-4096 with many names, and the same encoded up to the gate's limit: no library in front of
    the gate refuses a header the gate would read."""
    from panescope.security import MAX_CERT_HEADER
    pem = big_leaf(px)
    full = at_length(pem, MAX_CERT_HEADER)
    assert len(full) >= MAX_CERT_HEADER - 1
    with _Serve(create_app(PROXY), http=http, ws=ws) as s:
        for h in (cert_headers(pem), {**cert_headers(None), "X-Auth-Cert": full}):
            w = _proxied(s, h, "/ws/echo")
            w.send("ping")
            assert w.recv(timeout=5) == "ping"
            w.close()


def test_behind_a_proxy_an_email_alone_is_not_registered(px):  # noqa: F811
    seen: list = []

    async def app(scope, receive, send):
        seen.append((len(mw._watcher), scope["state"]["identity"]))

    async def nothing(*a):
        return {"type": "websocket.connect"}

    mw = GateMiddleware(app, PROXY)
    for h in (cert_headers(None, None, email="op@example.test"), cert_headers(px["alice"]),
              cert_headers(px["alice"], ALICE_DN, email="op@example.test")):
        scope = {"type": "websocket", "path": "/ws/x", "client": ("127.0.0.1", 1),
                 "headers": [(k.lower().encode(), v.encode()) for k, v in h.items()]}
        asyncio.run(mw(scope, nothing, nothing))
    assert seen == [(0, "op@example.test"), (1, "cert:alice"), (1, "op@example.test")]
