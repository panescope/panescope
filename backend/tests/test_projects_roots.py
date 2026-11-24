"""P19: several named projects roots across Files, Projects, D22/D31 and D61."""
import json
import logging

import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope.config import ConfigError, Settings
from panescope.files import paths
from panescope.main import create_app
from panescope.procs import scan
from panescope.projects import classify, overrides
from panescope.routers import sessions as sess
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
MUT = {**GOOD, "Origin": ORIGIN, "X-Auth-Email": "op@example.test"}


@pytest.fixture
def two(tmp_path, monkeypatch):
    a, b = tmp_path / "Projects", tmp_path / "srv" / "work"
    for r in (a, b):
        (r / "same" / ".git").mkdir(parents=True)
        (r / "same" / "README.md").write_text(f"in {r.name}\n")
    (a / "only_a").mkdir()
    (b / "only_b").mkdir()
    (b / "Teaching" / "ml" ).mkdir(parents=True)
    (b / "Teaching" / "ml" / "README.md").write_text("x")
    (b / "Teaching" / "db").mkdir()
    (b / "Teaching" / "db" / "README.md").write_text("x")
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[projects]\nroots = ["{a}", "{b}"]\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    monkeypatch.delenv("PANESCOPE_PROJECTS_ROOT")
    monkeypatch.setenv("PANESCOPE_PROJECTS_STATE", str(tmp_path / "state" / "projects.json"))
    config.reload()
    classify.clear_cache()
    yield a, b
    monkeypatch.undo()
    config.reload()
    classify.clear_cache()


@pytest.fixture
def c(two):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def test_roots_config(two):
    a, b = two
    assert paths.roots() == [{"name": "Projects", "path": str(a)}, {"name": "work", "path": str(b)}]
    assert paths.projects_root() == a
    with paths.use_root("work"):
        assert paths.projects_root() == b
    assert paths.projects_root() == a
    with pytest.raises(paths.UnknownRoot):
        paths.root_named("nope")


def test_colon_in_root_name_refused(tmp_path, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[projects]\nroots = [{{name = "a:b", path = "{tmp_path}"}}]\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    monkeypatch.delenv("PANESCOPE_PROJECTS_ROOT")
    config.reload()
    try:
        with pytest.raises(ConfigError, match="bad root name"):
            config.validate_all()
    finally:
        monkeypatch.undo()
        config.reload()


# --- Files ------------------------------------------------------------------------------------

def test_files_per_root(c, two):
    a, b = two
    names = lambda r: sorted(e["name"] for e in r.json()["entries"])  # noqa: E731
    assert "only_a" in names(c.get("/api/files/list", headers=GOOD))
    r = c.get("/api/files/list", params={"root": "work"}, headers=GOOD)
    assert r.status_code == 200 and "only_b" in names(r) and "only_a" not in names(r)
    assert c.get("/api/files/text", params={"root": "work", "path": "same/README.md"},
                 headers=GOOD).json()["content"] == "in work\n"
    assert c.get("/api/files/text", params={"path": "same/README.md"}, headers=GOOD).json()["content"] == "in Projects\n"
    assert c.get("/api/files/list", params={"root": "nope"}, headers=GOOD).status_code == 404


def test_files_writes_land_in_the_selected_root(c, two, caplog):
    a, b = two
    caplog.set_level(logging.INFO, logger="panescope.audit")
    r = c.post("/api/files/mkdir?root=work", headers=MUT, json={"path": "newdir"})
    assert r.status_code == 201
    assert (b / "newdir").is_dir() and not (a / "newdir").exists()
    r = c.put("/api/files/text?root=work", headers=MUT, json={"path": "newdir/f.txt", "content": "hi", "base": None})
    assert r.status_code == 200 and (b / "newdir" / "f.txt").read_text() == "hi"
    r = c.post("/api/files/upload?root=work&dir=newdir&name=u.bin",
               headers={**MUT, "Content-Type": "application/octet-stream"}, content=b"\x00" * 10)
    assert r.status_code == 201 and (b / "newdir" / "u.bin").stat().st_size == 10
    r = c.post("/api/files/mkdir", headers=MUT, json={"path": "newdir"})   # first root: separate
    assert r.status_code == 201 and (a / "newdir").is_dir()
    lines = [x.getMessage() for x in caplog.records if x.name == "panescope.audit"]
    assert any("files.mkdir" in x and '"root": "work"' in x for x in lines)
    assert any("files.mkdir" in x and '"root"' not in x for x in lines)   # first root: no field


def test_files_symlink_confinement_is_per_root(c, two):
    a, b = two
    (b / "to_a").symlink_to(a / "only_a")   # a link inside root 2 pointing into root 1
    r = c.get("/api/files/list", params={"root": "work", "path": "to_a"}, headers=GOOD)
    assert r.status_code == 200   # followed by design (D49), like any link inside a root


# --- Projects ----------------------------------------------------------------------------------

def test_projects_list_has_every_root(c, two):
    a, b = two
    d = c.get("/api/projects", headers=GOOD).json()
    assert d["root"] == str(a)
    assert d["roots"] == [{"name": "Projects", "path": str(a)}, {"name": "work", "path": str(b)}]
    keys = [(e["root"], e["path"]) for e in d["entries"]]
    assert ("Projects", "same") in keys and ("work", "same") in keys
    assert ("Projects", "only_a") in keys and ("work", "only_b") in keys
    git = {(e["root"], e["path"]): e["git"] for e in d["entries"]}
    assert git[("work", "same")] is not None


def test_projects_detail_and_override_per_root(c, two, tmp_path):
    a, b = two
    r = c.get("/api/projects/detail", params={"path": "only_b", "root": "work"}, headers=GOOD)
    assert r.status_code == 200 and r.json()["root"] == "work"
    assert c.get("/api/projects/detail", params={"path": "only_b"}, headers=GOOD).status_code == 404
    assert c.get("/api/projects/detail", params={"path": "only_b", "root": "x"}, headers=GOOD).status_code == 404
    r = c.put("/api/projects/override", headers=MUT, json={"root": "work", "path": "same", "kind": "hidden"})
    assert r.status_code == 200
    r = c.put("/api/projects/override", headers=MUT, json={"path": "only_a", "kind": "hidden"})
    assert r.status_code == 200
    shown = {(e["root"], e["path"]) for e in r.json()["entries"]}
    assert ("Projects", "same") in shown and ("work", "same") not in shown and ("Projects", "only_a") not in shown
    data = json.loads((tmp_path / "state" / "projects.json").read_text())
    assert data == {"v": 1, "overrides": {"only_a": "hidden"}, "roots": {"work": {"same": "hidden"}}}
    assert c.put("/api/projects/override", headers=MUT,
                 json={"root": "nope", "path": "same", "kind": "hidden"}).status_code == 404


def test_v1_state_file_is_the_first_root(two, tmp_path):
    p = tmp_path / "state" / "projects.json"
    p.parent.mkdir()
    p.write_text('{"v": 1, "overrides": {"only_a": "hidden"}}')
    assert overrides.load() == {"only_a": "hidden"}
    assert overrides.load(name="work") == {}
    overrides.set_override("only_b", "hidden", name="work")
    assert json.loads(p.read_text())["overrides"] == {"only_a": "hidden"}   # kept for rollback


# --- D22 / D31 / D61 ---------------------------------------------------------------------------

def test_project_of_every_root(two):
    a, b = two
    assert classify.project_of(str(a / "same" / "x")) == {"name": "same", "path": str(a / "same"), "root": "Projects"}
    assert classify.project_of(str(b / "Teaching" / "ml")) == {"name": "Teaching/ml", "path": str(b / "Teaching" / "ml"),
                                                              "root": "work"}
    assert scan.project_for(str(a / "same"), []) == ("same", False)
    assert scan.project_for(str(b / "same"), []) == ("work:same", False)


def test_nested_roots_deepest_wins(tmp_path, monkeypatch):
    outer = tmp_path / "Projects"
    inner = outer / "lab"
    (inner / "p").mkdir(parents=True)
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'[projects]\nroots = ["{outer}", "{inner}"]\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    monkeypatch.delenv("PANESCOPE_PROJECTS_ROOT")
    config.reload()
    classify.clear_cache()
    try:
        assert classify.project_of(str(inner / "p"))["root"] == "lab"
        assert paths.root_of_path(str(inner / "p")) == ({"name": "lab", "path": str(inner)}, "p")
    finally:
        monkeypatch.undo()
        config.reload()
        classify.clear_cache()


def test_d61_cwd_in_second_root(two):
    a, b = two
    assert sess._projects_cwd(str(b / "only_b")) == str(b / "only_b")
    assert sess._projects_cwd(str(a / "only_a")) == str(a / "only_a")
    assert sess._projects_cwd(str(b / ".." / "x")) is None
    assert sess._projects_cwd("/etc") is None
