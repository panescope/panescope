"""One small answer about this machine, for a page that shows several machines (``GET /api/system/summary``)::

    {"ts": 1790000000,                       when it was measured (Unix time, this machine's clock)
     "cpu": {"percent", "cores", "load": [1, 5, 15 minutes]} | null,
     "memory": {"total", "used", "available"} | null,            bytes; used = total - available
     "gpus": [{"index", "name", "util", "mem_used", "mem_total", "temp"}] | null,
     "disks": {"count", "fullest": [{"mount", "total", "used", "free", "updated"}], "silent": [mount]} | null,
     "alarms": {"state": "ok" | "none" | "no-answer", "critical", "warning", "muted"},
     "refuses": ["sessions", ...],           the groups this machine refuses over its link
     "sessions": 3 | null}                   absent when the request came over the link and ``sessions`` is refused

``null`` means "could not be read now", never "nothing": a machine without a GPU answers ``gpus: []``. The
numbers come from ``/proc``, NVML and ``statvfs``, so they are there without Netdata. Only the alarms are
Netdata's: ``none`` says that there is no alarms source (nothing listens there, or its alarms are switched
off), ``no-answer`` that something listens but gave no usable answer; the counts are ``null`` for both. Muted alarms count under ``muted`` only.

Nothing here can hold a request. The parts run side by side, each in a place of its own (a thread, or a task
for the alarms) that is waited for at most ``PART_WAIT`` seconds; a part that is late answers ``null``, and
while its call is stuck no second one starts. One measurement serves every caller for ``TTL`` seconds, and a
caller that goes away does not end it. The disk sizes come through the storage view's ``StatvfsCache``. A
drive marked as slow (``[storage] slow``) is never touched: its row is what the lane stored, and only while
that is current. The session count is what the default tmux server's watcher last saw: no tmux command is run.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
from typing import Any, Callable

import httpx

from .. import slowio
from ..procs.gpu import Gpus
from ..storage import scan as scan_mod
from ..storage.lane import lane_sizes_max_age
from . import mutes
from . import netdata as nd

log = logging.getLogger("panescope.summary")

TTL = 2.0
PART_WAIT = 2.5          # above StatvfsCache's own wait, so one hung mount leaves the other disks in the answer
CPU_MIN, CPU_MAX = 1.0, 90.0   # an earlier reading this old (seconds) is a fair start for the percentage
CPU_SAMPLE = 0.25        # else two readings this far apart
GPU_RETRY = 300.0        # NVML that could not start is tried again this often
SESSIONS_AGE = 15.0      # an older look at tmux is not a count of now (the watcher looks every 2 s)
FULLEST = 5
MAX_TEXT = 256


class NoAnswer(Exception):
    pass


class Part:
    """``fn`` in a daemon thread of its own, waited for at most ``wait`` seconds. While a call is stuck,
    :meth:`get` raises ``NoAnswer`` at once and starts no other."""

    def __init__(self, name: str, fn: Callable[[], Any], wait: float | None = None) -> None:
        self.name, self.fn, self.wait = name, fn, wait
        self._fut: concurrent.futures.Future | None = None
        self._late = False
        self._said: str | None = None

    def _start(self) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        fut.set_running_or_notify_cancel()     # from here nobody can cancel it

        def work() -> None:
            try:
                res = self.fn()
            except BaseException as e:  # noqa: BLE001 - handed to the caller
                fut.set_exception(e)
            else:
                fut.set_result(res)

        threading.Thread(target=work, name=f"panescope-summary-{self.name}", daemon=True).start()
        return fut

    async def get(self) -> Any:
        if self._fut is None or self._fut.done():
            self._fut, self._late = self._start(), False
        elif self._late:
            raise NoAnswer
        fut = self._fut
        await asyncio.wait({asyncio.ensure_future(_settled(fut))}, timeout=PART_WAIT if self.wait is None else self.wait)
        if not fut.done():
            self._late = True
            raise NoAnswer
        return fut.result()

    async def or_none(self) -> Any:
        """:meth:`get`, or None when it failed; the reason is logged once, again only after it changed."""
        try:
            res, why = await self.get(), None
        except NoAnswer:
            res, why = None, "no answer in time"
        except Exception as e:  # noqa: BLE001 - one part never takes the others down
            res, why = None, f"{type(e).__name__}: {e}"
        if why is not None and why != self._said:
            log.warning("summary: %s: %s", self.name, why)
        self._said = why
        return res


async def _settled(fut: concurrent.futures.Future) -> None:
    """Returns when ``fut`` is done, whatever its outcome."""
    done = asyncio.Event()
    loop = asyncio.get_running_loop()

    def ring(_f) -> None:
        try:
            loop.call_soon_threadsafe(done.set)
        except RuntimeError:   # the loop is closed: nobody waits any more
            pass
    fut.add_done_callback(ring)
    await done.wait()


# --- processor and memory --------------------------------------------------------------------

def read_cpu(proc_root: str = "/proc") -> tuple[int, int]:
    """(busy, total) ticks of all processors since boot. Time given to guests is part of ``user`` already."""
    with open(f"{proc_root}/stat", encoding="ascii", errors="replace") as f:
        for line in f:
            if line.startswith("cpu "):
                v = [int(x) for x in line.split()[1:9]]   # user nice system idle iowait irq softirq steal
                return sum(v) - v[3] - (v[4] if len(v) > 4 else 0), sum(v)
    raise ValueError("no cpu line in /proc/stat")


def read_memory(proc_root: str = "/proc") -> dict:
    vals: dict[str, int] = {}
    with open(f"{proc_root}/meminfo", encoding="ascii", errors="replace") as f:
        for line in f:
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                vals[key] = int(rest.split()[0]) * 1024
    total, avail = vals["MemTotal"], vals["MemAvailable"]
    return {"total": total, "used": max(0, total - avail), "available": avail}


class Cpu:
    """The share of processor time in use since the last reading (the last 10 seconds for a caller that asks
    every 10), or over ``CPU_SAMPLE`` seconds when there is no recent one."""

    def __init__(self, proc_root: str = "/proc", clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.proc_root, self.clock, self.sleep = proc_root, clock, sleep
        self._last: tuple[float, int, int] | None = None

    def _read(self) -> tuple[float, int, int]:
        return (self.clock(), *read_cpu(self.proc_root))

    def __call__(self) -> dict:
        was, now = self._last, self._read()
        if was is None or not CPU_MIN <= now[0] - was[0] <= CPU_MAX:
            was = now
            self.sleep(CPU_SAMPLE)
            now = self._read()
        self._last = now
        busy, total = now[1] - was[1], now[2] - was[2]
        percent = round(min(100.0, max(0.0, 100 * busy / total)), 1) if total > 0 else None
        return {"percent": percent, "cores": os.cpu_count(), "load": [round(x, 2) for x in os.getloadavg()]}


# --- GPUs ------------------------------------------------------------------------------------

class GpuReader:
    """Every GPU's figures now; ``[]`` on a machine without an NVIDIA GPU or driver, None when NVML is there
    but fails. NVML stays open between calls (starting it can take seconds)."""

    def __init__(self, nv=None, clock: Callable[[], float] = time.monotonic) -> None:
        self._nv, self.clock = nv, clock
        self._gpus: Gpus | None = None
        self._failed: tuple[float, list | None] | None = None   # (when, the answer until the next try)

    def __call__(self) -> list[dict] | None:
        if self._gpus is None:
            if self._failed is not None and self.clock() - self._failed[0] < GPU_RETRY:
                return self._failed[1]
            gpus = Gpus(self._nv)
            if not gpus.ok:
                self._failed = (self.clock(), [] if gpus.absent else None)
                return self._failed[1]
            self._gpus, self._failed = gpus, None
        rows = self._gpus.usage()
        if rows and all(r["mem_used"] is None for r in rows):   # NVML lost its devices (a driver change)
            self._gpus.close()
            self._gpus, self._failed = None, (self.clock(), None)
            return None
        return rows


# --- disks -----------------------------------------------------------------------------------

def _text(s: str) -> str:
    """A mount path as JSON can carry it: undecodable bytes become ``?``."""
    return s.encode("utf-8", "replace").decode()[:MAX_TEXT]


def read_disks(st) -> dict:
    """The storage view's mounts (``st``: its ``StorageState``) that are mounted now, the ``FULLEST`` first,
    and those that do not answer or answer with an error (EIO, ESTALE). A path on a drive marked as slow is left out before anything touches it (the
    mount table's text decides), and the marked drives' rows come from the lane's store."""
    points = scan_mod.mount_points()
    marked = slowio.marked()
    slow = set(st.slow)
    ask = [m for m in st.ordinary_mounts if (m == "/" or m in points) and m not in slow
           and (marked is None or marked.test(m) is None)]
    rows, silent = [], []

    def row(m: str, d: dict, updated: float) -> None:
        if d.get("total"):
            rows.append({"mount": _text(m), "total": int(d["total"]), "used": int(d["used"]),
                         "free": int(d["free"]), "updated": int(updated)})

    now = time.time()
    for m, (sizes, answered) in st.statvfs.lookup(ask).items():
        if answered and sizes:
            row(m, sizes, now)
        else:
            silent.append(_text(m))
    lane = st.lane
    for m in st.slow:
        if m not in points:
            continue
        d = lane.drives[m]
        if d.silent_since is not None:
            silent.append(_text(m))
        elif d.sizes and d.sizes_at is not None and lane.clock() - d.sizes_at <= lane_sizes_max_age(lane):
            row(m, d.sizes, d.sizes_at)
    rows.sort(key=lambda r: (-r["used"] / max(1, r["used"] + r["free"]), r["mount"]))   # full as ``df`` counts it
    return {"count": len(rows) + len(silent), "fullest": rows[:FULLEST], "silent": sorted(silent)}


# --- alarms ----------------------------------------------------------------------------------

def _no_alarms(state: str) -> dict:
    return {"state": state, "critical": None, "warning": None, "muted": None}


async def read_alarms(netdata: nd.Netdata) -> dict:
    try:
        result = await netdata.alarms()
        if not netdata.health:
            return _no_alarms("none")      # no alarm is judged there: zero of them would say all is well
        held, warning = await asyncio.to_thread(mutes.load)
        return {"state": "ok", **mutes.apply(result, held, warning)["counts"]}
    except nd.NetdataUnreachable as e:
        return _no_alarms("none" if isinstance(e.__cause__, httpx.ConnectError) else "no-answer")
    except Exception as e:  # noqa: BLE001 - an answer of another shape: something else listens there
        log.debug("summary: alarms: %s: %s", type(e).__name__, e)
        return _no_alarms("no-answer")


# --- the whole -------------------------------------------------------------------------------

class Summary:
    """``storage``, ``netdata`` and ``model`` give the app's ``StorageState``, ``Netdata`` and default tmux
    model when asked (they are made and replaced by their own routers)."""

    def __init__(self, *, storage: Callable[[], Any], netdata: Callable[[], nd.Netdata],
                 model: Callable[[], Any], gpus: Callable[[], list | None] | None = None,
                 proc_root: str = "/proc", clock: Callable[[], float] = time.monotonic) -> None:
        self.netdata, self.model, self.clock = netdata, model, clock
        self.cpu = Part("processor", Cpu(proc_root))
        self.memory = Part("memory", lambda: read_memory(proc_root))
        self.gpus = Part("gpus", gpus or GpuReader())
        self.disks = Part("disks", lambda: read_disks(storage()))
        self._alarms: asyncio.Task | None = None
        self._task: asyncio.Task | None = None
        self._have: tuple[float, dict] | None = None

    async def _alarm_counts(self) -> dict:
        t = self._alarms
        if t is None or t.done() or t.get_loop() is not asyncio.get_running_loop():
            t = self._alarms = asyncio.create_task(read_alarms(self.netdata()))
        await asyncio.wait({t}, timeout=PART_WAIT)   # a late one goes on, and no second one starts beside it
        return t.result() if t.done() else _no_alarms("no-answer")

    async def _measure(self) -> dict:
        ts = int(time.time())
        cpu, memory, gpus, disks, alarms = await asyncio.gather(
            self.cpu.or_none(), self.memory.or_none(), self.gpus.or_none(), self.disks.or_none(),
            self._alarm_counts())
        out = {"ts": ts, "cpu": cpu, "memory": memory, "gpus": gpus, "disks": disks, "alarms": alarms}
        self._have = (self.clock(), out)
        return out

    async def measure(self) -> dict:
        """The machine's numbers, without the session count and the refused groups (those are per request)."""
        if self._have is not None and self.clock() - self._have[0] < TTL:
            return self._have[1]
        t = self._task
        if t is None or t.done() or t.get_loop() is not asyncio.get_running_loop():
            t = self._task = asyncio.create_task(self._measure())
        return await asyncio.shield(t)

    def sessions(self) -> int | None:
        """The default tmux server's sessions (0: no server runs); None without a usable tmux or a recent look."""
        model = self.model()
        if not model.refreshed_at or time.monotonic() - model.refreshed_at > SESSIONS_AGE:
            return None
        return len(model.sessions)

    async def answer(self, *, refuses: list[str], sessions: bool) -> dict:
        """The route's body. ``sessions`` False leaves the count out (its group is refused to this caller)."""
        out = {**await self.measure(), "refuses": refuses}
        if sessions:
            out["sessions"] = self.sessions()
        return out
