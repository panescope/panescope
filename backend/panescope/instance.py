"""``GET /api/instance`` (P21): who/where this instance is and which optional
dependencies work (P11). Probes run nothing derived from client input, are cached
``CACHE_TTL`` s, and ``recheck`` re-probes at most every ``RECHECK_MIN`` s.

``warnings`` (P58): certificates that end within 30 days (``expiry.for_mode``), read on every
call (a few small files); always ``[]`` in proxy mode.
"""
from __future__ import annotations

import asyncio
import getpass
import logging
import os
import socket
import time
from typing import Awaitable, Callable

import httpx

from . import __version__, config, expiry
from .tmux import cli

log = logging.getLogger("panescope.instance")

CACHE_TTL = 60.0
RECHECK_MIN = 5.0
PROBE_TIMEOUT = 3.0

Probe = Callable[[], Awaitable[dict]]


async def _run(*argv: str, timeout: float = PROBE_TIMEOUT) -> tuple[int, str, str]:
    """(returncode, stdout, stderr); FileNotFoundError when the binary is missing."""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    return proc.returncode or 0, out.decode("utf-8", "replace").strip(), err.decode("utf-8", "replace").strip()


def _first_line(s: str, n: int = 160) -> str:
    return (s.splitlines() or [""])[0][:n]


async def probe_tmux() -> dict:
    """``active``: the startup check passed, so sessions and terminals run (P22); a
    fixed tmux needs a service restart, which the UI says."""
    st = await asyncio.to_thread(cli.tmux_status, True)
    return {**st, "active": cli.tmux_status()["ok"]}


async def probe_netdata() -> dict:
    url = config.value("netdata.url")
    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT) as c:
            r = await c.get(f"{url}/api/v1/info")
        if r.status_code != 200:
            return {"ok": False, "url": url, "detail": f"HTTP {r.status_code} from {url}"}
        ver = r.json().get("version") if "json" in r.headers.get("content-type", "") else None
        return {"ok": True, "url": url, "version": ver}
    except (httpx.HTTPError, ValueError) as e:
        return {"ok": False, "url": url, "detail": f"no Netdata at {url} ({type(e).__name__})"}


async def probe_gpu() -> dict:
    from .system.netdata import nvml_gpus
    gpus = await asyncio.to_thread(nvml_gpus)
    if gpus is None:
        return {"ok": False, "count": 0, "detail": "NVML not available (no NVIDIA GPU or driver)"}
    if not gpus:
        return {"ok": False, "count": 0, "detail": "NVML found no GPU"}
    return {"ok": True, "count": len(gpus), "names": sorted({g["name"] for g in gpus})}


async def probe_docker() -> dict:
    try:
        rc, out, err = await _run("docker", "version", "--format", "{{.Server.Version}}")
    except FileNotFoundError:
        return {"ok": False, "detail": "docker is not installed"}
    except (OSError, asyncio.TimeoutError) as e:
        return {"ok": False, "detail": f"docker version failed ({type(e).__name__})"}
    if rc != 0 or not out:
        return {"ok": False, "detail": _first_line(err) or f"docker version exited {rc}"}
    return {"ok": True, "version": out}


async def probe_vscode() -> dict:
    enabled = config.value("vscode.enabled")
    if not enabled:
        return {"ok": False, "enabled": False, "detail": "disabled in panescope.toml ([vscode] enabled = false)"}
    current = os.path.join(config.value("vscode.install_dir"), "current")
    if not os.path.exists(current):
        return {"ok": False, "enabled": True, "detail": f"VS Code CLI not installed ({current} missing)"}
    commit = os.path.basename(os.path.realpath(current)).removeprefix("code-")
    return {"ok": True, "enabled": True, "commit": commit}


async def probe_git() -> dict:
    try:
        rc, out, err = await _run("git", "--version")
    except FileNotFoundError:
        return {"ok": False, "detail": "git is not installed"}
    except (OSError, asyncio.TimeoutError) as e:
        return {"ok": False, "detail": f"git --version failed ({type(e).__name__})"}
    if rc != 0:
        return {"ok": False, "detail": _first_line(err) or f"git exited {rc}"}
    return {"ok": True, "version": out.removeprefix("git version ").strip()}


PROBES: dict[str, Probe] = {
    "tmux": probe_tmux, "netdata": probe_netdata, "gpu": probe_gpu,
    "docker": probe_docker, "vscode": probe_vscode, "git": probe_git,
}


class Instance:
    def __init__(self, probes: dict[str, Probe] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.probes = probes or PROBES
        self._clock = clock
        self._features: dict | None = None
        self._at = 0.0
        self._checked = 0
        self._lock = asyncio.Lock()

    async def _probe_all(self) -> dict:
        async def one(name: str, p: Probe) -> tuple[str, dict]:
            try:
                return name, await p()
            except Exception as e:  # a probe never breaks the endpoint
                log.warning("probe %s failed: %s", name, e)
                return name, {"ok": False, "detail": f"check failed ({type(e).__name__})"}
        return dict(await asyncio.gather(*(one(n, p) for n, p in self.probes.items())))

    async def features(self, recheck: bool = False) -> dict:
        async with self._lock:
            age = self._clock() - self._at
            if self._features is None or age >= CACHE_TTL or (recheck and age >= RECHECK_MIN):
                self._features = await self._probe_all()
                self._at = self._clock()
                self._checked = int(time.time())
            return self._features

    async def info(self, recheck: bool = False) -> dict:
        features = await self.features(recheck)
        warnings = await asyncio.to_thread(expiry.for_mode)
        return {
            "name": config.instance_name(),
            "hostname": socket.gethostname(),
            "user": getpass.getuser(),
            "home": os.path.expanduser("~"),
            "version": __version__,
            "roots": config.value("projects.roots"),
            "features": features,
            "checked": self._checked,
            "warnings": warnings,
        }


def get_instance(app) -> Instance:
    inst = getattr(app.state, "instance", None)
    if inst is None:
        inst = app.state.instance = Instance()
    return inst

