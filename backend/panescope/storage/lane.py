"""The lane of drives marked as slow (``[storage] slow``): partial scans, one drive at a time.

A second asyncio task beside the ordinary scheduler, with its own state; neither waits for the other.
Every call that touches a marked drive runs in a short-lived process of its own (a part of
``scan.py --part``, or a probe ``timeout 10 stat -f``), in its own process group and, when the backend
runs as a systemd service with a user manager, in a transient scope outside the service's control
group (``systemd-run --user --scope``), so a process stuck on the drive neither delays a stop of the
service nor fails it. Without a user manager they stay in the service: a stop then waits for a stuck
one until systemd's stop timeout.

* A round (``Store.start_round``) is read in parts with ``PART_PAUSE`` between them. A part that prints
  nothing for ``PATIENCE`` seconds (counted from its start, then from its last line) is killed with its
  group; the folder it was reading is given up (``gave_up``, never the drive's own root) and the drive
  does not answer from then on. A probe every ``PROBE_PERIOD`` decides when it answers again; then the
  round goes on. ``HUNG_IN_A_ROW`` parts in a row that hang end the round as "does not answer".
* A finished round is joined (``scan.py --join``, the database only) into an ordinary scan row and tree
  file; the next round is due ``ROUND_INTERVAL`` later. A drive that changed under its round
  (``mount_changed``) loses the round and starts a new one once it answers.
* A process still alive after SIGKILL is not waited for: its pid and start time go to ``drive_state``
  and nothing new starts on that drive while it (or its group) lives, also after a restart.
* While idle, a probe every ``SIZES_EVERY`` keeps the drive's sizes and "last answered" fresh. The
  mounts route reads only what the lane stored (never ``statvfs`` on a marked drive).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Callable

from ..aio import wait_event
from . import scan as scan_mod
from .scheduler import AlreadyQueued, NothingToCancel, group_alive, mount_present, proc_start
from .store import Store, dir_size_rows

log = logging.getLogger("panescope.storage.lane")

PART_PAUSE = 10.0          # between two parts of a round
ROUND_INTERVAL = 24 * 3600.0   # from the end of a round to the next one (daily, as ordinary drives)
PATIENCE = 60.0            # a part silent this long is given up (a part waits up to 30 s on the database)
PROBE_PERIOD = 60.0        # a probe this often while the drive does not answer or is not mounted
SIZES_EVERY = 600.0        # a probe this often while the drive is idle (sizes, "last answered")
HUNG_IN_A_ROW = 3          # parts in a row that hang end the round
LANE_STARTUP = 600.0       # a drive never scanned, or overdue, starts its round this long after start
KILL_GRACE = 2.0           # SIGTERM, then SIGKILL after this; then this long again before it is left
JOIN_TIMEOUT = 900.0
ERROR_PAUSE = 300.0        # after a part that failed for another reason than a hang
PROBE_TIMEOUT = 15.0       # the probe itself uses `timeout 10`
PROBE_ARGV = ("timeout", "10", "stat", "-f", "-c", "%b %f %a %S %c %d")
SCOPE_ARGV = ("systemd-run", "--user", "--scope", "--quiet", "--collect",
              "--description=panescope slow-drive reader", "--")
STDERR_TAIL = 2000


def does_not_answer(n: int) -> str:
    return f"does not answer: {n} folders in a row hung"


def gave_up_reason(n: int) -> str | None:
    return None if not n else f"gave up on {n} folder{'s' if n != 1 else ''}"


def lane_sizes_max_age(lane: "SlowLane") -> float:
    """An idle drive's sizes are re-measured every ``sizes_every``, each probe taking up to ``probe_timeout``:
    two intervals and a probe let one late probe pass. Older sizes were not re-measured (a round longer than
    that, or a lane that stopped probing) and are no longer current."""
    return 2 * lane.sizes_every + lane.probe_timeout


def default_scope() -> tuple[str, ...]:
    """The prefix that puts a part or a probe in a scope of its own: only when the backend lives in a
    systemd service and a user manager answers to ``systemd-run --user``; else nothing (it stays in the
    service)."""
    from ..tmux.cli import in_service_unit
    if not in_service_unit() or shutil.which("systemd-run") is None:
        return ()
    rt = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    if not (os.path.exists(os.path.join(rt, "systemd", "private")) or os.path.exists(os.path.join(rt, "bus"))):
        return ()
    return SCOPE_ARGV


def default_part_argv(mount: str, db: str) -> list[str]:
    return ["nice", "-n", "19", "ionice", "-c", "3", sys.executable, "-I", os.path.abspath(scan_mod.__file__),
            "--part", "--db", db, "--mount", mount]


def default_join_argv(mount: str, db: str, out: str, scan_id: int) -> list[str]:
    return [sys.executable, "-I", os.path.abspath(scan_mod.__file__), "--join", "--db", db, "--mount", mount,
            "--out", out, "--scan-id", str(scan_id)]


def default_probe_argv(mount: str) -> list[str]:
    return [*PROBE_ARGV, mount]


def parse_sizes(text: str) -> dict | None:
    """``stat -f -c '%b %f %a %S %c %d'`` → the mounts route's sizes."""
    try:
        b, f, a, s, c, d = (int(x) for x in text.split()[:6])
    except ValueError:
        return None
    return {"total": b * s, "used": (b - f) * s, "free": a * s, "inodes_used": max(0, c - d)}


@dataclass
class Drive:
    mount: str
    phase: str = "idle"          # idle | round (holds the lane) | waiting (a round, wants the lane) | away
    away: str | None = None      # silent | absent (phase away)
    round: dict | None = None    # Store.round_info while a round exists
    next_round: float = 0.0
    next_at: float = 0.0         # the next part (round), probe (away), size probe (idle)
    retry_at: float = 0.0        # a round's start waits until then (a process left on the drive)
    by: str = "schedule"
    requested: bool = False
    hung_row: int = 0
    answered: int | None = None
    silent_since: int | None = None
    sizes: dict | None = None
    sizes_at: int | None = None
    outcome: str | None = None
    outcome_at: int | None = None
    stuck: bool = False
    cancel: bool = False
    running: str | None = None   # part | probe | join while a process runs
    progress: dict = field(default_factory=dict)


@dataclass
class Watched:
    rc: int | None
    lines: list[dict]
    silent: bool = False
    ended: bool = False          # killed on cancel or stop
    left: bool = False           # still alive after SIGKILL
    tail: str = ""


class SlowLane:
    def __init__(self, store: Store, mounts: list[str], *, clock: Callable[[], float] = time.time,
                 part_argv: Callable[[str, str], list[str]] = default_part_argv,
                 join_argv: Callable[[str, str, str, int], list[str]] = default_join_argv,
                 probe_argv: Callable[[str], list[str]] = default_probe_argv,
                 present: Callable[[str], bool] = mount_present,
                 scope: Callable[[], tuple[str, ...]] = default_scope,
                 pause: float = PART_PAUSE, interval: float = ROUND_INTERVAL, patience: float = PATIENCE,
                 probe_period: float = PROBE_PERIOD, sizes_every: float = SIZES_EVERY,
                 hung_in_a_row: int = HUNG_IN_A_ROW, startup: float = LANE_STARTUP,
                 kill_grace: float = KILL_GRACE, join_timeout: float = JOIN_TIMEOUT,
                 error_pause: float = ERROR_PAUSE, probe_timeout: float = PROBE_TIMEOUT,
                 killpg: Callable[[int, int], None] = os.killpg) -> None:
        self.store, self.mounts, self.clock = store, list(mounts), clock
        self.part_argv, self.join_argv, self.probe_argv, self.present = part_argv, join_argv, probe_argv, present
        self._scope_fn, self.scope = scope, None
        self.pause, self.interval, self.patience = pause, interval, patience
        self.probe_period, self.sizes_every, self.hung_in_a_row = probe_period, sizes_every, hung_in_a_row
        self.startup, self.kill_grace, self.join_timeout = startup, kill_grace, join_timeout
        self.error_pause, self.probe_timeout, self._killpg = error_pause, probe_timeout, killpg
        self.drives = {m: Drive(m) for m in self.mounts}
        self._proc: asyncio.subprocess.Process | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task | None = None
        self.loaded = False

    # -- the stored state --
    async def _x(self, fn, *a, **kw):
        return await asyncio.get_running_loop().run_in_executor(None, partial(fn, *a, **kw))

    def load(self) -> None:
        """Read every marked drive's state back from the database (blocking; at start)."""
        now = self.clock()
        rows = self.store.lane_rows()
        states = self.store.drive_states()
        _, ok = self.store.last_by_mount()
        for m, d in self.drives.items():
            r, s = rows.get(m) or {}, states.get(m) or {}
            d.round = self.store.round_info(m)
            last = ok.get(m)
            if d.round is not None and d.round["done"] and last is not None and last["started"] == d.round["started"]:
                self.store.drop_round(m)     # joined already; the backend stopped before the round was dropped
                d.round = None
            d.by = r.get("by") or "schedule"
            d.requested = bool(r.get("requested"))
            d.hung_row = int(r.get("hung_row") or 0)
            d.outcome, d.outcome_at = r.get("outcome"), r.get("outcome_at")
            d.sizes = json.loads(r["sizes"]) if r.get("sizes") else None
            d.sizes_at = r.get("sizes_at")
            d.answered, d.silent_since = s.get("answered"), s.get("silent_since")
            d.stuck = s.get("scanner_pid") is not None
            if r.get("next_round") is not None:
                d.next_round = float(r["next_round"])
            elif last is not None:
                d.next_round = (last["finished"] or last["started"]) + self.interval
            else:
                d.next_round = now + self.startup
            if d.round is not None:
                d.phase, d.next_at = "waiting", now + self.pause
            else:
                d.phase, d.next_at = "idle", now
            if d.silent_since is not None:
                d.phase, d.away, d.next_at = "away", "silent", now
        self.loaded = True

    def _save(self, d: Drive) -> None:
        self.store.set_lane(d.mount, next_round=int(d.next_round), by=d.by, requested=int(d.requested),
                            hung_row=d.hung_row, outcome=d.outcome, outcome_at=d.outcome_at,
                            sizes=json.dumps(d.sizes) if d.sizes else None, sizes_at=d.sizes_at)

    def _note(self, d: Drive, outcome: str) -> None:
        d.outcome, d.outcome_at = outcome, int(self.clock())
        log.info("slow drive %s: %s", d.mount, outcome)

    # -- public API (routes) --
    def holder(self) -> Drive | None:
        return next((d for d in self.drives.values() if d.phase == "round"), None)

    def enqueue(self, mount: str, by: str) -> int:
        d = self.drives[mount]
        if d.round is not None or d.requested:
            raise AlreadyQueued(mount)
        d.requested, d.by, d.next_round = True, by, self.clock()
        self._poke()
        return 1 + sum(1 for o in self.drives.values() if o is not d and (o.round is not None or o.requested))

    def cancel(self, mount: str) -> None:
        d = self.drives[mount]
        if d.round is None and d.requested and d.running is None:
            d.requested, d.by = False, "schedule"
            d.next_round = self.clock() + self.interval
        elif d.round is not None or d.requested:
            d.cancel = True        # the lane's task ends the process and the round
        else:
            raise NothingToCancel(mount)
        self._poke()

    def state(self, mount: str) -> dict:
        """The ordinary ``scan`` shape: a round in progress is ``running`` (between parts too)."""
        d = self.drives[mount]
        if d.round is not None:
            r, p = d.round, d.progress
            return {"state": "running", "started": r["started"], "dirs": r["read"] + int(p.get("folders", 0)),
                    "files": int(p.get("entries", 0)), "bytes": 0, "path": p.get("path") or r.get("reading") or "",
                    "by": d.by}
        if d.requested:
            pos = sum(1 for o in self.drives.values() if o is not d and o.round is not None)
            return {"state": "queued", "position": pos, "by": d.by}
        return {"state": "idle"}

    def info(self, mount: str) -> dict:
        """What the mounts route says about a marked drive: stored values only."""
        d = self.drives[mount]
        r = d.round
        if d.running == "part":
            what = "reading"
        elif d.running == "join":
            what = "joining"
        elif d.phase == "away":
            what = "not mounted" if d.away == "absent" else "not answering"
        elif d.phase == "round":
            what = "pausing"
        elif d.phase == "waiting":
            what = "waiting"
        else:
            what = "idle"
        return {"state": what, "answered": d.answered, "silent_since": d.silent_since, "sizes_at": d.sizes_at,
                "next_round": None if r is not None else int(d.next_round),
                "next_at": int(d.next_at) if d.phase != "idle" else None, "hung_in_row": d.hung_row,
                "stuck": d.stuck, "outcome": d.outcome, "outcome_at": d.outcome_at,
                "round": None if r is None else {k: r[k] for k in ("started", "level", "read", "left", "gave_up",
                                                                  "parts")}}

    # -- lifecycle --
    async def start(self) -> None:
        if not self.loaded:
            await self._x(self.load)
        self.scope = self._scope_fn()
        self._wake = asyncio.Event()
        self._task = asyncio.get_running_loop().create_task(self._loop(), name="panescope-slow-lane")
        log.info("slow-drive lane: %s%s", self.mounts, " (parts in their own scope)" if self.scope else "")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def _poke(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def _loop(self) -> None:
        assert self._wake is not None
        while True:
            try:
                for d in self.drives.values():
                    if d.cancel:
                        await self._do_cancel(d)
                act, wait = self._due(self.clock())
                if act is not None:
                    await act
                    continue
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("slow-drive lane")
                wait = 60.0
            self._wake.clear()
            await wait_event(self._wake, max(0.0, min(wait, 3600.0)))

    def _due(self, now: float):
        """The next action that is due (a coroutine) and how long to sleep when none is."""
        ds = list(self.drives.values())
        holder = self.holder()
        if holder is None:
            holder = next((d for d in ds if d.phase == "waiting"), None)
            if holder is not None:
                holder.phase = "round"
        times = []
        if holder is not None:
            if holder.next_at <= now:
                return self._part(holder), 0
            times.append(holder.next_at)
        for d in ds:
            if d.phase == "away":
                if d.next_at <= now:
                    return self._probe(d), 0
                times.append(d.next_at)
        if holder is None:
            for d in sorted((d for d in ds if d.phase == "idle"), key=lambda d: (not d.requested, d.next_round)):
                due = max(now if d.requested else d.next_round, d.retry_at)
                if due <= now:
                    return self._begin(d), 0
                times.append(due)
        for d in ds:
            if d.phase == "idle":
                if d.next_at <= now:
                    return self._probe(d), 0
                times.append(d.next_at)
        return None, (min(times) - now if times else 3600.0)

    # -- one process on a marked drive --
    async def _left(self, d: Drive) -> bool:
        """True while a process given up on the drive still lives (clears the record once it ended)."""
        def check() -> bool:
            row = self.store.drive_state(d.mount) or {}
            if row.get("scanner_pid") is None:
                return False
            if group_alive(int(row["scanner_pid"]), row.get("scanner_start")):
                return True
            self.store.set_drive_state(d.mount, scanner_pid=None, scanner_start=None)
            return False
        d.stuck = await self._x(check)
        return d.stuck

    async def _watch(self, d: Drive, kind: str, argv: list[str], patience: float, *, scoped: bool,
                     on_line: Callable[[dict], None] | None = None) -> Watched:
        prefix = tuple(self.scope or ()) if scoped else ()
        env = None
        if prefix:
            env = {**os.environ, "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"}
        try:
            proc = await asyncio.create_subprocess_exec(
                *prefix, *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True, env=env, limit=1 << 20)
        except OSError as e:
            return Watched(None, [], tail=f"spawn: {e}")
        start = proc_start(proc.pid)
        self._proc, d.running = proc, kind
        lines: list[dict] = []
        tail = bytearray()
        heard = [time.monotonic()]

        async def out() -> None:
            assert proc.stdout is not None
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:
                    heard[0] = time.monotonic()
                    continue
                if not line:
                    break
                heard[0] = time.monotonic()
                try:
                    msg = json.loads(line)
                except ValueError:
                    msg = {"t": "text", "text": line.decode(errors="replace").strip()}
                if isinstance(msg, dict):
                    lines.append(msg)
                    del lines[:-50]
                    if on_line is not None:
                        on_line(msg)
            await proc.wait()

        async def err() -> None:
            assert proc.stderr is not None
            while chunk := await proc.stderr.read(4096):
                tail.extend(chunk)
                del tail[:-STDERR_TAIL]

        loop = asyncio.get_running_loop()
        reader, err_task = loop.create_task(out()), loop.create_task(err())
        res = Watched(None, lines)
        try:
            while not reader.done():
                if d.cancel:
                    res.ended = True
                    break
                left = heard[0] + patience - time.monotonic()
                if left <= 0:
                    res.silent = True
                    break
                await asyncio.wait({reader}, timeout=min(left, 0.2))
        except asyncio.CancelledError:      # the backend stops: end the process, do not wait long for it
            res.ended = True
            await self._end(d, proc, start, reader)
            err_task.cancel()
            self._proc, d.running = None, None
            raise
        if not reader.done():
            await self._end(d, proc, start, reader)
            res.left = proc.returncode is None
        else:
            reader.result()
        try:
            await asyncio.wait({err_task}, timeout=2 if proc.returncode is not None else 0)
        finally:
            err_task.cancel()
        res.rc, res.tail = proc.returncode, bytes(tail).decode(errors="replace")
        self._proc, d.running = None, None
        if prefix and res.rc and not lines and not (res.silent or res.ended) and "scope" in res.tail.lower():
            # systemd-run could not make the scope (no user manager after all): from now on in the service
            log.warning("slow drive %s: no scope of its own (%s); parts and probes now run in the service",
                        d.mount, res.tail.strip()[-200:])
            self.scope = ()
            return await self._watch(d, kind, argv, patience, scoped=False, on_line=on_line)
        return res

    async def _end(self, d: Drive, proc: asyncio.subprocess.Process, start: int | None, reader: asyncio.Task) -> None:
        """SIGTERM to the group, SIGKILL after the grace; one more grace, then a live one is left and noted."""
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if proc.returncode is not None:
                break
            try:
                self._killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            await asyncio.wait({reader}, timeout=self.kill_grace)
        reader.cancel()
        if proc.returncode is None or group_alive(proc.pid, start):
            if start is not None:
                log.warning("slow drive %s: process %d still alive after SIGKILL", d.mount, proc.pid)
                await asyncio.shield(self._x(self.store.set_drive_state, d.mount, scanner_pid=proc.pid,
                                             scanner_start=start))
                d.stuck = True

    # -- the steps --
    async def _answered(self, d: Drive, sizes: dict | None = None) -> None:
        now = int(self.clock())
        d.answered, d.silent_since = now, None
        if sizes is not None:
            d.sizes, d.sizes_at = sizes, now
        await self._x(self.store.set_drive_state, d.mount, answered=now, silent_since=None)

    async def _silent(self, d: Drive) -> None:
        d.phase, d.away, d.next_at = "away", "silent", self.clock() + self.probe_period
        if d.silent_since is None:
            d.silent_since = int(self.clock())
            await self._x(self.store.set_drive_state, d.mount, silent_since=d.silent_since)

    async def _absent(self, d: Drive) -> bool:
        if await self._x(self.present, d.mount):
            return False
        d.phase, d.away, d.next_at = "away", "absent", self.clock() + self.probe_period
        if d.silent_since is not None:
            d.silent_since = None
            await self._x(self.store.set_drive_state, d.mount, silent_since=None)
        return True

    async def _probe(self, d: Drive) -> None:
        """A probe: it answers (sizes) or not. An away drive comes back when it answers."""
        if await self._left(d):
            d.next_at = self.clock() + self.probe_period
            return
        if await self._absent(d):
            return
        w = await self._watch(d, "probe", self.probe_argv(d.mount), self.probe_timeout, scoped=True)
        text = " ".join(str(x.get("text", "")) for x in w.lines if x.get("t") == "text")
        sizes = parse_sizes(text) if w.rc == 0 else None
        if sizes is None:
            if not w.ended:
                await self._silent(d)
            return
        await self._answered(d, sizes)
        d.away = None
        if d.round is not None:
            d.phase, d.next_at = "waiting", self.clock()
        else:
            d.phase, d.next_at = "idle", self.clock() + self.sizes_every
        await self._x(self._save, d)

    async def _begin(self, d: Drive) -> None:
        """A round is due: the drive must answer first."""
        if await self._left(d):    # look again a probe period later
            d.retry_at = self.clock() + self.probe_period
            return
        await self._probe(d)
        if d.phase != "idle" or d.cancel:
            return
        await self._x(self.store.start_round, d.mount)
        d.round = await self._x(self.store.round_info, d.mount)
        d.requested, d.hung_row, d.phase, d.next_at, d.progress = False, 0, "round", self.clock(), {}
        await self._x(self._save, d)
        log.info("slow drive %s: round started (by %s)", d.mount, d.by)

    async def _part(self, d: Drive) -> None:
        if await self._left(d):
            d.next_at = self.clock() + self.probe_period
            return
        if await self._absent(d):
            return
        d.progress = {}
        before = (await self._x(self.store.round_info, d.mount) or {}).get("parts")

        def line(msg: dict) -> None:
            if msg.get("t") == "progress":
                d.progress = {"path": str(msg.get("path", ""))[:4096], "folders": int(msg.get("folders", 0)),
                              "entries": int(msg.get("entries", 0))}

        w = await self._watch(d, "part", self.part_argv(d.mount, str(self.store.db_path)), self.patience,
                              scoped=True, on_line=line)
        last = next((x for x in reversed(w.lines) if x.get("t") in ("part", "error")), None)
        d.round = await self._x(self.store.round_info, d.mount)
        if w.ended:
            return
        now = self.clock()
        if w.silent:
            await self._hung(d, took=d.round is not None and d.round.get("parts") != before)
        elif last is not None and last["t"] == "part":
            d.hung_row = 0
            await self._answered(d)
            if d.round is None:
                d.phase, d.next_at = "idle", now + self.sizes_every
            elif last.get("done") or d.round["done"]:
                await self._join(d)
            else:
                d.next_at = now + self.pause
        elif last is not None and last.get("mount_changed"):
            await self._x(self.store.drop_round, d.mount)
            d.round, d.phase, d.next_round, d.next_at = None, "idle", now, now
            self._note(d, "the drive changed under its round: a new round starts when it answers")
        else:
            why = (last or {}).get("error") or (w.tail.strip().splitlines() or [f"exit {w.rc}"])[-1]
            self._note(d, f"a part failed: {why}"[:300])
            d.next_at = now + self.error_pause
        await self._x(self._save, d)

    async def _hung(self, d: Drive, *, took: bool) -> None:
        """``took``: the part that hung took the round's token, so a folder being read is its own; a part
        that hung before (at the drive's root) leaves no folder to give up, only a drive that does not answer."""
        folder = await self._x(self.store.round_reading, d.mount) if took else None
        if folder is not None and folder != d.mount:
            await self._x(self.store.give_up_folder, d.mount, folder)
            self._note(d, f"gave up on {folder}")
        else:
            self._note(d, "a part hung before it began a folder")
        d.hung_row += 1
        await self._silent(d)
        d.round = await self._x(self.store.round_info, d.mount)
        if d.hung_row >= self.hung_in_a_row:
            await self._end_round(d, "failed", does_not_answer(d.hung_row))
        await self._x(self._save, d)

    async def _end_round(self, d: Drive, status: str, reason: str | None) -> None:
        started = int(d.round["started"]) if d.round else int(self.clock())
        now = int(self.clock())
        await self._x(self.store.insert_scan, d.mount, d.by, status=status, started=started, finished=now,
                      reason=reason)
        await self._x(self.store.drop_round, d.mount)
        d.round, d.hung_row, d.requested, d.by, d.progress = None, 0, False, "schedule", {}
        d.next_round = now + self.interval
        if d.phase in ("round", "waiting"):
            d.phase, d.next_at = "idle", now + self.sizes_every
        self._note(d, f"round {status}" + (f": {reason}" if reason else ""))

    async def _do_cancel(self, d: Drive) -> None:
        d.cancel = False
        if d.round is not None:
            await self._end_round(d, "cancelled", None)
        else:
            d.requested, d.by, d.next_round = False, "schedule", self.clock() + self.interval
        await self._x(self._save, d)

    @staticmethod
    def _discard(out: str) -> None:
        for p in (out, out + ".tmp"):
            try:
                os.unlink(p)
            except FileNotFoundError:
                pass

    async def _join(self, d: Drive) -> None:
        """The finished round → an ordinary scan row and tree file. Every way it fails ends the same way
        (``_join_failed``): the file discarded, the row closed, the round dropped and the next round an
        interval later, so a join that keeps failing neither loops nor holds the lane."""
        st = self.store
        started = int(d.round["started"]) if d.round else int(self.clock())
        sid: int | None = None
        out: str | None = None
        stage = "join"
        try:
            sid = await self._x(st.insert_scan, d.mount, d.by, status="running", started=started)
            rel = st.tree_rel(d.mount, sid)
            out = str(st.tree_abs(rel))
            await self._x(os.makedirs, os.path.dirname(out), exist_ok=True)
            w = await self._watch(d, "join", self.join_argv(d.mount, str(st.db_path), out, sid),
                                  self.join_timeout, scoped=False)
            done = next((x for x in w.lines if x.get("t") == "done"), None)
            finished = int(self.clock())
            if w.ended:
                await self._join_failed(d, sid, out, finished, "cancelled", None)
                return
            if done is None or w.rc != 0:
                err = next((x.get("error") for x in w.lines if x.get("t") == "error"), None)
                reason = err or (w.tail.strip().splitlines() or [f"exit {w.rc}"])[-1]
                await self._join_failed(d, sid, out, finished, "failed", f"join: {reason}")
                return
            stage = "tree"
            tree = await self._x(st.load_tree, {"id": sid, "tree_file": rel})
            rows = await self._x(dir_size_rows, tree["root"], d.mount)
            await self._x(st.insert_dir_sizes, sid, rows)
            stage = "join"
            df = d.sizes
            scanned = int(done.get("scanned", 0))
            await self._x(st.update_scan, sid, status="ok", finished=finished, wall_s=float(finished - started),
                          scanned=scanned, files=done.get("files"), dirs=done.get("dirs"),
                          denied=done.get("denied"), reason=gave_up_reason(int(done.get("gave_up") or 0)),
                          df_used=df["used"] if df else None, df_total=df["total"] if df else None,
                          unaccounted=max(0, df["used"] - scanned) if df else None, tree_file=rel)
        except Exception as e:     # not a CancelledError (a stop): recover() closes that row at the next start
            log.exception("slow drive %s: the join failed", d.mount)
            await self._join_failed(d, sid, out, int(self.clock()), "failed", f"{stage}: {type(e).__name__}: {e}")
            return
        try:
            await self._x(st.drop_round, d.mount)
        except Exception:          # joined already: load() drops it at the next start
            log.exception("slow drive %s: the joined round was not dropped", d.mount)
        self._after_round(d, finished)
        self._note(d, f"round joined into scan {sid}")
        try:
            await self._x(st.housekeeping)
        except Exception:
            log.exception("storage housekeeping failed")

    def _after_round(self, d: Drive, finished: int) -> None:
        d.round, d.hung_row, d.requested, d.by, d.progress = None, 0, False, "schedule", {}
        d.next_round, d.phase, d.next_at = finished + self.interval, "idle", finished + self.sizes_every

    async def _join_failed(self, d: Drive, sid: int | None, out: str | None, finished: int, status: str,
                           reason: str | None) -> None:
        """Each step on its own (one that fails does not stop the others), then the lane moves on."""
        st = self.store
        fields: dict = {"status": status, "finished": finished}
        if reason is not None:
            fields["reason"] = reason[:300]
        steps = [partial(self._discard, out)] if out is not None else []
        if sid is not None:
            steps.append(partial(st.update_scan, sid, **fields))
        steps.append(partial(st.drop_round, d.mount))
        for step in steps:
            try:
                await self._x(step)
            except Exception:
                log.exception("slow drive %s: a step after a failed join", d.mount)
        self._after_round(d, finished)
        self._note(d, "round cancelled" if status == "cancelled" else f"the join failed: {reason}"[:300])
