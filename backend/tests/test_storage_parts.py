"""Partial scans of a slow drive: the part tables, the part reader and the join (scan.py, store.py).

The rule under test: a round read as many small parts and joined equals one ordinary pass over the
same folder, whatever the budget and wherever a part ends."""
import gzip
import io
import itertools
import json
import os
import shutil
import sqlite3
import subprocess
import sys

import pytest

from panescope.storage import scan, tree as tree_mod
from panescope.storage import store as store_mod
from panescope.storage.scan import Params, walk
from panescope.storage.store import DAY, Store

KIB = 1024
NOW = 1_790_000_000
P = Params(min_dir=64 * KIB, min_file=64 * KIB, keep_depth=1, max_dirs=3, max_files=2)
SCAN_PY = os.path.abspath(scan.__file__)


def mkfile(p, size):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)
    return p


def child(node, name):
    for c in node.get("c", ()):
        if c["n"] == name:
            return c
    raise KeyError(name)


@pytest.fixture
def drive(tmp_path):
    """A folder with all that matters to the walk: big and small files (ties included), hard links across
    folders and levels, folded folders, a large folder, empty folders, symlinks, an odd name, a mount point."""
    r = tmp_path / "drive"
    mkfile(r / "top.bin", 100 * KIB)
    for i in range(5):                                   # ties for the max_files heap
        mkfile(r / "media" / f"clip{i}.bin", 80 * KIB)
    mkfile(r / "media" / "small.txt", 3 * KIB)
    linked = mkfile(r / "media" / "shared.bin", 90 * KIB)
    (r / "backup" / "old").mkdir(parents=True)
    os.link(linked, r / "backup" / "old" / "shared.bin")
    os.link(linked, r / "backup" / "shared-again.bin")
    small_link = mkfile(r / "backup" / "note.txt", 1 * KIB)
    os.link(small_link, r / "media" / "note-link.txt")
    for i in range(7):                                   # more folders than max_dirs: folded
        mkfile(r / "projects" / f"p{i}" / "src" / "main.c", (i + 1) * 20 * KIB)
    big = r / "large"
    for i in range(130):                                 # a folder bigger than one small budget
        mkfile(big / f"f{i:03d}", (i % 7) * KIB + 1)
    mkfile(big / "huge.bin", 300 * KIB)
    (big / "sub").mkdir()
    mkfile(big / "sub" / "deep" / "x.bin", 70 * KIB)
    (r / "empty" / "inner").mkdir(parents=True)
    os.symlink(r / "media", r / "link-to-media")
    os.symlink("/nonexistent", r / "broken")
    mkfile(r / os.fsdecode(b"odd-\xff-name") / "f", 2 * KIB)
    mkfile(r / "share" / "f", 500 * KIB)                 # stands for a drive mounted here
    return r


def nested(r):
    return {str(r / "share")}


@pytest.fixture
def st(tmp_path):
    s = Store(tmp_path / "storage", clock=lambda: NOW)
    s.open()
    yield s
    s.close()


def rounds(st, mount, *, budget, below, clock=None, limit=None):
    """Parts until the round is done (or ``limit`` parts); returns their result lines."""
    out = []
    for _ in range(limit or 100_000):
        kw = {"clock": clock} if clock else {}
        res = scan.run_part(str(st.db_path), mount, budget=budget, stdout=io.StringIO(), mounts_below=below, **kw)
        out.append(res)
        if res["done"]:
            return out
    if limit is None:
        raise AssertionError("the round did not finish")
    return out


def joined(st, mount):
    with st._lock:
        return scan.join_tree(st._c(), mount)


def stats(s):
    return (s.dirs, s.files, s.bytes, s.denied, s.errors, s.nodes, s.denied_paths)


def assert_same(st, mount, below, *, progress=True):
    """``progress=False``: the walk's running counts of folders and bytes are left out (a folder that
    vanished after its parent was listed is counted by the parts, never by a later pass)."""
    want_root, want_st = walk(mount, params=P, mounts_below=below)
    got_root, got_st = joined(st, mount)
    assert got_root == want_root
    if progress:
        assert stats(got_st) == stats(want_st)
    else:
        assert stats(got_st)[3:] == stats(want_st)[3:] and got_st.files == want_st.files
    return got_root


# --- equal to one pass ----------------------------------------------------------------------------

def test_one_large_part_equals_one_pass(st, drive):
    assert st.start_round(str(drive), P)
    res = rounds(st, str(drive), budget=3600, below=nested(drive))
    assert len(res) == 1 and res[0]["done"] and res[0]["left"] == 0
    root = assert_same(st, str(drive), nested(drive))
    assert child(root, "share")["k"] == "m"
    assert root["f"] > 140


def test_parts_of_one_entry_each_equal_one_pass(st, drive):
    """Budget 0: every part ends after its first new entry, so every folder with entries spans parts."""
    st.start_round(str(drive), P)
    res = rounds(st, str(drive), budget=0, below=nested(drive))
    assert all(r["entries"] <= 1 for r in res)
    assert len(res) > 150
    assert_same(st, str(drive), nested(drive))
    with st._lock:
        assert st._c().execute("SELECT COUNT(*) FROM part_seen").fetchone()[0] == 0


def test_parts_of_one_folder_each_equal_one_pass(st, drive, monkeypatch):
    """A clock that jumps when a listing ends: each part reads exactly one folder."""
    now = [0.0]
    real = os.scandir

    class Wrap:
        def __init__(self, path):
            self._it = real(path)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            try:
                return next(self._it)
            except StopIteration:
                now[0] += 100
                raise

    monkeypatch.setattr(scan.os, "scandir", Wrap)
    st.start_round(str(drive), P)
    res = rounds(st, str(drive), budget=50, below=nested(drive), clock=lambda: now[0])
    monkeypatch.undo()
    assert [r["folders"] for r in res] == [1] * len(res)
    with st._lock:
        n = st._c().execute("SELECT COUNT(*) FROM part_dirs WHERE state='done'").fetchone()[0]
    assert len(res) == n
    assert_same(st, str(drive), nested(drive))


def test_breadth_first_level_by_level(st, drive):
    st.start_round(str(drive), P)
    levels = [r["level"] for r in rounds(st, str(drive), budget=0, below=nested(drive))]
    seen = [lv for lv in levels if lv is not None]
    assert seen == sorted(seen) and seen[0] == 0 and seen[-1] >= 3


class Killed(BaseException):
    """Stands for SIGKILL: nothing after it runs in the part."""


def test_part_killed_between_folders(st, drive, monkeypatch):
    st.start_round(str(drive), P)
    rounds(st, str(drive), budget=0, below=nested(drive), limit=1)
    calls = [0]
    real = os.scandir

    def dying(path):
        calls[0] += 1
        if calls[0] == 3:
            raise Killed
        return real(path)

    monkeypatch.setattr(scan.os, "scandir", dying)
    with pytest.raises(Killed):
        scan.run_part(str(st.db_path), str(drive), budget=3600, stdout=io.StringIO(), mounts_below=nested(drive))
    monkeypatch.undo()
    info = st.round_info(str(drive))
    assert info["read"] >= 2 and not info["done"]
    assert st.round_reading(str(drive)) is not None          # the folder it was about to list
    rounds(st, str(drive), budget=3600, below=nested(drive))
    assert_same(st, str(drive), nested(drive))


def test_part_killed_inside_a_large_folder_keeps_what_it_wrote(st, drive, monkeypatch):
    monkeypatch.setattr(scan, "PART_FLUSH_ENTRIES", 10)
    large = str(drive / "large")
    real = os.scandir

    class Dying:
        def __init__(self, path):
            self._it, self._n, self._kill = real(path), 0, os.fspath(path) == large

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            self._n += 1
            if self._kill and self._n == 26:
                raise Killed
            return next(self._it)

    st.start_round(str(drive), P)
    monkeypatch.setattr(scan.os, "scandir", Dying)
    with pytest.raises(Killed):
        rounds(st, str(drive), budget=3600, below=nested(drive))
    monkeypatch.setattr(scan.os, "scandir", real)
    assert st.round_reading(str(drive)) == large
    with st._lock:
        c = st._c()
        nxt, state = c.execute("SELECT next_idx, state FROM part_dirs WHERE path=?", (os.fsencode(large),)).fetchone()
        seen = c.execute("SELECT COUNT(*) FROM part_seen p JOIN part_dirs d ON d.id=p.dir WHERE d.path=?",
                         (os.fsencode(large),)).fetchone()[0]
    assert state == "queued" and nxt == 20 and seen == 20     # two flushes of 10 kept, 5 entries lost
    rounds(st, str(drive), budget=3600, below=nested(drive))
    assert_same(st, str(drive), nested(drive))


def test_flush_constant_bounds_one_folder_in_memory(st, tmp_path, monkeypatch):
    r = tmp_path / "flat"
    r.mkdir()
    for i in range(scan.PART_FLUSH_ENTRIES + 5):
        (r / f"e{i}").touch()
    writes = []
    real = scan._write

    def spy(conn, row, buf, state):
        writes.append((len(buf.names), state))
        return real(conn, row, buf, state)

    monkeypatch.setattr(scan, "_write", spy)
    st.start_round(str(r), P)
    rounds(st, str(r), budget=3600, below=set())
    assert writes == [(scan.PART_FLUSH_ENTRIES, "queued"), (5, "done")]
    assert 1000 <= scan.PART_FLUSH_ENTRIES <= 50_000


def test_part_budget_constant_is_the_default(st, tmp_path):
    """A clock that moves one second per reading: a part with the default budget stops after it."""
    r = tmp_path / "flat"
    r.mkdir()
    for i in range(100):
        (r / f"e{i}").touch()
    st.start_round(str(r), P)
    ticks = itertools.count()
    res = scan.run_part(str(st.db_path), str(r), stdout=io.StringIO(), mounts_below=set(),
                        clock=lambda: float(next(ticks)))
    assert not res["done"] and res["entries"] == int(scan.PART_BUDGET)    # one reading per entry from t=1
    assert 5 <= scan.PART_BUDGET <= 60          # well inside the scheduler's 10-minute stall rule


def test_hard_links_across_parts_count_once(st, tmp_path):
    r = tmp_path / "links"
    f = mkfile(r / "a" / "b" / "c" / "deep.bin", 100 * KIB)
    os.link(f, r / "top.bin")                    # read in the first part, before the deep one
    (r / "z").mkdir()
    os.link(f, r / "z" / "again.bin")
    st.start_round(str(r), P)
    rounds(st, str(r), budget=0, below=set())
    root = assert_same(st, str(r), set())
    assert root["f"] == 1


def test_denied_folders_and_root(st, tmp_path, monkeypatch):
    r = tmp_path / "locked"
    mkfile(r / "closed" / "secret", 100 * KIB)
    mkfile(r / "open" / "f", 1 * KIB)
    real = os.scandir
    closed = str(r / "closed")

    def scandir(path):
        if os.fspath(path) == closed:
            raise PermissionError(13, "denied", closed)
        return real(path)

    monkeypatch.setattr(scan.os, "scandir", scandir)
    st.start_round(str(r), P)
    rounds(st, str(r), budget=0, below=set())
    root = assert_same(st, str(r), set())
    assert child(root, "closed")["k"] == "x"
    # the root itself unreadable
    monkeypatch.setattr(scan.os, "scandir", lambda p: (_ for _ in ()).throw(PermissionError(13, "denied")))
    st.drop_round(str(r))
    st.start_round(str(r), P)
    rounds(st, str(r), budget=0, below=set())
    root = assert_same(st, str(r), set())
    assert root["k"] == "x"


@pytest.mark.parametrize("change", ["vanishes", "turns unreadable"])
def test_folder_that_changes_after_a_part_began_it(st, drive, monkeypatch, change):
    real = os.scandir
    large = drive / "large"
    blocked = []

    class Sorted:
        """Listings in reverse name order (the large folder lists "sub" and "huge.bin" first), for the
        parts and the reference pass alike."""

        def __init__(self, path):
            if blocked and os.fspath(path) == str(large):
                raise PermissionError(13, "denied", str(large))
            with real(path) as it:
                self._es = iter(sorted(it, key=lambda e: e.name, reverse=True))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def __iter__(self):
            return self

        def __next__(self):
            return next(self._es)

    monkeypatch.setattr(scan.os, "scandir", Sorted)
    st.start_round(str(drive), P)
    raw = os.fsencode(str(large))
    for _ in range(2000):                         # until two entries of the large folder are written
        rounds(st, str(drive), budget=0, below=nested(drive), limit=1)
        with st._lock:
            r = st._c().execute("SELECT id, next_idx FROM part_dirs WHERE path=?", (raw,)).fetchone()
        if r and r[1] >= 2:
            break
    lid = r[0]
    with st._lock:                                # what was read of it: a folder found in it, a big file
        c = st._c()
        assert c.execute("SELECT COUNT(*) FROM part_dirs WHERE parent=?", (lid,)).fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM part_entries WHERE dir=?", (lid,)).fetchone()[0] == 1
    if change == "vanishes":
        shutil.rmtree(large)
    else:
        blocked.append(True)
    rounds(st, str(drive), budget=0, below=nested(drive))
    assert_same(st, str(drive), nested(drive), progress=change != "vanishes")
    info = st.round_info(str(drive))
    assert (info["gone"], info["denied"]) == ((1, 0) if change == "vanishes" else (0, 1))
    with st._lock:                                # nothing of what was read of it is left
        c = st._c()
        assert c.execute("SELECT COUNT(*) FROM part_seen").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM part_dirs WHERE parent=?", (lid,)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM part_entries WHERE dir=?", (lid,)).fetchone()[0] == 0


def test_nested_mount_point_is_never_touched_by_a_part(st, drive, monkeypatch):
    share = str(drive / "share")
    touched = []
    real = os.scandir

    class Entry:
        def __init__(self, e):
            self._e, self.name, self.path = e, e.name, e.path

        def is_dir(self, follow_symlinks=True):
            if self.path == share:
                touched.append(("is_dir", self.path))
            return self._e.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, follow_symlinks=True):
            if self.path == share:
                touched.append(("stat", self.path))
            return self._e.stat(follow_symlinks=follow_symlinks)

    class Wrap:
        def __init__(self, path):
            if os.fspath(path) == share:
                touched.append(("scandir", path))
            self._it = real(path)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            return Entry(next(self._it))

    monkeypatch.setattr(scan.os, "scandir", Wrap)
    st.start_round(str(drive), P)
    rounds(st, str(drive), budget=0, below=nested(drive))
    assert touched == []
    root, _ = joined(st, str(drive))
    s = child(root, "share")
    assert s["k"] == "m" and s["t"] == 0 and "c" not in s


def test_other_device_becomes_a_mount_node(st, tmp_path, monkeypatch):
    r = tmp_path / "devs"
    mkfile(r / "other" / "f", 300 * KIB)
    mkfile(r / "same" / "f", 1 * KIB)
    real = os.scandir

    class Entry:
        def __init__(self, e):
            self._e, self.name, self.path = e, e.name, e.path

        def is_dir(self, follow_symlinks=True):
            return self._e.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, follow_symlinks=True):
            s = self._e.stat(follow_symlinks=follow_symlinks)
            if self.name != "other":
                return s
            return os.stat_result((s.st_mode, s.st_ino, 999_999, s.st_nlink, s.st_uid, s.st_gid, s.st_size,
                                   int(s.st_atime), int(s.st_mtime), int(s.st_ctime)))

    class Wrap:
        def __init__(self, path):
            self._it = real(path)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            return Entry(next(self._it))

    monkeypatch.setattr(scan.os, "scandir", Wrap)
    st.start_round(str(r), P)
    rounds(st, str(r), budget=0, below=set())
    root = assert_same(st, str(r), set())
    assert child(root, "other")["k"] == "m"


def test_join_reads_only_the_database(st, drive, monkeypatch):
    want, _ = walk(str(drive), params=P, mounts_below=nested(drive))
    st.start_round(str(drive), P)
    rounds(st, str(drive), budget=0, below=nested(drive))
    shutil.rmtree(drive)

    def no(*a, **k):
        raise AssertionError("the join touched the drive")

    for name in ("scandir", "lstat", "stat", "listdir"):
        monkeypatch.setattr(scan.os, name, no)
    got, _ = joined(st, str(drive))
    assert got == want


def test_join_refuses_an_unfinished_round(st, drive):
    st.start_round(str(drive), P)
    rounds(st, str(drive), budget=0, below=nested(drive), limit=2)
    with pytest.raises(scan.PartError):
        joined(st, str(drive))
    with st._lock:
        with pytest.raises(scan.PartError):
            scan.join_tree(st._c(), "/nowhere")


# --- gave up ------------------------------------------------------------------------------------

def test_gave_up_folder_is_a_node_of_its_own_and_the_rest_is_complete(st, drive, monkeypatch):
    large = str(drive / "large")
    real = os.scandir

    class Hang:
        """Hangs (is killed) in the large folder after 40 entries."""

        def __init__(self, path):
            self._it, self._n, self._hang = real(path), 0, os.fspath(path) == large

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            self._n += 1
            if self._hang and self._n > 40:
                raise Killed
            return next(self._it)

    monkeypatch.setattr(scan, "PART_FLUSH_ENTRIES", 16)
    st.start_round(str(drive), P)
    monkeypatch.setattr(scan.os, "scandir", Hang)
    with pytest.raises(Killed):
        rounds(st, str(drive), budget=3600, below=nested(drive))
    monkeypatch.setattr(scan.os, "scandir", real)
    with st._lock:
        lid = st._c().execute("SELECT id FROM part_dirs WHERE path=?", (os.fsencode(large),)).fetchone()[0]
        assert st._c().execute("SELECT COUNT(*) FROM part_seen WHERE dir=?", (lid,)).fetchone()[0] == 32
    assert st.round_reading(str(drive)) == large
    assert st.give_up_folder(str(drive)) == large            # what the lane does after the kill
    assert st.round_reading(str(drive)) is None
    assert st.give_up_folder(str(drive)) is None
    with st._lock:
        c = st._c()
        assert c.execute("SELECT COUNT(*) FROM part_dirs WHERE parent=?", (lid,)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM part_entries WHERE dir=?", (lid,)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM part_seen WHERE dir=?", (lid,)).fetchone()[0] == 0
    res = rounds(st, str(drive), budget=3600, below=nested(drive))
    assert st.round_info(str(drive))["gave_up"] == 1 and res[-1]["done"]
    got, got_st = joined(st, str(drive))

    # expected: the one-pass walk with that folder unreadable, its node turned into "gave up"
    def denied(path):
        if os.fspath(path) == large:
            raise PermissionError(13, "denied", large)
        return real(path)

    monkeypatch.setattr(scan.os, "scandir", denied)
    want, want_st = walk(str(drive), params=P, mounts_below=nested(drive))
    monkeypatch.undo()
    child(want, "large")["k"] = "g"
    assert got == want
    assert got_st.gave_up == 1 and got_st.gave_up_paths == [large]
    assert got_st.denied == want_st.denied - 1 and large not in got_st.denied_paths
    node = tree_mod.convert(child(got, "large"), large, 1)
    assert node["kind"] == "gave_up" and node["size"] is None and node["files"] is None
    assert not node["has_children"]


def test_give_up_drops_the_folders_found_in_it(st, drive):
    large = str(drive / "large")
    st.start_round(str(drive), P)
    for _ in range(2000):                        # one entry per part until the large folder's "sub" is found
        rounds(st, str(drive), budget=0, below=nested(drive), limit=1)
        with st._lock:
            r = st._c().execute("SELECT d.id FROM part_dirs d JOIN part_dirs p ON p.id = d.parent "
                                "WHERE p.path=?", (os.fsencode(large),)).fetchone()
        if r:
            break
    assert r and st.round_reading(str(drive)) is None       # a part that ended on its budget hung on nothing
    assert st.give_up_folder(str(drive), large) == large
    with st._lock:
        assert st._c().execute("SELECT COUNT(*) FROM part_dirs WHERE id=?", (r[0],)).fetchone()[0] == 0
    rounds(st, str(drive), budget=3600, below=nested(drive))
    root, _ = joined(st, str(drive))
    assert child(root, "large")["k"] == "g"


def test_give_up_by_path_and_unknown(st, drive):
    st.start_round(str(drive), P)
    rounds(st, str(drive), budget=3600, below=nested(drive), limit=1)
    assert st.give_up_folder(str(drive), str(drive / "nope")) is None
    st.drop_round(str(drive))
    st.start_round(str(drive), P)
    scan.run_part(str(st.db_path), str(drive), budget=0, stdout=io.StringIO(), mounts_below=nested(drive))
    assert st.give_up_folder(str(drive), str(drive)) == str(drive)   # the root, begun and not finished
    assert st.round_info(str(drive))["done"]
    root, s = joined(st, str(drive))
    assert root["k"] == "g" and root["n"] == str(drive) and s.gave_up == 1


def test_a_part_that_wakes_after_its_folder_was_given_up_writes_nothing(st, drive, monkeypatch):
    """A part stuck in the kernel that the lane gave up on may return later: it must not undo that."""
    large = str(drive / "large")
    real = os.scandir
    store = st

    class Wakes:
        def __init__(self, path):
            self._it, self._n, self._on = real(path), 0, os.fspath(path) == large

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self._it.close()

        def __iter__(self):
            return self

        def __next__(self):
            self._n += 1
            if self._on and self._n == 5:
                other = Store(store.dir)          # the backend, meanwhile
                other.open()
                assert other.give_up_folder(str(drive), large) == large
                other.close()
            return next(self._it)

    st.start_round(str(drive), P)
    monkeypatch.setattr(scan.os, "scandir", Wakes)
    res = rounds(st, str(drive), budget=3600, below=nested(drive), limit=1)
    monkeypatch.undo()
    assert res[0]["abandoned"] and not res[0]["done"]
    with st._lock:
        lid, state = st._c().execute("SELECT id, state FROM part_dirs WHERE path=?",
                                     (os.fsencode(large),)).fetchone()
        assert state == "gave_up"
        assert st._c().execute("SELECT COUNT(*) FROM part_dirs WHERE parent=?", (lid,)).fetchone()[0] == 0
    rounds(st, str(drive), budget=3600, below=nested(drive))
    root, _ = joined(st, str(drive))
    assert child(root, "large")["k"] == "g"


# --- the store: schema, start-up, housekeeping, cap ----------------------------------------------

def test_round_info_and_store_interface(st, drive):
    m = str(drive)
    assert st.round_info(m) is None and st.round_mounts() == []
    assert st.start_round(m, P) is True
    assert st.start_round(m, P) is False
    info = st.round_info(m)
    assert info == {"mount": m, "started": NOW, "parts": 0, "level": 0, "left": 1, "read": 0, "denied": 0,
                    "gave_up": 0, "gone": 0, "reading": None, "done": False}
    scan.run_part(str(st.db_path), m, budget=3600, stdout=io.StringIO(), mounts_below=nested(drive))
    info = st.round_info(m)
    assert info["done"] and info["parts"] == 1 and info["left"] == 0 and info["level"] is None
    assert info["read"] > 10 and info["reading"] is None
    assert st.round_mounts() == [m]
    st.drop_round(m)
    assert st.round_info(m) is None
    with st._lock:
        for t in ("part_rounds", "part_dirs", "part_entries", "part_seen"):
            assert st._c().execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0


def test_part_without_round_or_database(st, tmp_path):
    with pytest.raises(scan.PartError):
        scan.run_part(str(st.db_path), str(tmp_path), stdout=io.StringIO())
    with pytest.raises(scan.PartError):
        scan.run_part(str(tmp_path / "none.sqlite"), str(tmp_path), stdout=io.StringIO())
    assert not (tmp_path / "none.sqlite").exists()


PREVIOUS_SCHEMA = """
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
"""


def previous_release_opens(path):
    """What the release before these tables does at start: its schema text, its version check, its
    recovery and its housekeeping queries."""
    c = sqlite3.connect(path)
    c.executescript(PREVIOUS_SCHEMA)
    assert c.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()[0] == "1"
    c.execute("UPDATE scans SET status='failed' WHERE status='running'")
    c.execute("SELECT id, mount, status, started, finished, tree_file FROM scans WHERE tree_file IS NOT NULL")
    c.commit()
    return c


def test_schema_version_stays_one_and_the_release_before_opens_it(st, tmp_path, drive):
    assert store_mod.SCHEMA_VERSION == 1
    # a database of the release before: this one opens it and adds the tables
    d = tmp_path / "old"
    d.mkdir()
    c = sqlite3.connect(d / "storage.sqlite")
    c.executescript(PREVIOUS_SCHEMA)
    c.execute("INSERT INTO meta(k, v) VALUES ('schema_version', '1')")
    c.commit()
    c.close()
    s = Store(d, clock=lambda: NOW)
    s.open()
    s.start_round(str(drive), P)
    scan.run_part(str(s.db_path), str(drive), budget=0, stdout=io.StringIO(), mounts_below=nested(drive))
    s.close()
    # the release before opens it again and leaves the rows alone
    c = previous_release_opens(d / "storage.sqlite")
    assert c.execute("SELECT COUNT(*) FROM part_dirs").fetchone()[0] >= 1
    c.close()
    s = Store(d, clock=lambda: NOW)
    s.open()
    assert s.round_info(str(drive))["parts"] == 1
    s.close()


def test_start_up_and_housekeeping_leave_the_round_alone(tmp_path, drive):
    d = tmp_path / "s"
    s = Store(d, clock=lambda: NOW)
    s.open()
    s.start_round(str(drive), P)
    rounds(s, str(drive), budget=0, below=nested(drive), limit=40)
    before = s.round_info(str(drive))
    with s._lock:
        dump = list(s._c().iterdump())
    s.recover()
    s.housekeeping(NOW + 400 * DAY)
    s.close()
    s = Store(d, clock=lambda: NOW + 400 * DAY)        # a restart of the service
    s.open()
    s.recover()
    s.housekeeping()
    with s._lock:
        assert [x for x in s._c().iterdump() if "part_" in x] == [x for x in dump if "part_" in x]
    assert s.round_info(str(drive)) == before
    rounds(s, str(drive), budget=0, below=nested(drive))
    assert_same(s, str(drive), nested(drive))
    s.close()


def test_round_rows_count_toward_the_cap_and_their_space_comes_back(tmp_path):
    r = tmp_path / "many"
    for i in range(400):
        (r / f"dir-with-a-long-name-{i:04d}").mkdir(parents=True)
        (r / f"dir-with-a-long-name-{i:04d}" / "f").touch()
    s = Store(tmp_path / "s", clock=lambda: NOW)
    s.open()
    old = [s.insert_scan(str(r), "x", status="ok", started=NOW - w * 7 * DAY - 60, finished=NOW - w * 7 * DAY)
           for w in (3, 4)]
    for sid in old:
        rel = s.tree_rel(str(r), sid)
        scan.write_tree(str(s.tree_abs(rel)), str(r), sid, {"n": str(r), "k": "d", "s": 1, "f": 0, "d": 0,
                                                           "t": 0, "pad": os.urandom(20000).hex()}, [])
        s.update_scan(sid, tree_file=rel)
    s.housekeeping(NOW)
    base = s.dir_bytes()
    s.start_round(str(r), P)
    rounds(s, str(r), budget=3600, below=set())
    s.housekeeping(NOW)                                  # the write-ahead log folded in, nothing dropped
    assert all(s.get_scan(i)["tree_file"] for i in old)
    with_round = s.dir_bytes()
    assert with_round > base + 50_000                    # the rows are in the measured directory
    s.cap_bytes = with_round - 30_000                    # over the cap only because of the round
    s.housekeeping(NOW)
    assert s.get_scan(old[1])["tree_file"] is None       # the oldest weekly tree went for it
    assert s.round_info(str(r))["done"]                  # the round's rows stayed
    root, _ = joined(s, str(r))
    assert root["d"] == 400
    s.drop_round(str(r))
    s.housekeeping(NOW)
    assert s.dir_bytes() <= s.cap_bytes
    s.close()


# --- the processes ---------------------------------------------------------------------------------

def test_cli_part_and_join(st, drive, tmp_path):
    m = str(drive)
    st.start_round(m)                                    # default parameters, as the lane will
    lines = []
    for _ in range(20):
        p = subprocess.run([sys.executable, "-I", SCAN_PY, "--part", "--db", str(st.db_path), "--mount", m,
                            "--budget", "5"], capture_output=True, text=True, timeout=60)
        assert p.returncode == 0, p.stderr
        lines.append(json.loads(p.stdout.splitlines()[-1]))
        if lines[-1]["done"]:
            break
    assert lines[-1]["t"] == "part" and lines[-1]["done"]
    out = tmp_path / "t.json.gz"
    p = subprocess.run([sys.executable, "-I", SCAN_PY, "--join", "--db", str(st.db_path), "--mount", m,
                        "--out", str(out), "--scan-id", "7"], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    done = json.loads(p.stdout.splitlines()[-1])
    assert done["t"] == "done" and done["scan_id"] == 7 and done["gave_up"] == 0
    doc = json.loads(gzip.decompress(out.read_bytes()))
    want, _ = walk(m, params=Params())
    assert doc["root"] == want and doc["gave_up_paths"] == [] and doc["mount"] == m
    assert done["scanned"] == want["s"] and done["nodes"] == scan.count_nodes(want)


def test_cli_errors(st, tmp_path):
    p = subprocess.run([sys.executable, "-I", SCAN_PY, "--part", "--db", str(st.db_path), "--mount", str(tmp_path)],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 1 and json.loads(p.stdout)["t"] == "error"
    p = subprocess.run([sys.executable, "-I", SCAN_PY, "--part", "--mount", str(tmp_path)],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 2
    p = subprocess.run([sys.executable, "-I", SCAN_PY, "--join", "--db", str(st.db_path), "--mount", str(tmp_path)],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 2
