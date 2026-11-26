"""The slow-drive lane (lane.py): parts and pauses, the kill on silence, "gave up", the one-stuck bound,
three in a row, the probe, the join, the interval, a restart, and its independence from the ordinary queue.
Parts are real ``scan.py --part`` processes over a folder, or fake part processes (fake_part.py)."""
import asyncio
import gzip
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from panescope.storage import lane as L
from panescope.storage import scan as scan_mod
from panescope.storage import scheduler as S
from panescope.storage.lane import SlowLane
from panescope.storage.scheduler import AlreadyQueued, NothingToCancel, Scheduler, StatvfsCache
from panescope.storage.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "storage"
FAKE = str(FIXTURES / "fake_part.py")
FAKE_SCANNER = str(FIXTURES / "fake_scanner.py")
PY = sys.executable
SIZES = {"total": 1000 * 4096, "used": 600 * 4096, "free": 300 * 4096, "inodes_used": 4000}


async def until(cond, timeout=20.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


def drive(tmp_path, name="drive", folders=("a", "b", "c"), files=2):
    r = tmp_path / name
    for f in folders:
        for i in range(files):
            p = r / f / "sub" / f"file{i}"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"x" * (4096 * (i + 1)))
    (r / "top.bin").write_bytes(b"y" * 9000)
    return str(r)


class Rig:
    """A lane over a store, with per-drive part modes and a flag file that makes the probe wait."""

    def __init__(self, tmp_path, mounts, **kw):
        self.tmp = tmp_path
        self.log = tmp_path / "log"
        self.flag = tmp_path / "hung"
        self.mode = {m: ["real"] for m in mounts}
        self.probe_mode = None
        self.store = Store(tmp_path / "store")
        self.store.open()
        defaults = dict(part_argv=self.part_argv, join_argv=self.join_argv, probe_argv=self.probe_argv,
                        present=lambda m: True, scope=lambda: (), pause=0.05, patience=1.0, probe_period=0.2,
                        sizes_every=3600.0, startup=3600.0, kill_grace=0.3, probe_timeout=0.6, interval=3600.0)
        defaults.update(kw)
        self.kw = defaults
        self.mounts = list(mounts)
        self.lane = self._resting(SlowLane(self.store, self.mounts, **defaults))

    def again(self, **kw):
        """A new lane on the same store (a restart of the backend)."""
        self.lane = self._resting(SlowLane(self.store, self.mounts, **{**self.kw, **kw}))
        return self.lane

    def _resting(self, lane):
        """Marks when the lane's loop sleeps: its step (a part, a probe, a join, a cancel) is over, with
        every write of it in memory and in the store. ``_due`` without an action is the loop's last call
        before its sleep; the next step begins with a cancel or with ``_due`` returning an action."""
        lane.resting = False
        due, do_cancel = lane._due, lane._do_cancel

        def _due(now):
            act, wait = due(now)
            lane.resting = act is None
            return act, wait

        async def _do_cancel(d):
            lane.resting = False
            await do_cancel(d)

        lane._due, lane._do_cancel = _due, _do_cancel
        return lane

    async def settled(self, cond, timeout=20.0):
        """Waits until ``cond`` holds while the lane sleeps between two steps, never in the middle of one."""
        await until(lambda: self.lane.resting and cond(), timeout)

    def part_argv(self, mount, db):
        m = self.mode[mount]
        tail = ["--part", "--db", db, "--mount", mount, "--budget", "0"]
        if m[0] == "frozen":
            return [PY, FAKE, "frozen", str(self.log), db]
        if m[0] in ("real", "hangon", "hangalways", "chatty"):
            return [PY, FAKE, m[0], str(self.log), *m[1:], *tail]
        return [PY, FAKE, m[0], str(self.log), *m[1:]]

    def join_argv(self, mount, db, out, sid):
        return [PY, FAKE, "real", str(self.log), "--join", "--db", db, "--mount", mount, "--out", out,
                "--scan-id", str(sid)]

    def probe_argv(self, mount):
        if self.probe_mode:
            return [PY, FAKE, self.probe_mode, str(self.log)]
        return [PY, FAKE, "probe", str(self.log), str(self.flag) + ".down", mount]

    def starts(self, mode=None):
        if not self.log.exists():
            return []
        out = []
        for ln in self.log.read_text().splitlines():
            p = ln.split()
            if p[0] == "start" and (mode is None or p[1] == mode):
                out.append((p[1], float(p[2])))
        return out

    def pids(self):
        return [int(ln.split()[1]) for ln in self.log.read_text().splitlines() if ln.startswith("pid ")]

    def ok_scans(self, mount):
        return [r for r in self.store.scans(mount, 50) if r["status"] == "ok"]


def run(coro):
    return asyncio.run(coro)


def tree_root(store, row):
    with gzip.open(store.tree_abs(row["tree_file"])) as f:
        return json.loads(f.read())


def one_pass(tmp_path, mount):
    out = str(tmp_path / "one.json.gz")
    scan_mod.run(mount, out, 0, mounts_below=set(), stdout=open(os.devnull, "w"))
    with gzip.open(out) as f:
        return json.loads(f.read())


def child(node, name):
    return next(c for c in node.get("c", ()) if c["n"] == name)


def alive(pid):
    return S.proc_start(pid) is not None


def kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


# --- the budgets ---------------------------------------------------------------------------------------

def test_budgets():
    assert L.PART_PAUSE == 10.0
    assert L.ROUND_INTERVAL == 24 * 3600.0
    # a healthy part prints at least every 2 s while it reads, and waits up to 30 s on the database
    assert L.PATIENCE == 60.0 and L.PATIENCE > scan_mod.PART_DB_WAIT + 2 * scan_mod.PART_PROGRESS_EVERY
    assert L.PROBE_PERIOD == 60.0 and L.SIZES_EVERY == 600.0 and L.HUNG_IN_A_ROW == 3
    assert L.PROBE_TIMEOUT == 15.0 and L.PROBE_ARGV[:3] == ("timeout", "10", "stat")
    assert L.KILL_GRACE == 2.0 and L.LANE_STARTUP == 600.0 and L.ERROR_PAUSE == 300.0
    lane = SlowLane(Store("/nonexistent-store"), ["/x"])
    assert (lane.pause, lane.interval, lane.patience, lane.probe_period, lane.sizes_every, lane.hung_in_a_row,
            lane.kill_grace) == (L.PART_PAUSE, L.ROUND_INTERVAL, L.PATIENCE, L.PROBE_PERIOD, L.SIZES_EVERY,
                                 L.HUNG_IN_A_ROW, L.KILL_GRACE)


def test_default_argv_and_sizes():
    a = L.default_part_argv("/mnt/x", "/db")
    assert a[:6] == ["nice", "-n", "19", "ionice", "-c", "3"] and a[-5:] == ["--part", "--db", "/db", "--mount",
                                                                               "/mnt/x"]
    assert "--join" in L.default_join_argv("/mnt/x", "/db", "/o", 3)
    assert L.default_probe_argv("/mnt/x") == [*L.PROBE_ARGV, "/mnt/x"]
    assert L.parse_sizes("1000 400 300 4096 5000 1000\n") == SIZES
    assert L.parse_sizes("") is None and L.parse_sizes("a b c d e f") is None


def test_default_scope(monkeypatch, tmp_path):
    import panescope.tmux.cli as tcli
    monkeypatch.setattr(tcli, "in_service_unit", lambda: True)
    monkeypatch.setattr(L.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert L.default_scope() == ()                      # no user manager answers
    (tmp_path / "bus").touch()
    assert L.default_scope() == L.SCOPE_ARGV
    monkeypatch.setattr(L.shutil, "which", lambda n: None)
    assert L.default_scope() == ()                      # no systemd-run
    monkeypatch.setattr(L.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(tcli, "in_service_unit", lambda: False)
    assert L.default_scope() == ()                      # not in a service: nothing to leave


# --- a round -----------------------------------------------------------------------------------------

def test_round_in_parts_with_pauses_equals_one_pass(tmp_path):
    m = drive(tmp_path)
    rig = Rig(tmp_path, [m], pause=0.25)

    async def go():
        await rig.lane.start()
        try:
            assert rig.lane.enqueue(m, "op@example.test") == 1
            with pytest.raises(AlreadyQueued):
                rig.lane.enqueue(m, "op@example.test")
            await rig.settled(lambda: rig.ok_scans(m) and rig.lane.drives[m].phase == "idle")
        finally:
            await rig.lane.stop()

    run(go())
    parts =[t for k, t in rig.starts("real")]
    # budget 0: one folder per part (root, a, b, c, a/sub, b/sub, c/sub) and then the join
    assert len(parts) >= 8
    gaps = [b - a for a, b in zip(parts, parts[1:-1])]
    assert min(gaps) >= 0.25
    row = rig.ok_scans(m)[0]
    assert row["by"] == "op@example.test" and row["reason"] is None and row["files"] == 7 and row["dirs"] == 6
    assert row["df_used"] == SIZES["used"] and row["df_total"] == SIZES["total"]
    assert tree_root(rig.store, row)["root"] == one_pass(tmp_path, m)["root"]
    assert rig.store.round_mounts() == []
    d = rig.lane.drives[m]
    assert d.phase == "idle" and d.next_round == pytest.approx(row["finished"] + 3600, abs=1)
    assert rig.store.lane_rows()[m]["next_round"] == int(d.next_round)
    assert rig.lane.state(m) == {"state": "idle"}


def test_resume_after_restart(tmp_path):
    m = drive(tmp_path)
    rig = Rig(tmp_path, [m], pause=30.0)

    async def first():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "op@example.test")
            await until(lambda: (rig.lane.drives[m].round or {}).get("read", 0) >= 1)
            assert rig.lane.state(m)["state"] == "running"
        finally:
            await rig.lane.stop()

    run(first())
    info = rig.store.round_info(m)
    assert info["read"] == 1 and info["left"] == 3
    lane = rig.again(pause=0.05)

    async def second():
        await lane.start()
        try:
            assert lane.drives[m].phase in ("waiting", "round")
            await until(lambda: rig.ok_scans(m))
        finally:
            await lane.stop()

    run(second())
    row = rig.ok_scans(m)[0]
    assert row["by"] == "op@example.test" and row["started"] == info["started"]
    assert tree_root(rig.store, row)["root"] == one_pass(tmp_path, m)["root"]


def test_interval_between_rounds(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], interval=1.0)

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "op@example.test")
            await until(lambda: len(rig.ok_scans(m)) >= 2)
        finally:
            await rig.lane.stop()

    run(go())
    second, first = rig.ok_scans(m)[:2]
    assert first["by"] == "op@example.test" and second["by"] == "schedule"
    assert second["started"] >= first["finished"] + 1 - 1   # whole seconds


def test_never_scanned_starts_after_the_startup_delay(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], startup=0.5)

    async def go():
        t0 = time.time()
        await rig.lane.start()
        try:
            await until(lambda: rig.ok_scans(m))
        finally:
            await rig.lane.stop()
        return time.time() - t0

    took = run(go())
    assert took >= 0.5 and rig.ok_scans(m)[0]["by"] == "schedule"


# --- a part that hangs ---------------------------------------------------------------------------------

def test_hang_gives_up_the_folder_then_the_probe_brings_the_drive_back(tmp_path):
    m = drive(tmp_path, folders=("a", "hold", "c"))
    rig = Rig(tmp_path, [m])
    rig.mode[m] = ["hangon", str(rig.flag), "hold"]
    rig.flag.touch()

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "op@example.test")
            await rig.settled(lambda: rig.lane.drives[m].silent_since is not None)
            info = rig.lane.info(m)
            assert info["state"] == "not answering" and info["round"]["gave_up"] == 1 and info["hung_in_row"] == 1
            assert rig.store.drive_state(m)["silent_since"] == info["silent_since"]
            assert rig.lane.state(m)["state"] == "running"          # the round goes on after the drive answers
            n = len(rig.starts("probe"))
            await until(lambda: len(rig.starts("probe")) >= n + 2)   # it still does not answer
            assert rig.lane.drives[m].silent_since is not None and not rig.ok_scans(m)
            os.unlink(rig.flag)
            os.unlink(str(rig.flag) + ".down")
            await until(lambda: rig.ok_scans(m))
        finally:
            await rig.lane.stop()

    run(go())
    row = rig.ok_scans(m)[0]
    assert row["reason"] == "gave up on 1 folder"
    t = tree_root(rig.store, row)
    assert child(t["root"], "hold")["k"] == "g" and t.get("gave_up_paths") == [f"{m}/hold"]
    full = one_pass(tmp_path, m)["root"]
    assert child(t["root"], "a") == child(full, "a") and child(t["root"], "c") == child(full, "c")
    d = rig.lane.drives[m]
    assert d.silent_since is None and d.answered is not None and d.hung_row == 0
    assert rig.store.drive_state(m)["silent_since"] is None


def test_the_kill_on_silence_counts_from_the_start_and_from_the_last_line(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], patience=0.8)
    rig.mode[m] = ["mute"]

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.lane.drives[m].running == "part")
            t0 = time.monotonic()
            await until(lambda: rig.lane.drives[m].silent_since is not None)
            return time.monotonic() - t0
        finally:
            await rig.lane.stop()

    took = run(go())
    assert 0.6 <= took < 3.0
    pid = rig.pids()[0]
    assert not alive(pid)
    assert rig.lane.drives[m].hung_row == 1
    # it hung before it began a folder (nothing to give up): the round keeps its root queued
    assert rig.store.round_info(m)["gave_up"] == 0


def test_three_in_a_row_end_the_round(tmp_path):
    m = drive(tmp_path, folders=("h1", "h2", "h3"))
    rig = Rig(tmp_path, [m])
    rig.mode[m] = ["hangalways", "h"]

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "op@example.test")
            await rig.settled(lambda: rig.store.scans(m, 5))
        finally:
            await rig.lane.stop()

    run(go())
    row = rig.store.scans(m, 5)[0]
    assert row["status"] == "failed" and row["reason"] == L.does_not_answer(3) and row["by"] == "op@example.test"
    assert rig.store.round_mounts() == []
    d = rig.lane.drives[m]
    assert d.round is None and d.hung_row == 0 and d.next_round >= row["finished"] + 3600 - 1


def test_two_hangs_with_answers_between_still_finish(tmp_path):
    m = drive(tmp_path, folders=("h1", "h2", "ok"))
    rig = Rig(tmp_path, [m])
    rig.mode[m] = ["hangalways", "h"]

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.ok_scans(m))
        finally:
            await rig.lane.stop()

    run(go())
    row = rig.store.scans(m, 5)[0]
    assert row["status"] == "ok" and row["reason"] == "gave up on 2 folders"


def test_a_round_joined_before_a_stop_is_not_joined_again(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m])
    rig.store.start_round(m)
    started = rig.store.round_info(m)["started"]
    scan_mod.run_part(str(rig.store.db_path), m, budget=60, stdout=open(os.devnull, "w"), mounts_below=set())
    assert rig.store.round_info(m)["done"]
    rig.store.insert_scan(m, "x", status="ok", started=started, finished=started + 5)   # the join's row
    rig.lane.load()
    assert rig.store.round_mounts() == [] and rig.lane.drives[m].round is None


def test_a_part_frozen_in_a_write_holds_the_database_only_until_its_kill(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], patience=1.0)
    rig.store.start_round(m)
    rig.mode[m] = ["frozen"]

    def write_now():
        c = sqlite3.connect(rig.store.db_path, timeout=0.05)
        try:
            c.execute("UPDATE meta SET v=v WHERE k='schema_version'")
            c.commit()
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            c.close()

    async def go():
        await rig.lane.start()
        try:
            await until(lambda: rig.lane.drives[m].running == "part" and rig.log.exists() and rig.pids())
            await asyncio.sleep(0.2)
            locked = not write_now()
            t0 = time.monotonic()
            await until(lambda: rig.lane.drives[m].silent_since is not None)
            return locked, time.monotonic() - t0, write_now()
        finally:
            await rig.lane.stop()

    locked, took, free = run(go())
    assert locked and free and took < 1.0 + 2 * 0.3 + 1.0


def test_mount_changed_drops_the_round_and_starts_again(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m])
    rig.store.start_round(m)
    st = os.lstat(m)
    rig.store.conn.execute("UPDATE part_rounds SET dev=?, ino=?, mounted=0 WHERE mount=?", (st.st_dev, st.st_ino + 1, m))
    old = rig.store.round_info(m)["round"]

    async def go():
        await rig.lane.start()
        try:
            await rig.settled(lambda: rig.ok_scans(m))
        finally:
            await rig.lane.stop()

    run(go())
    assert rig.ok_scans(m)[0]["reason"] is None and rig.store.round_mounts() == []
    assert "changed" in (rig.store.lane_rows()[m]["outcome"] or "") or rig.lane.drives[m].outcome
    assert len(rig.starts("probe")) >= 1 and old is not None


def test_a_failed_part_waits_the_error_pause(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], error_pause=0.6)
    rig.mode[m] = ["fail"]

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: len(rig.starts("fail")) >= 2)
        finally:
            await rig.lane.stop()

    run(go())
    a, b = [t for _, t in rig.starts("fail")][:2]
    assert b - a >= 0.6 and "something broke" in rig.lane.drives[m].outcome


# --- the one-stuck bound ------------------------------------------------------------------------------

def no_sigkill(pid, sig):
    """A kill that cannot end the process: it stands for one stuck in the kernel."""
    if sig != signal.SIGKILL:
        os.killpg(pid, sig)


def test_a_part_that_outlives_its_kill_blocks_parts_and_probes_also_after_a_restart(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], killpg=no_sigkill, patience=0.5)
    rig.mode[m] = ["stubborn"]
    pid = None
    try:
        async def first():
            await rig.lane.start()
            try:
                rig.lane.enqueue(m, "x")
                await until(lambda: rig.store.drive_state(m) and rig.store.drive_state(m)["scanner_pid"])
                n = len(rig.starts())
                await asyncio.sleep(1.0)                            # five probe periods
                assert len(rig.starts()) == n                       # no new part, no probe beside it
                assert rig.lane.info(m)["stuck"] is True
            finally:
                await rig.lane.stop()

        run(first())
        pid = rig.pids()[0]
        row = rig.store.drive_state(m)
        assert row["scanner_pid"] == pid and row["scanner_start"] == S.proc_start(pid)
        rig.mode[m] = ["real"]
        lane = rig.again(killpg=os.killpg)

        async def second():
            await lane.start()
            try:
                n = len(rig.starts())
                await asyncio.sleep(0.8)
                assert len(rig.starts()) == n and alive(pid)        # the bound holds across a restart
                kill(pid)
                await until(lambda: rig.ok_scans(m))
            finally:
                await lane.stop()

        run(second())
        assert rig.store.drive_state(m)["scanner_pid"] is None
    finally:
        for p in rig.pids():
            kill(p)


def test_a_probe_that_outlives_its_kill_counts_too(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], killpg=no_sigkill, probe_timeout=0.4)
    rig.probe_mode = "stubborn"
    try:
        async def go():
            await rig.lane.start()
            try:
                rig.lane.enqueue(m, "x")
                await until(lambda: (rig.store.drive_state(m) or {}).get("scanner_pid"))
                n = len(rig.starts())
                await asyncio.sleep(1.0)
                assert len(rig.starts()) == n and rig.lane.info(m)["stuck"] is True
                kill(rig.pids()[0])
                rig.probe_mode = None
                await until(lambda: rig.ok_scans(m))
            finally:
                await rig.lane.stop()

        run(go())
    finally:
        for p in rig.pids():
            kill(p)


def test_a_left_process_holds_a_requested_round_without_spinning(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], probe_period=0.3)
    sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)
    rig.store.set_drive_state(m, scanner_pid=sleeper.pid, scanner_start=S.proc_start(sleeper.pid))
    looks = []
    real = rig.store.drive_state
    rig.store.drive_state = lambda mount: (looks.append(mount), real(mount))[1]
    try:
        async def go():
            await rig.lane.start()
            try:
                rig.lane.enqueue(m, "x")
                await asyncio.sleep(1.0)
                assert rig.starts() == [] and len(looks) <= 15     # a look or two per probe period, not a busy loop
                kill(sleeper.pid)
                sleeper.wait()
                await until(lambda: rig.ok_scans(m))
            finally:
                await rig.lane.stop()

        run(go())
    finally:
        kill(sleeper.pid)
    assert rig.store.drive_state(m)["scanner_pid"] is None


# --- stop, cancel, absent, scope ----------------------------------------------------------------------

def test_stop_with_a_hung_part_is_quick_and_the_round_goes_on(tmp_path):
    m = drive(tmp_path, folders=("a", "hold"))
    rig = Rig(tmp_path, [m], patience=60.0)
    rig.mode[m] = ["hangalways", "hold"]
    pid = []

    async def first():
        await rig.lane.start()
        rig.lane.enqueue(m, "x")
        await until(lambda: rig.store.round_reading(m) == f"{m}/hold" or
                    (rig.lane.drives[m].progress.get("path", "").endswith("hold")), timeout=30)
        await until(lambda: rig.store.conn.execute("SELECT reading FROM part_rounds").fetchone()[0] is not None
                    and rig.lane.drives[m].running == "part")
        await asyncio.sleep(0.3)
        pid.append(rig.lane._proc.pid)
        assert alive(pid[0])
        t0 = time.monotonic()
        await rig.lane.stop()
        return time.monotonic() - t0, alive(pid[0])

    try:
        took, left = run(first())
        assert took < 2 * 0.3 + 1.0
        assert not left                                     # the hung part itself, ended by the stop
    finally:
        for p in pid:
            kill(p)
    assert rig.store.round_info(m)["gave_up"] == 0       # a stop is not a hang
    rig.mode[m] = ["real"]
    lane = rig.again()

    async def second():
        await lane.start()
        try:
            await until(lambda: rig.ok_scans(m))
        finally:
            await lane.stop()

    run(second())
    assert tree_root(rig.store, rig.ok_scans(m)[0])["root"] == one_pass(tmp_path, m)["root"]


def test_cancel(tmp_path):
    m = drive(tmp_path, folders=("a", "b"))
    rig = Rig(tmp_path, [m], pause=30.0)

    async def go():
        with pytest.raises(NothingToCancel):
            rig.lane.cancel(m)
        rig.lane.enqueue(m, "x")
        rig.lane.cancel(m)                      # only asked for: taken back
        assert rig.lane.state(m) == {"state": "idle"}
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.lane.drives[m].round and rig.lane.drives[m].round["read"] >= 1)
            rig.lane.cancel(m)
            await rig.settled(lambda: rig.store.scans(m, 5))
            rig.mode[m] = ["mute"]
            rig.lane.drives[m].next_round = 0
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.lane.drives[m].running == "part")
            t0 = time.monotonic()
            rig.lane.cancel(m)
            await until(lambda: len(rig.store.scans(m, 5)) == 2)
            took = time.monotonic() - t0
            await rig.settled(lambda: True)
            return took
        finally:
            await rig.lane.stop()

    took = run(go())
    rows = rig.store.scans(m, 5)
    assert [r["status"] for r in rows] == ["cancelled", "cancelled"] and took < 2.0
    assert rig.store.round_mounts() == [] and rig.lane.state(m) == {"state": "idle"}
    assert not any(alive(p) for p in rig.pids())


def test_absent_drive_runs_nothing(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], present=lambda x: False)

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await asyncio.sleep(0.8)
        finally:
            await rig.lane.stop()

    run(go())
    assert rig.starts() == [] and rig.lane.info(m)["state"] == "not mounted"
    assert rig.lane.drives[m].silent_since is None and rig.lane.state(m)["state"] == "queued"


def test_parts_and_probes_run_in_the_scope_the_join_does_not(tmp_path):
    m = drive(tmp_path, folders=("a",))
    runner = tmp_path / "fake-systemd-run"
    runner.write_text(f"#!{PY}\nimport os, sys\nopen({str(tmp_path / 'scoped')!r}, 'a').write(sys.argv[-1] + '\\n')\n"
                      "i = sys.argv.index('--')\nos.execvp(sys.argv[i + 1], sys.argv[i + 1:])\n")
    runner.chmod(0o755)
    rig = Rig(tmp_path, [m], scope=lambda: (str(runner), "--user", "--scope", "--"))

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.ok_scans(m))
        finally:
            await rig.lane.stop()

    run(go())
    scoped = (tmp_path / "scoped").read_text().splitlines()
    parts, probes = len(rig.starts("real")) - 1, len(rig.starts("probe"))
    assert len(scoped) == parts + probes and probes >= 1        # every part and probe, not the join
    assert scoped.count(m) == probes


def test_without_a_scope_the_parts_stay_in_the_service(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], scope=lambda: (PY, FAKE, "scopefail", str(tmp_path / "log2"), "--"))

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.ok_scans(m))
            assert rig.lane.scope == ()
        finally:
            await rig.lane.stop()

    run(go())


# --- the two queues are independent --------------------------------------------------------------------

def test_the_ordinary_queue_never_waits_on_the_lane(tmp_path):
    slow = drive(tmp_path, "slow", folders=("a",))
    fast = drive(tmp_path, "fast", folders=("a",))
    rig = Rig(tmp_path, [slow], patience=60.0)
    rig.mode[slow] = ["mute"]
    sch = Scheduler(rig.store, mounts=[fast], weekly=[], clock=time.time, present=lambda x: True,
                    network=lambda x: False, statvfs=StatvfsCache(statvfs=lambda p: os.statvfs("/")),
                    docker_root=lambda: asyncio.sleep(0, None),
                    scanner_argv=lambda mount, out, sid: [PY, "-I", S.scan_mod.__file__, "--mount", mount,
                                                          "--out", out, "--scan-id", str(sid)])

    async def go():
        await rig.lane.start()
        await sch.start()
        try:
            rig.lane.enqueue(slow, "x")
            await until(lambda: rig.lane.drives[slow].running == "part")
            t0 = time.monotonic()
            sch.enqueue(fast, "x")
            await until(lambda: rig.ok_scans(fast))
            assert rig.lane.drives[slow].running == "part"     # still hung
            return time.monotonic() - t0
        finally:
            await asyncio.gather(rig.lane.stop(), sch.stop())

    assert run(go()) < 5.0


def test_the_lane_never_waits_on_the_ordinary_queue(tmp_path):
    slow = drive(tmp_path, "slow", folders=("a",))
    fast = drive(tmp_path, "fast", folders=("a",))
    rig = Rig(tmp_path, [slow])
    sch = Scheduler(rig.store, mounts=[fast], weekly=[], clock=time.time, present=lambda x: True,
                    network=lambda x: False, statvfs=StatvfsCache(statvfs=lambda p: os.statvfs("/")),
                    docker_root=lambda: asyncio.sleep(0, None), kill_grace=0.3,
                    scanner_argv=lambda mount, out, sid: [PY, FAKE_SCANNER, "mute", str(tmp_path / "slog"), mount,
                                                          out, str(sid)])

    async def go():
        await rig.lane.start()
        await sch.start()
        try:
            sch.enqueue(fast, "x")
            await until(lambda: sch.state(fast)["state"] == "running")
            t0 = time.monotonic()
            rig.lane.enqueue(slow, "x")
            await until(lambda: rig.ok_scans(slow))
            assert sch.state(fast)["state"] == "running"       # still hung
            return time.monotonic() - t0
        finally:
            await asyncio.gather(rig.lane.stop(), sch.stop())

    assert run(go()) < 10.0


def test_one_slow_drive_at_a_time(tmp_path):
    m1 = drive(tmp_path, "one", folders=("a", "b"))
    m2 = drive(tmp_path, "two", folders=("a", "b"))
    rig = Rig(tmp_path, [m1, m2], pause=0.1)
    seen = []

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m1, "x")
            assert rig.lane.enqueue(m2, "x") == 2
            while not (rig.ok_scans(m1) and rig.ok_scans(m2)):
                seen.append(tuple(sorted(d.mount for d in rig.lane.drives.values() if d.round is not None)))
                await asyncio.sleep(0.02)
        finally:
            await rig.lane.stop()

    run(go())
    assert max(len(s) for s in seen) == 1
    assert rig.ok_scans(m1)[0]["finished"] <= rig.ok_scans(m2)[0]["started"] + 1


# --- the silence clock --------------------------------------------------------------------------------

def test_a_part_that_keeps_printing_past_the_patience_is_not_given_up(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], patience=0.8)
    rig.mode[m] = ["chatty", "2.5"]                 # a line every 0.2 s for three times the patience

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.ok_scans(m), timeout=60)
        finally:
            await rig.lane.stop()

    run(go())
    row = rig.ok_scans(m)[0]
    d = rig.lane.drives[m]
    assert row["reason"] is None and d.silent_since is None and d.hung_row == 0
    assert "gave up" not in (d.outcome or "") and "hung" not in (d.outcome or "")
    assert tree_root(rig.store, row)["root"] == one_pass(tmp_path, m)["root"]


def test_the_silence_after_a_line_is_counted_from_that_line(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], patience=0.8)
    rig.mode[m] = ["lineonce", "0.6"]               # silent 0.6 s, one line, then silent for good

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.lane.drives[m].running == "part")
            t0 = time.monotonic()
            await until(lambda: rig.lane.drives[m].silent_since is not None)
            return time.monotonic() - t0
        finally:
            await rig.lane.stop()

    try:
        took = run(go())
    finally:
        for p in rig.pids():
            kill(p)
    assert 0.6 + 0.8 - 0.15 <= took < 0.6 + 0.8 + 2.0     # the line at 0.6 s, then the patience
    assert rig.lane.drives[m].hung_row == 1


# --- a process left on the drive, a cancel mid-part, three hangs apart ---------------------------------

def test_a_round_waiting_after_a_restart_does_not_start_a_part_beside_a_left_process(tmp_path):
    m = drive(tmp_path, folders=("a",))
    rig = Rig(tmp_path, [m], probe_period=0.3)
    rig.store.start_round(m)                          # a round in progress, the drive answering
    sleeper = subprocess.Popen(["sleep", "30"], start_new_session=True)
    rig.store.set_drive_state(m, scanner_pid=sleeper.pid, scanner_start=S.proc_start(sleeper.pid))
    lane = rig.again()
    try:
        async def go():
            await lane.start()
            try:
                assert lane.drives[m].phase == "waiting"
                await asyncio.sleep(1.0)                    # three probe periods
                assert rig.starts() == [] and lane.info(m)["stuck"] is True
                kill(sleeper.pid)
                sleeper.wait()
                await until(lambda: rig.ok_scans(m))
            finally:
                await lane.stop()

        run(go())
    finally:
        kill(sleeper.pid)
    assert rig.store.drive_state(m)["scanner_pid"] is None
    assert tree_root(rig.store, rig.ok_scans(m)[0])["root"] == one_pass(tmp_path, m)["root"]


def test_a_cancel_while_a_part_hangs_ends_it_at_once(tmp_path):
    m = drive(tmp_path, folders=("a", "hold"))
    rig = Rig(tmp_path, [m], patience=60.0)
    rig.mode[m] = ["hangalways", "hold"]

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: rig.store.round_reading(m) == f"{m}/hold" and rig.lane.drives[m].running == "part",
                        timeout=30)
            pid = rig.lane._proc.pid
            t0 = time.monotonic()
            rig.lane.cancel(m)
            await until(lambda: rig.store.scans(m, 5), timeout=5)
            took = time.monotonic() - t0
            await rig.settled(lambda: True, timeout=5)
            return took, pid
        finally:
            await rig.lane.stop()

    took, pid = run(go())
    try:
        assert took < 2 * 0.3 + 1.0 and not alive(pid)
    finally:
        kill(pid)
    assert [r["status"] for r in rig.store.scans(m, 5)] == ["cancelled"]
    d = rig.lane.drives[m]
    assert rig.store.round_mounts() == [] and d.silent_since is None and d.hung_row == 0   # not a hang
    assert rig.lane.state(m) == {"state": "idle"}


def test_three_hangs_with_good_parts_between_them_do_not_end_the_round(tmp_path):
    m = tmp_path / "drive"
    for p in ("h1", "a/b/h2", "a/b/c/d/h3"):         # breadth first: a good part lies between any two hangs
        (m / p).mkdir(parents=True)
    (m / "a" / "b" / "c" / "d" / "f").write_bytes(b"x" * 5000)
    m = str(m)
    rig = Rig(tmp_path, [m])
    rig.mode[m] = ["hangalways", "h"]

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: [r for r in rig.store.scans(m, 5) if r["status"] != "running"], timeout=60)
        finally:
            await rig.lane.stop()

    run(go())
    row = rig.store.scans(m, 5)[0]
    assert row["status"] == "ok" and row["reason"] == "gave up on 3 folders"


# --- a stale "reading" ---------------------------------------------------------------------------------

def test_a_part_hung_before_its_first_folder_gives_up_no_folder_left_by_an_earlier_part(tmp_path):
    m = drive(tmp_path, folders=("a", "b", "c"))
    rig = Rig(tmp_path, [m], pause=30.0)

    async def first():
        await rig.lane.start()
        try:
            rig.lane.enqueue(m, "x")
            await until(lambda: (rig.lane.drives[m].round or {}).get("read", 0) >= 1)
        finally:
            await rig.lane.stop()

    run(first())
    # what a part killed by a stop inside folder b leaves behind
    with rig.store._lock:
        c = rig.store.conn
        bid = c.execute("SELECT id FROM part_dirs WHERE path=?", (os.fsencode(m + "/b"),)).fetchone()[0]
        c.execute("UPDATE part_rounds SET reading=? WHERE mount=?", (bid, m))
    assert rig.store.round_reading(m) == m + "/b"
    rig.mode[m] = ["mute"]                            # the next part hangs before it takes the round (at the root)
    lane = rig.again(pause=0.05)

    async def second():
        await lane.start()
        try:
            await until(lambda: lane.drives[m].silent_since is not None)
        finally:
            await lane.stop()

    try:
        run(second())
    finally:
        for p in rig.pids():
            kill(p)
    d = lane.drives[m]
    assert rig.store.round_info(m)["gave_up"] == 0 and d.hung_row == 1
    assert d.outcome == "a part hung before it began a folder"


def test_a_part_taking_the_round_clears_an_earlier_reading(tmp_path):
    m = drive(tmp_path, folders=("a", "b"))
    st = Store(tmp_path / "store")
    st.open()
    st.start_round(m)
    scan_mod.run_part(str(st.db_path), m, budget=0, stdout=open(os.devnull, "w"), mounts_below=set())
    with st._lock:
        bid = st.conn.execute("SELECT id FROM part_dirs WHERE path=?", (os.fsencode(m + "/b"),)).fetchone()[0]
        st.conn.execute("UPDATE part_rounds SET reading=? WHERE mount=?", (bid, m))
    conn = scan_mod.part_db(str(st.db_path))
    try:
        scan_mod._take(conn, m, os.lstat(m), False)
    finally:
        conn.close()
    assert st.round_reading(m) is None


# --- a join that fails ---------------------------------------------------------------------------------

def _garbage_join(mount, db, out, sid):
    """Prints done but writes a tree file that cannot be loaded."""
    return [PY, "-c", f"open({out!r},'wb').write(b'not gzip'); print('{{\"t\":\"done\",\"scanned\":1}}')"]


@pytest.mark.parametrize("how", ["garbage", "locked", "memory"])
def test_a_failing_join_ends_once_and_the_other_drive_gets_the_lane(tmp_path, how):
    bad = drive(tmp_path, "bad", folders=("a",))
    good = drive(tmp_path, "good", folders=("a",))
    rig = Rig(tmp_path, [bad, good])
    st = rig.store
    if how == "garbage":
        real_join = rig.lane.join_argv
        rig.lane.join_argv = lambda mount, *a: (_garbage_join if mount == bad else real_join)(mount, *a)
    elif how == "locked":
        real_sizes = st.insert_dir_sizes

        def sizes(sid, rows):
            if st.get_scan(sid)["mount"] == bad:
                raise sqlite3.OperationalError("database is locked")
            return real_sizes(sid, rows)
        st.insert_dir_sizes = sizes
    else:
        real_load = st.load_tree

        def load(scan):
            if st.get_scan(scan["id"])["mount"] == bad:
                raise MemoryError()
            return real_load(scan)
        st.load_tree = load

    async def go():
        await rig.lane.start()
        try:
            rig.lane.enqueue(bad, "x")
            await until(lambda: st.scans(bad, 5))
            rig.lane.enqueue(good, "x")
            await rig.settled(lambda: rig.ok_scans(good), timeout=20)
            await asyncio.sleep(0.5)
        finally:
            await rig.lane.stop()

    run(go())
    rows = st.scans(bad, 50)
    assert [r["status"] for r in rows] == ["failed"] and rows[0]["finished"] is not None
    assert rows[0]["tree_file"] is None and rows[0]["reason"].startswith(("tree: ", "join: "))
    d = rig.lane.drives[bad]
    assert d.round is None and d.phase == "idle" and d.next_round >= rows[0]["finished"] + 3600 - 1
    assert st.round_mounts() == []
    out = Path(st.tree_abs(st.tree_rel(bad, rows[0]["id"])))
    assert not out.exists() and not Path(str(out) + ".tmp").exists()      # the file discarded
    assert len(rig.ok_scans(good)) == 1
