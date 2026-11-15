"""Read-only queries for the history routes (D29/D30).

Every call opens its own ``mode=ro`` connection (call from an executor). Inputs
are validated by the router; here everything goes through SQL parameters.

Raw/aggregate split (see ``recorder``): ``cutoff = min(bucket(min(samples.ts)),
meta.last_rollup)``. Data with ``ts < cutoff`` comes from ``samples_5m``, data with
``ts >= cutoff`` from ``samples``, so a range spanning both is neither missing
nor double counted. I/O totals = Σ rate × sample interval (30 s raw, n × 30 s
per 5-minute row): an estimate, since the rates are per-interval averages.
"""
from __future__ import annotations

import sqlite3
import urllib.parse
from pathlib import Path

from . import scan
from .recorder import BUCKET, INTERVAL, RAW_RETENTION

RAW_SERIES_MAX_SPAN = 3 * 86400
FAR_FUTURE = 1 << 62


class NotFound(Exception):
    pass


def connect_ro(path: Path) -> sqlite3.Connection:
    uri = "file:" + urllib.parse.quote(str(Path(path).resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.execute("PRAGMA query_only=1")
    conn.execute("PRAGMA busy_timeout=2000")
    conn.row_factory = sqlite3.Row
    return conn


def like_pattern(q: str) -> str:
    """Substring pattern for ``LIKE ? ESCAPE '\\'`` with ``%``/``_``/``\\`` escaped."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def cutoff(conn: sqlite3.Connection) -> int:
    mn = conn.execute("SELECT min(ts) FROM samples").fetchone()[0]
    lr = conn.execute("SELECT v FROM meta WHERE k='last_rollup'").fetchone()
    lr = int(lr[0]) if lr else None
    cands = []
    if mn is not None:
        cands.append((mn // BUCKET) * BUCKET)
    if lr is not None:
        cands.append(lr)
    if not cands:
        return 0    # nothing rolled up and no raw data
    if mn is None:
        return lr   # raw table empty: everything is in samples_5m
    return min(cands)


# Per-proc aggregates over [after, before), from both tables. Parameters:
# raw_lo, before, after, agg_hi (agg_hi = min(cutoff, before)).
AGG_CTE = f"""
agg AS (
  SELECT proc_id, sum(n) AS n, sum(cpu_sum) AS cpu_sum, max(cpu_max) AS cpu_max, max(rss_max) AS rss_max,
         max(gpu_max) AS gpu_max, sum(rd) AS rd, sum(wr) AS wr, sum(rd_n) AS rd_n
  FROM (
    SELECT proc_id, count(*) AS n, sum(cpu) AS cpu_sum, max(cpu) AS cpu_max, max(rss) AS rss_max,
           max(gpu_mem) AS gpu_max, sum(io_read) * {INTERVAL} AS rd, sum(io_write) * {INTERVAL} AS wr,
           count(io_read) AS rd_n
    FROM samples WHERE ts >= ? AND ts < ? {{proc_filter_s}} GROUP BY proc_id
    UNION ALL
    SELECT proc_id, sum(n), sum(cpu_avg * n), max(cpu_max), max(rss_max), max(gpu_mem_max),
           sum(io_read * n) * {INTERVAL}, sum(io_write * n) * {INTERVAL}, count(io_read)
    FROM samples_5m WHERE ts >= ? AND ts < ? {{proc_filter_a}} GROUP BY proc_id
  ) GROUP BY proc_id
)"""

HIST_COLS = """p.id, p.boot_id, p.pid, p.user, p.name, p.cmdline, p.cmd_key, p.start_time, p.first_seen,
  p.last_seen, p.cwd, p.container, p.pane_target, p.pane_server, p.project, p.project_guessed, p.gpus,
  agg.n, agg.cpu_sum, agg.cpu_max, agg.rss_max, agg.gpu_max, agg.rd, agg.wr, agg.rd_n"""


def hist_cols(conn: sqlite3.Connection) -> str:
    """HIST_COLS, with ``NULL AS pane_server`` on a database an older release made (the recorder adds the
    column when it opens the database; a read-only connection never does)."""
    have = {r[1] for r in conn.execute("PRAGMA table_info(procs)")}
    return HIST_COLS if "pane_server" in have else HIST_COLS.replace("p.pane_server", "NULL AS pane_server")


def _agg_params(conn, after: int, before: int) -> tuple[int, int, int, int]:
    cut = cutoff(conn)
    return max(after, cut), before, after, min(cut, before)


class _Alive:
    """alive = same boot and the pid still has the same start time."""

    def __init__(self, proc_root: str = "/proc") -> None:
        self.proc_root = proc_root
        try:
            self.boot_id = scan.read_boot_id(proc_root)
            self.btime = scan.read_btime(proc_root)
        except OSError:
            self.boot_id, self.btime = None, 0

    def __call__(self, boot_id: str, pid: int, start_time: float) -> bool:
        if boot_id != self.boot_id:
            return False
        try:
            with open(f"{self.proc_root}/{pid}/stat", "rb") as f:
                p = scan.parse_stat_full(pid, f.read(), 0)
        except OSError:
            return False
        return p is not None and abs(self.btime + p.start_ticks / scan.CLK_TCK - start_time) < 0.02


def _hist(row: sqlite3.Row, alive: _Alive) -> dict:
    n = row["n"] or 0
    return {
        "id": row["id"], "pid": row["pid"], "user": row["user"], "name": row["name"],
        "cmdline": row["cmdline"], "cmd_key": row["cmd_key"], "start_time": row["start_time"],
        "first_seen": row["first_seen"], "last_seen": row["last_seen"],
        "alive": alive(row["boot_id"], row["pid"], row["start_time"]),
        "cwd": row["cwd"], "container": row["container"], "pane_target": row["pane_target"],
        "project": row["project"], "project_guessed": bool(row["project_guessed"]),
        "gpus": [int(x) for x in row["gpus"].split(",") if x],
        "cpu_avg": round(row["cpu_sum"] / n, 2) if n else 0.0,
        "cpu_max": round(row["cpu_max"] or 0.0, 2), "rss_max": row["rss_max"] or 0,
        "gpu_mem_max": row["gpu_max"],
        "io_read": round(row["rd"]) if row["rd_n"] else None,
        "io_write": round(row["wr"]) if row["rd_n"] else None,
        "samples": n,
    } | ({"pane_server": row["pane_server"]} if row["pane_server"] is not None else {})


SORTS = {
    "cpu": "agg.cpu_sum / agg.n DESC, p.id DESC",
    "rss": "agg.rss_max DESC, p.id DESC",
    "gpu": "agg.gpu_max IS NULL, agg.gpu_max DESC, p.id DESC",
    "last": "p.last_seen DESC, p.id DESC",
}


def search(db: Path, *, after: int, before: int, q: str | None = None, user: str | None = None,
           project: str | None = None, gpu: str | None = None, container: str | None = None,
           sort: str = "cpu", limit: int = 50, offset: int = 0, proc_root: str = "/proc") -> dict:
    where, args = ["p.last_seen >= ?", "p.first_seen < ?"], [after - int(INTERVAL), before]
    if q:
        where.append("p.cmdline LIKE ? ESCAPE '\\'")
        args.append(like_pattern(q))
    if user:
        where.append("p.user = ?")
        args.append(user)
    if project:
        where.append("p.project = ?")
        args.append(project)
    if container:
        where.append("p.container = ?")
        args.append(container)
    if gpu == "any":
        where.append("p.gpus != ''")
    elif gpu is not None:
        where.append("(',' || p.gpus || ',') LIKE ?")
        args.append(f"%,{int(gpu)},%")
    cand = "SELECT p.id FROM procs p WHERE " + " AND ".join(where)
    pf = "AND proc_id IN (SELECT id FROM cand)"
    conn = connect_ro(db)
    try:
        aparams = _agg_params(conn, after, before)
        cte = f"WITH cand AS ({cand}), " + AGG_CTE.format(proc_filter_s=pf, proc_filter_a=pf)
        base = f"{cte} SELECT {{cols}} FROM agg JOIN procs p ON p.id = agg.proc_id WHERE agg.n > 0"
        total = conn.execute(base.format(cols="count(*)"), (*args, *aparams)).fetchone()[0]
        rows = conn.execute(base.format(cols=hist_cols(conn)) + f" ORDER BY {SORTS[sort]} LIMIT ? OFFSET ?",
                            (*args, *aparams, limit, offset)).fetchall()
        alive = _Alive(proc_root)
        return {"total": total, "procs": [_hist(r, alive) for r in rows]}
    finally:
        conn.close()


def _one(conn, proc_id: int, after: int, before: int, alive: _Alive) -> dict:
    p = conn.execute("SELECT * FROM procs WHERE id = ?", (proc_id,)).fetchone()
    if p is None:
        raise NotFound(proc_id)
    pf = "AND proc_id = ?"
    cte = "WITH " + AGG_CTE.format(proc_filter_s=pf, proc_filter_a=pf)
    a, b, c, d = _agg_params(conn, after, before)
    row = conn.execute(f"{cte} SELECT {hist_cols(conn)} FROM procs p LEFT JOIN agg ON agg.proc_id = p.id"
                       " WHERE p.id = ?", (a, b, proc_id, c, d, proc_id, proc_id)).fetchone()
    return _hist(row, alive)


def proc_detail(db: Path, proc_id: int, *, after: int, before: int, now: int,
                proc_root: str = "/proc", own_range: bool = False) -> dict:
    """``own_range``: no range given → the process's own lifetime (± one interval),
    so a process that ended days ago doesn't open on an empty last-24 h window."""
    conn = connect_ro(db)
    try:
        if own_range:
            life = conn.execute("SELECT first_seen, last_seen FROM procs WHERE id = ?", (proc_id,)).fetchone()
            if life is not None:
                after, before = int(life[0]) - 30, min(int(life[1]) + 30, now)
        alive = _Alive(proc_root)
        proc = _one(conn, proc_id, after, before, alive)
        raw = after >= now - RAW_RETENTION and before - after <= RAW_SERIES_MAX_SPAN
        return {"proc": proc, "series": series(conn, proc_id, after, before, raw=raw)}
    finally:
        conn.close()


def series(conn, proc_id: int, after: int, before: int, *, raw: bool) -> dict:
    if raw:
        rows = conn.execute("SELECT ts, cpu, rss, gpu_mem, io_read, io_write FROM samples"
                            " WHERE proc_id = ? AND ts >= ? AND ts < ? ORDER BY ts",
                            (proc_id, after, before)).fetchall()
        return {"resolution": 30, "ts": [r[0] for r in rows], "cpu": [r[1] for r in rows],
                "rss": [r[2] for r in rows], "gpu_mem": [r[3] for r in rows],
                "io_read": [r[4] for r in rows], "io_write": [r[5] for r in rows]}
    cut = cutoff(conn)
    a0 = (after // BUCKET) * BUCKET
    rows = conn.execute(
        "SELECT ts, cpu_avg, rss_avg, gpu_mem_max, io_read, io_write, cpu_max, rss_max FROM samples_5m"
        " WHERE proc_id = ? AND ts >= ? AND ts < ?"
        " UNION ALL"
        " SELECT (ts / ?) * ? AS b, avg(cpu), CAST(avg(rss) AS INTEGER), max(gpu_mem), avg(io_read),"
        " avg(io_write), max(cpu), max(rss) FROM samples WHERE proc_id = ? AND ts >= ? AND ts < ?"
        " GROUP BY b ORDER BY 1",
        (proc_id, a0, min(cut, before), BUCKET, BUCKET, proc_id, max(a0, cut), before)).fetchall()
    rnd = lambda v: None if v is None else round(v, 2)
    return {"resolution": 300, "ts": [r[0] for r in rows], "cpu": [rnd(r[1]) for r in rows],
            "rss": [r[2] for r in rows], "gpu_mem": [r[3] for r in rows],
            "io_read": [rnd(r[4]) for r in rows], "io_write": [rnd(r[5]) for r in rows],
            "cpu_max": [rnd(r[6]) for r in rows], "rss_max": [r[7] for r in rows]}


def runs(db: Path, *, cmd_key: str, after: int, before: int, limit: int = 50, proc_root: str = "/proc") -> dict:
    conn = connect_ro(db)
    try:
        pf = "AND proc_id IN (SELECT id FROM cand)"
        cand = "SELECT id FROM procs WHERE cmd_key = ? AND last_seen >= ? AND first_seen < ?"
        cte = f"WITH cand AS ({cand}), " + AGG_CTE.format(proc_filter_s=pf, proc_filter_a=pf)
        rows = conn.execute(
            f"{cte} SELECT {hist_cols(conn)} FROM agg JOIN procs p ON p.id = agg.proc_id WHERE agg.n > 0"
            " ORDER BY p.start_time DESC, p.id DESC LIMIT ?",
            (cmd_key, after - int(INTERVAL), before, *_agg_params(conn, after, before), limit)).fetchall()
        alive = _Alive(proc_root)
        return {"runs": [_hist(r, alive) for r in rows]}
    finally:
        conn.close()


def facets(db: Path, *, after: int, before: int) -> dict:
    conn = connect_ro(db)
    try:
        rng = (after - int(INTERVAL), before)
        out = {}
        for key, col in (("users", "user"), ("projects", "project"), ("containers", "container")):
            rows = conn.execute(f"SELECT DISTINCT {col} FROM procs WHERE last_seen >= ? AND first_seen < ?"
                                f" AND {col} IS NOT NULL ORDER BY {col} LIMIT 500", rng).fetchall()
            out[key] = [r[0] for r in rows]
        return out
    finally:
        conn.close()
