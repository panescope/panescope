"""A smaller websocket message cap for the paths that need one, set before the first frame is read.

``serve`` runs uvicorn with a large ``ws_max_size`` (VS Code's messages are big), and uvicorn applies
it to every websocket alike. The hub's link route is open before its handshake, so a stranger could
make the server buffer a message of that size per connection. The protocol classes here give a path
in ``CAPS`` its own cap: the websockets (sans-I/O) protocol reads the request line of the upgrade
(handed to ``data_received`` in one piece by uvicorn's HTTP protocols, which pass on nothing sent
behind it) and lowers the parser's limit before any frame is parsed; wsproto lowers its message
buffer's limit when the request is handled, before any message event. A frame whose header says it
is larger is refused at the header (close 1009), so its body is never buffered. The path is computed
as uvicorn computes ``scope["path"]`` (``root_path`` + the percent-decoded target), and once the
scope exists each class checks it again: a capped path without its cap closes the connection (fail
closed). A request line that cannot be read gets the smallest cap. With its cap in force each class
marks the scope (``MARK``), and the link route refuses a websocket without the mark (``in_force``), so a
server started without these classes cannot take a link.

A machine's sockets on a hub (``/m/<name>/ws/…``, ``MACHINE_WS``) get the cap a member puts on a
message from its hub (``member/serve.py``'s ``MAX_MESSAGE``), so a browser's message the member would
refuse is never buffered whole; they carry no mark requirement (the pass-through checks the size too).

``tls.py`` builds its websocket classes on these; ``serve`` passes ``ws_class()`` in proxy mode on a
hub (without the role, proxy mode keeps uvicorn's own class). They
depend on uvicorn internals (``self.conn``, ``self.buffer``, ``self.root_path``, ``self.scope``);
``tests/test_hub_routes.py`` runs a real server with each.
"""
from __future__ import annotations

from urllib.parse import unquote

from .hub.frames import MAX_FRAME

import re

from .member.serve import MAX_MESSAGE
from .security import HUB_LINK as LINK_PATH  # one source for the gate, the route and the cap
CAPS = {LINK_PATH: MAX_FRAME}
# A machine's sockets on a hub (``/m/<name>/ws/…``): a browser's message is passed down the link,
# and a member takes none larger than ``MAX_MESSAGE``; the server never buffers a larger one.
MACHINE_WS = re.compile(r"/m/[^/]+/ws/.*", re.S)
SMALLEST = min(CAPS.values())


def cap_of(path: str) -> int | None:
    """The cap for a decoded websocket path, or None for the server's own."""
    if path in CAPS:
        return CAPS[path]
    return MAX_MESSAGE if MACHINE_WS.fullmatch(path) else None
# Set in the scope's extensions by the classes here, on a capped path once its cap is in force. A route
# in ``CAPS`` refuses a websocket without it (``in_force``): a server started without these classes
# (plain ``uvicorn panescope.main:app``) would buffer a whole message of its own size.
MARK = "panescope.ws_cap"


def in_force(scope) -> bool:
    """Whether this websocket's message cap is the one ``CAPS`` gives its path."""
    want = CAPS.get(scope.get("path", ""))
    ext = scope.get("extensions")
    return want is not None and isinstance(ext, dict) and ext.get(MARK) == want


def _mark(proto, cap: int) -> None:
    scope = proto.scope
    ext = scope.get("extensions")
    if not isinstance(ext, dict):
        ext = scope["extensions"] = {}
    ext[MARK] = cap


def cap_for(first: bytes, root_path: str = "") -> int | None:
    """The cap for the upgrade request whose bytes start ``first``, or None for the server's own."""
    line = bytes(first).split(b"\r\n", 1)[0]
    parts = line.split(b" ")
    if len(parts) != 3 or not parts[1]:
        return SMALLEST
    try:
        target = parts[1].decode("ascii")
    except UnicodeDecodeError:
        return SMALLEST
    return cap_of(root_path + unquote(target.partition("?")[0]))


def _scope_path(proto) -> str | None:
    scope = getattr(proto, "scope", None)
    return scope.get("path") if isinstance(scope, dict) else None


CAPPED_SANSIO = CAPPED_WSPROTO = None
try:
    from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
except ImportError:  # pragma: no cover
    WebSocketsSansIOProtocol = None
else:
    class CappedSansIOProtocol(WebSocketsSansIOProtocol):  # type: ignore[misc, valid-type]
        _cap_decided = False

        def data_received(self, data: bytes) -> None:
            if not self._cap_decided:
                self._cap_decided = True
                cap = cap_for(data, self.root_path)
                if cap is not None:
                    self.conn.max_message_size = cap
            super().data_received(data)

        def handle_connect(self, event) -> None:
            super().handle_connect(event)
            want = cap_of(_scope_path(self) or "")
            if want is not None and self.conn.max_message_size != want:  # pragma: no cover - belt and braces
                self.transport.close()
            elif want is not None:
                _mark(self, want)

    CAPPED_SANSIO = CappedSansIOProtocol

try:
    from uvicorn.protocols.websockets.wsproto_impl import WSProtocol
except ImportError:  # pragma: no cover
    WSProtocol = None
else:
    class CappedWSProtocol(WSProtocol):  # type: ignore[misc, valid-type]
        def handle_connect(self, event) -> None:
            super().handle_connect(event)
            want = cap_of(_scope_path(self) or "")
            if want is not None:
                self.buffer.max_length = want
                _mark(self, want)

    CAPPED_WSPROTO = CappedWSProtocol


def ws_class():
    """The websocket protocol class ``serve`` passes to uvicorn, picked as its ``auto`` would."""
    cls = CAPPED_SANSIO or CAPPED_WSPROTO
    if cls is None:
        raise RuntimeError("no websocket library: install uvicorn[standard]")
    return cls
