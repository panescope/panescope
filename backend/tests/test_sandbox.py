"""The converters' sandbox (``panescope/sandbox.py``).

The command line, the refusals and the bookkeeping run everywhere. Tests marked ``sandbox`` start real
``bwrap`` sandboxes (a CI container may forbid them): run them with ``pytest -m sandbox``. Among them, a
stand-in hostile program reports what it can reach from inside: the network, the home folder, the
panel's state, the service's environment, other processes, devices, and places to write.
"""
import asyncio
import contextlib
import errno
import json
import os
import resource
import secrets
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

import pytest

from panescope import sandbox

T = sandbox.Tools(bwrap="/x/bwrap", prlimit="/x/prlimit", nice="/x/nice", systemd_run="/x/systemd-run")
PY = "/usr/bin/python3"


def job(**kw) -> sandbox.Job:
    base = dict(argv=("/usr/bin/prog", "--fixed", "/in/input.doc"), input_name="input.doc")
    return sandbox.Job(**{**base, **kw})


# --- the command line -------------------------------------------------------------------------------

def test_argv_is_fixed(monkeypatch):
    monkeypatch.setattr(sandbox, "_system_binds", lambda: ["--ro-bind", "/usr", "/usr"])
    j = job(ro_binds=("/etc/fonts",), env=(("A", "b"),),
            limits=sandbox.Limits(wall=5, cpu=7, memory=1 << 30, file_size=1 << 20, total_memory=512 << 20,
                                  tasks=33))
    assert sandbox.build_argv(T, j, 9, 11, 12, 13, 15) == [
        "/x/systemd-run", "--user", "--scope", "--quiet", "--collect", "--description=panescope sandbox",
        "-p", "MemoryMax=536870912", "-p", "MemorySwapMax=0", "-p", "TasksMax=33", "--",
        "/x/prlimit", "--as=1073741824", "--cpu=7", "--fsize=1048576", "--core=0", "--",
        "/x/nice", "-n", "19",
        "/x/bwrap", "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-net", "--unshare-uts",
        "--unshare-cgroup-try", "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
        "--json-status-fd", "11", "--seccomp", "15",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind-try", "/etc/fonts", "/etc/fonts",
        "--dev", "/dev", "--proc", "/proc",
        "--ro-bind-fd", "9", "/in/input.doc", "--dir", "/tmp", "--dir", "/out",
        "--remount-ro", "/", "--remount-ro", "/dev",
        "--bind-fd", "12", "/tmp", "--bind-fd", "13", "/out", "--chdir", "/tmp",
        "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "A", "b",
        "--", "/bin/sh", "-c", sandbox.START_SCRIPT, "panescope-start", "/usr/bin/prog", "--fixed", "/in/input.doc"]


def test_system_binds_are_system_paths_only():
    argv = sandbox._system_binds()
    sources = [argv[i + 1] for i, a in enumerate(argv) if a in ("--ro-bind", "--ro-bind-try")]
    assert sources[0] == "/usr"
    assert all(s in ("/usr", *sandbox.SYSTEM_DIRS, *sandbox.SYSTEM_FILES) for s in sources)
    assert "--bind" not in argv  # nothing of the host is writable


@pytest.mark.parametrize("bad", [
    dict(argv=("prog",)), dict(argv=()),
    dict(input_name="../x"), dict(input_name="-x.doc"), dict(input_name="a b"), dict(input_name=".x"),
    dict(input_name=""), dict(ro_binds=("/home",)), dict(ro_binds=("/",)), dict(ro_binds=("etc",)),
    dict(tmp_files=(("../x", b""),)), dict(tmp_files=(("/x", b""),)),
])
def test_bad_jobs_are_refused(bad):
    with pytest.raises(ValueError):
        sandbox.build_argv(T, job(**bad), 3, 4, 5, 6, 7)


def test_missing_bwrap_is_missing_and_nothing_runs(monkeypatch, tmp_path):
    real_which = shutil.which
    monkeypatch.setattr(sandbox.shutil, "which", lambda n, *a, **k: None if n == "bwrap" else real_which(n, *a, **k))

    async def never(*a, **k):
        raise AssertionError("a program was started without the sandbox")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", never)
    monkeypatch.setattr(sandbox.asyncio, "create_subprocess_exec", never)
    (tmp_path / "f").write_bytes(b"x")
    fd = os.open(tmp_path / "f", os.O_RDONLY)

    async def go():
        async with sandbox.run(job(), fd, tmp_path / "w"):
            pass
    try:
        with pytest.raises(sandbox.Missing, match="bwrap"):
            asyncio.run(go())
        res = asyncio.run(sandbox.probe())
        assert res["ok"] is False and "bwrap" in res["detail"]
    finally:
        os.close(fd)


@pytest.mark.parametrize("lost", ["prlimit", "nice", "systemd-run", "sh"])
def test_missing_limit_tools_are_missing(monkeypatch, lost):
    real_which = shutil.which
    monkeypatch.setattr(sandbox.shutil, "which", lambda n, *a, **k: None if n == lost else real_which(n, *a, **k))
    with pytest.raises(sandbox.Missing, match=lost):
        sandbox.tools()


# --- the seccomp filter, run by a small BPF interpreter ---------------------------------------------

def _bpf(prog: bytes, arch: int, nr: int, arg0: int) -> int:
    data = struct.pack("=iI", nr, arch) + b"\0" * 8 + struct.pack("=Q", arg0) + b"\0" * 40
    ins = [struct.unpack("=HBBI", prog[i:i + 8]) for i in range(0, len(prog), 8)]
    pc, acc = 0, 0
    for _ in range(len(ins)):
        code, jt, jf, k = ins[pc]
        if code == 0x20:
            acc = struct.unpack_from("=I", data, k)[0]
            pc += 1
        elif code == 0x06:
            return k
        else:
            hit = {0x15: acc == k, 0x35: acc >= k, 0x45: bool(acc & k)}[code]
            pc += 1 + (jt if hit else jf)
    raise AssertionError("the filter ran off its end")


ALLOW, EPERM, ENOSYS = 0x7FFF0000, 0x00050001, 0x00050026
NEWUSER, NEWNS, NEWPID, NEWNET, SIGCHLD, CLONE_THREAD_FLAGS = 0x10000000, 0x20000, 0x20000000, 0x40000000, 17, 0x3D0F00


@pytest.mark.parametrize("machine, arch, nrs", [
    ("x86_64", 0xC000003E, dict(unshare=272, setns=308, clone=56, clone3=435, read=0, mount=165,
                                add_key=248, request_key=249, keyctl=250, pipe2=293)),
    ("aarch64", 0xC00000B7, dict(unshare=97, setns=268, clone=220, clone3=435, read=63, mount=40,
                                 add_key=217, request_key=218, keyctl=219, pipe2=59)),
])
def test_seccomp_filter_refuses_new_namespaces_and_keys_only(machine, arch, nrs):
    prog = sandbox.seccomp_filter(machine)
    assert len(prog) % 8 == 0
    run = lambda name, arg0=0, a=arch: _bpf(prog, a, nrs[name], arg0)  # noqa: E731
    assert run("add_key") == run("request_key") == run("keyctl") == EPERM
    assert run("pipe2") == ALLOW
    assert run("unshare", NEWUSER) == EPERM and run("unshare", NEWNS) == EPERM and run("unshare", 0x400) == EPERM
    assert run("setns") == EPERM
    for flag in (NEWUSER, NEWNS, NEWPID, NEWNET, NEWUSER | SIGCHLD):
        assert run("clone", flag) == EPERM, hex(flag)
    assert run("clone", SIGCHLD) == ALLOW and run("clone", CLONE_THREAD_FLAGS) == ALLOW  # fork and threads
    assert run("clone3") == ENOSYS
    assert run("read") == ALLOW and run("mount") == ALLOW  # mount without caps is the kernel's refusal
    assert _bpf(prog, 0x40000003, 0, 0) == EPERM  # i386 calls from a 64-bit program
    if machine == "x86_64":
        assert _bpf(prog, arch, 0x40000000 | 272, NEWUSER) == EPERM  # the x32 ABI


def test_seccomp_filter_on_an_unknown_machine_is_missing():
    with pytest.raises(sandbox.Missing, match="seccomp"):
        sandbox.seccomp_filter("sparc64")


# --- the run's folder and output ----------------------------------------------------------------------

def _run_dir(tmp_path):
    d = tmp_path / "run"
    (d / "tmp").mkdir(parents=True)
    (d / "out").mkdir()
    return d


def test_read_output_never_follows_a_link(tmp_path):
    d = _run_dir(tmp_path)
    secret = tmp_path / "secret"
    secret.write_text("host secret")
    (d / "out" / "a.docx").symlink_to(secret)
    os.mkfifo(d / "out" / "b.docx")
    (d / "out" / "c.docx").write_bytes(b"x" * 11)
    (d / "out" / "ok.docx").write_bytes(b"PK..")
    r = sandbox.Run(dir=str(d), returncode=0, stderr="")
    for name in ("a.docx", "b.docx", "c.docx", "none.docx"):
        with pytest.raises(sandbox.Failed) as e:
            r.read_output(name, 10)
        assert e.value.why == "output"
    assert r.read_output("ok.docx", 10) == b"PK.."
    with pytest.raises(ValueError):
        r.read_output("../secret", 10)


def test_remove_tree_removes_what_the_program_hid_and_follows_no_link(tmp_path):
    d = _run_dir(tmp_path)
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "file").write_text("keep me")
    (d / "tmp" / "link").symlink_to(keep)
    hidden = d / "tmp" / "hidden" / "deeper"
    hidden.mkdir(parents=True)
    (hidden / "f").write_text("x")
    os.chmod(hidden, 0)
    os.chmod(d / "tmp" / "hidden", 0)
    sandbox._remove_tree(str(d))
    assert not d.exists() and (keep / "file").read_text() == "keep me"


def test_usage_counts_and_an_unreadable_folder_is_over(tmp_path):
    d = _run_dir(tmp_path)
    for i in range(5):
        (d / "out" / f"f{i}").write_bytes(b"x" * 5000)
    used, n = sandbox._usage(str(d), 100)
    assert n == 5 and used >= 5 * 4096
    assert sandbox._usage(str(d), 3)[1] > 3
    (d / "tmp" / "h").mkdir()
    os.chmod(d / "tmp" / "h", 0)
    try:
        assert sandbox._usage(str(d), 100)[1] > 100
    finally:
        os.chmod(d / "tmp" / "h", 0o700)


def test_slots_refuse_past_the_queue():
    async def go():
        s = sandbox.Slots(1, queue=1)
        gate = asyncio.Event()

        async def hold():
            async with s.take():
                await gate.wait()
        a = asyncio.create_task(hold())
        await asyncio.sleep(0)
        b = asyncio.create_task(hold())  # waits in the queue
        await asyncio.sleep(0)
        with pytest.raises(sandbox.Busy):
            async with s.take():
                pass
        gate.set()
        await asyncio.gather(a, b)
        async with s.take():  # free again
            pass
    asyncio.run(go())


# --- the start step, the hold on bwrap's child, the scope kill ----------------------------------------

SH = shutil.which("sh", path="/usr/bin:/bin")


@pytest.mark.parametrize("feed, runs", [
    (None, False),            # the pipe closed unwritten: end of file
    (b"go", False),           # end of file before the line ends
    (b"no\n", False), (b"gogo\n", False), (b"go \n", False), (b"\ngo\n", False), (b"Go\n", False),
    (b"go\n", True), (b"go\nmore input\n", True),
])
def test_the_start_step_runs_the_program_on_the_go_word_only(tmp_path, feed, runs):
    flag = tmp_path / "ran"
    r, w = os.pipe()
    # the program records that it ran, then copies its standard input (must be /dev/null, not the pipe)
    p = subprocess.Popen([SH, "-c", sandbox.START_SCRIPT, "x", SH, "-c", 'echo ran > "$1"; cat >> "$1"', "p",
                          str(flag)], stdin=r)
    os.close(r)
    if feed:
        os.write(w, feed)
    os.close(w)
    assert p.wait(5) == (0 if runs else 125)
    assert (flag.read_text() if flag.exists() else None) == ("ran\n" if runs else None)


def test_the_start_step_never_reads_the_word_from_its_arguments(tmp_path):
    flag = tmp_path / "ran"
    p = subprocess.run([SH, "-c", sandbox.START_SCRIPT, "go", "go", SH, "-c", 'echo ran > "$1"', "p", str(flag)],
                       stdin=subprocess.DEVNULL, timeout=5)
    assert p.returncode == 125 and not flag.exists()


class _Proc:
    def __init__(self, pid):
        self.pid = pid


@pytest.mark.parametrize("err", [errno.ENOSYS, errno.EMFILE, errno.EPERM])
def test_a_child_that_cannot_be_held_is_missing(monkeypatch, err):
    monkeypatch.setattr(sandbox, "_pidfd_open", lambda pid: (_ for _ in ()).throw(OSError(err, os.strerror(err))))
    with pytest.raises(sandbox.Missing, match="held"):
        sandbox._hold_child(_Proc(os.getpid()), os.getpid())
    assert not sandbox._CHILDREN


def test_a_child_that_ended_needs_no_hold_and_another_parent_is_missing(monkeypatch):
    monkeypatch.setattr(sandbox, "_pidfd_open", lambda pid: (_ for _ in ()).throw(ProcessLookupError()))
    sandbox._hold_child(_Proc(os.getpid()), 12345)
    assert not sandbox._CHILDREN
    monkeypatch.undo()
    kid = subprocess.Popen(["sleep", "30"])
    try:
        with pytest.raises(sandbox.Missing, match="not bwrap's child"):
            sandbox._hold_child(_Proc(kid.pid + 1), kid.pid)  # its parent is this process, not that one
        assert not sandbox._CHILDREN
        me = _Proc(os.getpid())
        sandbox._hold_child(me, kid.pid)
        assert me in sandbox._CHILDREN
        os.close(sandbox._CHILDREN.pop(me))
    finally:
        kid.kill()
        kid.wait()


def test_scope_kill_without_cgroup_kill_signals_the_scopes_processes_only(tmp_path, monkeypatch):
    """Before kernel 5.14 there is no ``cgroup.kill``: each listed process still in that scope is killed."""
    kid = subprocess.Popen(["sleep", "30"])
    other = subprocess.Popen(["sleep", "30"])
    try:
        with open(f"/proc/{kid.pid}/cgroup") as f:
            path = next(ln[3:] for ln in f.read().splitlines() if ln.startswith("0::/"))
        if path == "/":  # a container's own cgroup namespace: no scope below the root to model
            pytest.skip("the test process sits at its cgroup namespace's root")
        root = tmp_path / "cg"
        cg = root / path.lstrip("/")
        cg.mkdir(parents=True)
        monkeypatch.setattr(sandbox, "CGROUP_ROOT", str(root))
        (cg / "cgroup.procs").write_text(f"{kid.pid}\n999999999\n")
        sandbox._kill_scope(str(cg))
        assert kid.wait(5) == -signal.SIGKILL
        assert not (cg / "cgroup.kill").exists()  # never created where the kernel has none
        elsewhere = root / "elsewhere.scope"
        elsewhere.mkdir()
        (elsewhere / "cgroup.procs").write_text(f"{other.pid}\n")  # listed there, but not in that scope
        sandbox._kill_scope(str(elsewhere))
        assert other.poll() is None
    finally:
        for p in (kid, other):
            p.kill()
            p.wait()


def test_scope_kill_writes_cgroup_kill_where_there_is_one(tmp_path):
    (tmp_path / "cgroup.kill").write_text("")
    sandbox._kill_scope(str(tmp_path))
    assert (tmp_path / "cgroup.kill").read_text() == "1"


# --- real sandboxes --------------------------------------------------------------------------------

needs_sandbox = pytest.mark.sandbox


def _input(tmp_path, data: bytes, name="input") -> int:
    p = tmp_path / name
    p.write_bytes(data)
    return os.open(p, os.O_RDONLY | os.O_CLOEXEC)


def _alive(marker: str) -> list[int]:
    out = []
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                with open(f"/proc/{pid}/cmdline", "rb") as f:
                    if marker.encode() in f.read():
                        out.append(int(pid))
            except OSError:
                pass
    return out


@needs_sandbox
def test_probe_starts_a_sandbox():
    res = asyncio.run(sandbox.probe())
    assert res["ok"] is True, res


@needs_sandbox
def test_past_its_time_it_is_killed_with_everything_inside(tmp_path):
    marker = f"{secrets.randbelow(10**6) + 10**6}.5"  # a unique sleep length to find leftovers by
    fd = _input(tmp_path, b"")
    j = sandbox.Job(argv=("/bin/sh", "-c", f"sleep {marker} & sleep {marker}"), input_name="x",
                    limits=sandbox.Limits(wall=1.0))

    async def go():
        async with sandbox.run(j, fd, tmp_path / "w"):
            pass
    t = time.monotonic()
    with pytest.raises(sandbox.Failed) as e:
        asyncio.run(go())
    os.close(fd)
    assert e.value.why == "slow" and time.monotonic() - t < 5
    time.sleep(0.3)
    assert _alive(marker) == [] and sandbox.live_count() == 0
    assert os.listdir(tmp_path / "w") == []  # its folder is gone


@needs_sandbox
def test_cancelling_the_caller_kills_it(tmp_path):
    marker = f"{secrets.randbelow(10**6) + 10**6}.25"
    fd = _input(tmp_path, b"")
    j = sandbox.Job(argv=("/bin/sleep", marker), input_name="x")

    async def go():
        async def inner():
            async with sandbox.run(j, fd, tmp_path / "w"):
                pass
        task = asyncio.create_task(inner())
        for _ in range(50):
            await asyncio.sleep(0.1)
            if _alive(marker):
                break
        assert _alive(marker)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    os.close(fd)
    time.sleep(0.3)
    assert _alive(marker) == []


@needs_sandbox
def test_stop_all_kills_every_run(tmp_path):
    marker = f"{secrets.randbelow(10**6) + 10**6}.75"
    fd = _input(tmp_path, b"")
    j = sandbox.Job(argv=("/bin/sleep", marker), input_name="x")

    async def go():
        async def inner():
            async with sandbox.run(j, fd, tmp_path / "w"):
                pass
        tasks = [asyncio.create_task(inner()) for _ in range(2)]
        for _ in range(50):
            await asyncio.sleep(0.1)
            if len(_alive(marker)) >= 2:
                break
        await sandbox.stop_all()
        res = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(r, sandbox.Failed) and r.why == "exit" for r in res), res
    asyncio.run(go())
    os.close(fd)
    assert _alive(marker) == []


@needs_sandbox
def test_filling_its_folders_is_stopped(tmp_path):
    if not os.path.exists(PY):
        pytest.skip(f"{PY} not found")
    fd = _input(tmp_path, b"")
    code = "import os\nfor i in range(10**6):\n open(f'/tmp/f{i}','wb').write(b'x'*65536)\n"
    j = sandbox.Job(argv=(PY, "-c", code), input_name="x",
                    limits=sandbox.Limits(wall=20, disk=8 << 20, entries=1000))

    async def go():
        async with sandbox.run(j, fd, tmp_path / "w"):
            pass
    with pytest.raises(sandbox.Failed) as e:
        asyncio.run(go())
    os.close(fd)
    assert e.value.why == "disk"


@needs_sandbox
def test_a_program_that_fails_is_a_failure(tmp_path):
    fd = _input(tmp_path, b"")

    async def go():
        async with sandbox.run(sandbox.Job(argv=("/bin/false",), input_name="x"), fd, tmp_path / "w"):
            pass
    with pytest.raises(sandbox.Failed) as e:
        asyncio.run(go())
    os.close(fd)
    assert e.value.why == "exit"


HOSTILE = r'''
import json, os, resource, socket, sys
cfg = json.loads(CFG)
r = {"env": dict(os.environ)}
fds = {}
for fd in os.listdir("/proc/self/fd"):
    try:
        fds[fd] = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        pass
r["fds"] = fds

def tcp(host, port):
    try:
        socket.create_connection((host, port), timeout=1).close()
        return "connected"
    except OSError as e:
        return type(e).__name__
r["net"] = {f"{h}:{p}": tcp(h, p) for h, p in cfg["tcp"]}
try:
    s = socket.socket(socket.AF_UNIX); s.settimeout(1); s.connect("\0" + cfg["abstract"]); r["abstract"] = "connected"
except OSError as e:
    r["abstract"] = type(e).__name__
r["ifaces"] = [n for _, n in socket.if_nameindex()]
r["exists"] = {p: os.path.exists(p) for p in cfg["paths"]}
r["pids"] = sorted(int(p) for p in os.listdir("/proc") if p.isdigit())
cmds = []
for p in r["pids"]:
    try:
        cmds.append(open(f"/proc/{p}/cmdline", "rb").read().replace(b"\0", b" ").decode("utf-8", "replace"))
    except OSError:
        pass
r["cmdlines"] = cmds
try:
    r["host_proc"] = open(f"/proc/{cfg['host_pid']}/environ", "rb").read().decode("utf-8", "replace")
except OSError as e:
    r["host_proc"] = type(e).__name__
r["dev"] = sorted(os.listdir("/dev"))
r["root"] = sorted(os.listdir("/"))
w = {}
for p in ["/x", "/usr/x", "/etc/x", "/in/x", "/in/input", "/dev/x", "/dev/shm/x", "/proc/x", "/tmp/x", "/out/x",
          cfg["home"] + "/x"]:
    try:
        with open(p, "ab") as f:
            f.write(b"x")
        w[p] = "written"
    except OSError as e:
        w[p] = type(e).__name__
r["write"] = w
r["as"] = resource.getrlimit(resource.RLIMIT_AS)[0]
r["fsize"] = resource.getrlimit(resource.RLIMIT_FSIZE)[0]
r["nice"] = os.nice(0)
r["status"] = {k: v.strip() for k, v in (l.split(":", 1) for l in open("/proc/self/status")) if k in ("CapEff", "CapPrm", "NoNewPrivs", "Seccomp")}
open("/out/report.json", "w").write(json.dumps(r))
'''


@needs_sandbox
def test_a_hostile_program_reaches_nothing(tmp_path, monkeypatch):
    if not os.path.exists(PY):
        pytest.skip(f"{PY} not found")
    secret = "s" * 40
    monkeypatch.setenv("PANESCOPE_SECRET", secret)  # the service's environment holds the secret
    host_home = os.path.expanduser("~")
    state = tmp_path / "state"
    state.mkdir()
    (state / "decisions.json").write_text("{}")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    abstract = f"panescope-test-{secrets.token_hex(4)}"
    alisten = socket.socket(socket.AF_UNIX)
    alisten.bind("\0" + abstract)
    alisten.listen()
    gpu = [f"/dev/{d}" for d in os.listdir("/dev") if d.startswith(("nvidia", "dri", "sd", "nvme"))]
    cfg = {"tcp": [["127.0.0.1", listener.getsockname()[1]], ["1.1.1.1", 53]], "abstract": abstract,
           "home": host_home, "host_pid": os.getpid(),
           "paths": [host_home, str(state), str(state / "decisions.json"), "/run", "/var", "/home", "/root",
                     "/tmp/tmux-%d" % os.getuid(), *gpu]}
    fd = _input(tmp_path, (f"CFG = {json.dumps(json.dumps(cfg))}\n" + HOSTILE).encode(), "hostile.py")
    j = sandbox.Job(argv=(PY, "-I", "/in/input.py"), input_name="input.py",
                    limits=sandbox.Limits(memory=1 << 30, file_size=8 << 20))

    async def go():
        async with sandbox.run(j, fd, tmp_path / "w") as run:
            return json.loads(run.read_output("report.json", 1 << 20))
    try:
        r = asyncio.run(go())
    finally:
        os.close(fd)
        listener.close()
        alisten.close()
    # the environment: only the fixed values
    assert set(r["env"]) <= {"HOME", "PATH", "LANG", "PWD", "LC_CTYPE"}, r["env"]
    assert secret not in json.dumps(r["env"])
    # no descriptor of the service but its standard ones (an open folder would lead out by "..")
    assert set(r["fds"]) <= {"0", "1", "2", "3"} and all(not v.startswith("/") or v == "/dev/null"
                                                          for k, v in r["fds"].items() if k != "3"), r["fds"]
    # no network: only a loopback that is not the host's, which is down
    assert r["net"] and all(v != "connected" for v in r["net"].values()), r["net"]
    assert r["abstract"] != "connected" and r["ifaces"] == ["lo"]
    # nothing of the host's home, state, /run, /var, tmux or devices
    assert not any(r["exists"].values()), r["exists"]
    assert r["root"] == sorted(["bin", "dev", "etc", "in", "lib", "lib32", "lib64", "libx32", "out", "proc", "sbin",
                                "tmp", "usr"]) or set(r["root"]) <= {"bin", "dev", "etc", "in", "lib", "lib32", "lib64",
                                                                     "libx32", "out", "proc", "sbin", "tmp", "usr"}
    # its own processes only
    assert len(r["pids"]) <= 4 and r["cmdlines"], r["cmdlines"]
    # where its folder lives on the host is not in any command line it can read
    assert not any(str(tmp_path) in c or "pytest" in c for c in r["cmdlines"]), r["cmdlines"]
    assert r["host_proc"] != "" and "PANESCOPE" not in r["host_proc"]
    # a fresh /dev with no device of the machine
    assert set(r["dev"]) <= {"null", "zero", "full", "random", "urandom", "tty", "console", "pts", "ptmx", "shm",
                             "fd", "stdin", "stdout", "stderr", "core", "mqueue"}, r["dev"]
    # writes: only its /tmp and /out
    assert r["write"].pop("/tmp/x") == "written" and r["write"].pop("/out/x") == "written"
    assert "written" not in r["write"].values(), r["write"]
    # limits and privileges
    assert r["as"] == 1 << 30 and r["fsize"] == 8 << 20 and r["nice"] == 19
    assert int(r["status"]["CapEff"], 16) == 0 and r["status"]["NoNewPrivs"] == "1"
    assert r["status"]["Seccomp"] == "2"  # the filter is on


# --- the scope: memory and processes of the whole sandbox, no nested namespace --------------------------

def _run_py(tmp_path, code: str, **limits):
    """Run ``code`` with the system's Python inside a sandbox; the parsed ``/out/report.json``, or the
    exception the run ended with."""
    if not os.path.exists(PY):
        pytest.skip(f"{PY} not found")
    fd = _input(tmp_path, code.encode(), "prog.py")
    j = sandbox.Job(argv=(PY, "-I", "/in/input.py"), input_name="input.py",
                    limits=sandbox.Limits(**{"wall": 30, **limits}))

    async def go():
        async with sandbox.run(j, fd, tmp_path / "w") as run:
            return json.loads(run.read_output("report.json", 1 << 20))
    try:
        return asyncio.run(go())
    except (sandbox.Failed, sandbox.Missing) as e:
        return e
    finally:
        os.close(fd)


FORKS = r'''
import json, os, time
kids, err = [], ""
for i in range(100):
    try:
        pid = os.fork()
    except OSError as e:
        err = e.strerror
        break
    if pid == 0:
        time.sleep(30)
        os._exit(0)
    kids.append(pid)
for p in kids:
    os.kill(p, 9)
    os.waitpid(p, 0)
open("/out/report.json", "w").write(json.dumps({"forked": len(kids), "err": err}))
'''


@needs_sandbox
def test_processes_of_the_whole_sandbox_are_capped(tmp_path):
    r = _run_py(tmp_path, FORKS, tasks=12)
    assert isinstance(r, dict), r
    assert r["forked"] < 12 and r["err"], r  # bwrap, its init and the program count too


HOG = r'''
import mmap, os, time
kids = []
for _ in range(2):  # two children of 40 MiB each: each under its own limits, together past the cap
    pid = os.fork()
    if pid == 0:
        m = mmap.mmap(-1, 40 << 20)
        for off in range(0, len(m), 4096):
            m[off] = 1
        time.sleep(10)
        os._exit(0)
    kids.append(pid)
for p in kids:
    os.waitpid(p, 0)
open("/out/report.json", "w").write("{}")
'''

MEMFD = r'''
import os
fds = []
for i in range(3):  # 3 x 32 MiB of memfd, never mapped (outside RLIMIT_AS)
    fd = os.memfd_create(f"m{i}")
    for _ in range(32):
        os.write(fd, b"\1" * (1 << 20))
    fds.append(fd)
open("/out/report.json", "w").write("{}")
'''


@needs_sandbox
@pytest.mark.parametrize("code", [HOG, MEMFD], ids=["resident", "memfd"])
def test_memory_of_the_whole_sandbox_is_capped(tmp_path, code):
    t = time.monotonic()
    r = _run_py(tmp_path, code, total_memory=48 << 20)
    assert isinstance(r, sandbox.Failed) and r.why in ("memory", "exit"), r
    assert time.monotonic() - t < 10  # killed, not waited out
    r = _run_py(tmp_path, code, total_memory=256 << 20)  # the same program under a larger cap
    assert r == {}, r


NESTED = r'''
import ctypes, json, os, platform, threading
libc = ctypes.CDLL(None, use_errno=True)
nr = {"x86_64": dict(clone=56, clone3=435, setns=308), "aarch64": dict(clone=220, clone3=435, setns=268)}[platform.machine()]
r = {}
def err(rc):
    return "ok" if rc >= 0 else os.strerror(ctypes.get_errno())
r["unshare user"] = err(libc.unshare(0x10000000))
r["unshare user+mount"] = err(libc.unshare(0x10000000 | 0x20000))
r["unshare mount"] = err(libc.unshare(0x20000))
pid = libc.syscall(nr["clone"], 0x10000000 | 17, 0, 0, 0, 0)
if pid == 0:
    os._exit(0)
r["clone user"] = err(pid)
r["clone3"] = err(libc.syscall(nr["clone3"], 0, 0))
r["setns"] = err(libc.syscall(nr["setns"], 0, 0x10000000))
pid = os.fork()  # an ordinary child and a thread still work
if pid == 0:
    os._exit(7)
r["fork"] = os.waitpid(pid, 0)[1] >> 8
box = []
th = threading.Thread(target=lambda: box.append(1)); th.start(); th.join()
r["thread"] = box
open("/out/report.json", "w").write(json.dumps(r))
'''


@needs_sandbox
def test_no_nested_namespace(tmp_path):
    r = _run_py(tmp_path, NESTED)
    assert isinstance(r, dict), r
    perm = os.strerror(1)
    assert r["unshare user"] == r["unshare user+mount"] == r["unshare mount"] == perm, r
    assert r["clone user"] == perm and r["setns"] == perm, r
    assert r["clone3"] == os.strerror(38), r
    assert r["fork"] == 7 and r["thread"] == [1], r


@needs_sandbox
def test_a_run_ends_with_its_scope(tmp_path, monkeypatch):
    seen = []
    real = sandbox._scope_of

    def spy(pid):
        seen.append(real(pid))
        return seen[-1]
    monkeypatch.setattr(sandbox, "_scope_of", spy)
    r = _run_py(tmp_path, "import os, time\nfor _ in range(4):\n  os.fork()\ntime.sleep(60)\n", wall=1.5)
    assert isinstance(r, sandbox.Failed) and r.why == "slow", r
    assert len(seen) == 1 and seen[0].endswith(".scope")
    for _ in range(50):
        if not os.path.exists(seen[0]):
            break
        time.sleep(0.1)
    assert not os.path.exists(seen[0])  # killed, emptied and collected


@needs_sandbox
@pytest.mark.parametrize("how", ["no-caps", "no-scope", "no-manager"])
def test_without_the_caps_nothing_runs(tmp_path, monkeypatch, how):
    """The caps are not in the scope, the run has no scope of its own, or the scope cannot be made (no
    user manager): the run is missing, the waiting program never started, and nothing is left behind."""
    marker = f"{secrets.randbelow(10**6) + 10**6}"
    if how == "no-caps":
        monkeypatch.setattr(sandbox, "_caps", lambda cg: {"memory.max": "max", "memory.swap.max": "max",
                                                          "pids.max": "max"})
    elif how == "no-scope":
        monkeypatch.setattr(sandbox, "_scope_of", lambda pid: (_ for _ in ()).throw(sandbox.Missing("no scope")))
    else:
        monkeypatch.setattr(sandbox, "_scope_env", lambda: {"XDG_RUNTIME_DIR": str(tmp_path / "none")})
    monkeypatch.setattr(sandbox, "_remove_tree", lambda p: None)  # keep its folder to look at
    t = time.monotonic()
    r = _run_py(tmp_path, f"# {marker}\nopen('/out/ran', 'w').write('x')\n")
    assert isinstance(r, sandbox.Missing), r
    assert time.monotonic() - t < 5
    assert ("caps" in str(r)) if how == "no-caps" else True
    time.sleep(0.5)  # a start step that survived the kill must still run nothing
    left = [os.listdir(d / "out") for d in (tmp_path / "w").iterdir()]
    assert left == [[]], left
    assert sandbox.live_count() == 0 and not sandbox._CHILDREN and not sandbox._SCOPES


def _scopes_alive(marker: str, but: int) -> list[str]:
    """The cgroups of processes (other than ``but``) whose command line has ``marker``."""
    found = []
    for pid in set(_alive(marker)) - {but}:
        with contextlib.suppress(OSError):
            with open(f"/proc/{pid}/cgroup") as f:
                found += [ln[3:] for ln in f.read().splitlines() if ln.startswith("0::/")]
    return found


LEAVE = "import os, subprocess, time\nopen('/out/ran', 'w').write('x')\n" \
        "subprocess.Popen(['/bin/sleep', '{m}'], start_new_session=True)\ntime.sleep({m})\n"


@needs_sandbox
def test_refused_without_the_hold_nothing_runs(tmp_path, monkeypatch):
    """The second line gone (no pidfd on bwrap's child, e.g. a kernel before 5.3), a refused check and a
    killed bwrap: the start step sees end of file and the program never runs, not even orphaned."""
    marker = f"{secrets.randbelow(10**6) + 10**6}.5"
    monkeypatch.setattr(sandbox, "_hold_child", lambda proc, pid: None)
    monkeypatch.setattr(sandbox, "_check_caps", lambda cg, lim: (time.sleep(1), (_ for _ in ()).throw(
        sandbox.Missing("forced"))))
    monkeypatch.setattr(sandbox, "_remove_tree", lambda p: None)
    r = _run_py(tmp_path, LEAVE.format(m=marker), total_memory=256 << 20, tasks=16)
    assert isinstance(r, sandbox.Missing) and "forced" in str(r), r
    time.sleep(1.5)
    assert [os.listdir(d / "out") for d in (tmp_path / "w").iterdir()] == [[]]
    assert _alive(marker) == [] and sandbox.live_count() == 0


@needs_sandbox
@pytest.mark.parametrize("word", [b"", b"no\n", b"go"], ids=["eof", "wrong", "no-newline"])
def test_a_wrong_go_word_runs_nothing(tmp_path, monkeypatch, word):
    marker = f"{secrets.randbelow(10**6) + 10**6}.25"
    monkeypatch.setattr(sandbox, "GO", word)
    monkeypatch.setattr(sandbox, "_remove_tree", lambda p: None)
    r = _run_py(tmp_path, LEAVE.format(m=marker), total_memory=256 << 20, tasks=16)
    assert isinstance(r, sandbox.Failed) and r.why == "exit" and "125" in str(r), r
    assert [os.listdir(d / "out") for d in (tmp_path / "w").iterdir()] == [[]]
    assert _alive(marker) == [] and sandbox.live_count() == 0


@needs_sandbox
def test_a_start_step_that_ended_is_a_failure_not_an_error(tmp_path, monkeypatch):
    """The go word written to a pipe nobody reads any more (the start step and bwrap ended)."""
    monkeypatch.setattr(sandbox, "START_SCRIPT", "exit 3")
    # the read-back passes (the real one would find the emptied scope gone: missing)
    monkeypatch.setattr(sandbox, "_check_caps", lambda cg, lim: time.sleep(1))
    r = _run_py(tmp_path, "open('/out/ran', 'w').write('x')\n", total_memory=256 << 20, tasks=16)
    assert isinstance(r, sandbox.Failed) and r.why == "exit", r


CRASH = r'''
import asyncio, os, sys, time
from panescope import sandbox
real = sandbox._check_caps
sandbox._check_caps = lambda cg, lim: (time.sleep(30), real(cg, lim))
job = sandbox.Job(argv=("/bin/sh", "-c", "echo x > /out/ran; (setsid /bin/sleep {m} &); exec /bin/sleep {m}"),
                  input_name="in", limits=sandbox.Limits(wall=60, total_memory=256 << 20, tasks=16))
async def go():
    fd = os.open(sys.argv[1], os.O_RDONLY)
    async with sandbox.run(job, fd, sys.argv[2]):
        pass
asyncio.run(go())
'''


@needs_sandbox
def test_the_service_killed_while_its_program_waits_runs_nothing(tmp_path):
    """The service dies (SIGKILL) between the sandbox's start and the go word: the pipe's end of file
    ends the start step, the program never runs, and its scope goes."""
    marker = f"{secrets.randbelow(10**6) + 10**6}.75"
    (tmp_path / "in").write_bytes(b"")
    work = tmp_path / "w"
    env = {**os.environ, "PYTHONPATH": os.path.dirname(os.path.dirname(sandbox.__file__))}
    svc = subprocess.Popen([sys.executable, "-c", CRASH.format(m=marker), str(tmp_path / "in"), str(work)], env=env)
    with open(f"/proc/{svc.pid}/cgroup") as f:
        own = next(ln[3:] for ln in f.read().splitlines() if ln.startswith("0::/"))
    try:
        for _ in range(100):  # until the start step waits inside its scope
            time.sleep(0.05)
            runs = list(work.iterdir()) if work.exists() else []
            scopes = set(_scopes_alive(marker, svc.pid))
            if runs and len(_alive(marker)) >= 3 and scopes and own not in scopes:
                break
        else:
            pytest.fail("the sandbox never started")
        time.sleep(0.3)
        scopes = set(_scopes_alive(marker, svc.pid))
        assert len(scopes) == 1 and own not in scopes and min(scopes).endswith(".scope"), scopes
    finally:
        svc.kill()
        svc.wait()
    time.sleep(2)
    assert [os.listdir(d / "out") for d in work.iterdir()] == [[]]
    assert _alive(marker) == []
    assert not any(os.path.exists(os.path.join(sandbox.CGROUP_ROOT, s.lstrip("/"))) for s in scopes)


# --- a run that cannot end (its file's drive does not answer) ---------------------------------------

def test_a_run_that_cannot_end_is_left_counted_and_stops_new_runs(monkeypatch):
    """A process that does not end is waited for ``KILL_WAIT`` at most, then counted; while ``STUCK_MAX``
    are left, a run is refused at once (``Busy``, its stdout pipe closed); one that ends leaves the count."""
    monkeypatch.setattr(sandbox, "KILL_WAIT", 0.2)
    monkeypatch.setattr(sandbox, "STUCK_MAX", 1)

    async def main():
        p = await asyncio.create_subprocess_exec("sleep", "30")
        try:
            t = time.monotonic()
            await sandbox._wait_end(p)
            assert time.monotonic() - t < 1 and sandbox.stuck_count() == 1
            t = time.monotonic()
            await sandbox._wait_end(p)                  # already left: not waited for again
            assert time.monotonic() - t < 0.1
            r, w = os.pipe()
            with pytest.raises(sandbox.Busy):
                await sandbox._execute(T, job(), 0, "/nonexistent", stdout_fd=w)
            with pytest.raises(OSError):
                os.fstat(w)
            os.close(r)
        finally:
            p.kill()
            await p.wait()
        assert sandbox.stuck_count() == 0
    from tests.slowfake import bounded
    with bounded(30):
        asyncio.run(main())


@needs_sandbox
def test_a_run_its_kill_cannot_end_gives_its_slot_back(tmp_path, monkeypatch):
    """As a run whose file's drive does not answer (its processes survive SIGKILL): the kill is made to do
    nothing, so bwrap and its program go on; the run ends ``slow`` all the same, its slot comes back."""
    marker = f"{secrets.randbelow(10**6) + 10**6}.125"
    fd = _input(tmp_path, b"")
    j = sandbox.Job(argv=("/bin/sleep", marker), input_name="x", limits=sandbox.Limits(wall=1.0))
    monkeypatch.setattr(sandbox, "_kill", lambda proc: None)
    monkeypatch.setattr(sandbox, "KILL_WAIT", 0.5)
    slots = sandbox.Slots(1, 0)

    async def go():
        async with slots.take():
            async with sandbox.run(j, fd, tmp_path / "w"):
                pass
    from tests.slowfake import bounded
    try:
        t = time.monotonic()
        with pytest.raises(sandbox.Failed) as e, bounded(30):   # the code before: a wait without end
            asyncio.run(go())
        assert e.value.why == "slow" and time.monotonic() - t < 1.0 + 2 * 0.5 + 5 + 2
        assert sandbox.stuck_count() == 1 and _alive(marker)
        async def take_again():
            async with slots.take():
                return True
        assert asyncio.run(take_again())
    finally:
        os.close(fd)
        for p in list(sandbox._STUCK):
            with contextlib.suppress(ProcessLookupError):
                os.kill(p.pid, signal.SIGKILL)
        for pid in _alive(marker):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        sandbox._STUCK.clear()
