"""The tmux servers of this user: discovery and the version check (P12, P22).

Discovery lists tmux's socket folder (``$TMUX_TMPDIR`` or ``/tmp``, then ``tmux-<uid>/``, as tmux itself does)
and keeps a socket only when it is a socket owned by this user, has a listener, and its name matches
``[A-Za-z0-9._-]{1,64}``; anything else is skipped silently and nothing is ever deleted there.

The version check reads the binary of the server's own process without talking to the server: the listening
entry of the socket in ``/proc/net/unix`` gives the socket's inode, the process holding ``socket:[inode]`` is the
server, and ``/proc/<pid>/exe -V`` prints its version. Older than 3.8, unreadable, a deleted binary, more than one
binary holding the socket, a binary whose name lacks ``tmux`` (it is not run), or any output that is not
``tmux <major>.<minor>…``: the server is not watchable and no
tmux command of any kind may be sent to it (``gate``). tmux 3.2a–3.6a segfault when a control client attaches
mid-handshake (the 2026-11-07 crash), so this fails closed.

A cache keyed by (socket path, socket inode, pid, binary dev/inode) only shortens the lookup for an unchanged
listener: every check re-reads ``/proc/net/unix`` and re-verifies that the same process still holds the same
socket and runs the same binary.
"""
from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import stat
import subprocess
import threading
from dataclasses import dataclass

from .. import config
from . import cli

NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
MAX_SERVERS = 16
VERSION_TIMEOUT = 3.0
# "tmux 3.8", "tmux 3.2a", "tmux next-3.9", "tmux 3.5-rc": anything else (no "tmux ", "tmux master") is unclear
_VERSION_RE = re.compile(r"tmux (?:next-)?(\d+)\.(\d+)[0-9A-Za-z.+-]{0,16}")
_LISTENING = 0x10000   # __SO_ACCEPTCON in /proc/net/unix "Flags"
_SOCK_STREAM = "0001"


@dataclass(frozen=True)
class Verdict:
    ok: bool
    version: str | None      # what the binary printed, without "tmux " ("3.8", "3.2a")
    reason: str | None       # why not watchable, in plain words; None when ok
    pid: int | None = None   # the listener


@dataclass(frozen=True)
class ServerInfo:
    name: str
    path: str                # the socket, as found (never built from a request)
    default: bool
    running: bool            # has a listener
    watchable: bool
    version: str | None
    reason: str | None

    @property
    def ref(self) -> cli.Server | None:
        """What the tmux calls take: None for the default server (today's argv), else its socket."""
        return None if self.default else cli.Server(self.name, self.path)

    def api(self) -> dict:
        return {"name": self.name, "default": self.default, "running": self.running,
                "version": self.version, "watchable": self.watchable, "reason": self.reason}


# --- where the sockets are -------------------------------------------------------

def socket_dir(uid: int | None = None) -> str:
    """tmux's socket folder for this user: ``$TMUX_TMPDIR`` (else ``/tmp``) + ``tmux-<uid>``."""
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"
    return os.path.join(base, f"tmux-{os.getuid() if uid is None else uid}")


def default_name() -> str:
    return cli.TMUX_SOCKET or "default"


def default_path() -> str:
    return os.path.join(socket_dir(), default_name())


def hide_patterns() -> list[str]:
    return list(config.value("tmux.hide") or [])


def hidden(name: str, patterns: list[str] | None = None) -> bool:
    """A server not offered. The default server is never hidden."""
    if name == default_name():
        return False
    pats = hide_patterns() if patterns is None else patterns
    return any(fnmatch.fnmatchcase(name, p) for p in pats)


# --- the listener -----------------------------------------------------------------

def _variants(path: str) -> set[str]:
    d, n = os.path.split(path)
    try:
        return {path, os.path.join(os.path.realpath(d), n)}
    except OSError:
        return {path}


def listening_inodes(paths: list[str], proc_root: str = "/proc") -> dict[str, list[int]]:
    """Socket path -> inodes of the listening stream sockets bound to it (``/proc/net/unix``)."""
    want: dict[str, str] = {}
    for p in paths:
        for v in _variants(p):
            want[v] = p
    out: dict[str, list[int]] = {p: [] for p in paths}
    with open(os.path.join(proc_root, "net/unix")) as f:
        next(f, None)
        for line in f:
            parts = line.split(None, 7)
            if len(parts) < 8:
                continue
            p = want.get(parts[7].rstrip("\n"))
            if p is None:
                continue
            try:
                flags, inode = int(parts[3], 16), int(parts[6])
            except ValueError:
                continue
            if parts[4] == _SOCK_STREAM and parts[5] == "01" and flags & _LISTENING:
                out[p].append(inode)
    return out


def _owned_pids(proc_root: str, uid: int) -> list[int]:
    pids = []
    for e in os.listdir(proc_root):
        if e.isdigit():
            try:
                if os.stat(os.path.join(proc_root, e)).st_uid == uid:
                    pids.append(int(e))
            except OSError:
                pass
    return pids


def _holds(pid: int, links: set[str], proc_root: str) -> set[str]:
    d = os.path.join(proc_root, str(pid), "fd")
    found = set()
    try:
        fds = os.listdir(d)
    except OSError:
        return found
    for fd in fds:
        try:
            t = os.readlink(os.path.join(d, fd))
        except OSError:
            continue
        if t in links:
            found.add(t)
    return found


def holders(inodes: list[int], proc_root: str = "/proc", uid: int | None = None) -> dict[int, list[int]]:
    """Socket inode -> pids of this user's processes that hold it (one pass over /proc)."""
    uid = os.getuid() if uid is None else uid
    links = {f"socket:[{i}]": i for i in inodes}
    out: dict[int, list[int]] = {i: [] for i in inodes}
    if not links:
        return out
    for pid in _owned_pids(proc_root, uid):
        for t in _holds(pid, set(links), proc_root):
            out[links[t]].append(pid)
    return out


def _exe_id(pid: int, proc_root: str) -> tuple[int, int] | None:
    try:
        st = os.stat(os.path.join(proc_root, str(pid), "exe"))
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


# --- the check --------------------------------------------------------------------

def parse_version(out: str) -> tuple[str, tuple[int, int]] | None:
    """``tmux 3.2a`` -> ("3.2a", (3, 2)); None for anything else."""
    m = _VERSION_RE.fullmatch(out.strip())
    if not m:
        return None
    return out.strip().removeprefix("tmux ").strip(), (int(m.group(1)), int(m.group(2)))


def _no(reason: str, version: str | None = None, pid: int | None = None) -> Verdict:
    return Verdict(False, version, reason, pid)


def _run_version(pid: int, proc_root: str) -> Verdict:
    exe_link = os.path.join(proc_root, str(pid), "exe")
    try:
        exe = os.readlink(exe_link)
    except OSError:
        return _no("its tmux binary cannot be read — not watched", pid=pid)
    if exe.endswith(" (deleted)"):
        return _no("its tmux binary was deleted or replaced — not watched", pid=pid)
    if "tmux" not in os.path.basename(exe):
        # never run an unknown program's -V: a socket here held by something else is not a tmux server
        return _no("its listener is not tmux — not watched", pid=pid)
    before = _exe_id(pid, proc_root)
    try:
        r = subprocess.run([exe_link, "-V"], capture_output=True, text=True, timeout=VERSION_TIMEOUT,
                           stdin=subprocess.DEVNULL, env=cli.child_env())
        out = (r.stdout or r.stderr or "").strip()
    except (OSError, subprocess.SubprocessError):
        return _no("its tmux version cannot be read — not watched", pid=pid)
    if before is None or _exe_id(pid, proc_root) != before:
        return _no("its tmux binary changed while it was checked — not watched", pid=pid)
    pv = parse_version(out)
    if pv is None:
        return _no("its tmux version is unclear — not watched", pid=pid)
    version, v = pv
    if v < cli.MIN_VERSION:
        return _no(f"tmux {version} — not watched, it could crash", version, pid)
    return Verdict(True, version, None, pid)


class Probe:
    """The version check with its cache. Thread-safe: discovery and the gate call it from worker threads."""

    def __init__(self, proc_root: str = "/proc", uid: int | None = None) -> None:
        self.proc_root = proc_root
        self.uid = os.getuid() if uid is None else uid
        self._lock = threading.Lock()
        # socket path -> (socket inode, pid, exe dev/ino, verdict)
        self._known: dict[str, tuple[int, int, tuple[int, int], Verdict]] = {}

    def forget(self) -> None:
        with self._lock:
            self._known.clear()

    def check(self, path: str) -> Verdict:
        return self.check_many([path])[path]

    def check_many(self, paths: list[str]) -> dict[str, Verdict]:
        try:
            listening = listening_inodes(paths, self.proc_root)
        except OSError:
            return {p: _no("its listener cannot be read — not watched") for p in paths}
        out: dict[str, Verdict] = {}
        todo: dict[str, int] = {}
        for p in paths:
            inodes = listening[p]
            if not inodes:
                out[p] = _no("not running")
            elif len(inodes) > 1:
                out[p] = _no("more than one listener on its socket — not watched")
            else:
                v = self._cached(p, inodes[0])
                if v is not None:
                    out[p] = v
                else:
                    todo[p] = inodes[0]
        if todo:
            try:
                held = holders(list(todo.values()), self.proc_root, self.uid)
            except OSError:
                held = {}
            for p, inode in todo.items():
                out[p] = self._decide(p, inode, held.get(inode, []))
        return out

    def _cached(self, path: str, inode: int) -> Verdict | None:
        with self._lock:
            k = self._known.get(path)
        if k is None or k[0] != inode:
            return None
        _, pid, exe_id, verdict = k
        if not _holds(pid, {f"socket:[{inode}]"}, self.proc_root) or _exe_id(pid, self.proc_root) != exe_id:
            return None
        return verdict

    def _decide(self, path: str, inode: int, pids: list[int]) -> Verdict:
        if not pids:
            return _no("its listener cannot be found — not watched")
        exe_ids = {_exe_id(pid, self.proc_root) for pid in pids}
        if None in exe_ids or len(exe_ids) != 1:
            # a process between fork and exec holds the socket too and runs the same binary; anything else is unclear
            return _no("its listener is unclear — not watched")
        pid = min(pids)
        verdict = _run_version(pid, self.proc_root)
        exe_id = exe_ids.pop()
        if verdict.reason is None or verdict.version is not None:   # cache real answers, not read failures
            with self._lock:
                if len(self._known) > 256:
                    self._known.clear()
                self._known[path] = (inode, pid, exe_id, verdict)
        return verdict


PROBE = Probe()


# --- discovery --------------------------------------------------------------------

def _candidates(d: str, uid: int, patterns: list[str]) -> list[tuple[str, str]]:
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    out = []
    dflt = default_name()
    for n in names:
        if n == dflt or not NAME_RE.fullmatch(n) or hidden(n, patterns):
            continue
        p = os.path.join(d, n)
        try:
            st = os.lstat(p)
        except OSError:
            continue
        if stat.S_ISSOCK(st.st_mode) and st.st_uid == uid:
            out.append((n, p))
    return out


def discover(probe: Probe | None = None, *, uid: int | None = None,
             patterns: list[str] | None = None) -> list[ServerInfo]:
    """The default server first (always listed), then every other server found, by name; at most MAX_SERVERS.

    Sends nothing to any server. Blocking (reads /proc, runs ``<exe> -V``): call it from a thread."""
    probe = probe or PROBE
    uid = os.getuid() if uid is None else uid
    pats = hide_patterns() if patterns is None else patterns
    d = socket_dir()
    cands = _candidates(d, uid, pats)
    dpath = default_path()
    verdicts = probe.check_many([dpath] + [p for _, p in cands])
    dv = verdicts[dpath]
    st = cli.tmux_status()
    if dv.reason == "not running":
        # the panel may start it, with its own gated binary (cli.tmux_status)
        dinfo = ServerInfo(default_name(), dpath, True, False, bool(st["ok"]), st.get("version"),
                           None if st["ok"] else st.get("detail"))
    else:
        dinfo = ServerInfo(default_name(), dpath, True, True, dv.ok and bool(st["ok"]), dv.version,
                           dv.reason if not dv.ok else (None if st["ok"] else st.get("detail")))
    out = [dinfo]
    for n, p in cands:
        v = verdicts[p]
        if v.reason == "not running":
            continue   # a stale socket: not ours to delete, not listed
        out.append(ServerInfo(n, p, False, True, v.ok, v.version, v.reason))
        if len(out) >= MAX_SERVERS:
            break
    return out


async def gate(server: cli.Server | None, probe: Probe | None = None) -> str:
    """Before any tmux command to ``server`` (None = the default): raise ``cli.ServerRefused`` unless its listener
    runs tmux >= 3.8 (fails closed). Returns the version."""
    probe = probe or PROBE
    path = default_path() if server is None else server.socket
    if server is not None and hidden(server.name):
        raise cli.ServerRefused(server.name, "hidden")
    v = await asyncio.to_thread(probe.check, path)
    if not v.ok:
        raise cli.ServerRefused(server.name if server else default_name(), v.reason or "not watched")
    return v.version or ""
