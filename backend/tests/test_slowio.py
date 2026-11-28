"""The limited pool for drives marked as slow (``panescope/slowio.py``): where a path leads, found without
touching the drive, and the pool's limit and bound."""
import asyncio
import concurrent.futures
import os
import random
import threading
import time

import pytest

from panescope import slowio
from panescope.storage import mounts
from tests.slowfake import BoundPassed, HungDrive, bounded, realpath_311


@pytest.fixture(autouse=True)
def _hard_bound():
    with bounded(30):
        yield


def test_the_hard_bound_ends_a_wait_without_end():
    with pytest.raises(BoundPassed):
        with bounded(0.2):
            threading.Event().wait(20)


def marked(*paths: str, text: str = "") -> slowio.Marked:
    return slowio.Marked(mounts.slow_test(list(paths), text), tuple(mounts.slow_roots(list(paths), text)))


@pytest.fixture
def tree(tmp_path, monkeypatch):
    t = os.path.realpath(tmp_path)
    drive = f"{t}/drive"
    os.makedirs(f"{drive}/in/deep")
    os.makedirs(f"{t}/home/work")
    os.symlink(f"{drive}/in", f"{t}/home/abs")               # absolute link into the drive
    os.symlink("../drive/in", f"{t}/home/rel")               # relative link into the drive
    os.symlink("abs", f"{t}/home/chain")                     # a link to a link into it
    os.symlink("work", f"{t}/home/plain")                    # a link that stays out
    os.symlink("loop", f"{t}/home/loop")                     # a link to itself
    hang = HungDrive(drive).install(monkeypatch)
    hang.hung = True   # anything that touches the drive would wait (and fail the test by its time)
    yield t, drive, hang
    hang.end()


@pytest.mark.parametrize("path,hit", [
    ("drive", True), ("drive/in/deep", True), ("home/abs", True), ("home/abs/deep/x", True),
    ("home/rel/deep", True), ("home/chain", True), ("home/work/../abs", True), ("home/plain", False),
    ("home/plain/x", False), ("home/missing/x", False), ("home/loop", True), ("home/work/../../drive", True),
])
def test_reach_finds_the_drive_without_touching_it(tree, path, hit):
    t, drive, hang = tree
    got, _ = slowio.reach(f"{t}/{path}", marked(drive))
    assert (got == drive) is hit
    assert hang.calls == []


def test_reach_gives_the_real_path(tree):
    t, drive, _ = tree
    assert slowio.reach(f"{t}/home/plain", marked(drive)) == (None, f"{t}/home/work")
    assert slowio.reach(f"{t}/home/rel/deep", marked(drive)) == (drive, f"{drive}/in/deep")
    assert slowio.reach(f"{t}/home/nope/a", marked(drive)) == (None, f"{t}/home/nope/a")


def test_below_finds_a_drive_mounted_under_a_folder(tree):
    t, drive, _ = tree
    mk = marked(drive)
    assert mk.below(t) == drive and mk.below("/") == drive and mk.below(drive) == drive
    assert mk.below(f"{t}/home") is None and mk.below(f"{t}/dri") is None


def test_marked_follows_the_config(monkeypatch, tmp_path):
    monkeypatch.delenv("PANESCOPE_STORAGE_SLOW", raising=False)
    assert slowio.marked() is None and slowio.drive_of("/anything") is None
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", f"{tmp_path}/d")
    assert slowio.marked().test(f"{tmp_path}/d/x") == f"{tmp_path}/d"


# --- the pool -------------------------------------------------------------------------------------

@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(slowio, "LIMIT", 0.3)
    gate = threading.Event()
    drive = f"/fake-drive-{os.getpid()}-{time.monotonic_ns()}"
    yield drive, gate
    gate.set()


def test_limit_answers_no_answer_and_keeps_the_bound(pool):
    drive, gate = pool
    running = []

    def stuck():
        running.append(threading.current_thread().name)
        gate.wait(10)
        return "late"

    async def main():
        t = time.monotonic()
        got = await asyncio.gather(*(slowio.run(drive, stuck) for _ in range(slowio.WORKERS + 3)),
                                   return_exceptions=True)
        return got, time.monotonic() - t
    got, dt = asyncio.run(main())
    assert all(isinstance(g, slowio.NoAnswer) and g.drive == drive for g in got)
    assert dt < 0.3 + 1.0
    assert len(running) == slowio.WORKERS and all(n.startswith("panescope-slow") for n in running)

    async def again():
        t = time.monotonic()
        with pytest.raises(slowio.NoAnswer):
            await slowio.run(drive, lambda: "x")
        return time.monotonic() - t
    assert asyncio.run(again()) < 0.1   # every thread stuck: refused at once
    gate.set()
    end = time.monotonic() + 3
    while slowio.pool_for(drive).busy and time.monotonic() < end:
        time.sleep(0.01)
    assert asyncio.run(slowio.run(drive, lambda: "back")) == "back"


def test_a_free_thread_is_waited_for_within_the_limit(pool, monkeypatch):
    drive, gate = pool
    monkeypatch.setattr(slowio, "LIMIT", 2.0)

    async def main():
        busy = [asyncio.ensure_future(slowio.run(drive, time.sleep, 0.2)) for _ in range(slowio.WORKERS)]
        await asyncio.sleep(0.05)
        r = await slowio.run(drive, lambda: "after")   # waits for one of them, then runs
        await asyncio.gather(*busy)
        return r
    assert asyncio.run(main()) == "after"


def test_a_late_result_is_discarded_in_the_pool(pool):
    drive, gate = pool
    seen = []

    def slow_open():
        gate.wait(10)
        return 42

    async def main():
        with pytest.raises(slowio.NoAnswer):
            await slowio.run(drive, slow_open, discard=lambda r: seen.append((r, threading.current_thread().name)))
    asyncio.run(main())
    assert seen == []
    gate.set()
    end = time.monotonic() + 3
    while not seen and time.monotonic() < end:
        time.sleep(0.01)
    assert seen and seen[0][0] == 42 and seen[0][1].startswith("panescope-slow")


def test_errors_come_back_to_the_caller(pool):
    drive, _ = pool

    def bad():
        raise FileNotFoundError("gone")
    with pytest.raises(FileNotFoundError):
        asyncio.run(slowio.run(drive, bad))


def test_later_runs_once_a_thread_is_free(pool):
    drive, gate = pool
    done = threading.Event()
    futs = [slowio.submit(drive, gate.wait, 10) for _ in range(slowio.WORKERS)]
    assert all(f is not None for f in futs) and slowio.submit(drive, lambda: 1) is None
    slowio.later(drive, done.set)
    assert not done.wait(0.2)
    gate.set()
    assert done.wait(3)


def test_close_on_an_ordinary_drive_is_at_once(tmp_path):
    fd = os.open(tmp_path, os.O_RDONLY)
    slowio.close(fd, None)
    with pytest.raises(OSError):
        os.fstat(fd)


# --- what reach guarantees: realpath's walk, the kernel's inside it, and the normpath form -------------

@pytest.fixture
def odd(tree):
    """``tree`` with the odd shapes: a file, a link whose ``..`` the text and the kernel read apart, a long chain."""
    t, drive, hang = tree
    os.makedirs(f"{t}/home/work/a/b")
    with open(f"{t}/home/file", "w") as f:
        f.write("x")
    os.symlink("work/a/b", f"{t}/home/deep")   # deep/../.. is home/work for the kernel, t for normpath
    prev = f"{drive}/in"
    for i in range(60):                        # more links than the kernel follows (40); realpath follows all
        os.symlink(prev, f"{t}/home/c{i}")
        prev = f"{t}/home/c{i}"
    return t, drive, hang


@pytest.mark.parametrize("path", [
    "home/missing/../../drive/in", "home/missing/x/../../../drive", "home/loop/../../drive/in",
    "home/file/../../drive", "home//missing//..//..//drive", "home/deep/../../drive", "home/abs/.",
    "drive/.", "home/c59", "home/c59/deep", "home/abs/../in", "home/missing/../abs",
])
def test_reach_finds_the_drive_where_realpath_or_the_text_would_go(odd, path):
    """A part that does not exist, a link loop, a file with parts after it: realpath keeps them as text and
    walks on, so reach does; ``link/..`` read as text (normpath) as well; a chain longer than the kernel's."""
    t, drive, hang = odd
    assert slowio.reach(f"{t}/{path}", marked(drive))[0] == drive
    assert hang.calls == []


@pytest.mark.parametrize("path", [
    "home/missing/x", "home/missing/../work", "home/file/../work/a", "home/deep",
    "home/deep/..", "home/work/a/b/.", "home//work//",
])
def test_reach_walks_as_realpath_where_no_drive_is_entered(odd, path):
    t, drive, hang = odd
    p = f"{t}/{path}"
    assert slowio.reach(p, marked(drive)) == (None, os.path.realpath(p))
    assert hang.calls == []


def test_slowio_realpath_does_not_pass_a_missing_part_onto_the_drive(tree, monkeypatch):
    t, drive, hang = tree
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", drive)
    assert slowio.realpath(f"{t}/home/nonexist/../../drive/in/deep") == f"{drive}/in/deep"
    assert slowio.realpath(f"{t}/home/deep-not/../plain") == f"{t}/home/work"
    assert hang.calls == []


def test_young_leaves_out_a_call_on_a_stuck_pool(pool):
    drive, gate = pool
    fresh = concurrent.futures.Future()
    fresh.since, fresh.drive = time.monotonic(), drive
    assert slowio.young([fresh])[0] == [fresh]                # the pool answers: worth waiting for
    assert all(slowio.submit(drive, gate.wait, 10) is not None for _ in range(slowio.WORKERS))
    time.sleep(slowio.LIMIT + 0.05)                          # every thread busy, past the limit: stuck
    assert slowio.pool_for(drive).stuck()
    fresh.since = time.monotonic()                           # young by its own time
    assert slowio.young([fresh]) == ([], 0.0)


def test_a_walk_past_its_bound_names_a_drive(odd, monkeypatch):
    t, drive, hang = odd
    monkeypatch.setattr(slowio, "MAX_STEPS", 3)
    assert slowio.reach(f"{t}/home/work/a/b", marked(drive))[0] == drive   # five parts: past the bound
    assert hang.calls == []


# --- the walk's own rule: realpath's answer on any Python, loops failing closed --------------------------

@pytest.fixture
def loop311(tree):
    """The shape Python 3.11's realpath and 3.13's read apart: ``L -> L``, ``B -> <elsewhere>/a/b``,
    ``A -> L/../B/../../drive/in``. 3.11 stops at the loop and folds the rest as text, onto the drive; 3.13
    keeps ``L`` as text and walks on, elsewhere; the kernel gives up at the loop (``ELOOP``)."""
    t, drive, hang = tree
    os.makedirs(f"{t}/elsewhere/a/b")
    os.symlink("L", f"{t}/home/L")
    os.symlink(f"{t}/elsewhere/a/b", f"{t}/home/B")
    os.symlink("L/../B/../../drive/in", f"{t}/home/A")
    return t, drive, hang


def test_a_loop_names_a_drive_where_any_realpath_could_go(loop311):
    t, drive, hang = loop311
    p = f"{t}/home/A/deep"
    assert realpath_311(p).startswith(drive + "/")   # the shape is the one 3.11 resolves onto the drive
    w = slowio.walk(p, marked(drive))
    assert (w.drive, w.loop) == (None, True)
    assert slowio.reach(p, marked(drive))[0] == drive   # fails closed: handled in the drive's pool
    assert slowio.reach(f"{t}/home/L", marked(drive))[0] == drive
    assert hang.calls == []


def test_slowio_realpath_never_asks_the_standard_library(loop311, monkeypatch):
    """With a drive marked, the walk decides: the running Python's realpath (here 3.11's) is never called
    outside the drive's pool; with nothing marked it is, as before."""
    t, drive, hang = loop311
    monkeypatch.setattr(os.path, "realpath", realpath_311)
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", drive)
    p = f"{t}/home/A/deep"
    assert slowio.realpath(p) == slowio.walk(p, marked(drive)).real
    assert not slowio.realpath(p).startswith(drive)
    assert slowio.realpath(f"{t}/home/plain/x") == f"{t}/home/work/x"
    assert hang.calls == []
    monkeypatch.delenv("PANESCOPE_STORAGE_SLOW")
    assert slowio.realpath(f"{t}/home/plain/x") == realpath_311(f"{t}/home/plain/x")


def test_in_the_drives_own_pool_its_paths_get_realpath(tree, monkeypatch):
    t, drive, hang = tree
    hang.hung = False
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", drive)
    os.symlink("deep", f"{drive}/in/inner")
    p = f"{t}/home/abs/inner"
    assert slowio.realpath(p) == f"{drive}/in/inner"   # the walk stops at the drive: the rest as given
    assert hang.calls == []
    fut = slowio.submit(drive, slowio.realpath, p)
    assert fut.result(5) == f"{drive}/in/deep"
    assert {n for _, n in hang.calls} and all(n.startswith("panescope-slow") for _, n in hang.calls)


def _random_tree(t: str, rnd: random.Random) -> list[str]:
    names = ["a", "b", "c", "d", "e"]
    dirs = [t]
    for _ in range(30):
        p = f"{rnd.choice(dirs)}/{rnd.choice(names)}"
        if os.path.lexists(p):
            continue
        r = rnd.random()
        if r < 0.3:
            os.mkdir(p)
            dirs.append(p)
        elif r < 0.4:
            open(p, "w").close()
        else:
            parts = [rnd.choice([*names, "..", ".", "missing", ""]) for _ in range(rnd.randint(1, 4))]
            target = "/".join(parts) or "."
            if rnd.random() < 0.3:
                target = f"{rnd.choice(dirs)}/{target}"
            try:
                os.symlink(target, p)
            except OSError:
                pass
    return dirs


@pytest.mark.parametrize("seed", range(60))
def test_the_walk_is_realpath_wherever_it_meets_no_loop(tmp_path, seed):
    """Generated trees of folders, files and links (relative, absolute, with ``..``, ``.``, missing parts,
    loops): for every path whose walk meets no loop, the walked path is the running Python's realpath (the
    suite runs under 3.11 and 3.13)."""
    rnd = random.Random(seed)
    t = os.path.realpath(tmp_path)
    dirs = _random_tree(t, rnd)
    mk = marked(f"{t}/never-in-the-tree")
    walked = loops = 0
    for _ in range(120):
        comps = [rnd.choice(["a", "b", "c", "d", "e", "..", ".", "", "missing"]) for _ in range(rnd.randint(0, 6))]
        p = "/".join([rnd.choice(dirs), *comps])
        w = slowio.walk(p, mk)
        assert w.drive is None, p
        if w.loop:
            loops += 1
            assert slowio.reach(p, mk)[0] == mk.assumed()
            continue
        walked += 1
        assert w.real == os.path.realpath(p), p
    assert walked >= 20, (walked, loops)


def test_the_walk_keeps_each_link_it_resolved(tree):
    """``k<i> -> k<i-1>/../k<i-1>``: each link is resolved once (its cache), as realpath does; without the
    cache the walk would take 2**30 steps, pass its bound and name a drive."""
    t, drive, hang = tree
    os.symlink("work", f"{t}/home/k0")
    for i in range(1, 31):
        os.symlink(f"k{i - 1}/../k{i - 1}", f"{t}/home/k{i}")
    p = f"{t}/home/k30/x"
    assert slowio.reach(p, marked(drive)) == (None, f"{t}/home/work/x") == (None, os.path.realpath(p))
    assert hang.calls == []


def test_a_link_on_a_proc_file_system_names_a_drive(tree, monkeypatch):
    """``/proc/<pid>/root`` and its kind are not where their text says: such a link fails closed."""
    t, drive, hang = tree
    m = marked(drive)
    mk = slowio.Marked(m.test, m.roots, ("/proc",))
    assert slowio.reach(f"/proc/self/root{t}/home/work", mk)[0] == drive
    assert slowio.reach(f"{t}/home/plain", mk) == (None, f"{t}/home/work")
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", drive)
    assert "/proc" in slowio.marked().magic
    assert hang.calls == []


def test_classification_tests_entries_by_the_walked_root(tree, monkeypatch):
    """A projects root reached through a link: its entries are tested by the root's real path, so the marked
    drive among them is not touched."""
    from pathlib import Path

    from panescope.projects import classify
    t, drive, hang = tree
    os.symlink(t, f"{t}/home/rootlink")
    monkeypatch.setenv("PANESCOPE_STORAGE_SLOW", drive)
    classify.clear_cache()
    cls = classify.build(Path(f"{t}/home/rootlink"))
    assert {e.name: e.drive for e in cls.entries}.get("drive") == drive
    assert hang.calls == []
