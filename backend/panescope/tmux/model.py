"""In-memory tmux model + process enrichment (D19, D20), project/branch (D22), status (D21).

``TmuxModel.run()`` owns the background loops:

* structure: ``list-panes -a`` + ``list-clients`` (one tmux call) every 2 s, and
  150 ms after a structural control-mode notification (at most one re-list per
  0.5 s during bursts). A changed structure → new snapshot;
  changed pane fields (title, cwd, …) → ``panes`` deltas.
* sampler (2 s, in a thread; sooner when a pane with output has a new tpgid):
  foreground process via tpgid, subtree CPU/RSS
  (persistent psutil objects), NVML GPU memory, kind; project + branch.
* status (1 s): *agent* panes that had output since their last capture are
  captured (plain ``capture-pane -p -J``, ≤1×/s) and re-classified (shell/other
  need no screen). For agents, ``last_output`` is the time of the last %output
  that *changed the visible screen*: agy and claude redraw an unchanged screen
  every ~1.3 s, which must not read as "working"; all panes are
  re-classified with their cached screen at least every 5 s. In ``polling``
  mode every pane is captured every 2 s and a changed screen counts as output.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Protocol

import psutil

from .. import config, slowio
from ..aio import wait_event
from ..files.paths import projects_root
from ..projects import classify as _classify
from ..projects.classify import PROJECT_MARKERS  # noqa: F401  (D57: one marker list)
from . import cli
from .control import ControlManager

try:
    from .status import classify
except Exception:  # part C's module missing/broken: keep the backend alive
    def classify(kind: str, screen_lines: list[str], seconds_since_output: float | None,
                 proc: dict | None) -> tuple[str, str | None]:
        if proc and proc.get("dead"):
            return "exited", None
        if kind == "shell":
            return "idle", None
        if kind == "other":
            return "running", None
        return "unknown", None

log = logging.getLogger("panescope.tmux.model")

SHELLS = frozenset({"bash", "zsh", "sh", "fish", "dash"})
AGENTS = ("claude", "codex", "agy")
CMDLINE_MAX = 300
HOME = Path(os.path.expanduser("~"))
CACHE_TTL = 30.0


def __getattr__(name: str):
    # ``PROJECTS`` used to be a constant (``~/Projects``); it now follows the
    # configured root (``PANESCOPE_PROJECTS_ROOT``, D48) for old importers.
    if name == "PROJECTS":
        return projects_root()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def session_scope() -> re.Pattern | None:
    """Optional regex limiting which sessions the panel sees/acts on (tests: ``^pstest-ev-``)."""
    pat = config.value("tmux.scope")
    return re.compile(pat) if pat else None


def is_user_session(name: str, scope: re.Pattern | None) -> bool:
    if not name or name.startswith(cli.PANESCOPE_PREFIX):
        return False
    return scope is None or bool(scope.search(name))


# --- /proc helpers (D19) -------------------------------------------------------

def read_stat(pid: int, proc_root: str = "/proc") -> dict | None:
    """Parse /proc/<pid>/stat robustly (comm may contain spaces and parentheses)."""
    try:
        with open(f"{proc_root}/{pid}/stat", "rb") as f:
            data = f.read()
    except OSError:
        return None
    return parse_stat(data)


def parse_stat(data: bytes) -> dict | None:
    l, r = data.find(b"("), data.rfind(b")")
    if l < 0 or r < l:
        return None
    rest = data[r + 2:].split()
    if len(rest) < 20:
        return None
    try:
        return {
            "comm": data[l + 1:r].decode("utf-8", "replace"),
            "state": rest[0].decode(),
            "ppid": int(rest[1]), "pgrp": int(rest[2]), "session": int(rest[3]),
            "tpgid": int(rest[5]),          # field 8
            "starttime": int(rest[19]),     # field 22
        }
    except ValueError:
        return None


def read_cmdline(pid: int) -> list[str]:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            raw = f.read()
    except OSError:
        return []
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def read_exe(pid: int) -> str:
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        return ""


def agent_of(comm: str, exe: str, argv: list[str]) -> str | None:
    """Which agent (if any) a process is (D20). Robust to the version-named claude
    binary, codex's package path, agy's self-update rename and node wrappers."""
    exe_base = os.path.basename(exe.removesuffix(" (deleted)"))
    names = {comm, exe_base}
    if argv:
        names.add(os.path.basename(argv[0]).lstrip("-"))
        if len(argv) > 1 and os.path.basename(argv[0]) in ("node", "bun", "deno", "python", "python3"):
            names.add(os.path.basename(argv[1]))
            if "@anthropic-ai/claude-code" in argv[1]:
                return "claude"
            if "@openai/codex" in argv[1]:
                return "codex"
    if "/.local/share/claude/versions/" in exe or "claude" in names:
        return "claude"
    if "codex" in names or ("/.codex/packages/" in exe and exe_base == "codex"):
        return "codex"
    if "agy" in names or exe_base.startswith("agy."):
        return "agy"
    return None


def is_interactive_shell(comm: str, argv: list[str]) -> bool:
    """A shell at the foreground with no script argument = the pane is at a prompt."""
    base = os.path.basename(argv[0]).lstrip("-") if argv else comm
    if base not in SHELLS and comm not in SHELLS:
        return False
    return all(a.startswith("-") for a in argv[1:])


def ppid_children_map() -> dict[int, list[int]]:
    children: dict[int, list[int]] = defaultdict(list)
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        st = read_stat(int(d))
        if st:
            children[st["ppid"]].append(int(d))
    return children


class Nvml:
    """GPU memory per pid over all devices; initialised once, tolerant of absence."""

    def __init__(self) -> None:
        self.ok = False
        self._handles: list = []
        try:
            import pynvml
            pynvml.nvmlInit()
            self._nv = pynvml
            self._handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in range(pynvml.nvmlDeviceGetCount())]
            self.ok = True
        except Exception as e:
            log.info("NVML unavailable: %s", e)

    def per_pid(self) -> dict[int, int] | None:
        if not self.ok:
            return None
        res: dict[int, int] = {}
        for h in self._handles:
            for fn in (self._nv.nvmlDeviceGetComputeRunningProcesses, self._nv.nvmlDeviceGetGraphicsRunningProcesses):
                try:
                    for p in fn(h):
                        mem = getattr(p, "usedGpuMemory", None)
                        if isinstance(mem, int) and mem >= 0:
                            res[p.pid] = res.get(p.pid, 0) + mem
                except Exception:
                    pass
        return res


class ProcSampler:
    """D19/D20 for a set of panes. Synchronous; called from a worker thread every 2 s.

    The parent→children map costs a full /proc scan (~25 ms, ~1800 stat files on
    this box; the kernel has no ``/proc/<pid>/task/<tid>/children``), so it is
    rebuilt every ``TREE_EVERY`` (15) seconds, or when a pane got a new foreground
    that is still the same on the next sample (at most every ``TREE_MIN_GAP``, 6 s):
    a shell loop alternating ``date``/``sleep`` changes the foreground on every
    sample, and rebuilding on each change was the main idle CPU cost. In between, CPU/RSS are sampled over
    the cached subtrees (a brand-new foreground counts as a subtree of itself).
    """

    TREE_EVERY = 15.0
    TREE_MIN_GAP = 6.0
    MAX_SUBTREE = 500

    def __init__(self, nvml: Nvml | None = None) -> None:
        self.nvml = nvml if nvml is not None else Nvml()
        self._procs: dict[int, psutil.Process] = {}
        self._children: dict[int, list[int]] = {}
        self._tree_at = 0.0
        self._last_fg: dict[str, int] = {}
        self._tree_fg: dict[str, int | None] = {}  # foregrounds when the tree was last built
        self._info: dict[int, tuple[str, str, list[str]]] = {}  # pid -> (comm, exe, argv), per tree build

    def _proc(self, pid: int) -> psutil.Process | None:
        p = self._procs.get(pid)
        if p is not None:
            try:
                if p.is_running():
                    return p
            except psutil.Error:
                pass
            self._procs.pop(pid, None)
        try:
            p = psutil.Process(pid)
            p.cpu_percent(None)  # prime
        except psutil.Error:
            return None
        self._procs[pid] = p
        return p

    def _subtree(self, pid: int) -> list[int]:
        out, stack = [], [pid]
        while stack and len(out) < self.MAX_SUBTREE:
            p = stack.pop()
            out.append(p)
            stack.extend(self._children.get(p, ()))
        return out

    def _ident(self, pid: int) -> tuple[str, str, list[str]]:
        got = self._info.get(pid)
        if got is None:
            st = read_stat(pid)
            got = (st["comm"] if st else "", read_exe(pid), read_cmdline(pid))
            self._info[pid] = got
        return got

    @staticmethod
    def foreground(pane_pid: int, children: dict[int, list[int]] | None = None) -> int | None:
        st = read_stat(pane_pid)
        if st is None:
            return None
        tpgid = st["tpgid"]
        if tpgid <= 0:
            return pane_pid
        lead = read_stat(tpgid)
        if lead is not None and lead["pgrp"] == tpgid:
            return tpgid
        # group leader gone: newest process of that group in the pane's subtree
        best, best_start = None, -1
        stack = [pane_pid]
        seen = 0
        while stack and seen < 2000:
            p = stack.pop()
            seen += 1
            s = read_stat(p)
            if s and s["pgrp"] == tpgid and s["starttime"] > best_start:
                best, best_start = p, s["starttime"]
            stack.extend((children or {}).get(p, ()))
        return best or pane_pid

    def sample(self, panes: list[tuple[str, int, bool]]) -> dict[str, tuple[dict | None, str | None]]:
        """panes: [(pane_id, pane_pid, dead)] -> {pane_id: (proc dict | None, kind | None)}.
        kind None = unknown (dead pane or vanished process; caller keeps the last kind)."""
        now = time.monotonic()
        fgs: dict[str, int | None] = {}
        for pid_, pane_pid, dead in panes:
            fgs[pid_] = None if dead or pane_pid <= 0 else self.foreground(pane_pid, self._children)
        # a pane's foreground changed *and stayed* (same pid on two samples) since the
        # last tree build: flickering foregrounds (date/sleep loops) never trigger a scan
        stable_new = any(v is not None and v == self._last_fg.get(k) and v != self._tree_fg.get(k)
                         for k, v in fgs.items())
        age = now - self._tree_at
        if (age >= self.TREE_EVERY or not self._children
                or (stable_new and age >= self.TREE_MIN_GAP)):
            self._children = ppid_children_map()
            self._tree_at = now
            self._tree_fg = dict(fgs)
            self._info.clear()
        self._last_fg = dict(fgs)
        gpu = self.nvml.per_pid()
        res: dict[str, tuple[dict | None, str | None]] = {}
        alive: set[int] = set()
        for pane_id, pane_pid, dead in panes:
            fg = fgs.get(pane_id)
            if fg is None:
                res[pane_id] = (None, None)
                continue
            comm, exe, argv = self._ident(fg)
            tree = self._subtree(fg)
            cpu = 0.0
            rss = 0
            for p in tree:
                proc = self._proc(p)
                if proc is None:
                    continue
                alive.add(p)
                try:
                    with proc.oneshot():
                        cpu += proc.cpu_percent(None)
                        rss += proc.memory_info().rss
                except psutil.Error:
                    pass
            if is_interactive_shell(comm, argv):
                kind = "shell"
            else:
                kind = None
                for p in tree[:64]:
                    a = agent_of(*self._ident(p))
                    if a:
                        kind = a
                        break
                kind = kind or "other"
            res[pane_id] = ({
                "pid": fg,
                "name": comm,
                "cmdline": " ".join(argv)[:CMDLINE_MAX],
                "cpu": round(cpu, 1),
                "rss": rss,
                "gpu_mem": None if gpu is None else sum(gpu.get(p, 0) for p in tree),
            }, kind)
        for p in [p for p in self._procs if p not in alive]:
            del self._procs[p]
        return res


# --- project / branch (D22) -----------------------------------------------------

class _TTLCache:
    def __init__(self, ttl: float = CACHE_TTL) -> None:
        self.ttl = ttl
        self._d: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any, compute: Callable[[], Any]) -> Any:
        now = time.monotonic()
        hit = self._d.get(key)
        if hit and now - hit[0] < self.ttl:
            return hit[1]
        val = compute()
        self._d[key] = (now, val)
        if len(self._d) > 2048:
            self._d = {k: v for k, v in self._d.items() if now - v[0] < self.ttl}
        return val


def _has_marker(p: Path) -> bool:
    return _classify.has_marker(p)


def is_collection(p: Path) -> bool:
    """Effective collection test (D22 via D57: guess + overrides)."""
    return _classify.is_collection(p)


def project_of(cwd: str, root: Path | None = None) -> dict | None:
    """D22, classify-aware (D57). ``root`` defaults to ``projects_root()``."""
    return _classify.project_of(cwd, root)


def _on_marked(p: Path) -> bool:
    """``p`` leads onto a drive marked as slow (found without touching it, ``slowio.drive_of``)."""
    return p.is_absolute() and slowio.drive_of(os.fspath(p)) is not None


def read_git_head(gitpath: Path) -> str | None:
    """Branch from a ``.git`` dir or worktree ``.git`` file; detached → short sha."""
    try:
        if gitpath.is_file():
            txt = gitpath.read_text(errors="replace").strip()
            if not txt.startswith("gitdir:"):
                return None
            gd = Path(txt[len("gitdir:"):].strip())
            if not gd.is_absolute():
                gd = gitpath.parent / gd
            if _on_marked(gd / "HEAD"):
                return None   # a gitdir on a drive marked as slow is not read (it could wait without end)
            # resolved by the slow-drive walk (realpath itself when no drive is marked), never Path.resolve
            gd = Path(slowio.realpath(os.fspath(gd)))
            head = gd / "HEAD"
        else:
            head = gitpath / "HEAD"
        if _on_marked(head):
            return None
        h = head.read_text(errors="replace").strip()
    except OSError:
        return None
    if h.startswith("ref:"):
        ref = h[4:].strip()
        return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref.removeprefix("refs/")
    return h[:7] if re.fullmatch(r"[0-9a-f]{7,64}", h) else None


def branch_of(cwd: str, stop: Path = HOME.parent) -> str | None:
    if not cwd:
        return None
    p = Path(cwd)
    if _on_marked(p):
        return None   # a drive marked as slow: its .git is not looked for (it could wait without end)
    for d in (p, *p.parents):
        if d == stop or d == d.parent:
            break
        g = d / ".git"
        if _on_marked(g):
            return None   # a .git that is a link into a marked drive: not read either
        if g.exists():
            return read_git_head(g)
    return None


# --- the model ------------------------------------------------------------------

class HubLike(Protocol):
    def publish_snapshot(self) -> None: ...
    def publish_delta(self, pane: str, changes: dict) -> None: ...
    def request_reset(self, pane: str) -> None: ...
    def on_output(self, pane: str, data: bytes) -> None: ...
    def set_control(self, state: str) -> None: ...
    def subscribed_panes(self) -> set[str]: ...


DELTA_FIELDS = ("title", "cwd", "pane_pid", "proc", "kind", "status", "status_detail",
                "project", "branch", "last_output")


class TmuxModel:
    STRUCT_EVERY = 2.0
    DEBOUNCE = 0.15
    STRUCT_MIN_GAP = 0.5      # bursts of notifications (automatic-rename churn) → ≤2 re-lists/s
    SAMPLE_EVERY = 2.0
    STATUS_TICK = 1.0
    CLASSIFY_ALL_EVERY = 5.0
    POLL_CAPTURE_EVERY = 2.0

    def __init__(self, hub: HubLike | None = None, *, scope: re.Pattern | None | bool = True,
                 sampler: ProcSampler | None = None, server: cli.Server | None = None) -> None:
        self.hub = hub
        self.server = server                     # None: the default server
        self.scope = session_scope() if scope is True else (scope or None)
        self._sampler = sampler
        self.sessions: list[dict] = []          # [{id,name,attached,created,windows:[{...,panes:[ids]}]}]
        self.panes: dict[str, dict] = {}         # pane id -> API Pane dict
        self.rows: list[cli.PaneRow] = []
        self._signature: Any = None
        self._struct_evt = asyncio.Event()
        self._refresh_lock = asyncio.Lock()
        self.refreshed_at = 0.0
        self.ready = asyncio.Event()             # set after the first refresh attempt
        self.control = ControlManager(self._on_output, self.structure_changed, self._on_pause,
                                      self._on_control_state,
                                      session_filter=lambda n: is_user_session(n, self.scope),
                                      server=server)
        # output / status bookkeeping
        self.last_output: dict[str, float] = {}   # agents: last *screen change*; others: last %output
        self._raw_output_at: dict[str, float] = {}
        self._out_crc: dict[str, int] = {}         # agents: crc32 of %output bytes since the last check
        self._noop_crc: dict[str, int] = {}        # agents: crc of the last batch that left the screen as is
        self._fg_seq: dict[str, int] = {}          # _out_seq when the foreground was last checked
        self._sample_kick = asyncio.Event()
        self._out_seq: dict[str, int] = defaultdict(int)
        self._cap_seq: dict[str, int] = {}
        self._cap_at: dict[str, float] = {}
        self._screen: dict[str, list[str]] = {}
        self._classified_at: dict[str, float] = {}
        self._last_kind: dict[str, str] = {}
        self._cap_sem = asyncio.Semaphore(4)
        self._proj_cache = _TTLCache()
        self._proj_gen = _classify.generation()
        self._branch_cache = _TTLCache()

    # -- control callbacks --
    def _on_output(self, pane: str, data: bytes) -> None:
        now = time.time()
        self._raw_output_at[pane] = now
        self._out_seq[pane] += 1
        p = self.panes.get(pane)
        if p is None or p.get("kind") not in AGENTS:
            self.last_output[pane] = now
        else:
            self._out_crc[pane] = zlib.crc32(data, self._out_crc.get(pane, 0))
        # agents: %output alone is not activity (agy/claude redraw an unchanged screen
        # every ~1.3 s); status_once sets last_output only when the screen changed
        if self.hub:
            self.hub.on_output(pane, data)

    def _on_pause(self, pane: str) -> None:
        if self.hub:
            self.hub.request_reset(pane)

    def _on_control_state(self, state: str) -> None:
        if self.hub:
            self.hub.set_control(state)
            self.hub.publish_snapshot()

    def structure_changed(self) -> None:
        self._struct_evt.set()

    @property
    def control_state(self) -> str:
        return self.control.state

    # -- structure --
    async def refresh(self) -> bool:
        """Re-list panes/clients. Returns True when the structure changed."""
        async with self._refresh_lock:
            rows, clients = await cli.list_panes_clients(server=self.server)
            attached = cli.user_attached(clients)
            self.refreshed_at = time.monotonic()
            sessions: dict[str, dict] = {}
            windows: dict[tuple[str, str], dict] = {}
            panes: dict[str, dict] = {}
            kept_rows = []
            for r in rows:
                if not is_user_session(r.session_name, self.scope):
                    continue
                kept_rows.append(r)
                s = sessions.get(r.session_id)
                if s is None:
                    s = sessions[r.session_id] = {"id": r.session_id, "name": r.session_name,
                                                  "attached": attached.get(r.session_name, 0),
                                                  "created": r.session_created, "windows": []}
                w = windows.get((r.session_id, r.window_id))
                if w is None:
                    w = windows[(r.session_id, r.window_id)] = {
                        "id": r.window_id, "index": r.window_index, "name": r.window_name,
                        "active": r.window_active, "zoomed": r.window_zoomed, "panes": []}
                    s["windows"].append(w)
                w["panes"].append(r.pane_id)
                if r.pane_id in panes:  # window linked into several sessions: first wins
                    continue
                prev = self.panes.get(r.pane_id, {})
                pane = {
                    "id": r.pane_id, "target": r.target, "session": r.session_name,
                    "window_index": r.window_index, "pane_index": r.pane_index,
                    "width": r.width, "height": r.height, "active": r.active,
                    "title": r.title, "cwd": r.cwd, "pane_pid": r.pane_pid, "dead": r.dead,
                    "proc": prev.get("proc"), "kind": prev.get("kind", "other"),
                    "status": prev.get("status", "unknown"), "status_detail": prev.get("status_detail"),
                    "project": prev.get("project") if prev.get("cwd") == r.cwd else self._project(r.cwd),
                    "branch": prev.get("branch") if prev.get("cwd") == r.cwd else self._branch(r.cwd),
                    "last_output": self.last_output.get(r.pane_id),
                }
                if r.dead:
                    pane["proc"] = None
                panes[r.pane_id] = pane
            for s in sessions.values():
                s["windows"].sort(key=lambda w: w["index"])
            new_sessions = sorted(sessions.values(), key=lambda s: s["name"])
            sig = self._sig(new_sessions, panes)
            old_panes = self.panes
            changed = sig != self._signature
            self.sessions, self.panes, self.rows, self._signature = new_sessions, panes, kept_rows, sig
            # bookkeeping for vanished panes
            for gone in set(old_panes) - set(panes):
                for d in (self.last_output, self._cap_seq, self._cap_at, self._screen,
                          self._classified_at, self._last_kind, self._out_seq,
                          self._raw_output_at, self._fg_seq, self._out_crc, self._noop_crc):
                    d.pop(gone, None)
            if self.hub:
                for pid_, p in panes.items():
                    o = old_panes.get(pid_)
                    if o and (o["width"], o["height"]) != (p["width"], p["height"]):
                        self.hub.request_reset(pid_)
                if changed:
                    self.hub.publish_snapshot()
                else:
                    for pid_, p in panes.items():
                        self._emit_delta(pid_, old_panes.get(pid_), p)
            return changed

    @staticmethod
    def _sig(sessions: list[dict], panes: dict[str, dict]) -> Any:
        return tuple(
            (s["id"], s["name"], s["attached"], s["created"], tuple(
                (w["id"], w["index"], w["name"], w["active"], w["zoomed"], tuple(
                    (p, panes[p]["target"], panes[p]["width"], panes[p]["height"],
                     panes[p]["active"], panes[p]["dead"]) for p in w["panes"]))
                for w in s["windows"]))
            for s in sessions)

    def _emit_delta(self, pane_id: str, old: dict | None, new: dict) -> None:
        if not self.hub or old is None:
            return
        ch = {k: new[k] for k in DELTA_FIELDS if old.get(k) != new.get(k)}
        if ch:
            self.hub.publish_delta(pane_id, ch)

    def _update_pane(self, pane_id: str, **fields: Any) -> None:
        p = self.panes.get(pane_id)
        if p is None:
            return
        old = {k: p.get(k) for k in fields}
        p.update(fields)
        ch = {k: v for k, v in fields.items() if old.get(k) != v}
        if ch and self.hub:
            self.hub.publish_delta(pane_id, ch)

    def snapshot(self) -> dict:
        sessions = []
        for s in self.sessions:
            sessions.append({**s, "windows": [
                {**w, "panes": [self.panes[p] for p in w["panes"] if p in self.panes]}
                for w in s["windows"]]})
        return {"ts": time.time(), "control": self.control_state, "sessions": sessions}

    def find_pane(self, pane_id: str) -> dict | None:
        return self.panes.get(pane_id)

    # -- sampler --
    async def sample_once(self) -> None:
        if not self.panes:
            return
        panes = [(p["id"], p["pane_pid"], p["dead"]) for p in self.panes.values()]
        cwds = {p["id"]: p["cwd"] for p in self.panes.values()}
        procs, projects = await asyncio.to_thread(self._sample_sync_cached, panes, cwds)
        for pane_id, (proc, kind) in procs.items():
            if pane_id not in self.panes:
                continue
            if kind is not None:
                self._last_kind[pane_id] = kind
            kind = kind or self._last_kind.get(pane_id) or self.panes[pane_id].get("kind") or "other"
            proj, br = projects.get(pane_id, (None, None))
            p = self.panes[pane_id]
            fg_changed = (p.get("kind") != kind
                          or (p.get("proc") or {}).get("pid") != (proc or {}).get("pid"))
            self._update_pane(pane_id, proc=proc, kind=kind, project=proj, branch=br)
            if fg_changed:
                self.classify_pane(pane_id)   # e.g. Ctrl-C ended `sleep`: running → idle now

    def _project(self, cwd: str) -> dict | None:
        gen = _classify.generation()
        if gen != self._proj_gen:   # an override was written: forget cached mappings
            self._proj_gen, self._proj_cache = gen, _TTLCache()
        return self._proj_cache.get(cwd, lambda: project_of(cwd))

    def _branch(self, cwd: str) -> str | None:
        return self._branch_cache.get(cwd, lambda: branch_of(cwd))

    def _sample_sync_cached(self, panes, cwds):
        if self._sampler is None:
            self._sampler = ProcSampler()
        procs = self._sampler.sample(panes)
        projects = {pid_: (self._project(c), self._branch(c)) for pid_, c in cwds.items()}
        return procs, projects

    # -- status --
    async def _capture_lines(self, pane_id: str) -> list[str] | None:
        async with self._cap_sem:
            try:
                return await cli.capture_screen_lines(pane_id, server=self.server)
            except cli.TmuxError:
                return None

    def classify_pane(self, pane_id: str) -> None:
        p = self.panes.get(pane_id)
        if p is None:
            return
        lo = self.last_output.get(pane_id)
        since = None if lo is None else max(0.0, time.time() - lo)
        proc = {"dead": True} if p["dead"] else p.get("proc")
        try:
            status, detail = classify(p["kind"], self._screen.get(pane_id, []), since, proc)
        except Exception:
            log.exception("classify failed for %s", pane_id)
            status, detail = "unknown", None
        self._classified_at[pane_id] = time.monotonic()
        self._update_pane(pane_id, status=status, status_detail=detail,
                          last_output=self.last_output.get(pane_id))

    async def status_once(self) -> None:
        now = time.monotonic()
        polling = self.control_state != "ok"
        to_capture = []
        for pid_, p in self.panes.items():
            if p["dead"]:
                continue
            if self._fg_seq.get(pid_) != self._out_seq[pid_]:
                # output since the last check: did the foreground change (a command ended or
                # started)? One /proc stat read; a change triggers a sample right away
                # instead of waiting for the 2-s sampler.
                self._fg_seq[pid_] = self._out_seq[pid_]
                st = read_stat(p["pane_pid"]) if p["pane_pid"] > 0 else None
                tpgid = st["tpgid"] if st else None
                if tpgid and tpgid > 0 and tpgid != (p.get("proc") or {}).get("pid"):
                    self._sample_kick.set()
            if polling:
                due = now - self._cap_at.get(pid_, 0) >= self.POLL_CAPTURE_EVERY
            elif p.get("kind") not in AGENTS:
                # shell/other are classified from proc + output recency only (status.py),
                # so their screens are never captured while control mode is up
                due = False
            else:
                due = (self._cap_seq.get(pid_) != self._out_seq[pid_]
                       and now - self._cap_at.get(pid_, 0) >= self.STATUS_TICK * 0.9)
                if due and pid_ in self._noop_crc and self._out_crc.get(pid_) == self._noop_crc[pid_]:
                    # byte-identical to a redraw that did not change the screen (agy re-sends
                    # the same 22 bytes every ~2 s while idle): no capture needed
                    self._out_crc.pop(pid_, None)
                    self._cap_seq[pid_] = self._out_seq[pid_]
                    due = False
            if due:
                to_capture.append(pid_)
        if to_capture:
            seqs = {p: self._out_seq[p] for p in to_capture}
            crcs = {p: self._out_crc.pop(p, None) for p in to_capture}
            results = await asyncio.gather(*(self._capture_lines(p) for p in to_capture))
            subs = self.hub.subscribed_panes() if self.hub else set()
            for pid_, lines in zip(to_capture, results):
                self._cap_at[pid_] = now
                self._cap_seq[pid_] = seqs[pid_]
                if lines is None:
                    continue
                prev = self._screen.get(pid_)
                self._screen[pid_] = lines
                if not polling and crcs[pid_] is not None:
                    if prev is not None and prev == lines:
                        self._noop_crc[pid_] = crcs[pid_]
                    else:
                        self._noop_crc.pop(pid_, None)
                if prev is not None and prev != lines:
                    if polling:
                        self.last_output[pid_] = time.time()   # screen changed = output (D18 fallback)
                        if pid_ in subs and self.hub:
                            self.hub.request_reset(pid_)
                    else:
                        # agent: the %output that led to this capture changed the screen
                        self.last_output[pid_] = self._raw_output_at.get(pid_, time.time())
                self.classify_pane(pid_)
        for pid_ in list(self.panes):
            if now - self._classified_at.get(pid_, 0) >= self.CLASSIFY_ALL_EVERY:
                self.classify_pane(pid_)

    # -- loops --
    async def _structure_loop(self) -> None:
        while True:
            if await wait_event(self._struct_evt, self.STRUCT_EVERY):
                gap = self.STRUCT_MIN_GAP - (time.monotonic() - self.refreshed_at)
                await asyncio.sleep(max(self.DEBOUNCE, gap))
            self._struct_evt.clear()
            try:
                await self.refresh()
            except Exception as e:
                log.warning("refresh failed: %s", e)

    async def _sample_loop(self) -> None:
        """sample_once every SAMPLE_EVERY, or sooner when status_once saw a new foreground."""
        while True:   # run() already sampled once
            self._sample_kick.clear()
            if await wait_event(self._sample_kick, self.SAMPLE_EVERY):
                await asyncio.sleep(0.05)   # let the new process start/exit settle
            try:
                await self.sample_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("sampler failed")

    async def _every(self, period: float, fn: Callable[[], Any], name: str) -> None:
        while True:
            t0 = time.monotonic()
            try:
                await fn()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("%s failed", name)
            await asyncio.sleep(max(0.05, period - (time.monotonic() - t0)))

    async def run(self) -> None:
        try:
            await self.refresh()
            await self.sample_once()   # the first snapshot already carries proc/kind
        except Exception as e:
            log.warning("initial refresh failed: %s", e)
        finally:
            self.ready.set()
        await asyncio.gather(
            self.control.run(),
            self._structure_loop(),
            self._sample_loop(),
            self._every(self.STATUS_TICK, self.status_once, "status"),
        )
