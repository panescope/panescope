"""Folder suggestions for the new-session dialog (``GET /api/sessions/dirs``).

The route reads folder names under the home folder, so its confinement is the point: it may offer only
what ``POST /api/sessions`` accepts as a directory (``_resolve_cwd``, D61), and anything else is an empty
list that never tells whether a path exists.
"""
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.routers import sessions
from panescope.routers.sessions import _accepted, suggest_dirs
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A home folder, a projects root and an outside folder, side by side under tmp_path."""
    home, root, outside, other = (tmp_path / n for n in ("home", "root", "outside", "other"))
    for d in ("work/alpha", "work/Beta", "work/.hid", "work/gamma/deep"):
        (home / d).mkdir(parents=True)
    (home / "work" / "file.txt").write_text("x")
    (home / "work" / "alphafile").write_text("x")
    (outside / "secret").mkdir(parents=True)
    (other / "x").mkdir(parents=True)
    (home / "out").symlink_to(outside)             # a symlink out of the home folder
    (home / "inlink").symlink_to(home / "work")    # a symlink that stays inside
    (home / "work" / "loop").symlink_to(home / "work" / "loop")   # a link to itself
    (root / "proj" / "sub").mkdir(parents=True)
    (root / "data").symlink_to(outside)            # a symlink inside a projects root: offered (D61)
    (tmp_path / "rootx" / "y").mkdir(parents=True)  # a sibling with the root's name as a prefix
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sessions, "HOME", home)
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(root))
    return tmp_path


def check(text: str) -> list[str]:
    """``suggest_dirs`` plus the property itself: every offer is accepted by the create route, in the
    form the dialog sends it (``expandHome``: a leading ``~/`` becomes the home folder)."""
    got = suggest_dirs(text)
    home = str(sessions.HOME).rstrip("/")
    for p in got:
        sent = home + p[1:] if p.startswith("~/") else p
        assert _accepted(sent) is not None, p
    return got


# --- what is offered --------------------------------------------------------------------------------

def test_home_folders(world):
    assert check("~/") == ["~/inlink", "~/work"]   # "out" leads out of the home folder
    assert check(f"{world}/home/w") == [f"{world}/home/work"]


def test_start_of_name_and_case_insensitive_order(world):
    assert check("~/work/") == ["~/work/alpha", "~/work/Beta", "~/work/gamma"]
    assert check("~/work/a") == ["~/work/alpha"]   # a file with the same start is not a folder
    assert check("~/work/gamma/") == ["~/work/gamma/deep"]
    assert check("~/inlink/") == ["~/inlink/alpha", "~/inlink/Beta", "~/inlink/gamma"]


def test_hidden_only_when_typed_with_a_dot(world):
    assert "~/work/.hid" not in check("~/work/")
    assert check("~/work/.") == ["~/work/.hid"]


def test_symlink_inside_projects_root_is_offered(world):
    root = f"{world}/root"
    assert check(f"{root}/") == [f"{root}/data", f"{root}/proj"]
    assert check(f"{root}/data/") == [f"{root}/data/secret"]   # D61: lexical inside the root
    assert check(f"{root}/proj/") == [f"{root}/proj/sub"]


@pytest.fixture
def home_root(world, monkeypatch):
    """The projects root under the home folder, configured in the "~" form (this instance's default)."""
    home = world / "home"
    proj = home / "Projects"
    (proj / "p1").mkdir(parents=True)
    (proj / "ext").symlink_to(world / "outside")   # a symlink out of the home folder, inside the root
    (proj / "ext2").symlink_to("/")
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", "~/Projects")
    return home


def test_symlink_in_root_under_home_offered_in_tilde_form(home_root):
    assert check("~/Projects/") == ["~/Projects/ext", "~/Projects/ext2", "~/Projects/p1"]
    assert check(f"{home_root}/Projects/") == [f"{home_root}/Projects/{n}" for n in ("ext", "ext2", "p1")]
    assert check("~/Projects/e") == ["~/Projects/ext", "~/Projects/ext2"]
    assert check("~/Projects/ext/") == ["~/Projects/ext/secret"]          # one level inside the link
    assert check(f"{home_root}/Projects/ext/") == [f"{home_root}/Projects/ext/secret"]
    assert "~/Projects/ext2/etc" in check("~/Projects/ext2/e")             # D61: lexical inside the root


@pytest.mark.parametrize("text", ["~/Projects/ext/../", "~/Projects//ext/", "~/Projects/../out/", "~/Projectsx/",
                                  "~/out/", "~/Projects/missing/", "~/Projects/ext/secret/../../"])
def test_tilde_root_refusals_stay_empty(home_root, text):
    assert suggest_dirs(text) == []


def test_create_accepts_the_tilde_form_of_a_symlink_inside_a_root(home_root):
    # The dialog sends "~/..." as typed when it does not know the home folder: the create call judges it
    # as the absolute form, lexically inside the root (D61), and nothing more.
    h = str(home_root)
    assert _accepted("~/Projects/ext") == f"{h}/Projects/ext"
    assert _accepted("~/Projects/ext/secret") == f"{h}/Projects/ext/secret"
    assert _accepted("~/Projects/p1") == f"{h}/Projects/p1"
    assert _accepted("~") == h
    for refused in ("~/Projects/ext/..", "~/Projects//ext", "~/Projects/../out", "~/out", "~/Projectsx",
                    "~/Projects/missing", "~/Projects/ext/secret/../..", "~nosuchuser/Projects/ext"):
        assert _accepted(refused) is None, refused


def test_match_after_many_other_names_is_found(world, monkeypatch):
    big = world / "home" / "big"
    for i in range(30):
        (big / f"a{i:02d}").mkdir(parents=True)
    (big / "zz").mkdir()
    monkeypatch.setattr(sessions, "MAX_SCAN", 5)   # only names that match the typed start count
    assert check("~/big/z") == ["~/big/zz"]
    monkeypatch.setattr(sessions, "MAX_READ", 3)   # the hard bound on names read still holds
    assert len(suggest_dirs("~/big/")) <= 3


def test_files_never_hide_the_folders(world, monkeypatch):
    big = world / "home" / "big"
    (big / "zz").mkdir(parents=True)
    for i in range(200):
        (big / f"file{i:03d}").write_text("")
    monkeypatch.setattr(sessions, "MAX_SCAN", 5)   # the bound counts folders, not the files beside them
    assert check("~/big/") == ["~/big/zz"]


def test_at_most_fifty(world):
    many = world / "home" / "many"
    for i in range(80):
        (many / f"d{i:03d}").mkdir(parents=True)
    got = check("~/many/")
    assert len(got) == 50 and got == sorted(got) and got[0] == "~/many/d000"


# --- what is never offered: all give an empty list --------------------------------------------------

@pytest.mark.parametrize("text", [
    "/etc/", "/", "/e", "/proc/self/", "/root/",                       # outside the home folder and the roots
    "~/out/", "~/out/s", "~/o/",                                       # a symlink out of the home folder
    "~/../", "~/work/../", "~/work/..", "~/work/../../other/", "~/./work/",   # .. and .
    "~/work\0/", "~/\0", "\0/",                                        # a NUL
    "~/" + "a/" * 2100, "~/" + "a" * 5000, "/" + "x" * 300 + "/",      # very long paths and names
    "~/work/file.txt/", "~/work/alphafile/",                           # a file instead of a folder
    "~/missing/", "~/work/loop/",                                      # missing; a link loop
    "work/", "home/", "", "~", "alpha",                                # relative, empty, no folder typed
    "~nobody-such-user/", "~root/",                                    # another user's home
])
def test_refused_gives_empty(world, text):
    assert suggest_dirs(text) == []


def test_outside_listed_by_path(world):
    for d in ("outside", "other", "rootx"):
        assert suggest_dirs(f"{world}/{d}/") == []
    assert suggest_dirs(f"{world}/home/out/") == []
    assert suggest_dirs(f"{world}/root/../other/") == []
    assert suggest_dirs(f"{world}/root/proj/../../other/") == []
    assert suggest_dirs(f"{world}/root//proj/") == []          # D48: an empty component
    assert suggest_dirs(f"{world}/roo") == []                   # the root's parent is not listed


def test_out_link_not_offered_from_its_parent(world):
    assert all("out" not in Path(p).name for p in check("~/"))
    assert check("~/ou") == []


def test_unreadable_folder_gives_empty(world):
    locked = world / "home" / "locked"
    (locked / "x").mkdir(parents=True)
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK):
            pytest.skip("running as root: permissions do not apply")
        assert suggest_dirs("~/locked/") == []
    finally:
        locked.chmod(0o755)


# --- the route ---------------------------------------------------------------------------------------

@pytest.fixture
def client(world):
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))


def test_route_answers(client, world):
    r = client.get("/api/sessions/dirs", params={"path": "~/work/"}, headers=GOOD)
    assert r.status_code == 200
    assert r.json() == {"dirs": ["~/work/alpha", "~/work/Beta", "~/work/gamma"]}


@pytest.mark.parametrize("path", ["/etc/", "/nonexistent-folder-xyz/", "~/missing/", "~/out/", "~/work/file.txt/",
                                  "a" * 10000, "~/\x00", ""])
def test_route_never_tells_whether_a_path_exists(client, path):
    r = client.get("/api/sessions/dirs", params={"path": path}, headers=GOOD)
    assert r.status_code == 200 and r.json() == {"dirs": []}
    assert path not in r.text or path == ""


def test_route_without_path(client):
    r = client.get("/api/sessions/dirs", headers=GOOD)
    assert r.status_code == 200 and r.json() == {"dirs": []}
