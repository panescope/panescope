import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from panescope.config import ConfigError, load_settings
from tests.conftest import ORIGIN, SECRET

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
