"""D8/D24 on every /api/files route, and the single upload content-type exemption (D54)."""
import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.security import _allowed_ctype
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
MUT = {**GOOD, "Origin": ORIGIN}
OCTET = "application/octet-stream"
JSON = "application/json"

READS = ["/api/files/list?path=", "/api/files/stat?path=", "/api/files/text?path=f.txt",
         "/api/files/download?path=f.txt", "/api/files/raw?path=i.png"]
# (method, url, body, the content type the route requires)
MUTS = [
    ("PUT", "/api/files/text", b'{"path":"n.txt","content":"x","base":null}', JSON),
    ("POST", "/api/files/mkdir", b'{"path":"nd"}', JSON),
    ("POST", "/api/files/rename", b'{"from":"f.txt","to":"g.txt"}', JSON),
    ("POST", "/api/files/delete", b'{"path":"f.txt","confirm":"f.txt"}', JSON),
    ("POST", "/api/files/upload?dir=&name=u.bin", b"\x00data", OCTET),
]


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    (r / "f.txt").write_text("f")
    (r / "i.png").write_bytes(b"\x89PNG")
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    return r


@pytest.fixture
def c(root):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def unchanged(root):
    return sorted(p.name for p in root.iterdir()) == ["f.txt", "i.png"] and (root / "f.txt").read_text() == "f"


@pytest.mark.parametrize("url", READS)
def test_reads_need_secret(c, url):
    assert c.get(url).status_code == 401
    assert c.get(url, headers={"X-Panescope-Secret": "wrong"}).status_code == 403
    assert c.get(url, headers=GOOD).status_code == 200  # no Origin needed for GET


@pytest.mark.parametrize("method,url,body,ctype", MUTS)
def test_mutations_secret_origin_ctype(c, root, method, url, body, ctype):
    def call(headers):
        return c.request(method, url, content=body, headers=headers)
    assert call({"Origin": ORIGIN, "Content-Type": ctype}).status_code == 401
    assert call({"X-Panescope-Secret": "wrong", "Origin": ORIGIN, "Content-Type": ctype}).status_code == 403
    assert call({**GOOD, "Content-Type": ctype}).status_code == 403  # no Origin
    assert call({**GOOD, "Origin": "https://evil.example", "Content-Type": ctype}).status_code == 403
    wrong = [OCTET if ctype == JSON else JSON, "text/plain", "multipart/form-data; boundary=x",
             "application/x-www-form-urlencoded", ""]
    for w in wrong:
        h = {**MUT, "Content-Type": w} if w else MUT
        assert call(h).status_code == 415, (url, w)
    assert unchanged(root)
    assert call({**MUT, "Content-Type": ctype}).status_code in (200, 201)


def test_upload_ctype_parameters_allowed(c, root):
    r = c.post("/api/files/upload?dir=&name=p.bin", content=b"x",
               headers={**MUT, "Content-Type": "Application/Octet-Stream; charset=binary"})
    assert r.status_code == 201


@pytest.mark.parametrize("method,url", [
    ("POST", "/api/files/upload/"), ("POST", "/api/files/uploadx"), ("POST", "/api/files/upload/x"),
    ("POST", "/api/files/Upload"), ("POST", "/api/file/upload"), ("POST", "/api/files//upload"),
    ("POST", "/api/files/upload%2F"), ("PUT", "/api/files/upload"), ("PATCH", "/api/files/upload"),
    ("DELETE", "/api/files/upload"), ("POST", "/api/files/mkdir"), ("PUT", "/api/files/text"),
    ("POST", "/api/files/rename"), ("POST", "/api/files/delete"), ("POST", "/api/sessions"),
    ("POST", "/api/storage/scan"), ("POST", "/api/files/upload/../mkdir"),
])
def test_octet_exemption_only_on_exact_path(c, root, method, url):
    r = c.request(method, url + "?dir=&name=z", content=b'{"path":"z"}', headers={**MUT, "Content-Type": OCTET})
    assert r.status_code == 415, (method, url, r.status_code)
    assert unchanged(root)


def test_allowed_ctype_unit():
    assert _allowed_ctype("POST", "/api/files/upload") == OCTET
    for m, p in [("PUT", "/api/files/upload"), ("POST", "/api/files/upload/"), ("POST", "/api/files/uploadx"),
                 ("POST", "/api/files/upload/x"), ("POST", "/api/files/mkdir"), ("POST", "/api/sessions"),
                 ("POST", "api/files/upload"), ("POST", "/api/files/upload?x=1")]:
        assert _allowed_ctype(m, p) == JSON


def test_upload_rejects_json_body(c, root):
    r = c.post("/api/files/upload?dir=&name=j.bin", json={"a": 1}, headers=MUT)
    assert r.status_code == 415 and unchanged(root)
