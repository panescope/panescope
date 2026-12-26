"""P44: every route refuses, in every auth mode.

``TABLE`` lists every route of the app: each HTTP method of each path, each websocket, the
``/code`` mount, the SPA fallback, and the Google paths ``/auth/*`` (answered by the
middleware, ``oidc.PATHS``). ``test_table_covers_every_route`` walks ``app.routes`` and fails
on a route without an entry (or an entry without a route), so a new route cannot skip this file.

Three modes, one app each, built once per module in a temp $HOME (CA, server cert, devices
``alice`` and revoked ``old-phone``, a device ``alice`` of a foreign CA) and a temp toml that
turns the SPA on: ``proxy`` (D8), ``standalone`` with certificates only (P38, P40 (2), P42) and
``google`` (standalone plus the fake provider of test_google_login.py, P42, P43).

A probe replaces the app behind ``GateMiddleware``: it never runs a handler, it records
that a request got past the gate and answers 200 (``x-probe: reached``) or accepts the
websocket. A refusal is the gate's status (or a websocket close before accept) **and** an
untouched probe; each mode's control case (valid credentials, right Origin and content type)
reaches the probe on every route, so no refusal is vacuous. The gate must be the only user
middleware with nothing but the framework's own layers outside it, so no endpoint can be served
before it without failing the run.

P49: with Google off, standalone asks for the certificate as optional, so a browser without one
is refused here and not at the handshake. ``none`` is that case on every route; a refused browser
navigation must get the readable refusal page (403, no script, the CA's name), everything else the
plain JSON 403 (``refusal_kind``), and ``test_real_server_standalone`` repeats it over real TLS.

P55 rides along: every HTTP answer above (refusals, the probe, the login page) is checked for the
hardening headers, present in standalone and google (without the frame pair under ``/code/``), absent
in proxy; a value the response set itself stays (``test_p55_*``).

ASGI-level cases inject the TLS scope extension (P39) directly; ``test_real_server_*`` repeat
the core cases per mode against uvicorn on 127.0.0.1:<ephemeral> (never 0.0.0.0 or a LAN address):
plain HTTP for proxy and for the P38 (b) refusal of standalone, real TLS with the P39
protocols for standalone and google.
"""
from __future__ import annotations

import asyncio
import json
import io
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from starlette.routing import Mount, Route, WebSocketRoute, compile_path
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect as ws_connect

from panescope import config, oidc, tls, tlsctx
from panescope.cli import cert
from panescope.config import Settings
from panescope.main import create_app
from panescope.security import GOOGLE_PATHS, MUTATING, GateMiddleware
from tests.conftest import ORIGIN, SECRET
from tests.test_google_login import ALICE, CLIENT_ID, CLIENT_SECRET, FakeGoogle
from tests.test_standalone_auth import _leaf

# ------------------------------------------------------------------ the coverage table
# key: "<METHOD> <path>" for HTTP, "WS <path>", "MOUNT <path>", "AUTH <path>" (oidc.PATHS).
# value: None = probe the path with its {params} filled in; else the list of (method, sample).
TABLE: dict[str, list[tuple[str, str]] | None] = {
    "GET /api/health": None,
    "GET /api/whoami": None,
    "GET /api/instance": None,
    "WS /ws/echo": None,
    # the sessions routes and terminals, also with ?server= (the tmux server picked)
    "GET /api/sessions": [("GET", "/api/sessions"), ("GET", "/api/sessions?server=other")],
    "POST /api/sessions": [("POST", "/api/sessions"), ("POST", "/api/sessions?server=other")],
    "GET /api/sessions/dirs": [("GET", "/api/sessions/dirs?path=~/")],  # the new-session dialog's folders
    "GET /api/panes/{n}/capture": [("GET", "/api/panes/1/capture"), ("GET", "/api/panes/1/capture?server=other")],
    "POST /api/panes/{n}/keys": [("POST", "/api/panes/1/keys"), ("POST", "/api/panes/1/keys?server=other")],
    "PATCH /api/sessions/{n}": [("PATCH", "/api/sessions/1"), ("PATCH", "/api/sessions/1?server=other")],
    "DELETE /api/sessions/{n}": [("DELETE", "/api/sessions/1"), ("DELETE", "/api/sessions/1?server=other")],
    "PATCH /api/windows/{n}": [("PATCH", "/api/windows/1"), ("PATCH", "/api/windows/1?server=other")],
    "DELETE /api/windows/{n}": [("DELETE", "/api/windows/1"), ("DELETE", "/api/windows/1?server=other")],
    "DELETE /api/panes/{n}": [("DELETE", "/api/panes/1"), ("DELETE", "/api/panes/1?server=other")],
    "WS /ws/events": None,
    "WS /ws/term/{n}": [("WS", "/ws/term/1"), ("WS", "/ws/term/1?server=other")],
    "GET /api/system/catalog": None,
    "GET /api/system/data": None,
    "GET /api/system/alarms": None,
    "GET /api/system/summary": None,
    "POST /api/system/alarms/mute": None,
    "POST /api/system/alarms/unmute": None,
    "POST /api/system/memory/drop-caches": None,
    "GET /api/system/processes": None,
    "GET /api/system/swap": None,
    "GET /api/system/history/search": None,
    "GET /api/system/history/proc/{proc_id}": None,
    "GET /api/system/history/runs": None,
    "GET /api/system/history/facets": None,
    "GET /api/system/recorder": None,
    "GET /api/storage/mounts": None,
    "GET /api/storage/tree": None,
    "GET /api/storage/trend": None,
    "GET /api/storage/scans": None,
    "POST /api/storage/scan": None,
    "POST /api/storage/scan/cancel": None,
    "GET /api/files/list": None,
    "GET /api/files/stat": None,
    "GET /api/files/text": None,
    "PUT /api/files/text": None,
    "GET /api/files/download": None,
    "GET /api/files/raw": None,
    "GET /api/files/convert": None,
    "GET /api/files/pdf": None,
    "GET /api/files/pdf/page": None,
    "GET /api/files/pdf/open": None,
    "GET /api/files/video": None,
    "GET /api/files/video/stream": None,
    "GET /api/files/html/hosts": None,
    "GET /api/files/html/run": None,
    "GET /api/files/html/body": None,
    "POST /api/files/mkdir": None,
    "POST /api/files/rename": None,
    "POST /api/files/delete": None,
    "POST /api/files/upload": None,  # D54: octet-stream, Origin still checked
    "GET /api/projects": None,
    "GET /api/projects/detail": None,
    "PUT /api/projects/override": None,
    "GET /api/code/status": None,
    "POST /api/code/stop": None,
    "GET /api/decisions": [("GET", "/api/decisions"), ("GET", "/api/decisions?folder=/home/demo/x")],  # the folder filter
    "GET /api/decisions/open": None,  # what a hub lists of this machine
    "POST /api/decisions": None,  # a post from another machine's decisions certificate
    "GET /api/decisions/{did}": [("GET", "/api/decisions/20261124-120000-abcdef")],  # a real id's shape
    "DELETE /api/decisions/{did}": [("DELETE", "/api/decisions/20261124-120000-abcdef")],  # withdraw
    "POST /api/decisions/{did}/answer": [("POST", "/api/decisions/20261124-120000-abcdef/answer")],
    "POST /api/decisions/{did}/object": [("POST", "/api/decisions/20261124-120000-abcdef/object")],  # a flag's objection
    "GET /api/machines": None,  # the SPA's machine picker (hub/passthrough.py)
    "POST /hub/join": None,  # open without a login on a hub only (test_hub_routes.py); here a route like any other
    "WS /hub/link": None,
    "MOUNT /code": [("GET", "/code/"), ("POST", "/code/stable-x/upload"), ("WS", "/code/stable-x")],  # D78
    "GET /": None,
    "HEAD /": None,
    "GET /{path:path}": [("GET", "/projects/demo"), ("GET", "/assets/index.js")],  # SPA fallback (P23)
    "HEAD /{path:path}": [("HEAD", "/projects/demo")],
    "AUTH /auth/login": [("GET", "/auth/login")],  # P43: answered by the middleware, not a route
    "AUTH /auth/callback": [("GET", "/auth/callback")],
    "AUTH /auth/logout": [("POST", "/auth/logout")],
}


def walk(routes, prefix: str = "") -> list[str]:
    """Every route as a TABLE key; an unknown route type fails rather than being skipped."""
    out: list[str] = []
    for r in routes:
        if hasattr(r, "original_router") and hasattr(r, "include_context"):  # FastAPI >= 0.16x include
            out += walk(r.original_router.routes, prefix + r.include_context.prefix)
        elif isinstance(r, Mount):
            out.append(f"MOUNT {prefix}{r.path}")
        elif isinstance(r, WebSocketRoute) or type(r).__name__ == "APIWebSocketRoute":
            out.append(f"WS {prefix}{r.path}")
        elif isinstance(r, Route) or type(r).__name__ == "APIRoute":
            out += [f"{m} {prefix}{r.path}" for m in sorted(r.methods or ())]
        else:
            raise AssertionError(f"route type {type(r).__name__} at {prefix}: teach walk() and TABLE about it")
    return out


assert GOOGLE_PATHS == oidc.PATHS  # the middleware dispatches exactly the paths oidc answers


def missing_from_table(app: FastAPI) -> tuple[set[str], set[str]]:
    """(routes without a TABLE entry, TABLE entries without a route)."""
    walked = set(walk(app.routes)) | {f"AUTH {p}" for p in GOOGLE_PATHS}
    return walked - set(TABLE), set(TABLE) - walked


def _fill(pattern: str) -> str:
    _, _, conv = compile_path(pattern)
    sample = pattern
    for name in conv:
        sample = sample.replace(f"{{{name}:path}}", "x/y").replace(f"{{{name}}}", "1")
    return sample


def targets() -> list[tuple[str, str, str]]:
    """(TABLE key, method or WS, sample path)."""
    out = []
    for key, samples in TABLE.items():
        kind, pattern = key.split(" ", 1)
        if samples is None:
            samples = [(kind if kind != "WS" else "WS", _fill(pattern))]
        out += [(key, m, p) for m, p in samples]
    return out


TARGETS = targets()
ROUTE_TARGETS = [t for t in TARGETS if not t[0].startswith("AUTH ")]
AUTH_TARGETS = [t for t in TARGETS if t[0].startswith("AUTH ")]


# ------------------------------------------------------------------ the world: PKI, toml, apps

class Probe:
    """Stands in for the app behind the gate: records what got past, never runs a handler.
    ``own``: headers the probe's HTTP answer sets itself (P55: the gate must keep them)."""

    def __init__(self):
        self.reached: list[tuple] = []
        self.own: list[tuple[bytes, bytes]] = []

    async def __call__(self, scope, receive, send):
        self.reached.append((scope["type"], scope.get("method"), scope["path"], dict(scope.get("state") or {})))
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"x-probe", b"reached"), (b"content-length", b"7"), *self.own]})
            await send({"type": "http.response.body", "body": b"reached"})
        elif scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.close", "code": 1000})


FRAMEWORK_OUTSIDE = ["ServerErrorMiddleware", "ExceptionTelemetryMiddleware"]  # Starlette, FastAPI 0.16x


def _install_probe(app: FastAPI) -> Probe:
    # the gate is the only user middleware, so nothing but Starlette's ServerErrorMiddleware wraps it:
    # an endpoint answered by a middleware outside the gate would never reach a TABLE row
    assert [m.cls for m in app.user_middleware] == [GateMiddleware], app.user_middleware
    app.middleware_stack = app.build_middleware_stack()
    node, outside = app.middleware_stack, []
    while not isinstance(node, GateMiddleware):
        outside.append(type(node).__name__)
        node = node.app
    assert outside == FRAMEWORK_OUTSIDE, f"only the framework's own layers may wrap the gate: {outside}"
    probe = Probe()
    node.app = probe
    return probe


# A decisions certificate (``cert new --scope decisions``) and subjects the gate must refuse outright,
# signed by the instance CA so only the subject is wrong.
AGENT = "agent-box"
_CN, _O, _OU = NameOID.COMMON_NAME, NameOID.ORGANIZATION_NAME, NameOID.ORGANIZATIONAL_UNIT_NAME
BAD_SUBJECTS = {  # case: the RDNs, each a list of (oid, value)
    "ou_doubled": [[(_CN, AGENT)], [(_O, "panescope")], [(_OU, "decisions")], [(_OU, "decisions")]],
    "ou_other": [[(_CN, AGENT)], [(_O, "panescope")], [(_OU, "Decisions")]],
    "ou_unknown": [[(_CN, AGENT)], [(_O, "panescope")], [(_OU, "admins")]],
    "ou_padded": [[(_CN, AGENT)], [(_O, "panescope")], [(_OU, "decisions ")]],
    "ou_multi": [[(_CN, AGENT), (_OU, "decisions")], [(_O, "panescope")]],
    "decisions_no_name": [[(_CN, "Agent Box")], [(_O, "panescope")], [(_OU, "decisions")]],
    # no device name, whatever the scope: never "cert:?" (the OU text inside the CN is no OU field)
    "full_no_name": [[(_CN, "Agent Box")], [(_O, "panescope")]],
    "full_cn_holds_ou": [[(_CN, "oddbox,OU=decisions")], [(_O, "panescope")]],
    "full_cn_holds_ou_slash": [[(_CN, "oddbox/OU=decisions")], [(_O, "panescope")]],
    "full_no_cn": [[(_O, "panescope")]],
}
# The same in proxy mode, as nginx's $ssl_client_s_dn (RFC 4514), plus what only a string can carry.
BAD_DNS = {
    "ou_doubled": f"CN={AGENT},OU=decisions,OU=decisions,O=panescope",
    "ou_other": f"CN={AGENT},OU=Decisions,O=panescope",
    "ou_unknown": f"CN={AGENT},OU=admins,O=panescope",
    "ou_padded": f"CN={AGENT},OU=decisions ,O=panescope",
    "ou_multi": f"CN={AGENT}+OU=decisions,O=panescope",
    "decisions_no_name": "CN=Agent Box,OU=decisions,O=panescope",
    "decisions_cn_lower": f"cn={AGENT},OU=decisions,O=panescope",  # the device name is read as CN= only
    "decisions_two_cns": f"CN={AGENT},CN=other,OU=decisions,O=panescope",
    "ou_empty": f"CN={AGENT},OU=,O=panescope",
    "ou_escaped": f"CN={AGENT},OU=decisions\\,x,O=panescope",
    "ou_quoted": f'CN={AGENT},OU="decisions",O=panescope',
    "ou_oid": f"CN={AGENT},2.5.4.11=decisions,O=panescope",
    "ou_hex": f"CN={AGENT},OU=#0c096465636973696f6e73,O=panescope",
    "ou_semicolon": f"CN={AGENT};OU=decisions,O=panescope",
    "dn_empty_part": f"CN={AGENT},,O=panescope",
    "dn_no_type": f"CN={AGENT},decisions,O=panescope",
    "full_no_name": "CN=Agent Box,O=panescope",
    "full_cn_holds_ou": "CN=oddbox\\,OU=decisions,O=panescope",  # nginx escapes the comma
    "full_cn_holds_ou_slash": "CN=oddbox/OU=decisions,O=panescope",
    "full_no_cn": "O=panescope",
}
# Subjects read in full whose device name cannot be read: the gate refuses them, not the reader.
NO_NAME = {"decisions_no_name", "decisions_cn_lower", "decisions_two_cns", "full_no_name", "full_no_cn"}
DECISIONS_DN = f"CN={AGENT},OU=decisions,O=panescope"
DECISIONS_DNS = [DECISIONS_DN, f"O=panescope,OU=decisions,CN={AGENT}", f"CN={AGENT},ou=decisions,o=panescope",
                 f"CN={AGENT},organizationalUnitName=decisions,O=panescope"]


def _with_subject(rdns) -> str:
    """A leaf of the instance CA (HOME must be the world's) with exactly these RDNs."""
    from cryptography import x509 as _x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.x509.oid import ExtendedKeyUsageOID
    import datetime as dt
    with cert.open_ca() as c:
        ca_key, ca_cert = c.key, c.cert
    now = dt.datetime.now(dt.timezone.utc)
    name = _x509.Name([_x509.RelativeDistinguishedName([_x509.NameAttribute(o, v) for o, v in rdn]) for rdn in rdns])
    return (_x509.CertificateBuilder().subject_name(name).issuer_name(ca_cert.subject)
            .public_key(ec.generate_private_key(ec.SECP256R1()).public_key())
            .serial_number(_x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=30))
            .add_extension(_x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()).public_bytes(serialization.Encoding.PEM).decode())


@dataclass
class World:
    pki: dict
    apps: dict
    probes: dict
    google: oidc.GoogleAuth
    fake: FakeGoogle
    pems: dict


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    root = tmp_path_factory.mktemp("routesec")
    q = io.StringIO()
    try:
        mp.setenv("HOME", str(root / "foreign"))
        mp.delenv("PANESCOPE_CONFIG")  # the foreign CA in its own ~/.config/panescope/ca
        (root / "foreign").mkdir()
        cert.init(out=q)
        foreign = cert.new("alice", out=q)["dir"]  # same name, another CA
        mp.setenv("HOME", str(root / "home"))
        (root / "home").mkdir()
        spa = root / "spa"
        (spa / "assets").mkdir(parents=True)
        (spa / "index.html").write_text("<!doctype html><title>spa</title>")
        (spa / "assets" / "index.js").write_text("x")
        cfg = root / "panescope.toml"
        cfg.write_text(f'[web]\nstatic_dir = "{spa}"\n')
        mp.setenv("PANESCOPE_CONFIG", str(cfg))
        config.reload()
        ca = cert.init(out=q)
        cert.server([], out=q)
        alice = cert.new("alice", out=q)["dir"]
        old = cert.new("old-phone", out=q)["dir"]
        cert.revoke("old-phone", out=q)
        agent = cert.new(AGENT, out=q, scope="decisions")["dir"]
        pki = {"ca": ca, "device": alice, "revoked": old, "foreign": foreign, "agent": agent}
        pems = {
            "device": (alice / "cert.pem").read_text(),
            "revoked": (old / "cert.pem").read_text(),
            "foreign": (foreign / "cert.pem").read_text(),
            "expired": _leaf(None, days=(-10, -1)),
            "forged": _leaf(None, key=ec.generate_private_key(ec.SECP256R1())),  # our issuer name, not our key
            "decisions": (agent / "cert.pem").read_text(),
            **{case: _with_subject(rdns) for case, rdns in BAD_SUBJECTS.items()},
        }
        fake = FakeGoogle()
        g = oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList([ALICE]), fake.provider)
        standalone = Settings(secret="", allowed_origin=ORIGIN, auth_mode="standalone")
        apps = {"proxy": create_app(Settings(SECRET, ORIGIN)),
                "standalone": create_app(standalone, google=None),
                "google": create_app(standalone, google=g)}
        probes = {m: _install_probe(a) for m, a in apps.items()}
        yield World(pki, apps, probes, g, fake, pems)
    finally:
        mp.undo()
        config.reload()


# ------------------------------------------------------------------ an ASGI request, by hand

@dataclass
class Result:
    status: int | str  # HTTP status, or "close" / "accept" for a websocket
    reached: bool
    body: bytes
    headers: list


def _tls(chain=(), error=None) -> dict:
    return {"client_cert_chain": list(chain), "client_cert_name": None, "client_cert_error": error,
            "tls_version": 0x0304, "server_cert": None, "cipher_suite": None}


def call(w: World, mode: str, method: str, path: str, headers: dict, tls_ext, qs: bytes = b"") -> Result:
    probe = w.probes[mode]
    probe.reached.clear()
    if "?" in path and not qs:  # a TABLE sample with a query (the real-server cases send it in the URL)
        path, q = path.split("?", 1)
        qs = q.encode()
    out, exc = asgi(w.apps[mode], method, path, headers, tls_ext, qs)
    if exc is not None:
        raise exc
    first = out[0]
    if method == "WS":
        status = first["type"].split(".")[1]
        assert not _named(first.get("headers") or [], P55), first  # P55 leaves websockets alone
        return Result(status, bool(probe.reached), b"", [])
    body = b"".join(m.get("body", b"") for m in out if m["type"] == "http.response.body")
    return Result(first["status"], bool(probe.reached), body, first.get("headers", []))


def asgi(app, method: str, path: str, headers: dict, tls_ext, qs: bytes = b"") -> tuple[list, Exception | None]:
    """Run one request through ``app``: (the messages it sent, the exception it raised or None)."""
    h = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    kind = "websocket" if method == "WS" else "http"
    scope = {"type": kind, "asgi": {"version": "3.0"}, "http_version": "1.1", "path": path,
             "raw_path": path.encode(), "root_path": "", "query_string": qs, "headers": h,
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8765),
             "scheme": ("https" if kind == "http" else "wss") if tls_ext is not None else
             ("http" if kind == "http" else "ws")}
    if kind == "http":
        scope["method"] = method
    else:
        scope["subprotocols"] = []
    if tls_ext is not None:
        scope["extensions"] = {"tls": tls_ext}
    out: list = []
    sent_request = False

    async def receive():
        nonlocal sent_request
        if kind == "websocket":
            if not sent_request:
                sent_request = True
                return {"type": "websocket.connect"}
            return {"type": "websocket.disconnect", "code": 1000}
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        out.append(msg)

    try:
        asyncio.run(app(scope, receive, send))
    except Exception as e:  # noqa: BLE001 - handed to the caller
        return out, e
    return out, None


# ------------------------------------------------------------------ P55: the hardening headers

P55 = {b"x-content-type-options": b"nosniff", b"referrer-policy": b"same-origin", b"x-frame-options": b"DENY",
       b"content-security-policy": b"frame-ancestors 'none'"}
FRAME = (b"x-frame-options", b"content-security-policy")  # left out under /code/ (the editor frames itself)
LOGIN_OWN = {k: v for k, v in oidc._PAGE_HEADERS if k in P55}  # oidc pages set all four themselves


def _named(headers, names) -> dict[bytes, bytes]:
    """The headers called one of ``names``; a name sent twice fails (a duplicate is no kept value)."""
    got: dict[bytes, bytes] = {}
    for k, v in headers:
        k = bytes(k).lower()
        if k in names:
            assert k not in got, f"{k!r} sent twice: {got[k]!r}, {v!r}"
            got[k] = bytes(v)
    return got


def assert_p55(mode: str, path: str, headers, own: dict | None = None) -> None:
    """P55 on one HTTP answer: proxy adds nothing; standalone (with or without Google) adds the four,
    the frame pair not under /code/, and keeps every one the answer set itself (``own``)."""
    own = dict(own or {})
    if mode == "proxy":
        want = own
    else:
        want = {k: v for k, v in P55.items() if not (path.startswith("/code/") and k in FRAME)}
        if b"content-security-policy" in own:
            want.pop(b"content-security-policy", None)
        want.update(own)
    assert _named(headers, P55) == want, (mode, path, headers)


def _ctype(method: str, path: str) -> dict:
    if method not in MUTATING:
        return {}
    if path.startswith("/code/"):
        return {"Content-Type": "multipart/form-data"}  # D78: free
    if method == "POST" and path == "/api/files/upload":
        return {"Content-Type": "application/octet-stream"}  # D54
    return {"Content-Type": "application/json"}


FORGED_PROXY = {"X-Panescope-Secret": SECRET, "X-Auth-Email": ALICE, "X-Auth-Cert-Subject": "O=panescope,CN=alice"}


def _session(w: World, email: str = ALICE) -> str:
    return w.google._new_session(email)


def _sid(w: World, cookie: str) -> str:
    return w.google._unsign("session", cookie)["sid"]


# Each case: (headers, tls extension or None) for a mode; ``origin`` False = the case sets its own.
def creds(w: World, mode: str, case: str) -> tuple[dict, dict | None]:
    dev = [w.pems["device"]]
    if case == "control":
        if mode == "proxy":
            return {"X-Panescope-Secret": SECRET, "X-Auth-Email": ALICE}, None
    if case == "control_cert" and mode == "proxy":  # a full-access certificate through the proxy
        return {"X-Panescope-Secret": SECRET, "X-Auth-Email": "", "X-Auth-Cert-Subject": "CN=alice,O=panescope"}, None
    if case == "no_identity":  # proxy mode: the right secret, no identity header at all
        return {"X-Panescope-Secret": SECRET}, None
    if case == "empty_identity":  # proxy mode: both headers sent empty (nginx's form for "none")
        return {"X-Panescope-Secret": SECRET, "X-Auth-Email": " ", "X-Auth-Cert-Subject": ""}, None
    if case == "control":
        if mode == "standalone":
            return {}, _tls(dev)
        return {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"}, _tls()
    if case == "control_cert":  # google mode, a device certificate instead of a session
        return {}, _tls(dev)
    if case == "none":
        return {}, (None if mode == "proxy" else _tls())
    if case == "old_header":  # the right secret under the header's name of versions before 0.1: refused
        return {"X-Panel-Secret": SECRET, "X-Auth-Email": ALICE}, None
    if case == "wrong_secret":
        return {"X-Panescope-Secret": "x" * 40, "X-Auth-Email": ALICE}, None
    if case == "standalone_creds":  # proxy mode: a verified cert and a session cookie, no secret
        return {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"}, _tls(dev)
    if case == "plain_http":  # no TLS extension: forged proxy headers and a valid session cookie
        return {**FORGED_PROXY, "Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"}, None
    if case == "proxy_headers":
        return dict(FORGED_PROXY), _tls()
    if case in ("foreign_ca", "revoked", "expired_cert", "forged_cert"):
        return {}, _tls([w.pems[case.removesuffix("_ca").removesuffix("_cert")]])
    if case == "cert_error":
        return {}, _tls(dev, error="SSLError: certificate verify failed")
    if case == "session_expired":
        c = _session(w)
        w.google._sessions[_sid(w, c)].expires = time.time() - 1
        return {"Cookie": f"{oidc.SESSION_COOKIE}={c}"}, _tls()
    if case == "session_forged":
        other = oidc.GoogleAuth(CLIENT_ID, CLIENT_SECRET, ORIGIN, oidc.AllowList([ALICE]), w.fake.provider)
        c = _session(w)
        data = w.google._unsign("session", c)
        return {"Cookie": f"{oidc.SESSION_COOKIE}={other._sign('session', data)}"}, _tls()
    if case == "session_tampered":  # a real session's body with another email, the old MAC
        c = _session(w)
        data = w.google._unsign("session", c)
        body = oidc._b64e(oidc.json.dumps({**data, "email": "mallory@example.com"}, separators=(",", ":")).encode())
        return {"Cookie": f"{oidc.SESSION_COOKIE}={body}.{c.split('.')[1]}"}, _tls()
    if case == "session_logged_out":
        c = _session(w)
        del w.google._sessions[_sid(w, c)]
        return {"Cookie": f"{oidc.SESSION_COOKIE}={c}"}, _tls()
    if case == "session_disallowed":  # a session whose email is not on the allow-list
        return {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w, 'mallory@example.com')}"}, _tls()
    if case == "session_no_google":  # certs-only mode ignores a well-formed session cookie
        return {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"}, _tls()
    raise AssertionError(case)


CRED_CASES = {
    "proxy": ["none", "old_header", "wrong_secret", "standalone_creds", "no_identity", "empty_identity"],
    "standalone": ["none", "plain_http", "proxy_headers", "foreign_ca", "revoked", "expired_cert", "forged_cert",
                   "cert_error", "session_no_google"],
    "google": ["none", "plain_http", "proxy_headers", "foreign_ca", "revoked", "expired_cert", "forged_cert",
               "cert_error", "session_expired", "session_forged", "session_tampered", "session_logged_out",
               "session_disallowed"],
}
ORIGINS = {"origin_missing": None, "origin_evil": "https://evil.example",
           "origin_http": ORIGIN.replace("https://", "http://"), "origin_suffix": ORIGIN + ".evil.example"}
CONTROLS = {"proxy": ["control", "control_cert"], "standalone": ["control"], "google": ["control", "control_cert"]}


def expected_refusal(mode: str, case: str, method: str, path: str, tls_ext) -> int | str:
    if method == "WS":
        return "close"
    if case.startswith("origin_"):
        return 403
    if mode == "proxy":
        return 401 if case in ("none", "old_header", "standalone_creds") else 403  # no secret: 401
    if (mode == "google" and method == "GET" and tls_ext is not None
            and not path.startswith(("/api/", "/ws/"))):
        return 401  # a browser navigation gets the login page (P43)
    return 403


def refusal_kind(mode: str, case: str, method: str, path: str, tls_ext) -> str | None:
    """P49, standalone with Google off: "page" for a refused browser navigation over TLS,
    "json" for every other HTTP refusal of the gate; None where this does not apply."""
    if mode != "standalone" or method == "WS" or case.startswith("origin_"):
        return None
    if tls_ext is not None and method == "GET" and not path.startswith(("/api/", "/ws/")):
        return "page"
    return "json"


def ca_cn(w: World) -> str:
    from cryptography import x509 as _x509
    from cryptography.x509.oid import NameOID as _NameOID
    c = _x509.load_pem_x509_certificate((w.pki["ca"] / "ca.crt").read_bytes())
    return c.subject.get_attributes_for_oid(_NameOID.COMMON_NAME)[0].value


def assert_refusal_page(w: World, body: bytes, sent: bool) -> None:
    text = body.decode()
    assert "A device certificate is required." in text and "<script" not in text.lower(), text
    assert f"<b>{ca_cn(w)}</b>" in text and ".p12" in text and "Remove a revoked certificate" in text, text
    assert ("sent no client certificate" in text) is (not sent), text


def _cases():
    out = []
    for mode in ("proxy", "standalone", "google"):
        for key, method, path in ROUTE_TARGETS:
            if mode == "google" and key.startswith("AUTH "):
                continue
            for case in CRED_CASES[mode] + CONTROLS[mode]:
                out.append(pytest.param(mode, method, path, case, id=f"{mode}-{method} {path}-{case}"))
            if method in MUTATING or method == "WS":
                for case in ORIGINS:
                    out.append(pytest.param(mode, method, path, case, id=f"{mode}-{method} {path}-{case}"))
    for mode in ("proxy", "standalone"):  # with Google off, /auth/* are ordinary paths
        for key, method, path in AUTH_TARGETS:
            for case in CRED_CASES[mode] + CONTROLS[mode] + (list(ORIGINS) if method in MUTATING else []):
                out.append(pytest.param(mode, method, path, case, id=f"{mode}-{method} {path}-{case}"))
    return out


# ------------------------------------------------------------------ the guard

def test_table_covers_every_route(world):
    for mode, app in world.apps.items():
        missing, stale = missing_from_table(app)
        assert not missing, f"{mode}: routes without an entry in TABLE (add them, P44): {sorted(missing)}"
        assert not stale, f"{mode}: TABLE entries without a route: {sorted(stale)}"
    # walk() agrees with FastAPI's own view of the HTTP routes, where that view exists
    for r in world.apps["proxy"].routes:
        for ctx in getattr(r, "effective_route_contexts", lambda: [])():
            for m in ctx.methods or ():
                assert f"{m} {ctx.path}" in TABLE, (m, ctx.path)


def test_guard_catches_a_new_route_and_a_new_method(world):
    app = create_app(Settings(SECRET, ORIGIN))
    assert missing_from_table(app) == (set(), set())

    @app.get("/api/sneaky")
    def sneaky():
        return {}

    @app.websocket("/ws/sneaky")
    async def sneaky_ws(ws):
        await ws.close()

    app.mount("/sneaky", FastAPI())
    app.router.add_route("/api/health", lambda r: None, methods=["DELETE"])
    missing, stale = missing_from_table(app)
    assert missing == {"GET /api/sneaky", "WS /ws/sneaky", "MOUNT /sneaky", "DELETE /api/health"} and not stale


def test_walk_refuses_an_unknown_route_type():
    class Odd:
        path = "/odd"
    with pytest.raises(AssertionError, match="Odd"):
        walk([Odd()])


def test_samples_match_their_route():
    for key, method, path in TARGETS:
        kind, pattern = key.split(" ", 1)
        if kind == "MOUNT":
            assert path.startswith(pattern + "/"), (key, path)
        elif kind == "AUTH":
            assert path == pattern and method in ("GET", "POST")
        else:
            assert compile_path(pattern)[0].fullmatch(path.split("?", 1)[0]), (key, path)  # a query is no part


# ------------------------------------------------------------------ per route, per mode, per case

@pytest.mark.parametrize("mode, method, path, case", _cases())
def test_route_refuses(world, mode, method, path, case):
    if case.startswith("origin_"):
        headers, tls_ext = creds(world, mode, "control")
        origin = ORIGINS[case]
        if origin is not None:
            headers["Origin"] = origin
    else:
        headers, tls_ext = creds(world, mode, case)
        headers["Origin"] = ORIGIN
    headers.update(_ctype(method, path))
    headers.setdefault("Accept", "text/html,application/json,*/*")
    r = call(world, mode, method, path, headers, tls_ext)
    kind = None if case.startswith("control") else refusal_kind(mode, case, method, path, tls_ext)
    if method != "WS":
        own_page = (mode == "google" and r.status == 401) or kind == "page"
        assert_p55(mode, path, r.headers, LOGIN_OWN if own_page else None)
    if case.startswith("control"):
        assert r.reached and r.status == (200 if method != "WS" else "accept"), r
        state = world.probes[mode].reached[-1][3]
        want = "cert:alice" if mode == "standalone" or case == "control_cert" else ALICE
        assert state["identity"] == want and state["scope"] == "full", state
        return
    assert not r.reached, f"{case} got past the gate on {method} {path}"
    want = expected_refusal(mode, case, method, path, tls_ext)
    assert r.status == want, (r.status, r.body)
    if want == 401 and mode == "google":
        assert b"/auth/login" in r.body and b"<script" not in r.body
    elif case.startswith("origin_") and method != "WS":
        assert json.loads(r.body) == {"detail": "forbidden origin"}
    if kind == "page":
        assert dict(r.headers)[b"content-type"].startswith(b"text/html"), r.headers
        assert_refusal_page(world, r.body, sent=bool(tls_ext["client_cert_chain"]) or tls_ext["client_cert_error"] is not None)
    elif kind == "json":
        assert json.loads(r.body) == {"detail": "forbidden"}, r.body


# ------------------------------------------------------------------ a decisions certificate (OU=decisions)

DECISION_KEYS = {"GET /api/decisions", "POST /api/decisions", "GET /api/decisions/{did}",
                 "DELETE /api/decisions/{did}", "POST /api/decisions/{did}/answer", "POST /api/decisions/{did}/object"}
DID = "20261124-120000-abcdef"
# Paths and methods next to the decision routes that a decisions certificate must not reach.
NEAR_MISSES = [
    ("GET", "/api/decisions/"), ("GET", "/api/decisions/1"), ("GET", f"/api/decisions/{DID}/"),
    ("GET", f"/api/decisions/{DID.upper()}"), ("GET", f"/api/decisions/{DID}x"), ("GET", "/api/decisionsx"),
    ("GET", f"/api/decisions/{DID}/answer"), ("POST", f"/api/decisions/{DID}"), ("POST", f"/api/decisions/{DID}/answer/"),
    ("POST", f"/api/decisions/{DID}/other"), ("POST", f"/api/decisions/{DID}/answer/x"), ("PUT", f"/api/decisions/{DID}"),
    ("PATCH", f"/api/decisions/{DID}"), ("DELETE", "/api/decisions"), ("HEAD", "/api/decisions"),
    ("OPTIONS", "/api/decisions"), ("post", f"/api/decisions/{DID}/answer"), ("get", "/api/decisions"),
    ("GET", f"/api/decisions/{DID}/../../sessions"), ("GET", "/api/decisions/../sessions"), ("GET", "//api/decisions"),
    ("GET", "/api//decisions"), ("GET", "/api/decisions%2F"), ("GET", "/api/decisions/%2e%2e"),
    ("GET", "/API/decisions"), ("GET", "/api/decisions\n"), ("GET", "/api/decisions "), ("WS", "/api/decisions"),
    ("WS", f"/api/decisions/{DID}"), ("GET", "/code/decisions"), ("GET", "/decisions"),
]
SCOPED = {"proxy": ["decisions", "decisions_and_email", "decisions_other_forms"],
          "standalone": ["decisions"], "google": ["decisions", "decisions_and_session"]}


def scoped_creds(w: World, mode: str, case: str) -> list[tuple[dict, dict | None]]:
    """(headers, tls extension) for a decisions certificate, or for a subject the gate cannot read."""
    if mode == "proxy":
        base = {"X-Panescope-Secret": SECRET}
        if case == "decisions":
            return [({**base, "X-Auth-Email": "", "X-Auth-Cert-Subject": DECISIONS_DN}, None)]
        if case == "decisions_and_email":  # an email beside the subject does not widen it
            return [({**base, "X-Auth-Email": ALICE, "X-Auth-Cert-Subject": DECISIONS_DN}, None)]
        if case == "decisions_other_forms":  # RDN order, attribute types in lower case or long form
            return [({**base, "X-Auth-Cert-Subject": dn}, None) for dn in DECISIONS_DNS[1:]]
        return [({**base, "X-Auth-Email": ALICE, "X-Auth-Cert-Subject": BAD_DNS[case]}, None)]
    if case == "decisions":
        return [({}, _tls([w.pems["decisions"]]))]
    if case == "decisions_and_session":  # a Google session beside the certificate does not widen it
        return [({"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"}, _tls([w.pems["decisions"]]))]
    headers = {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"} if mode == "google" else {}
    return [(headers, _tls([w.pems[case]]))]


def _scoped_params(targets):
    out = []
    for mode in ("proxy", "standalone", "google"):
        for key, method, path in targets:
            if mode == "google" and key.startswith("AUTH "):
                continue  # answered by the login code before any certificate is looked at
            out.append(pytest.param(mode, key, method, path, id=f"{mode}-{method} {path}"))
    return out


def _send(w: World, mode: str, method: str, path: str, headers: dict, tls_ext) -> Result:
    headers = {**headers, "Origin": ORIGIN, "Accept": "text/html,application/json,*/*", **_ctype(method.upper(), path)}
    return call(w, mode, method, path, headers, tls_ext)


@pytest.mark.parametrize("mode, key, method, path", _scoped_params(ROUTE_TARGETS + AUTH_TARGETS))
def test_a_decisions_certificate_reaches_the_decision_routes_only(world, mode, key, method, path):
    """Every route of the app, every websocket and /code/: a decisions certificate reaches the probe on
    the decision routes and nowhere else; the refusal is the plain 403 (a websocket: closed before accept)."""
    for case in SCOPED[mode]:
        for headers, tls_ext in scoped_creds(world, mode, case):
            r = _send(world, mode, method, path, headers, tls_ext)
            if key in DECISION_KEYS:
                assert r.reached and r.status == 200, (case, r)
                state = world.probes[mode].reached[-1][3]
                assert state == {"identity": f"cert:{AGENT}", "auth": "cert", "scope": "decisions"}, (case, state)
                continue
            assert not r.reached, f"{case} got past the gate on {method} {path}"
            if method == "WS":
                assert r.status == "close", (case, r)
                continue
            assert r.status == 403 and json.loads(r.body) == {"detail": "forbidden"}, (case, r.status, r.body)
            assert_p55(mode, path, r.headers)


@pytest.mark.parametrize("mode, key, method, path", _scoped_params(ROUTE_TARGETS + AUTH_TARGETS))
def test_an_unreadable_scope_is_refused_on_every_route(world, mode, key, method, path):
    """A doubled, unknown, padded or multi-valued OU, a certificate of any scope without a readable device
    name (the OU text inside its CN included), and in
    proxy mode a subject with escapes, quotes, a dotted type or a hex value: refused everywhere, the
    decision routes included, though an email or a session comes with it."""
    cases = list(BAD_DNS) if mode == "proxy" else list(BAD_SUBJECTS)
    for case in cases:
        for headers, tls_ext in scoped_creds(world, mode, case):
            r = _send(world, mode, method, path, headers, tls_ext)
            assert not r.reached, f"{case} got past the gate on {method} {path}"
            if method == "WS":
                assert r.status == "close", (case, r)
            else:
                assert r.status == expected_refusal(mode, case, method, path, tls_ext), (case, r.status)


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_the_near_misses_stay_closed(world, mode):
    """The near misses beside the decision routes stay closed to a decisions certificate (and open to
    a full one, so the refusal is the scope's)."""
    (headers, tls_ext), = scoped_creds(world, mode, "decisions")
    full_headers, full_tls = creds(world, mode, "control")
    for method, path in NEAR_MISSES:
        r = _send(world, mode, method, path, headers, tls_ext)
        assert not r.reached and r.status in (403, "close"), (method, path, r)
        if not path.startswith("/api/decisions") or method.upper() != method:
            continue
        r = _send(world, mode, method, path, full_headers, full_tls)
        assert r.reached or (method == "WS" and r.status == "close"), (method, path, r)


def test_decision_route_table():
    from panescope.security import DECISION_ROUTES, decision_route
    assert DECISION_KEYS <= set(TABLE)
    for key, method, path in ROUTE_TARGETS:
        assert decision_route(method, path.split("?", 1)[0]) is (key in DECISION_KEYS), (key, path)
    assert len(DECISION_ROUTES) == len(DECISION_KEYS)
    assert not any(decision_route(m, p) for m, p in NEAR_MISSES)


def test_scope_readers():
    from panescope.security import Unreadable, dn_scope
    assert dn_scope("CN=alice,O=panescope") == "full" and dn_scope("CN=a b,O=Panel Ltd,C=AZ") == "full"
    assert all(dn_scope(dn) == "decisions" for dn in DECISIONS_DNS)
    for case, dn in BAD_DNS.items():
        if case in NO_NAME:  # read in full; the missing device name is refused by the gate
            assert dn_scope(dn) == ("decisions" if case.startswith("decisions_") else "full")
            continue
        with pytest.raises(Unreadable):
            dn_scope(dn)


# ------------------------------------------------------------------ P55 beyond the probe's plain answer

OWN = [(b"Content-Security-Policy", b"default-src 'none'; sandbox"), (b"x-frame-options", b"SAMEORIGIN"),
       (b"referrer-policy", b"no-referrer"), (b"X-Content-Type-Options", b"nosniff")]


@pytest.mark.parametrize("mode", list(CONTROLS))
@pytest.mark.parametrize("path", ["/api/sessions", "/code/x/y", "/projects/demo"])
@pytest.mark.parametrize("own", [OWN, OWN[:1], OWN[1:2]], ids=["all", "csp", "xfo"])
def test_p55_keeps_a_value_the_response_set(world, mode, path, own):
    """A route's own value stays, once (file previews D56, login pages, the editor's SAMEORIGIN);
    a CSP of its own means no frame-ancestors from the gate."""
    probe = world.probes[mode]
    probe.own = list(own)
    try:
        headers, tls_ext = creds(world, mode, "control")
        r = call(world, mode, "GET", path, headers, tls_ext)
    finally:
        probe.own = []
    assert r.reached and r.status == 200, r
    assert_p55(mode, path, r.headers, {k.lower(): v for k, v in own})


@pytest.fixture
def real_standalone(world, tmp_path, monkeypatch):
    """A standalone app with its real handlers (no probe), the SPA of ``world`` and a projects root."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.png").write_bytes(b"\x89PNG....")
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    app = create_app(Settings(secret="", allowed_origin=ORIGIN, auth_mode="standalone"), google=None)

    def boom():
        raise RuntimeError("boom")

    app.add_api_route("/api/boom-p55", boom)  # not in TABLE: this app is not one of world's
    app.router.routes.insert(0, app.router.routes.pop())  # ahead of the SPA's catch-all
    return app


@pytest.mark.parametrize("path, qs, status, own", [
    ("/projects/demo", b"", 200, {}),  # the SPA's index.html (P23)
    ("/assets/index.js", b"", 200, {}),
    ("/api/files/raw", b"path=a.png", 200,  # a file preview keeps its own CSP (D56) and nosniff
     {b"content-security-policy": b"default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"}),
    ("/api/files/raw", b"path=missing", 404,
     {b"content-security-policy": b"default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; sandbox"}),
    ("/api/no-such-route", b"", 404, {}),
])
def test_p55_on_real_handlers(world, real_standalone, path, qs, status, own):
    out, exc = asgi(real_standalone, "GET", path, {}, _tls([world.pems["device"]]), qs)
    assert exc is None and out[0]["status"] == status, (exc, out[:1])
    assert_p55("standalone", path, out[0]["headers"], own)


@pytest.mark.parametrize("qs, rng, status", [
    (b"path=a.mp4", None, 200), (b"path=a.mp4", "bytes=2-5", 206), (b"path=a.mp4", "bytes=50-60", 416),
    (b"path=a.mp4", "bytes=zz", 400), (b"path=a.mp4", "bytes=0-1,4-5", 206), (b"path=a.mkv", None, 415),
    (b"path=a.png", "bytes=0-1", 206),
])
def test_p55_on_media_and_ranges(world, real_standalone, tmp_path, qs, rng, status):
    """Every answer of /raw, ranges and refused ranges included, keeps the file routes' own CSP."""
    (tmp_path / "root" / "a.mp4").write_bytes(b"0123456789")
    (tmp_path / "root" / "a.mkv").write_bytes(b"0123456789")
    out, exc = asgi(real_standalone, "GET", "/api/files/raw", {"Range": rng} if rng else {},
                    _tls([world.pems["device"]]), qs)
    assert exc is None and out[0]["status"] == status, (exc, out[:1])
    assert_p55("standalone", "/api/files/raw", out[0]["headers"],
               {b"content-security-policy": b"default-src 'none'; img-src 'self' data:; "
                                            b"style-src 'unsafe-inline'; sandbox"})


def test_p55_on_an_unhandled_error(world, real_standalone):
    """The framework's 500 page sits outside the gate; the gate answers first, with the headers,
    and the error still reaches the server's log."""
    out, exc = asgi(real_standalone, "GET", "/api/boom-p55", {}, _tls([world.pems["device"]]))
    assert isinstance(exc, RuntimeError) and out[0]["status"] == 500
    assert [m for m in out if m["type"] == "http.response.start"] == out[:1]  # one answer, not two
    assert_p55("standalone", "/api/boom-p55", out[0]["headers"])


# ------------------------------------------------------------------ D24 fails closed

ODD_METHODS = ["PROPFIND", "MKCOL", "post", "patch", "delete", "Put"]


@pytest.mark.parametrize("mode", list(CONTROLS))
@pytest.mark.parametrize("method", ODD_METHODS)
@pytest.mark.parametrize("path", ["/code/x/y", "/api/sessions"])
def test_any_other_method_needs_the_origin(world, mode, method, path):
    """Every method but GET/HEAD/OPTIONS, in any case, is held to D24: a wrong or missing
    Origin is refused before the app; with the Origin, /code is content-type free (D78)
    and everything else still needs JSON."""
    for origin in ORIGINS.values():
        headers, tls_ext = creds(world, mode, "control")
        headers["Content-Type"] = "application/json"
        if origin is not None:
            headers["Origin"] = origin
        r = call(world, mode, method, path, headers, tls_ext)
        assert r.status == 403 and not r.reached, (origin, r)
        assert json.loads(r.body) == {"detail": "forbidden origin"}
        assert_p55(mode, path, r.headers)
    headers, tls_ext = creds(world, mode, "control")
    headers.update({"Origin": ORIGIN, "Content-Type": "text/plain"})
    r = call(world, mode, method, path, headers, tls_ext)
    if path.startswith("/code/") or method.upper() == "DELETE":  # D78; a DELETE without a body
        assert r.reached and r.status == 200, r
    else:
        assert r.status == 415 and not r.reached, r
        headers["Content-Type"] = "application/json"
        r = call(world, mode, method, path, headers, tls_ext)
        assert r.reached and r.status == 200, r


@pytest.mark.parametrize("mode", list(CONTROLS))
@pytest.mark.parametrize("method", ["GET", "HEAD", "OPTIONS", "head", "options"])
def test_safe_methods_need_no_origin(world, mode, method):
    headers, tls_ext = creds(world, mode, "control")
    r = call(world, mode, method, "/code/x/y", headers, tls_ext)
    assert r.reached and r.status == 200, r
    assert_p55(mode, "/code/x/y", r.headers)


# ------------------------------------------------------------------ another site, or an opaque origin

# What a browser sends from a page that is not the panel's own: a sandboxed document (the run tab of
# an HTML file: an opaque origin) sends Origin: null and Sec-Fetch-Site: cross-site; another site, or a
# sibling host, the same Sec-Fetch-Site values. Values in odd case or with spaces count the same.
FOREIGN = {
    "origin_null": {"Origin": "null"},
    "origin_null_case": {"Origin": " NULL "},
    "origin_null_and_site": {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
    "site_cross": {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"},
    "site_same_site": {"Origin": ORIGIN, "Sec-Fetch-Site": "same-site"},
    "site_case": {"Origin": ORIGIN, "Sec-Fetch-Site": " Cross-Site"},
    "site_unknown": {"Origin": ORIGIN, "Sec-Fetch-Site": "sideways"},
    "site_empty": {"Origin": ORIGIN, "Sec-Fetch-Site": ""},
}
API_TARGETS = [t for t in ROUTE_TARGETS if t[2].startswith(("/api/", "/ws/"))]
OTHER_TARGETS = [t for t in ROUTE_TARGETS if not t[2].startswith(("/api/", "/ws/"))]


@pytest.mark.parametrize("mode", list(CONTROLS))
@pytest.mark.parametrize("key, method, path", API_TARGETS, ids=[f"{m} {p}" for _, m, p in API_TARGETS])
def test_every_api_route_refuses_another_site(world, mode, key, method, path):
    """Valid credentials (the browser sends the client certificate to any page's request), the right
    content type, and still refused before the app: every method, every websocket."""
    for case, extra in FOREIGN.items():
        for control in CONTROLS[mode]:
            headers, tls_ext = creds(world, mode, control)
            headers.update(_ctype(method, path))
            headers.update(extra)
            r = call(world, mode, method, path, headers, tls_ext)
            assert not r.reached, f"{case} got past the gate on {method} {path}"
            if method == "WS":
                assert r.status == "close", (case, r)
                continue
            assert r.status == 403, (case, r)
            if case.startswith("origin_null"):
                assert json.loads(r.body) == {"detail": "forbidden origin"}, (case, r.body)
            else:
                assert json.loads(r.body) == {"detail": "cross-site request refused"}, (case, r.body)
            assert_p55(mode, path, r.headers)
    # the panel's own page: same-origin, or a typed address ("none"), passes
    for site in ("same-origin", "none", " Same-Origin "):
        headers, tls_ext = creds(world, mode, "control")
        headers.update({**_ctype(method, path), "Origin": ORIGIN, "Sec-Fetch-Site": site})
        r = call(world, mode, method, path, headers, tls_ext)
        assert r.reached and r.status == (200 if method != "WS" else "accept"), (site, r)


@pytest.mark.parametrize("key, method, path", OTHER_TARGETS, ids=[f"{m} {p}" for _, m, p in OTHER_TARGETS])
def test_other_paths_take_a_navigation_from_another_site(world, key, method, path):
    """The SPA (a link from a mail, the login's redirect) and the editor keep their own rules."""
    for mode in CONTROLS:
        headers, tls_ext = creds(world, mode, "control")
        headers.update({**_ctype(method, path), "Origin": ORIGIN, "Sec-Fetch-Site": "cross-site"})
        r = call(world, mode, method, path, headers, tls_ext)
        assert r.reached, (mode, r)


@pytest.mark.parametrize("path", ["/api", "/ws", "/api/", "/api/x/y", "/ws/x"])
def test_the_rule_covers_the_bare_prefixes(world, path):
    headers, tls_ext = creds(world, "proxy", "control")
    headers["Sec-Fetch-Site"] = "cross-site"
    assert call(world, "proxy", "GET", path, headers, tls_ext).status == 403
    for near in ("/apix", "/wsx/y", "/assets/api/x"):
        assert call(world, "proxy", "GET", near, headers, tls_ext).reached


# ------------------------------------------------------------------ /auth/* with Google on (P43)

def _cookie(r: Result, name: str) -> str | None:
    for k, v in r.headers:
        if k == b"set-cookie" and v.decode().startswith(name + "=") and "Max-Age=0" not in v.decode():
            return v.decode().split(";")[0].split("=", 1)[1]
    return None


@pytest.mark.parametrize("method, path", [(m, p) for _, m, p in AUTH_TARGETS])
def test_auth_paths_refuse_plain_http(world, method, path):
    headers = {**FORGED_PROXY, "Origin": ORIGIN, "Cookie": f"{oidc.SESSION_COOKIE}={_session(world)}"}
    r = call(world, "google", method, path, headers, None)
    assert r.status == 403 and not r.reached
    assert_p55("google", path, r.headers)


def test_auth_login_gives_no_session_and_wrong_methods(world):
    r = call(world, "google", "GET", "/auth/login", {}, _tls())
    assert r.status == 302 and not r.reached
    assert_p55("google", "/auth/login", r.headers, LOGIN_OWN)
    assert dict(r.headers)[b"location"].startswith(b"https://fake.test/auth?")
    assert _cookie(r, oidc.SESSION_COOKIE) is None and _cookie(r, oidc.LOGIN_COOKIE)
    for method, path in (("POST", "/auth/login"), ("POST", "/auth/callback"), ("GET", "/auth/logout")):
        r = call(world, "google", method, path, {"Origin": ORIGIN}, _tls())
        assert r.status == 405 and not r.reached, (method, path)
        assert_p55("google", path, r.headers, LOGIN_OWN)
    r = call(world, "google", "WS", "/auth/login", {"Origin": ORIGIN}, _tls())  # not a websocket route
    assert r.status == "close" and not r.reached


def _callback(w: World, *, state=None, cookie=True, **authorize_kw):
    """A login at the fake provider, then the callback; (Result, (code, state, login cookie))."""
    r = call(w, "google", "GET", "/auth/login", {}, _tls())
    login = _cookie(r, oidc.LOGIN_COOKIE)
    code, st = w.fake.authorize(dict(r.headers)[b"location"].decode(), **authorize_kw)
    h = {"Cookie": f"{oidc.LOGIN_COOKIE}={login}"} if cookie else {}
    qs = f"code={code}&state={st if state is None else state}".encode()
    return call(w, "google", "GET", "/auth/callback", h, _tls(), qs), (code, st, login)


@pytest.mark.parametrize("case", ["no_login_cookie", "state_mismatch", "disallowed_email", "forged_token",
                                  "unverified_email", "wrong_aud"])
def test_auth_callback_refuses(world, case):
    from cryptography.hazmat.primitives.asymmetric import rsa
    kw = {"no_login_cookie": {"cookie": False}, "state_mismatch": {"state": "not-the-state"},
          "disallowed_email": {"email": "mallory@example.com"},
          "forged_token": {"sign_with": rsa.generate_private_key(public_exponent=65537, key_size=2048)},
          "unverified_email": {"tamper": lambda c: c.update(email_verified=False)},
          "wrong_aud": {"tamper": lambda c: c.update(aud="other")}}[case]
    r, _ = _callback(world, **kw)
    assert r.status == 403 and not r.reached and _cookie(r, oidc.SESSION_COOKIE) is None
    assert_p55("google", "/auth/callback", r.headers, LOGIN_OWN)


def test_auth_callback_replay_refused(world):
    r, (code, st, login) = _callback(world)
    assert r.status == 303 and _cookie(r, oidc.SESSION_COOKIE)  # the control: a real login works once
    r = call(world, "google", "GET", "/auth/callback", {"Cookie": f"{oidc.LOGIN_COOKIE}={login}"}, _tls(),
             f"code={code}&state={st}".encode())
    assert r.status == 403 and not r.reached and _cookie(r, oidc.SESSION_COOKIE) is None


@pytest.mark.parametrize("origin", list(ORIGINS))
def test_auth_logout_refuses_a_wrong_origin(world, origin):
    c = _session(world)
    h = {"Cookie": f"{oidc.SESSION_COOKIE}={c}", "Content-Type": "application/json"}
    if ORIGINS[origin]:
        h["Origin"] = ORIGINS[origin]
    r = call(world, "google", "POST", "/auth/logout", h, _tls())
    assert r.status == 403 and not r.reached
    assert world.google.session({"headers": [(b"cookie", f"{oidc.SESSION_COOKIE}={c}".encode())]})  # still valid
    r = call(world, "google", "POST", "/auth/logout", {**h, "Origin": ORIGIN}, _tls())  # the control
    assert_p55("google", "/auth/logout", r.headers, LOGIN_OWN)
    assert r.status == 200 and not world.google.session(
        {"headers": [(b"cookie", f"{oidc.SESSION_COOKIE}={c}".encode())]})


# ------------------------------------------------------------------ real servers, one pass per mode

class Served:
    def __init__(self, app, *, tls_on: bool):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))  # never 0.0.0.0 or a LAN address
        self.port = self.sock.getsockname()[1]
        kw = {}
        if tls_on:
            http, ws = tls.protocol_classes()
            kw = {"http": http, "ws": ws,
                  "ssl_context_factory": tlsctx.uvicorn_factory()}
        self.scheme = "https" if tls_on else "http"
        self.server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="critical", **kw))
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

    @property
    def base(self) -> str:
        return f"{self.scheme}://localhost:{self.port}"

    def ws(self, path, ctx=None, headers=None, origin=ORIGIN) -> int:
        """101 when the probe accepted, else the HTTP status of the refused handshake."""
        url = f"{'wss' if ctx else 'ws'}://localhost:{self.port}{path}"
        kw = {"ssl": ctx} if ctx else {}
        try:
            with ws_connect(url, origin=origin, additional_headers=headers or {}, open_timeout=5, **kw):
                return 101
        except InvalidStatus as e:
            return e.response.status_code


def _ctx(w: World, device: str | None = None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(w.pki["ca"] / "ca.crt"))
    if device:
        ctx.load_cert_chain(str(w.pki[device] / "cert.pem"), str(w.pki[device] / "key.pem"))
    return ctx


def _sweep(s: Served, w: World, mode: str, *, ok_ctx, ok_headers, bad_ctx, bad_headers, bad_status):
    """Each route: refused with ``bad_*``; with ``ok_*`` a wrong Origin is refused on mutations and
    websockets, and the right one reaches the probe."""
    probe = w.probes[mode]
    for key, method, path in ROUTE_TARGETS + (AUTH_TARGETS if mode != "google" else []):
        probe.reached.clear()
        if method == "WS":
            assert s.ws(path, bad_ctx, bad_headers) == 403, (mode, path)
            assert s.ws(path, ok_ctx, ok_headers, origin="https://evil.example") == 403, (mode, path)
            assert not probe.reached, (mode, path)
            assert s.ws(path, ok_ctx, ok_headers) == 101 and probe.reached, (mode, path)
            continue
        h = {"Origin": ORIGIN, **_ctype(method, path)}
        with httpx.Client(verify=bad_ctx or True, timeout=5) as c:
            r = c.request(method, s.base + path, headers={**h, **bad_headers})
            assert r.status_code == bad_status, (mode, method, path)
            assert_p55(mode, path, r.headers.raw)
        with httpx.Client(verify=ok_ctx or True, timeout=5) as c:
            if method in MUTATING:
                r = c.request(method, s.base + path, headers={**h, **ok_headers, "Origin": "https://evil.example"})
                assert r.status_code == 403, (mode, method, path)
                assert_p55(mode, path, r.headers.raw)
            assert not probe.reached, (mode, method, path)
            r = c.request(method, s.base + path, headers={**h, **ok_headers})
            assert r.status_code == 200 and r.headers.get("x-probe") == "reached", (mode, method, path)
            assert_p55(mode, path, r.headers.raw)


def test_real_server_proxy(world):
    with Served(world.apps["proxy"], tls_on=False) as s:
        _sweep(s, world, "proxy", ok_ctx=None, ok_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": ALICE},
               bad_ctx=None,
               bad_headers={"X-Auth-Email": ALICE, "X-Panel-Secret": SECRET}, bad_status=401)


def test_real_server_standalone(world):
    with Served(world.apps["standalone"], tls_on=True) as s:
        nocert = _ctx(world)
        probe = world.probes["standalone"]
        probe.reached.clear()
        # CERT_OPTIONAL (P49) still fails a certificate that is sent: another CA, or revoked at start
        for ctx in (_ctx(world, "foreign"), _ctx(world, "revoked")):
            with pytest.raises((ssl.SSLError, httpx.TransportError, OSError)):
                with httpx.Client(verify=ctx, timeout=5) as c:
                    c.get(s.base + "/api/whoami")
        assert not probe.reached
        # no certificate: the handshake passes and the gate refuses it on every route (403, websockets too);
        # with the device certificate a wrong Origin is refused and the right one reaches the probe
        _sweep(s, world, "standalone", ok_ctx=_ctx(world, "device"), ok_headers={}, bad_ctx=nocert,
               bad_headers={**FORGED_PROXY, "Cookie": f"{oidc.SESSION_COOKIE}={_session(world)}"}, bad_status=403)
        # a browser navigation without a certificate gets the readable refusal; an API client the plain 403
        probe.reached.clear()
        with httpx.Client(verify=nocert, timeout=5) as c:
            for path in ("/", "/projects/demo", "/code/"):
                r = c.get(s.base + path, headers={"Accept": "text/html,*/*"})
                assert r.status_code == 403 and r.headers["content-type"].startswith("text/html"), path
                assert_refusal_page(world, r.content, sent=False)
                assert_p55("standalone", path, r.headers.raw, LOGIN_OWN)
            r = c.get(s.base + "/api/whoami", headers={"Accept": "text/html,*/*"})
            assert r.status_code == 403 and r.json() == {"detail": "forbidden"}
        assert not probe.reached


def _decisions_sweep(s: Served, w: World, mode: str, ctx, headers: dict) -> None:
    probe = w.probes[mode]
    for key, method, path in ROUTE_TARGETS:
        probe.reached.clear()
        if method == "WS":
            assert s.ws(path, ctx, headers) == 403 and not probe.reached, (mode, path)
            continue
        with httpx.Client(verify=ctx or True, timeout=5) as c:
            r = c.request(method, s.base + path, headers={"Origin": ORIGIN, **_ctype(method, path), **headers})
        if key in DECISION_KEYS:
            assert r.status_code == 200 and r.headers.get("x-probe") == "reached", (mode, method, path)
        else:
            assert r.status_code == 403 and not probe.reached, (mode, method, path, r.status_code)
            assert method == "HEAD" or r.json() == {"detail": "forbidden"}, (mode, method, path)


def test_real_server_decisions_certificate(world):
    """Over real TLS (the leaf as the TLS layer hands it over) and through a real proxy-mode server."""
    with Served(world.apps["standalone"], tls_on=True) as s:
        _decisions_sweep(s, world, "standalone", _ctx(world, "agent"), {})
    with Served(world.apps["proxy"], tls_on=False) as s:
        _decisions_sweep(s, world, "proxy", None, {"X-Panescope-Secret": SECRET, "X-Auth-Email": ALICE,
                                                   "X-Auth-Cert-Subject": DECISIONS_DN})


@pytest.mark.parametrize("mode", ["standalone", "google"])
def test_real_server_plain_http_in_standalone(world, mode):
    """P38 (b): a hand-run plain uvicorn with a standalone app refuses everything, even from loopback
    and even with the secret, the proxy's identity headers and a valid session cookie."""
    bad = {**FORGED_PROXY, "Cookie": f"{oidc.SESSION_COOKIE}={_session(world)}"}
    probe = world.probes[mode]
    probe.reached.clear()
    with Served(world.apps[mode], tls_on=False) as s:
        with httpx.Client(timeout=5) as c:
            for key, method, path in ROUTE_TARGETS + AUTH_TARGETS:
                if method == "WS":
                    assert s.ws(path, None, bad) == 403, path
                    continue
                r = c.request(method, s.base + path, headers={**bad, "Origin": ORIGIN, **_ctype(method, path)})
                assert r.status_code == 403, (method, path)
                assert_p55(mode, path, r.headers.raw)
    assert not probe.reached


def test_real_server_google(world):
    with Served(world.apps["google"], tls_on=True) as s:
        nocert = _ctx(world)
        for dev in ("foreign", "revoked"):  # CERT_OPTIONAL still fails a presented bad certificate
            with pytest.raises((ssl.SSLError, httpx.TransportError, OSError)):
                with httpx.Client(verify=_ctx(world, dev), timeout=5) as c:
                    c.get(s.base + "/api/whoami")
        dead = _session(world)
        del world.google._sessions[_sid(world, dead)]
        live = {"Cookie": f"{oidc.SESSION_COOKIE}={_session(world)}"}
        _sweep(s, world, "google", ok_ctx=nocert, ok_headers=live, bad_ctx=nocert,
               bad_headers={"Cookie": f"{oidc.SESSION_COOKIE}={dead}", **FORGED_PROXY, "Accept": "application/json"},
               bad_status=403)
        with httpx.Client(verify=nocert, timeout=5, follow_redirects=False) as c:
            assert c.get(s.base + "/auth/login").status_code == 302
            assert c.post(s.base + "/auth/logout", headers={**live, "Origin": "https://evil.example"}).status_code == 403
            assert c.get(s.base + "/auth/callback?code=x&state=y").status_code == 403


# ------------------------------------------------------------------ a hub: exactly two routes open

OPEN = {("POST", "/hub/join"), ("WS", "/hub/link")}


@pytest.fixture(scope="module")
def hub_world(world, tmp_path_factory):
    """The same three modes on a hub (``[hub] enabled``), probes installed the same way."""
    from panescope.security import open_route
    cfg = Path(config.config_path()[0])
    before = cfg.read_text()
    state = tmp_path_factory.mktemp("hubstate")
    try:
        cfg.write_text(before + f'[hub]\nenabled = true\n[paths]\nstate_dir = "{state}"\n')
        config.reload()
        standalone = Settings(secret="", allowed_origin=ORIGIN, auth_mode="standalone")
        apps = {"proxy": create_app(Settings(SECRET, ORIGIN)),
                "standalone": create_app(standalone, google=None),
                "google": create_app(standalone, google=world.google)}
        assert all(a.state.hub is not None for a in apps.values())
        probes = {m: _install_probe(a) for m, a in apps.items()}
    finally:
        cfg.write_text(before)
        config.reload()
    assert all(open_route("websocket" if m == "WS" else "http", m if m != "WS" else None, p) for m, p in OPEN)
    yield World(world.pki, apps, probes, world.google, world.fake, world.pems)


# A hub adds the machine addresses (hub/passthrough.py), the two lists over all machines (hub/collector.py; who
# reaches them: test_hub_collector.py) and the machine mutes (hub/pushes.py; test_hub_pushes.py), and nothing else.
HUB_ONLY = {f"{m} /m/{{name}}/api/{{rest:path}}" for m in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")} \
    | {"WS /m/{name}/ws/{rest:path}", "GET /api/machines/summary", "GET /api/machines/decisions",
       "POST /api/machines/mute", "POST /api/machines/unmute"}


def test_the_hub_has_the_same_routes(world, hub_world):
    for mode, app in hub_world.apps.items():
        assert missing_from_table(app) == (HUB_ONLY, set()), mode
        assert world.apps[mode].state.hub is None                # the role is off by default
        assert not (set(walk(world.apps[mode].routes)) & HUB_ONLY)


def _case_request(w: World, mode: str, method: str, path: str, case: str) -> Result:
    """``test_route_refuses``'s request for one case."""
    if case.startswith("origin_"):
        headers, tls_ext = creds(w, mode, "control")
        if ORIGINS[case] is not None:
            headers["Origin"] = ORIGINS[case]
    else:
        headers, tls_ext = creds(w, mode, case)
        headers["Origin"] = ORIGIN
    headers.update(_ctype(method, path))
    headers.setdefault("Accept", "text/html,application/json,*/*")
    return call(w, mode, method, path, headers, tls_ext)


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_a_hub_opens_nothing_else(world, hub_world, mode):
    """Every route, every case of ``test_route_refuses`` and every decisions or unreadable certificate:
    the hub answers exactly as an instance without the role, except on the two open routes."""
    n = 0
    for p in _cases():
        m, method, path, case = p.values
        if m != mode or (method, path) in OPEN:
            continue
        a = _case_request(world, mode, method, path, case)
        b = _case_request(hub_world, mode, method, path, case)
        assert (a.status, a.reached, a.body) == (b.status, b.reached, b.body), (method, path, case, a, b)
        n += 1
    for key, method, path in ROUTE_TARGETS + AUTH_TARGETS:
        if (method, path) in OPEN or (mode == "google" and key.startswith("AUTH ")):
            continue
        cases = SCOPED[mode] + (list(BAD_DNS) if mode == "proxy" else list(BAD_SUBJECTS))
        for case in cases:
            for headers, tls_ext in scoped_creds(world, mode, case):
                a = _send(world, mode, method, path, headers, tls_ext)
                b = _send(hub_world, mode, method, path, headers, tls_ext)
                assert (a.status, a.reached) == (b.status, b.reached), (method, path, case)
                n += 1
    assert n > 1000


# Paths and methods beside the two open routes: on a hub they are judged like any other route.
HUB_NEAR = [
    ("GET", "/hub/join"), ("HEAD", "/hub/join"), ("PUT", "/hub/join"), ("DELETE", "/hub/join"), ("post", "/hub/join"),
    ("OPTIONS", "/hub/join"), ("WS", "/hub/join"), ("POST", "/hub/link"), ("GET", "/hub/link"),
    ("POST", "/hub/join/"), ("POST", "/hub//join"), ("POST", "/hub/joinx"), ("POST", "/Hub/join"),
    ("POST", "/hub/join/x"), ("POST", "/hub"), ("POST", "/hub/"), ("POST", "//hub/join"), ("POST", "/hub/join "),
    ("POST", "/hub/join\x00"), ("POST", "/api/hub/join"), ("POST", "/m/x/hub/join"), ("POST", "/hub/../hub/join"),
    ("WS", "/hub/link/"), ("WS", "/hub/link/x"), ("WS", "/hub/linkx"), ("WS", "/Hub/link"), ("WS", "//hub/link"),
    ("WS", "/ws/hub/link"), ("WS", "/m/x/hub/link"), ("WS", "/hub/link\x00"), ("WS", "/hub"),
]


def _anonymous(w: World, mode: str) -> tuple[dict, dict | None]:
    return ({"X-Panescope-Secret": SECRET}, None) if mode == "proxy" else ({}, _tls())


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_the_near_misses_need_a_login_on_a_hub(world, hub_world, mode):
    headers, tls_ext = _anonymous(hub_world, mode)
    for method, path in HUB_NEAR:
        h = {**headers, "Content-Type": "application/json", "Accept": "application/json"}
        a = call(world, mode, method, path, dict(h), tls_ext)
        b = call(hub_world, mode, method, path, dict(h), tls_ext)
        assert not b.reached and b.status in (401, 403, "close"), (method, path, b)
        assert (a.status, a.body) == (b.status, b.body), (method, path)


def _open_call(w: World, mode: str, method: str, headers: dict, tls_ext) -> Result:
    path = "/hub/join" if method == "POST" else "/hub/link"
    h = dict(headers)
    if method == "POST":
        h.setdefault("Content-Type", "application/json")
    return call(w, mode, method, path, h, tls_ext)


def _open_cases(w: World, mode: str) -> list[tuple[str, dict, dict | None, bool]]:
    """(case, headers, tls extension, reaches the route?) for the two open routes."""
    dev = [w.pems["device"]]
    out: list[tuple[str, dict, dict | None, bool]] = []
    if mode == "proxy":
        s = {"X-Panescope-Secret": SECRET}
        out += [("secret_only", s, None, True),
                ("empty_identity", {**s, "X-Auth-Email": " ", "X-Auth-Cert-Subject": ""}, None, True),
                ("email", {**s, "X-Auth-Email": ALICE}, None, True),
                ("full_cert", {**s, "X-Auth-Cert-Subject": "CN=alice,O=panescope"}, None, True),
                ("no_secret", {}, None, False), ("no_secret_but_identity", {"X-Auth-Email": ALICE}, None, False),
                ("wrong_secret", {"X-Panescope-Secret": "x" * 40}, None, False),
                ("old_header", {"X-Panel-Secret": SECRET}, None, False),
                ("standalone_creds", {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"}, _tls(dev), False)]
        out += [(f"decisions_{i}", {**s, "X-Auth-Cert-Subject": dn}, None, False) for i, dn in enumerate(DECISIONS_DNS)]
        out += [("decisions_and_email", {**s, "X-Auth-Email": ALICE, "X-Auth-Cert-Subject": DECISIONS_DN}, None, False)]
        out += [(f"bad_dn_{c}", {**s, "X-Auth-Email": ALICE, "X-Auth-Cert-Subject": dn}, None, False)
                for c, dn in BAD_DNS.items()]
        base: tuple[dict, dict | None] = (s, None)
    else:
        out += [("tls_no_cert", {}, _tls(), True), ("device_cert", {}, _tls(dev), True),
                ("forged_proxy_headers", dict(FORGED_PROXY), _tls(), True),      # never read in standalone
                ("plain_http", dict(FORGED_PROXY), None, False),
                ("cert_error", {}, _tls(dev, error="SSLError: certificate verify failed"), False),
                ("decisions", {}, _tls([w.pems["decisions"]]), False),
                ("decisions_and_session", {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"},
                 _tls([w.pems["decisions"]]), False)]
        out += [(c, {}, _tls([w.pems[c.removesuffix("_ca").removesuffix("_cert")]]), False)
                for c in ("foreign_ca", "revoked", "expired_cert", "forged_cert")]
        out += [(f"bad_subject_{c}", {}, _tls([w.pems[c]]), False) for c in BAD_SUBJECTS]
        if mode == "google":
            out += [("session", {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w)}"}, _tls(), True),
                    ("session_disallowed", {"Cookie": f"{oidc.SESSION_COOKIE}={_session(w, 'mallory@example.com')}"},
                     _tls(), True)]                                           # an unusable session is no credential
        base = ({}, _tls())
    for name, value in [("Origin", ORIGIN), ("Origin", "https://evil.example"), ("Origin", "null"),
                        ("Sec-Fetch-Site", "same-origin"), ("Sec-Fetch-Site", "none"), ("Sec-Fetch-Mode", "cors"),
                        ("Sec-Fetch-Dest", "empty")]:
        out.append((f"browser_{name}_{value}", {**base[0], name: value}, base[1], False))
    return out


FULL_CREDENTIALS = ("email", "full_cert", "device_cert", "session")


@pytest.mark.parametrize("mode", list(CONTROLS))
@pytest.mark.parametrize("method", ["POST", "WS"])
def test_the_two_open_routes_on_a_hub(world, hub_world, mode, method):
    """Without a login the two routes reach the app, still behind the secret (proxy) or TLS
    (standalone); a credential that comes along must pass and be of full scope and is never used;
    a browser's header refuses. On an instance without the role every case without a full
    credential is refused."""
    for case, headers, tls_ext, reaches in _open_cases(hub_world, mode):
        r = _open_call(hub_world, mode, method, headers, tls_ext)
        assert r.reached is reaches, (case, r)
        if reaches:
            assert r.status == (200 if method == "POST" else "accept"), (case, r)
            assert hub_world.probes[mode].reached[-1][3] == {"identity": "anonymous", "auth": "none",
                                                             "scope": "none"}, case
        else:
            if method == "WS":
                assert r.status == "close", (case, r)
            else:
                want = 401 if mode == "proxy" and case in ("no_secret", "no_secret_but_identity", "old_header",
                                                           "standalone_creds") else 403
                assert r.status == want and b"detail" in r.body, (case, r.status, r.body)
                assert_p55(mode, "/hub/join", r.headers)
        if case not in FULL_CREDENTIALS:
            off = _open_call(world, mode, method, headers, tls_ext)     # the same without the role
            assert not off.reached, (case, off)


@pytest.mark.parametrize("mode", list(CONTROLS))
@pytest.mark.parametrize("ctype, ok", [(None, False), ("", False), ("text/plain", False),
                                       ("application/x-www-form-urlencoded", False), ("multipart/form-data", False),
                                       ("application/json", True), ("application/json; charset=utf-8", True),
                                       ("Application/JSON", True), ("application/jsonx", False)])
def test_the_join_takes_json_only(hub_world, mode, ctype, ok):
    headers, tls_ext = _anonymous(hub_world, mode)
    if ctype is not None:
        headers = {**headers, "Content-Type": ctype}
    r = call(hub_world, mode, "POST", "/hub/join", headers, tls_ext)
    assert r.reached is ok and r.status == (200 if ok else 415), (ctype, r)


# ------------------------------------------------------------------ a hub: a machine's address, judged by its inner path
# The probe stands where the pass-through would answer: reaching it means the gate let the request
# through. Every API route and websocket of the app, under /m/box, must be judged exactly as the same
# route on an instance without the role, case for case (test_route_refuses, the cross-site cases);
# a certificate of any other scope gets nothing under /m/.

MACHINE = "/m/box"
M_API = [(key, method, MACHINE + path) for key, method, path in API_TARGETS]
M_PAGES = [("GET", MACHINE), ("GET", MACHINE + "/"), ("GET", MACHINE + "/sessions"), ("HEAD", MACHINE + "/files"),
           ("GET", MACHINE + "/code/"), ("GET", MACHINE + "/assets/index.js")]


def _inner(path: str) -> str:
    return path[len(MACHINE):] if path.startswith(MACHINE + "/") else path


def _machine_request(w: World, mode: str, method: str, path: str, case: str, *, inner_ctype: bool) -> Result:
    """``_case_request`` with the content type of the inner path (or of the whole path, to compare)."""
    if case.startswith("origin_"):
        headers, tls_ext = creds(w, mode, "control")
        if ORIGINS[case] is not None:
            headers["Origin"] = ORIGINS[case]
    else:
        headers, tls_ext = creds(w, mode, case)
        headers["Origin"] = ORIGIN
    headers.update(_ctype(method, _inner(path) if inner_ctype else path))
    headers.setdefault("Accept", "text/html,application/json,*/*")
    return call(w, mode, method, path, headers, tls_ext)


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_a_machine_address_is_judged_by_its_inner_path(world, hub_world, mode):
    n = 0
    for p in _cases():
        m, method, path, case = p.values
        if m != mode or not path.startswith(("/api/", "/ws/")):
            continue
        a = _machine_request(world, mode, method, path, case, inner_ctype=True)
        b = _machine_request(hub_world, mode, method, MACHINE + path, case, inner_ctype=True)
        assert (a.status, a.reached, a.body) == (b.status, b.reached, b.body), (method, path, case, a, b)
        if method != "WS":
            assert_p55(mode, path, b.headers, LOGIN_OWN if mode == "google" and b.status == 401 else None)
        if b.reached:
            got = hub_world.probes[mode].reached[-1]
            assert got[2] == MACHINE + path.split("?")[0] and got[3]["scope"] == "full", got
        n += 1
    assert n > 500


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_the_content_type_rule_reads_the_inner_path(hub_world, mode):
    """The upload exception holds for /m/<name>/api/files/upload and nowhere else; JSON elsewhere."""
    headers, tls_ext = creds(hub_world, mode, "control")
    for path, ctype, ok in [(MACHINE + "/api/files/upload", "application/octet-stream", True),
                            (MACHINE + "/api/files/upload", "application/json", False),
                            (MACHINE + "/api/files/mkdir", "application/octet-stream", False),
                            (MACHINE + "/api/files/mkdir", "application/json", True),
                            ("/m/other/api/files/upload", "application/octet-stream", True),
                            (MACHINE + "/code/x/upload", "multipart/form-data", False),     # no /code exemption
                            (MACHINE + "/api/files/upload/", "application/octet-stream", False)]:
        r = call(hub_world, mode, "POST", path, {**headers, "Origin": ORIGIN, "Content-Type": ctype}, tls_ext)
        assert r.reached is ok and (ok or r.status == 415), (path, ctype, r)


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_a_machine_address_refuses_another_site(hub_world, mode):
    for key, method, path in M_API:
        for case, extra in FOREIGN.items():
            for control in CONTROLS[mode]:
                headers, tls_ext = creds(hub_world, mode, control)
                headers.update({**_ctype(method, _inner(path)), **extra})
                r = call(hub_world, mode, method, path, headers, tls_ext)
                assert not r.reached and r.status == ("close" if method == "WS" else 403), (case, path, r)
        headers, tls_ext = creds(hub_world, mode, "control")
        headers.update({**_ctype(method, _inner(path)), "Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"})
        assert call(hub_world, mode, method, path, headers, tls_ext).reached, path


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_nothing_under_a_machine_address_for_another_scope(world, hub_world, mode):
    """A decisions certificate (the decision routes included) and an unreadable subject: refused on
    every API route, websocket and page under /m/."""
    targets = [(m, p) for _, m, p in M_API] + M_PAGES + [("GET", MACHINE + "/api/decisions"),
                                                         ("POST", f"{MACHINE}/api/decisions/{DID}/answer")]
    cases = SCOPED[mode] + (list(BAD_DNS) if mode == "proxy" else list(BAD_SUBJECTS))
    n = 0
    for method, path in targets:
        for case in cases:
            for headers, tls_ext in scoped_creds(hub_world, mode, case):
                h = {**headers, "Origin": ORIGIN, "Accept": "application/json", **_ctype(method, _inner(path))}
                r = call(hub_world, mode, method, path, h, tls_ext)
                assert not r.reached and r.status in (401, 403, "close"), (case, method, path, r)
                n += 1
    assert n > 100


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_a_machine_page_is_judged_as_a_page(world, hub_world, mode):
    """Pages under /m/ need the login as any page (a navigation without one gets the login page or the
    readable refusal) and take a navigation from another site; with a login they reach the app."""
    for method, path in M_PAGES:
        for case in CRED_CASES[mode] + CONTROLS[mode]:
            a = _machine_request(world, mode, method, "/projects/demo", case, inner_ctype=False)
            b = _machine_request(hub_world, mode, method, path, case, inner_ctype=False)
            if method == "GET":
                assert (a.status, a.reached) == (b.status, b.reached), (path, case, a, b)
            else:
                assert b.reached is case.startswith("control"), (path, case, b)
        headers, tls_ext = creds(hub_world, mode, "control")
        r = call(hub_world, mode, method, path, {**headers, "Sec-Fetch-Site": "cross-site"}, tls_ext)
        assert r.reached, (path, r)


def test_without_the_role_a_machine_address_is_a_page_as_before(world):
    """No pass-through, no prefix taken off: /m/… is judged as the SPA's pages always were."""
    headers, tls_ext = creds(world, "proxy", "control")
    for method, path in [("GET", MACHINE + "/api/sessions"), ("GET", MACHINE + "/sessions")]:
        r = call(world, "proxy", method, path, {**headers, "Sec-Fetch-Site": "cross-site"}, tls_ext)
        assert r.reached, (path, r)                                   # the cross-site rule is /api's only
    (dh, dt), = scoped_creds(world, "proxy", "decisions")
    assert not call(world, "proxy", "GET", MACHINE + "/api/decisions", dh, dt).reached
