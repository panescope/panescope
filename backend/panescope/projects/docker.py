"""D59 — containers of a project via compose labels.

``docker ps -a --no-trunc --format <JSON of Names/State/Status/Image/Labels>`` (async,
timeout 5 s, cached 60 s; see ``PS_FORMAT`` for why not ``{{json .}}``):
a container whose ``com.docker.compose.project.working_dir`` label, realpath'd, is
equal to (or inside) the project's real path belongs to it. docker missing or
failing → no containers (``[]``), never an error.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Awaitable, Callable

from .. import slowio

log = logging.getLogger("panescope.projects.docker")

TIMEOUT = 5.0
CACHE_TTL = 60.0
WD_LABEL = "com.docker.compose.project.working_dir"
SERVICE_LABEL = "com.docker.compose.service"

Runner = Callable[[], Awaitable[str]]
# Not ``{{json .}}`` (the obvious choice): rendering every field includes ``.Size``,
# which makes docker compute each container's disk usage — 9.5–10 s on this box
# (472 GB layers) instead of ≈ 60 ms. Same JSON-per-line shape, only the fields used.
PS_FORMAT = ('{"Names":{{json .Names}},"State":{{json .State}},"Status":{{json .Status}},'
             '"Image":{{json .Image}},"Labels":{{json .Labels}}}')


async def docker_ps() -> str:
    proc = await asyncio.create_subprocess_exec(
        "docker", "ps", "-a", "--no-trunc", "--format", PS_FORMAT,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), TIMEOUT)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
        raise RuntimeError("docker ps timed out") from None
    if proc.returncode != 0:
        raise RuntimeError(err.decode("utf-8", "replace").strip()[:200])
    return out.decode("utf-8", "replace")


def parse_labels(s: str | dict | None) -> dict[str, str]:
    """``docker ps`` prints labels as ``k=v,k=v``; a segment without ``=`` belongs to
    the previous value (a comma inside a value)."""
    if isinstance(s, dict):
        return {str(k): str(v) for k, v in s.items()}
    out: dict[str, str] = {}
    last = None
    for seg in (s or "").split(","):
        if "=" in seg:
            k, v = seg.split("=", 1)
            out[k] = v
            last = k
        elif last is not None:
            out[last] += "," + seg
    return out


def parse_ps(text: str) -> list[dict]:
    """→ [{name, state, status, image, service, wd (realpath'd)}] for compose containers. A ``wd`` that leads
    onto a drive marked as slow is not touched (this runs on the event loop): its walked form is kept
    (``slowio.realpath``)."""
    res = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        labels = parse_labels(d.get("Labels"))
        wd = labels.get(WD_LABEL)
        if not wd or not wd.startswith("/"):
            continue
        res.append({"name": str(d.get("Names", "")), "state": str(d.get("State", "")),
                    "status": str(d.get("Status", "")), "image": str(d.get("Image", "")),
                    "service": labels.get(SERVICE_LABEL) or None, "wd": slowio.realpath(wd)})
    return res


def _unresolved(p: str) -> bool:
    return any(c in (".", "..") for c in p.split("/"))


class Containers:
    """Cached container list; ``for_path(real)`` maps a project's real path."""

    def __init__(self, runner: Runner = docker_ps, ttl: float = CACHE_TTL) -> None:
        self.runner, self.ttl = runner, ttl
        self._at = -1e18
        self._items: list[dict] = []
        self._lock: asyncio.Lock | None = None
        self._lock_loop = None

    def _get_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock, self._lock_loop = asyncio.Lock(), loop
        return self._lock

    async def items(self) -> list[dict]:
        async with self._get_lock():
            if time.monotonic() - self._at < self.ttl:
                return self._items
            try:
                text = await asyncio.wait_for(self.runner(), TIMEOUT + 1)
                self._items = parse_ps(text)
            except FileNotFoundError:
                self._items = []
            except Exception as e:
                log.info("docker ps failed: %s", e)
                self._items = []
            self._at = time.monotonic()
            return self._items

    @staticmethod
    def match(items: list[dict], real: str) -> list[dict]:
        """The containers whose ``wd`` is ``real`` or below it. A path that still holds a ``.`` or ``..`` part
        (the walked form on a marked drive, ``slowio.realpath``: where a ``..`` there leads is not known)
        matches nothing, so a container is never put under the wrong entry."""
        if _unresolved(real):
            return []
        pre = real.rstrip("/") + "/"
        return [{k: c[k] for k in ("name", "state", "status", "image", "service")}
                for c in items if not _unresolved(c["wd"]) and (c["wd"] == real or c["wd"].startswith(pre))]

    async def for_path(self, real: str) -> list[dict]:
        return self.match(await self.items(), real)


_default: Containers | None = None


def default() -> Containers:
    global _default
    if _default is None:
        _default = Containers()
    return _default
