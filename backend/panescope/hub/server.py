"""The hub side: the join and link routes, and the hub as the app holds it.

On an instance with ``[hub] enabled`` (off by default) the app keeps a ``Hub`` on
``app.state.hub``: the store (``store.py``: its key, the machine list, the invites) and the registry
of open links (``registry.py``). Without the role ``app.state.hub`` is None and both routes answer
404 (the gate refuses them first anyway: they are open only on a hub, ``security.open_route``).

``POST /hub/join`` takes ``{"code", "key", "version"}``: the invite's one-time code, the member's
new raw public key (base64url) and its version. It answers 404 while no invite is open; it reads
at most ``MAX_JOIN_BODY`` bytes within ``JOIN_TIMEOUT`` seconds; a wrong, used or expired code gets
one answer, 403 ``invite refused``; there is no lockout. On success it answers the machine's name
(the hub named it in the invite), the hub's raw public key (the member checks it against the
fingerprint in the invite and stores it) and the hub's version.

``/hub/link`` (websocket): the member's link. After the two-sided handshake (``handshake.py``; a key
the list does not hold is refused, so a removed machine's old key is refused) the hub keeps the
``Link`` in the registry until it closes. Its messages are capped before the handshake
(``wscap``; a websocket whose scope lacks the cap's mark is refused before accept) and again by the
handshake and the frames themselves.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from .. import __version__, config, wscap
from ..security import HUB_JOIN as JOIN_PATH, HUB_LINK as LINK_PATH  # one source for the gate and the routes
from . import handshake as hs
from . import invite as inv
from .handshake import HandshakeError, hub_handshake
from .link import Link
from .registry import Gone, Registry
from .store import Conflict, HubStore, InviteRefused, StoreError
from .transport import CLOSE_POLICY, CLOSE_PROTOCOL, StarletteTransport

log = logging.getLogger("panescope.hub")
audit_log = logging.getLogger("panescope.audit")

MAX_JOIN_BODY = 4096
JOIN_TIMEOUT = 10.0
_VERSION = re.compile(r"[0-9A-Za-z.+\-]{1,64}")


@dataclass
class Hub:
    store: HubStore
    registry: Registry


def enabled() -> bool:
    return config.value("hub.enabled") is True


def store_from_config() -> HubStore:
    return HubStore(Path(config.state_dir()) / "hub")


def from_config() -> Hub | None:
    """The app's hub, or None without the role."""
    if not enabled():
        return None
    store = store_from_config()
    return Hub(store, Registry(store, __version__))


def ca_pin() -> str | None:
    """The fingerprint of the instance CA's certificate when the hub serves its own TLS certificate
    from it (standalone, ``[tls] cert`` unset); else None (the member then uses the system's trust)."""
    if config.auth_mode() != "standalone" or config.value("tls.cert"):
        return None
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import Encoding
    try:
        ca = x509.load_pem_x509_certificate((config.ca_dir() / "ca.crt").read_bytes())
    except (OSError, ValueError):
        return None
    return hs.fingerprint(ca.public_bytes(Encoding.DER))


def new_invite(store: HubStore, name: str) -> tuple[str, int]:
    """(the invite string for ``name``, when it expires); ``ValueError`` for a name, origin or
    store the hub cannot use."""
    origin = config.value("server.origin") or ""
    hub_key = hs.fingerprint(store.public_key())
    pin = ca_pin()
    inv.check(inv.Invite(origin, "x" * 43, hub_key, pin))     # the origin first, before a code is spent
    code = store.invite(name, hub_name=config.instance_name())
    expires = next(i["expires"] for i in store.invites() if i["name"] == name)
    return inv.encode(inv.Invite(origin, code, hub_key, pin)), expires


# --- the routes ----------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(app):
    hub: Hub | None = getattr(app.state, "hub", None)
    tasks = [] if hub is None else [asyncio.ensure_future(hub.registry.watch()),
                                    asyncio.ensure_future(app.state.collector.run())]
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if hub is not None:
            if app.state.collector.pushes is not None:
                await app.state.collector.pushes.stop()
            await hub.registry.close_all()


api = APIRouter(lifespan=_lifespan)


def _hub(conn) -> Hub | None:
    return getattr(conn.app.state, "hub", None)


def _no(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


def _parse_join(body: bytes) -> tuple[str, bytes, str]:
    try:
        req = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("not JSON") from None
    if not isinstance(req, dict) or set(req) != {"code", "key", "version"}:
        raise ValueError("expected code, key and version")
    code, version = req["code"], req["version"]
    if not isinstance(code, str) or not 0 < len(code) <= 256:
        raise ValueError("bad code")
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ValueError("bad version")
    try:
        key = hs.b64d(req["key"], 32)
    except HandshakeError:
        raise ValueError("bad key") from None
    return code, key, version


@api.post(JOIN_PATH, include_in_schema=False)
async def join(request: Request):
    hub = _hub(request)
    if hub is None or not await asyncio.to_thread(hub.store.invites_open):
        return _no(404, "not found")
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or int(length) > MAX_JOIN_BODY):
        return _no(413, "request too large")
    body = bytearray()
    try:
        async with asyncio.timeout(JOIN_TIMEOUT):
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_JOIN_BODY:
                    return _no(413, "request too large")
    except TimeoutError:
        return _no(408, "request too slow")
    except ClientDisconnect:
        return _no(400, "request not finished")
    try:
        code, key, version = _parse_join(bytes(body))
    except ValueError as e:
        return _no(400, str(e))
    try:
        machine = await asyncio.to_thread(hub.store.join, code, key, version)
    except InviteRefused:
        log.warning("hub: a join with a code no open invite matches")
        return _no(403, "invite refused")
    except Conflict as e:
        return _no(409, str(e))
    except (StoreError, OSError) as e:
        log.error("hub: a join failed: %s", e)
        return _no(503, "the hub cannot use its machine list")
    audit_log.info("%s hub-join %s", request.state.identity,
                   json.dumps({"machine": machine.name, "version": version}, sort_keys=True))
    hub_key = await asyncio.to_thread(hub.store.public_key)
    return {"name": machine.name, "hub_key": hs.b64e(hub_key), "version": __version__}


@api.websocket(LINK_PATH)
async def link(ws: WebSocket):
    hub = _hub(ws)
    if hub is None:
        await ws.close(code=CLOSE_POLICY)      # before accept: the client sees 403
        return
    if not wscap.in_force(ws.scope):
        log.error("hub: a link refused: the server runs without panescope's websocket message cap "
                  "(start it with `panescope serve`)")
        await ws.close(code=CLOSE_POLICY)
        return
    await ws.accept()
    t = StarletteTransport(ws)
    who = (ws.client.host if ws.client else "?")
    try:
        key = await asyncio.to_thread(hub.store.key)
        peer = await hub_handshake(t, key=key, version=__version__, lookup=hub.store.by_key)
    except HandshakeError as e:
        log.warning("hub: link from %s refused: %s", who, e)
        await t.close(CLOSE_PROTOCOL if e.code == "protocol" else CLOSE_POLICY, e.code)
        return
    except (StoreError, OSError) as e:
        log.error("hub: the hub key cannot be used: %s", e)
        await t.close(1011, "hub error")
        return
    machine = peer.record
    lk = Link(t, odd=True)                   # on_open=None: a member opens nothing on the hub
    try:
        await hub.registry.attach(machine, peer.version, lk)
    except Gone:
        return
    try:
        await lk.run()
    finally:
        await hub.registry.detach(machine.name, lk)
