"""Process scan, CPU deltas, heavy selection (D29), cmd_key/project/container (D30, D31), GPU map."""
import os

import pytest

from panescope.procs import scan
from panescope.procs.gpu import Gpus
from panescope.procs.scan import GIB, CLK_TCK, RawProc
from tests.procfake import BOOT_ID, BTIME, FakeNv, FakeProc


def raw(pid, cpu_rss=0, *, ppid=1, flags=0, start=100):
    return RawProc(pid=pid, ppid=ppid, comm="x", state="S", flags=flags, ticks=0, start_ticks=start,
                   rss=cpu_rss, uid=2000)


# --- raw scan ------------------------------------------------------------------------

def test_parse_stat_comm_with_spaces_and_parens():
    data = b"42 (we ird) (x)) R 7 42 42 0 -1 4194560 0 0 0 0 30 12 0 0 20 0 1 0 555 1000 10 0 0"
    p = scan.parse_stat_full(42, data, 2000)
    assert (p.comm, p.ppid, p.ticks, p.start_ticks, p.rss, p.uid) == ("we ird) (x)", 7, 42, 555,
                                                                      10 * scan.PAGE_SIZE, 2000)
    assert scan.parse_stat_full(1, b"garbage", 0) is None
    assert scan.parse_stat_full(1, b"1 (a) S 0 1", 0) is None


def test_scan_raw_fake_tree(tmp_path):
    fp = FakeProc(tmp_path)
    fp.add(10, comm="train", ticks=500, rss=2 * GIB)
    fp.add(2, comm="kthreadd", ppid=0, argv=[])
    fp.add(11, comm="kworker/0:1", ppid=2, argv=[])
    fp.add(12, comm="rcu", ppid=0, flags=scan.PF_KTHREAD, argv=[])
    (tmp_path / "self").mkdir()       # non-numeric entries are ignored
    procs = scan.scan_raw(str(tmp_path))
    assert set(procs) == {2, 10, 11, 12}
    assert procs[10].rss == 2 * GIB and procs[10].ticks == 500 and procs[10].uid == os.getuid()
    assert [p.pid for p in procs.values() if p.kernel_thread] == sorted([2, 11, 12], key=list(procs).index)
    assert not procs[10].kernel_thread
    assert scan.read_btime(str(tmp_path)) == BTIME and scan.read_boot_id(str(tmp_path)) == BOOT_ID


def test_scan_raw_root_owned_process_takes_its_user_from_status(tmp_path, monkeypatch):
    # A process that is not dumpable has /proc/<pid>/* owned by root; its Uid line names the real user.
    # Kernel threads and processes whose status says root stay root.
    fp = FakeProc(tmp_path)
    fp.add(10, comm="rsyslogd")
    fp.add(11, comm="sshd")
    fp.add(12, comm="rcu", ppid=0, flags=scan.PF_KTHREAD, argv=[])
    fp.add(13, comm="gone")
    (tmp_path / "10" / "status").write_text("Name:\trsyslogd\nUid:\t0\t106\t106\t106\n")
    (tmp_path / "11" / "status").write_text("Name:\tsshd\nUid:\t0\t0\t0\t0\n")
    (tmp_path / "12" / "status").write_text("Name:\trcu\nUid:\t7\t7\t7\t7\n")   # never read
    real = os.fstat

    def as_root(fd):
        st = list(real(fd))
        st[4] = 0
        return os.stat_result(st)
    monkeypatch.setattr(os, "fstat", as_root)
    procs = scan.scan_raw(str(tmp_path))
    assert {p: procs[p].uid for p in procs} == {10: 106, 11: 0, 12: 0, 13: 0}   # 13: no status file


def test_scanner_start_time_is_btime_plus_ticks(tmp_path):
    fp = FakeProc(tmp_path)
    fp.add(10, start_ticks=12345)
    sc = scan.Scanner(str(tmp_path))
    snap = sc.scan()
    assert sc.start_time(snap.procs[10]) == BTIME + 12345 / CLK_TCK


# --- CPU deltas ----------------------------------------------------------------------------

def test_cpu_tracker_deltas_and_pid_reuse(tmp_path):
    fp = FakeProc(tmp_path, uptime=1000.0)
    fp.add(10, ticks=0, start_ticks=100)
    fp.add(11, ticks=0, start_ticks=100)
    sc = scan.Scanner(str(tmp_path))
    first = sc.scan()
    assert first.interval is None and first.cpu == {}
    fp.set_uptime(1030.0)
    fp.set_ticks(10, 30 * CLK_TCK)                  # 30 s CPU in 30 s = 100 %
    fp.add(11, ticks=3 * CLK_TCK, start_ticks=1020 * CLK_TCK)   # pid reused, 10 s old, 3 s CPU
    fp.add(12, ticks=CLK_TCK, start_ticks=1025 * CLK_TCK)       # new, 5 s old, 1 s CPU
    snap = sc.scan()
    assert snap.interval == pytest.approx(30.0)
    assert snap.cpu[10] == pytest.approx(100.0)
    assert snap.cpu[11] == pytest.approx(30.0)     # measured over its own age, not old ticks
    assert snap.cpu[12] == pytest.approx(20.0)


# --- heavy selection ---------------------------------------------------------------------------

def test_select_heavy_rules():
    procs, cpu, gpu = {}, {}, {}
    # 40 light processes with distinct small CPU / RSS
    for i in range(100, 140):
        procs[i] = raw(i, (i - 100) * 1000)
        cpu[i] = (i - 100) * 0.1
    procs[1] = raw(1, 3 * GIB); cpu[1] = 0.0            # RSS ≥ 1 GiB
    procs[2] = raw(2, 10 * GIB, ppid=0); cpu[2] = 99.0  # kthreadd: never
    procs[3] = raw(3, 0, ppid=2); cpu[3] = 99.0         # kernel thread
    procs[4] = raw(4, 0); cpu[4] = 50.0                 # skipped (the scanner)
    procs[5] = raw(5, 0); gpu[5] = 1                    # GPU memory > 0
    procs[6] = raw(6, 0); cpu[6] = 10.0                 # exactly the CPU threshold
    procs[7] = raw(7, GIB - 1); cpu[7] = 0.0            # just under 1 GiB: top-10 RSS only
    sel = scan.select_heavy(procs, cpu, gpu, skip=[4])
    assert 2 not in sel and 3 not in sel and 4 not in sel
    assert {1, 5, 6} <= set(sel)
    top_cpu = sorted((p for p in procs if p not in (2, 3, 4)), key=lambda p: (cpu.get(p, 0), procs[p].rss),
                     reverse=True)[:20]
    assert sel[:20] == top_cpu
    top_rss = sorted((p for p in procs if p not in (2, 3, 4)), key=lambda p: procs[p].rss, reverse=True)[:10]
    assert set(top_rss) <= set(sel)
    assert 7 in sel
    # a light process outside both tops is not recorded
    assert 100 not in sel and 101 not in sel
    assert len(sel) == len(set(sel))


def test_select_heavy_caps_at_200_ranked_by_cpu():
    procs = {i: raw(i, 0) for i in range(1000, 1400)}
    cpu = {i: 10.0 + (i - 1000) * 0.01 for i in procs}   # all heavy
    sel = scan.select_heavy(procs, cpu, {})
    assert len(sel) == scan.MAX_ROWS
    assert set(sel) == set(range(1200, 1400))            # the 200 highest CPU


# --- cmd_key / project ----------------------------------------------------------------------------

@pytest.mark.parametrize("argv,key", [
    (["/home/x/miniconda3/envs/y/bin/python", "train.py", "--lr", "1e-3"], "python train.py --lr 1e-3"),
    (["/usr/bin/python3.11", "-m", "foo"], "python3.11 -m foo"),
    (["/home/x/Projects/p/.venv/bin/torchrun", "a.py"], "torchrun a.py"),
    (["/opt/tool/run", "x"], "/opt/tool/run x"),
    (["./run.sh", "x"], "./run.sh x"),
    (["node", "/srv/app.js"], "node /srv/app.js"),
    ([], "[kworker]"),
])
def test_cmd_key(argv, key):
    assert scan.cmd_key(argv, "kworker") == key


def test_cmd_key_truncated():
    assert len(scan.cmd_key(["python", "x" * 1000])) == scan.CMD_KEY_MAX


@pytest.fixture
def homes(tmp_path):
    """<tmp>/home/{alice,bob} with Projects/{solo (project), coll (collection of a, b)}."""
    base = tmp_path / "home"
    for user in ("alice", "bob"):
        pr = base / user / "Projects"
        (pr / "solo" / "src").mkdir(parents=True)
        (pr / "solo" / ".git").mkdir()
        for sub in ("a", "b"):
            (pr / "coll" / sub / "src").mkdir(parents=True)
            (pr / "coll" / sub / "CLAUDE.md").write_text("x")
        (base / user / "data" / "set").mkdir(parents=True)
    return base


def test_project_from_readable_cwd(homes):
    pr = homes / "alice" / "Projects"
    kw = dict(home_base=str(homes), projects_root=pr)
    assert scan.project_for(str(pr / "solo" / "src"), ["python"], **kw) == ("solo", False)
    assert scan.project_for(str(pr / "coll" / "a" / "src"), ["python"], **kw) == ("coll/a", False)


def test_project_guessed_from_argv(homes):
    kw = dict(home_base=str(homes), projects_root=homes / "alice" / "Projects")
    h = str(homes)
    # other user's process, cwd unreadable: guessed from argv
    assert scan.project_for(None, ["python", f"{h}/bob/Projects/solo/train.py"], **kw) == ("solo", True)
    assert scan.project_for(None, ["python", f"{h}/bob/Projects/coll/b/run.py"], **kw) == ("coll/b", True)
    assert scan.project_for(None, ["python", f"--data={h}/bob/Projects/solo/x"], **kw) == ("solo", True)
    # not local → no collections rule, first component
    assert scan.project_for(None, ["python", f"{h}/zed/Projects/far/sub/x.py"], **kw) == ("far", True)
    # first component below home when not under Projects
    assert scan.project_for(None, ["python", f"{h}/bob/data/set/x.npy"], **kw) == ("data", True)
    # interpreters / dot dirs / tool installs are not projects; files directly in home neither
    assert scan.project_for(None, [f"{h}/bob/miniconda3/envs/a/bin/python", "-c", "x"], **kw) is None
    assert scan.project_for(None, ["node", f"{h}/alice/.vscode-server/bin/x"], **kw) is None
    assert scan.project_for(None, ["python", f"{h}/bob/train.py"], **kw) is None
    assert scan.project_for(None, ["python", "/srv/x.py"], **kw) is None
    # env inside a project: the project wins
    assert scan.project_for(None, [f"{h}/bob/Projects/solo/.venv/bin/python", "x"], **kw) == ("solo", True)


def test_project_guessed_from_readable_cwd_outside_projects(homes):
    kw = dict(home_base=str(homes), projects_root=homes / "alice" / "Projects")
    assert scan.project_for(str(homes / "alice" / "data"), ["python"], **kw) == ("data", True)
    assert scan.project_for("/tmp", ["python"], **kw) is None


# --- containers ---------------------------------------------------------------------------------

CID = "4352a3d22d608c6046dd99d8dea7435d74cf12b7c01ce5efd8274515f31df149"


@pytest.mark.parametrize("text,cid", [
    (f"0::/system.slice/docker-{CID}.scope\n", CID),
    (f"12:cpu:/docker/{CID}\n0::/docker/{CID}\n", CID),
    ("0::/user.slice/user-2000.slice/session-6.scope\n", None),
    ("0::/system.slice/docker-1234.scope\n", None),
])
def test_container_id_of(text, cid):
    assert scan.container_id_of(text) == cid


def test_container_resolver_caches_and_survives_failure():
    calls = []

    def runner():
        calls.append(1)
        return f"{CID} shop-api-1\n"

    r = scan.ContainerResolver(runner, ttl=60)
    assert r.name(CID) == "shop-api-1"
    assert r.name(CID) == "shop-api-1"
    assert r.name("f" * 64) == "ffffffffffff"   # unknown, cache fresh → short id, no new call
    assert len(calls) == 1

    def bad():
        raise RuntimeError("docker down")

    r2 = scan.ContainerResolver(bad, ttl=60)
    assert r2.name(CID) == CID[:12]


# --- enrichment ----------------------------------------------------------------------------------

def test_enricher_row(tmp_path, homes):
    fp = FakeProc(tmp_path / "proc", uptime=1000.0)
    pr = homes / "alice" / "Projects"
    fp.add(50, comm="tmux: server", ppid=1, start_ticks=100)
    fp.add(51, comm="bash", ppid=50, start_ticks=200)
    fp.add(60, comm="python", ppid=51, start_ticks=300, rss=2 * GIB,
           argv=["/home/alice/miniconda3/bin/python", "train.py"], cwd=str(pr / "solo"), io=(1000, 2000),
           cgroup=f"0::/system.slice/docker-{CID}.scope\n")
    fp.add(70, comm="other", argv=["python", f"{homes}/bob/Projects/solo/x.py"])   # no cwd, no io: D28
    en = scan.Enricher(proc_root=str(fp.root), home_base=str(homes), projects_root=pr,
                       containers=scan.ContainerResolver(lambda: f"{CID} web\n"))
    sc = scan.Scanner(str(fp.root))
    sc.scan()
    fp.set_uptime(1030.0)
    snap = sc.scan()
    panes = {51: ("%3", "work:1.0")}
    r = en.row(snap.procs[60], start_time=sc.start_time(snap.procs[60]), cpu=12.345, gpu={0: 5, 1: 0},
               uptime=snap.uptime, interval=snap.interval, panes=panes, procs=snap.procs)
    assert (r.cmd_key, r.cwd, r.container, r.project, r.project_guessed) == (
        "python train.py", str(pr / "solo"), "web", "solo", False)
    assert (r.pane_id, r.pane_target, r.gpu_mem, r.gpus, r.cpu) == ("%3", "work:1.0", 5, [0], 12.35)
    assert r.io_read is None   # first reading of a long-lived process
    fp.add(60, comm="python", ppid=51, start_ticks=300, rss=2 * GIB,
           argv=["/home/alice/miniconda3/bin/python", "train.py"], cwd=str(pr / "solo"), io=(4000, 2000))
    fp.set_uptime(1060.0)
    snap = sc.scan()
    r = en.row(snap.procs[60], start_time=0, cpu=0, gpu=None, uptime=snap.uptime, interval=snap.interval,
               panes={}, procs=snap.procs)
    assert r.io_read == pytest.approx(100.0) and r.io_write == 0.0
    assert r.gpu_mem is None and r.gpus == [] and r.pane_id is None
    o = en.row(snap.procs[70], start_time=0, cpu=0, gpu={}, uptime=snap.uptime, interval=snap.interval,
               panes=panes, procs=snap.procs)
    assert (o.cwd, o.io_read, o.io_write, o.project, o.project_guessed, o.gpu_mem) == (
        None, None, None, "solo", True, 0)


def test_pane_of_walks_ppid_chain():
    procs = {p: raw(p, ppid=pp) for p, pp in ((10, 1), (11, 10), (12, 11), (20, 1))}
    panes = {10: ("%1", "s:0.0")}
    assert scan.pane_of(12, procs, panes) == ("%1", "s:0.0")
    assert scan.pane_of(10, procs, panes) == ("%1", "s:0.0")
    assert scan.pane_of(20, procs, panes) is None
    assert scan.pane_of(12, procs, {}) is None


# --- GPU ---------------------------------------------------------------------------------------

def test_gpus_per_pid_per_device():
    nv = FakeNv(compute={0: [(100, 5 << 30), (101, 1 << 20)], 1: [(100, 7 << 30)]},
                graphics={0: [(100, 5 << 30), (102, None)], 1: []})
    g = Gpus(nv)
    assert g.ok and [d["index"] for d in g.devices] == [0, 1]
    assert g.devices[0]["name"] == "NVIDIA Demo GPU 24GB" and g.devices[0]["mem_total"] == 24 << 30
    assert g.uuid_to_index() == {"GPU-00000000-aaaa-bbbb-cccc-dddddddddddd": 0,
                                 "GPU-00000001-aaaa-bbbb-cccc-dddddddddddd": 1}
    assert g.per_pid() == {100: {0: 5 << 30, 1: 7 << 30}, 101: {0: 1 << 20}, 102: {0: 0}}


def test_gpus_absent():
    g = Gpus(FakeNv(fail=True))
    assert not g.ok and g.per_pid() is None and g.devices == []
