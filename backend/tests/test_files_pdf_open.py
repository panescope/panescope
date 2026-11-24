"""``GET /api/files/pdf/open``: the original PDF in a tab of its own, for the browser's own viewer.

The answer carries a CSP ``sandbox`` and no framing, the confinement of ``/download``
with no size limit, only files with a PDF header, and an audit line per open.
"""
import asyncio
import logging
import os

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.files import pdf
from panescope.main import create_app
from panescope.routers import files as files_router
from panescope.routers.files import PDF_OPEN_HEADERS
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
TAB = {**GOOD, "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate"}
BODY = b"%PDF-1.7\n" + bytes(range(256)) * 40 + b"\n%%EOF\n"


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    return r


@pytest.fixture
def c(root):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def open_(c, path, headers=TAB, **params):
    return c.get("/api/files/pdf/open", params={"path": path, **params}, headers=headers)


def has_open_headers(r):
    return all(r.headers.get(k) == v for k, v in PDF_OPEN_HEADERS.items())


def audits(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "panescope.audit" and " files.pdf.open " in r.getMessage()]


def test_the_pdf_goes_whole_inline_with_the_tabs_headers(c, root, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    (root / "My report é.pdf").write_bytes(BODY)
    r = open_(c, "My report é.pdf")
    assert r.status_code == 200 and r.content == BODY
    assert r.headers["content-type"] == "application/pdf"
    assert r.headers["content-length"] == str(len(BODY))
    assert r.headers["content-disposition"] == "inline; filename*=UTF-8''My%20report%20%C3%A9.pdf"
    assert has_open_headers(r)
    csp = [d.strip() for d in r.headers["content-security-policy"].split(";")]
    assert "sandbox" in csp and "frame-ancestors 'none'" in csp and "default-src 'none'" in csp
    assert "accept-ranges" not in r.headers
    lines = audits(caplog)
    assert len(lines) == 1 and '"path": "My report \\u00e9.pdf"' in lines[0] and f'"bytes": {len(BODY)}' in lines[0]


def test_a_typed_address_and_an_old_browser_open_it(c, root):
    (root / "a.pdf").write_bytes(BODY)
    assert open_(c, "a.pdf", headers={**GOOD, "Sec-Fetch-Site": "none", "Sec-Fetch-Dest": "document"}).status_code == 200
    assert open_(c, "a.pdf", headers=GOOD).status_code == 200  # no Sec-Fetch headers at all


def test_header_may_sit_in_the_first_kib_only(c, root):
    (root / "late.pdf").write_bytes(b"\0" * 1000 + b"%PDF-1.4\n")
    assert open_(c, "late.pdf").status_code == 200
    (root / "too-late.pdf").write_bytes(b"\0" * 1020 + b"%PDF-1.4\n")
    assert open_(c, "too-late.pdf").status_code == 415


@pytest.mark.parametrize("body", [b"<html><script>fetch('/api/files/list')</script></html>", b"", b"%PD", b"PDF-1.7"])
def test_a_file_without_a_pdf_header_is_never_sent(c, root, caplog, body):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    (root / "fake.pdf").write_bytes(body)
    r = open_(c, "fake.pdf")
    assert r.status_code == 415 and r.json()["why"] == "kind" and has_open_headers(r)
    assert r.headers["content-type"].startswith("application/json")
    assert audits(caplog) == []


@pytest.mark.parametrize("name", ["notes.txt", "x.pdf.txt", "x.html", "noext"])
def test_other_names_are_refused(c, root, name):
    (root / name).write_bytes(BODY)
    r = open_(c, name)
    assert r.status_code == 415 and r.json()["why"] == "kind" and has_open_headers(r)


@pytest.mark.parametrize("dest", ["iframe", "embed", "object", "empty", "frame", "image", "script", "worker"])
def test_only_a_tab_of_its_own_gets_it(c, root, dest):
    (root / "a.pdf").write_bytes(BODY)
    r = open_(c, "a.pdf", headers={**TAB, "Sec-Fetch-Dest": dest})
    assert r.status_code == 403 and r.json()["why"] == "dest" and has_open_headers(r)


def test_the_gate_refuses_another_site_and_an_opaque_origin(c, root):
    """What the tab itself (sandboxed: Origin null) or another site would send is refused."""
    (root / "a.pdf").write_bytes(BODY)
    for h in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Origin": "null"}):
        r = open_(c, "a.pdf", headers={**TAB, **h})
        assert r.status_code == 403, h
    # and the rest of the API, from the tab's opaque origin
    assert c.get("/api/files/list", params={"path": ""}, headers={**GOOD, "Origin": "null"}).status_code == 403
    assert c.get("/api/files/download", params={"path": "a.pdf"},
                 headers={**GOOD, "Sec-Fetch-Site": "cross-site"}).status_code == 403


def test_the_route_itself_refuses_another_site(root, monkeypatch):
    """The route's own check, apart from the gate's (as the other converter routes)."""
    from panescope import security
    monkeypatch.setattr(security, "cross_site", lambda scope: None)
    c = TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))
    (root / "a.pdf").write_bytes(BODY)
    r = open_(c, "a.pdf", headers={**TAB, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and has_open_headers(r)


def test_no_secret_no_pdf(c, root):
    (root / "a.pdf").write_bytes(BODY)
    assert open_(c, "a.pdf", headers={"Sec-Fetch-Dest": "document"}).status_code in (401, 403)


def test_confinement_is_the_download_routes(c, root, tmp_path):
    out = tmp_path / "outside"
    out.mkdir()
    (out / "s.pdf").write_bytes(BODY)
    (root / "out.pdf").symlink_to(out / "s.pdf")  # D49: a link in the root is followed, as /download follows it
    (root / "in.pdf").write_bytes(BODY)
    (root / "link.pdf").symlink_to(root / "in.pdf")
    os.mkfifo(root / "fifo.pdf")
    (root / "d.pdf").mkdir()
    for path in ("../outside/s.pdf", "/etc/passwd.pdf", "missing.pdf", "fifo.pdf", "d.pdf", ""):
        d = c.get("/api/files/download", params={"path": path}, headers=GOOD).status_code
        r = open_(c, path)
        assert r.status_code >= 400 and d >= 400, (path, r.status_code, d)
        assert has_open_headers(r)
    assert open_(c, "link.pdf").content == BODY
    assert c.get("/api/files/download", params={"path": "out.pdf"}, headers=GOOD).status_code == 200
    assert open_(c, "out.pdf").content == BODY
    assert open_(c, "in.pdf", root="nope").status_code == 404


def test_no_size_limit_as_download(c, root, monkeypatch):
    """The pictures' limit (``pdf.INPUT_MAX``) does not apply: the browser's viewer reads the file."""
    monkeypatch.setattr(pdf, "INPUT_MAX", 10)
    (root / "a.pdf").write_bytes(BODY)
    assert open_(c, "a.pdf").content == BODY


def test_a_large_file_goes_in_chunks(c, root, monkeypatch):
    monkeypatch.setattr(files_router, "OPEN_CHUNK", 1000)
    body = BODY + os.urandom(12345)
    (root / "big.pdf").write_bytes(body)
    assert open_(c, "big.pdf").content == body


def test_the_descriptor_is_closed_when_the_request_goes_away(tmp_path):
    p = tmp_path / "a.pdf"
    p.write_bytes(BODY * 50)
    fd = os.open(p, os.O_RDONLY)
    res = files_router._OpenedPdf(fd, os.fstat(fd).st_size, "a.pdf")
    sent: list[dict] = []
    stuck = asyncio.Event()

    async def receive():
        await asyncio.sleep(0.05)
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body":
            await stuck.wait()  # a browser that stopped reading

    asyncio.run(asyncio.wait_for(res({"type": "http", "method": "GET"}, receive, send), 5))
    with pytest.raises(OSError):
        os.fstat(fd)
    assert sent[0]["status"] == 200 and len(sent) == 2


def test_the_descriptor_is_closed_after_a_full_send(tmp_path):
    p = tmp_path / "a.pdf"
    p.write_bytes(BODY)
    fd = os.open(p, os.O_RDONLY)
    res = files_router._OpenedPdf(fd, len(BODY), "a.pdf")
    got = bytearray()

    async def receive():
        await asyncio.Event().wait()

    async def send(message):
        got.extend(message.get("body", b""))

    asyncio.run(asyncio.wait_for(res({"type": "http", "method": "GET"}, receive, send), 5))
    assert bytes(got) == BODY
    with pytest.raises(OSError):
        os.fstat(fd)
