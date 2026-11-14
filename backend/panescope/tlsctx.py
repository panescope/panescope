"""The server ``SSLContext`` for standalone mode (P37, P40 (1), P41).

``server_context`` builds what uvicorn serves with, from ``config.tls_files``:

* the server certificate and key (``[tls] cert`` / ``key``, default the pair
  ``panescope cert server`` issued);
* client certificates verified against ``[tls] client_ca`` (default the instance CA), always
  ``CERT_OPTIONAL`` (P49): a certificate that is sent must verify or the handshake fails, and a
  browser that sends none reaches the gate (``security.py``), which refuses it with a readable
  page, or admits a Google session (P42);
* the instance CRL loaded into the store with ``VERIFY_CRL_CHECK_LEAF``, so a revoked device
  fails the handshake (P40 (1)). A missing or unreadable CRL refuses to build the context:
  without it OpenSSL would reject every client certificate anyway, so we fail loudly at start.
  The CRL is read once; later revokes are enforced per request (P40 (2));
* ``OP_NO_TICKET`` and ``num_tickets = 0``: no TLS 1.3 tickets and no TLS 1.2 stateless
  tickets, so a revoked device cannot resume a session from a ticket (P40). Python exposes
  no switch for OpenSSL's server-side session-ID cache (TLS 1.2); P40 (2) covers it;
* TLS 1.2 or newer; ``VERIFY_X509_STRICT``.

``uvicorn_factory`` adapts it to uvicorn's ``ssl_context_factory`` (``Config`` → context);
``serve`` passes it.
"""
from __future__ import annotations

import ssl
from pathlib import Path
from typing import Any, Callable


class TLSConfigError(RuntimeError):
    pass


def _need(path: Path, what: str) -> str:
    if not path.is_file():
        raise TLSConfigError(f"{what} {path} does not exist (panescope cert server / [tls] in panescope.toml)")
    return str(path)


def server_context(cert: Path, key: Path, client_ca: Path, crl: Path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.options |= ssl.OP_NO_TICKET | ssl.OP_NO_COMPRESSION
    ctx.num_tickets = 0
    try:
        ctx.load_cert_chain(_need(Path(cert), "[tls] cert"), _need(Path(key), "[tls] key"))
    except ssl.SSLError as e:
        raise TLSConfigError(f"[tls] cert/key {cert}, {key}: {e.reason or e}") from None
    try:
        ctx.load_verify_locations(cafile=_need(Path(client_ca), "[tls] client_ca"))
    except ssl.SSLError as e:
        raise TLSConfigError(f"[tls] client_ca {client_ca}: {e.reason or e}") from None
    if ctx.cert_store_stats().get("x509_ca", 0) < 1:
        raise TLSConfigError(f"[tls] client_ca {client_ca}: no CA certificate in it")
    try:
        ctx.load_verify_locations(cafile=_need(Path(crl), "CRL"))
    except ssl.SSLError as e:
        raise TLSConfigError(f"CRL {crl}: {e.reason or e}") from None
    if ctx.cert_store_stats().get("crl", 0) < 1:
        raise TLSConfigError(f"CRL {crl}: no CRL in it")
    ctx.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF | ssl.VERIFY_X509_STRICT
    ctx.verify_mode = ssl.CERT_OPTIONAL  # P49: the gate refuses a request without one
    return ctx


def context_from_config() -> ssl.SSLContext:
    from . import config
    f = config.tls_files()
    return server_context(f.cert, f.key, f.client_ca, f.crl)


def uvicorn_factory() -> Callable[[Any, Callable[[], ssl.SSLContext]], ssl.SSLContext]:
    """For ``uvicorn.Config(ssl_context_factory=…)``; uvicorn's default factory is never used."""
    def factory(_config: Any, _default: Callable[[], ssl.SSLContext]) -> ssl.SSLContext:
        return context_from_config()
    return factory
