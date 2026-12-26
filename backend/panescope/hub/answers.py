"""What the hub's collector accepts from a machine: pure checks, nothing here asks anything.

A member is not trusted. ``summary`` and ``decisions`` read the bytes of its two answers
(``GET /api/system/summary``, ``GET /api/decisions/open``) and build a new object from the fields they
know, each checked for its type and range. A field nobody knows is dropped (a newer patch release may
add some). A known one that is missing or wrong refuses the whole answer (``BadAnswer``): half a lie is
not worth showing. Text stays text, script in it included: the pages render it as text and never as
markup; in the summary characters that do not print (control, bidi, lone surrogates) become U+FFFD, and
a decision with one of those that ``decisions/schema.py`` refuses is no decision.
"""
from __future__ import annotations

import json

from ..config import REFUSE_GROUPS
from ..decisions import schema
from .passthrough import BadAnswer

MAX_BYTES = 2**64           # of memory or disk: a network mount may say 8 EiB (2**63)
MAX_TIME = 2**53            # a Unix time the browser holds exactly
MAX_COUNT = 1_000_000
MAX_NAME = 256
MAX_GPUS = 64
MAX_DISKS = 16
MAX_SILENT = 64             # more are cut, ``count`` still has them
MAX_ENTRIES = 200           # as ``store.OPEN_MAX``


def _constant(name: str):
    raise ValueError(name)                # NaN and Infinity are not JSON


def parse(body: bytes) -> dict:
    try:
        doc = json.loads(body.decode("utf-8"), parse_constant=_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BadAnswer("not JSON") from None
    if not isinstance(doc, dict):
        raise BadAnswer("not an object")
    return doc


def _get(d, key: str):
    if not isinstance(d, dict) or key not in d:
        raise BadAnswer(f"no {key}")
    return d[key]


def _num(d: dict, key: str, lo: float, hi: float, *, none: bool = False, whole: bool = True):
    v = _get(d, key)
    if v is None and none:
        return None
    if isinstance(v, bool) or not isinstance(v, int if whole else (int, float)) or not lo <= v <= hi:
        raise BadAnswer(f"{key} is not a number in its range")
    return v


def _text(v, what: str) -> str:
    if not isinstance(v, str) or len(v) > MAX_NAME:
        raise BadAnswer(f"{what} is not a short text")
    return "".join(c if c.isprintable() else "\ufffd" for c in v)


def _list(v, what: str, most: int | None) -> list:
    if not isinstance(v, list) or (most is not None and len(v) > most):
        raise BadAnswer(f"{what} is not a list of at most {most}")
    return v


def _once(rows: list, key: str) -> list:
    """``rows``, or ``BadAnswer`` when two of them have the same ``key``: the page tells them apart by it."""
    if len({r[key] for r in rows}) != len(rows):
        raise BadAnswer(f"the same {key} twice")
    return rows


def _refuses(doc: dict) -> list[str]:
    """The groups the machine says it refuses, of the ones that exist."""
    got = [_text(g, "a refused group") for g in _list(_get(doc, "refuses"), "refuses", 32)]
    return [g for g in sorted(REFUSE_GROUPS) if g in got]


# --- the summary (its shape: ``system/summary.py``) --------------------------------------------

def _cpu(d) -> dict | None:
    if d is None:
        return None
    load = [_num({"load": x}, "load", 0, MAX_COUNT, whole=False) for x in _list(_get(d, "load"), "load", 3)]
    if len(load) != 3:
        raise BadAnswer("load is not three numbers")
    return {"percent": _num(d, "percent", 0, 100, none=True, whole=False),
            "cores": _num(d, "cores", 1, MAX_COUNT, none=True), "load": load}


def _sizes(d, *keys: str) -> dict:
    out = {k: _num(d, k, 0, MAX_BYTES) for k in ("total", *keys)}
    if out["used"] > out["total"]:
        raise BadAnswer("more is used than there is")
    return out


def _gpu(d) -> dict:
    return {"index": _num(d, "index", 0, 1023), "name": _text(_get(d, "name"), "a GPU's name"),
            "util": _num(d, "util", 0, 100, none=True), "mem_used": _num(d, "mem_used", 0, MAX_BYTES, none=True),
            "mem_total": _num(d, "mem_total", 0, MAX_BYTES, none=True), "temp": _num(d, "temp", -100, 1000, none=True)}


def _disks(d) -> dict | None:
    if d is None:
        return None
    rows = [{"mount": _text(_get(r, "mount"), "a mount"), **_sizes(r, "used", "free"),
             "updated": _num(r, "updated", 0, MAX_TIME)} for r in _list(_get(d, "fullest"), "fullest", MAX_DISKS)]
    silent = [_text(m, "a mount") for m in _list(_get(d, "silent"), "silent", None)[:MAX_SILENT]]
    return {"count": _num(d, "count", 0, MAX_COUNT), "fullest": _once(rows, "mount"), "silent": silent}


def _alarms(d) -> dict:
    state = _get(d, "state")
    if state not in ("ok", "none", "no-answer"):
        raise BadAnswer("alarms has another state")
    counts = ("critical", "warning", "muted")
    return {"state": state, **{k: _num(d, k, 0, MAX_COUNT) if state == "ok" else None for k in counts}}


def summary(doc: dict) -> dict:
    """The machine's summary, rebuilt; ``sessions`` is absent when the machine refuses that group."""
    memory, gpus, refuses = _get(doc, "memory"), _get(doc, "gpus"), _refuses(doc)
    out = {"ts": _num(doc, "ts", 0, MAX_TIME), "cpu": _cpu(_get(doc, "cpu")),
           "memory": None if memory is None else _sizes(memory, "used", "available"),
           "gpus": None if gpus is None else _once([_gpu(g) for g in _list(gpus, "gpus", MAX_GPUS)], "index"),
           "disks": _disks(_get(doc, "disks")), "alarms": _alarms(_get(doc, "alarms")), "refuses": refuses}
    if "sessions" not in refuses:
        out["sessions"] = _num(doc, "sessions", 0, MAX_COUNT, none=True)
    return out


# --- the open decisions (their shape: ``decisions/store.py``, ``list_open``) ----------------------

def _entry(d) -> dict:
    """One open decision, risk or flag. What the machine calls ``machine`` is who posted it there, as the
    machine says: it leaves here as ``posted_by`` and never as a machine of the hub's."""
    if not isinstance(d, dict):
        raise BadAnswer("an entry is not an object")
    try:
        kind = schema.kind_of({"kind": _get(d, "kind")})
        if _get(d, "status") != "open":
            raise BadAnswer("an entry that is not open")
        asked, folder, poster = _get(d, "asked_by"), _get(d, "folder"), _get(d, "machine")
        out = {"id": schema.check_id(_get(d, "id")), "kind": kind, "status": "open",
               "created": schema._time(_get(d, "created"), "created"),
               "asked_by": {k: schema._text(_get(asked, k), k, schema.ASKER_MAX, multiline=False)
                            for k in ("phase", "step")},
               "folder": None if folder is None else schema.check_folder(folder),
               "posted_by": None if poster is None else schema.check_machine(poster)}
        if kind != "flag":
            return {**out, "question": schema._text(_get(d, "question"), "question", schema.QUESTION_MAX)}
        sha = _get(d, "sha256")
        if not isinstance(sha, str) or not schema.SHA_RE.fullmatch(sha):
            raise BadAnswer("sha256 is not one")
        return {**out, "chosen": schema._text(_get(d, "chosen"), "chosen", schema.QUESTION_MAX),
                "why": schema._text(_get(d, "why"), "why", schema.WHY_MAX), "sha256": sha,
                "expires": schema._time(_get(d, "expires"), "expires")}
    except schema.Invalid as e:                # its messages name fields, never values
        raise BadAnswer(str(e)) from None


def decisions(doc: dict) -> dict:
    """``{"entries", "more", "refuses"}``; the same id twice refuses the answer (an answer to it would
    not say which was meant)."""
    entries = [_entry(e) for e in _list(_get(doc, "entries"), "entries", MAX_ENTRIES)]
    if len({e["id"] for e in entries}) != len(entries):
        raise BadAnswer("an id twice")
    return {"entries": entries, "more": _num(doc, "more", 0, MAX_COUNT), "refuses": _refuses(doc)}
