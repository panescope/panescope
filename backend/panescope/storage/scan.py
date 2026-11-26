"""The storage scanner (D38, D40): ``python -m panescope.storage.scan --mount M --out FILE --scan-id N``.

Started by the scheduler as its own process (``nice -n 19 ionice -c 3``, own process
group). Single threaded: ``os.scandir`` + ``lstat`` only. It

* counts disk usage (``st_blocks × 512``, like ``du``), each directory's own blocks included;
* counts hard-linked non-directories once per scan (inode set only for ``st_nlink > 1``);
* never crosses ``st_dev`` and never descends into a mount point listed in
  ``/proc/self/mountinfo`` (bind mounts of the same device): those become ``mount`` nodes. A mount
  point from that table is recognised by its path before any ``stat``, so a drive mounted below the
  scanned one that does not answer is never touched (its node has no time stamp);
* never follows symlinks and never opens a file;
* reduces while walking (D40): a directory's subtree is folded into one node as soon
  as it is finished, so memory stays proportional to the kept tree;
* prints one JSON line to stdout every ``progress_every`` seconds
  (``{"t":"progress",...}``) and a final ``{"t":"done",...}`` line;
* writes the ``TreeFile`` as gzip JSON atomically (``FILE.tmp`` + rename).

Unreadable directories become ``denied`` nodes (``k: "x"``, size 0 = unknown).

**Partial scans** (drives that answer slowly or halt). The same reading, cut into parts that share
the scan database (``storage.sqlite``, tables ``PART_SCHEMA``):

* a *round* starts with one queued folder, the mount (``start_round``);
* ``--part --db DB --mount M --budget S`` is one short-lived process: it reads queued folders
  breadth first (level by level), each folder's entries and their ``lstat`` with no descent, and
  begins no new folder once ``S`` seconds have passed. A folder it has begun it reads to its end,
  writing every ``PART_FLUSH_ENTRIES`` entries (their names in ``part_seen``, so a part killed inside
  it loses little and the next part skips what was written), and prints a ``{"t":"progress",...}``
  line at least every ``PART_PROGRESS_EVERY`` seconds while it reads;
* a part takes the round's token when it starts (``part_rounds.parts``); a part whose token is no
  longer the round's (a newer part started, or the round was dropped) writes nothing more and ends
  as ``abandoned``. A part refuses (an error line, nothing written) when the mount is no longer the
  one the round began on: not a mount point any more although it was one, or another device or root
  inode (a plain folder, as in tests, is told apart by ``mounted`` = 0 and compared by device and inode);
* the folder a part is reading is ``part_rounds.reading`` (cleared when a part takes the token); a
  folder given up (``give_up``, kind ``g``) is not read again and becomes a leaf like a denied folder;
* ``--join --db DB --mount M --out FILE --scan-id N`` folds the round into the ordinary tree file
  from the database alone, replaying the one-pass walk (same reduction, hard links once in its order).
"""
from __future__ import annotations

import argparse
import gzip
import heapq
import json
import os
import re
import resource
import sqlite3
import stat as stat_mod
import sys
import time
from typing import Any, Callable, TextIO
from urllib.parse import quote

MIB = 1 << 20
MIN_DIR = 32 * MIB
MIN_FILE = 32 * MIB
KEEP_DEPTH = 2
MAX_DIRS = 300
MAX_FILES = 50
PROGRESS_EVERY = 2.0
DENIED_PATHS_MAX = 200
# The clock is read every this many entries of one listing. Small on purpose: on a drive that answers
# slowly (100 ms per entry) a large count would leave minutes between two progress lines, and the
# scheduler gives up a scan that reports nothing for 10 minutes.
CHECK_EVERY_ENTRIES = 64
# A part begins no new folder once it has read for this long; a folder it has begun it reads to its end
# (a folder listed again from its start by every part would barely move on a slow drive). Long enough
# that the start of the process and the database writes stay a small share of a part.
PART_BUDGET = 20.0
# While it reads, a part prints a progress line at least this often (checked at every entry, skipped
# ones included), so that silence, not the length of a part, tells a hung part from a slow folder.
PART_PROGRESS_EVERY = 2.0
# Entries one part keeps in memory before it writes them, also inside one folder: bounds the memory of a
# huge folder and what a part killed in the middle of one loses.
PART_FLUSH_ENTRIES = 5000
# The database's lock is held by the backend for a short housekeeping at most; a part waits this long.
PART_DB_WAIT = 30.0

PART_SCHEMA = """
CREATE TABLE IF NOT EXISTS part_rounds (id INTEGER PRIMARY KEY AUTOINCREMENT, mount TEXT NOT NULL UNIQUE,
  started INTEGER NOT NULL, params TEXT NOT NULL, dev INTEGER, ino INTEGER, mounted INTEGER, reading INTEGER,
  parts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS part_dirs (id INTEGER PRIMARY KEY AUTOINCREMENT, mount TEXT NOT NULL, parent INTEGER,
  idx INTEGER NOT NULL, depth INTEGER NOT NULL, name BLOB NOT NULL, path BLOB NOT NULL, size INTEGER,
  mtime INTEGER, state TEXT NOT NULL, files INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0,
  ftime INTEGER NOT NULL DEFAULT 0, sf_n INTEGER NOT NULL DEFAULT 0, sf_s INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0, next_idx INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS part_dirs_queue ON part_dirs(mount, state, depth, id);
CREATE INDEX IF NOT EXISTS part_dirs_parent ON part_dirs(parent, idx);
CREATE TABLE IF NOT EXISTS part_entries (dir INTEGER NOT NULL, idx INTEGER NOT NULL, kind TEXT NOT NULL,
  name BLOB NOT NULL, size INTEGER NOT NULL, mtime INTEGER NOT NULL, ino INTEGER,
  PRIMARY KEY (dir, idx)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS part_seen (dir INTEGER NOT NULL, name BLOB NOT NULL, PRIMARY KEY (dir, name))
  WITHOUT ROWID;
"""
# The part tables came after schema 1 without raising it (as drive_state did): a release that does not
# know them starts on the database and leaves them alone. Row ids are never reused (AUTOINCREMENT), so a
# part of a dropped round can never write into a later one. ``part_rounds.parts`` is also the token of
# the part that holds the round: each part takes the next number, and every write of a part checks that
# the round's number is still its own. ``dev``, ``ino`` and ``mounted`` (whether the mount was a mount
# point in the mount table) are those of the round's first part. ``part_dirs.state``: queued (also while being
# read), done, denied, gone (vanished before it was listed), gave_up. Names and paths are the raw bytes.
# ``part_entries`` holds the entries whose order matters to the walk (files kept for the big-file list,
# hard-linked files, mount and unreadable nodes); the other files of a folder are summed on its row.

_OCTAL = re.compile(r"\\([0-7]{3})")


def unescape_mountinfo(s: str) -> str:
    return _OCTAL.sub(lambda m: chr(int(m.group(1), 8)), s)


def mount_points(mountinfo: str = "/proc/self/mountinfo") -> set[str]:
    out: set[str] = set()
    try:
        with open(mountinfo, encoding="utf-8", errors="surrogateescape") as f:
            for line in f:
                parts = line.split(" ")
                if len(parts) > 4:
                    out.add(unescape_mountinfo(parts[4]))
    except OSError:
        pass
    return out


def nested_mounts(mount: str, points: set[str]) -> set[str]:
    """Mount points strictly below ``mount``."""
    base = mount.rstrip("/") + "/"
    return {p for p in points if p.startswith(base) and p != mount}


def safe_name(name: str) -> str:
    """Names that are not valid UTF-8 (surrogate escapes) are made printable for JSON."""
    try:
        name.encode("utf-8")
        return name
    except UnicodeEncodeError:
        return name.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def child_path(parent: str, name: str) -> str:
    return ("" if parent == "/" else parent) + "/" + name


class Params:
    __slots__ = ("min_dir", "min_file", "keep_depth", "max_dirs", "max_files")

    def __init__(self, min_dir: int = MIN_DIR, min_file: int = MIN_FILE, keep_depth: int = KEEP_DEPTH,
                 max_dirs: int = MAX_DIRS, max_files: int = MAX_FILES) -> None:
        self.min_dir, self.min_file, self.keep_depth = min_dir, min_file, keep_depth
        self.max_dirs, self.max_files = max_dirs, max_files

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__slots__}


class Stats:
    __slots__ = ("dirs", "files", "bytes", "denied", "errors", "nodes", "denied_paths", "path", "gave_up",
                 "gave_up_paths")

    def __init__(self) -> None:
        self.dirs = self.files = self.bytes = self.denied = self.errors = self.nodes = self.gave_up = 0
        self.denied_paths: list[str] = []
        self.gave_up_paths: list[str] = []
        self.path = ""


class _Frame:
    """One directory being walked. ``sub`` holds the pending subdirectories."""
    __slots__ = ("path", "name", "depth", "sub", "size", "files", "dirs", "mtime", "kids",
                 "big", "sf_n", "sf_s", "od_n", "od_s", "od_f")

    def __init__(self, path: str, name: str, depth: int, own_size: int, own_mtime: int) -> None:
        self.path, self.name, self.depth = path, name, depth
        self.sub: list[Any] = []
        self.size, self.files, self.dirs, self.mtime = own_size, 0, 0, own_mtime
        self.kids: list[dict] = []
        self.big: list[tuple[int, str, int]] = []      # min-heap of (size, name, mtime)
        self.sf_n = self.sf_s = 0
        self.od_n = self.od_s = self.od_f = 0


def _leaf(name: str, kind: str, size: int, mtime: int) -> dict:
    return {"n": safe_name(name), "k": kind, "s": size, "f": 1 if kind == "f" else 0, "d": 0, "t": mtime}


# --- one listing entry, and what the walk makes of it (shared by the walk and the join) -------------
# An entry is a tuple (kind, name, size, mtime, ino):
#   "d" a directory to descend into; "f" a file (ino set only when st_nlink > 1);
#   "m" a mount point from the mount table (never stat'ed); "M" a directory on another device;
#   "X" a directory whose stat failed; "E" a non-directory whose stat failed.

def _entry(e: Any, path: str, below: set[str], dev: int) -> tuple | None:
    """Classify one ``scandir`` entry; None when it vanished."""
    if below and child_path(path, e.name) in below:
        # A mount point from the mount table: known by its path, never stat'ed (a drive mounted there
        # that does not answer would hold the scan in the kernel).
        return ("m", e.name, 0, 0, None)
    try:
        is_dir = e.is_dir(follow_symlinks=False)
    except OSError:
        is_dir = False
    try:
        s = e.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        return ("X" if is_dir else "E", e.name, 0, 0, None)
    mt = int(s.st_mtime)
    if is_dir and stat_mod.S_ISDIR(s.st_mode):
        if s.st_dev != dev:
            return ("M", e.name, 0, mt, None)
        return ("d", e.name, s.st_blocks * 512, mt, None)
    return ("f", e.name, s.st_blocks * 512, mt, s.st_ino if s.st_nlink > 1 else None)


def _deny(st: Stats, path: str) -> None:
    st.denied += 1
    if len(st.denied_paths) < DENIED_PATHS_MAX:
        st.denied_paths.append(safe_name(path))


def _special(fr: _Frame, st: Stats, name: str, kind: str, mtime: int) -> None:
    fr.dirs += 1
    st.nodes += 1
    fr.kids.append(_leaf(name, kind, 0, mtime))


def _file(fr: _Frame, st: Stats, p: Params, seen: set[int], name: str, sz: int, mt: int, ino: int | None) -> None:
    if ino is not None:
        if ino in seen:
            return
        seen.add(ino)
    fr.files += 1
    fr.size += sz
    st.files += 1
    st.bytes += sz
    if mt > fr.mtime:
        fr.mtime = mt
    if sz >= p.min_file and p.max_files > 0:
        if len(fr.big) < p.max_files:
            heapq.heappush(fr.big, (sz, name, mt))
            return
        if sz > fr.big[0][0]:
            sz, _, _ = heapq.heapreplace(fr.big, (sz, name, mt))
    fr.sf_n += 1
    fr.sf_s += sz


def _apply(fr: _Frame, st: Stats, p: Params, seen: set[int], ev: tuple) -> None:
    """One entry that is not a subdirectory, as the one-pass walk counts it."""
    kind, name, size, mt, ino = ev
    if kind == "f":
        _file(fr, st, p, seen, name, size, mt, ino)
    elif kind == "m":
        _special(fr, st, name, "m", 0)
    elif kind == "M":
        _special(fr, st, name, "m", mt)
        if mt > fr.mtime:
            fr.mtime = mt
    elif kind == "X":
        st.errors += 1
        _deny(st, child_path(fr.path, name))
        _special(fr, st, name, "x", 0)
    elif kind == "E":
        st.errors += 1
        fr.files += 1
        st.files += 1
        fr.sf_n += 1


def _finish(fr: _Frame, p: Params, st: Stats) -> dict:
    kids = fr.kids
    normal = [k for k in kids if k["k"] == "d"]
    if len(normal) > p.max_dirs:
        normal.sort(key=lambda k: k["s"], reverse=True)
        for k in normal[p.max_dirs:]:
            fr.od_n += 1
            fr.od_s += k["s"]
            fr.od_f += k["f"]
            st.nodes -= _count(k)
        keep = set(map(id, normal[:p.max_dirs]))
        kids = [k for k in kids if k["k"] != "d" or id(k) in keep]
    for sz, name, mt in fr.big:
        kids.append(_leaf(name, "f", sz, mt))
        st.nodes += 1
    node: dict = {"n": safe_name(fr.name), "k": "d", "s": fr.size, "f": fr.files, "d": fr.dirs, "t": fr.mtime}
    if kids:
        kids.sort(key=lambda k: k["s"], reverse=True)
        node["c"] = kids
    if fr.od_n:
        node["od"] = [fr.od_n, fr.od_s, fr.od_f]
    if fr.sf_n:
        node["sf"] = [fr.sf_n, fr.sf_s]
    return node


def _add(parent: _Frame, node: dict, depth: int, p: Params, st: Stats) -> None:
    parent.size += node["s"]
    parent.files += node["f"]
    parent.dirs += node["d"] + 1
    if node["t"] > parent.mtime:
        parent.mtime = node["t"]
    if node["k"] != "d" or node["s"] >= p.min_dir or depth <= p.keep_depth:
        parent.kids.append(node)
    else:
        parent.od_n += 1
        parent.od_s += node["s"]
        parent.od_f += node["f"]
        st.nodes -= _count(node)


def _reduce(mount: str, first: _Frame | dict | None, open_child: Callable[[_Frame, Any], tuple],
            p: Params, st: Stats, after_child: Callable[[str], None] | None = None) -> dict:
    """The depth-first fold of the walk: ``open_child(frame, item)`` → ``(frame | leaf | None, path)``
    for each item of ``frame.sub``, popped from its end."""
    st.nodes += 1
    if not isinstance(first, _Frame):
        return first or _leaf(mount, "x", 0, 0)
    stack = [first]
    root: dict | None = None
    while stack:
        top = stack[-1]
        if top.sub:
            child, path = open_child(top, top.sub.pop())
            if child is None:
                continue
            st.nodes += 1
            if isinstance(child, _Frame):
                stack.append(child)
            else:
                _add(top, child, top.depth + 1, p, st)
            if after_child is not None:
                after_child(path)
            continue
        stack.pop()
        node = _finish(top, p, st)
        if stack:
            _add(stack[-1], node, top.depth, p, st)
        else:
            root = node
    assert root is not None
    root["n"] = mount
    return root


def walk(mount: str, *, params: Params | None = None, mounts_below: set[str] | None = None,
         progress: Callable[[Stats], None] | None = None, progress_every: float = PROGRESS_EVERY,
         clock: Callable[[], float] = time.monotonic, stats: Stats | None = None) -> tuple[dict, Stats]:
    """Walk ``mount`` and return ``(root FileNode, stats)``."""
    p = params or Params()
    st = stats or Stats()
    below = nested_mounts(mount, mount_points()) if mounts_below is None else mounts_below
    seen: set[int] = set()
    root_st = os.lstat(mount)
    dev = root_st.st_dev
    last = clock()
    counter = 0

    def tick(path: str) -> None:
        nonlocal last
        now = clock()
        if progress is not None and now - last >= progress_every:
            last = now
            st.path = path
            progress(st)

    def open_dir(path: str, name: str, depth: int, size: int, mtime: int) -> _Frame | dict | None:
        """List one directory: files are counted now, subdirectories queued in ``sub``.
        Returns the frame, a denied node, or None when the directory vanished."""
        nonlocal counter
        st.dirs += 1
        st.bytes += size
        fr = _Frame(path, name, depth, size, mtime)
        try:
            it = os.scandir(path)
        except FileNotFoundError:
            return None
        except OSError:
            _deny(st, path)
            return _leaf(name, "x", 0, mtime)
        with it:
            while True:
                try:
                    e = next(it)
                except StopIteration:
                    break
                except OSError:          # I/O error in the middle of a listing
                    st.errors += 1
                    break
                counter += 1
                if counter >= CHECK_EVERY_ENTRIES:
                    counter = 0
                    tick(path)
                ev = _entry(e, path, below, dev)
                if ev is None:
                    continue
                if ev[0] == "d":
                    fr.sub.append(ev[1:4])
                else:
                    _apply(fr, st, p, seen, ev)
        return fr

    def open_child(top: _Frame, item: tuple) -> tuple:
        name, size, mt = item
        path = child_path(top.path, name)
        return open_dir(path, name, top.depth + 1, size, mt), path

    first = open_dir(mount, mount, 0, root_st.st_blocks * 512, int(root_st.st_mtime))
    return _reduce(mount, first, open_child, p, st, tick), st


def _count(node: dict) -> int:
    n = 1
    stack = list(node.get("c", ()))
    while stack:
        k = stack.pop()
        n += 1
        stack.extend(k.get("c", ()))
    return n


def count_nodes(node: dict) -> int:
    return _count(node)


def write_tree(path: str, mount: str, scan_id: int, root: dict, denied_paths: list[str],
               gave_up_paths: list[str] | None = None) -> int:
    """Atomic gzip JSON write (temp + rename). Returns the file size."""
    tmp = path + ".tmp"
    doc: dict = {"v": 1, "mount": mount, "scan_id": scan_id, "root": root, "denied_paths": denied_paths}
    if gave_up_paths is not None:
        doc["gave_up_paths"] = gave_up_paths
    data = json.dumps(doc, separators=(",", ":")).encode()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    try:
        with open(tmp, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", compresslevel=6, mtime=0) as gz:
            gz.write(data)
            gz.flush()
        with open(tmp, "rb") as raw:
            os.fsync(raw.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return os.path.getsize(path)


def peak_rss_kb() -> int:
    """VmHWM of this process image (``ru_maxrss`` would carry over the forking backend's RSS)."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def _emit(out: TextIO, obj: dict) -> None:
    out.write(json.dumps(obj, separators=(",", ":")) + "\n")
    out.flush()


def _done_line(scan_id: int, root: dict, st: Stats, t0: float, out_path: str, size: int) -> dict:
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return {"t": "done", "scan_id": scan_id, "scanned": root["s"], "files": root["f"], "dirs": root["d"],
            "denied": st.denied, "errors": st.errors, "nodes": count_nodes(root),
            "wall_s": round(time.monotonic() - t0, 3), "cpu_s": round(ru.ru_utime + ru.ru_stime, 3),
            "maxrss_kb": peak_rss_kb(), "out": out_path, "out_bytes": size}


def run(mount: str, out_path: str, scan_id: int, *, params: Params | None = None,
        progress_every: float = PROGRESS_EVERY, stdout: TextIO | None = None,
        mounts_below: set[str] | None = None) -> dict:
    out = stdout or sys.stdout
    t0 = time.monotonic()

    def progress(s: Stats) -> None:
        _emit(out, {"t": "progress", "dirs": s.dirs, "files": s.files, "bytes": s.bytes,
                    "path": safe_name(s.path)})

    root, st = walk(mount, params=params, progress=progress, progress_every=progress_every,
                    mounts_below=mounts_below)
    size = write_tree(out_path, mount, scan_id, root, st.denied_paths)
    done = _done_line(scan_id, root, st, t0, out_path, size)
    _emit(out, done)
    return done


# --- partial scans: the round's state in the scan database ------------------------------------------

class PartError(Exception):
    """A part or a join that cannot run: no round, a round not finished, a database that is missing."""


class MountChanged(PartError):
    """The mount is not the one the round began on (unmounted, or another drive mounted there)."""


class _Abandoned(Exception):
    """The part no longer holds the round (a newer part took it, or the round was dropped), or the
    folder being written is no longer queued (given up)."""


class _Tx:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, et, ev, tb) -> None:
        self.conn.execute("COMMIT" if et is None else "ROLLBACK")


def part_db(db_path: str) -> sqlite3.Connection:
    """A connection to an existing scan database (never creates one)."""
    if not os.path.isfile(db_path):
        raise PartError(f"no scan database at {db_path}")
    conn = sqlite3.connect(f"file:{quote(os.path.abspath(db_path))}?mode=rw", uri=True, isolation_level=None,
                           timeout=PART_DB_WAIT)
    conn.execute(f"PRAGMA busy_timeout={int(PART_DB_WAIT * 1000)}")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def start_round(conn: sqlite3.Connection, mount: str, params: Params | None = None,
                now: int | None = None) -> bool:
    """A new round: the mount is the one queued folder. False when the mount has a round already."""
    p = params or Params()
    with _Tx(conn) as c:
        if c.execute("SELECT 1 FROM part_rounds WHERE mount=?", (mount,)).fetchone():
            return False
        c.execute("INSERT INTO part_rounds(mount, started, params) VALUES (?,?,?)",
                  (mount, int(time.time() if now is None else now), json.dumps(p.as_dict())))
        raw = os.fsencode(mount)
        c.execute("INSERT INTO part_dirs(mount, parent, idx, depth, name, path, state) "
                  "VALUES (?, NULL, 0, 0, ?, ?, 'queued')", (mount, raw, raw))
    return True


def round_info(conn: sqlite3.Connection, mount: str) -> dict | None:
    """The round's progress: ``level`` (the depth being read, 0 = the mount), folders ``read``,
    ``left``, ``denied``, ``gave_up``, the folder being ``reading``, ``done`` when nothing is left."""
    r = conn.execute("SELECT started, parts, reading, id FROM part_rounds WHERE mount=?", (mount,)).fetchone()
    if r is None:
        return None
    counts = dict(conn.execute("SELECT state, COUNT(*) FROM part_dirs WHERE mount=? GROUP BY state", (mount,))
                  .fetchall())
    lvl = conn.execute("SELECT MIN(depth) FROM part_dirs WHERE mount=? AND state='queued'", (mount,)).fetchone()[0]
    left = counts.get("queued", 0)
    return {"mount": mount, "round": r[3], "started": r[0], "parts": r[1], "level": lvl, "left": left,
            "read": counts.get("done", 0), "denied": counts.get("denied", 0), "gave_up": counts.get("gave_up", 0),
            "gone": counts.get("gone", 0), "reading": _reading_path(conn, mount, r[2]), "done": left == 0}


def _reading_path(conn: sqlite3.Connection, mount: str, dir_id: int | None) -> str | None:
    if dir_id is None:
        return None
    r = conn.execute("SELECT path FROM part_dirs WHERE id=? AND mount=? AND state='queued'",
                     (dir_id, mount)).fetchone()
    return os.fsdecode(r[0]) if r else None


def reading(conn: sqlite3.Connection, mount: str) -> str | None:
    """The folder the last part was reading when it died; None when it ended by itself."""
    r = conn.execute("SELECT reading FROM part_rounds WHERE mount=?", (mount,)).fetchone()
    return _reading_path(conn, mount, r[0]) if r else None


def _discard(c: sqlite3.Connection, dir_id: int) -> None:
    """What was read of a folder, and every folder found in it."""
    stack = [dir_id]
    while stack:
        d = stack.pop()
        c.execute("DELETE FROM part_entries WHERE dir=?", (d,))
        c.execute("DELETE FROM part_seen WHERE dir=?", (d,))
        kids = [k for (k,) in c.execute("SELECT id FROM part_dirs WHERE parent=?", (d,))]
        stack.extend(kids)
        if d != dir_id:
            c.execute("DELETE FROM part_dirs WHERE id=?", (d,))


def give_up(conn: sqlite3.Connection, mount: str, path: str | None = None) -> str | None:
    """Mark a queued folder ``gave_up`` (default: the one being read) and drop what was read of it.
    Returns its path, or None when there is no such folder."""
    with _Tx(conn) as c:
        if path is None:
            r = c.execute("SELECT d.id, d.path FROM part_rounds r JOIN part_dirs d ON d.id = r.reading "
                          "WHERE r.mount=? AND d.state='queued'", (mount,)).fetchone()
        else:
            r = c.execute("SELECT id, path FROM part_dirs WHERE mount=? AND path=? AND state='queued'",
                          (mount, os.fsencode(path))).fetchone()
        if r is None:
            return None
        _discard(c, r[0])
        c.execute("UPDATE part_dirs SET state='gave_up', files=0, bytes=0, ftime=0, sf_n=0, sf_s=0, errors=0 "
                  "WHERE id=?", (r[0],))
        c.execute("UPDATE part_rounds SET reading=NULL WHERE mount=? AND reading=?", (mount, r[0]))
        return os.fsdecode(r[1])


def drop_round(conn: sqlite3.Connection, mount: str) -> None:
    """Delete the round and every row of it (after the join, or to give the round up)."""
    with _Tx(conn) as c:
        sub = "SELECT id FROM part_dirs WHERE mount=?"
        c.execute(f"DELETE FROM part_entries WHERE dir IN ({sub})", (mount,))
        c.execute(f"DELETE FROM part_seen WHERE dir IN ({sub})", (mount,))
        c.execute("DELETE FROM part_dirs WHERE mount=?", (mount,))
        c.execute("DELETE FROM part_rounds WHERE mount=?", (mount,))


class _Buf:
    """What one part read of one folder since it last wrote."""
    __slots__ = ("idx", "files", "bytes", "ftime", "sf_n", "sf_s", "errors", "entries", "dirs", "names")

    def __init__(self, idx: int) -> None:
        self.idx = idx
        self.reset()

    def reset(self) -> None:
        self.files = self.bytes = self.ftime = self.sf_n = self.sf_s = self.errors = 0
        self.entries: list[tuple] = []
        self.dirs: list[tuple] = []
        self.names: list[bytes] = []

    def add(self, ev: tuple, path: str, p: Params) -> None:
        kind, name, size, mt, ino = ev
        i = self.idx
        self.idx += 1
        raw = os.fsencode(name)
        self.names.append(raw)
        if kind == "d":
            self.dirs.append((i, raw, os.fsencode(child_path(path, name)), size, mt))
        elif kind == "E":
            self.files += 1
            self.sf_n += 1
            self.errors += 1
        elif kind == "f" and ino is None and not (size >= p.min_file and p.max_files > 0):
            # order does not matter for a small file that is not hard-linked: summed on the row
            self.files += 1
            self.bytes += size
            self.sf_n += 1
            self.sf_s += size
            if mt > self.ftime:
                self.ftime = mt
        else:
            self.entries.append((i, kind, raw, size, mt, ino))


def _held(c: sqlite3.Connection, tok: tuple[int, int, str]) -> None:
    """Inside a write: the part's token must still be the round's, else nothing more is written."""
    rid, n, mount = tok
    if not c.execute("SELECT 1 FROM part_rounds WHERE id=? AND mount=? AND parts=?", (rid, mount, n)).fetchone():
        raise _Abandoned(rid)


def _write(conn: sqlite3.Connection, tok: tuple[int, int, str], row: tuple, buf: _Buf, state: str) -> None:
    did, mount, depth = row[0], row[1], row[3]
    with _Tx(conn) as c:
        _held(c, tok)
        cur = c.execute("UPDATE part_dirs SET files=files+?, bytes=bytes+?, ftime=MAX(ftime, ?), sf_n=sf_n+?, "
                        "sf_s=sf_s+?, errors=errors+?, next_idx=?, state=? WHERE id=? AND mount=? AND state='queued'",
                        (buf.files, buf.bytes, buf.ftime, buf.sf_n, buf.sf_s, buf.errors, buf.idx, state, did, mount))
        if cur.rowcount != 1:
            raise _Abandoned(did)
        if state in ("gone", "denied"):
            # a folder begun by an earlier part that cannot be listed now: as in one pass, nothing of it
            _discard(c, did)
            c.execute("UPDATE part_dirs SET files=0, bytes=0, ftime=0, sf_n=0, sf_s=0, errors=0 WHERE id=?",
                      (did,))
            return
        c.executemany("INSERT INTO part_entries(dir, idx, kind, name, size, mtime, ino) VALUES (?,?,?,?,?,?,?)",
                      [(did, *e) for e in buf.entries])
        c.executemany("INSERT INTO part_dirs(mount, parent, idx, depth, name, path, size, mtime, state) "
                      "VALUES (?,?,?,?,?,?,?,?,'queued')",
                      [(mount, did, i, depth + 1, n, pth, s, m) for i, n, pth, s, m in buf.dirs])
        if state == "queued":
            c.executemany("INSERT OR IGNORE INTO part_seen(dir, name) VALUES (?,?)", [(did, n) for n in buf.names])
        else:
            c.execute("DELETE FROM part_seen WHERE dir=?", (did,))
    buf.reset()


def _read_folder(conn: sqlite3.Connection, tok: tuple[int, int, str], row: tuple, p: Params, below: set[str],
                 dev: int, tick: Callable[[str, int, int], None]) -> int:
    """Read one queued folder to its end, writing every ``PART_FLUSH_ENTRIES`` entries; ``tick(path,
    read, skipped)`` at every entry. Returns the entries read."""
    did, _, raw_path, _, next_idx = row
    path = os.fsdecode(raw_path)
    skip = ({os.fsdecode(n) for (n,) in conn.execute("SELECT name FROM part_seen WHERE dir=?", (did,))}
            if next_idx else set())
    buf = _Buf(next_idx)
    tick(path, 0, 0)
    try:
        it = os.scandir(path)
    except FileNotFoundError:
        _write(conn, tok, row, buf, "gone")
        return 0
    except OSError:
        _write(conn, tok, row, buf, "denied")
        return 0
    new = skipped = 0
    with it:
        while True:
            try:
                e = next(it)
            except StopIteration:
                break
            except OSError:              # I/O error in the middle of a listing, as in one pass
                buf.errors += 1
                break
            if skip and e.name in skip:
                skipped += 1
                tick(path, new, skipped)
                continue
            ev = _entry(e, path, below, dev)
            tick(path, new, skipped)
            if ev is None:
                continue
            buf.add(ev, path, p)
            new += 1
            if len(buf.names) >= PART_FLUSH_ENTRIES:
                _write(conn, tok, row, buf, "queued")
    _write(conn, tok, row, buf, "done")
    return new


def _take(conn: sqlite3.Connection, mount: str, root_st: os.stat_result, is_mount: bool) -> tuple[tuple, Params]:
    """Take the round's token; refuse (nothing written) when the mount is not the round's."""
    with _Tx(conn) as c:
        r = c.execute("SELECT id, parts, params, dev, ino, mounted FROM part_rounds WHERE mount=?",
                      (mount,)).fetchone()
        if r is None:
            raise PartError(f"no round for {mount}")
        rid, n, params, dev, ino, mounted = r
        if dev is None:
            c.execute("UPDATE part_rounds SET dev=?, ino=?, mounted=? WHERE id=?",
                      (root_st.st_dev, root_st.st_ino, int(is_mount), rid))
        elif (mounted and not is_mount) or (dev, ino) != (root_st.st_dev, root_st.st_ino):
            raise MountChanged(f"{mount} is not the drive its round began on"
                               + (" (not a mount point now)" if mounted and not is_mount else ""))
        # a folder an earlier part was reading when it died is not this part's to answer for
        c.execute("UPDATE part_rounds SET parts=?, reading=NULL WHERE id=?", (n + 1, rid))
        c.execute("UPDATE part_dirs SET size=?, mtime=? WHERE mount=? AND parent IS NULL AND size IS NULL",
                  (root_st.st_blocks * 512, int(root_st.st_mtime), mount))
    return (rid, n + 1, mount), Params(**json.loads(params))


def run_part(db_path: str, mount: str, *, budget: float = PART_BUDGET, stdout: TextIO | None = None,
             clock: Callable[[], float] = time.monotonic, mounts_below: set[str] | None = None,
             mount_table: set[str] | None = None) -> dict:
    """One part: read queued folders, breadth first, and begin none once ``budget`` seconds have passed
    (the first folder is always begun, a begun folder is read to its end). Prints progress lines and
    returns (and prints) ``{"t": "part", ...}``. ``mount_table``: the mount points (default: read)."""
    out = stdout or sys.stdout
    t0 = clock()
    deadline = t0 + budget
    conn = part_db(db_path)
    folders = entries = 0
    last_line = t0

    def tick(path: str, read: int, skipped: int) -> None:
        nonlocal last_line
        now = clock()
        if now - last_line >= PART_PROGRESS_EVERY:
            last_line = now
            _emit(out, {"t": "progress", "path": safe_name(path), "read": read, "skipped": skipped,
                        "folders": folders, "entries": entries + read})

    try:
        points = mount_points() if mount_table is None else mount_table
        below = nested_mounts(mount, points) if mounts_below is None else mounts_below
        root_st = os.lstat(mount)        # the device of this mounting (a drive mounted again gets a new one)
        tok, p = _take(conn, mount, root_st, os.path.normpath(mount) in points)
        rid, n = tok[0], tok[1]
        last: int | None = None
        abandoned = False
        try:
            while True:
                row = conn.execute("SELECT id, mount, path, depth, next_idx FROM part_dirs WHERE mount=? AND "
                                   "state='queued' ORDER BY depth, id LIMIT 1", (mount,)).fetchone()
                if row is None or (last is not None and clock() >= deadline):
                    break
                last = row[0]
                cur = conn.execute("UPDATE part_rounds SET reading=? WHERE id=? AND parts=?", (last, rid, n))
                if cur.rowcount != 1:
                    raise _Abandoned(rid)
                entries += _read_folder(conn, tok, row, p, below, root_st.st_dev, tick)
                folders += 1
        except _Abandoned:
            abandoned = True
        if last is not None:
            conn.execute("UPDATE part_rounds SET reading=NULL WHERE id=? AND parts=? AND reading=?", (rid, n, last))
        info = round_info(conn, mount)
        if info is not None and info["round"] != rid:
            info = None
    finally:
        conn.close()
    res = {"t": "part", "mount": mount, "folders": folders, "entries": entries,
           "left": info["left"] if info else 0, "level": info["level"] if info else None,
           "done": bool(info and info["done"] and not abandoned), "abandoned": abandoned,
           "wall_s": round(clock() - t0, 3)}
    _emit(out, res)
    return res


# --- the join: the round's rows → the tree of one pass -------------------------------------------

_DIR_COLS = "id, name, path, size, mtime, state, files, bytes, ftime, sf_n, sf_s, errors"


def join_tree(conn: sqlite3.Connection, mount: str) -> tuple[dict, Stats]:
    """``(root FileNode, stats)`` of a finished round, from the database alone: the depth-first fold
    of ``walk`` over the stored listings (the same reduction, hard links counted once in its order)."""
    r = conn.execute("SELECT params FROM part_rounds WHERE mount=?", (mount,)).fetchone()
    if r is None:
        raise PartError(f"no round for {mount}")
    if conn.execute("SELECT 1 FROM part_dirs WHERE mount=? AND state='queued' LIMIT 1", (mount,)).fetchone():
        raise PartError(f"the round of {mount} has folders left")
    p = Params(**json.loads(r[0]))
    st = Stats()
    seen: set[int] = set()

    def open_row(d: tuple, name: str, depth: int) -> _Frame | dict | None:
        did, _, raw_path, size, mtime, state, files, nbytes, ftime, sf_n, sf_s, errors = d
        path = os.fsdecode(raw_path)
        size = size or 0
        mtime = mtime or 0
        st.dirs += 1
        st.bytes += size
        if state == "gone":
            return None
        if state == "denied":
            _deny(st, path)
            return _leaf(name, "x", 0, mtime)
        if state == "gave_up":
            st.gave_up += 1
            if len(st.gave_up_paths) < DENIED_PATHS_MAX:
                st.gave_up_paths.append(safe_name(path))
            return _leaf(name, "g", 0, mtime)
        fr = _Frame(path, name, depth, size, mtime)
        fr.files += files
        fr.size += nbytes
        st.files += files
        st.bytes += nbytes
        if ftime > fr.mtime:
            fr.mtime = ftime
        fr.sf_n += sf_n
        fr.sf_s += sf_s
        st.errors += errors
        for kind, raw, sz, mt, ino in conn.execute(
                "SELECT kind, name, size, mtime, ino FROM part_entries WHERE dir=? ORDER BY idx", (did,)):
            _apply(fr, st, p, seen, (kind, os.fsdecode(raw), sz, mt, ino))
        fr.sub = conn.execute(f"SELECT {_DIR_COLS} FROM part_dirs WHERE parent=? ORDER BY idx", (did,)).fetchall()
        return fr

    def open_child(top: _Frame, d: tuple) -> tuple:
        name = os.fsdecode(d[1])
        return open_row(d, name, top.depth + 1), child_path(top.path, name)

    conn.execute("BEGIN")
    try:
        rd = conn.execute(f"SELECT {_DIR_COLS} FROM part_dirs WHERE mount=? AND parent IS NULL", (mount,)).fetchone()
        if rd is None:
            raise PartError(f"the round of {mount} has no root")
        root = _reduce(mount, open_row(rd, mount, 0), open_child, p, st)
    finally:
        conn.execute("COMMIT")
    return root, st


def join(db_path: str, mount: str, out_path: str, scan_id: int, *, stdout: TextIO | None = None) -> dict:
    """Write the finished round as the tree file ``out_path``; prints and returns the ``done`` line
    (as an ordinary scan's, plus ``gave_up``)."""
    out = stdout or sys.stdout
    t0 = time.monotonic()
    conn = part_db(db_path)
    try:
        root, st = join_tree(conn, mount)
    finally:
        conn.close()
    size = write_tree(out_path, mount, scan_id, root, st.denied_paths, st.gave_up_paths)
    done = _done_line(scan_id, root, st, t0, out_path, size)
    done["gave_up"] = st.gave_up
    _emit(out, done)
    return done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m panescope.storage.scan")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--part", action="store_true", help="read one part of the mount's round")
    mode.add_argument("--join", action="store_true", help="write the mount's finished round as a tree file")
    ap.add_argument("--mount", required=True)
    ap.add_argument("--out")
    ap.add_argument("--scan-id", type=int)
    ap.add_argument("--db", help="the scan database (--part, --join)")
    ap.add_argument("--budget", type=float, default=PART_BUDGET, help="seconds one part reads (--part)")
    ap.add_argument("--progress-every", type=float, default=PROGRESS_EVERY)
    ap.add_argument("--min-dir", type=int, default=MIN_DIR)
    ap.add_argument("--min-file", type=int, default=MIN_FILE)
    ap.add_argument("--keep-depth", type=int, default=KEEP_DEPTH)
    ap.add_argument("--max-dirs", type=int, default=MAX_DIRS)
    ap.add_argument("--max-files", type=int, default=MAX_FILES)
    a = ap.parse_args(argv)
    if not os.path.isabs(a.mount):
        ap.error("--mount must be absolute")
    if (a.part or a.join) and not a.db:
        ap.error("--db is required with --part and --join")
    if not a.part and (a.out is None or a.scan_id is None):
        ap.error("--out and --scan-id are required")
    try:
        if a.part:
            run_part(a.db, a.mount, budget=a.budget)
        elif a.join:
            join(a.db, a.mount, a.out, a.scan_id)
        else:
            params = Params(a.min_dir, a.min_file, a.keep_depth, a.max_dirs, a.max_files)
            run(a.mount, a.out, a.scan_id, params=params, progress_every=a.progress_every)
    except (OSError, PartError, sqlite3.Error) as e:
        line = {"t": "error", "error": f"{type(e).__name__}: {e}"[:500]}
        if isinstance(e, MountChanged):
            line["mount_changed"] = True
        _emit(sys.stdout, line)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
