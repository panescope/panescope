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
"""
from __future__ import annotations

import argparse
import gzip
import heapq
import json
import os
import re
import resource
import stat as stat_mod
import sys
import time
from typing import Callable, TextIO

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


class Stats:
    __slots__ = ("dirs", "files", "bytes", "denied", "errors", "nodes", "denied_paths", "path")

    def __init__(self) -> None:
        self.dirs = self.files = self.bytes = self.denied = self.errors = self.nodes = 0
        self.denied_paths: list[str] = []
        self.path = ""


class _Frame:
    """One directory being walked. ``sub`` holds the pending subdirectories."""
    __slots__ = ("path", "name", "depth", "sub", "size", "files", "dirs", "mtime", "kids",
                 "big", "sf_n", "sf_s", "od_n", "od_s", "od_f")

    def __init__(self, path: str, name: str, depth: int, own_size: int, own_mtime: int) -> None:
        self.path, self.name, self.depth = path, name, depth
        self.sub: list[tuple[str, int, int]] = []
        self.size, self.files, self.dirs, self.mtime = own_size, 0, 0, own_mtime
        self.kids: list[dict] = []
        self.big: list[tuple[int, str, int]] = []      # min-heap of (size, name, mtime)
        self.sf_n = self.sf_s = 0
        self.od_n = self.od_s = self.od_f = 0


def _leaf(name: str, kind: str, size: int, mtime: int) -> dict:
    return {"n": safe_name(name), "k": kind, "s": size, "f": 1 if kind == "f" else 0, "d": 0, "t": mtime}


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

    def special(fr: _Frame, name: str, kind: str, mtime: int) -> None:
        fr.dirs += 1
        st.nodes += 1
        fr.kids.append(_leaf(name, kind, 0, mtime))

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
            st.denied += 1
            if len(st.denied_paths) < DENIED_PATHS_MAX:
                st.denied_paths.append(safe_name(path))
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
                if below and child_path(path, e.name) in below:
                    # A mount point from the mount table: known by its path, never stat'ed (a drive
                    # mounted there that does not answer would hold the scan in the kernel).
                    special(fr, e.name, "m", 0)
                    continue
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                try:
                    s = e.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    st.errors += 1
                    if is_dir:
                        st.denied += 1
                        if len(st.denied_paths) < DENIED_PATHS_MAX:
                            st.denied_paths.append(safe_name(child_path(path, e.name)))
                        special(fr, e.name, "x", 0)
                    else:
                        fr.files += 1
                        st.files += 1
                        fr.sf_n += 1
                    continue
                mt = int(s.st_mtime)
                if is_dir and stat_mod.S_ISDIR(s.st_mode):
                    if s.st_dev != dev:
                        special(fr, e.name, "m", mt)
                        if mt > fr.mtime:
                            fr.mtime = mt
                    else:
                        fr.sub.append((e.name, s.st_blocks * 512, mt))
                    continue
                if s.st_nlink > 1:
                    if s.st_ino in seen:
                        continue
                    seen.add(s.st_ino)
                sz = s.st_blocks * 512
                fr.files += 1
                fr.size += sz
                st.files += 1
                st.bytes += sz
                if mt > fr.mtime:
                    fr.mtime = mt
                if sz >= p.min_file and p.max_files > 0:
                    if len(fr.big) < p.max_files:
                        heapq.heappush(fr.big, (sz, e.name, mt))
                        continue
                    if sz > fr.big[0][0]:
                        sz, _, _ = heapq.heapreplace(fr.big, (sz, e.name, mt))
                fr.sf_n += 1
                fr.sf_s += sz
        return fr

    def finish(fr: _Frame) -> dict:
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

    def add(parent: _Frame, node: dict, depth: int) -> None:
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

    first = open_dir(mount, mount, 0, root_st.st_blocks * 512, int(root_st.st_mtime))
    st.nodes += 1
    if not isinstance(first, _Frame):
        return (first or _leaf(mount, "x", 0, 0)), st
    stack = [first]
    root: dict | None = None
    while stack:
        top = stack[-1]
        if top.sub:
            name, size, mt = top.sub.pop()
            path = child_path(top.path, name)
            child = open_dir(path, name, top.depth + 1, size, mt)
            if child is None:
                continue
            st.nodes += 1
            if isinstance(child, _Frame):
                stack.append(child)
            else:
                add(top, child, top.depth + 1)
            tick(path)
            continue
        stack.pop()
        node = finish(top)
        if stack:
            add(stack[-1], node, top.depth)
        else:
            root = node
    assert root is not None
    root["n"] = mount
    return root, st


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


def write_tree(path: str, mount: str, scan_id: int, root: dict, denied_paths: list[str]) -> int:
    """Atomic gzip JSON write (temp + rename). Returns the file size."""
    tmp = path + ".tmp"
    data = json.dumps({"v": 1, "mount": mount, "scan_id": scan_id, "root": root, "denied_paths": denied_paths},
                      separators=(",", ":")).encode()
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
    ru = resource.getrusage(resource.RUSAGE_SELF)
    done = {"t": "done", "scan_id": scan_id, "scanned": root["s"], "files": root["f"], "dirs": root["d"],
            "denied": st.denied, "errors": st.errors, "nodes": count_nodes(root),
            "wall_s": round(time.monotonic() - t0, 3), "cpu_s": round(ru.ru_utime + ru.ru_stime, 3),
            "maxrss_kb": peak_rss_kb(), "out": out_path, "out_bytes": size}
    _emit(out, done)
    return done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m panescope.storage.scan")
    ap.add_argument("--mount", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--scan-id", type=int, required=True)
    ap.add_argument("--progress-every", type=float, default=PROGRESS_EVERY)
    ap.add_argument("--min-dir", type=int, default=MIN_DIR)
    ap.add_argument("--min-file", type=int, default=MIN_FILE)
    ap.add_argument("--keep-depth", type=int, default=KEEP_DEPTH)
    ap.add_argument("--max-dirs", type=int, default=MAX_DIRS)
    ap.add_argument("--max-files", type=int, default=MAX_FILES)
    a = ap.parse_args(argv)
    if not os.path.isabs(a.mount):
        ap.error("--mount must be absolute")
    params = Params(a.min_dir, a.min_file, a.keep_depth, a.max_dirs, a.max_files)
    try:
        run(a.mount, a.out, a.scan_id, params=params, progress_every=a.progress_every)
    except OSError as e:
        _emit(sys.stdout, {"t": "error", "error": f"{type(e).__name__}: {e}"[:500]})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
