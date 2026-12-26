"""A machine's API and sockets on its hub: ``/m/<name>/api/…`` and ``/m/<name>/ws/…``.

On a hub (``[hub] enabled``) these two routes pass a logged-in browser's request down the machine's
link (``registry.get(name).link``) as one stream, in the format ``member/serve.py`` reads, and answer
it on the hub's address. A machine's pages (``/m/<name>/…`` elsewhere) are the hub's own SPA, never
anything from the member. Without the role the routes do not exist, so ``/m/…`` answers as it always
did. ``GET /api/machines`` (every instance) lists the machines for the SPA's picker.

**Before a stream opens.** The gate has judged the request by the path behind the prefix
(``security.machine_path``): login, cross-site, Origin, content type, a certificate of full scope.
Then, in this order: the identity must be of full scope; the machine must be listed, with its link
up under the listed key (else 404 ``unknown`` or 503 ``offline`` with when it was last seen); it
must share the hub's minor version (else 409 ``update-needed``: nothing is passed); the route must
be one the member serves over its link (``member/groups.py``: VS Code and the working-HTML run tab
are refused here, 403 ``not-passed``; a path no route has, 404 ``no-route``). Every refusal is JSON
``{"detail", "state", ...}`` with the header ``X-Panescope-Machine: <state>``; a websocket is
accepted and closed with ``4000 + status`` and the state as the reason.

**The request.** Only ``serve.HEADERS`` go down (the content headers, ``Range``, ``If-None-Match``,
``If-Range``, ``Sec-Fetch-*``), as the browser sent them; cookies, the identity headers, the secret
and everything else never reach a member. The stream carries the identity the hub checked. The
request body streams down within the stream's allowance, so the hub holds about one window of it.

**What a member answers is not trusted.** The head is read within ``HEAD_TIMEOUT`` and at most
``serve.MAX_HEAD`` bytes. Of its headers only ``RESPONSE_HEADERS`` pass, each once, printable ASCII;
a shared cache is never invited (``Cache-Control`` is kept only when it is private or forbids
storing). No ``Set-Cookie``, no ``Location``: a 3xx other than 304 (and any 1xx) is answered 502, so
a member causes no redirect. A route that returns JSON (every route but ``NOT_JSON``) must say
``application/json``, else 502; on the others a type outside ``FILE_TYPES`` (the ones the routes
produce) is served as ``application/octet-stream``. Every answer then gets ``HUB_HEADERS``, set by the hub whatever the
member sent: a sandboxing content policy (no script runs, nothing is framed), ``nosniff``, no
framing, no referrer to other sites, same-origin resources only. The body streams up as the
browser reads it (the stream's allowance holds the member back), never past its ``Content-Length``
and, on a JSON route, never past ``MAX_JSON_BODY``; an answer that breaks either, or ends short, is
cut (the browser sees a failed request).

**Websockets.** The browser's socket is accepted once the member has accepted (no subprotocol, no
header of the member's); a member's refusal is a close before accept (403). A browser's message
larger than ``serve.MAX_MESSAGE`` closes with 1009 (``wscap`` caps it before the server buffers
it); a member's message larger than ``MAX_MEMBER_MESSAGE``, of an unknown kind, or text that is not
UTF-8, closes with 1011. A member's close code is passed only when a server may send it.

**Ends.** When the browser's side ends (it leaves, or the gate's watcher cuts it on a revoke in
standalone mode: its task is cancelled or its socket closed), the stream is reset, so the member
cancels the handler: the terminal closes, the transfer stops. When the link closes (the machine
removed, or gone) every stream on it is reset at once (``Link.close``), and the browser's socket
closes with 1001, a response in flight is cut. In proxy mode the hub has no watcher: a revoke takes
effect when the proxy drops the browser's connection (for a client certificate, the nginx restart).
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import struct

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute

from .. import __version__, config
from ..files import ops
from ..member import groups
from ..member import serve as wire          # the stream format a member reads and answers in
from ..security import SCOPE_FULL, machine_path, reserved_identity
from .frames import R_CANCEL, R_LINK, R_REFUSED
from .link import Stream, StreamReset
from .registry import same_minor
from .store import NAME_RE, StoreError

log = logging.getLogger("panescope.hub")

HTTP_PATH = "/m/{name}/api/{rest:path}"
WS_PATH = "/m/{name}/ws/{rest:path}"
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
HEAD_TIMEOUT = 120.0                         # a converter or a slow drive may take a while to start
MAX_HEADERS = 64
MAX_VALUE = 4096
MAX_JSON_BODY = 64 * 1024 * 1024
MAX_MEMBER_MESSAGE = 4 * 1024 * 1024
RESPONSE_HEADERS = frozenset({"content-type", "content-length", "content-range", "accept-ranges", "etag",
                              "last-modified", "cache-control", "content-disposition"})
# GET routes whose answer is a file, a page image, a conversion or a media stream (their refusals may
# still be JSON); every other route answers JSON.
NOT_JSON = frozenset({"/api/files/download", "/api/files/raw", "/api/files/convert", "/api/files/pdf/page",
                      "/api/files/pdf/open", "/api/files/video/stream"})
# The media types those routes produce (``files/ops.py`` and ``routers/files.py``), and JSON for their
# refusals. A file route's answer of any other type is served as bytes: a member cannot have the hub
# serve script or a style sheet, whatever it names. Parameters are dropped.
FILE_TYPES = frozenset({*ops.RAW_TYPES.values(), *ops.RAW_MEDIA_TYPES.values(), "application/octet-stream",
                        "application/pdf", "image/png", "video/mp4", "application/json"})
SANDBOX = ("default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; frame-ancestors 'none'; "
           "form-action 'none'; base-uri 'none'; sandbox")
HUB_HEADERS = ((b"content-security-policy", SANDBOX.encode()), (b"x-content-type-options", b"nosniff"),
               (b"x-frame-options", b"DENY"), (b"referrer-policy", b"same-origin"),
               (b"cross-origin-resource-policy", b"same-origin"))
STATE_HEADER = b"x-panescope-machine"
_CLOSE_OK = frozenset({1000, 1001, 1003, 1007, 1008, 1009, 1010, 1011, 1012, 1013, 1014})
_PRINTABLE = frozenset(range(0x20, 0x7f))


class Refusal(Exception):
    """An answer of the hub's own: ``status``, ``state`` (what the SPA reads), ``detail`` and extras."""

    def __init__(self, status: int, state: str, detail: str, **extra) -> None:
        super().__init__(detail)
        self.status, self.state, self.detail, self.extra = status, state, detail, extra

    def body(self) -> bytes:
        return json.dumps({"detail": self.detail, "state": self.state, **self.extra}).encode()


class BadAnswer(ValueError):
    """A member's answer the hub does not pass on."""


# --- pure checks -----------------------------------------------------------------------------

def judge_route(method: str, inner: str) -> None:
    """``Refusal`` unless a member serves ``method`` on ``inner`` over its link."""
    key = groups.match(method, inner)
    if key is None or key in groups.PAGES:              # under /api or /ws only the pages' catch-all
        raise Refusal(404, "no-route", "no such route")
    if groups.ROUTES[key] == groups.NEVER:
        raise Refusal(403, "not-passed", "not passed through: open this machine's own panel")


def open_header(kind: str, scope: dict, inner: str, identity: str) -> dict:
    """The stream's OPEN header for this request (checked as the member checks it), or ``Refusal``."""
    try:
        query = bytes(scope.get("query_string") or b"").decode("ascii")
        picked: dict[str, str] = {}
        for k, v in scope.get("headers") or []:
            name = bytes(k).decode("latin-1").lower()
            if name in wire.HEADERS:
                if name in picked:
                    raise ValueError(f"{name} twice")
                picked[name] = bytes(v).decode("latin-1")
        h = {"kind": kind, "path": inner, "query": query, "headers": [[k, v] for k, v in picked.items()],
             "identity": identity}
        if kind == "http":
            h["method"] = str(scope.get("method") or "").upper()
        wire.parse_open(h)
    except (UnicodeDecodeError, ValueError) as e:   # BadOpen is a ValueError
        raise Refusal(400, "bad-request", f"this request cannot be passed to a machine ({str(e)[:80]})") from None
    return h


def parse_head(data: bytes, *, ws: bool = False) -> tuple[int, list[tuple[str, str]], object]:
    """(status, headers, subprotocol) of a member's response head; ``BadAnswer`` for anything else."""
    try:
        doc = json.loads(bytes(data).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BadAnswer("its head is not JSON") from None
    allowed = {"status", "headers", "subprotocol"} if ws else {"status", "headers"}
    if not isinstance(doc, dict) or not {"status", "headers"} <= set(doc) <= allowed:
        raise BadAnswer("its head has other keys")
    status, headers = doc["status"], doc["headers"]
    if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
        raise BadAnswer("its status is not one")
    if not isinstance(headers, list) or len(headers) > MAX_HEADERS:
        raise BadAnswer("too many headers")
    out = []
    for pair in headers:
        if not (isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair)):
            raise BadAnswer("a header is not a pair of strings")
        out.append((pair[0], pair[1]))
    return status, out, doc.get("subprotocol")


def _private_cache(value: str) -> bool:
    words = {w.strip().split("=")[0].lower() for w in value.split(",")}
    return "public" not in words and bool(words & {"private", "no-store", "no-cache"})


def filter_response(status: int, headers: list[tuple[str, str]], *, inner: str) -> list[tuple[bytes, bytes]]:
    """The headers the hub sends for a member's HTTP answer; ``BadAnswer`` when it is not passed at all."""
    if status < 200 or (300 <= status < 400 and status != 304):
        raise BadAnswer(f"status {status} (a redirect or an interim answer is not passed)")
    kept: dict[str, str] = {}
    for name, value in headers:
        name = name.lower()
        if name not in RESPONSE_HEADERS:
            continue                                    # Set-Cookie, Location, policies: never passed
        if name in kept:
            raise BadAnswer(f"{name} twice")
        if len(value) > MAX_VALUE or not set(value.encode("utf-8", "replace")) <= _PRINTABLE:
            raise BadAnswer(f"{name} is not printable ASCII")
        kept[name] = value
    if "content-length" in kept and not (kept["content-length"].isdigit() and len(kept["content-length"]) <= 18):
        raise BadAnswer("content-length is not a length")
    ctype = kept.get("content-type", "").split(";")[0].strip().lower()
    if inner not in NOT_JSON and status not in (204, 304) and ctype != "application/json":
        raise BadAnswer(f"a JSON route answered {ctype[:40] or 'no content type'}")
    if inner in NOT_JSON and (ctype or status not in (204, 304)):
        kept["content-type"] = ctype if ctype in FILE_TYPES else "application/octet-stream"
    if "cache-control" in kept and not _private_cache(kept["cache-control"]):
        kept["cache-control"] = "private, no-cache"
    return [(k.encode(), v.encode()) for k, v in kept.items()] + list(HUB_HEADERS)


class MessageReader:
    """The member's websocket messages (``u8 kind, u32 length, payload``) from the stream's chunks; a
    message is never buffered past ``cap``."""

    def __init__(self, cap: int = MAX_MEMBER_MESSAGE) -> None:
        self.cap = cap
        self.buf = bytearray()

    def feed(self, data: bytes) -> list[dict]:
        """ASGI messages for the browser: ``websocket.send`` and, last, ``websocket.close``."""
        self.buf += data
        out: list[dict] = []
        while len(self.buf) >= wire._MSG.size:
            kind, n = wire._MSG.unpack_from(self.buf)
            if kind not in (wire.TEXT, wire.BINARY, wire.CLOSE):
                raise BadAnswer(f"message kind {kind}")
            if n > self.cap:
                raise BadAnswer("message too large")
            if len(self.buf) < wire._MSG.size + n:
                break
            payload = bytes(self.buf[wire._MSG.size:wire._MSG.size + n])
            del self.buf[:wire._MSG.size + n]
            if kind == wire.BINARY:
                out.append({"type": "websocket.send", "bytes": payload})
                continue
            try:
                text = payload.decode("utf-8") if kind == wire.TEXT else payload[2:].decode("utf-8")
            except UnicodeDecodeError:
                raise BadAnswer("text that is not UTF-8") from None
            if kind == wire.TEXT:
                out.append({"type": "websocket.send", "text": text})
                continue
            code = struct.unpack(">H", payload[:2])[0] if len(payload) >= 2 else 1000
            ok = code in _CLOSE_OK or 3000 <= code <= 4999
            out.append({"type": "websocket.close", "code": code if ok else 1011,
                        "reason": text if ok and len(text.encode()) <= 123 else ""})
            self.buf.clear()                             # nothing after a close
            break
        return out


# --- the machine ---------------------------------------------------------------------------

def _hub(scope):
    app = scope.get("app")
    return getattr(getattr(app, "state", None), "hub", None)


def _identity(scope) -> str:
    state = scope.get("state") or {}
    if state.get("scope") != SCOPE_FULL or not state.get("identity") or reserved_identity(state["identity"]):
        raise Refusal(403, "forbidden", "forbidden")
    return state["identity"]


async def resolve(hub, name: str):
    """The machine's ``Online`` entry, or ``Refusal`` (unknown, offline, update needed)."""
    if hub is None:
        raise Refusal(404, "unknown", "no such machine")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise Refusal(404, "unknown", "no such machine")
    try:
        listed = await asyncio.to_thread(hub.store.get, name)
    except (OSError, StoreError):
        raise Refusal(503, "unavailable", "the hub cannot read its machine list") from None
    if listed is None:
        raise Refusal(404, "unknown", "no such machine")
    on = hub.registry.get(name)
    if on is None or not hmac.compare_digest(on.key, listed.key):
        raise Refusal(503, "offline", "the machine is offline", last_seen=listed.last_seen)
    if not same_minor(hub.registry.version, on.version):
        raise Refusal(409, "update-needed", "update needed: the machine and the hub run different versions",
                      version=on.version, hub_version=hub.registry.version)
    return on


async def _open(on, header: dict) -> Stream:
    try:
        async with asyncio.timeout(HEAD_TIMEOUT):        # a link whose peer stopped reading holds the OPEN
            return await on.link.open(header)
    except TimeoutError:
        raise Refusal(504, "no-answer", "the machine did not answer in time") from None
    except StreamReset as e:
        if e.code == R_REFUSED:
            raise Refusal(503, "busy", "the machine's link is busy; try again") from None
        raise Refusal(503, "offline", "the machine is offline") from None
    except ValueError:
        raise Refusal(400, "bad-request", "this request cannot be passed to a machine") from None


async def read_head(s: Stream) -> tuple[bytes, bytes]:
    """(the head's JSON bytes, what followed it); ``BadAnswer``, ``StreamReset``."""
    buf = bytearray()
    while True:
        if len(buf) >= 4:
            n = struct.unpack(">I", buf[:4])[0]
            if n > wire.MAX_HEAD:
                raise BadAnswer("its head is too large")
            if len(buf) >= 4 + n:
                return bytes(buf[4:4 + n]), bytes(buf[4 + n:])
        chunk = await s.recv()
        if chunk is None:
            raise BadAnswer("it ended before its head")
        buf += chunk


def _gone(e: StreamReset) -> Refusal:
    if e.code == R_LINK:
        return Refusal(503, "offline", "the machine went offline")
    return Refusal(502, "ended", "the machine ended the request")


async def _refuse_http(send, r: Refusal) -> None:
    data = r.body()
    await send({"type": "http.response.start", "status": r.status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(data)).encode()),
        (STATE_HEADER, r.state.encode()), (b"cache-control", b"no-store"), *HUB_HEADERS]})
    await send({"type": "http.response.body", "body": data})


async def _head_or_refusal(s: Stream, name: str, *, ws: bool):
    """((status, headers, subprotocol), rest) of the member's head, or a ``Refusal`` (the stream reset)."""
    try:
        async with asyncio.timeout(HEAD_TIMEOUT):
            data, rest = await read_head(s)
        return parse_head(data, ws=ws), rest
    except TimeoutError:
        s.reset(R_CANCEL, "no answer in time")
        return Refusal(504, "no-answer", "the machine did not answer in time"), b""
    except BadAnswer as e:
        log.warning("hub: %s answered what is not passed on: %s", name, e)
        s.reset(R_REFUSED, "bad answer")
        return Refusal(502, "bad-answer", "the machine's answer was refused"), b""
    except StreamReset as e:
        return _gone(e), b""


# --- HTTP ------------------------------------------------------------------------------------

async def _request_body(s: Stream, receive) -> None:
    """The browser's body down the stream (within its allowance), then END; afterwards wait for the
    browser to leave, and reset the stream when it does before the answer is through."""
    try:
        more = True
        while more:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                s.reset(R_CANCEL, "the browser left")
                return
            body = msg.get("body") or b""
            if body:
                await s.send(body)
            more = bool(msg.get("more_body", False))
        await s.end()
        while (await receive())["type"] != "http.disconnect":
            pass
        s.reset(R_CANCEL, "the browser left")
    except StreamReset:
        return


async def http_endpoint(scope, receive, send) -> None:
    name, inner = machine_path(scope["path"]) or ("", "/")
    method = str(scope.get("method") or "").upper()
    try:
        identity = _identity(scope)
        on = await resolve(_hub(scope), name)
        judge_route(method, inner)
        s = await _open(on, open_header("http", scope, inner, identity))
    except Refusal as r:
        await _refuse_http(send, r)
        return
    up = asyncio.ensure_future(_request_body(s, receive))
    try:
        got, rest = await _head_or_refusal(s, name, ws=False)
        if method not in ("GET", "HEAD") and inner.startswith("/api/decisions"):
            scope["app"].state.collector.changed(name)   # answered there: the hub's list of it is old
        if isinstance(got, Refusal):
            await _refuse_http(send, got)
            return
        status, raw, _ = got
        try:
            headers = filter_response(status, raw, inner=inner)
        except BadAnswer as e:
            log.warning("hub: %s answered %s %s with what is not passed on: %s", name, method, inner, e)
            s.reset(R_REFUSED, "bad answer")
            await _refuse_http(send, Refusal(502, "bad-answer", "the machine's answer was refused"))
            return
        length = next((int(v) for k, v in headers if k == b"content-length"), None)
        bodyless = method == "HEAD" or status in (204, 304)
        cap = None if inner in NOT_JSON else MAX_JSON_BODY
        await send({"type": "http.response.start", "status": status, "headers": headers})
        sent = 0
        while True:
            chunk, rest = (rest, b"") if rest else (await s.recv(), b"")
            if chunk is None:
                break
            sent += len(chunk)
            if bodyless or (length is not None and sent > length) or (cap is not None and sent > cap):
                log.warning("hub: %s sent more than its answer to %s %s may carry; cut", name, method, inner)
                s.reset(R_REFUSED, "answer too long")
                if bodyless:
                    break                                # the head is complete as it is
                return                                   # cut: the browser sees a failed request
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        if length is not None and not bodyless and sent != length:
            return                                       # ended short: cut
        await send({"type": "http.response.body", "body": b"", "more_body": False})
    except StreamReset:
        return                                           # the browser left, the machine reset or went away
    except OSError:
        return                                           # the browser is gone
    finally:
        up.cancel()
        if not s.done:
            s.reset(R_CANCEL, "the browser's side ended")


# --- websockets ------------------------------------------------------------------------------

async def _refuse_ws(send, r: Refusal) -> None:
    await send({"type": "websocket.accept"})
    await send({"type": "websocket.close", "code": 4000 + r.status, "reason": r.state})


async def _ws_up(s: Stream, receive) -> dict | None:
    """The browser's messages down the stream; the close to send the browser, if any."""
    try:
        while True:
            msg = await receive()
            if msg["type"] == "websocket.disconnect":
                s.reset(R_CANCEL, "the browser left")
                return None
            if msg["type"] != "websocket.receive":
                continue
            if msg.get("bytes") is not None:
                kind, data = wire.BINARY, bytes(msg["bytes"])
            else:
                kind, data = wire.TEXT, (msg.get("text") or "").encode("utf-8")
            if len(data) > wire.MAX_MESSAGE:
                s.reset(R_CANCEL, "message too large")
                return {"type": "websocket.close", "code": 1009, "reason": "message too large"}
            await s.send(wire._MSG.pack(kind, len(data)) + data)
    except StreamReset as e:
        return _ws_gone(e)


def _ws_gone(e: StreamReset) -> dict:
    if e.code == R_LINK:
        return {"type": "websocket.close", "code": 1001, "reason": "the machine went offline"}
    return {"type": "websocket.close", "code": 1011, "reason": "the machine ended the stream"}


async def _ws_down(s: Stream, send, rest: bytes, name: str) -> dict | None:
    """The member's messages up to the browser; the close to send the browser, if any."""
    reader = MessageReader()
    try:
        chunk: bytes | None = rest
        while True:
            if chunk:
                for msg in reader.feed(chunk):
                    if msg["type"] == "websocket.close":
                        return msg
                    await send(msg)
            chunk = await s.recv()
            if chunk is None:
                return {"type": "websocket.close", "code": 1011, "reason": "the machine ended the stream"}
    except BadAnswer as e:
        log.warning("hub: %s sent a websocket message that is not passed on: %s", name, e)
        s.reset(R_REFUSED, "bad message")
        return {"type": "websocket.close", "code": 1011, "reason": "the machine's message was refused"}
    except StreamReset as e:
        return _ws_gone(e)


async def ws_endpoint(scope, receive, send) -> None:
    name, inner = machine_path(scope["path"]) or ("", "/")
    if (await receive())["type"] != "websocket.connect":
        return
    try:
        identity = _identity(scope)
        on = await resolve(_hub(scope), name)
        judge_route("WS", inner)
        s = await _open(on, open_header("ws", scope, inner, identity))
    except Refusal as r:
        await _refuse_ws(send, r)
        return
    tasks: list[asyncio.Task] = []
    try:
        got, rest = await _head_or_refusal(s, name, ws=True)
        if isinstance(got, Refusal) or got[0] != 101:
            if not isinstance(got, Refusal) and got[0] != 403:
                log.warning("hub: %s answered a websocket with status %s", name, got[0])
            s.reset(R_CANCEL, "refused")
            await send({"type": "websocket.close", "code": 1008})    # before accept: the browser sees 403
            return
        await send({"type": "websocket.accept"})                    # no subprotocol, no header of the member's
        tasks = [asyncio.ensure_future(_ws_up(s, receive)), asyncio.ensure_future(_ws_down(s, send, rest, name))]
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        ended = [t for t in tasks if t.done()]           # the browser's side first: its reason resets the stream
        for t in tasks:
            t.cancel()
        await asyncio.wait(tasks)
        if tasks[0] in ended and not tasks[0].cancelled() and tasks[0].exception() is None and tasks[0].result() is None:
            return                                       # the browser left: nothing to send it
        close = next((t.result() for t in ended if not t.cancelled() and t.exception() is None
                      and t.result() is not None), None)
        if close is not None:
            s.reset(R_CANCEL, "closed")
            await send(close)
    except (OSError, RuntimeError):
        return                                                       # the browser is gone
    finally:
        for t in tasks:
            t.cancel()
        if not s.done:
            s.reset(R_CANCEL, "the browser's side ended")


class _Asgi:
    """A plain ASGI endpoint for a Starlette route (a function would be wrapped as a request handler)."""

    def __init__(self, fn) -> None:
        self.fn = fn

    async def __call__(self, scope, receive, send) -> None:
        await self.fn(scope, receive, send)


def install(router) -> None:
    """Add the two routes to ``router`` (a hub's, before the pages' catch-all)."""
    router.routes.append(Route(HTTP_PATH, _Asgi(http_endpoint), methods=METHODS, include_in_schema=False))
    router.routes.append(WebSocketRoute(WS_PATH, _Asgi(ws_endpoint)))


# --- the machine list ------------------------------------------------------------------------

api = APIRouter()


@api.get("/api/machines", include_in_schema=False)
async def machines(request: Request):
    """The SPA's picker: this instance first, then each machine of a hub. ``hub`` says whether this
    instance is one; ``base`` is where a machine's addresses start ("" for this instance)."""
    if getattr(request.state, "scope", None) != SCOPE_FULL:
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    hub = getattr(request.app.state, "hub", None)
    me = {"name": config.instance_name(), "self": True, "base": "", "online": True, "last_seen": None,
          "version": __version__, "update_needed": False}
    if hub is None:
        return {"hub": False, "machines": [me]}
    try:
        listed = await asyncio.to_thread(hub.store.machines)
    except (OSError, StoreError):
        return JSONResponse({"detail": "the hub cannot read its machine list"}, status_code=503)
    rows = [me]
    for m in sorted(listed, key=lambda m: m.name):
        on = hub.registry.get(m.name)
        online = on is not None and hmac.compare_digest(on.key, m.key)
        version = on.version if online else m.version
        rows.append({"name": m.name, "self": False, "base": f"/m/{m.name}", "online": online,
                     "last_seen": m.last_seen, "version": version,
                     "update_needed": version is not None and not same_minor(hub.registry.version, version)})
    return {"hub": True, "machines": rows}
