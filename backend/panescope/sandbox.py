"""A sandbox for short-lived converter programs: each run is a child of the service inside ``bwrap``.

A converter reads an untrusted file as the service's user, so it never runs outside this sandbox; there
is no unsandboxed fallback. Without ``bwrap`` (or ``systemd-run``, ``prlimit`` and ``nice``, which set
its limits), or
where the system forbids the sandbox, :func:`tools` and :func:`run` raise :class:`Missing` with the
reason, and nothing runs.

What a program sees inside:

* its own user, pid, ipc, network, uts and cgroup namespaces: no network at all (not even the
  host's loopback), only its own processes in ``/proc``, no capabilities, a new session, and death
  with its parent;
* a cleared environment (the service's secret lives in the service's environment) plus a few fixed
  values (``HOME=/tmp``, ``PATH``, ``LANG``) and the job's own;
* a fresh ``/dev`` with the null, zero, random and tty devices only (no GPU, no disk);
* read-only binds of ``/usr`` (with the merged-usr links ``/bin``, ``/lib``, …), the loader's cache,
  ``/etc/alternatives`` and the job's own system paths, and nothing else of the host: no home folder,
  no state directory, no ``/run``, no ``/tmp`` of the host;
* the one input file, read-only, as ``/in/<fixed name>`` (bound from an open descriptor, so the user's
  path never reaches the program's arguments and cannot be swapped after the check);
* ``/tmp`` (also ``HOME``) and ``/out``: two folders of the run's own directory on disk, the only
  places it can write.

Limits a user service can enforce. For the whole sandbox, a transient scope of the user's systemd
manager (``systemd-run --user --scope``): a cap on memory (``MemoryMax``, which counts every process's
resident memory, tmpfs and memfd pages too), no swap, and a cap on processes and threads (``TasksMax``).
The program starts only on a positive signal: inside the sandbox a fixed start step (``sh``, with a
pipe of the service as its standard input) reads one line and runs the program only when that line is
the expected word, which the service writes once it has read the caps back from the scope's cgroup.
End of file (the service refused the run, was cancelled, or died) or anything else ends the start step
and nothing runs; when the caps are not there exactly the run is :class:`Missing`. Per process,
set by ``prlimit`` and ``nice`` around ``bwrap``: an address-space and a CPU-time limit, a limit on the
size of any file it writes, no core files, nice 19. A seccomp filter (``bwrap --seccomp``) refuses
``unshare``, ``setns``, ``clone`` with any namespace flag and ``clone3`` (whose flags it cannot read:
``ENOSYS``, so the C library falls back to ``clone``): no nested namespace, so no mount of the
program's own (a tmpfs would sit outside the folder watch). It also refuses the kernel's key calls
(``add_key``, ``request_key``, ``keyctl``), whose quota is per user of the host. Not bounded: the
host's per-user budget of pipe pages, which a run can hold for up to its wall clock. The service adds
a wall-clock limit and a watch on what ``/tmp`` and ``/out`` hold together (size and number of
entries); past either, the whole sandbox is killed. A run is killed too when its caller is cancelled
(its request went away) and at service stop (:func:`stop_all`). A kill ends ``bwrap`` and writes the
scope's ``cgroup.kill`` (kernels before 5.14 lack it: the scope is frozen where the kernel can, and
each of its processes is killed): everything in the scope ends, and the scope is collected.

The runner knows nothing about formats: a job is a fixed argv, a fixed input name, extra read-only
system paths, a few environment values, files to place in ``/tmp`` before the start, and limits. The
callers (``files/convert.py``, ``files/pdf.py``, ``files/video.py``) pick the program and read the
output through :meth:`Run.read_output`, which never follows a link the program left, or, for a
:class:`Stream`, from the program's standard output while it runs (the only other way out).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import stat as stat_mod
import struct
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

log = logging.getLogger("panescope.sandbox")

PROBE_TIMEOUT = 2.5  # under the probes' own 3 s
STDERR_KEEP = 4096
WATCH_EVERY = 0.2
# Top-level host paths bound read-only when they are real folders, or recreated as the same link
# (merged /usr). Nothing else of the host's root is visible.
SYSTEM_DIRS = ("/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
SYSTEM_FILES = ("/etc/ld.so.cache", "/etc/alternatives")
ENV_BASE = (("HOME", "/tmp"), ("PATH", "/usr/bin:/bin"), ("LANG", "C.UTF-8"))
NAME_OK = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


CGROUP_ROOT = "/sys/fs/cgroup"
PAGE = 4096
# The start step: one line from standard input (the service's go pipe); only the expected word runs
# the program, with /dev/null as its input. End of file or anything else: exit, nothing runs.
GO = b"go\n"
START_SCRIPT = 'IFS= read -r w || exit 125; [ "$w" = go ] || exit 125; exec "$@" </dev/null'


class Missing(Exception):
    """The sandbox cannot run here: a program is missing, or the system refuses the sandbox."""


class Failed(Exception):
    """A run ended without success. ``why``: ``slow`` (past its wall clock), ``disk`` (its folders
    held too much), ``exit`` (it failed), ``output`` (no usable output, or too large)."""

    def __init__(self, why: str, detail: str = "") -> None:
        super().__init__(f"{why}: {detail}" if detail else why)
        self.why = why
        self.detail = detail


@dataclass(frozen=True)
class Limits:
    wall: float = 60.0              # seconds of real time, then killed
    cpu: int = 60                   # RLIMIT_CPU, seconds per process
    memory: int = 2 << 30           # RLIMIT_AS, bytes per process
    file_size: int = 256 << 20      # RLIMIT_FSIZE: the largest file it may write
    disk: int = 512 << 20           # what /tmp and /out may hold together, then killed
    entries: int = 10_000           # files and folders there, then killed
    total_memory: int = 1 << 30     # MemoryMax of the whole sandbox (all processes, tmpfs, memfd)
    tasks: int = 64                 # TasksMax: processes and threads of the whole sandbox


@dataclass(frozen=True)
class Job:
    argv: tuple[str, ...]                        # the program (absolute) and its fixed arguments
    input_name: str                              # the input's fixed name inside: /in/<input_name>
    ro_binds: tuple[str, ...] = ()               # host paths bound read-only at the same place, if they exist
    env: tuple[tuple[str, str], ...] = ()        # added to ENV_BASE
    tmp_files: tuple[tuple[str, bytes], ...] = ()  # (path under /tmp, content) written before the start
    limits: Limits = field(default_factory=Limits)


@dataclass(frozen=True)
class Tools:
    bwrap: str
    prlimit: str
    nice: str
    systemd_run: str
    sh: str = "/bin/sh"  # the start step's shell, run inside the sandbox


def tools() -> Tools:
    """The programs a sandboxed run needs, by absolute path; :class:`Missing` names what is not
    found on ``PATH`` (the start step's shell: in the system's own folders only)."""
    names = {"bwrap": "bwrap", "prlimit": "prlimit", "nice": "nice", "systemd_run": "systemd-run"}
    found = {k: shutil.which(n) for k, n in names.items()}
    found["sh"] = shutil.which("sh", path="/usr/bin:/bin")
    lost = [k for k, p in found.items() if not p]
    if lost:
        what = {"bwrap": "bwrap (bubblewrap)", "prlimit": "prlimit (util-linux)", "nice": "nice (coreutils)",
                "systemd_run": "systemd-run (systemd)", "sh": "sh (a POSIX shell in /usr/bin or /bin)"}
        raise Missing(" and ".join(what[n] for n in lost) + " not found")
    return Tools(**{n: os.path.realpath(p) for n, p in found.items()})  # type: ignore[arg-type]


# --- the seccomp filter -------------------------------------------------------------------------------

# Per machine: (AUDIT_ARCH, unshare, setns, clone, clone3, the x32 bit or 0, (add_key, request_key, keyctl)).
_ARCHES = {
    "x86_64": (0xC000003E, 272, 308, 56, 435, 0x40000000, (248, 249, 250)),
    "aarch64": (0xC00000B7, 97, 268, 220, 435, 0, (217, 218, 219)),
}
_CLONE_NEW = 0x7E020000  # CLONE_NEWNS | NEWCGROUP | NEWUTS | NEWIPC | NEWUSER | NEWPID | NEWNET
_RET_ALLOW, _RET_EPERM, _RET_ENOSYS = 0x7FFF0000, 0x00050000 | 1, 0x00050000 | 38


def seccomp_filter(machine: str | None = None) -> bytes:
    """The classic BPF program given to ``bwrap --seccomp``: no new namespace from inside (``unshare``
    and ``setns`` refused, ``clone`` with a namespace flag refused, ``clone3`` ``ENOSYS``), no key calls
    (``add_key``, ``request_key``, ``keyctl``), and every system call of another ABI (i386, x32)
    refused. :class:`Missing` on a machine it has no numbers for."""
    m = machine or os.uname().machine
    if m not in _ARCHES:
        raise Missing(f"no seccomp filter for this machine ({m})")
    arch, unshare, setns, clone, clone3, x32, keys = _ARCHES[m]
    ld, jeq, jge, jset, ret = 0x20, 0x15, 0x35, 0x45, 0x06  # BPF_LD|W|ABS, JMP|JEQ|K, JGE, JSET, RET|K
    # (code, label if true, label if false, k); seccomp_data: nr at 0, arch at 4, args[0]'s low half at 16.
    prog: list[tuple] = [(ld, None, None, 4), (jeq, None, "eperm", arch), (ld, None, None, 0)]
    if x32:
        prog.append((jge, "eperm", None, x32))
    prog += [(jeq, "eperm", None, nr) for nr in keys]
    prog += [(jeq, "eperm", None, unshare), (jeq, "eperm", None, setns), (jeq, "enosys", None, clone3),
             (jeq, None, "allow", clone), (ld, None, None, 16), (jset, "eperm", None, _CLONE_NEW)]
    labels = {"allow": len(prog), "eperm": len(prog) + 1, "enosys": len(prog) + 2}
    prog += [(ret, None, None, _RET_ALLOW), (ret, None, None, _RET_EPERM), (ret, None, None, _RET_ENOSYS)]
    out = b""
    for i, (code, jt, jf, k) in enumerate(prog):
        out += struct.pack("=HBBI", code, labels[jt] - i - 1 if jt else 0, labels[jf] - i - 1 if jf else 0, k)
    return out


def _check_job(job: Job) -> None:
    if not job.argv or not os.path.isabs(job.argv[0]):
        raise ValueError("a job's program must be an absolute path")
    if not job.input_name or set(job.input_name) - NAME_OK or job.input_name.startswith((".", "-")):
        raise ValueError("a job's input name must be a plain fixed name")
    for p in job.ro_binds:
        if not os.path.isabs(p) or p in ("/", "/home", "/tmp", "/run", "/proc", "/dev"):
            raise ValueError(f"not a system path to bind: {p!r}")
    for rel, _ in job.tmp_files:
        if os.path.isabs(rel) or ".." in rel.split("/"):
            raise ValueError(f"not a path under /tmp: {rel!r}")


def _system_binds() -> list[str]:
    out = ["--ro-bind", "/usr", "/usr"]
    for d in SYSTEM_DIRS:
        if os.path.islink(d):
            out += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            out += ["--ro-bind", d, d]
    for f in SYSTEM_FILES:
        out += ["--ro-bind-try", f, f]
    return out


def build_argv(t: Tools, job: Job, input_fd: int, status_fd: int, tmp_fd: int, out_fd: int,
               seccomp_fd: int) -> list[str]:
    """The whole command line: ``systemd-run`` (the scope and its caps) → ``prlimit`` → ``nice`` →
    ``bwrap`` → the start step (waits for the go word on standard input) → the program. Only fixed
    values, system paths and descriptor numbers (the input and the run's two folders are bound from
    open descriptors): never a user's path or name, nor where the run's folder lives on the host (a
    program can read this line in its ``/proc/1/cmdline``)."""
    _check_job(job)
    lim = job.limits
    argv = [t.systemd_run, "--user", "--scope", "--quiet", "--collect", "--description=panescope sandbox",
            "-p", f"MemoryMax={lim.total_memory}", "-p", "MemorySwapMax=0", "-p", f"TasksMax={lim.tasks}", "--",
            t.prlimit, f"--as={lim.memory}", f"--cpu={lim.cpu}", f"--fsize={lim.file_size}", "--core=0", "--",
            t.nice, "-n", "19",
            t.bwrap,
            "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-net", "--unshare-uts",
            "--unshare-cgroup-try",
            "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
            "--json-status-fd", str(status_fd), "--seccomp", str(seccomp_fd),
            *_system_binds()]
    for p in job.ro_binds:
        argv += ["--ro-bind-try", p, p]
    # The root (a tmpfs of bwrap's) and /dev are made read-only once every mount point exists, so the
    # only places to write are the two folders bound after that, which the service watches.
    argv += ["--dev", "/dev", "--proc", "/proc",
             "--ro-bind-fd", str(input_fd), f"/in/{job.input_name}",
             "--dir", "/tmp", "--dir", "/out",
             "--remount-ro", "/", "--remount-ro", "/dev",
             "--bind-fd", str(tmp_fd), "/tmp",
             "--bind-fd", str(out_fd), "/out",
             "--chdir", "/tmp"]
    for k, v in (*ENV_BASE, *job.env):
        argv += ["--setenv", k, v]
    return [*argv, "--", t.sh, "-c", START_SCRIPT, "panescope-start", *job.argv]


# --- the run's folder -----------------------------------------------------------------------------

def _remove_tree(path: str) -> None:
    """Remove a run's folder whatever the program left in it (links are removed, never followed;
    folders it made unreadable are opened up first)."""
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        stack = [path]  # the program has ended: nothing changes under us
        while stack:
            d = stack.pop()
            with contextlib.suppress(OSError):
                os.chmod(d, 0o700)
            try:
                with os.scandir(d) as it:
                    stack += [e.path for e in it if e.is_dir(follow_symlinks=False)]
            except OSError:
                pass
        shutil.rmtree(path, ignore_errors=True)
    else:
        os.unlink(path)
    if os.path.lexists(path):
        log.warning("could not remove all of %s", path)


def _usage(run_dir: str, cap: int) -> tuple[int, int]:
    """(bytes, entries) under ``tmp`` and ``out``; stops counting past ``cap`` entries. A folder that
    cannot be read counts as past the cap (the program hid something)."""
    total = n = 0
    stack = [os.path.join(run_dir, "tmp"), os.path.join(run_dir, "out")]
    while stack:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    n += 1
                    if n > cap:
                        return total, n
                    try:
                        st = e.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    total += st.st_blocks * 512
                    if stat_mod.S_ISDIR(st.st_mode):
                        stack.append(e.path)
        except FileNotFoundError:
            continue
        except OSError:
            return total, cap + 1
    return total, n


# --- running ------------------------------------------------------------------------------------------

_LIVE: set[asyncio.subprocess.Process] = set()
_SCOPES: dict[asyncio.subprocess.Process, str] = {}  # a run's scope cgroup, once its caps were read back
_CHILDREN: dict[asyncio.subprocess.Process, int] = {}  # a pidfd on bwrap's child (the waiting start step)


def _pidfd_open(pid: int) -> int:
    """``os.pidfd_open``, or the system call itself where Python was built without it (434 on every
    Linux machine)."""
    if hasattr(os, "pidfd_open"):
        return os.pidfd_open(pid)
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.syscall(434, ctypes.c_int(pid), ctypes.c_uint(0))
    if fd < 0:
        e = ctypes.get_errno()
        raise OSError(e, os.strerror(e))
    os.set_inheritable(fd, False)  # pidfds are close-on-exec already; make sure
    return fd


def _hold_child(proc: asyncio.subprocess.Process, pid: int) -> None:
    """Keep a pidfd on ``bwrap``'s child, checked to be its child, so that a refused or cancelled run
    kills it even where ``bwrap`` is gone (the start step already runs nothing without the go word).
    :class:`Missing` when it cannot be held (no ``pidfd_open``, no descriptor left) or is not
    ``bwrap``'s child; a child that has ended already needs no hold."""
    try:
        fd = _pidfd_open(pid)
    except ProcessLookupError:
        return  # ended already: it starts nothing
    except OSError as e:
        raise Missing(f"the sandbox's process cannot be held ({e.strerror or e})") from None
    try:
        try:
            with open(f"/proc/{pid}/status") as f:
                ppid = next((ln.split()[1] for ln in f if ln.startswith("PPid:")), "")
        except OSError:
            ppid = ""
        signal.pidfd_send_signal(fd, 0)  # still the process the pidfd names: what was read is its own
    except ProcessLookupError:
        os.close(fd)
        return
    except OSError as e:
        os.close(fd)
        raise Missing(f"the sandbox's process cannot be held ({e.strerror or e})") from None
    if ppid != str(proc.pid):
        os.close(fd)
        raise Missing("the sandbox's process is not bwrap's child")
    _CHILDREN[proc] = fd


def _write_cg(cg: str, name: str, value: str) -> None:
    fd = os.open(os.path.join(cg, name), os.O_WRONLY | os.O_CLOEXEC)  # never creates a file
    try:
        os.write(fd, value.encode())
    finally:
        os.close(fd)


def _kill_scope(cg: str) -> None:
    """Kill everything in the scope ``cg``: ``cgroup.kill``, or before kernel 5.14 (no such file) a
    freeze where the kernel has one and SIGKILL to each process listed, through a pidfd checked to be in
    this scope still (a pid that ended meanwhile is never signalled under another owner)."""
    try:
        _write_cg(cg, "cgroup.kill", "1")
        return
    except OSError:
        pass
    with contextlib.suppress(OSError):
        _write_cg(cg, "cgroup.freeze", "1")  # no new process while the list is walked
    for _ in range(20):
        try:
            with open(os.path.join(cg, "cgroup.procs")) as f:
                pids = [int(ln) for ln in f.read().split()]
        except (OSError, ValueError):
            return
        if not pids:
            return
        for pid in pids:
            try:
                fd = _pidfd_open(pid)
            except OSError:
                continue
            try:
                with open(f"/proc/{pid}/cgroup") as f:
                    here = next((ln[3:] for ln in f.read().splitlines() if ln.startswith("0::/")), "")
                if os.path.join(CGROUP_ROOT, here.lstrip("/")) == cg:
                    signal.pidfd_send_signal(fd, signal.SIGKILL)
            except OSError:
                pass
            finally:
                os.close(fd)
        time.sleep(0.005)


def _kill(proc: asyncio.subprocess.Process) -> None:
    """End ``bwrap``, its child and everything in its scope (the scope is gone once empty)."""
    cg = _SCOPES.get(proc)
    if cg is not None:
        _kill_scope(cg)
    if (fd := _CHILDREN.get(proc)) is not None:
        with contextlib.suppress(OSError):
            signal.pidfd_send_signal(fd, signal.SIGKILL)
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


def _scope_env() -> dict[str, str]:
    """``systemd-run --user`` finds the user's manager through this one value; ``bwrap`` clears it."""
    return {"XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}


def _scope_of(pid: int) -> str:
    """The cgroup folder of ``pid`` (the run's ``bwrap``), checked to be a scope other than the
    service's own (so ``cgroup.kill`` there never reaches the service); :class:`Missing` otherwise."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            lines = f.read().splitlines()
        with open("/proc/self/cgroup") as f:
            mine = f.read().splitlines()
    except OSError as e:
        raise Missing(f"the sandbox's cgroup cannot be read ({e.strerror})") from None
    path = next((ln[3:] for ln in lines if ln.startswith("0::/")), "")
    if not path.endswith(".scope") or f"0::{path}" in mine or "/../" in f"{path}/":
        raise Missing("the sandbox did not get a scope of its own (cgroup v2 and a systemd user manager needed)")
    return os.path.join(CGROUP_ROOT, path.lstrip("/"))


CAP_FILES = ("memory.max", "memory.swap.max", "pids.max")


def _caps(cg: str) -> dict[str, str]:
    got = {}
    for name in CAP_FILES:
        try:
            with open(os.path.join(cg, name)) as f:
                got[name] = f.read().strip()
        except OSError:
            got[name] = "absent"
    return got


def _check_caps(cg: str, lim: Limits) -> None:
    """The scope carries the run's caps exactly (the program is still held); :class:`Missing`
    otherwise: no memory or pids controller, no swap accounting, a manager that ignored them."""
    want = dict(zip(CAP_FILES, (str(lim.total_memory // PAGE * PAGE), "0", str(lim.tasks))))
    got = _caps(cg)
    if got != want:
        bad = ", ".join(f"{k} {got[k]}" for k in want if got[k] != want[k])
        raise Missing(f"the sandbox's memory and process caps could not be applied ({bad})")


def _oom_killed(cg: str) -> bool:
    try:
        with open(os.path.join(cg, "memory.events")) as f:
            return any(ln.split()[:1] == ["oom_kill"] and ln.split()[1] != "0" for ln in f)
    except (OSError, IndexError):
        return False


async def stop_all() -> None:
    """Service stop: kill every running sandbox and wait for it."""
    procs = list(_LIVE)
    for p in procs:
        _kill(p)
    for p in procs:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(p.wait(), 5)


def live_count() -> int:
    return sum(1 for p in _LIVE if p.returncode is None)


# A run whose input lies on a drive that stops answering cannot end: its processes hold the file, and the
# kernel's close of it at their exit waits on the drive, SIGKILL or not (a FUSE drive: shown on a real one).
# Such a run is waited for KILL_WAIT seconds after its end or kill, then left and counted, so its slot and its
# request come back; while STUCK_MAX are left no run starts (Busy).
KILL_WAIT = 5.0
STUCK_MAX = 4
_STUCK: set[asyncio.subprocess.Process] = set()


def stuck_count() -> int:
    """Runs left after their kill that have not ended yet (the ones that ended leave the count)."""
    for p in list(_STUCK):
        if p.returncode is not None:
            _STUCK.discard(p)
    return len(_STUCK)


async def _wait_end(proc: asyncio.subprocess.Process) -> None:
    """Wait for ``proc`` (ended or killed) ``KILL_WAIT`` seconds at most; one that does not end is counted."""
    if proc in _STUCK:
        return
    try:
        await asyncio.wait_for(asyncio.shield(proc.wait()), KILL_WAIT)
    except asyncio.TimeoutError:
        _STUCK.add(proc)
        log.warning("a sandbox (bwrap %s) did not end %g s after its kill (its file's drive does not answer?);"
                    " %d left", proc.pid, KILL_WAIT, stuck_count())


@dataclass
class Run:
    """A finished, successful run; its folder exists until the ``run()`` block ends."""
    dir: str
    returncode: int
    stderr: str

    def read_output(self, name: str, max_bytes: int) -> bytes:
        """The program's output file ``/out/<name>``: a regular file of at most ``max_bytes``, opened
        without following a link (the program may have left one pointing anywhere)."""
        if not name or set(name) - NAME_OK or name.startswith("."):
            raise ValueError("not a plain output name")
        p = os.path.join(self.dir, "out", name)
        try:
            fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            raise Failed("output", "no output file") from None
        except OSError as e:
            raise Failed("output", f"output not readable ({e.strerror})") from None
        try:
            st = os.fstat(fd)
            if not stat_mod.S_ISREG(st.st_mode):
                raise Failed("output", "output is not a regular file")
            if st.st_size > max_bytes:
                raise Failed("output", f"output larger than {max_bytes} bytes")
            with os.fdopen(os.dup(fd), "rb") as f:
                data = f.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise Failed("output", f"output larger than {max_bytes} bytes")
            return data
        finally:
            os.close(fd)


async def _read_tail(stream: asyncio.StreamReader | None) -> str:
    if stream is None:
        return ""
    keep = b""
    while chunk := await stream.read(65536):
        keep = (keep + chunk)[-STDERR_KEEP:]
    return keep.decode("utf-8", "replace")


async def _started(status: asyncio.StreamReader) -> int:
    """The pid of bwrap's child once bwrap reports it on its status pipe; 0 when the pipe closes first
    (the sandbox did not start)."""
    buf = b""
    while chunk := await status.read(4096):
        buf += chunk
        if b"child-pid" in buf:
            with contextlib.suppress(ValueError, TypeError):
                for part in buf.decode("utf-8", "replace").replace("}{", "}\n{").splitlines():
                    msg = json.loads(part)
                    if "child-pid" in msg:
                        return max(int(msg["child-pid"]), 1)
            if len(buf) > 65536:
                return 0
    return 0


@contextlib.asynccontextmanager
async def run(job: Job, input_fd: int, work_dir: str | os.PathLike) -> AsyncIterator[Run]:
    """Run ``job`` on the open regular file ``input_fd`` inside the sandbox; yield the finished
    :class:`Run` and remove its folder afterwards. Raises :class:`Missing` (no sandbox here: nothing
    ran) or :class:`Failed`. Cancelling the caller kills the sandbox before the error goes on."""
    t = tools()
    os.makedirs(work_dir, mode=0o700, exist_ok=True)
    run_dir = tempfile.mkdtemp(prefix="run-", dir=work_dir)
    try:
        os.mkdir(os.path.join(run_dir, "tmp"), 0o700)
        os.mkdir(os.path.join(run_dir, "out"), 0o700)
        for rel, data in job.tmp_files:
            p = os.path.join(run_dir, "tmp", rel)
            os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
            with open(p, "wb") as f:
                f.write(data)
        res = await _execute(t, job, input_fd, run_dir)
        yield res
    finally:
        await asyncio.to_thread(_remove_tree, run_dir)


class Stream:
    """A run whose program writes to standard output, read while it runs (a video stream): the same
    sandbox, caps, watch and kills as :func:`run`. :meth:`start` launches it; :meth:`read` gives
    the next bytes (``b""`` at the end); :meth:`close` kills it if it still runs, waits for it and
    removes its folder; :meth:`result` raises :class:`Missing` or :class:`Failed` once it ended."""

    def __init__(self, job: Job, input_fd: int, work_dir: str | os.PathLike) -> None:
        self.job, self.input_fd, self.work_dir = job, input_fd, work_dir
        self._task: asyncio.Future | None = None
        self._reader: asyncio.StreamReader | None = None
        self._transport: asyncio.BaseTransport | None = None
        self._dir: str | None = None

    async def start(self) -> None:
        t = tools()
        os.makedirs(self.work_dir, mode=0o700, exist_ok=True)
        self._dir = tempfile.mkdtemp(prefix="stream-", dir=self.work_dir)
        os.mkdir(os.path.join(self._dir, "tmp"), 0o700)
        os.mkdir(os.path.join(self._dir, "out"), 0o700)
        r, w = os.pipe()
        try:
            self._reader = asyncio.StreamReader(limit=1 << 20)
            self._transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(self._reader), os.fdopen(r, "rb", buffering=0))
        except BaseException:
            os.close(w)
            raise
        # _execute owns w from here: it closes it once the program has it (or did not start).
        self._task = asyncio.ensure_future(_execute(t, self.job, self.input_fd, self._dir, stdout_fd=w))

    async def read(self, n: int = 1 << 16) -> bytes:
        assert self._reader is not None
        return await self._reader.read(n)

    @property
    def done(self) -> bool:
        return self._task is not None and self._task.done()

    async def result(self) -> None:
        """Wait for the run's end; :class:`Missing` or :class:`Failed` as :func:`run` raises them."""
        assert self._task is not None
        await asyncio.shield(self._task)

    async def close(self) -> None:
        """Kill the run if it still runs (its whole scope), wait for that, remove its folder."""
        task = self._task
        if task is not None and not task.done():
            task.cancel()
        if task is not None:
            with contextlib.suppress(BaseException):
                await asyncio.shield(task)
            if not task.cancelled():
                task.exception()  # retrieved: never logged as "never retrieved"
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        if self._dir is not None:
            d, self._dir = self._dir, None
            await asyncio.to_thread(_remove_tree, d)


async def _execute(t: Tools, job: Job, input_fd: int, run_dir: str, stdout_fd: int | None = None) -> Run:
    """One run in ``run_dir``. ``stdout_fd``: the write end of a pipe for the program's standard
    output (closed here once the program holds it); without it the output goes to ``/dev/null``."""
    lim = job.limits
    loop = asyncio.get_running_loop()
    deadline = loop.time() + lim.wall
    try:
        if stuck_count() >= STUCK_MAX:
            raise Busy()
        filt = seccomp_filter()
        seccomp_fd = os.memfd_create("panescope-seccomp", os.MFD_CLOEXEC)
    except BaseException:
        if stdout_fd is not None:
            os.close(stdout_fd)
        raise
    opened = [seccomp_fd]
    try:
        os.write(seccomp_fd, filt)
        os.lseek(seccomp_fd, 0, os.SEEK_SET)
        r_status, w_status = os.pipe()
        opened += [r_status, w_status]
        # The go pipe: the start step's standard input. Only this process holds its write end
        # (close-on-exec), so a refusal, a cancel or the service's death all end in end-of-file, and
        # nothing runs.
        r_go, w_go = os.pipe()
        opened += [r_go, w_go]
        dirs = []
        for d in ("tmp", "out"):
            dirs.append(os.open(os.path.join(run_dir, d), os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC))
            opened.append(dirs[-1])
    except BaseException:
        for fd in opened:
            os.close(fd)
        if stdout_fd is not None:
            os.close(stdout_fd)
        raise
    proc: asyncio.subprocess.Process | None = None
    try:
        argv = build_argv(t, job, input_fd, w_status, *dirs, seccomp_fd)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=r_go, stdout=asyncio.subprocess.DEVNULL if stdout_fd is None else stdout_fd,
                stderr=asyncio.subprocess.PIPE, env=_scope_env(),
                pass_fds=(input_fd, w_status, *dirs, seccomp_fd), start_new_session=True)
        except OSError as e:
            raise Missing(f"the sandbox could not start ({e.strerror or e})") from None
    finally:
        for fd in (w_status, *dirs, r_go, seccomp_fd):
            os.close(fd)
        if stdout_fd is not None:  # the program holds its own copy now (or never started)
            os.close(stdout_fd)
        if proc is None:
            os.close(r_status)
            os.close(w_go)
    go_open = True

    def no_go() -> None:  # end-of-file for the start step: the program will not run
        nonlocal go_open
        if go_open:
            go_open = False
            os.close(w_go)
    _LIVE.add(proc)
    transport = None
    err_task = asyncio.ensure_future(_read_tail(proc.stderr))
    failure: Failed | None = None
    refused: Missing | None = None
    started = False
    try:
        status = asyncio.StreamReader()
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(status),
                                                    os.fdopen(r_status, "rb", buffering=0))
        try:
            child = await asyncio.wait_for(_started(status), max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            child = -1  # never released: ended below
            failure = Failed("slow", f"still running after {lim.wall:g} s")
        started = child != 0
        if started:
            try:
                if child > 0:
                    _hold_child(proc, child)
                _SCOPES[proc] = await asyncio.to_thread(_scope_of, proc.pid)
                if failure is None:
                    await asyncio.to_thread(_check_caps, _SCOPES[proc], lim)
            except Missing as e:
                refused = e if failure is None else None
                no_go()
                _kill(proc)
            else:
                if failure is None:
                    try:
                        os.write(w_go, GO)  # the caps are in place: the only word that starts the program
                    except OSError:  # the start step ended already: nothing ran
                        failure = Failed("exit", "the sandbox ended before its program started")
                        _kill(proc)
                    finally:
                        no_go()
                    if failure is None:
                        failure = await _watch(proc, run_dir, lim, deadline)
                else:
                    no_go()
                    _kill(proc)
        await _wait_end(proc)   # ended or killed by now; one that cannot end is left (KILL_WAIT)
    finally:
        no_go()
        if proc.returncode is None:  # cancelled, or an error above: never leave it running
            if proc not in _SCOPES:
                with contextlib.suppress(Missing):
                    _SCOPES[proc] = _scope_of(proc.pid)
            _kill(proc)
            await _wait_end(proc)
        _kill(proc)  # whatever is left: the held child, the rest of its scope
        _SCOPES.pop(proc, None)
        if (fd := _CHILDREN.pop(proc, None)) is not None:
            os.close(fd)
        _LIVE.discard(proc)
        if transport is not None:
            transport.close()
        else:
            with contextlib.suppress(OSError):
                os.close(r_status)
        try:
            stderr = await asyncio.wait_for(err_task, 5)  # a survivor holding the pipe must not hang the service
        except asyncio.TimeoutError:
            stderr = ""
            log.warning("a sandbox's stderr stayed open after it was ended")
    if refused is not None:
        raise refused
    if not started:
        first = next((ln for ln in stderr.splitlines() if ln.strip()), "")
        raise Missing(f"the sandbox could not start ({first[:200] or f'bwrap exited {proc.returncode}'})")
    if failure is not None:
        raise failure
    if proc.returncode != 0:
        raise Failed("exit", f"exited {proc.returncode}")
    return Run(dir=run_dir, returncode=proc.returncode, stderr=stderr)


async def _watch(proc: asyncio.subprocess.Process, run_dir: str, lim: Limits, deadline: float) -> Failed | None:
    """Wait for the program, checking its folders, its scope's memory and its wall clock; kill it past
    any limit. Past the memory cap the kernel has already killed a process in the scope; the rest goes."""
    loop = asyncio.get_running_loop()
    cg = _SCOPES[proc]
    while True:
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), WATCH_EVERY)
            if _oom_killed(cg):
                return Failed("memory", f"past its memory cap of {lim.total_memory} bytes")
            used, n = await asyncio.to_thread(_usage, run_dir, lim.entries)  # what it left behind
            if used > lim.disk or n > lim.entries:
                return Failed("disk", f"its folders held more than {lim.disk} bytes or {lim.entries} entries")
            return None
        except asyncio.TimeoutError:
            pass
        if _oom_killed(cg):
            _kill(proc)
            return Failed("memory", f"past its memory cap of {lim.total_memory} bytes")
        used, n = await asyncio.to_thread(_usage, run_dir, lim.entries)
        if used > lim.disk or n > lim.entries:
            _kill(proc)
            return Failed("disk", f"its folders held more than {lim.disk} bytes or {lim.entries} entries")
        if loop.time() >= deadline:
            _kill(proc)
            return Failed("slow", f"still running after {lim.wall:g} s")


# --- slots and the probe ---------------------------------------------------------------------------

class Busy(Exception):
    """Every slot is taken and the queue is full."""


class Slots:
    """At most ``n`` runs at once, and at most ``queue`` callers waiting for a slot."""

    def __init__(self, n: int, queue: int) -> None:
        self._sem = asyncio.Semaphore(n)
        self._queue = queue
        self._waiting = 0

    @contextlib.asynccontextmanager
    async def take(self) -> AsyncIterator[None]:
        if self._sem.locked() and self._waiting >= self._queue:
            raise Busy()
        self._waiting += 1
        try:
            await self._sem.acquire()
        finally:
            self._waiting -= 1
        try:
            yield
        finally:
            self._sem.release()


async def probe() -> dict:
    """Can a sandbox start here? Runs ``true`` inside it, with the same command line a converter gets."""
    try:
        t = tools()
    except Missing as e:
        return {"ok": False, "detail": str(e)}
    true = shutil.which("true", path="/usr/bin:/bin")
    if not true:
        return {"ok": False, "bin": t.bwrap, "detail": "no `true` program to test the sandbox with"}
    job = Job(argv=(os.path.realpath(true),), input_name="probe",
              limits=Limits(wall=PROBE_TIMEOUT, cpu=2, memory=256 << 20, file_size=1 << 20,
                            disk=1 << 20, entries=100, total_memory=256 << 20, tasks=16))
    with tempfile.TemporaryDirectory(prefix="panescope-sandbox-probe-") as work:
        empty = os.path.join(work, "probe")
        open(empty, "wb").close()
        fd = os.open(empty, os.O_RDONLY | os.O_CLOEXEC)
        try:
            async with run(job, fd, work):
                pass
        except Missing as e:
            return {"ok": False, "bin": t.bwrap, "detail": str(e)}
        except Failed as e:
            return {"ok": False, "bin": t.bwrap, "detail": f"the sandbox test failed ({e})"}
        except Busy:
            return {"ok": False, "bin": t.bwrap,
                    "detail": f"{stuck_count()} runs could not end (a drive that does not answer): none starts now"}
        finally:
            os.close(fd)
    return {"ok": True, "bin": t.bwrap}
