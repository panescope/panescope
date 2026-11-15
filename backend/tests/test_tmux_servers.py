"""Server discovery, the version check and the registry of watchers (tmux/servers.py, tmux/__init__.py).

Everything here lives in the run's private TMUX_TMPDIR (conftest): real tmux 3.8 servers on throwaway sockets,
a compiled stub that listens on a socket like a tmux server and prints an old version for ``-V``, and sockets
bound by the test process itself. The stub counts every connection it accepts, so "no command at all" is
checked at the socket, not only in our code. Servers are ended with ``kill-server`` on their own socket and the
stub (not tmux) with a signal to the child we started; never a tmux process by pid.
"""
import asyncio
import os
import secrets
import shutil
import socket
import struct
import subprocess
import time

import pytest

from panescope import config
from panescope.tmux import NotWatchable, Registry, TmuxService, cli, servers
from panescope.tmux.control import ControlClient

STUB_C = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/socket.h>
#include <sys/un.h>
int main(int argc, char **argv) {
#ifdef ARGV0_VER
    if (argc > 1 && strcmp(argv[1], "-V") == 0) {  /* as real tmux: its own program name, then the version */
        const char *b = strrchr(argv[0], '/'); printf("%s %s\n", b ? b + 1 : argv[0], ARGV0_VER); return 0; }
#endif
    if (argc > 1 && strcmp(argv[1], "-V") == 0) { puts(VER); return 0; }
    if (argc != 3) return 1;
    int s = socket(AF_UNIX, SOCK_STREAM, 0);
    struct sockaddr_un a;
    memset(&a, 0, sizeof a);
    a.sun_family = AF_UNIX;
    strncpy(a.sun_path, argv[1], sizeof a.sun_path - 1);
    unlink(argv[1]);
    if (bind(s, (struct sockaddr *)&a, sizeof a) != 0 || listen(s, 8) != 0) return 2;
    FILE *f = fopen(argv[2], "a");
    fprintf(f, "ready\n");
    fflush(f);
    for (;;) {
        int c = accept(s, 0, 0);
        if (c >= 0) { fprintf(f, "accept\n"); fflush(f); close(c); }
    }
}
"""


@pytest.fixture(scope="module")
def stubs(tmp_path_factory):
    """version text -> path of a stub binary printing it for -V."""
    cc = shutil.which("cc") or shutil.which("gcc")
    if not cc:
        pytest.skip("no C compiler for the tmux stub")
    d = tmp_path_factory.mktemp("stubs")
    (d / "stub.c").write_text(STUB_C)
    made = {}

    def make(version: str) -> str:
        if version not in made:
            out = d / f"tmux-stub-{len(made)}"
            flags = ([f'-DARGV0_VER="{version[6:]}"', '-DVER=""'] if version.startswith("argv0 ")
                     else [f'-DVER="{version}"'])
            subprocess.run([cc, *flags, "-o", str(out), str(d / "stub.c")], check=True)
            made[version] = str(out)
        return made[version]
    return make


@pytest.fixture
def sockdir():
    d = servers.socket_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _name(prefix="psx"):
    return f"{prefix}-{secrets.token_hex(4)}"


def _tmux(name, *args, check=False):
    return subprocess.run([cli.TMUX_BIN, "-L", name, *args], capture_output=True, text=True,
                          env=cli.child_env(), timeout=10, check=check)


@pytest.fixture
def real_server():
    """Start a tmux 3.8 server on a throwaway socket in the private folder; ended with kill-server."""
    started = []

    def start(name=None):
        name = name or _name()
        _tmux(name, "-f", "/dev/null", "new-session", "-d", "-s", "pstest-srv", "-x", "80", "-y", "24", check=True)
        started.append(name)
        return name, os.path.join(servers.socket_dir(), name)
    yield start
    for n in started:
        _tmux(n, "kill-server")


@pytest.fixture
def stub_listener(tmp_path):
    procs = []

    def start(binary, path):
        log = tmp_path / f"stub-{len(procs)}.log"
        p = subprocess.Popen([binary, path, str(log)])
        procs.append(p)
        for _ in range(200):
            if log.exists() and "ready" in log.read_text():
                break
            time.sleep(0.02)
        else:
            raise AssertionError("stub did not start")
        return p, log
    yield start
    for p in procs:   # our own stub child, not tmux
        p.terminate()
        p.wait(5)


@pytest.fixture
def py_listeners():
    socks = []

    def bind(path, keep=True):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        s.listen(1)
        if keep:
            socks.append(s)
        else:
            s.close()   # leaves a stale socket file behind
        return path
    yield bind
    for s in socks:
        s.close()


@pytest.fixture
def recording_tmux(tmp_path, monkeypatch):
    """cli.TMUX_BIN becomes a wrapper that logs every call, then runs the real tmux."""
    log = tmp_path / "calls.log"
    log.write_text("")
    w = tmp_path / "tmux-rec"
    w.write_text(f'#!/bin/sh\necho "$*" >> {log}\nexec {cli.TMUX_BIN} "$@"\n')
    w.chmod(0o755)
    monkeypatch.setattr(cli, "TMUX_BIN", str(w))
    return log


def _info(name):
    return next((i for i in servers.discover(servers.Probe()) if i.name == name), None)


def _control_clients(name):
    r = _tmux(name, "-N", "list-clients", "-F", "#{client_control_mode}")
    return [ln for ln in r.stdout.split() if ln == "1"]


def _wait(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.1)
    return cond()


async def _await(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.1)
    return cond()


# --- the private folder, the default server ------------------------------------------

def test_socket_folder_is_private():
    uid = os.getuid()
    assert servers.socket_dir() != f"/tmp/tmux-{uid}"
    assert servers.socket_dir() == os.path.join(os.environ["TMUX_TMPDIR"], f"tmux-{uid}")


def test_default_listed_first_and_unchanged():
    infos = servers.discover(servers.Probe())
    d = infos[0]
    assert d.default and d.name == cli.TMUX_SOCKET and d.running and d.watchable and d.reason is None
    assert servers.parse_version("tmux " + d.version)[1] >= cli.MIN_VERSION
    assert d.ref is None   # the calls keep today's argv
    assert cli.base_argv() == cli.base_argv(None) == [cli.TMUX_BIN, "-L", cli.TMUX_SOCKET]
    assert sum(i.default for i in infos) == 1
    reg = Registry(TmuxService())
    assert reg.service(None) is reg.default and reg.service(cli.TMUX_SOCKET) is reg.default
    assert asyncio.run(reg.pick(None, "b1")) is reg.default


def test_default_never_hidden():
    assert not servers.hidden(servers.default_name(), ["*"])
    assert servers.hidden("pstest-abc", ["pstest-*"]) and not servers.hidden("psx-abc", ["pstest-*"])


def test_hide_default_setting():
    assert config.value("tmux.hide") == ["pstest-*", "panescope-dev*"]


@pytest.mark.parametrize("out,want", [
    ("tmux 3.8", ("3.8", (3, 8))), ("tmux 3.2a", ("3.2a", (3, 2))), ("tmux next-3.9", ("next-3.9", (3, 9))),
    ("tmux 3.5-rc\n", ("3.5-rc", (3, 5))), ("tmux master", None), ("Python 3.13.1", None), ("", None),
    ("tmux 3.8 extra words", None),
])
def test_parse_version(out, want):
    assert servers.parse_version(out) == want


def test_default_started_as_today_when_absent(monkeypatch, sockdir):
    name = _name("pstest-dflt")
    monkeypatch.setattr(cli, "TMUX_SOCKET", name)
    monkeypatch.setattr(cli, "in_service_unit", lambda: False)
    try:
        d = servers.discover(servers.Probe())[0]
        assert d.default and d.name == name and not d.running and d.watchable
        asyncio.run(cli.new_session("-d", "-s", "pstest-a"))
        d = servers.discover(servers.Probe())[0]
        assert d.running and d.watchable and d.version
    finally:
        _tmux(name, "kill-server")


def test_other_server_never_started(sockdir):
    srv = cli.Server(_name(), os.path.join(sockdir, "psx-absent-" + secrets.token_hex(3)))
    with pytest.raises(cli.ServerRefused):
        asyncio.run(cli.new_session("-d", "-s", "pstest-a", server=srv))
    with pytest.raises(cli.ServerRefused):
        asyncio.run(cli.run("list-sessions", server=srv))
    assert not os.path.exists(srv.socket)


# --- what is listed ------------------------------------------------------------------

def test_real_server_listed_watchable(real_server):
    name, path = real_server()
    i = _info(name)
    assert i is not None and i.running and i.watchable and i.path == path and not i.default
    assert i.ref == cli.Server(name, path)
    assert i.api() == {"name": name, "default": False, "running": True, "version": i.version,
                       "watchable": True, "reason": None}


def test_skipped_silently(sockdir, py_listeners, tmp_path):
    stale = py_listeners(os.path.join(sockdir, _name("psstale")), keep=False)
    hidden = py_listeners(os.path.join(sockdir, _name("pstest-hid")))
    bad = py_listeners(os.path.join(sockdir, "bad name " + secrets.token_hex(2)))
    plain = os.path.join(sockdir, _name("psfile"))
    open(plain, "w").close()
    target = py_listeners(str(tmp_path / "elsewhere.sock"))
    link = os.path.join(sockdir, _name("pslink"))
    os.symlink(target, link)
    try:
        names = {i.name for i in servers.discover(servers.Probe())}
        for p in (stale, hidden, bad, plain, link):
            assert os.path.basename(p) not in names
        assert os.path.exists(stale)   # never deleted: not ours
    finally:
        for p in (stale, plain, link, hidden, bad):
            os.unlink(p)


def test_hidden_name_unreachable(sockdir, py_listeners):
    p = py_listeners(os.path.join(sockdir, _name("pstest-hid")))
    try:
        with pytest.raises(cli.ServerRefused):
            asyncio.run(cli.run("list-sessions", server=cli.Server(os.path.basename(p), p)))
    finally:
        os.unlink(p)


def test_other_owner_skipped(real_server):
    name, _ = real_server()
    assert name in {i.name for i in servers.discover(servers.Probe())}
    assert name not in {i.name for i in servers.discover(servers.Probe(), uid=os.getuid() + 4242)}


def test_cap(sockdir, py_listeners):
    paths = [py_listeners(os.path.join(sockdir, f"pscap-{k:02d}-{secrets.token_hex(2)}")) for k in range(20)]
    try:
        infos = servers.discover(servers.Probe())
        assert len(infos) == servers.MAX_SERVERS and infos[0].default
        others = [i.name for i in infos[1:]]
        assert others == sorted(others)
    finally:
        for p in paths:
            os.unlink(p)


def test_not_tmux_never_run(sockdir, py_listeners, stubs, stub_listener, tmp_path):
    """A listener that is not tmux (python here) is not watchable, and its binary is not even run for -V."""
    p = py_listeners(os.path.join(sockdir, _name("pspy")))
    other = tmp_path / "not-a-multiplexer"
    shutil.copy(stubs("tmux 3.8"), other)   # prints a good version, but its name says it is something else
    name = _name("psother")
    _, log = stub_listener(str(other), os.path.join(sockdir, name))
    try:
        i = _info(os.path.basename(p))
        assert i is not None and not i.watchable and i.version is None and "not tmux" in i.reason
        j = _info(name)
        assert j is not None and not j.watchable and j.version is None and "not tmux" in j.reason
        assert log.read_text().count("accept") == 0
    finally:
        os.unlink(p)


# --- old, deleted, unclear binaries: no command at all ----------------------------------

def test_old_version_gets_no_command(stubs, sockdir, stub_listener, recording_tmux):
    name = _name("psold")
    path = os.path.join(sockdir, name)
    _, log = stub_listener(stubs("tmux 3.2a"), path)
    i = _info(name)
    assert i is not None and i.running and not i.watchable and i.version == "3.2a"
    assert i.reason == "tmux 3.2a — not watched, it could crash"
    srv = i.ref
    for call in (cli.run("list-sessions", server=srv), cli.list_panes_clients(server=srv),
                 cli.capture("%0", server=srv), cli.new_session("-d", server=srv)):
        with pytest.raises(cli.ServerRefused):
            asyncio.run(call)
    c = ControlClient("$0", lambda *a: None, lambda *a: None, server=srv)
    assert asyncio.run(c.run()) is None and c.refused == i.reason and c.pid is None
    reg = Registry(TmuxService())
    asyncio.run(reg.scan())
    assert reg.lookup(name).watchable is False
    with pytest.raises(NotWatchable) as e:
        asyncio.run(reg.pick(name, "b1"))
    assert name not in str(e.value) and reg.service(name) is None
    assert log.read_text().count("accept") == 0
    assert recording_tmux.read_text() == ""


def test_old_version_named_by_argv0(stubs, sockdir, stub_listener):
    """Real tmux prints its program name for -V; run through /proc/<pid>/exe that would be "exe", not "tmux"."""
    name = _name("psold")
    path = os.path.join(sockdir, name)
    _, log = stub_listener(stubs("argv0 3.2a"), path)
    i = _info(name)
    assert i is not None and i.running and not i.watchable and i.version == "3.2a"
    assert i.reason == "tmux 3.2a — not watched, it could crash"
    assert log.read_text().count("accept") == 0


@pytest.mark.parametrize("version", ["tmux 3.8", "tmux 3.2a"])
def test_deleted_binary(stubs, sockdir, stub_listener, tmp_path, version):
    copy = tmp_path / "tmux-gone"
    shutil.copy(stubs(version), copy)
    name = _name("psdel")
    _, log = stub_listener(str(copy), os.path.join(sockdir, name))
    copy.unlink()
    i = _info(name)
    assert i is not None and not i.watchable and "deleted" in i.reason
    with pytest.raises(cli.ServerRefused):
        asyncio.run(cli.run("list-sessions", server=i.ref))
    assert log.read_text().count("accept") == 0


def test_unclear_version(stubs, sockdir, stub_listener):
    name = _name("psodd")
    _, log = stub_listener(stubs("tmux master"), os.path.join(sockdir, name))
    i = _info(name)
    assert i is not None and not i.watchable and "unclear" in i.reason
    assert log.read_text().count("accept") == 0


def test_default_server_checked_before_attach(stubs, stub_listener, monkeypatch, sockdir):
    """The default server gets the same check: an old tmux on its socket is never attached to."""
    name = _name("pstest-dold")
    _, log = stub_listener(stubs("tmux 3.2a"), os.path.join(sockdir, name))
    monkeypatch.setattr(cli, "TMUX_SOCKET", name)
    d = servers.discover(servers.Probe())[0]
    assert d.default and d.running and not d.watchable and d.version == "3.2a"
    c = ControlClient("$0", lambda *a: None, lambda *a: None)
    assert asyncio.run(c.run()) is None and "3.2a" in c.refused
    assert log.read_text().count("accept") == 0


# --- the file at the path, not the path string ----------------------------------------------

def _swap_check(real_name, path_a, stub_log):
    """path_a now holds the stub's socket file: it is refused, nothing reaches the stub, the real server is intact."""
    i = _info(real_name)
    assert i is not None and not i.watchable and i.version == "3.2a"
    assert not servers.Probe().check(path_a).ok
    with pytest.raises(cli.ServerRefused):
        asyncio.run(cli.run("list-sessions", server=cli.Server(real_name, path_a)))
    c = ControlClient("$0", lambda *a: None, lambda *a: None, server=cli.Server(real_name, path_a))
    assert asyncio.run(c.run()) is None and c.pid is None
    assert stub_log.read_text().count("accept") == 0


def test_renamed_socket_file(real_server, stubs, stub_listener, sockdir):
    """Swapping socket files by rename: a name is judged by the listener of the file now there."""
    name_a, path_a = real_server(_name("pschk-a"))
    name_b = _name("pschk-b")
    path_b = os.path.join(sockdir, name_b)
    _, log = stub_listener(stubs("tmux 3.2a"), path_b)
    assert servers.Probe().check(path_a).ok
    path_z = os.path.join(sockdir, _name("pschk-z"))
    os.rename(path_a, path_z)
    os.rename(path_b, path_a)
    try:
        _swap_check(name_a, path_a, log)
        z = servers.Probe().check(path_z)
        assert z.ok and z.version is not None      # the real server, under its new file name
        assert servers.Probe().check(path_b).reason == "not running"
    finally:
        os.replace(path_z, path_a)                 # back, so kill-server reaches the real server


def test_hard_linked_socket_file(real_server, stubs, stub_listener, sockdir):
    name_a, path_a = real_server(_name("pschk-a"))
    keep = path_a + ".keep"
    os.link(path_a, keep)
    name_b = _name("pschk-b")
    path_b = os.path.join(sockdir, name_b)
    _, log = stub_listener(stubs("tmux 3.2a"), path_b)
    os.unlink(path_a)
    os.link(path_b, path_a)
    try:
        _swap_check(name_a, path_a, log)
        assert servers.Probe().check(keep).ok
    finally:
        os.replace(keep, path_a)


def test_listener_lookup_unavailable(real_server, stubs, stub_listener, sockdir, monkeypatch):
    """No socket table: every server is refused, the default included, and nothing is sent to any of them."""
    name, path = real_server()
    sname = _name("psnodiag")
    _, log = stub_listener(stubs("tmux 3.8"), os.path.join(sockdir, sname))

    def broken():
        raise servers.ListenersUnavailable("test")
    monkeypatch.setattr(servers, "listener_files", broken)
    infos = {i.name: i for i in servers.discover(servers.Probe())}
    assert infos[cli.TMUX_SOCKET].running and not infos[cli.TMUX_SOCKET].watchable
    for n in (name, sname):
        assert not infos[n].watchable and "cannot be read" in infos[n].reason
    with pytest.raises(cli.ServerRefused):
        asyncio.run(cli.run("list-sessions", server=cli.Server(sname, os.path.join(sockdir, sname))))
    with pytest.raises(cli.ServerRefused):
        asyncio.run(servers.gate(None, servers.Probe()))
    assert log.read_text().count("accept") == 0


def test_listener_files_reads_only_the_kernel(monkeypatch):
    """A datagram on the netlink socket from any sender but the kernel (port id 0) is skipped, not believed."""
    def msg(typ, body=b""):
        return servers._NLHDR.pack(servers._NLHDR.size + len(body), typ, 0, 1, 0) + body
    vfs = struct.pack("=HHII", 12, servers._UNIX_DIAG_VFS, 777, 0x800001)
    forged = msg(servers._SOCK_DIAG_BY_FAMILY,
                 servers._DIAG_MSG.pack(socket.AF_UNIX, socket.SOCK_STREAM, servers._TCP_LISTEN, 0, 4242, 0, 0) + vfs)
    replies = [(forged + msg(servers._NLMSG_DONE), (31337, 0)), (msg(servers._NLMSG_DONE), (0, 0))]

    class Fake:
        def __init__(self, *a):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def settimeout(self, t):
            pass

        def sendto(self, data, addr):
            pass

        def recvfrom(self, n):
            return replies.pop(0)
    monkeypatch.setattr(servers.socket, "socket", Fake)
    assert servers.listener_files() == {}
    replies[:] = [(forged + msg(servers._NLMSG_DONE), (0, 0))]
    assert servers.listener_files() == {(0x800001, 777): [4242]}   # the same answer from the kernel counts


def test_socket_table_is_readable():
    """On this machine the lookup itself works: every listener bound to a path has its file."""
    files = servers.listener_files()
    d = servers.default_path()
    st = os.lstat(d)
    assert files.get((servers._kdev(st.st_dev), st.st_ino & 0xFFFFFFFF))


# --- the registry: watch only while picked ------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_unpicked_server_has_no_client(real_server):
    name, _ = real_server()

    async def go():
        reg = Registry(TmuxService())
        await reg.scan()
        assert reg.lookup(name).watchable and reg.service(name) is None
        await asyncio.sleep(1.0)
    asyncio.run(go())
    assert _control_clients(name) == []


def test_watcher_while_picked_then_60s(real_server):
    name, _ = real_server()
    clock = Clock()

    async def go():
        reg = Registry(TmuxService(), clock=clock)
        await reg.scan()
        svc = await reg.pick(name, "b1")
        assert reg.service(name) is svc and svc.server == cli.Server(name, reg.lookup(name).path)
        assert await _await(lambda: any(s["name"] == "pstest-srv" for s in svc.model.sessions))
        assert await _await(lambda: bool(_control_clients(name)))
        assert await reg.pick(name, "b2") is svc        # one watcher per server
        assert set(reg.watched()) == {reg.default_name, name}
        reg.unpick(name, "b1")
        reg.unpick(name, "b2")
        clock.t += 59
        await reg.reap()
        assert reg.service(name) is svc and svc.running
        await reg.pick(name, "b3")                      # back within 60 s: the clock restarts at the next leave
        reg.unpick(name, "b3")
        clock.t += 59
        await reg.scan()
        assert reg.service(name) is svc
        clock.t += 2
        await reg.reap()
        assert reg.service(name) is None and not svc.running
        assert await _await(lambda: _control_clients(name) == [])
        await reg.stop()
    asyncio.run(go())


def test_takeover_between_scans(real_server, stubs, stub_listener, recording_tmux):
    """A watched server's socket gets an old tmux as its new listener before the next scan: nothing reaches it."""
    name, path = real_server()

    async def go():
        reg = Registry(TmuxService())
        await reg.scan()
        svc = await reg.pick(name, "b1")
        assert await _await(lambda: bool(_control_clients(name)))
        _tmux(name, "kill-server")
        assert await _await(lambda: servers.Probe().check(path).reason == "not running", 5)
        _, log = stub_listener(stubs("tmux 3.2a"), path)
        mark = len(recording_tmux.read_text().splitlines())
        await asyncio.sleep(4.0)   # control reattach (1 s, 2 s backoff), the 2-s structure poll, the status tick
        after = recording_tmux.read_text().splitlines()[mark:]
        assert [ln for ln in after if path in ln] == []
        assert log.read_text().count("accept") == 0
        await reg.scan()
        i = reg.lookup(name)
        assert i is not None and not i.watchable and i.version == "3.2a"
        assert reg.service(name) is None and not svc.running
        assert log.read_text().count("accept") == 0
        await reg.stop()
    asyncio.run(go())


def test_pick_unknown_or_hidden(sockdir, py_listeners):
    p = py_listeners(os.path.join(sockdir, _name("pstest-hid")))
    try:
        reg = Registry(TmuxService())
        asyncio.run(reg.scan())
        for n in ("nope", os.path.basename(p), "../default", ""):
            with pytest.raises(NotWatchable) as e:
                asyncio.run(reg.pick(n, "b1"))
            assert n == "" or n not in str(e.value)
        assert reg.servers()[0]["default"] and all(s["name"] != os.path.basename(p) for s in reg.servers())
    finally:
        os.unlink(p)
