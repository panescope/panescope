"""``GET /api/files/pdf`` and ``/pdf/page``: PDFs drawn page by page by poppler in the sandbox.

Most tests replace the sandbox with a fake that records the job, so they run everywhere. Tests marked
``sandbox`` run poppler for real (``pytest -m sandbox``); they need bwrap and poppler's tools. Their PDFs
are invented and written by the tests themselves.
"""
import asyncio
import contextlib
import logging
import os
import shutil
import struct
import zlib

import pytest
from fastapi.testclient import TestClient

from panescope import sandbox
from panescope.config import Settings
from panescope.files import pdf
from panescope.main import create_app
from panescope.routers.files import PDF_HEADERS, SERVE_HEADERS
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
POP = pdf.Poppler("/usr/bin/pdfinfo", "/usr/bin/pdftoppm")
INFO = "Title:  x\nPages:           3\nEncrypted:       no\nPage size:       612 x 792 pts (letter)\nPage rot:        0\n"


def png(w: int, h: int, extra: bytes = b"") -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = b"".join(b"\0" + b"\xff" * (3 * w) for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + extra
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    monkeypatch.setattr(pdf, "work_dir", lambda: str(tmp_path / "pdfwork"))
    pdf._INFO.clear()
    return r


@pytest.fixture
def c(root):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


class Fake:
    """Stands in for the sandbox: records each job; pdfinfo answers ``info`` (exit ``code``, errors
    ``err``), pdftoppm leaves ``picture`` (by default a PNG of the size asked for)."""

    def __init__(self, monkeypatch, info=INFO, code=b"0\n", err=b"", picture=None, fail=None):
        self.jobs: list[sandbox.Job] = []
        self.info, self.code, self.err, self.picture, self.fail = info, code, err, picture, fail
        monkeypatch.setattr(sandbox, "tools", lambda: sandbox.Tools("/x/bwrap", "/x/prlimit", "/x/nice", "/x/systemd-run"))
        monkeypatch.setattr(pdf, "find_poppler", lambda: POP)
        monkeypatch.setattr(sandbox, "run", self.run)

    def pages(self):
        return [j for j in self.jobs if j.argv[0] == POP.pdftoppm]

    @contextlib.asynccontextmanager
    async def run(self, job, fd, work):
        self.jobs.append(job)
        os.fstat(fd)  # an open descriptor
        fail = self.fail(job) if callable(self.fail) else self.fail
        if fail:
            raise fail
        d = os.path.join(str(work), f"fake-{len(self.jobs)}")
        os.makedirs(os.path.join(d, "out"), exist_ok=True)
        out = os.path.join(d, "out")
        if job.argv[0] == "/bin/sh":
            with open(os.path.join(out, "info.txt"), "w") as f:
                f.write(self.info)
            with open(os.path.join(out, "err.txt"), "wb") as f:
                f.write(self.err)
            with open(os.path.join(out, "code"), "wb") as f:
                f.write(self.code)
        else:
            size = int(job.argv[job.argv.index("-scale-to") + 1])
            with open(os.path.join(out, "page.png"), "wb") as f:
                f.write(self.picture if self.picture is not None else png(size * 3 // 4, size))
        yield sandbox.Run(dir=d, returncode=0, stderr="")
        shutil.rmtree(d)


def info(c, path, headers=GOOD, **params):
    return c.get("/api/files/pdf", params={"path": path, **params}, headers=headers)


def page(c, path, n="1", size="1200", headers=GOOD, **params):
    q = {"path": path, **params}
    if n is not None:
        q["page"] = n
    if size is not None:
        q["size"] = size
    return c.get("/api/files/pdf/page", params=q, headers=headers)


def has_serve_headers(r):
    """The file routes' headers, but revalidated on every use (``PDF_HEADERS``)."""
    assert {k: v for k, v in PDF_HEADERS.items() if k != "Cache-Control"} == \
        {k: v for k, v in SERVE_HEADERS.items() if k != "Cache-Control"}
    return all(r.headers.get(k) == v for k, v in PDF_HEADERS.items())


def audits(caplog, action):
    return [r.getMessage() for r in caplog.records if r.name == "panescope.audit" and f" {action} " in r.getMessage()]


# --- the routes -------------------------------------------------------------------------------------

def test_info_runs_pdfinfo_with_a_fixed_argv(c, root, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake = Fake(monkeypatch)
    (root / "report.pdf").write_bytes(b"%PDF-1.7 invented")
    r = info(c, "report.pdf")
    assert r.status_code == 200 and has_serve_headers(r)
    assert r.json() == {"pages": 3, "width": 612.0, "height": 792.0}
    (job,) = fake.jobs
    assert job.argv == ("/bin/sh", "-c", pdf.INFO_SCRIPT, POP.pdfinfo)
    assert job.input_name == "input.pdf" and job.limits == pdf.INFO_LIMITS and job.ro_binds == pdf.POPPLER_ETC
    assert len(audits(caplog, "files.pdf")) == 1
    assert info(c, "report.pdf").json()["pages"] == 3 and len(fake.jobs) == 1  # remembered
    assert len(audits(caplog, "files.pdf")) == 1  # only a real start is audited


def test_a_page_is_a_bounded_png_with_a_fixed_argv(c, root, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake = Fake(monkeypatch)
    (root / "report.pdf").write_bytes(b"%PDF-1.7 invented")
    r = page(c, "report.pdf", "2", "1600")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and has_serve_headers(r)
    assert r.content == png(1200, 1600)
    (job,) = fake.pages()
    assert job.argv == (POP.pdftoppm, "-f", "2", "-l", "2", "-singlefile", "-cropbox", "-png", "-scale-to", "1600",
                        "/in/input.pdf", "/out/page")
    assert job.limits == pdf.PAGE_LIMITS and job.input_name == "input.pdf"
    assert page(c, "report.pdf", "2", "1600").content == r.content and len(fake.pages()) == 1  # from the cache
    assert page(c, "report.pdf", "2", "800").status_code == 200 and len(fake.pages()) == 2  # another size: drawn
    assert len(audits(caplog, "files.pdf.page")) == 2 and len(audits(caplog, "files.pdf")) == 1
    (root / "report.pdf").write_bytes(b"%PDF-1.7 changed, longer")  # another size and time: read again
    assert page(c, "report.pdf", "2", "1600").status_code == 200 and len(fake.pages()) == 3


def test_a_rewritten_pdf_never_shows_old_pages_from_the_browser(c, root, monkeypatch, caplog):
    """Both answers are revalidated on every use (no-cache) and name the file's version as their ETag:
    unchanged, the browser's copy is used (304, nothing drawn); rewritten, the page is drawn again."""
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake = Fake(monkeypatch)
    (root / "r.pdf").write_bytes(b"%PDF-1.7 first")
    gets = (lambda h: info(c, "r.pdf", headers=h), lambda h: page(c, "r.pdf", "1", "800", headers=h))
    tags = []
    for get in gets:
        r = get(GOOD)
        assert r.status_code == 200 and r.headers["cache-control"] == "private, no-cache"
        tag = r.headers["etag"]
        tags.append(tag)
        same = get({**GOOD, "If-None-Match": tag})
        assert same.status_code == 304 and same.headers["etag"] == tag and has_serve_headers(same)
        assert get({**GOOD, "If-None-Match": '"other", W/' + tag}).status_code == 304
        assert get({**GOOD, "If-None-Match": '"other"'}).status_code == 200
    n = len(fake.jobs)
    assert n == 2  # pdfinfo once, the page once: the 304s ran nothing
    os.utime(root / "r.pdf", ns=(1, 1))  # rewritten (here: only its time changes)
    for get, tag in zip(gets, tags):
        r = get({**GOOD, "If-None-Match": tag})
        assert r.status_code == 200 and r.headers["etag"] != tag
    assert len(fake.jobs) == n + 2
    # an error is never kept by the browser either
    r = page(c, "r.pdf", "9", "800")
    assert r.status_code == 416 and r.headers["cache-control"] == "private, no-cache"


@pytest.mark.parametrize("name", ["--help.pdf", "-f.pdf", "-opw x.pdf", "a b;$(touch x).pdf", "-scale-to.pdf"])
def test_a_file_named_like_an_option_never_reaches_the_argv(c, root, monkeypatch, name):
    fake = Fake(monkeypatch)
    (root / "sub").mkdir()
    (root / "sub" / name).write_bytes(b"x")
    assert info(c, f"sub/{name}").status_code == 200
    assert page(c, f"sub/{name}").status_code == 200
    for job in fake.jobs:
        assert not any(name in a or "sub/" in a for a in job.argv)
        assert sandbox.build_argv(sandbox.Tools("/b", "/p", "/n", "/s"), job, 3, 4, 5, 6, 7)[-len(job.argv):] == list(job.argv)


@pytest.mark.parametrize("n", ["0", "-1", "1.5", "1e3", " 1", "1 ", "+1", "0x10", "abc", "", "١", "999999999", "01"])
def test_a_page_that_is_not_a_page_number_is_refused(c, root, monkeypatch, n):
    fake = Fake(monkeypatch)
    (root / "a.pdf").write_bytes(b"x")
    r = page(c, "a.pdf", n)
    assert r.status_code == 422 and r.json()["why"] == "page" and has_serve_headers(r) and fake.jobs == []


def test_a_missing_page_or_size_is_refused(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    (root / "a.pdf").write_bytes(b"x")
    assert page(c, "a.pdf", None).json()["why"] == "page"
    assert page(c, "a.pdf", "1", None).json()["why"] == "size"
    assert page(c, "a.pdf", "9" * 17).status_code == 422  # past the query's length
    assert fake.jobs == []


@pytest.mark.parametrize("size", ["100", "1201", "99999", "3201", "0", "-1200", "1200.0", "abc"])
def test_a_size_not_in_the_list_is_refused(c, root, monkeypatch, size):
    fake = Fake(monkeypatch)
    (root / "a.pdf").write_bytes(b"x")
    r = page(c, "a.pdf", "1", size)
    assert r.status_code == 422 and r.json()["why"] == "size" and fake.jobs == []


def test_a_page_past_the_last_is_416(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    (root / "a.pdf").write_bytes(b"x")
    r = page(c, "a.pdf", "4")
    assert r.status_code == 416 and r.json()["why"] == "page" and r.json()["pages"] == 3 and has_serve_headers(r)
    assert fake.pages() == []
    assert page(c, "a.pdf", "3").status_code == 200


@pytest.mark.parametrize("name", ["notes.txt", "x.pdf.txt", "noext", "x.PDFX"])
def test_other_kinds_are_refused(c, root, monkeypatch, name):
    fake = Fake(monkeypatch)
    (root / name).write_bytes(b"x")
    for r in (info(c, name), page(c, name)):
        assert r.status_code == 415 and r.json()["why"] == "kind" and has_serve_headers(r)
    assert fake.jobs == []


def test_upper_case_extension_is_a_pdf(c, root, monkeypatch):
    Fake(monkeypatch)
    (root / "A.PDF").write_bytes(b"x")
    assert info(c, "A.PDF").status_code == 200


def test_confinement_is_the_download_routes(c, root, tmp_path, monkeypatch):
    fake = Fake(monkeypatch)
    out = tmp_path / "outside"
    out.mkdir()
    (out / "s.pdf").write_bytes(b"x")
    (root / "link.pdf").symlink_to(out / "s.pdf")
    os.mkfifo(root / "fifo.pdf")
    (root / "d.pdf").mkdir()
    for path, status in [("../outside/s.pdf", 422), ("/etc/passwd.pdf", 422), ("missing.pdf", 404),
                         ("fifo.pdf", 415), ("d.pdf", 422)]:
        for r in (info(c, path), page(c, path)):
            assert r.status_code == status, (path, r.status_code, r.text)
            assert has_serve_headers(r)
    assert info(c, "x.pdf", root="nope").status_code == 404
    assert info(c, "x.pdf", headers={}).status_code in (401, 403)
    assert page(c, "x.pdf", headers={}).status_code in (401, 403)
    assert fake.jobs == []
    # a link inside the root is followed exactly as /download follows it
    d = c.get("/api/files/download", params={"path": "link.pdf"}, headers=GOOD).status_code
    assert info(c, "link.pdf").status_code == d == 200


def test_cross_site_requests_are_refused(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    (root / "a.pdf").write_bytes(b"x")
    for site in ("cross-site", "same-site", "anything"):
        h = {**GOOD, "Sec-Fetch-Site": site}
        assert info(c, "a.pdf", headers=h).status_code == 403 and page(c, "a.pdf", headers=h).status_code == 403
    assert fake.jobs == []
    assert info(c, "a.pdf", headers={**GOOD, "Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_over_the_limit_is_refused_before_anything_runs(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    with open(root / "big.pdf", "wb") as f:
        f.truncate(pdf.INPUT_MAX + 1)
    r = info(c, "big.pdf")
    assert r.status_code == 413 and r.json()["why"] == "too-large" and r.json()["limit"] == pdf.INPUT_MAX
    assert page(c, "big.pdf").status_code == 413 and fake.jobs == []


def test_missing_bwrap_means_missing_and_nothing_runs(c, root, monkeypatch):
    fake = Fake(monkeypatch)

    def gone():
        raise sandbox.Missing("bwrap (bubblewrap) not found")
    monkeypatch.setattr(sandbox, "tools", gone)
    (root / "a.pdf").write_bytes(b"x")
    for r in (info(c, "a.pdf"), page(c, "a.pdf")):
        assert r.status_code == 503 and r.json()["why"] == "missing" and r.json()["missing"] == "bwrap"
        assert "bubblewrap" in r.json()["detail"]
    assert fake.jobs == []


def test_missing_poppler_means_missing_and_nothing_runs(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    monkeypatch.setattr(pdf, "find_poppler", lambda: None)
    (root / "a.pdf").write_bytes(b"x")
    for r in (info(c, "a.pdf"), page(c, "a.pdf")):
        assert r.status_code == 503 and r.json()["why"] == "missing" and r.json()["missing"] == "poppler"
    assert fake.jobs == []


@pytest.mark.parametrize("fail,why", [
    (sandbox.Failed("slow", "x"), "slow"), (sandbox.Failed("memory", "x"), "memory"),
    (sandbox.Failed("exit", "exited 1"), "broken"), (sandbox.Failed("disk", "x"), "broken"),
    (sandbox.Failed("output", "no output file"), "broken"),
    (sandbox.Missing("the sandbox could not start (x)"), "missing"),
])
def test_failures_say_why(c, root, monkeypatch, fail, why):
    Fake(monkeypatch, fail=lambda job: fail if job.argv[0] == POP.pdftoppm else None)
    (root / "a.pdf").write_bytes(b"x")
    r = page(c, "a.pdf")
    assert r.json()["why"] == why and r.status_code in (422, 503) and has_serve_headers(r)
    assert not os.listdir(os.path.join(pdf.work_dir(), "cache"))
    Fake(monkeypatch, fail=fail)
    pdf._INFO.clear()
    assert info(c, "a.pdf").json()["why"] == why


def test_a_password_protected_pdf_says_so(c, root, monkeypatch):
    Fake(monkeypatch, info="", code=b"1\n", err=b"Command Line Error: Incorrect password\n")
    (root / "a.pdf").write_bytes(b"x")
    r = info(c, "a.pdf")
    assert r.status_code == 422 and r.json()["why"] == "encrypted"


@pytest.mark.parametrize("text", ["", "Pages: 0\n", "Pages: 10000001\n", "Pages: lots\n", "garbage\x00\xff"])
def test_no_believable_page_count_is_broken(c, root, monkeypatch, text):
    Fake(monkeypatch, info=text)
    (root / "a.pdf").write_bytes(b"x")
    r = info(c, "a.pdf")
    assert r.status_code == 422 and r.json()["why"] == "broken"


def test_a_failing_pdfinfo_is_broken(c, root, monkeypatch):
    Fake(monkeypatch, code=b"1\n", err=b"Syntax Error: something\n" * 10_000)  # err past what is read: ignored
    (root / "a.pdf").write_bytes(b"x")
    assert info(c, "a.pdf").json()["why"] == "broken"


@pytest.mark.parametrize("picture", [
    png(1201, 10),                                   # wider than asked
    png(10, 1201),                                   # taller than asked
    png(0, 10),
    png(10, 10, extra=struct.pack(">I", 8) + b"acTL" + b"\0" * 12),  # animated
    b"GIF89a" + b"\0" * 40,                          # not a PNG
    png(10, 10)[:-12],                               # cut off before its end
    b"",
])
def test_a_picture_past_its_size_or_not_a_still_png_is_refused(c, root, monkeypatch, picture):
    Fake(monkeypatch, picture=picture)
    (root / "a.pdf").write_bytes(b"x")
    r = page(c, "a.pdf", "1", "1200")
    assert r.status_code == 422 and r.json()["why"] == "broken"
    assert not os.listdir(os.path.join(pdf.work_dir(), "cache"))


def test_a_picture_over_the_byte_limit_is_refused(c, root, monkeypatch):
    monkeypatch.setattr(pdf, "PICTURE_MAX", 100)
    Fake(monkeypatch)
    (root / "a.pdf").write_bytes(b"x")
    assert page(c, "a.pdf", "1", "1200").json()["why"] == "broken"


def test_busy_when_the_queue_is_full(c, root, monkeypatch):
    Fake(monkeypatch)
    (root / "a.pdf").write_bytes(b"x")

    class Full:
        @contextlib.asynccontextmanager
        async def take(self):
            raise sandbox.Busy()
            yield
    c.app.state.pdf_slots = Full()
    r = info(c, "a.pdf")
    assert r.status_code == 503 and r.json()["why"] == "busy"


def test_a_gone_request_kills_the_drawing(root, monkeypatch):
    from panescope.routers import files as files_routes
    monkeypatch.setattr(files_routes, "CONVERT_POLL", 0.05)
    cancelled = asyncio.Event()

    async def slow(*a, **k):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
    monkeypatch.setattr(pdf, "picture", slow)
    (root / "a.pdf").write_bytes(b"x")

    class Req:
        headers = {}
        app = type("A", (), {"state": type("S", (), {})()})()

        async def is_disconnected(self):
            return True

    async def go():
        files_routes.paths._ROOT.set(None)
        r = await files_routes.pdf_page(Req(), path="a.pdf", page="1", size="1200")
        assert r.status_code == 499
        assert cancelled.is_set()
    asyncio.run(go())


# --- the parts ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("text,want", [
    (INFO, {"pages": 3, "width": 612.0, "height": 792.0}),
    ("Pages: 10\nPage size: 595 x 842 pts (A4)\nPage rot: 90\n", {"pages": 10, "width": 842.0, "height": 595.0}),
    ("Pages: 10\nPage    1 size:  595 x 842 pts (A4)\nPage    1 rot:   270\n", {"pages": 10, "width": 842.0, "height": 595.0}),
    ("Pages: 200000\nPage size: 0.001 x 0.001 pts\n", {"pages": 200000, "width": 0.001, "height": 0.001}),
    ("Pages: 2\nPage size: nan x 5 pts\n", {"pages": 2, "width": 612.0, "height": 792.0}),
    ("Pages: 2\nPage size: 0 x -5 pts\n", {"pages": 2, "width": 612.0, "height": 792.0}),
    ("Pages: 2\nPage size: 1e30 x 5 pts\n", {"pages": 2, "width": 612.0, "height": 792.0}),
    ("Pages: 2\n", {"pages": 2, "width": 612.0, "height": 792.0}),
    # a title that tries to name another count comes before pdfinfo's own lines: the last one counts
    ("Title: x\nPages: 999\nPage size: 1 x 1 pts\nPages: 4\nPage size: 100 x 200 pts\n",
     {"pages": 4, "width": 100.0, "height": 200.0}),
])
def test_parse_info(text, want):
    assert pdf.parse_info(text) == want


def test_probe_needs_both_tools_under_usr(monkeypatch, tmp_path):
    monkeypatch.setattr(pdf, "find_poppler", lambda: POP)
    assert asyncio.run(pdf.probe()) == {"ok": True, "bin": POP.pdftoppm}
    monkeypatch.setattr(pdf, "find_poppler", lambda: None)
    res = asyncio.run(pdf.probe())
    assert res["ok"] is False and "poppler" in res["detail"]
    monkeypatch.undo()
    b = tmp_path / "bin"
    b.mkdir()
    for n in ("pdfinfo", "pdftoppm"):
        (b / n).write_text("#!/bin/sh\n")
        (b / n).chmod(0o755)
    monkeypatch.setattr(pdf, "SYSTEM_PATH", str(b))
    assert pdf.find_poppler() is None  # not under /usr: never taken
    (b / "pdftoppm").unlink()
    (b / "pdftoppm").symlink_to("/usr/bin/true")
    (b / "pdfinfo").unlink()
    (b / "pdfinfo").symlink_to("/usr/bin/true")
    assert pdf.find_poppler() == pdf.Poppler(os.path.realpath("/usr/bin/true"), os.path.realpath("/usr/bin/true"))


def test_cache_keeps_under_its_cap_and_reset_empties_it(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf, "work_dir", lambda: str(tmp_path / "pdfwork"))
    pdf.cache_put("a" * 64, 1, 400, b"x" * 400, cap=1000)
    os.utime(pdf._picture_name("a" * 64, 1, 400), (1, 1))
    pdf.cache_put("b" * 64, 1, 400, b"x" * 400, cap=1000)
    os.utime(pdf._picture_name("b" * 64, 1, 400), (2, 2))
    assert pdf.cache_get("a" * 64, 1, 400) == b"x" * 400  # used again: now the newest
    pdf.cache_put("c" * 64, 1, 400, b"x" * 400, cap=1000)
    assert pdf.cache_get("b" * 64, 1, 400) is None and pdf.cache_get("a" * 64, 1, 400) is not None
    assert oct(os.stat(tmp_path / "pdfwork").st_mode & 0o777) == "0o700"
    os.symlink("/etc/passwd", pdf._picture_name("d" * 64, 1, 400))
    assert pdf.cache_get("d" * 64, 1, 400) is None  # a link is never followed
    pdf._INFO["k"] = {"pages": 1}
    pdf.reset()
    assert os.listdir(tmp_path / "pdfwork") == [] and pdf._INFO == {}


# --- real runs --------------------------------------------------------------------------------------

def _poppler():
    p = pdf.find_poppler()
    if p is None or shutil.which("bwrap") is None:
        pytest.skip("needs bwrap and poppler")
    return p


def make_pdf(pages: list[bytes], extra_objects: list[bytes] = (), catalog_extra: bytes = b"",
             size=(612, 792)) -> bytes:
    """A small PDF written by hand: one content stream per page, Helvetica, the given extra objects."""
    objs: list[bytes] = []
    n_pages = len(pages)
    first_page = 4
    kids = " ".join(f"{first_page + 2 * i} 0 R" for i in range(n_pages)).encode()
    objs.append(b"<< /Type /Catalog /Pages 2 0 R " + catalog_extra + b">>")
    objs.append(b"<< /Type /Pages /Kids [" + kids + b"] /Count " + str(n_pages).encode() + b" >>")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, content in enumerate(pages):
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %d %d] /Resources << /Font << /F1 3 0 R >> >> "
                    b"/Contents %d 0 R >>" % (size[0], size[1], first_page + 2 * i + 1))
        objs.append(b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream")
    objs += list(extra_objects)
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def text_page(s: str) -> bytes:
    return b"BT /F1 48 Tf 72 600 Td (" + s.encode() + b") Tj ET"


@pytest.mark.sandbox
def test_a_real_pdf_shows_its_pages(c, root):
    _poppler()
    (root / "three.pdf").write_bytes(make_pdf([text_page("One"), text_page("Two"), text_page("Three")],
                                              size=(842, 595)))
    r = info(c, "three.pdf")
    assert r.status_code == 200 and r.json() == {"pages": 3, "width": 842.0, "height": 595.0}
    r = page(c, "three.pdf", "2", "800")
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", r.content[16:24])
    assert (w, h) == (800, 565) or (w == 800 and 560 <= h <= 570)
    assert page(c, "three.pdf", "4", "800").status_code == 416


@pytest.mark.sandbox
def test_a_pdf_with_scripts_and_links_only_gives_pixels(c, root, tmp_path):
    """A JavaScript open action and a ``javascript:`` link: poppler draws the page; nothing runs, and the
    page only ever gets a PNG."""
    _poppler()
    js = b"<< /Type /Action /S /JavaScript /JS (app.alert\\('x'\\); this.submitForm\\('http://192.0.2.1/'\\);) >>"
    link = (b"<< /Type /Annot /Subtype /Link /Rect [0 0 612 792] /A << /S /URI /URI (javascript:alert\\(1\\)) >> >>")
    body = make_pdf([text_page("Hi")], extra_objects=[js, link], catalog_extra=b"/OpenAction 6 0 R ")
    (root / "js.pdf").write_bytes(body)
    assert info(c, "js.pdf").json()["pages"] == 1
    r = page(c, "js.pdf", "1", "400")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"


@pytest.mark.sandbox
def test_a_broken_pdf_is_broken(c, root):
    _poppler()
    (root / "broken.pdf").write_bytes(b"%PDF-1.7\n" + b"\0" * 600)
    r = info(c, "broken.pdf")
    assert r.status_code == 422 and r.json()["why"] == "broken"


@pytest.mark.sandbox
def test_a_page_past_its_time_is_ended(c, root, monkeypatch):
    _poppler()
    monkeypatch.setattr(pdf, "PAGE_LIMITS", sandbox.Limits(
        wall=1.0, cpu=5, memory=2 << 30, file_size=64 << 20, disk=128 << 20, entries=100,
        total_memory=1 << 30, tasks=16))
    heavy = b"1 w " + b"0 0 m 600 790 l 0 790 l 600 0 l " * 1_500_000 + b"S"
    (root / "slow.pdf").write_bytes(make_pdf([heavy]))
    r = page(c, "slow.pdf", "1", "3200")
    assert r.status_code == 422 and r.json()["why"] == "slow", r.text
