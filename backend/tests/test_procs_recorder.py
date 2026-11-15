"""Recorder (D29): writes, identity, rollup, retention, cap, restart, thread lifecycle."""
import os
import sqlite3
import time
from pathlib import Path

import pytest

from panescope.procs import recorder as rec_mod
from panescope.procs import scan
from panescope.procs.gpu import Gpus
from panescope.procs.recorder import BUCKET, DAY, Recorder
from panescope.procs.scan import GIB, CLK_TCK, Row
from tests.procfake import BOOT_ID, FakeNv, FakeProc

T0 = 1_780_000_200   # a bucket boundary (divisible by 300)


def mkrow(pid, *, start_ticks=100, cpu=1.0, rss=1000, gpu_mem=0, gpus=(), user="alice", cmd="python train.py",
          io=(None, None), project=None, guessed=False, container=None, cwd=None, pane=None):
    return Row(pid=pid, ppid=1, start_time=1_700_000_000 + start_ticks / CLK_TCK, start_ticks=start_ticks,
               uid=2000, user=user, name=cmd.split()[0], cmdline=cmd, cmd_key=cmd, cpu=cpu, rss=rss,
               gpu_mem=gpu_mem, gpus=list(gpus), cwd=cwd, io_read=io[0], io_write=io[1], container=container,
               pane_id=pane[0] if pane else None, pane_target=pane[1] if pane else None,
               project=project, project_guessed=guessed)


@pytest.fixture
def rec(tmp_path):
    r = Recorder(tmp_path / "data" / "rec.sqlite", gpus=None)
    r.open()
    yield r
    r.close()


def q(r, sql, *args):
    return r.conn.execute(sql, args).fetchall()


def test_schema_and_pragmas(rec, tmp_path):
    assert (tmp_path / "data").is_dir()
    assert q(rec, "PRAGMA auto_vacuum")[0][0] == 2          # INCREMENTAL
    assert q(rec, "PRAGMA journal_mode")[0][0] == "wal"
    assert q(rec, "SELECT v FROM meta WHERE k='schema_version'") == [("1",)]
    tables = {r[0] for r in q(rec, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"procs", "samples", "samples_5m", "meta"} <= tables


def test_write_upserts_and_identity(rec):
    rec.write(T0, [mkrow(10, cpu=50), mkrow(11)], BOOT_ID)
    rec.write(T0 + 30, [mkrow(10, cpu=60)], BOOT_ID)
    # pid 10 reused by a new process (different start time) → a new identity
    rec.write(T0 + 60, [mkrow(10, start_ticks=9999, cmd="sleep 1")], BOOT_ID)
    procs = q(rec, "SELECT id, pid, start_time, first_seen, last_seen, cmd_key FROM procs ORDER BY id")
    assert len(procs) == 3
    assert procs[0][1:] == (10, 1_700_000_001.0, T0, T0 + 30, "python train.py")
    assert procs[2][1] == 10 and procs[2][5] == "sleep 1" and procs[2][0] != procs[0][0]
    assert q(rec, "SELECT count(*) FROM samples WHERE proc_id=?", procs[0][0]) == [(2,)]
    assert rec.rows_raw == 4 and rec.last_sample == T0 + 60


def test_mutable_fields_update_and_project_priority(rec):
    rec.write(T0, [mkrow(10, project="solo", guessed=False, cwd="/a", gpus=[0])], BOOT_ID)
    rec.write(T0 + 30, [mkrow(10, project="other", guessed=True, cwd=None, gpus=[1],
                              container="web", pane=("%1", "s:0.0"))], BOOT_ID)
    row = q(rec, "SELECT cwd, container, pane_id, pane_target, project, project_guessed, gpus FROM procs")[0]
    assert row == ("/a", "web", "%1", "s:0.0", "solo", 0, "0,1")
    rec._ids.clear()   # as after a restart: values come back through RETURNING
    rec.write(T0 + 60, [mkrow(10, project="solo", gpus=[])], BOOT_ID)
    assert q(rec, "SELECT gpus, last_seen FROM procs")[0] == ("0,1", T0 + 60)


def test_restart_on_existing_db(tmp_path):
    path = tmp_path / "rec.sqlite"
    r1 = Recorder(path, gpus=None)
    r1.open()
    r1.write(T0, [mkrow(10), mkrow(11)], BOOT_ID)
    r1.housekeeping(T0 + 600)
    r1.close()
    r2 = Recorder(path, gpus=None)
    r2.open()
    assert (r2.rows_raw, r2.rows_agg, r2.n_procs, r2.last_sample) == (2, 2, 2, T0)
    r2.write(T0 + 30, [mkrow(10)], BOOT_ID)
    assert q(r2, "SELECT count(*) FROM procs") == [(2,)]          # same identity, no duplicate
    assert q(r2, "SELECT last_seen FROM procs WHERE pid=10") == [(T0 + 30,)]
    r2.close()


def test_rollup_correctness(rec):
    # bucket T0: 3 samples of pid 10; bucket T0+300: 1 sample; bucket T0+600 incomplete at now
    for i, (cpu, rss, gm, io) in enumerate([(10, 100, 5, (100.0, 0.0)), (20, 300, 7, (None, None)),
                                            (60, 200, None, (300.0, 30.0))]):
        rec.write(T0 + i * 30, [mkrow(10, cpu=cpu, rss=rss, gpu_mem=gm, io=io)], BOOT_ID)
    rec.write(T0 + 300, [mkrow(10, cpu=5, rss=50)], BOOT_ID)
    rec.write(T0 + 600, [mkrow(10, cpu=1, rss=1)], BOOT_ID)
    n = rec.rollup(T0 + 650)
    assert n == 2
    rows = q(rec, "SELECT ts, n, cpu_avg, cpu_max, rss_avg, rss_max, gpu_mem_max, io_read, io_write"
                  " FROM samples_5m ORDER BY ts")
    assert rows[0] == (T0, 3, 30.0, 60.0, 200, 300, 7, 200.0, 15.0)
    assert rows[1] == (T0 + 300, 1, 5.0, 5.0, 50, 50, 0, None, None)
    assert q(rec, "SELECT v FROM meta WHERE k='last_rollup'") == [(str(T0 + 600),)]
    assert rec.rollup(T0 + 650) == 0                    # idempotent: nothing new
    rec.write(T0 + 630, [mkrow(10, cpu=3, rss=3)], BOOT_ID)
    assert rec.rollup(T0 + 900) == 1
    assert q(rec, "SELECT n, cpu_avg FROM samples_5m WHERE ts=?", T0 + 600) == [(2, 2.0)]


def test_retention_and_orphans(rec):
    now = T0 + 400 * DAY
    old_raw = now - 31 * DAY
    rec.write(old_raw, [mkrow(10)], BOOT_ID)                     # raw, 31 days old
    rec.write(now - 366 * DAY, [mkrow(11)], BOOT_ID)             # 366 days old: agg too old
    rec.write(now - 10, [mkrow(12)], BOOT_ID)                    # fresh
    out = rec.housekeeping(now)
    assert out["rolled"] == 3
    assert q(rec, "SELECT pid FROM procs p JOIN samples s ON s.proc_id = p.id") == [(12,)]
    assert {r[0] for r in q(rec, "SELECT p.pid FROM procs p JOIN samples_5m a ON a.proc_id = p.id")} == {10, 12}
    assert {r[0] for r in q(rec, "SELECT pid FROM procs")} == {10, 12}   # 11 had no samples left → deleted
    assert out["orphans"] == 1
    assert rec.n_procs == 2 and rec.rows_raw == 1 and rec.rows_agg == 2


def test_raw_never_deleted_before_rollup(rec):
    now = T0 + 40 * DAY
    rec.write(now - 35 * DAY, [mkrow(10)], BOOT_ID)
    rec._set_meta("last_rollup", now - 36 * DAY)   # pretend the rollup lags behind
    rec.last_rollup = now - 36 * DAY
    assert rec._drop_raw_before(now - 30 * DAY) == 0
    assert q(rec, "SELECT count(*) FROM samples") == [(1,)]


def test_cap_drops_oldest_raw_days_then_agg(tmp_path):
    r = Recorder(tmp_path / "rec.sqlite", gpus=None, cap_bytes=1 << 40)
    r.open()
    start = (T0 // DAY) * DAY
    pids = list(range(100, 160))
    for d in range(4):             # 4 days, every 10 minutes, 60 procs
        for k in range(0, DAY, 600):
            r.write(start + d * DAY + k, [mkrow(p, cpu=p % 7, rss=p * 1000, cmd=f"cmd {p} " + "x" * 80)
                                          for p in pids], BOOT_ID)
    now = start + 4 * DAY
    r.housekeeping(now)
    full = r.used_bytes()
    raw_before = r.rows_raw
    r.cap_bytes = int(full * 0.85)   # raw ≈ agg here (10-min samples): dropping raw days suffices
    out = r.housekeeping(now)
    assert out["raw_days"] >= 1
    assert r.used_bytes() <= int(r.cap_bytes * 0.9)
    mn = q(r, "SELECT min(ts) FROM samples")[0][0]
    assert mn is None or mn >= start + DAY                 # the oldest day went first
    assert q(r, "SELECT min(ts) FROM samples_5m")[0][0] == start   # aggregates kept while raw remains
    assert r.rows_raw < raw_before
    assert r.rows_raw == q(r, "SELECT count(*) FROM samples")[0][0]
    # tiny cap: everything rolled up is dropped, raw first, then aggregate weeks; no endless loop
    r.cap_bytes = 4096
    out = r.housekeeping(now)
    assert q(r, "SELECT count(*) FROM samples WHERE ts < ?", r.last_rollup) == [(0,)]
    assert q(r, "SELECT count(*) FROM samples_5m") == [(0,)]
    assert q(r, "SELECT count(*) FROM procs") == [(0,)]
    assert r.rows_agg == 0
    size_before_vacuum = rec_mod.file_bytes(r.db_path)
    r.close()
    assert rec_mod.file_bytes(r.db_path) <= size_before_vacuum


def test_cycle_with_fake_proc(tmp_path):
    fp = FakeProc(tmp_path / "proc", uptime=1000.0)
    fp.add(10, comm="train", ticks=0, rss=2 * GIB, argv=["python", "train.py"])
    fp.add(11, comm="idle", ticks=0, rss=1000)
    fp.add(12, comm="kworker", ppid=2, argv=[])
    fp.add(13, comm="gpu", ticks=0, rss=1000)
    fp.add(99, comm="panescope", ticks=0)
    nv = FakeNv(compute={0: [(13, 1 << 30)], 1: []})
    clock = iter(range(T0, T0 + 10_000, 30))
    r = Recorder(tmp_path / "rec.sqlite", scanner=scan.Scanner(str(fp.root)),
                 enricher=scan.Enricher(proc_root=str(fp.root), containers=scan.ContainerResolver(lambda: "")),
                 gpus=lambda: Gpus(nv), clock=lambda: next(clock), skip_pids=(99,),
                 pane_source=lambda: {10: ("%5", "main:0.1")})
    r.open()
    assert r.cycle() == 0                       # primes the CPU deltas
    fp.set_uptime(1030.0)
    fp.set_ticks(10, 15 * CLK_TCK)              # 50 %
    n = r.cycle()
    rows = q(r, "SELECT p.pid, s.cpu, s.rss, s.gpu_mem, p.gpus, p.pane_id FROM samples s"
                " JOIN procs p ON p.id = s.proc_id ORDER BY p.pid")
    assert n == 3 and [x[0] for x in rows] == [10, 11, 13]     # top-N keeps 11; 12 kthread, 99 self
    assert rows[0][1] == pytest.approx(50.0) and rows[0][5] == "%5"
    assert rows[2][3] == 1 << 30 and rows[2][4] == "0"
    st = r.status()
    assert st["enabled"] and st["procs"] == 3 and st["rows_raw"] == 3 and st["last_duration_ms"] is not None
    r.close()


def test_thread_start_stop(tmp_path):
    fp = FakeProc(tmp_path / "proc")
    fp.add(10, rss=2 * GIB)
    r = Recorder(tmp_path / "rec.sqlite", interval=0.05, scanner=scan.Scanner(str(fp.root)),
                 enricher=scan.Enricher(proc_root=str(fp.root), containers=scan.ContainerResolver(lambda: "")),
                 gpus=None, clock=iter(range(T0, T0 + 10**6, 30)).__next__)
    up = [1000.0]

    def tick():
        up[0] += 30
        fp.set_uptime(up[0])

    orig = r.scanner.scan
    r.scanner.scan = lambda: (tick(), orig())[1]
    r.start()
    deadline = time.monotonic() + 5
    while r.rows_raw < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    r.stop()
    assert r.rows_raw >= 2 and r.conn is None and r.last_error is None
    with sqlite3.connect(tmp_path / "rec.sqlite") as c:
        assert c.execute("SELECT count(*) FROM samples").fetchone()[0] >= 2


def test_env_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("PANESCOPE_RECORDER_DB", str(tmp_path / "x.sqlite"))
    monkeypatch.setenv("PANESCOPE_RECORDER_CAP_BYTES", "12345")
    monkeypatch.setenv("PANESCOPE_RECORDER", "0")
    st = rec_mod.ProcsState()
    assert (st.enabled, st.db_path, st.cap_bytes, st.recorder) == (False, tmp_path / "x.sqlite", 12345, None)
    assert st.status()["enabled"] is False
    monkeypatch.delenv("PANESCOPE_RECORDER_DB")
    assert rec_mod.db_path_from_env() == Path(os.environ["XDG_STATE_HOME"]) / "panescope" / "recorder.sqlite"


# --- the pane's server: an added column, readable by the release before it -----------------

# The previous release's statements (before ``pane_server``), kept verbatim: a rollback runs
# them on a database this release made.
PREV_INSERT = ("INSERT INTO procs (boot_id, pid, start_time, uid, user, name, cmdline, cmd_key, cwd,"
               " container, pane_id, pane_target, project, project_guessed, first_seen, last_seen, gpus)"
               " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
               " ON CONFLICT(boot_id, pid, start_time) DO UPDATE SET last_seen=excluded.last_seen"
               " RETURNING id, cwd, container, pane_id, pane_target, project, project_guessed, gpus")
PREV_UPDATE = ("UPDATE procs SET cwd=?, container=?, pane_id=?, pane_target=?, project=?,"
               " project_guessed=?, gpus=?, last_seen=? WHERE id=?")
PREV_HIST_COLS = """p.id, p.boot_id, p.pid, p.user, p.name, p.cmdline, p.cmd_key, p.start_time, p.first_seen,
  p.last_seen, p.cwd, p.container, p.pane_target, p.project, p.project_guessed, p.gpus"""


def _prev_db(path):
    """A database as the previous release made it: SCHEMA (unchanged since) without the added columns."""
    conn = sqlite3.connect(path, isolation_level=None)
    conn.executescript(rec_mod.SCHEMA)
    conn.execute("INSERT INTO meta(k, v) VALUES ('schema_version', '1')")
    conn.execute(PREV_INSERT, (BOOT_ID, 10, 1.0, 2000, "alice", "python", "python a.py", "python a.py", "/a",
                               None, "%1", "s:0.0", None, 0, T0, T0, "")).fetchall()
    conn.execute("INSERT INTO samples VALUES (1, ?, 5.0, 100, NULL, NULL, NULL)", (T0,))
    conn.close()


def _cols(conn):
    return {r[1] for r in conn.execute("PRAGMA table_info(procs)")}


def test_pane_server_written_and_follows_the_pane(rec):
    rec.write(T0, [mkrow(10, pane=("%0", "s:0.0"))], BOOT_ID)
    r = mkrow(11, pane=("%0", "x:0.0"))
    r.pane_server = "other"
    rec.write(T0, [r], BOOT_ID)
    assert q(rec, "SELECT pid, pane_id, pane_server FROM procs ORDER BY pid") == [(10, "%0", None),
                                                                                (11, "%0", "other")]
    rec._ids.clear()   # after a restart the cached signature comes back through RETURNING
    rec.write(T0 + 30, [mkrow(11)], BOOT_ID)          # no pane this cycle: the old pane and server stay
    assert q(rec, "SELECT pane_id, pane_server FROM procs WHERE pid=11") == [("%0", "other")]
    rec.write(T0 + 60, [mkrow(11, pane=("%4", "d:0.0"))], BOOT_ID)   # moved to a default-server pane
    assert q(rec, "SELECT pane_id, pane_server FROM procs WHERE pid=11") == [("%4", None)]


def test_old_database_opened_and_migrated(tmp_path):
    from panescope.procs import history
    path = tmp_path / "rec.sqlite"
    _prev_db(path)
    # read-only before the recorder ever opened it: the server reads as absent, nothing changes
    out = history.search(path, after=T0 - 60, before=T0 + 60)
    assert out["total"] == 1 and "pane_server" not in out["procs"][0]
    assert "pane_server" not in _cols(sqlite3.connect(path))
    r = Recorder(path, gpus=None)
    r.open()
    try:
        assert "pane_server" in _cols(r.conn)
        assert q(r, "SELECT pid, pane_id, pane_target, pane_server FROM procs") == [(10, "%1", "s:0.0", None)]
        assert q(r, "SELECT v FROM meta WHERE k='schema_version'") == [("1",)]   # unchanged: rollback-safe
        assert (r.n_procs, r.rows_raw) == (1, 1)
        row = mkrow(12, pane=("%0", "x:0.0"))
        row.pane_server = "other"
        r.write(T0 + 30, [mkrow(10), row], BOOT_ID)
    finally:
        r.close()
    r = Recorder(path, gpus=None)   # a second open adds nothing twice
    r.open()
    r.close()
    out = history.search(path, after=T0 - 60, before=T0 + 60)
    by = {p["pid"]: p for p in out["procs"]}
    assert by[12]["pane_server"] == "other" and "pane_server" not in by[10]


def test_new_database_read_by_the_previous_release(tmp_path):
    """The previous release opens a database with the added column, writes to it and reads it back."""
    path = tmp_path / "rec.sqlite"
    r = Recorder(path, gpus=None)
    r.open()
    row = mkrow(12, pane=("%0", "x:0.0"))
    row.pane_server = "other"
    r.write(T0, [mkrow(10, pane=("%1", "s:0.0")), row], BOOT_ID)
    r.close()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.executescript(rec_mod.SCHEMA)                               # its open()
    assert conn.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone() == ("1",)   # its check
    rid = conn.execute(PREV_INSERT, (BOOT_ID, 13, 2.0, 2000, "bob", "sleep", "sleep 9", "sleep 9", None, None,
                                     "%2", "t:0.0", None, 0, T0 + 30, T0 + 30, "")).fetchone()[0]
    conn.execute(PREV_UPDATE, ("/b", None, "%3", "t:1.0", None, 0, "", T0 + 30, rid))
    got = conn.execute(f"SELECT {PREV_HIST_COLS} FROM procs p ORDER BY p.pid").fetchall()
    assert [(g[2], g[12]) for g in got] == [(10, "s:0.0"), (12, "x:0.0"), (13, "t:1.0")]
    assert conn.execute("SELECT pane_server FROM procs ORDER BY pid").fetchall() == [(None,), ("other",), (None,)]
    conn.close()
