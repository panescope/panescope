"""The client certificate in the ASGI scope (P39).

uvicorn terminates TLS but never tells the app who the peer is: none of its protocols
(``h11_impl``, ``httptools_impl``, ``websockets_sansio_impl``, ``wsproto_impl``) adds the
ASGI TLS extension. The subclasses here do. Each one, once its ``connection_made`` has run
(after the handshake, so the peer certificate is known), reads the transport's
``ssl_object`` once and wraps ``self.app`` for that connection so every scope it hands the
app carries ``scope["extensions"]["tls"]``:

``client_cert_chain``  list of PEM strings, leaf first (``[]`` without a certificate)
``client_cert_name``   the leaf subject, RFC 4514, or ``None``
``client_cert_error``  ``None``, or why the certificate could not be read (fail closed:
                       the chain is then ``[]`` and the name ``None``)
``tls_version``        ``0x0303`` / ``0x0304`` (or ``None`` if unknown)
``server_cert``, ``cipher_suite``  ``None`` (allowed by the spec; nothing uses them)

A plain-TCP connection gets no ``tls`` key at all, which is how the middleware tells TLS
from not-TLS (P38 b). A certificate OpenSSL rejects never gets this far: the handshake fails
and the app is never called. A websocket upgraded from HTTP is handed the same transport,
so the websocket subclasses compute the extension themselves. uvicorn's deprecated legacy
``ws="websockets"`` protocol has no subclass: run by hand with it, scopes carry no ``tls`` key
and are refused like plain TCP (fails closed). The HTTP protocols create
``config.ws_protocol_class``, so ``serve`` passes these classes as both ``http=`` and ``ws=``.

These depend on uvicorn internals (``self.app``, ``self.transport``); ``pyproject.toml``
bounds uvicorn and ``tests/test_tls_scope.py`` runs a real TLS server per protocol pair.
"""
from __future__ import annotations

import ssl
from typing import Any

from uvicorn.protocols.http.h11_impl import H11Protocol

_TLS_VERSIONS = {"TLSv1.2": 0x0303, "TLSv1.3": 0x0304}


def _subject(der: bytes) -> str:
    from cryptography import x509
    return x509.load_der_x509_certificate(der).subject.rfc4514_string()


def tls_info(ssl_object: Any) -> dict:
    """The ASGI ``tls`` extension for one connection. Never raises."""
    info: dict = {"server_cert": None, "client_cert_chain": [], "client_cert_name": None,
                  "client_cert_error": None, "tls_version": None, "cipher_suite": None}
    try:
        info["tls_version"] = _TLS_VERSIONS.get(ssl_object.version())
    except Exception:  # noqa: BLE001 - only informative
        pass
    try:
        leaf = ssl_object.getpeercert(binary_form=True)
        if not leaf:
            return info
        if not ssl_object.getpeercert():  # {} : present but not validated by OpenSSL
            raise ValueError("certificate not verified")
        chain = list(ssl_object.get_verified_chain()) if hasattr(ssl_object, "get_verified_chain") else []
        if not chain or chain[0] != leaf:
            chain = [leaf]  # 3.11/3.12, or a resumed session without the chain: leaf only
        info["client_cert_name"] = _subject(leaf)
        info["client_cert_chain"] = [ssl.DER_cert_to_PEM_cert(bytes(c)) for c in chain]
    except Exception as e:  # noqa: BLE001 - fail closed, record why
        info["client_cert_chain"] = []
        info["client_cert_name"] = None
        info["client_cert_error"] = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
    return info


def _wrap(app, info: dict):
    async def with_tls(scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            ext = scope.get("extensions")
            if not isinstance(ext, dict):
                ext = scope["extensions"] = {}
            # a fresh copy per scope: what one request does to it never reaches the next
            ext["tls"] = {**info, "client_cert_chain": list(info["client_cert_chain"])}
        return await app(scope, receive, send)
    return with_tls


class _TLSScopeMixin:
    """``connection_made`` wraps this connection's ``self.app`` when the transport is TLS."""

    def connection_made(self, transport) -> None:  # type: ignore[override]
        super().connection_made(transport)  # type: ignore[misc]
        ssl_object = transport.get_extra_info("ssl_object")
        if ssl_object is not None:
            self.app = _wrap(self.app, tls_info(ssl_object))


class TLSH11Protocol(_TLSScopeMixin, H11Protocol):
    pass


# httptools and websockets come with uvicorn[standard]; wsproto is optional (a test dependency).
# A class is None when its library is missing, as uvicorn's own ``auto`` would skip it.
try:
    from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol
except ImportError:  # pragma: no cover
    TLSHttpToolsProtocol = None
else:
    class TLSHttpToolsProtocol(_TLSScopeMixin, HttpToolsProtocol):  # type: ignore[no-redef]
        pass

try:
    from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
except ImportError:  # pragma: no cover
    TLSWebSocketsProtocol = None
else:
    class TLSWebSocketsProtocol(_TLSScopeMixin, WebSocketsSansIOProtocol):  # type: ignore[no-redef]
        pass

try:
    from uvicorn.protocols.websockets.wsproto_impl import WSProtocol
except ImportError:  # pragma: no cover
    TLSWSProtocol = None
else:
    class TLSWSProtocol(_TLSScopeMixin, WSProtocol):  # type: ignore[no-redef]
        pass


def protocol_classes() -> tuple[type, type]:
    """``(http, ws)`` for uvicorn, picked as its ``auto`` would: httptools and websockets
    (``uvicorn[standard]``) when installed, else h11 and wsproto."""
    http = TLSHttpToolsProtocol or TLSH11Protocol
    ws = TLSWebSocketsProtocol or TLSWSProtocol
    if ws is None:
        raise RuntimeError("no websocket library: install uvicorn[standard]")
    return http, ws
