"""P18: panescope.toml + PANESCOPE_* env + defaults, validation, secret file."""
import os

import pytest

from panescope import config
from panescope.config import ConfigError, load_settings, value

from .conftest import ORIGIN, SECRET


@pytest.fixture
def toml(tmp_path, monkeypatch):
    """Write a toml, point PANESCOPE_CONFIG at it, forget the cache (before and after)."""
    path = tmp_path / "panescope.toml"

    def write(text: str):
        path.write_text(text)
        config.reload()
        return path

    monkeypatch.setenv("PANESCOPE_CONFIG", str(path))
    write("")
    yield write
    monkeypatch.undo()
    config.reload()


def test_defaults_without_file(tmp_path, monkeypatch):
    monkeypatch.setenv("PANESCOPE_CONFIG", "")
    monkeypatch.setenv("HOME", str(tmp_path))  # ~/.config/panescope/panescope.toml absent
    monkeypatch.delenv("PANESCOPE_TMUX_BIN", raising=False)
    config.reload()
    try:
        assert value("tmux.bin") == "tmux"
        assert value("netdata.url") == "http://127.0.0.1:19999"
        assert value("instance.name") is None
        assert config.instance_name()
    finally:
        monkeypatch.undo()
        config.reload()


def test_explicit_missing_file_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("PANESCOPE_CONFIG", str(tmp_path / "nope.toml"))
    config.reload()
    try:
        with pytest.raises(ConfigError, match="does not exist"):
            value("tmux.bin")
    finally:
        monkeypatch.undo()
        config.reload()


def test_toml_values_and_env_wins(toml, monkeypatch):
    toml('[instance]\nname = "box"\n[netdata]\nurl = "http://10.0.0.1:19999/"\n[storage]\nhour = 7\nweekly = ["/mnt/x"]\n')
    assert config.instance_name() == "box"
    assert value("netdata.url") == "http://10.0.0.1:19999"
    assert value("storage.hour") == 7
    assert value("storage.weekly") == ["/mnt/x"]
    monkeypatch.setenv("PANESCOPE_STORAGE_HOUR", "9")
    monkeypatch.setenv("PANESCOPE_STORAGE_WEEKLY", "/a, /b")
    assert value("storage.hour") == 9
    assert value("storage.weekly") == ["/a", "/b"]
    monkeypatch.setenv("PANESCOPE_STORAGE_HOUR", "  ")  # blank env = not set
    assert value("storage.hour") == 7


def test_storage_slow_key_and_env(toml, monkeypatch):
    monkeypatch.delenv("PANESCOPE_STORAGE_SLOW", raising=False)
    assert value("storage.slow") == []                       # nothing is marked by default
    toml('[storage]\nslow = ["/mnt/share", " /mnt/other "]\n')
    assert value("storage.slow") == ["/mnt/share", "/mnt/other"]
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", "/a,/b")
    assert value("storage.slow") == ["/a", "/b"]
    monkeypatch.delenv("PANESCOPE_STORAGE_SLOW")
    with pytest.raises(ConfigError, match="storage.slow"):
        toml("[storage]\nslow = [1]\n")
        value("storage.slow")


@pytest.mark.parametrize("text, msg", [
    ("[tmux]\nbinn = 'x'\n", "unknown key 'tmux.binn'"),
    ("[nope]\nx = 1\n", "unknown key 'nope.x'"),
    ("name = 'x'\n", "unknown key 'name'"),
    ("[storage]\nhour = 24\n", "storage.hour"),
    ("[storage]\nhour = '4'\n", None),          # numeric strings are accepted
    ("[storage]\nenabled = 'maybe'\n", "storage.enabled"),
    ("[server]\norigin = 'panescope.example.org'\n", "server.origin"),
    ("[server]\norigin = 'https://x.org/path'\n", "server.origin"),
    ("[netdata]\nurl = 'ftp://x'\n", "netdata.url"),
    ("[projects]\nroots = []\n", "projects.roots"),
    ("[projects]\nroots = ['/a/p', '/b/p']\n", "two roots named 'p'"),
    ("[projects]\nroots = ['/a/p', {name = 'q', path = '/b/p'}, '/a/p']\n", "listed twice"),
    ("[storage\n", "panescope.toml"),
])
def test_bad_values_refuse(toml, text, msg):
    toml(text)
    if msg is None:
        config.validate_all()
        return
    with pytest.raises(ConfigError, match=msg.replace("[", r"\[").replace(".", r"\.")):
        config.validate_all()


def test_roots(toml, tmp_path, monkeypatch):
    monkeypatch.delenv("PANESCOPE_PROJECTS_ROOT")
    toml(f"[projects]\nroots = ['{tmp_path}/Projects', {{name = 'work', path = '~/w'}}]\n")
    assert value("projects.roots") == [
        {"name": "Projects", "path": f"{tmp_path}/Projects"},
        {"name": "work", "path": os.path.expanduser("~/w")},
    ]


def test_env_projects_root_is_one_root(toml, monkeypatch, tmp_path):
    monkeypatch.setenv("PANESCOPE_PROJECTS_ROOT", str(tmp_path / "r"))
    assert value("projects.roots") == [{"name": "r", "path": str(tmp_path / "r")}]


def test_origin_required(toml, monkeypatch):
    monkeypatch.delenv("PANESCOPE_ALLOWED_ORIGIN")
    with pytest.raises(ConfigError, match="no origin"):
        load_settings()
    toml(f"[server]\norigin = '{ORIGIN}/'\n")
    assert load_settings().allowed_origin == ORIGIN


def test_secret_file(toml, monkeypatch, tmp_path):
    monkeypatch.delenv("PANESCOPE_SECRET")
    f = tmp_path / "secret"
    f.write_text(SECRET + "\n")
    toml(f"[server]\nsecret_file = '{f}'\n")
    f.chmod(0o644)
    with pytest.raises(ConfigError, match="mode 0600"):
        load_settings()
    f.chmod(0o600)
    assert load_settings().secret == SECRET
    f.write_text("short")
    with pytest.raises(ConfigError, match="shorter than"):
        load_settings()
    link = tmp_path / "link"
    link.symlink_to(f)
    toml(f"[server]\nsecret_file = '{link}'\n")
    with pytest.raises(ConfigError, match="secret_file"):
        load_settings()


def test_secret_never_from_toml(toml):
    toml("[server]\nsecret = 'x'\n")
    with pytest.raises(ConfigError, match="unknown key 'server.secret'"):
        config.validate_all()


def test_create_app_refuses_bad_toml(toml):
    from panescope.config import Settings
    from panescope.main import create_app
    toml("[tmux]\nbin = 3\n")
    with pytest.raises(ConfigError, match="tmux.bin"):
        create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))


@pytest.mark.parametrize("auth, msg", [
    ("client_ca = '/x/ca.crt'\n", "auth.client_ca is set but auth.crl is not"),
    ("crl = '/x/crl.pem'\n", "auth.crl is set but auth.client_ca is not"),
    ("mode = 'standalone'\nclient_ca = '/x/ca.crt'\ncrl = '/x/crl.pem'\n", "only for"),
    ("mode = 'standalone'\ncrl = '/x/crl.pem'\n", "only for"),
    ("client_ca = ''\ncrl = ''\n", "auth.client_ca: empty"),       # never a silent "off"
    ("client_ca = '/x/ca.crt'\ncrl = ' '\n", "auth.crl: empty"),
])
def test_proxy_certificate_keys_refuse_to_start(toml, auth, msg):
    from panescope.config import Settings
    from panescope.main import create_app
    toml("[auth]\n" + auth)
    for start in (config.validate_all, load_settings,
                  lambda: create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))):
        with pytest.raises(ConfigError, match=msg.replace(".", r"\.")):
            start()


def test_proxy_certificate_keys(toml):
    assert config.proxy_cert_files() is None                         # off by default
    toml("[auth]\nclient_ca = '~/ca.crt'\ncrl = '/x/crl.pem'\n")
    config.validate_all()                                            # the files need not exist to start
    crl, ca = config.proxy_cert_files()
    assert (str(crl), str(ca)) == ("/x/crl.pem", os.path.expanduser("~/ca.crt"))
