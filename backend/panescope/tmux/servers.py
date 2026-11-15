"""The tmux servers of this user: discovery and the version check (P12, P22).

Discovery lists tmux's socket folder (``$TMUX_TMPDIR`` or ``/tmp``, then ``tmux-<uid>/``, as tmux itself does)
and keeps a socket only when it is a socket owned by this user, has a listener, and its name matches
``[A-Za-z0-9._-]{1,64}``; anything else is skipped silently and nothing is ever deleted there.

The version check reads the binary of the server's own process without talking to the server: the kernel's
socket table (netlink sock_diag) names, for each listening socket, the file it was bound to; the listener whose
bound file is the socket file now at the path (same device and inode, so a rename or a hard link cannot pass one
server off as another) gives the socket's inode, the process holding ``socket:[inode]`` is the server, and
``/proc/<pid>/exe -V`` prints its version. Older than 3.8, unreadable, a deleted binary, more than one binary
holding the socket, a binary whose name lacks ``tmux`` (it is not run), or any output that is not
``tmux <major>.<minor>…``: the server is not watchable and no
tmux command of any kind may be sent to it (``gate``). tmux 3.2a–3.6a segfault when a control client attaches
mid-handshake (the 2026-11-07 crash), so this fails closed: a socket table that cannot be read refuses every server.

A cache keyed by (socket path, socket inode, pid, binary dev/inode) only shortens the lookup for an unchanged
listener: every check re-reads the socket table and the file at the path, and re-verifies that the same process
still holds the same socket and runs the same binary.
"""
from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import socket
import stat
import struct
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

class ListenersUnavailable(OSError):
    """The kernel's socket table (netlink sock_diag) cannot be read or its answer is unclear."""


_NETLINK_SOCK_DIAG = 4
_SOCK_DIAG_BY_FAMILY = 20
_NLM_F_REQUEST, _NLM_F_DUMP = 0x1, 0x300
_NLMSG_ERROR, _NLMSG_DONE = 2, 3
_TCP_LISTEN = 10
_UDIAG_SHOW_VFS = 0x2
_UNIX_DIAG_VFS = 1
_NLHDR = struct.Struct("=IHHII")
_DIAG_REQ = struct.Struct("=BBHIIIII")
_DIAG_MSG = struct.Struct("=BBBBIII")
_DIAG_TIMEOUT = 2.0


def _kdev(st_dev: int) -> int:
    """A file's st_dev in the kernel's own encoding (major << 20 | minor), as sock_diag reports it."""
    return (os.major(st_dev) << 20) | os.minor(st_dev)


def listener_files() -> dict[tuple[int, int], list[int]]:
    """(kernel dev, inode & 0xffffffff) of the socket file a listener was bound to -> the listeners' socket inodes.

    One netlink sock_diag dump (``UDIAG_SHOW_VFS``) of the listening Unix stream sockets: it asks the kernel only and
    sends nothing to any server. A rename or a hard link moves the file, not the listener, so the match is by the
    file now at the path, never by the path string. Only datagrams from the kernel (netlink port id 0) are read; one
    from any other sender is skipped. Raises ``ListenersUnavailable`` when it cannot be read."""
    out: dict[tuple[int, int], list[int]] = {}
    try:
        with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_SOCK_DIAG) as s:
            s.settimeout(_DIAG_TIMEOUT)
            req = _DIAG_REQ.pack(socket.AF_UNIX, 0, 0, 1 << _TCP_LISTEN, 0, _UDIAG_SHOW_VFS, 0xFFFFFFFF, 0xFFFFFFFF)
            s.sendto(_NLHDR.pack(_NLHDR.size + len(req), _SOCK_DIAG_BY_FAMILY, _NLM_F_REQUEST | _NLM_F_DUMP, 1, 0)
                     + req, (0, 0))
            while True:
                data, sender = s.recvfrom(1 << 17)
                if not data:
                    raise ListenersUnavailable("sock_diag closed")
                if not isinstance(sender, tuple) or not sender or sender[0] != 0:
                    continue   # only the kernel (port id 0) answers a sock_diag dump; anything else is ignored
                off = 0
                while off < len(data):
                    if off + _NLHDR.size > len(data):
                        raise ListenersUnavailable("sock_diag: short header")
                    ln, typ, _flags, seq, _pid = _NLHDR.unpack_from(data, off)
                    if ln < _NLHDR.size or off + ln > len(data):
                        raise ListenersUnavailable("sock_diag: bad length")
                    if seq != 1:
                        raise ListenersUnavailable("sock_diag: unexpected message")
                    if typ == _NLMSG_DONE:
                        return out
                    if typ == _NLMSG_ERROR:
                        raise ListenersUnavailable("sock_diag: error")
                    if typ != _SOCK_DIAG_BY_FAMILY or ln < _NLHDR.size + _DIAG_MSG.size:
                        raise ListenersUnavailable("sock_diag: unexpected message")
                    fam, typ_, state, _pad, ino, _c0, _c1 = _DIAG_MSG.unpack_from(data, off + _NLHDR.size)
                    a, end = off + _NLHDR.size + _DIAG_MSG.size, off + ln
                    vfs = None
                    while a + 4 <= end:
                        alen, atype = struct.unpack_from("=HH", data, a)
                        if alen < 4 or a + alen > end:
                            raise ListenersUnavailable("sock_diag: bad attribute")
                        if atype == _UNIX_DIAG_VFS and alen >= 12:
                            vino, vdev = struct.unpack_from("=II", data, a + 4)
                            vfs = (vdev, vino)
                        a += (alen + 3) & ~3
                    if fam == socket.AF_UNIX and typ_ == socket.SOCK_STREAM and state == _TCP_LISTEN \
                            and vfs is not None:
                        out.setdefault(vfs, []).append(ino)
                    off += (ln + 3) & ~3
    except ListenersUnavailable:
        raise
    except (OSError, struct.error, ValueError) as e:
        raise ListenersUnavailable(str(e)) from e


def listening_inodes(paths: list[str], files: dict[tuple[int, int], list[int]] | None = None) -> dict[str, list[int]]:
    """Socket path -> inodes of the listening stream sockets whose bound file is the socket file now at that path.

    A path with no file, a file that is not a socket, or a socket file no listener is bound to (stale, or moved
    there from elsewhere after its listener went away) has none."""
    files = listener_files() if files is None else files
    out: dict[str, list[int]] = {}
    for p in paths:
        try:
            st = os.lstat(p)
        except OSError:
            out[p] = []
            continue
        if not stat.S_ISSOCK(st.st_mode):
            out[p] = []
            continue
        out[p] = list(files.get((_kdev(st.st_dev), st.st_ino & 0xFFFFFFFF), []))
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
        # argv[0] "tmux": tmux prints its own program name, so through the /proc link it would say "exe 3.2a"
        r = subprocess.run(["tmux", "-V"], executable=exe_link, capture_output=True, text=True,
                           timeout=VERSION_TIMEOUT, stdin=subprocess.DEVNULL, env=cli.child_env())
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
            listening = listening_inodes(paths)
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
