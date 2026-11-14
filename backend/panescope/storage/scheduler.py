"""Storage scheduler (D41, D43, D47): one asyncio task, a FIFO queue, one scan at a time.

* Nightly at ``hour``:00 local all daily mounts are queued (an auto-detected list is
  re-detected first, P20), small first (fewest used inodes by ``statvfs``: that is
  what a scan's run time depends on; a nearly empty data disk goes before ``/``).
* On start, daily mounts whose last successful scan is older than 26 h are queued
  after ``startup_delay`` (10 min).
* Weekly mounts are queued Sundays at ``hour``:00; when a weekly scan comes up, the
  mount must be in ``/proc/self/mountinfo`` and ``timeout 10 stat -f`` + ``timeout 10
  ls`` must succeed, else the scan is recorded as ``skipped`` (absent / unreadable).
  A probe that does not exit is abandoned, never awaited.
* The scanner is ``nice -n 19 ionice -c 3 <python> -m panescope.storage.scan …`` in its own
  process group; its JSON lines are parsed for progress and the final summary.
  Cancel / timeout / shutdown: SIGTERM to the group, SIGKILL after ``kill_grace``.
* After a successful scan of the mount holding ``DockerRootDir``, ``docker system df
  -v`` is parsed and stored (D43); ``dir_sizes`` rows are written and housekeeping runs.

The loop sleeps until the next event (at most an hour, to follow wall-clock jumps).
"""
from __future__ import annotations

import asyncio
import collections
import datetime
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..aio import wait_event
from . import scan as scan_mod
from .store import Store, dir_size_rows

log = logging.getLogger("panescope.storage.scheduler")

STARTUP_DELAY = 600.0
CATCHUP_AGE = 26 * 3600
SCAN_TIMEOUT = 3 * 3600.0
KILL_GRACE = 5.0
PROBE_TIMEOUT = 15.0          # the commands themselves use `timeout 10`
PROBE_CMDS = (("timeout", "10", "stat", "-f"), ("timeout", "10", "ls"))
DOCKER_TIMEOUT = 120.0
DOCKER_ROOT_RETRY = 3600.0
STATVFS_TTL = 10.0
STATVFS_WAIT = 2.0
MAX_SLEEP = 3600.0
STDERR_TAIL = 2000


class AlreadyQueued(Exception):
    pass


class NothingToCancel(Exception):
    pass


# --- time helpers -----------------------------------------------------------------------

def next_daily(now: float, hour: int) -> float:
    """The next local ``hour``:00 strictly after ``now``."""
    d = datetime.datetime.fromtimestamp(now)
    t = d.replace(hour=hour, minute=0, second=0, microsecond=0)
    if t.timestamp() <= now:
        t = (t + datetime.timedelta(days=1)).replace(hour=hour)
    return t.timestamp()


def next_weekly(now: float, hour: int) -> float:
    """The next Sunday ``hour``:00 local strictly after ``now``."""
    t = next_daily(now, hour)
    while datetime.datetime.fromtimestamp(t).weekday() != 6:
        t = next_daily(t, hour)
    return t


# --- docker (D43) -----------------------------------------------------------------------

_SIZE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kKMGTPE]?i?B)\s*$")
_UNITS = {"B": 1, "KB": 10 ** 3, "MB": 10 ** 6, "GB": 10 ** 9, "TB": 10 ** 12, "PB": 10 ** 15, "EB": 10 ** 18,
          "KIB": 1 << 10, "MIB": 1 << 20, "GIB": 1 << 30, "TIB": 1 << 40, "PIB": 1 << 50, "EIB": 1 << 60}


def parse_size(s: Any) -> int:
    """Docker's human sizes ("469GB", "250kB", "0B", "9.695MB") → bytes (decimal units)."""
    if not isinstance(s, str):
        return 0
    m = _SIZE.match(s)
    if not m:
        return 0
    return int(round(float(m.group(1)) * _UNITS[m.group(2).upper()]))


def parse_docker_df(text: str, root: str | None) -> dict:
    """``docker system df -v --format '{{json .}}'`` → the D43 record stored in ``scans.docker``.

    ``images.shared_total`` counts each distinct ``SharedSize`` value once: images built
    on the same base report the same shared size, and summing it per image would count
    the shared layers many times (docker's own summary over-reports images the same way).
    """
    d = json.loads(text) if text.strip() else {}
    containers = [{"name": c.get("Names") or c.get("ID", "?")[:12], "image": c.get("Image") or "",
                   "size": parse_size(c.get("Size"))} for c in d.get("Containers") or []]
    containers.sort(key=lambda c: c["size"], reverse=True)
    imgs = d.get("Images") or []
    shared = {i.get("SharedSize") for i in imgs if parse_size(i.get("SharedSize")) > 0}
    images = {"count": len(imgs),
              "unique_total": sum(parse_size(i.get("UniqueSize")) for i in imgs),
              "shared_total": sum(parse_size(s) for s in shared),
              "total_reported": sum(parse_size(i.get("Size")) for i in imgs)}
    bc = d.get("BuildCache") or []

    def busy(b: dict) -> bool:
        return str(b.get("InUse")).lower() == "true" or str(b.get("Shared")).lower() == "true"

    build_cache = {"total": sum(parse_size(b.get("Size")) for b in bc),
                   "reclaimable": sum(parse_size(b.get("Size")) for b in bc if not busy(b))}
    volumes = sum(parse_size(v.get("Size")) for v in d.get("Volumes") or [])
    total = sum(c["size"] for c in containers) + images["unique_total"] + images["shared_total"] + build_cache["total"]
    out = {"root": root, "containers": containers, "images": images, "build_cache": build_cache, "total": total}
    if volumes:
        out["volumes"] = volumes
    return out


def holding_mount(path: str | None, mounts: list[str]) -> str | None:
    """The configured mount with the longest prefix of ``path``."""
    if not path:
        return None
    best = None
    for m in mounts:
        if m == "/" or path == m or path.startswith(m + "/"):
            if best is None or len(m) > len(best):
                best = m
    return best


async def run_cmd(argv: list[str], timeout: float) -> tuple[int | None, str, str]:
    """Run a short command; on timeout kill it and do not wait for it (abandon)."""
    try:
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, start_new_session=True)
    except OSError as e:
        return None, "", str(e)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        return None, "", "timeout"
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def default_docker_root() -> str | None:
    rc, out, _ = await run_cmd(["docker", "info", "--format", "{{.DockerRootDir}}"], 30)
    root = out.strip()
    return root if rc == 0 and root.startswith("/") else None


async def default_docker_df() -> str | None:
    rc, out, err = await run_cmd(["docker", "system", "df", "-v", "--format", "{{json .}}"], DOCKER_TIMEOUT)
    if rc != 0:
        log.warning("docker system df failed: rc=%s %s", rc, err.strip()[:200])
        return None
    return out


# --- mounts / statvfs ---------------------------------------------------------------------

def mount_present(mount: str, mountinfo: str = "/proc/self/mountinfo") -> bool:
    return mount == "/" or mount in scan_mod.mount_points(mountinfo)


async def default_probe(mount: str) -> tuple[bool, str | None]:
    """D41 weekly probe. ``(ok, reason)``; reason ``absent`` or ``unreadable``."""
    present = await asyncio.get_running_loop().run_in_executor(None, mount_present, mount)
    if not present:
        return False, "absent"
    for argv in PROBE_CMDS:
        rc, _, _ = await run_cmd([*argv, mount], PROBE_TIMEOUT)
        if rc != 0:
            return False, "unreadable"
    return True, None


class StatvfsCache:
    """``statvfs`` with a 10 s cache. Each call runs in its own daemon thread joined for
    at most ``wait`` seconds, so a hung mount costs one stuck thread, never a stuck
    executor; while that thread is stuck, the path answers None without a new thread."""

    def __init__(self, ttl: float = STATVFS_TTL, wait: float = STATVFS_WAIT,
                 clock: Callable[[], float] = time.monotonic, statvfs: Callable = os.statvfs) -> None:
        self.ttl, self.wait, self.clock, self._statvfs = ttl, wait, clock, statvfs
        self._cache: dict[str, tuple[float, dict | None]] = {}
        self._stuck: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def get(self, path: str, *, fresh: bool = False) -> dict | None:
        now = self.clock()
        with self._lock:
            c = self._cache.get(path)
            if c and not fresh and now - c[0] < self.ttl:
                return c[1]
            t = self._stuck.get(path)
            if t is not None:
                if t.is_alive():
                    return None
                del self._stuck[path]
        box: list[Any] = []

        def work() -> None:
            try:
                box.append(self._statvfs(path))
            except OSError as e:
                box.append(e)

        th = threading.Thread(target=work, name="panescope-statvfs", daemon=True)
        th.start()
        th.join(self.wait)
        if th.is_alive():
            with self._lock:
                self._stuck[path] = th
            log.warning("statvfs(%s) did not return in %.0f s", path, self.wait)
            return None
        v = box[0] if box else None
        res = None
        if v is not None and not isinstance(v, OSError):
            res = {"total": v.f_blocks * v.f_frsize, "used": (v.f_blocks - v.f_bfree) * v.f_frsize,
                   "free": v.f_bavail * v.f_frsize, "inodes_used": max(0, v.f_files - v.f_ffree)}
        with self._lock:
            self._cache[path] = (now, res)
        return res


def df_public(d: dict | None) -> dict | None:
    return None if d is None else {"total": d["total"], "used": d["used"], "free": d["free"]}


# --- scheduler ----------------------------------------------------------------------------

def default_scanner_argv(mount: str, out: str, scan_id: int) -> list[str]:
    # scan.py is stdlib-only and run by file, so it needs neither an installed package nor a cwd
    # inside the source tree (P31). -I: no script dir, user site or PYTHON* env on sys.path.
    return ["nice", "-n", "19", "ionice", "-c", "3", sys.executable, "-I", os.path.abspath(scan_mod.__file__),
            "--mount", mount, "--out", out, "--scan-id", str(scan_id)]


@dataclass
class Job:
    mount: str
    by: str
    cancelled: bool = False


@dataclass
class Running:
    mount: str
    by: str
    scan_id: int
    started: int
    proc: asyncio.subprocess.Process | None = None
    progress: dict = field(default_factory=lambda: {"dirs": 0, "files": 0, "bytes": 0, "path": ""})
    cancelled: bool = False
    timed_out: bool = False
    stopping: bool = False


class Scheduler:
    def __init__(self, store: Store, *, mounts: list[str], weekly: list[str], hour: int = 4,
                 clock: Callable[[], float] = time.time,
                 scanner_argv: Callable[[str, str, int], list[str]] = default_scanner_argv,
                 probe: Callable[[str], Awaitable[tuple[bool, str | None]]] = default_probe,
                 present: Callable[[str], bool] = mount_present,
                 docker_root: Callable[[], Awaitable[str | None]] = default_docker_root,
                 docker_df: Callable[[], Awaitable[str | None]] = default_docker_df,
                 statvfs: StatvfsCache | None = None, startup_delay: float = STARTUP_DELAY,
                 catchup_age: float = CATCHUP_AGE, timeout: float = SCAN_TIMEOUT,
                 kill_grace: float = KILL_GRACE, cwd: Path | None = None,
                 redetect: Callable[[], list[str]] | None = None) -> None:
        self.store = store
        self.redetect = redetect  # P20: re-run mount auto-detection before each nightly run
        self.mounts = list(mounts)
        self.weekly = list(weekly)
        self.hour = hour
        self.clock = clock
        self.scanner_argv = scanner_argv
        self.probe = probe
        self.present = present
        self._docker_root_fn = docker_root
        self._docker_df_fn = docker_df
        self.statvfs = statvfs or StatvfsCache()
        self.startup_delay = startup_delay
        self.catchup_age = catchup_age
        self.timeout = timeout
        self.kill_grace = kill_grace
        self.cwd = cwd   # None: inherit the process cwd (P31: never derived from the source tree)
        self.queue: collections.deque[Job] = collections.deque()
        self.current: Running | None = None
        self.preparing: Job | None = None      # popped from the queue, probe / spawn in progress
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self._job_task: asyncio.Task | None = None
        self._docker_root: str | None = None
        self._docker_root_at = -1e18
        now = clock()
        self.next_nightly = next_daily(now, hour)
        self.next_weekly = next_weekly(now, hour)
        self.catchup_at: float | None = None

    # -- public API --
    @property
    def all_mounts(self) -> list[str]:
        return self.mounts + [m for m in self.weekly if m not in self.mounts]

    def busy(self, mount: str) -> bool:
        return ((self.current is not None and self.current.mount == mount)
                or (self.preparing is not None and self.preparing.mount == mount)
                or any(j.mount == mount for j in self.queue))

    def enqueue(self, mount: str, by: str) -> int:
        """Queue one mount; returns its 1-based position (1 = next). AlreadyQueued if busy."""
        if mount not in self.all_mounts:
            raise KeyError(mount)
        if self.busy(mount):
            raise AlreadyQueued(mount)
        self.queue.append(Job(mount, by))
        self._poke()
        return len(self.queue)

    def cancel(self, mount: str) -> None:
        for j in list(self.queue):
            if j.mount == mount:
                self.queue.remove(j)
                return
        prep = self.preparing
        if prep is not None and prep.mount == mount and not prep.cancelled:
            prep.cancelled = True
            return
        cur = self.current
        if cur is not None and cur.mount == mount and not cur.cancelled:
            cur.cancelled = True
            if cur.proc is not None:
                asyncio.get_running_loop().create_task(self._kill(cur.proc))
            return
        raise NothingToCancel(mount)

    def state(self, mount: str) -> dict:
        cur = self.current
        if cur is not None and cur.mount == mount:
            p = cur.progress
            return {"state": "running", "started": cur.started, "dirs": p["dirs"], "files": p["files"],
                    "bytes": p["bytes"], "path": p["path"], "by": cur.by}
        prep = self.preparing
        if prep is not None and prep.mount == mount:
            return {"state": "queued", "position": 0, "by": prep.by}
        for i, j in enumerate(self.queue):
            if j.mount == mount:
                return {"state": "queued", "position": i + 1, "by": j.by}
        return {"state": "idle"}

    def queue_list(self) -> list[str]:
        return [j.mount for j in self.queue]

    # -- lifecycle --
    async def start(self) -> None:
        self._wake = asyncio.Event()
        loop = asyncio.get_running_loop()
        now = self.clock()
        self.next_nightly = next_daily(now, self.hour)
        self.next_weekly = next_weekly(now, self.hour)
        stale = await loop.run_in_executor(None, self._stale_mounts, now)
        self.catchup_at = now + self.startup_delay if stale else None
        self._task = loop.create_task(self._loop(), name="panescope-storage-scheduler")
        log.info("storage scheduler: mounts %s, weekly %s, nightly at %02d:00, catch-up %s", self.mounts,
                 self.weekly, self.hour, f"in {self.startup_delay:.0f} s for {stale}" if stale else "none")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        cur = self.current
        if cur is not None:
            cur.stopping = True
            if cur.proc is not None:
                await self._kill(cur.proc)
        if self.preparing is not None:
            self.preparing.cancelled = True
        if self._job_task is not None:
            try:
                await asyncio.wait_for(self._job_task, self.kill_grace + 10)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                pass
            self._job_task = None

    def _poke(self) -> None:
        if self._wake is not None:
            self._wake.set()

    def _stale_mounts(self, now: float) -> list[str]:
        _, ok = self.store.last_by_mount()
        out = []
        for m in self.mounts:
            r = ok.get(m)
            if r is None or (r["finished"] or r["started"]) < now - self.catchup_age:
                out.append(m)
        return out

    def _small_first(self, mounts: list[str]) -> list[str]:
        def key(m: str) -> tuple[int, int]:
            d = self.statvfs.get(m) if self.present(m) else None
            return (0, d["inodes_used"]) if d else (1, 0)
        return sorted(mounts, key=key)

    async def tick(self, now: float) -> list[str]:
        """Queue whatever is due at ``now``; returns the mounts queued."""
        loop = asyncio.get_running_loop()
        due: list[tuple[str, str]] = []
        if self.catchup_at is not None and now >= self.catchup_at:
            self.catchup_at = None
            stale = await loop.run_in_executor(None, self._stale_mounts, now)
            due += [(m, "startup") for m in await loop.run_in_executor(None, self._small_first, stale)]
        if now >= self.next_nightly:
            self.next_nightly = next_daily(now, self.hour)
            if self.redetect is not None:
                try:
                    found = await loop.run_in_executor(None, self.redetect)
                except Exception:
                    log.exception("storage: mount re-detection failed; keeping %s", self.mounts)
                else:
                    if found != self.mounts:
                        log.info("storage: mounts now %s (were %s)", found, self.mounts)
                        self.mounts = found
            due += [(m, "schedule") for m in await loop.run_in_executor(None, self._small_first, self.mounts)]
        if now >= self.next_weekly:
            self.next_weekly = next_weekly(now, self.hour)
            due += [(m, "schedule") for m in self.weekly]
        queued = []
        for m, by in due:
            if not self.busy(m):
                self.queue.append(Job(m, by))
                queued.append(m)
        return queued

    def next_event(self) -> float:
        ts = [self.next_nightly, self.next_weekly]
        if self.catchup_at is not None:
            ts.append(self.catchup_at)
        return min(ts)

    async def _loop(self) -> None:
        assert self._wake is not None
        while True:
            try:
                now = self.clock()
                await self.tick(now)
                if self.queue and self.current is None and self.preparing is None and (self._job_task is None or self._job_task.done()):
                    job = self.preparing = self.queue.popleft()
                    self._job_task = asyncio.get_running_loop().create_task(self._run_job(job))
                wait = min(MAX_SLEEP, max(0.0, self.next_event() - self.clock()))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("storage scheduler loop")
                wait = 60.0
            self._wake.clear()
            await wait_event(self._wake, wait)

    # -- one scan --
    async def _exec(self, fn, *args, **kw):
        return await asyncio.get_running_loop().run_in_executor(None, partial(fn, *args, **kw))

    async def _run_job(self, job: Job) -> None:
        try:
            await self._run_job_inner(job)
        except Exception:
            log.exception("storage scan of %s crashed", job.mount)
            cur = self.current
            if cur is not None:
                try:
                    await self._exec(self.store.update_scan, cur.scan_id, status="failed",
                                     reason="internal error", finished=int(self.clock()))
                except Exception:
                    log.exception("cannot record the failure")
        finally:
            self.current = None
            self.preparing = None
            self._poke()

    async def _run_job_inner(self, job: Job) -> None:
        now = int(self.clock())
        if job.mount in self.weekly:
            ok, reason = await self.probe(job.mount)
        else:
            present = await self._exec(self.present, job.mount)
            ok, reason = (True, None) if present else (False, "absent")
        if job.cancelled:
            return
        if not ok:
            await self._exec(self.store.insert_scan, job.mount, job.by, status="skipped", started=now,
                             finished=now, reason=reason)
            log.info("storage scan of %s skipped: %s", job.mount, reason)
            return
        scan_id = await self._exec(self.store.insert_scan, job.mount, job.by, status="running", started=now)
        cur = self.current = Running(job.mount, job.by, scan_id, now, cancelled=job.cancelled)
        self.preparing = None
        rel = self.store.tree_rel(job.mount, scan_id)
        out = str(self.store.tree_abs(rel))
        await self._exec(os.makedirs, os.path.dirname(out), exist_ok=True)
        t0 = time.monotonic()
        log.info("storage scan %d of %s started (by %s)", scan_id, job.mount, job.by)
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.scanner_argv(job.mount, out, scan_id), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
                cwd=None if self.cwd is None else str(self.cwd), limit=1 << 20)
        except OSError as e:
            await self._exec(self.store.update_scan, scan_id, status="failed", reason=f"spawn: {e}"[:300],
                             finished=int(self.clock()))
            return
        cur.proc = proc
        if cur.cancelled or cur.stopping:     # cancelled while spawning
            await self._kill(proc)
        done: dict | None = None
        error: str | None = None
        tail = bytearray()

        async def stderr() -> None:
            assert proc.stderr is not None
            while chunk := await proc.stderr.read(4096):
                tail.extend(chunk)
                del tail[:-STDERR_TAIL]

        async def stdout() -> None:
            nonlocal done, error
            assert proc.stdout is not None
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:       # over the limit: skip it
                    continue
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                t = msg.get("t") if isinstance(msg, dict) else None
                if t == "progress":
                    cur.progress = {"dirs": int(msg.get("dirs", 0)), "files": int(msg.get("files", 0)),
                                    "bytes": int(msg.get("bytes", 0)), "path": str(msg.get("path", ""))[:4096]}
                elif t == "done":
                    done = msg
                elif t == "error":
                    error = str(msg.get("error", "error"))[:300]
            await proc.wait()

        err_task = asyncio.get_running_loop().create_task(stderr())
        try:
            await asyncio.wait_for(stdout(), self.timeout)
        except asyncio.TimeoutError:
            cur.timed_out = True
            await self._kill(proc)
        try:
            await asyncio.wait_for(err_task, 5)
        except (asyncio.TimeoutError, Exception):
            err_task.cancel()
        rc = proc.returncode
        wall = time.monotonic() - t0
        finished = int(self.clock())
        if cur.cancelled or cur.stopping or cur.timed_out or rc != 0 or done is None:
            if cur.cancelled:
                status, reason = "cancelled", None
            elif cur.stopping:
                status, reason = "failed", "backend stopped"
            elif cur.timed_out:
                status, reason = "failed", f"timeout after {self.timeout:.0f} s"
            else:
                status = "failed"
                lines = bytes(tail).decode(errors="replace").strip().splitlines()
                last = lines[-1] if lines else ""
                reason = (error or (f"exit {rc}: {last}" if rc else (last or "no summary from the scanner")))[:300]
            await self._exec(self._discard, out)
            await self._exec(self.store.update_scan, scan_id, status=status, reason=reason, finished=finished,
                             wall_s=round(wall, 3))
            log.info("storage scan %d of %s %s%s", scan_id, job.mount, status, f": {reason}" if reason else "")
            return
        await self._finish_ok(cur, rel, done, wall, finished)

    @staticmethod
    def _discard(out: str) -> None:
        for p in (out, out + ".tmp"):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass

    async def _finish_ok(self, cur: Running, rel: str, done: dict, wall: float, finished: int) -> None:
        mount = cur.mount
        df = await self._exec(self.statvfs.get, mount, fresh=True)
        row = {"id": cur.scan_id, "tree_file": rel}
        try:
            tree = await self._exec(self.store.load_tree, row)
            rows = await self._exec(dir_size_rows, tree["root"], mount)
            await self._exec(self.store.insert_dir_sizes, cur.scan_id, rows)
        except (OSError, ValueError, KeyError) as e:
            await self._exec(self.store.update_scan, cur.scan_id, status="failed", reason=f"tree: {e}"[:300],
                             finished=finished)
            return
        docker = None
        if holding_mount(await self.docker_root(), self.mounts) == mount:
            raw = await self._docker_df_fn()
            if raw:
                try:
                    docker = await self._exec(parse_docker_df, raw, self._docker_root)
                except ValueError as e:
                    log.warning("docker system df: bad JSON: %s", e)
        scanned = int(done.get("scanned", 0))
        docker_total = docker["total"] if docker else None
        unaccounted = None
        if df is not None:
            unaccounted = max(0, df["used"] - scanned - (docker_total or 0))
        await self._exec(
            self.store.update_scan, cur.scan_id, status="ok", finished=int(self.clock()),
            wall_s=float(done.get("wall_s") or round(wall, 3)), cpu_s=done.get("cpu_s"), scanned=scanned,
            files=done.get("files"), dirs=done.get("dirs"), denied=done.get("denied"),
            df_used=df["used"] if df else None, df_total=df["total"] if df else None,
            docker=json.dumps(docker, separators=(",", ":")) if docker else None, docker_total=docker_total,
            unaccounted=unaccounted, tree_file=rel)
        log.info("storage scan %d of %s ok: %d bytes, %s files, %.1f s wall, %s s CPU, %s KiB RSS, %s nodes",
                 cur.scan_id, mount, scanned, done.get("files"), wall, done.get("cpu_s"), done.get("maxrss_kb"),
                 done.get("nodes"))
        try:
            await self._exec(self.store.housekeeping)
        except Exception:
            log.exception("storage housekeeping failed")

    async def docker_root(self) -> str | None:
        if self._docker_root is None and time.monotonic() - self._docker_root_at > DOCKER_ROOT_RETRY:
            self._docker_root_at = time.monotonic()
            try:
                self._docker_root = await self._docker_root_fn()
            except Exception:
                log.exception("docker info failed")
        return self._docker_root

    async def _kill(self, proc: asyncio.subprocess.Process) -> None:
        """SIGTERM to the scanner's process group, SIGKILL after ``kill_grace``."""
        if proc.returncode is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        try:
            await asyncio.wait_for(proc.wait(), self.kill_grace)
        except asyncio.TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
