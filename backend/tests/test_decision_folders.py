"""A decision carries the folder it was posted from; ``list`` and ``GET /api/decisions?folder=``
show the folders connected to one by one rule (``panescope.decisions.folders``); a file without a
folder is untouched and counts as ``[decisions] unfiled_folder``."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope.config import ConfigError, Settings
from panescope.decisions import folders, schema, store
from panescope.decisions.folders import BadFolder, connected, normalize
from panescope.main import create_app
from tests.conftest import ORIGIN, SECRET
from tests.test_cli_decide import answer_files, body, run

HOME = "/home/u"
H = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}


# --- the rule ----------------------------------------------------------------------------

@pytest.mark.parametrize("f, g, shown", [
    ("/home/u/p", "/home/u/p", True),            # the same folder
    ("/home/u/p", "/home/u/p/sub/deep", True),   # below
    ("/home/u/p/sub", "/home/u/p", True),        # above, inside the home folder
    ("/home/u/p/sub", "/home/u", True),          # above: the home folder itself
    ("/home/u/p", "/home", False),               # above the home folder
    ("/home/u/p", "/", False),                   # the root is above the home folder
    ("/home/u/a", "/home/u/ab", False),          # whole parts: /home/u/ab is not below /home/u/a
    ("/home/u/ab", "/home/u/a", False),          # ... nor above /home/u/ab
    ("/home/u/a", "/home/u/b", False),           # a sibling
    ("/mnt/data/x", "/mnt/data", False),         # outside the home folder nothing above is shown
    ("/mnt/data", "/mnt/data/x", True),          # ... but below is
    ("/mnt/data", "/home/u", False),
    ("/", "/home/u/p", True),                    # from the root everything is below
    ("/", "/", True),
    ("/home/u", "/home/u/p", True),
    ("/home/u/p", None, False),                  # no folder: no filter shows it
])
def test_the_rule(f, g, shown):
    assert connected(f, g, HOME) is shown


@pytest.mark.parametrize("raw, want", [
    ("/home/u/p/", "/home/u/p"), ("/home/u//p", "/home/u/p"), ("//home/u", "/home/u"), ("///home", "/home"),
    ("/home/u/./p", "/home/u/p"), ("/home/u/x/../p", "/home/u/p"), ("/", "/"), ("//", "/"), ("/..", "/"),
])
def test_one_normalizer(raw, want):
    assert normalize(raw) == want


@pytest.mark.parametrize("raw", ["", "home/u", "./p", "~/p", "~", "/a\nb", "/a\x00b", "/a\x7fb", "/a‮b",
                                 "/a​b", "/a\ud800", "/" + "a" * folders.FOLDER_MAX, 5, None, ["/a"]])
def test_normalizer_refuses(raw):
    with pytest.raises(BadFolder, match="^folder: "):
        normalize(raw)


def test_trailing_slash_and_root_through_the_rule():
    assert connected(normalize("/home/u/p/"), normalize("/home/u/p/x/"), HOME)
    assert connected(normalize("//"), "/home/u", HOME)


# --- the format --------------------------------------------------------------------------

def _decision(did: str, folder: str | None = None, **over) -> dict:
    d = {**body(**over), "id": did, "created": "2026-11-11T12:00:00+00:00"}
    if folder is not None:
        d["folder"] = folder
    return d


def test_folder_is_allowed_on_every_kind_and_checked():
    flag = {"kind": "flag", "asked_by": {"phase": "p", "step": "1"}, "chosen": "c", "why": "w", "folder": "/x"}
    risk = {**body(kind="risk", accepted="a", could_affect="b", protected_by="c"), "folder": "/x"}
    for obj in (flag, risk, {**body(), "folder": "/x"}):
        schema.validate_post(obj)
    for bad, msg in (("x/y", "absolute"), ("/x/", "not a normalized"), ("/a\nb", "control"), (3, "string")):
        with pytest.raises(schema.Invalid, match=f"^folder: .*{msg}"):
            schema.validate_post({**body(), "folder": bad})


def test_bad_folder_is_refused_by_post_with_the_field_named(tmp_path):
    d = tmp_path / "dec"
    r = run(d, "post", "-", stdin=json.dumps({**body(), "folder": "relative/x"}))
    assert r.returncode == 2 and "folder: must be an absolute path" in r.stderr and "relative/x" not in r.stderr
    r = run(d, "post", "-", "--folder", "rel", stdin=json.dumps(body()))
    assert r.returncode == 2 and "--folder: must be an absolute path" in r.stderr
    r = run(d, "post", "-", "--folder", "/a", stdin=json.dumps({**body(), "folder": "/b"}))
    assert r.returncode == 2 and "different folders" in r.stderr
    assert not d.exists() or not list(d.glob("*.json"))


def test_a_stored_folder_that_is_not_normalized_is_skipped(tmp_path):
    did = "20261111-120000-abcdef"
    (tmp_path / f"{did}.json").write_text(json.dumps(_decision(did, "/home/u/p/")))
    assert store.list_decisions(tmp_path)["decisions"] == []


# --- post fills it in --------------------------------------------------------------------

def _stored(d: Path, did: str) -> dict:
    return json.loads((d / f"{did}.json").read_text())


def test_post_files_under_the_folder_the_user_sees(tmp_path, monkeypatch):
    real = tmp_path / "real" / "x"
    real.mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    seen = str(tmp_path / "link" / "x")
    d = tmp_path / "dec"
    monkeypatch.chdir(real)
    monkeypatch.setenv("PWD", seen)                       # a path through a symlink stays as typed
    did = run(d, "post", "-", stdin=json.dumps(body())).stdout.strip()
    assert _stored(d, did)["folder"] == seen
    monkeypatch.setenv("PWD", str(tmp_path))              # a stale $PWD: the real folder
    did = run(d, "post", "-", stdin=json.dumps(body())).stdout.strip()
    assert _stored(d, did)["folder"] == os.getcwd()
    monkeypatch.setenv("PWD", "relative")
    did = run(d, "post", "-", stdin=json.dumps(body())).stdout.strip()
    assert _stored(d, did)["folder"] == os.getcwd()
    did = run(d, "post", "-", "--folder", "/srv/w//p/", stdin=json.dumps(body())).stdout.strip()
    assert _stored(d, did)["folder"] == "/srv/w/p"        # --folder wins, normalized
    did = run(d, "post", "-", stdin=json.dumps({**body(), "folder": "/srv/q/"})).stdout.strip()
    assert _stored(d, did)["folder"] == "/srv/q"          # the JSON's own wins


# --- list and show -----------------------------------------------------------------------

@pytest.fixture
def home(monkeypatch, tmp_path) -> str:
    h = str(tmp_path / "home" / "u")
    monkeypatch.setenv("HOME", h)
    return h


def _toml(tmp_path: Path, monkeypatch, text: str) -> None:
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n' + text)
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()


@pytest.fixture(autouse=True)
def _reload_after():
    yield
    config.reload()


def test_list_filters_by_the_rule_and_all_shows_every_one(tmp_path, home):
    d = tmp_path / "dec"
    ids = {}
    for name, folder in (("here", f"{home}/p"), ("below", f"{home}/p/sub"), ("home", home),
                         ("sibling", f"{home}/pq"), ("outside", "/mnt/x")):
        ids[name] = run(d, "post", "-", "--folder", folder, stdin=json.dumps(body(question=name))).stdout.strip()
    old = "20261101-120000-0a0b0c"
    (d / f"{old}.json").write_text(json.dumps(_decision(old)))
    r = run(d, "list", "--folder", f"{home}/p")
    assert r.returncode == 0, r.stderr
    got = {ln.split()[0]: ln for ln in r.stdout.splitlines()}  # the id stays the first field
    assert set(got) == {ids["here"], ids["below"], ids["home"]}
    assert got[ids["below"]].split()[-1] == f"{home}/p/sub"    # the folder is the last field
    r = run(d, "list", "--all")
    assert {ln.split()[0] for ln in r.stdout.splitlines()} == {*ids.values(), old}
    assert [ln.split()[-1] for ln in r.stdout.splitlines() if ln.startswith(old)] == ["-"]
    items = json.loads(run(d, "list", "--json", "--folder", "/mnt").stdout)
    assert [s["id"] for s in items] == [ids["outside"]] and items[0]["folder"] == "/mnt/x"
    assert run(d, "list", "--folder", "rel").returncode == 2
    assert run(d, "list", "--folder", "/a", "--all").returncode == 2  # one or the other


def test_list_defaults_to_the_current_folder_and_show_works_anywhere(tmp_path, home, monkeypatch):
    d = tmp_path / "dec"
    proj = Path(home) / "p"
    proj.mkdir(parents=True)
    monkeypatch.chdir(proj)
    monkeypatch.setenv("PWD", str(proj))
    mine = run(d, "post", "-", stdin=json.dumps(body())).stdout.strip()
    other = run(d, "post", "-", "--folder", "/srv/o", stdin=json.dumps(body())).stdout.strip()
    out = run(d, "list").stdout
    assert mine in out and other not in out
    r = run(d, "show", other)
    assert r.returncode == 0 and "folder: /srv/o" in r.stdout


def test_old_file_keeps_its_bytes_hash_and_verified_answer(tmp_path, home, monkeypatch):
    """A decision posted before folders existed is never rewritten; with ``unfiled_folder`` it counts as that folder."""
    _toml(tmp_path, monkeypatch, f'[decisions]\nunfiled_folder = "{home}/p/"\n')
    d = tmp_path / "state" / "decisions"
    d.mkdir(parents=True)
    did = "20261101-120000-0a0b0c"
    (d / f"{did}.json").write_text(json.dumps(_decision(did)))
    before = (d / f"{did}.json").read_bytes()
    answer_files(d, did)
    r = run(d, "list", "--folder", f"{home}/p/sub")
    assert r.returncode == 0 and did in r.stdout and "answered" in r.stdout and r.stdout.split()[-1] == f"{home}/p"
    assert did not in run(d, "list", "--folder", "/srv").stdout
    api = TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))
    j = api.get("/api/decisions", params={"folder": f"{home}/p"}, headers=H).json()
    assert [(x["id"], x["status"], x["folder"]) for x in j["decisions"]] == [(did, "answered", f"{home}/p")]
    one = api.get(f"/api/decisions/{did}", headers=H).json()
    assert one["status"] == "answered" and one["sha256"] == hashlib.sha256(before).hexdigest()
    assert (d / f"{did}.json").read_bytes() == before
    _toml(tmp_path, monkeypatch, "")                     # without the setting: no folder filter shows it
    assert did not in run(d, "list", "--folder", f"{home}/p").stdout and did in run(d, "list", "--all").stdout
    assert api.get("/api/decisions", params={"folder": f"{home}/p"}, headers=H).json()["decisions"] == []
    assert api.get("/api/decisions", headers=H).json()["decisions"][0]["folder"] is None


# --- the API -----------------------------------------------------------------------------

@pytest.fixture
def api_dir(tmp_path, monkeypatch, home) -> tuple[TestClient, Path]:
    _toml(tmp_path, monkeypatch, "")
    d = tmp_path / "state" / "decisions"
    d.mkdir(parents=True)
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))), d


def test_api_folder_parameter(api_dir, home):
    api, d = api_dir
    a, b = "20261111-120000-00000a", "20261111-120000-00000b"
    fl = "20261111-120000-00000c"
    (d / f"{a}.json").write_text(json.dumps(_decision(a, f"{home}/p")))
    (d / f"{b}.json").write_text(json.dumps(_decision(b, "/srv/x")))
    # a flag expires 15 days after it was posted: dated from now, so the test does not expire with it
    created = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    (d / f"{fl}.json").write_text(json.dumps({"kind": "flag", "asked_by": {"phase": "p", "step": "1"},
                                               "chosen": "c", "why": "w", "folder": f"{home}/p/s",
                                               "id": fl, "created": created}))
    j = api.get("/api/decisions", headers=H).json()
    assert {x["id"]: x["folder"] for x in j["decisions"]} == {a: f"{home}/p", b: "/srv/x"} and j["open"] == 2
    assert j["flags"][0]["folder"] == f"{home}/p/s"
    j = api.get("/api/decisions", params={"folder": f"{home}/p/"}, headers=H).json()
    assert [x["id"] for x in j["decisions"]] == [a] and j["open"] == 1 and [x["id"] for x in j["flags"]] == [fl]
    j = api.get("/api/decisions", params={"folder": "/srv"}, headers=H).json()
    assert [x["id"] for x in j["decisions"]] == [b] and j["flags"] == []


@pytest.mark.parametrize("q", ["folder=relative%2Fsecret-word", "folder=", "folder=%7E%2Fsecret-word",
                               "folder=%2Fa%0Asecret-word", "folder=%2F" + "a" * 1100,
                               "folder=%2Fa&folder=%2Fsecret-word"])
def test_api_bad_folder_is_422_without_echo(api_dir, q):
    api, _ = api_dir
    r = api.get(f"/api/decisions?{q}", headers=H)
    assert r.status_code == 422 and "secret-word" not in r.text and "aaaa" not in r.text, r.text
    assert r.json()["detail"].startswith("invalid folder")


def test_the_filter_runs_before_the_cap(api_dir, home, monkeypatch):
    """Newer decisions of other folders never push a folder's older ones out of the list."""
    api, d = api_dir
    monkeypatch.setattr(store, "LIST_MAX", 3)
    mine = [f"20261101-12000{i}-00000{i}" for i in range(2)]
    for did in mine:
        (d / f"{did}.json").write_text(json.dumps(_decision(did, f"{home}/p")))
    for i in range(5):
        did = f"20261111-12000{i}-0000a{i}"
        (d / f"{did}.json").write_text(json.dumps(_decision(did, "/srv/other")))
    assert len(api.get("/api/decisions", headers=H).json()["decisions"]) == 3  # unfiltered: the cap as before
    j = api.get("/api/decisions", params={"folder": f"{home}/p"}, headers=H).json()
    assert sorted(x["id"] for x in j["decisions"]) == mine
    for i in range(3):
        did = f"20261102-12000{i}-0000b{i}"
        (d / f"{did}.json").write_text(json.dumps(_decision(did, f"{home}/p")))
    assert len(api.get("/api/decisions", params={"folder": f"{home}/p"}, headers=H).json()["decisions"]) == 3


# --- the setting -------------------------------------------------------------------------

def test_unfiled_folder_setting(tmp_path, monkeypatch):
    _toml(tmp_path, monkeypatch, '[decisions]\nunfiled_folder = "/home/u/p//"\n')
    assert config.value("decisions.unfiled_folder") == "/home/u/p"
    for bad in ('"~/p"', '"rel/p"', "3"):
        _toml(tmp_path, monkeypatch, f"[decisions]\nunfiled_folder = {bad}\n")
        with pytest.raises(ConfigError, match="decisions.unfiled_folder"):
            config.validate_all()
    _toml(tmp_path, monkeypatch, '[decisions]\nother = "/x"\n')
    with pytest.raises(ConfigError, match="unknown key"):
        config.validate_all()
    _toml(tmp_path, monkeypatch, "")
    assert config.value("decisions.unfiled_folder") is None
