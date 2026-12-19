"""The hub's join and link routes through the real app: hostile input, one-time invites, removal,
the message cap before the handshake (``wscap``) on real servers, and the hub over real TLS."""
import asyncio
import io
import json
import socket
import ssl
import struct
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from websockets.asyncio.client import connect

from panescope import config, security, wscap
from panescope.cli import serve
from panescope.config import Settings
from panescope.hub import (CLOSE_GONE, CLOSE_POLICY, MAX_FRAME, HandshakeError, Link, WebsocketsTransport,
                           member_handshake)
from panescope.hub import handshake as hs
from panescope.hub import invite as inv
from panescope.hub import server as hub_server
from panescope.hub import store as st
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

SECRET_ONLY = {"X-Panescope-Secret": SECRET}
JSON = {**SECRET_ONLY, "Content-Type": "application/json"}


@pytest.fixture
def hubcfg(tmp_path, monkeypatch):
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[hub]\nenabled = true\n[paths]\nstate_dir = "{tmp_path / "state"}"\n'
                   f'[instance]\nname = "thehub"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    yield tmp_path
    config.reload()


@pytest.fixture
def app(hubcfg):
    return create_app(Settings(SECRET, ORIGIN))


@pytest.fixture
def client(app):
    return TestClient(app)


def body(code, key=None, version="0.2.0", **over):
    return json.dumps({"code": code, "key": hs.b64e(key or hs.public_raw(hs.generate())), "version": version, **over})


def an_invite(app, name="labbox") -> inv.Invite:
    s, _ = hub_server.new_invite(app.state.hub.store, name)
    return inv.parse(s)


def test_paths_have_one_source():
    assert (hub_server.JOIN_PATH, hub_server.LINK_PATH) == (security.HUB_JOIN, security.HUB_LINK)
    assert wscap.LINK_PATH == security.HUB_LINK and wscap.CAPS == {security.HUB_LINK: MAX_FRAME}


# --- without the role ----------------------------------------------------------------------

def test_without_the_role_nothing_changes(tmp_path, monkeypatch):
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    try:
        assert config.value("hub.enabled") is False
        app = create_app(Settings(SECRET, ORIGIN))
        assert app.state.hub is None
        c = TestClient(app)
        assert c.post("/hub/join", headers=JSON, content=body("x" * 43)).status_code == 403   # the gate: no identity
        full = {**JSON, "X-Auth-Email": "alice@example.com", "Origin": ORIGIN}
        assert c.post("/hub/join", headers=full, content=body("x" * 43)).status_code == 404   # past it: no route
        with pytest.raises(Exception):
            with c.websocket_connect("/hub/link", headers=dict(SECRET_ONLY)):
                pass
        assert not (tmp_path / "state" / "hub").exists()
    finally:
        config.reload()


# --- the join ------------------------------------------------------------------------------

def test_join_answers_not_found_while_no_invite_is_open(client):
    r = client.post("/hub/join", headers=JSON, content=body("x" * 43))
    assert r.status_code == 404 and r.json() == {"detail": "not found"}


def test_a_join_end_to_end(app, client, caplog):
    i = an_invite(app)
    assert i.hub == ORIGIN and i.ca is None                      # proxy mode: the system's trust
    k = hs.public_raw(hs.generate())
    with caplog.at_level("INFO", logger="panescope.audit"):
        r = client.post("/hub/join", headers=JSON, content=body(i.code, k, "0.2.1"))
    assert r.status_code == 200, r.text
    got = r.json()
    assert set(got) == {"name", "hub_key", "version"} and got["name"] == "labbox"
    assert hs.fingerprint(hs.b64d(got["hub_key"], 32)) == i.key   # what the member checks
    m = app.state.hub.store.get("labbox")
    assert m.key == k and m.version == "0.2.1"
    assert any("anonymous hub-join" in r.getMessage() and '"machine": "labbox"' in r.getMessage()
               for r in caplog.records if r.name == "panescope.audit")


def test_a_used_invite_is_refused(app, client):
    i = an_invite(app)
    assert client.post("/hub/join", headers=JSON, content=body(i.code)).status_code == 200
    assert client.post("/hub/join", headers=JSON, content=body(i.code)).status_code == 404   # none open now
    an_invite(app, "other")
    r = client.post("/hub/join", headers=JSON, content=body(i.code))
    assert r.status_code == 403 and r.json() == {"detail": "invite refused"}


def test_an_expired_invite_is_refused(app, client, monkeypatch):
    i = an_invite(app)
    an_invite(app, "other")
    real = time.time
    monkeypatch.setattr(app.state.hub.store, "_now", lambda: real() + st.INVITE_TTL + 1)
    assert client.post("/hub/join", headers=JSON, content=body(i.code)).status_code == 404


def test_a_wrong_code_is_refused_without_a_lockout(app, client):
    i = an_invite(app)
    for n in range(50):
        r = client.post("/hub/join", headers=JSON, content=body(f"{n:043d}"))
        assert r.status_code == 403 and r.json() == {"detail": "invite refused"}
    assert client.post("/hub/join", headers=JSON, content=body(i.code)).status_code == 200


HOSTILE = [
    b"", b"not json", b"[]", b"null", b'"code"', b"{}", b"\xff\xfe\x00",
    b'{"code": "c", "key": "k"}',
    json.dumps({"code": "c", "key": "A" * 43, "version": "0.2.0", "extra": 1}).encode(),
    json.dumps({"code": 5, "key": "A" * 43, "version": "0.2.0"}).encode(),
    json.dumps({"code": "", "key": "A" * 43, "version": "0.2.0"}).encode(),
    json.dumps({"code": "c" * 300, "key": "A" * 43, "version": "0.2.0"}).encode(),
    json.dumps({"code": "c", "key": "A" * 42, "version": "0.2.0"}).encode(),
    json.dumps({"code": "c", "key": "A" * 44, "version": "0.2.0"}).encode(),
    json.dumps({"code": "c", "key": "A" * 42 + "=", "version": "0.2.0"}).encode(),
    json.dumps({"code": "c", "key": "A" * 42 + "B", "version": "0.2.0"}).encode(),     # non-canonical
    json.dumps({"code": "c", "key": ["A"], "version": "0.2.0"}).encode(),
    json.dumps({"code": "c", "key": "A" * 43, "version": "0.2.0\n"}).encode(),
    json.dumps({"code": "c", "key": "A" * 43, "version": "x" * 65}).encode(),
    json.dumps({"code": "c", "key": "A" * 43, "version": None}).encode(),
    b"[" * 2000 + b"]" * 2000,                                                  # deep, under the cap
]


@pytest.mark.parametrize("raw", HOSTILE)
def test_hostile_join_bodies_are_refused_and_spend_nothing(app, client, raw):
    i = an_invite(app)
    r = client.post("/hub/join", headers=JSON, content=raw)
    assert r.status_code == 400 and set(r.json()) == {"detail"}, (raw[:40], r.text)
    assert client.post("/hub/join", headers=JSON, content=body(i.code)).status_code == 200


def test_the_join_body_is_capped(app, client):
    i = an_invite(app)
    big = body(i.code, pad="x" * hub_server.MAX_JOIN_BODY)
    assert client.post("/hub/join", headers=JSON, content=big).status_code == 413

    def chunks():                                               # no content-length: counted as it comes
        yield body(i.code)[:-1].encode()
        yield b', "pad": "' + b"x" * hub_server.MAX_JOIN_BODY + b'"}'
    assert client.post("/hub/join", headers=JSON, content=chunks()).status_code == 413
    bad = {**JSON, "Content-Length": "abc"}
    assert client.post("/hub/join", headers=bad, content=body(i.code)).status_code in (400, 413)
    assert client.post("/hub/join", headers=JSON, content=body(i.code)).status_code == 200   # nothing spent


def test_a_slow_join_body_times_out(app, monkeypatch):
    an_invite(app)
    monkeypatch.setattr(hub_server, "JOIN_TIMEOUT", 0.2)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
             "path": "/hub/join", "raw_path": b"/hub/join", "root_path": "", "query_string": b"",
             "headers": [(b"x-panescope-secret", SECRET.encode()), (b"content-type", b"application/json")],
             "client": ("127.0.0.1", 5), "server": ("127.0.0.1", 8765), "scheme": "http"}
    sent = []
    first = True

    async def receive():
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b'{"code"', "more_body": True}
        await asyncio.sleep(3600)

    async def send(m):
        sent.append(m)

    async def go():
        await asyncio.wait_for(app(scope, receive, send), 5)
    asyncio.run(go())
    assert sent[0]["status"] == 408


def test_a_taken_name_or_key_is_a_conflict(app, client):
    k = hs.public_raw(hs.generate())
    assert client.post("/hub/join", headers=JSON, content=body(an_invite(app, "one").code, k)).status_code == 200
    r = client.post("/hub/join", headers=JSON, content=body(an_invite(app, "two").code, k))
    assert r.status_code == 409


def test_invites_name_by_the_rule(app):
    for name in ("API", "hub", "m", "thehub", "a b", "x" * 41):
        with pytest.raises(ValueError):
            hub_server.new_invite(app.state.hub.store, name)
    assert app.state.hub.store.invites() == []


def test_an_invite_needs_an_https_origin(app, monkeypatch):
    monkeypatch.setenv("PANESCOPE_ALLOWED_ORIGIN", "http://plain.example")
    with pytest.raises(ValueError):
        hub_server.new_invite(app.state.hub.store, "labbox")
    assert app.state.hub.store.invites() == []                  # no code spent on it


# --- the link, on a real server in the test's loop -----------------------------------------

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Loop:
    """uvicorn serving ``app`` in the running loop (proxy mode, the capped websocket class)."""

    def __init__(self, app):
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning",
                                                    lifespan="off", ws=wscap.ws_class(),
                                                    ws_max_size=serve.WS_MAX_SIZE))

    async def __aenter__(self):
        self.task = asyncio.ensure_future(self.server.serve())
        while not self.server.started:
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *exc):
        self.server.should_exit = True
        await self.task

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/hub/link"


def joined(app, name="labbox"):
    key = hs.generate()
    i = an_invite(app, name)
    app.state.hub.store.join(i.code, hs.public_raw(key), "0.2.0")
    return key, app.state.hub.store.public_key()


async def until(cond, timeout=5.0):
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < timeout, "condition not met in time"
        await asyncio.sleep(0.02)


async def echo(stream):
    async for chunk in stream:
        await stream.send(chunk)
    await stream.end()


def test_the_link_registers_streams_and_removal_cuts_it_at_once(app):
    key, hub_key = joined(app)
    hub = app.state.hub
    from panescope import __version__

    async def go():
        async with Loop(app) as srv:
            async with connect(srv.url, max_size=MAX_FRAME, additional_headers=dict(SECRET_ONLY)) as conn:
                t = WebsocketsTransport(conn)
                peer = await member_handshake(t, key=key, hub_key=hub_key, version=__version__)
                member = asyncio.ensure_future(Link(t, odd=False, on_open=echo).run())
                await until(lambda: hub.registry.get("labbox") is not None)
                s, = hub.registry.status()
                assert s["online"] and s["compatible"] and s["version"] == __version__
                async with await hub.registry.get("labbox").link.open({"kind": "echo"}) as stream:
                    await stream.send(b"hello")
                    assert await stream.recv() == b"hello"
                    assert await hub.registry.remove("labbox") is True
                    assert await asyncio.wait_for(member, 5) == (CLOSE_GONE, "removed")
                assert hub.registry.get("labbox") is None and hub.store.by_key(hs.public_raw(key)) is None
            # the old key is refused afterwards
            async with connect(srv.url, max_size=MAX_FRAME, additional_headers=dict(SECRET_ONLY)) as conn:
                with pytest.raises(HandshakeError):
                    await member_handshake(WebsocketsTransport(conn), key=key, hub_key=hub_key, version=__version__)
                await conn.wait_closed()
                assert conn.close_code == CLOSE_POLICY
            assert peer.version == __version__
    asyncio.run(asyncio.wait_for(go(), 30))


def test_removal_by_the_command_is_seen_by_the_running_hub(app, monkeypatch):
    key, hub_key = joined(app)
    hub = app.state.hub
    hub.registry.interval = 0.05

    async def go():
        watch = asyncio.ensure_future(hub.registry.watch())
        async with Loop(app) as srv:
            async with connect(srv.url, max_size=MAX_FRAME, additional_headers=dict(SECRET_ONLY)) as conn:
                t = WebsocketsTransport(conn)
                await member_handshake(t, key=key, hub_key=hub_key, version="0.0.1")
                member = asyncio.ensure_future(Link(t, odd=False, on_open=echo).run())
                await until(lambda: hub.registry.get("labbox") is not None)
                s, = hub.registry.status()
                assert s["online"] and not s["compatible"]            # update needed
                st.HubStore(hub.store.root).remove("labbox")            # `panescope hub remove`, another process
                assert await asyncio.wait_for(member, 5) == (CLOSE_GONE, "removed")
        watch.cancel()
    asyncio.run(asyncio.wait_for(go(), 30))


def test_a_stranger_and_garbage_are_refused_on_the_link(app):
    joined(app)
    hub_key = app.state.hub.store.public_key()

    async def go():
        async with Loop(app) as srv:
            async with connect(srv.url, max_size=MAX_FRAME, additional_headers=dict(SECRET_ONLY)) as conn:
                with pytest.raises(HandshakeError):
                    await member_handshake(WebsocketsTransport(conn), key=hs.generate(), hub_key=hub_key,
                                           version="0.2.0")
            for junk in ["text", b"\x00" * 10, b"{}", json.dumps({"t": "hello"}).encode()]:
                async with connect(srv.url, max_size=MAX_FRAME, additional_headers=dict(SECRET_ONLY)) as conn:
                    await conn.send(junk)
                    await conn.wait_closed()
                    assert conn.close_code in (1002, 1008), junk
            assert app.state.hub.registry.status()[0]["online"] is False
    asyncio.run(asyncio.wait_for(go(), 30))


def test_the_watcher_runs_with_the_apps_lifespan(app, monkeypatch):
    from panescope.hub.registry import Registry
    seen = []

    async def watch(self):
        seen.append("watching")
        try:
            await asyncio.sleep(3600)
        finally:
            seen.append("stopped")

    async def close_all(self):
        seen.append("closed all")
    monkeypatch.setattr(Registry, "watch", watch)
    monkeypatch.setattr(Registry, "close_all", close_all)
    with TestClient(app):
        t0 = time.monotonic()
        while "watching" not in seen and time.monotonic() - t0 < 5:
            time.sleep(0.01)
        assert seen == ["watching"]
    assert seen == ["watching", "stopped", "closed all"]


# --- the cap before the handshake (wscap), on real servers ----------------------------------

def _cap_app():
    async def hold(ws):
        await ws.accept()
        got = await ws.receive()
        if got.get("bytes") is not None:
            await ws.send_bytes(got["bytes"])
        await ws.close()
    return Starlette(routes=[WebSocketRoute("/hub/link", hold), WebSocketRoute("/ws/echo", hold)])


CAPPED = [c for c in (wscap.CAPPED_SANSIO, wscap.CAPPED_WSPROTO) if c is not None]


@pytest.mark.parametrize("cls", CAPPED, ids=lambda c: c.__name__)
def test_the_link_route_caps_messages_and_other_routes_keep_the_servers_cap(cls):
    async def go():
        port = free_port()
        server = uvicorn.Server(uvicorn.Config(_cap_app(), host="127.0.0.1", port=port, log_level="critical",
                                               lifespan="off", ws=cls, ws_max_size=serve.WS_MAX_SIZE))
        task = asyncio.ensure_future(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            big = b"x" * (MAX_FRAME + 1)
            for path in ("/hub/link", "/hub/%6Cink", "/hub/link?x=1"):
                async with connect(f"ws://127.0.0.1:{port}{path}", max_size=None) as conn:
                    await conn.send(big)
                    await conn.wait_closed()
                    assert conn.close_code == 1009, (path, conn.close_code)
            async with connect(f"ws://127.0.0.1:{port}/hub/link", max_size=None) as conn:
                await conn.send(b"y" * MAX_FRAME)                     # at the cap: fine
                assert await conn.recv() == b"y" * MAX_FRAME
            async with connect(f"ws://127.0.0.1:{port}/ws/echo", max_size=None) as conn:
                await conn.send(b"z" * (1024 * 1024))                 # other routes: the server's cap
                assert len(await conn.recv()) == 1024 * 1024
        finally:
            server.should_exit = True
            await task
    asyncio.run(asyncio.wait_for(go(), 30))


def _masked_frame_head(length: int) -> bytes:
    if length < 126:
        return bytes([0x82, 0x80 | length]) + b"\x00\x00\x00\x00"
    if length < 65536:
        return bytes([0x82, 0x80 | 126]) + struct.pack("!H", length) + b"\x00\x00\x00\x00"
    return bytes([0x82, 0x80 | 127]) + struct.pack("!Q", length) + b"\x00\x00\x00\x00"


def _uncapped():
    from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
    from uvicorn.protocols.websockets.wsproto_impl import WSProtocol
    return [WebSocketsSansIOProtocol, WSProtocol]


@pytest.mark.parametrize("cls, capped", [(c, True) for c in CAPPED] + [(c, False) for c in _uncapped()],
                         ids=lambda c: getattr(c, "__name__", str(c)))
def test_a_frame_claiming_64_mib_is_cut_at_its_header(cls, capped):
    """A raw client that sends the header of a 64 MiB frame on the link route: a capped server closes
    the connection at the header, without buffering the body; uvicorn's own class (the control) keeps
    it open, waiting to buffer the rest."""
    reached = threading.Event()

    async def hold(ws):
        await ws.accept()
        if (await ws.receive()).get("bytes") is not None:
            reached.set()

    async def go():
        port = free_port()
        server = uvicorn.Server(uvicorn.Config(Starlette(routes=[WebSocketRoute("/hub/link", hold)]),
                                               host="127.0.0.1", port=port, log_level="critical", lifespan="off",
                                               ws=cls, ws_max_size=serve.WS_MAX_SIZE))
        task = asyncio.ensure_future(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            req = (b"GET /hub/link HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                   b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(req)
            await writer.drain()
            answer = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            assert answer.startswith(b"HTTP/1.1 101"), answer
            writer.write(_masked_frame_head(64 * 1024 * 1024) + b"\x00" * (MAX_FRAME + 1))
            await writer.drain()
            dropped = False
            try:
                async with asyncio.timeout(2):
                    while await reader.read(65536):
                        pass
                dropped = True                                  # EOF: the server closed
            except ConnectionError:
                dropped = True
            except TimeoutError:
                pass
            writer.close()
            assert dropped is capped and not reached.is_set()
        finally:
            server.should_exit = True
            await task
    asyncio.run(asyncio.wait_for(go(), 30))


@pytest.mark.parametrize("cls", _uncapped(), ids=lambda c: c.__name__)
def test_the_link_route_refuses_a_server_without_the_cap(app, cls):
    """``uvicorn panescope.main:app`` (uvicorn's own websocket class, no cap): the link route refuses before
    accept, so no stranger can make it buffer a message of the server's size; the capped class marks the scope."""
    key, hub_key = joined(app)

    async def go():
        port = free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical",
                                               lifespan="off", ws=cls, ws_max_size=serve.WS_MAX_SIZE))
        task = asyncio.ensure_future(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            from websockets.exceptions import InvalidStatus
            with pytest.raises(InvalidStatus) as e:
                async with connect(f"ws://127.0.0.1:{port}/hub/link", max_size=MAX_FRAME,
                                   additional_headers=dict(SECRET_ONLY)):
                    pass
            assert e.value.response.status_code == 403
        finally:
            server.should_exit = True
            await task
        async with Loop(app) as srv:                                  # the capped class: the link works
            async with connect(srv.url, max_size=MAX_FRAME, additional_headers=dict(SECRET_ONLY)) as conn:
                await member_handshake(WebsocketsTransport(conn), key=key, hub_key=hub_key, version="0.2.0")
    asyncio.run(asyncio.wait_for(go(), 30))


def test_in_force_reads_only_the_mark():
    assert wscap.in_force({"path": "/hub/link", "extensions": {wscap.MARK: MAX_FRAME}})
    assert not wscap.in_force({"path": "/hub/link", "extensions": {}})
    assert not wscap.in_force({"path": "/hub/link", "extensions": {wscap.MARK: 16 * 1024 * 1024}})
    assert not wscap.in_force({"path": "/hub/link"})
    assert not wscap.in_force({"path": "/ws/echo", "extensions": {wscap.MARK: MAX_FRAME}})


def test_cap_for_reads_the_request_line_as_uvicorn_does():
    assert wscap.cap_for(b"GET /hub/link HTTP/1.1\r\nHost: x\r\n") == MAX_FRAME
    assert wscap.cap_for(b"GET /hub/%6c%69nk?x HTTP/1.1\r\n") == MAX_FRAME
    assert wscap.cap_for(b"GET /link HTTP/1.1\r\n", root_path="/hub") == MAX_FRAME
    assert wscap.cap_for(b"GET /ws/term/1 HTTP/1.1\r\n") is None
    assert wscap.cap_for(b"GET /hub/link/ HTTP/1.1\r\n") is None
    for junk in (b"", b"garbage", b"GET  HTTP/1.1\r\n", b"GET /hub/\xfflink HTTP/1.1\r\n"):
        assert wscap.cap_for(junk) == wscap.SMALLEST


def test_serve_passes_the_capped_class_in_both_modes():
    from panescope import tls
    assert issubclass(tls.TLSWebSocketsProtocol, wscap.CAPPED_SANSIO)
    if tls.TLSWSProtocol is not None:
        assert issubclass(tls.TLSWSProtocol, wscap.CAPPED_WSPROTO)


def test_the_proxy_plan_uses_the_capped_class(hubcfg, monkeypatch):
    monkeypatch.setenv("PANESCOPE_SECRET", SECRET)
    plan = serve.prepare()
    assert plan.mode == "proxy" and plan.uvicorn_kwargs == {"ws": wscap.ws_class()}
    hubcfg.joinpath("panescope.toml").write_text(f'[paths]\nstate_dir = "{hubcfg / "state"}"\n')
    plan = serve.prepare()                                   # without the role: uvicorn's own class, as before
    assert plan.mode == "proxy" and plan.uvicorn_kwargs == {}


# --- a hub over real TLS (standalone): the join and the link need no client certificate -------

def test_a_hub_over_real_tls(tmp_path, monkeypatch):
    from panescope import tls, tlsctx
    from panescope.cli import cert
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[auth]\nmode = "standalone"\n[hub]\nenabled = true\n'
                   f'[paths]\nstate_dir = "{tmp_path / "state"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    monkeypatch.setenv("PANESCOPE_ALLOWED_ORIGIN", "https://localhost")
    config.reload()
    q = io.StringIO()
    try:
        cert.init(out=q)
        cert.server([], out=q)
        app = create_app(Settings("", "https://localhost", "standalone"), google=None)
        s, _ = hub_server.new_invite(app.state.hub.store, "labbox")
        i = inv.parse(s)
        from cryptography import x509
        from cryptography.hazmat.primitives.serialization import Encoding
        ca = x509.load_pem_x509_certificate((config.ca_dir() / "ca.crt").read_bytes())
        assert i.ca == hs.fingerprint(ca.public_bytes(Encoding.DER))
        ctx = ssl.create_default_context(cafile=str(config.ca_dir() / "ca.crt"))   # no client certificate
        key = hs.generate()
        http, ws = tls.protocol_classes()

        async def go():
            port = free_port()
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical",
                                                   lifespan="off", http=http, ws=ws,
                                                   ssl_context_factory=tlsctx.uvicorn_factory(),
                                                   ws_max_size=serve.WS_MAX_SIZE))
            task = asyncio.ensure_future(server.serve())
            while not server.started:
                await asyncio.sleep(0.01)
            try:
                async with httpx.AsyncClient(verify=ctx, timeout=10) as c:
                    r = await c.post(f"https://localhost:{port}/hub/join", content=body(i.code, hs.public_raw(key)),
                                     headers={"Content-Type": "application/json"})
                    assert r.status_code == 200, r.text
                    assert r.headers["x-content-type-options"] == "nosniff"     # P55 holds on the open route
                    hub_key = hs.b64d(r.json()["hub_key"], 32)
                    assert hs.fingerprint(hub_key) == i.key
                    r = await c.get(f"https://localhost:{port}/api/health")
                    assert r.status_code == 403                                # nothing else opened
                async with connect(f"wss://localhost:{port}/hub/link", ssl=ctx, max_size=MAX_FRAME) as conn:
                    t = WebsocketsTransport(conn)
                    await member_handshake(t, key=key, hub_key=hub_key, version="0.2.0")
                    member = asyncio.ensure_future(Link(t, odd=False, on_open=echo).run())
                    await until(lambda: app.state.hub.registry.get("labbox") is not None)
                    await app.state.hub.registry.remove("labbox")
                    assert (await asyncio.wait_for(member, 5))[0] == CLOSE_GONE
            finally:
                server.should_exit = True
                await task
        asyncio.run(asyncio.wait_for(go(), 30))
    finally:
        config.reload()
