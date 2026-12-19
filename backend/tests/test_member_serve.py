"""A member serving the streams its hub opens: the OPEN header, HTTP and websockets with streaming
bodies, the member's switches before anything else, the identity and the audit line, a RESET or the
link's end stopping the handler at once, and a hub that lies (malformed headers, paths outside the
app, floods, forbidden groups). The hub is a ``Link`` in the same process that opens streams directly.
"""
import asyncio
import json
import logging
import secrets
import struct
import time
from types import SimpleNamespace

import pytest

from panescope.config import Settings
from panescope.security import GateMiddleware
from panescope.hub import Link, memory_pair
from panescope.hub.frames import R_REFUSED
from panescope.hub.link import StreamReset
from panescope.main import create_app
from panescope.member import serve
from tests.conftest import ORIGIN, SECRET

HUB = "hub.example.org"
WHO = "alice@example.org"


def header(kind="http", method="GET", path="/api/health", query="", headers=(), identity=WHO, **over):
    h = {"kind": kind, "path": path, "query": query, "headers": [list(p) for p in headers], "identity": identity}
    if kind == "http":
        h["method"] = method
    h.update(over)
    return h


class World:
    """A hub link and a member link over a memory pair; the member serves ``app``."""

    def __init__(self, app, refuse=()):
        if not hasattr(app, "middleware_stack"):          # a bare ASGI app: put it beneath a gate, as in the app
            app = SimpleNamespace(middleware_stack=GateMiddleware(app, settings=Settings(SECRET, ORIGIN), hub=False))
        self.app, self.refuse = app, frozenset(refuse)

    async def __aenter__(self):
        a, b = memory_pair()
        self.hub = Link(a, odd=True)
        self.member = Link(b, odd=False, on_open=lambda s: serve.serve_stream(
            s, self.app, hub=HUB, refuse=self.refuse))
        self.tasks = [asyncio.ensure_future(self.hub.run()), asyncio.ensure_future(self.member.run())]
        return self

    async def __aexit__(self, *exc):
        await self.hub.close()
        await asyncio.wait(self.tasks, timeout=5)


async def read_head(s, buf=b""):
    buf = bytearray(buf)
    while len(buf) < 4 or len(buf) < 4 + struct.unpack(">I", buf[:4])[0]:
        chunk = await s.recv()
        assert chunk is not None, "the member ended before its head"
        buf += chunk
    n = struct.unpack(">I", buf[:4])[0]
    return json.loads(buf[4:4 + n]), bytes(buf[4 + n:])


async def http(w, body=b"", **h):
    async with await w.hub.open(header(**h)) as s:
        if body:
            await s.send(body)
        await s.end()
        head, rest = await read_head(s)
        out = bytearray(rest)
        async for chunk in s:
            out += chunk
        return head, bytes(out)


def run(coro, timeout=30):
    return asyncio.run(asyncio.wait_for(coro, timeout))


# --- a fake app behind the entry ------------------------------------------------------------

class Recorder:
    """An ASGI app that records what reached it and echoes the body."""

    def __init__(self):
        self.calls = []

    async def __call__(self, scope, receive, send):
        self.calls.append(scope)
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            while True:
                m = await receive()
                if m["type"] == "websocket.disconnect":
                    return
                await send({"type": "websocket.send", **{k: v for k, v in m.items() if k in ("text", "bytes")}})
        body = bytearray()
        while True:
            m = await receive()
            if m["type"] == "http.disconnect":
                return
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        info = json.dumps({"state": scope["state"], "len": len(body)}).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json"), (b"x-sum", str(sum(body)).encode())]})
        await send({"type": "http.response.body", "body": info})


def test_a_request_carries_the_hubs_name_and_the_identity():
    app = Recorder()

    async def go():
        async with World(app) as w:
            head, body = await http(w, path="/api/whoami")
            assert head["status"] == 200
            assert json.loads(body)["state"] == {"identity": f"hub:{HUB}/{WHO}", "auth": "hub", "scope": "full"}
            scope = app.calls[0]
            assert scope["client"] is None and scope["extensions"] == {}
            assert dict(scope["headers"]) == {b"host": b"panescope-link"}
    run(go())


def test_only_the_fixed_headers_reach_the_app():
    app = Recorder()

    async def go():
        async with World(app) as w:
            hs = [("range", "bytes=0-9"), ("sec-fetch-site", "same-origin"), ("content-type", "application/json")]
            await http(w, path="/api/files/list", headers=hs)
            assert app.calls[0]["headers"][1:] == [(k.encode(), v.encode()) for k, v in hs]
    run(go())


def test_mutations_are_audited_as_the_hub_plus_the_identity(caplog):
    app = Recorder()

    async def go():
        async with World(app) as w:
            head, _ = await http(w, method="POST", path="/api/files/mkdir", body=b"{}")
            assert head["status"] == 200
            await http(w, path="/api/files/list")
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        run(go())
    lines = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert lines == [f"hub:{HUB}/{WHO} POST /api/files/mkdir"]


@pytest.mark.parametrize("group, method, path", [
    ("file-writes", "POST", "/api/files/upload"), ("file-writes", "PUT", "/api/files/text"),
    ("sessions", "GET", "/api/sessions"), ("sessions", "POST", "/api/panes/3/keys"),
    ("system-actions", "POST", "/api/system/memory/drop-caches"), ("code", "POST", "/api/code/stop"),
])
def test_a_switched_off_group_is_refused_before_the_app(group, method, path):
    app = Recorder()

    async def go():
        async with World(app, refuse=[group]) as w:
            head, body = await http(w, method=method, path=path, body=b"x" * 10)
            assert head["status"] == 403 and group in json.loads(body)["detail"]
            head, _ = await http(w, path="/api/files/list")             # other groups still served
            assert head["status"] == 200
        assert [c["path"] for c in app.calls] == ["/api/files/list"]
    run(go())


def test_a_switched_off_terminal_is_refused_before_accept():
    app = Recorder()

    async def go():
        async with World(app, refuse=["sessions"]) as w:
            async with await w.hub.open(header("ws", path="/ws/term/1")) as s:
                head, _ = await read_head(s)
                assert head == {"status": 403, "headers": []}
                assert await s.recv() is None
        assert app.calls == []
    run(go())


@pytest.mark.parametrize("method, path", [
    ("GET", "/api/files/html/run"), ("GET", "/api/files/html/body"), ("GET", "/api/files/html/hosts"),
    ("POST", "/api/nothing"), ("GET", "/api/nothing"), ("WS", "/ws/nothing"),
])
def test_routes_not_served_over_the_link(method, path):
    app = Recorder()

    async def go():
        async with World(app) as w:
            if method == "WS":
                async with await w.hub.open(header("ws", path=path)) as s:
                    assert (await read_head(s))[0]["status"] == 403
            else:
                assert (await http(w, method=method, path=path))[0]["status"] == 403
        assert app.calls == []
    run(go())


# --- a hub that lies ------------------------------------------------------------------------

BAD = [
    header(path="/code/"), header(path="/"), header(path="/hub/join"), header(path="/assets/x.js"),
    header(path="/api/../etc/passwd"), header(path="/api/files/../x"), header(path="/api//files"),
    header(path="/api/files/./list"), header(path="/api/files/list\x00"), header(path="api/files/list"),
    header(path="/api/" + "x" * 1100), header(path="/API/files/list"), header(path=5),
    header(query="a b"), header(query="x\n"), header(query="q" * 9000), header(query=None),
    header(method="OPTIONS"), header(method="get"), header(method="CONNECT"),
    header(headers=[("cookie", "s=1")]), header(headers=[("x-panescope-secret", SECRET)]),
    header(headers=[("origin", ORIGIN)]), header(headers=[("x-auth-email", "root@x")]),
    header(headers=[("host", "evil")]), header(headers=[("Range", "bytes=0-")]),
    header(headers=[("range", "a"), ("range", "b")]), header(headers=[("range", "x\r\nset-cookie: y")]),
    header(headers=[("range", "x" * 2000)]), header(headers=[("content-length", "-1")]),
    header(headers=[("content-length", "9" * 30)]), header(headers=[["range"]]), header(headers="range"),
    header(headers=[("range", 5)]),
    header(identity=""), header(identity="a b"), header(identity="x" * 300), header(identity=None),
    header(identity="alice\nPOST /api/x"),
    header(kind="tcp"), {**header("ws"), "method": "GET"}, {"kind": "http"}, header(extra=1),
    {**header(), "headers": {"range": "x"}},
]


@pytest.mark.parametrize("bad", BAD, ids=range(len(BAD)))
def test_a_malformed_open_header_is_refused_and_the_link_stays(bad):
    app = Recorder()

    async def go():
        async with World(app) as w:
            s = await w.hub.open(bad)
            with pytest.raises(StreamReset) as e:
                await s.recv()
            assert e.value.code == R_REFUSED
            head, _ = await http(w)                                    # the link is still up
            assert head["status"] == 200
        assert len(app.calls) == 1
    run(go())


def test_an_oversized_or_broken_open_frame_closes_the_link_before_any_handler():
    from panescope.hub.frames import MAX_HEADER
    app = Recorder()
    big = json.dumps({**header(), "query": "q" * MAX_HEADER}).encode()

    async def go():
        for raw in (struct.pack(">BI", 1, 1) + big, struct.pack(">BI", 1, 1) + b'{"kind":"http","kind":"ws"}'):
            async with World(app) as w:
                await w.hub.transport.send(raw)
                code, _ = await asyncio.wait_for(w.tasks[1], 5)
                assert code == 1002
        assert app.calls == []
    run(go())


def test_no_header_makes_a_request_one_from_the_link():
    """Through the gate, a request that carries the OPEN header's fields as headers is an ordinary request:
    only ``enter_from_link`` gives the ``hub`` identity, and nothing on the network reaches it."""
    from fastapi.testclient import TestClient
    tc = TestClient(create_app(Settings(SECRET, ORIGIN)))
    fake = {"kind": "http", "identity": WHO, "x-panescope-link": "1", "x-auth-hub": HUB, "via": "hub"}
    assert tc.get("/api/whoami", headers=fake).status_code == 401
    r = tc.get("/api/whoami", headers={**fake, "X-Panescope-Secret": SECRET, "X-Auth-Email": "bob@example.org"})
    assert r.json()["email"] == "bob@example.org" and r.json()["via"] == "google"


def test_a_body_longer_than_its_length_is_refused():
    app = Recorder()

    async def go():
        async with World(app) as w:
            s = await w.hub.open(header(method="POST", path="/api/files/mkdir", headers=[("content-length", "3")]))
            await s.send(b"12345")
            await s.end()
            with pytest.raises(StreamReset):
                await read_head(s)
    run(go())


class BodyRecorder:
    """Records every body byte that reaches the app, then answers whatever it got."""

    def __init__(self):
        self.got = bytearray()
        self.events = []

    async def __call__(self, scope, receive, send):
        while True:
            m = await receive()
            self.events.append(m["type"])
            if m["type"] == "http.disconnect":
                return
            self.got += m.get("body", b"")
            if not m.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})


@pytest.mark.parametrize("parts", [[b"123", b"45"], [b"12", b"3", b"4"], [b"1", b"2345"], [b"12345"]])
def test_no_byte_beyond_the_content_length_reaches_the_app(parts):
    app = BodyRecorder()

    async def go():
        async with World(app) as w:
            s = await w.hub.open(header(method="POST", path="/api/files/mkdir", headers=[("content-length", "3")]))
            for p in parts:
                await s.send(p)
                await asyncio.sleep(0.01)                 # each its own chunk where the app reads in between
            await s.end()
            with pytest.raises(StreamReset):
                await read_head(s)
            assert len(app.got) <= 3 and bytes(app.got) == b"123"[:len(app.got)], bytes(app.got)
            assert app.events[-1] == "http.disconnect"
    run(go())


def test_a_body_shorter_than_its_length_is_a_disconnect():
    app = BodyRecorder()

    async def go():
        async with World(app) as w:
            s = await w.hub.open(header(method="POST", path="/api/files/mkdir", headers=[("content-length", "5")]))
            await s.send(b"123")
            await s.end()
            with pytest.raises(StreamReset):
                await read_head(s)
            assert bytes(app.got) == b"123" and app.events[-1] == "http.disconnect"
    run(go())


def test_a_flood_of_streams_is_bounded_by_the_link():
    gate = asyncio.Event()
    running = []

    async def slow(scope, receive, send):
        running.append(1)
        await gate.wait()
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def go():
        async with World(slow) as w:
            opened, refused = [], 0
            for _ in range(300):
                try:
                    opened.append(await w.hub.open(header(path="/api/files/list")))
                except StreamReset:
                    refused += 1
            await asyncio.sleep(0.2)
            assert len(running) <= w.member.max_streams and refused >= 300 - w.hub.max_streams
            gate.set()
            for s in opened:
                await s.end()
                head, _ = await read_head(s)
                assert head["status"] == 204
    run(go())


# --- streaming both ways --------------------------------------------------------------------

def test_large_bodies_stream_both_ways():
    big = secrets.token_bytes(3 * 1024 * 1024 + 17)

    async def download(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for i in range(0, len(big), 100_000):
            await send({"type": "http.response.body", "body": big[i:i + 100_000], "more_body": True})
        await send({"type": "http.response.body", "body": b""})

    async def go():
        async with World(Recorder()) as w:
            head, body = await http(w, method="POST", path="/api/files/upload", body=big,
                                    headers=[("content-length", str(len(big)))])
            assert json.loads(body)["len"] == len(big) and head["headers"][1] == ["x-sum", str(sum(big))]
        async with World(download) as w:
            head, body = await http(w, path="/api/files/download")
            assert body == big
    run(go(), 60)


def test_head_gets_no_body():
    async def go():
        async with World(Recorder()) as w:
            head, body = await http(w, method="HEAD", path="/api/files/raw")
            assert head["status"] == 200 and body == b""
    run(go())


# --- a reset or the link's end stops the handler at once -------------------------------------

class Endless:
    """A handler that starts its answer and then waits on something else for ever (a tmux pane that
    prints nothing, a drive that stalls): it never calls ``receive`` or ``send`` again, so only a
    cancel stops it."""

    def __init__(self):
        self.started, self.stopped = asyncio.Event(), asyncio.Event()

    async def __call__(self, scope, receive, send):
        try:
            if scope["type"] == "websocket":
                await receive()
                await send({"type": "websocket.accept"})
            else:
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"d" * 1000, "more_body": True})
            self.started.set()
            await asyncio.Event().wait()
        finally:
            self.stopped.set()


@pytest.mark.parametrize("kind", ["http", "ws"])
def test_a_reset_stops_the_handler_at_once(kind):
    app = Endless()

    async def go():
        async with World(app) as w:
            s = await w.hub.open(header(kind, path="/api/files/download" if kind == "http" else "/ws/echo"))
            await asyncio.wait_for(app.started.wait(), 5)
            t0 = time.monotonic()
            s.reset()
            await asyncio.wait_for(app.stopped.wait(), 2)
            assert time.monotonic() - t0 < 1.0
            assert w.member.streams == [] or all(x.done for x in w.member.streams)
    run(go())


@pytest.mark.parametrize("kind", ["http", "ws"])
def test_the_links_end_stops_the_handler_at_once(kind):
    app = Endless()

    async def go():
        async with World(app) as w:
            await w.hub.open(header(kind, path="/api/files/download" if kind == "http" else "/ws/echo"))
            await asyncio.wait_for(app.started.wait(), 5)
            await w.member.transport.close(1006, "gone")             # the connection drops
            await asyncio.wait_for(app.stopped.wait(), 2)
    run(go())


# --- websockets ----------------------------------------------------------------------------

def msg(kind, payload):
    return struct.pack(">BI", kind, len(payload)) + payload


async def read_msg(s, buf):
    while len(buf) < 5 or len(buf) < 5 + struct.unpack(">I", buf[1:5])[0]:
        chunk = await s.recv()
        assert chunk is not None
        buf += chunk
    kind, n = struct.unpack(">BI", buf[:5])
    out = bytes(buf[5:5 + n])
    del buf[:5 + n]
    return kind, out


def real_app():
    app = create_app(Settings(SECRET, ORIGIN))
    app.middleware_stack = app.build_middleware_stack()     # built as the first request builds it
    return app


def test_a_websocket_over_the_link_with_the_real_app():
    app = real_app()

    async def go():
        async with World(app) as w:
            async with await w.hub.open(header("ws", path="/ws/echo")) as s:
                head, rest = await read_head(s)
                assert head["status"] == 101
                buf = bytearray(rest)
                await s.send(msg(serve.TEXT, "hello ✓".encode()))
                assert await read_msg(s, buf) == (serve.TEXT, "hello ✓".encode())
                await s.send(msg(serve.CLOSE, struct.pack(">H", 1000)))
                await s.end()
            head, body = await http(w, path="/api/whoami")
            assert json.loads(body)["email"] == f"hub:{HUB}/{WHO}" and json.loads(body)["via"] == "hub"
            head, body = await http(w, path="/api/health")
            assert head["status"] == 200 and json.loads(body)["ok"] is True
    run(go())


@pytest.mark.parametrize("raw", [
    msg(9, b"x"), struct.pack(">BI", serve.BINARY, serve.MAX_MESSAGE + 1), msg(serve.TEXT, b"\xff\xfe"),
])
def test_a_bad_websocket_message_from_the_hub_is_refused(raw):
    app = Recorder()

    async def go():
        async with World(app) as w:
            s = await w.hub.open(header("ws", path="/ws/echo"))
            head, _ = await read_head(s)
            assert head["status"] == 101
            await s.send(raw)
            with pytest.raises(StreamReset):
                while True:
                    if await s.recv() is None:
                        break
                raise AssertionError("not reset")
    run(go())


def test_a_terminal_over_the_link_ends_on_a_reset(caplog):
    """The real terminal route on a private tmux server: typing works, and a RESET ends the terminal's
    bridge on the member (its linked session is gone) and audits the close with the hub's identity."""
    from tests.test_term_bridge import own_sessions, tmux, wait_for
    app = real_app()
    name = f"pstest-term-{secrets.token_hex(4)}"
    tmux("new-session", "-d", "-s", name, "-x", "80", "-y", "24")
    pane = tmux("list-panes", "-t", f"={name}", "-F", "#{pane_id}").split()[0]

    async def go():
        async with World(app) as w:
            s = await w.hub.open(header("ws", path=f"/ws/term/{pane[1:]}", query="cols=80&rows=24"))
            head, rest = await read_head(s)
            assert head["status"] == 101
            buf = bytearray(rest)
            kind, ready = await read_msg(s, buf)
            assert kind == serve.TEXT and json.loads(ready)["t"] == "ready"
            await s.send(msg(serve.BINARY, b"echo over-the-link-$((6*7))\r"))
            seen = b""
            while b"over-the-link-42" not in seen:
                seen += (await read_msg(s, buf))[1]
            assert own_sessions(group=name)
            s.reset()
            ok = await asyncio.to_thread(wait_for, lambda: not own_sessions(group=name), 5)
            assert ok, "the terminal's bridge still runs after the reset"
            t0 = time.monotonic()
            while not any("term.close" in r.getMessage() for r in caplog.records) and time.monotonic() - t0 < 5:
                await asyncio.sleep(0.02)
    try:
        with caplog.at_level(logging.INFO, logger="panescope.audit"):
            run(go())
    finally:
        tmux("kill-session", "-t", f"={name}", check=False)
    closes = [r.getMessage() for r in caplog.records if r.name == "panescope.audit" and "term.close" in r.getMessage()]
    assert closes and closes[0].startswith(f"hub:{HUB}/{WHO} term.close")
