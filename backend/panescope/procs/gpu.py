"""NVML per-pid, per-device GPU memory and the UUID ↔ index map (D30).

Separate from ``panescope/tmux/model.Nvml`` (the tmux model keeps its own pid → total bytes
view, unchanged); this one keeps the device index. ``nvmlInit`` is reference
counted, so both can coexist in one process. The NVML module is injectable for
tests. Calls are blocking: use from the scanner thread or an executor.
"""
from __future__ import annotations

import logging
import threading

log = logging.getLogger("panescope.procs.gpu")


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


class Gpus:
    def __init__(self, nv=None) -> None:
        self.ok = False
        self.devices: list[dict] = []   # [{index, uuid, name, mem_total}]
        self._handles: list = []
        self._lock = threading.Lock()
        try:
            if nv is None:
                import pynvml as nv
            nv.nvmlInit()
            self._nv = nv
            for i in range(nv.nvmlDeviceGetCount()):
                h = nv.nvmlDeviceGetHandleByIndex(i)
                self._handles.append(h)
                dev = {"index": i, "uuid": "", "name": "", "mem_total": 0}
                try:
                    dev["uuid"] = _s(nv.nvmlDeviceGetUUID(h))
                    dev["name"] = _s(nv.nvmlDeviceGetName(h))
                    dev["mem_total"] = int(nv.nvmlDeviceGetMemoryInfo(h).total)
                except Exception as e:
                    log.info("NVML device %d info: %s", i, e)
                self.devices.append(dev)
            self.ok = True
        except Exception as e:
            log.info("NVML unavailable: %s", e)

    def uuid_to_index(self) -> dict[str, int]:
        """Netdata names GPUs by UUID (``GPU-…``); the panel by NVML index (= nvidia-smi)."""
        return {d["uuid"]: d["index"] for d in self.devices if d["uuid"]}

    def per_pid(self) -> dict[int, dict[int, int]] | None:
        """{pid: {gpu_index: bytes}} over compute + graphics processes; None without NVML.

        A process listed both as compute and graphics on one device reports the same
        per-process figure twice, so the larger value is kept (not the sum)."""
        if not self.ok:
            return None
        res: dict[int, dict[int, int]] = {}
        nv = self._nv
        with self._lock:
            for idx, h in enumerate(self._handles):
                for fn in (nv.nvmlDeviceGetComputeRunningProcesses, nv.nvmlDeviceGetGraphicsRunningProcesses):
                    try:
                        plist = fn(h)
                    except Exception:
                        continue
                    for p in plist:
                        mem = getattr(p, "usedGpuMemory", None)
                        if not isinstance(mem, int) or mem < 0:
                            mem = 0
                        d = res.setdefault(int(p.pid), {})
                        d[idx] = max(d.get(idx, 0), mem)
        return res
