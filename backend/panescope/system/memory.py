"""The memory actions' switch and probe (the root helper itself is ``memory_helper.py``).

``[system] memory_actions`` (default off). With it off nothing here calls ``sudo``. With it on, ``probe``
asks ``sudo -n -l`` whether the service's user may run ``HELPER drop-caches``, without running it;
``Instance`` runs it once (at the first ``GET /api/instance``) and again only on a recheck, never on
a timer, because a refused probe is written to the system's log.

States: ``off``; ``missing`` (on, but the helper or its sudoers line is not there); ``ready``.
``helper_problems`` is for ``doctor``: an installed helper that differs from this version's copy,
or that someone other than root could change (the file, its folder or any folder above it).

``drop_caches`` runs the one action for ``POST /api/system/memory/drop-caches``: always the same
argv (``action_argv``), no shell, nothing from the request, one run at a time in this process (the
helper's own lock covers every other caller), a time limit, and an answer with the result, the
plain reason and the kernel's ``Cached`` before and after.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import stat
from pathlib import Path

from .. import config

HELPER = "/usr/local/libexec/panescope-memory"
SUDOERS = "/etc/sudoers.d/panescope-memory"
ACTIONS = ("drop-caches",)
COMMAND = "panescope memory-helper"
SUDO = "sudo"
PROBE_TIMEOUT = 5.0

log = logging.getLogger("panescope.memory")

ACTION_TIMEOUT = 300.0   # 190 GiB took 72 s on a 251 GiB machine (2026-11-22): room for a full cache
KILL_GRACE = 5.0         # after SIGTERM (sudo passes it on to the helper), then SIGKILL
OUT_MAX = 4096           # characters of the reason kept in the answer
STDOUT_MAX = 1 << 16     # characters of the helper's output read (one short JSON line)
# The helper's exit status -> the result (memory_helper.py); anything else is "error".
_HELPER_RESULTS = {0: "done", 3: "busy", 4: "too_soon"}
RESULTS = ("done", "busy", "too_soon", "refused", "timed_out", "error", "off", "missing")


def action_argv() -> tuple[str, ...]:
    """The whole command line of the action, fixed: it takes no argument, so nothing from a request
    can reach it."""
    return (SUDO, "-n", HELPER, "drop-caches")


def source() -> Path:
    """The helper as this version ships it, inside the installed package."""
    return Path(__file__).with_name("memory_helper.py")


def enabled() -> bool:
    return bool(config.value("system.memory_actions"))


def child_env() -> dict:
    """The panel's environment without the secret, for ``sudo`` (which resets it anyway)."""
    return {k: v for k, v in os.environ.items() if k not in config.SECRET_ENV_NAMES}


def _state(state: str, detail: str) -> dict:
    return {"state": state, "detail": detail, "helper": HELPER, "command": COMMAND}


async def _sudo_list(action: str) -> tuple[int, str]:
    """``sudo -n -l HELPER ACTION``: exit 0 when that exact call is allowed without a password.
    ``-l`` only lists; the helper is never run."""
    proc = await asyncio.create_subprocess_exec(
        SUDO, "-n", "-l", HELPER, action, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE, env=child_env())
    try:
        _, err = await asyncio.wait_for(proc.communicate(), PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, err.decode("utf-8", "replace").strip()


async def probe() -> dict:
    if not enabled():
        return _state("off", "off in panescope.toml ([system] memory_actions = false)")
    if not os.path.isfile(HELPER):
        return _state("missing", f"the helper {HELPER} is not installed (`{COMMAND}` prints the root commands)")
    for action in ACTIONS:
        try:
            rc, err = await _sudo_list(action)
        except FileNotFoundError:
            return _state("missing", "sudo is not installed")
        except (OSError, asyncio.TimeoutError) as e:
            return _state("missing", f"sudo -n -l failed ({type(e).__name__})")
        if rc != 0:
            why = (err.splitlines() or [""])[0][:160]
            return _state("missing", f"sudo does not let this user run `{HELPER} {action}` without a password"
                          + (f" ({why})" if why else "") + f"; `{COMMAND}` prints the sudoers line")
    return _state("ready", "the helper is installed and sudo allows it to clear the RAM cache")


def _folders_above(folder: str, root_uid: int) -> list[str]:
    """Each folder above the helper's own, up to /: whoever can rename one of them can put another
    helper in its place (older Debian has /usr/local as root:staff 2775). A sticky folder is sound:
    nobody else can rename the root-owned folder in it, which is checked in turn."""
    out = []
    p = folder
    while p != "/":
        p = os.path.dirname(p)
        try:
            s = os.lstat(p)
        except OSError as e:
            out.append(f"the folder {p} above the helper cannot be read ({e.strerror})")
            continue
        if not stat.S_ISDIR(s.st_mode):
            out.append(f"{p} above the helper is not a real folder")
        elif s.st_uid not in (0, root_uid) or (s.st_mode & 0o022 and not s.st_mode & stat.S_ISVTX):
            out.append(f"the folder {p} above the helper can be changed by someone other than root (owner uid "
                       f"{s.st_uid}, mode {stat.S_IMODE(s.st_mode):04o}): they could put another helper in "
                       "its place, which is root access for them")
    return out


def helper_problems(path: str = HELPER, wheel_copy: Path | None = None, root_uid: int = 0) -> list[str]:
    """What is wrong with an installed helper; ``[]`` when there is none or it is sound. Never runs it."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return []
    except OSError as e:
        return [f"{path}: {e.strerror}"]
    out: list[str] = []
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return [f"{path} is not a regular file"]
    folder = os.path.dirname(path)
    for what, p, s in (("the helper", path, st), ("its folder", folder, os.lstat(folder))):
        if s.st_uid != root_uid or s.st_mode & 0o022:
            out.append(f"{what} {p} can be changed by someone other than root (owner uid {s.st_uid}, "
                       f"mode {stat.S_IMODE(s.st_mode):04o}): that is root access for them")
    out += _folders_above(folder, root_uid)
    try:
        with open(path, "rb") as f:
            installed = f.read(1 << 20)
        same = installed == (wheel_copy or source()).read_bytes()
    except OSError as e:
        out.append(f"{path} cannot be read to compare it ({e.strerror})")
    else:
        if not same:
            out.append(f"{path} differs from this version's copy: install it again (`{COMMAND}`)")
    return out


# --- the action ---------------------------------------------------------------------------------

_running = False  # one run at a time in this process; set and cleared on the event loop only


def _answer(result: str, detail: str, **extra) -> dict:
    out = {"action": "drop-caches", "result": result, "detail": detail[:OUT_MAX],
           "cached_before": None, "cached_after": None, "retry_after_s": None}
    out.update(extra)
    return out


def _kib(v) -> int | None:
    return v * 1024 if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _helper_line(stdout: str) -> dict | None:
    """The helper's JSON answer (its last line), or None when the helper never ran (sudo refused)."""
    for line in reversed(stdout.strip().splitlines()):
        try:
            v = json.loads(line)
        except ValueError:
            return None
        return v if isinstance(v, dict) and isinstance(v.get("result"), str) else None
    return None


def interpret(rc: int, stdout: str, stderr: str) -> dict:
    """The answer for one finished ``sudo -n HELPER drop-caches``."""
    line = _helper_line(stdout[:STDOUT_MAX])
    if line is None:  # sudo itself said no: no sudoers line, a password asked for, the helper missing
        why = (stderr.strip().splitlines() or [""])[0][:200]
        return _answer("refused", "sudo did not run the helper" + (f": {why}" if why else f" (exit {rc})")
                       + f"; `{COMMAND}` prints the root commands")
    detail = str(line.get("detail") or "")
    result = _HELPER_RESULTS.get(rc, "error")
    if result == "done":
        return _answer("done", detail or "RAM cache cleared", cached_before=_kib(line.get("cached_kib_before")),
                       cached_after=_kib(line.get("cached_kib_after")))
    if result == "too_soon":
        r = line.get("retry_after_s")
        return _answer("too_soon", detail, retry_after_s=r if isinstance(r, int) and not isinstance(r, bool) else None)
    return _answer(result, detail or f"the helper exited {rc}")


async def _run_fixed(timeout: float) -> dict:
    proc = await asyncio.create_subprocess_exec(
        *action_argv(), stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env=child_env(), cwd="/")
    comm = asyncio.ensure_future(proc.communicate())
    try:
        out, err = await asyncio.wait_for(asyncio.shield(comm), timeout)
    except asyncio.TimeoutError:
        # SIGTERM first: sudo passes it on, and the kernel finishes the write the helper is in.
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(asyncio.shield(comm), KILL_GRACE)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            # A killed sudo leaves its child, which may still hold the pipes: wait a bounded time only.
            try:
                await asyncio.wait_for(asyncio.shield(comm), KILL_GRACE)
            except asyncio.TimeoutError:
                comm.cancel()
        log.warning("memory action: no answer within %g s; stopped", timeout)
        return _answer("timed_out", f"no answer within {timeout:g} seconds; the call was stopped "
                       "(the helper may still have cleared the cache)")
    return interpret(proc.returncode if proc.returncode is not None else -1,
                     out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


async def drop_caches(state: dict, timeout: float | None = None) -> dict:
    """Run the action once. ``state`` is the instance's ``memory_actions`` (only ``ready`` runs it).
    With the switch off nothing is run, whatever ``state`` says."""
    global _running
    if not enabled():
        return _answer("off", "the memory actions are off in panescope.toml ([system] memory_actions = false)")
    if state.get("state") != "ready":
        return _answer("missing", str(state.get("detail") or "the helper is not ready")
                       + " (recheck after installing it)")
    if _running:
        return _answer("busy", "busy: the RAM cache is being cleared (a request from this panel is running)")
    _running = True
    try:
        return await _run_fixed(ACTION_TIMEOUT if timeout is None else timeout)
    except FileNotFoundError:
        return _answer("refused", "sudo is not installed")
    except OSError as e:
        return _answer("error", f"cannot start sudo ({e.strerror or type(e).__name__})")
    finally:
        _running = False
