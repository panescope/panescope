"""Reverse proxy ``/code/…`` → the VS Code server's unix socket (D77).

A raw ASGI app mounted at ``/code``. The D8 middleware has already checked the secret
(and the Origin for websockets) before anything reaches it. Here we:

* forward method, path, query and body unchanged (``raw_path``; the server runs with
  ``--server-base-path /code``), keeping ``Host`` so VS Code builds its URLs for
  the public address (``panescope.example.org``);
* drop the gate's headers (``X-Panescope-Secret`` and its old name, ``X-Auth-*``) and hop-by-hop headers;
* no connection token (D76 as amended): VS Code's browser code must know the token for
  its own protocol handshake, so it would add nothing behind the gate; access to the
  server is the socket's file permissions;
* add ``Content-Security-Policy: upgrade-insecure-requests`` to HTML: serve-web
  hardcodes ``http://`` in one URL template (web-extension resources);
* start the server on demand (D79): a navigation gets a self-reloading "Starting" page,
  anything else 503.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from urllib.parse import parse_qsl

import httpx
from starlette.types import Receive, Scope, Send
from websockets.asyncio.client import unix_connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from ..security import auth_from_scope
from .manager import CodeManager, audit

log = logging.getLogger("panescope.code")
# httpx logs every request at INFO; the editor makes hundreds per page load.
logging.getLogger("httpx").setLevel(logging.WARNING)

HOP = {b"connection", b"keep-alive", b"proxy-authenticate", b"proxy-authorization", b"te", b"trailer",
       b"trailers", b"transfer-encoding", b"upgrade"}
# x-panel-secret: the header's name in versions before 0.1, which a proxy set up for them may still send beside
# the new one; VS Code sees neither.
GATE = {b"x-panescope-secret", b"x-panel-secret", b"x-auth-email", b"x-auth-cert-subject"}
# Headers the websockets client sets itself for the upstream handshake.
WS_OWN = {b"host", b"sec-websocket-key", b"sec-websocket-version", b"sec-websocket-extensions",
          b"sec-websocket-protocol", b"content-length"}

STARTING_HTML = b"""<!doctype html><html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="2"><title>Starting VS Code</title>
<style>body{font:15px system-ui,sans-serif;background:#1e1e1e;color:#ccc;display:flex;
align-items:center;justify-content:center;height:100vh;margin:0}</style></head>
<body><p>Starting VS Code&hellip;</p></body></html>"""

DISABLED_TEXT = b"VS Code is off in panescope.toml ([vscode] enabled = false)\n"


def _header(scope: Scope, name: bytes) -> str:
    for k, v in scope.get("headers", []):
        if k == name:
            return v.decode("latin-1")
    return ""


def _target(scope: Scope) -> str:
    path = scope.get("raw_path") or scope["path"].encode()
    qs = scope.get("query_string", b"").decode("latin-1")
    return path.decode("latin-1") + (f"?{qs}" if qs else "")


def _upstream_headers(scope: Scope, drop: set[bytes]) -> list[tuple[str, str]]:
    return [(k.decode("latin-1"), v.decode("latin-1")) for k, v in scope.get("headers", [])
            if k not in HOP and k not in GATE and k not in drop]


class CodeProxy:
    def __init__(self, manager: CodeManager) -> None:
        self.mgr = manager
        self._client: httpx.AsyncClient | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=httpx.AsyncHTTPTransport(uds=self.mgr.cfg.socket_path),
                timeout=httpx.Timeout(30.0, read=None), follow_redirects=False)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.mgr.cfg.enabled:
            # Disabled: refuse before the socket or the unit, which may be another instance's on this machine.
            await self._disabled(scope, receive, send)
            return
        if scope["type"] == "http":
            await self._handle_http(scope, receive, send)
        elif scope["type"] == "websocket":
            await self._handle_ws(scope, receive, send)

    async def _disabled(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            if (await receive())["type"] == "websocket.connect":
                await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            return
        body = DISABLED_TEXT
        await send({"type": "http.response.start", "status": 404, "headers": [
            (b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    # ── HTTP ─────────────────────────────────────────────────────────────────
    async def _not_running(self, scope: Scope, send: Send) -> None:
        self.mgr.ensure_started(auth_from_scope(scope)[0])
        navigation = scope.get("method") == "GET" and "text/html" in _header(scope, b"accept")
        if navigation:
            body, status, ctype = STARTING_HTML, 200, b"text/html; charset=utf-8"
        else:
            body, status, ctype = b"VS Code is starting", 503, b"text/plain"
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", ctype), (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"), (b"retry-after", b"2")]})
        await send({"type": "http.response.body", "body": body})

    async def _handle_http(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.mgr.running():
            await self._not_running(scope, send)
            return
        self.mgr.touch()
        has_body = _header(scope, b"content-length").strip() not in ("", "0") or bool(
            _header(scope, b"transfer-encoding"))

        async def body():
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    return
                if msg.get("body"):
                    yield msg["body"]
                if not msg.get("more_body"):
                    return

        client = self._http()
        req = client.build_request(
            scope["method"], "http://panescope-code" + _target(scope),
            headers=_upstream_headers(scope, drop={b"content-length"} if not has_body else set()),
            content=body() if has_body else None)
        try:
            resp = await client.send(req, stream=True)
        except (httpx.ConnectError, FileNotFoundError, ConnectionRefusedError):
            await self._not_running(scope, send)
            return
        try:
            headers = [(k, v) for k, v in resp.headers.raw if k.lower() not in HOP]
            ctype = resp.headers.get("content-type", "")
            if ctype.startswith("text/html"):
                headers.append((b"content-security-policy", b"upgrade-insecure-requests"))
                if scope["method"] == "GET" and resp.status_code == 200 and scope["path"] in ("/code", "/code/"):
                    self._audit_open(scope)
            await send({"type": "http.response.start", "status": resp.status_code, "headers": headers})
            async for chunk in resp.aiter_raw():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        finally:
            await resp.aclose()

    def _audit_open(self, scope: Scope) -> None:
        identity, via = auth_from_scope(scope)
        q = dict(parse_qsl(scope.get("query_string", b"").decode("latin-1")))
        folder = q.get("folder") or q.get("workspace") or ""
        self.mgr.note_open(folder)
        audit(identity, "code.open", folder=folder, via=via)

    # ── websockets ───────────────────────────────────────────────────────────
    async def _handle_ws(self, scope: Scope, receive: Receive, send: Send) -> None:
        msg = await receive()
        if msg["type"] != "websocket.connect":
            return
        if not self.mgr.running():
            self.mgr.ensure_started(auth_from_scope(scope)[0])
            await send({"type": "websocket.close", "code": 1013})
            return
        uri = "ws://" + (_header(scope, b"host") or "panescope-code") + _target(scope)
        try:
            upstream = await unix_connect(
                self.mgr.cfg.socket_path, uri,
                additional_headers=_upstream_headers(scope, drop=WS_OWN),
                subprotocols=scope.get("subprotocols") or None,
                max_size=None, ping_interval=None, open_timeout=15, user_agent_header=None,
                compression=None)
        except (OSError, InvalidStatus, asyncio.TimeoutError) as e:
            log.warning("code ws upstream failed: %r", e)
            await send({"type": "websocket.close", "code": 1011})
            return

        cid = self.mgr.ws_opened(auth_from_scope(scope)[0])
        try:
            await send({"type": "websocket.accept", "subprotocol": upstream.subprotocol})
            await self._pump(upstream, receive, send)
        finally:
            self.mgr.ws_closed(cid)
            with contextlib.suppress(Exception):
                await upstream.close()

    async def _pump(self, upstream, receive: Receive, send: Send) -> None:
        async def to_upstream():
            while True:
                m = await receive()
                if m["type"] == "websocket.disconnect":
                    return
                if m["type"] == "websocket.receive":
                    data = m.get("bytes")
                    await upstream.send(data if data is not None else m.get("text", ""))
                    self.mgr.touch()

        async def to_client():
            try:
                async for data in upstream:
                    if isinstance(data, bytes):
                        await send({"type": "websocket.send", "bytes": data})
                    else:
                        await send({"type": "websocket.send", "text": data})
            except ConnectionClosed:
                pass
            code = upstream.close_code or 1000
            with contextlib.suppress(Exception):
                await send({"type": "websocket.close", "code": code if code not in (1005, 1006) else 1011})

        tasks = [asyncio.create_task(to_upstream()), asyncio.create_task(to_client())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
