"""A sandbox for short-lived converter programs: each run is a child of the service inside ``bwrap``.

A converter reads an untrusted file as the service's user, so it never runs outside this sandbox; there
is no unsandboxed fallback. Without ``bwrap`` (or ``prlimit`` and ``nice``, which set its limits), or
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

Limits a user service can enforce, set by ``prlimit`` and ``nice`` around ``bwrap``: an address-space
and a CPU-time limit per process, a limit on the size of any file it writes, no core files, nice 19.
The service adds a wall-clock limit and a watch on what ``/tmp`` and ``/out`` hold together (size and
number of entries); past either, the whole sandbox is killed. A run is killed too when its caller is
cancelled (its request went away) and at service stop (:func:`stop_all`). Killing ``bwrap`` ends
everything inside: the program is the init of its own pid namespace's tree and dies with its parent.

The runner knows nothing about formats: a job is a fixed argv, a fixed input name, extra read-only
system paths, a few environment values, files to place in ``/tmp`` before the start, and limits. The
callers (``files/convert.py`` today) pick the program and read the output through
:meth:`Run.read_output`, which never follows a link the program left.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import stat as stat_mod
import tempfile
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


def tools() -> Tools:
    """The three programs a sandboxed run needs, by absolute path; :class:`Missing` names what is not
    found on ``PATH``."""
    found = {n: shutil.which(n) for n in ("bwrap", "prlimit", "nice")}
    lost = [n for n, p in found.items() if not p]
    if lost:
        what = {"bwrap": "bwrap (bubblewrap)", "prlimit": "prlimit (util-linux)", "nice": "nice (coreutils)"}
        raise Missing(" and ".join(what[n] for n in lost) + " not found")
    return Tools(**{n: os.path.realpath(p) for n, p in found.items()})  # type: ignore[arg-type]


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


def build_argv(t: Tools, job: Job, input_fd: int, status_fd: int, tmp_fd: int, out_fd: int) -> list[str]:
    """The whole command line: ``prlimit`` → ``nice`` → ``bwrap`` → the program. Only fixed values,
    system paths and descriptor numbers (the input and the run's two folders are bound from open
    descriptors): never a user's path or name, nor where the run's folder lives on the host (a program
    can read this line in its ``/proc/1/cmdline``)."""
    _check_job(job)
    lim = job.limits
    argv = [t.prlimit, f"--as={lim.memory}", f"--cpu={lim.cpu}", f"--fsize={lim.file_size}", "--core=0", "--",
            t.nice, "-n", "19",
            t.bwrap,
            "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-net", "--unshare-uts",
            "--unshare-cgroup-try",
            "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv",
            "--json-status-fd", str(status_fd),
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
    return [*argv, "--", *job.argv]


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


def _kill(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()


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


async def _started(status: asyncio.StreamReader) -> bool:
    """True once bwrap reports the program's pid on its status pipe; False when the pipe closes first
    (the sandbox did not start)."""
    buf = b""
    while chunk := await status.read(4096):
        buf += chunk
        if b"child-pid" in buf:
            with contextlib.suppress(ValueError):
                for part in buf.decode("utf-8", "replace").replace("}{", "}\n{").splitlines():
                    if "child-pid" in json.loads(part):
                        return True
            if len(buf) > 65536:
                return False
    return False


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


async def _execute(t: Tools, job: Job, input_fd: int, run_dir: str) -> Run:
    lim = job.limits
    loop = asyncio.get_running_loop()
    deadline = loop.time() + lim.wall
    r_status, w_status = os.pipe()
    dirs = [os.open(os.path.join(run_dir, d), os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            for d in ("tmp", "out")]
    proc: asyncio.subprocess.Process | None = None
    try:
        argv = build_argv(t, job, input_fd, w_status, *dirs)
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE, env={}, pass_fds=(input_fd, w_status, *dirs),
                start_new_session=True)
        except OSError as e:
            raise Missing(f"the sandbox could not start ({e.strerror or e})") from None
    finally:
        for fd in (w_status, *dirs):
            os.close(fd)
        if proc is None:
            os.close(r_status)
    _LIVE.add(proc)
    transport = None
    err_task = asyncio.ensure_future(_read_tail(proc.stderr))
    failure: Failed | None = None
    started = False
    try:
        status = asyncio.StreamReader()
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(status),
                                                    os.fdopen(r_status, "rb", buffering=0))
        try:
            started = await asyncio.wait_for(_started(status), max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            started = True  # it is running; the watch below ends it
        if started:
            failure = await _watch(proc, run_dir, lim, deadline)
        await proc.wait()
    finally:
        if proc.returncode is None:  # cancelled, or an error above: never leave it running
            _kill(proc)
            await asyncio.shield(proc.wait())
        _LIVE.discard(proc)
        if transport is not None:
            transport.close()
        else:
            with contextlib.suppress(OSError):
                os.close(r_status)
        stderr = await err_task
    if not started:
        first = next((ln for ln in stderr.splitlines() if ln.strip()), "")
        raise Missing(f"the sandbox could not start ({first[:200] or f'bwrap exited {proc.returncode}'})")
    if failure is not None:
        raise failure
    if proc.returncode != 0:
        raise Failed("exit", f"exited {proc.returncode}")
    return Run(dir=run_dir, returncode=proc.returncode, stderr=stderr)


async def _watch(proc: asyncio.subprocess.Process, run_dir: str, lim: Limits, deadline: float) -> Failed | None:
    """Wait for the program, checking its folders and its wall clock; kill it past either limit."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), WATCH_EVERY)
            used, n = await asyncio.to_thread(_usage, run_dir, lim.entries)  # what it left behind
            if used > lim.disk or n > lim.entries:
                return Failed("disk", f"its folders held more than {lim.disk} bytes or {lim.entries} entries")
            return None
        except asyncio.TimeoutError:
            pass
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
                            disk=1 << 20, entries=100))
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
        finally:
            os.close(fd)
    return {"ok": True, "bin": t.bwrap}
