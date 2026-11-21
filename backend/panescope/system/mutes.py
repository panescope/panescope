"""Alarm mutes: kept for the whole instance, so every browser and phone agrees.

* File: ``<state_dir>/alarm-mutes.json`` (no config key of its own), ``{"v": 1, "mutes": [...]}``;
  one mute is ``{"name", "chart", "until", "at"}``. An alarm is matched by its Netdata name and
  chart, because Netdata's numeric id changes. ``until`` is a Unix time, or ``null`` for "until
  unmuted".
* Written atomically (the overrides store's writer). Expired mutes are ignored on read and
  dropped on the next write.
* A file that cannot be read or parsed, is larger than ``MAX_BYTES``, holds more than ``MAX_MUTES``
  entries or has a format other than ``"v": 1`` means no mutes and a warning on the alarms answer,
  never a failed alarms call. The next mute or unmute keeps the broken file beside the new one
  (``alarm-mutes.json.broken``) instead of overwriting it silently.
"""
from __future__ import annotations

import json
import logging
import os
import stat
import threading
import time
from pathlib import Path

from .. import config
from ..projects.overrides import _atomic_write

log = logging.getLogger("panescope.system.mutes")

FILE_NAME = "alarm-mutes.json"
DURATIONS = {"1h": 3600, "8h": 8 * 3600, "1d": 86400}   # None = until unmuted
MAX_MUTES = 200
MAX_LEN = 255
FORMAT = 1
MAX_TIME = 2**53              # a Unix time the browser holds exactly
MAX_BYTES = 2 * 1024 * 1024   # MAX_MUTES entries with the longest escaped names fit well inside
_lock = threading.Lock()
_warned: str | None = None   # the last warning logged, so a broken file is logged once, not per poll


def now() -> float:
    return time.time()


def state_path() -> Path:
    return config.state_dir() / FILE_NAME


def valid_text(s: object) -> bool:
    """Printable text, 1 to 255 long: no control, format (bidi), separator or unassigned
    character; the plain space is the only blank allowed (``str.isprintable``)."""
    return isinstance(s, str) and 0 < len(s) <= MAX_LEN and s.isprintable()


def _stamp(v: object) -> bool:
    """A Unix time the browser holds exactly: an int (not a bool), 0 to 2**53."""
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_TIME


def _entry(m: object) -> dict | None:
    if not isinstance(m, dict) or not valid_text(m.get("name")) or not valid_text(m.get("chart")):
        return None
    until, at = m.get("until"), m.get("at", 0)
    if until is not None and not _stamp(until):
        return None
    if not _stamp(at):
        at = 0
    return {"name": m["name"], "chart": m["chart"], "until": until, "at": at}


def _read_capped(path: Path) -> bytes | None:
    """The file's bytes, or None when it is larger than ``MAX_BYTES``. Opened without blocking, so
    a FIFO in its place cannot hang the call; anything but a regular file is an ``OSError``."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(0, "not a regular file")
        chunks, left = [], MAX_BYTES + 1
        while left > 0:
            b = os.read(fd, min(left, 1 << 16))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        raw = b"".join(chunks)
        return None if len(raw) > MAX_BYTES else raw
    finally:
        os.close(fd)


def _read(path: Path) -> tuple[list[dict], str | None]:
    """(entries that fit, a warning); expired ones are still in the list. No content of the file
    raises: anything this module could not have written is a warning."""
    try:
        raw = _read_capped(path)
    except FileNotFoundError:
        return [], None
    except OSError as e:
        return [], f"the alarm mutes file {path} cannot be read ({e.strerror or e}); no alarm is muted"
    if raw is None:
        return [], f"the alarm mutes file {path} is larger than {MAX_BYTES} bytes; no alarm is muted"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError, MemoryError):   # UnicodeDecodeError is a ValueError
        return [], f"the alarm mutes file {path} is not valid JSON; no alarm is muted"
    if not isinstance(data, dict) or not isinstance(data.get("mutes"), list):
        return [], f"the alarm mutes file {path} has an unexpected shape; no alarm is muted"
    v = data.get("v")
    if isinstance(v, bool) or v != FORMAT:
        return [], f"the alarm mutes file {path} has a format this version does not know; no alarm is muted"
    if len(data["mutes"]) > MAX_MUTES:
        return [], f"the alarm mutes file {path} holds more than {MAX_MUTES} mutes; no alarm is muted"
    out, seen = [], set()
    for m in data["mutes"]:
        e = _entry(m)
        if e and (e["name"], e["chart"]) not in seen:
            seen.add((e["name"], e["chart"]))
            out.append(e)
    return out, None


def _live(entries: list[dict], t: float) -> list[dict]:
    return [m for m in entries if m["until"] is None or m["until"] > t]


def load(path: Path | None = None) -> tuple[list[dict], str | None]:
    """The mutes in force now, and a warning when the file is broken (logged once)."""
    global _warned
    entries, warning = _read(path or state_path())
    if warning and warning != _warned:
        log.warning("%s", warning)
    _warned = warning
    return _live(entries, now()), warning


def _write(path: Path, entries: list[dict]) -> None:
    body = json.dumps({"v": FORMAT, "mutes": entries}, indent=1, sort_keys=True).encode() + b"\n"
    _atomic_write(path, body)


def _change(path: Path | None, fn) -> list[dict]:
    path = path or state_path()
    with _lock:
        entries, warning = _read(path)
        if warning:
            try:
                os.replace(path, path.with_name(path.name + ".broken"))
                log.warning("kept the broken alarm mutes file as %s.broken", path.name)
            except OSError as e:
                log.warning("could not keep the broken alarm mutes file aside: %s", e)
        live = _live(entries, now())
        live = fn(live)
        _write(path, live)
        return live


class TooMany(Exception):
    pass


def mute(name: str, chart: str, duration: str | None, *, path: Path | None = None) -> list[dict]:
    """Mute (or re-mute with a new time) the alarm ``name`` on ``chart``; returns the mutes."""
    if not valid_text(name) or not valid_text(chart):
        raise ValueError("bad alarm name or chart")
    if duration is not None and duration not in DURATIONS:
        raise ValueError("bad duration")
    t = int(now())
    until = None if duration is None else t + DURATIONS[duration]

    def fn(live: list[dict]) -> list[dict]:
        rest = [m for m in live if (m["name"], m["chart"]) != (name, chart)]
        if len(rest) >= MAX_MUTES:
            raise TooMany(f"at most {MAX_MUTES} alarms can be muted")
        return [*rest, {"name": name, "chart": chart, "until": until, "at": t}]

    return _change(path, fn)


def unmute(name: str, chart: str, *, path: Path | None = None) -> list[dict]:
    """Remove the mute of ``name`` on ``chart`` (no error when there is none); returns the mutes."""
    return _change(path, lambda live: [m for m in live if (m["name"], m["chart"]) != (name, chart)])


def apply(result: dict, mutes: list[dict], warning: str | None) -> dict:
    """The alarms answer with the mutes laid over it: each active alarm gets ``mute`` (``null`` or
    ``{"until"}``), the counts leave muted alarms out and gain ``muted``; ``mutes`` lists every mute
    in force (also those of alarms that are not active now) and ``mutes_warning`` a broken file.
    ``result`` is the shared cached answer: it is copied, never changed."""
    by_key = {(m["name"], m["chart"]): m for m in mutes}
    active = []
    for a in result.get("active", []):
        m = by_key.get((a.get("name"), a.get("chart")))
        active.append({**a, "mute": {"until": m["until"]} if m else None})
    loud = [a for a in active if a["mute"] is None]
    counts = {"warning": sum(a["status"] == "WARNING" for a in loud),
              "critical": sum(a["status"] == "CRITICAL" for a in loud),
              "muted": len(active) - len(loud)}
    return {**result, "active": active, "counts": counts,
            "mutes": sorted(mutes, key=lambda m: (m["name"], m["chart"])), "mutes_warning": warning}
