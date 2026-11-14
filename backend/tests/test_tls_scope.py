"""P39: the client certificate reaches the ASGI scope through ``panescope.tls``.

A real uvicorn with TLS runs in-process (a thread, 127.0.0.1 on an ephemeral port) for each
protocol pair (h11 / httptools x websockets-sansio / wsproto). If an upstream change breaks
the subclasses (``self.app`` / ``self.transport`` renamed, websocket upgrade path changed),
these tests fail; ``pyproject.toml`` bounds uvicorn for the same reason.
"""
from __future__ import annotations

import datetime as dt
import ipaddress
import json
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
from websockets.sync.client import connect as ws_connect

from panescope import tls

HTTP = [tls.TLSH11Protocol, tls.TLSHttpToolsProtocol]
WS = [("websockets", tls.TLSWebSocketsProtocol), ("wsproto", tls.TLSWSProtocol)]  # wsproto: requirements.txt
PAIRS = [pytest.param(h, w, id=f"{h.__name__}-{name}",
                      marks=pytest.mark.skipif(w is None, reason=f"{name} not installed"))
         for h in HTTP for name, w in WS]


# --- certificates ------------------------------------------------------------------------

def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, "panescope")])


def _ca(cn: str):
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn))
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=2))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def _leaf(ca, cn: str, eku, san=None):
    ca_key, ca_cert = ca
    key = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.timezone.utc)
    b = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(ca_cert.subject)
         .public_key(key.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(days=1))
         .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
         .add_extension(x509.ExtendedKeyUsage([eku]), critical=False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False))
    if san:
        b = b.add_extension(x509.SubjectAlternativeName(san), critical=False)
    return key, b.sign(ca_key, hashes.SHA256())


def _write_pair(d, stem, key, cert):
    c, k = d / f"{stem}.crt", d / f"{stem}.key"
    c.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    k.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption()))
    return c, k


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    ca, other = _ca("test-ca"), _ca("other-ca")
    _write_pair(d, "ca", *ca)
    server = _write_pair(d, "server", *_leaf(ca, "server", ExtendedKeyUsageOID.SERVER_AUTH,
                                             [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]))
    dev_key, dev_cert = _leaf(ca, "alice-phone", ExtendedKeyUsageOID.CLIENT_AUTH)
    device = _write_pair(d, "device", dev_key, dev_cert)
    rogue = _write_pair(d, "rogue", *_leaf(other, "alice-phone", ExtendedKeyUsageOID.CLIENT_AUTH))
    return {"ca": d / "ca.crt", "server": server, "device": device, "rogue": rogue,
            "device_pem": dev_cert.public_bytes(serialization.Encoding.PEM).decode(),
            "ca_pem": ca[1].public_bytes(serialization.Encoding.PEM).decode()}


# --- the app and the server --------------------------------------------------------------

def _ext(scope) -> dict:
    ext = scope.get("extensions") or {}
    return {"has_tls": "tls" in ext, "tls": ext.get("tls")}


class App:
    def __init__(self):
        self.calls = 0

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            self.calls += 1
            body = json.dumps(_ext(scope)).encode()
            if scope.get("extensions", {}).get("tls"):
                scope["extensions"]["tls"]["client_cert_chain"].append("tampered")  # must not leak
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": body})
        elif scope["type"] == "websocket":
            self.calls += 1
            assert (await receive())["type"] == "websocket.connect"
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.send", "text": json.dumps(_ext(scope))})
            await send({"type": "websocket.close", "code": 1000})


class Served:
    def __init__(self, http, ws, pki=None, cert_reqs=ssl.CERT_OPTIONAL):
        self.app = App()
        kw = {}
        if pki is not None:
            kw = dict(ssl_certfile=str(pki["server"][0]), ssl_keyfile=str(pki["server"][1]),
                      ssl_ca_certs=str(pki["ca"]), ssl_cert_reqs=cert_reqs)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))  # never 0.0.0.0 or a LAN address
        self.port = self.sock.getsockname()[1]
        cfg = uvicorn.Config(self.app, http=http, ws=ws, lifespan="off", log_level="warning", **kw)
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


def _client_ctx(pki, cert=None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(pki["ca"]))
    if cert:
        ctx.load_cert_chain(str(pki[cert][0]), str(pki[cert][1]))
    return ctx


def _get(port, ctx, n=1):
    with httpx.Client(verify=ctx, timeout=5) as c:  # one connection: keep-alive across n requests
        return [c.get(f"https://127.0.0.1:{port}/x").json() for _ in range(n)]


def _ws(port, ctx):
    with ws_connect(f"wss://127.0.0.1:{port}/ws", ssl=ctx, open_timeout=5) as w:
        return json.loads(w.recv(timeout=5))


# --- tests -------------------------------------------------------------------------------

@pytest.mark.parametrize("http,ws", PAIRS)
def test_chain_present_with_a_certificate(pki, http, ws):
    with Served(http, ws, pki) as s:
        ctx = _client_ctx(pki, "device")
        for got in [*_get(s.port, ctx, n=2), _ws(s.port, ctx)]:
            assert got["has_tls"]
            t = got["tls"]
            assert t["client_cert_error"] is None
            assert t["client_cert_chain"][0] == pki["device_pem"]  # leaf first, no tampering leaked
            assert t["client_cert_chain"][1:] in ([], [pki["ca_pem"]])  # 3.13: verified chain to the CA
            assert t["client_cert_name"] == "O=panescope,CN=alice-phone"
            assert t["tls_version"] in (0x0303, 0x0304)
        assert s.app.calls == 3


@pytest.mark.parametrize("http,ws", PAIRS)
def test_chain_absent_without_a_certificate(pki, http, ws):
    with Served(http, ws, pki) as s:
        ctx = _client_ctx(pki)
        for got in [*_get(s.port, ctx), _ws(s.port, ctx)]:
            assert got["has_tls"]
            t = got["tls"]
            assert t["client_cert_chain"] == [] and t["client_cert_name"] is None
            assert t["client_cert_error"] is None
            assert t["tls_version"] in (0x0303, 0x0304)


@pytest.mark.parametrize("http,ws", PAIRS)
def test_certificate_from_another_ca_never_reaches_the_app(pki, http, ws):
    with Served(http, ws, pki) as s:
        ctx = _client_ctx(pki, "rogue")
        with pytest.raises(httpx.HTTPError):
            _get(s.port, ctx)
        with pytest.raises(Exception):  # handshake / connection failure, never an accepted socket
            _ws(s.port, ctx)
        assert s.app.calls == 0


@pytest.mark.parametrize("http,ws", PAIRS)
def test_unreadable_certificate_is_recorded_as_error(pki, http, ws, monkeypatch):
    def broken(der):
        raise ValueError("cannot parse")
    monkeypatch.setattr(tls, "_subject", broken)
    with Served(http, ws, pki) as s:
        ctx = _client_ctx(pki, "device")
        for got in [*_get(s.port, ctx), _ws(s.port, ctx)]:
            t = got["tls"]
            assert t["client_cert_error"] == "ValueError: cannot parse"
            assert t["client_cert_chain"] == [] and t["client_cert_name"] is None  # fail closed


@pytest.mark.parametrize("http,ws", PAIRS)
def test_plain_tcp_has_no_tls_extension(http, ws):
    with Served(http, ws) as s:
        with httpx.Client(timeout=5) as c:
            assert c.get(f"http://127.0.0.1:{s.port}/x").json() == {"has_tls": False, "tls": None}
        with ws_connect(f"ws://127.0.0.1:{s.port}/ws", open_timeout=5) as w:
            assert json.loads(w.recv(timeout=5)) == {"has_tls": False, "tls": None}


class _FakeSSL:
    def __init__(self, der, verified):
        self.der, self.verified = der, verified

    def version(self):
        return "TLSv1.3"

    def getpeercert(self, binary_form=False):
        return self.der if binary_form else ({"subject": ()} if self.verified else {})

    def get_verified_chain(self):
        return [self.der]


def test_unverified_certificate_is_an_error(pki):
    der = ssl.PEM_cert_to_DER_cert(pki["device_pem"])
    t = tls.tls_info(_FakeSSL(der, verified=False))
    assert t["client_cert_error"] == "ValueError: certificate not verified"
    assert t["client_cert_chain"] == [] and t["client_cert_name"] is None
    ok = tls.tls_info(_FakeSSL(der, verified=True))
    assert ok["client_cert_error"] is None and ok["client_cert_chain"] == [pki["device_pem"]]
    assert ok["tls_version"] == 0x0304


def test_protocol_classes_match_uvicorn_auto():
    assert tls.protocol_classes() == (tls.TLSHttpToolsProtocol, tls.TLSWebSocketsProtocol)


# --- serve wiring: the protocols follow [auth] mode------------------------------

from tests.test_cli import home, served  # noqa: E402,F401  (fixtures: temp $HOME, recorded uvicorn.run)


def test_serve_passes_tls_protocols_only_in_standalone(served):
    from panescope.cli import main
    calls, edit, _ = served  # proxy mode
    assert main(["serve", "--port", "18765"]) == 0
    assert "http" not in calls[-1][1] and "ws" not in calls[-1][1]
    edit('mode = "proxy"', 'mode = "standalone"')
    assert main(["serve", "--port", "18765"]) == 0
    kw = calls[-1][1]
    assert (kw["http"], kw["ws"]) == tls.protocol_classes()
    assert kw["host"] == "127.0.0.1" and callable(kw["ssl_context_factory"])
