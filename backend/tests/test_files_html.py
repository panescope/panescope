"""``GET /api/files/html/hosts``, ``/html/run`` and ``/html/body``: an HTML file run in a tab of its own.

The scan of outside hosts, the two pages' headers (the run page frames only the panel, the file runs
sandboxed with the network blocked, WebRTC aside, unless asked), the frame-only rule of ``/body``, the confinement and
size limit shared with ``/download``, the audit line, and the gate's cross-site refusal on these routes.
"""
import json
import logging

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.files import html
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "a@example.com"}
FRAME = {**GOOD, "Sec-Fetch-Dest": "iframe", "Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    return r


@pytest.fixture
def c(root):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def csp(r) -> dict[str, str]:
    out = {}
    for part in r.headers["content-security-policy"].split(";"):
        name, _, value = part.strip().partition(" ")
        out[name] = value
    return out


# ------------------------------------------------------------------ the scan

def H(text: str) -> tuple[list[str], int]:
    return html.hosts(text.encode())


@pytest.mark.parametrize("text, want", [
    ('<script src="https://cdn.example.com/a.js"></script>', ["cdn.example.com"]),
    ("<img src='http://img.example.org:8080/x.png'>", ["img.example.org:8080"]),
    ('<link href="//fonts.example.net/css">', ["fonts.example.net"]),
    ('<div style="background:url(https://bg.example.com/p.png)">', ["bg.example.com"]),
    ("<style>@import 'https://css.example.com/x.css';</style>", ["css.example.com"]),
    ("<style>@import url(//imp.example.com/x.css);</style>", ["imp.example.com"]),
    ('<img srcset="a.png 1x, https://two.example.com/b.png 2x">', ["two.example.com"]),
    ('<script>fetch("https://api.example.com/v1")</script>', ["api.example.com"]),
    ('<script type=module>import x from "https://esm.example.com/m.js"</script>', ["esm.example.com"]),
    ("<script>new WebSocket('wss://live.example.com/s')</script>", ["live.example.com"]),
    ('{"url":"https:\\/\\/json.example.com\\/x"}', ["json.example.com"]),
    ('<img src="https:\\\\back.example.com/x">', ["back.example.com"]),
    ('<a href="https://user:pw@login.example.com/">', ["login.example.com"]),
    ('<a href="HTTPS://UPPER.Example.COM/">', ["upper.example.com"]),
    ('<img src="http://[2001:db8::1]:8443/x">', ["[2001:db8::1]:8443"]),
    ('<img src="http://10.0.0.7/x">', ["10.0.0.7"]),
    ('<base href="https://base.example.com/">', ["base.example.com"]),
    ("<script>s = {urls: 'stun:127.0.0.1:8871'}</script>", ["127.0.0.1:8871"]),
    ("<script>s = {urls: 'stuns:ice.example.com:5349'}</script>", ["ice.example.com:5349"]),
    ('<script>s = {urls: "turn:relay.example.com:3478?transport=udp"}</script>', ["relay.example.com:3478"]),
    ('<script>s = {urls: "TURNS:[2001:db8::2]:443?transport=tcp"}</script>', ["[2001:db8::2]:443"]),
    ("<script>s = {urls: ['stun:a.example.com', 'turn:u@b.example.com']}</script>", ["a.example.com", "b.example.com"]),
    ("<script>new WebSocket('wss:noslash.example.com/s')</script>", ["noslash.example.com"]),
    ('<img src="http:/one.example.com/x">', ["one.example.com"]),
    ('<img src="https:///three.example.com/x">', ["three.example.com"]),
])
def test_the_scan_finds_each_kind_of_address(text, want):
    assert H(text) == (want, len(want))


@pytest.mark.parametrize("text", [
    '<svg xmlns="http://www.w3.org/2000/svg"><use xlink:href="#a" xmlns:xlink="http://www.w3.org/1999/xlink"/></svg>',
    '<html xmlns="http://www.w3.org/1999/xhtml"><math xmlns="http://www.w3.org/1998/Math/MathML"></math>',
    '<img src="data:image/png;base64,AAAA"><a href="#top">x</a><img src="pics/a.png"><a href="mailto:x@y.z">',
    "<script>// a comment\nlet a = 1 // another\n</script>",
    "<p>a/b//c and file:///etc/passwd</p>",
])
def test_the_scan_ignores_what_is_not_an_outside_address(text):
    assert H(text) == ([], 0)


@pytest.mark.parametrize("text", [
    "<script>new RTCPeerConnection({iceServers: [{urls: 'stun:' + ip}]})</script>",
    "<script>new webkitRTCPeerConnection({})</script>",
    "<script>new mozRTCPeerConnection({})</script>",
    "<script>const P = window.RTCPeerConnection; new P()</script>",
])
def test_a_file_that_makes_peer_connections_gets_the_warning(text):
    assert H(text) == ([html.WEBRTC], 1)


def test_webrtc_comes_first_and_counts():
    shown, count = H("<script>new RTCPeerConnection({iceServers: [{urls: 'turn:a.example.com:3478'}]})</script>")
    assert (shown, count) == ([html.WEBRTC, "a.example.com:3478"], 2)
    text = "".join(f'<img src="https://h{i:03d}.example.com/x">' for i in range(html.HOSTS_SHOWN + 3))
    shown, count = H(text + "<script>RTCPeerConnection</script>")
    assert shown[0] == html.WEBRTC and len(shown) == html.HOSTS_SHOWN and count == html.HOSTS_SHOWN + 4


def test_the_scan_keeps_a_namespace_lookalike():
    assert H('<img src="https://www.w3.org.evil.example/x">') == (["www.w3.org.evil.example"], 1)
    assert H('<img src="https://www.w3.org/2000/svgx">') == (["www.w3.org"], 1)


def test_the_scan_counts_past_what_it_shows():
    text = "".join(f'<img src="https://h{i:03d}.example.com/x">' for i in range(html.HOSTS_SHOWN + 7))
    shown, count = H(text * 2)
    assert count == html.HOSTS_SHOWN + 7 and len(shown) == html.HOSTS_SHOWN and shown == sorted(shown)


def test_the_scan_reads_any_bytes():
    assert html.hosts(b"\xff\xfe<img src='https://x.example.com/'>\x00\x80") == (["x.example.com"], 1)


# ------------------------------------------------------------------ the routes

PAGE = b"<!doctype html><title>r</title><script>document.title='ran'</script><img src='https://cdn.example.com/a.png'>"


def test_hosts_route(c, root):
    (root / "r.html").write_bytes(PAGE)
    r = c.get("/api/files/html/hosts", params={"path": "r.html"}, headers=GOOD)
    assert r.status_code == 200 and r.json() == {"hosts": ["cdn.example.com"], "count": 1, "size": len(PAGE)}
    assert csp(r)["sandbox"] == "" and r.headers["cache-control"] == "no-store"


def test_run_page_frames_the_body_and_nothing_else(c, root):
    (root / "d").mkdir()
    (root / "d" / "r & <b>.htm").write_bytes(PAGE)
    r = c.get("/api/files/html/run", params={"path": "d/r & <b>.htm", "net": "0"}, headers=GOOD)
    assert r.status_code == 200 and r.headers["content-type"] == "text/html; charset=utf-8"
    p = csp(r)
    assert p["default-src"] == "'none'" and p["frame-src"] == "'self'" and p["frame-ancestors"] == "'none'"
    assert "script-src" not in p and p["form-action"] == "'none'"
    assert r.headers["cross-origin-opener-policy"] == "same-origin" and r.headers["x-frame-options"] == "DENY"
    assert r.headers["referrer-policy"] == "no-referrer" and r.headers["cache-control"] == "no-store"
    text = r.text
    assert "<script" not in text.lower() and text.count("<iframe") == 1
    assert 'sandbox="allow-scripts"' in text and "allow-same-origin" not in text
    assert 'src="body?path=d%2Fr+%26+%3Cb%3E.htm&amp;net=0"' in text
    assert "<title>r &amp; &lt;b&gt;.htm</title>" in text
    assert "network blocked except WebRTC: a hostile file can still reach outside servers through WebRTC and leak a name lookup" in text and "network closed" not in text


def test_run_page_carries_the_root_and_net(c, root, tmp_path, monkeypatch):
    other = tmp_path / "other"
    other.mkdir()
    (other / "r.html").write_bytes(PAGE)
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[projects]\nroots = [{{ name = "main", path = "{root}" }}, {{ name = "other", path = "{other}" }}]\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    monkeypatch.delenv("PANESCOPE_PROJECTS_ROOT")
    from panescope import config
    config.reload()
    try:
        r = c.get("/api/files/html/run", params={"root": "other", "path": "r.html", "net": "1"}, headers=GOOD)
        assert r.status_code == 200 and 'src="body?root=other&amp;path=r.html&amp;net=1"' in r.text
        assert "network open" in r.text
        b = c.get("/api/files/html/body", params={"root": "other", "path": "r.html", "net": "1"}, headers=FRAME)
        assert b.status_code == 200 and b.content == PAGE
    finally:
        monkeypatch.undo()
        config.reload()


def test_body_runs_sandboxed_with_the_network_closed(c, root):
    (root / "r.html").write_bytes(PAGE)
    r = c.get("/api/files/html/body", params={"path": "r.html"}, headers=FRAME)
    assert r.status_code == 200 and r.content == PAGE and r.headers["content-type"] == "text/html; charset=utf-8"
    p = csp(r)
    assert p["sandbox"] == "allow-scripts" and p["default-src"] == "'none'" and p["frame-ancestors"] == "'self'"
    for d in ("connect-src", "img-src", "font-src", "media-src", "worker-src", "frame-src", "child-src", "style-src", "script-src"):
        assert "https:" not in p[d] and "wss:" not in p[d] and "*" not in p[d] and "'self'" not in p[d], (d, p[d])
    assert p["connect-src"] == "data: blob:" and p["object-src"] == "'none'" and p["form-action"] == "'none'"
    assert p["base-uri"] == "'none'" and "'unsafe-inline'" in p["script-src"]
    assert r.headers["x-frame-options"] == "SAMEORIGIN" and r.headers["x-dns-prefetch-control"] == "off"
    assert r.headers["cache-control"] == "no-store" and r.headers["x-content-type-options"] == "nosniff"
    assert "camera=()" in r.headers["permissions-policy"]


def test_body_with_the_network_accepted(c, root):
    (root / "r.html").write_bytes(PAGE)
    r = c.get("/api/files/html/body", params={"path": "r.html", "net": "1"}, headers=FRAME)
    p = csp(r)
    assert r.status_code == 200 and p["sandbox"] == "allow-scripts" and p["connect-src"] == "https: wss: data: blob:"
    assert p["object-src"] == "'none'" and p["frame-ancestors"] == "'self'" and p["form-action"] == "'none'"


def test_body_only_in_a_frame(c, root):
    (root / "r.html").write_bytes(PAGE)
    for dest in (None, "document", "script", "empty", "IFRAME"):
        h = dict(GOOD) if dest is None else {**GOOD, "Sec-Fetch-Dest": dest}
        r = c.get("/api/files/html/body", params={"path": "r.html"}, headers=h)
        assert r.status_code == 403 and r.json()["why"] == "frame" and PAGE not in r.content, dest
        assert csp(r)["sandbox"] == "allow-scripts"  # the refusal is no page of the panel's either


def test_body_charset_left_to_the_file_when_not_utf8(c, root):
    (root / "l.html").write_bytes(b"<meta charset=iso-8859-1><p>caf\xe9</p>")
    r = c.get("/api/files/html/body", params={"path": "l.html"}, headers=FRAME)
    assert r.status_code == 200 and r.headers["content-type"] == "text/html"


@pytest.mark.parametrize("route", ["hosts", "run", "body"])
def test_refusals_shared_by_the_three_routes(c, root, route, monkeypatch):
    (root / "notes.txt").write_text("<script>x</script>")
    (root / "dir.html").mkdir()
    (root / "r.html").write_bytes(PAGE)
    url = f"/api/files/html/{route}"
    h = FRAME
    assert c.get(url, params={"path": "notes.txt"}, headers=h).json()["why"] == "kind"
    assert c.get(url, params={"path": ""}, headers=h).status_code == 415
    assert c.get(url, params={"path": "../r.html"}, headers=h).status_code == 422
    assert c.get(url, params={"path": "/etc/r.html"}, headers=h).status_code == 422
    assert c.get(url, params={"path": "nope.html"}, headers=h).status_code == 404
    assert c.get(url, params={"path": "dir.html"}, headers=h).status_code == 422
    assert c.get(url, params={"path": "r.html", "root": "nope"}, headers=h).status_code == 404
    monkeypatch.setattr(html, "RUN_MAX", len(PAGE) - 1)
    r = c.get(url, params={"path": "r.html"}, headers=h)
    assert r.status_code == 413 and r.json()["why"] == "too-large"
    if route != "hosts":
        assert c.get(url, params={"path": "r.html", "net": "2"}, headers=h).json()["why"] == "net"
    for k, v in (("Sec-Fetch-Site", "cross-site"), ("Sec-Fetch-Site", "same-site"), ("Origin", "null")):
        r = c.get(url, params={"path": "r.html"}, headers={**h, k: v})
        assert r.status_code == 403 and PAGE not in r.content, (k, v)
    assert c.get(url, params={"path": "r.html"}).status_code == 401  # D8 still first


def test_a_run_is_audited(c, root, caplog):
    (root / "r.html").write_bytes(PAGE)
    with caplog.at_level(logging.INFO, logger="panescope.audit"):
        assert c.get("/api/files/html/run", params={"path": "r.html", "net": "1"}, headers=GOOD).status_code == 200
        assert c.get("/api/files/html/hosts", params={"path": "r.html"}, headers=GOOD).status_code == 200
    lines = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    assert len(lines) == 1 and lines[0].startswith("a@example.com files.html.run ")
    assert json.loads(lines[0].split(" ", 2)[2]) == {"path": "r.html", "net": True, "bytes": len(PAGE)}


def test_symlinked_file_inside_the_root_runs(c, root):
    (root / "real.html").write_bytes(PAGE)
    (root / "link.html").symlink_to(root / "real.html")
    assert c.get("/api/files/html/body", params={"path": "link.html"}, headers=FRAME).content == PAGE
