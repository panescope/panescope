"""TLS toward the hub: always verified.

``client_context(ca)``: with no CA, the system's trust; with the hub's CA (PEM, stored at the join),
that CA alone. Host names are checked either way, TLS 1.2 or newer.

``fetch_ca(origin, pin)``: at a join whose invite pins the hub's own CA (``ca`` in the invite, a
SHA-256 of the CA certificate), the CA is taken from the chain the hub's TLS server sends (OpenSSL
sends the issuer it holds in its store along with the leaf) and kept only if its fingerprint is the
pin. Nothing is sent on that connection. Every connection after it, the join's request included,
verifies against that CA.
"""
from __future__ import annotations

import ipaddress
import socket
import ssl
from urllib.parse import urlsplit

from ..hub import handshake as hs

TIMEOUT = 15.0


def client_context(ca: str | None) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cadata=ca) if ca else ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def host_port(origin: str) -> tuple[str, int]:
    u = urlsplit(origin)
    if u.scheme != "https" or not u.hostname:
        raise ValueError(f"not an https:// address: {origin!r}")
    return u.hostname, u.port or 443


def _der_chain(sock: ssl.SSLSocket) -> list[bytes]:
    if hasattr(sock, "get_unverified_chain"):              # Python 3.13+
        chain = sock.get_unverified_chain() or []
    else:                                                   # 3.11, 3.12: the same call, not yet public
        chain = sock._sslobj.get_unverified_chain() or []   # type: ignore[union-attr]
    out = []
    for c in chain:
        out.append(bytes(c) if isinstance(c, (bytes, bytearray)) else c.public_bytes(ssl._ssl.ENCODING_DER))
    return out


def fetch_ca(origin: str, pin: str, timeout: float = TIMEOUT) -> str:
    """The hub's CA certificate (PEM) whose fingerprint is ``pin``; ``ValueError`` when the hub's
    TLS server sends none that matches."""
    host, port = host_port(origin)
    try:
        ipaddress.ip_address(host)
        sni = None
    except ValueError:
        sni = host
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE           # only to read the chain; nothing is sent on it
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=sni) as s:
            chain = _der_chain(s)
    for der in chain[1:]:                      # the leaf itself is never the CA
        if hs.fingerprint(der) == pin:
            return ssl.DER_cert_to_PEM_cert(der)
    raise ValueError("the hub's TLS certificate does not come from the CA the invite names")
