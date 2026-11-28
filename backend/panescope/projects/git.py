"""D58 — git state of a project: bounded subprocesses, cached, on request only.

* ``git -c core.fsmonitor=false status --porcelain=v2 --branch -z`` → branch,
  upstream, ahead/behind, staged / modified / untracked / conflicted counts (and up
  to ``MAX_CHANGES`` changed paths for the project page);
  ``git log -1 --format=%H%x1f%ct%x1f%an%x1f%s`` → last commit (``-15`` for the page).
* Env ``GIT_OPTIONAL_LOCKS=0`` (never the index lock under a running agent),
  ``GIT_TERMINAL_PROMPT=0``, ``LC_ALL=C``; ``asyncio.create_subprocess_exec`` (no
  shell); 5 s timeout, then the process is killed and the result is
  ``{"error": "timeout"}``; at most 4 git processes at once; results cached 15 s per
  repo (summary and detail separately). Nothing polls in the background.
* A killed git is waited for ``KILL_WAIT`` seconds at most (one waiting in the kernel on a drive that does
  not answer survives SIGKILL): its slot comes back, it is counted, and while ``STUCK_MAX`` of them live
  no git starts (``{"error": "git does not answer"}`` at once).
* No git starts in a folder from which it could reach a drive marked as slow (``slowio.git_drive``):
  such a repo has no git state (``None``).
* Never raises: not a repo / git missing / any failure → ``{"error": …}``.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import weakref

from .. import slowio

log = logging.getLogger("panescope.projects.git")

GIT = "git"
TIMEOUT = 5.0
CONCURRENCY = 4
CACHE_TTL = 15.0
MAX_CHANGES = 200
LOG_DETAIL = 15
LOG_FORMAT = "--format=%H%x1f%ct%x1f%an%x1f%s"
STATUS_ARGS = ("-c", "core.fsmonitor=false", "status", "--porcelain=v2", "--branch", "-z")

_sems: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
_cache: dict[tuple[str, bool], tuple[float, dict]] = {}


class GitTimeout(Exception):
    pass


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    return env


def _sem() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    s = _sems.get(loop)
    if s is None:
        s = _sems[loop] = asyncio.Semaphore(CONCURRENCY)
    return s


class GitStuck(Exception):
    """``STUCK_MAX`` killed gits are still alive (stuck in the kernel): no new one is started."""


class GitOnSlowDrive(Exception):
    """A git started here could touch the drive marked as slow ``drive`` (``slowio.git_drive``)."""

    def __init__(self, drive: str) -> None:
        super().__init__(drive)
        self.drive = drive


KILL_WAIT = 2.0          # seconds a killed git is waited for; then it is left alive and counted as stuck
STUCK_MAX = CONCURRENCY  # stuck gits at most: then no git starts, and the answer comes at once
_stuck: set = set()      # killed processes that did not end (a git waiting in the kernel survives SIGKILL)
_running = [0]           # gits started and not yet returned (or left as stuck)


def stuck() -> int:
    """How many killed gits are still alive (the ones that ended meanwhile leave the count)."""
    for p in list(_stuck):
        if p.returncode is not None:
            _stuck.discard(p)
    return len(_stuck)


async def _end(proc: asyncio.subprocess.Process) -> None:
    """Kill ``proc`` and wait for it ``KILL_WAIT`` seconds at most; one that does not end is recorded."""
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), KILL_WAIT)
    except asyncio.TimeoutError:
        _stuck.add(proc)
        log.warning("git %s did not end after SIGKILL (waiting in the kernel?); %d stuck", proc.pid, stuck())


async def run_git(cwd: str, *args: str, timeout: float | None = None) -> tuple[int, bytes, bytes]:
    """Run ``git args…`` in ``cwd``; (returncode, stdout, stderr). Raises GitTimeout (after killing
    the process), GitOnSlowDrive or GitStuck (nothing started) or OSError (git missing, cwd gone). A
    killed git is waited for ``KILL_WAIT`` seconds at most, so its slot always comes back."""
    timeout = TIMEOUT if timeout is None else timeout
    if stuck() >= STUCK_MAX:
        raise GitStuck()
    if (drive := await asyncio.to_thread(slowio.git_drive, cwd)) is not None:
        raise GitOnSlowDrive(drive)
    async with _sem():
        # the running ones count too: each could become stuck, so stuck ones never pass STUCK_MAX
        if stuck() + _running[0] >= STUCK_MAX:
            raise GitStuck()
        _running[0] += 1
        try:
            proc = await asyncio.create_subprocess_exec(
                GIT, *args, cwd=cwd, env=_env(), stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout)
            except asyncio.TimeoutError:
                await _end(proc)
                raise GitTimeout() from None
            except BaseException:
                if proc.returncode is None:
                    await _end(proc)
                raise
            return proc.returncode, out, err
        finally:
            _running[0] -= 1


# --- parsing ------------------------------------------------------------------------------

def parse_status(raw: bytes, max_changes: int = MAX_CHANGES) -> dict:
    """Parse ``status --porcelain=v2 --branch -z`` output."""
    res: dict = {"branch": None, "detached": False, "upstream": None, "ahead": None, "behind": None,
                 "staged": 0, "modified": 0, "untracked": 0, "conflicted": 0}
    changes: list[dict] = []
    n_changes = 0
    recs = raw.decode("utf-8", "surrogateescape").split("\0")
    i = 0
    while i < len(recs):
        r = recs[i]
        i += 1
        if not r:
            continue
        if r.startswith("# "):
            key, _, val = r[2:].partition(" ")
            if key == "branch.head":
                if val == "(detached)":
                    res["detached"] = True
                else:
                    res["branch"] = val
            elif key == "branch.upstream":
                res["upstream"] = val
            elif key == "branch.ab":
                try:
                    a, b = val.split()
                    res["ahead"], res["behind"] = int(a.lstrip("+")), abs(int(b))
                except ValueError:
                    pass
            continue
        t = r[0]
        path = None
        status = None
        if t in ("1", "2"):
            f = r.split(" ", 8 if t == "1" else 9)
            if len(f) < (9 if t == "1" else 10):
                continue
            xy = f[1]
            path = f[-1]
            status = xy
            if xy[0] != ".":
                res["staged"] += 1
            if xy[1] != ".":
                res["modified"] += 1
            if t == "2":
                i += 1   # the original path follows as its own NUL-terminated record
        elif t == "u":
            f = r.split(" ", 10)
            if len(f) < 11:
                continue
            res["conflicted"] += 1
            path, status = f[-1], f[1]
        elif t == "?":
            res["untracked"] += 1
            path, status = r[2:], "??"
        else:   # "!" ignored entries (not requested) or unknown
            continue
        n_changes += 1
        if len(changes) < max_changes:
            changes.append({"path": path, "status": status})
    res["dirty"] = bool(res["staged"] or res["modified"] or res["untracked"] or res["conflicted"])
    res["changes"] = changes
    res["changes_truncated"] = n_changes > len(changes)
    return res


def parse_log(raw: bytes) -> list[dict]:
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        f = line.split("\x1f", 3)
        if len(f) != 4:
            continue
        try:
            ts = int(f[1])
        except ValueError:
            continue
        out.append({"sha": f[0], "ts": ts, "author": f[2], "subject": f[3]})
    return out


def _err(stderr: bytes, rc: int) -> str:
    msg = stderr.decode("utf-8", "replace").strip().splitlines()
    return (msg[-1] if msg else f"git exited {rc}")[:200]


# --- public ---------------------------------------------------------------------------------

async def _compute(path: str, detail: bool) -> dict | None:
    try:
        rc, out, err = await run_git(path, *STATUS_ARGS)
        if rc != 0:
            return {"error": _err(err, rc)}
        st = parse_status(out)
        lrc, lout, _ = await run_git(path, "log", f"-{LOG_DETAIL if detail else 1}", LOG_FORMAT)
    except GitTimeout:
        return {"error": "timeout"}
    except GitOnSlowDrive:
        return None
    except GitStuck:
        return {"error": "git does not answer"}
    except FileNotFoundError as e:
        return {"error": "git not found" if e.filename in (GIT, None) else "not found"}
    except OSError as e:
        return {"error": str(e)[:200]}
    commits = parse_log(lout) if lrc == 0 else []   # a repo without commits: rc 128
    changes, truncated = st.pop("changes"), st.pop("changes_truncated")
    summary = {**st, "last_commit": commits[0] if commits else None}
    if detail:
        return {"summary": summary, "commits": commits[:LOG_DETAIL], "changes": changes,
                "changes_truncated": truncated}
    return summary


async def summary(path: str) -> dict | None:
    """``GitSummary`` (or ``{error}``) for the repo at ``path``; cached 15 s. ``None`` (not cached): no git
    was started, it could reach a drive marked as slow."""
    return await _cached(path, False)


async def detail(path: str) -> dict | None:
    """``{summary, commits, changes, changes_truncated}`` or ``{error}``; cached 15 s; ``None`` as for
    :func:`summary`."""
    return await _cached(path, True)


async def _cached(path: str, detail_: bool) -> dict | None:
    key = (path, detail_)
    now = time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    try:
        val = await _compute(path, detail_)
    except Exception as e:   # never a 500 (D58)
        log.warning("git %s failed: %r", path, e)
        val = {"error": "failed"}
    if val is None:
        return None
    _cache[key] = (time.monotonic(), val)
    if len(_cache) > 512:
        for k in [k for k, v in _cache.items() if now - v[0] >= CACHE_TTL]:
            del _cache[k]
    return val


def clear_cache() -> None:
    _cache.clear()
