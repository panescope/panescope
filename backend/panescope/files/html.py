"""Running an HTML file from the viewer, in a tab of its own (the routes ``/api/files/html/*``).

The viewer draws an HTML file itself with scripts off (a frame with an empty sandbox and its own
CSP, nothing fetched). Its Run button opens ``/run`` in a new tab: a small page of ours with no
script, whose CSP lets it frame nothing but the panel's own address (``frame-src 'self'``) and
whose one frame loads ``/body``, the file itself, served with ``sandbox allow-scripts`` in both the
frame's attribute and the answer's CSP. So the file's scripts run in an opaque origin: no cookie,
no storage of the panel's, and every request it makes to the panel arrives with ``Origin: null`` or
``Sec-Fetch-Site: cross-site``, which the gate refuses on every API route (``security.cross_site``),
the file routes included, so it cannot read its own folder or any other. The frame cannot navigate
the tab (no ``allow-top-navigation``), open a window (no ``allow-popups``) or send a form
(no ``allow-forms``, ``form-action 'none'``); when it navigates itself the outer page's
``frame-src`` allows only the panel, whose API refuses it. Its own CSP blocks the network by
default, except WebRTC (below): inline code, ``data:`` and ``blob:`` only. ``net=1`` opens it to any ``https:`` and
``wss:`` address; the page asks for that only after the user accepted the warning that lists the
outside addresses the file names (:func:`hosts`, a scan of the text: what a script builds at run
time is not listed, and the blocked network is what holds then, WebRTC aside). The host list is a hint, not a
gate: obfuscated forms (a newline inside the address, HTML entities, ``%2E``) slip past it. The
outer page asks for a browsing context of its own (``Cross-Origin-Opener-Policy``), so a script
that never ends stalls that tab, not the panel's.

Not closed by this, because a CSP does not cover it in Chrome:

- WebRTC: a script can reach a STUN or TURN server, even one it builds at run time, so an offline
  Run can still send data out through it. The scan lists ``stun:`` and ``turn:`` addresses, and a
  file that names ``RTCPeerConnection`` literally gets the warning ("WebRTC (peer connections)");
  a hidden name (built at run time, escaped, encoded) gets no warning, which is why every Run says
  "network blocked except WebRTC".
- A name lookup and a TCP connect: when the file tries to load a frame from an outside address
  (``<iframe src>``, a frame that sets its location, a meta refresh, a scripted link click), Chrome
  resolves the name and connects before ``frame-src`` blocks the load; no HTTP request is sent. So
  with the network blocked a hostile file can still leak a name lookup.
- DNS lookups for prefetch hints (``X-DNS-Prefetch-Control: off`` asks the browser not to).
"""
from __future__ import annotations

import html as _html
import os
import re
from urllib.parse import urlencode

from . import ops

EXTENSIONS = (".html", ".htm")
RUN_MAX = 64 * 1024 * 1024   # the largest HTML file Run serves and the scan reads
HOSTS_SHOWN = 50             # at most this many hosts in the warning (the count says the rest)


class HtmlError(Exception):
    def __init__(self, status: int, why: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.why, self.detail = status, why, detail


def target(name: str) -> None:
    if os.path.splitext(name)[1].lower() not in EXTENSIONS:
        raise HtmlError(415, "kind", "not an HTML file")


def net_flag(text: str | None) -> bool:
    if text in (None, "", "0"):
        return False
    if text == "1":
        return True
    raise HtmlError(422, "net", "net must be 0 or 1")


def read(rel: str) -> bytes:
    """The whole file (the confinement of ``/download``), at most :data:`RUN_MAX` bytes."""
    fd, _st = ops.open_input(rel, RUN_MAX)
    try:
        data = ops._read_fd(fd, RUN_MAX)
    finally:
        os.close(fd)
    if len(data) > RUN_MAX:
        raise ops.FileOpError(413, f"larger than {RUN_MAX} bytes; download it instead", {"why": "too-large", "limit": RUN_MAX})
    return data


# --- the scan for outside addresses ------------------------------------------------------------

# Namespace names that look like addresses but are never fetched (inline SVG, MathML, XHTML).
_NAMESPACES = re.compile(
    r"https?://www\.w3\.org/(?:2000/svg|1999/xhtml|1999/xlink|XML/1998/namespace|1998/Math/MathML|2000/xmlns/?)(?![\w.-])",
    re.I)
# An address with a scheme anywhere in the text (attributes, CSS url() and @import, srcset, scripts'
# strings, JSON), and a protocol-relative one ("//host/…") after a quote, "(", "=", "," or a space.
# Browsers read a backslash as a slash in these schemes, and take any number of slashes, none
# included, when the scheme differs from the page's ("http:host", "wss:host"). WebRTC's ICE servers
# ("stun:host:port", "turns:host?transport=tcp") have no slashes at all.
_ABSOLUTE = re.compile(r"(?<![a-z0-9+.-])(?:https?|wss?|ftp|stuns?|turns?):[/\\]*([^\s/\\?#\"'<>`(),;]+)", re.I)
# A script that makes peer connections can reach any STUN or TURN server, one it builds at run time
# included (webkitRTCPeerConnection and mozRTCPeerConnection contain the name).
_WEBRTC = re.compile(r"RTCPeerConnection")
WEBRTC = "WebRTC (peer connections)"   # the warning's line for it, first in the list
_RELATIVE = re.compile(r"(?:^|[\s\"'(=,`])[/\\]{2}([a-z0-9-]+(?:\.[a-z0-9-]+)+(?::[0-9]{1,5})?)(?![a-z0-9.-])", re.I)
_HOST = re.compile(r"(?:\[[0-9a-f:.]+\]|[a-z0-9-]+(?:\.[a-z0-9-]+)*\.?)(?::[0-9]{1,5})?", re.I)


def _host(raw: str) -> str | None:
    h = raw.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    if h.endswith(":"):
        h = h[:-1]
    if not h or not _HOST.fullmatch(h):
        return None
    return h


def hosts(data: bytes) -> tuple[list[str], int]:
    """The outside hosts an HTML file names, sorted (at most :data:`HOSTS_SHOWN`), and their count.
    :data:`WEBRTC` comes first when the file names ``RTCPeerConnection``. Read as Latin-1 (addresses
    are ASCII), with JSON's ``\\/`` taken as ``/``. A hint for the warning, not a gate."""
    text = _NAMESPACES.sub(" ", data.decode("latin-1").replace("\\/", "/"))
    found: set[str] = set()
    for rx in (_ABSOLUTE, _RELATIVE):
        for m in rx.finditer(text):
            if (h := _host(m.group(1))) is not None:
                found.add(h)
    out = sorted(found)
    if _WEBRTC.search(text):
        out.insert(0, WEBRTC)
    return out[:HOSTS_SHOWN], len(out)


# --- the two pages ------------------------------------------------------------------------------

_COMMON = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "X-DNS-Prefetch-Control": "off",
}
# The outer page: no script, a frame of the panel's own address only, never framed itself, a
# browsing context of its own.
RUN_HEADERS = {
    **_COMMON,
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; frame-src 'self'; "
                                "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    "Cross-Origin-Opener-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}
_OFFLINE = "data: blob:"
_ONLINE = "https: wss: data: blob:"
_PERMISSIONS = ("camera=(), microphone=(), geolocation=(), usb=(), serial=(), hid=(), bluetooth=(), "
                "payment=(), display-capture=(), clipboard-read=(), publickey-credentials-get=()")


def body_headers(net: bool) -> dict[str, str]:
    """The file's own answer: scripts in an opaque origin, framed only by the panel's run page, the
    network blocked (except WebRTC) unless ``net``."""
    src = _ONLINE if net else _OFFLINE
    csp = (f"sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval' {src}; "
           f"style-src 'unsafe-inline' {src}; img-src {src}; font-src {src}; media-src {src}; "
           f"connect-src {src}; worker-src {src}; frame-src {src}; child-src {src}; "
           "object-src 'none'; manifest-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'self'")
    return {
        **_COMMON,
        "Content-Security-Policy": csp,
        "X-Frame-Options": "SAMEORIGIN",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Permissions-Policy": _PERMISSIONS,
        "Content-Disposition": "inline",
    }


def media_type(data: bytes) -> str:
    """``text/html``, with ``charset=utf-8`` when the file is valid UTF-8 (else its own meta, or the
    browser's default, decides)."""
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "text/html"
    return "text/html; charset=utf-8"


def run_page(name: str, root: str | None, rel: str, net: bool) -> bytes:
    """The outer page of the run tab: a line naming the file and the network, and the frame."""
    q = {"path": rel, "net": "1" if net else "0"}
    if root:
        q = {"root": root, **q}
    src = "body?" + urlencode(q)
    state = ("scripts on · network open to outside addresses (accepted)" if net
             else "scripts on · network blocked except WebRTC: a hostile file can still reach outside servers through WebRTC and leak a name lookup")
    n = _html.escape(name)
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{n}</title><style>"
        "html,body{margin:0;height:100%;background:#fff}"
        "body{display:flex;flex-direction:column;font:12px/1.4 system-ui,sans-serif}"
        "header{display:flex;flex-wrap:wrap;gap:4px 12px;padding:4px 8px;background:#0f172a;color:#e2e8f0}"
        "header b{font-family:ui-monospace,monospace;word-break:break-all}"
        "iframe{flex:1;width:100%;border:0;background:#fff}"
        "</style></head><body>"
        f"<header><b>{n}</b><span>{state} · a tab of its own, apart from the panel</span></header>"
        f"<iframe src=\"{_html.escape(src)}\" sandbox=\"allow-scripts\" referrerpolicy=\"no-referrer\" title=\"{n}\"></iframe>"
        "</body></html>"
    ).encode()
