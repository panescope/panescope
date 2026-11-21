"""Process recorder (D29): one scanner thread, the single SQLite writer, rollup,
retention, cap; plus the live-top cache (2 s) and the status for the API.

* The scanner thread samples every ``interval`` (30 s). The first scan only primes
  the CPU deltas. Each later scan selects the heavy rows (``scan.select_heavy``),
  enriches them and writes one transaction (``procs`` upserts + ``samples``).
* Housekeeping (hourly, in the same thread): rollup of complete 5-minute buckets
  into ``samples_5m`` (from ``meta.last_rollup``), raw retention 30 d (only data
  already rolled up), aggregate retention 1 y, orphan ``procs`` deleted, then the
  cap (drop the oldest rolled-up raw day, else the oldest aggregate week, until the
  used pages are < 90 % of the cap), then ``PRAGMA incremental_vacuum``. The file
  size is also checked after every write; over the cap runs housekeeping at once.
* ``LiveTop`` serves ``/api/system/processes``: its own scan on demand (in an
  executor), cached 2 s; when its previous scan is older than 10 s it primes, waits
  1 s and scans again so CPU % is a short-interval figure.
* Data invariant used by ``history``: rows with ``ts < cutoff`` are only read from
  ``samples_5m`` and rows with ``ts >= cutoff`` only from ``samples``, where
  ``cutoff = min(bucket(min(samples.ts)), last_rollup)``. Raw rows are deleted
  only below ``last_rollup`` and in whole 5-minute buckets, so the union is complete.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

from .. import config
from . import scan
from .gpu import Gpus
from .swap import SwapView

log = logging.getLogger("panescope.procs.recorder")

SCHEMA_VERSION = 1
INTERVAL = 30.0
BUCKET = 300
DAY = 86400
WEEK = 7 * DAY
RAW_RETENTION = 30 * DAY
AGG_RETENTION = 365 * DAY
HOUSEKEEPING_EVERY = 3600.0
DEFAULT_CAP = 2 << 30
LIVE_TTL = 2.0
LIVE_PRIME_AFTER = 10.0
LIVE_PRIME_WAIT = 1.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS procs (
  id INTEGER PRIMARY KEY, boot_id TEXT NOT NULL, pid INTEGER NOT NULL, start_time REAL NOT NULL,
  uid INTEGER NOT NULL, user TEXT NOT NULL, name TEXT NOT NULL, cmdline TEXT NOT NULL, cmd_key TEXT NOT NULL,
  cwd TEXT, container TEXT, pane_id TEXT, pane_target TEXT,
  project TEXT, project_guessed INTEGER NOT NULL DEFAULT 0,
  first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, gpus TEXT NOT NULL DEFAULT '',
  UNIQUE (boot_id, pid, start_time));
CREATE INDEX IF NOT EXISTS procs_last ON procs(last_seen);
CREATE INDEX IF NOT EXISTS procs_user ON procs(user);
CREATE INDEX IF NOT EXISTS procs_project ON procs(project);
CREATE INDEX IF NOT EXISTS procs_cmd_key ON procs(cmd_key);
CREATE INDEX IF NOT EXISTS procs_container ON procs(container);
CREATE TABLE IF NOT EXISTS samples (proc_id INTEGER NOT NULL, ts INTEGER NOT NULL, cpu REAL NOT NULL,
  rss INTEGER NOT NULL, gpu_mem INTEGER, io_read REAL, io_write REAL,
  PRIMARY KEY (proc_id, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS samples_ts ON samples(ts);
CREATE TABLE IF NOT EXISTS samples_5m (proc_id INTEGER NOT NULL, ts INTEGER NOT NULL,
  n INTEGER NOT NULL, cpu_avg REAL, cpu_max REAL, rss_avg INTEGER, rss_max INTEGER,
  gpu_mem_max INTEGER, io_read REAL, io_write REAL, PRIMARY KEY (proc_id, ts)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS samples_5m_ts ON samples_5m(ts);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""
# Columns added after SCHEMA_VERSION 1, by ALTER TABLE on open. The version stays 1 so that a release from
# before a column still opens the database (a rollback): every added column is nullable, and that release's
# queries name their columns. ``pane_server``: the pane's tmux server; NULL = the default server.
ADDED_COLUMNS = (("procs", "pane_server", "TEXT"),)


def db_path_from_env() -> Path:
    return config.state_path("recorder.db", "recorder.sqlite")


def cap_from_env() -> int:
    return config.value("recorder.cap_bytes") or DEFAULT_CAP


def enabled_from_env() -> bool:
    return config.value("recorder.enabled")


def file_bytes(path: Path) -> int:
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += os.stat(f"{path}{suffix}").st_size
        except OSError:
            pass
    return total


PaneSource = Callable[[], dict[int, tuple[str, str]]]


def _no_panes() -> dict[int, tuple[str, str]]:
    return {}


class Recorder:
    def __init__(self, db_path: Path, *, cap_bytes: int = DEFAULT_CAP, interval: float = INTERVAL,
                 scanner: scan.Scanner | None = None, enricher: scan.Enricher | None = None,
                 gpus: Gpus | None | Callable[[], Gpus | None] = None, pane_source: PaneSource = _no_panes,
                 clock: Callable[[], float] = time.time, skip_pids: tuple[int, ...] | None = None) -> None:
        self.db_path = Path(db_path)
        self.cap_bytes = cap_bytes
        self.interval = interval
        self._scanner = scanner
        self.enricher = enricher or scan.Enricher()
        self._gpus = gpus
        self.pane_source = pane_source
        self.clock = clock
        self.skip_pids = (os.getpid(),) if skip_pids is None else skip_pids
        self.conn: sqlite3.Connection | None = None
        self._ids: dict[tuple[int, int], dict] = {}   # (pid, start_ticks) -> cached procs row
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_housekeeping = -1e18
        # status
        self.last_sample: int | None = None
        self.last_duration_ms: float | None = None
        self.last_cpu_ms: float | None = None
        self.last_rows = 0
        self.last_error: str | None = None
        self.rows_raw = self.rows_agg = self.n_procs = 0
        self.oldest_raw: int | None = None
        self.oldest_agg: int | None = None
        self.last_rollup: int | None = None

    # -- lifecycle --
    @property
    def scanner(self) -> scan.Scanner:
        if self._scanner is None:
            self._scanner = scan.Scanner()
        return self._scanner

    @property
    def gpus(self) -> Gpus | None:
        if callable(self._gpus) and not isinstance(self._gpus, Gpus):
            self._gpus = self._gpus()
        return self._gpus

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="panescope-recorder", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def _run(self) -> None:
        try:
            self.open()
        except Exception as e:
            self.last_error = f"open: {e}"
            log.exception("recorder: cannot open %s", self.db_path)
            return
        log.info("recorder: %s (cap %d MiB, every %.0f s)", self.db_path, self.cap_bytes >> 20, self.interval)
        nxt = time.monotonic()
        try:
            while not self._stop.is_set():
                try:
                    self.cycle()
                    self.last_error = None
                except Exception as e:
                    self.last_error = repr(e)[:300]
                    log.exception("recorder cycle failed")
                    self._ids.clear()
                nxt += self.interval
                now = time.monotonic()
                if nxt < now:   # fell behind (suspend, slow disk): do not catch up in a burst
                    nxt = now + self.interval
                self._stop.wait(nxt - now)
        finally:
            self.close()

    # -- DB --
    def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=True)
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")   # effective only before the first table
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(SCHEMA)
        row = conn.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
        if row is None:
            conn.execute("INSERT INTO meta(k, v) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
        elif int(row[0]) != SCHEMA_VERSION:
            raise RuntimeError(f"recorder DB schema {row[0]} != {SCHEMA_VERSION}")
        add_columns(conn)
        self.conn = conn
        self._ids.clear()
        self._refresh_counts(full=True)

    def close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self.conn.close()
            self.conn = None

    def _meta(self, k: str) -> str | None:
        row = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, k: str, v) -> None:
        self.conn.execute("INSERT INTO meta(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                          (k, str(v)))

    def _refresh_counts(self, full: bool = False) -> None:
        c = self.conn
        if full:
            self.rows_raw = c.execute("SELECT count(*) FROM samples").fetchone()[0]
            self.rows_agg = c.execute("SELECT count(*) FROM samples_5m").fetchone()[0]
        self.n_procs = c.execute("SELECT count(*) FROM procs").fetchone()[0]
        self.oldest_raw = c.execute("SELECT min(ts) FROM samples").fetchone()[0]
        self.oldest_agg = c.execute("SELECT min(ts) FROM samples_5m").fetchone()[0]
        self.last_sample = c.execute("SELECT max(ts) FROM samples").fetchone()[0] if full else self.last_sample
        lr = self._meta("last_rollup")
        self.last_rollup = int(lr) if lr else None

    def used_bytes(self) -> int:
        c = self.conn
        pc = c.execute("PRAGMA page_count").fetchone()[0]
        fl = c.execute("PRAGMA freelist_count").fetchone()[0]
        ps = c.execute("PRAGMA page_size").fetchone()[0]
        return (pc - fl) * ps

    # -- one cycle --
    def cycle(self) -> int:
        """Scan, select, enrich, write. Returns the number of rows written."""
        t0, c0 = time.monotonic(), time.thread_time()
        snap = self.scanner.scan()
        self.enricher.prune(snap.procs)
        if snap.interval is None:
            return 0
        g = self.gpus
        per_pid = g.per_pid() if g is not None else None
        gpu_tot = {pid: sum(d.values()) for pid, d in (per_pid or {}).items()}
        pids = scan.select_heavy(snap.procs, snap.cpu, gpu_tot, skip=self.skip_pids)
        try:
            panes = self.pane_source() or {}
        except Exception:
            panes = {}
        rows = []
        for pid in pids:
            p = snap.procs[pid]
            rows.append(self.enricher.row(
                p, start_time=self.scanner.start_time(p), cpu=snap.cpu.get(pid, 0.0),
                gpu=(per_pid.get(pid, {}) if per_pid is not None else None),
                uptime=snap.uptime, interval=snap.interval, panes=panes, procs=snap.procs))
        ts = int(self.clock())
        self.write(ts, rows, self.scanner.boot_id)
        self.last_duration_ms = round((time.monotonic() - t0) * 1000, 1)
        self.last_cpu_ms = round((time.thread_time() - c0) * 1000, 1)
        self.last_rows = len(rows)
        if ts - self._last_housekeeping >= HOUSEKEEPING_EVERY or file_bytes(self.db_path) > self.cap_bytes:
            self.housekeeping(ts)
        return len(rows)

    def write(self, ts: int, rows: list[scan.Row], boot_id: str) -> None:
        c = self.conn
        touch, full, samples = [], [], []
        c.execute("BEGIN IMMEDIATE")
        try:
            for r in rows:
                k = (r.pid, r.start_ticks)
                cached = self._ids.get(k)
                if cached is None:
                    cur = c.execute(
                        "INSERT INTO procs (boot_id, pid, start_time, uid, user, name, cmdline, cmd_key, cwd,"
                        " container, pane_id, pane_target, pane_server, project, project_guessed, first_seen,"
                        " last_seen, gpus)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                        " ON CONFLICT(boot_id, pid, start_time) DO UPDATE SET last_seen=excluded.last_seen"
                        " RETURNING id, cwd, container, pane_id, pane_target, project, project_guessed, gpus,"
                        " pane_server",
                        (boot_id, r.pid, r.start_time, r.uid, r.user, r.name, r.cmdline, r.cmd_key, r.cwd,
                         r.container, r.pane_id, r.pane_target, r.pane_server, r.project, int(r.project_guessed),
                         ts, ts, ",".join(map(str, r.gpus))))
                    rid, cwd, cont, pane_id, pane_t, proj, pg, gpus, pane_s = cur.fetchone()
                    cached = {"id": rid, "sig": (cwd, cont, pane_id, pane_t, proj, bool(pg), pane_s),
                              "gpus": {int(x) for x in gpus.split(",") if x}}
                    self._ids[k] = cached
                old = cached["sig"]
                proj, pg = (r.project, r.project_guessed) if r.project else (old[4], old[5])
                if old[4] and not old[5] and pg:   # never replace a cwd-derived project by a guess
                    proj, pg = old[4], old[5]
                # the pane's server goes with its id: a new pane id brings its own server (None = default)
                pane_s = r.pane_server if r.pane_id else old[6]
                sig = (r.cwd or old[0], r.container or old[1], r.pane_id or old[2], r.pane_target or old[3],
                       proj, pg, pane_s)
                gpus = cached["gpus"] | set(r.gpus)
                if sig != old or gpus != cached["gpus"]:
                    cached["sig"], cached["gpus"] = sig, gpus
                    full.append((*sig[:5], int(sig[5]), sig[6], ",".join(map(str, sorted(gpus))), ts,
                                 cached["id"]))
                else:
                    touch.append((ts, cached["id"]))
                samples.append((cached["id"], ts, r.cpu, r.rss, r.gpu_mem,
                                None if r.io_read is None else round(r.io_read, 1),
                                None if r.io_write is None else round(r.io_write, 1)))
            if touch:
                c.executemany("UPDATE procs SET last_seen=? WHERE id=?", touch)
            if full:
                c.executemany("UPDATE procs SET cwd=?, container=?, pane_id=?, pane_target=?, project=?,"
                              " project_guessed=?, pane_server=?, gpus=?, last_seen=? WHERE id=?", full)
            c.executemany("INSERT OR REPLACE INTO samples VALUES (?,?,?,?,?,?,?)", samples)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            self._ids.clear()
            raise
        self.rows_raw += len(samples)
        self.last_sample = ts
        if self.oldest_raw is None and samples:
            self.oldest_raw = ts

    # -- housekeeping --
    def rollup(self, now: int) -> int:
        """Aggregate complete 5-minute buckets since ``meta.last_rollup``."""
        c = self.conn
        end = (now // BUCKET) * BUCKET
        lr = self._meta("last_rollup")
        if lr is None:
            mn = c.execute("SELECT min(ts) FROM samples").fetchone()[0]
            if mn is None:
                return 0
            start = (mn // BUCKET) * BUCKET
        else:
            start = int(lr)
        if end <= start:
            return 0
        c.execute("BEGIN IMMEDIATE")
        try:
            cur = c.execute(
                "INSERT OR REPLACE INTO samples_5m (proc_id, ts, n, cpu_avg, cpu_max, rss_avg, rss_max,"
                " gpu_mem_max, io_read, io_write)"
                " SELECT proc_id, (ts / ?) * ?, count(*), avg(cpu), max(cpu), CAST(avg(rss) AS INTEGER),"
                " max(rss), max(gpu_mem), avg(io_read), avg(io_write)"
                " FROM samples WHERE ts >= ? AND ts < ? GROUP BY proc_id, ts / ?",
                (BUCKET, BUCKET, start, end, BUCKET))
            n = cur.rowcount
            self._set_meta("last_rollup", end)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        self.rows_agg += max(n, 0)
        self.last_rollup = end
        return n

    def _delete(self, sql: str, args: tuple) -> int:
        cur = self.conn.execute(sql, args)
        return max(cur.rowcount, 0)

    def _drop_raw_before(self, t: int) -> int:
        lr = self.last_rollup or 0
        t = min((t // BUCKET) * BUCKET, lr)   # only rolled-up data, whole buckets
        n = self._delete("DELETE FROM samples WHERE ts < ?", (t,))
        self.rows_raw -= n
        return n

    def _drop_agg_before(self, t: int) -> int:
        n = self._delete("DELETE FROM samples_5m WHERE ts < ?", (t,))
        self.rows_agg -= n
        return n

    def _delete_orphans(self) -> int:
        n = self._delete("DELETE FROM procs WHERE NOT EXISTS (SELECT 1 FROM samples s WHERE s.proc_id = procs.id)"
                         " AND NOT EXISTS (SELECT 1 FROM samples_5m a WHERE a.proc_id = procs.id)", ())
        if n:
            self._ids.clear()
        return n

    def enforce_cap(self) -> dict:
        """Drop the oldest rolled-up raw day, else the oldest aggregate week, until the
        used pages are < 90 % of the cap; then vacuum. Returns what was dropped."""
        c = self.conn
        dropped = {"raw_days": 0, "agg_weeks": 0}
        target = int(self.cap_bytes * 0.9)
        if self.used_bytes() <= target and file_bytes(self.db_path) <= self.cap_bytes:
            return dropped
        for _ in range(10000):
            if self.used_bytes() <= target:
                break
            mn = c.execute("SELECT min(ts) FROM samples").fetchone()[0]
            n = 0
            if mn is not None and self.last_rollup is not None and mn < self.last_rollup:
                n = self._drop_raw_before((mn // DAY) * DAY + DAY)
                dropped["raw_days"] += 1 if n else 0
            if not n:
                amn = c.execute("SELECT min(ts) FROM samples_5m").fetchone()[0]
                if amn is None:
                    break
                n = self._drop_agg_before((amn // WEEK) * WEEK + WEEK)
                dropped["agg_weeks"] += 1 if n else 0
                if not n:
                    break
            self._delete_orphans()
        if dropped["raw_days"] or dropped["agg_weeks"]:
            log.warning("recorder over cap (%d bytes): dropped %s", self.cap_bytes, dropped)
        return dropped

    def housekeeping(self, now: int | None = None) -> dict:
        now = int(self.clock()) if now is None else now
        self._last_housekeeping = now
        out = {"rolled": self.rollup(now)}
        out["raw_deleted"] = self._drop_raw_before(now - RAW_RETENTION)
        out["agg_deleted"] = self._drop_agg_before(now - AGG_RETENTION)
        out["orphans"] = self._delete_orphans()
        out.update(self.enforce_cap())
        self.conn.execute("PRAGMA incremental_vacuum")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self._refresh_counts()
        return out

    # -- status --
    def status(self) -> dict:
        return {"enabled": True, "db_path": str(self.db_path), "db_bytes": file_bytes(self.db_path),
                "cap_bytes": self.cap_bytes, "oldest_raw": self.oldest_raw, "oldest_agg": self.oldest_agg,
                "last_sample": self.last_sample, "last_duration_ms": self.last_duration_ms,
                "rows_raw": self.rows_raw, "rows_agg": self.rows_agg, "procs": self.n_procs,
                # additive (beyond the documented fields): CPU time of the last cycle, rows in it, last error
                "last_cpu_ms": self.last_cpu_ms, "last_rows": self.last_rows, "error": self.last_error,
                "interval": self.interval}


# --- live top -------------------------------------------------------------------------

class LiveTop:
    """``/api/system/processes``: on-demand scan, cached ``LIVE_TTL`` seconds. Blocking:
    call ``get`` from an executor."""

    def __init__(self, *, scanner_factory: Callable[[], scan.Scanner] = scan.Scanner,
                 enricher: scan.Enricher | None = None,
                 gpus: Callable[[], Gpus | None] = lambda: None, pane_source: PaneSource = _no_panes,
                 prime_wait: float = LIVE_PRIME_WAIT) -> None:
        self._scanner_factory = scanner_factory
        self._scanner: scan.Scanner | None = None
        self.enricher = enricher or scan.Enricher()
        self._gpus_factory = gpus
        self._gpus: Gpus | None = None
        self._gpus_loaded = False
        self.pane_source = pane_source
        self.prime_wait = prime_wait
        self._lock = threading.Lock()
        self._snap: tuple[float, scan.Snapshot, dict | None] | None = None   # (monotonic, snap, per_pid gpu)

    def _scan(self, prime: bool = True) -> tuple[scan.Snapshot, dict | None]:
        if self._scanner is None:
            self._scanner = self._scanner_factory()
        if not self._gpus_loaded:
            self._gpus, self._gpus_loaded = self._gpus_factory(), True
        sc = self._scanner
        prev = sc.tracker.prev_uptime
        try:
            stale = prev is None or scan.read_uptime(sc.proc_root) - prev > LIVE_PRIME_AFTER
        except OSError:
            stale = True
        if stale and prime:
            sc.scan()
            if self.prime_wait:
                time.sleep(self.prime_wait)
        snap = sc.scan()
        self.enricher.prune(snap.procs)
        per_pid = self._gpus.per_pid() if self._gpus is not None else None
        return snap, per_pid

    def get(self, sort: str = "cpu", limit: int = 50, user: str | None = None, prime: bool = True) -> dict:
        """``prime=False`` (Projects, D59): never sleep for a fresh CPU interval; a stale
        scanner's CPU % is then averaged since its previous scan (0 on the very first)."""
        with self._lock:
            now = time.monotonic()
            if self._snap is None or now - self._snap[0] >= LIVE_TTL:
                snap, per_pid = self._scan(prime)
                self._snap = (time.monotonic(), snap, per_pid)
            _, snap, per_pid = self._snap
            procs = [p for p in snap.procs.values() if not p.kernel_thread]
            if user:
                uid = self.enricher.users.uid_of(user)
                procs = [p for p in procs if p.uid == uid] if uid is not None else []
            gtot = {pid: sum(d.values()) for pid, d in (per_pid or {}).items()}
            if sort == "rss":
                key = lambda p: (p.rss, snap.cpu.get(p.pid, 0.0))
            elif sort == "gpu":
                key = lambda p: (gtot.get(p.pid, 0), snap.cpu.get(p.pid, 0.0))
            else:
                key = lambda p: (snap.cpu.get(p.pid, 0.0), p.rss)
            top = sorted(procs, key=key, reverse=True)[:limit]
            try:
                panes = self.pane_source() or {}
            except Exception:
                panes = {}
            out = []
            for p in top:
                r = self.enricher.row(p, start_time=self._scanner.start_time(p), cpu=snap.cpu.get(p.pid, 0.0),
                                      gpu=(per_pid.get(p.pid, {}) if per_pid is not None else None),
                                      uptime=snap.uptime, interval=snap.interval, panes=panes, procs=snap.procs)
                out.append({
                    "pid": r.pid, "user": r.user, "name": r.name, "cmdline": r.cmdline[:scan.LIVE_CMDLINE_MAX],
                    "cpu": r.cpu, "rss": r.rss, "gpu_mem": r.gpu_mem, "gpus": r.gpus,
                    "start_time": r.start_time, "container": r.container,
                    "pane": _pane_ref(r) if r.pane_id else None,
                    "project": {"name": r.project, "guessed": r.project_guessed} if r.project else None,
                    "cwd": r.cwd,
                })
            return {"ts": round(snap.ts, 3), "interval": round(snap.interval, 3) if snap.interval else None,
                    "procs": out}


def _pane_ref(r: scan.Row) -> dict:
    """A live process's pane: id and target, and ``server`` when it is not the default server's."""
    d = {"id": r.pane_id, "target": r.pane_target}
    if r.pane_server is not None:
        d["server"] = r.pane_server
    return d


# --- app state -------------------------------------------------------------------------

def add_columns(conn: sqlite3.Connection) -> None:
    """Add the columns of ``ADDED_COLUMNS`` a database does not have yet (an older release made it)."""
    for table, col, kind in ADDED_COLUMNS:
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
            log.info("recorder DB: added %s.%s", table, col)


def panes_from_app(app) -> dict[int, tuple[str, str, str | None]]:
    """{pane_pid: (pane_id, target, server)} from every running TmuxModel (server None = the default one).

    Read from another thread: ``TmuxModel.refresh`` replaces ``model.panes`` with a new
    dict (one atomic attribute store), so iterating the old one is safe."""
    from ..tmux import watched_models
    out = {}
    for server, model in watched_models(app):
        panes = getattr(model, "panes", None)
        for p in list((panes or {}).values()):
            pp = p.get("pane_pid") or 0
            if pp > 0 and not p.get("dead"):
                out.setdefault(pp, (p["id"], p["target"], server))
    return out


class ProcsState:
    """Held on ``app.state.procs``; created lazily, started by the procs router lifespan."""

    def __init__(self, app=None, *, enabled: bool | None = None, db_path: Path | None = None,
                 cap_bytes: int | None = None) -> None:
        self.enabled = enabled_from_env() if enabled is None else enabled
        self.db_path = db_path or db_path_from_env()
        self.cap_bytes = cap_bytes or cap_from_env()
        source: PaneSource = (lambda: panes_from_app(app)) if app is not None else _no_panes
        self._gpus: Gpus | None = None
        self._gpus_lock = threading.Lock()
        containers, users = scan.ContainerResolver(), scan.UserNames()
        self.live = LiveTop(enricher=scan.Enricher(containers=containers, users=users),
                            gpus=self.gpus, pane_source=source)
        # Its own Enricher (the caches are keyed by process, and the live top prunes its own).
        self.swap = SwapView(enricher=scan.Enricher(containers=containers, users=users),
                             db_path=self.db_path if self.enabled else None)
        self.recorder: Recorder | None = None
        if self.enabled:
            self.recorder = Recorder(self.db_path, cap_bytes=self.cap_bytes,
                                     enricher=scan.Enricher(containers=containers, users=users),
                                     gpus=self.gpus, pane_source=source)

    def gpus(self) -> Gpus | None:
        """Shared NVML wrapper, initialised on first use (in a worker thread)."""
        with self._gpus_lock:
            if self._gpus is None:
                self._gpus = Gpus()
            return self._gpus if self._gpus.ok else None

    def start(self) -> None:
        if self.recorder is not None:
            self.recorder.start()

    def stop(self) -> None:
        if self.recorder is not None:
            self.recorder.stop()

    def status(self) -> dict:
        if self.recorder is None:
            return {"enabled": False, "db_path": str(self.db_path), "db_bytes": file_bytes(self.db_path),
                    "cap_bytes": self.cap_bytes, "oldest_raw": None, "oldest_agg": None,
                    "last_sample": None, "last_duration_ms": None, "rows_raw": 0, "rows_agg": 0, "procs": 0}
        return self.recorder.status()


def get_state(app) -> ProcsState:
    st = getattr(app.state, "procs", None)
    if st is None:
        st = app.state.procs = ProcsState(app)
    return st
