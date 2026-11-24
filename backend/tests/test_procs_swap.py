"""Swap totals from /proc/meminfo and the "swap by process" scan of /proc/<pid>/status (fake /proc only)."""
import os
import time

import pytest
from fastapi.testclient import TestClient

from panescope.config import Settings
from panescope.main import create_app
from panescope.procs import swap
from panescope.procs.recorder import ProcsState, Recorder
from panescope.procs.scan import CLK_TCK
from tests.conftest import ORIGIN, SECRET
from tests.procfake import BOOT_ID, BTIME, FakeProc
from tests.test_procs_recorder import mkrow

GOOD = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "op@example.test"}
KB = 1024

MEMINFO = """MemTotal:       263741404 kB
MemFree:        11878056 kB
MemAvailable:   244221540 kB
Cached:         35123456 kB
SwapCached:          920 kB
SwapTotal:     75497468 kB
SwapFree:       75455996 kB
Zswap:                 0 kB
"""


def status_text(name: str, vmswap_kb: int | None, uid: int = 2000) -> str:
    lines = [f"Name:\t{name}", "Umask:\t0022", "State:\tS (sleeping)", f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}",
             "VmRSS:\t   12345 kB", "VmPTE:\t     100 kB"]
    if vmswap_kb is not None:
        lines.append(f"VmSwap:\t{vmswap_kb:8d} kB")
    lines += ["HugetlbPages:\t       0 kB", "Threads:\t1", "voluntary_ctxt_switches:\t5"]
    return "\n".join(lines) + "\n"


class SwapProc(FakeProc):
    def __init__(self, root, meminfo: str | None = MEMINFO):
        super().__init__(root)
        if meminfo is not None:
            (self.root / "meminfo").write_text(meminfo)

    def add_swap(self, pid: int, vmswap_kb: int | None, **kw) -> None:
        self.add(pid, **kw)
        (self.root / str(pid) / "status").write_text(status_text(kw.get("comm", "python"), vmswap_kb))


# --- parsing --------------------------------------------------------------------------------

def test_meminfo_totals_in_bytes(tmp_path):
    SwapProc(tmp_path)
    m = swap.read_meminfo(str(tmp_path))
    assert m == {"total": 75497468 * KB, "free": 75455996 * KB, "used": (75497468 - 75455996) * KB,
                 "cached": 920 * KB, "page_cache": 35123456 * KB}


def test_meminfo_no_swap_at_all(tmp_path):
    SwapProc(tmp_path, meminfo="MemTotal: 1000 kB\nSwapCached: 0 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
    assert swap.read_meminfo(str(tmp_path)) == {"total": 0, "free": 0, "used": 0, "cached": 0, "page_cache": None}


@pytest.mark.parametrize("line", ["Cached: lots kB\n", "Cached:\n", ""])
def test_meminfo_page_cache_missing_or_odd_is_none_and_keeps_the_swap_numbers(tmp_path, line):
    SwapProc(tmp_path, meminfo=line + "SwapTotal: 10 kB\nSwapFree: 4 kB\n")
    m = swap.read_meminfo(str(tmp_path))
    assert m["page_cache"] is None and m["used"] == 6 * KB


@pytest.mark.parametrize("text", [None, "", "MemTotal: 1000 kB\n", "SwapTotal: lots kB\nSwapFree: 0 kB\n"])
def test_meminfo_unreadable_or_odd_is_none(tmp_path, text):
    SwapProc(tmp_path, meminfo=text)
    assert swap.read_meminfo(str(tmp_path)) is None


def test_meminfo_used_never_negative(tmp_path):
    SwapProc(tmp_path, meminfo="SwapTotal: 10 kB\nSwapFree: 12 kB\n")
    assert swap.read_meminfo(str(tmp_path))["used"] == 0


def test_parse_vmswap():
    assert swap.parse_vmswap(status_text("x", 4096).encode()) == 4096 * KB
    assert swap.parse_vmswap(status_text("x", 0).encode()) == 0
    assert swap.parse_vmswap(status_text("kthreadd", None).encode()) is None   # kernel threads, zombies
    assert swap.parse_vmswap(b"VmSwap:\tjunk kB\n") is None
    assert swap.parse_vmswap(b"") is None


def test_status_euid():
    from panescope.procs.scan import status_euid
    assert status_euid(status_text("x", 1, uid=2000).encode()) == 2000
    assert status_euid(b"Name:\tx\nUid:\t0\t998\t998\t998\nGid:\t0\t0\t0\t0\n") == 998
    assert status_euid(b"Uid:\t5\t6\t7\t8\n") == 6                        # the first line counts too
    assert status_euid(b"Name:\tx\n") is None
    assert status_euid(b"Name:\tx\nUid:\tjunk\n") is None
    assert status_euid(b"") is None


# --- the scan -------------------------------------------------------------------------------------

def test_holders_largest_first_and_only_above_zero(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    fp.add_swap(11, 5000)
    fp.add_swap(12, 0)                                   # nothing in swap: left out
    fp.add_swap(13, None, comm="kworker/0:1", flags=0x00200000, ppid=2)   # kernel thread: no VmSwap line
    fp.add_swap(14, 300)
    rows, unreadable = swap.holders(str(tmp_path))
    assert [(r.pid, r.swap) for r in rows] == [(11, 5000 * KB), (14, 300 * KB), (10, 100 * KB)]
    assert unreadable == 0


def test_holders_limit(tmp_path):
    fp = SwapProc(tmp_path)
    for pid in range(100, 160):
        fp.add_swap(pid, pid)
    rows, _ = swap.holders(str(tmp_path), limit=swap.MAX_ROWS)
    assert len(rows) == swap.MAX_ROWS == 50
    assert rows[0].pid == 159 and rows[-1].pid == 110


def test_holders_skip_a_process_that_vanished(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    fp.add_swap(11, 200)
    (tmp_path / "12").mkdir()                            # listed, but its files are already gone
    rows, unreadable = swap.holders(str(tmp_path))
    assert [r.pid for r in rows] == [11, 10]
    assert unreadable == 0                               # gone is not "could not read"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_holders_skip_and_count_an_unreadable_status(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    fp.add_swap(11, 900)
    (tmp_path / "11" / "status").chmod(0)
    rows, unreadable = swap.holders(str(tmp_path))
    assert [r.pid for r in rows] == [10]
    assert unreadable == 1


def test_holders_uid_is_the_effective_uid_of_the_status_file(tmp_path):
    # A process that is not dumpable has its /proc files owned by root; the Uid line still names its user.
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    (tmp_path / "10" / "status").write_text(status_text("rsyslogd", 100).replace(
        "Uid:\t2000\t2000\t2000\t2000", "Uid:\t0\t4321\t4321\t4321"))
    rows, _ = swap.holders(str(tmp_path))
    assert rows[0].uid == 4321


def test_holders_uid_without_a_uid_line_is_the_status_owner(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    (tmp_path / "10" / "status").write_text("Name:\tx\nVmSwap:\t     100 kB\n")
    rows, _ = swap.holders(str(tmp_path))
    assert rows[0].uid == os.geteuid()


# --- the view -------------------------------------------------------------------------------------

def view(root, **kw) -> swap.SwapView:
    return swap.SwapView(proc_root=str(root), ttl=0, **kw)


def test_view_rows_carry_user_command_and_start_time(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 2048, comm="python", argv=["python", "train.py", "--big"], start_ticks=500, rss=8 << 20)
    out = view(tmp_path).get()
    assert out["total"] == 75497468 * KB and out["used"] == (75497468 - 75455996) * KB
    assert out["cached"] == 920 * KB and out["unreadable"] == 0
    (p,) = out["procs"]
    assert p["pid"] == 10 and p["swap"] == 2048 * KB and p["name"] == "python"
    assert p["cmdline"] == "python train.py --big" and p["rss"] == 8 << 20
    assert p["start_time"] == round(BTIME + 500 / CLK_TCK, 2)
    assert p["user"] and p["proc_id"] is None


def test_view_no_swap_at_all_skips_the_scan(tmp_path, monkeypatch):
    fp = SwapProc(tmp_path, meminfo="SwapTotal: 0 kB\nSwapFree: 0 kB\nSwapCached: 0 kB\n")
    fp.add_swap(10, 100)                                 # cannot happen; proves the scan is not run
    out = view(tmp_path).get()
    assert out["total"] == 0 and out["used"] == 0 and out["procs"] == []


def test_view_meminfo_unreadable(tmp_path):
    fp = SwapProc(tmp_path, meminfo=None)
    fp.add_swap(10, 100)
    out = view(tmp_path).get()
    assert out["total"] is None and out["used"] is None and out["procs"] == []


def test_view_drops_a_process_whose_stat_vanished_after_status(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    fp.add_swap(11, 200)
    (tmp_path / "11" / "stat").unlink()
    assert [p["pid"] for p in view(tmp_path).get()["procs"]] == [10]


def test_view_caches_within_ttl(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    v = swap.SwapView(proc_root=str(tmp_path), ttl=60)
    first = v.get()
    fp.add_swap(11, 999)
    assert v.get() is first


def test_view_links_recorded_processes(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100, start_ticks=100)
    fp.add_swap(11, 200, start_ticks=7)
    db = tmp_path / "rec.sqlite"
    r = Recorder(db, gpus=None)
    r.open()
    r.write(int(time.time()), [mkrow(10, start_ticks=100)], BOOT_ID)    # same pid and start: recorded
    r.write(int(time.time()), [mkrow(11, start_ticks=8)], BOOT_ID)      # same pid, other start: a reuse
    r.close()
    out = view(tmp_path, db_path=db).get()
    ids = {p["pid"]: p["proc_id"] for p in out["procs"]}
    assert isinstance(ids[10], int) and ids[11] is None


def test_view_broken_recorder_db_means_no_links(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    db = tmp_path / "rec.sqlite"
    db.write_bytes(b"not a database")
    assert view(tmp_path, db_path=db).get()["procs"][0]["proc_id"] is None
    assert view(tmp_path, db_path=tmp_path / "missing.sqlite").get()["procs"][0]["proc_id"] is None


# --- the route ------------------------------------------------------------------------------------

def test_route(tmp_path):
    fp = SwapProc(tmp_path)
    fp.add_swap(10, 100)
    app = create_app(Settings(secret=SECRET, allowed_origin=ORIGIN))
    st = app.state.procs = ProcsState(enabled=False, db_path=tmp_path / "rec.sqlite")
    st.swap = swap.SwapView(proc_root=str(tmp_path), ttl=0)
    with TestClient(app) as c:
        assert c.get("/api/system/swap").status_code == 401
        r = c.get("/api/system/swap", headers=GOOD)
        assert r.status_code == 200
        body = r.json()
        assert body["total"] == 75497468 * KB and [p["pid"] for p in body["procs"]] == [10]
