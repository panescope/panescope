"""The auth gate, in two modes (P37, ``settings.auth_mode``).

``standalone`` (P38 b, P40 (2), P42): the backend terminates TLS itself; ``X-Panescope-Secret``
and the ``X-Auth-*`` headers play no part and are never trusted. A scope without the ASGI TLS
extension (``panescope/tls.py``, P39) is refused with 403 whatever its client address (a
websocket is closed before accept, which uvicorn answers with 403). With TLS, the leaf of
``client_cert_chain`` must be present without ``client_cert_error`` and pass
``revocation.Revocation.check`` (CRL, issuer, dates) on every request and websocket open;
the identity is ``cert:<device>`` from its CN (D71). An admitted websocket stays registered
with ``revocation.SocketWatcher``, which closes it when its certificate stops passing (P40 (3));
so does an admitted HTTP request until its response is complete, cut the same way.
Without a certificate, only a Google session (P42, P43, ``panescope/oidc.py``, when
``[auth] google_client_id`` is set) admits the request, as the email (D71) with ``auth`` =
``google``; its websockets and responses in flight are registered with the same watcher and
closed when the session ends. With Google on, the exact paths ``/auth/login``, ``/auth/callback`` and ``/auth/logout``
are answered by ``oidc.GoogleAuth`` before authentication (still TLS only), and a browser
navigation without credentials gets its login page (401). With Google off, such a navigation
gets the readable refusal instead (P49, ``refusal.py``, 403): the TLS context asks for the
certificate as optional, so the handshake no longer refuses on its own and this gate is what
refuses a request without one, on every route; API and websocket clients get the plain 403.
The Origin, content-type, cross-site and audit rules below apply unchanged in both modes.

Both modes: a request or websocket to ``/api`` or ``/ws`` that a browser marks as sent from
another site or from no site at all is refused with 403 (a websocket is closed before accept),
whatever its method and credentials: ``Origin: null`` (a sandboxed document such as a file run
from the viewer, an opaque origin) or a ``Sec-Fetch-Site`` other than ``same-origin`` or
``none``. The browser sends the client certificate on any request to the panel's host, so this
is what keeps a page that is not the panel's own (another site, a link in a mail, the run tab of
an HTML file) from using the API with the user's rights; reading an answer is already barred by
the absence of CORS headers, this also bars the request itself. Other paths (the SPA, ``/code``,
``/auth``) are left alone: a navigation from another site to the SPA must work.

Standalone only (P55): every HTTP response, the gate's refusals, the login pages and the SPA
included, leaves with ``X-Content-Type-Options: nosniff``, ``Referrer-Policy: same-origin``,
``X-Frame-Options: DENY`` and, when the response sets no CSP of its own,
``Content-Security-Policy: frame-ancestors 'none'`` (``_Hardened``). A header the response already
set keeps its value (file previews D56, login pages). Under ``/code/`` the two frame headers are
left out: the editor frames its own pages. No HSTS (P55). Websockets are not touched. ``proxy``
mode adds nothing: the proxy owns these headers.

``proxy`` (D8 — defence in depth behind the reverse proxy's auth gate):

* Every HTTP request and websocket must carry ``X-Panescope-Secret`` (added by
  the reverse proxy); compared in constant time. Deny by default: this applies to
  every path, not just /api and /ws (there is nothing else to serve).
* Websockets must additionally come from ``PANESCOPE_ALLOWED_ORIGIN``.
* Mutating HTTP requests (every method but GET/HEAD/OPTIONS, any case) must also come from that
  Origin (403) and carry ``Content-Type: application/json`` (415; a DELETE
  without a body is exempt from the content-type rule) — D24, CSRF defence.
  One exemption (D54): exactly ``POST /api/files/upload`` must carry
  ``application/octet-stream`` instead of JSON; its Origin check is unchanged.
  Second exemption (D78): everything under ``/code/`` (the VS Code proxy, the only
  handler for that prefix) is free of the content-type rule, keeps the Origin rule,
  and is not audited per request (the proxy audits editor open/close instead).
* The authenticated identity is put on ``request.state.identity``: the email from
  oauth2-proxy (``X-Auth-Email``), or ``cert:<device>`` from a verified client
  certificate (``X-Auth-Cert-Subject`` = nginx ``$ssl_client_s_dn``, sent only when
  ``$ssl_client_verify = SUCCESS``; D7, D71). ``request.state.auth`` says which.
  A request with the secret but neither identity header is refused (403).
* With ``[auth] client_ca`` and ``[auth] crl`` set (off by default), the proxy also sends the
  certificate itself in ``X-Auth-Cert`` (nginx ``$ssl_client_escaped_cert``: PEM, URL-encoded), and
  overwrites that header on every route. ``_proxy_certificate`` then runs standalone's check
  (``revocation.Revocation.check``) on every request and websocket open: a subject without its
  certificate, a certificate without a subject, one that fails the check or whose device or scope is
  not the subject's is refused, an email beside it or not. The connection is registered with the
  watcher by that certificate, also when the email gives the identity, so a revoke closes open
  terminals and downloads with no restart of the proxy. An email alone is as before: not registered.
  The header is never logged nor passed on.
* Mutating requests are logged with that identity (``audit`` for explicit
  per-action records from routers).

Both modes, the certificate's scope: a client certificate whose subject has exactly one
``OU=decisions`` (``panescope cert new <device> --scope decisions``) reaches ``DECISION_ROUTES``
only (exact method and decoded path); every other route, every websocket and ``/code/`` answer 403
(a websocket is closed before accept). A subject without an OU has full access. Any other OU, two
of them, a multi-valued part, or (proxy mode) a subject string with escapes or a dotted type is
refused on every route, and so is any certificate without a readable device name (one CN of the
shape the CA issues), whatever its scope and whatever comes beside it. The
scope is read from the leaf in standalone and from ``X-Auth-Cert-Subject`` in proxy mode, where it
wins over ``X-Auth-Email``; it is put on ``request.state.scope`` (``full`` or ``decisions``).

Both modes, a hub (``[hub] enabled``, off by default): exactly ``POST /hub/join`` and the websocket
``/hub/link`` (exact method and decoded path, ``open_route``) pass without a login, because a member
machine cannot carry one; they authenticate themselves (``hub/server.py``: the invite's one-time
code; the member's key in the link's handshake). The rest of the gate still holds for them: the
secret in proxy mode, TLS in standalone, a credential that comes along must pass and be of full scope
(it is never used), no header only a browser sends, JSON for the join. Every other path, method and
websocket is judged as on an instance without the role (``_open_route``).

On a hub, a machine's address ``/m/<name>/…`` (``machine_path``) is judged by the path behind the
prefix: the cross-site rule, the Origin rule, the content-type rule with its upload exception and
the login page apply to ``/m/<name>/api/…`` exactly as to ``/api/…``; the ``/code/`` exemption never
applies there; a certificate that is not of full scope gets nothing under ``/m/`` (a decisions
certificate included, on every path). The audit line keeps the whole path. Without the role a path
under ``/m/`` is judged as it always was (a page of the SPA).

A member (a stored join, ``panescope join``; none by default) also takes requests from its hub over the link it dialled
out; they enter the app through ``enter_from_link``, never through this gate and never by a header,
with the hub's name plus the identity the hub checked, after the member's own switches. What the hub
asks on its own, with nobody behind it, carries ``COLLECTOR`` in place of an identity: no login can be it
(``reserved_identity``: refused in both modes), and the member serves it ``COLLECTOR_PATHS`` only.

Implemented as a pure ASGI middleware so it covers websockets too (Starlette's
BaseHTTPMiddleware does not see websocket scopes).
"""
from __future__ import annotations

import hmac
import json
import logging
import re
from urllib.parse import unquote

from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import Settings
from .decisions.schema import ID_RE

log = logging.getLogger("panescope.security")
audit_log = logging.getLogger("panescope.audit")

SECRET_HEADER = b"x-panescope-secret"
EMAIL_HEADER = b"x-auth-email"
CERT_HEADER = b"x-auth-cert-subject"  # D7, set by nginx from $ssl_client_s_dn
CERT_PEM_HEADER = b"x-auth-cert"  # the certificate itself, URL-encoded PEM ($ssl_client_escaped_cert)
# The longest value read. The websocket library refuses a header line over 8192 bytes, so a longer
# one could open pages but no terminal; an RSA-4096 certificate takes about 3000.
MAX_CERT_HEADER = 8000
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}  # the methods our routes use (the tests' table)
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}  # D24: every other method is mutating
WS_POLICY_VIOLATION = 1008
UPLOAD_PATH = "/api/files/upload"  # D54 content-type exemption (exact path, POST only)
CODE_PREFIX = "/code/"  # D78: VS Code proxy; Origin checked, content type free, no per-request audit
GOOGLE_PATHS = ("/auth/login", "/auth/callback", "/auth/logout")  # P43, exact paths (oidc.PATHS)
API_PATHS = ("/api", "/ws")  # the cross-site rule: these paths and everything under them
SAME_SITE = ("same-origin", "none")  # the Sec-Fetch-Site values the API accepts (header absent: accepted)
# P55, standalone only: (name, value) added when the response lacks the name.
HARDENING = ((b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"same-origin"))
FRAME_HARDENING = ((b"x-frame-options", b"DENY"), (b"content-security-policy", b"frame-ancestors 'none'"))


def _header(scope: Scope, name: bytes) -> str | None:
    for k, v in scope.get("headers", []):
        if k == name:
            return v.decode("latin-1")
    return None


_DEVICE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")  # device names the CA issues (D66)


def _api_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in API_PATHS)


def cross_site(scope: Scope) -> str | None:
    """Why the browser says this request to ``/api`` or ``/ws`` comes from another site or from an
    opaque origin, or None. A request without the headers (curl, an old browser) passes: the Origin
    rules below still hold for mutations and websockets."""
    if not _api_path(scope.get("path", "")):
        return None
    origin = _header(scope, b"origin")
    if origin is not None and origin.strip().lower() == "null":
        return "origin null"
    site = _header(scope, b"sec-fetch-site")
    if site is not None and site.strip().lower() not in SAME_SITE:
        return f"sec-fetch-site {site.strip()[:32]!r}"
    return None


def cert_device(dn: str) -> str:
    """The device name (CN) from an RFC 2253 DN such as ``O=panescope,CN=alice-laptop``.

    The CA only issues CNs matching ``_DEVICE_RE``; anything else (a CA we did not
    expect, escaped commas, multi-valued RDNs) becomes ``?`` rather than being guessed at.
    """
    cns = [part[3:] for part in dn.split(",") if part.startswith("CN=")]
    if len(cns) == 1 and _DEVICE_RE.fullmatch(cns[0]):
        return cns[0]
    return "?"


# -- certificate scope ------------------------------------------------------------------------
# A client certificate whose subject carries exactly one ``OU=decisions`` is a decisions
# certificate: it reaches DECISION_ROUTES and nothing else. No OU at all: full access. Any other
# OU (another value, two of them, an OU inside a multi-valued RDN) or a subject that cannot be read
# in full refuses the request (fail closed), so a CA that drops or mangles the field never turns
# into full access by accident.

SCOPE_FULL = "full"
SCOPE_DECISIONS = "decisions"
_ID = ID_RE.pattern
# (method, exact decoded path) of everything a decisions certificate may reach. The router matches
# the same decoded path, so the gate and the router never judge two different paths.
DECISION_ROUTES = (
    ("GET", re.compile(r"/api/decisions")),                    # list
    ("POST", re.compile(r"/api/decisions")),                   # post
    ("GET", re.compile(rf"/api/decisions/{_ID}")),             # get
    ("DELETE", re.compile(rf"/api/decisions/{_ID}")),          # withdraw
    ("POST", re.compile(rf"/api/decisions/{_ID}/answer")),
    ("POST", re.compile(rf"/api/decisions/{_ID}/object")),
)
_OU_TYPES = ("OU", "ORGANIZATIONALUNITNAME")
# One RDN of an RFC 4514 DN as nginx prints it ($ssl_client_s_dn): a named type (a dotted OID could
# hide an OU) and a value with no escape, quote, '+' (multi-valued RDN), '#' (hex form) or other
# special character. Anything else is a subject this gate does not read.
_DN_PART = re.compile(r"([A-Za-z][A-Za-z0-9-]*)=([^\\\"+;<>=#][^\\\"+;<>=]*|)")


class Unreadable(ValueError):
    """A certificate subject whose scope cannot be read in full."""


def _scope_of(ous: list) -> str:
    if not ous:
        return SCOPE_FULL
    if len(ous) == 1 and ous[0] == SCOPE_DECISIONS:
        return SCOPE_DECISIONS
    raise Unreadable(f"organizational unit {[str(o)[:40] for o in ous]!r}")


def dn_scope(dn: str) -> str:
    """The scope of an RFC 4514 DN such as ``CN=box,OU=decisions,O=panescope`` (proxy mode)."""
    ous = []
    for part in dn.split(","):
        m = _DN_PART.fullmatch(part)
        if m is None:
            raise Unreadable(f"subject part {part[:40]!r}")
        if m.group(1).upper() in _OU_TYPES:
            ous.append(m.group(2))
    return _scope_of(ous)


def name_scope(name) -> str:
    """The scope of a parsed ``x509.Name`` (standalone mode, and ``panescope cert new``)."""
    from cryptography.x509.oid import NameOID
    ous = []
    for rdn in name.rdns:
        attrs = list(rdn)
        if len(attrs) != 1:
            raise Unreadable("multi-valued subject part")
        if attrs[0].oid == NameOID.ORGANIZATIONAL_UNIT_NAME:
            ous.append(attrs[0].value)
    return _scope_of(ous)


def decision_route(method: str, path: str) -> bool:
    """Whether a decisions certificate may send ``method`` (exact, upper case) to the decoded ``path``."""
    return any(method == m and rx.fullmatch(path) for m, rx in DECISION_ROUTES)


# The identity of the hub's own questions to its machines (``hub/collector.py``), and all it may read
# there: ``GET`` on exactly these. Every identity with its prefix is refused to a login.
COLLECTOR = "panescope:collector"
SUMMARY_PATH, OPEN_DECISIONS_PATH = "/api/system/summary", "/api/decisions/open"
COLLECTOR_PATHS = frozenset({SUMMARY_PATH, OPEN_DECISIONS_PATH})


def reserved_identity(identity: str) -> bool:
    return identity.strip().lower().startswith("panescope:")


def _person(email: str) -> str:
    if reserved_identity(email):
        raise _Refused(403, "a reserved identity")
    return email


def _auth_from_proxy_headers(scope: Scope) -> tuple[str, str, str]:
    """Proxy mode only (D8, D71): (identity, method, scope) from the headers the reverse proxy
    sets, or ``_Refused``. Never called in standalone, where a client could forge them (P42).

    A request with neither header is refused: a proxy that lost them must not let anyone in. A
    certificate subject is read whenever it is sent, beside an email too; a decisions certificate
    is always that certificate's identity, so no other header widens it."""
    email = (_header(scope, EMAIL_HEADER) or "").strip()
    dn = (_header(scope, CERT_HEADER) or "").strip()
    if dn:
        try:
            reach = dn_scope(dn)
        except Unreadable as e:
            raise _Refused(403, f"client certificate subject unreadable: {e}") from None
        device = cert_device(dn)
        if device == "?":  # fail closed, any scope, an email beside it too (as standalone refuses it)
            raise _Refused(403, "client certificate without a readable device name")
        if reach == SCOPE_DECISIONS:
            return f"cert:{device}", "cert", reach
    if email:
        return _person(email), "google", SCOPE_FULL
    if dn:
        return f"cert:{device}", "cert", SCOPE_FULL
    raise _Refused(403, "no identity header", anonymous=True)


# Exactly one PEM block and nothing around it.
_ONE_PEM = re.compile(r"-----BEGIN CERTIFICATE-----\r?\n(?:[A-Za-z0-9+/=]{1,76}\r?\n)+"
                      r"-----END CERTIFICATE-----(?:\r?\n)?")


def _proxy_certificate(scope: Scope, revocation) -> str | None:
    """Proxy mode with ``[auth] client_ca`` and ``crl``: the certificate the proxy handed over (PEM),
    checked and matching ``X-Auth-Cert-Subject``; None when the request names no certificate at all;
    else ``_Refused``. No reason quotes the header."""
    sent = [v for k, v in scope.get("headers", []) if k == CERT_PEM_HEADER]
    dns = [v for k, v in scope.get("headers", []) if k == CERT_HEADER]
    if len(sent) > 1 or len(dns) > 1:
        raise _Refused(403, "a certificate header sent twice")
    value = sent[0].decode("latin-1").strip() if sent else ""
    dn = dns[0].decode("latin-1").strip() if dns else ""
    if not value and not dn:
        return None
    if not value:
        raise _Refused(403, "certificate subject without its certificate (X-Auth-Cert)")
    if not dn:
        raise _Refused(403, "certificate (X-Auth-Cert) without its subject")
    if len(value) > MAX_CERT_HEADER:
        raise _Refused(403, f"X-Auth-Cert longer than {MAX_CERT_HEADER} bytes")
    leaf = unquote(value)  # never unquote_plus: base64 holds "+"
    if not _ONE_PEM.fullmatch(leaf):
        raise _Refused(403, "X-Auth-Cert is not one URL-encoded PEM certificate")
    device, reach = _checked_leaf(revocation, leaf)
    # Read values, never the two DN strings: OpenSSL and cryptography may write one name differently.
    try:
        same = (cert_device(dn), dn_scope(dn)) == (device, reach)
    except Unreadable as e:
        raise _Refused(403, f"client certificate subject unreadable: {e}") from None
    if not same:
        raise _Refused(403, "X-Auth-Cert is not the certificate X-Auth-Cert-Subject names")
    return leaf


def _checked_leaf(revocation, leaf: str) -> tuple[str, str]:
    """(device, scope) of a leaf that passes ``Revocation.check``, else ``_Refused``. Both modes."""
    why = revocation.check(leaf)
    if why is not None:
        raise _Refused(403, why)
    from .revocation import _parse_leaf
    try:
        reach = name_scope(_parse_leaf(leaf).subject)
    except Unreadable as e:
        raise _Refused(403, f"client certificate subject unreadable: {e}") from None
    except Exception:  # noqa: BLE001 - check() parsed it; anything odd here refuses
        raise _Refused(403, "client certificate subject unreadable") from None
    device = revocation.device(leaf)
    if device == "?":  # fail closed, any scope: proxy mode refuses the same subject
        raise _Refused(403, "client certificate without a readable device name")
    return device, reach


def auth_from_scope(scope: Scope) -> tuple[str, str]:
    """(identity, method) the gate authenticated: method is ``google``, ``cert``, or ``unknown``
    when the scope never passed ``GateMiddleware``. Read from ``scope["state"]``, which
    the middleware always overwrites before the app runs; never from the request headers."""
    state = scope.get("state")
    if not isinstance(state, dict):
        return "unknown", "unknown"
    return state.get("identity") or "unknown", state.get("auth") or "unknown"


def identity_from_scope(scope: Scope) -> str:
    return auth_from_scope(scope)[0]


def audit(conn: HTTPConnection, action: str, **details) -> None:
    """Record a mutating action with the caller's identity. Routers call this."""
    who = getattr(conn.state, "identity", "unknown")
    audit_log.info("%s %s %s", who, action, json.dumps(details, default=str, sort_keys=True))


class _Refused(Exception):
    """``anonymous``: refused only because no credential at all came with the request."""

    def __init__(self, status: int, reason: str, anonymous: bool = False) -> None:
        super().__init__(reason)
        self.status, self.reason, self.anonymous = status, reason, anonymous


# -- the hub's two open routes ----------------------------------------------------------------
# A member cannot carry a browser login: on an instance with ``[hub] enabled`` exactly these two
# get through without one, and authenticate themselves (the invite's code; the member's key).

HUB_JOIN = "/hub/join"   # POST only
HUB_LINK = "/hub/link"   # websocket only
OPEN_IDENTITY = {"identity": "anonymous", "auth": "none", "scope": "none"}
# Headers only a browser sends: a browser has no business on the open routes.
BROWSER_HEADERS = (b"origin", b"sec-fetch-site", b"sec-fetch-mode", b"sec-fetch-dest")


def open_route(kind: str, method: str | None, path: str) -> bool:
    """Exactly ``POST /hub/join`` (method in upper case) and the websocket ``/hub/link`` (decoded path)."""
    return (kind == "http" and method == "POST" and path == HUB_JOIN) or (kind == "websocket" and path == HUB_LINK)


# -- a machine's addresses on a hub -----------------------------------------------------------
# ``/m/<name>/…``: its API and sockets are passed down that machine's link (``hub/passthrough.py``),
# its pages are the hub's own SPA. The gate judges the path behind the prefix.

_MACHINE = re.compile(r"/m/([^/]*)(/.*)?", re.S)


def machine_path(path: str) -> tuple[str, str] | None:
    """(name, the path behind the prefix, at least ``/``) for a decoded path under ``/m/``, else None.
    The name is not checked here: every rule still runs on the inner path, and an unknown name is
    the pass-through's answer."""
    m = _MACHINE.fullmatch(path)
    return (m.group(1), m.group(2) or "/") if m else None


_FROM_CONFIG = object()


def _wants_login_page(scope: Scope) -> bool:
    """A browser navigation (GET, accepts HTML) outside the API: gets the login page, not JSON."""
    return (scope["type"] == "http" and scope.get("method") == "GET"
            and not scope.get("path", "").startswith(("/api/", "/ws/"))
            and "text/html" in (_header(scope, b"accept") or ""))


class GateMiddleware:
    """The auth gate, split by ``settings.auth_mode`` (P37): ``proxy`` (D8, the secret header and
    the proxy's identity headers) or ``standalone`` (P38 b, P40 (2), P42: the TLS client certificate
    in the ASGI scope, P39). Origin, content-type and audit rules are the same in both."""

    def __init__(self, app: ASGIApp, settings: Settings, revocation=None, google=_FROM_CONFIG,
                 hub=_FROM_CONFIG) -> None:
        self.app = app
        self._mode = settings.auth_mode
        if hub is _FROM_CONFIG:
            from . import config
            hub = config.value("hub.enabled")
        self._hub = hub is True  # the two open routes exist only on a hub
        if self._mode not in ("proxy", "standalone"):
            raise ValueError(f"auth mode {self._mode!r}")
        self._secret = settings.secret.encode()
        self._origin = settings.allowed_origin
        self._revocation = revocation
        if self._mode == "standalone" and revocation is None:
            from .revocation import Revocation
            self._revocation = Revocation.from_config()
        elif self._mode == "proxy" and revocation is None:
            from . import config
            files = config.proxy_cert_files()
            if files is not None:
                from .revocation import Revocation
                self._revocation = Revocation(*files)
                self._revocation.generation()  # read now, so a broken list is in the log at the start
        self._google = None  # P43: standalone only; proxy mode keeps oauth2-proxy (P8)
        if self._mode == "standalone":
            if google is _FROM_CONFIG:
                from . import config
                if config.google_enabled():
                    from .oidc import GoogleAuth
                    google = GoogleAuth.from_config(settings)
                else:
                    google = None
            self._google = google
        self._watcher = None  # P40 (3): standalone, and proxy mode that checks certificates itself
        if self._revocation is not None:
            from .revocation import SocketWatcher
            self._watcher = SocketWatcher(self._revocation, self._google)

    def _secret_ok(self, scope: Scope) -> bool | None:
        """None = header missing, False = wrong, True = correct."""
        got = _header(scope, SECRET_HEADER)
        if got is None or got == "":
            return None
        return hmac.compare_digest(got.encode("latin-1"), self._secret)

    @staticmethod
    def _tls(scope: Scope) -> dict | None:
        ext = scope.get("extensions")
        tls = ext.get("tls") if isinstance(ext, dict) else None
        return tls if isinstance(tls, dict) else None

    def _authenticate(self, scope: Scope) -> tuple[str, str, str | None, str, str | None]:
        """(identity, method, Google session id or None, certificate scope, the checked certificate
        or None), or ``_Refused``. The session id or the certificate is what the watcher follows."""
        if self._mode == "proxy":
            ok = self._secret_ok(scope)
            if ok is None:
                raise _Refused(401, "missing secret")
            if ok is False:
                raise _Refused(403, "bad secret")
            # first: a certificate without a subject is refused, not taken for "no credential came"
            leaf = _proxy_certificate(scope, self._revocation) if self._revocation is not None else None
            identity, method, reach = _auth_from_proxy_headers(scope)
            return identity, method, None, reach, leaf
        # standalone: X-Panescope-Secret and X-Auth-* are never looked at.
        tls = self._tls(scope)
        if tls is None:
            raise _Refused(403, "not TLS (standalone)")  # P38 b, whatever the client address
        if tls.get("client_cert_error") is not None:
            raise _Refused(403, f"client certificate error: {tls.get('client_cert_error')}")
        chain = tls.get("client_cert_chain") or []
        if not chain:
            session = self._google.session(scope) if self._google is not None else None
            if session is None:
                raise _Refused(403, "no client certificate or session", anonymous=True)
            return _person(session[0]), "google", session[1], SCOPE_FULL, None
        leaf = chain[0]
        if not isinstance(leaf, str):
            raise _Refused(403, "client certificate not PEM")
        device, reach = _checked_leaf(self._revocation, leaf)
        return f"cert:{device}", "cert", None, reach, leaf

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        client = scope.get("client") or ("?", 0)
        if kind == "http" and self._mode == "standalone":
            send = _Hardened(send, path)  # P55: before anything can answer
            try:
                await self._gate(scope, receive, send, kind, path, client)
            except Exception:
                if not send.started:  # the framework's 500 page, outside the gate, would go out bare
                    await _plain(send, 500, "internal server error")
                raise
            return
        await self._gate(scope, receive, send, kind, path, client)

    async def _gate(self, scope: Scope, receive: Receive, send: Send, kind: str, path: str, client) -> None:
        if (self._google is not None and kind == "http" and path in GOOGLE_PATHS
                and self._tls(scope) is not None):
            await self._google.handle(scope, receive, send)  # P43: before auth, TLS only (P38 b)
            return
        if self._hub and open_route(kind, scope.get("method"), path):
            await self._open_route(scope, receive, send, kind, path, client)
            return
        # On a hub, a machine's address is judged by the path behind ``/m/<name>`` (``rule``, and the
        # scope seen as having it, ``view``): the cross-site, Origin, content-type and login-page rules
        # hold there as on the hub's own routes. The /code exemption never applies under /m/.
        machine = machine_path(path) if self._hub else None
        rule = machine[1] if machine is not None else path
        view = {**scope, "path": rule} if machine is not None else scope
        try:
            identity, method, sid, reach, leaf = self._authenticate(scope)
            refused = None
        except _Refused as r:
            refused = r
        # A decisions certificate reaches the decision routes only: every other path, every
        # websocket, /code/ and everything under a machine's address are refused here, so a new
        # route is closed to it by default.
        outside = (refused is None and reach != SCOPE_FULL
                   and (machine is not None or reach != SCOPE_DECISIONS or kind != "http"
                        or not decision_route(str(scope.get("method") or ""), path)))  # exact case

        if kind == "http" and outside:
            log.warning("reject http %s %s from %s: %s certificate %s", scope.get("method"), path, client[0],
                        reach, identity)
            await _plain(send, 403, "forbidden")
            return
        if kind == "http":
            if refused is not None:
                log.warning("reject http %s %s from %s: %s", scope.get("method"), path, client[0], refused.reason)
                tls = self._tls(scope) if self._mode == "standalone" else None
                if tls is not None and refused.status == 403 and _wants_login_page(view):
                    if self._google is not None:
                        from .oidc import login_page_response
                        await login_page_response(send)
                    else:  # P49: the readable refusal, still a 403
                        from . import refusal
                        sent = bool(tls.get("client_cert_chain")) or tls.get("client_cert_error") is not None
                        await refusal.respond(send, self._revocation.ca_name(), sent)
                    return
                await _plain(send, refused.status, "unauthorized" if refused.status == 401 else "forbidden")
                return
            if (why := cross_site(view)) is not None:
                log.warning("reject http %s %s from %s: %s", scope.get("method"), path, client[0], why)
                await _plain(send, 403, "forbidden origin" if why == "origin null" else "cross-site request refused")
                return
            if _mutating(scope):
                # D24: CSRF defence for mutating REST — same Origin as websockets, JSON body.
                origin = (_header(scope, b"origin") or "").rstrip("/")
                if not hmac.compare_digest(origin.encode("latin-1"), self._origin.encode("latin-1")):
                    log.warning("reject http %s %s from %s: bad origin %r", scope.get("method"), path,
                                client[0], origin)
                    await _plain(send, 403, "forbidden origin")
                    return
                if path.startswith(CODE_PREFIX):
                    pass  # D78
                elif _has_body(scope) or _method(scope) != "DELETE":
                    ctype = (_header(scope, b"content-type") or "").split(";")[0].strip().lower()
                    allowed = _allowed_ctype(_method(scope), rule)
                    if ctype != allowed:
                        log.warning("reject http %s %s from %s: content-type %r", scope.get("method"),
                                    path, client[0], ctype)
                        await _plain(send, 415, f"content-type must be {allowed}")
                        return
        else:  # websocket
            origin = (_header(scope, b"origin") or "").rstrip("/")
            reason = refused.reason if refused is not None else cross_site(view)
            if reason is None and outside:
                reason = f"{reach} certificate {identity}"
            if reason is None and not hmac.compare_digest(origin.encode("latin-1"), self._origin.encode("latin-1")):
                reason = f"bad origin {origin!r}"
            if reason:
                log.warning("reject ws %s from %s: %s", path, client[0], reason)
                # Closing before accept makes uvicorn answer the handshake with HTTP 403.
                await receive()  # websocket.connect
                await send({"type": "websocket.close", "code": WS_POLICY_VIOLATION})
                return

        state = scope.setdefault("state", {})
        state["identity"] = identity
        state["auth"] = method
        state["scope"] = reach  # "full" or "decisions": the routers may read it, the gate enforces it
        if kind == "http" and _mutating(scope) and not path.startswith(CODE_PREFIX):
            audit_log.info("%s %s %s", identity, scope.get("method"), path)
        if self._watcher is not None and (leaf is not None or sid is not None):
            # P40 (3): every websocket route (terminals, /ws/events, the /code proxy, …) and every
            # HTTP request until its response is complete (downloads, /code) is registered here by
            # the leaf or session just checked, with no await in between. Proxy mode: by the leaf
            # alone; an email without a certificate has nothing to follow and goes straight on.
            await self._watcher.serve(self.app, scope, receive, send, leaf, identity, sid=sid)
            return
        await self.app(scope, receive, send)

    async def _open_route(self, scope: Scope, receive: Receive, send: Send, kind: str, path: str, client) -> None:
        """The hub's two open routes (``open_route``). No login is needed, but everything else still
        holds: in proxy mode the secret, in standalone TLS. A credential that comes along anyway must
        pass as it would on any route and be of full scope (a decisions certificate gets nothing
        here), and it is never used: the request carries ``OPEN_IDENTITY`` and the route
        authenticates itself. A header only a browser sends refuses the request (no page of any site
        can drive these routes). ``POST /hub/join`` keeps the JSON content-type rule and is audited.
        Nothing here is registered with the watcher: a link is cut by removing its machine."""
        reason, status = None, 403
        try:
            reach = self._authenticate(scope)[3]
            if reach != SCOPE_FULL:
                reason = f"{reach} certificate"
        except _Refused as r:
            if not r.anonymous:
                reason, status = r.reason, r.status
        if reason is None:
            sent = [n.decode() for n in BROWSER_HEADERS if _header(scope, n) is not None]
            if sent:
                reason = f"a browser's header ({sent[0]})"
        if reason is None and kind == "http":
            ctype = (_header(scope, b"content-type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                reason, status = f"content-type {ctype[:40]!r}", 415
        if reason is not None:
            log.warning("reject %s %s from %s: %s", kind, path, client[0], reason)
            if kind == "http":
                text = {401: "unauthorized", 415: "content-type must be application/json"}.get(status, "forbidden")
                await _plain(send, status, text)
            else:
                await receive()  # websocket.connect
                await send({"type": "websocket.close", "code": WS_POLICY_VIOLATION})
            return
        scope.setdefault("state", {}).update(OPEN_IDENTITY)
        if kind == "http":
            audit_log.info("%s %s %s", OPEN_IDENTITY["identity"], scope.get("method"), path)
        await self.app(scope, receive, send)


# -- a request that arrives over a member's link ----------------------------------------------
# A member (a stored join) takes requests from its hub over the one websocket it dialled out
# (``member/client.py``). They never pass through ``GateMiddleware``: no header and no address can
# make a request one of these. The link's handshake proved the hub's stored key; the hub checked the
# browser's login and its Origin. ``member/serve.py`` builds the scope from the stream's OPEN header
# and hands it here; the app's own stack beneath the gate serves it (``beneath_gate``).

LINK_AUTH = "hub"
LINK_REFUSED = "panescope.link_refused"   # scope key: the groups refused to a request from the link
# The identity the hub vouches for: an email (Google) or ``cert:<device>``.
LINK_IDENTITY_RE = re.compile(r"[A-Za-z0-9._%+@:\-]{1,256}")
LINK_HUB_RE = re.compile(r"[A-Za-z0-9.\-\[\]:]{1,262}")   # the hub's host[:port], from the stored join


def link_identity(hub: str, identity: str) -> str:
    """How the member records a request from its hub: ``hub:<host[:port]>/<identity>``."""
    return f"hub:{hub}/{identity}"


async def enter_from_link(app, scope: Scope, receive: Receive, send: Send, *, hub: str,
                          identity: str, refuse) -> None:
    """Serve one request or websocket from the hub with ``app`` (the application: its stack beneath
    the gate runs it, ``beneath_gate``). First, before anything of the app runs: the route's group
    (``member/groups.py``) must be served over the link and not in ``refuse`` (the member's own
    ``[member] refuse``), whatever the hub sent; else 403 (a websocket is closed before accept).
    Then the request carries ``link_identity(hub, identity)`` (auth ``hub``, full scope) and a
    mutation is audited with it, as the gate does for its own requests."""
    inner = beneath_gate(app)
    from .member import groups
    kind = scope["type"]
    method = "WS" if kind == "websocket" else _method(scope)
    path = scope.get("path", "")
    group = groups.classify(method, path)
    if not (LINK_IDENTITY_RE.fullmatch(identity or "") and LINK_HUB_RE.fullmatch(hub or "")):
        why = "unreadable identity"
    elif group is None:
        why = "no such route"
    elif reserved_identity(identity) and (identity != COLLECTOR or method != "GET" or path not in COLLECTOR_PATHS):
        why = "not served to the hub itself"
    elif group == groups.NEVER:
        why = "not served over the link: open this machine's own panel"
    elif group != groups.ALWAYS and group in refuse:
        why = f"switched off on this machine ({group})"
    else:
        why = None
    who = "hub:?" if why == "unreadable identity" else link_identity(hub, identity)
    if why is not None:
        log.warning("reject link %s %s from %s: %s", method, path, who, why)
        if kind == "http":
            await _plain(send, 403, why)
        else:
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": WS_POLICY_VIOLATION})
        return
    scope["state"] = {"identity": who, "auth": LINK_AUTH, "scope": SCOPE_FULL}
    scope[LINK_REFUSED] = frozenset(refuse)   # for a route served always that tells of a refusable group
    scope["app"] = app
    if kind == "http" and _mutating(scope):
        audit_log.info("%s %s %s", who, scope.get("method"), path)
    await inner(scope, receive, send)


def beneath_gate(app) -> ASGIApp:
    """The ASGI app ``GateMiddleware`` wraps in ``app``'s built middleware stack (what a request
    from the link is served by); ``RuntimeError`` when there is none."""
    node, seen = getattr(app, "middleware_stack", None), 0
    while node is not None and seen < 32:
        if isinstance(node, GateMiddleware):
            return node.app
        node, seen = getattr(node, "app", None), seen + 1
    raise RuntimeError("no GateMiddleware in the app's middleware stack")


def _method(scope: Scope) -> str:
    return str(scope.get("method") or "").upper()


def _mutating(scope: Scope) -> bool:
    """D24 fails closed: any method but GET/HEAD/OPTIONS, in any case (h11 passes a lowercase
    ``post`` or a WebDAV ``PROPFIND`` through), needs the Origin and, outside ``/code``, the
    content type."""
    return _method(scope) not in SAFE_METHODS


def _allowed_ctype(method: str | None, path: str) -> str:
    """D54: the single exemption from the JSON rule — exactly ``POST /api/files/upload``
    takes the raw file as ``application/octet-stream`` (and nothing else). Exact string
    match on the decoded path: no prefix, no trailing slash, no other method."""
    if method == "POST" and path == UPLOAD_PATH:
        return "application/octet-stream"
    return "application/json"


def _has_body(scope: Scope) -> bool:
    cl = _header(scope, b"content-length")
    if cl is not None:
        return cl.strip() not in ("", "0")
    return _header(scope, b"transfer-encoding") is not None


class _Hardened:
    """P55: wraps ``send`` for one standalone HTTP request and adds the hardening headers the
    response does not set itself; ``started`` says whether the response has begun."""

    def __init__(self, send: Send, path: str) -> None:
        self._send = send
        self._add = HARDENING if path.startswith(CODE_PREFIX) else HARDENING + FRAME_HARDENING
        self.started = False

    async def __call__(self, message) -> None:
        if message["type"] == "http.response.start":
            self.started = True
            headers = list(message.get("headers") or [])
            have = {bytes(k).lower() for k, _ in headers}
            headers += [(k, v) for k, v in self._add if k not in have]
            message = {**message, "headers": headers}
        await self._send(message)


async def _plain(send: Send, status: int, body: str) -> None:
    data = json.dumps({"detail": body}).encode()
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())],
    })
    await send({"type": "http.response.body", "body": data})
