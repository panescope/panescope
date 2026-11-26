"""Storage scheduler (D41, D43) with fake clocks and fake scanner commands."""
import asyncio
import datetime
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from panescope.storage import scheduler as S
from panescope.storage.scheduler import AlreadyQueued, NothingToCancel, Scheduler, StatvfsCache
from panescope.storage.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "storage"
FAKE = str(FIXTURES / "fake_scanner.py")
T0 = datetime.datetime(2026, 11, 7, 12, 0).timestamp()      # a Saturday, noon local


class FakeVfs:
    def __init__(self, inodes=None, used=None):
        self.inodes = inodes or {}
        self.used = used or {}

    def __call__(self, path):
        class R:
            f_frsize = 4096
            f_blocks = 1_000_000
            f_bfree = 1_000_000 - self.used.get(path, 0) // 4096
            f_bavail = f_bfree
            f_files = 10_000_000
            f_ffree = 10_000_000 - self.inodes.get(path, 0)
        return R()


def real_argv(mount, out, sid):
    # as default_scanner_argv (P31): by file, so it runs from any cwd
    return [sys.executable, "-I", S.scan_mod.__file__, "--mount", mount, "--out", out, "--scan-id", str(sid),
            "--progress-every", "0"]


def fake_argv(mode, log):
    return lambda mount, out, sid: [sys.executable, FAKE, mode, str(log), mount, out, str(sid)]


async def no_docker_root():
    return None


async def until(cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


def mk(tmp_path, mounts, *, weekly=(), clock=lambda: T0, argv=real_argv, vfs=None, **kw):
    st = Store(tmp_path / "store", clock=clock)
    st.open()
    kw.setdefault("docker_root", no_docker_root)
    kw.setdefault("present", lambda m: True)
    sch = Scheduler(st, mounts=list(mounts), weekly=list(weekly), clock=clock, scanner_argv=argv,
                    statvfs=StatvfsCache(statvfs=vfs or FakeVfs(), wait=2.0), **kw)
    return st, sch


def tree(tmp_path, name, files=1):
    d = tmp_path / name
    for i in range(files):
        (d / f"sub{i}").mkdir(parents=True, exist_ok=True)
        (d / f"sub{i}" / "f").write_bytes(b"x" * 5000)
    return str(d)


def gone(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(") ")[1][0] == "Z"
    except FileNotFoundError:
        return True


# --- time helpers / triggers ------------------------------------------------------------------

def test_next_daily_and_weekly():
    nd = S.next_daily(T0, 4)
    assert datetime.datetime.fromtimestamp(nd) == datetime.datetime(2026, 11, 8, 4, 0)
    assert S.next_daily(nd, 4) == datetime.datetime(2026, 11, 9, 4, 0).timestamp()
    early = datetime.datetime(2026, 11, 7, 3, 0).timestamp()
    assert S.next_daily(early, 4) == datetime.datetime(2026, 11, 7, 4, 0).timestamp()
    assert S.next_weekly(T0, 4) == datetime.datetime(2026, 11, 8, 4, 0).timestamp()   # Sunday
    assert S.next_weekly(datetime.datetime(2026, 11, 8, 4, 0).timestamp(), 4) == \
        datetime.datetime(2026, 11, 15, 4, 0).timestamp()


def test_tick_nightly_small_first_and_weekly(tmp_path):
    vfs = FakeVfs(inodes={"/": 3_100_000, "/scratch": 9_400_000, "/srv": 410_000, "/mnt/usb": 1_700_000,
                          "/srv/media": 12_000})
    st, sch = mk(tmp_path, ["/", "/scratch", "/srv", "/mnt/usb", "/srv/media"], weekly=["/mnt/backup"],
                 vfs=vfs)

    async def go():
        assert await sch.tick(T0) == []
        night = S.next_daily(T0, 4)
        assert await sch.tick(night) == ["/srv/media", "/srv", "/mnt/usb", "/", "/scratch", "/mnt/backup"]
        assert all(j.by == "schedule" for j in sch.queue)
        assert sch.next_nightly == S.next_daily(night, 4) and sch.next_weekly > night + 6 * 86400
        # the next night: already queued mounts are not queued twice
        assert await sch.tick(sch.next_nightly) == []
        assert sch.queue_list() == ["/srv/media", "/srv", "/mnt/usb", "/", "/scratch", "/mnt/backup"]
        assert sch.state("/mnt/usb") == {"state": "queued", "position": 3, "by": "schedule"}
        assert sch.state("/nope") == {"state": "idle"}

    asyncio.run(go())


def test_absent_mounts_sort_last(tmp_path):
    st, sch = mk(tmp_path, ["/a", "/b"], vfs=FakeVfs(inodes={"/a": 10, "/b": 5}),
                 present=lambda m: m != "/b")
    assert sch._small_first(["/b", "/a"]) == ["/a", "/b"]


def test_startup_catchup(tmp_path):
    now = [T0]
    st, sch = mk(tmp_path, ["/fresh", "/stale", "/never"], clock=lambda: now[0], argv=fake_argv("hang", tmp_path / "l"))
    st.insert_scan("/fresh", "x", status="ok", started=int(T0) - 3600, finished=int(T0) - 3500)
    st.insert_scan("/stale", "x", status="ok", started=int(T0) - 27 * 3600, finished=int(T0) - 27 * 3600)
    st.insert_scan("/never", "x", status="failed", started=int(T0) - 60, finished=int(T0) - 50)

    async def go():
        await sch.start()
        try:
            assert sch.catchup_at == T0 + 600
            assert sch.next_event() == T0 + 600
            assert await sch.tick(T0 + 599) == []
            # the loop must not run jobs on its own here: take the queue over by hand
            queued = await sch.tick(T0 + 600)
            assert sorted(queued) == ["/never", "/stale"] and sch.catchup_at is None
            assert {sch.state(m)["by"] for m in queued if sch.state(m)["state"] == "queued"} <= {"startup"}
        finally:
            await sch.stop()

    asyncio.run(go())
    assert not st.scans("/fresh", 10)[0]["status"] == "running"


def test_no_catchup_when_all_fresh(tmp_path):
    st, sch = mk(tmp_path, ["/a"])
    st.insert_scan("/a", "x", status="ok", started=int(T0) - 60, finished=int(T0) - 10)

    async def go():
        await sch.start()
        assert sch.catchup_at is None
        await sch.stop()

    asyncio.run(go())


# --- running scans --------------------------------------------------------------------------------

def test_fifo_one_at_a_time(tmp_path):
    log = tmp_path / "log"
    mounts = [tree(tmp_path, n) for n in ("m1", "m2", "m3")]
    st, sch = mk(tmp_path, mounts, clock=time.time, argv=fake_argv("slow", log))

    async def go():
        await sch.start()
        try:
            assert [sch.enqueue(m, "a@b.c") for m in mounts] == [1, 2, 3]
            with pytest.raises(AlreadyQueued):
                sch.enqueue(mounts[2], "a@b.c")
            await until(lambda: len([r for r in st.scans(None, 10) if r["status"] == "ok"]) == 3)
        finally:
            await sch.stop()

    asyncio.run(go())
    lines = [ln.split() for ln in log.read_text().splitlines()]
    assert [(k, m) for k, m, _ in lines] == [("start", mounts[0]), ("end", mounts[0]), ("start", mounts[1]),
                                              ("end", mounts[1]), ("start", mounts[2]), ("end", mounts[2])]
    rows = sorted(st.scans(None, 10), key=lambda r: r["id"])
    assert [r["mount"] for r in rows] == mounts
    r = rows[0]
    assert r["by"] == "a@b.c" and r["scanned"] > 0 and r["files"] == 1 and r["dirs"] == 1 and r["denied"] == 0
    assert r["cpu_s"] is not None and r["wall_s"] > 0 and r["df_used"] is not None and r["tree_file"]
    assert r["docker_total"] is None and r["unaccounted"] == max(0, r["df_used"] - r["scanned"])
    assert st.tree_abs(r["tree_file"]).exists()


def test_default_argv_uses_nice_and_ionice(tmp_path):
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=S.default_scanner_argv)
    assert S.default_scanner_argv(m, "/x", 1)[:6] == ["nice", "-n", "19", "ionice", "-c", "3"]

    async def go():
        await sch.start()
        sch.enqueue(m, "x")
        await until(lambda: st.last(m) is not None and st.last(m)["status"] not in ("running",))
        await sch.stop()

    asyncio.run(go())
    assert st.last(m)["status"] == "ok", st.last(m)


def test_stop_right_after_a_wake_ends_the_loop(tmp_path):
    """Python 3.11: a wake and the cancel from stop() in the same loop step must still end the loop."""
    st, sch = mk(tmp_path, [tree(tmp_path, "m")], clock=time.time)

    async def go():
        await sch.start()
        await asyncio.sleep(0.05)                    # the loop is waiting on _wake
        task = sch._task
        sch._poke()
        t0 = time.monotonic()
        stopper = asyncio.ensure_future(sch.stop())
        await asyncio.wait({stopper}, timeout=3)
        assert stopper.done() and task.done(), "stop() hung: the loop swallowed its cancel"
        assert time.monotonic() - t0 < 3

    asyncio.run(go())


def test_progress_and_cancel_running_kills_group(tmp_path):
    log = tmp_path / "log"
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=fake_argv("hang", log))

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: sch.state(m).get("files") == 7)
            s = sch.state(m)
            assert s["state"] == "running" and s["dirs"] == 5 and s["bytes"] == 1234 and s["path"] == m + "/x"
            child = int(log.read_text().split()[1])
            sch.cancel(m)
            with pytest.raises(NothingToCancel):
                sch.cancel(m)
            await until(lambda: st.last(m)["status"] == "cancelled")
            await until(lambda: gone(child), 5)
        finally:
            await sch.stop()

    asyncio.run(go())
    assert sch.state(m) == {"state": "idle"}
    assert not list(Path(st.trees).rglob("*.tmp"))


def test_cancel_queued(tmp_path):
    a, b = tree(tmp_path, "a"), tree(tmp_path, "b")
    st, sch = mk(tmp_path, [a, b], clock=time.time, argv=fake_argv("hang", tmp_path / "log"))

    async def go():
        await sch.start()
        try:
            sch.enqueue(a, "x")
            sch.enqueue(b, "x")
            await until(lambda: sch.state(a)["state"] == "running")
            assert sch.state(b)["position"] == 1
            sch.cancel(b)
            assert sch.queue_list() == [] and sch.state(b) == {"state": "idle"}
            sch.cancel(a)
            await until(lambda: st.last(a)["status"] == "cancelled")
        finally:
            await sch.stop()

    asyncio.run(go())
    assert st.last(b) is None


def test_nothing_to_cancel_and_unknown_mount(tmp_path):
    st, sch = mk(tmp_path, ["/a"])
    with pytest.raises(NothingToCancel):
        sch.cancel("/a")
    with pytest.raises(KeyError):
        sch.enqueue("/b", "x")


def test_timeout_sigkills_stubborn_scanner(tmp_path):
    log = tmp_path / "log"
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=fake_argv("stubborn", log), timeout=1.0, kill_grace=0.3)

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: st.last(m) is not None and st.last(m)["status"] == "failed")
        finally:
            await sch.stop()

    asyncio.run(go())
    r = st.last(m)
    assert r["reason"].startswith("timeout") and r["finished"] is not None
    assert gone(int(log.read_text().split()[1]))


@pytest.mark.parametrize("mode,frag", [("fail", "exit 3: boom"), ("nodone", "no summary")])
def test_failures_recorded(tmp_path, mode, frag):
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=fake_argv(mode, tmp_path / "log"))

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: st.last(m) is not None and st.last(m)["status"] == "failed")
        finally:
            await sch.stop()

    asyncio.run(go())
    assert frag in st.last(m)["reason"] and st.last(m)["tree_file"] is None


def test_stop_while_running_marks_failed(tmp_path):
    log = tmp_path / "log"
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=fake_argv("hang", log))

    async def go():
        await sch.start()
        sch.enqueue(m, "x")
        await until(lambda: sch.state(m)["state"] == "running" and log.exists())
        await sch.stop()

    asyncio.run(go())
    assert st.last(m)["status"] == "failed" and st.last(m)["reason"] == "backend stopped"
    assert gone(int(log.read_text().split()[1]))


def test_absent_daily_mount_skipped(tmp_path):
    st, sch = mk(tmp_path, ["/nowhere"], clock=time.time, present=lambda m: False)

    async def go():
        await sch.start()
        sch.enqueue("/nowhere", "x")
        await until(lambda: st.last("/nowhere") is not None)
        await sch.stop()

    asyncio.run(go())
    r = st.last("/nowhere")
    assert r["status"] == "skipped" and r["reason"] == "absent"


# --- weekly probe ---------------------------------------------------------------------------

def test_weekly_absent_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "mount_present", lambda m, mountinfo="/proc/self/mountinfo": False)
    st, sch = mk(tmp_path, [], weekly=["/mnt/backup"], clock=time.time, probe=S.default_probe)

    async def go():
        await sch.start()
        sch.enqueue("/mnt/backup", "schedule")
        await until(lambda: st.last("/mnt/backup") is not None)
        await sch.stop()

    asyncio.run(go())
    r = st.last("/mnt/backup")
    assert (r["status"], r["reason"], r["by"]) == ("skipped", "absent", "schedule")


def test_weekly_hanging_probe_is_abandoned(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "mount_present", lambda m, mountinfo="/proc/self/mountinfo": True)
    monkeypatch.setattr(S, "PROBE_CMDS", (("sleep", "30"),))
    monkeypatch.setattr(S, "PROBE_TIMEOUT", 0.3)

    async def go():
        t = time.monotonic()
        assert await S.default_probe("/mnt/backup") == (False, "unreadable")
        assert time.monotonic() - t < 3

    asyncio.run(go())


def test_weekly_probe_ok_on_readable_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "mount_present", lambda m, mountinfo="/proc/self/mountinfo": True)
    assert asyncio.run(S.default_probe(str(tmp_path))) == (True, None)
    monkeypatch.setattr(S, "mount_present", lambda m, mountinfo="/proc/self/mountinfo": False)
    assert asyncio.run(S.default_probe(str(tmp_path))) == (False, "absent")


def test_mount_present_reads_mountinfo(tmp_path):
    mi = tmp_path / "mi"
    mi.write_text("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n31 22 8:3 / /srv rw - ext4 /dev/sdc rw\n")
    assert S.mount_present("/srv", str(mi)) and not S.mount_present("/mnt/backup", str(mi))
    assert S.mount_present("/", str(mi))


# --- statvfs cache --------------------------------------------------------------------------

def test_statvfs_cache_ttl_and_hung_mount():
    calls = []
    clock = [0.0]

    def vfs(path):
        calls.append(path)
        if path == "/hung":
            time.sleep(1.0)
        return FakeVfs(used={path: 4096 * 10})(path)

    c = StatvfsCache(ttl=10, wait=0.2, clock=lambda: clock[0], statvfs=vfs)
    d = c.get("/a")
    assert d["used"] == 4096 * 10 and d["total"] == 4096 * 1_000_000 and set(d) >= {"free", "inodes_used"}
    c.get("/a")
    assert calls == ["/a"]
    clock[0] = 11
    c.get("/a")
    assert calls == ["/a", "/a"]
    t = time.monotonic()
    assert c.get("/hung") is None and c.get("/hung") is None
    assert time.monotonic() - t < 0.6
    assert calls.count("/hung") == 1         # no second thread while the first is stuck
    assert S.df_public(d) == {"total": d["total"], "used": d["used"], "free": d["free"]}


# --- docker attribution (D43) ----------------------------------------------------------------

def test_docker_attribution_after_scan(tmp_path):
    m = tree(tmp_path, "m", files=3)
    raw = (FIXTURES / "docker_df.json").read_text()
    calls = []

    async def root():
        calls.append("root")
        return m + "/var/lib/docker"

    async def df():
        calls.append("df")
        return raw

    used = 1 << 40
    st, sch = mk(tmp_path, [m], clock=time.time, docker_root=root, docker_df=df, vfs=FakeVfs(used={m: used}))

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: st.last(m) is not None and st.last(m)["status"] == "ok"
                        and sch.state(m)["state"] == "idle")
            sch.enqueue(m, "x")
            await until(lambda: len(st.scans(m, 10)) == 2 and st.last(m)["status"] == "ok")
        finally:
            await sch.stop()

    asyncio.run(go())
    r = st.last(m)
    d = json.loads(r["docker"])
    expected = S.parse_docker_df(raw, m + "/var/lib/docker")
    assert d == expected and r["docker_total"] == expected["total"]
    assert r["df_used"] == used and r["unaccounted"] == max(0, used - r["scanned"] - expected["total"])
    assert calls == ["root", "df", "df"]       # DockerRootDir is cached


def test_docker_not_run_for_other_mounts(tmp_path):
    m = tree(tmp_path, "m")
    called = []

    async def root():
        return "/var/lib/docker"

    async def df():
        called.append(1)
        return "{}"

    st, sch = mk(tmp_path, [m], clock=time.time, docker_root=root, docker_df=df)

    async def go():
        await sch.start()
        sch.enqueue(m, "x")
        await until(lambda: st.last(m) is not None and st.last(m)["status"] == "ok")
        await sch.stop()

    asyncio.run(go())
    assert called == [] and st.last(m)["docker_total"] is None


def test_run_cmd_timeout_abandons():
    async def go():
        t = time.monotonic()
        rc, _, err = await S.run_cmd(["sleep", "30"], 0.2)
        assert rc is None and err == "timeout" and time.monotonic() - t < 2
        rc, out, _ = await S.run_cmd(["echo", "hi"], 5)
        assert rc == 0 and out.strip() == "hi"
        rc, _, _ = await S.run_cmd(["/nonexistent-binary-xyz"], 5)
        assert rc is None

    asyncio.run(go())


# --- a drive that stops answering (not marked as slow) -----------------------------------------

def by_mount(**modes):
    """Scanner argv per mount: a fake mode, or the real scanner for mounts not named."""
    def argv(mount, out, sid):
        mode = modes.get(mount)
        return real_argv(mount, out, sid) if mode is None else fake_argv(mode[0], mode[1])(mount, out, sid)
    return argv


def test_stall_reason_text():
    assert S.STALL_AFTER == 600.0
    assert S.stalled_reason(S.STALL_AFTER) == "stalled: no progress for 10 min"
    assert S.stalled_reason(0.5) == "stalled: no progress for 0.5 s"


@pytest.mark.parametrize("mode", ["hang", "mute"])
def test_silent_scanner_is_given_up_as_stalled_and_the_next_scan_runs(tmp_path, mode):
    log = tmp_path / "log"
    a, b = tree(tmp_path, "a"), tree(tmp_path, "b")
    st, sch = mk(tmp_path, [a, b], clock=time.time, argv=by_mount(**{a: (mode, log)}), stall=0.5,
                 kill_grace=0.3)

    async def go():
        await sch.start()
        try:
            t = time.monotonic()
            sch.enqueue(a, "x")
            sch.enqueue(b, "x")
            await until(lambda: st.last(b) is not None and st.last(b)["status"] == "ok", 10)
            assert time.monotonic() - t < 6
        finally:
            await sch.stop()

    asyncio.run(go())
    r = st.last(a)
    assert (r["status"], r["reason"]) == ("failed", "stalled: no progress for 0.5 s") and r["tree_file"] is None
    pid = int(log.read_text().split()[1])
    assert gone(pid)
    assert (st.drive_state(a) or {}).get("scanner_pid") is None      # it ended: nothing left to wait for


def test_a_busy_scanner_is_not_stalled(tmp_path):
    """Lines keep coming for three times the stall limit: the scan is not given up."""
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=fake_argv("ticking", tmp_path / "log"), stall=0.5)

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: st.last(m) is not None and st.last(m)["status"] != "running", 10)
        finally:
            await sch.stop()

    asyncio.run(go())
    assert st.last(m)["status"] == "ok", st.last(m)


def test_timeout_still_wins_over_a_longer_stall_limit(tmp_path):
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=fake_argv("hang", tmp_path / "log"), timeout=0.5,
                 stall=60, kill_grace=0.3)

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: st.last(m) is not None and st.last(m)["status"] == "failed", 10)
        finally:
            await sch.stop()

    asyncio.run(go())
    assert st.last(m)["reason"].startswith("timeout")


def probe_log(calls, answer=(False, "unreadable")):
    async def probe(mount):
        calls.append(mount)
        return answer
    return probe


def test_network_mount_is_probed_before_a_daily_scan(tmp_path):
    a, b = tree(tmp_path, "a"), tree(tmp_path, "b")
    calls = []
    st, sch = mk(tmp_path, [a, b], clock=time.time, probe=probe_log(calls), network=lambda m: m == a)

    async def go():
        await sch.start()
        try:
            sch.enqueue(a, "schedule")
            sch.enqueue(b, "schedule")
            await until(lambda: st.last(b) is not None and st.last(b)["status"] == "ok")
        finally:
            await sch.stop()

    asyncio.run(go())
    assert calls == [a]                                   # the local drive is not probed
    r = st.last(a)
    assert (r["status"], r["reason"]) == ("skipped", "unreadable")


def test_network_mount_that_answers_is_scanned(tmp_path):
    m = tree(tmp_path, "m")
    calls = []
    st, sch = mk(tmp_path, [m], clock=time.time, probe=probe_log(calls, (True, None)), network=lambda _: True)

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: st.last(m) is not None and st.last(m)["status"] == "ok")
        finally:
            await sch.stop()

    asyncio.run(go())
    assert calls == [m]


def test_is_network_mount_reads_the_mount_table(monkeypatch):
    text = ("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
            "40 22 0:50 / /mnt/share rw - nfs4 nas.example.test:/export rw\n")
    monkeypatch.setattr(S.mounts_mod, "read_mountinfo", lambda: text)
    assert S.is_network_mount("/mnt/share") and not S.is_network_mount("/")


def test_proc_start_and_alive():
    me = S.proc_start(os.getpid())
    assert isinstance(me, int) and me > 0
    assert S.process_alive(os.getpid(), me) and S.process_alive(os.getpid(), None)
    assert not S.process_alive(os.getpid(), me + 1)          # a reused pid is another process
    p = subprocess.Popen(["true"])
    p.wait()
    assert S.proc_start(p.pid) is None and not S.process_alive(p.pid, None)


def keep_sigkill(calls):
    """A killpg under which the group survives SIGKILL, as a process stuck in the kernel does."""
    def killpg(pid, sig):
        calls.append(sig)
        if sig != signal.SIGKILL:
            os.killpg(pid, sig)
    return killpg


def test_no_second_scanner_beside_one_still_alive(tmp_path):
    log = tmp_path / "log"
    m = tree(tmp_path, "m")
    sigs = []
    first = {"n": 0}

    def argv(mount, out, sid):
        first["n"] += 1
        return fake_argv("stubborn", log)(mount, out, sid) if first["n"] == 1 else real_argv(mount, out, sid)

    st, sch = mk(tmp_path, [m], clock=time.time, argv=argv, stall=0.5, kill_grace=0.3, killpg=keep_sigkill(sigs))
    pid = None

    async def go():
        nonlocal pid
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: st.last(m) is not None and st.last(m)["status"] == "failed", 10)
            await until(lambda: sch.state(m) == {"state": "idle"})
            pid = int(log.read_text().split()[1])
            assert not gone(pid) and signal.SIGKILL in sigs
            row = st.drive_state(m)
            assert row["scanner_pid"] == pid and row["scanner_start"] == S.proc_start(pid)
            sch.enqueue(m, "x")
            await until(lambda: st.last(m)["status"] == "skipped")
            assert st.last(m)["reason"] == S.LEFT_REASON and first["n"] == 1
        finally:
            await sch.stop()

    asyncio.run(go())
    assert st.last(m)["reason"] == S.LEFT_REASON

    # A new backend on the same database still knows the scanner (the bound holds across a restart).
    st2 = Store(tmp_path / "store", clock=time.time)
    st2.open()
    sch2 = Scheduler(st2, mounts=[m], weekly=[], clock=time.time, scanner_argv=argv, docker_root=no_docker_root,
                     present=lambda _: True, statvfs=StatvfsCache(statvfs=FakeVfs()))

    async def again(expect):
        await sch2.start()
        try:
            n = len(st2.scans(m, 50))
            sch2.enqueue(m, "x")
            await until(lambda: len(st2.scans(m, 50)) > n and st2.last(m)["status"] in ("skipped", "ok", "failed"))
            await until(lambda: st2.last(m)["status"] == expect)
        finally:
            await sch2.stop()

    asyncio.run(again("skipped"))
    assert first["n"] == 1
    os.kill(pid, signal.SIGKILL)
    for _ in range(100):
        if gone(pid):
            break
        time.sleep(0.02)
    asyncio.run(again("ok"))                               # it ended: the record is cleared, the scan runs
    assert first["n"] == 2 and st2.drive_state(m)["scanner_pid"] is None


def test_cancel_of_a_scanner_that_outlives_its_kill_does_not_wait(tmp_path):
    log = tmp_path / "log"
    m = tree(tmp_path, "m")
    st, sch = mk(tmp_path, [m], clock=time.time, argv=fake_argv("stubborn", log), kill_grace=0.2,
                 killpg=keep_sigkill([]))
    pid = None

    async def go():
        nonlocal pid
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: sch.state(m).get("files") == 7)
            pid = int(log.read_text().split()[1])
            t = time.monotonic()
            sch.cancel(m)
            await until(lambda: st.last(m)["status"] == "cancelled", 10)
            assert time.monotonic() - t < 4
            await until(lambda: sch.state(m) == {"state": "idle"})
        finally:
            await sch.stop()

    try:
        asyncio.run(go())
        assert st.drive_state(m)["scanner_pid"] == pid
    finally:
        if pid:
            os.kill(pid, signal.SIGKILL)


def test_statvfs_lookup_asks_side_by_side():
    def vfs(path):
        if path.startswith("/hung"):
            time.sleep(1.5)
        return FakeVfs(used={path: 4096})(path)

    c = StatvfsCache(wait=0.4, statvfs=vfs)
    t = time.monotonic()
    got = c.lookup(["/hung1", "/ok", "/hung2", "/hung3"])
    took = time.monotonic() - t
    assert took < 0.8, took                                  # one wait for all, not one per drive
    assert list(got) == ["/hung1", "/ok", "/hung2", "/hung3"]
    assert got["/ok"][1] is True and got["/ok"][0]["used"] == 4096
    assert all(got[p] == (None, False) for p in ("/hung1", "/hung2", "/hung3"))
    t = time.monotonic()
    assert c.lookup(["/hung1"]) == {"/hung1": (None, False)}  # still stuck: no new thread, no wait
    assert time.monotonic() - t < 0.1


def test_statvfs_error_is_an_answer():
    def vfs(path):
        raise PermissionError(path)

    assert StatvfsCache(statvfs=vfs).lookup(["/x"]) == {"/x": (None, True)}

# --- a process left after its kill: a probe's group (the one-stuck bound) -----------------------------

def _kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def test_group_alive_sees_a_child_left_by_its_leader(tmp_path):
    p = subprocess.Popen([sys.executable, "-c", "import subprocess, sys, time\n"
                          "c = subprocess.Popen(['sleep', '30']); print(c.pid, flush=True)"],
                         stdout=subprocess.PIPE, start_new_session=True, text=True)
    start = S.proc_start(p.pid)
    kid = int(p.stdout.readline())
    p.wait()
    try:
        assert not S.process_alive(p.pid, start)
        assert S.group_alive(p.pid, start)
        assert not S.group_alive(p.pid, None)
    finally:
        _kill(kid)
    time.sleep(0.1)
    assert not S.group_alive(p.pid, start)


def test_unmarked_network_drive_no_probe_beside_one_left(tmp_path):
    """The ordinary scheduler: a probe killed on its timeout is recorded; no probe starts beside it."""
    st = Store(tmp_path / "store")
    st.open()
    calls = []
    sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)

    async def probe(mount, left=None):
        calls.append(mount)
        if len(calls) == 1:
            left.append((sleeper.pid, S.proc_start(sleeper.pid)))
            return False, "unreadable"
        return True, None
    probe.notes_left = True
    m = tree(tmp_path, "m")
    sch = Scheduler(st, mounts=[m], weekly=[], clock=time.time, network=lambda x: True, probe=probe,
                    present=lambda x: True, statvfs=StatvfsCache(statvfs=lambda p: os.statvfs("/")),
                    docker_root=lambda: asyncio.sleep(0, None),
                    scanner_argv=lambda mount, out, sid: [sys.executable, "-I", S.scan_mod.__file__, "--mount", mount,
                                                          "--out", out, "--scan-id", str(sid)])

    async def go():
        await sch.start()
        try:
            sch.enqueue(m, "x")
            await until(lambda: len(st.scans(m, 5)) == 1 and not sch.busy(m))
            assert st.drive_state(m)["scanner_pid"] == sleeper.pid
            sch.enqueue(m, "x")
            await until(lambda: len(st.scans(m, 5)) == 2 and not sch.busy(m))
            assert st.scans(m, 1)[0]["reason"] == S.LEFT_REASON and len(calls) == 1
            _kill(sleeper.pid)
            sleeper.wait()
            sch.enqueue(m, "x")
            await until(lambda: st.scans(m, 1)[0]["status"] == "ok")
        finally:
            await sch.stop()

    try:
        asyncio.run(go())
    finally:
        _kill(sleeper.pid)
    assert len(calls) == 2 and st.drive_state(m)["scanner_pid"] is None


def test_run_cmd_notes_the_group_it_left(tmp_path):
    left = []
    rc, _, err = asyncio.run(S.run_cmd([sys.executable, "-c", "import time; time.sleep(30)"], 0.3, left))
    assert rc is None and err == "timeout" and len(left) == 1 and left[0][1] is not None
