"""A fake ``/proc`` tree for the process scanner/recorder tests (never the real /proc)."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

PAGE = os.sysconf("SC_PAGE_SIZE")
BTIME = 1_700_000_000
BOOT_ID = "11111111-2222-3333-4444-555555555555"


class FakeProc:
    def __init__(self, root: Path, uptime: float = 1000.0) -> None:
        self.root = Path(root)
        (self.root / "sys/kernel/random").mkdir(parents=True, exist_ok=True)
        (self.root / "stat").write_text(f"cpu  1 2 3 4\nbtime {BTIME}\nprocesses 1\n")
        (self.root / "sys/kernel/random/boot_id").write_text(BOOT_ID + "\n")
        self.set_uptime(uptime)

    def set_uptime(self, u: float) -> None:
        (self.root / "uptime").write_text(f"{u:.2f} 0.00\n")

    def add(self, pid: int, *, comm: str = "python", ppid: int = 1, ticks: int = 0, start_ticks: int = 100,
            rss: int = 0, flags: int = 0, argv: list[str] | None = None, cgroup: str = "0::/user.slice\n",
            cwd: str | None = None, io: tuple[int, int] | None = None) -> None:
        d = self.root / str(pid)
        if d.exists():
            shutil.rmtree(d)
        d.mkdir()
        utime, stime = ticks - ticks // 3, ticks // 3
        pages = rss // PAGE
        rest = ["S", ppid, pid, pid, 0, -1, flags, 0, 0, 0, 0, utime, stime, 0, 0, 20, 0, 1, 0,
                start_ticks, 1000, pages] + [0] * 30
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(map(str, rest)) + "\n")
        argv = [comm] if argv is None else argv
        (d / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
        (d / "cgroup").write_text(cgroup)
        if cwd is not None:
            os.symlink(cwd, d / "cwd")
        if io is not None:
            (d / "io").write_text(f"rchar: 1\nwchar: 2\nsyscr: 0\nsyscw: 0\nread_bytes: {io[0]}\n"
                                  f"write_bytes: {io[1]}\ncancelled_write_bytes: 0\n")

    def set_ticks(self, pid: int, ticks: int) -> None:
        p = self.root / str(pid) / "stat"
        s = p.read_text()
        head, rest = s[:s.rfind(")") + 2], s[s.rfind(")") + 2:].split()
        rest[11], rest[12] = str(ticks - ticks // 3), str(ticks // 3)
        p.write_text(head + " ".join(rest) + "\n")

    def remove(self, pid: int) -> None:
        shutil.rmtree(self.root / str(pid), ignore_errors=True)


class FakeNv:
    """Just enough of pynvml for ``panescope.procs.gpu.Gpus``."""

    class P:
        def __init__(self, pid, mem):
            self.pid, self.usedGpuMemory = pid, mem

    class Mem:
        total = 24 << 30

    def __init__(self, compute=None, graphics=None, fail=False):
        self.compute = compute or {0: [], 1: []}
        self.graphics = graphics or {0: [], 1: []}
        self.fail = fail

    def nvmlInit(self):
        if self.fail:
            raise RuntimeError("no driver")

    def nvmlDeviceGetCount(self):
        return 2

    def nvmlDeviceGetHandleByIndex(self, i):
        return i

    def nvmlDeviceGetUUID(self, h):
        return f"GPU-0000000{h}-aaaa-bbbb-cccc-dddddddddddd"

    def nvmlDeviceGetName(self, h):
        return b"NVIDIA Demo GPU 24GB"

    def nvmlDeviceGetMemoryInfo(self, h):
        return self.Mem()

    def nvmlDeviceGetComputeRunningProcesses(self, h):
        return [self.P(pid, m) for pid, m in self.compute.get(h, [])]

    def nvmlDeviceGetGraphicsRunningProcesses(self, h):
        return [self.P(pid, m) for pid, m in self.graphics.get(h, [])]
