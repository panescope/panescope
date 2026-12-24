"""P37, P38, P40 (1-2), P42 cert part): standalone certificate auth and the bind rule.

* the middleware in ``standalone``: TLS scope required (P38 b), the leaf checked against the
  CRL on every request and websocket open (P40 (2)), identity ``cert:<device>``, proxy headers
  ignored, Origin / content-type / audit unchanged;
* ``serve``'s validation (``prepare``) for both modes, called directly: nothing here binds
  anything but 127.0.0.1 on an ephemeral port.

Everything runs in a temp $HOME and a temp toml (the fixtures of test_tls_server.py).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import os
import socket
import ssl
import threading
import time

import httpx
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect as ws_connect

from panescope import config, tls, tlsctx
from panescope.cli import cert, serve as serve_cmd
from panescope.config import Settings
from panescope.main import create_app
from panescope.revocation import Revocation
from panescope.security import GateMiddleware
from tests.conftest import ORIGIN, SECRET
from tests.test_tls_server import _client, ca, home, pki, toml  # noqa: F401  (fixtures)

STANDALONE = Settings(secret="", allowed_origin=ORIGIN, auth_mode="standalone")
FORGED = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "evil@example.com",
          "X-Auth-Cert-Subject": "O=panescope,CN=evil"}


@pytest.fixture
def sa(pki, toml):
    """The pki of test_tls_server (server cert, device ``alice``, revoked ``old-phone``) and a
    standalone toml."""
    toml('[auth]\nmode = "standalone"\n')
    return pki


def _pem(p) -> str:
    return p.read_text()


# ------------------------------------------------------------------ ASGI-level (fake scopes)

def _scope(kind="http", method="GET", path="/api/whoami", headers=None, tls_ext="none", **tls_kw):
    h = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    s = {"type": kind, "path": path, "headers": h, "client": ("127.0.0.1", 5000)}
    if kind == "http":
        s["method"] = method
    if tls_ext != "none":
        s["extensions"] = {"tls": tls_ext}
    elif tls_kw:
        s["extensions"] = {"tls": {"client_cert_chain": [], "client_cert_error": None, **tls_kw}}
    return s


def _run(mw_settings, scope, revocation=None):
    """(status or 'accept'/'close', state) for one scope through the middleware."""
    seen: dict = {}

    async def inner(scope, receive, send):
        seen["state"] = dict(scope.get("state", {}))
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})
        else:
            await send({"type": "websocket.accept"})

    mw = GateMiddleware(inner, mw_settings, revocation=revocation)
    out: list = []

    async def receive():
        return {"type": "websocket.connect"} if scope["type"] == "websocket" else {"type": "http.request"}

    async def send(msg):
        out.append(msg)

    asyncio.run(mw(scope, receive, send))
    first = out[0]
    result = first.get("status") or first["type"].split(".")[1]
    return result, seen.get("state")


def _leaf(sa, cn="alice", *, days=(-1, 30), eku=ExtendedKeyUsageOID.CLIENT_AUTH, key=None, serial=None):
    with cert.open_ca() as c:
        ca_key, ca_cert = c.key, c.cert
    now = dt.datetime.now(dt.timezone.utc)
    pub = ec.generate_private_key(ec.SECP256R1()).public_key()
    b = (x509.CertificateBuilder()
         .subject_name(x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "panescope"),
                                  x509.NameAttribute(NameOID.COMMON_NAME, cn)]))
         .issuer_name(ca_cert.subject).public_key(pub)
         .serial_number(serial or x509.random_serial_number())
         .not_valid_before(now + dt.timedelta(days=days[0])).not_valid_after(now + dt.timedelta(days=days[1]))
         .add_extension(x509.ExtendedKeyUsage([eku]), critical=False))
    return b.sign(key or ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode()


def test_device_cert_passes_with_identity(sa):
    st = _run(STANDALONE, _scope(client_cert_chain=[_pem(sa["device"] / "cert.pem")]))
    assert st == (200, {"identity": "cert:alice", "auth": "cert", "scope": "full"})


def test_proxy_headers_are_ignored_in_standalone(sa):
    leaf = _pem(sa["device"] / "cert.pem")
    assert _run(STANDALONE, _scope(headers=FORGED, client_cert_chain=[leaf]))[1]["identity"] == "cert:alice"
    assert _run(STANDALONE, _scope(headers=FORGED, client_cert_chain=[]))[0] == 403


@pytest.mark.parametrize("ext", ["none", None, "x", {"client_cert_chain": []}])
def test_no_tls_or_no_cert_is_403_even_with_secret_and_email(sa, ext):
    for kind in ("http", "websocket"):
        h = {**FORGED, "Origin": ORIGIN}
        res, state = _run(STANDALONE, _scope(kind, headers=h, tls_ext=ext))
        assert res == (403 if kind == "http" else "close") and state is None


def test_cert_error_is_403(sa):
    leaf = _pem(sa["device"] / "cert.pem")
    assert _run(STANDALONE, _scope(client_cert_chain=[leaf], client_cert_error="ValueError: x"))[0] == 403


def test_revoked_serial_is_403(sa):
    assert _run(STANDALONE, _scope(client_cert_chain=[_pem(sa["revoked"] / "cert.pem")]))[0] == 403


@pytest.mark.parametrize("case", ["expired", "not_yet", "server_eku", "other_key"])
def test_leaf_rules(sa, case):
    if case == "expired":
        pem = _leaf(sa, days=(-10, -1))  # a resumed session can outlive its certificate
    elif case == "not_yet":
        pem = _leaf(sa, days=(1, 10))
    elif case == "server_eku":
        pem = _pem(sa["ca"] / "server/cert.pem")  # the CA's own server certificate
    else:
        pem = _leaf(sa, key=ec.generate_private_key(ec.SECP256R1()))  # same issuer name, forged signature
    assert _run(STANDALONE, _scope(client_cert_chain=[pem]))[0] == 403
    assert _run(STANDALONE, _scope(client_cert_chain=[_leaf(sa)]))[0] == 200  # the control


@pytest.mark.parametrize("cn", ["Alice PC", "a" * 41, "x\x1b[31m", "oddbox,OU=decisions", "oddbox/OU=decisions"])
def test_odd_cn_is_refused(sa, cn):
    """A certificate whose device name cannot be read is refused, as in proxy mode: never ``cert:?``."""
    st, state = _run(STANDALONE, _scope(client_cert_chain=[_leaf(sa, cn=cn)]))
    assert st == 403 and state is None, (st, state)


def _crl(sa, *, key=None, next_update_days=30, revoked=()):
    with cert.open_ca() as c:
        ca_key, issuer = c.key, c.cert.subject
    now = dt.datetime.now(dt.timezone.utc)
    b = (x509.CertificateRevocationListBuilder().issuer_name(issuer)
         .last_update(now - dt.timedelta(days=2)).next_update(now + dt.timedelta(days=next_update_days)))
    for s in revoked:
        b = b.add_revoked_certificate(x509.RevokedCertificateBuilder().serial_number(s)
                                      .revocation_date(now - dt.timedelta(days=2)).build())
    return b.sign(key or ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


@pytest.mark.parametrize("breakage", ["missing", "garbage", "forged", "expired", "a_cert", "empty"])
def test_bad_crl_fails_closed_and_recovers(sa, breakage, caplog):
    crl = sa["ca"] / "crl.pem"
    good = crl.read_bytes()
    rev = Revocation.from_config()
    leaf = [_pem(sa["device"] / "cert.pem")]
    assert _run(STANDALONE, _scope(client_cert_chain=leaf), rev)[0] == 200
    if breakage == "missing":
        crl.unlink()
    elif breakage == "garbage":
        crl.write_text("-----BEGIN X509 CRL-----\nnope\n-----END X509 CRL-----\n")
    elif breakage == "forged":  # an attacker's empty CRL under the CA's name
        crl.write_bytes(_crl(sa, key=ec.generate_private_key(ec.SECP256R1())))
    elif breakage == "expired":
        crl.write_bytes(_crl(sa, next_update_days=-1))
    elif breakage == "a_cert":
        crl.write_bytes((sa["ca"] / "ca.crt").read_bytes())
    else:
        crl.write_bytes(b"")
    with caplog.at_level("ERROR", logger="panescope.security"):
        assert _run(STANDALONE, _scope(client_cert_chain=leaf), rev)[0] == 403
        assert _run(STANDALONE, _scope("websocket", headers={"Origin": ORIGIN}, client_cert_chain=leaf),
                    rev)[0] == "close"
    if breakage != "expired":
        assert any("failing closed" in r.getMessage() for r in caplog.records)
    crl.write_bytes(good)
    assert _run(STANDALONE, _scope(client_cert_chain=leaf), rev)[0] == 200


def _dated_ca(first: float, last: float) -> bytes:
    """The CA's certificate again, same key and name, valid from ``first`` to ``last`` days from now."""
    with cert.open_ca() as c:
        key, old = c.key, c.cert
    now = dt.datetime.now(dt.timezone.utc)
    b = (x509.CertificateBuilder().subject_name(old.subject).issuer_name(old.subject)
         .public_key(old.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now + dt.timedelta(days=first)).not_valid_after(now + dt.timedelta(days=last)))
    for e in old.extensions:
        b = b.add_extension(e.value, critical=e.critical)
    return b.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)


ENDED, NOT_YET, CURRENT = (-400, -1), (1, 400), (-1, 400)


@pytest.mark.parametrize("dates,reason", [(ENDED, "client CA ended"), (NOT_YET, "client CA not valid before")])
def test_a_ca_outside_its_dates_refuses_every_certificate(sa, dates, reason):
    """The list and the device certificate are in date; the CA that signed both is not."""
    ca_crt = sa["ca"] / "ca.crt"
    good = ca_crt.read_bytes()

    def put(data: bytes) -> None:  # by rename, as a real copy: two writes in place within a clock tick look alike
        new = ca_crt.with_name("ca.new")
        new.write_bytes(data)
        os.replace(new, ca_crt)

    rev = Revocation.from_config()
    leaf = [_pem(sa["device"] / "cert.pem")]
    assert _run(STANDALONE, _scope(client_cert_chain=leaf), rev)[0] == 200
    put(_dated_ca(*dates))
    assert _run(STANDALONE, _scope(client_cert_chain=leaf), rev)[0] == 403
    assert _run(STANDALONE, _scope("websocket", headers={"Origin": ORIGIN}, client_cert_chain=leaf),
                rev)[0] == "close"
    assert reason in rev.check(leaf[0])
    put(good)
    assert _run(STANDALONE, _scope(client_cert_chain=leaf), rev)[0] == 200


def test_a_ca_ends_by_the_clock_alone(sa):
    """No file changes: the certificate passes until the CA's last second, and not after it."""
    (sa["ca"] / "ca.crt").write_bytes(_dated_ca(-1, 10))
    end = x509.load_pem_x509_certificate((sa["ca"] / "ca.crt").read_bytes()).not_valid_after_utc
    clock = [end]
    rev = Revocation(sa["ca"] / "crl.pem", sa["ca"] / "ca.crt", now=lambda: clock[0])
    leaf = _leaf(sa)
    assert rev.check(leaf) is None
    clock[0] = end + dt.timedelta(seconds=1)
    assert "client CA ended" in rev.check(leaf)


@pytest.mark.parametrize("order", [(ENDED, CURRENT), (CURRENT, ENDED), (NOT_YET, CURRENT)])
def test_a_renewed_ca_beside_the_old_one_passes(sa, order):
    """The CA file may hold the same CA twice while it is renewed: one in date is enough, in any order."""
    pems = [_dated_ca(*dates) for dates in order]
    (sa["ca"] / "ca.crt").write_bytes(b"".join(pems))
    assert Revocation.from_config().check(_leaf(sa)) is None


def test_crl_signed_by_the_ca_but_client_ca_elsewhere_fails_closed(sa, toml, tmp_path):
    other = tmp_path / "other-ca.pem"
    other.write_bytes(_pem(sa["ca"] / "server/cert.pem").encode())  # not the CRL's signer
    toml(f'[auth]\nmode = "standalone"\n[tls]\nclient_ca = "{other}"\n')
    assert _run(STANDALONE, _scope(client_cert_chain=[_pem(sa["device"] / "cert.pem")]))[0] == 403


def test_crl_reload_follows_the_file(sa):
    rev = Revocation.from_config()
    leaf = _leaf(sa, serial=0xABCDEF)
    assert rev.check(leaf) is None
    (sa["ca"] / "crl.pem").write_bytes(_crl(sa, revoked=[0xABCDEF]))
    assert "revoked" in rev.check(leaf)
    (sa["ca"] / "crl.pem").write_bytes(_crl(sa))
    assert rev.check(leaf) is None


def test_origin_and_content_type_rules_in_standalone(sa):
    leaf = [_pem(sa["device"] / "cert.pem")]
    post = dict(method="POST", path="/api/x", client_cert_chain=leaf)
    assert _run(STANDALONE, _scope(**post))[0] == 403  # no Origin
    assert _run(STANDALONE, _scope(headers={"Origin": "https://evil.example"}, **post))[0] == 403
    assert _run(STANDALONE, _scope(headers={"Origin": ORIGIN}, **post))[0] == 415  # no JSON
    assert _run(STANDALONE, _scope(headers={"Origin": ORIGIN, "Content-Type": "application/json"},
                                   **post))[0] == 200
    ws = dict(path="/ws/echo", client_cert_chain=leaf)
    assert _run(STANDALONE, _scope("websocket", **ws))[0] == "close"
    assert _run(STANDALONE, _scope("websocket", headers={"Origin": "https://evil.example"}, **ws))[0] == "close"
    assert _run(STANDALONE, _scope("websocket", headers={"Origin": ORIGIN}, **ws))[0] == "accept"


def test_audit_records_cert_identity(sa, caplog):
    leaf = [_pem(sa["device"] / "cert.pem")]
    h = {**FORGED, "Origin": ORIGIN, "Content-Type": "application/json"}
    with caplog.at_level("INFO", logger="panescope.audit"):
        assert _run(STANDALONE, _scope(method="POST", path="/api/x", headers=h, client_cert_chain=leaf))[0] == 200
    assert [r.getMessage() for r in caplog.records if r.name == "panescope.audit"] == ["cert:alice POST /api/x"]


def test_proxy_mode_never_reads_the_tls_extension(sa):
    """A device certificate in the scope gives nothing in proxy mode: the secret is still mandatory."""
    proxy = Settings(secret=SECRET, allowed_origin=ORIGIN)
    leaf = [_pem(sa["device"] / "cert.pem")]
    assert _run(proxy, _scope(client_cert_chain=leaf))[0] == 401
    # the secret alone names nobody: refused (no identity header); the certificate in the scope adds nothing
    assert _run(proxy, _scope(headers={"X-Panescope-Secret": SECRET}, client_cert_chain=leaf))[0] == 403
    assert _run(proxy, _scope(headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "a@b.c"},
                              client_cert_chain=leaf)) == (200, {"identity": "a@b.c", "auth": "google", "scope": "full"})


def test_auth_from_scope_reads_the_gate_state_never_headers():
    """P42: the public helpers return what the middleware decided; forged X-Auth-* count for nothing."""
    from panescope.security import auth_from_scope, identity_from_scope
    s = _scope(headers=FORGED)
    assert auth_from_scope(s) == ("unknown", "unknown")
    s["state"] = {"identity": "cert:alice", "auth": "cert"}
    assert auth_from_scope(s) == ("cert:alice", "cert") and identity_from_scope(s) == "cert:alice"


def _code_app(sa, monkeypatch, running):
    """A standalone app behind a shim that adds alice's certificate to the TLS scope; the code
    manager records the identity it is handed instead of starting anything."""
    app = create_app(STANDALONE)
    leaf = _pem(sa["device"] / "cert.pem")
    mgr = app.state.code_proxy.mgr
    seen: list = []
    monkeypatch.setattr(mgr.cfg, "enabled", True)   # conftest turns VS Code off; off, nothing reaches the manager
    monkeypatch.setattr(mgr, "ensure_started", lambda ident: seen.append(("start", ident)))
    monkeypatch.setattr(mgr, "running", lambda: running)

    async def stop(ident, reason):
        seen.append(("stop", ident))
    monkeypatch.setattr(mgr, "stop", stop)

    async def shim(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "extensions": {"tls": {"client_cert_chain": [leaf], "client_cert_error": None}}}
        await app(scope, receive, send)
    return TestClient(shim), seen


def test_code_stop_audits_cert_identity_not_forged_headers(sa, monkeypatch):
    c, seen = _code_app(sa, monkeypatch, running=True)
    r = c.post("/api/code/stop", headers={**FORGED, "Origin": ORIGIN}, json={})
    assert r.status_code == 200 and seen == [("stop", "cert:alice")]


def test_code_proxy_passes_cert_identity_not_forged_headers(sa, monkeypatch):
    c, seen = _code_app(sa, monkeypatch, running=False)
    assert c.get("/code/", headers={**FORGED, "Accept": "text/html"}).status_code == 200
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/code/x", headers={**FORGED, "Origin": ORIGIN}) as ws:
            ws.receive_text()
    assert seen == [("start", "cert:alice"), ("start", "cert:alice")]


def test_code_open_audit_uses_cert_identity(sa, caplog):
    from panescope.code.proxy import CodeProxy
    app = create_app(STANDALONE)
    proxy: CodeProxy = app.state.code_proxy
    proxy.mgr.note_open = lambda folder: None
    scope = _scope(path="/code/", headers=FORGED)
    scope["query_string"] = b"folder=/tmp"
    scope["state"] = {"identity": "cert:alice", "auth": "cert"}
    with caplog.at_level("INFO", logger="panescope.audit"):
        proxy._audit_open(scope)
    assert [r.getMessage() for r in caplog.records if r.name == "panescope.audit"] == \
        ['cert:alice code.open {"folder": "/tmp", "via": "cert"}']


# ------------------------------------------------------------------ the whole app, plain HTTP

def test_plain_http_standalone_app_refuses_everything(sa):
    c = TestClient(create_app(STANDALONE))
    for path in ("/api/health", "/api/whoami", "/", "/docs"):
        assert c.get(path, headers=FORGED).status_code == 403
    assert c.post("/api/x", headers={**FORGED, "Origin": ORIGIN}, json={}).status_code == 403
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect("/ws/echo", headers={**FORGED, "Origin": ORIGIN}) as ws:
            ws.receive_text()
    assert e.value.code == 1008


# ------------------------------------------------------------------ a real TLS server

class _Served:
    """The real app under uvicorn on 127.0.0.1:<ephemeral> (never 0.0.0.0 or a LAN address)."""

    def __init__(self, use_tls=True):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        http, ws = tls.protocol_classes()
        kw = {"ssl_context_factory": tlsctx.uvicorn_factory()} if use_tls else {}
        cfg = uvicorn.Config(create_app(STANDALONE), http=http, ws=ws, lifespan="off",
                             log_level="critical", **kw)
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


def _request(tsock, path="/api/whoami", extra=b"") -> tuple[int, bytes]:
    """One HTTP/1.1 keep-alive request on an open socket; (status, body)."""
    tsock.sendall(b"GET " + path.encode() + b" HTTP/1.1\r\nHost: localhost\r\n" + extra + b"\r\n")
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = tsock.recv(65536)
        assert chunk, "connection closed"
        buf += chunk
    head, body = buf.split(b"\r\n\r\n", 1)
    length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n")
                  if line.lower().startswith(b"content-length:"))
    while len(body) < length:
        body += tsock.recv(65536)
    return int(head.split(b" ")[1]), body


def _connect(port, ctx, session=None):
    raw = socket.create_connection(("127.0.0.1", port), timeout=5)
    return ctx.wrap_socket(raw, server_hostname="localhost", session=session)


def _ws(port, ctx, origin=ORIGIN):
    with ws_connect(f"wss://localhost:{port}/ws/echo", ssl=ctx, origin=origin, open_timeout=5) as w:
        w.send("ping")
        return w.recv(timeout=5)


def test_real_tls_device_in_then_revoked_after_start(sa):
    ctx = _client(sa, "device")
    ctx12 = _client(sa, "device", maximum_version=ssl.TLSVersion.TLSv1_2)
    with _Served() as s:
        keep = _connect(s.port, ctx)
        old12 = _connect(s.port, ctx12)
        try:
            st, body = _request(keep, extra=b"X-Auth-Email: evil@example.com\r\nX-Panescope-Secret: " +
                                SECRET.encode() + b"\r\n")
            assert st == 200 and json.loads(body) == {"email": "cert:alice", "via": "cert", "mode": "standalone"}
            assert _request(old12)[0] == 200
            session12 = old12.session
            assert _ws(s.port, ctx) == "ping"
            with pytest.raises(InvalidStatus) as e:
                _ws(s.port, ctx, origin="https://evil.example")
            assert e.value.response.status_code == 403

            cert.revoke("alice", out=io.StringIO())  # crl.pem changes; no restart, no signal

            assert _request(keep)[0] == 403  # the SAME keep-alive connection
            with _connect(s.port, ctx) as fresh:  # a new handshake: the context's CRL is the old one
                assert _request(fresh)[0] == 403
            with _connect(s.port, ctx12, session=session12) as resumed:  # TLS 1.2 session-ID resumption
                assert resumed.session_reused, "the server did not resume the TLS 1.2 session"
                assert _request(resumed)[0] == 403
            with pytest.raises(InvalidStatus) as e:
                _ws(s.port, ctx)
            assert e.value.response.status_code == 403
        finally:
            keep.close()
            old12.close()


def test_real_tls_forged_crl_fails_closed(sa):
    ctx = _client(sa, "device")
    crl = sa["ca"] / "crl.pem"
    with _Served() as s:
        with httpx.Client(verify=ctx, timeout=5) as c:
            assert c.get(f"https://localhost:{s.port}/api/whoami").status_code == 200
            crl.write_bytes(_crl(sa, key=ec.generate_private_key(ec.SECP256R1())))
            assert c.get(f"https://localhost:{s.port}/api/whoami").status_code == 403


def test_real_plain_http_from_loopback_is_refused(sa):
    with _Served(use_tls=False) as s:
        r = httpx.get(f"http://127.0.0.1:{s.port}/api/health", headers=FORGED, timeout=5)
        assert r.status_code == 403
        with pytest.raises(InvalidStatus) as e:
            with ws_connect(f"ws://127.0.0.1:{s.port}/ws/echo", origin=ORIGIN, open_timeout=5,
                            additional_headers=FORGED):
                pass
        assert e.value.response.status_code == 403


# ------------------------------------------------------------------ settings and serve (P37, P38 a)

def test_standalone_settings_need_no_secret(sa, toml, monkeypatch):
    st = config.load_settings()  # PANESCOPE_SECRET is set by conftest: standalone ignores it
    assert st.auth_mode == "standalone" and st.secret == ""
    monkeypatch.delenv("PANESCOPE_SECRET")
    st = config.load_settings()
    assert st.auth_mode == "standalone" and st.secret == ""
    assert "standalone" in repr(st)
    assert SECRET not in repr(Settings(SECRET, ORIGIN))
    toml('[auth]\nmode = "proxy"\n')
    with pytest.raises(config.ConfigError, match="PANESCOPE_SECRET"):
        config.load_settings()


def _bind(toml_fn, mode, bind):
    toml_fn(f'[auth]\nmode = "{mode}"\n[server]\nbind = "{bind}"\n')


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "192.0.2.10"])
def test_prepare_refuses_non_loopback_in_proxy(sa, toml, bind):
    _bind(toml, "proxy", bind)
    with pytest.raises(serve_cmd.BindRefused, match="not loopback"):
        serve_cmd.prepare(18765)


@pytest.mark.parametrize("gone", ["server/cert.pem", "server/key.pem", "ca.crt", "crl.pem"])
@pytest.mark.parametrize("bind", ["127.0.0.1", "0.0.0.0", "192.0.2.10"])
def test_prepare_refuses_standalone_without_tls_files(sa, toml, gone, bind):
    _bind(toml, "standalone", bind)
    (sa["ca"] / gone).unlink()
    with pytest.raises(tlsctx.TLSConfigError):
        serve_cmd.prepare(18765)


@pytest.mark.parametrize("bind, host", [("0.0.0.0", "0.0.0.0"), ("::", "::"), ("192.0.2.10", "192.0.2.10"),
                                        ("localhost", "127.0.0.1"), ("::1", "::1")])
def test_prepare_accepts_non_loopback_in_standalone_with_tls(sa, toml, bind, host, monkeypatch):
    monkeypatch.delenv("PANESCOPE_SECRET")
    _bind(toml, "standalone", bind)
    plan = serve_cmd.prepare(18765)
    assert (plan.mode, plan.host, plan.port) == ("standalone", host, 18765)
    assert plan.url.startswith("https://")
    kw = plan.uvicorn_kwargs
    assert (kw["http"], kw["ws"]) == tls.protocol_classes()
    assert kw["ssl_context_factory"](None, None).verify_mode == ssl.CERT_OPTIONAL  # P49


@pytest.mark.parametrize("bind", ["fe80::1%eth0", "::ffff:192.168.1.1", "224.0.0.1", "ff02::1"])
def test_standalone_host_refuses(bind):
    with pytest.raises(serve_cmd.BindRefused):
        serve_cmd.standalone_host(bind)


@pytest.mark.parametrize("bind", ["example.com", "localhost.", "box", ""])
def test_standalone_refuses_hostnames(bind):
    with pytest.raises(serve_cmd.BindRefused, match="not an IP"):
        serve_cmd.standalone_host(bind)


def test_run_standalone_records_https_and_never_binds(sa, toml, monkeypatch, capsys):
    import uvicorn as uv
    calls: list = []
    monkeypatch.setattr(uv, "run", lambda *a, **k: calls.append((a, k)))
    _bind(toml, "standalone", "0.0.0.0")
    assert serve_cmd.run(18765) == 0
    err = capsys.readouterr().err
    assert "https://0.0.0.0:18765" in err and "mode standalone" in err
    assert calls[0][1]["host"] == "0.0.0.0" and calls[0][1]["ssl_context_factory"] is not None
    (sa["ca"] / "crl.pem").unlink()
    assert serve_cmd.run(18765) == 1 and len(calls) == 1
    assert "refusing to start" in capsys.readouterr().err
    _bind(toml, "proxy", "0.0.0.0")
    assert serve_cmd.run(18765) == 1 and len(calls) == 1
