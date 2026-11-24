"""``GET /api/files/convert``: old Office files (.doc, .xls) through LibreOffice in the sandbox.

Most tests replace the sandbox with a fake that records the job, so they run everywhere. Tests marked
``sandbox`` convert for real (``pytest -m sandbox``); they need bwrap and LibreOffice's Writer, and the
``.xls`` one its Calc. Their sample files are invented and made by LibreOffice from HTML and CSV.
"""
import asyncio
import contextlib
import io
import logging
import os
import shutil
import subprocess
import zipfile

import pytest
from fastapi.testclient import TestClient

from panescope import sandbox
from panescope.config import Settings
from panescope.files import convert
from panescope.main import create_app
from panescope.routers.files import SERVE_HEADERS
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
DOCX = b"PK\x03\x04 converted"


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    monkeypatch.setattr(convert, "work_dir", lambda: str(tmp_path / "convert"))
    return r


@pytest.fixture
def c(root):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


class Fake:
    """Stands in for the sandbox: records each job and writes ``out`` as its output."""

    def __init__(self, monkeypatch, out=DOCX, fail: Exception | None = None, parts=("Writer", "Calc")):
        self.jobs: list[sandbox.Job] = []
        self.out, self.fail = out, fail
        monkeypatch.setattr(sandbox, "tools", lambda: sandbox.Tools("/x/bwrap", "/x/prlimit", "/x/nice", "/x/systemd-run"))
        monkeypatch.setattr(convert, "find_office", lambda: convert.Office(
            "/usr/lib/libreoffice/program/soffice", "/usr/lib/libreoffice/program", "/usr/lib/libreoffice",
            frozenset(parts)))
        monkeypatch.setattr(sandbox, "run", self.run)

    @contextlib.asynccontextmanager
    async def run(self, job, fd, work):
        self.jobs.append(job)
        os.fstat(fd)  # an open descriptor
        if self.fail:
            raise self.fail
        d = os.path.join(str(work), "fake")
        os.makedirs(os.path.join(d, "out"), exist_ok=True)
        to = job.argv[job.argv.index("--convert-to") + 1].split(":")[0]
        with open(os.path.join(d, "out", f"input.{to}"), "wb") as f:
            f.write(self.out)
        yield sandbox.Run(dir=d, returncode=0, stderr="")
        shutil.rmtree(d)


def get(c, path, headers=GOOD, **params):
    return c.get("/api/files/convert", params={"path": path, **params}, headers=headers)


def has_serve_headers(r):
    return all(r.headers.get(k) == v for k, v in SERVE_HEADERS.items())


def test_doc_becomes_docx_with_a_fixed_argv(c, root, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake = Fake(monkeypatch)
    (root / "report.doc").write_bytes(b"\xd0\xcf\x11\xe0 old word")
    r = get(c, "report.doc")
    assert r.status_code == 200 and r.content == DOCX and has_serve_headers(r)
    assert "attachment" in r.headers["content-disposition"] and "report.docx" in r.headers["content-disposition"]
    (job,) = fake.jobs
    assert job.argv == ("/usr/lib/libreoffice/program/soffice", "-env:UserInstallation=file:///tmp/profile",
                        "--headless", "--invisible", "--norestore", "--nologo", "--nodefault", "--nolockcheck",
                        "--nofirststartwizard", "--convert-to", "docx:MS Word 2007 XML", "--outdir", "/out",
                        "/in/input.doc")
    assert job.input_name == "input.doc" and job.limits == convert.LIMITS
    assert job.ro_binds == convert.OFFICE_ETC
    assert dict(job.tmp_files)["profile/user/registrymodifications.xcu"] == convert.PROFILE
    assert b"DisableMacrosExecution" in convert.PROFILE
    audit = [rec.getMessage() for rec in caplog.records if rec.name == "panescope.audit"]
    assert any("files.convert" in a and '"path": "report.doc"' in a and '"to": "docx"' in a for a in audit)


def test_xls_becomes_xlsx(c, root, monkeypatch):
    fake = Fake(monkeypatch, out=b"PK xlsx")
    (root / "book.XLS").write_bytes(b"old excel")
    r = get(c, "book.XLS")
    assert r.status_code == 200 and r.content == b"PK xlsx"
    assert fake.jobs[0].argv[-4:] == ("xlsx:Calc MS Excel 2007 XML", "--outdir", "/out", "/in/input.xls")
    assert ("MAX_CONCURRENCY", "4") in fake.jobs[0].env  # one thread per CPU would pass the address limit


@pytest.mark.parametrize("name", ["--outdir=x.doc", "-env:UserInstallation=file:---evil.doc", "-h.doc",
                                  "a b;$(touch x).doc", "--convert-to.doc"])
def test_a_file_named_like_an_option_never_reaches_the_argv(c, root, monkeypatch, name):
    fake = Fake(monkeypatch)
    (root / "sub").mkdir()
    (root / "sub" / name).write_bytes(b"x")
    r = get(c, f"sub/{name}")
    assert r.status_code == 200
    argv = fake.jobs[0].argv
    assert not any(name in a or "sub/" in a for a in argv) and argv[-1] == "/in/input.doc"
    assert sandbox.build_argv(sandbox.Tools("/b", "/p", "/n", "/s"), fake.jobs[0], 3, 4, 5, 6, 7)[-len(argv):] == list(argv)


def test_converted_once_then_from_the_cache(c, root, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")
    fake = Fake(monkeypatch)
    f = root / "a.doc"
    f.write_bytes(b"one")
    assert get(c, "a.doc").status_code == 200
    assert get(c, "a.doc").content == DOCX
    assert len(fake.jobs) == 1
    audit = [rec.getMessage() for rec in caplog.records if "files.convert" in rec.getMessage()]
    assert len(audit) == 1  # only a real start is audited
    f.write_bytes(b"changed, longer")  # another size and time: converted again
    assert get(c, "a.doc").status_code == 200 and len(fake.jobs) == 2


def test_over_the_limit_is_refused_before_anything_runs(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    with open(root / "big.doc", "wb") as f:
        f.truncate(convert.INPUT_MAX + 1)
    r = get(c, "big.doc")
    assert r.status_code == 413 and r.json()["why"] == "too-large" and r.json()["limit"] == convert.INPUT_MAX
    assert has_serve_headers(r) and fake.jobs == []


@pytest.mark.parametrize("name,status", [("notes.txt", 415), ("x.docx", 415), ("x.xlsx", 415), ("noext", 415)])
def test_other_kinds_are_refused(c, root, monkeypatch, name, status):
    fake = Fake(monkeypatch)
    (root / name).write_bytes(b"x")
    r = get(c, name)
    assert r.status_code == status and r.json()["why"] == "kind" and has_serve_headers(r) and fake.jobs == []


def test_confinement_is_the_download_routes(c, root, tmp_path, monkeypatch):
    fake = Fake(monkeypatch)
    out = tmp_path / "outside"
    out.mkdir()
    (out / "s.doc").write_bytes(b"x")
    os.mkfifo(root / "fifo.doc")
    (root / "d.doc").mkdir()
    for path, status in [("../outside/s.doc", 422), ("/etc/passwd.doc", 422), ("missing.doc", 404),
                         ("fifo.doc", 415), ("d.doc", 422)]:
        r = get(c, path)
        assert r.status_code == status, (path, r.status_code, r.text)
        assert has_serve_headers(r)
    assert get(c, "x.doc", root="nope").status_code == 404
    assert get(c, "x.doc", headers={}).status_code in (401, 403)
    assert fake.jobs == []


def test_cross_site_requests_are_refused(c, root, monkeypatch):
    fake = Fake(monkeypatch)
    (root / "a.doc").write_bytes(b"x")
    r = get(c, "a.doc", headers={**GOOD, "Sec-Fetch-Site": "cross-site"})
    assert r.status_code == 403 and fake.jobs == []
    assert get(c, "a.doc", headers={**GOOD, "Sec-Fetch-Site": "same-origin"}).status_code == 200


def test_missing_bwrap_means_missing_and_nothing_runs(c, root, monkeypatch):
    fake = Fake(monkeypatch)

    def gone():
        raise sandbox.Missing("bwrap (bubblewrap) not found")
    monkeypatch.setattr(sandbox, "tools", gone)
    (root / "a.doc").write_bytes(b"x")
    r = get(c, "a.doc")
    assert r.status_code == 503 and r.json()["why"] == "missing" and r.json()["missing"] == "bwrap"
    assert "bubblewrap" in r.json()["detail"] and fake.jobs == []


def test_missing_libreoffice_or_its_part(c, root, monkeypatch):
    fake = Fake(monkeypatch, parts=("Writer",))
    (root / "a.xls").write_bytes(b"x")
    (root / "a.doc").write_bytes(b"x")
    r = get(c, "a.xls")
    assert r.status_code == 503 and r.json()["missing"] == "libreoffice" and "Calc" in r.json()["detail"]
    assert get(c, "a.doc").status_code == 200
    monkeypatch.setattr(convert, "find_office", lambda: None)
    (root / "b.doc").write_bytes(b"y")
    r = get(c, "b.doc")
    assert r.status_code == 503 and r.json()["missing"] == "libreoffice"
    assert len(fake.jobs) == 1


@pytest.mark.parametrize("fail,why", [
    (sandbox.Failed("slow", "x"), "slow"), (sandbox.Failed("exit", "exited 1"), "broken"),
    (sandbox.Failed("disk", "x"), "broken"), (sandbox.Failed("output", "no output file"), "broken"),
    (sandbox.Failed("output", "output larger than 1 bytes"), "output-too-large"),
    (sandbox.Missing("the sandbox could not start (x)"), "missing"),
])
def test_failures_say_why(c, root, monkeypatch, fail, why):
    Fake(monkeypatch, fail=fail)
    (root / "a.doc").write_bytes(b"x")
    r = get(c, "a.doc")
    assert r.json()["why"] == why and r.status_code in (422, 503) and has_serve_headers(r)
    assert not os.listdir(os.path.join(convert.work_dir(), "cache"))


def test_output_over_the_viewers_limit(c, root, monkeypatch):
    monkeypatch.setattr(convert, "OUTPUT_MAX", 4)
    Fake(monkeypatch, out=b"0123456789")
    (root / "a.doc").write_bytes(b"x")
    r = get(c, "a.doc")
    # the fake's output is read through Run.read_output, which enforces the limit
    assert r.status_code == 422 and r.json()["why"] == "output-too-large"


def test_busy_when_the_queue_is_full(c, root, monkeypatch):
    Fake(monkeypatch)
    (root / "a.doc").write_bytes(b"x")
    app = c.app

    class Full:
        @contextlib.asynccontextmanager
        async def take(self):
            raise sandbox.Busy()
            yield
    app.state.convert_slots = Full()
    r = get(c, "a.doc")
    assert r.status_code == 503 and r.json()["why"] == "busy"


def test_cache_keeps_under_its_cap_oldest_first(tmp_path, monkeypatch):
    monkeypatch.setattr(convert, "work_dir", lambda: str(tmp_path / "convert"))
    a = convert.cache_put("a" * 64, "docx", b"x" * 400, cap=1000)
    os.utime(a, (1, 1))
    b = convert.cache_put("b" * 64, "docx", b"x" * 400, cap=1000)
    os.utime(b, (2, 2))
    assert convert.cache_get("a" * 64, "docx") == a  # used again: now the newest
    convert.cache_put("c" * 64, "docx", b"x" * 400, cap=1000)
    assert convert.cache_get("b" * 64, "docx") is None and convert.cache_get("a" * 64, "docx") == a
    assert oct(os.stat(tmp_path / "convert").st_mode & 0o777) == "0o700"


def test_reset_empties_the_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(convert, "work_dir", lambda: str(tmp_path / "convert"))
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "f").write_text("keep")
    convert.cache_put("a" * 64, "docx", b"x")
    run = tmp_path / "convert" / "run-x" / "tmp" / "hidden"
    run.mkdir(parents=True)
    (run.parent / "link").symlink_to(keep)
    os.chmod(run, 0)
    convert.reset()
    assert os.listdir(tmp_path / "convert") == [] and (keep / "f").read_text() == "keep"


def test_probe_reports_parts(monkeypatch):
    monkeypatch.setattr(convert, "find_office", lambda: convert.Office("/s", "/p", "/r", frozenset({"Writer"})))
    res = asyncio.run(convert.probe())
    assert res["ok"] and res["formats"] == [".doc"] and "Calc" in res["note"]
    monkeypatch.setattr(convert, "find_office", lambda: None)
    assert asyncio.run(convert.probe())["ok"] is False


def test_a_gone_request_kills_the_conversion(root, monkeypatch):
    """The route stops waiting when the client is gone and cancels the conversion."""
    from panescope.routers import files as files_routes
    monkeypatch.setattr(files_routes, "CONVERT_POLL", 0.05)
    cancelled = asyncio.Event()

    async def slow(*a, **k):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
    monkeypatch.setattr(convert, "convert", slow)
    (root / "a.doc").write_bytes(b"x")

    class Req:
        headers = {}
        app = type("A", (), {"state": type("S", (), {})()})()

        async def is_disconnected(self):
            return True

    async def go():
        files_routes.paths._ROOT.set(None)
        r = await files_routes.convert_file(Req(), path="a.doc")
        assert r.status_code == 499
        assert cancelled.is_set()
    asyncio.run(go())


# --- real conversions ------------------------------------------------------------------------------

def _office():
    o = convert.find_office()
    if o is None or shutil.which("bwrap") is None:
        pytest.skip("needs bwrap and LibreOffice")
    return o


def _make(tmp_path, src_name: str, text: str, to: str) -> bytes:
    """A sample made by LibreOffice from invented text (outside the sandbox: our own input)."""
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / src_name).write_text(text)
    prof = tmp_path / "profile"
    subprocess.run([shutil.which("soffice"), f"-env:UserInstallation=file://{prof}", "--headless",
                    "--convert-to", to, "--outdir", str(src), str(src / src_name)],
                   capture_output=True, timeout=120, env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)})
    out = src / (os.path.splitext(src_name)[0] + "." + to.split(":")[0])
    if not out.exists():
        pytest.skip(f"LibreOffice could not make the {to} sample here")
    return out.read_bytes()


@pytest.mark.sandbox
def test_a_real_doc_converts(c, root, tmp_path):
    o = _office()
    if "Writer" not in o.parts:
        pytest.skip("needs LibreOffice Writer")
    data = _make(tmp_path, "s.html", "<html><body><h1>Invented report</h1><p>Avalon counts 3.</p></body></html>",
                 "doc:MS Word 97")
    (root / "-env:UserInstallation=file:---x.doc").write_bytes(data)
    r = get(c, "-env:UserInstallation=file:---x.doc")
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert "Avalon counts 3." in z.read("word/document.xml").decode()


@pytest.mark.sandbox
def test_a_real_xls_converts(c, root, tmp_path):
    o = _office()
    if "Calc" not in o.parts:
        pytest.skip("needs LibreOffice Calc")
    data = _make(tmp_path, "s.csv", "city,count\nAvalon,3\nCobalt Bay,5\n", "xls:MS Excel 97")
    (root / "book.xls").write_bytes(data)
    r = get(c, "book.xls")
    assert r.status_code == 200, r.text
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert "Cobalt Bay" in z.read("xl/sharedStrings.xml").decode()


@pytest.mark.sandbox
def test_a_broken_doc_is_broken(c, root):
    _office()
    (root / "broken.doc").write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 600)
    r = get(c, "broken.doc")
    assert r.status_code == 422 and r.json()["why"] == "broken"


MACRO_DOC = """<?xml version="1.0" encoding="UTF-8"?>
<office:document xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" xmlns:script="urn:oasis:names:tc:opendocument:xmlns:script:1.0"
 xmlns:ooo="http://openoffice.org/2004/office" xmlns:xlink="http://www.w3.org/1999/xlink" office:version="1.3"
 office:mimetype="application/vnd.oasis.opendocument.text">
 <office:scripts><office:script script:language="ooo:Basic"><ooo:libraries>
  <ooo:library-embedded ooo:name="Standard"><ooo:module ooo:name="Module1"><ooo:source-code>Sub Boom
  Dim n As Integer
  n = FreeFile
  Open "/out/macro-ran" For Output As #n
  Print #n, "x"
  Close #n
End Sub
</ooo:source-code></ooo:module></ooo:library-embedded></ooo:libraries></office:script>
 <office:event-listeners>
  <script:event-listener script:language="ooo:script" script:event-name="dom:load"
   xlink:href="vnd.sun.star.script:Standard.Module1.Boom?language=Basic&amp;location=document" xlink:type="simple"/>
 </office:event-listeners></office:scripts>
 <office:body><office:text><text:p>Invented text with a macro</text:p></office:text></office:body>
</office:document>
"""


@pytest.mark.sandbox
def test_a_document_with_a_load_macro_converts_and_leaves_only_its_output(tmp_path):
    """A document whose load event names a Basic macro converts, and nothing but the output appears in
    ``/out``. It does not prove that the profile's macro switch is what stops the macro: with macros
    switched on in the profile, ``--convert-to`` did not run it either."""
    o = _office()
    if "Writer" not in o.parts:
        pytest.skip("needs LibreOffice Writer")
    p = tmp_path / "m.doc"  # flat ODF under a .doc name: LibreOffice reads it by its content
    p.write_text(MACRO_DOC)
    fd = os.open(p, os.O_RDONLY)

    async def go():
        async with sandbox.run(convert._job(o, ".doc"), fd, tmp_path / "w") as run:
            return sorted(os.listdir(os.path.join(run.dir, "out")))
    try:
        assert asyncio.run(go()) == ["input.docx"]
    finally:
        os.close(fd)
