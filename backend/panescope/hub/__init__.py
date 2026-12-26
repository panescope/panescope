"""The link between a hub and its members, and the hub's side of it.

The hub's side (``[hub] enabled``): ``store`` (its key, the machine list, the invites on disk),
``invite`` (the one string a member's join takes), ``registry`` (the open link per machine, removal)
``server`` (the join and link routes), ``passthrough`` (a machine's API and sockets under
``/m/<name>/``, and the machine list), ``collector`` (the summaries and open decisions of all
machines; ``answers`` checks what they send) and ``pushes`` (one phone push for a machine in trouble,
through ``ntfy``, and the mutes per machine). The library below has no routes.

A member opens one websocket to the hub and keeps it open. Over it:

1. ``handshake``: each side signs the other's fresh challenge with its stored Ed25519 key
   (``member_handshake`` / ``hub_handshake``); a key the hub does not hold is refused.
2. ``link``: numbered streams (``Link``, ``Stream``), each with its own send allowance, so a
   large download cannot stall a terminal. The hub opens streams; the member answers on them.
3. ``frames``: the wire format and its checks.
4. ``transport``: the adapters for a Starlette websocket (hub) and a ``websockets`` client
   connection (member), and an in-memory pair.

Use, on the hub's websocket route (after ``await ws.accept()``)::

    t = StarletteTransport(ws)
    try:
        peer = await hub_handshake(t, key=hub_key, version=__version__, lookup=machines.by_key)
    except HandshakeError as e:
        await t.close(CLOSE_PROTOCOL if e.code == "protocol" else CLOSE_POLICY, e.code)
        return
    link = Link(t, odd=True)                  # on_open=None: the member opens nothing here
    ...                                       # keep `link` where removal can find it
    await link.run()                          # until it closes; link.close() from anywhere ends it

    # per browser request, elsewhere:
    async with await link.open({"kind": "http", ...}) as s:
        await s.send(body); await s.end()
        async for chunk in s: ...

and on the member (``websockets.asyncio.client.connect(url, max_size=MAX_FRAME, ...)``)::

    t = WebsocketsTransport(conn)
    hub = await member_handshake(t, key=my_key, hub_key=stored_hub_key, version=__version__)
    await Link(t, odd=False, on_open=serve).run()     # serve(stream) answers one stream
"""
from .frames import MAX_FRAME, ProtocolError, R_CANCEL, R_ERROR, R_LINK, R_REFUSED
from .handshake import HandshakeError, Peer, hub_handshake, member_handshake
from .link import Link, Stream, StreamReset
from .transport import (CLOSE_GONE, CLOSE_NORMAL, CLOSE_POLICY, CLOSE_PROTOCOL, StarletteTransport,
                        Transport, TransportClosed, WebsocketsTransport, memory_pair)

__all__ = [
    "MAX_FRAME", "ProtocolError", "R_CANCEL", "R_ERROR", "R_LINK", "R_REFUSED",
    "HandshakeError", "Peer", "hub_handshake", "member_handshake",
    "Link", "Stream", "StreamReset",
    "CLOSE_GONE", "CLOSE_NORMAL", "CLOSE_POLICY", "CLOSE_PROTOCOL", "StarletteTransport",
    "Transport", "TransportClosed", "WebsocketsTransport", "memory_pair",
]
