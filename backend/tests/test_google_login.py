"""P42 session part, P43: built-in Google login, against a fake OIDC provider.

The provider is an ``httpx.MockTransport`` (JWKS + token endpoint, its own RSA keys): no test
talks to Google. ASGI-level tests run the app through ``TestClient`` on ``https://testserver``
with a wrapper that adds the TLS scope extension without a certificate; the websocket tests
run a real TLS uvicorn with ``CERT_OPTIONAL`` on 127.0.0.1:<ephemeral> (never 0.0.0.0 or
a LAN address). Temp $HOME, CA and toml come from the standalone tests' fixtures.
"""
from __future__ import annotations

import base64
import hashlib
import json
import socket
import ssl
import threading
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect as ws_connect

from panescope import config, oidc, tls, tlsctx
from panescope.cli import serve as serve_cmd
from panescope.config import Settings
from panescope.main import create_app
from panescope.security import GateMiddleware
from tests.conftest import ORIGIN, SECRET
from tests.test_revoke_ws import _closed_within, _still_open
from tests.test_standalone_auth import STANDALONE, _pem, _scope, sa  # noqa: F401
from tests.test_tls_server import _client, ca, home, pki, toml  # noqa: F401  (fixtures)

CLIENT_ID = "test-client.apps.googleusercontent.com"
CLIENT_SECRET = "s3cret-for-tests"
ALICE = "alice@example.com"
LIMIT = 2.0


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _jwk(key: rsa.RSAPrivateKey, kid: str) -> dict:
    n = key.public_key().public_numbers()
    return {"kty": "RSA", "alg": "RS256", "use": "sig", "kid": kid,
            "n": _b64(n.n.to_bytes((n.n.bit_length() + 7) // 8, "big")), "e": _b64(n.e.to_bytes(3, "big"))}


class FakeGoogle:
    """Authorization server: ``authorize`` stands in for the browser at Google, the transport
    answers the backend's JWKS and token requests. ``claims``/``header``/``sign_with`` shape the
    next id_token."""

    ISS = "https://accounts.google.com"

    def __init__(self):
        self.keys = {"k1": rsa.generate_private_key(public_exponent=65537, key_size=2048)}
        self.codes: dict[str, dict] = {}
        self.jwks_fetches = 0
        self.token_requests: list[dict] = []
        self.provider = oidc.Provider(authorization_endpoint="https://fake.test/auth",
                                      token_endpoint="https://fake.test/token",
                                      jwks_uri="https://fake.test/certs",
                                      transport=httpx.MockTransport(self._handle))

    def _handle(self, req: httpx.Request) -> httpx.Response:
        if req.url.path == "/certs":
            self.jwks_fetches += 1
            return httpx.Response(200, json={"keys": [_jwk(k, kid) for kid, k in self.keys.items()]})
        if req.url.path == "/token" and req.method == "POST":
            form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
            self.token_requests.append(form)
            grant = self.codes.get(form.get("code"))  # codes stay valid: our state check must refuse replays
            if (grant is None or form.get("client_secret") != CLIENT_SECRET or form.get("client_id") != CLIENT_ID
                    or _b64(hashlib.sha256(form.get("code_verifier", "").encode()).digest()) != grant["challenge"]
                    or form.get("redirect_uri") != f"{ORIGIN}/auth/callback"):
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"id_token": grant["id_token"], "access_token": "x"})
        return httpx.Response(404)

    def id_token(self, claims: dict, kid="k1", sign_with=None, alg="RS256") -> str:
        h = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
        p = _b64(json.dumps(claims).encode())
        key = sign_with or self.keys[kid]
        sig = key.sign(f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{h}.{p}.{_b64(sig)}"

    def authorize(self, location: str, *, email=ALICE, tamper=None, **token_kw) -> tuple[str, str]:
        """The user picks ``email`` at Google; (code, state) for the redirect back."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        assert q["response_type"] == "code" and q["client_id"] == CLIENT_ID
        assert q["code_challenge_method"] == "S256" and q["redirect_uri"] == f"{ORIGIN}/auth/callback"
        now = int(time.time())
        claims = {"iss": self.ISS, "aud": CLIENT_ID, "azp": CLIENT_ID, "sub": "1234", "email": email,
                  "email_verified": True, "iat": now, "exp": now + 3600, "nonce": q["nonce"]}
        if tamper:
            tamper(claims)
        code = f"code-{len(self.codes)}"
        self.codes[code] = {"challenge": q["code_challenge"], "id_token": self.id_token(claims, **token_kw)}
        return code, q["state"]


def _tls_only(app, chain=()):
    """The TLS extension uvicorn's P39 protocols add, here without a client certificate."""
    async def wrapped(scope, receive, send):
        if scope["type"] in ("http", "websocket"):
            scope = {**scope, "extensions": {**(scope.get("extensions") or {}),
                                             "tls": {"client_cert_chain": list(chain), "client_cert_error": None}}}
        await app(scope, receive, send)
    return wrapped


@pytest.fixture
def fake():
    return FakeGoogle()


@pytest.fixture
def g(sa, fake):
    return oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList([ALICE]), fake.provider)


@pytest.fixture
def client(g):
    return TestClient(_tls_only(create_app(STANDALONE, google=g)), base_url="https://testserver",
                      follow_redirects=False)


def _login(c, fake, *, state=None, **kw) -> httpx.Response:
    r = c.get("/auth/login")
    assert r.status_code == 302 and "__Host-panescope-login=" in r.headers["set-cookie"]
    code, st = fake.authorize(r.headers["location"], **kw)
    return c.get("/auth/callback", params={"code": code, "state": st if state is None else state})


def _session_cookie(r: httpx.Response) -> str:
    for v in r.headers.get_list("set-cookie"):
        if v.startswith("__Host-panescope="):
            return v.split(";")[0].split("=", 1)[1]
    raise AssertionError(f"no session cookie in {r.headers.get_list('set-cookie')}")


def _whoami(c, cookie=None):
    h = {"Cookie": f"__Host-panescope={cookie}"} if cookie is not None else {}
    c.cookies.clear()
    return c.get("/api/whoami", headers=h)


# ------------------------------------------------------------------ the happy path

def test_login_gives_a_session_with_the_email_and_audits_it(client, fake, caplog):
    with caplog.at_level("INFO", logger="panescope.audit"):
        r = _login(client, fake)
        assert r.status_code == 303 and r.headers["location"] == "/"
        cookie = _session_cookie(r)
        attrs = next(v for v in r.headers.get_list("set-cookie") if v.startswith("__Host-panescope="))
        for a in ("Path=/", "Secure", "HttpOnly", "SameSite=Lax", "Max-Age=43200"):
            assert a in attrs
        assert "Domain" not in attrs
        assert _whoami(client, cookie).json() == {"email": ALICE, "via": "google", "mode": "standalone"}
        m = client.post("/api/nothing", json={}, headers={"Origin": ORIGIN, "Cookie": f"__Host-panescope={cookie}"})
        assert m.status_code in (404, 405)
    lines = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert f'{ALICE} auth.login {{"via": "google"}}' in lines
    assert f"{ALICE} POST /api/nothing" in lines
    req = fake.token_requests[-1]
    assert req["grant_type"] == "authorization_code" and req["code_verifier"]


def test_jwks_refetched_on_a_rotated_key(client, g, fake):
    assert _login(client, fake).status_code == 303 and fake.jwks_fetches == 1
    fake.keys = {"k2": rsa.generate_private_key(public_exponent=65537, key_size=2048)}
    g.jwks.MIN_REFRESH = 0
    assert _login(client, fake, kid="k2").status_code == 303
    assert fake.jwks_fetches == 2


# ------------------------------------------------------------------ refused logins

def _forge(fake):
    return {"sign_with": rsa.generate_private_key(public_exponent=65537, key_size=2048)}


WHY = {"forged signature": "bad id_token signature", "wrong aud": "aud", "wrong azp": "azp", "wrong iss": "iss",
       "expired": "expired", "iat in the future": "iat", "wrong nonce": "nonce mismatch",
       "no nonce": "nonce mismatch", "email_verified false": "not verified", "email_verified string": "not verified",
       "email not allowed": "not on the allow-list", "alg HS256": "alg 'HS256'"}

REFUSED = {
    "forged signature": lambda f: _forge(f),
    "wrong aud": lambda f: {"tamper": lambda c: c.update(aud="other-client")},
    "wrong azp": lambda f: {"tamper": lambda c: c.update(azp="other-client")},
    "wrong iss": lambda f: {"tamper": lambda c: c.update(iss="https://evil.example")},
    "expired": lambda f: {"tamper": lambda c: c.update(exp=int(time.time()) - 120)},
    "iat in the future": lambda f: {"tamper": lambda c: c.update(iat=int(time.time()) + 600)},
    "wrong nonce": lambda f: {"tamper": lambda c: c.update(nonce="not-the-nonce")},
    "no nonce": lambda f: {"tamper": lambda c: c.pop("nonce")},
    "email_verified false": lambda f: {"tamper": lambda c: c.update(email_verified=False)},
    "email_verified string": lambda f: {"tamper": lambda c: c.update(email_verified="true")},
    "email not allowed": lambda f: {"email": "mallory@example.com"},
    "alg HS256": lambda f: {"alg": "HS256"},
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_bad_id_tokens_are_refused(client, fake, case, caplog):
    with caplog.at_level("WARNING", logger="panescope.security"):
        r = _login(client, fake, **REFUSED[case](fake))
    assert r.status_code == 403 and "Sign-in was refused" in r.text
    assert not any(v.startswith("__Host-panescope=") and "Max-Age=0" not in v
                   for v in r.headers.get_list("set-cookie"))
    assert "login refused from testclient: " in caplog.text and WHY[case] in caplog.text
    assert _whoami(client).status_code == 403


def test_unknown_kid_refused_after_a_refetch(client, g, fake):
    assert _login(client, fake).status_code == 303
    g.jwks.MIN_REFRESH = 0
    before = fake.jwks_fetches
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert _login(client, fake, kid="k9", sign_with=stranger).status_code == 403
    assert fake.jwks_fetches == before + 1


def test_state_replayed_missing_or_mismatched(client, g, fake, caplog):
    r = client.get("/auth/login")
    code, state = fake.authorize(r.headers["location"])
    login_cookie = client.cookies.get("__Host-panescope-login")

    def callback(params, cookie=login_cookie):
        client.cookies.clear()
        if cookie is not None:
            client.cookies.set("__Host-panescope-login", cookie)
        caplog.clear()
        with caplog.at_level("WARNING", logger="panescope.security"):
            r = client.get("/auth/callback", params=params)
        return r.status_code, caplog.text

    st, why = callback({"code": code, "state": "x" + state})
    assert st == 403 and "state mismatch" in why
    st, why = callback({"code": code})
    assert st == 403 and "state mismatch" in why
    st, why = callback({"code": code, "state": state}, cookie=None)
    assert st == 403 and "login cookie" in why
    other = oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList([ALICE]), fake.provider)
    forged = other._sign("login", {"state": state, "nonce": "n", "verifier": "v", "t": int(time.time())})
    st, why = callback({"code": code, "state": state}, cookie=forged)
    assert st == 403 and "login cookie" in why
    # none of the above consumed the state; the real callback works once, a replay is refused
    assert callback({"code": code, "state": state})[0] == 303
    st, why = callback({"code": code, "state": state})
    assert st == 403 and "replayed" in why


def test_login_cookie_expires(client, g, fake):
    r = client.get("/auth/login")
    code, state = fake.authorize(r.headers["location"])
    t = time.time()
    g.now = lambda: t + oidc.LOGIN_S + 5
    assert client.get("/auth/callback", params={"code": code, "state": state}).status_code == 403


def test_provider_error_and_wrong_methods(client):
    assert client.get("/auth/callback", params={"error": "access_denied"}).status_code == 403
    assert client.post("/auth/login", headers={"Origin": ORIGIN}).status_code == 405
    assert client.get("/auth/logout").status_code == 405


# ------------------------------------------------------------------ the session cookie

def test_tampered_or_foreign_session_cookie_is_refused(client, g, fake):
    cookie = _session_cookie(_login(client, fake))
    assert _whoami(client, cookie).status_code == 200
    body, mac = cookie.split(".")
    data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    evil = _b64(json.dumps({**data, "email": "mallory@example.com"}, separators=(",", ":")).encode())
    assert _whoami(client, f"{evil}.{mac}").status_code == 403
    assert _whoami(client, cookie[:-2] + ("AA" if cookie[-2:] != "AA" else "BB")).status_code == 403
    other = oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList([ALICE]), fake.provider)
    assert _whoami(client, other._sign("session", data)).status_code == 403
    assert _whoami(client, "garbage").status_code == 403
    both = {"Cookie": f"__Host-panescope={cookie}; __Host-panescope={cookie}"}
    assert client.get("/api/whoami", headers=both).status_code == 403


def test_session_expires_after_12h(client, g, fake):
    cookie = _session_cookie(_login(client, fake))
    t = time.time()
    g.now = lambda: t + oidc.SESSION_S + 1
    assert _whoami(client, cookie).status_code == 403


def test_logout_needs_the_origin_and_kills_the_cookie(client, fake, caplog):
    cookie = _session_cookie(_login(client, fake))
    h = {"Cookie": f"__Host-panescope={cookie}"}
    client.cookies.clear()
    assert client.post("/auth/logout", headers=h).status_code == 403
    assert client.post("/auth/logout", headers={**h, "Origin": "https://evil.example"}).status_code == 403
    assert _whoami(client, cookie).status_code == 200
    with caplog.at_level("INFO", logger="panescope.audit"):
        r = client.post("/auth/logout", headers={**h, "Origin": ORIGIN})
    assert r.status_code == 200 and "Max-Age=0" in r.headers["set-cookie"]
    assert f'{ALICE} auth.logout {{"via": "google"}}' in caplog.text
    assert _whoami(client, cookie).status_code == 403


def test_mutation_with_a_session_still_needs_the_origin(client, fake):
    cookie = _session_cookie(_login(client, fake))
    h = {"Cookie": f"__Host-panescope={cookie}"}
    client.cookies.clear()
    assert client.post("/api/nothing", json={}, headers=h).json() == {"detail": "forbidden origin"}
    assert client.post("/api/nothing", json={}, headers={**h, "Origin": "https://evil.example"}).status_code == 403


def test_removed_from_the_toml_allow_list(sa, fake, toml):
    toml(f'[auth]\nmode = "standalone"\ngoogle_emails = ["{ALICE}", "bob@example.com"]\n')
    g = oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList(), fake.provider)
    c = TestClient(_tls_only(create_app(STANDALONE, google=g)), base_url="https://testserver", follow_redirects=False)
    cookie = _session_cookie(_login(c, fake))
    assert _whoami(c, cookie).status_code == 200
    toml('[auth]\nmode = "standalone"\ngoogle_emails = ["bob@example.com"]\n')
    assert _whoami(c, cookie).status_code == 403
    toml(f'[auth]\nmode = "standalone"\ngoogle_emails = ["{ALICE}"]\n')  # back on the list: still dead
    assert _whoami(c, cookie).status_code == 403
    cookie = _session_cookie(_login(c, fake))
    assert _whoami(c, cookie).status_code == 200
    toml(f'[auth]\nmode = "standalone"\ngoogle_emails = ["{ALICE}"\n')  # broken: fail closed
    assert _whoami(c, cookie).status_code == 403


# ------------------------------------------------------------------ gate and pages

def test_without_cert_or_cookie_api_403_browser_gets_the_login_page(client):
    assert client.get("/api/whoami").status_code == 403
    r = client.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 401 and "/auth/login" in r.text and "<script" not in r.text
    assert "default-src 'none'" in r.headers["content-security-policy"]


def test_cert_still_works_with_google_on(g, sa):
    leaf = _pem(sa["device"] / "cert.pem")
    mw_res = []

    async def inner(scope, receive, send):
        mw_res.append(dict(scope["state"]))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    import asyncio
    mw = GateMiddleware(inner, STANDALONE, google=g)
    out = []

    async def send(m):
        out.append(m)
    asyncio.run(mw(_scope(client_cert_chain=[leaf]), None, send))
    assert out[0]["status"] == 200 and mw_res == [{"identity": "cert:alice", "auth": "cert", "scope": "full"}]
    asyncio.run(mw(_scope(client_cert_chain=[_pem(sa["revoked"] / "cert.pem")]), None, send))
    assert out[-2]["status"] == 403


def test_auth_routes_need_tls(g):
    c = TestClient(create_app(STANDALONE, google=g), base_url="https://testserver", follow_redirects=False)
    for p in ("/auth/login", "/auth/callback"):
        assert c.get(p).status_code == 403
    assert c.post("/auth/logout", headers={"Origin": ORIGIN}).status_code == 403


def test_proxy_mode_unchanged_with_google_keys(sa, toml, tmp_path):
    f = tmp_path / "gs"
    f.write_text(CLIENT_SECRET)
    f.chmod(0o600)
    toml(f'[auth]\nmode = "proxy"\ngoogle_client_id = "{CLIENT_ID}"\ngoogle_emails = ["{ALICE}"]\n'
         f'google_secret_file = "{f}"\n')
    assert not config.google_enabled()
    c = TestClient(create_app(Settings(SECRET, ORIGIN)), follow_redirects=False)
    assert c.get("/auth/login").status_code == 401
    r = c.get("/auth/login", headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"})
    assert r.status_code != 302 and "location" not in r.headers


# ------------------------------------------------------------------ config and serve

def _google_toml(toml, tmp_path, *, mode=0o600, emails=f'["{ALICE}"]', origin=ORIGIN, secret=True):
    f = tmp_path / "google-secret"
    f.write_text(CLIENT_SECRET + "\n")
    f.chmod(mode)
    toml(f'[auth]\nmode = "standalone"\ngoogle_client_id = "{CLIENT_ID}"\ngoogle_emails = {emails}\n'
         + (f'google_secret_file = "{f}"\n' if secret else "") + f'[server]\norigin = "{origin}"\n')


def test_from_config_and_cert_optional(sa, toml, tmp_path, monkeypatch):
    monkeypatch.delenv("PANESCOPE_ALLOWED_ORIGIN")
    _google_toml(toml, tmp_path)
    assert config.google_enabled()
    g = oidc.GoogleAuth.from_config(config.load_settings())
    assert (g.client_id, g.client_secret, g.redirect_uri) == (CLIENT_ID, CLIENT_SECRET, f"{ORIGIN}/auth/callback")
    plan = serve_cmd.prepare(18765)
    assert plan.uvicorn_kwargs["ssl_context_factory"](None, None).verify_mode == ssl.CERT_OPTIONAL


@pytest.mark.parametrize("kw, match", [
    ({"mode": 0o644}, "0600"), ({"secret": False}, "google_secret_file"),
    ({"emails": "[]"}, "google_emails"), ({"origin": "http://box:8765"}, "https"),
])
def test_bad_google_config_refuses_to_serve(sa, toml, tmp_path, monkeypatch, kw, match):
    monkeypatch.delenv("PANESCOPE_ALLOWED_ORIGIN")
    _google_toml(toml, tmp_path, **kw)
    with pytest.raises(config.ConfigError, match=match):
        serve_cmd.prepare(18765)


# ------------------------------------------------------------------ a real TLS server, CERT_OPTIONAL

class _Serve:
    def __init__(self, app):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        http, ws = tls.protocol_classes()
        cfg = uvicorn.Config(app, http=http, ws=ws, lifespan="off", log_level="critical",
                             ssl_context_factory=tlsctx.uvicorn_factory())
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


def _real_login(s, ctx, fake) -> str:
    with httpx.Client(verify=ctx, base_url=f"https://localhost:{s.port}", timeout=5) as c:
        r = c.get("/auth/login")
        code, state = fake.authorize(r.headers["location"])
        r = c.get("/auth/callback", params={"code": code, "state": state})
        assert r.status_code == 303, r.text
        return _session_cookie(r)


@pytest.mark.parametrize("end", ["logout", "allow-list", "expiry"])
def test_real_tls_session_websocket_closed_when_the_session_ends(sa, fake, toml, end):
    toml(f'[auth]\nmode = "standalone"\ngoogle_emails = ["{ALICE}"]\n')
    g = oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList(), fake.provider)
    nocert = _client(sa)
    with _Serve(create_app(STANDALONE, google=g)) as s:
        cookie = _real_login(s, nocert, fake)
        url = f"wss://localhost:{s.port}/ws/echo"
        hdr = {"Cookie": f"__Host-panescope={cookie}"}
        w = ws_connect(url, ssl=nocert, origin=ORIGIN, additional_headers=hdr, open_timeout=5).__enter__()
        dev = ws_connect(url, ssl=_client(sa, "device"), origin=ORIGIN, open_timeout=5).__enter__()
        try:
            w.send("ping")
            assert w.recv(timeout=5) == "ping"
            if end == "logout":
                with httpx.Client(verify=nocert, timeout=5) as c:
                    r = c.post(f"https://localhost:{s.port}/auth/logout", headers={**hdr, "Origin": ORIGIN})
                assert r.status_code == 200
            elif end == "allow-list":
                toml('[auth]\nmode = "standalone"\ngoogle_emails = ["bob@example.com"]\n')
            else:
                t = time.time()
                g.now = lambda: t + oidc.SESSION_S + 1
            took, code = _closed_within(w, LIMIT)
            assert took <= LIMIT and code == 1008
            assert _still_open(dev, 0.5)  # a certificate socket is untouched
            with pytest.raises(InvalidStatus):
                ws_connect(url, ssl=nocert, origin=ORIGIN, additional_headers=hdr, open_timeout=5)
            with httpx.Client(verify=nocert, timeout=5) as c:
                assert c.get(f"https://localhost:{s.port}/api/whoami", headers=hdr).status_code == 403
        finally:
            w.close()
            dev.close()


def test_real_tls_cert_and_neither(sa, fake, g):
    with _Serve(create_app(STANDALONE, google=g)) as s:
        base = f"https://localhost:{s.port}"
        with httpx.Client(verify=_client(sa, "device"), timeout=5) as c:
            assert c.get(f"{base}/api/whoami").json() == {"email": "cert:alice", "via": "cert", "mode": "standalone"}
        with httpx.Client(verify=_client(sa), timeout=5) as c:
            assert c.get(f"{base}/api/whoami").status_code == 403
            assert c.get(f"{base}/", headers={"Accept": "text/html"}).status_code == 401
        with pytest.raises(InvalidStatus):
            ws_connect(f"wss://localhost:{s.port}/ws/echo", ssl=_client(sa), origin=ORIGIN, open_timeout=5)
        # a revoked device fails the handshake even with CERT_OPTIONAL
        with pytest.raises((ssl.SSLError, httpx.TransportError)):
            with httpx.Client(verify=_client(sa, "revoked"), timeout=5) as c:
                c.get(f"{base}/api/whoami")
