"""The memory actions' switch and probe (the root helper itself is ``memory_helper.py``).

``[system] memory_actions`` (default off). With it off nothing here calls ``sudo``. With it on, ``probe``
asks ``sudo -n -l`` whether the service's user may run ``HELPER drop-caches``, without running it;
``Instance`` runs it once (at the first ``GET /api/instance``) and again only on a recheck, never on
a timer, because a refused probe is written to the system's log.

States: ``off``; ``missing`` (on, but the helper or its sudoers line is not there); ``ready``.
``helper_problems`` is for ``doctor``: an installed helper that differs from this version's copy,
or that someone other than root could change (the file, its folder or any folder above it).
"""
from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

from .. import config

HELPER = "/usr/local/libexec/panescope-memory"
SUDOERS = "/etc/sudoers.d/panescope-memory"
ACTIONS = ("drop-caches",)
COMMAND = "panescope memory-helper"
SUDO = "sudo"
PROBE_TIMEOUT = 5.0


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
