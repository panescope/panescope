"""Raw ``/proc`` scan, CPU deltas, heavy selection (D29) and enrichment (D28, D30, D31).

Everything here is synchronous and runs in the scanner thread or an executor,
never on the event loop. ``proc_root`` (and ``home_base`` / ``projects_root`` for
project guessing) are injectable so tests use a fake tree.

The full scan reads only ``/proc/<pid>/stat`` (one ``os.read``) and takes the uid
from ``fstat`` of that file descriptor (the owner of ``/proc/<pid>/*`` is the
process's euid, as for the directory itself). A process that is not dumpable
(daemons that drop privileges, setuid programs) has those files owned by root, so
for a root-owned process that is not a kernel thread the euid is read from the
``Uid:`` line of ``/proc/<pid>/status`` instead (about a hundred extra reads on a
large machine). psutil's ``process_iter`` costs ~9×
more on this box (plan §Environment facts), so it is not used. Enrichment
(cmdline, cgroup, cwd, io) only happens for the rows that are kept.
"""
from __future__ import annotations

import logging
import os
import pwd
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .. import slowio
from ..files.paths import roots
from ..projects import classify as _classify
from ..tmux.model import is_collection, project_of

log = logging.getLogger("panescope.procs.scan")

CLK_TCK = os.sysconf("SC_CLK_TCK")
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")
PF_KTHREAD = 0x00200000

GIB = 1 << 30
HEAVY_CPU = 10.0           # % of one core
HEAVY_RSS = GIB
TOP_CPU = 20
TOP_RSS = 10
MAX_ROWS = 200
CMD_KEY_MAX = 300
CMDLINE_MAX = 1000         # stored in the DB (searchable); LiveProc gets 300
LIVE_CMDLINE_MAX = 300

INTERPRETER_RE = re.compile(
    r"^(python[\d.]*|pypy[\d.]*|node(js)?|bun|deno|perl[\d.]*|ruby[\d.]*|java|Rscript|R|julia|"
    r"bash|sh|zsh|dash|fish|php[\d.]*|lua[\d.]*)$")
CONTAINER_RE = re.compile(r"(?:docker-|/docker/)([0-9a-f]{64})(?:\.scope|/|$)", re.M)
# First component below a home dir that is never a project (tool installs, dot dirs).
NOT_PROJECTS = frozenset({"miniconda3", "anaconda3", "miniforge3", "mambaforge", "micromamba",
                          "snap", "go", "bin", "lib", "local"})


# --- raw scan ------------------------------------------------------------------------

@dataclass(slots=True)
class RawProc:
    pid: int
    ppid: int
    comm: str
    state: str
    flags: int
    ticks: int          # utime + stime
    start_ticks: int    # field 22, clock ticks since boot
    rss: int            # bytes
    uid: int

    @property
    def kernel_thread(self) -> bool:
        return bool(self.flags & PF_KTHREAD) or self.ppid == 2 or self.pid == 2


def parse_stat_full(pid: int, data: bytes, uid: int) -> RawProc | None:
    l, r = data.find(b"("), data.rfind(b")")
    if l < 0 or r < l:
        return None
    rest = data[r + 2:].split()
    if len(rest) < 22:
        return None
    try:
        return RawProc(pid=pid, ppid=int(rest[1]), comm=data[l + 1:r].decode("utf-8", "replace"),
                       state=rest[0].decode(), flags=int(rest[6]),
                       ticks=int(rest[11]) + int(rest[12]), start_ticks=int(rest[19]),
                       rss=int(rest[21]) * PAGE_SIZE, uid=uid)
    except ValueError:
        return None


def scan_raw(proc_root: str = "/proc") -> dict[int, RawProc]:
    out: dict[int, RawProc] = {}
    _open, _read, _close, _fstat = os.open, os.read, os.close, os.fstat
    for name in os.listdir(proc_root):
        if not name.isdigit():
            continue
        try:
            fd = _open(f"{proc_root}/{name}/stat", os.O_RDONLY)
        except OSError:
            continue
        try:
            data = _read(fd, 4096)
            uid = _fstat(fd).st_uid
        except OSError:
            continue
        finally:
            _close(fd)
        p = parse_stat_full(int(name), data, uid)
        if p is not None:
            if uid == 0 and not p.kernel_thread:
                p.uid = _status_euid_of(f"{proc_root}/{name}/status")
            out[p.pid] = p
    return out


def status_euid(data: bytes) -> int | None:
    """The effective uid from a ``/proc/<pid>/status`` text (``Uid: real effective saved fs``), or None."""
    i = data.find(b"\nUid:")
    if i < 0:
        if not data.startswith(b"Uid:"):
            return None
        i = -1
    parts = data[i + 1:].split(b"\n", 1)[0].split()
    try:
        return int(parts[2])
    except (IndexError, ValueError):
        return None


def _status_euid_of(path: str) -> int:
    """The euid of a process whose ``/proc`` files are owned by root; 0 when its status cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return 0
    try:
        data = os.read(fd, 4096)        # the Uid line is within the first ten lines
    except OSError:
        return 0
    finally:
        os.close(fd)
    u = status_euid(data)
    return 0 if u is None else u


def read_uptime(proc_root: str = "/proc") -> float:
    with open(f"{proc_root}/uptime") as f:
        return float(f.read().split()[0])


def read_btime(proc_root: str = "/proc") -> int:
    with open(f"{proc_root}/stat") as f:
        for line in f:
            if line.startswith("btime "):
                return int(line.split()[1])
    raise RuntimeError("btime not found in /proc/stat")


def read_boot_id(proc_root: str = "/proc") -> str:
    with open(f"{proc_root}/sys/kernel/random/boot_id") as f:
        return f.read().strip()


# --- CPU deltas ------------------------------------------------------------------------

class CpuTracker:
    """CPU % of one core between consecutive scans: Δ(utime+stime) / Δwall (D29).

    The clock is ``/proc/uptime`` (same base as ``start_ticks``). A process started
    since the previous scan is measured over its own age. The first scan has no
    interval: ``update`` returns ``(None, {})``.
    """

    def __init__(self) -> None:
        self._prev: dict[int, tuple[int, int]] = {}
        self.prev_uptime: float | None = None

    def update(self, procs: dict[int, RawProc], uptime: float) -> tuple[float | None, dict[int, float]]:
        prev, prev_t = self._prev, self.prev_uptime
        self._prev = {pid: (p.start_ticks, p.ticks) for pid, p in procs.items()}
        self.prev_uptime = uptime
        if prev_t is None or uptime <= prev_t:
            return None, {}
        interval = uptime - prev_t
        cpu: dict[int, float] = {}
        for pid, p in procs.items():
            pv = prev.get(pid)
            if pv is not None and pv[0] == p.start_ticks:
                d, dt = p.ticks - pv[1], interval
            else:
                d = p.ticks
                dt = min(interval, max(uptime - p.start_ticks / CLK_TCK, 0.5))
            cpu[pid] = max(0.0, 100.0 * d / CLK_TCK / dt)
        return interval, cpu


@dataclass(slots=True)
class Snapshot:
    ts: float                     # unix time of the scan
    uptime: float
    interval: float | None        # seconds since the previous scan of this Scanner
    procs: dict[int, RawProc]
    cpu: dict[int, float]


class Scanner:
    """One CPU-delta stream (the recorder and the live top each own one)."""

    def __init__(self, proc_root: str = "/proc") -> None:
        self.proc_root = proc_root
        self.tracker = CpuTracker()
        self.btime = read_btime(proc_root)
        self.boot_id = read_boot_id(proc_root)

    def scan(self) -> Snapshot:
        procs = scan_raw(self.proc_root)
        uptime = read_uptime(self.proc_root)
        interval, cpu = self.tracker.update(procs, uptime)
        return Snapshot(ts=time.time(), uptime=uptime, interval=interval, procs=procs, cpu=cpu)

    def start_time(self, p: RawProc) -> float:
        return round(self.btime + p.start_ticks / CLK_TCK, 2)


# --- heavy selection (D29) -----------------------------------------------------------------

def select_heavy(procs: dict[int, RawProc], cpu: dict[int, float], gpu_mem: dict[int, int],
                 *, skip: Iterable[int] = ()) -> list[int]:
    """Pids to record: heavy (CPU ≥ 10 %, RSS ≥ 1 GiB, GPU memory > 0) ∪ top 20 CPU ∪
    top 10 RSS; kernel threads and ``skip`` excluded; ≤ 200 rows. The top-20/10 rows
    are always kept; the remaining heavy rows fill up to 200, ranked by CPU, then RSS."""
    skip = set(skip)
    cand = [p for p in procs.values() if not p.kernel_thread and p.pid not in skip]
    key = lambda p: (cpu.get(p.pid, 0.0), p.rss)
    by_cpu = sorted(cand, key=key, reverse=True)
    always = [p.pid for p in by_cpu[:TOP_CPU]]
    seen = set(always)
    for p in sorted(cand, key=lambda p: (p.rss, cpu.get(p.pid, 0.0)), reverse=True)[:TOP_RSS]:
        if p.pid not in seen:
            always.append(p.pid)
            seen.add(p.pid)
    out = always[:MAX_ROWS]
    for p in by_cpu:
        if len(out) >= MAX_ROWS:
            break
        if p.pid in seen:
            continue
        if cpu.get(p.pid, 0.0) >= HEAVY_CPU or p.rss >= HEAVY_RSS or gpu_mem.get(p.pid, 0) > 0:
            out.append(p.pid)
            seen.add(p.pid)
    return out


# --- cmd_key / project ----------------------------------------------------------------------

def _argv0_is_interpreter(a0: str) -> bool:
    base = os.path.basename(a0)
    return bool(INTERPRETER_RE.match(base)) or "/bin/" in a0


def cmd_key(argv: list[str], comm: str = "") -> str:
    """argv joined by spaces, ≤ 300 chars; an interpreter's (or any ``…/bin/…``
    executable's) leading path is reduced to its basename (D30)."""
    if not argv:
        return f"[{comm}]"[:CMD_KEY_MAX]
    a0 = argv[0]
    if "/" in a0 and _argv0_is_interpreter(a0):
        a0 = os.path.basename(a0)
    return " ".join([a0, *argv[1:]])[:CMD_KEY_MAX]


def _abs_paths(argv: list[str]) -> Iterable[str]:
    for a in argv:
        if a.startswith("/"):
            yield a
        elif "=/" in a:
            yield a.split("=", 1)[1]


def _on_marked(p: Path) -> bool:
    """``p`` leads onto a drive marked as slow (found without touching it, ``slowio.drive_of``)."""
    return p.is_absolute() and slowio.drive_of(os.fspath(p)) is not None


def guess_project(path: str, home_base: str = "/home", *, is_dir: bool = False) -> str | None:
    """D31 path rule: ``<home_base>/<user>/Projects/<p>[/<sub>]`` → ``p`` (or
    ``p/sub`` when ``p`` is a local, readable collection); else the first directory
    below the home dir (dot dirs and tool installs excluded)."""
    base = home_base.rstrip("/") + "/"
    if not path.startswith(base):
        return None
    parts = [x for x in path[len(base):].split("/") if x]
    if len(parts) < (2 if is_dir else 3):   # an argv path's last component may be a file
        return None
    user, comp = parts[0], parts[1]
    if comp == "Projects":
        if len(parts) < 3:
            return None
        proj = parts[2]
        if proj.startswith("."):
            return None
        if len(parts) >= 4:
            root = Path(base) / user / "Projects" / proj
            if _on_marked(root / parts[3]):   # a drive marked as slow: not looked at (it could wait without end)
                return proj
            try:
                if root.is_dir() and is_collection(root) and (root / parts[3]).is_dir():
                    return f"{proj}/{parts[3]}"
            except OSError:
                pass
        return proj
    if comp.startswith(".") or comp in NOT_PROJECTS:
        return None
    return comp


def proc_project_name(pj: dict) -> str:
    """The recorder's project string for a ``project_of`` result (P19)."""
    root = pj.get("root")
    return pj["name"] if not root or root == roots()[0]["name"] else f"{root}:{pj['name']}"


def project_for(cwd: str | None, argv: list[str], *, home_base: str = "/home",
                projects_root: Path | None = None) -> tuple[str, bool] | None:
    """(name, guessed) per D31, or None. A project in a projects root other than the
    first is named ``<root>:<rel>`` (P19); the first root's keep their bare name."""
    if cwd:
        pj = project_of(cwd, projects_root)
        if pj:
            return proc_project_name(pj), False
    for p in _abs_paths(argv):
        name = guess_project(p, home_base)
        if name:
            return name, True
    if cwd:
        name = guess_project(cwd, home_base, is_dir=True)
        if name:
            return name, True
    return None


# --- containers (D30) ---------------------------------------------------------------------

def container_id_of(cgroup_text: str) -> str | None:
    m = CONTAINER_RE.search(cgroup_text)
    return m.group(1) if m else None


def _docker_ps() -> str:
    r = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"],
                       capture_output=True, text=True, timeout=5)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:200])
    return r.stdout


class ContainerResolver:
    """Container id → name via ``docker ps`` (refreshed at most every ``ttl`` s, and
    only when an id is looked up). Thread-safe. Unknown ids → the 12-char short id."""

    def __init__(self, runner: Callable[[], str] = _docker_ps, ttl: float = 60.0) -> None:
        self._runner, self.ttl = runner, ttl
        self._names: dict[str, str] = {}
        self._at = -1e18
        self._lock = threading.Lock()

    def name(self, cid: str) -> str:
        with self._lock:
            if cid not in self._names and time.monotonic() - self._at >= self.ttl:
                self._at = time.monotonic()
                try:
                    names = {}
                    for line in self._runner().splitlines():
                        parts = line.split(None, 1)
                        if len(parts) == 2:
                            names[parts[0]] = parts[1].strip()
                    self._names = names
                except Exception as e:
                    log.info("docker ps failed: %s", e)
            return self._names.get(cid) or cid[:12]


# --- users ----------------------------------------------------------------------------------

class UserNames:
    def __init__(self) -> None:
        self._d: dict[int, str] = {}

    def __call__(self, uid: int) -> str:
        n = self._d.get(uid)
        if n is None:
            try:
                n = pwd.getpwuid(uid).pw_name
            except KeyError:
                n = str(uid)
            self._d[uid] = n
        return n

    def uid_of(self, name: str) -> int | None:
        for u, n in self._d.items():
            if n == name:
                return u
        try:
            u = pwd.getpwnam(name).pw_uid
        except KeyError:
            return None
        self._d[u] = name
        return u


# --- enrichment -----------------------------------------------------------------------------

@dataclass(slots=True)
class Info:
    """Per-identity facts that do not change during a process's life (cached)."""
    argv: list[str]
    cmdline: str
    cmd_key: str
    user: str
    container: str | None


@dataclass(slots=True)
class Row:
    """One enriched, selected process in one scan."""
    pid: int
    ppid: int
    start_time: float
    start_ticks: int
    uid: int
    user: str
    name: str
    cmdline: str
    cmd_key: str
    cpu: float
    rss: int
    gpu_mem: int | None
    gpus: list[int]
    cwd: str | None
    io_read: float | None
    io_write: float | None
    container: str | None
    pane_id: str | None
    pane_target: str | None
    project: str | None
    project_guessed: bool
    pane_server: str | None = None   # the pane's tmux server; None = the default one


@dataclass
class Enricher:
    proc_root: str = "/proc"
    home_base: str = "/home"
    projects_root: Path | None = None     # None = the configured root (D48)
    containers: ContainerResolver = field(default_factory=ContainerResolver)
    users: UserNames = field(default_factory=UserNames)
    project_ttl: float = 300.0

    def __post_init__(self) -> None:
        self._info: dict[tuple[int, int], Info] = {}
        self._io: dict[tuple[int, int], tuple[int, int, float]] = {}
        self._proj: dict[tuple[str | None, str], tuple[float, tuple[str, bool] | None]] = {}
        self._proj_gen = _classify.generation()

    def _read(self, pid: int, what: str) -> bytes | None:
        try:
            with open(f"{self.proc_root}/{pid}/{what}", "rb") as f:
                return f.read()
        except OSError:
            return None

    def info(self, p: RawProc) -> Info:
        k = (p.pid, p.start_ticks)
        inf = self._info.get(k)
        if inf is None:
            raw = self._read(p.pid, "cmdline") or b""
            argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
            cmdline = " ".join(argv) if argv else f"[{p.comm}]"
            cg = self._read(p.pid, "cgroup")
            cid = container_id_of(cg.decode("utf-8", "replace")) if cg else None
            inf = Info(argv=argv, cmdline=cmdline[:CMDLINE_MAX], cmd_key=cmd_key(argv, p.comm),
                       user=self.users(p.uid), container=self.containers.name(cid) if cid else None)
            self._info[k] = inf
        return inf

    def cwd(self, pid: int) -> str | None:
        try:
            return os.readlink(f"{self.proc_root}/{pid}/cwd")
        except OSError:   # other users' processes (ptrace_scope=1): PermissionError, D28
            return None

    def io_rate(self, p: RawProc, uptime: float, interval: float | None) -> tuple[float | None, float | None]:
        """Physical read/write bytes/s since this process's previous reading; None when
        unreadable (D28) or when there is no previous reading of a long-lived process."""
        raw = self._read(p.pid, "io")
        if raw is None:
            return None, None
        rb = wb = None
        for line in raw.split(b"\n"):
            if line.startswith(b"read_bytes:"):
                rb = int(line.split()[1])
            elif line.startswith(b"write_bytes:"):
                wb = int(line.split()[1])
        if rb is None or wb is None:
            return None, None
        k = (p.pid, p.start_ticks)
        prev = self._io.get(k)
        self._io[k] = (rb, wb, uptime)
        if prev is not None and uptime > prev[2]:
            dt = uptime - prev[2]
            return max(0.0, (rb - prev[0]) / dt), max(0.0, (wb - prev[1]) / dt)
        age = uptime - p.start_ticks / CLK_TCK
        if interval is not None and 0 < age <= 2 * interval:   # started since about the last scan
            age = max(age, 0.5)
            return rb / age, wb / age
        return None, None

    def project(self, cwd: str | None, inf: Info) -> tuple[str, bool] | None:
        gen = _classify.generation()
        if gen != self._proj_gen:   # an override was written (D57): forget cached mappings
            self._proj_gen, self._proj = gen, {}
        k = (cwd, inf.cmd_key)
        now = time.monotonic()
        hit = self._proj.get(k)
        if hit and now - hit[0] < self.project_ttl:
            return hit[1]
        val = project_for(cwd, inf.argv, home_base=self.home_base, projects_root=self.projects_root)
        self._proj[k] = (now, val)
        if len(self._proj) > 4096:
            self._proj = {a: b for a, b in self._proj.items() if now - b[0] < self.project_ttl}
        return val

    def prune(self, procs: dict[int, RawProc]) -> None:
        """Forget cached facts of processes that are gone."""
        alive = {(p.pid, p.start_ticks) for p in procs.values()}
        if len(self._info) > 64:
            self._info = {k: v for k, v in self._info.items() if k in alive}
        self._io = {k: v for k, v in self._io.items() if k in alive}

    def row(self, p: RawProc, *, start_time: float, cpu: float, gpu: dict[int, int] | None,
            uptime: float, interval: float | None,
            panes: dict[int, PaneRef], procs: dict[int, RawProc]) -> Row:
        inf = self.info(p)
        cwd = self.cwd(p.pid)
        rd, wr = self.io_rate(p, uptime, interval)
        pj = self.project(cwd, inf)
        pane = pane_of(p.pid, procs, panes)
        if gpu is None:
            gpu_mem, gpus = None, []
        else:
            gpu_mem = sum(gpu.values())
            gpus = sorted(i for i, b in gpu.items() if b > 0)
        return Row(pid=p.pid, ppid=p.ppid, start_time=start_time, start_ticks=p.start_ticks, uid=p.uid,
                   user=inf.user, name=p.comm, cmdline=inf.cmdline, cmd_key=inf.cmd_key, cpu=round(cpu, 2),
                   rss=p.rss, gpu_mem=gpu_mem, gpus=gpus, cwd=cwd, io_read=rd, io_write=wr,
                   container=inf.container, pane_id=pane[0] if pane else None,
                   pane_target=pane[1] if pane else None,
                   pane_server=(pane[2] if len(pane) > 2 else None) if pane else None,
                   project=pj[0] if pj else None, project_guessed=bool(pj and pj[1]))


# {pane_pid: (pane id, target)} or (pane id, target, server): server None or absent = the default server
PaneRef = tuple[str, str] | tuple[str, str, str | None]


def pane_of(pid: int, procs: dict[int, RawProc], panes: dict[int, PaneRef]) -> PaneRef | None:
    """Walk the ppid chain up to a tmux pane_pid (D30). ``panes``: {pane_pid: (id, target[, server])}."""
    if not panes:
        return None
    cur, depth = pid, 0
    while cur > 1 and depth < 64:
        hit = panes.get(cur)
        if hit:
            return hit
        p = procs.get(cur)
        if p is None:
            return None
        cur, depth = p.ppid, depth + 1
    return None
