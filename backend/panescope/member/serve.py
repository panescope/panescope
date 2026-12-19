"""A stream the hub opens on the link, served by the member's own app.

**The OPEN header** (a JSON object; what the hub sends, and all a member reads)::

    {"kind": "http", "method": M, "path": P, "query": Q, "headers": [[name, value], ...], "identity": I}
    {"kind": "ws",                "path": P, "query": Q, "headers": [[name, value], ...], "identity": I}

exactly these keys. ``M``: GET, HEAD, POST, PUT, PATCH or DELETE. ``P``: the decoded path, under
``/api/`` or ``/ws/`` (a machine's pages are the hub's own), segments of ``A-Z a-z 0-9 . _ ~ @ : + -``
and never ``.`` or ``..``, at most 1024 characters. ``Q``: the raw query string as the browser sent it
(printable ASCII, no blank, at most 8192). ``headers``: at most one of each of ``HEADERS`` (lower
case), values printable ASCII of at most 1024; any other name refuses the stream. ``I``: the identity
the hub authenticated (``security.LINK_IDENTITY_RE``). A header that breaks any of this gets a RESET
``R_REFUSED``; the link stays up.

**HTTP.** The hub sends the request body as DATA and then END (at once for a request without a
body); a body longer than its ``content-length`` is refused, a shorter one is a disconnect. The member
answers with a head and then the body, then END::

    u32 big-endian length N, N bytes of JSON {"status": int, "headers": [[name, value], ...]}, body...

(``HEAD`` gets no body.) The head carries every header the app set; filtering them is the hub's job.
A RESET (from the hub, or the link's end) stops the handler at once: its task is cancelled, so a
download stops reading and a terminal closes. After a complete answer the member reads what is left
of the request body for at most ``DRAIN_TIMEOUT`` seconds, then resets.

**Websocket.** The same head comes first: ``{"status": 101, "headers": [...], "subprotocol": s|null}``
once the app accepts, or ``{"status": 403, "headers": []}`` and END when it refuses before accept. Then
both directions carry messages, each as ``u8 kind, u32 big-endian length, payload``: kind 1 text
(UTF-8), 2 binary, 8 close (``u16`` code and a UTF-8 reason; END follows). A message from the hub is at
most ``MAX_MESSAGE`` bytes; END from the hub without a close is a disconnect (1005).

The scope is built here from the header alone (host ``panescope-link``, no client address, no
extensions) and enters the app through ``security.enter_from_link``, which applies the member's
switches before anything else.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import struct

from .. import security
from ..hub.frames import R_ERROR, R_REFUSED
from ..hub.link import Stream, StreamReset

log = logging.getLogger("panescope.member")

METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})
HEADERS = frozenset({"content-length", "content-type", "if-none-match", "if-range", "range",
                     "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user"})
_KEYS = {"http": {"kind", "method", "path", "query", "headers", "identity"},
         "ws": {"kind", "path", "query", "headers", "identity"}}
_PATH = re.compile(r"/(?:api|ws)(?:/[A-Za-z0-9._~@:+\-]+)+")
_QUERY = re.compile(r"[\x21-\x7e]*")
_VALUE = re.compile(r"[\x20-\x7e]*")
MAX_PATH, MAX_QUERY, MAX_VALUE = 1024, 8192, 1024
MAX_MESSAGE = 1024 * 1024
MAX_HEAD = 64 * 1024
DRAIN_TIMEOUT = 5.0
GRACE = 5.0
TEXT, BINARY, CLOSE = 1, 2, 8
_LEN = struct.Struct(">I")
_MSG = struct.Struct(">BI")
HOST = b"panescope-link"


class BadOpen(ValueError):
    pass


def parse_open(h: dict) -> dict:
    """The checked header; ``BadOpen`` for anything this module does not read."""
    kind = h.get("kind") if isinstance(h, dict) else None
    if kind not in _KEYS or set(h) != _KEYS[kind]:
        raise BadOpen("unknown kind or keys")
    method = h.get("method", "GET")
    if kind == "http" and method not in METHODS:
        raise BadOpen("method")
    path, query = h["path"], h["query"]
    if not isinstance(path, str) or len(path) > MAX_PATH or not _PATH.fullmatch(path) \
            or any(seg in (".", "..") for seg in path.split("/")):
        raise BadOpen("path")
    if not isinstance(query, str) or len(query) > MAX_QUERY or not _QUERY.fullmatch(query):
        raise BadOpen("query")
    headers = h["headers"]
    if not isinstance(headers, list) or len(headers) > len(HEADERS):
        raise BadOpen("headers")
    seen: list[tuple[bytes, bytes]] = []
    for pair in headers:
        if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair)):
            raise BadOpen("headers")
        name, value = pair
        if name not in HEADERS or any(n == name.encode() for n, _ in seen):
            raise BadOpen(f"header {name[:40]!r}")
        if len(value) > MAX_VALUE or not _VALUE.fullmatch(value):
            raise BadOpen(f"header {name} value")
        if name == "content-length" and not (value.isdigit() and len(value) <= 18):
            raise BadOpen("content-length")
        seen.append((name.encode(), value.encode()))
    identity = h["identity"]
    if not isinstance(identity, str) or not security.LINK_IDENTITY_RE.fullmatch(identity):
        raise BadOpen("identity")
    return {"kind": kind, "method": method, "path": path, "query": query, "headers": seen, "identity": identity}


def scope_for(req: dict) -> dict:
    http = req["kind"] == "http"
    scope = {"type": "http" if http else "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
             "http_version": "1.1", "scheme": "https" if http else "wss", "path": req["path"],
             "raw_path": req["path"].encode("ascii"), "query_string": req["query"].encode("ascii"),
             "root_path": "", "headers": [(b"host", HOST), *req["headers"]], "client": None,
             "server": None, "extensions": {}, "state": {}}
    if http:
        scope["method"] = req["method"]
    else:
        scope["subprotocols"] = []
    return scope


def head(obj: dict) -> bytes:
    data = json.dumps(obj, separators=(",", ":")).encode()
    if len(data) > MAX_HEAD:
        raise ValueError("response head too large")
    return _LEN.pack(len(data)) + data


def _headers(msg: dict) -> list[list[str]]:
    return [[bytes(k).decode("latin-1"), bytes(v).decode("latin-1")] for k, v in msg.get("headers") or []]


def _gone():
    from uvicorn.protocols.utils import ClientDisconnected   # an OSError: the app sees a client that left
    return ClientDisconnected()


class _Http:
    def __init__(self, s: Stream, req: dict) -> None:
        self.s = s
        self.head_only = req["method"] == "HEAD"
        cl = dict(req["headers"]).get(b"content-length")
        self.length = int(cl) if cl is not None else None
        self.got = 0
        self.body_done = False
        self.started = self.complete = False

    async def receive(self) -> dict:
        if not self.body_done and self.s.error is None:
            try:
                chunk = await self.s.recv()
            except StreamReset:
                return {"type": "http.disconnect"}
            if chunk is None:
                self.body_done = True
                if self.length is None or self.got == self.length:
                    return {"type": "http.request", "body": b"", "more_body": False}
            else:
                self.got += len(chunk)
                if self.length is None or self.got <= self.length:
                    return {"type": "http.request", "body": chunk, "more_body": True}
                self.s.reset(R_REFUSED, "body longer than its content-length")
            self.body_done = True
            return {"type": "http.disconnect"}
        await self.s.wait_reset()                     # the body is read: nothing more until the end
        return {"type": "http.disconnect"}

    async def _send(self, data: bytes) -> None:
        try:
            await self.s.send(data)
        except StreamReset:
            raise _gone() from None

    async def send(self, msg: dict) -> None:
        if self.s.error is not None:
            raise _gone()
        t = msg["type"]
        if t == "http.response.start" and not self.started:
            self.started = True
            await self._send(head({"status": int(msg["status"]), "headers": _headers(msg)}))
        elif t == "http.response.body" and self.started and not self.complete:
            body = msg.get("body") or b""
            if body and not self.head_only:
                await self._send(body)
            if not msg.get("more_body", False):
                self.complete = True
                try:
                    await self.s.end()
                except StreamReset:
                    raise _gone() from None
        else:
            raise RuntimeError(f"unexpected ASGI message {t!r}")

    async def finish(self) -> None:
        if not self.complete:
            self.s.reset(R_ERROR, "no complete response")


class _Ws:
    def __init__(self, s: Stream) -> None:
        self.s = s
        self.connected = self.accepted = self.closed = False
        self.buf = bytearray()
        self.over: dict | None = None                 # the disconnect, once the hub's side is over

    def _bad(self, why: str) -> dict:
        self.s.reset(R_REFUSED, why)
        self.over = {"type": "websocket.disconnect", "code": 1002}
        return self.over

    def _message(self) -> dict | None:
        if len(self.buf) < _MSG.size:
            return None
        kind, n = _MSG.unpack_from(self.buf)
        if kind not in (TEXT, BINARY, CLOSE) or n > MAX_MESSAGE:
            return self._bad("bad message")
        if len(self.buf) < _MSG.size + n:
            return None
        payload = bytes(self.buf[_MSG.size:_MSG.size + n])
        del self.buf[:_MSG.size + n]
        if kind == BINARY:
            return {"type": "websocket.receive", "bytes": payload}
        try:
            text = payload.decode("utf-8") if kind == TEXT else payload[2:].decode("utf-8")
        except UnicodeDecodeError:
            return self._bad("text is not UTF-8")
        if kind == TEXT:
            return {"type": "websocket.receive", "text": text}
        code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1005
        self.over = {"type": "websocket.disconnect", "code": code, "reason": text}
        return self.over

    async def receive(self) -> dict:
        if not self.connected:
            self.connected = True
            return {"type": "websocket.connect"}
        while self.over is None:
            msg = self._message()
            if msg is not None:
                return msg
            try:
                chunk = await self.s.recv()
            except StreamReset:
                self.over = {"type": "websocket.disconnect", "code": 1006}
                break
            if chunk is None:
                self.over = {"type": "websocket.disconnect", "code": 1005}
                break
            self.buf += chunk
        return dict(self.over)

    async def _send(self, data: bytes, end: bool = False) -> None:
        try:
            await self.s.send(data)
            if end:
                await self.s.end()
        except StreamReset:
            raise _gone() from None

    async def send(self, msg: dict) -> None:
        if self.s.error is not None:
            raise _gone()
        t = msg["type"]
        if self.closed:
            raise _gone()
        if t == "websocket.accept" and not self.accepted:
            self.accepted = True
            await self._send(head({"status": 101, "headers": _headers(msg), "subprotocol": msg.get("subprotocol")}))
        elif t == "websocket.close":
            self.closed = True
            if not self.accepted:
                await self._send(head({"status": 403, "headers": []}), end=True)
            else:
                reason = (msg.get("reason") or "").encode("utf-8")[:123]
                code = int(msg.get("code") or 1000)
                await self._send(_MSG.pack(CLOSE, 2 + len(reason)) + struct.pack(">H", code) + reason, end=True)
        elif t == "websocket.send" and self.accepted:
            if msg.get("bytes") is not None:
                data, kind = bytes(msg["bytes"]), BINARY
            else:
                data, kind = (msg.get("text") or "").encode("utf-8"), TEXT
            await self._send(_MSG.pack(kind, len(data)) + data)
        else:
            raise RuntimeError(f"unexpected ASGI message {t!r}")

    async def finish(self) -> None:
        if not self.closed:                           # the app returned without a close: close for it
            await self.send({"type": "websocket.close", "code": 1000})


async def _drain(s: Stream) -> None:
    """Read what the hub still sends until its END (bounded by the caller's timeout)."""
    while await s.recv() is not None:
        pass


async def serve_stream(s: Stream, app, *, hub: str, refuse) -> None:
    """Serve one stream the hub opened (``Link(on_open=...)``)."""
    try:
        req = parse_open(s.header)
    except BadOpen as e:
        log.warning("member: a stream from the hub refused: bad OPEN header (%s)", e)
        s.reset(R_REFUSED, f"bad header: {e}")
        return
    side = _Http(s, req) if req["kind"] == "http" else _Ws(s)
    task = asyncio.ensure_future(security.enter_from_link(
        app, scope_for(req), side.receive, side.send, hub=hub, identity=req["identity"], refuse=refuse))
    reset = asyncio.ensure_future(s.wait_reset())
    try:
        await asyncio.wait({task, reset}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done() or s.error is not None:    # reset first: stop the handler now
            task.cancel()
            await asyncio.wait({task}, timeout=GRACE)
            if task.done() and not task.cancelled():
                task.exception()                      # retrieved: a send after the reset fails, as meant
            return
        if task.cancelled() or task.exception() is not None:
            if not task.cancelled() and s.error is None:
                log.error("member: a stream's handler failed", exc_info=task.exception())
            s.reset(R_ERROR, "handler failed")
            return
        try:
            await side.finish()
        except OSError:                               # reset while closing for the app: nothing to add
            return
        if s.error is None and not s.remote_end:
            try:
                async with asyncio.timeout(DRAIN_TIMEOUT):
                    await _drain(s)
            except (TimeoutError, StreamReset):
                pass
    finally:
        reset.cancel()
        if not task.done() and not task.cancelling():  # we were cancelled (the link closed); one cancel
            task.cancel()                              # only, so the handler's own cleanup runs to its end
