"""The converters' sandbox (``panescope/sandbox.py``).

The command line, the refusals and the bookkeeping run everywhere. Tests marked ``sandbox`` start real
``bwrap`` sandboxes (a CI container may forbid them): run them with ``pytest -m sandbox``. Among them, a
stand-in hostile program reports what it can reach from inside: the network, the home folder, the
panel's state, the service's environment, other processes, devices, and places to write.
"""
import asyncio
import json
import os
import resource
import secrets
import shutil
import socket
import stat
import time

import pytest

from panescope import sandbox

T = sandbox.Tools(bwrap="/x/bwrap", prlimit="/x/prlimit", nice="/x/nice")
PY = "/usr/bin/python3"


def job(**kw) -> sandbox.Job:
    base = dict(argv=("/usr/bin/prog", "--fixed", "/in/input.doc"), input_name="input.doc")
    return sandbox.Job(**{**base, **kw})


# --- the command line -------------------------------------------------------------------------------

def test_argv_is_fixed(monkeypatch):
    monkeypatch.setattr(sandbox, "_system_binds", lambda: ["--ro-bind", "/usr", "/usr"])
    j = job(ro_binds=("/etc/fonts",), env=(("A", "b"),),
            limits=sandbox.Limits(wall=5, cpu=7, memory=1 << 30, file_size=1 << 20))
    assert sandbox.build_argv(T, j, 9, 11, 12, 13) == [
        "/x/prlimit", "--as=1073741824", "--cpu=7", "--fsize=1048576", "--core=0", "--",
        "/x/nice", "-n", "19",
        "/x/bwrap", "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-net", "--unshare-uts",
        "--unshare-cgroup-try", "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
        "--json-status-fd", "11",
        "--ro-bind", "/usr", "/usr",
        "--ro-bind-try", "/etc/fonts", "/etc/fonts",
        "--dev", "/dev", "--proc", "/proc",
        "--ro-bind-fd", "9", "/in/input.doc", "--dir", "/tmp", "--dir", "/out",
        "--remount-ro", "/", "--remount-ro", "/dev",
        "--bind-fd", "12", "/tmp", "--bind-fd", "13", "/out", "--chdir", "/tmp",
        "--setenv", "HOME", "/tmp", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "LANG", "C.UTF-8",
        "--setenv", "A", "b",
        "--", "/usr/bin/prog", "--fixed", "/in/input.doc"]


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
        sandbox.build_argv(T, job(**bad), 3, 4, 5, 6)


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


@pytest.mark.parametrize("lost", ["prlimit", "nice"])
def test_missing_limit_tools_are_missing(monkeypatch, lost):
    real_which = shutil.which
    monkeypatch.setattr(sandbox.shutil, "which", lambda n, *a, **k: None if n == lost else real_which(n, *a, **k))
    with pytest.raises(sandbox.Missing, match=lost):
        sandbox.tools()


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
r["status"] = {k: v.strip() for k, v in (l.split(":", 1) for l in open("/proc/self/status")) if k in ("CapEff", "CapPrm", "NoNewPrivs")}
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
