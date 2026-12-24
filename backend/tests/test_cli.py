"""P32/P35: ``panescope version | init | serve | doctor``. Everything runs in a temp $HOME;
the user's ~/.config is never read or written."""
import datetime as dt
import io
import json
import re
import os
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from panescope import __version__, config, instance
from panescope.cli import main
from panescope.cli import init as init_cmd
from panescope.cli import serve as serve_cmd

BACKEND = Path(__file__).resolve().parents[1]


def _fake_tmux(d: Path, version: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / "tmux"
    p.write_text(f"#!/bin/sh\necho 'tmux {version}'\n")
    p.chmod(0o755)
    return p


def _fake_systemd(d: Path) -> None:
    d.mkdir(parents=True, exist_ok=True)
    for name, body in (("systemctl", "echo inactive; exit 3"), ("loginctl", "echo no")):
        (d / name).write_text(f"#!/bin/sh\n{body}\n")
        (d / name).chmod(0o755)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fresh $HOME, default config path, no secret/origin from the conftest env, a PATH whose
    only tmux is what a test puts there."""
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("PANESCOPE_CONFIG")
    for k in ("PANESCOPE_SECRET", "PANESCOPE_ALLOWED_ORIGIN", "PANESCOPE_TMUX_BIN", "PANESCOPE_PROJECTS_ROOT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin")
    _fake_systemd(tmp_path / "bin")  # doctor's unit/linger checks never reach the real systemctl
    config.reload()
    yield h
    monkeypatch.undo()
    config.reload()


def _paths(h: Path) -> tuple[Path, Path]:
    d = h / ".config" / "panescope"
    return d / "panescope.toml", d / "secret"


def _mode(p: Path) -> int:
    return stat.S_IMODE(os.lstat(p).st_mode)


def _to_proxy(toml: Path) -> None:
    text = toml.read_text()
    assert 'mode = "standalone"' in text
    toml.write_text(text.replace('mode = "standalone"', 'mode = "proxy"'))
    config.reload()


def _use_config(monkeypatch, toml: Path) -> None:
    monkeypatch.setenv("PANESCOPE_CONFIG", str(toml))
    config.reload()


# --- version -----------------------------------------------------------------------------

def test_version(capsys):
    assert main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_no_command_is_usage_error():
    with pytest.raises(SystemExit) as e:
        main([])
    assert e.value.code == 2


# --- init --------------------------------------------------------------------------------

@pytest.mark.parametrize("umask", [0o022, 0o000, 0o077])
def test_init_writes_valid_toml_and_0600_secret(home, monkeypatch, capsys, umask):
    old = os.umask(umask)
    try:
        assert main(["init"]) == 0
    finally:
        os.umask(old)
    toml, secret = _paths(home)
    assert _mode(secret) == 0o600 and _mode(toml) == 0o600
    assert _mode(toml.parent) == 0o700
    s = secret.read_text().strip()
    assert len(s) >= config.MIN_SECRET_LEN
    out = capsys.readouterr().out
    assert "panescope doctor" in out and "panescope serve" in out and "panescope cert new" in out
    assert out.index("panescope service install") < out.index("panescope serve`")  # the service first
    first = " ".join(toml.read_text().splitlines()[:2])
    assert "docs/install.md" in first and "config.py" not in first  # not a source file
    assert not re.search(r"\bG\d", out) and "X-Panescope-Secret" not in out  # no P35 wording
    assert "https://localhost:8765" in out
    assert s not in out  # the secret is never printed
    _use_config(monkeypatch, toml)
    st = config.load_settings()  # validates every key; standalone does not read the secret (P37)
    assert st.auth_mode == "standalone" and st.secret == "" and st.allowed_origin == "https://localhost:8765"
    _to_proxy(toml)
    st = config.load_settings()  # proxy reads the 0600 secret file
    assert st.auth_mode == "proxy" and st.secret == s
    assert config.value("server.bind") == "127.0.0.1" and config.value("server.port") == 8765
    assert config.value("server.secret_file") == str(secret)
    assert config.value("instance.name") == socket.gethostname().split(".")[0]


def test_init_detects_tmux_38_and_roots(home, tmp_path, monkeypatch):
    _fake_tmux(tmp_path / "bin", "3.2a")  # first on PATH but too old
    good = _fake_tmux(home / ".local" / "bin", "3.8")
    (home / "Projects").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))  # only the fakes, then ~/.local/bin
    assert main(["init"]) == 0
    toml, _ = _paths(home)
    _use_config(monkeypatch, toml)
    config.validate_all()
    assert config.value("tmux.bin") == str(good)
    assert config.value("projects.roots") == [{"name": "Projects", "path": str(home / "Projects")}]


def test_init_without_tmux_writes_the_hint(home, monkeypatch):
    monkeypatch.setattr(init_cmd, "find_tmux", lambda: None)
    assert main(["init"]) == 0
    toml, _ = _paths(home)
    text = toml.read_text()
    assert '# bin = "/path/to/tmux"' in text and "\nbin =" not in text
    _use_config(monkeypatch, toml)
    config.validate_all()
    assert config.value("tmux.bin") == "tmux"
    assert config.value("projects.roots") == [{"name": os.path.basename(home), "path": str(home)}]


def test_find_tmux_picks_first_new_enough(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    _fake_tmux(tmp_path / "a", "3.6a")
    want = _fake_tmux(tmp_path / "b", "next-3.9")
    _fake_tmux(tmp_path / "c", "3.8")
    monkeypatch.setenv("PATH", os.pathsep.join(str(tmp_path / x) for x in "abc"))
    assert init_cmd.find_tmux() == str(want)
    monkeypatch.setenv("PATH", str(tmp_path / "a"))
    assert init_cmd.find_tmux() is None


def test_tmux_min_matches_the_gate():
    from panescope.tmux import cli
    assert init_cmd.TMUX_MIN == cli.MIN_VERSION


def test_init_honours_panescope_config(home, tmp_path, monkeypatch):
    toml = tmp_path / "elsewhere" / "p.toml"
    monkeypatch.setenv("PANESCOPE_CONFIG", str(toml))
    assert main(["init"]) == 0
    assert toml.is_file() and _mode(toml.parent / "secret") == 0o600
    # the CA folder is ca/ beside the config (P41, amended 2026-12-08); nothing in ~/.config/panescope
    assert sorted(os.listdir(toml.parent)) == ["ca", "p.toml", "secret"]
    assert not (home / ".config" / "panescope").exists()


def test_init_refuses_to_overwrite(home, capsys):
    assert main(["init"]) == 0
    toml, secret = _paths(home)
    before = (toml.read_bytes(), secret.read_bytes())
    assert main(["init"]) == 1
    assert "--force" in capsys.readouterr().err
    assert (toml.read_bytes(), secret.read_bytes()) == before
    assert not (secret.parent / "secret.bak").exists()


def test_init_refuses_when_only_the_secret_exists(home):
    toml, secret = _paths(home)
    secret.parent.mkdir(parents=True)
    secret.write_text("x" * 40)
    assert main(["init"]) == 1
    assert not toml.exists() and secret.read_text() == "x" * 40


def test_init_force_keeps_bak(home):
    assert main(["init"]) == 0
    toml, secret = _paths(home)
    old_toml, old_secret = toml.read_text(), secret.read_text()
    secret.chmod(0o644)  # a loosened old secret: its .bak must still be 0600
    assert main(["init", "--force"]) == 0
    bak = secret.with_name("secret.bak")
    assert bak.read_text() == old_secret and _mode(bak) == 0o600
    assert toml.with_name("panescope.toml.bak").read_text() == old_toml
    assert secret.read_text() != old_secret and _mode(secret) == 0o600
    assert main(["init", "--force"]) == 0  # a second --force replaces the .bak
    assert _mode(bak) == 0o600


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("dangling", [False, True])
def test_init_refuses_symlink_at_secret(home, tmp_path, force, dangling):
    toml, secret = _paths(home)
    secret.parent.mkdir(parents=True)
    victim = tmp_path / "victim"
    if not dangling:
        victim.write_text("keep")
        victim.chmod(0o644)
    secret.symlink_to(victim)
    assert main(["init", *(["--force"] if force else [])]) == 1
    assert secret.is_symlink()
    if dangling:
        assert not victim.exists()
    else:
        assert (victim.read_text(), _mode(victim)) == ("keep", 0o644)
    assert not toml.exists()


def test_init_refuses_symlink_at_toml(home, tmp_path):
    toml, secret = _paths(home)
    toml.parent.mkdir(parents=True)
    toml.symlink_to(tmp_path / "victim.toml")
    assert main(["init", "--force"]) == 1
    assert not (tmp_path / "victim.toml").exists() and not secret.exists()


def test_init_force_does_not_follow_symlink_at_bak(home, tmp_path):
    assert main(["init"]) == 0
    _, secret = _paths(home)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    victim.chmod(0o644)
    secret.with_name("secret.bak").symlink_to(victim)
    assert main(["init", "--force"]) == 0
    bak = secret.with_name("secret.bak")
    assert not bak.is_symlink() and _mode(bak) == 0o600
    assert victim.read_text() == "keep" and _mode(victim) == 0o644


def test_write_secret_is_exclusive_and_exact_mode(tmp_path):
    p = tmp_path / "s"
    old = os.umask(0o277)  # creation gives 0400; the fchmod makes it exactly 0600
    try:
        init_cmd.write_secret(p)
    finally:
        os.umask(old)
    assert _mode(p) == 0o600 and len(p.read_text().strip()) >= config.MIN_SECRET_LEN
    with pytest.raises(FileExistsError):
        init_cmd.write_secret(p)


# --- serve -------------------------------------------------------------------------------

@pytest.mark.parametrize("host, want", [
    ("127.0.0.1", "127.0.0.1"), ("127.5.6.7", "127.5.6.7"), ("127.255.255.254", "127.255.255.254"),
    ("::1", "::1"), ("0:0:0:0:0:0:0:1", "::1"), ("localhost", "127.0.0.1"),
])
def test_loopback_host_accepts(host, want):
    assert serve_cmd.loopback_host(host) == want


@pytest.mark.parametrize("host", [
    "0.0.0.0", "::", "0:0:0:0:0:0:0:0", "192.168.1.10", "10.0.0.1", "172.16.0.1", "8.8.8.8", "169.254.1.1",
    "128.0.0.1", "::ffff:127.0.0.1", "::ffff:7f00:1", "::ffff:192.168.1.1", "::ffff:0.0.0.0", "::1%eth0",
    "fe80::1", "fe80::1%lo", "2001:db8::1", "::127.0.0.1", "64:ff9b::7f00:1", "example.com", "localhost.",
    "LOCALHOST", "localhost.localdomain", "ip6-localhost", "127.1", "2130706433", "0x7f.0.0.1",
    "0177.0.0.1", "127.0.0.1:80", "", "0",
])
def test_loopback_host_refuses(host):
    with pytest.raises(serve_cmd.BindRefused):
        serve_cmd.loopback_host(host)


@pytest.fixture
def served(home, monkeypatch):
    """init, then point PANESCOPE_CONFIG at the result; uvicorn.run records instead of binding.
    The toml is switched to ``mode = "proxy"`` (init writes standalone): these are the
    proxy-mode serve and doctor tests; standalone is in test_standalone_auth.py."""
    assert main(["init"]) == 0
    toml, secret = _paths(home)
    _to_proxy(toml)
    _use_config(monkeypatch, toml)
    calls: list = []
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.append((a, k)))

    def edit(old: str, new: str) -> None:
        text = toml.read_text()
        assert old in text
        toml.write_text(text.replace(old, new))
        config.reload()
    return calls, edit, secret


def test_serve_passes_loopback_and_unit_flags(served):
    calls, _, _ = served
    assert main(["serve", "--port", "18765"]) == 0
    assert calls == [(("panescope.main:app",), {
        "host": "127.0.0.1", "port": 18765, "workers": 1, "ws_max_size": 268435456,
        "server_header": False, "log_level": "info"})]


def test_serve_default_port_and_localhost_mapped(served):
    calls, edit, _ = served
    edit('bind = "127.0.0.1"', 'bind = "localhost"')
    assert main(["serve"]) == 0
    assert calls[0][1]["host"] == "127.0.0.1" and calls[0][1]["port"] == 8765


@pytest.mark.parametrize("bind", ["0.0.0.0", "::", "192.168.1.10", "::ffff:127.0.0.1", "::ffff:192.168.1.10"])
def test_serve_refuses_non_loopback_without_binding(served, capsys, bind):
    calls, edit, _ = served
    edit('bind = "127.0.0.1"', f'bind = "{bind}"')
    assert main(["serve", "--port", "18765"]) == 1
    assert calls == [] and "not loopback" in capsys.readouterr().err


@pytest.mark.parametrize("breakage", ["short", "mode", "missing", "symlink"])
def test_serve_refuses_bad_secret_without_binding(served, capsys, breakage, tmp_path):
    calls, _, secret = served
    if breakage == "short":
        secret.write_text("too-short")
    elif breakage == "mode":
        secret.chmod(0o644)
    elif breakage == "missing":
        secret.unlink()
    else:
        real = tmp_path / "real-secret"
        real.write_text("s" * 40)
        real.chmod(0o600)
        secret.unlink()
        secret.symlink_to(real)
    assert main(["serve"]) == 1
    assert calls == [] and "refusing to start" in capsys.readouterr().err


def test_serve_refuses_bad_config_without_binding(served):
    calls, edit, _ = served
    edit("[server]", "[server]\nbogus = 1")
    assert main(["serve"]) == 1
    assert calls == []


@pytest.mark.parametrize("port", ["0", "65536", "-1", "x"])
def test_serve_bad_port_is_usage_error(served, port):
    calls, _, _ = served
    with pytest.raises(SystemExit) as e:
        main(["serve", "--port", port])
    assert e.value.code == 2 and calls == []


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_serve_for_real_on_an_ephemeral_port(home):
    """A real uvicorn on 127.0.0.1:<free port>, tmux on the conftest's private socket (proxy mode)."""
    assert main(["init"]) == 0
    toml, secret = _paths(home)
    _to_proxy(toml)
    port = _free_port()
    assert port != 8765
    env = {**os.environ, "PANESCOPE_CONFIG": str(toml), "PYTHONPATH": str(BACKEND)}
    for k in ("PANESCOPE_SECRET", "PANESCOPE_ALLOWED_ORIGIN"):
        env.pop(k, None)
    assert env["PANESCOPE_TMUX_SOCKET"].startswith("pstest-")  # never the user's server
    proc = subprocess.Popen([sys.executable, "-m", "panescope.cli", "serve", "--port", str(port)],
                            cwd=str(BACKEND), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}/api/health"
    try:
        deadline = time.monotonic() + 30
        while True:
            assert proc.poll() is None, proc.stdout.read().decode(errors="replace")
            try:
                r = httpx.get(url, timeout=2)
                break
            except httpx.TransportError:
                assert time.monotonic() < deadline, "serve did not come up"
                time.sleep(0.2)
        assert r.status_code == 401
        ok = httpx.get(url, headers={"X-Panescope-Secret": secret.read_text().strip(), "X-Auth-Email": "op@example.test"}, timeout=5)
        assert ok.status_code == 200 and ok.json()["ok"] is True
        assert "server" not in ok.headers
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


# --- doctor ------------------------------------------------------------------------------

def _fake_probes(monkeypatch, **res):
    async def mk(r):
        return r
    base = {"tmux": {"ok": True, "version": "3.8", "bin": "/x/tmux"}, "netdata": {"ok": False, "detail": "no Netdata"},
            "gpu": {"ok": True, "count": 1, "names": ["Demo GPU"]}, "docker": {"ok": True, "version": "29"},
            "vscode": {"ok": False, "enabled": False, "detail": "disabled"}, "git": {"ok": True, "version": "2.43"}}
    base.update(res)
    monkeypatch.setattr(instance, "PROBES", {k: (lambda v=v: mk(v)) for k, v in base.items()})
    # Never this machine's own installed memory helper (it may be an older version's copy).
    from panescope.system import memory
    monkeypatch.setattr(memory, "helper_problems", lambda: [])
    # Nor this machine's own mounts: no network mount unless a test sets one.
    from panescope.storage import mounts
    monkeypatch.setattr(mounts, "read_mountinfo", lambda: "")


STATUSES = {"ok", "warn", "fail", "info"}


def _shape(report: dict) -> None:
    assert set(report) == {"version", "config", "ok", "checks"}
    assert report["version"] == __version__ and isinstance(report["ok"], bool)
    for c in report["checks"]:
        assert {"id", "title", "status", "detail"} <= set(c) <= {"id", "title", "status", "detail", "enables", "steps"}
        assert c["status"] in STATUSES and isinstance(c["detail"], str)
        for s in c.get("steps", []):
            assert "text" in s and set(s) <= {"text", "cmd", "href"}


def test_doctor_json_good_config(served, monkeypatch, capsys):
    _fake_probes(monkeypatch)
    assert main(["doctor", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    _shape(rep)
    by = {c["id"]: c for c in rep["checks"]}
    assert rep["ok"] is True
    assert [c["id"] for c in rep["checks"]] == ["config", "auth", "secret", "bind", "tmux", "tmux_servers",
                                                "netdata", "gpu", "docker", "vscode", "git", "memory_actions",
                                                "unit", "linger"]
    assert by["memory_actions"]["status"] == "info" and by["memory_actions"]["detail"].startswith("off")
    assert by["auth"]["status"] == "info" and by["auth"]["detail"].startswith("proxy")
    assert by["config"]["status"] == by["secret"]["status"] == by["bind"]["status"] == "ok"
    assert "0600" in by["secret"]["detail"]
    assert by["netdata"]["status"] == "warn" and by["netdata"]["steps"] and by["netdata"]["title"] == "Netdata"
    assert by["vscode"]["status"] == "info"
    assert by["tmux"]["status"] == "ok" and "steps" not in by["tmux"]
    assert by["unit"]["status"] == "warn" and "not installed" in by["unit"]["detail"]
    assert "characters" in by["secret"]["detail"] and "(loopback)" in by["bind"]["detail"]


def test_doctor_missing_tmux_is_a_warning(served, monkeypatch, capsys):
    _fake_probes(monkeypatch, tmux={"ok": False, "version": "3.2a", "detail": "tmux >= 3.8 is required"})
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "[WARN] tmux 3.8 or newer: tmux >= 3.8 is required" in out
    assert "conda install -c conda-forge tmux" in out and not re.search(r"\bG\d", out) and "The panel can start." in out


def test_doctor_says_when_no_tmux_server_can_be_checked(served, monkeypatch, capsys):
    from panescope.tmux import servers

    def broken():
        raise servers.ListenersUnavailable("Protocol not supported")
    _fake_probes(monkeypatch)
    monkeypatch.setattr(servers, "listener_files", broken)
    assert main(["doctor", "--json"]) == 0           # a warning: the panel still starts
    by = {c["id"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert by["tmux_servers"]["status"] == "warn" and "sock_diag" in by["tmux_servers"]["detail"]
    assert "no server is watched" in by["tmux_servers"]["detail"] and by["tmux_servers"]["steps"]
    _fake_probes(monkeypatch, tmux={"ok": False, "version": "3.2a", "detail": "tmux >= 3.8 is required"})
    main(["doctor", "--json"])
    assert "tmux_servers" not in {c["id"] for c in json.loads(capsys.readouterr().out)["checks"]}


def test_doctor_bad_secret_exits_1(served, monkeypatch, capsys):
    _fake_probes(monkeypatch)
    _, _, secret = served
    secret.chmod(0o644)
    assert main(["doctor", "--json"]) == 1
    rep = json.loads(capsys.readouterr().out)
    _shape(rep)
    by = {c["id"]: c for c in rep["checks"]}
    assert rep["ok"] is False and by["secret"]["status"] == "fail" and "0600" in by["secret"]["detail"]


def test_doctor_non_loopback_bind_exits_1(served, monkeypatch, capsys):
    _fake_probes(monkeypatch)
    _, edit, _ = served
    edit('bind = "127.0.0.1"', 'bind = "0.0.0.0"')
    assert main(["doctor", "--json"]) == 1
    by = {c["id"]: c for c in json.loads(capsys.readouterr().out)["checks"]}
    assert by["bind"]["status"] == "fail"


def test_doctor_proxy_revocation_list(served, home, monkeypatch, capsys):
    """With [auth] client_ca and crl: readable, signed, its end. A broken list warns: the panel starts
    and a login without a certificate works."""
    from panescope.cli import cert, doctor
    _fake_probes(monkeypatch)
    _, edit, _ = served
    ca = home / ".config/panescope/ca"
    edit("[auth]\n", f'[auth]\nclient_ca = "{ca}/ca.crt"\ncrl = "{ca}/crl.pem"\n')

    def crl() -> dict:
        assert main(["doctor", "--json"]) == 0
        rep = json.loads(capsys.readouterr().out)
        _shape(rep)
        return next(c for c in rep["checks"] if c["id"] == "crl")

    c = crl()
    assert c["status"] == "ok" and "0 revoked" in c["detail"] and re.search(r"next update \d{4}-\d\d-\d\d$", c["detail"])
    real = doctor._now
    for days, words in ((cert.CRL_DAYS - 10, "then every client certificate is refused"),
                        (cert.CRL_DAYS + 1, "revocation list expired")):
        later = real() + dt.timedelta(days=days)
        monkeypatch.setattr(doctor, "_now", lambda: later)
        c = crl()
        assert c["status"] == "warn" and words in c["detail"] and "next update" in c["detail"], c
    monkeypatch.setattr(doctor, "_now", real)
    (ca / "crl.pem").write_bytes((ca / "ca.crt").read_bytes())
    c = crl()
    assert c["status"] == "warn" and "every client certificate is refused" in c["detail"] and c["steps"]
    (ca / "crl.pem").unlink()
    assert "unreadable" in crl()["detail"]


def _ca_cases():
    """(the CA's dates in days from now, words of doctor's line, whether every certificate is refused)"""
    from tests.test_standalone_auth import ENDED, NOT_YET
    return [(ENDED, "client CA ended", True), (NOT_YET, "client CA not valid before", True),
            ((-1, 10), "then every client certificate is refused", False)]


def test_doctor_proxy_client_ca_dates(served, home, monkeypatch, capsys):
    """The CA's own dates, with a list in date: a warning like a broken list's; no line while all is well."""
    from tests.test_standalone_auth import _dated_ca
    _fake_probes(monkeypatch)
    _, edit, _ = served
    ca = home / ".config/panescope/ca"
    edit("[auth]\n", f'[auth]\nclient_ca = "{ca}/ca.crt"\ncrl = "{ca}/crl.pem"\n')
    rc, by = _doctor(capsys)
    assert rc == 0 and "client_ca" not in by
    for dates, words, _ in _ca_cases():
        (ca / "ca.crt").write_bytes(_dated_ca(*dates))
        rc, by = _doctor(capsys)
        c = by["client_ca"]
        assert rc == 0 and c["status"] == "warn" and words in c["detail"] and c["steps"], c


def test_doctor_standalone_client_ca_dates(standalone, capsys):
    """As the list there: no browser gets in once it has ended, so it fails."""
    from tests.test_standalone_auth import _dated_ca
    home, _ = standalone
    for dates, words, refused in _ca_cases():
        (home / ".config/panescope/ca/ca.crt").write_bytes(_dated_ca(*dates))
        rc, by = _doctor(capsys)
        c = by["client_ca"]
        assert rc == (1 if refused else 0) and c["status"] == ("fail" if refused else "warn"), c
        assert words in c["detail"] and c["steps"], c


def test_doctor_bad_config_exits_1_without_probes(served, monkeypatch, capsys):
    _fake_probes(monkeypatch)
    _, edit, _ = served
    edit("[server]", "[server]\nbogus = 1")
    assert main(["doctor", "--json"]) == 1
    rep = json.loads(capsys.readouterr().out)
    _shape(rep)
    ids = [c["id"] for c in rep["checks"]]
    assert ids[0] == "config" and rep["checks"][0]["status"] == "fail" and "bogus" in rep["checks"][0]["detail"]
    assert "tmux" not in ids and "secret" not in ids


def test_doctor_without_config_says_init(home, monkeypatch, capsys):
    _fake_probes(monkeypatch)
    assert main(["doctor"]) == 1  # no secret anywhere: cannot start
    out = capsys.readouterr().out
    assert "panescope init" in out and "[FAIL] Secret" in out


def test_doctor_real_probes(served, capsys):
    """The real P21 probes (tmux on the conftest's private gate, the rest as installed)."""
    rc = main(["doctor", "--json"])
    rep = json.loads(capsys.readouterr().out)
    _shape(rep)
    assert rc == 0 and rep["ok"] is True
    assert {"tmux", "netdata", "gpu", "docker", "vscode", "git"} <= {c["id"] for c in rep["checks"]}


SHARES = """\
22 1 253:0 / / rw - ext4 /dev/mapper/vg-root rw
50 22 0:70 / /mnt/share rw - nfs4 filer.example:/export/team rw
51 22 0:72 / /mnt/other rw - fuse.sshfs someone@host.example:/data rw
52 22 0:73 / /mnt/pool rw - zfs tank/pool rw
"""


def _slow_doctor(monkeypatch, capsys, mountinfo: str, slow: str | None) -> tuple[int, dict, str]:
    """doctor with this mount table and ``PANESCOPE_STORAGE_SLOW``: (exit code, checks by id, the text)."""
    from panescope.cli import doctor
    from panescope.routers import storage  # noqa: F401  (imported before os is fenced off below)
    from panescope.storage import mounts
    _fake_probes(monkeypatch)
    monkeypatch.setattr(mounts, "read_mountinfo", lambda: mountinfo)
    if slow is None:
        monkeypatch.delenv("PANESCOPE_STORAGE_SLOW", raising=False)
    else:
        monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", slow)
    names = ("stat", "lstat", "statvfs", "scandir", "listdir")
    real = {n: getattr(os, n) for n in names}

    def touched(*a, **k):
        raise AssertionError(f"doctor touched a drive: {a!r}")
    for n in names:   # the check itself never touches a drive
        setattr(os, n, touched)
    try:
        alone = doctor._slow_drives_check()
    finally:
        for n, f in real.items():
            setattr(os, n, f)
    rc = main(["doctor", "--json"])
    rep = json.loads(capsys.readouterr().out)
    _shape(rep)
    by = {c["id"]: c for c in rep["checks"]}
    assert by.get("slow_drives") == alone
    return rc, by, doctor.render(rep)


def test_doctor_names_unmarked_network_mounts(served, monkeypatch, capsys):
    rc, by, text = _slow_doctor(monkeypatch, capsys, SHARES, None)
    c = by["slow_drives"]
    assert rc == 0 and c["status"] == "info"
    assert "/mnt/share, /mnt/other" in c["detail"] and "/mnt/pool" not in c["detail"]   # zfs is local
    assert c["steps"][0]["cmd"] == '[storage]\nslow = ["/mnt/share", "/mnt/other"]'
    assert '           slow = ["/mnt/share", "/mnt/other"]' in text and "[info] Slow drives:" in text


def test_doctor_slow_drives_marked(served, monkeypatch, capsys):
    rc, by, _ = _slow_doctor(monkeypatch, capsys, SHARES, "/mnt/share, /mnt/gone")
    c = by["slow_drives"]
    assert c["status"] == "info" and "/mnt/share (mounted), /mnt/gone (not mounted now)" in c["detail"]
    assert "not marked as slow: /mnt/other " in c["detail"]
    assert c["steps"][0]["cmd"] == '[storage]\nslow = ["/mnt/share", "/mnt/gone", "/mnt/other"]'
    rc, by, _ = _slow_doctor(monkeypatch, capsys, SHARES, "/mnt/share,/mnt/other")
    assert by["slow_drives"]["status"] == "ok" and "steps" not in by["slow_drives"]


def test_doctor_slow_drives_quiet_without_network_mounts(served, monkeypatch, capsys):
    _, by, _ = _slow_doctor(monkeypatch, capsys, SHARES.splitlines(keepends=True)[0], None)
    assert "slow_drives" not in by


def test_doctor_bad_slow_path_fails(served, monkeypatch, capsys):
    rc, by, _ = _slow_doctor(monkeypatch, capsys, SHARES, "mnt/share")
    assert rc == 1 and by["slow_drives"]["status"] == "fail" and "storage.slow" in by["slow_drives"]["detail"]


# --- init origin, doctor in standalone (P37, P41, P43) --------------------------

@pytest.mark.parametrize("bind,port,want", [
    ("127.0.0.1", 8765, "https://localhost:8765"), ("localhost", 9000, "https://localhost:9000"),
    ("::1", 8765, "https://localhost:8765"), ("192.168.1.5", 8443, "https://192.168.1.5:8443"),
    ("fd00::5", 8443, "https://[fd00::5]:8443")])
def test_origin_for(bind, port, want):
    assert init_cmd.origin_for(bind, port) == want


def test_init_toml_origin_matches_bind_and_port(home, monkeypatch):
    assert main(["init"]) == 0
    toml, _ = _paths(home)
    text = toml.read_text()
    assert not re.search(r"\bG\d", text)
    _use_config(monkeypatch, toml)
    assert config.value("server.origin") == init_cmd.origin_for(config.value("server.bind"),
                                                                config.value("server.port"))
    assert config.value("server.origin").startswith("https://")


@pytest.fixture
def standalone(home, monkeypatch):
    """init (standalone, CA + server certificate) at the default path; probes faked."""
    assert main(["init"]) == 0
    _fake_probes(monkeypatch)
    toml, _ = _paths(home)

    def edit(old: str, new: str) -> None:
        text = toml.read_text()
        assert old in text
        toml.write_text(text.replace(old, new))
        config.reload()
    return home, edit


def _doctor(capsys) -> tuple[int, dict]:
    rc = main(["doctor", "--json"])
    rep = json.loads(capsys.readouterr().out)
    _shape(rep)
    return rc, {c["id"]: c for c in rep["checks"]} | {"_ids": [c["id"] for c in rep["checks"]], "_ok": rep["ok"]}


def test_doctor_standalone_good(standalone, capsys):
    rc, by = _doctor(capsys)
    assert rc == 0 and by["_ok"] is True
    assert by["_ids"] == ["config", "auth", "tls", "tls_key", "server_cert", "crl", "devices", "origin", "google",
                          "bind", "address", "tmux", "tmux_servers", "netdata", "gpu", "docker", "vscode", "git",
                          "memory_actions", "unit", "linger"]
    assert by["auth"]["detail"].startswith("standalone")
    for k in ("tls", "tls_key", "server_cert", "crl", "origin", "bind", "address"):
        assert by[k]["status"] == "ok", by[k]
    assert by["devices"]["status"] == "info" and "none issued yet" in by["devices"]["detail"]
    assert by["address"]["detail"] == "bind 127.0.0.1, origin host localhost, named by the server certificate"
    assert "0600" in by["tls_key"]["detail"]
    assert re.search(r"expires \d{4}-\d\d-\d\d UTC \(39[67] days\)", by["server_cert"]["detail"])
    assert "0 revoked, written 0 days ago" in by["crl"]["detail"]
    assert by["google"]["status"] == "info" and "off" in by["google"]["detail"]
    assert by["bind"]["detail"] == "127.0.0.1:8765 (loopback)"
    main(["doctor"])
    out = capsys.readouterr().out
    assert "Secret" not in out and "characters" not in out and not re.search(r"\bG\d", out)


def test_doctor_standalone_key_mode_warns(standalone, capsys):
    home, _ = standalone
    (home / ".config/panescope/ca/server/key.pem").chmod(0o644)
    rc, by = _doctor(capsys)
    assert rc == 0 and by["tls_key"]["status"] == "warn" and "0644" in by["tls_key"]["detail"]


def test_doctor_standalone_server_cert_expiry(standalone, capsys, monkeypatch):
    from panescope.cli import cert, doctor
    cert.server(days=10, out=io.StringIO())
    rc, by = _doctor(capsys)
    assert rc == 0 and by["server_cert"]["status"] == "warn" and "in 9 days" in by["server_cert"]["detail"]
    later = doctor._now() + dt.timedelta(days=11)
    monkeypatch.setattr(doctor, "_now", lambda: later)
    rc, by = _doctor(capsys)
    assert rc == 1 and by["server_cert"]["status"] == "fail" and "expired" in by["server_cert"]["detail"]


def test_doctor_standalone_crl_age_and_missing(standalone, capsys, monkeypatch):
    from panescope.cli import cert, doctor
    home, _ = standalone
    real = doctor._now
    later = real() + dt.timedelta(days=cert.CRL_DAYS - 10)
    monkeypatch.setattr(doctor, "_now", lambda: later)
    rc, by = _doctor(capsys)
    assert by["crl"]["status"] == "warn" and f"written {cert.CRL_DAYS - 10} days ago" in by["crl"]["detail"]
    monkeypatch.setattr(doctor, "_now", real)  # never monkeypatch.undo(): it would restore the real $HOME
    (home / ".config/panescope/ca/crl.pem").unlink()
    rc, by = _doctor(capsys)
    assert rc == 1 and by["crl"]["status"] == "fail" and by["tls"]["status"] == "fail"


def test_doctor_standalone_tls_files_missing(standalone, capsys):
    home, _ = standalone
    (home / ".config/panescope/ca/server/cert.pem").unlink()
    rc, by = _doctor(capsys)
    assert rc == 1 and by["tls"]["status"] == "fail" and by["server_cert"]["status"] == "fail"
    assert by["tls"]["steps"][0]["cmd"] == "panescope cert server"


def test_doctor_standalone_http_origin_warns(standalone, capsys):
    _, edit = standalone
    edit('origin = "https://localhost:8765"', 'origin = "http://localhost:8765"')
    rc, by = _doctor(capsys)
    assert rc == 0 and by["origin"]["status"] == "warn"


@pytest.mark.parametrize("bind,status,detail", [
    ("0.0.0.0", "ok", "reachable from the network"), ("ff02::1", "fail", "multicast")])
def test_doctor_standalone_bind(standalone, capsys, bind, status, detail):
    _, edit = standalone
    edit('bind = "127.0.0.1"', f'bind = "{bind}"')
    rc, by = _doctor(capsys)
    assert by["bind"]["status"] == status and detail in by["bind"]["detail"]
    # 0.0.0.0 with init's localhost origin is an address mismatch (P58), so doctor fails either way
    assert rc == 1


# --- P58: the address check and device expiry ---------------------------------

def _steps(c: dict) -> list[str]:
    return [s["cmd"] for s in c["steps"]]


def test_doctor_address_network_bind_with_localhost_origin(standalone, capsys):
    _, edit = standalone
    edit('bind = "127.0.0.1"', 'bind = "0.0.0.0"')
    rc, by = _doctor(capsys)
    a = by["address"]
    assert rc == 1 and a["status"] == "fail" and "origin names this machine only (localhost)" in a["detail"]
    assert _steps(a) == ['bind = "0.0.0.0"', 'origin = "https://<host-or-ip>:8765"',
                         "panescope cert server --name <host-or-ip> && systemctl --user restart panescope"]
    main(["doctor"])
    out = capsys.readouterr().out
    assert "[FAIL] Address:" in out and 'origin = "https://<host-or-ip>:8765"' in out


def test_doctor_address_specific_bind_with_localhost_origin(standalone, capsys):
    _, edit = standalone
    edit('bind = "127.0.0.1"', 'bind = "192.0.2.10"')
    rc, by = _doctor(capsys)
    assert rc == 1 and by["address"]["status"] == "fail"
    assert _steps(by["address"]) == ['bind = "192.0.2.10"', 'origin = "https://192.0.2.10:8765"',
                                     "panescope cert server --name 192.0.2.10 && systemctl --user restart panescope"]


def test_doctor_address_origin_not_in_certificate_then_fixed(standalone, capsys):
    from panescope.cli import cert
    _, edit = standalone
    edit('bind = "127.0.0.1"', 'bind = "192.0.2.10"')
    edit('origin = "https://localhost:8765"', 'origin = "https://192.0.2.10:8765"')
    rc, by = _doctor(capsys)
    a = by["address"]
    assert rc == 1 and a["status"] == "fail" and "does not name 192.0.2.10" in a["detail"]
    assert "origin names this machine only" not in a["detail"]
    assert _steps(a)[2] == "panescope cert server --name 192.0.2.10 && systemctl --user restart panescope"
    cert.server(["192.0.2.10"], out=io.StringIO())  # the printed edit
    rc, by = _doctor(capsys)
    assert rc == 0 and by["address"]["status"] == "ok"


def test_doctor_address_dns_origin_on_loopback_bind(standalone, capsys):
    _, edit = standalone
    edit('origin = "https://localhost:8765"', 'origin = "https://panescope.example.org:8765"')
    rc, by = _doctor(capsys)
    a = by["address"]
    assert rc == 1 and a["status"] == "fail"
    assert "does not name panescope.example.org" in a["detail"] and "only this machine reaches it" in a["detail"]
    assert _steps(a) == ['bind = "0.0.0.0"', 'origin = "https://panescope.example.org:8765"',
                         "panescope cert server --name panescope.example.org && systemctl --user restart panescope"]


def test_doctor_address_loopback_bind_named_origin_warns(standalone, capsys):
    from panescope.cli import cert
    _, edit = standalone
    cert.server(["panescope.example.org"], out=io.StringIO())
    edit('origin = "https://localhost:8765"', 'origin = "https://panescope.example.org:8765"')
    rc, by = _doctor(capsys)
    assert rc == 0 and by["address"]["status"] == "warn" and "only this machine reaches it" in by["address"]["detail"]


def test_doctor_address_bind_and_origin_ips_differ_warns(standalone, capsys):
    from panescope.cli import cert
    _, edit = standalone
    cert.server(["192.0.2.11"], out=io.StringIO())
    edit('bind = "127.0.0.1"', 'bind = "192.0.2.10"')
    edit('origin = "https://localhost:8765"', 'origin = "https://192.0.2.11:8765"')
    rc, by = _doctor(capsys)
    a = by["address"]
    assert rc == 0 and a["status"] == "warn" and "bind 192.0.2.10 and the origin's address 192.0.2.11 differ" in a["detail"]
    assert _steps(a)[0] == 'bind = "192.0.2.11"'


def test_doctor_address_wildcard_bind_named_origin_ok(standalone, capsys):
    from panescope.cli import cert
    _, edit = standalone
    cert.server(["fd00::5"], out=io.StringIO())
    edit('bind = "127.0.0.1"', 'bind = "::"')
    edit('origin = "https://localhost:8765"', 'origin = "https://[fd00::5]:8765"')
    rc, by = _doctor(capsys)
    assert rc == 0 and by["address"]["status"] == "ok" and "origin host fd00::5" in by["address"]["detail"]


def test_doctor_address_skipped_without_https_origin_or_cert(standalone, capsys):
    home, edit = standalone
    edit('origin = "https://localhost:8765"', 'origin = "http://localhost:8765"')
    rc, by = _doctor(capsys)
    assert "address" not in by["_ids"]
    edit('origin = "http://localhost:8765"', 'origin = "https://localhost:8765"')
    (home / ".config/panescope/ca/server/cert.pem").unlink()
    rc, by = _doctor(capsys)
    assert rc == 1 and "address" not in by["_ids"] and by["server_cert"]["status"] == "fail"


def test_doctor_lists_devices(standalone, capsys):
    from panescope.cli import cert
    cert.new("laptop", out=io.StringIO())
    rc, by = _doctor(capsys)
    d = by["devices"]
    assert rc == 0 and d["status"] == "ok" and d["detail"].startswith("1 unrevoked in ")
    assert "first to end: laptop, ends " in d["detail"]
    cert.new("phone", days=20, out=io.StringIO())
    rc, by = _doctor(capsys)
    d = by["devices"]
    assert rc == 0 and d["status"] == "warn" and d["detail"].startswith("1 ending within 30 days (phone); 2 unrevoked")
    (step,) = d["steps"]
    assert "Device certificate phone ends" in step["text"] and step["cmd"].endswith("&& panescope cert new phone")
    main(["doctor"])
    out = capsys.readouterr().out
    assert "[WARN] Device certificates:" in out and "panescope cert new phone" in out


def _google_on(home, edit, *, mode=0o600, emails='["a@example.org"]') -> Path:
    sf = home / ".config/panescope/google-secret"
    sf.write_text("s3cret\n")
    sf.chmod(mode)
    edit('mode = "standalone"\n', f'mode = "standalone"\ngoogle_client_id = "id.apps.googleusercontent.com"\n'
                                   f'google_secret_file = "{sf}"\ngoogle_emails = {emails}\n')
    return sf


def test_doctor_standalone_google_ok(standalone, capsys):
    home, edit = standalone
    sf = _google_on(home, edit)
    rc, by = _doctor(capsys)
    assert rc == 0 and by["google"]["status"] == "ok"
    assert str(sf) in by["google"]["detail"] and "1 allowed email" in by["google"]["detail"]
    assert "https://localhost:8765/auth/callback" in by["google"]["detail"]
    assert "Google login on" in by["auth"]["detail"]
    assert "s3cret" not in json.dumps(by)


@pytest.mark.parametrize("case", ["secret_mode", "no_emails", "http_origin"])
def test_doctor_standalone_google_bad(standalone, capsys, case):
    home, edit = standalone
    _google_on(home, edit, mode=0o644 if case == "secret_mode" else 0o600,
               emails="[]" if case == "no_emails" else '["a@example.org"]')
    if case == "http_origin":
        edit('origin = "https://localhost:8765"', 'origin = "http://localhost:8765"')
    rc, by = _doctor(capsys)
    assert rc == 1 and by["google"]["status"] == "fail"
    want = {"secret_mode": "0600", "no_emails": "google_emails is empty", "http_origin": "not https"}[case]
    assert want in by["google"]["detail"]


def test_serve_help_loses_p35_wording(capsys):
    with pytest.raises(SystemExit):
        main(["--help"])
    out = capsys.readouterr().out
    assert "127.0.0.1 / ::1 only" not in out and "standalone" in out


DECISION_NO = re.compile(r"\b[DP]\d{1,3}[a-z]?\b")


@pytest.mark.parametrize("tmux_bin", ["/usr/local/bin/tmux", None])
def test_generated_toml_cites_no_decision_number(tmux_bin):
    """P59: text a user reads cites no D… or P… number (the toml `init` writes)."""
    text = init_cmd.render_toml(name="demo", secret_file="~/.config/panescope/secret", tmux_bin=tmux_bin,
                                roots=["~/Projects"])
    assert not DECISION_NO.search(text), DECISION_NO.findall(text)


def test_cli_messages_cite_no_decision_number():
    """P59: the strings of the CLI (doctor, cert, serve, init) and the dependency catalog cite no number;
    docstrings and comments may (the digest explains them)."""
    import ast

    from panescope import deps

    pkg = Path(deps.__file__).parent
    hits = []
    for f in [*sorted((pkg / "cli").glob("*.py")), pkg / "deps.py"]:
        tree = ast.parse(f.read_text())
        docs = {ast.get_docstring(n, clean=False) for n in ast.walk(tree)
                if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        hits += [f"{f.name}:{n.lineno}: {n.value[:80]!r}" for n in ast.walk(tree)
                 if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value not in docs
                 and DECISION_NO.search(n.value)]
    assert hits == []
