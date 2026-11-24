"""The memory actions' switch, probe, ``doctor`` check and ``panescope memory-helper`` (``system/memory.py``,
``cli/memory.py``). ``sudo`` is a fake that records its arguments; nothing here runs the real one."""
from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from panescope import config
from panescope import instance as inst_mod
from panescope.cli import doctor, main
from panescope.cli import memory as cli_memory
from panescope.config import Settings
from panescope.instance import Instance
from panescope.main import create_app
from panescope.system import memory
from tests.conftest import ORIGIN, SECRET

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """A fake sudo (answers from ``sudo.rc`` and ``sudo.err``, logs each call) and a helper path in tmp."""
    log = tmp_path / "sudo.log"
    sudo = tmp_path / "sudo"
    sudo.write_text("#!/bin/sh\n"
                    f"printf '%s\\n' \"$*\" >> {log}\n"
                    f"env >> {tmp_path / 'sudo.env'}\n"
                    f"cat {tmp_path / 'sudo.err'} >&2 2>/dev/null\n"
                    f"exit $(cat {tmp_path / 'sudo.rc'} 2>/dev/null || echo 0)\n")
    sudo.chmod(0o755)
    helper = tmp_path / "libexec" / "panescope-memory"
    monkeypatch.setattr(memory, "SUDO", str(sudo))
    monkeypatch.setattr(memory, "HELPER", str(helper))
    monkeypatch.delenv("PANESCOPE_MEMORY_ACTIONS", raising=False)
    config.reload()

    class F:
        path = tmp_path

        def on(self, value: str = "1") -> None:
            monkeypatch.setenv("PANESCOPE_MEMORY_ACTIONS", value)

        def install(self) -> Path:
            helper.parent.mkdir(exist_ok=True)
            shutil.copy(memory.source(), helper)
            return helper

        def answer(self, rc: int, err: str = "") -> None:
            (tmp_path / "sudo.rc").write_text(str(rc))
            (tmp_path / "sudo.err").write_text(err)

        def calls(self) -> list[str]:
            return log.read_text().splitlines() if log.exists() else []
    return F()


def probe() -> dict:
    return asyncio.run(memory.probe())


# --- the switch ----------------------------------------------------------------------------

def test_the_switch_is_off_by_default_and_reads_env_and_toml(monkeypatch, tmp_path):
    monkeypatch.delenv("PANESCOPE_MEMORY_ACTIONS", raising=False)
    config.reload()
    assert config.value("system.memory_actions") is False
    monkeypatch.setenv("PANESCOPE_MEMORY_ACTIONS", "true")
    assert config.value("system.memory_actions") is True
    monkeypatch.setenv("PANESCOPE_MEMORY_ACTIONS", "maybe")
    with pytest.raises(config.ConfigError, match="PANESCOPE_MEMORY_ACTIONS"):
        config.value("system.memory_actions")
    monkeypatch.delenv("PANESCOPE_MEMORY_ACTIONS")
    toml = tmp_path / "p.toml"
    toml.write_text("[system]\nmemory_actions = true\n")
    monkeypatch.setenv("PANESCOPE_CONFIG", str(toml))
    config.reload()
    try:
        assert config.value("system.memory_actions") is True
        toml.write_text('[system]\nmemory_actions = "yes please"\n')
        config.reload()
        with pytest.raises(config.ConfigError, match="system.memory_actions"):
            config.validate_all()
    finally:
        monkeypatch.undo()
        config.reload()


# --- the probe -----------------------------------------------------------------------------

def test_switch_off_means_no_sudo_call_at_all(fake):
    fake.install()
    st = probe()
    assert st["state"] == "off" and st["helper"] == memory.HELPER and st["command"] == "panescope memory-helper"
    assert fake.calls() == []


def test_on_without_the_helper_is_missing_and_calls_no_sudo(fake):
    fake.on()
    st = probe()
    assert st["state"] == "missing" and "not installed" in st["detail"] and "panescope memory-helper" in st["detail"]
    assert fake.calls() == []


def test_ready_when_sudo_lists_the_action_and_the_probe_never_runs_it(fake, monkeypatch):
    monkeypatch.setenv("PANESCOPE_SECRET", "x" * 40)
    fake.on()
    fake.install()
    assert probe()["state"] == "ready"
    assert fake.calls() == [f"-n -l {memory.HELPER} drop-caches"]  # -l lists only; one call, one action
    assert "PANESCOPE_SECRET" not in (fake.path / "sudo.env").read_text()


def test_the_probe_runs_nothing_but_sudo_list_whatever_sudo_answers(fake):
    fake.on()
    fake.install()
    for rc in (0, 1, 0, 1):
        fake.answer(rc)
        probe()
    assert fake.calls() == [f"-n -l {memory.HELPER} drop-caches"] * 4


def test_a_refused_sudo_is_missing_with_the_reason(fake):
    fake.on()
    fake.install()
    fake.answer(1, "sudo: a password is required\n")
    st = probe()
    assert st["state"] == "missing" and "a password is required" in st["detail"]
    assert fake.calls() == [f"-n -l {memory.HELPER} drop-caches"]


def test_without_sudo_it_is_missing(fake, monkeypatch):
    fake.on()
    fake.install()
    monkeypatch.setattr(memory, "SUDO", str(fake.path / "no-such-sudo"))
    st = probe()
    assert st["state"] == "missing" and st["detail"] == "sudo is not installed"


# --- the instance route ----------------------------------------------------------------------

def test_the_instance_probes_once_and_again_only_on_a_recheck():
    n = {"calls": 0}

    async def p():
        n["calls"] += 1
        return {"state": "ready", "detail": "", "helper": memory.HELPER, "command": memory.COMMAND}
    clock = Clock()
    inst = Instance({}, clock=clock, memory_probe=p)
    run = asyncio.run
    assert run(inst.memory_actions())["state"] == "ready" and n["calls"] == 1
    clock.t += 10 * inst_mod.CACHE_TTL
    run(inst.memory_actions())                  # no timer: still the first answer
    clock.t += 1
    assert n["calls"] == 1
    run(inst.memory_actions(recheck=True))      # a recheck probes again
    assert n["calls"] == 2
    clock.t += inst_mod.RECHECK_MIN - 1
    run(inst.memory_actions(recheck=True))      # at most every RECHECK_MIN s
    assert n["calls"] == 2


def test_a_failing_probe_reads_as_missing():
    async def boom():
        raise RuntimeError("x")
    st = asyncio.run(Instance({}, memory_probe=boom).memory_actions())
    assert st["state"] == "missing" and st["detail"] == "check failed (RuntimeError)"


@pytest.mark.parametrize("on, installed, rc, state", [
    (False, True, 0, "off"), (True, False, 0, "missing"), (True, True, 1, "missing"), (True, True, 0, "ready")])
def test_the_route_reports_the_three_states(fake, on, installed, rc, state):
    async def nothing():
        return {}
    if on:
        fake.on()
    if installed:
        fake.install()
    fake.answer(rc)
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    app.state.instance = Instance({k: nothing for k in inst_mod.PROBES})
    c = TestClient(app)
    d = c.get("/api/instance", headers=GOOD).json()["memory_actions"]
    assert d["state"] == state and set(d) == {"state", "detail", "helper", "command"}
    if not on:
        assert fake.calls() == []


# --- the installed helper, for doctor ----------------------------------------------------------

def _installed(tmp_path: Path, mode: int = 0o755, folder: int = 0o755) -> Path:
    d = tmp_path / "libexec"
    d.mkdir(exist_ok=True)
    d.chmod(folder)
    h = d / "panescope-memory"
    shutil.copy(memory.source(), h)
    h.chmod(mode)
    return h


def test_no_helper_and_a_sound_one_have_no_problems(tmp_path):
    assert memory.helper_problems(str(tmp_path / "none")) == []
    h = _installed(tmp_path)
    assert memory.helper_problems(str(h), root_uid=os.getuid()) == []


def test_a_helper_root_does_not_own_is_a_problem(tmp_path):
    h = _installed(tmp_path)
    out = memory.helper_problems(str(h), root_uid=os.getuid() + 1)
    assert out[0].startswith(f"the helper {h} can be changed by someone other than root")
    assert out[1].startswith(f"its folder {h.parent} can be changed by someone other than root")
    # the folders above that this user owns (the test's tmp folders) are named too, / and /tmp are not
    above = [ln for ln in out[2:]]
    assert above and all(ln.startswith("the folder ") and " above the helper " in ln for ln in above)
    assert f"the folder {tmp_path} above" in " ".join(above) and "the folder / above" not in " ".join(above)


@pytest.mark.parametrize("mode, folder", [(0o775, 0o755), (0o757, 0o755), (0o755, 0o777)])
def test_a_helper_others_can_write_is_a_problem(tmp_path, mode, folder):
    h = _installed(tmp_path, mode, folder)
    out = memory.helper_problems(str(h), root_uid=os.getuid())
    assert len(out) == 1 and "root access for them" in out[0]


@pytest.mark.parametrize("mode", [0o775, 0o2775, 0o757])
def test_a_folder_above_the_helper_others_can_write_is_a_problem(tmp_path, mode):
    usr_local = tmp_path / "local"  # as /usr/local root:staff 2775 on older Debian
    usr_local.mkdir()
    h = _installed(usr_local)
    usr_local.chmod(mode)
    try:
        out = memory.helper_problems(str(h), root_uid=os.getuid())
    finally:
        usr_local.chmod(0o755)
    assert out == [f"the folder {usr_local} above the helper can be changed by someone other than root (owner uid "
                   f"{os.getuid()}, mode {mode:04o}): they could put another helper in its place, which is root "
                   "access for them"]


def test_a_sticky_folder_above_the_helper_is_sound(tmp_path):
    t = tmp_path / "tmp"
    t.mkdir()
    h = _installed(t)
    t.chmod(0o1777)
    try:
        assert memory.helper_problems(str(h), root_uid=os.getuid()) == []
    finally:
        t.chmod(0o755)


def test_a_symlink_above_the_helper_is_a_problem(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    h = _installed(real)
    (tmp_path / "link").symlink_to(real)
    out = memory.helper_problems(str(tmp_path / "link" / "libexec" / h.name), root_uid=os.getuid())
    assert out == [f"{tmp_path / 'link'} above the helper is not a real folder"]


def test_a_helper_that_differs_or_is_a_link_is_a_problem(tmp_path):
    h = _installed(tmp_path)
    h.write_text(h.read_text() + "# changed\n")
    out = memory.helper_problems(str(h), root_uid=os.getuid())
    assert out == [f"{h} differs from this version's copy: install it again (`panescope memory-helper`)"]
    h.unlink()
    h.symlink_to(memory.source())
    assert memory.helper_problems(str(h), root_uid=os.getuid()) == [f"{h} is not a regular file"]


# --- doctor -----------------------------------------------------------------------------------

def test_doctor_reports_the_three_states(fake, monkeypatch):
    monkeypatch.setattr(memory, "helper_problems", lambda: [])
    c = doctor._memory_check()
    assert c["status"] == "info" and c["detail"].startswith("off") and c["steps"][0]["cmd"] == "panescope memory-helper"
    fake.on()
    c = doctor._memory_check()
    assert c["status"] == "warn" and c["detail"].startswith("on, but the helper is missing")
    fake.install()
    c = doctor._memory_check()
    assert c["status"] == "ok" and c["detail"].startswith("ready") and "steps" not in c
    monkeypatch.setattr(memory, "helper_problems", lambda: ["it differs"])
    c = doctor._memory_check()
    assert c["status"] == "warn" and "it differs" in c["detail"]


# --- panescope memory-helper -------------------------------------------------------------------

def test_the_command_prints_the_install_steps(monkeypatch, capsys):
    monkeypatch.setattr(cli_memory, "current_user", lambda: "alice")
    assert main(["memory-helper"]) == 0
    out = capsys.readouterr().out
    cmds = [ln for ln in out.splitlines() if ln and not ln.startswith("#")]
    src = str(memory.source())
    assert cmds[:3] == ["set -e", "test -x /usr/bin/python3",
                        f"sudo install -D -o root -g root -m 0755 {src} /usr/local/libexec/panescope-memory"]
    digest = hashlib.sha256(memory.source().read_bytes()).hexdigest()
    assert cmds[3] == f"printf '%s  %s\\n' {digest} /usr/local/libexec/panescope-memory | sha256sum -c -"
    assert cmds[4] == ("printf '%s\\n' 'alice ALL=(root) NOPASSWD: /usr/local/libexec/panescope-memory drop-caches'"
                       " | sudo tee /etc/sudoers.d/panescope-memory.new >/dev/null")
    assert cmds[5:] == ["sudo chmod 0440 /etc/sudoers.d/panescope-memory.new",
                        "sudo visudo -c -f /etc/sudoers.d/panescope-memory.new",
                        "sudo mv /etc/sudoers.d/panescope-memory.new /etc/sudoers.d/panescope-memory"]
    assert "memory_actions = true" in out and "panescope memory-helper --remove" in out
    assert subprocess.run(["sh", "-n"], input=out, text=True).returncode == 0  # parsed, never run


def test_the_printed_check_passes_for_the_helper_and_stops_a_changed_copy(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(cli_memory, "current_user", lambda: "alice")
    assert main(["memory-helper"]) == 0
    line = next(ln for ln in capsys.readouterr().out.splitlines() if "sha256sum -c" in ln)
    copy = tmp_path / "helper"
    copy.write_bytes(memory.source().read_bytes())
    run = lambda: subprocess.run(["sh", "-e", "-c", line.replace(memory.HELPER, str(copy)) + "; echo after"],
                                 capture_output=True, text=True)
    ok = run()
    assert ok.returncode == 0 and ok.stdout.endswith("after\n")
    copy.write_bytes(copy.read_bytes() + b"\n# changed\n")
    bad = run()
    assert bad.returncode != 0 and "after" not in bad.stdout


def test_the_command_prints_the_removal(capsys):
    assert main(["memory-helper", "--remove"]) == 0
    cmds = [ln for ln in capsys.readouterr().out.splitlines() if ln and not ln.startswith("#")]
    assert cmds == ["sudo rm -f /etc/sudoers.d/panescope-memory", "sudo rm -f /usr/local/libexec/panescope-memory"]


@pytest.mark.parametrize("user", ["root", "Alice", "al ice", "%admin", "a,b", "x" * 40, "ALL"])
def test_the_command_refuses_a_user_it_cannot_write_into_sudoers(monkeypatch, capsys, user):
    monkeypatch.setattr(cli_memory, "current_user", lambda: user)
    assert main(["memory-helper"]) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.skipif(os.geteuid() == 0, reason="needs an ordinary user")
def test_the_sudoers_user_comes_from_the_uid_never_from_logname_or_user(monkeypatch, capsys):
    import pwd
    me = pwd.getpwuid(os.getuid()).pw_name
    if me == "alice" or not cli_memory._USER.fullmatch(me):
        pytest.skip("needs a user name other than alice that sudoers takes as it is")
    for name in ("USER", "LOGNAME", "LNAME", "USERNAME"):
        monkeypatch.setenv(name, "alice")
    assert main(["memory-helper"]) == 0
    out = capsys.readouterr().out
    assert f"'{me} ALL=(root) NOPASSWD: " in out and "alice" not in out


def test_a_uid_without_a_name_gets_no_sudoers_line(monkeypatch, capsys):
    def missing(uid):
        raise KeyError(uid)
    monkeypatch.setattr(cli_memory.pwd, "getpwuid", missing)
    assert main(["memory-helper"]) == 1
    assert capsys.readouterr().out == ""


def test_the_helper_ships_in_the_package():
    src = memory.source()
    assert src.is_file() and src.name == "memory_helper.py" and src.parent.name == "system"


def test_nothing_about_swap_in_the_helper_the_sudoers_line_or_the_printed_commands(monkeypatch, capsys):
    from panescope.system import memory_helper as mh
    assert memory.ACTIONS == mh.ACTIONS == ("drop-caches",)
    assert "swap" not in memory.source().read_text().lower()
    assert "swap" not in cli_memory.sudoers_line("alice").lower()
    monkeypatch.setattr(cli_memory, "current_user", lambda: "alice")
    assert main(["memory-helper"]) == 0
    assert main(["memory-helper", "--remove"]) == 0
    assert "swap" not in capsys.readouterr().out.lower()


