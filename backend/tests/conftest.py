"""Test setup. Everything tmux runs on a PRIVATE server (a per-run ``-L`` socket).

Isolation happens at import time, before any app module is imported:

* ``TMUX`` / ``TMUX_PANE`` are dropped (inside a tmux pane, a bare ``tmux`` would
  otherwise talk to the user's server through ``$TMUX``);
* ``TMUX_TMPDIR`` points at a fresh temp dir, so even a stray bare ``tmux`` call
  resolves its socket there, never to ``/tmp/tmux-<uid>/default``;
* ``PANESCOPE_TMUX_SOCKET=pstest-<hex>`` selects the private server for the app
  (``cli.base_argv()`` / ``bridge.TMUX``); tests must build tmux commands from
  ``cli.base_argv()`` too.

The server is started with ``exit-empty off`` and removed at the end of the run
with ``tmux -L <name> kill-server`` (never by PID, never the default socket).
"""
import atexit
import os
import secrets
import shutil
import subprocess
import tempfile

import pytest

SECRET = "t" * 40
ORIGIN = "https://panescope.example.test"
os.environ["PANESCOPE_SECRET"] = SECRET
# P18: never read the user's ~/.config/panescope/panescope.toml; an empty toml = defaults.
if "_PANESCOPE_TEST_CONFIG" not in os.environ:
    _cfg_dir = tempfile.mkdtemp(prefix="panescope-config-")
    os.environ["_PANESCOPE_TEST_CONFIG"] = os.environ["PANESCOPE_CONFIG"] = os.path.join(_cfg_dir, "panescope.toml")
    open(os.environ["PANESCOPE_CONFIG"], "w").close()
    atexit.register(shutil.rmtree, _cfg_dir, ignore_errors=True)
os.environ["PANESCOPE_ALLOWED_ORIGIN"] = ORIGIN
# P31: anything that falls back to the default state dir lands in a throwaway dir, never ~/.local/state.
if "_PANESCOPE_TEST_STATE_HOME" not in os.environ:
    os.environ["_PANESCOPE_TEST_STATE_HOME"] = os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(prefix="panescope-state-")
    atexit.register(shutil.rmtree, os.environ["XDG_STATE_HOME"], ignore_errors=True)
# Apps started in tests never run the process recorder (it would write backend/data/);
# recorder tests build their own Recorder on a tmp_path DB.
os.environ["PANESCOPE_RECORDER"] = "0"
# ... nor the storage scheduler (D42), and their scan store is a throwaway dir, never backend/data/.
os.environ["PANESCOPE_STORAGE"] = "0"
# Tests never touch the real VS Code unit or socket (fake systemctl that fails,
# a socket path that does not exist); code tests build their own manager on tmp_path.
os.environ["PANESCOPE_CODE"] = "0"
os.environ["PANESCOPE_CODE_SYSTEMCTL"] = "false"
os.environ["PANESCOPE_CODE_SOCKET"] = "/nonexistent/panescope-code-test.sock"
if "_PANESCOPE_TEST_STORAGE_DIR" not in os.environ:
    os.environ["_PANESCOPE_TEST_STORAGE_DIR"] = os.environ["PANESCOPE_STORAGE_DIR"] = tempfile.mkdtemp(prefix="panescope-storage-")
    atexit.register(shutil.rmtree, os.environ["PANESCOPE_STORAGE_DIR"], ignore_errors=True)

# The projects root and the overrides store are throwaway too — tests never
# touch the real ~/Projects or backend/data/projects.json.
if "_PANESCOPE_TEST_PROJECTS_ROOT" not in os.environ:
    os.environ["_PANESCOPE_TEST_PROJECTS_ROOT"] = os.environ["PANESCOPE_PROJECTS_ROOT"] = tempfile.mkdtemp(prefix="panescope-projects-")
    os.environ["PANESCOPE_PROJECTS_STATE"] = os.path.join(tempfile.mkdtemp(prefix="panescope-pstate-"), "projects.json")
    atexit.register(shutil.rmtree, os.environ["PANESCOPE_PROJECTS_ROOT"], ignore_errors=True)

# --- private tmux server -------------------------------------------------------------
for _k in ("TMUX", "TMUX_PANE"):
    os.environ.pop(_k, None)
# Idempotent: this module may be imported twice (as ``conftest`` and ``tests.conftest``).
_FIRST = "_PANESCOPE_TEST_TMUX" not in os.environ
if _FIRST:
    os.environ["TMUX_TMPDIR"] = tempfile.mkdtemp(
        prefix="pt-", dir="/tmp" if len(tempfile.gettempdir()) > 40 else None)  # socket paths max ~100 chars
    os.environ["PANESCOPE_TMUX_SOCKET"] = f"pstest-{secrets.token_hex(4)}"
    os.environ["_PANESCOPE_TEST_TMUX"] = "1"
_TMPDIR = os.environ["TMUX_TMPDIR"]
SOCKET = os.environ["PANESCOPE_TMUX_SOCKET"]
_local_tmux = os.path.expanduser("~/.local/bin/tmux")
if "PANESCOPE_TMUX_BIN" not in os.environ and os.access(_local_tmux, os.X_OK):
    os.environ["PANESCOPE_TMUX_BIN"] = _local_tmux
# Apps started in tests only watch/act on throwaway sessions (a second fence).
os.environ.setdefault("PANESCOPE_TMUX_SCOPE", "^pstest-")

from fastapi.testclient import TestClient  # noqa: E402

from panescope.config import Settings  # noqa: E402
from panescope.main import create_app  # noqa: E402
from panescope.tmux import cli  # noqa: E402
from panescope import web as _web  # noqa: E402

# P30: after bin/build-wheel the source tree holds web/dist; tests see a clean tree (no packaged
# SPA) unless they point PACKAGED somewhere themselves (test_state_paths.py).
_web.PACKAGED = os.path.join(tempfile.gettempdir(), "panescope-test-no-packaged-spa")

assert cli.TMUX_SOCKET == SOCKET and cli.base_argv()[1:] == ["-L", SOCKET]
cli.require_supported_tmux()


def _private(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([*cli.base_argv(), *args], capture_output=True, text=True,
                          env=cli.child_env(), timeout=10)


_conf = os.path.expanduser("~/.tmux.conf")
if _FIRST:
    _r = subprocess.run([*cli.base_argv(), *(["-f", _conf] if os.path.exists(_conf) else []),
                         "start-server", ";", "set-option", "-s", "exit-empty", "off"],
                        capture_output=True, text=True, env=cli.child_env(), timeout=10)
    assert _r.returncode == 0, _r.stderr
_sock = _private("display-message", "-p", "#{socket_path}").stdout.strip()
assert _sock.startswith(_TMPDIR + "/"), f"tmux socket {_sock!r} is not private"


def _teardown() -> None:
    _private("kill-server")  # our private server only
    shutil.rmtree(_TMPDIR, ignore_errors=True)


if _FIRST:
    atexit.register(_teardown)



@pytest.fixture
def client():
    return TestClient(create_app(Settings(secret=SECRET, allowed_origin=ORIGIN)))
