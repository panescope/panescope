"""A machine's API and sockets through its hub (``hub/passthrough.py``), with the hub and the member in
one process: the hub is the real app in each auth mode, its link to the member a memory pair, and the
member the real stream server (``member/serve.py``) in front of a recording app, the real app, or a
member that lies.

Covered: every API route and websocket of the product through the hub in proxy, standalone and Google
mode, with valid logins, missing or bad ones and cross-site requests (only what the gate lets through
reaches the member, with the hub's checked identity and the fixed header list); the routes that are
never passed; offline, unknown and "update needed"; streaming both ways with bounded memory (a stalled
download beside a live terminal, a large upload), ranges; the caps on websocket messages both ways;
removal cutting terminals and downloads at once; the browser leaving, and a revoke in standalone mode,
ending the member's handler; the machine list; and a member that answers script in a JSON route, a
cookie, a redirect, a wrong content type, oversized or never-ending answers and hostile headers.
"""
from __future__ import annotations

import asyncio
import json
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from panescope import __version__, config, oidc, wscap
from panescope.config import Settings
from panescope.hub import Link, memory_pair
from panescope.hub import handshake as hs
from panescope.hub import passthrough as pt
from panescope.hub.link import WINDOW
from panescope.main import create_app
from panescope.member import groups
from panescope.member import serve
from panescope.security import GateMiddleware
from tests.conftest import ORIGIN, SECRET
from tests.test_google_login import ALICE
from tests.test_route_security import (API_TARGETS, CONTROLS, CRED_CASES, FOREIGN, _ctype, _session, _tls, creds,
                                       scoped_creds, world)  # noqa: F401 - world is a fixture

HUB = "hub.example.org"
MODES = list(CONTROLS)


def run(coro, timeout=30):
    return asyncio.run(asyncio.wait_for(coro, timeout))


# --- the hub apps -----------------------------------------------------------------------------

@pytest.fixture(scope="module")
def hubs(world, tmp_path_factory):
    """Real hub apps (no probe) in the three modes, and one real app without the role."""
    cfg = Path(config.config_path()[0])
    before = cfg.read_text()
    state = tmp_path_factory.mktemp("ptstate")
    standalone = Settings(secret="", allowed_origin=ORIGIN, auth_mode="standalone")
    try:
        cfg.write_text(before + f'[hub]\nenabled = true\n[paths]\nstate_dir = "{state}"\n')
        config.reload()
        apps = {"proxy": create_app(Settings(SECRET, ORIGIN)), "standalone": create_app(standalone, google=None),
                "google": create_app(standalone, google=world.google)}
    finally:
        cfg.write_text(before)
        config.reload()
    plain = create_app(Settings(SECRET, ORIGIN))
    plain.middleware_stack = plain.build_middleware_stack()      # as at its start: a member's link enters beneath it
    yield SimpleNamespace(apps=apps, plain=plain, world=world)


# --- the member side --------------------------------------------------------------------------

class Probe:
    """The member's app beneath its gate: records each request and answers as the route would (a file
    route with bytes, every other route with JSON); a websocket says hello and echoes."""

    def __init__(self):
        self.calls: list[dict] = []
        self.ended = asyncio.Event()

    async def __call__(self, scope, receive, send):
        self.calls.append(scope)
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.send", "text": "hello"})
            try:
                while True:
                    m = await receive()
                    if m["type"] == "websocket.disconnect":
                        return
                    await send({"type": "websocket.send", **{k: v for k, v in m.items() if k in ("text", "bytes")}})
            finally:
                self.ended.set()
        n = 0
        while True:
            m = await receive()
            if m["type"] == "http.disconnect":
                return
            n += len(m.get("body", b""))
            if not m.get("more_body"):
                break
        file = scope["path"] in pt.NOT_JSON
        body = b"file-bytes" if file else json.dumps({"path": scope["path"], "len": n}).encode()
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"application/octet-stream" if file else b"application/json"),
            (b"content-length", str(len(body)).encode()), (b"set-cookie", b"stolen=1"),
            (b"x-member", b"yes")]})
        await send({"type": "http.response.body", "body": body})


def gated(asgi):
    return SimpleNamespace(middleware_stack=GateMiddleware(asgi, settings=Settings(SECRET, ORIGIN), hub=False))


class Linked:
    """``name`` joined to the hub ``app`` and linked over a memory pair; the member serves ``member``
    (an app beneath a gate) or answers with ``on_open`` (a member that lies)."""

    def __init__(self, app, member=None, *, on_open=None, name="box", version=__version__, refuse=()):
        self.app, self.name, self.version = app, name, version
        self.member = member
        self.on_open = on_open or (lambda s: serve.serve_stream(s, member, hub=HUB, refuse=frozenset(refuse)))

    async def __aenter__(self):
        hub = self.app.state.hub
        hub.store.remove(self.name)
        self.machine = hub.store.join(hub.store.invite(self.name), hs.public_raw(hs.generate()), self.version)
        a, b = memory_pair()
        self.hub_link = Link(a, odd=True)
        self.member_link = Link(b, odd=False, on_open=self.on_open)
        self.tasks = [asyncio.ensure_future(self.hub_link.run()), asyncio.ensure_future(self.member_link.run())]
        await hub.registry.attach(self.machine, self.version, self.hub_link)
        return self

    async def __aexit__(self, *exc):
        await self.hub_link.close()
        await asyncio.wait(self.tasks, timeout=5)
        await self.app.state.hub.registry.detach(self.name, self.hub_link)


# --- a browser, by hand -----------------------------------------------------------------------

class Response:
    def __init__(self):
        self.status = None
        self.headers: list = []
        self.chunks: list[bytes] = []
        self.complete = False
        self.started = asyncio.Event()

    @property
    def body(self) -> bytes:
        return b"".join(self.chunks)

    def header(self, name: bytes):
        vals = [v for k, v in self.headers if k.lower() == name]
        assert len(vals) <= 1, (name, vals)
        return vals[0] if vals else None

    def json(self):
        return json.loads(self.body)


def _scope(kind, method, path, headers, tls, qs=b""):
    h = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()]
    scope = {"type": kind, "asgi": {"version": "3.0"}, "http_version": "1.1", "path": path,
             "raw_path": path.encode(), "root_path": "", "query_string": qs, "headers": h,
             "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8765),
             "scheme": ("https" if tls is not None else "http") if kind == "http" else ("wss" if tls else "ws")}
    if kind == "http":
        scope["method"] = method
    else:
        scope["subprotocols"] = []
    if tls is not None:
        scope["extensions"] = {"tls": tls}
    return scope


class Http:
    """One HTTP request to ``app``: the body in ``parts``; ``gate`` (an Event) holds each body message the
    app sends until set; ``leave()`` disconnects."""

    def __init__(self, app, method, path, headers, tls=None, parts=(), qs=b"", gate=None):
        self.app, self.parts = app, list(parts)
        self.scope = _scope("http", method, path, headers, tls, qs)
        self.r = Response()
        self.gate = gate
        self.handed = 0                       # body bytes handed to the app
        self._gone = asyncio.Event()
        self._first = True

    async def receive(self):
        if self.parts or self._first:
            self._first = False
            p = self.parts.pop(0) if self.parts else b""
            self.handed += len(p)
            return {"type": "http.request", "body": p, "more_body": bool(self.parts)}
        await self._gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, m):
        if m["type"] == "http.response.start":
            self.r.status, self.r.headers = m["status"], list(m.get("headers") or [])
            self.r.started.set()
            return
        if self.gate is not None:
            await self.gate.wait()
        self.r.chunks.append(bytes(m.get("body") or b""))
        if not m.get("more_body"):
            self.r.complete = True
            self._gone.set()

    def leave(self):
        self._gone.set()

    async def run(self) -> Response:
        await self.app(self.scope, self.receive, self.send)
        self._gone.set()
        return self.r

    def start(self) -> asyncio.Task:
        return asyncio.ensure_future(self.run())


async def http(app, method, path, headers, tls=None, **kw) -> Response:
    return await Http(app, method, path, headers, tls, **kw).run()


class Ws:
    """A browser's websocket to ``app``: ``sent`` collects what the app sends it."""

    def __init__(self, app, path, headers, tls=None, qs=b""):
        self.app = app
        self.scope = _scope("websocket", None, path, headers, tls, qs)
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.event = asyncio.Event()
        self.inbox.put_nowait({"type": "websocket.connect"})

    async def receive(self):
        return await self.inbox.get()

    async def send(self, m):
        if m["type"] == "websocket.close" and any(x["type"] == "websocket.close" for x in self.sent):
            raise RuntimeError("closed twice")
        self.sent.append(m)
        if m["type"] == "websocket.close":
            self.inbox.put_nowait({"type": "websocket.disconnect", "code": m.get("code", 1000)})
        self.event.set()

    def start(self) -> asyncio.Task:
        self.task = asyncio.ensure_future(self.app(self.scope, self.receive, self.send))
        return self.task

    async def wait_for(self, pred, timeout=5.0):
        t0 = time.monotonic()
        while True:
            for m in self.sent:
                if pred(m):
                    return m
            assert time.monotonic() - t0 < timeout, f"not seen in time: {self.sent[-5:]}"
            self.event.clear()
            try:
                await asyncio.wait_for(self.event.wait(), 0.1)
            except TimeoutError:
                pass

    def text(self, t):
        self.inbox.put_nowait({"type": "websocket.receive", "text": t})

    def binary(self, b):
        self.inbox.put_nowait({"type": "websocket.receive", "bytes": b})

    def leave(self):
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1001})

    @property
    def closed(self):
        return next((m for m in self.sent if m["type"] == "websocket.close"), None)


def login(w, mode, case="control"):
    headers, tls = creds(w, mode, case)
    return {**headers, "Origin": ORIGIN}, tls


async def until(cond, timeout=5.0):
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < timeout, "condition not met in time"
        await asyncio.sleep(0.01)


def hub_headers_ok(r: Response):
    for k, v in pt.HUB_HEADERS:
        assert r.header(k) == v, (k, r.headers)
    assert r.header(b"set-cookie") is None and r.header(b"location") is None


# --- pure checks ------------------------------------------------------------------------------

@pytest.mark.parametrize("status, headers, inner, ok", [
    (200, [("content-type", "application/json")], "/api/sessions", True),
    (200, [("content-type", "application/json; charset=utf-8")], "/api/sessions", True),
    (200, [("content-type", "text/html")], "/api/sessions", False),             # script in a JSON route
    (200, [], "/api/sessions", False),
    (200, [("content-type", "text/html")], "/api/files/raw", True),            # a file: sandboxed by the hub
    (302, [("location", "https://evil.example"), ("content-type", "application/json")], "/api/sessions", False),
    (301, [("content-type", "application/json")], "/api/sessions", False),
    (307, [("content-type", "application/octet-stream")], "/api/files/raw", False),
    (304, [("etag", '"x"')], "/api/files/pdf/page", True),
    (204, [], "/api/sessions", True),
    (101, [("content-type", "application/json")], "/api/sessions", False),
    (100, [("content-type", "application/json")], "/api/sessions", False),
    (200, [("content-type", "application/json"), ("content-type", "text/html")], "/api/sessions", False),
    (200, [("content-type", "application/json"), ("content-length", "1"), ("content-length", "2")], "/api/x", False),
    (200, [("content-type", "application/json"), ("content-length", "-1")], "/api/sessions", False),
    (200, [("content-type", "application/json"), ("etag", "a\r\nset-cookie: x=1")], "/api/sessions", False),
    (200, [("content-type", "application/json"), ("etag", "caf\u00e9")], "/api/sessions", False),
    (200, [("content-type", "application/json"), ("etag", "x" * 5000)], "/api/sessions", False),
])
def test_filter_response(status, headers, inner, ok):
    if not ok:
        with pytest.raises(pt.BadAnswer):
            pt.filter_response(status, headers, inner=inner)
        return
    out = dict(pt.filter_response(status, headers, inner=inner))
    for k, v in pt.HUB_HEADERS:
        assert out[k] == v


def test_filter_response_keeps_the_fixed_list_only():
    sent = [("Content-Type", "application/json"), ("Set-Cookie", "a=1"), ("Location", "/x"),
            ("Content-Security-Policy", "script-src *"), ("X-Content-Type-Options", "sniff"), ("Refresh", "0;url=/"),
            ("Access-Control-Allow-Origin", "*"), ("Link", "</x>; rel=preload"), ("ETag", '"1"'),
            ("Content-Range", "bytes 0-1/2"), ("Accept-Ranges", "bytes"), ("Content-Disposition", "inline"),
            ("Last-Modified", "x"), ("Content-Length", "2"), ("Content-Encoding", "gzip"), ("Strict-Transport-Security", "x")]
    out = pt.filter_response(200, sent, inner="/api/files/raw")
    names = [k for k, _ in out]
    assert len(names) == len(set(names))
    assert set(names) == {b"content-type", b"etag", b"content-range", b"accept-ranges", b"content-disposition",
                          b"last-modified", b"content-length"} | {k for k, _ in pt.HUB_HEADERS}
    assert dict(out)[b"content-security-policy"] == pt.SANDBOX.encode()
    assert dict(out)[b"x-content-type-options"] == b"nosniff"


@pytest.mark.parametrize("value, kept", [("private, max-age=60", True), ("no-store", True), ("no-cache", True),
                                         ("public, max-age=31536000", False), ("max-age=60", False),
                                         ("private, public", False)])
def test_a_shared_cache_is_never_invited(value, kept):
    out = dict(pt.filter_response(200, [("content-type", "application/json"), ("cache-control", value)],
                                  inner="/api/x"))
    assert out[b"cache-control"] == (value.encode() if kept else b"private, no-cache")


@pytest.mark.parametrize("raw", [b"x", b"[]", b'{"status": 200}', b'{"status": "200", "headers": []}',
                                 b'{"status": true, "headers": []}', b'{"status": 200, "headers": [], "x": 1}',
                                 b'{"status": 600, "headers": []}', b'{"status": 200, "headers": [["a"]]}',
                                 b'{"status": 200, "headers": [[1, "x"]]}', b'\xff',
                                 json.dumps({"status": 200, "headers": [["a", "b"]] * 65}).encode()])
def test_parse_head_refuses(raw):
    with pytest.raises(pt.BadAnswer):
        pt.parse_head(raw)


def test_message_reader():
    m = serve._MSG
    r = pt.MessageReader(cap=10)
    data = m.pack(1, 2) + b"hi" + m.pack(2, 3) + b"\x00\x01\x02" + m.pack(8, 4) + struct.pack(">H", 4001) + b"ok"
    out = []
    for i in range(len(data)):                      # byte by byte: reassembled
        out += r.feed(data[i:i + 1])
    assert out == [{"type": "websocket.send", "text": "hi"}, {"type": "websocket.send", "bytes": b"\x00\x01\x02"},
                   {"type": "websocket.close", "code": 4001, "reason": "ok"}]
    for bad in (m.pack(1, 11), m.pack(3, 1) + b"x", m.pack(1, 1) + b"\xff"):
        with pytest.raises(pt.BadAnswer):
            pt.MessageReader(cap=10).feed(bad)
    assert pt.MessageReader().feed(m.pack(8, 2) + struct.pack(">H", 1006))[0]["code"] == 1011
    assert pt.MessageReader().feed(m.pack(8, 2) + struct.pack(">H", 1005))[0]["code"] == 1011


def test_the_reader_refuses_an_oversized_message_at_its_header():
    r = pt.MessageReader(cap=1024)
    with pytest.raises(pt.BadAnswer, match="too large"):
        r.feed(serve._MSG.pack(2, 1025))          # the header alone: nothing of the body is waited for


# --- every route, every mode, through the hub ---------------------------------------------------

def _expect(method: str, inner: str) -> str:
    group = groups.classify(method, inner.split("?")[0])
    return "never" if group == groups.NEVER else "passed"


@pytest.mark.parametrize("mode", MODES)
def test_every_route_passes_through_with_the_hubs_identity_and_nothing_else(hubs, mode):
    app, w = hubs.apps[mode], hubs.world
    probe = Probe()

    async def go():
        async with Linked(app, gated(probe)):
            n = 0
            for key, method, path in API_TARGETS:
                inner, _, q = path.partition("?")
                for control in CONTROLS[mode]:
                    headers, tls = login(w, mode, control)
                    session = headers.get("Cookie")                  # Google: the login itself
                    headers.update({**_ctype(method, inner), "Cookie": session + "; other=y" if session else "other=y",
                                    "Authorization": "Bearer x", "X-Forwarded-For": "1.2.3.4",
                                    "X-Panescope-Secret": headers.get("X-Panescope-Secret", "s" * 40),
                                    "Range": "bytes=0-1", "Sec-Fetch-Site": "same-origin"})
                    before = len(probe.calls)
                    if method == "WS":
                        ws = Ws(app, "/m/box" + inner, headers, tls, q.encode())
                        ws.start()
                        if _expect("WS", inner) == "never":
                            close = await ws.wait_for(lambda m: m["type"] == "websocket.close")
                            assert close["code"] == 4403 and len(probe.calls) == before, (path, ws.sent)
                            continue
                        await ws.wait_for(lambda m: m.get("text") == "hello")
                        ws.text("ping")
                        await ws.wait_for(lambda m: m.get("text") == "ping")
                        ws.leave()
                        await asyncio.wait_for(ws.task, 5)
                        assert not any("headers" in m and m["headers"] for m in ws.sent if m["type"] == "websocket.accept")
                    else:
                        r = await http(app, method, "/m/box" + inner, headers, tls, qs=q.encode(),
                                       parts=[b"{}"] if method in ("POST", "PUT", "PATCH") else ())
                        if _expect(method, inner) == "never":
                            assert r.status == 403 and r.json()["state"] == "not-passed" and len(probe.calls) == before
                            continue
                        assert r.status == 200, (path, r.status, r.body)
                        hub_headers_ok(r)
                        assert r.header(b"x-member") is None
                        if method != "HEAD":
                            assert r.body == b"file-bytes" or r.json()["path"] == inner, (path, r.body)
                    scope = probe.calls[-1]
                    assert len(probe.calls) == before + 1 and scope["path"] == inner, path
                    assert scope["query_string"] == q.encode()
                    who = "cert:alice" if mode == "standalone" or control == "control_cert" else ALICE
                    assert scope["state"] == {"identity": f"hub:{HUB}/{who}", "auth": "hub", "scope": "full"}
                    names = {k for k, _ in scope["headers"]}
                    assert names <= {b"host", b"range", b"sec-fetch-site", b"content-type", b"content-length"}, names
                    assert dict(scope["headers"])[b"host"] == b"panescope-link"
                    n += 1
            assert n > 60
    run(go(), timeout=120)


@pytest.mark.parametrize("mode", MODES)
def test_nothing_reaches_the_member_without_a_login_or_from_another_site(hubs, mode):
    app, w = hubs.apps[mode], hubs.world
    probe = Probe()

    async def go():
        async with Linked(app, gated(probe)):
            for key, method, path in API_TARGETS:
                inner = path.split("?")[0]
                cases = [(c, *creds(w, mode, c)) for c in CRED_CASES[mode]]
                cases += [(c, {**creds(w, mode, "control")[0], **extra}, creds(w, mode, "control")[1])
                          for c, extra in FOREIGN.items()]
                cases += [(c, h, t) for c in ["decisions"] for h, t in scoped_creds(w, mode, c)]
                cases += [("origin_evil", {**creds(w, mode, "control")[0], "Origin": "https://evil.example"},
                           creds(w, mode, "control")[1])] if method not in ("GET", "HEAD") else []
                for case, headers, tls in cases:
                    headers = {"Origin": ORIGIN, **headers, **_ctype(method, inner)}
                    if method == "WS":
                        ws = Ws(app, "/m/box" + inner, headers, tls)
                        await asyncio.wait_for(ws.start(), 5)
                        assert ws.sent and ws.sent[0]["type"] == "websocket.close", (case, path, ws.sent)
                    else:
                        r = await http(app, method, "/m/box" + inner, headers, tls)
                        assert r.status in (401, 403), (case, path, r.status)
            assert probe.calls == []
    run(go(), timeout=120)


def test_a_real_member_app_through_the_hub(hubs):
    """The member's real app (an instance without the role) behind the link: its health route and its
    echo socket, answered on the hub's address."""
    app, w = hubs.apps["proxy"], hubs.world

    async def go():
        async with Linked(app, hubs.plain):
            headers, tls = login(w, "proxy")
            r = await http(app, "GET", "/m/box/api/health", headers, tls)
            assert r.status == 200 and r.json().get("ok") is True, (r.status, r.body)
            hub_headers_ok(r)
            ws = Ws(app, "/m/box/ws/echo", headers, tls)
            ws.start()
            await ws.wait_for(lambda m: m["type"] == "websocket.accept")
            ws.text("round trip")
            await ws.wait_for(lambda m: "round trip" in (m.get("text") or ""))
            ws.leave()
            await asyncio.wait_for(ws.task, 5)
    run(go())


# --- the hub's own answers ---------------------------------------------------------------------

def test_unknown_offline_and_update_needed(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    headers, tls = login(w, "proxy")
    opened = []

    async def spy(s):
        opened.append(s.header)

    async def go():
        r = await http(app, "GET", "/m/nosuch/api/health", headers, tls)
        assert r.status == 404 and r.json()["state"] == "unknown" and r.header(b"x-panescope-machine") == b"unknown"
        hub_headers_ok(r)
        r = await http(app, "GET", "/m/Bad..Name/api/health", headers, tls)
        assert r.status == 404 and r.json()["state"] == "unknown"
        hub = app.state.hub
        hub.store.remove("offbox")
        hub.store.join(hub.store.invite("offbox"), hs.public_raw(hs.generate()), "0.0.1")
        hub.store.seen("offbox", hub.store.get("offbox").key, __version__)
        r = await http(app, "GET", "/m/offbox/api/health", headers, tls)
        assert r.status == 503 and r.json()["state"] == "offline" and isinstance(r.json()["last_seen"], int)
        ws = Ws(app, "/m/offbox/ws/term/1", headers, tls)
        await asyncio.wait_for(ws.start(), 5)
        assert ws.closed["code"] == 4503 and ws.closed["reason"] == "offline"
        async with Linked(app, on_open=spy, name="oldbox", version="0.0.1"):
            r = await http(app, "GET", "/m/oldbox/api/health", headers, tls)
            assert r.status == 409 and r.json()["state"] == "update-needed", r.body
            assert r.json()["version"] == "0.0.1" and r.json()["hub_version"] == __version__
            ws = Ws(app, "/m/oldbox/ws/term/1", headers, tls)
            await asyncio.wait_for(ws.start(), 5)
            assert ws.closed["code"] == 4409
        assert opened == []                                    # nothing was passed to the old machine
        hub.store.remove("offbox")
    run(go())


@pytest.mark.parametrize("path, state", [("/m/box/api/files/html/run", "not-passed"),
                                         ("/m/box/api/files/html/body", "not-passed"),
                                         ("/m/box/api/machines", "not-passed"), ("/m/box/api/nothing", "no-route"),
                                         ("/m/box/api/", "no-route")])
def test_routes_that_are_not_passed(hubs, path, state):
    app, w = hubs.apps["proxy"], hubs.world
    opened = []

    async def spy(s):
        opened.append(s.header)

    async def go():
        async with Linked(app, on_open=spy):
            r = await http(app, "GET", path, *login(w, "proxy"))
            assert r.json()["state"] == state and r.status in (403, 404), (r.status, r.body)
        assert opened == []
    run(go())


def test_vscode_and_pages_under_a_machine_are_the_hubs_own(hubs):
    """``/m/<name>/code/…`` and every other page under a machine's address is the hub's SPA (a GET) or
    nothing at all: never the member's."""
    app, w = hubs.apps["proxy"], hubs.world
    opened = []

    async def spy(s):
        opened.append(s.header)

    async def go():
        async with Linked(app, on_open=spy):
            headers, tls = login(w, "proxy")
            for path in ("/m/box/code/", "/m/box/sessions", "/m/box/"):
                r = await http(app, "GET", path, headers, tls)
                assert r.status == 200 and b"<title>spa</title>" in r.body, (path, r.status)
            r = await http(app, "POST", "/m/box/code/stable-x/upload", {**headers, "Content-Type": "application/json"},
                           tls, parts=[b"{}"])
            assert r.status in (404, 405)
            ws = Ws(app, "/m/box/code/stable-x", headers, tls)
            await asyncio.wait_for(ws.start(), 5)
            assert ws.sent[0]["type"] == "websocket.close"
        assert opened == []
    run(go())


def test_without_the_role_machine_addresses_answer_as_before(hubs):
    async def go():
        headers = {"X-Panescope-Secret": SECRET, "X-Auth-Email": ALICE, "Origin": ORIGIN}
        r = await http(hubs.plain, "GET", "/m/box/api/health", headers)
        assert r.status == 200 and b"<title>spa</title>" in r.body           # a page of the SPA, as before
        r = await http(hubs.plain, "POST", "/m/box/api/files/mkdir", {**headers, "Content-Type": "application/json"},
                       parts=[b"{}"])
        assert r.status in (404, 405)
    run(go())


def test_the_machine_list(hubs):
    app, w = hubs.apps["proxy"], hubs.world

    async def go():
        async with Linked(app, gated(Probe())), Linked(app, on_open=lambda s: asyncio.sleep(0), name="oldbox",
                                                       version="0.0.1"):
            r = await http(app, "GET", "/api/machines", *login(w, "proxy"))
            doc = r.json()
            assert doc["hub"] is True and doc["machines"][0]["self"] is True and doc["machines"][0]["base"] == ""
            rows = {m["name"]: m for m in doc["machines"][1:]}
            assert rows["box"] == {"name": "box", "self": False, "base": "/m/box", "online": True,
                                   "last_seen": rows["box"]["last_seen"], "version": __version__,
                                   "update_needed": False}
            assert rows["oldbox"]["online"] and rows["oldbox"]["update_needed"] is True
        r = await http(app, "GET", "/api/machines", *login(w, "proxy"))
        rows = {m["name"]: m for m in r.json()["machines"][1:]}
        assert rows["box"]["online"] is False and isinstance(rows["box"]["last_seen"], int)
        (dh, dt), = scoped_creds(w, "proxy", "decisions")
        assert (await http(app, "GET", "/api/machines", {**dh, "Origin": ORIGIN}, dt)).status == 403
        r = await http(hubs.plain, "GET", "/api/machines", {"X-Panescope-Secret": SECRET, "X-Auth-Email": ALICE})
        assert r.json()["hub"] is False and [m["self"] for m in r.json()["machines"]] == [True]
    run(go())


# --- streaming, memory, caps ------------------------------------------------------------------

CHUNK = 64 * 1024


class Streamer:
    """A download of ``total`` bytes (counting what it has handed to the link) and an echo terminal."""

    def __init__(self, total=16 * 1024 * 1024):
        self.total = total
        self.produced = 0
        self.cancelled = asyncio.Event()
        self.ws_ended = asyncio.Event()
        self.body = bytearray()
        self.range = None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            try:
                while (m := await receive())["type"] != "websocket.disconnect":
                    if m.get("text") == "big":
                        await send({"type": "websocket.send", "bytes": b"x" * (pt.MAX_MEMBER_MESSAGE + 1)})
                    else:
                        await send({"type": "websocket.send", "text": "echo:" + (m.get("text") or "")})
            finally:
                self.ws_ended.set()
            return
        if scope["path"] == "/api/files/upload":
            while True:
                m = await receive()
                if m["type"] == "http.disconnect":
                    return
                self.body += m.get("body", b"")
                await asyncio.sleep(0.002)               # a slow disk
                if not m.get("more_body"):
                    break
            data = json.dumps({"len": len(self.body)}).encode()
            await send({"type": "http.response.start", "status": 201, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": data})
            return
        self.range = dict(scope["headers"]).get(b"range")
        if self.range:
            await send({"type": "http.response.start", "status": 206, "headers": [
                (b"content-type", b"application/octet-stream"), (b"content-range", b"bytes 0-3/10"),
                (b"content-length", b"4"), (b"accept-ranges", b"bytes")]})
            await send({"type": "http.response.body", "body": b"0123"})
            return
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"application/octet-stream"), (b"content-length", str(self.total).encode())]})
        try:
            while self.produced < self.total:
                n = min(CHUNK, self.total - self.produced)
                await send({"type": "http.response.body", "body": b"d" * n, "more_body": True})
                self.produced += n
            await send({"type": "http.response.body", "body": b""})
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        except OSError:
            self.cancelled.set()


def test_a_stalled_download_holds_little_and_does_not_stall_a_terminal(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    member = Streamer()

    async def go():
        async with Linked(app, gated(member)):
            headers, tls = login(w, "proxy")
            gate = asyncio.Event()                           # the browser does not read yet
            dl = Http(app, "GET", "/m/box/api/files/download", headers, tls, qs=b"path=x", gate=gate)
            t = dl.start()
            await asyncio.sleep(0.5)
            # the browser read nothing: the member could hand over about one window, and no more
            assert member.produced <= 2 * WINDOW + 2 * CHUNK, member.produced
            ws = Ws(app, "/m/box/ws/term/1", headers, tls)
            ws.start()
            await ws.wait_for(lambda m: m["type"] == "websocket.accept")
            for i in range(20):
                ws.text(f"k{i}")
                await ws.wait_for(lambda m, i=i: m.get("text") == f"echo:k{i}", timeout=2)
            gate.set()
            r = await asyncio.wait_for(t, 20)
            assert r.complete and len(r.body) == member.total and r.status == 200
            hub_headers_ok(r)
            ws.leave()
            await asyncio.wait_for(ws.task, 5)
    run(go(), timeout=60)


def test_a_large_upload_streams_within_the_allowance(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    member = Streamer()

    async def go():
        async with Linked(app, gated(member)):
            headers, tls = login(w, "proxy")
            parts = [bytes([i % 251]) * CHUNK for i in range(48)]       # 3 MiB
            total = sum(len(p) for p in parts)
            up = Http(app, "POST", "/m/box/api/files/upload", {**headers, "Content-Type": "application/octet-stream",
                                                               "Content-Length": str(total)}, tls, parts=parts)
            t = up.start()
            peak = 0
            while not t.done():
                peak = max(peak, up.handed - len(member.body))
                await asyncio.sleep(0.001)
            r = t.result()
            assert r.status == 201 and r.json() == {"len": total}
            assert bytes(member.body) == b"".join(parts)
            assert peak <= 2 * WINDOW + 2 * CHUNK, peak           # the hub read no faster than the member took
    run(go(), timeout=60)


def test_a_range_goes_down_and_its_answer_comes_back(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    member = Streamer()

    async def go():
        async with Linked(app, gated(member)):
            headers, tls = login(w, "proxy")
            r = await http(app, "GET", "/m/box/api/files/raw", {**headers, "Range": "bytes=0-3"}, tls, qs=b"path=x")
            assert member.range == b"bytes=0-3"
            assert r.status == 206 and r.body == b"0123" and r.header(b"content-range") == b"bytes 0-3/10"
            assert r.header(b"accept-ranges") == b"bytes"
            hub_headers_ok(r)
    run(go())


def test_websocket_caps_both_ways(hubs):
    app, w = hubs.apps["proxy"], hubs.world

    async def go():
        member = Streamer()
        async with Linked(app, gated(member)):
            headers, tls = login(w, "proxy")
            ws = Ws(app, "/m/box/ws/term/1", headers, tls)
            ws.start()
            await ws.wait_for(lambda m: m["type"] == "websocket.accept")
            ws.binary(b"x" * (serve.MAX_MESSAGE + 1))                # the browser's, too large for a member
            close = await ws.wait_for(lambda m: m["type"] == "websocket.close")
            assert close["code"] == 1009
            await asyncio.wait_for(member.ws_ended.wait(), 5)       # and the member's handler ended
            await asyncio.wait_for(ws.task, 5)
        member = Streamer()
        async with Linked(app, gated(member)):
            ws = Ws(app, "/m/box/ws/term/1", headers, tls)
            ws.start()
            await ws.wait_for(lambda m: m["type"] == "websocket.accept")
            ws.text("big")                                           # the member's, too large to pass on
            close = await ws.wait_for(lambda m: m["type"] == "websocket.close")
            assert close["code"] == 1011
            assert not any(len(m.get("bytes") or b"") > pt.MAX_MEMBER_MESSAGE for m in ws.sent)
            await asyncio.wait_for(member.ws_ended.wait(), 5)
    run(go(), timeout=60)


# --- ends: removal, the browser leaving, a revoke ------------------------------------------------

def test_removing_a_machine_cuts_its_terminals_and_downloads_at_once(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    member = Streamer()

    async def go():
        async with Linked(app, gated(member)) as ln:
            headers, tls = login(w, "proxy")
            gate = asyncio.Event()
            dl = Http(app, "GET", "/m/box/api/files/download", headers, tls, qs=b"path=x", gate=gate)
            t = dl.start()
            ws = Ws(app, "/m/box/ws/term/1", headers, tls)
            ws.start()
            await ws.wait_for(lambda m: m["type"] == "websocket.accept")
            await until(lambda: dl.r.started.is_set())
            t0 = time.monotonic()
            await app.state.hub.registry.remove("box")
            close = await ws.wait_for(lambda m: m["type"] == "websocket.close", timeout=2)
            assert close["code"] == 1001
            gate.set()
            r = await asyncio.wait_for(t, 2)
            assert not r.complete and len(r.body) < member.total      # cut: the browser sees a failed download
            await asyncio.wait_for(member.ws_ended.wait(), 2)
            await asyncio.wait_for(member.cancelled.wait(), 2)
            assert time.monotonic() - t0 < 2
            assert ln.hub_link.closed and app.state.hub.store.get("box") is None
            r = await http(app, "GET", "/m/box/api/health", headers, tls)
            assert r.status == 404 and r.json()["state"] == "unknown"
    run(go())


def test_the_browser_leaving_ends_the_terminal_and_the_transfer(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    member = Streamer()

    async def go():
        async with Linked(app, gated(member)):
            headers, tls = login(w, "proxy")
            ws = Ws(app, "/m/box/ws/term/1", headers, tls)
            ws.start()
            await ws.wait_for(lambda m: m["type"] == "websocket.accept")
            ws.leave()
            await asyncio.wait_for(member.ws_ended.wait(), 2)
            await asyncio.wait_for(ws.task, 2)
            gate = asyncio.Event()
            dl = Http(app, "GET", "/m/box/api/files/download", headers, tls, qs=b"path=x", gate=gate)
            t = dl.start()
            await until(lambda: dl.r.started.is_set())
            dl.leave()
            await asyncio.wait_for(member.cancelled.wait(), 2)
            gate.set()
            r = await asyncio.wait_for(t, 2)
            assert not r.complete
    run(go())


class Uploading(Http):
    """An upload whose body never ends by itself: each part says more follows; ``leave()`` disconnects."""

    async def receive(self):
        if self.parts:
            p = self.parts.pop(0)
            self.handed += len(p)
            return {"type": "http.request", "body": p, "more_body": True}
        await self._gone.wait()
        return {"type": "http.disconnect"}


class BodyReader:
    """A member route that reads a request body and records how it ended."""

    def __init__(self):
        self.got = 0
        self.disconnected = asyncio.Event()

    async def __call__(self, scope, receive, send):
        while True:
            m = await receive()
            if m["type"] == "http.disconnect":
                self.disconnected.set()
                return
            self.got += len(m.get("body") or b"")
            if not m.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}"})


def test_the_browser_leaving_during_the_body_ends_the_members_handler(hubs):
    """A browser that leaves before its body is through: the hub resets the stream, so the member's route
    sees the disconnect at once (it does not wait for a body that never comes)."""
    app, w = hubs.apps["proxy"], hubs.world
    member = BodyReader()

    async def go():
        async with Linked(app, gated(member)):
            headers, tls = login(w, "proxy")
            up = Uploading(app, "POST", "/m/box/api/files/upload", {
                **headers, "Content-Type": "application/octet-stream", "Content-Length": str(10 * CHUNK)}, tls,
                parts=[b"u" * CHUNK] * 2, qs=b"dir=&name=x.bin")
            t = up.start()
            await until(lambda: member.got == 2 * CHUNK)
            up.leave()
            await asyncio.wait_for(member.disconnected.wait(), 2)
            await asyncio.wait_for(t, 5)
    run(go())


def test_a_browser_leaving_mid_upload_leaves_no_temp_file_on_the_member(hubs, tmp_path, monkeypatch):
    """The member's real upload route, through the hub: the browser leaves after part of the body, the
    member cancels the route at the same moment its body ends, and the temp file is still removed."""
    app, w = hubs.apps["proxy"], hubs.world
    root = tmp_path / "uproot"
    root.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    monkeypatch.delenv("PANESCOPE_UPLOAD_MAX", raising=False)

    async def go():
        async with Linked(app, hubs.plain):
            headers, tls = login(w, "proxy")
            for _ in range(3):
                up = Uploading(app, "POST", "/m/box/api/files/upload", {
                    **headers, "Content-Type": "application/octet-stream", "Content-Length": str(64 * CHUNK)}, tls,
                    parts=[b"z" * CHUNK] * 24, qs=b"dir=&name=big.bin")
                t = up.start()
                await until(lambda: up.handed == 24 * CHUNK and any(".panescope-" in n for n in os.listdir(root)))
                await asyncio.sleep(0.2)                             # the member has written what it got
                up.leave()
                await asyncio.wait_for(t, 5)
                await until(lambda: os.listdir(root) == [], timeout=5)
    run(go(), timeout=60)


def test_a_browser_leaving_a_body_of_no_stated_length_is_a_reset_not_an_end(hubs, tmp_path, monkeypatch):
    """Without a Content-Length (a chunked upload) the member cannot tell a short body from a whole one:
    only the hub's reset says the browser left. Were the hub to end the stream instead, the member's
    route would read a complete body and commit the half that came; it must see a disconnect, and the
    real upload route must leave neither the file nor its temp file behind."""
    app, w = hubs.apps["proxy"], hubs.world
    root = tmp_path / "chunkroot"
    root.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    monkeypatch.delenv("PANESCOPE_UPLOAD_MAX", raising=False)
    chunked = {"Content-Type": "application/octet-stream", "Transfer-Encoding": "chunked"}

    async def go():
        member = BodyReader()
        async with Linked(app, gated(member)):
            headers, tls = login(w, "proxy")
            up = Uploading(app, "POST", "/m/box/api/files/upload", {**headers, **chunked}, tls,
                           parts=[b"u" * CHUNK] * 2, qs=b"dir=&name=x.bin")
            t = up.start()
            await until(lambda: member.got == 2 * CHUNK)
            up.leave()
            await asyncio.wait_for(member.disconnected.wait(), 2)   # a reset: not a body that ended
            await asyncio.wait_for(t, 5)
        async with Linked(app, hubs.plain):
            headers, tls = login(w, "proxy")
            up = Uploading(app, "POST", "/m/box/api/files/upload", {**headers, **chunked}, tls,
                           parts=[b"z" * CHUNK] * 24, qs=b"dir=&name=half.bin")
            t = up.start()
            await until(lambda: up.handed == 24 * CHUNK and any(".panescope-" in n for n in os.listdir(root)))
            await asyncio.sleep(0.2)                                 # the member has written what it got
            up.leave()
            await asyncio.wait_for(t, 5)
            await until(lambda: not any(".panescope-" in n for n in os.listdir(root)), timeout=5)
            await asyncio.sleep(0.3)                                 # a commit would have landed by now
            assert os.listdir(root) == []                            # no half.bin: nothing half-written committed
    run(go(), timeout=60)


def test_a_machine_rejoined_with_a_new_key_gets_nothing_on_the_old_link(hubs):
    """Removed and joined again with a new key while the old link is still attached (inside the watcher's
    window): requests are refused as offline and never reach the old link."""
    app, w = hubs.apps["proxy"], hubs.world
    opened = []

    async def spy(s):
        opened.append(s.header)

    async def go():
        async with Linked(app, on_open=spy):
            hub = app.state.hub
            hub.store.remove("box")
            hub.store.join(hub.store.invite("box"), hs.public_raw(hs.generate()), __version__)
            assert hub.registry.get("box") is not None                # the old link is still attached
            headers, tls = login(w, "proxy")
            r = await http(app, "GET", "/m/box/api/health", headers, tls)
            assert r.status == 503 and r.json()["state"] == "offline", (r.status, r.body)
            ws = Ws(app, "/m/box/ws/term/1", headers, tls)
            await asyncio.wait_for(ws.start(), 5)
            assert ws.closed["code"] == 4503
        assert opened == []
    run(go())


@pytest.mark.parametrize("how", ["logout", "revoke"])
def test_a_revoke_in_standalone_ends_the_terminal_on_the_member(hubs, how):
    """The gate's watcher cuts the browser's socket and its download (Google logout; a revoked device
    certificate); the hub resets both streams, so the member's handlers end."""
    from panescope.cli import cert
    import io
    w = hubs.world
    mode = "google" if how == "logout" else "standalone"
    app = hubs.apps[mode]
    member = Streamer()
    if how == "logout":
        cookie = _session(w)
        headers, tls = {"Cookie": f"{oidc.SESSION_COOKIE}={cookie}", "Origin": ORIGIN}, _tls()
    else:
        dev = cert.new("tess", out=io.StringIO())["dir"]
        headers, tls = {"Origin": ORIGIN}, _tls([(dev / "cert.pem").read_text()])

    async def go():
        async with Linked(app, gated(member)):
            ws = Ws(app, "/m/box/ws/term/1", headers, tls)
            ws.start()
            await ws.wait_for(lambda m: m["type"] == "websocket.accept")
            gate = asyncio.Event()
            dl = Http(app, "GET", "/m/box/api/files/download", headers, tls, qs=b"path=x", gate=gate)
            t = dl.start()
            await until(lambda: dl.r.started.is_set())
            if how == "logout":
                sid = w.google._unsign("session", cookie)["sid"]
                del w.google._sessions[sid]
                w.google._generation += 1                       # as a logout does
            else:
                cert.revoke("tess", out=io.StringIO())
            await asyncio.wait_for(member.ws_ended.wait(), 5)
            await asyncio.wait_for(member.cancelled.wait(), 5)
            gate.set()
            r = await asyncio.wait_for(t, 5)
            assert not r.complete
            assert ws.closed is not None
    run(go(), timeout=30)


# --- a member that lies -------------------------------------------------------------------------

def test_a_revoke_behind_a_proxy_ends_the_terminal_on_the_member(world, tmp_path):
    """As in standalone, with the certificate the proxy hands over: the revoked one's terminal and download
    end on the member too, a terminal of an email goes on, and no certificate reaches the member."""
    from panescope.cli import cert
    from tests.test_security import cert_headers
    import io
    cfg = Path(config.config_path()[0])
    before = cfg.read_text()
    ca = world.pki["ca"]
    try:
        cfg.write_text(before + f'[hub]\nenabled = true\n[paths]\nstate_dir = "{tmp_path}"\n'
                       f'[auth]\nclient_ca = "{ca}/ca.crt"\ncrl = "{ca}/crl.pem"\n')
        config.reload()
        app = create_app(Settings(SECRET, ORIGIN))
        app.middleware_stack = app.build_middleware_stack()      # as at its start: the gate reads the keys
    finally:
        cfg.write_text(before)
        config.reload()
    pem = (cert.new("tina", out=io.StringIO())["dir"] / "cert.pem").read_text()
    mine = cert_headers(pem, "CN=tina,O=panescope")
    ends: dict = {}
    seen: list = []
    downloads = Streamer()

    async def member(scope, receive, send):
        seen.append(scope)
        one = downloads if scope["type"] == "http" else ends.setdefault(scope["state"]["identity"], Streamer())
        await one(scope, receive, send)

    async def go():
        async with Linked(app, gated(member)):
            ws = Ws(app, "/m/box/ws/term/1", mine)
            other = Ws(app, "/m/box/ws/term/1", cert_headers(None, None, email=ALICE))
            for w in (ws, other):
                w.start()
                await w.wait_for(lambda m: m["type"] == "websocket.accept")
            gate = asyncio.Event()
            dl = Http(app, "GET", "/m/box/api/files/download", mine, qs=b"path=x", gate=gate)
            t = dl.start()
            await until(lambda: dl.r.started.is_set())
            t0 = time.monotonic()
            cert.revoke("tina", out=io.StringIO())
            await asyncio.wait_for(ends[f"hub:{HUB}/cert:tina"].ws_ended.wait(), 5)
            await asyncio.wait_for(downloads.cancelled.wait(), 5)
            assert time.monotonic() - t0 < 5
            gate.set()
            assert not (await asyncio.wait_for(t, 5)).complete
            assert ws.closed is not None and ws.closed["code"] == 1008
            assert (await http(app, "GET", "/m/box/api/health", mine)).status == 403
            other.text("on")
            await other.wait_for(lambda m: m.get("text") == "echo:on")
            assert other.closed is None
            other.leave()
            await asyncio.wait_for(other.task, 5)
    run(go(), timeout=30)
    assert len(seen) == 3
    for scope in seen:
        assert not [k for k, _ in scope["headers"] if k.startswith(b"x-auth")]


def liar(*writes, end=True, delay=0.0):
    """A member that answers every stream with these raw bytes (the head built by ``head``)."""
    async def on_open(s):
        if s.header.get("kind") == "http":
            async for _ in s:
                pass
        for chunk in writes:
            await s.send(chunk)
            if delay:
                await asyncio.sleep(delay)
        if end:
            await s.end()
        await s.wait_reset()
    return on_open


def head(status=200, headers=(("content-type", "application/json"),), **extra):
    return serve.head({"status": status, "headers": [list(h) for h in headers], **extra})


LIES = {
    "script_in_json": (head(headers=[("content-type", "text/html")]) + b"<script>alert(1)</script>", 502),
    "no_content_type": (head(headers=[]) + b"{}", 502),
    "redirect": (head(302, [("location", "https://evil.example/"), ("content-type", "application/json")]) + b"{}", 502),
    "redirect_same_site": (head(303, [("location", "/m/other/api/x"), ("content-type", "application/json")]), 502),
    "interim": (head(101, [("content-type", "application/json")]), 502),
    "head_not_json": (struct.pack(">I", 3) + b"xyz", 502),
    "head_too_large": (struct.pack(">I", serve.MAX_HEAD + 1) + b"{" * 1000, 502),
    "crlf_header": (head(headers=[("content-type", "application/json"), ("etag", "a\r\nSet-Cookie: x=1")]) + b"{}", 502),
    "two_lengths": (head(headers=[("content-type", "application/json"), ("content-length", "2"),
                                  ("content-length", "3")]) + b"{}", 502),
    "status_string": (serve.head({"status": "200", "headers": []}), 502),
    "ended_before_head": (b"", 502),
}


@pytest.mark.parametrize("case", list(LIES))
def test_a_lying_member_gets_a_refusal_on_the_hub(hubs, case):
    app, w = hubs.apps["proxy"], hubs.world
    raw, status = LIES[case]

    async def go():
        async with Linked(app, on_open=liar(raw) if raw else liar()):
            r = await http(app, "GET", "/m/box/api/sessions", *login(w, "proxy"))
            assert r.status == status and r.json()["state"] in ("bad-answer", "ended"), (r.status, r.body)
            hub_headers_ok(r)
            assert b"<script" not in r.body and r.header(b"content-type") == b"application/json"
    run(go())


def test_a_cookie_and_hostile_headers_are_dropped(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    bad = [("content-type", "application/json"), ("set-cookie", "panescope_session=evil; Path=/"),
           ("location", "/"), ("refresh", "0;url=https://evil.example"), ("content-security-policy", "script-src *"),
           ("x-content-type-options", "none"), ("access-control-allow-origin", "*"), ("x-frame-options", "ALLOWALL"),
           ("cache-control", "public, max-age=99999"), ("strict-transport-security", "max-age=0")]

    async def go():
        async with Linked(app, on_open=liar(head(headers=bad) + b'{"ok": 1}')):
            r = await http(app, "GET", "/m/box/api/sessions", *login(w, "proxy"))
            assert r.status == 200 and r.json() == {"ok": 1}
            hub_headers_ok(r)
            names = {k for k, _ in r.headers}
            assert not names & {b"set-cookie", b"location", b"refresh", b"access-control-allow-origin",
                                b"strict-transport-security"}
            assert r.header(b"cache-control") == b"private, no-cache"
    run(go())


def test_a_file_route_is_sandboxed_whatever_the_member_says(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    page = b"<html><script>fetch('/api/sessions')</script></html>"
    raw = head(headers=[("content-type", "text/html"), ("content-security-policy", "default-src *"),
                        ("content-disposition", "inline")]) + page

    async def go():
        async with Linked(app, on_open=liar(raw)):
            r = await http(app, "GET", "/m/box/api/files/raw", *login(w, "proxy"), qs=b"path=x.html")
            assert r.status == 200 and r.body == page
            assert r.header(b"content-security-policy") == pt.SANDBOX.encode()
            assert b"sandbox" in r.header(b"content-security-policy") and b"script" not in r.header(b"content-security-policy")
            assert r.header(b"x-content-type-options") == b"nosniff"
            assert r.header(b"content-type") == b"application/octet-stream"     # text/html is not a type it serves
    run(go())


@pytest.mark.parametrize("said, served", [
    ("text/javascript", "application/octet-stream"), ("application/javascript", "application/octet-stream"),
    ("text/css", "application/octet-stream"), ("text/html; charset=utf-8", "application/octet-stream"),
    ("application/xhtml+xml", "application/octet-stream"), ("text/xml", "application/octet-stream"),
    ("image/png;x=text/javascript", "image/png"), ("IMAGE/PNG", "image/png"), ("image/svg+xml", "image/svg+xml"),
    ("video/mp4", "video/mp4"), ("audio/ogg", "audio/ogg"), ("application/pdf", "application/pdf"),
    ("application/json; charset=utf-8", "application/json"), ("application/octet-stream", "application/octet-stream"),
    ("", "application/octet-stream"), (None, "application/octet-stream"), ("text/plain", "application/octet-stream"),
])
def test_a_file_route_serves_only_the_media_types_the_routes_produce(hubs, said, served):
    """A member that names a type a script or a style sheet could be loaded from gets it served as bytes."""
    app, w = hubs.apps["proxy"], hubs.world
    headers = [] if said is None else [("content-type", said)]
    raw = head(headers=headers) + b"alert(1)"

    async def go():
        for path in ("/m/box/api/files/raw", "/m/box/api/files/download", "/m/box/api/files/pdf/open"):
            async with Linked(app, on_open=liar(raw)):
                r = await http(app, "GET", path, *login(w, "proxy"), qs=b"path=x")
                assert r.status == 200 and r.body == b"alert(1)", (path, r.status)
                assert r.header(b"content-type") == served.encode(), (path, said, r.headers)
                hub_headers_ok(r)
    run(go())


def test_the_allowed_media_types_cover_what_the_local_routes_produce():
    from panescope.files import ops
    produced = {*ops.RAW_TYPES.values(), *ops.RAW_MEDIA_TYPES.values(), "application/octet-stream",
                "application/pdf", "image/png", "video/mp4", "application/json"}
    assert produced <= pt.FILE_TYPES
    assert not {"text/html", "text/javascript", "application/javascript", "text/css", "text/plain",
                "application/xhtml+xml", "text/xml", "application/xml"} & pt.FILE_TYPES


@pytest.mark.parametrize("case", ["past_length", "short_of_length", "json_past_cap", "body_on_head"])
def test_a_body_that_breaks_its_head_is_cut(hubs, case, monkeypatch):
    app, w = hubs.apps["proxy"], hubs.world
    monkeypatch.setattr(pt, "MAX_JSON_BODY", 10_000)
    method = "HEAD" if case == "body_on_head" else "GET"
    raw = {"past_length": head(headers=[("content-type", "application/json"), ("content-length", "2")]) + b"{}{}",
           "short_of_length": head(headers=[("content-type", "application/json"), ("content-length", "9")]) + b"{}",
           "json_past_cap": head() + b"[" + b"1," * 20_000,
           "body_on_head": head(headers=[("content-type", "application/json"), ("content-length", "2")]) + b"{}"}[case]

    async def go():
        async with Linked(app, on_open=liar(raw)):
            r = await http(app, method, "/m/box/api/sessions", *login(w, "proxy"))
            assert r.status == 200
            if case == "body_on_head":
                assert r.complete and r.body == b""
            else:
                assert not r.complete and len(r.body) <= {"past_length": 2, "short_of_length": 2}.get(case, 10_000)
    run(go())


def test_a_never_ending_or_silent_member(hubs, monkeypatch):
    app, w = hubs.apps["proxy"], hubs.world
    monkeypatch.setattr(pt, "HEAD_TIMEOUT", 0.3)
    monkeypatch.setattr(pt, "MAX_JSON_BODY", 200_000)

    async def endless(s):
        async for _ in s:
            pass
        await s.send(head())
        while True:
            await s.send(b"1," * 1000)

    async def go():
        async with Linked(app, on_open=liar(end=False)):                 # never answers
            r = await http(app, "GET", "/m/box/api/sessions", *login(w, "proxy"))
            assert r.status == 504 and r.json()["state"] == "no-answer"
        async with Linked(app, on_open=endless):
            r = await http(app, "GET", "/m/box/api/sessions", *login(w, "proxy"))
            assert r.status == 200 and not r.complete and len(r.body) <= 200_000
    run(go())


def test_a_lying_member_on_a_websocket(hubs):
    app, w = hubs.apps["proxy"], hubs.world
    msg = serve._MSG

    cases = {
        "refused_before_accept": (head(403, []), lambda ws: ws.sent[0] == {"type": "websocket.close", "code": 1008}),
        "not_101": (head(200, [("set-cookie", "a=1")]), lambda ws: ws.sent[0]["type"] == "websocket.close"
                    and not any(m["type"] == "websocket.accept" for m in ws.sent)),
        "cookie_on_accept": (head(101, [("set-cookie", "a=1")], subprotocol="evil") + msg.pack(1, 2) + b"hi",
                             lambda ws: ws.sent[0] == {"type": "websocket.accept"}
                             and any(m.get("text") == "hi" for m in ws.sent)),
        "bad_utf8": (head(101, [], subprotocol=None) + msg.pack(1, 1) + b"\xff",
                     lambda ws: ws.closed and ws.closed["code"] == 1011),
        "bad_kind": (head(101, [], subprotocol=None) + msg.pack(5, 1) + b"x",
                     lambda ws: ws.closed and ws.closed["code"] == 1011),
        "oversized_header": (head(101, [], subprotocol=None) + msg.pack(2, pt.MAX_MEMBER_MESSAGE + 1),
                             lambda ws: ws.closed and ws.closed["code"] == 1011),
        "bad_close_code": (head(101, [], subprotocol=None) + msg.pack(8, 2) + struct.pack(">H", 1015),
                           lambda ws: ws.closed and ws.closed["code"] == 1011),
        "good_close": (head(101, [], subprotocol=None) + msg.pack(8, 6) + struct.pack(">H", 4000) + b"done",
                       lambda ws: ws.closed == {"type": "websocket.close", "code": 4000, "reason": "done"}),
    }

    async def go():
        for name, (raw, ok) in cases.items():
            async with Linked(app, on_open=liar(raw, end=False)):
                ws = Ws(app, "/m/box/ws/term/1", *login(w, "proxy"))
                ws.start()
                await ws.wait_for(lambda m: m["type"] == "websocket.close" or m.get("text") == "hi")
                ws.leave()
                await asyncio.wait_for(ws.task, 5)
                assert ok(ws), (name, ws.sent)
    run(go(), timeout=60)


# --- the browser's message cap, before the server buffers it --------------------------------------

def test_a_machine_socket_gets_the_members_message_cap():
    from panescope.hub.frames import MAX_FRAME
    assert wscap.cap_of("/m/box/ws/term/1") == serve.MAX_MESSAGE == wscap.cap_for(b"GET /m/box/ws/term/1?x HTTP/1.1\r\n")
    assert wscap.cap_for(b"GET /m/box/%77s/term/1 HTTP/1.1\r\n") == serve.MAX_MESSAGE
    assert wscap.cap_of("/hub/link") == MAX_FRAME
    for path in ("/ws/term/1", "/m/box/api/x", "/m//ws/x", "/m/box/wsx/y", "/code/m/box/ws/x"):
        assert wscap.cap_of(path) is None, path


@pytest.mark.parametrize("cls", [c for c in (wscap.CAPPED_SANSIO, wscap.CAPPED_WSPROTO) if c is not None],
                         ids=lambda c: c.__name__)
def test_a_real_server_refuses_a_browser_message_too_large_for_a_member(cls):
    import socket
    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import WebSocketRoute
    from websockets.asyncio.client import connect
    from panescope.cli.serve import WS_MAX_SIZE

    async def echo(ws):
        await ws.accept()
        got = await ws.receive()
        await ws.send_bytes(got.get("bytes") or b"")
        await ws.close()

    async def go():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        app = Starlette(routes=[WebSocketRoute("/m/box/ws/term/1", echo), WebSocketRoute("/ws/term/1", echo)])
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical",
                                               lifespan="off", ws=cls, ws_max_size=WS_MAX_SIZE))
        task = asyncio.ensure_future(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            async with connect(f"ws://127.0.0.1:{port}/m/box/ws/term/1", max_size=None) as conn:
                await conn.send(b"x" * (serve.MAX_MESSAGE + 1))
                await conn.wait_closed()
                assert conn.close_code == 1009
            async with connect(f"ws://127.0.0.1:{port}/m/box/ws/term/1", max_size=None) as conn:
                await conn.send(b"y" * serve.MAX_MESSAGE)
                assert len(await conn.recv()) == serve.MAX_MESSAGE
            async with connect(f"ws://127.0.0.1:{port}/ws/term/1", max_size=None) as conn:
                await conn.send(b"z" * (serve.MAX_MESSAGE + 1))          # the hub's own: the server's cap
                assert len(await conn.recv()) == serve.MAX_MESSAGE + 1
        finally:
            server.should_exit = True
            await task
    run(go())
