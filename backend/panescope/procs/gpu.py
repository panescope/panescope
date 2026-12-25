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

NO_DRIVER = (9, 12)   # NVML_ERROR_DRIVER_NOT_LOADED, NVML_ERROR_LIBRARY_NOT_FOUND


def _s(v) -> str:
    return v.decode() if isinstance(v, bytes) else str(v)


class Gpus:
    def __init__(self, nv=None) -> None:
        self.ok = False
        self.absent = False             # no NVIDIA driver or NVML here (not: NVML is there and failed)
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
            self.absent = isinstance(e, ImportError) or getattr(e, "value", None) in NO_DRIVER
            log.info("NVML unavailable: %s", e)

    def uuid_to_index(self) -> dict[str, int]:
        """Netdata names GPUs by UUID (``GPU-…``); the panel by NVML index (= nvidia-smi)."""
        return {d["uuid"]: d["index"] for d in self.devices if d["uuid"]}

    def usage(self) -> list[dict] | None:
        """[{index, name, util, mem_used, mem_total, temp}] now (percent, bytes, °C); a figure a device does not
        give is None. None without NVML. Memory as nvidia-smi shows it: what the driver reserves for itself is
        not in ``mem_used`` (NVML's second memory form; an old driver has only the first, which counts it)."""
        if not self.ok:
            return None
        nv = self._nv

        def ask(fn):
            try:
                return int(fn())
            except Exception:
                return None

        def used(h) -> int:
            try:
                return nv.nvmlDeviceGetMemoryInfo(h, version=nv.nvmlMemory_v2).used
            except Exception:
                return nv.nvmlDeviceGetMemoryInfo(h).used

        with self._lock:
            return [{"index": d["index"], "name": d["name"],
                     "util": ask(lambda: nv.nvmlDeviceGetUtilizationRates(h).gpu),
                     "mem_used": ask(lambda: used(h)), "mem_total": d["mem_total"] or None,
                     "temp": ask(lambda: nv.nvmlDeviceGetTemperature(h, nv.NVML_TEMPERATURE_GPU))}
                    for d, h in zip(self.devices, self._handles)]

    def close(self) -> None:
        """Gives NVML back (``nvmlInit`` is counted); the object answers None from then on."""
        if self.ok:
            self.ok = False
            try:
                self._nv.nvmlShutdown()
            except Exception:
                pass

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
