"""P30: the wheel carries the SPA, and the hatch hook refuses one without it.

* ``test_hook_*`` build a wheel from a copy of the package with the hatchling in
  ``.build-venv/`` (made by ``bin/build-wheel``); skipped when that venv is missing.
* ``test_wheel_installs_and_serves`` is ``slow`` (deselected by default, ``pytest -m slow``):
  it pip-installs the wheel that ``bin/build-wheel`` left in ``dist/`` (or ``$PANESCOPE_WHEEL``)
  into a temp venv, which downloads the dependencies; skipped when there is no wheel or no
  network. The served panel uses this run's private tmux socket and env from conftest.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from panescope import __version__

from .conftest import SECRET

ROOT = Path(__file__).resolve().parents[2]
BUILD_PY = ROOT / ".build-venv" / "bin" / "python"
WHEEL_NAME = f"panescope-{__version__}-py3-none-any.whl"


def _copy_source(dst: Path) -> None:
    shutil.copy2(ROOT / "pyproject.toml", dst / "pyproject.toml")
    (dst / "backend").mkdir()
    shutil.copy2(ROOT / "backend" / "hatch_build.py", dst / "backend" / "hatch_build.py")
    shutil.copytree(ROOT / "backend" / "panescope", dst / "backend" / "panescope",
                    ignore=shutil.ignore_patterns("dist"))  # web/dist: the SPA, absent in a source tree


def _build(src: Path, out: Path) -> subprocess.CompletedProcess:
    return subprocess.run([str(BUILD_PY), "-m", "build", "--wheel", "--no-isolation", "--outdir", str(out), "."],
                          cwd=src, capture_output=True, text=True, timeout=180)


needs_hatchling = pytest.mark.skipif(not BUILD_PY.exists(), reason="no .build-venv (run bin/build-wheel once)")


@needs_hatchling
def test_hook_refuses_a_wheel_without_the_spa(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _copy_source(src)
    assert not (src / "backend/panescope/web/dist").exists()
    r = _build(src, tmp_path / "out")
    assert r.returncode != 0
    assert "backend/panescope/web/dist/index.html not found" in r.stdout + r.stderr
    assert not list(tmp_path.glob("out/*.whl"))


@needs_hatchling
def test_hook_accepts_the_spa_and_the_wheel_carries_it_without_caches(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    _copy_source(src)
    dist = src / "backend/panescope/web/dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id=root></div>")
    (dist / "assets" / "index-abc.js").write_text("1")
    pyc = src / "backend/panescope/__pycache__"
    pyc.mkdir(exist_ok=True)
    (pyc / "stray.cpython-313.pyc").write_bytes(b"x")
    r = _build(src, tmp_path / "out")
    assert r.returncode == 0, r.stdout + r.stderr
    names = zipfile.ZipFile(tmp_path / "out" / WHEEL_NAME).namelist()
    assert "panescope/web/dist/index.html" in names
    assert "panescope/web/dist/assets/index-abc.js" in names
    assert "panescope/system/memory_helper.py" in names  # the root helper, installed from the package
    assert not [n for n in names if "__pycache__" in n or n.endswith(".pyc")]
    assert not [n for n in names if n.startswith(("tests/", "backend/", "data/")) or "hatch_build" in n]
    # the copy is no git checkout: the build info says so instead of borrowing another repo's HEAD
    assert "GIT_HASH = None" in zipfile.ZipFile(tmp_path / "out" / WHEEL_NAME).read("panescope/_build.py").decode()
    assert not (src / "backend/panescope/_build.py").exists()  # written into the wheel only


@needs_hatchling
@pytest.mark.parametrize("readme", ["README.md", "public/README.md", None])
def test_metadata_licence_urls_and_the_readme_of_either_layout(tmp_path, readme):
    """README.md at the root, else public/README.md; a bare copy has none."""
    src = tmp_path / "src"
    src.mkdir()
    _copy_source(src)
    (src / "backend/panescope/web/dist").mkdir(parents=True)
    (src / "backend/panescope/web/dist/index.html").write_text("<!doctype html>")
    if readme:
        (src / readme).parent.mkdir(parents=True, exist_ok=True)
        (src / readme).write_text("# Panescope\n\nThe long description.\n")
    r = _build(src, tmp_path / "out")
    assert r.returncode == 0, r.stdout + r.stderr
    whl = zipfile.ZipFile(tmp_path / "out" / WHEEL_NAME)
    meta = whl.read(f"panescope-{__version__}.dist-info/METADATA").decode()
    assert "License-Expression: AGPL-3.0-only" in meta
    assert "Project-URL: Source, https://github.com/panescope/panescope" in meta
    assert "private" not in meta.split("\n\n", 1)[0].lower()
    if readme:
        assert "Description-Content-Type: text/markdown" in meta and meta.endswith("The long description.\n")
    else:
        assert "Description-Content-Type: " not in meta


def _set_author(src: Path, author: str, contact: str) -> None:
    """Rewrites the two values of ``[tool.panescope]`` in the copied pyproject.toml."""
    p = src / "pyproject.toml"
    text, n = re.subn(r'(?m)^author = ".*"\ncontact = ".*"$', f'author = "{author}"\ncontact = "{contact}"', p.read_text())
    assert n == 1
    p.write_text(text)


@needs_hatchling
@pytest.mark.parametrize("author, contact, line", [
    ("Alice Example", "alice@example.org", "Author-email: Alice Example <alice@example.org>"),
    ("{" + "{AUTHOR}}", "{" + "{CONTACT}}", None),      # a tree whose values are not filled in
    ("Alice Example", "{" + "{CONTACT}}", None),
    ("Alice Example", "", None),
])
def test_metadata_author_only_when_both_values_are_filled(tmp_path, author, contact, line):
    src = tmp_path / "src"
    src.mkdir()
    _copy_source(src)
    _set_author(src, author, contact)
    (src / "backend/panescope/web/dist").mkdir(parents=True)
    (src / "backend/panescope/web/dist/index.html").write_text("<!doctype html>")
    r = _build(src, tmp_path / "out")
    assert r.returncode == 0, r.stdout + r.stderr
    head = zipfile.ZipFile(tmp_path / "out" / WHEEL_NAME).read(
        f"panescope-{__version__}.dist-info/METADATA").decode().split("\n\n", 1)[0]
    if line:
        assert line in head.splitlines()
    else:
        assert "Author" not in head and "{" not in head


def _git_hash(path: Path) -> str | None:
    """hatch_build.git_hash, run with .build-venv's python (the hook imports hatchling)."""
    out = subprocess.run([str(BUILD_PY), "-c", "import sys; sys.path.insert(0, sys.argv[1]); "
                          "from hatch_build import git_hash; print(git_hash(sys.argv[2]))",
                          str(ROOT / "backend"), str(path)], capture_output=True, text=True, check=True, timeout=60)
    v = out.stdout.strip()
    return None if v == "None" else v


@needs_hatchling
def test_git_hash_of_a_checkout_marks_a_dirty_tree(tmp_path):
    git_hash = _git_hash
    assert git_hash(tmp_path) is None  # not a git checkout
    run = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], check=True, capture_output=True)  # noqa: E731
    run("init", "-q")
    (tmp_path / "f").write_text("1")
    run("add", "f")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
    head = subprocess.run(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert git_hash(tmp_path) == head and len(head) == 40
    (tmp_path / "f").write_text("2")
    assert git_hash(tmp_path) == head + "+dirty"
    (tmp_path / "sub").mkdir()
    assert git_hash(tmp_path / "sub") is None  # a directory inside a repo is not that repo's build root


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _get(url: str, secret: str | None) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, headers={"X-Panescope-Secret": secret, "X-Auth-Email": "op@example.test"} if secret else {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


OFFLINE = re.compile(r"NewConnectionError|Temporary failure in name resolution|Network is unreachable|"
                     r"Failed to establish a new connection|No matching distribution found")


@pytest.mark.slow
def test_wheel_installs_and_serves(tmp_path):
    wheel = Path(os.environ.get("PANESCOPE_WHEEL") or ROOT / "dist" / WHEEL_NAME)
    if not wheel.is_file():
        pytest.skip(f"{wheel} not found: run bin/build-wheel first")
    names = zipfile.ZipFile(wheel).namelist()
    assert "panescope/web/dist/index.html" in names
    assert not [n for n in names if "__pycache__" in n or n.endswith(".pyc") or n.startswith(("tests/", "data/"))]

    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=120)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV")}
    r = subprocess.run([str(venv / "bin/python"), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                        str(wheel)], capture_output=True, text=True, timeout=600, env=env, cwd=tmp_path)
    if r.returncode != 0 and OFFLINE.search(r.stdout + r.stderr):
        pytest.skip("pip could not reach the package index")
    assert r.returncode == 0, r.stdout + r.stderr

    exe = venv / "bin" / "panescope"
    out = subprocess.run([str(exe), "version"], capture_output=True, text=True, timeout=60, env=env, cwd=tmp_path)
    assert out.returncode == 0 and out.stdout.strip() == __version__, out
    where = subprocess.run([str(venv / "bin/python"), "-c", "import panescope; print(panescope.__file__)"],
                           capture_output=True, text=True, timeout=60, env=env, cwd=tmp_path).stdout
    assert where.startswith(str(venv)), where  # the installed copy, not backend/

    port = _free_port()
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[server]\nport = {port}\n')  # [web] spa defaults to true; secret/origin/tmux from env
    env["PANESCOPE_CONFIG"] = str(cfg)
    log = open(tmp_path / "serve.log", "w")
    proc = subprocess.Popen([str(exe), "serve"], stdout=log, stderr=subprocess.STDOUT, env=env, cwd=tmp_path)
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 30
        while True:
            assert proc.poll() is None, (tmp_path / "serve.log").read_text()
            try:
                status, headers, body = _get(base + "/", SECRET)
                break
            except (urllib.error.URLError, ConnectionError, OSError):
                if time.monotonic() > deadline:
                    raise AssertionError("serve did not answer: " + (tmp_path / "serve.log").read_text())
                time.sleep(0.3)
        assert status == 200 and b'<div id="root">' in body, (status, body[:200])
        assert headers.get("cache-control") == "no-cache"
        asset = re.search(rb'src="/(assets/[^"]+\.js)"', body).group(1).decode()
        s, h, _ = _get(f"{base}/{asset}", SECRET)
        assert s == 200 and "immutable" in h.get("cache-control", "")
        assert _get(base + "/system", SECRET)[2] == body          # client-side route → index.html
        assert _get(base + "/", None)[0] == 401                   # D8: no header, no SPA
        s, _, health = _get(base + "/api/health", SECRET)
        assert s == 200 and "build" in json.loads(health)  # the commit of dist/'s wheel
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        log.close()
