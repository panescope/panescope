"""Swap totals and the processes that hold swap (``GET /api/system/swap``).

* Totals come from ``/proc/meminfo`` (``SwapTotal``, ``SwapFree``, ``SwapCached``), so they show without
  Netdata; ``used`` is ``SwapTotal - SwapFree``, as ``free`` computes it.
* Per process: ``VmSwap`` from ``/proc/<pid>/status``. That file is read only here, never by the recorder
  or the live top. Kernel threads and zombies have no ``VmSwap`` line and are left out, as is a process
  whose ``VmSwap`` is 0. A process that is gone between the listing and the read is skipped silently; one
  whose status cannot be read (``hidepid``, another user's process under a stricter kernel) is skipped and
  counted in ``unreadable``. No root and nothing is changed.
* The kept rows (at most ``MAX_ROWS``, largest first) are completed from ``stat`` and ``cmdline`` through
  the process scanner's ``Enricher``, and linked to the recorder's process id when the recorder has seen
  that process (same boot, pid and start time), so the page can open the same process detail as the
  history search.

Blocking: call ``SwapView.get`` from an executor.
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import scan

log = logging.getLogger("panescope.procs.swap")

MAX_ROWS = 50
TTL = 3.0
STATUS_MAX = 64 << 10          # a status file is ~1.5 KiB; a huge Groups line stays far below this
START_EPS = 0.005              # the recorder keeps start times rounded to 0.01 s


@dataclass(slots=True)
class Holder:
    pid: int
    swap: int          # bytes
    uid: int


def read_meminfo(proc_root: str = "/proc") -> dict | None:
    """``{total, free, used, cached, page_cache}`` in bytes, or None when ``meminfo`` cannot be read or lacks
    the swap lines. ``cached`` is ``SwapCached``; ``page_cache`` is the kernel's ``Cached`` (None when that
    line is missing or odd), which "Clear RAM cache" names before it asks."""
    try:
        with open(f"{proc_root}/meminfo", "rb") as f:
            text = f.read()
    except OSError:
        return None
    vals: dict[bytes, int] = {}
    page_cache: int | None = None
    for line in text.split(b"\n"):
        key, _, rest = line.partition(b":")
        if key in (b"SwapTotal", b"SwapFree", b"SwapCached"):
            parts = rest.split()
            try:
                vals[key] = int(parts[0]) * 1024
            except (IndexError, ValueError):
                return None
        elif key == b"Cached":
            try:
                page_cache = int(rest.split()[0]) * 1024
            except (IndexError, ValueError):
                page_cache = None
    if b"SwapTotal" not in vals or b"SwapFree" not in vals:
        return None
    total, free = vals[b"SwapTotal"], vals[b"SwapFree"]
    return {"total": total, "free": free, "used": max(0, total - free), "cached": vals.get(b"SwapCached", 0),
            "page_cache": page_cache}


def parse_vmswap(data: bytes) -> int | None:
    """Bytes from a status file's ``VmSwap:`` line; None when there is none (kernel threads, zombies)."""
    i = data.find(b"\nVmSwap:")
    if i < 0:
        if not data.startswith(b"VmSwap:"):
            return None
        i = -1
    line = data[i + 1:].split(b"\n", 1)[0]
    parts = line.split()
    try:
        return int(parts[1]) * 1024
    except (IndexError, ValueError):
        return None


def _read_status(path: str) -> tuple[bytes, int]:
    fd = os.open(path, os.O_RDONLY)
    try:
        owner = os.fstat(fd).st_uid     # the euid, except root for a process that is not dumpable
        chunks, size = [], 0
        while size < STATUS_MAX:
            b = os.read(fd, 8192)
            if not b:
                break
            chunks.append(b)
            size += len(b)
        data = b"".join(chunks)
        uid = scan.status_euid(data)    # the Uid line names the euid in both cases
        return data, owner if uid is None else uid
    finally:
        os.close(fd)


def holders(proc_root: str = "/proc", limit: int = MAX_ROWS) -> tuple[list[Holder], int]:
    """The processes with ``VmSwap`` above zero, largest first, at most ``limit``; and how many status files
    could not be read for a reason other than the process being gone."""
    out: list[Holder] = []
    unreadable = 0
    try:
        names = os.listdir(proc_root)
    except OSError:
        return [], 0
    for name in names:
        if not name.isdigit():
            continue
        try:
            data, uid = _read_status(f"{proc_root}/{name}/status")
        except (FileNotFoundError, ProcessLookupError):
            continue                     # gone since the listing
        except OSError:
            unreadable += 1
            continue
        kb = parse_vmswap(data)
        if kb:
            out.append(Holder(pid=int(name), swap=kb, uid=uid))
    out.sort(key=lambda h: (h.swap, -h.pid), reverse=True)
    return out[:limit], unreadable


def recorded_ids(db: Path, boot_id: str, procs: list[tuple[int, float]]) -> dict[int, int]:
    """{pid: recorder process id} for the (pid, start time) pairs the recorder knows on this boot."""
    if not procs:
        return {}
    from . import history       # history imports the recorder, which imports this module
    conn = history.connect_ro(db)
    try:
        pids = sorted({p for p, _ in procs})
        rows = conn.execute(
            f"SELECT id, pid, start_time FROM procs WHERE boot_id = ? AND pid IN ({','.join('?' * len(pids))})",
            (boot_id, *pids)).fetchall()
    finally:
        conn.close()
    want = dict(procs)
    out: dict[int, int] = {}
    for row in rows:
        pid, start = row[1], row[2]
        if pid in want and abs(start - want[pid]) < START_EPS:
            out[pid] = row[0]
    return out


class SwapView:
    """The swap answer, cached ``ttl`` seconds. ``db_path``: the recorder's database, for the links."""

    def __init__(self, *, proc_root: str = "/proc", enricher: scan.Enricher | None = None,
                 db_path: Path | None = None, ttl: float = TTL) -> None:
        self.proc_root = proc_root
        self.enricher = enricher or scan.Enricher(proc_root=proc_root)
        self.db_path = db_path
        self.ttl = ttl
        self._lock = threading.Lock()
        self._cache: tuple[float, dict] | None = None
        self._boot: tuple[int, str] | None = None

    def _boot_facts(self) -> tuple[int, str]:
        if self._boot is None:
            self._boot = (scan.read_btime(self.proc_root), scan.read_boot_id(self.proc_root))
        return self._boot

    def get(self) -> dict:
        with self._lock:
            now = time.monotonic()
            if self._cache is not None and now - self._cache[0] < self.ttl:
                return self._cache[1]
            out = self._build()
            self._cache = (time.monotonic(), out)
            return out

    def _build(self) -> dict:
        t0 = time.perf_counter()
        mem = read_meminfo(self.proc_root)
        body = {"ts": round(time.time(), 3), "total": None, "used": None, "free": None, "cached": None,
                "page_cache": None, "procs": [], "unreadable": 0, "limit": MAX_ROWS, "scan_ms": None}
        if mem is None:
            return body
        body.update(mem)
        if mem["total"] == 0:            # no swap at all: nothing can hold any
            return body
        found, body["unreadable"] = holders(self.proc_root, MAX_ROWS)
        btime, boot_id = self._boot_facts()
        rows: list[tuple[Holder, scan.RawProc]] = []
        for h in found:
            p = self._stat(h)
            if p is not None:
                rows.append((h, p))
        self.enricher.prune({p.pid: p for _, p in rows})
        starts = [(p.pid, round(btime + p.start_ticks / scan.CLK_TCK, 2)) for _, p in rows]
        ids = self._ids(boot_id, starts)
        for (h, p), (_, start) in zip(rows, starts):
            inf = self.enricher.info(p)
            body["procs"].append({
                "pid": p.pid, "user": inf.user, "name": p.comm, "cmdline": inf.cmdline[:scan.LIVE_CMDLINE_MAX],
                "swap": h.swap, "rss": p.rss, "start_time": start, "container": inf.container,
                "proc_id": ids.get(p.pid),
            })
        body["scan_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return body

    def _stat(self, h: Holder) -> scan.RawProc | None:
        try:
            fd = os.open(f"{self.proc_root}/{h.pid}/stat", os.O_RDONLY)
        except OSError:
            return None                  # gone since its status was read
        try:
            data = os.read(fd, 4096)
        except OSError:
            return None
        finally:
            os.close(fd)
        return scan.parse_stat_full(h.pid, data, h.uid)

    def _ids(self, boot_id: str, starts: list[tuple[int, float]]) -> dict[int, int]:
        if self.db_path is None or not Path(self.db_path).is_file():
            return {}
        try:
            return recorded_ids(self.db_path, boot_id, starts)
        except sqlite3.Error as e:       # missing, locked or broken: the rows just have no link
            log.info("swap view: recorder lookup failed: %s", e)
            return {}
