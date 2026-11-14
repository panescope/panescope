"""Live (read-only) checks on the real machine: real /proc, NVML, docker; DB in tmp_path (D37)."""
import time

import pytest

from panescope.procs import scan
from panescope.procs.gpu import Gpus
from panescope.procs.recorder import LiveTop, Recorder

pytestmark = pytest.mark.live


def test_scan_select_write_cycle_cpu_budget(tmp_path):
    gpus = Gpus()
    r = Recorder(tmp_path / "rec.sqlite", gpus=gpus if gpus.ok else None)
    r.open()
    try:
        r.cycle()                 # primes CPU deltas (and the enrichment caches stay cold for the next one)
        time.sleep(1.0)
        costs = []
        for _ in range(3):
            c0 = time.thread_time()
            n = r.cycle()
            costs.append(time.thread_time() - c0)
            assert n > 0
            time.sleep(1.0)
        # the first measured cycle includes the cold caches (cmdline, cgroup, docker ps)
        assert max(costs) < 0.300, costs
        assert r.rows_raw >= 3 * 20
    finally:
        r.close()


def test_gpu_memory_shows_for_nvml_pids(tmp_path):
    gpus = Gpus()
    if not gpus.ok:
        pytest.skip("no NVML")
    per_pid = gpus.per_pid()
    live_pids = {p for p, d in per_pid.items() if sum(d.values()) > 0}
    if not live_pids:
        pytest.skip("no process holds GPU memory right now")
    live = LiveTop(gpus=lambda: gpus, prime_wait=0.2)
    out = live.get(sort="gpu", limit=200)
    shown = {p["pid"]: p for p in out["procs"]}
    for pid in live_pids & set(scan.scan_raw()):
        assert pid in shown and shown[pid]["gpu_mem"] > 0 and shown[pid]["gpus"]
    r = Recorder(tmp_path / "rec.sqlite", gpus=gpus)
    r.open()
    try:
        r.cycle()
        time.sleep(0.5)
        r.cycle()
        rec = {row[0] for row in r.conn.execute(
            "SELECT p.pid FROM samples s JOIN procs p ON p.id = s.proc_id WHERE s.gpu_mem > 0")}
        assert live_pids & set(scan.scan_raw()) <= rec | {r.skip_pids[0]}
    finally:
        r.close()


def test_live_top_prime_false_never_sleeps():
    """D59: Projects call LiveTop with prime=False — no priming sleep even when stale."""
    import time as _t
    live = LiveTop(prime_wait=5.0)
    t0 = _t.monotonic()
    out = live.get(limit=5, prime=False)
    assert _t.monotonic() - t0 < 3.0
    assert isinstance(out["procs"], list)
