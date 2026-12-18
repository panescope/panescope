"""``panescope serve [--port N]`` (P32, P38 a): uvicorn in-process, single worker.

Order matters: everything is checked by ``prepare`` *before* uvicorn is called, so a bad
config, a TLS file that does not load or a refused bind never opens a socket. ``--port``
changes the port only, never the host.

* ``[auth] mode = "proxy"`` (D8, P6, P35): loopback only, plain HTTP; every request needs
  the ``X-Panescope-Secret`` header.
* ``standalone`` (P37, P38 a): the TLS context (``tlsctx.context_from_config``: server
  certificate, client CA, CRL) is built first and must load; only then is a non-loopback
  bind accepted (``standalone_host``). uvicorn serves HTTPS with that context and the
  ``panescope.tls`` protocol classes, which put the client certificate in the scope (P39)
  for the middleware (P38 b, P40 (2)). With ``[auth] google_client_id`` set (P43) the Google
  config (secret file, allow-list, https origin) must load too: a browser without a certificate
  signs in with Google (P42). The context is ``CERT_OPTIONAL`` either way (P49); without
  Google the gate answers such a browser with the readable refusal page.
"""
from __future__ import annotations

import ipaddress
import sys
from dataclasses import dataclass
from typing import Any, Callable

from .. import config

WS_MAX_SIZE = 268435456  # 256 MiB (VS Code websocket messages)
APP = "panescope.main:app"  # main.py builds the app at import: config is checked before uvicorn imports it


class BindRefused(ValueError):
    pass


def loopback_host(host: str) -> str:
    """The IP literal to hand to uvicorn, or ``BindRefused``.

    Accepted: ``localhost`` (mapped to ``127.0.0.1``, never resolved: /etc/hosts or DNS
    could point it elsewhere), an IPv4 address in 127.0.0.0/8, and ``::1``. Refused:
    everything else, including ``0.0.0.0``, ``::``, LAN and public addresses, IPv4-mapped
    IPv6 (``::ffff:…``, even ``::ffff:127.0.0.1``), scoped IPv6 (``::1%eth0``) and any
    other hostname. This is the proxy-mode rule (P35, P38 a)."""
    if not isinstance(host, str):
        raise BindRefused(f"bind address must be a string, got {type(host).__name__}")
    s = host.strip()
    if s == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        raise BindRefused(f"bind {host!r}: not an IP address (only 127.0.0.1, ::1 or localhost)") from None
    if isinstance(addr, ipaddress.IPv4Address):
        if addr in ipaddress.ip_network("127.0.0.0/8"):
            return str(addr)
    elif addr.scope_id is None and addr.ipv4_mapped is None and addr == ipaddress.IPv6Address("::1"):
        return "::1"
    raise BindRefused(
        f"bind {host!r} is not loopback; in [auth] mode = \"proxy\" panescope serves 127.0.0.1 / ::1 "
        "only. Put a reverse proxy with authentication in front, use an SSH tunnel, or use "
        "mode = \"standalone\" (its own TLS and client certificates).")


def standalone_host(host: str) -> str:
    """The standalone bind rule (P38 a), called only after the TLS context has loaded.

    Accepted: ``localhost`` (mapped to ``127.0.0.1``, never resolved) and any unicast IP
    literal, including the wildcards ``0.0.0.0`` and ``::``. Refused: other hostnames (a
    name could resolve anywhere), scoped IPv6 (``fe80::1%eth0``), IPv4-mapped IPv6
    (``::ffff:…``; write the IPv4 address) and multicast addresses."""
    if not isinstance(host, str):
        raise BindRefused(f"bind address must be a string, got {type(host).__name__}")
    s = host.strip()
    if s == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(s)
    except ValueError:
        raise BindRefused(f"bind {host!r}: not an IP address (an IP literal or localhost)") from None
    if isinstance(addr, ipaddress.IPv6Address) and (addr.scope_id is not None or addr.ipv4_mapped is not None):
        raise BindRefused(f"bind {host!r}: scoped or IPv4-mapped IPv6 is not accepted")
    if addr.is_multicast:
        raise BindRefused(f"bind {host!r}: a multicast address")
    return str(addr)


@dataclass(frozen=True)
class Plan:
    """What ``run`` hands uvicorn, decided before any socket opens."""
    mode: str
    host: str
    port: int
    settings: config.Settings
    uvicorn_kwargs: dict[str, Any]

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{'https' if self.mode == 'standalone' else 'http'}://{host}:{self.port}"


def prepare(port: int | None = None, *,
            context: Callable[[], Any] | None = None) -> Plan:
    """Validate everything ``serve`` needs; raises ``config.ConfigError``, ``BindRefused``,
    ``tlsctx.TLSConfigError`` or ``ValueError``. Opens no socket. ``context`` (tests) replaces
    ``tlsctx.context_from_config``."""
    config.reload()
    settings = config.load_settings()  # validate_all + mode + (proxy) secret + origin
    port = port if port is not None else config.value("server.port")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError(f"port {port!r}: must be in 1..65535")
    bind = config.value("server.bind")
    if settings.auth_mode == "proxy":
        from .. import wscap  # a hub's link route gets its own message cap (wscap)
        kw = {"ws": wscap.ws_class()} if config.value("hub.enabled") else {}
        return Plan("proxy", loopback_host(bind), port, settings, kw)
    from .. import tls, tlsctx
    google = config.google_enabled()
    if google:
        from ..oidc import GoogleAuth
        GoogleAuth.from_config(settings)  # ConfigError: secret file, allow-list, https origin
    if context is not None:
        context()
    else:
        tlsctx.context_from_config()  # TLSConfigError: refuse before the bind
    host = standalone_host(bind)
    http, ws = tls.protocol_classes()
    return Plan("standalone", host, port, settings,
                {"ssl_context_factory": tlsctx.uvicorn_factory(),
                 "http": http, "ws": ws})


def run(port: int | None = None) -> int:
    from .. import tlsctx
    try:
        plan = prepare(port)
    except (config.ConfigError, BindRefused, tlsctx.TLSConfigError, ValueError) as e:
        print(f"panescope serve: refusing to start: {e}", file=sys.stderr)
        return 1
    if plan.mode == "proxy":
        how = "mode proxy: every request needs the X-Panescope-Secret header"
    else:
        how = "mode standalone: TLS with a client certificate from the instance CA on every request"
        if config.google_enabled():
            how += ", or a Google login on the allow-list"
    print(f"panescope: serving on {plan.url} ({how}). Origin: {plan.settings.allowed_origin}", file=sys.stderr)
    if plan.mode == "standalone":
        from .. import expiry  # P58: certificates ending within 30 days, in the journal at every start
        for w in expiry.warnings():
            print(f"panescope: warning: {w['text']}" + (f" Fix: {w['cmd']}" if w.get("cmd") else ""),
                  file=sys.stderr)
    if plan.mode == "proxy":
        loopback_host(plan.host)  # belt and braces: proxy never reaches uvicorn with another host
    import uvicorn
    uvicorn.run(APP, host=plan.host, port=plan.port, workers=1, ws_max_size=WS_MAX_SIZE,
                server_header=False, log_level="info", **plan.uvicorn_kwargs)
    return 0
