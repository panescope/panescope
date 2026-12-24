import datetime as dt
import io
from urllib.parse import quote

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from panescope import security
from panescope.cli import cert
from panescope.config import ConfigError, Settings, load_settings
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET
from tests.test_standalone_auth import ENDED, NOT_YET, _crl, _dated_ca, _leaf, _run, _scope
from tests.test_tls_server import ca, home, pki, toml  # noqa: F401  (fixtures)

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
BARE = {"X-Panescope-Secret": SECRET}  # the secret without an identity header


def test_health_missing_secret_401(client: TestClient):
    assert client.get("/api/health").status_code == 401


def test_health_wrong_secret_403(client: TestClient):
    assert client.get("/api/health", headers={"X-Panescope-Secret": "nope"}).status_code == 403


# The gate reads one header name and has no fallback to the name of versions before 0.1.
def test_old_header_alone_refused(client: TestClient):
    assert client.get("/api/health", headers={"X-Panel-Secret": SECRET}).status_code == 401
    assert client.post("/api/sessions", headers={"X-Panel-Secret": SECRET, "Origin": ORIGIN},
                       json={"name": "x"}).status_code == 401


def test_old_header_does_not_rescue_a_wrong_new_one(client: TestClient):
    r = client.get("/api/health", headers={"X-Panescope-Secret": "nope", "X-Panel-Secret": SECRET})
    assert r.status_code == 403


def test_both_headers_with_the_secret_pass(client: TestClient):
    # a header of the old name beside the right one is ignored
    assert client.get("/api/health", headers={**GOOD, "X-Panel-Secret": SECRET}).status_code == 200


def test_health_ok(client: TestClient):
    r = client.get("/api/health", headers=GOOD)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and {"host", "uptime_s", "version"} <= body.keys()
    assert body["build"] is None  # a checkout: only a built wheel carries panescope/_build.py


def test_other_paths_also_guarded(client: TestClient):
    assert client.get("/docs").status_code == 401
    assert client.get("/docs", headers=GOOD).status_code == 404


def test_whoami(client: TestClient):
    r = client.get("/api/whoami", headers={**GOOD, "X-Auth-Email": "a@b.c"})
    assert r.json() == {"email": "a@b.c", "via": "google", "mode": "proxy"}
    r = client.get("/api/whoami", headers={**BARE, "X-Auth-Cert-Subject": "CN=box,O=panel"})
    assert r.json() == {"email": "cert:box", "via": "cert", "mode": "proxy"}


@pytest.mark.parametrize("extra", [{}, {"X-Auth-Email": ""}, {"X-Auth-Email": "  ", "X-Auth-Cert-Subject": " "},
                                   {"X-Auth-Cert-Subject": ""}])
def test_proxy_refuses_a_request_without_an_identity(client: TestClient, extra):
    """The secret proves the proxy, not the user: with neither identity header nothing is let in."""
    for path in ("/api/health", "/api/whoami", "/", "/code/"):
        assert client.get(path, headers={**BARE, **extra}).status_code == 403, path
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/echo", headers={**BARE, **extra, "Origin": ORIGIN}):
            pass


def test_ws_echo_ok(client: TestClient):
    with client.websocket_connect("/ws/echo", headers={**GOOD, "Origin": ORIGIN}) as ws:
        ws.send_text("ping")
        assert ws.receive_text() == "ping"


@pytest.mark.parametrize("headers", [
    {"Origin": ORIGIN},                                    # no secret
    {"X-Panel-Secret": SECRET, "Origin": ORIGIN},             # the old header name only
    {"X-Panescope-Secret": "bad", "Origin": ORIGIN},           # wrong secret
    {"X-Panescope-Secret": SECRET},                            # no origin
    {"X-Panescope-Secret": SECRET, "Origin": "https://evil.example"},  # wrong origin
])
def test_ws_rejected(client: TestClient, headers):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/echo", headers=headers) as ws:
            ws.receive_text()
    assert exc.value.code == 1008


def test_refuses_short_secret(monkeypatch):
    monkeypatch.setenv("PANESCOPE_SECRET", "short")
    with pytest.raises(ConfigError):
        load_settings()
    monkeypatch.delenv("PANESCOPE_SECRET")
    with pytest.raises(ConfigError):
        load_settings()


def test_old_secret_variable_is_not_read(monkeypatch):
    """No fallback to the variable's name of versions before 0.1: PANEL_SECRET alone does not start."""
    monkeypatch.delenv("PANESCOPE_SECRET")
    monkeypatch.setenv("PANEL_SECRET", SECRET)
    with pytest.raises(ConfigError, match="PANESCOPE_SECRET"):
        load_settings()


# ── client-certificate identity (D7, D71) ─────────────────────────

def test_whoami_google(client: TestClient):
    r = client.get("/api/whoami", headers={**GOOD, "X-Auth-Email": "a@b.c"})
    assert r.json() == {"email": "a@b.c", "via": "google", "mode": "proxy"}


def test_whoami_cert(client: TestClient):
    r = client.get("/api/whoami", headers={**BARE, "X-Auth-Cert-Subject": "O=panescope,CN=alice-laptop"})
    assert r.json() == {"email": "cert:alice-laptop", "via": "cert", "mode": "proxy"}


def test_email_wins_over_cert(client: TestClient):
    # nginx never sends both; if it did, the oauth2-proxy identity is the one to log.
    h = {**GOOD, "X-Auth-Email": "a@b.c", "X-Auth-Cert-Subject": "O=panescope,CN=alice-laptop"}
    assert client.get("/api/whoami", headers=h).json() == {"email": "a@b.c", "via": "google", "mode": "proxy"}


def test_cert_header_without_secret_rejected(client: TestClient):
    r = client.get("/api/whoami", headers={"X-Auth-Cert-Subject": "O=panescope,CN=alice-laptop"})
    assert r.status_code == 401


@pytest.mark.parametrize("dn, device", [
    ("O=panescope,CN=alice-laptop", "alice-laptop"),
    ("CN=alice-phone,O=panescope", "alice-phone"),
    ("CN=dev1", "dev1"),
    ("O=panescope,CN=Alice Laptop", "?"),       # not a name the CA issues
    ("O=panescope,CN=a\\,CN=b", "?"),            # escaped comma: refuse to guess
    ("O=panescope,CN=a,CN=b", "?"),             # two CNs
    ("O=panescope", "?"),
    ("O=panescope,CN=" + "a" * 41, "?"),
    ("O=panescope,CN=x\x1b[31m", "?"),         # control chars never reach the audit log
])
def test_cert_device(dn, device):
    from panescope.security import cert_device
    assert cert_device(dn) == device


@pytest.mark.parametrize("dn", ["O=panescope,CN=Alice Laptop", "O=panescope", "O=panescope,CN=a,CN=b",
                                "CN=oddbox\\,OU=decisions,O=panescope", "CN=oddbox/OU=decisions,O=panescope"])
@pytest.mark.parametrize("email", ["", "op@example.test"])
def test_proxy_refuses_a_certificate_without_a_device_name(client: TestClient, dn, email):
    """Fail closed, as standalone does: never ``cert:?``, and an email beside it does not rescue it."""
    r = client.get("/api/whoami", headers={**BARE, "X-Auth-Email": email, "X-Auth-Cert-Subject": dn})
    assert r.status_code == 403, r.text


def test_cert_identity_in_audit(client: TestClient, caplog):
    h = {**BARE, "Origin": ORIGIN, "X-Auth-Cert-Subject": "O=panescope,CN=alice-laptop"}
    with caplog.at_level("INFO", logger="panescope.audit"):
        client.post("/api/does-not-exist", headers=h, json={})
    assert any(r.getMessage().startswith("cert:alice-laptop POST /api/does-not-exist") for r in caplog.records)


# ── the certificate itself (X-Auth-Cert), with [auth] client_ca and crl set ───────

PROXY = Settings(secret=SECRET, allowed_origin=ORIGIN)
ALICE_DN = "CN=alice,O=panescope"


def escaped(pem: str) -> str:
    """As nginx's $ssl_client_escaped_cert: every reserved character percent-encoded."""
    return quote(pem, safe="")


def cert_headers(pem: str | None, dn: str | None = ALICE_DN, email: str | None = None) -> dict:
    h = {**BARE, "Origin": ORIGIN}
    if pem is not None:
        h["X-Auth-Cert"] = escaped(pem)
    if dn is not None:
        h["X-Auth-Cert-Subject"] = dn
    if email is not None:
        h["X-Auth-Email"] = email
    return h


@pytest.fixture
def px(pki, toml):  # noqa: F811
    """The pki of test_tls_server (device ``alice``, revoked ``old-phone``) behind a proxy, both keys set."""
    toml(f'[auth]\nclient_ca = "{pki["ca"]}/ca.crt"\ncrl = "{pki["ca"]}/crl.pem"\n')
    return {**pki, "alice": (pki["device"] / "cert.pem").read_text(),
            "gone": (pki["revoked"] / "cert.pem").read_text()}


def _both(headers, path="/api/whoami", extra=()) -> tuple:
    """(HTTP result, websocket result, state) of one set of headers; ``extra``: raw headers more."""
    out = []
    for kind in ("http", "websocket"):
        s = _scope(kind, path=path, headers=headers)
        s["headers"] += list(extra)
        out.append(_run(PROXY, s))
    assert out[0][1] == out[1][1]
    return out[0][0], out[1][0], out[0][1]


REFUSED = (403, "close", None)


def test_a_checked_certificate_passes(px):
    want = {"identity": "cert:alice", "auth": "cert", "scope": "full"}
    for dn in (ALICE_DN, "O=panescope,CN=alice"):               # the order the proxy writes does not matter
        assert _both(cert_headers(px["alice"], dn)) == (200, "accept", want)
    raw = {**cert_headers(None), "X-Auth-Cert": px["alice"].replace("\n", "%0A")}   # a literal "+" stays one
    assert _both(raw) == (200, "accept", want)


def test_an_email_beside_a_certificate_names_the_user_but_the_certificate_is_checked(px):
    ok = {"identity": "a@b.c", "auth": "google", "scope": "full"}
    assert _both(cert_headers(px["alice"], email="a@b.c")) == (200, "accept", ok)
    assert _both(cert_headers(px["gone"], "CN=old-phone,O=panescope", email="a@b.c")) == REFUSED
    assert _both(cert_headers(None, email="a@b.c")) == REFUSED
    assert _both(cert_headers(px["alice"], None, email="a@b.c")) == REFUSED


@pytest.mark.parametrize("breakage", [None, "missing", "unreadable", "garbage", "forged", "expired"])
def test_a_bad_list_refuses_every_certificate_and_no_email(px, breakage):
    crl = px["ca"] / "crl.pem"
    if breakage == "missing":
        crl.unlink()
    elif breakage == "unreadable":
        crl.chmod(0)
    elif breakage == "garbage":
        crl.write_text("nope")
    elif breakage == "forged":
        crl.write_bytes(_crl(px, key=ec.generate_private_key(ec.SECP256R1())))
    elif breakage == "expired":
        crl.write_bytes(_crl(px, next_update_days=-1))
    want = (200, "accept", {"identity": "cert:alice", "auth": "cert", "scope": "full"})
    assert _both(cert_headers(px["alice"])) == (REFUSED if breakage else want)
    assert _both(cert_headers(None, None, email="a@b.c")) == \
        (200, "accept", {"identity": "a@b.c", "auth": "google", "scope": "full"})


@pytest.mark.parametrize("dates", [ENDED, NOT_YET])
def test_a_ca_outside_its_dates_refuses_every_certificate_and_no_email(px, dates):
    assert _both(cert_headers(px["alice"]))[0] == 200
    (px["ca"] / "ca.crt").write_bytes(_dated_ca(*dates))
    assert _both(cert_headers(px["alice"])) == REFUSED
    assert _both(cert_headers(px["alice"], email="a@b.c")) == REFUSED
    assert _both(cert_headers(None, None, email="a@b.c")) == \
        (200, "accept", {"identity": "a@b.c", "auth": "google", "scope": "full"})


def test_a_list_made_readable_again_is_read(px):
    from panescope.revocation import Revocation
    crl = px["ca"] / "crl.pem"
    crl.chmod(0)
    rev = Revocation(crl, px["ca"] / "ca.crt")
    assert "unavailable" in rev.check(px["alice"])
    crl.chmod(0o644)
    assert rev.check(px["alice"]) is None


def test_a_certificate_that_fails_the_check_is_refused(px):
    other = ec.generate_private_key(ec.SECP256R1())
    cases = {
        "revoked": (px["gone"], "CN=old-phone,O=panescope"),
        "wrong CA (our issuer name, another key)": (_leaf(px, key=other), ALICE_DN),
        "ended": (_leaf(px, days=(-10, -1)), ALICE_DN),
        "not for clients": (_leaf(px, eku=ExtendedKeyUsageOID.SERVER_AUTH), ALICE_DN),
        "no device name": (_leaf(px, cn="Alice PC"), "CN=Alice PC,O=panescope"),
    }
    for name, (pem, dn) in cases.items():
        assert _both(cert_headers(pem, dn)) == REFUSED, name
    assert _both(cert_headers(_leaf(px)))[0] == 200  # the control


def test_a_certificate_must_match_its_subject(px):
    agent = (cert.new("agent", out=io.StringIO(), scope="decisions")["dir"] / "cert.pem").read_text()
    own = "CN=agent,OU=decisions,O=panescope"
    ok = _scope(path="/api/decisions", headers=cert_headers(agent, own))
    assert _run(PROXY, ok) == (200, {"identity": "cert:agent", "auth": "cert", "scope": "decisions"})
    for pem, dn in [(px["alice"], "CN=bob,O=panescope"), (px["alice"], "CN=alice,OU=decisions,O=panescope"),
                    (agent, "CN=agent,O=panescope"),            # the scope dropped on the way
                    (px["alice"], own), (px["alice"], "CN=alice\\,O=panescope"), (px["alice"], "O=panescope")]:
        for email in (None, "a@b.c"):
            for path in ("/api/whoami", "/api/decisions"):
                assert _both(cert_headers(pem, dn, email), path) == REFUSED, (dn, email, path)


def test_a_missing_or_broken_certificate_header_is_refused(px):
    alice = px["alice"]
    body = escaped(alice)
    broken = ["", " ", "x", "%", "(null)", body[:-20], body[20:], alice.replace("\n", " "), body + body,
              escaped(alice + "\n" + alice), escaped("x" + alice), escaped(alice + "x"),
              escaped(alice.replace("CERTIFICATE", "X509 CRL")), escaped(body),            # encoded twice
              escaped("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"),
              body.replace("%0A", "%00", 1), body.replace("%0A", "%E2%80%A8", 1)]
    for value in broken:
        h = {**cert_headers(None), "X-Auth-Cert": value}
        assert _both(h) == REFUSED, value[:60]
        if value.strip():                                       # without a subject: never "no credential came"
            del h["X-Auth-Cert-Subject"]
            assert _both(h) == REFUSED, value[:60]


def test_a_certificate_header_sent_twice_is_refused(px):
    good, dn = escaped(px["alice"]).encode(), ALICE_DN.encode()
    for extra in [(b"x-auth-cert", good), (b"x-auth-cert", b""), (b"x-auth-cert-subject", dn),
                  (b"x-auth-cert-subject", b"CN=bob,O=panescope")]:
        assert _both(cert_headers(px["alice"]), extra=[extra]) == REFUSED, extra[0]


def at_length(pem: str, n: int) -> str:
    """``pem`` encoded to at most ``n`` characters, as near as can be, by encoding more than needed."""
    v = escaped(pem)
    i = v.index("CERTIFICATE-----") - len("-----BEGIN%20")      # plain characters from here: "-----BEGIN"
    out, rest = v[:i], v[i:]
    while len(out) + len(rest) + 2 <= n:
        if rest[0] == "%":
            out, rest = out + rest[:3], rest[3:]
        else:
            out, rest = out + f"%{ord(rest[0]):02X}", rest[1:]
    return out + rest


def test_a_certificate_header_past_the_limit_is_refused(px):
    wide = big_leaf(px)
    fits = at_length(wide, security.MAX_CERT_HEADER)
    assert security.MAX_CERT_HEADER - 1 <= len(fits) <= security.MAX_CERT_HEADER
    assert _both({**cert_headers(None), "X-Auth-Cert": fits})[0] == 200
    over = at_length(wide, security.MAX_CERT_HEADER + 2)
    assert len(over) > security.MAX_CERT_HEADER
    assert _both({**cert_headers(None), "X-Auth-Cert": over}) == REFUSED


def big_leaf(px) -> str:
    """A device certificate of alice's name with an RSA-4096 key and 20 long names in it."""
    from cryptography.hazmat.primitives.asymmetric import rsa
    with cert.open_ca() as c:
        key, issuer = c.key, c.cert.subject
    now = dt.datetime.now(dt.timezone.utc)
    names = [x509.DNSName(f"{'n' * 50}{i:02d}.example.test") for i in range(20)]
    return (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "panescope"),
                                     x509.NameAttribute(NameOID.COMMON_NAME, "alice")]))
            .issuer_name(issuer).public_key(rsa.generate_private_key(65537, 4096).public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode())


def test_the_certificate_header_counts_only_behind_the_secret_and_is_never_logged(px, caplog):
    h = cert_headers(px["alice"])
    with caplog.at_level("DEBUG"):
        assert _run(PROXY, _scope(headers={k: v for k, v in h.items() if k != "X-Panescope-Secret"}))[0] == 401
        assert _run(PROXY, _scope(headers={**h, "X-Panescope-Secret": "x" * 40}))[0] == 403
        assert _both(h)[0] == 200
        assert _both({**h, "X-Auth-Cert": h["X-Auth-Cert"][:-9]}) == REFUSED
        assert _both(cert_headers(px["gone"], "CN=old-phone,O=panescope")) == REFUSED
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "BEGIN" not in logged and px["alice"].splitlines()[1] not in logged


def test_without_the_keys_the_certificate_header_is_ignored(pki, toml):  # noqa: F811
    toml("")
    for value in ("garbage", escaped((pki["revoked"] / "cert.pem").read_text())):
        assert _both({**cert_headers(None), "X-Auth-Cert": value}) == \
            (200, "accept", {"identity": "cert:alice", "auth": "cert", "scope": "full"})
        assert _both({**BARE, "Origin": ORIGIN, "X-Auth-Cert": value}) == REFUSED        # names nobody


def test_the_whole_app_refuses_after_a_revoke_with_no_restart(px):
    c = TestClient(create_app(PROXY))
    h = cert_headers(px["alice"])
    assert c.get("/api/whoami", headers=h).json() == {"email": "cert:alice", "via": "cert", "mode": "proxy"}
    cert.revoke("alice", out=io.StringIO())
    for path in ("/api/whoami", "/", "/code/"):
        assert c.get(path, headers=h).status_code == 403, path
    assert c.get("/api/whoami", headers=GOOD).status_code == 200


def test_the_open_hub_routes_need_no_certificate_but_check_one_that_comes(px):
    from panescope.security import GateMiddleware
    import asyncio

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mw = GateMiddleware(inner, PROXY, hub=True)

    def join(headers) -> int:
        out: list = []

        async def receive():
            return {"type": "http.request"}

        async def send(m):
            out.append(m)
        asyncio.run(mw(_scope(method="POST", path="/hub/join",
                              headers={**headers, "Content-Type": "application/json"}), receive, send))
        return out[0]["status"]

    def bare(h):
        return {k: v for k, v in h.items() if k != "Origin"}
    assert join(BARE) == 200
    assert join({**BARE, "X-Auth-Cert": "", "X-Auth-Cert-Subject": ""}) == 200
    assert join(bare(cert_headers(px["alice"]))) == 200
    assert join(bare(cert_headers(px["alice"], None))) == 403
    assert join(bare(cert_headers(px["gone"], "CN=old-phone,O=panescope"))) == 403
