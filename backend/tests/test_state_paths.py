"""P31 state in XDG dirs, P30 [web] spa, P32 [server] bind/port."""
import re
from pathlib import Path

import pytest

from panescope import config, web
from panescope.config import ConfigError, value
from panescope.procs import recorder
from panescope.projects import overrides
from panescope.routers.storage import StorageConfig
from panescope.storage import scheduler

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "backend" / "panescope"
FEATURE_ENV = ("PANESCOPE_RECORDER_DB", "PANESCOPE_STORAGE_DIR", "PANESCOPE_PROJECTS_STATE")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    """Point PANESCOPE_CONFIG at a toml (text or an existing path); drop the conftest's per-feature env."""
    for k in FEATURE_ENV:
        monkeypatch.delenv(k, raising=False)

    def use(text: str | None = None, path: Path | None = None):
        if path is None:
            path = tmp_path / "panescope.toml"
            path.write_text(text or "")
        monkeypatch.setenv("PANESCOPE_CONFIG", str(path))
        config.reload()
        config.validate_all()

    yield use
    monkeypatch.undo()
    config.reload()


def _three() -> tuple[Path, Path, Path]:
    return recorder.db_path_from_env(), StorageConfig.from_env().dir, overrides.state_path()


def test_defaults_under_fake_home(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("PANESCOPE_STORAGE_MOUNTS", "/")  # skip mount auto-detection
    cfg()
    s = tmp_path / "home" / ".local" / "state" / "panescope"
    assert config.state_dir() == s
    assert _three() == (s / "recorder.sqlite", s / "storage", s / "projects.json")
    assert not s.exists()  # resolving never creates anything


@pytest.mark.parametrize("xdg, sub", [("{t}/xdg", "xdg"), ("relative/dir", "home/.local/state"), ("", "home/.local/state")])
def test_xdg_state_home(cfg, tmp_path, monkeypatch, xdg, sub):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_STATE_HOME", xdg.format(t=tmp_path))
    cfg()
    assert config.state_dir() == tmp_path / sub / "panescope"


def test_state_dir_key_and_feature_keys_win(cfg, tmp_path, monkeypatch):
    monkeypatch.setenv("PANESCOPE_STORAGE_MOUNTS", "/")
    cfg(f'[paths]\nstate_dir = "{tmp_path}/st"\n')
    assert _three() == (tmp_path / "st/recorder.sqlite", tmp_path / "st/storage", tmp_path / "st/projects.json")
    cfg(f'[paths]\nstate_dir = "{tmp_path}/st"\n[recorder]\ndb = "{tmp_path}/r.db"\n'
        f'[storage]\ndir = "{tmp_path}/s"\n[projects]\nstate_file = "{tmp_path}/p.json"\n')
    assert _three() == (tmp_path / "r.db", tmp_path / "s", tmp_path / "p.json")
    monkeypatch.setenv("PANESCOPE_RECORDER_DB", str(tmp_path / "env.db"))
    assert recorder.db_path_from_env() == tmp_path / "env.db"


def test_relay_toml_keeps_its_state_dir(cfg, tmp_path, monkeypatch):
    """A relay setup whose state stays in a checkout (P31) and whose nginx serves the SPA (D3): the
    three state files follow ``state_dir``, ``~`` expanded; no SPA; the default bind and port."""
    monkeypatch.setenv("PANESCOPE_STORAGE_MOUNTS", "/")
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg('[instance]\nname = "demo"\n[server]\norigin = "https://panescope.example.org"\n'
        '[paths]\nstate_dir = "~/Projects/webapp/backend/data"\n[web]\nspa = false\n')
    data = tmp_path / "Projects/webapp/backend/data"
    assert _three() == (data / "recorder.sqlite", data / "storage", data / "projects.json")
    assert value("web.spa") is False and web.spa_dir() is None
    assert (value("server.bind"), value("server.port")) == ("127.0.0.1", 8765)


def test_server_bind_port_and_spa_defaults(cfg):
    cfg()
    assert (value("server.bind"), value("server.port"), value("web.spa")) == ("127.0.0.1", 8765, True)
    cfg('[server]\nbind = "::1"\nport = 9000\n')
    assert (value("server.bind"), value("server.port")) == ("::1", 9000)


@pytest.mark.parametrize("text", [
    '[server]\nbind = "not an ip"\n', '[server]\nbind = ""\n', '[server]\nbind = 127\n',
    '[server]\nport = 0\n', '[server]\nport = 70000\n', '[server]\nport = "x"\n', '[server]\nport = true\n',
    '[web]\nspa = "maybe"\n', '[paths]\nstate_dir = 3\n', '[paths]\nnope = "x"\n',
])
def test_new_keys_reject_bad_values(cfg, text):
    with pytest.raises(ConfigError):
        cfg(text)


def test_spa_dir(cfg, tmp_path, monkeypatch):
    pkg = tmp_path / "dist"
    monkeypatch.setattr(web, "PACKAGED", str(pkg))
    cfg()
    assert web.spa_dir() is None  # no packaged SPA in a source tree
    pkg.mkdir()
    (pkg / "index.html").write_text("<p>packaged</p>")
    assert web.spa_dir() == str(pkg)
    cfg("[web]\nspa = false\n")
    assert web.spa_dir() is None
    cfg(f'[web]\nspa = false\nstatic_dir = "{tmp_path}/other"\n')
    assert web.spa_dir() == f"{tmp_path}/other"  # static_dir wins regardless of spa


def test_scheduler_inherits_cwd_and_runs_scan_by_file(tmp_path):
    from panescope.storage.store import Store
    assert scheduler.Scheduler(Store(tmp_path / "s"), mounts=[], weekly=[]).cwd is None
    argv = scheduler.default_scanner_argv("/m", "/o", 1)
    assert "-m" not in argv and Path(argv[argv.index("-I") + 1]).name == "scan.py"


_PARENTS = re.compile(r"__file__.*\.parents?\b|\.parents\[\d+\]")
_CWD_FROM_FILE = re.compile(r"cwd\s*=.*__file__")


def test_no_module_locates_data_or_cwd_from_its_own_file():
    """P31: no ``Path(__file__)...parents[N]`` (data, cwd) anywhere in the package."""
    bad = []
    for f in sorted(PKG.rglob("*.py")):
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if _PARENTS.search(line) or _CWD_FROM_FILE.search(line) or "BACKEND_DIR" in line:
                bad.append(f"{f.relative_to(REPO)}:{n}: {line.strip()}")
    assert not bad, "\n".join(bad)
