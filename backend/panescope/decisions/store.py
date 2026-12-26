"""The backend's side of the decision files: list, read, and write the only answers.

Decision files are untrusted (agents write them): a malformed, oversized, foreign or linked file
is skipped with a log line and does not exist for the routes. An answer is written once:

1. the decision is loaded (with the SHA-256 of its bytes), the identity checked, the hash the page
   loaded compared (409 when the file changed), and the option checked against its posted options;
   the answer carries the option's label and the hash, so it is tied to what the user saw;
2. the record goes to ``audit.jsonl`` (append, fsync), so an answer never exists without it;
3. the answer is written to a temp file and hard-linked to ``<id>.answer.json``: the link is atomic
   and fails when the name exists, so a second answer is refused even in a race (409).

A crash between 2 and 3 leaves a record with no answer: the decision stays open and the record
matches nothing. The caller also logs the record to ``panescope.audit`` with the identity (D24).

A flag takes an objection in place of an answer, written the same way to the same file
name (``object``); an expired flag is refused (409) and left out of the list. Both writes hold the
directory's ``flock`` (``schema.locked``), as ``panescope decide withdraw`` does, so a post is never withdrawn
while it is being answered.

``post`` is the API's door for a new decision: the local command's code (``posting``) under the
same lock, with the per-machine caps. An answer given with a decisions certificate carries
``scope`` (``_scoped``), and the lists and ``get`` hand it on, so a machine's answer is never shown
as a person's.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import folders, posting, schema
from .schema import Invalid

log = logging.getLogger("panescope.decisions")

LIST_MAX = 500  # newest decision files looked at by the list
OPEN_MAX = 200           # entries in one answer of ``list_open``
OPEN_BYTES = 768 * 1024  # and their size as JSON (a hub reads at most 1 MiB)
_LOCK = threading.Lock()


class NotFound(Exception):
    pass


class BadOption(Exception):
    pass


class AlreadyAnswered(Exception):
    pass


class Expired(Exception):
    """A flag nobody objected to within FLAG_DAYS: accepted, no longer open."""


class WrongKind(Exception):
    """An answer to a flag, or an objection to a decision or a risk."""


class Changed(Exception):
    """The decision file is not the one the page loaded."""


class BadIdentity(Exception):
    """The gate's identity cannot be recorded (too long, control or format characters)."""


def _ids(d: Path, cap: bool = True) -> list[str]:
    try:
        names = os.listdir(d)
    except (FileNotFoundError, NotADirectoryError):
        return []
    ids = sorted((n[:-5] for n in names if n.endswith(".json") and schema.ID_RE.fullmatch(n[:-5])), reverse=True)
    return ids[:LIST_MAX] if cap else ids


def _unfiled() -> str | None:
    return schema.config.value("decisions.unfiled_folder")


def _load(d: Path, did: str) -> tuple[dict, str] | None:
    """(the decision, its hash), or None for a missing or skipped file. Any failure on one
    untrusted file is a skip with a log line, never an error for the whole list."""
    try:
        return schema.load_decision_hashed(d, did)
    except FileNotFoundError:
        return None
    except Invalid as e:
        log.warning("decision %s skipped: %s", did, e)
        return None
    except Exception as e:  # noqa: BLE001 - backstop: a bug in a validator must not take down the list
        log.warning("decision %s skipped: %s: %s", did, type(e).__name__, e)
        return None


def _state(d: Path, dec: dict, sha: str) -> tuple[str, dict | None]:
    """("open" | "answered" | "unverified", the answer or None)."""
    status, ans, problem = schema.answer_state(d, dec, sha)
    if problem:
        log.warning("answer %s not verified: %s", dec["id"], problem)
    return status, ans


def _pick(ans: dict, keys: tuple) -> dict:
    """An answer's summary: ``keys``, plus ``scope`` when it carries one (a machine's answer)."""
    return {k: ans[k] for k in keys + (("scope",) if "scope" in ans else ())}


def _row(dec: dict, sha: str, status: str, ans: dict | None, unfiled: str | None) -> dict:
    """One entry of a list."""
    kind, where = schema.kind_of(dec), folders.effective(dec, unfiled)
    if kind == "flag":
        return {"id": dec["id"], "kind": kind, "created": dec["created"], "asked_by": dec["asked_by"],
                "chosen": dec["chosen"], "why": dec["why"], "status": status, "sha256": sha, "folder": where,
                "machine": dec.get("machine"), "expires": schema.flag_expires(dec).isoformat(timespec="seconds"),
                "objection": None if ans is None else _pick(ans, ("identity", "at"))}
    return {"id": dec["id"], "kind": kind, "created": dec["created"], "question": dec["question"],
            "asked_by": dec["asked_by"], "status": status, "folder": where, "machine": dec.get("machine"),
            "answer": None if ans is None else _pick(ans, ("option", "label", "identity", "at"))}


def list_decisions(d: Path | None = None, folder: str | None = None, machine: object = folders.ANY) -> dict:
    """Decisions and risks in ``decisions`` (``open`` counts them), flags apart in ``flags``
    (``flags_open``); expired flags are left out. ``folder`` (normalized; None = all) and
    ``machine`` (a name; ``folders.ANY`` = every machine): only the decisions ``folders.shown``
    keeps, filtered before the LIST_MAX cap, so a folder keeps its older decisions however many
    other folders have. Each entry carries ``machine``: the name of the machine that posted it, or
    None for the server itself."""
    d = d or schema.decisions_dir()
    unfiled = _unfiled()
    home = folders.home_folder() if folder is not None else ""
    filtered = folder is not None or machine is not folders.ANY
    out, flags, kept = [], [], 0
    for did in _ids(d, cap=not filtered):
        got = _load(d, did)
        if got is None:
            continue
        dec, sha = got
        if filtered:
            if not folders.shown(dec, folder, home, unfiled, machine):
                continue
            kept += 1
            if kept > LIST_MAX:
                break
        status, ans = _state(d, dec, sha)
        if status != "expired":
            (flags if schema.kind_of(dec) == "flag" else out).append(_row(dec, sha, status, ans, unfiled))
    out.sort(key=lambda x: x["status"] != "open")  # stable: open first, each group newest first
    flags.sort(key=lambda x: x["status"] != "open")
    return {"decisions": out, "open": sum(x["status"] == "open" for x in out),
            "flags": flags, "flags_open": sum(x["status"] == "open" for x in flags)}


def list_open(d: Path | None = None) -> dict:
    """``{"entries", "more"}``: the open decisions, risks and flags together, newest first, each with the
    fields it has in ``list_decisions``; ``more`` counts the open ones left out past ``OPEN_MAX`` entries or
    ``OPEN_BYTES``. What a hub shows of this machine. Every file is looked at, however many newer ones there
    are; an answered one is passed over by its answer's name, unread, so the audit log is not searched."""
    d = d or schema.decisions_dir()
    unfiled, out, more, size = _unfiled(), [], 0, 0
    for did in _ids(d, cap=False):
        if os.path.lexists(schema.answer_path(d, did)):
            continue
        got = _load(d, did)
        if got is None:
            continue
        dec, sha = got
        status, _ = _state(d, dec, sha)
        if status != "open":
            continue
        row = _row(dec, sha, status, None, unfiled)
        size += len(json.dumps(row, ensure_ascii=False).encode())
        if more or len(out) >= OPEN_MAX or size > OPEN_BYTES:
            more += 1
        else:
            out.append(row)
    return {"entries": out, "more": more}


def get(did: str, d: Path | None = None) -> dict:
    d = d or schema.decisions_dir()
    try:
        schema.check_id(did)
    except Invalid:
        raise NotFound() from None
    got = _load(d, did)
    if got is None:
        raise NotFound()
    dec, sha = got
    status, ans = _state(d, dec, sha)
    return _full(dec, sha, status, ans)


def _full(dec: dict, sha: str, status: str, ans: dict | None) -> dict:
    """The route's view of one decision: ``kind`` always set, ``folder`` the one it counts as
    (``folders.effective``); a flag's objection is ``objection`` and it carries ``expires``."""
    kind = schema.kind_of(dec)
    out = {**dec, "kind": kind, "sha256": sha, "status": status, "folder": folders.effective(dec, _unfiled()),
           "machine": dec.get("machine")}
    if kind == "flag":
        return {**out, "expires": schema.flag_expires(dec).isoformat(timespec="seconds"), "objection": ans}
    return {**out, "answer": ans}


@contextlib.contextmanager
def dir_lock(d: Path):
    """An exclusive ``flock`` on the directory itself, shared with ``panescope decide withdraw`` (and the
    thread lock); no file is created for it."""
    with _LOCK, schema.locked(d):
        yield


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _record(d: Path, ans: dict) -> dict:
    """Parts 2 and 3 of the module doc: the audit record, then the exclusive answer file."""
    rec = schema.audit_record(ans)
    fd = os.open(d / schema.AUDIT_FILE, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                 | os.O_CLOEXEC, 0o600)
    try:
        _write_all(fd, (json.dumps(rec, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    tmp = d / f".{ans['id']}.answer.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            _write_all(fd, json.dumps(ans, ensure_ascii=False, indent=1).encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, schema.answer_path(d, ans["id"]))
        except FileExistsError:
            raise AlreadyAnswered() from None
    finally:
        tmp.unlink(missing_ok=True)
    _fsync_dir(d)
    return rec


def _open_one(did: str, d: Path, identity: str, sha256: str | None, flag: bool) -> tuple[dict, str]:
    """The checks an answer and an objection share, in this order: known, identity, kind, still
    open, the same bytes the page showed. (the decision, its hash)."""
    try:
        schema.check_id(did)
    except Invalid:
        raise NotFound() from None
    got = _load(d, did)
    if got is None:
        raise NotFound()
    dec, sha = got
    try:
        schema.check_identity(identity)
    except Invalid:
        raise BadIdentity() from None
    if (schema.kind_of(dec) == "flag") != flag:
        raise WrongKind()
    status, _ = _state(d, dec, sha)
    if status == "expired":
        raise Expired()
    if status != "open":
        raise AlreadyAnswered()
    if sha256 is not None and sha256 != sha:
        raise Changed()
    return dec, sha


class TooMany(Exception):
    """A machine at its cap: too many open posts, or too many posts in the last hour."""


RATE_WINDOW = 3600.0  # seconds: a machine makes at most ``max_open_per_machine`` posts in it
_posted: dict[str, list[float]] = {}  # machine -> times of its posts in the window (this process)


def post(obj: object, machine: str | None, d: Path | None = None, cap: int | None = None,
         now: float | None = None) -> dict:
    """A post over the API (``posting.post``, the local command's code; the folder must be given),
    as ``get`` returns it. ``machine``: the name from a decisions certificate, or None for full
    access. A machine is held to ``cap`` (``[decisions] max_open_per_machine``) open posts and
    ``cap`` posts per RATE_WINDOW, counted and written under the directory lock, so a broken loop
    stops at the cap however it posts and withdraws (``TooMany``). ``Invalid`` for a refused post."""
    d = d or schema.decisions_dir()
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    with dir_lock(d):
        if machine is not None:
            cap = cap if cap is not None else schema.config.value("decisions.max_open_per_machine")
            t = time.monotonic() if now is None else now
            recent = [x for x in _posted.get(machine, ()) if t - x < RATE_WINDOW]
            if len(recent) >= cap:
                _posted[machine] = recent
                raise TooMany("posts in the last hour")
            if posting.open_by(d, machine) >= cap:
                raise TooMany("open posts")
        did = posting.post(obj, d, machine=machine, current=False)
        if machine is not None:
            _posted[machine] = recent + [t]
    return get(did, d)


def _at() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _scoped(ans: dict, scope: str | None) -> dict:
    """An answer given with a decisions certificate carries its scope (``schema``); full access
    writes none, so the answer keeps the shape older releases read. Any other scope is refused."""
    if scope is None or scope == "full":
        return ans
    if scope != schema.SCOPE_DECISIONS:
        raise BadIdentity()
    return {**ans, "scope": scope}


def answer(did: str, option: str, comment: str, identity: str, d: Path | None = None,
           sha256: str | None = None, scope: str | None = None) -> tuple[dict, dict]:
    """Record the user's answer; returns (the decision with its answer, the audit record).
    ``sha256``: the hash of the decision the page showed; a different file now is ``Changed``.
    ``scope``: the gate's scope of the identity (``_scoped``)."""
    d = d or schema.decisions_dir()
    try:
        schema.check_id(did)
    except Invalid:
        raise NotFound() from None
    if not d.is_dir():
        raise NotFound()
    with dir_lock(d):
        dec, sha = _open_one(did, d, identity, sha256, flag=False)
        if option not in schema.option_keys(dec):
            raise BadOption()
        ans = schema.validate_answer(_scoped({"id": dec["id"], "option": option,
                                              "label": schema.option_label(dec, option), "decision_sha256": sha,
                                              "comment": comment, "identity": identity, "at": _at()}, scope), dec)
        rec = _record(d, ans)
    return _full(dec, sha, "answered" if schema.verified(d, ans) else "unverified", ans), rec


def object_to(did: str, comment: str, identity: str, d: Path | None = None,
              sha256: str | None = None, scope: str | None = None) -> tuple[dict, dict]:
    """Record the user's objection to a flag, final like an answer; (the flag, the audit record)."""
    d = d or schema.decisions_dir()
    try:
        schema.check_id(did)
    except Invalid:
        raise NotFound() from None
    if not d.is_dir():
        raise NotFound()
    with dir_lock(d):
        dec, sha = _open_one(did, d, identity, sha256, flag=True)
        ans = schema.validate_answer(_scoped({"id": dec["id"], "objection": True, "decision_sha256": sha,
                                              "comment": comment, "identity": identity, "at": _at()}, scope), dec)
        rec = _record(d, ans)
    return _full(dec, sha, "objected" if schema.verified(d, ans) else "unverified", ans), rec
