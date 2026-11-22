"""D61: ``_resolve_cwd`` accepts a cwd lexically inside the projects root (D48-valid), even
when a symlink inside the root takes it outside the home directory; the old rule stays."""
import os

import pytest
from fastapi import HTTPException

from panescope.routers.sessions import HOME, _resolve_cwd


@pytest.fixture
def root(tmp_path, monkeypatch):
    # tmp_path is under /tmp, i.e. outside the home directory: only the D61 rule can accept it.
    r = tmp_path / "root"
    (r / "proj" / "sub").mkdir(parents=True)
    out = tmp_path / "outside"
    out.mkdir()
    (r / "data").symlink_to(out)
    (r / "proj" / "f.txt").write_text("x")
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(r))
    assert not str(tmp_path.resolve()).startswith(os.path.realpath(HOME) + "/")
    return r


def test_old_rule_kept():
    assert _resolve_cwd(None) == str(HOME)
    assert _resolve_cwd("") == str(HOME)
    assert _resolve_cwd("~") == os.path.realpath(HOME)


@pytest.mark.parametrize("rel", ["", "proj", "proj/sub", "data"])
def test_inside_projects_root_accepted_lexically(root, rel):
    cwd = f"{root}/{rel}" if rel else str(root)
    assert _resolve_cwd(cwd) == cwd  # lexical, not realpath'd (data → outside stays "<root>/data")


@pytest.mark.parametrize("rel", ["proj/../proj", "../root/proj", "proj/./sub", "proj//sub", "proj/", "data/..",
                                 "proj/f.txt", "missing", "proj/\x01x"])
def test_inside_root_invalid_refused(root, rel):
    with pytest.raises(HTTPException) as e:
        _resolve_cwd(f"{root}/{rel}")
    assert e.value.status_code == 422


@pytest.mark.parametrize("cwd", ["/etc", "/tmp", "/home/alice/../../etc", "relative/path"])
def test_outside_everything_refused(root, cwd):
    with pytest.raises(HTTPException) as e:
        _resolve_cwd(cwd)
    assert e.value.status_code == 422


@pytest.mark.parametrize("form", ["~/{x}", "{home}/{x}", "~/{x}/sub", "{home}/{x}/sub", "{root}/{x}"])
def test_a_name_too_long_is_refused_not_an_error(root, form):
    # One path part over 255 characters: the file system answers "name too long"; the create call must
    # refuse it as a bad directory (422), never fail with 500.
    cwd = form.format(x="x" * 300, home=os.path.realpath(HOME), root=root)
    with pytest.raises(HTTPException) as e:
        _resolve_cwd(cwd)
    assert e.value.status_code == 422


def test_root_prefix_is_not_enough(root):
    sibling = root.parent / (root.name + "x")
    sibling.mkdir()
    with pytest.raises(HTTPException):
        _resolve_cwd(str(sibling))
