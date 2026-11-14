"""P47, P57, P59: nothing tracked here names a private machine, host, person, path or device.

Every published file (``ALLOW`` below), tests and
fixtures included, is matched line by line, and by its path, against the private deny list
(``tests/deny.py``). The patterns live outside the repo's tracked files, so this file holds none and
is scanned like any other. Without the deny file (a public checkout) the scan skips and says why.
Free text that no pattern finds is checked by reading, not here.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests import deny

REPO = deny.REPO
# The published paths (a public/ tree, where one exists, is checked by the publishing tool itself).
ALLOW = ["backend/panescope", "backend/tests", "backend/hatch_build.py", "backend/requirements.txt",
         "backend/pytest.ini", "frontend", "pyproject.toml", "bin/build-wheel", "bin/dev-backend",
         ".github/workflows/ci.yml", "deploy/test-vm"]
NOT = ("frontend/phase0/",)
# Untracked build output and caches, skipped when there is no git index to ask.
SKIP_DIRS = {"node_modules", "dist", ".venv", "__pycache__", ".pytest_cache", ".vite", "coverage"}


def _git_files() -> list[str] | None:
    try:
        top = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, check=True, timeout=30).stdout.strip()
        if Path(top).resolve() != REPO:
            return None
        out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--", *ALLOW], capture_output=True,
                             check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [p for p in out.decode().split("\0") if p]


def _walk_files() -> list[str]:
    out: list[str] = []
    for a in ALLOW:
        p = REPO / a
        if p.is_file():
            out.append(a)
        for d, dirs, files in os.walk(p):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            out += [str((Path(d) / f).relative_to(REPO)) for f in files]
    return out


def allowed_files() -> list[str]:
    files = _git_files()
    files = _walk_files() if files is None else files
    return sorted(f for f in set(files) if not f.startswith(NOT) and (REPO / f).is_file())


@pytest.fixture(scope="module")
def pattern():
    p = deny.load()
    if p is None:
        pytest.skip(deny.skip_reason())
    return p


def test_reads_the_whole_allow_list():
    files = allowed_files()
    for a in ALLOW:
        assert any(f == a or f.startswith(a + "/") for f in files), a
    assert "backend/tests/test_fixture_privacy.py" in files and "frontend/src/mock/system.ts" in files
    assert not any(f.startswith(NOT) for f in files)


def test_no_file_on_the_allow_list_names_a_private_name(pattern):
    hits = []
    for f in allowed_files():
        if pattern.search(f):
            hits.append(f"{f}: (path)")
        data = (REPO / f).read_bytes()
        if b"\0" in data[:8192]:
            continue  # binary, as git grep -I
        for i, line in enumerate(data.decode(errors="replace").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{f}:{i}: {line.strip()[:120]}")
    assert hits == []


def test_parse_reads_the_format():
    text = "# comment\n\n  alpha  \nbe+ta\n#gamma\n"
    assert deny.parse(text) == ["alpha", "be+ta"]
    p = deny.compile_all(deny.parse(text))
    assert p.search("x ALPHA y") and p.search("beeeta") and not p.search("gamma")
    with pytest.raises(ValueError, match="no pattern"):
        deny.parse("# only a comment\n")
    with pytest.raises(ValueError, match="bad deny pattern"):
        deny.parse("ok\n(unclosed\n")


def test_deny_file_env_and_skip_reason(tmp_path, monkeypatch):
    f = tmp_path / "deny.txt"
    monkeypatch.setenv(deny.ENV, str(f))
    assert deny.deny_file() == f and deny.load() is None and str(f) in deny.skip_reason()
    f.write_text("secretname\n")
    assert deny.load().search("a SecretName here")


@pytest.mark.parametrize("s", ["/home/alice", "build-box", "NVIDIA Demo GPU 24GB", "Projects/webapp", "GPU_1",
                               "192.0.2.10", "alice-laptop", "demo", "shop-api-1", "/srv/media"])
def test_the_invented_names_pass(pattern, s):
    """The P57 map's names stay usable: the deny list is not so broad that it refuses them."""
    assert not pattern.search(s)
