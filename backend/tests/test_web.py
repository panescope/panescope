"""P23: the backend serves the SPA from [web] static_dir."""
import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope.config import Settings
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}


@pytest.fixture
def web(tmp_path, monkeypatch):
    d = tmp_path / "dist"
    (d / "assets").mkdir(parents=True)
    (d / "index.html").write_text("<!doctype html><title>panescope</title>")
    (d / "assets" / "index-abc123.js").write_text("console.log(1)")
    (d / "favicon.svg").write_text("<svg/>")
    (d / ".hidden").write_text("secret")
    (tmp_path / "outside.txt").write_text("outside")
    (d / "assets" / "link.js").symlink_to(tmp_path / "outside.txt")
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[web]\nstatic_dir = "{d}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    c = TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))
    yield c
    monkeypatch.undo()
    config.reload()


def test_index_and_app_routes(web):
    for path in ("/", "/sessions", "/projects", "/files?path=a"):
        r = web.get(path, headers=GOOD)
        assert r.status_code == 200 and "<title>panescope</title>" in r.text, path
        assert r.headers["cache-control"] == "no-cache"
        assert r.headers["content-type"].startswith("text/html")
    assert web.get("/index.html", headers=GOOD).headers["cache-control"] == "no-cache"
    assert web.head("/sessions", headers=GOOD).status_code == 200


def test_assets(web):
    r = web.get("/assets/index-abc123.js", headers=GOOD)
    assert r.status_code == 200 and r.text == "console.log(1)"
    assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert web.get("/favicon.svg", headers=GOOD).headers["cache-control"] == "no-cache"
    assert web.get("/assets/missing.js", headers=GOOD).status_code == 404   # never index.html as JS
    assert web.get("/missing.png", headers=GOOD).status_code == 404


@pytest.mark.parametrize("path", ["/.hidden", "/assets/link.js", "/assets/../../outside.txt",
                                  "/%2e%2e/outside.txt", "/assets/%2e%2e/%2e%2e/outside.txt"])
def test_no_escape(web, path):
    r = web.get(path, headers=GOOD)
    # refused, or at most the SPA's index (a client-side route): never the file
    assert r.status_code == 404 or (r.status_code == 200 and "<title>panescope</title>" in r.text), (path, r.status_code)
    assert "outside" not in r.text and "secret" not in r.text


def test_reserved_prefixes_not_shadowed(web):
    r = web.get("/api/nope", headers=GOOD)
    assert r.status_code == 404 and r.headers["content-type"].startswith("application/json")
    assert web.get("/api/health", headers=GOOD).json()["ok"] is True
    assert web.get("/ws/nothing", headers=GOOD).status_code == 404


def test_secret_still_required(web):
    assert web.get("/").status_code == 401
    assert web.get("/assets/index-abc123.js").status_code == 401


def test_off_by_default():
    c = TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))
    assert c.get("/", headers=GOOD).status_code == 404
    assert c.get("/sessions", headers=GOOD).status_code == 404


def test_missing_index_refuses(tmp_path, monkeypatch):
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[web]\nstatic_dir = "{tmp_path}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    try:
        with pytest.raises(RuntimeError, match="no index.html"):
            create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    finally:
        monkeypatch.undo()
        config.reload()
