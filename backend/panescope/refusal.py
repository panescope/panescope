"""The readable refusal (P49): what a browser without a usable client certificate sees in
standalone mode when Google login is off.

The TLS context asks for the certificate as optional (``tlsctx``), so a browser that sends none
(or one revoked since the server started) reaches the gate, which refuses it. A browser
navigation (``security._wants_login_page``) gets this page with status 403; an API or websocket
client gets the plain 403. The page has no script and carries the login page's headers and
style (``oidc._PAGE_HEADERS``, ``oidc.PAGE_STYLE``): which CA this instance accepts, how to
install a device's ``.p12``, how to remove a revoked one. Nothing on it comes from the request.
"""
from __future__ import annotations

import html

from .oidc import PAGE_STYLE, _respond

EXTRA_STYLE = ("main{max-width:40rem}ol,.l{text-align:left}li{margin:.4rem 0}"
               "code{background:#222;padding:0 .3rem;border-radius:4px}h2{font-size:1.1rem;margin-top:1.6rem}")


def page(ca_name: str | None, sent: bool) -> bytes:
    """``ca_name``: the CN of the CA (``None`` when it cannot be read); ``sent``: the browser
    presented a certificate that the gate refused (revoked since the server started; an expired
    or foreign one fails the handshake and never gets here)."""
    # No instance name: it is a free-text setting, and this page is read by anyone who reaches the port.
    name = "Panescope"
    ca = (f"the CA <b>{html.escape(ca_name)}</b>" if ca_name
          else "this instance's own CA (<code>panescope cert ca-cert</code> prints it)")
    why = ("This browser sent a certificate that is no longer accepted here: it was revoked." if sent else "This browser sent no client certificate.")
    return (f"<!doctype html><html lang=en><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{name} · certificate required</title><style>{PAGE_STYLE}{EXTRA_STYLE}</style>"
            f"<main><h1>{name}</h1><p class=m>A device certificate is required.</p><p>{why}</p>"
            f"<p>This panel accepts certificates issued by {ca}.</p>"
            "<h2>Install a certificate</h2><ol>"
            "<li>On the machine that runs Panescope: <code>panescope cert new &lt;device&gt;</code> and "
            "<code>panescope cert ca-cert &gt; panescope-ca.crt</code>.</li>"
            "<li>Copy both files to this device over a channel you trust. Install "
            "<code>panescope-ca.crt</code> as a trusted root (an authority that identifies websites), then the "
            "device's <code>.p12</code> as your own certificate, with the password <code>cert new</code> "
            "printed.</li>"
            "<li>Restart the browser, open this address again and pick the certificate when the browser "
            "asks.</li></ol>"
            "<h2>Remove a revoked certificate</h2>"
            "<p class=l>The browser keeps offering a revoked certificate until it is removed. Windows: run "
            "<code>certmgr.msc</code> → Personal → Certificates. Chrome on Linux: Settings → Privacy and "
            "security → Security → Manage certificates → Your certificates. Firefox: Settings → Privacy &amp; "
            "Security → View Certificates → Your Certificates. Android: Settings → Security → Encryption "
            "&amp; credentials → User credentials. Then restart the browser and install the new one.</p>"
            "</main></html>").encode()


async def respond(send, ca_name: str | None, sent: bool) -> None:
    await _respond(send, 403, page(ca_name, sent))
