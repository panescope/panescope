"""Scan store (D42): schema, crash recovery, retention with fake clocks, cap, LRU, compare, trend."""
import datetime
import os

import pytest

from panescope.storage import scan as scan_mod
from panescope.storage import store as store_mod
from panescope.storage.store import DAY, Store, dir_size_rows, slug

MIB = 1 << 20
NOW = int(datetime.datetime(2026, 11, 8, 12, 0).timestamp())   # a Sunday


def mknode(name, size, kids=(), k="d", files=1):
    n = {"n": name, "k": k, "s": size, "f": files, "d": len(kids), "t": 1}
    if kids:
        n["c"] = list(kids)
    return n


def add_scan(st: Store, mount: str, ts: int, *, status="ok", size=200 * MIB, with_tree=True) -> int:
    sid = st.insert_scan(mount, "schedule", status=status, started=ts - 60, finished=ts)
    if with_tree:
        rel = st.tree_rel(mount, sid)
        root = mknode(mount, size, [mknode("a", size, [mknode("b", size)])])
        scan_mod.write_tree(str(st.tree_abs(rel)), mount, sid, root, [])
        st.update_scan(sid, tree_file=rel)
        st.insert_dir_sizes(sid, dir_size_rows(root, mount))
    return sid


@pytest.fixture
def st(tmp_path):
    s = Store(tmp_path / "storage", clock=lambda: NOW)
    s.open()
    yield s
    s.close()


def test_schema(st, tmp_path):
    c = st.conn
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()[0] == "1"
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"scans", "dir_sizes", "meta"} <= tables
    assert (tmp_path / "storage" / "trees").is_dir()


def test_slug():
    assert slug("/") == "root" and slug("/scratch") == "_scratch" and slug("/srv/media") == "_srv_media"


def test_crash_recovery(st):
    a = st.insert_scan("/scratch", "schedule")
    b = add_scan(st, "/scratch", NOW)
    assert st.recover() == 1
    ra = st.get_scan(a)
    assert ra["status"] == "failed" and ra["reason"] == "backend restarted" and ra["finished"] == NOW
    assert st.get_scan(b)["status"] == "ok"


def test_insert_rejects_unknown_columns(st):
    with pytest.raises(KeyError):
        st.insert_scan("/", "x", bogus=1)
    with pytest.raises(KeyError):
        st.update_scan(1, id=5)


def test_last_and_last_by_mount(st):
    a = add_scan(st, "/scratch", NOW - 100)
    b = st.insert_scan("/scratch", "x", status="failed", started=NOW - 10, finished=NOW - 5)
    last, ok = st.last_by_mount()
    assert last["/scratch"]["id"] == b and ok["/scratch"]["id"] == a
    assert st.last("/scratch", ok=True, with_tree=True)["id"] == a
    assert st.last("/nope") is None


def test_dir_sizes_depth_and_threshold():
    root = mknode("/m", 900 * MIB, [mknode("big", 500 * MIB, [mknode("l2", 300 * MIB, [mknode("l3", 300 * MIB, [
        mknode("l4", 300 * MIB, [mknode("l5", 300 * MIB)])])])]), mknode("small", 10 * MIB),
        mknode("f", 400 * MIB, k="f")])
    rows = dict((p, s) for p, s, _ in dir_size_rows(root, "/m"))
    assert set(rows) == {"/m", "/m/big", "/m/big/l2", "/m/big/l2/l3", "/m/big/l2/l3/l4"}
    root2 = mknode("/", 200 * MIB, [mknode("var", 200 * MIB)])
    assert {p for p, _, _ in dir_size_rows(root2, "/")} == {"/", "/var"}


def test_trend(st):
    for d in range(5):
        add_scan(st, "/scratch", NOW - d * DAY, size=(200 + d) * MIB)
    pts = st.trend("/scratch", "/scratch/a", NOW - 3 * DAY - 1, NOW + 1)
    assert [p["size"] for p in pts] == [203 * MIB, 202 * MIB, 201 * MIB, 200 * MIB]
    assert pts[0]["ts"] < pts[-1]["ts"] and pts[0]["files"] == 1
    assert st.trend("/srv", "/scratch/a", 0, NOW + 1) == []


def test_compare_scan(st):
    ids = {d: add_scan(st, "/m", NOW - d * 3600) for d in (0, 10, 21, 24 * 7, 24 * 30)}
    viewed = st.get_scan(ids[0])
    assert st.compare_scan(viewed, "prev")["id"] == ids[10]
    assert st.compare_scan(viewed, "1d")["id"] == ids[21]
    assert st.compare_scan(viewed, "7d")["id"] == ids[24 * 7]
    assert st.compare_scan(viewed, "30d")["id"] == ids[24 * 30]
    assert st.compare_scan(st.get_scan(ids[24 * 30]), "prev") is None
    assert st.compare_scan(st.get_scan(ids[24 * 7]), "30d") is None


def test_lru(st, monkeypatch):
    ids = [add_scan(st, "/m", NOW - i) for i in range(6)]
    calls = []
    real = store_mod.gzip.open
    monkeypatch.setattr(store_mod.gzip, "open", lambda *a, **k: calls.append(a[0]) or real(*a, **k))
    for i in ids[:4]:
        st.load_tree(st.get_scan(i))
    for i in ids[:4]:
        st.load_tree(st.get_scan(i))
    assert len(calls) == 4
    st.load_tree(st.get_scan(ids[4]))          # evicts ids[0]
    st.load_tree(st.get_scan(ids[0]))
    assert len(calls) == 6


def test_retention(st):
    mount = "/scratch"
    recent = [add_scan(st, mount, NOW - d * DAY) for d in range(0, 14)]
    # older than 14 days: daily scans for 3 ISO weeks (days 15..35)
    older = {d: add_scan(st, mount, NOW - d * DAY) for d in range(15, 36)}
    failed_old = st.insert_scan(mount, "x", status="failed", started=NOW - 20 * DAY, finished=NOW - 20 * DAY)
    year_old = add_scan(st, mount, NOW - 370 * DAY)
    ancient = add_scan(st, mount, NOW - 800 * DAY)
    res = st.housekeeping(NOW)
    kept = {r["id"] for r in st.scans(mount, 500) if r["tree_file"]}
    assert set(recent) <= kept
    weekly_kept = {d for d, i in older.items() if i in kept}
    # one per ISO week: the newest (the Sunday, as NOW is a Sunday and weeks end on Sunday)
    weeks = {}
    for d in older:
        wk = datetime.date.fromtimestamp(NOW - d * DAY).isocalendar()[:2]
        weeks.setdefault(wk, []).append(d)
    assert weekly_kept == {min(ds) for ds in weeks.values()}
    assert year_old not in kept and ancient not in kept
    assert st.get_scan(failed_old)["status"] == "failed"     # rows are kept forever
    for i in set(older.values()) - kept:
        assert not st.tree_abs(st.tree_rel(mount, i)).exists()
    assert res["dropped_trees"] == len(older) - len(weekly_kept) + 2
    # dir_sizes: 2 years
    n = lambda sid: st.conn.execute("SELECT count(*) FROM dir_sizes WHERE scan_id=?", (sid,)).fetchone()[0]
    assert n(year_old) == 3 and n(ancient) == 0


def test_orphan_tree_files_removed(st):
    sid = add_scan(st, "/m", NOW)
    orphan = st.trees / slug("/m") / "999.json.gz"
    orphan.write_bytes(b"x")
    tmp = st.trees / slug("/m") / "1000.json.gz.tmp"
    tmp.write_bytes(b"x")
    running = st.insert_scan("/m", "x")
    live_tmp = st.trees / slug("/m") / f"{running}.json.gz.tmp"
    live_tmp.write_bytes(b"x")
    st.housekeeping(NOW)
    assert not orphan.exists() and not tmp.exists() and live_tmp.exists()
    assert st.tree_abs(st.get_scan(sid)["tree_file"]).exists()


def test_cap_drops_weekly_trees_then_dir_sizes(tmp_path):
    s = Store(tmp_path / "s", clock=lambda: NOW)
    s.open()
    weekly = [add_scan(s, "/m", NOW - w * 7 * DAY) for w in range(3, 8)]
    recent = add_scan(s, "/m", NOW - DAY)
    # many dir_sizes rows in an old month
    old = s.insert_scan("/m", "x", status="ok", started=NOW - 200 * DAY, finished=NOW - 200 * DAY)
    s.insert_dir_sizes(old, [(f"/m/p{i:05d}/" + "x" * 200, 1, 1) for i in range(3000)])
    s.housekeeping(NOW)
    base = s.dir_bytes()
    assert all(s.get_scan(i)["tree_file"] for i in weekly)
    s.cap_bytes = base - 1   # just over: one weekly tree (the oldest) goes
    s.housekeeping(NOW)
    assert s.get_scan(weekly[-1])["tree_file"] is None
    assert all(s.get_scan(i)["tree_file"] for i in weekly[:-1])
    s.cap_bytes = 1          # everything droppable goes, the recent tree stays
    res = s.housekeeping(NOW)
    assert all(s.get_scan(i)["tree_file"] is None for i in weekly)
    assert s.get_scan(recent)["tree_file"]
    assert s.conn.execute("SELECT count(*) FROM dir_sizes WHERE scan_id=?", (old,)).fetchone()[0] == 0
    assert res["bytes"] > 1
    s.close()


def test_schema_version_mismatch(tmp_path):
    s = Store(tmp_path / "s")
    s.open()
    s.conn.execute("UPDATE meta SET v='99' WHERE k='schema_version'")
    s.close()
    with pytest.raises(RuntimeError):
        Store(tmp_path / "s").open()
    assert os.path.exists(tmp_path / "s" / "storage.sqlite")


# --- drive_state: a table added without raising the schema version --------------------------------

OLD_SCHEMA = """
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
"""


def test_drive_state_keeps_schema_version_one_both_ways(tmp_path):
    import sqlite3
    assert store_mod.SCHEMA_VERSION == 1
    # a database made by the release before the table: this one opens it and adds the table
    d = tmp_path / "old"
    d.mkdir()
    c = sqlite3.connect(d / "storage.sqlite")
    c.executescript(OLD_SCHEMA)
    c.execute("INSERT INTO meta(k, v) VALUES ('schema_version', '1')")
    c.commit()
    c.close()
    s = Store(d)
    s.open()
    s.set_drive_state("/mnt/share", silent_since=7)
    s.close()
    # the release before opens it again as it did (same schema text, same version check)
    c = sqlite3.connect(d / "storage.sqlite")
    c.executescript(OLD_SCHEMA)
    assert c.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()[0] == "1"
    assert c.execute("SELECT silent_since FROM drive_state WHERE mount='/mnt/share'").fetchone()[0] == 7
    c.close()


def test_drive_state_set_merges_and_recover_leaves_it(st):
    assert st.drive_state("/x") is None and st.drive_states() == {}
    st.set_drive_state("/x", silent_since=10)
    st.set_drive_state("/x", answered=5)
    st.set_drive_state("/x", scanner_pid=123, scanner_start=456)
    assert st.drive_state("/x") == {"mount": "/x", "answered": 5, "silent_since": 10, "scanner_pid": 123,
                                    "scanner_start": 456}
    st.set_drive_state("/x", silent_since=None)
    st.recover()
    st.housekeeping()
    assert st.drive_states() == {"/x": {"mount": "/x", "answered": 5, "silent_since": None, "scanner_pid": 123,
                                        "scanner_start": 456}}
    with pytest.raises(KeyError):
        st.set_drive_state("/x", tree_file="/y")
    st.set_drive_state("/x")                              # nothing to set: no row change
