"""What the link runs over: anything with ``send(bytes)``, ``recv() -> bytes`` and ``close()``.

Two adapters cover the two ends: ``StarletteTransport`` for the hub's websocket route and
``WebsocketsTransport`` for the member's client connection (``websockets.asyncio.client``;
open it with ``max_size=frames.MAX_FRAME`` so an oversized message is refused by the library
before it is buffered). ``memory_pair()`` joins two ends in one process, for tests and for a hub
and a member in one event loop.

``recv`` returns the next binary message, or a ``str`` for a text message (the link refuses it),
and raises ``TransportClosed`` once the connection is gone. ``close`` never raises.
"""
from __future__ import annotations

import asyncio
import contextlib
from typing import Protocol

# Websocket close codes the link uses.
CLOSE_NORMAL = 1000
CLOSE_GONE = 1001       # removed on the hub, or shutting down
CLOSE_PROTOCOL = 1002
CLOSE_POLICY = 1008     # a refused handshake: unknown key, bad signature


class TransportClosed(Exception):
    """The connection is gone; ``code`` and ``reason`` are the peer's close frame when known."""

    def __init__(self, detail: str = "closed", code: int | None = None, reason: str = "") -> None:
        super().__init__(detail)
        self.code = code
        self.reason = reason


class Transport(Protocol):
    async def send(self, data: bytes) -> None: ...
    async def recv(self) -> bytes | str: ...
    async def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None: ...


class StarletteTransport:
    """A ``starlette.websockets.WebSocket`` that was already accepted."""

    def __init__(self, ws) -> None:
        self.ws = ws

    async def send(self, data: bytes) -> None:
        try:
            await self.ws.send_bytes(data)
        except Exception as e:  # WebSocketDisconnect, RuntimeError after close, OSError
            raise TransportClosed(str(e)) from None

    async def recv(self) -> bytes | str:
        try:
            msg = await self.ws.receive()
        except Exception as e:
            raise TransportClosed(str(e)) from None
        if msg["type"] == "websocket.disconnect":
            raise TransportClosed("closed", msg.get("code"), msg.get("reason") or "")
        if msg.get("bytes") is not None:
            return msg["bytes"]
        return msg.get("text") or ""

    async def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        with contextlib.suppress(Exception):
            await self.ws.close(code, reason[:120])


class WebsocketsTransport:
    """A ``websockets.asyncio`` connection (the member's client side)."""

    def __init__(self, conn) -> None:
        self.conn = conn

    async def send(self, data: bytes) -> None:
        try:
            await self.conn.send(data)
        except Exception as e:  # ConnectionClosed, OSError
            raise TransportClosed(str(e)) from None

    async def recv(self) -> bytes | str:
        try:
            return await self.conn.recv()
        except Exception as e:
            rcvd = getattr(e, "rcvd", None)
            raise TransportClosed(str(e), getattr(rcvd, "code", None), getattr(rcvd, "reason", "")) from None

    async def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        with contextlib.suppress(Exception):
            await self.conn.close(code, reason[:120])


class MemoryTransport:
    """One end of ``memory_pair``. The queue toward each end holds at most ``depth`` messages,
    so a peer that stops reading stalls the sender, as a real socket would. Messages already
    queued are still delivered after a close, then ``recv`` raises."""

    def __init__(self, inbox: asyncio.Queue, dead: asyncio.Event) -> None:
        self._inbox = inbox
        self._dead = dead                    # shared by both ends
        self.peer: MemoryTransport | None = None
        self.close_code: tuple[int, str] | None = None   # set on both ends by the first close

    async def _race(self, aw):
        job = asyncio.ensure_future(aw)
        dead = asyncio.ensure_future(self._dead.wait())
        try:
            await asyncio.wait({job, dead}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            dead.cancel()
            if not job.done():
                job.cancel()
        if job.done() and not job.cancelled():
            return job.result()
        raise self._closed()

    def _closed(self) -> TransportClosed:
        code, reason = self.close_code or (None, "")
        return TransportClosed("closed", code, reason)

    async def send(self, data: bytes | str) -> None:
        if self._dead.is_set() or self.peer is None:
            raise self._closed()
        await self._race(self.peer._inbox.put(data))

    async def recv(self) -> bytes | str:
        if not self._inbox.empty():
            return self._inbox.get_nowait()
        return await self._race(self._inbox.get())

    async def close(self, code: int = CLOSE_NORMAL, reason: str = "") -> None:
        if self._dead.is_set():
            return
        self.close_code = (code, reason)
        if self.peer is not None:
            self.peer.close_code = (code, reason)
        self._dead.set()


def memory_pair(depth: int = 64) -> tuple[MemoryTransport, MemoryTransport]:
    dead = asyncio.Event()
    a = MemoryTransport(asyncio.Queue(depth), dead)
    b = MemoryTransport(asyncio.Queue(depth), dead)
    a.peer, b.peer = b, a
    return a, b
