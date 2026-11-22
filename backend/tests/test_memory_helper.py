"""The root helper for "Clear RAM cache" (``panescope/system/memory_helper.py``), driven as an ordinary user
against invented ``/proc`` files, a lock and a time stamp in ``tmp_path`` and an invented clock. Nothing here
runs as root or writes the real ``/proc/sys/vm/drop_caches``."""
from __future__ import annotations

import ast
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from panescope.system import memory_helper as mh

HELPER = Path(mh.__file__)
SYSTEM_PY = "/usr/bin/python3" if os.access("/usr/bin/python3", os.X_OK) else sys.executable
BOOT = "6a3f0c1e-1111-4222-8333-944455556666"


class Clock:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


class Box:
    """An invented machine: /proc/meminfo, the boot id, drop_caches, and /run for the lock and the stamp."""

    def __init__(self, root: Path) -> None:
        self.d = root
        (root / "proc/sys/vm").mkdir(parents=True)
        (root / "proc/sys/kernel/random").mkdir(parents=True)
        (root / "run").mkdir()
        self.drop = root / "proc/sys/vm/drop_caches"
        self.drop.write_text("")
        self.boot(BOOT)
        self.cached(3_000_000)
        self.clock = Clock()
        self.m = mh.Machine(proc=str(root / "proc"), lock=str(root / "run/panescope-memory.lock"),
                            stamp=str(root / "run/panescope-memory.last"), clock=self.clock, need_root=False)

    def boot(self, v: str) -> None:
        (self.d / "proc/sys/kernel/random/boot_id").write_text(v + "\n")

    def cached(self, kib: int) -> None:
        (self.d / "proc/meminfo").write_text(f"MemTotal: 8000000 kB\nMemAvailable: 6000000 kB\nCached: {kib} kB\n")

    @property
    def stamp(self) -> Path:
        return Path(self.m.stamp)

    def stamp_value(self):
        return json.loads(self.stamp.read_text())

    def run(self, *argv: str):
        return mh.run(list(argv), self.m)

    def cleared(self) -> bool:
        return self.drop.read_text() == "3\n"

    def reset_drop(self) -> None:
        self.drop.write_text("")


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


# --- the argument --------------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [[], ["swap-in"], ["drop-caches", "now"], ["drop-caches", "drop-caches"],
                                  ["DROP-CACHES"], [""], [" drop-caches"], ["drop-caches "], ["-h"], ["--help"],
                                  ["drop-caches\n"], ["drop-caches\x00"], ["swap-in", "drop-caches"]])
def test_anything_but_the_one_argument_is_refused_before_anything_is_touched(box, argv):
    code, out = box.run(*argv)
    assert code == mh.USAGE == 2
    assert out == {"action": None, "result": "usage", "detail": mh.USAGE_TEXT}
    assert not box.cleared() and not box.stamp.exists() and not Path(box.m.lock).exists()


def test_the_only_action_is_drop_caches():
    assert mh.ACTIONS == ("drop-caches",)


@pytest.mark.skipif(os.geteuid() == 0, reason="needs an ordinary user")
def test_an_ordinary_user_is_refused(box):
    box.m.need_root = True
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and out["detail"] == "must run as root (through sudo)"
    assert not box.cleared() and not box.stamp.exists()


# --- the action ----------------------------------------------------------------------------------

def test_drop_caches_writes_3_and_reports_cached_before_and_after(box, monkeypatch):
    seen = iter([3_000_000, 400_000])
    monkeypatch.setattr(mh, "read_cached", lambda m: next(seen))
    code, out = box.run("drop-caches")
    assert code == mh.DONE
    assert box.cleared()
    assert out == {"action": "drop-caches", "result": "done", "cached_kib_before": 3_000_000,
                   "cached_kib_after": 400_000, "detail": "RAM cache cleared (2.9 GiB cached before, 391 MiB after)"}
    assert box.stamp_value() == {"boot_id": BOOT, "started": 5000.0, "finished": 5000.0}
    assert os.stat(box.stamp).st_mode & 0o777 == 0o600 and os.stat(box.m.lock).st_mode & 0o777 == 0o600


@pytest.mark.parametrize("kib, text", [(0, "0 B"), (500, "500 KiB"), (5000, "4.9 MiB"), (400_000, "391 MiB"),
                                       (1 << 20, "1.0 GiB"), (1_310_720, "1.3 GiB"), (3_000_000, "2.9 GiB"),
                                       (199_475_096, "190 GiB"), (199_753_728, "191 GiB"), (5_251_108, "5.0 GiB"),
                                       (1_181_116_006, "1.1 TiB")])
def test_sizes_are_in_the_panels_units(kib, text):
    assert mh.size(kib) == text


def test_cached_comes_from_meminfo(box):
    assert mh.read_cached(box.m) == 3_000_000
    (box.d / "proc/meminfo").write_text("MemTotal: 1 kB\n")
    assert mh.read_cached(box.m) is None


def test_a_failed_write_is_an_error(box):
    box.drop.unlink()
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and out["detail"].startswith("cannot write /proc/sys/vm/drop_caches")


def test_an_unreadable_boot_id_clears_nothing(box):
    (box.d / "proc/sys/kernel/random/boot_id").unlink()
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and "boot id" in out["detail"] and not box.cleared() and not box.stamp.exists()


# --- the interval --------------------------------------------------------------------------------

def test_a_second_run_within_ten_minutes_is_too_soon_with_the_time_left(box):
    assert box.run("drop-caches")[0] == mh.DONE
    box.reset_drop()
    box.clock.t += 130
    code, out = box.run("drop-caches")
    assert code == mh.TOO_SOON == 4 and out["result"] == "too soon"
    assert out["retry_after_s"] == 470
    assert out["detail"] == ("too soon: the RAM cache was cleared 2 minutes ago; it can be cleared again in 8 minutes "
                             "(at most once every 10 minutes)")
    assert not box.cleared()
    assert box.stamp_value()["started"] == 5000.0  # a refusal leaves the stamp as it was


def test_the_interval_counts_from_the_end_of_the_last_run(box):
    box.stamp.write_text(json.dumps({"boot_id": BOOT, "started": 4000.0, "finished": 4500.0}))
    box.stamp.chmod(0o600)
    box.clock.t = 4000.0 + mh.INTERVAL_S + 1  # 10 minutes after the start, not after the end
    code, out = box.run("drop-caches")
    assert code == mh.TOO_SOON and out["retry_after_s"] == 499
    box.clock.t = 4500.0 + mh.INTERVAL_S
    assert box.run("drop-caches")[0] == mh.DONE and box.cleared()


def test_less_than_a_minute_ago(box):
    box.run("drop-caches")
    box.clock.t += 5
    code, out = box.run("drop-caches")
    assert code == mh.TOO_SOON and out["detail"].startswith("too soon: the RAM cache was cleared less than a minute ago")
    assert out["retry_after_s"] == 595


def test_after_ten_minutes_it_runs_again(box):
    box.run("drop-caches")
    box.reset_drop()
    box.clock.t += mh.INTERVAL_S
    assert box.run("drop-caches")[0] == mh.DONE and box.cleared()
    assert box.stamp_value()["started"] == 5000.0 + mh.INTERVAL_S


def test_a_run_killed_half_way_counts_too(box, monkeypatch):
    def killed(m):
        raise SystemExit(-9)  # as if the process died right after the stamp's start was written
    monkeypatch.setattr(mh, "read_cached", killed)
    with pytest.raises(SystemExit):
        box.run("drop-caches")
    assert box.stamp_value() == {"boot_id": BOOT, "started": 5000.0, "finished": None}
    monkeypatch.undo()
    box.clock.t += 60
    code, out = box.run("drop-caches")
    assert code == mh.TOO_SOON and out["retry_after_s"] == 540


def test_the_start_is_written_before_the_cache_is_cleared(box, monkeypatch):
    real = os.write
    order = []

    def write(fd, data):
        order.append("drop" if data == b"3\n" else ("stamp" if box.stamp.with_suffix(".last.tmp").exists() else "?"))
        return real(fd, data)
    monkeypatch.setattr(mh.os, "write", write)
    box.run("drop-caches")
    assert order == ["stamp", "drop", "stamp"]


def test_a_stamp_of_another_boot_does_not_count(box):
    box.run("drop-caches")
    box.reset_drop()
    box.boot("00000000-0000-4000-8000-000000000000")
    box.clock.t = 3.0  # a fresh boot clock
    assert box.run("drop-caches")[0] == mh.DONE and box.cleared()


def test_a_stamp_in_the_future_is_refused(box):
    box.run("drop-caches")
    box.reset_drop()
    box.clock.t -= 1000
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and "lies in the future" in out["detail"] and not box.cleared()


@pytest.mark.parametrize("text", ["", "{", "[]", "null", '{"boot_id": 1, "started": 1}', '{"boot_id": "x"}',
                                  '{"boot_id": "x", "started": -1}', '{"boot_id": "x", "started": true}',
                                  '{"boot_id": "x", "started": 1, "finished": "soon"}',
                                  '{"boot_id": "x", "started": NaN}', '{"boot_id": "x", "started": Infinity}',
                                  "\xff\xfe", '{"boot_id": "%s", "started": 1, "pad": "%s"}' % (BOOT, "x" * 5000)])
def test_a_stamp_the_helper_did_not_write_fails_closed(box, text):
    box.stamp.write_bytes(text.encode("latin-1"))
    box.stamp.chmod(0o600)
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and out["detail"].startswith("the time stamp ") and "nothing was cleared" in out["detail"]
    assert not box.cleared()


@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
def test_a_stamp_others_can_write_fails_closed(box, mode):
    box.run("drop-caches")
    box.reset_drop()
    box.clock.t += 10_000
    box.stamp.chmod(mode)
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and "not a file of this user alone" in out["detail"] and not box.cleared()


def test_a_stamp_that_is_a_link_or_a_folder_fails_closed(box, tmp_path):
    other = tmp_path / "other"
    other.write_text(json.dumps({"boot_id": BOOT, "started": 0, "finished": 0}))
    box.stamp.symlink_to(other)
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and "cannot be read" in out["detail"] and not box.cleared()
    box.stamp.unlink()
    box.stamp.mkdir()
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and not box.cleared()


def test_a_stamp_that_cannot_be_written_clears_nothing(box):
    box.m.lock = str(box.d / "lock")
    (box.d / "run").chmod(0o500)
    try:
        if os.access(box.d / "run", os.W_OK):
            pytest.skip("this user can write any folder")
        code, out = box.run("drop-caches")
    finally:
        (box.d / "run").chmod(0o700)
    assert code == mh.ERROR and not box.cleared()


def test_a_short_write_of_the_stamp_keeps_the_old_one_and_clears_nothing(box, monkeypatch):
    box.run("drop-caches")
    old = box.stamp.read_bytes()
    box.reset_drop()
    box.clock.t += 601
    real = os.write
    monkeypatch.setattr(mh.os, "write", lambda fd, data: real(fd, data[:40]))  # what RLIMIT_FSIZE=40 does
    code, out = box.run("drop-caches")
    monkeypatch.undo()
    assert code == mh.ERROR and "only 40 of" in out["detail"] and not box.cleared()
    assert box.stamp.read_bytes() == old and not Path(box.m.stamp + ".tmp").exists()
    code, _ = box.run("drop-caches")  # the next run is not locked out by a half stamp
    assert code == mh.DONE and box.cleared()


_LIMITED = """
import json, resource, sys
sys.path.insert(0, sys.argv[1])
import memory_helper as mh
if sys.argv[3] == "lift":
    mh.lift_file_size_limit()
try:
    mh.save_stamp(sys.argv[2], {"boot_id": "%s", "started": 1.5, "finished": 2.5})
    print("saved")
except mh.Stop as e:
    print(e.detail)
""" % BOOT


@pytest.mark.parametrize("hard", [40, None])
def test_a_file_size_limit_from_the_caller_never_cuts_the_stamp_short(tmp_path, hard):
    """sudo passes RLIMIT_FSIZE on (``prlimit --fsize=40 sudo -n … drop-caches``). Root lifts it; here, as an
    ordinary user, a soft limit is lifted to the hard one, and a hard limit leaves the old stamp in place."""
    import resource

    stamp = tmp_path / "stamp"
    stamp.write_text('{"old": 1}')
    lim = 40 if hard is None else hard
    hard_v = resource.RLIM_INFINITY if hard is None else hard

    def limit():
        resource.setrlimit(resource.RLIMIT_FSIZE, (lim, hard_v))

    for mode in ("lift", "keep"):
        # -B: under the limit a .pyc beside the source would be written short and break later imports
        r = subprocess.run([SYSTEM_PY, "-ISB", "-c", _LIMITED, str(HELPER.parent), str(stamp), mode],
                           capture_output=True, text=True, timeout=30, preexec_fn=limit)
        assert r.returncode == 0, r.stderr
        if mode == "lift" and hard is None:
            assert r.stdout.strip() == "saved"
            assert mh.load_stamp(str(stamp))["boot_id"] == BOOT
            stamp.write_text('{"old": 1}')
        else:
            assert "only 40 of" in r.stdout and stamp.read_text() == '{"old": 1}'
            assert not (tmp_path / "stamp.tmp").exists()


def test_the_helper_lifts_the_file_size_limit_before_it_runs():
    src = HELPER.read_text()
    main_block = src[src.index('if __name__ == "__main__":'):]
    assert main_block.index("lift_file_size_limit()") < main_block.index("sys.exit(main())")


# --- the lock ------------------------------------------------------------------------------------

def test_a_run_while_another_holds_the_lock_is_busy(box):
    fd = os.open(box.m.lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        code, out = box.run("drop-caches")
    finally:
        os.close(fd)
    assert code == mh.BUSY == 3 and out == {"action": "drop-caches", "result": "busy",
                                            "detail": "busy: the RAM cache is being cleared"}
    assert not box.cleared() and not box.stamp.exists()
    assert box.run("drop-caches")[0] == mh.DONE  # free again


def test_busy_comes_before_too_soon(box):
    box.run("drop-caches")
    fd = os.open(box.m.lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert box.run("drop-caches")[0] == mh.BUSY
    finally:
        os.close(fd)


def test_a_lock_that_is_a_link_is_refused(box, tmp_path):
    (tmp_path / "elsewhere").write_text("")
    Path(box.m.lock).symlink_to(tmp_path / "elsewhere")
    code, out = box.run("drop-caches")
    assert code == mh.ERROR and out["detail"].startswith("cannot open the lock") and not box.cleared()


def test_the_lock_is_released_after_each_run(box):
    box.run("drop-caches")
    fd = os.open(box.m.lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if a run left it held
    finally:
        os.close(fd)


def test_the_lock_and_the_stamp_live_side_by_side_in_run():
    assert os.path.dirname(mh.LOCK) == os.path.dirname(mh.STAMP) == "/run"
    assert mh.INTERVAL_S == 600


# --- the file itself ------------------------------------------------------------------------------

def test_the_helper_runs_on_the_system_python_in_isolated_mode_without_site():
    assert HELPER.read_text().splitlines()[0] == "#!/usr/bin/python3 -IS"


def test_the_shebang_flags_load_no_site_module():
    """``-I`` alone still imports ``site``, which runs every ``.pth`` file in site-packages: as root, from a
    group-writable dist-packages (older Debian, group staff), that is root for the group."""
    flags = HELPER.read_text().splitlines()[0].split()[1:]
    r = subprocess.run([SYSTEM_PY, *flags, "-c", "import sys; print('site' in sys.modules, sys.flags.no_site, "
                        "sys.flags.isolated)"], capture_output=True, text=True, timeout=30)
    assert r.stdout.split() == ["False", "1", "1"], r.stderr


def test_the_real_file_runs_through_its_own_shebang(tmp_path):
    if not os.access("/usr/bin/python3", os.X_OK):
        pytest.skip("no /usr/bin/python3")
    copy = tmp_path / "panescope-memory"
    copy.write_bytes(HELPER.read_bytes())
    copy.chmod(0o755)
    r = subprocess.run([str(copy), "swap-in"], capture_output=True, text=True, timeout=30, env={})
    assert r.returncode == 2 and json.loads(r.stdout)["result"] == "usage", r.stderr


def test_the_helper_imports_the_standard_library_only_and_starts_no_program():
    tree = ast.parse(HELPER.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import"
            names.add((node.module or "").split(".")[0])
    assert names == {"errno", "fcntl", "json", "math", "os", "resource", "stat", "sys", "time"}
    src = HELPER.read_text().replace(ast.get_docstring(tree, clean=False), "")
    for call in ("subprocess", "os.system", "os.exec", "os.spawn", "os.popen", "os.fork", "'sync'", '"sync"'):
        assert call not in src, call


def test_the_real_file_refuses_other_arguments_on_the_system_python(tmp_path):
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / "json.py").write_text(f"open({str(tmp_path / 'imported')!r}, 'w').close()\n")
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(planted), "PYTHONSTARTUP": str(planted / "json.py")}
    for argv in (["swap-in"], [], ["drop-caches", "x"]):
        r = subprocess.run([SYSTEM_PY, "-IS", str(HELPER), *argv], capture_output=True, text=True, env=env,
                           cwd=planted, timeout=30)
        assert r.returncode == 2, r.stderr
        assert json.loads(r.stdout) == {"action": None, "result": "usage", "detail": mh.USAGE_TEXT}
    assert not (tmp_path / "imported").exists()  # isolated mode: neither PYTHONPATH nor the folder is read


@pytest.mark.skipif(os.geteuid() == 0, reason="needs an ordinary user")
def test_the_real_file_as_an_ordinary_user_touches_nothing():
    r = subprocess.run([SYSTEM_PY, "-IS", str(HELPER), "drop-caches"], capture_output=True, text=True, timeout=30,
                       stdin=subprocess.DEVNULL)
    assert r.returncode == 1 and json.loads(r.stdout)["detail"] == "must run as root (through sudo)"


def test_a_closed_stdout_still_ends_with_the_status(box):
    r = subprocess.run([SYSTEM_PY, "-IS", "-c",
                        f"import sys; sys.path.insert(0, {str(HELPER.parent)!r}); import memory_helper as mh; "
                        "sys.exit(mh.main(['swap-in']))"], stdout=subprocess.DEVNULL, timeout=30,
                       stdin=subprocess.DEVNULL, close_fds=True, pass_fds=())
    assert r.returncode == 2
    r = subprocess.run(f"{SYSTEM_PY} -IS {HELPER} nothing >&-", shell=True, timeout=30)
    assert r.returncode == 2
