"""Netdata proxy for the System view (D32/D33).

* An **allow-list, never a pass-through**: a chart id is accepted only if it
  matches ``ALLOW`` (+ the ``disk_space`` exclusions) and exists in Netdata's
  chart list (cached 60 s). A network interface chart ``net.<name>`` is kept from
  that list only when it is Netdata's bandwidth chart (context ``net.net``) and
  Netdata labels the interface ``real``, or ``[netdata] interfaces`` names it. Upstream URLs are built from validated values only,
  through httpx ``params``.
* One shared ``httpx.AsyncClient`` (timeout 5 s, at most 8 requests in flight).
  ``trust_env=False``: a proxy from the environment must never see these calls.
* ``data()`` queries ``/api/v1/data`` concurrently, one request per chart, and
  reshapes Netdata's jsonwrap into the API's ``ChartData``.
* ``alarms()`` (cached 10 s) reads ``/api/v1/alarms?active`` and the alarm log.
  The log is fetched in full once, then incrementally with ``after=<unique_id>``
  (the full log is ~1.7 MB / 1000 entries, almost all of it UNINITIALIZED/REMOVED
  churn); only transitions into or out of WARNING/CRITICAL are kept.
* ``catalog()`` (cached 60 s, less when a disk or mount it gave as current would
  by then count as stopped) groups what the view can show; GPU index/name/memory
  come from NVML (in the executor), latest mount/container values from one
  ``/api/v1/allmetrics`` request with a constant filter.
* Nothing blocking runs on the event loop: the 4 MB chart list is parsed in the
  executor, NVML too.
* **Charts that stopped**: every chart in ``data()`` and every disk and mount of
  the catalog carries ``updated`` (the Unix time of Netdata's last collected value, None
  when it has none) and ``stale`` (no value for longer than ``freshness`` allows), so a
  page never shows old or zero numbers as current. The age comes from the same answer
  as the values (jsonwrap's and the chart list's ``last_entry``, allmetrics'
  ``last_updated``), measured against the wall clock when that answer was read.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Callable
from typing import Any

import httpx

from .. import config

log = logging.getLogger("panescope.netdata")

DEFAULT_URL = "http://127.0.0.1:19999"
TIMEOUT = 5.0
MAX_CONCURRENT = 8
CHARTS_TTL = 60.0
CATALOG_TTL = 60.0
ALARMS_TTL = 10.0

# --- D32 validation ------------------------------------------------------------------

MAX_CHARTS = 40
MAX_POINTS = 600
MAX_ID_LEN = 200
REL_MIN = -34_560_000          # 400 days
ABS_MIN = 1_577_836_800        # 2020-01-01T00:00:00Z
ABS_MAX = 4_102_444_800        # 2100-01-01: not documented, just bounds the integers
GROUPS = ("average", "max")

ALLOW = re.compile(r"""(?x)
    system\.(cpu|load|ram|io|net|cpu_some_pressure|io_some_pressure|memory_some_pressure)
  | mem\.(available|swap)
  | disk\.(sd[a-z]+|nvme\w+|dm-\d+(-\w+)?)
  | disk_space\./[\w./-]*
  | nvidia_smi\.gpu_gpu-[0-9a-f-]{36}_(gpu_utilization|memory_utilization|frame_buffer_memory_usage
                                       |temperature|power_draw|clock_freq|pcie_bandwidth_usage)
  | nvidia_smi\.nvidia_smi_gpu_(utilization|memory_utilization|frame_buffer_memory_usage
                                |temperature|power_draw|clock_freq|pcie_bandwidth_usage)_GPU-[0-9a-f-]{36}
  | cgroup_[\w.-]+\.(cpu|mem_usage|io|net_eth0|pids_current)
  | docker_local\.container_[\w.-]+_state
  | docker_local\.containers_state
  | user\.[a-z_][\w-]*_(cpu_utilization|mem_usage|disk_physical_io)
""", re.ASCII)
MOUNT_EXCLUDED = ("/run", "/var/snap", "/boot/efi")


IFACE_CHART_RE = re.compile(r"net\.([A-Za-z0-9_][A-Za-z0-9_.-]{0,14})", re.ASCII)  # Linux: 15 characters


def chart_allowed(cid: str) -> bool:
    """The pattern half of the allow-list; existence, and for ``net.<name>`` the interface's label, are
    checked against the chart list (``compact_chart_list``)."""
    if not isinstance(cid, str) or not 0 < len(cid) <= MAX_ID_LEN:
        return False
    if cid.startswith("net."):
        return bool(IFACE_CHART_RE.fullmatch(cid)) and ".." not in cid
    if not ALLOW.fullmatch(cid):
        return False
    if cid.startswith("disk_space."):
        mount = cid[len("disk_space."):]
        parts = mount.split("/")[1:]
        if mount != "/" and (any(p in ("", ".", "..") for p in parts)):
            return False  # "//", trailing "/", "." and ".." segments
        if any(mount == x or mount.startswith(x + "/") for x in MOUNT_EXCLUDED):
            return False
    return True


def parse_charts(raw: str) -> list[str]:
    """``a,b,c`` → unique ids in order. ValueError (→ 422) if any id fails the pattern."""
    ids: list[str] = []
    for cid in raw.split(","):
        cid = cid.strip()
        if not cid:
            continue
        if not chart_allowed(cid):
            raise ValueError(f"chart not allowed: {cid[:MAX_ID_LEN]!r}")
        if cid not in ids:
            ids.append(cid)
    if not ids:
        raise ValueError("no charts given")
    if len(ids) > MAX_CHARTS:
        raise ValueError(f"at most {MAX_CHARTS} charts per request")
    return ids


def _resolve(t: int, now: int) -> int:
    return now + t if t <= 0 else t


def validate_range(after: int, before: int, now: int | None = None) -> None:
    """D32 ``after``/``before`` rules; ValueError (→ 422) otherwise."""
    now = int(time.time()) if now is None else now
    if not (REL_MIN <= after <= 0 or ABS_MIN <= after <= ABS_MAX):
        raise ValueError("after must be in [-34560000, 0] or a unix timestamp >= 2020-01-01")
    if before == 0:
        return
    if not (REL_MIN < before < 0 or ABS_MIN <= before <= ABS_MAX):
        raise ValueError("before must be 0, a relative value or a unix timestamp >= 2020-01-01")
    if _resolve(before, now) <= _resolve(after, now):
        raise ValueError("before must be later than after")


# --- helpers ---------------------------------------------------------------------------

class NetdataUnreachable(Exception):
    pass


UNIT_BYTES = {"B": 1, "KiB": 1 << 10, "MiB": 1 << 20, "GiB": 1 << 30, "TiB": 1 << 40,
              "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4}
# A GPU's charts, in Netdata's two naming forms: ``nvidia_smi.gpu_gpu-<uuid>_<metric>`` (until 2.13 nightlies)
# and ``nvidia_smi.nvidia_smi_gpu_<metric>_GPU-<UUID>`` (2.13.0.680 nightly on). The utilization chart is
# ``gpu_utilization`` in the first and ``utilization`` in the second.
GPU_CHART_RE = re.compile(r"nvidia_smi\.gpu_(gpu-[0-9a-f-]{36})_gpu_utilization", re.ASCII)
GPU_CHART_RE_V2 = re.compile(r"nvidia_smi\.nvidia_smi_gpu_utilization_(GPU-[0-9a-f-]{36})", re.ASCII)
CONTAINER_STATE_RE = re.compile(r"docker_local\.container_([\w.-]+)_state", re.ASCII)
USER_CPU_RE = re.compile(r"user\.([a-z_][\w-]*)_cpu_utilization", re.ASCII)
ALLMETRICS_FILTER = ("disk_space.* disk.* docker_local.container_*_state "
                     "nvidia_smi.*_frame_buffer_memory_usage nvidia_smi.nvidia_smi_gpu_frame_buffer_memory_usage_*")
# "Stopped": no value for longer than this many collection intervals, and at least this many seconds (a 1 s
# chart skips a few collections on a loaded machine without having stopped).
STALE_INTERVALS = 5
STALE_MIN_S = 30
ALARM_STATES = ("WARNING", "CRITICAL")
LOG_WINDOW = 24 * 3600
LOG_MAX = 100

SYSTEM_CHARTS = {"cpu": "system.cpu", "load": "system.load", "ram": "system.ram", "io": "system.io",
                 "net": "system.net", "mem_available": "mem.available"}
SWAP_CHART = "mem.swap"


def freshness(raw: Any, update_every: Any, now: float) -> tuple[int | None, bool]:
    """Netdata's time of a chart's last value → ``(updated, stale)``. ``0`` is Netdata's "never collected"
    (no time, stale); a missing or non-numeric value is an age Netdata did not give (no time, not claimed
    stale)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None, False
    if raw <= 0:
        return None, True
    t = int(raw)
    return t, now - t > stale_after(update_every)


def stale_after(update_every: Any) -> int:
    """Seconds without a value after which a chart collected every ``update_every`` s counts as stopped."""
    try:
        every = max(1, int(update_every or 1))
    except (TypeError, ValueError):
        every = 1
    return max(STALE_MIN_S, STALE_INTERVALS * every)


def _clean_title(title: str, cid: str) -> str:
    """Netdata titles end in `` (<chart id>)`` and escape ``%`` as ``%%``."""
    title = (title or "").replace("%%", "%")
    suffix = f" ({cid})"
    return title[: -len(suffix)] if title.endswith(suffix) else title


def iface_charted(cid: str, c: dict, extra: list[str]) -> bool:
    """An allowed ``net.<name>`` chart is kept when it is the interface's bandwidth chart and Netdata labels
    the interface ``real`` (it calls bridges, veth, tunnels, VPNs and docker0 ``virtual``), or ``extra``
    (``[netdata] interfaces``) names it."""
    if c.get("context") != "net.net":
        return False
    labels = c.get("chart_labels")
    return (isinstance(labels, dict) and labels.get("interface_type") == "real") or cid[len("net."):] in extra


def compact_chart_list(content: bytes) -> dict[str, dict]:
    """Parse ``/api/v1/charts`` (≈4 MB here) and keep only allow-listed charts. Executor."""
    doc = json.loads(content)
    extra = config.value("netdata.interfaces")
    out: dict[str, dict] = {}
    for cid, c in (doc.get("charts") or {}).items():
        if not chart_allowed(cid) or not isinstance(c, dict):
            continue
        if cid.startswith("net.") and not iface_charted(cid, c, extra):
            continue
        dims = c.get("dimensions") or {}
        out[cid] = {
            "title": _clean_title(c.get("title", ""), cid),
            "units": c.get("units", ""),
            "update_every": int(c.get("update_every") or 1),
            "labels": [d.get("name", k) for k, d in dims.items()],
            "chart_labels": c.get("chart_labels") or {},
            "last_entry": c.get("last_entry"),
        }
    return out


def shape_data(cid: str, meta: dict, j: dict, now: float, charts_at: float) -> dict:
    """Netdata jsonwrap → ``ChartData``: rows oldest first, labels without "time", ``updated``/``stale``
    from the answer's ``last_entry`` (else the chart list's, measured when the list was read)."""
    res = j.get("result") or {}
    labels = list(res.get("labels") or [])
    if labels and labels[0] == "time":
        labels = labels[1:]
    rows = res.get("data") or []
    if len(rows) > 1 and rows[0][0] > rows[-1][0]:
        rows = rows[::-1]
    out = {
        "id": cid, "title": meta["title"], "units": meta["units"], "labels": labels, "data": rows,
        "update_every": int(j.get("view_update_every") or j.get("update_every") or meta["update_every"]),
        "after": int(j.get("after", 0)), "before": int(j.get("before", 0)),
    }
    return {**out, **_chart_age(meta, j.get("last_entry", None), now, charts_at)}


def _chart_age(meta: dict, raw: Any, now: float, charts_at: float) -> dict:
    """``updated``/``stale`` of one chart: from ``raw`` (an answer read now) when it is a number, else from
    the chart list's ``last_entry`` against the time that list was read. Collection interval: the chart's."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        updated, stale = freshness(raw, meta.get("update_every"), now)
    else:
        updated, stale = freshness(meta.get("last_entry"), meta.get("update_every"), charts_at)
    return {"updated": updated, "stale": stale}


def shape_alarm(a: dict) -> dict:
    return {"id": int(a.get("id", 0)), "name": a.get("name", ""), "chart": a.get("chart", ""),
            "status": a.get("status", ""), "value": a.get("value_string"),
            "info": a.get("summary") or a.get("info") or "", "since": int(a.get("last_status_change") or 0)}


def shape_event(e: dict) -> dict:
    return {"unique_id": int(e.get("unique_id", 0)), "name": e.get("name", ""), "chart": e.get("chart", ""),
            "when": int(e.get("when") or 0), "status": e.get("status", ""), "old_status": e.get("old_status", ""),
            "value": e.get("value_string"), "info": e.get("summary") or e.get("info") or ""}


def _relevant(e: dict) -> bool:
    return e.get("status") in ALARM_STATES or e.get("old_status") in ALARM_STATES


def nvml_gpus() -> list[dict] | None:
    """[{index, uuid, name, mem_total}] from NVML, or None. Blocking: run in the executor."""
    try:
        import pynvml
        pynvml.nvmlInit()  # reference counted; paired with the shutdown below
    except Exception as e:
        log.info("NVML unavailable: %s", e)
        return None
    try:
        out = []
        for i in range(pynvml.nvmlDeviceGetCount()):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            uuid, name = pynvml.nvmlDeviceGetUUID(h), pynvml.nvmlDeviceGetName(h)
            out.append({"index": i,
                        "uuid": uuid.decode() if isinstance(uuid, bytes) else uuid,
                        "name": name.decode() if isinstance(name, bytes) else name,
                        "mem_total": int(pynvml.nvmlDeviceGetMemoryInfo(h).total)})
        return out
    except Exception as e:
        log.warning("NVML query failed: %s", e)
        return None
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:
            pass


def _gpu_charts(uuid: str, charts: dict[str, dict]) -> dict[str, str]:
    """A GPU's chart ids, in the naming form ``charts`` (Netdata's list) uses; the old form when neither is
    there."""
    hexpart = uuid[4:] if uuid[:4].lower() == "gpu-" else uuid
    v2 = "nvidia_smi.nvidia_smi_gpu_{}_GPU-" + hexpart.lower()
    if v2.format("utilization") in charts:
        return {"util": v2.format("utilization"), "mem": v2.format("frame_buffer_memory_usage"),
                "temp": v2.format("temperature"), "power": v2.format("power_draw")}
    p = f"nvidia_smi.gpu_{uuid.lower()}_"
    return {"util": p + "gpu_utilization", "mem": p + "frame_buffer_memory_usage",
            "temp": p + "temperature", "power": p + "power_draw"}


# --- the service --------------------------------------------------------------------

class Netdata:
    def __init__(self, base_url: str | None = None, *, transport: httpx.AsyncBaseTransport | None = None,
                 gpu_probe: Callable[[], list[dict] | None] | None = nvml_gpus,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        url = (base_url or config.value("netdata.url") or DEFAULT_URL).strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise ValueError("netdata.url must be an http(s) URL")
        self.base_url = url
        self._transport = transport
        self._gpu_probe = gpu_probe
        self._gpus: list[dict] | None = None  # static hardware: probed once successfully
        self._clock = clock
        self.wall = wall                      # Unix time, for the age of Netdata's last values
        self._charts_at = 0.0                 # wall time the cached chart list was read
        self._client: httpx.AsyncClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._charts: tuple[float, dict[str, dict]] | None = None
        self._catalog: tuple[float, dict, float] | None = None   # (built, catalog, wall time it is current until)
        self._alarms: tuple[float, dict] | None = None
        self.health = True                    # False: Netdata's alarms are switched off (read with ``alarms()``)
        self._log: list[dict] = []            # relevant events, newest first
        self._log_last: int | None = None     # highest unique_id seen
        self.upstream_requests = 0            # for tests
        self._failing: str | None = None      # the failure logged last, so a machine without Netdata logs it once

    # -- plumbing --
    def _ensure(self) -> httpx.AsyncClient:
        """The client, semaphore and locks belong to one event loop; rebuild them on another
        (only happens when requests are served without the lifespan, e.g. bare TestClient)."""
        loop = asyncio.get_running_loop()
        if self._client is None or self._loop is not loop:
            self._client = httpx.AsyncClient(
                base_url=self.base_url, timeout=TIMEOUT, transport=self._transport, trust_env=False,
                follow_redirects=False, headers={"Accept-Encoding": "identity"},  # loopback: skip gzip
                limits=httpx.Limits(max_connections=MAX_CONCURRENT, max_keepalive_connections=MAX_CONCURRENT))
            self._sem = asyncio.Semaphore(MAX_CONCURRENT)
            self._charts_lock = asyncio.Lock()
            self._catalog_lock = asyncio.Lock()
            self._alarms_lock = asyncio.Lock()
            self._loop = loop
        return self._client

    async def start(self) -> None:
        self._ensure()

    async def close(self) -> None:
        client, self._client, self._loop = self._client, None, None
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass

    async def _get(self, path: str, params: dict[str, Any]) -> httpx.Response:
        """``path`` is always a constant from this module; ``params`` validated values."""
        client = self._ensure()
        async with self._sem:
            self.upstream_requests += 1
            try:
                r = await client.get(path, params=params)
                self._failing = None
                return r
            except httpx.HTTPError as e:
                if type(e).__name__ != self._failing:
                    log.warning("netdata %s: %s", path, type(e).__name__)
                self._failing = type(e).__name__
                raise NetdataUnreachable(str(e)) from e

    async def _get_json(self, path: str, params: dict[str, Any]) -> Any:
        r = await self._get(path, params)
        if r.status_code != 200:
            raise NetdataUnreachable(f"netdata {path}: HTTP {r.status_code}")
        try:
            return r.json()
        except ValueError as e:
            raise NetdataUnreachable(f"netdata {path}: bad JSON") from e

    # -- chart list --
    async def charts(self) -> dict[str, dict]:
        """Allow-listed charts that exist in Netdata, with title/units/labels. Cached 60 s."""
        self._ensure()
        c = self._charts
        if c and self._clock() - c[0] < CHARTS_TTL:
            return c[1]
        async with self._charts_lock:
            c = self._charts
            if c and self._clock() - c[0] < CHARTS_TTL:
                return c[1]
            r = await self._get("/api/v1/charts", {})
            read_at = self.wall()
            if r.status_code != 200:
                raise NetdataUnreachable(f"netdata charts: HTTP {r.status_code}")
            try:
                charts = await asyncio.get_running_loop().run_in_executor(None, compact_chart_list, r.content)
            except ValueError as e:
                raise NetdataUnreachable("netdata charts: bad JSON") from e
            self._charts, self._charts_at = (self._clock(), charts), read_at
            return charts

    # -- data --
    @staticmethod
    def effective_points(after: int, before: int, points: int, update_every: int, now: int) -> int:
        """Points to ask Netdata for: at least 2 collected values per point.

        Netdata groups only when duration/points ≥ 2; otherwise (e.g. 600 points over
        15 min = 1.5 s) it returns every raw 1 s row, and on a loaded machine ~20 % of
        tier-0 rows can be null (collection skips) → charts full of holes. Measured:
        900 s × 600 points → 900 rows, 209 null; × 450 → 450 rows, 0 null.
        """
        dur = _resolve(before, now) - _resolve(after, now)
        return max(1, min(points, dur // (2 * max(1, update_every))))

    async def data(self, ids: list[str], after: int, before: int, points: int, group: str) -> dict:
        """``ids`` must come from ``parse_charts`` and the range from ``validate_range``."""
        assert all(chart_allowed(c) for c in ids) and group in GROUPS and 1 <= points <= MAX_POINTS
        known = await self.charts()
        out: dict[str, dict] = {}
        errors: dict[str, str] = {}
        todo = []
        for cid in ids:
            if cid in known:
                todo.append(cid)
            else:
                errors[cid] = "unknown chart"
        now = int(time.time())

        async def one(cid: str) -> None:
            meta = known[cid]
            pts = self.effective_points(after, before, points, int(meta.get("update_every") or 1), now)
            params = {"chart": cid, "after": after, "before": before, "points": pts, "group": group,
                      "format": "json", "options": "jsonwrap"}
            try:
                r = await self._get("/api/v1/data", params)
            except NetdataUnreachable:
                errors[cid] = "netdata unreachable"
                return
            if r.status_code == 404:  # the chart exists (checked above): no data in that range
                out[cid] = {"id": cid, "title": meta["title"], "units": meta["units"],
                            "labels": meta["labels"], "data": [], "update_every": meta["update_every"],
                            "after": _resolve(after, now), "before": _resolve(before, now),
                            **_chart_age(meta, None, self.wall(), self._charts_at)}
                return
            if r.status_code != 200:
                errors[cid] = f"netdata HTTP {r.status_code}"
                return
            try:
                out[cid] = shape_data(cid, meta, r.json(), self.wall(), self._charts_at)
            except (ValueError, KeyError, TypeError, IndexError):
                errors[cid] = "bad netdata response"

        await asyncio.gather(*(one(c) for c in todo))
        if todo and not out and all(errors.get(c) == "netdata unreachable" for c in todo):
            raise NetdataUnreachable("all chart queries failed")
        return {"charts": {c: out[c] for c in ids if c in out}, "errors": errors}

    # -- alarms --
    async def alarms(self) -> dict:
        self._ensure()
        a = self._alarms
        if a and self._clock() - a[0] < ALARMS_TTL:
            return a[1]
        async with self._alarms_lock:
            a = self._alarms
            if a and self._clock() - a[0] < ALARMS_TTL:
                return a[1]
            active_doc = await self._get_json("/api/v1/alarms", {"active": "true"})
            now = int(active_doc.get("now") or time.time())
            latest = active_doc.get("latest_alarm_log_unique_id")
            await self._update_log(latest if isinstance(latest, int) else None)
            active = [shape_alarm(x) for x in (active_doc.get("alarms") or {}).values()
                      if x.get("status") in ALARM_STATES]
            active.sort(key=lambda x: (x["status"] != "CRITICAL", -x["since"], x["name"]))
            cutoff = now - LOG_WINDOW
            self._log = [e for e in self._log if e["when"] >= cutoff][:LOG_MAX]
            result = {"ts": now, "active": active, "log": list(self._log),
                      "counts": {"warning": sum(x["status"] == "WARNING" for x in active),
                                 "critical": sum(x["status"] == "CRITICAL" for x in active)}}
            self.health = active_doc.get("status") is not False
            self._alarms = (self._clock(), result)
            return result

    async def _update_log(self, latest: int | None) -> None:
        """Full log on first use (or when Netdata's ids went backwards: restart/reset), else
        only the entries after the last unique id we have seen."""
        if self._log_last is not None and latest is not None and latest == self._log_last:
            return
        full = self._log_last is None or latest is None or latest < self._log_last
        params = {} if full else {"after": self._log_last}
        entries = await self._get_json("/api/v1/alarm_log", params)
        if not isinstance(entries, list):
            raise NetdataUnreachable("netdata alarm_log: unexpected shape")
        new = [shape_event(e) for e in entries if isinstance(e, dict) and _relevant(e)]
        ids = [int(e.get("unique_id", 0)) for e in entries if isinstance(e, dict)]
        if full:
            self._log = []
        seen = {e["unique_id"] for e in self._log}
        merged = [e for e in new if e["unique_id"] not in seen] + self._log
        merged.sort(key=lambda e: (-e["when"], -e["unique_id"]))
        self._log = merged[:LOG_MAX]
        self._log_last = max([*ids, latest or 0, 0 if full else (self._log_last or 0)])

    # -- catalog --
    async def _gpu_list(self) -> list[dict] | None:
        if self._gpus is None and self._gpu_probe is not None:
            gpus = await asyncio.get_running_loop().run_in_executor(None, self._gpu_probe)
            if gpus:
                self._gpus = gpus
        return self._gpus

    async def catalog(self) -> dict:
        self._ensure()
        c = self._catalog
        if self._catalog_valid(c):
            return c[1]
        async with self._catalog_lock:
            c = self._catalog
            if self._catalog_valid(c):
                return c[1]
            charts = await self.charts()
            latest = await self._get_json("/api/v1/allmetrics", {"format": "json", "filter": ALLMETRICS_FILTER})
            read_at = self.wall()
            gpus = await self._gpu_list()
            latest = latest if isinstance(latest, dict) else {}
            result = build_catalog(charts, latest, gpus, now=read_at, charts_at=self._charts_at)
            self._catalog = (self._clock(), result, catalog_fresh_until(charts, latest, read_at))
            return result

    def _catalog_valid(self, c: tuple | None) -> bool:
        """The cached catalog serves for ``CATALOG_TTL``, but not past the moment one of its disks or mounts that
        was current when read would count as stopped: from then on only a new allmetrics read can tell."""
        return c is not None and self._clock() - c[0] < CATALOG_TTL and self.wall() <= c[2]


def _dim_values(latest: dict, cid: str) -> dict[str, float]:
    dims = ((latest.get(cid) or {}).get("dimensions") or {})
    out = {}
    for k, d in dims.items():
        v = d.get("value") if isinstance(d, dict) else None
        if isinstance(v, (int, float)):
            out[k] = float(v)
    return out


def catalog_fresh_until(charts: dict[str, dict], latest: dict, read_at: float) -> float:
    """The last wall time at which every disk and mount that allmetrics (read at ``read_at``) gave as current
    still is: its last value plus ``stale_after``. Ages that came from the chart list instead (no
    ``last_updated``) do not shorten it: a new allmetrics read would not change them."""
    until = float("inf")
    for cid, meta in charts.items():
        if not cid.startswith(("disk.", "disk_space.")):
            continue
        entry = latest.get(cid)
        raw = entry.get("last_updated") if isinstance(entry, dict) else None
        t, stale = freshness(raw, meta.get("update_every"), read_at)
        if t is not None and not stale:
            until = min(until, t + stale_after(meta.get("update_every")))
    return until


def _latest_age(charts: dict[str, dict], latest: dict, cid: str, now: float, charts_at: float) -> dict:
    """A catalog chart's ``updated``/``stale``: allmetrics' ``last_updated`` (read with the values), else the
    chart list's ``last_entry``."""
    entry = latest.get(cid)
    raw = entry.get("last_updated") if isinstance(entry, dict) else None
    return _chart_age(charts[cid], raw, now, charts_at)


def build_catalog(charts: dict[str, dict], latest: dict, gpus: list[dict] | None, *,
                  now: float | None = None, charts_at: float | None = None) -> dict:
    """Pure: chart list (allow-listed) + allmetrics values + NVML GPUs → ``Catalog``. ``now``: the wall
    time allmetrics was read; ``charts_at``: the time the chart list was read (both default to now)."""
    now = time.time() if now is None else now
    charts_at = now if charts_at is None else charts_at
    # GPUs: NVML gives index/name/memory; without NVML fall back to Netdata's chart labels.
    gpu_out = []
    if gpus:
        for g in sorted(gpus, key=lambda g: g["index"]):
            gpu_out.append({"index": g["index"], "uuid": g["uuid"], "name": g["name"],
                            "mem_total": int(g["mem_total"]), "charts": _gpu_charts(g["uuid"], charts)})
    else:
        seen: set[str] = set()
        for cid in sorted(charts):
            m = GPU_CHART_RE.fullmatch(cid) or GPU_CHART_RE_V2.fullmatch(cid)
            if not m:
                continue
            lab = charts[cid]["chart_labels"]
            uuid = lab.get("uuid") or m.group(1).upper()
            if uuid.lower() in seen:
                continue
            seen.add(uuid.lower())
            gc = _gpu_charts(uuid, charts)
            fb = _dim_values(latest, gc["mem"])
            unit = UNIT_BYTES.get((charts.get(gc["mem"]) or {}).get("units", ""), 1)
            try:
                index = int(lab.get("index", -1))
            except ValueError:
                index = -1
            gpu_out.append({"index": index, "uuid": uuid, "name": lab.get("product_name", ""),
                            "mem_total": int(sum(fb.values()) * unit), "charts": gc})
        gpu_out.sort(key=lambda g: g["index"])

    disks = []
    for cid in charts:
        if not cid.startswith("disk."):
            continue
        dev = cid[len("disk."):]
        if re.fullmatch(r"dm-0(-\w+)?", dev, re.ASCII):
            label = "root"
        else:
            label = charts[cid]["chart_labels"].get("device") or dev
        disks.append({"id": cid, "label": label, **_latest_age(charts, latest, cid, now, charts_at)})
    disks.sort(key=lambda d: (d["id"].startswith("disk.dm-"), d["id"]))

    mounts = []
    for cid in charts:
        if not cid.startswith("disk_space."):
            continue
        unit = UNIT_BYTES.get(charts[cid]["units"], 1 << 30)
        v = _dim_values(latest, cid)
        used, avail = v.get("used", 0.0), v.get("avail", 0.0)
        total = used + avail + v.get("reserved_for_root", 0.0)
        mounts.append({"id": cid, "mount": cid[len("disk_space."):], "total": int(total * unit),
                       "used": int(used * unit), "avail": int(avail * unit),
                       **_latest_age(charts, latest, cid, now, charts_at), "source": "netdata"})
    mounts.sort(key=lambda m: m["mount"])

    ifaces = sorted(({"id": cid, "name": cid[len("net."):]} for cid in charts if cid.startswith("net.")),
                    key=lambda i: i["name"])

    containers = []
    for cid in charts:
        m = CONTAINER_STATE_RE.fullmatch(cid)
        if not m:
            continue
        name = m.group(1)
        v = _dim_values(latest, cid)
        state = max(v, key=v.get) if v and max(v.values()) > 0 else "unknown"
        cc = {}
        for key, suffix in (("cpu", "cpu"), ("mem", "mem_usage"), ("net", "net_eth0"), ("io", "io")):
            if f"cgroup_{name}.{suffix}" in charts:
                cc[key] = f"cgroup_{name}.{suffix}"
        containers.append({"name": name, "state": state, "charts": cc})
    containers.sort(key=lambda c: c["name"].lower())

    users = []
    for cid in charts:
        m = USER_CPU_RE.fullmatch(cid)
        if not m:
            continue
        name = m.group(1)
        uc = {"cpu": cid, "mem": f"user.{name}_mem_usage", "io": f"user.{name}_disk_physical_io"}
        if uc["mem"] in charts and uc["io"] in charts:
            users.append({"name": name, "charts": uc})
    users.sort(key=lambda u: u["name"])

    system = dict(SYSTEM_CHARTS)
    if SWAP_CHART in charts:     # Netdata has no swap chart on a machine without swap
        system["swap"] = SWAP_CHART
    return {"ts": int(now), "gpus": gpu_out, "disks": disks, "mounts": mounts, "ifaces": ifaces,
            "containers": containers, "users": users, "system": system}


def get_netdata(app) -> Netdata:
    nd = getattr(app.state, "netdata", None)
    if nd is None:
        nd = app.state.netdata = Netdata()
    return nd
