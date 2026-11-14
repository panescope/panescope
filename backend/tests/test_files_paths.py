"""D48/D49/D54 path rules (panescope.files.paths): pure, exhaustive. Never touches ~/Projects."""
import os
from pathlib import Path

import pytest

from panescope.files import paths
from panescope.files.paths import PathError, is_git_internal, name_ok, resolve, validate_rel


@pytest.fixture(autouse=True)
def root(tmp_path, monkeypatch):
    r = tmp_path / "root"
    r.mkdir()
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    return r


def test_conftest_never_points_at_real_projects():
    # The session-wide default set by conftest is a throwaway temp dir.
    assert os.environ["_PANESCOPE_TEST_PROJECTS_ROOT"] != os.path.expanduser("~/Projects")


def test_projects_root_follows_env(root, monkeypatch):
    assert paths.projects_root() == root
    monkeypatch.delenv("PANESCOPE_PROJECTS_ROOT")
    assert paths.projects_root() == Path(os.path.expanduser("~/Projects"))
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", "~/x")
    assert paths.projects_root() == Path(os.path.expanduser("~/x"))


GOOD = ["", "a", "a/b", "a b/c d", "ü/ñ", "a\\b", "..a", "a..", "...", ".hidden", ".git", "%2e%2e",
        "a/%2F", "x" * 255, "é" * 127 + "x", "/".join(["a" * 255] * 16)[:4096].rstrip("/")]
BAD = [
    "..", "../a", "a/..", "a/../b", "../../etc/passwd",          # dot-dot leading, middle, trailing
    ".", "./a", "a/.", "a/./b",                                   # dot
    "/", "/etc", "/a/b",                                          # absolute
    "a//b", "//", "a/", "a/b/",                                   # empty components / trailing /
    "a\x00b", "\x00", "a\x01", "\x1f", "a\nb", "a\rb", "a\tb", "\x7f",  # control chars
    "x" * 256, "é" * 128, "a/" + "x" * 256,                       # component > 255 bytes
    "/".join(["a" * 200] * 21),                                   # > 4096 bytes total
]


@pytest.mark.parametrize("rel", GOOD)
def test_validate_accepts_unchanged(rel):
    assert validate_rel(rel) is rel


@pytest.mark.parametrize("rel", BAD)
def test_validate_refuses(rel):
    with pytest.raises(PathError):
        validate_rel(rel)


def test_length_boundaries():
    base = "/".join(["a" * 255] * 15 + ["a" * 254])  # 15*255 + 254 + 15 = 4094 bytes
    assert len(base + "/b") == 4096 and validate_rel(base + "/b")
    with pytest.raises(PathError):
        validate_rel(base + "/bb")  # 4097
    assert validate_rel("x" * 255)
    with pytest.raises(PathError):
        validate_rel("x" * 256)


def test_non_string_refused():
    with pytest.raises(PathError):
        validate_rel(None)  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["a.txt", "x.tmp", "notes.tmp", ".hidden", "a.panescope-x", ".env", "a b"])
def test_name_ok(name):
    assert name_ok(name) == name


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "/a", "a/", "x.panescope-1234abcd.tmp",
                                  ".f.txt.panescope-deadbeef.tmp", "a\x00", "a\x1b", "x" * 256])
def test_name_refused(name):
    with pytest.raises(PathError):
        name_ok(name)


def test_resolve_is_lexical(root):
    assert resolve("") == root
    assert resolve("a/b") == root / "a" / "b"
    (root / "ln").symlink_to("/etc")
    assert resolve("ln/passwd") == root / "ln" / "passwd"  # not realpath'd
    with pytest.raises(PathError):
        resolve("../x")


def test_real_follows_links(root, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (root / "ln").symlink_to(out)
    assert paths.real("ln") == out.resolve()


@pytest.mark.parametrize("rel,expected", [
    (".git", True), (".git/config", True), ("a/.git", True), ("a/.git/hooks/x", True),
    ("", False), ("a", False), (".gitignore", False), (".github/x", False), ("a.git/x", False), ("git", False),
])
def test_is_git_internal(rel, expected):
    assert is_git_internal(rel) is expected


def test_helpers():
    assert paths.parent_rel("a/b/c") == "a/b" and paths.parent_rel("a") == ""
    assert paths.last_component("a/b/c") == "c" and paths.last_component("a") == "a"
