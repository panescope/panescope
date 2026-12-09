"""``panescope code install [--force]``: the download, the checksum, the archive, ``current``, the unit.

Every test runs with a temporary HOME, XDG_CONFIG_HOME and ``[vscode] install_dir``, a fake
``systemctl`` that records its arguments, and an httpx MockTransport that serves the update service's
recorded answer (``fixtures/vscode``) and a fake archive. The real network, the real user units and the
real install folder are never touched: the fixture refuses to run when a path is outside tmp_path, and
httpx's own transport raises if anything reaches it.
"""
import io
import json
import os
import sys
import tarfile
from pathlib import Path

import httpx
import pytest

from panescope import config
from panescope.cli import main
from panescope.code import install
from panescope.deps import DEPS

ANSWER = json.loads((Path(__file__).parent / "fixtures" / "vscode" / "update-cli-linux-x64.json").read_text())
COMMIT = ANSWER["version"]
FAKE_SYSTEMCTL = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_SD_LOG"
exit 0
"""
FAKE_CODE = b"#!/bin/sh\necho fake vscode cli\n"


def tgz(*members: tuple[str, bytes | None, bytes]) -> bytes:
    """A .tar.gz of (name, data or None for a symlink, link target)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data, target in members:
            ti = tarfile.TarInfo(name)
            if data is None:
                ti.type, ti.linkname = tarfile.SYMTYPE, target.decode()
                tf.addfile(ti)
            else:
                ti.size, ti.mode = len(data), 0o775
                tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


GOOD = tgz(("code", FAKE_CODE, b""))


def sha(b: bytes) -> str:
    import hashlib
    return hashlib.sha256(b).hexdigest()


class Net:
    """The update service and its download, recorded; ``answer`` and ``archive`` may be changed."""

    def __init__(self) -> None:
        self.archive = GOOD
        self.answer = dict(ANSWER, sha256hash=sha(GOOD))
        self.seen: list[str] = []
        self.redirect_to: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.seen.append(url)
        if url.startswith("https://update.code.visualstudio.com/api/update/cli-linux-"):
            arch = url.split("cli-linux-")[1].split("/")[0]
            return httpx.Response(200, json=dict(self.answer, url=self.answer["url"].replace("x64", arch)))
        if self.redirect_to and url == self.answer["url"]:
            return httpx.Response(302, headers={"Location": self.redirect_to})
        if url.split("://", 1)[1].startswith("vscode.download.prss.microsoft.com/"):  # http too: only the rule refuses it
            return httpx.Response(200, content=self.archive)
        return httpx.Response(404)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home, xdg, opt, b = tmp_path / "home", tmp_path / "xdg", tmp_path / "opt" / "panescope-code", tmp_path / "bin"
    for d in (home, xdg, b):
        d.mkdir(parents=True)
    (b / "systemctl").write_text(FAKE_SYSTEMCTL)
    (b / "systemctl").chmod(0o755)
    log = tmp_path / "systemctl.log"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("FAKE_SD_LOG", str(log))
    monkeypatch.setenv("PANESCOPE_CODE_INSTALL_DIR", str(opt))
    monkeypatch.setenv("PANESCOPE_CODE_SYSTEMCTL", f"{b / 'systemctl'} --user")
    monkeypatch.setenv("PANESCOPE_CODE", "1")
    monkeypatch.delenv("PANESCOPE_CODE_SOCKET", raising=False)
    config.reload()
    net = Net()
    monkeypatch.setattr(install, "_transport", lambda: httpx.MockTransport(net))

    def no_network(self, request):
        raise AssertionError(f"the suite reached the network: {request.url}")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", no_network)
    # Fail closed: nothing below may name a path outside tmp_path.
    for p in (install.unit_path(), install.install_dir()):
        assert str(p).startswith(str(tmp_path)), p
    yield type("Env", (), {"home": home, "opt": opt, "unit": install.unit_path(), "net": net,
                           "log": lambda: log.read_text().splitlines() if log.exists() else []})
    monkeypatch.undo()
    config.reload()


def run(force=False, answer="yes\n", machine="x86_64"):
    out = io.StringIO()
    rc = install.run(force=force, stdin=io.StringIO(answer), out=out, machine=machine)
    return rc, out.getvalue()


def nothing_changed(e) -> None:
    """No download unpacked, no current, no unit, no leftover temporary folder."""
    assert not (e.opt / f"code-{COMMIT}").exists()
    assert sorted(p.name for p in e.opt.iterdir()) == [] if e.opt.exists() else True
    assert not e.unit.exists() and not e.unit.is_symlink()


# --- the whole path -----------------------------------------------------------------------------

def test_fresh_install_from_the_recorded_answer(env):
    rc, out = run()
    assert rc == 0, out
    assert env.net.seen == ["https://update.code.visualstudio.com/api/update/cli-linux-x64/stable/latest",
                            ANSWER["url"]]
    code = env.opt / f"code-{COMMIT}" / "code"
    assert code.read_bytes() == FAKE_CODE and not code.is_symlink() and (code.stat().st_mode & 0o777) == 0o755
    assert os.readlink(env.opt / "current") == f"code-{COMMIT}"
    assert sorted(p.name for p in env.opt.iterdir()) == ["code-" + COMMIT, "current"]  # no temporary left
    text = env.unit.read_text()
    assert text.splitlines()[0] == install.MARKER
    assert f"ExecStart={env.opt}/current/code serve-web" in text
    for want in ("--socket-path %t/panescope-code/code.sock", "RuntimeDirectory=panescope-code",
                 "RuntimeDirectoryMode=0700", "--without-connection-token", f"--commit-id {COMMIT}",
                 "--accept-server-license-terms", "--server-base-path /code"):
        assert want in text
    assert "[Install]" not in text  # never enabled at boot (D79)
    assert env.log() == ["--user daemon-reload"]
    assert install.LICENSE_URL in out and "1.149.1" in out


def test_arm64_asks_for_the_arm64_cli(env):
    rc, out = run(machine="aarch64")
    assert rc == 0, out
    assert env.net.seen[0] == "https://update.code.visualstudio.com/api/update/cli-linux-arm64/stable/latest"


def test_unknown_machine_refused_before_anything(env):
    rc, _ = run(machine="riscv64")
    assert rc == 1 and env.net.seen == []
    nothing_changed(env)


def test_the_cli_entry_passes_force_and_reads_stdin(env, monkeypatch):
    monkeypatch.setattr(install.platform, "machine", lambda: "x86_64")
    env.unit.parent.mkdir(parents=True)
    env.unit.write_text("[Service]\nExecStart=/somewhere/else\n")
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert main(["code", "install"]) == 1
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert main(["code", "install", "--force"]) == 0
    assert env.unit.read_text().splitlines()[0] == install.MARKER


# --- whose it is ----------------------------------------------------------------------------------

def test_an_unmarked_unit_needs_force_and_is_kept_as_bak(env):
    env.unit.parent.mkdir(parents=True)
    env.unit.write_text("[Service]\nExecStart=/usr/bin/true\n")
    rc, _ = run()
    assert rc == 1 and env.net.seen == []
    assert env.unit.read_text() == "[Service]\nExecStart=/usr/bin/true\n"
    rc, out = run(force=True)
    assert rc == 0, out
    assert env.unit.read_text().splitlines()[0] == install.MARKER
    assert (env.unit.parent / "panescope-code.service.bak").read_text() == "[Service]\nExecStart=/usr/bin/true\n"


def test_a_current_without_a_unit_needs_force(env):
    env.opt.mkdir(parents=True, mode=0o755)
    os.symlink("code-old", env.opt / "current")
    rc, _ = run()
    assert rc == 1 and env.net.seen == [] and os.readlink(env.opt / "current") == "code-old"
    assert not env.unit.exists()
    rc, out = run(force=True)
    assert rc == 0, out
    assert os.readlink(env.opt / "current") == f"code-{COMMIT}"


def test_a_marked_unit_goes_ahead_and_the_same_commit_is_reinstalled(env):
    assert run()[0] == 0
    (env.opt / f"code-{COMMIT}" / "code").write_bytes(b"stale")
    rc, out = run()
    assert rc == 0, out
    assert (env.opt / f"code-{COMMIT}" / "code").read_bytes() == FAKE_CODE
    assert sorted(p.name for p in env.opt.iterdir()) == ["code-" + COMMIT, "current"]
    assert "keeps its old version" in out


def test_a_foreign_file_at_code_commit_is_refused(env):
    env.opt.mkdir(parents=True, mode=0o755)
    (env.opt / f"code-{COMMIT}").write_bytes(b"an older layout: the binary itself")
    rc, _ = run()
    assert rc == 1
    assert (env.opt / f"code-{COMMIT}").read_bytes() == b"an older layout: the binary itself"
    assert not (env.opt / "current").is_symlink() and not env.unit.exists()


# --- symlinks ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("force", [False, True])
def test_a_symlinked_unit_is_refused_even_with_force(env, tmp_path, force):
    target = tmp_path / "repo-unit.service"
    target.write_text("[Service]\nExecStart=/kept\n")
    env.unit.parent.mkdir(parents=True)
    os.symlink(target, env.unit)
    rc, _ = run(force=force)
    assert rc == 1 and env.net.seen == []
    assert os.readlink(env.unit) == str(target) and target.read_text() == "[Service]\nExecStart=/kept\n"


def test_current_is_replaced_never_followed(env, tmp_path):
    assert run()[0] == 0
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "code").write_bytes(b"not ours")
    os.unlink(env.opt / "current")
    os.symlink(elsewhere, env.opt / "current")
    rc, out = run()
    assert rc == 0, out
    assert os.readlink(env.opt / "current") == f"code-{COMMIT}"
    assert sorted(p.name for p in elsewhere.iterdir()) == ["code"] and (elsewhere / "code").read_bytes() == b"not ours"


def test_current_pointing_at_a_file_is_not_written_through(env, tmp_path):
    assert run()[0] == 0
    f = tmp_path / "a-file"
    f.write_bytes(b"keep me")
    os.unlink(env.opt / "current")
    os.symlink(f, env.opt / "current")
    assert run()[0] == 0
    assert f.read_bytes() == b"keep me" and os.readlink(env.opt / "current") == f"code-{COMMIT}"


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("kind", ["folder", "file"])
def test_a_real_current_is_refused_even_with_force(env, force, kind):
    env.opt.mkdir(parents=True, mode=0o755)
    cur = env.opt / "current"
    if kind == "folder":
        cur.mkdir()
        (cur / "code").write_bytes(b"x")
    else:
        cur.write_bytes(b"x")
    rc, _ = run(force=force)
    assert rc == 1 and env.net.seen == []
    assert not cur.is_symlink() and (cur.is_dir() if kind == "folder" else cur.read_bytes() == b"x")
    assert not env.unit.exists()


# --- the archive and the checksum ---------------------------------------------------------------

def test_a_wrong_checksum_stops_before_unpacking(env):
    env.net.answer = dict(ANSWER)  # the real archive's hash: the fake archive does not match it
    rc, _ = run()
    assert rc == 1 and env.net.seen[-1] == ANSWER["url"]
    assert sorted(p.name for p in env.opt.iterdir()) == []  # nothing unpacked, no temporary left
    assert not env.unit.exists() and env.log() == []


@pytest.mark.parametrize("members", [
    (("code", FAKE_CODE, b""), ("extra", b"second member", b"")),
    (("../../../code", FAKE_CODE, b""),),  # from install_dir/.install-*/code-dir up to tmp_path/opt
    (("{tmp}/abs-code", FAKE_CODE, b""),),  # an absolute path, inside tmp_path
    (("code", None, b"/etc/passwd"),),
    (("bin/code", FAKE_CODE, b""),),
    (),
], ids=["second-member", "dotdot", "absolute", "symlink", "subfolder", "empty"])
def test_an_archive_other_than_one_regular_code_is_refused(env, tmp_path, members):
    env.net.archive = tgz(*((n.replace("{tmp}", str(tmp_path)), d, t) for n, d, t in members))
    env.net.answer = dict(ANSWER, sha256hash=sha(env.net.archive))
    rc, _ = run()
    assert rc == 1
    assert sorted(p.name for p in env.opt.iterdir()) == []
    assert not (tmp_path / "opt" / "code").exists() and not (tmp_path / "abs-code").exists()
    assert not env.unit.exists() and env.log() == []


@pytest.mark.parametrize("change", [{"url": "http://vscode.download.prss.microsoft.com/x.tar.gz"},
                                    {"sha256hash": None}, {"version": "1.149.1"}],
                         ids=["http-url", "no-sha256", "no-commit"])
def test_a_bad_update_answer_is_refused(env, change):
    env.net.answer = dict(env.net.answer, **change)
    rc, _ = run()
    assert rc == 1 and len(env.net.seen) == 1
    nothing_changed(env)


def test_a_redirect_to_http_is_refused(env):
    env.net.redirect_to = "http://vscode.download.prss.microsoft.com/plain.tar.gz"
    rc, _ = run()
    assert rc == 1 and not (env.opt / "current").is_symlink() and not env.unit.exists()


# --- the licence, the socket ----------------------------------------------------------------------

@pytest.mark.parametrize("answer", ["no\n", "\n", "", "yes please\n"])
def test_anything_but_yes_to_the_licence_stops(env, answer):
    rc, out = run(answer=answer)
    assert rc == 1 and env.net.seen == []
    assert install.LICENSE_URL in out
    assert not env.opt.exists() and not env.unit.exists() and env.log() == []


def test_a_socket_setting_elsewhere_is_refused(env, monkeypatch, tmp_path):
    monkeypatch.setenv("PANESCOPE_CODE_SOCKET", str(tmp_path / "open" / "code.sock"))
    config.reload()
    rc, _ = run()
    assert rc == 1 and env.net.seen == []
    nothing_changed(env)


@pytest.mark.parametrize("mode,private,ok", [(0o757, True, False), (0o775, False, False), (0o775, True, True),
                                             (0o755, False, True)])
def test_an_install_dir_others_can_write_to_is_refused(env, monkeypatch, mode, private, ok):
    env.opt.mkdir(parents=True, mode=0o755)
    env.opt.chmod(mode)
    monkeypatch.setattr(install, "_group_is_private", lambda gid: private)
    rc, _ = run()
    assert (rc == 0) is ok and env.unit.exists() is ok
    assert len(env.net.seen) == (2 if ok else 0)


# --- what ships and what the hint says --------------------------------------------------------------

def test_the_template_ships_in_the_package():
    assert install.TEMPLATE.is_file() and install.TEMPLATE.parent == Path(install.__file__).parent
    text = install.render_unit(Path("/opt/my code"), COMMIT)
    assert 'ExecStart="/opt/my code/current/code" serve-web' in text and "@" not in text


def test_the_missing_dependency_hint_names_the_command():
    steps = DEPS["vscode"]["steps"]
    assert any(s.get("cmd") == "panescope code install" for s in steps)
    assert not any("ln -sfn" in s.get("cmd", "") for s in steps)


# --- failures leave nothing half done -------------------------------------------------------------

OTHER = "0123456789abcdef0123456789abcdef01234567"


def test_a_newline_in_install_dir_is_refused_before_anything(env, monkeypatch, tmp_path, capsys):
    bad = str(tmp_path / "opt") + "\nExecStartPre=/bin/sh"
    monkeypatch.setenv("PANESCOPE_CODE_INSTALL_DIR", bad)
    rc, out = run()
    assert rc == 1 and env.net.seen == [] and "Do you accept" not in out
    assert "newline" in capsys.readouterr().err
    assert not os.path.lexists(bad) and not env.opt.exists() and not env.unit.exists()


def test_an_empty_systemctl_is_refused_before_anything(env, monkeypatch, tmp_path, capsys):
    toml = tmp_path / "panescope.toml"
    toml.write_text('[vscode]\nsystemctl = ""\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(toml))
    monkeypatch.delenv("PANESCOPE_CODE_SYSTEMCTL")
    config.reload()
    rc, _ = run()
    assert rc == 1 and env.net.seen == [] and "systemctl is empty" in capsys.readouterr().err
    nothing_changed(env)


def test_a_unit_folder_that_cannot_be_written_changes_nothing(env):
    assert run()[0] == 0
    before = env.unit.read_text()
    env.net.answer["version"] = OTHER
    env.unit.parent.chmod(0o555)
    try:
        rc, out = run()
    finally:
        env.unit.parent.chmod(0o755)
    assert rc == 1, out
    assert ANSWER["url"] not in env.net.seen[2:]  # the update service was asked; nothing was downloaded
    assert os.readlink(env.opt / "current") == f"code-{COMMIT}"
    assert sorted(p.name for p in env.opt.iterdir()) == ["code-" + COMMIT, "current"]
    assert sorted(p.name for p in env.unit.parent.iterdir()) == [env.unit.name] and env.unit.read_text() == before


@pytest.mark.parametrize("first", [True, False])
def test_a_failed_unit_rename_puts_current_back(env, monkeypatch, first):
    if not first:
        assert run()[0] == 0
        env.net.answer["version"] = OTHER

    real = os.replace

    def replace(src, dst, *a, **k):  # the unit's rename fails; every other rename works
        if Path(dst) == env.unit:
            raise OSError(30, "Read-only file system")
        return real(src, dst, *a, **k)
    monkeypatch.setattr(install.os, "replace", replace)
    rc, _ = run()
    assert rc == 1
    cur = env.opt / "current"
    assert (not os.path.lexists(cur)) if first else os.readlink(cur) == f"code-{COMMIT}"
    assert not [p for p in env.unit.parent.iterdir() if ".tmp-" in p.name] if env.unit.parent.exists() else True


def test_a_second_force_keeps_the_first_bak(env):
    env.unit.parent.mkdir(parents=True)
    env.unit.write_text("[Service]\nExecStart=/first\n")
    assert run(force=True)[0] == 0
    env.unit.write_text("[Service]\nExecStart=/second\n")
    rc, out = run(force=True)
    assert rc == 0, out
    bak, bak1 = env.unit.parent / (env.unit.name + ".bak"), env.unit.parent / (env.unit.name + ".bak.1")
    assert bak.read_text() == "[Service]\nExecStart=/first\n" and bak1.read_text() == "[Service]\nExecStart=/second\n"
    assert f"kept as {bak1}" in out


@pytest.mark.parametrize("closed", ["none", "closed"])
def test_a_closed_standard_input_is_refused_cleanly(env, monkeypatch, capsys, closed):
    monkeypatch.setattr(install.platform, "machine", lambda: "x86_64")
    if closed == "none":
        monkeypatch.setattr(sys, "stdin", None)  # what Python sets when fd 0 is closed
    else:
        s = io.StringIO("yes\n")
        s.close()
        monkeypatch.setattr(sys, "stdin", s)
    assert main(["code", "install"]) == 1
    assert "standard input" in capsys.readouterr().err
    assert env.net.seen == []
    nothing_changed(env)
