"""P32: ``panescope service install | uninstall | status`` and doctor's unit/linger checks.

A temp $HOME, no XDG_CONFIG_HOME (or a temp one), and fake ``systemctl`` / ``loginctl`` first on
PATH that record their arguments: the real ones never run, the user's ~/.config/systemd/user
is never read or written."""
import builtins
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from panescope import config
from panescope.cli import main
from panescope.cli import service

FAKE_SYSTEMCTL = """#!/bin/sh
printf 'systemctl %s\\n' "$*" >> "$FAKE_SD/log"
verb=$2
case "$verb" in
  is-active|is-enabled)
    f="$FAKE_SD/${verb#is-}"
    if [ -f "$f" ]; then cat "$f"; else echo inactive; fi
    [ "$(cat "$f" 2>/dev/null)" = active ] || [ "$(cat "$f" 2>/dev/null)" = enabled ] || exit 3 ;;
esac
if [ -f "$FAKE_SD/fail-$verb" ]; then echo "fake failure" >&2; exit 1; fi
exit 0
"""
FAKE_LOGINCTL = """#!/bin/sh
printf 'loginctl %s\\n' "$*" >> "$FAKE_SD/log"
cat "$FAKE_SD/linger" 2>/dev/null || echo no
"""
ARGV = ["/opt/pipx/venvs/panescope/bin/panescope"]
USER = service._user()


@pytest.fixture
def sd(tmp_path, monkeypatch):
    """(home, state dir of the fakes, log reader). `panescope init` has run (default config path)."""
    h = tmp_path / "home"
    h.mkdir()
    st = tmp_path / "sd"
    st.mkdir()
    b = tmp_path / "bin"
    b.mkdir()
    for name, text in (("systemctl", FAKE_SYSTEMCTL), ("loginctl", FAKE_LOGINCTL)):
        (b / name).write_text(text)
        (b / name).chmod(0o755)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("FAKE_SD", str(st))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("PANESCOPE_CONFIG", raising=False)
    for k in ("PANESCOPE_SECRET", "PANESCOPE_ALLOWED_ORIGIN", "PANESCOPE_TMUX_BIN", "PANESCOPE_PROJECTS_ROOT"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("PATH", f"{b}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setattr(service, "exec_argv", lambda: list(ARGV))
    config.reload()
    assert main(["init"]) == 0

    def log() -> list[str]:
        p = st / "log"
        return p.read_text().splitlines() if p.exists() else []
    yield h, st, log
    monkeypatch.undo()
    config.reload()


def _unit(h: Path) -> Path:
    return h / ".config" / "systemd" / "user" / "panescope.service"


def _systemctl_calls(log) -> list[str]:
    return [ln for ln in log() if ln.startswith("systemctl ")]


def test_unit_dir_is_under_the_temp_home(sd):
    h, _, _ = sd
    assert service.unit_path() == _unit(h)
    assert str(service.unit_path()).startswith(str(h))


def test_install_fresh_writes_unit_and_enables_now(sd, capsys):
    h, _, log = sd
    assert main(["service", "install"]) == 0
    text = _unit(h).read_text()
    lines = text.splitlines()
    assert lines[0] == service.MARKER
    assert f"ExecStart={ARGV[0]} serve" in lines
    assert "Restart=always" in lines and "RestartSec=5" in lines and "WantedBy=default.target" in lines
    assert "PANESCOPE_CONFIG" not in text  # the default config path needs no Environment line
    assert stat.S_IMODE(_unit(h).stat().st_mode) == 0o644
    assert _systemctl_calls(log) == ["systemctl --user daemon-reload",
                                     "systemctl --user enable --now panescope.service"]
    assert f"loginctl show-user {USER} --property=Linger --value" in log()
    out = capsys.readouterr().out
    assert f"sudo loginctl enable-linger {USER}" in out


def test_install_with_linger_on_prints_no_sudo(sd, capsys):
    _, st, _ = sd
    (st / "linger").write_text("yes\n")
    assert main(["service", "install"]) == 0
    assert "sudo" not in capsys.readouterr().out


def test_install_sets_panescope_config_when_not_default(sd, monkeypatch, tmp_path):
    h, _, _ = sd
    d = tmp_path / "my conf%dir"
    d.mkdir()
    toml = d / "panescope.toml"
    toml.write_text((h / ".config/panescope/panescope.toml").read_text())
    os.rename(h / ".config/panescope/ca", d / "ca")  # the CA folder is ca/ beside PANESCOPE_CONFIG (P41)
    monkeypatch.setenv("PANESCOPE_CONFIG", str(toml))
    monkeypatch.setenv("PANESCOPE_SECRET", "x" * 40)
    config.reload()
    assert main(["service", "install"]) == 0
    text = _unit(h).read_text()
    assert f'Environment="PANESCOPE_CONFIG={d}/panescope.toml"'.replace("%", "%%") in text.splitlines()


def test_reinstall_restarts(sd):
    h, _, log = sd
    assert main(["service", "install"]) == 0
    _unit(h).write_text(service.MARKER + "\n[Service]\nExecStart=/old serve\n")
    assert main(["service", "install"]) == 0
    assert "ExecStart=/old serve" not in _unit(h).read_text()
    assert _systemctl_calls(log)[2:] == ["systemctl --user daemon-reload",
                                         "systemctl --user enable panescope.service",
                                         "systemctl --user restart panescope.service"]


def test_install_refuses_foreign_unit(sd, capsys):
    h, _, log = sd
    _unit(h).parent.mkdir(parents=True)
    foreign = "[Service]\nExecStart=/usr/bin/something-else\n"
    _unit(h).write_text(foreign)
    assert main(["service", "install"]) == 1
    assert "not written by panescope" in capsys.readouterr().err
    assert _unit(h).read_text() == foreign
    assert _systemctl_calls(log) == []


def test_marker_must_be_the_first_line(sd):
    h, _, log = sd
    _unit(h).parent.mkdir(parents=True)
    sneaky = "[Unit]\n" + service.MARKER + "\n"
    _unit(h).write_text(sneaky)
    assert main(["service", "install"]) == 1
    assert main(["service", "uninstall"]) == 1
    assert _unit(h).read_text() == sneaky and _systemctl_calls(log) == []


def test_symlinked_unit_is_refused(sd, tmp_path):
    h, _, log = sd
    target = tmp_path / "elsewhere.service"
    target.write_text(service.MARKER + "\n")
    _unit(h).parent.mkdir(parents=True)
    _unit(h).symlink_to(target)
    assert main(["service", "install"]) == 1
    assert main(["service", "uninstall"]) == 1
    assert _unit(h).is_symlink() and target.read_text() == service.MARKER + "\n"
    assert _systemctl_calls(log) == []


def test_install_refuses_a_config_that_cannot_start(sd, capsys):
    h, _, log = sd
    toml = h / ".config/panescope/panescope.toml"  # the secret matters in proxy mode only (P37)
    toml.write_text(toml.read_text().replace('mode = "standalone"', 'mode = "proxy"'))
    (h / ".config/panescope/secret").chmod(0o644)
    assert main(["service", "install"]) == 1
    assert "cannot start" in capsys.readouterr().err
    assert not _unit(h).exists() and log() == []


def test_install_without_systemctl(sd, monkeypatch, tmp_path):
    h, _, _ = sd
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert main(["service", "install"]) == 1
    assert not _unit(h).exists()


def test_install_reports_a_systemctl_failure(sd, capsys):
    _, st, _ = sd
    (st / "fail-enable").write_text("")
    assert main(["service", "install"]) == 1
    assert "systemctl --user enable --now panescope.service: fake failure" in capsys.readouterr().err


def test_uninstall(sd, capsys):
    h, _, log = sd
    assert main(["service", "uninstall"]) == 0  # absent: nothing to do
    assert log() == []
    assert main(["service", "install"]) == 0
    n = len(_systemctl_calls(log))
    assert main(["service", "uninstall"]) == 0
    assert not _unit(h).exists()
    assert _systemctl_calls(log)[n:] == ["systemctl --user disable --now panescope.service",
                                         "systemctl --user daemon-reload"]


def test_uninstall_refuses_foreign_unit(sd, capsys):
    h, _, log = sd
    _unit(h).parent.mkdir(parents=True)
    _unit(h).write_text("[Service]\nExecStart=/x\n")
    assert main(["service", "uninstall"]) == 1
    assert "not written by panescope" in capsys.readouterr().err
    assert _unit(h).exists() and log() == []


def test_never_touches_other_units(sd, monkeypatch):
    """other.service (unreadable here) beside ours: no open() of any path in the unit dir other
    than panescope.service and its temp file, no systemctl call naming another unit."""
    h, st, log = sd
    d = _unit(h).parent
    d.mkdir(parents=True)
    other = d / "other.service"
    other.write_text("[Service]\nExecStart=/other\n")
    other.chmod(0o000)
    before = os.lstat(other)
    opened: list[str] = []
    real_open, real_os_open = builtins.open, os.open

    def rec_open(f, *a, **k):
        opened.append(os.fspath(f) if not isinstance(f, int) else "")
        return real_open(f, *a, **k)

    def rec_os_open(f, *a, **k):
        opened.append(os.fspath(f))
        return real_os_open(f, *a, **k)
    monkeypatch.setattr(builtins, "open", rec_open)
    monkeypatch.setattr(os, "open", rec_os_open)
    (st / "active").write_text("active\n")
    try:
        assert main(["service", "install"]) == 0
        assert main(["service", "status"]) == 0
        assert main(["doctor", "--json"]) in (0, 1)
        assert main(["service", "uninstall"]) == 0
    finally:
        monkeypatch.setattr(builtins, "open", real_open)
        monkeypatch.setattr(os, "open", real_os_open)
        other.chmod(0o644)
    in_dir = {Path(p).name for p in opened if Path(p).parent == d}
    assert in_dir and all(n == "panescope.service" or n.startswith(".panescope.service.tmp-") for n in in_dir)
    assert other.read_text() == "[Service]\nExecStart=/other\n"
    assert os.lstat(other).st_mtime_ns == before.st_mtime_ns
    for ln in _systemctl_calls(log):
        units = [w for w in ln.split() if w.endswith(".service")]
        assert units in ([], ["panescope.service"]), ln


def test_status(sd, capsys):
    _, st, _ = sd
    assert main(["service", "status"]) == 1
    out = capsys.readouterr().out
    assert "not installed" in out and f"sudo loginctl enable-linger {USER}" in out
    assert main(["service", "install"]) == 0
    (st / "active").write_text("active\n")
    (st / "enabled").write_text("enabled\n")
    (st / "linger").write_text("yes\n")
    capsys.readouterr()
    assert main(["service", "status"]) == 0
    out = capsys.readouterr().out
    assert "(installed)" in out and "Enabled: enabled" in out and "Active:  active" in out
    assert "Linger:  yes" in out and "sudo" not in out


def test_xdg_config_home_is_honoured(sd, monkeypatch, tmp_path):
    h, _, _ = sd
    x = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(x))
    assert main(["service", "install"]) == 0
    assert (x / "systemd/user/panescope.service").exists() and not _unit(h).exists()
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative/ignored")
    assert service.unit_dir() == h / ".config/systemd/user"


def _doctor(capsys) -> dict:
    main(["doctor", "--json"])
    return {c["id"]: c for c in json.loads(capsys.readouterr().out)["checks"]}


def test_doctor_uses_the_same_checks(sd, capsys, monkeypatch):
    from panescope import instance

    monkeypatch.setattr(instance, "PROBES", {})
    _, st, _ = sd
    by = _doctor(capsys)
    assert by["unit"]["status"] == "warn" and "not installed" in by["unit"]["detail"]
    assert by["unit"]["steps"][0]["cmd"] == "panescope service install"
    assert by["linger"]["status"] == "warn"
    assert by["linger"]["steps"][0]["cmd"] == f"sudo loginctl enable-linger {USER}"
    assert main(["service", "install"]) == 0
    (st / "active").write_text("active\n")
    (st / "enabled").write_text("enabled\n")
    (st / "linger").write_text("yes\n")
    capsys.readouterr()
    by = _doctor(capsys)
    assert by["unit"]["status"] == "ok" and "steps" not in by["unit"]
    assert by["linger"]["status"] == "ok"
    (st / "active").write_text("failed\n")
    by = _doctor(capsys)
    assert by["unit"]["status"] == "warn" and "failed" in by["unit"]["detail"]


def test_doctor_without_systemd(sd, capsys, monkeypatch, tmp_path):
    from panescope import instance
    monkeypatch.setattr(instance, "PROBES", {})
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    by = _doctor(capsys)
    assert by["unit"]["status"] == "info" and by["linger"]["status"] == "info"


def test_sd_arg_quoting():
    assert service._sd_arg("/usr/bin/panescope") == "/usr/bin/panescope"
    assert service._sd_arg("/a b/c%d$e") == '"/a b/c%%d$$e"'
    assert service._sd_arg('/a"b c') == '"/a\\"b c"'
    with pytest.raises(service.ServiceError):
        service._sd_arg("/a\nb")


def test_exec_argv(monkeypatch, tmp_path):
    script = tmp_path / "bin" / "panescope"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    monkeypatch.setattr(sys, "argv", [str(script), "service", "install"])
    assert service.exec_argv() == [str(script)]
    monkeypatch.setattr(sys, "argv", ["/x/panescope/cli/__main__.py"])
    assert service.exec_argv() == [os.path.abspath(sys.executable), "-m", "panescope.cli"]


@pytest.mark.parametrize("missing", ["server/cert.pem", "server/key.pem", "crl.pem"])
def test_install_refuses_standalone_without_tls_files(sd, capsys, missing):
    """install checks what `serve` checks before binding (serve.prepare), TLS files included."""
    h, _, log = sd
    (h / ".config/panescope/ca" / missing).unlink()
    assert main(["service", "install"]) == 1
    err = capsys.readouterr().err
    assert "cannot start" in err and str(h / ".config/panescope/ca" / missing) in err
    assert not _unit(h).exists() and log() == []


def test_install_refuses_proxy_with_non_loopback_bind(sd, capsys):
    h, _, log = sd
    toml = h / ".config/panescope/panescope.toml"
    toml.write_text(toml.read_text().replace('mode = "standalone"', 'mode = "proxy"')
                    .replace('bind = "127.0.0.1"', 'bind = "0.0.0.0"'))
    assert main(["service", "install"]) == 1
    assert "not loopback" in capsys.readouterr().err
    assert not _unit(h).exists() and log() == []
