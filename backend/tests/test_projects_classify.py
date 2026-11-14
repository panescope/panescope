"""D57 classification + overrides and their effect on D22 (project_of) and D31."""
from __future__ import annotations

import json
import os

import pytest

from panescope.procs import scan
from panescope.projects import classify, overrides
from panescope.tmux import model as tmodel
from tests.projects_tree import build_tree


@pytest.fixture
def proot(tmp_path, monkeypatch):
    root = build_tree(tmp_path / "P", tmp_path / "outside")
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    monkeypatch.setenv("PANESCOPE_PROJECTS_STATE", str(tmp_path / "state" / "projects.json"))
    classify.clear_cache()
    yield root
    classify.clear_cache()


def kinds(cls):
    return {e.path: e.kind for e in cls.by_path.values()}


def test_guess(proot):
    cls = classify.classification()
    assert cls.root == proot
    assert [e.name for e in cls.entries] == ["agents", "alpha", "beta", "comp", "Empty", "linked",
                                             "Teaching", "Writing", "wt"]
    assert kinds(cls) == {
        "agents": "project", "alpha": "project", "beta": "project", "comp": "project",
        "wt": "project", "linked": "project", "Teaching": "collection", "Teaching/ml101": "project",
        "Teaching/notes": "folder", "Writing": "folder", "Empty": "folder"}
    assert all(e.guess == e.kind and e.override is None for e in cls.by_path.values())


def test_entry_facts(proot):
    by = classify.classification().by_path
    a = by["alpha"]
    assert a.markers == [".git", "CLAUDE.md", "README.md"] and a.has_git
    assert a.readme == "alpha/README.md" and a.claude_md == "alpha/CLAUDE.md"
    assert by["agents"].claude_md == "agents/AGENTS.md" and by["agents"].readme is None
    assert by["wt"].has_git                       # a .git file (worktree) counts
    assert by["linked"].symlink and not by["alpha"].symlink
    assert by["Teaching/ml101"].parent == "Teaching" and by["Teaching/ml101"].markers == ["requirements.txt"]
    assert [c.name for c in by["Teaching"].children] == ["ml101", "notes"]   # .hidden is a dot dir
    assert by["alpha"].mtime > 0
    for skipped in (".claude", "file.txt", "broken", "Teaching/.hidden", "Writing/2025"):
        assert skipped not in by


def test_readme_order(proot):
    (proot / "beta" / "README").write_text("")
    (proot / "beta" / "README.rst").write_text("")
    (proot / "beta" / "README.txt").write_text("")
    classify.clear_cache()
    assert classify.classification().by_path["beta"].readme == "beta/README.rst"
    (proot / "beta" / "README.md").mkdir()        # a directory named README.md is not a file
    classify.clear_cache()
    assert classify.classification().by_path["beta"].readme == "beta/README.rst"


def test_missing_root(tmp_path, monkeypatch):
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(tmp_path / "nope"))
    classify.clear_cache()
    assert classify.classification().entries == []


def test_cache_and_clear(proot):
    c1 = classify.classification()
    (proot / "gamma").mkdir()
    (proot / "gamma" / "Makefile").write_text("")
    assert classify.classification() is c1               # cached (10 s)
    g0 = classify.generation()
    classify.clear_cache()
    assert classify.generation() == g0 + 1
    assert classify.classification().by_path["gamma"].kind == "project"


# --- overrides -----------------------------------------------------------------------------

def test_override_round_trip(proot):
    p = overrides.state_path()
    assert overrides.load() == {}
    assert overrides.set_override("Writing", "collection") == {"Writing": "collection"}
    data = json.loads(p.read_text())
    assert data == {"v": 1, "overrides": {"Writing": "collection"}}
    assert [x.name for x in p.parent.iterdir()] == ["projects.json"]   # no temp left behind
    by = classify.classification().by_path                  # the write cleared the cache
    assert by["Writing"].kind == "collection" and by["Writing"].guess == "folder"
    assert by["Writing"].override == "collection"
    assert by["Writing/2025"].kind == "folder"
    overrides.set_override("Writing/2025", "project")
    assert classify.classification().by_path["Writing/2025"].kind == "project"
    overrides.set_override("Writing", "auto")
    assert overrides.load() == {"Writing/2025": "project"}      # kept: the dir still exists
    assert "Writing/2025" not in classify.classification().by_path
    overrides.set_override("Writing/2025", "auto")
    assert overrides.load() == {}


def test_override_kinds(proot):
    overrides.set_override("Teaching", "project")
    by = classify.classification().by_path
    assert by["Teaching"].kind == "project" and by["Teaching"].guess == "collection"
    assert "Teaching/ml101" not in by
    overrides.set_override("Teaching", "hidden")
    by = classify.classification().by_path
    assert by["Teaching"].hidden and by["Teaching"].kind == "collection" and "Teaching/ml101" in by
    overrides.set_override("alpha", "collection")      # a project made a collection lists its dirs
    by = classify.classification().by_path
    assert by["alpha"].kind == "collection" and by["alpha"].children == []
    overrides.set_override("Teaching/notes", "hidden")
    overrides.set_override("Teaching", "auto")
    assert classify.classification().by_path["Teaching/notes"].hidden
    with pytest.raises(ValueError):
        overrides.set_override("Teaching/ml101", "collection")   # collections do not nest


def test_overrides_dropped_when_gone_and_bad_keys_ignored(proot):
    p = overrides.state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"v": 1, "overrides": {
        "Gone": "project", "../etc": "project", "/abs": "hidden", "a/b/c": "project", ".claude": "hidden",
        "Empty": "bogus", "Teaching/x": "collection", "Writing": "collection", "": "hidden", "x\x00": "hidden"}}))
    assert overrides.load() == {"Gone": "project", "Writing": "collection"}
    overrides.set_override("beta", "hidden")
    assert overrides.load() == {"Writing": "collection", "beta": "hidden"}


@pytest.mark.parametrize("content", ["{not json", "[]", '{"overrides": []}', ""])
def test_corrupt_state(proot, content):
    p = overrides.state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    assert overrides.load() == {}
    assert kinds(classify.classification())["Teaching"] == "collection"


def test_overrides_only_for_the_configured_root(proot, tmp_path):
    overrides.set_override("Writing", "collection")
    other = build_tree(tmp_path / "Other", tmp_path / "outside2")
    assert classify.classification(other).by_path["Writing"].kind == "folder"
    assert classify.classification(proot).by_path["Writing"].kind == "collection"


# --- D22 / D31 -------------------------------------------------------------------------------

def test_project_of_follows_classification(proot):
    po = tmodel.project_of
    assert po(str(proot / "alpha" / "src")) == {"name": "alpha", "path": str(proot / "alpha"), "root": "P"}
    assert po(str(proot / "Teaching" / "ml101" / "x")) == {"name": "Teaching/ml101",
                                                         "path": str(proot / "Teaching" / "ml101"), "root": "P"}
    assert po(str(proot / "Teaching" / "notes")) == {"name": "Teaching/notes", "path": str(proot / "Teaching" / "notes"), "root": "P"}
    assert po(str(proot / "Teaching" / ".hidden")) == {"name": "Teaching", "path": str(proot / "Teaching"), "root": "P"}
    assert po(str(proot / "Writing" / "2025")) == {"name": "Writing", "path": str(proot / "Writing"), "root": "P"}
    assert po(str(proot / ".claude" / "x")) == {"name": ".claude", "path": str(proot / ".claude"), "root": "P"}
    assert po(str(proot / "linked" / "src")) == {"name": "linked", "path": str(proot / "linked"), "root": "P"}
    assert po(str(proot)) is None and po("") is None and po("/etc") is None
    assert po(str(proot / "file.txt")) is None


def test_project_of_honours_overrides(proot):
    po = tmodel.project_of
    overrides.set_override("Writing", "collection")
    assert po(str(proot / "Writing" / "2025" / "q1")) == {"name": "Writing/2025",
                                                         "path": str(proot / "Writing" / "2025"), "root": "P"}
    overrides.set_override("Teaching", "project")
    assert po(str(proot / "Teaching" / "ml101")) == {"name": "Teaching", "path": str(proot / "Teaching"), "root": "P"}
    overrides.set_override("Teaching", "hidden")          # hidden: still mapped, by the guess
    assert po(str(proot / "Teaching" / "ml101"))["name"] == "Teaching/ml101"
    assert tmodel.is_collection(proot / "Teaching")
    overrides.set_override("Teaching", "project")
    assert not tmodel.is_collection(proot / "Teaching")


def test_model_projects_follows_env(proot, monkeypatch, tmp_path):
    assert tmodel.PROJECTS == proot
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(tmp_path / "elsewhere"))
    assert tmodel.PROJECTS == tmp_path / "elsewhere"
    with pytest.raises(AttributeError):
        tmodel.NOPE  # noqa: B018


def test_model_cache_cleared_by_override(proot):
    m = tmodel.TmuxModel(scope=None)
    cwd = str(proot / "Writing" / "2025")
    assert m._project(cwd)["name"] == "Writing"
    assert m._project(cwd)["name"] == "Writing"           # 30-s cache
    overrides.set_override("Writing", "collection")
    assert m._project(cwd)["name"] == "Writing/2025"      # the write invalidated it


def test_recorder_mapping_follows_overrides(proot):
    en = scan.Enricher(home_base="/nonexistent")
    inf = scan.Info(argv=["python"], cmdline="python", cmd_key="python", user="u", container=None)
    cwd = str(proot / "Writing" / "2025")
    assert en.project(cwd, inf) == ("Writing", False)
    overrides.set_override("Writing", "collection")
    assert en.project(cwd, inf) == ("Writing/2025", False)
    assert scan.project_for(cwd, ["python"]) == ("Writing/2025", False)


def test_guess_project_other_home_uses_guess(tmp_path):
    homes = tmp_path / "home"
    pr = homes / "bob" / "Projects"
    (pr / "coll" / "a").mkdir(parents=True)
    (pr / "coll" / "a" / "setup.py").write_text("")
    assert scan.guess_project(str(pr / "coll" / "a" / "run.py"), str(homes)) == "coll/a"


def test_symlinked_child_in_collection(proot, tmp_path):
    (tmp_path / "ext").mkdir()
    (tmp_path / "ext" / "go.mod").write_text("")
    os.symlink(tmp_path / "ext", proot / "Teaching" / "extlink")
    classify.clear_cache()
    by = classify.classification().by_path
    assert by["Teaching/extlink"].kind == "project" and by["Teaching/extlink"].symlink
