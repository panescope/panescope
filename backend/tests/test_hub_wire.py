"""The handshake and a link over real websockets: a Starlette route on uvicorn (the hub's end)
and a ``websockets`` client (the member's end), through the two adapters."""
import asyncio
import socket

import uvicorn
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from websockets.asyncio.client import connect

from panescope.hub import (CLOSE_POLICY, MAX_FRAME, HandshakeError, Link, StarletteTransport,
                           WebsocketsTransport, hub_handshake, member_handshake)
from panescope.hub import handshake as hs

HUB = hs.generate()
MEMBER = hs.generate()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_handshake_and_streams_over_real_websockets():
    result = {}

    async def link_route(ws):
        await ws.accept()
        t = StarletteTransport(ws)
        try:
            peer = await hub_handshake(t, key=HUB, version="1.2.3",
                                       lookup={hs.public_raw(MEMBER): "prdt"}.get)
        except HandshakeError as e:
            await t.close(CLOSE_POLICY, e.code)
            return
        result["peer"] = peer
        link = Link(t, odd=True)
        runner = asyncio.ensure_future(link.run())
        body = b"z" * (600 * 1024)                     # several windows
        async with await link.open({"kind": "echo"}) as s:
            sender = asyncio.ensure_future(s.send(body))
            got = bytearray()
            while len(got) < len(body):
                got += await s.recv()
            await sender
            result["echo"] = bytes(got) == body
        await link.close(1001, "removed")
        await runner

    async def echo(stream):
        async for chunk in stream:
            await stream.send(chunk)

    async def go():
        port = free_port()
        app = Starlette(routes=[WebSocketRoute("/hub/link", link_route)])
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                               lifespan="off"))
        serving = asyncio.ensure_future(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        try:
            # A stranger is refused with the policy code.
            async with connect(f"ws://127.0.0.1:{port}/hub/link", max_size=MAX_FRAME) as conn:
                t = WebsocketsTransport(conn)
                try:
                    await member_handshake(t, key=hs.generate(), hub_key=hs.public_raw(HUB), version="1.2.3")
                    raise AssertionError("a stranger got in")
                except HandshakeError as e:
                    assert e.code == "closed"
                assert conn.close_code == CLOSE_POLICY
            # The member gets in and answers the hub's stream; the hub's close reaches it.
            async with connect(f"ws://127.0.0.1:{port}/hub/link", max_size=MAX_FRAME) as conn:
                t = WebsocketsTransport(conn)
                hub = await member_handshake(t, key=MEMBER, hub_key=hs.public_raw(HUB), version="1.2.4")
                assert hub.version == "1.2.3"
                closed = await Link(t, odd=False, on_open=echo).run()
            assert closed == (1001, "removed")
            assert result["peer"].record == "prdt" and result["peer"].version == "1.2.4"
            assert result["echo"] is True
        finally:
            server.should_exit = True
            await serving

    asyncio.run(asyncio.wait_for(go(), 20))
