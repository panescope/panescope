"""Scan store (D42): ``storage.sqlite`` (WAL) + ``trees/<slug>/<scan_id>.json.gz``.

* ``scans``: one row per scan, any status, kept forever.
* ``dir_sizes``: every directory node with depth ≤ 4 below the mount root and size
  ≥ 128 MiB (the per-folder trend), kept 2 years.
* Tree files: every scan of the last 14 days, then the last successful scan of each
  ISO week (local time, per mount) for 1 year, then deleted (``tree_file`` → NULL).
* Hard cap for the whole directory (default 1 GiB): over it, drop the oldest
  weekly trees (never the last 14 days), then the oldest ``dir_sizes`` months.
* Parsed trees are kept in a 4-entry LRU keyed by scan id (D47).

All methods are blocking; callers run them in the executor. One connection guarded
by a lock (the executor has several threads).
"""
from __future__ import annotations

import datetime
import gzip
import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Iterator

from . import scan as scan_mod

log = logging.getLogger("panescope.storage.store")

SCHEMA_VERSION = 1
DAY = 86400
TREE_RECENT = 14 * DAY
TREE_WEEKLY = 365 * DAY
DIR_SIZES_RETENTION = 730 * DAY
DIR_SIZES_MAX_DEPTH = 4
DIR_SIZES_MIN = 128 << 20
DEFAULT_CAP = 1 << 30
LRU_SIZE = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (id INTEGER PRIMARY KEY, mount TEXT NOT NULL, status TEXT NOT NULL,
  reason TEXT, by TEXT NOT NULL, started INTEGER NOT NULL, finished INTEGER,
  wall_s REAL, cpu_s REAL, scanned INTEGER, files INTEGER, dirs INTEGER, denied INTEGER,
  df_used INTEGER, df_total INTEGER, docker TEXT, docker_total INTEGER,
  unaccounted INTEGER, tree_file TEXT);
CREATE INDEX IF NOT EXISTS scans_mount ON scans(mount, started);
CREATE TABLE IF NOT EXISTS dir_sizes (scan_id INTEGER NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL,
  files INTEGER NOT NULL, PRIMARY KEY (path, scan_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS dir_sizes_scan ON dir_sizes(scan_id);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS drive_state (mount TEXT PRIMARY KEY, answered INTEGER, silent_since INTEGER,
  scanner_pid INTEGER, scanner_start INTEGER);
CREATE TABLE IF NOT EXISTS slow_lane (mount TEXT PRIMARY KEY, next_round INTEGER, by TEXT, requested INTEGER,
  hung_row INTEGER, outcome TEXT, outcome_at INTEGER, sizes TEXT, sizes_at INTEGER);
""" + scan_mod.PART_SCHEMA
# slow_lane (a drive marked as slow, lane.py), also without a version raise: when its next round is due,
# who asked for it, parts in a row that hung, the last round's outcome, the sizes of its last probe (JSON).
LANE_COLS = ("next_round", "by", "requested", "hung_row", "outcome", "outcome_at", "sizes", "sizes_at")
# drive_state came after schema 1 without raising it: a release that does not know the table starts on
# the database and leaves it alone. Every column may be NULL. ``answered``: the last time the drive's
# statvfs answered (written at most every ANSWER_EVERY); ``silent_since``: since when it does not answer
# (NULL while it answers); ``scanner_pid`` / ``scanner_start``: a scanner given up on the drive that was
# still alive after SIGKILL (its pid and its start time in clock ticks since boot, from /proc).
DRIVE_COLS = ("answered", "silent_since", "scanner_pid", "scanner_start")

SCAN_COLS = ("id", "mount", "status", "reason", "by", "started", "finished", "wall_s", "cpu_s", "scanned",
             "files", "dirs", "denied", "df_used", "df_total", "docker", "docker_total", "unaccounted",
             "tree_file")
UPDATABLE = set(SCAN_COLS) - {"id", "mount"}
PUBLIC_COLS = ("id", "mount", "status", "reason", "by", "started", "finished", "wall_s", "cpu_s", "scanned",
               "files", "dirs", "denied", "df_used", "df_total", "docker_total", "unaccounted")


def slug(mount: str) -> str:
    return "root" if mount == "/" else mount.replace("/", "_")


def public_scan(row: dict | None) -> dict | None:
    """A ``scans`` row → the API's ``Scan`` (no docker JSON, no file name)."""
    if row is None:
        return None
    return {k: row[k] for k in PUBLIC_COLS}


def iter_dirs(root: dict, mount: str, max_depth: int) -> Iterator[tuple[str, int, dict]]:
    """``(path, depth, node)`` for every ``k == "d"`` node down to ``max_depth``."""
    stack: list[tuple[str, int, dict]] = [(mount, 0, root)]
    while stack:
        path, depth, node = stack.pop()
        if node.get("k") != "d":
            continue
        yield path, depth, node
        if depth < max_depth:
            base = "" if path == "/" else path
            for c in node.get("c", ()):
                stack.append((f"{base}/{c['n']}", depth + 1, c))


def dir_size_rows(root: dict, mount: str) -> list[tuple[str, int, int]]:
    return [(p, n["s"], n["f"]) for p, _, n in iter_dirs(root, mount, DIR_SIZES_MAX_DEPTH)
            if n["s"] >= DIR_SIZES_MIN]


def iso_week(ts: int) -> tuple[int, int]:
    y, w, _ = datetime.date.fromtimestamp(ts).isocalendar()
    return y, w


def month_key(ts: int) -> str:
    return time.strftime("%Y-%m", time.localtime(ts))


class Store:
    def __init__(self, directory: Path | str, *, cap_bytes: int = DEFAULT_CAP,
                 clock: Callable[[], float] = time.time) -> None:
        self.dir = Path(directory)
        self.db_path = self.dir / "storage.sqlite"
        self.trees = self.dir / "trees"
        self.cap_bytes = cap_bytes
        self.clock = clock
        self.conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._lru: OrderedDict[int, dict] = OrderedDict()
        self._lru_lock = threading.Lock()

    # -- lifecycle --
    def open(self) -> None:
        with self._lock:
            if self.conn is not None:
                return
            self.trees.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.executescript(SCHEMA)
            row = conn.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
            if row is None:
                conn.execute("INSERT INTO meta(k, v) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
            elif int(row[0]) != SCHEMA_VERSION:
                conn.close()
                raise RuntimeError(f"storage DB schema {row[0]} != {SCHEMA_VERSION}")
            self.conn = conn

    def close(self) -> None:
        with self._lock:
            if self.conn is not None:
                self.conn.close()
                self.conn = None

    def _c(self) -> sqlite3.Connection:
        if self.conn is None:
            self.open()
        assert self.conn is not None
        return self.conn

    def recover(self) -> int:
        """Scans still ``running`` (the backend died mid-scan) become ``failed``."""
        with self._lock:
            cur = self._c().execute(
                "UPDATE scans SET status='failed', reason='backend restarted', finished=COALESCE(finished, ?) "
                "WHERE status='running'", (int(self.clock()),))
            return cur.rowcount

    # -- scans --
    def insert_scan(self, mount: str, by: str, *, status: str = "running", started: int | None = None,
                    **fields: Any) -> int:
        started = int(self.clock()) if started is None else started
        cols = {"mount": mount, "by": by, "status": status, "started": started}
        for k, v in fields.items():
            if k not in UPDATABLE:
                raise KeyError(k)
            cols[k] = v
        with self._lock:
            cur = self._c().execute(
                f"INSERT INTO scans({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", tuple(cols.values()))
            return int(cur.lastrowid)

    def update_scan(self, scan_id: int, **fields: Any) -> None:
        if not fields:
            return
        for k in fields:
            if k not in UPDATABLE:
                raise KeyError(k)
        with self._lock:
            self._c().execute(f"UPDATE scans SET {','.join(f'{k}=?' for k in fields)} WHERE id=?",
                              (*fields.values(), scan_id))

    def get_scan(self, scan_id: int) -> dict | None:
        with self._lock:
            r = self._c().execute("SELECT * FROM scans WHERE id=?", (scan_id,)).fetchone()
        return dict(r) if r else None

    def scans(self, mount: str | None = None, limit: int = 50) -> list[dict]:
        with self._lock:
            if mount is None:
                rows = self._c().execute("SELECT * FROM scans ORDER BY started DESC, id DESC LIMIT ?", (limit,))
            else:
                rows = self._c().execute("SELECT * FROM scans WHERE mount=? ORDER BY started DESC, id DESC "
                                         "LIMIT ?", (mount, limit))
            return [dict(r) for r in rows]

    def last(self, mount: str, *, ok: bool = False, with_tree: bool = False) -> dict | None:
        sql = "SELECT * FROM scans WHERE mount=?"
        if ok:
            sql += " AND status='ok'"
        if with_tree:
            sql += " AND tree_file IS NOT NULL"
        with self._lock:
            r = self._c().execute(sql + " ORDER BY started DESC, id DESC LIMIT 1", (mount,)).fetchone()
        return dict(r) if r else None

    def last_by_mount(self) -> tuple[dict[str, dict], dict[str, dict]]:
        """``(last of any status, last ok)`` per mount, in two queries."""
        with self._lock:
            c = self._c()
            last = {r["mount"]: dict(r) for r in c.execute(
                "SELECT s.* FROM scans s JOIN (SELECT mount, MAX(id) AS id FROM scans GROUP BY mount) m "
                "ON s.id = m.id")}
            ok = {r["mount"]: dict(r) for r in c.execute(
                "SELECT s.* FROM scans s JOIN (SELECT mount, MAX(id) AS id FROM scans WHERE status='ok' "
                "GROUP BY mount) m ON s.id = m.id")}
        return last, ok

    def compare_scan(self, viewed: dict, spec: str) -> dict | None:
        """D45: ``prev`` | ``1d`` | ``7d`` | ``30d`` → a successful scan with a tree, or None."""
        ref = viewed["finished"] or viewed["started"]
        base = "SELECT * FROM scans WHERE mount=? AND status='ok' AND tree_file IS NOT NULL AND id<>? "
        with self._lock:
            c = self._c()
            if spec == "prev":
                r = c.execute(base + "AND started<? ORDER BY started DESC, id DESC LIMIT 1",
                              (viewed["mount"], viewed["id"], viewed["started"])).fetchone()
            else:
                gap = {"1d": 20 * 3600, "7d": int(6.5 * DAY), "30d": 29 * DAY}[spec]
                r = c.execute(base + "AND finished<=? ORDER BY finished DESC, id DESC LIMIT 1",
                              (viewed["mount"], viewed["id"], ref - gap)).fetchone()
        return dict(r) if r else None

    # -- drive_state --
    def drive_states(self) -> dict[str, dict]:
        with self._lock:
            return {r["mount"]: dict(r) for r in self._c().execute("SELECT * FROM drive_state")}

    def drive_state(self, mount: str) -> dict | None:
        with self._lock:
            r = self._c().execute("SELECT * FROM drive_state WHERE mount=?", (mount,)).fetchone()
        return dict(r) if r else None

    def set_drive_state(self, mount: str, **fields: Any) -> None:
        """Sets the given columns of the mount's row (made when missing); the others stay."""
        if not fields:
            return
        for k in fields:
            if k not in DRIVE_COLS:
                raise KeyError(k)
        cols = ",".join(fields)
        with self._lock:
            self._c().execute(
                f"INSERT INTO drive_state(mount,{cols}) VALUES (?{',?' * len(fields)}) ON CONFLICT(mount) DO UPDATE "
                f"SET {','.join(f'{k}=excluded.{k}' for k in fields)}", (mount, *fields.values()))

    # -- slow_lane --
    def lane_rows(self) -> dict[str, dict]:
        with self._lock:
            return {r["mount"]: dict(r) for r in self._c().execute("SELECT * FROM slow_lane")}

    def set_lane(self, mount: str, **fields: Any) -> None:
        for k in fields:
            if k not in LANE_COLS:
                raise KeyError(k)
        if not fields:
            return
        cols = ",".join(fields)
        with self._lock:
            self._c().execute(
                f"INSERT INTO slow_lane(mount,{cols}) VALUES (?{',?' * len(fields)}) ON CONFLICT(mount) DO UPDATE "
                f"SET {','.join(f'{k}=excluded.{k}' for k in fields)}", (mount, *fields.values()))

    # -- partial rounds (slow drives; the part processes of scan.py write the rows) --
    # The start-up recovery and the housekeeping leave these rows alone; they count toward cap_bytes
    # like the rest of the database, and drop_round gives their space back.
    def start_round(self, mount: str, params: scan_mod.Params | None = None) -> bool:
        """A new partial round of ``mount``; False when it has one already."""
        with self._lock:
            return scan_mod.start_round(self._c(), mount, params, int(self.clock()))

    def round_info(self, mount: str) -> dict | None:
        with self._lock:
            return scan_mod.round_info(self._c(), mount)

    def round_mounts(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._c().execute("SELECT mount FROM part_rounds ORDER BY mount")]

    def round_reading(self, mount: str) -> str | None:
        """The folder the last part was reading when it died (killed, or hung and killed); None when the
        part ended by itself (on its budget, or with the round done)."""
        with self._lock:
            return scan_mod.reading(self._c(), mount)

    def give_up_folder(self, mount: str, path: str | None = None) -> str | None:
        """Mark the folder being read (or ``path``) as given up; returns its path or None."""
        with self._lock:
            return scan_mod.give_up(self._c(), mount, path)

    def drop_round(self, mount: str) -> None:
        with self._lock:
            scan_mod.drop_round(self._c(), mount)
        self._vacuum()

    # -- dir_sizes / trend --
    def insert_dir_sizes(self, scan_id: int, rows: list[tuple[str, int, int]]) -> None:
        with self._lock:
            c = self._c()
            c.execute("BEGIN")
            try:
                c.executemany("INSERT OR REPLACE INTO dir_sizes(scan_id, path, size, files) VALUES (?,?,?,?)",
                              [(scan_id, p, s, f) for p, s, f in rows])
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def trend(self, mount: str, path: str, after: int, before: int) -> list[dict]:
        with self._lock:
            rows = self._c().execute(
                "SELECT COALESCE(s.finished, s.started) AS ts, d.size, d.files FROM dir_sizes d "
                "JOIN scans s ON s.id = d.scan_id WHERE d.path=? AND s.mount=? "
                "AND COALESCE(s.finished, s.started) >= ? AND COALESCE(s.finished, s.started) < ? ORDER BY ts",
                (path, mount, after, before)).fetchall()
        return [{"ts": r["ts"], "size": r["size"], "files": r["files"]} for r in rows]

    # -- tree files --
    def tree_rel(self, mount: str, scan_id: int) -> str:
        return f"{slug(mount)}/{scan_id}.json.gz"

    def tree_abs(self, rel: str) -> Path:
        return self.trees / rel

    def load_tree(self, scan: dict) -> dict:
        """Parsed ``TreeFile`` for a scan row (LRU). FileNotFoundError if gone."""
        sid = scan["id"]
        with self._lru_lock:
            t = self._lru.get(sid)
            if t is not None:
                self._lru.move_to_end(sid)
                return t
        rel = scan.get("tree_file")
        if not rel:
            raise FileNotFoundError(f"scan {sid} has no tree")
        with gzip.open(self.tree_abs(rel), "rb") as f:
            t = json.loads(f.read())
        with self._lru_lock:
            self._lru[sid] = t
            self._lru.move_to_end(sid)
            while len(self._lru) > LRU_SIZE:
                self._lru.popitem(last=False)
        return t

    def _drop_tree(self, scan_id: int, rel: str) -> None:
        try:
            os.unlink(self.tree_abs(rel))
        except FileNotFoundError:
            pass
        with self._lock:
            self._c().execute("UPDATE scans SET tree_file=NULL WHERE id=?", (scan_id,))
        with self._lru_lock:
            self._lru.pop(scan_id, None)

    # -- housekeeping --
    def dir_bytes(self) -> int:
        total = 0
        for dirpath, _, files in os.walk(self.dir):
            for f in files:
                try:
                    total += os.lstat(os.path.join(dirpath, f)).st_size
                except OSError:
                    pass
        return total

    def _weekly_keep(self, rows: list[dict]) -> set[int]:
        """The last successful scan of each (mount, ISO week)."""
        best: dict[tuple[str, int, int], dict] = {}
        for r in rows:
            if r["status"] != "ok":
                continue
            ts = r["finished"] or r["started"]
            k = (r["mount"], *iso_week(ts))
            b = best.get(k)
            if b is None or (ts, r["id"]) > (b["finished"] or b["started"], b["id"]):
                best[k] = r
        return {r["id"] for r in best.values()}

    def housekeeping(self, now: int | None = None) -> dict:
        now = int(self.clock()) if now is None else now
        dropped_trees = dropped_sizes = 0
        with self._lock:
            rows = [dict(r) for r in self._c().execute(
                "SELECT id, mount, status, started, finished, tree_file FROM scans WHERE tree_file IS NOT NULL")]
        weekly = self._weekly_keep(rows)
        for r in rows:
            ts = r["finished"] or r["started"]
            if r["status"] == "running":
                continue
            if ts >= now - TREE_RECENT:
                continue
            if ts >= now - TREE_WEEKLY and r["id"] in weekly:
                continue
            self._drop_tree(r["id"], r["tree_file"])
            dropped_trees += 1
        with self._lock:
            c = self._c()
            cur = c.execute("DELETE FROM dir_sizes WHERE scan_id IN (SELECT id FROM scans WHERE "
                            "COALESCE(finished, started) < ?)", (now - DIR_SIZES_RETENTION,))
            dropped_sizes += cur.rowcount
        self._orphans()
        self._vacuum()
        # hard cap
        size = self.dir_bytes()
        if size > self.cap_bytes:
            with self._lock:
                old = [dict(r) for r in self._c().execute(
                    "SELECT id, tree_file, COALESCE(finished, started) AS ts FROM scans WHERE tree_file IS NOT NULL "
                    "AND status<>'running' AND COALESCE(finished, started) < ? ORDER BY ts, id",
                    (now - TREE_RECENT,))]
            for r in old:
                if size <= self.cap_bytes:
                    break
                self._drop_tree(r["id"], r["tree_file"])
                dropped_trees += 1
                self._vacuum()
                size = self.dir_bytes()
            while size > self.cap_bytes:
                with self._lock:
                    c = self._c()
                    r = c.execute("SELECT MIN(COALESCE(s.finished, s.started)) FROM dir_sizes d JOIN scans s "
                                  "ON s.id = d.scan_id").fetchone()
                    if r is None or r[0] is None:
                        break
                    m = month_key(r[0])
                    ids = [x[0] for x in c.execute("SELECT id, COALESCE(finished, started) FROM scans")
                           if month_key(x[1]) == m]
                    n = 0
                    for i in range(0, len(ids), 500):
                        chunk = ids[i:i + 500]
                        n += c.execute(f"DELETE FROM dir_sizes WHERE scan_id IN ({','.join('?' * len(chunk))})",
                                       chunk).rowcount
                    dropped_sizes += n
                self._vacuum()
                size = self.dir_bytes()
                if n == 0:
                    break
            if size > self.cap_bytes:
                log.warning("storage dir %s is %d bytes, over the cap %d with only recent trees left",
                            self.dir, size, self.cap_bytes)
        return {"dropped_trees": dropped_trees, "dropped_dir_sizes": dropped_sizes, "bytes": size}

    def _orphans(self) -> None:
        """Tree files without a row pointing at them (crash between write and commit), and temp files."""
        with self._lock:
            known = {r[0] for r in self._c().execute("SELECT tree_file FROM scans WHERE tree_file IS NOT NULL")
                     if r[0]}
            running = {r[0] for r in self._c().execute("SELECT id FROM scans WHERE status='running'")}
        for sub in self.trees.iterdir() if self.trees.is_dir() else ():
            if not sub.is_dir():
                continue
            for f in sub.iterdir():
                rel = f"{sub.name}/{f.name}"
                if rel in known:
                    continue
                stem = f.name.split(".", 1)[0]
                if stem.isdigit() and int(stem) in running:
                    continue
                try:
                    f.unlink()
                except OSError:
                    pass

    def _vacuum(self) -> None:
        with self._lock:
            c = self._c()
            # The pragma frees one page per step, and Python before 3.12 steps it only once whatever is
            # fetched: ask for one page as many times as there are free pages.
            for _ in range(c.execute("PRAGMA freelist_count").fetchone()[0]):
                c.execute("PRAGMA incremental_vacuum(1)").fetchall()
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
