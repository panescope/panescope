"""Built-in Google login for standalone mode (P42 session part, P43).

On when ``[auth] google_client_id`` is set in ``standalone`` (``config.google_enabled``); a
request without a client certificate (the TLS context is ``CERT_OPTIONAL``, P49) then needs the
session cookie this module issues. ``GateMiddleware`` dispatches the three routes here
(exact paths, after its TLS-scope check, P38 b) and asks ``session`` for every other request:

* ``GET /auth/login``: a fresh ``state``, ``nonce`` and PKCE verifier go into the short-lived
  signed cookie ``__Host-panescope-login`` (10 min); ``state`` is also kept server-side and is
  single-use. 302 to Google's authorization endpoint (code flow, S256).
* ``GET /auth/callback``: the cookie's signature and age, ``state`` (query = cookie, and still
  pending), then the code is exchanged (with the client secret and the verifier) and the
  ``id_token`` is verified with ``cryptography`` against the provider's JWKS (cached one hour,
  refetched on an unknown ``kid``): RS256 signature, ``iss``, ``aud`` (and ``azp``), ``exp``,
  ``iat``, ``nonce``, ``email_verified`` true, the email on the allow-list. Then a session.
* ``POST /auth/logout``: Origin must be ``[server] origin`` (D8b, D24); ends the session.

The session cookie ``__Host-panescope`` (Secure, HttpOnly, SameSite=Lax, Path=/) is an HMAC-
signed (per-process key) value with the server-side session id, the email and the issue time.
A session lives 12 h and ends at logout, at expiry, or when its email leaves
``[auth] google_emails``, which is re-read from the toml whenever the file changes and is
looked at on every request and, while websockets are open, every 0.5 s. A session found off the
list is deleted for good; so is every session while the file does not parse (fail closed). An
email removed and put back with nothing looking in between keeps its sessions. Sessions live in
memory: a restart signs everyone out. ``generation`` changes on each of those events so ``revocation.SocketWatcher``
closes the session's websockets within its interval (P40 (3) applied to sessions).

``Provider`` holds Google's endpoints; tests inject a fake one (an ``httpx`` transport).
Everything runs on the event loop only.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
import tomllib
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from . import config

log = logging.getLogger("panescope.security")
audit_log = logging.getLogger("panescope.audit")

SESSION_COOKIE = "__Host-panescope"
LOGIN_COOKIE = "__Host-panescope-login"
SESSION_S = 12 * 3600
LOGIN_S = 600
LEEWAY_S = 60
MAX_PENDING = 1024
MAX_SESSIONS = 4096
PATHS = ("/auth/login", "/auth/callback", "/auth/logout")


@dataclass
class Provider:
    authorization_endpoint: str = "https://accounts.google.com/o/oauth2/v2/auth"
    token_endpoint: str = "https://oauth2.googleapis.com/token"
    jwks_uri: str = "https://www.googleapis.com/oauth2/v3/certs"
    issuers: tuple[str, ...] = ("https://accounts.google.com", "accounts.google.com")
    transport: Any = None  # an httpx transport (tests); None = the network
    timeout: float = 10.0

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self.transport, timeout=self.timeout, follow_redirects=False)


class LoginRefused(Exception):
    """Why a login was refused (logged; the browser sees a generic page)."""


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


def _b64d(s: str) -> bytes:
    if not isinstance(s, str) or not all(c.isalnum() or c in "-_" for c in s):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# -- JWKS and the id_token ----------------------------------------------------------------

class JWKS:
    TTL = 3600.0
    MIN_REFRESH = 30.0  # an unknown kid refetches at most this often

    def __init__(self, provider: Provider, now: Callable[[], float] = time.monotonic) -> None:
        self._p, self._now = provider, now
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched: float | None = None

    async def _fetch(self) -> None:
        self._fetched = self._now()
        async with self._p.client() as c:
            r = await c.get(self._p.jwks_uri)
        r.raise_for_status()
        keys: dict[str, rsa.RSAPublicKey] = {}
        for k in r.json().get("keys", []):
            if (k.get("kty") != "RSA" or k.get("alg", "RS256") != "RS256" or k.get("use", "sig") != "sig"
                    or not isinstance(k.get("kid"), str)):
                continue
            n, e = (int.from_bytes(_b64d(k[x]), "big") for x in ("n", "e"))
            if n.bit_length() >= 2048:
                keys[k["kid"]] = rsa.RSAPublicNumbers(e, n).public_key()
        self._keys = keys

    async def key(self, kid: str) -> rsa.RSAPublicKey:
        age = None if self._fetched is None else self._now() - self._fetched
        if age is None or age > self.TTL or (kid not in self._keys and age >= self.MIN_REFRESH):
            try:
                await self._fetch()
            except Exception as e:  # noqa: BLE001
                raise LoginRefused(f"JWKS fetch failed: {type(e).__name__}") from None
        if kid not in self._keys:
            raise LoginRefused(f"unknown kid {kid!r}")
        return self._keys[kid]


async def verify_id_token(token: str, *, jwks: JWKS, client_id: str, issuers: tuple[str, ...],
                          nonce: str, now: float) -> dict:
    """The verified claims, or ``LoginRefused``."""
    try:
        h64, p64, s64 = token.split(".")
        header, claims, sig = json.loads(_b64d(h64)), json.loads(_b64d(p64)), _b64d(s64)
    except Exception:  # noqa: BLE001
        raise LoginRefused("malformed id_token") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise LoginRefused("malformed id_token")
    if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
        raise LoginRefused(f"id_token alg {header.get('alg')!r}")
    key = await jwks.key(header["kid"])
    try:
        key.verify(sig, f"{h64}.{p64}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        raise LoginRefused("bad id_token signature") from None
    if claims.get("iss") not in issuers:
        raise LoginRefused(f"iss {claims.get('iss')!r}")
    aud = claims.get("aud")
    if not (aud == client_id or (isinstance(aud, list) and aud == [client_id])):
        raise LoginRefused(f"aud {aud!r}")
    if "azp" in claims and claims["azp"] != client_id:
        raise LoginRefused(f"azp {claims['azp']!r}")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp <= now - LEEWAY_S:
        raise LoginRefused("id_token expired")
    if not isinstance(iat, (int, float)) or isinstance(iat, bool) or iat > now + LEEWAY_S:
        raise LoginRefused("id_token iat in the future")
    got = claims.get("nonce")
    if not isinstance(got, str) or not hmac.compare_digest(got.encode(), nonce.encode()):
        raise LoginRefused("nonce mismatch")
    if claims.get("email_verified") is not True:
        raise LoginRefused("email not verified")
    if not isinstance(claims.get("email"), str) or "@" not in claims["email"]:
        raise LoginRefused("no email")
    return claims


# -- the allow-list, re-read when the toml changes -----------------------------------------

class AllowList:
    def __init__(self, emails: list[str] | None = None) -> None:
        self._fixed = None if emails is None else frozenset(e.lower() for e in emails)
        self._key: Any = object()
        self._emails: frozenset[str] = frozenset()
        self.generation = 0

    def emails(self) -> frozenset[str]:
        if self._fixed is not None:
            return self._fixed
        path, _ = config.config_path()
        try:
            st = os.stat(path)
            key: Any = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            key = "missing"
        if key != self._key:
            self._key = key
            self.generation += 1
            try:
                doc = tomllib.loads(path.read_text("utf-8")) if key != "missing" else {}
                raw = doc.get("auth", {}).get("google_emails", [])
                self._emails = frozenset(e.lower() for e in config._str_list(raw, "auth.google_emails"))
            except Exception as e:  # noqa: BLE001 - fail closed until the file parses again
                self._emails = frozenset()
                log.error("google: allow-list unreadable, refusing every session: %s", e)
        return self._emails

    def __contains__(self, email: str) -> bool:
        return email.lower() in self.emails()


# -- sessions ------------------------------------------------------------------------------

@dataclass
class Session:
    email: str
    issued: int
    expires: float


@dataclass
class GoogleAuth:
    client_id: str
    client_secret: str
    origin: str
    allow: AllowList
    provider: Provider = field(default_factory=Provider)
    now: Callable[[], float] = time.time

    def __post_init__(self) -> None:
        if not self.origin.startswith("https://"):
            raise config.ConfigError(f"Google login needs an https:// [server] origin (got {self.origin})")
        self._key = secrets.token_bytes(32)
        self._sessions: dict[str, Session] = {}
        self._pending: dict[str, float] = {}  # state -> expiry; single use
        self._generation = 0
        self.jwks = JWKS(self.provider)

    @classmethod
    def from_config(cls, settings: config.Settings, provider: Provider | None = None) -> "GoogleAuth":
        emails = config.value("auth.google_emails")
        if not emails:
            raise config.ConfigError("auth.google_client_id is set but auth.google_emails is empty")
        return cls(config.value("auth.google_client_id"), config.google_secret(), settings.allowed_origin,
                   AllowList(), provider or Provider())

    # -- signed values ----------------------------------------------------------------
    def _sign(self, purpose: str, data: dict) -> str:
        body = _b64e(json.dumps(data, separators=(",", ":")).encode())
        mac = hmac.new(self._key, f"{purpose}.{body}".encode(), hashlib.sha256).digest()
        return f"{body}.{_b64e(mac)}"

    def _unsign(self, purpose: str, value: str | None) -> dict | None:
        try:
            body, mac = value.split(".")  # type: ignore[union-attr]
            want = hmac.new(self._key, f"{purpose}.{body}".encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(_b64d(mac), want):
                return None
            data = json.loads(_b64d(body))
        except Exception:  # noqa: BLE001
            return None
        return data if isinstance(data, dict) else None

    # -- sessions ---------------------------------------------------------------------
    def generation(self) -> tuple[int, int]:
        """Changes on logout, expiry and allow-list edits (for ``SocketWatcher``)."""
        now = self.now()
        for sid in [k for k, s in self._sessions.items() if s.expires <= now]:
            del self._sessions[sid]
            self._generation += 1
        self.allow.emails()
        return self._generation, self.allow.generation

    def check(self, sid: str) -> str | None:
        """``None`` while the session may pass, else why not."""
        s = self._sessions.get(sid)
        if s is None:
            return "session ended"
        if s.expires <= self.now():
            return "session expired"
        if s.email not in self.allow:
            del self._sessions[sid]  # killed: adding the email back later does not revive it (P42)
            self._generation += 1
            return f"{s.email} not on the allow-list"
        return None

    def session(self, scope) -> tuple[str, str] | None:
        """(email, sid) of a valid session cookie, else None."""
        vals = _cookies(scope).get(SESSION_COOKIE, [])
        if len(vals) != 1:
            return None
        data = self._unsign("session", vals[0])
        if data is None:
            return None
        sid = data.get("sid")
        s = self._sessions.get(sid) if isinstance(sid, str) else None
        if s is None or data.get("email") != s.email or data.get("iat") != s.issued:
            return None
        if self.check(sid) is not None:
            return None
        return s.email, sid

    def _new_session(self, email: str) -> str:
        now = self.now()
        if len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=lambda k: self._sessions[k].issued)
            del self._sessions[oldest]
            self._generation += 1
        sid = secrets.token_urlsafe(32)
        self._sessions[sid] = Session(email, int(now), now + SESSION_S)
        return self._sign("session", {"sid": sid, "email": email, "iat": int(now)})

    # -- routes -----------------------------------------------------------------------
    async def handle(self, scope, receive, send) -> None:
        path, method = scope.get("path"), scope.get("method")
        if path == "/auth/logout":
            if method != "POST":
                return await _respond(send, 405, b"method not allowed", "text/plain", [(b"allow", b"POST")])
            return await self._logout(scope, send)
        if method != "GET":
            return await _respond(send, 405, b"method not allowed", "text/plain", [(b"allow", b"GET")])
        if path == "/auth/login":
            return await self._login(send)
        try:
            email = await self._callback(scope)
        except LoginRefused as e:
            log.warning("google: login refused from %s: %s", (scope.get("client") or ("?",))[0], e)
            return await _respond(send, 403, login_page("Sign-in was refused."), extra=[_clear(LOGIN_COOKIE)])
        cookie = self._new_session(email)
        audit_log.info("%s auth.login %s", email, json.dumps({"via": "google"}))
        await _respond(send, 303, b"", "text/plain", [
            (b"location", b"/"), _clear(LOGIN_COOKIE),
            (b"set-cookie", f"{SESSION_COOKIE}={cookie}; Path=/; Secure; HttpOnly; SameSite=Lax; "
                            f"Max-Age={SESSION_S}".encode())])

    async def _login(self, send) -> None:
        now = self.now()
        for s in [k for k, exp in self._pending.items() if exp <= now]:
            del self._pending[s]
        while len(self._pending) >= MAX_PENDING:
            del self._pending[next(iter(self._pending))]
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        self._pending[state] = now + LOGIN_S
        challenge = _b64e(hashlib.sha256(verifier.encode("ascii")).digest())
        q = urlencode({"response_type": "code", "client_id": self.client_id, "redirect_uri": self.redirect_uri,
                       "scope": "openid email", "state": state, "nonce": nonce, "code_challenge": challenge,
                       "code_challenge_method": "S256", "prompt": "select_account"})
        cookie = self._sign("login", {"state": state, "nonce": nonce, "verifier": verifier, "t": int(now)})
        await _respond(send, 302, b"", "text/plain", [
            (b"location", f"{self.provider.authorization_endpoint}?{q}".encode()),
            (b"set-cookie", f"{LOGIN_COOKIE}={cookie}; Path=/; Secure; HttpOnly; SameSite=Lax; "
                            f"Max-Age={LOGIN_S}".encode())])

    @property
    def redirect_uri(self) -> str:
        return f"{self.origin}/auth/callback"

    async def _callback(self, scope) -> str:
        q = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        one = lambda k: q[k][0] if len(q.get(k, [])) == 1 else None  # noqa: E731
        if one("error"):
            raise LoginRefused(f"provider error {one('error')!r}")
        code, state = one("code"), one("state")
        vals = _cookies(scope).get(LOGIN_COOKIE, [])
        login = self._unsign("login", vals[0]) if len(vals) == 1 else None
        if login is None:
            raise LoginRefused("missing or bad login cookie")
        now = self.now()
        if not isinstance(login.get("t"), int) or not 0 <= now - login["t"] <= LOGIN_S:
            raise LoginRefused("login cookie expired")
        if not code or not state or not isinstance(login.get("state"), str) \
                or not hmac.compare_digest(state.encode(), login["state"].encode()):
            raise LoginRefused("state mismatch")
        exp = self._pending.pop(state, None)
        if exp is None or exp <= now:
            raise LoginRefused("state not pending (replayed or expired)")
        try:
            async with self.provider.client() as c:
                r = await c.post(self.provider.token_endpoint, data={
                    "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
                    "client_id": self.client_id, "client_secret": self.client_secret,
                    "code_verifier": login["verifier"]}, headers={"accept": "application/json"})
            token = r.json().get("id_token") if r.status_code == 200 else None
        except Exception as e:  # noqa: BLE001
            raise LoginRefused(f"token exchange failed: {type(e).__name__}") from None
        if not isinstance(token, str):
            raise LoginRefused(f"token endpoint answered {r.status_code} without an id_token")
        claims = await verify_id_token(token, jwks=self.jwks, client_id=self.client_id,
                                       issuers=self.provider.issuers, nonce=login["nonce"], now=self.now())
        email = claims["email"].lower()
        if email not in self.allow:
            raise LoginRefused(f"{email} not on the allow-list")
        return email

    async def _logout(self, scope, send) -> None:
        origin = (_header(scope, b"origin") or "").rstrip("/")
        if not hmac.compare_digest(origin.encode("latin-1"), self.origin.encode("latin-1")):
            log.warning("google: logout refused: bad origin %r", origin)
            return await _respond(send, 403, b'{"detail":"forbidden origin"}', "application/json")
        s = self.session(scope)
        if s is not None:
            del self._sessions[s[1]]
            self._generation += 1
            audit_log.info("%s auth.logout %s", s[0], json.dumps({"via": "google"}))
        await _respond(send, 200, b'{"ok":true}', "application/json", [_clear(SESSION_COOKIE)])


# -- helpers -------------------------------------------------------------------------------

def _header(scope, name: bytes) -> str | None:
    for k, v in scope.get("headers", []):
        if k == name:
            return v.decode("latin-1")
    return None


def _cookies(scope) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for k, v in scope.get("headers", []):
        if k == b"cookie":
            for part in v.decode("latin-1").split(";"):
                name, sep, val = part.strip().partition("=")
                if sep:
                    out.setdefault(name, []).append(val.strip())
    return out


def _clear(name: str) -> tuple[bytes, bytes]:
    return b"set-cookie", f"{name}=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0".encode()


_PAGE_HEADERS = [
    (b"cache-control", b"no-store"), (b"referrer-policy", b"no-referrer"), (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; "
                                 b"frame-ancestors 'none'; base-uri 'none'"),
]


async def _respond(send, status: int, body: bytes, ctype: str = "text/html; charset=utf-8",
                   extra: list | None = None) -> None:
    headers = [(b"content-type", ctype.encode()), (b"content-length", str(len(body)).encode()),
               *_PAGE_HEADERS, *(extra or [])]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


# The pages served without the SPA (this login page, ``refusal.page``): one look, no script.
PAGE_STYLE = ("body{font:16px system-ui,sans-serif;background:#111;color:#eee;display:grid;place-items:center;"
              "min-height:100vh;margin:0}main{padding:2rem;text-align:center}a{display:inline-block;padding:.7rem 1.4rem;"
              "border-radius:6px;background:#2a6df4;color:#fff;text-decoration:none}.m{color:#f88}")


def login_page(message: str = "") -> bytes:
    """The page a browser without a certificate or session sees; no SPA, no script."""
    name = html.escape(config.instance_name())
    msg = f"<p class=m>{html.escape(message)}</p>" if message else ""
    return (f"<!doctype html><html lang=en><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{name} · sign in</title>"
            f"<style>{PAGE_STYLE}</style>"
            f"<main><h1>{name}</h1>{msg}<p><a href=/auth/login>Sign in with Google</a></p>"
            "<p><small>Or use a device certificate.</small></p></main></html>").encode()


async def login_page_response(send) -> None:
    await _respond(send, 401, login_page())
