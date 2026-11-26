"""Storage scanner (D38, D40) on tmp_path trees."""
import gzip
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from panescope.storage import scan
from panescope.storage.scan import Params, walk

BACKEND = Path(__file__).resolve().parents[1]
KIB = 1024


def du(p: Path) -> int:
    return os.lstat(p).st_blocks * 512


def mkfile(p: Path, size: int) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "wb") as f:
        f.write(b"x" * size)
    return p


def total_du(root: Path) -> int:
    """Reference: lstat every entry once (hard links once), never follow symlinks."""
    seen, total = set(), du(root)
    for dirpath, dirnames, filenames in os.walk(root):
        for n in dirnames + filenames:
            s = os.lstat(os.path.join(dirpath, n))
            if s.st_nlink > 1 and not os.path.isdir(os.path.join(dirpath, n)):
                if s.st_ino in seen:
                    continue
                seen.add(s.st_ino)
            total += s.st_blocks * 512
    return total


def child(node, name):
    for c in node.get("c", ()):
        if c["n"] == name:
            return c
    raise KeyError(name)


TINY = Params(min_dir=64 * KIB, min_file=64 * KIB, keep_depth=1, max_dirs=300, max_files=50)


@pytest.fixture
def tree(tmp_path):
    r = tmp_path / "m"
    mkfile(r / "a" / "big.bin", 200 * KIB)
    mkfile(r / "a" / "s1", 1 * KIB)
    mkfile(r / "a" / "deep" / "deeper" / "x", 100 * KIB)
    mkfile(r / "a" / "deep" / "tiny" / "y", 1 * KIB)
    mkfile(r / "b" / "c", 10)
    mkfile(r / "top.bin", 100 * KIB)
    return r


def test_sizes_are_blocks_and_totals_match_reference(tree):
    root, st = walk(str(tree), params=TINY, mounts_below=set())
    assert root["k"] == "d" and root["n"] == str(tree)
    assert root["s"] == total_du(tree) == st.bytes
    assert root["f"] == 6
    assert root["d"] == 5           # a, a/deep, a/deep/deeper, a/deep/tiny, b
    a = child(root, "a")
    assert child(a, "big.bin")["s"] == du(tree / "a" / "big.bin")
    assert child(a, "big.bin")["k"] == "f" and child(a, "big.bin")["f"] == 1


def test_dirs_count(tree):
    (tree / "b" / "e").mkdir()
    root, _ = walk(str(tree), params=TINY, mounts_below=set())
    assert root["d"] == 6 and child(root, "b")["d"] == 1


def test_reduction_thresholds_and_folding(tree):
    root, _ = walk(str(tree), params=TINY, mounts_below=set())
    a = child(root, "a")                        # depth 1 → kept regardless of size
    assert child(root, "b")["s"] < TINY.min_dir   # kept: depth ≤ keep_depth
    deep = child(a, "deep")                     # depth 2, ≥ 64 KiB → kept
    assert child(deep, "deeper")["s"] >= TINY.min_dir
    assert [c["n"] for c in deep["c"]] == ["deeper"]
    assert deep["od"][0] == 1 and deep["od"][2] == 1     # 'tiny' folded: 1 dir, 1 file
    assert a["sf"] == [1, du(tree / "a" / "s1")]         # s1 is small
    assert "sf" not in deep                               # no own files
    names = [c["n"] for c in a["c"]]
    assert names == sorted(names, key=lambda n: -child(a, n)["s"])   # sorted by size desc


def test_max_dirs_and_max_files_caps(tmp_path):
    r = tmp_path / "m"
    for i in range(5):
        mkfile(r / f"d{i}" / "f", (i + 1) * 70 * KIB)
        mkfile(r / f"file{i}", (i + 1) * 70 * KIB)
    p = Params(min_dir=64 * KIB, min_file=64 * KIB, keep_depth=0, max_dirs=2, max_files=3)
    root, st = walk(str(r), params=p, mounts_below=set())
    dirs = [c["n"] for c in root["c"] if c["k"] == "d"]
    files = [c["n"] for c in root["c"] if c["k"] == "f"]
    assert dirs == ["d4", "d3"]
    assert sorted(files) == ["file2", "file3", "file4"]
    assert root["od"][0] == 3 and root["od"][2] == 3
    assert root["sf"][0] == 2 and root["sf"][1] == du(r / "file0") + du(r / "file1")
    assert st.nodes == scan.count_nodes(root)


def test_hard_links_counted_once(tmp_path):
    r = tmp_path / "m"
    f = mkfile(r / "a" / "f", 100 * KIB)
    (r / "b").mkdir()
    os.link(f, r / "b" / "f2")
    root, _ = walk(str(r), params=TINY, mounts_below=set())
    assert root["f"] == 1
    assert root["s"] == du(r) + du(r / "a") + du(r / "b") + du(f)


def test_symlinks_not_followed(tmp_path):
    outside = tmp_path / "outside"
    mkfile(outside / "huge", 500 * KIB)
    r = tmp_path / "m"
    r.mkdir()
    os.symlink(outside, r / "link")
    os.symlink(outside / "huge", r / "flink")
    root, _ = walk(str(r), params=TINY, mounts_below=set())
    assert root["f"] == 2 and root["d"] == 0
    assert root["s"] == du(r) + du(r / "link") + du(r / "flink")
    assert root["s"] < 500 * KIB


def test_bind_mount_from_mountinfo_not_descended(tmp_path):
    r = tmp_path / "m"
    mkfile(r / "sub" / "f", 100 * KIB)
    mkfile(r / "keep" / "f", 1 * KIB)
    root, _ = walk(str(r), params=TINY, mounts_below={str(r / "sub")})
    sub = child(root, "sub")
    assert sub["k"] == "m" and sub["s"] == 0 and "c" not in sub
    assert root["s"] == du(r) + du(r / "keep") + du(r / "keep" / "f")


class _FakeEntry:
    def __init__(self, e, dev):
        self._e, self._dev = e, dev
        self.name, self.path = e.name, e.path

    def is_dir(self, follow_symlinks=True):
        return self._e.is_dir(follow_symlinks=follow_symlinks)

    def stat(self, follow_symlinks=True):
        s = self._e.stat(follow_symlinks=follow_symlinks)
        return os.stat_result((s.st_mode, s.st_ino, self._dev, s.st_nlink, s.st_uid, s.st_gid, s.st_size,
                               int(s.st_atime), int(s.st_mtime), int(s.st_ctime))) if self._dev else s


def test_other_device_not_crossed(tmp_path, monkeypatch):
    r = tmp_path / "m"
    mkfile(r / "other" / "f", 300 * KIB)
    mkfile(r / "same" / "f", 1 * KIB)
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
            e = next(self._it)
            return _FakeEntry(e, 999_999 if e.name == "other" else 0)

    monkeypatch.setattr(scan.os, "scandir", Wrap)
    root, _ = walk(str(r), params=TINY, mounts_below=set())
    assert child(root, "other")["k"] == "m"
    assert root["s"] < 300 * KIB


def test_nested_mount_point_known_by_path_is_never_stated(tmp_path, monkeypatch):
    """A drive mounted below the scanned one may not answer: its mount point is never stat'ed, nor its
    entry asked whether it is a directory (the answer may need a stat), nor listed."""
    r = tmp_path / "m"
    mkfile(r / "share" / "f", 300 * KIB)
    mkfile(r / "keep" / "f", 1 * KIB)
    nested = str(r / "share")
    real = os.scandir
    touched = []

    class Entry:
        def __init__(self, e):
            self._e, self.name, self.path = e, e.name, e.path

        def is_dir(self, follow_symlinks=True):
            if self.path == nested:
                touched.append("is_dir")
            return self._e.is_dir(follow_symlinks=follow_symlinks)

        def stat(self, follow_symlinks=True):
            if self.path == nested:
                touched.append("stat")
            return self._e.stat(follow_symlinks=follow_symlinks)

    class Wrap:
        def __init__(self, path):
            if os.fspath(path) == nested:
                touched.append("scandir")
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
    root, _ = walk(str(r), params=TINY, mounts_below={nested})
    assert touched == []
    share = child(root, "share")
    assert share["k"] == "m" and share["s"] == 0 and share["t"] == 0 and "c" not in share
    assert root["d"] == 2 and root["s"] < 300 * KIB


@pytest.fixture
def locked(tmp_path):
    r = tmp_path / "m"
    mkfile(r / "closed" / "secret", 100 * KIB)
    mkfile(r / "open" / "f", 1 * KIB)
    (r / "closed").chmod(0)
    yield r
    (r / "closed").chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_denied_dirs(locked):
    root, st = walk(str(locked), params=TINY, mounts_below=set())
    c = child(root, "closed")
    assert c["k"] == "x" and c["s"] == 0 and "c" not in c
    assert st.denied == 1 and st.denied_paths == [str(locked / "closed")]
    assert root["d"] == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")
def test_denied_root(locked):
    root, st = walk(str(locked / "closed"), params=TINY, mounts_below=set())
    assert root["k"] == "x" and st.denied == 1


def test_mtime_is_newest_below(tmp_path):
    r = tmp_path / "m"
    f = mkfile(r / "a" / "b" / "f", 10)
    os.utime(f, (1_700_000_000, 1_700_000_000))   # never a future time: these dirs live under /tmp
    for d in (r / "a" / "b", r / "a", r):
        os.utime(d, (1_600_000_000, 1_600_000_000))
    root, _ = walk(str(r), params=TINY, mounts_below=set())
    assert root["t"] == 1_700_000_000 and child(root, "a")["t"] == 1_700_000_000


def test_non_utf8_names_are_json_safe(tmp_path):
    r = tmp_path / "m"
    r.mkdir()
    os.mkdir(os.path.join(os.fsencode(r), b"bad\xffdir"))
    root, _ = walk(str(r), params=TINY, mounts_below=set())
    json.dumps(root, ensure_ascii=False).encode("utf-8")
    assert root["c"][0]["n"] == "bad�dir"


def test_progress_lines_and_done(tree, tmp_path):
    out = io.StringIO()
    dest = tmp_path / "out" / "1.json.gz"
    done = scan.run(str(tree), str(dest), 7, params=TINY, progress_every=0.0, stdout=out, mounts_below=set())
    lines = [json.loads(x) for x in out.getvalue().splitlines()]
    assert lines[-1] == done and done["t"] == "done" and done["scan_id"] == 7
    prog = [x for x in lines if x["t"] == "progress"]
    assert prog and {"dirs", "files", "bytes", "path"} <= prog[0].keys()
    assert done["scanned"] == total_du(tree) and done["files"] == 6 and done["denied"] == 0
    assert done["cpu_s"] >= 0 and done["maxrss_kb"] > 0
    with gzip.open(dest) as f:
        tf = json.load(f)
    assert tf["v"] == 1 and tf["mount"] == str(tree) and tf["scan_id"] == 7
    assert tf["root"]["s"] == done["scanned"] and tf["denied_paths"] == []
    assert not os.path.exists(str(dest) + ".tmp")


def test_atomic_write_leaves_old_file_on_failure(tmp_path, monkeypatch):
    dest = tmp_path / "t.json.gz"
    scan.write_tree(str(dest), "/m", 1, {"n": "/m", "k": "d", "s": 1, "f": 0, "d": 0, "t": 0}, [])
    before = dest.read_bytes()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(scan.gzip.GzipFile, "write", boom)
    with pytest.raises(OSError):
        scan.write_tree(str(dest), "/m", 2, {"n": "/m", "k": "d", "s": 2, "f": 0, "d": 0, "t": 0}, [])
    assert dest.read_bytes() == before and not (tmp_path / "t.json.gz.tmp").exists()


def test_cli_subprocess(tree, tmp_path):
    dest = tmp_path / "cli.json.gz"
    r = subprocess.run([sys.executable, "-m", "panescope.storage.scan", "--mount", str(tree), "--out", str(dest),
                        "--scan-id", "3", "--min-dir", str(64 * KIB), "--progress-every", "0"],
                       cwd=BACKEND, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    done = json.loads(r.stdout.splitlines()[-1])
    assert done["t"] == "done" and done["scanned"] == total_du(tree) and dest.exists()


def test_cli_missing_mount_reports_error(tmp_path):
    r = subprocess.run([sys.executable, "-m", "panescope.storage.scan", "--mount", str(tmp_path / "nope"),
                        "--out", str(tmp_path / "x.json.gz"), "--scan-id", "1"],
                       cwd=BACKEND, capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and json.loads(r.stdout.splitlines()[-1])["t"] == "error"


def test_mountinfo_parsing(tmp_path):
    mi = tmp_path / "mountinfo"
    mi.write_text("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
                  "30 22 8:2 / /mnt/my\\040disk rw - ext4 /dev/sdb rw\n"
                  "31 22 8:3 / /srv rw - ext4 /dev/sdc rw\n"
                  "32 31 7:1 / /srv/media rw - ext4 /dev/loop1 rw\n")
    pts = scan.mount_points(str(mi))
    assert "/mnt/my disk" in pts
    assert scan.nested_mounts("/srv", pts) == {"/srv/media"}
    assert scan.nested_mounts("/", pts) == {"/mnt/my disk", "/srv", "/srv/media"}


def test_progress_inside_one_large_folder(tmp_path):
    """One flat folder of a few hundred files reports progress while it is listed: on a drive that
    answers slowly the scheduler would otherwise see no line for minutes and give the scan up."""
    big = tmp_path / "flat"
    big.mkdir()
    for i in range(300):
        (big / f"f{i:03}").write_bytes(b"x")
    ticks = iter(range(0, 10_000, 5))
    seen = []
    walk(str(tmp_path), mounts_below=set(), progress=lambda st: seen.append(st.path),
         progress_every=2.0, clock=lambda: float(next(ticks)))
    assert seen.count(str(big)) >= 4      # every 64 entries, not once per folder
