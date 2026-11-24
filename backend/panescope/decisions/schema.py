"""The decision files: layout, limits, validators, the audit check (stdlib only).

Layout, in ``decisions_dir()`` (``<state dir>/decisions``, the one resolver: ``config.state_dir``):

* ``<id>.json`` — a decision, written by an agent (``panescope decide post``). Untrusted input.
* ``<id>.answer.json`` — the user's answer (or, for a flag, the objection), written only by the
  backend (``store.answer``, ``store.object``).
* ``audit.jsonl`` — one ``decisions.answer`` (``decisions.object``) record per answer (objection),
  appended by the backend before the answer file appears (the same record also goes to the
  ``panescope.audit`` log, D24). An answer counts only when a record here has its id, option, identity
  and time.
* ``withdrawn/<id>.json`` — a post its agent took back (``panescope decide withdraw``); in no list.
The directory itself is locked (``flock``, ``locked``) around every answer, objection and withdrawal.

Kinds: ``kind`` is ``decision`` (also when absent, so older files keep their bytes and
hashes), ``risk`` (a decision plus ``accepted``, ``could_affect``, ``protected_by``) or ``flag``
(``chosen`` and ``why`` only: what an agent chose and why; no options). A flag not objected to is
``expired`` (accepted) ``FLAG_DAYS`` after ``created``; a flag whose ``created`` lies in the future
is malformed (skipped like any bad file), so it can neither linger nor be read as accepted.

Every kind may carry ``folder``: the absolute, normalized folder it was posted from
(``folders``), allowed only when present, so a file from before it keeps its keys, bytes and hash.
Likewise ``machine``: the name of the machine that posted it over the API with a decisions
certificate, written by the server (``posting.post``) and refused in a post. A file without it was
posted on the server itself.

An answer (objection) given with a decisions certificate carries ``scope``: ``"decisions"``, also
in its audit record: a machine's answer, never a person's. An answer without it was given with full
access, so older answers keep their bytes and their records.

Ids are made by ``panescope decide`` (``YYYYMMDD-HHMMSS-<6 hex>``) and every path is built from an id
only after ``ID_RE`` matched it in full, so no client string is joined into a path unchecked.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .. import config
from . import folders

ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")
KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
AUDIT_FILE = "audit.jsonl"
AUDIT_ACTION = "decisions.answer"
AUDIT_OBJECT = "decisions.object"
AUDIT_POST = "decisions.post"          # the API's post and withdraw: in the journal only, never in AUDIT_FILE
AUDIT_WITHDRAW = "decisions.withdraw"
WITHDRAWN = "withdrawn"
KINDS = ("decision", "risk", "flag")
FLAG_DAYS = 15                       # a flag nobody objected to is accepted after this
FUTURE_SKEW = timedelta(minutes=5)   # a flag's ``created`` may be this far ahead of our clock

MAX_FILE = 64 * 1024          # a decision file
MAX_ANSWER_FILE = 32 * 1024   # an answer file (the comment is at most 4 000 characters)
MAX_AUDIT_FILE = 16 << 20     # audit.jsonl; past it nothing verifies (fail closed)
COMMENT_MAX = 4000
QUESTION_MAX, CONTEXT_MAX, WHY_MAX = 500, 8000, 2000
LABEL_MAX, POINT_MAX, POINTS_MAX = 200, 500, 10
ASKER_MAX, IDENTITY_MAX = 80, 320
MACHINE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")  # a certificate's device name (security._DEVICE_RE)
SCOPE_DECISIONS = "decisions"  # the one ``scope`` an answer may carry (security.SCOPE_DECISIONS)
OPTIONS_MIN, OPTIONS_MAX = 2, 8
RISK_FIELD_MAX = 2000

POST_KEYS = frozenset({"asked_by", "question", "context", "options", "recommendation", "why", "why_otherwise"})
RISK_KEYS = frozenset({"accepted", "could_affect", "protected_by"})
FLAG_KEYS = frozenset({"kind", "asked_by", "chosen", "why"})
SET_KEYS = frozenset({"id", "created"})
SERVER_KEYS = frozenset({"machine"})  # written by the server, never by the poster
OPTION_KEYS = frozenset({"key", "label", "pluses", "minuses"})
ASKER_KEYS = frozenset({"phase", "step"})
ANSWER_KEYS = frozenset({"id", "option", "label", "decision_sha256", "comment", "identity", "at"})
OBJECTION_KEYS = frozenset({"id", "objection", "decision_sha256", "comment", "identity", "at"})
SHA_RE = re.compile(r"[0-9a-f]{64}")
# Invisible format characters (``folders.INVISIBLE``): refused in agent-written fields and the
# identity; the user's own comment may carry them (a joiner in an emoji).
INVISIBLE = folders.INVISIBLE
# What a post must never carry: the answer is the backend's alone.
ANSWER_FIELDS = frozenset({"answer", "option", "comment", "identity", "at", "answered", "answered_by", "objection",
                           "answered_at", "status"})


class Invalid(ValueError):
    """A decision, answer or post that breaks the format; the message names the field."""


def decisions_dir() -> Path:
    return config.state_dir() / "decisions"


@contextlib.contextmanager
def locked(d: Path):
    """An exclusive ``flock`` on the decisions directory: the backend's answer and
    objection writes and ``panescope decide withdraw`` take it, so none of them runs inside another."""
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def check_id(did: str) -> str:
    if not isinstance(did, str) or not ID_RE.fullmatch(did):
        raise Invalid("bad decision id")
    return did


def decision_path(d: Path, did: str) -> Path:
    return d / f"{check_id(did)}.json"


def answer_path(d: Path, did: str) -> Path:
    return d / f"{check_id(did)}.answer.json"


# --- field checks -----------------------------------------------------------------------

def _text(v: Any, name: str, cap: int, *, multiline: bool = True, empty: bool = True,
          invisible: bool = False) -> str:
    """A plain string: no control characters, no lone surrogates (they cannot be encoded as UTF-8,
    so a response or a write would fail), and unless ``invisible`` no format characters."""
    if not isinstance(v, str):
        raise Invalid(f"{name}: expected a string")
    if len(v) > cap:
        raise Invalid(f"{name}: longer than {cap} characters")
    if not empty and not v.strip():
        raise Invalid(f"{name}: empty")
    allowed = "\n\t" if multiline else ""
    if any((ord(c) < 32 and c not in allowed) or ord(c) == 127 for c in v):
        raise Invalid(f"{name}: control characters")
    if any(0xD800 <= ord(c) <= 0xDFFF for c in v):
        raise Invalid(f"{name}: lone surrogate")
    if not invisible and any(ord(c) in INVISIBLE for c in v):
        raise Invalid(f"{name}: invisible format characters")
    return v


def _safe(k: Any) -> str:
    """A key for a message: printable even when it carries a surrogate."""
    return str(k).encode("utf-8", "backslashreplace").decode("utf-8")


def _keys(v: Any, name: str, keys: frozenset) -> dict:
    if not isinstance(v, dict):
        raise Invalid(f"{name}: expected an object")
    missing, extra = keys - v.keys(), v.keys() - keys
    if extra:
        raise Invalid(f"{name}: unknown field(s) {', '.join(sorted(map(_safe, extra)))}")
    if missing:
        raise Invalid(f"{name}: missing field(s) {', '.join(sorted(missing))}")
    return v


def _time(v: Any, name: str) -> str:
    _text(v, name, 40, multiline=False, empty=False)
    try:
        t = datetime.fromisoformat(v)
    except ValueError:
        raise Invalid(f"{name}: not an ISO 8601 time") from None
    if t.tzinfo is None:
        raise Invalid(f"{name}: no time zone")
    return v


def _points(v: Any, name: str) -> None:
    if not isinstance(v, list) or len(v) > POINTS_MAX:
        raise Invalid(f"{name}: expected a list of at most {POINTS_MAX} strings")
    for i, p in enumerate(v):
        _text(p, f"{name}[{i}]", POINT_MAX, empty=False)


def kind_of(obj: dict) -> str:
    """The kind of a decision object; ``Invalid`` for anything but the three kinds."""
    k = obj.get("kind", "decision")
    if not isinstance(k, str) or k not in KINDS:
        raise Invalid(f"kind: must be one of {', '.join(KINDS)}")
    return k


def post_keys(obj: dict) -> frozenset:
    """The fields an agent writes for this object's kind."""
    k = kind_of(obj)
    opt = frozenset(k for k in ("folder", "machine") if k in obj)  # only when present
    if k == "flag":
        return FLAG_KEYS | opt
    keys = POST_KEYS | (RISK_KEYS if k == "risk" else frozenset()) | opt
    return keys | {"kind"} if "kind" in obj else keys


def check_folder(v: Any) -> str:
    """A stored ``folder``: what ``folders.normalize`` returns for it, unchanged (so the stored text
    is the text the rule matches)."""
    try:
        n = folders.normalize(v)
    except folders.BadFolder as e:
        raise Invalid(str(e)) from None
    if n != v:
        raise Invalid("folder: not a normalized path")
    return v


def check_machine(v: Any) -> str:
    if not isinstance(v, str) or not MACHINE_RE.fullmatch(v):
        raise Invalid("machine: not a machine name")
    return v


def _asker(obj: dict) -> None:
    asker = _keys(obj["asked_by"], "asked_by", ASKER_KEYS)
    for k in ("phase", "step"):
        _text(asker[k], f"asked_by.{k}", ASKER_MAX, multiline=False, empty=False)


def _body(obj: dict) -> None:
    """The fields an agent writes (``post_keys``), already checked for presence."""
    _asker(obj)
    if "folder" in obj:
        check_folder(obj["folder"])
    if "machine" in obj:
        check_machine(obj["machine"])
    if kind_of(obj) == "flag":
        _text(obj["chosen"], "chosen", QUESTION_MAX, empty=False)
        _text(obj["why"], "why", WHY_MAX, empty=False)
        return
    if kind_of(obj) == "risk":
        for k in sorted(RISK_KEYS):
            _text(obj[k], k, RISK_FIELD_MAX, empty=False)
    _text(obj["question"], "question", QUESTION_MAX, empty=False)
    _text(obj["context"], "context", CONTEXT_MAX)
    _text(obj["why"], "why", WHY_MAX)
    _text(obj["why_otherwise"], "why_otherwise", WHY_MAX)
    opts = obj["options"]
    if not isinstance(opts, list) or not OPTIONS_MIN <= len(opts) <= OPTIONS_MAX:
        raise Invalid(f"options: expected a list of {OPTIONS_MIN} to {OPTIONS_MAX} options")
    seen: set[str] = set()
    for i, o in enumerate(opts):
        _keys(o, f"options[{i}]", OPTION_KEYS)
        if not isinstance(o["key"], str) or not KEY_RE.fullmatch(o["key"]):
            raise Invalid(f"options[{i}].key: must match {KEY_RE.pattern}")
        if o["key"] in seen:
            raise Invalid(f"options[{i}].key: {o['key']!r} twice")
        seen.add(o["key"])
        _text(o["label"], f"options[{i}].label", LABEL_MAX, multiline=False, empty=False)
        _points(o["pluses"], f"options[{i}].pluses")
        _points(o["minuses"], f"options[{i}].minuses")
    if not isinstance(obj["recommendation"], str) or obj["recommendation"] not in seen:
        raise Invalid("recommendation: not one of the option keys")


def option_keys(decision: dict) -> list[str]:
    return [o["key"] for o in decision["options"]]


def option_label(decision: dict, key: str) -> str:
    return next(o["label"] for o in decision["options"] if o["key"] == key)


def check_identity(v: Any) -> str:
    return _text(v, "identity", IDENTITY_MAX, multiline=False, empty=False)


def check_comment(v: Any) -> str:
    return _text(v, "comment", COMMENT_MAX, invisible=True)


def validate_post(obj: Any) -> dict:
    """What an agent hands ``panescope decide post``: the body only; no id, no time, no answer."""
    if not isinstance(obj, dict):
        raise Invalid("a decision is a JSON object")
    carried = sorted(ANSWER_FIELDS & obj.keys())
    if carried:
        raise Invalid(f"a post cannot carry answer fields ({', '.join(carried)}): only the panel records answers")
    if obj.keys() & SET_KEYS:
        raise Invalid("id and created are set when it is posted")
    if obj.keys() & SERVER_KEYS:
        raise Invalid("machine is set by the panel, from the certificate that posts")
    _body(_keys(obj, "decision", post_keys(obj)))
    return obj


def validate_decision(obj: Any, did: str | None = None) -> dict:
    """A decision file as stored; ``did`` = the id its file name carries."""
    if not isinstance(obj, dict):
        raise Invalid("decision: expected an object")
    _keys(obj, "decision", post_keys(obj) | SET_KEYS)
    check_id(obj["id"])
    if did is not None and obj["id"] != did:
        raise Invalid("id does not match the file name")
    _time(obj["created"], "created")
    if kind_of(obj) == "flag" and datetime.fromisoformat(obj["created"]) > _now() + FUTURE_SKEW:
        raise Invalid("created: a time in the future")
    _body(obj)
    return obj


def flag_expires(flag: dict) -> datetime:
    return datetime.fromisoformat(flag["created"]) + timedelta(days=FLAG_DAYS)


def validate_answer(obj: Any, decision: dict) -> dict:
    """An answer file; for a flag, an objection: ``{id, objection: true, decision_sha256, comment,
    identity, at}``. Each kind accepts only its own shape."""
    if not isinstance(obj, dict):
        raise Invalid("answer: expected an object")
    scoped = frozenset({"scope"}) if "scope" in obj else frozenset()  # only when present
    if kind_of(decision) == "flag":
        _keys(obj, "objection", OBJECTION_KEYS | scoped)
        if obj["objection"] is not True:
            raise Invalid("objection: must be true")
    else:
        _keys(obj, "answer", ANSWER_KEYS | scoped)
    if scoped and obj["scope"] != SCOPE_DECISIONS:
        raise Invalid("scope: must be decisions")
    if obj["id"] != decision["id"]:
        raise Invalid("answer id does not match the decision")
    if kind_of(decision) == "flag":
        _hash_who_when(obj)
        return obj
    if not isinstance(obj["option"], str) or obj["option"] not in option_keys(decision):
        raise Invalid("answer option was not posted")
    _text(obj["label"], "label", LABEL_MAX, multiline=False, empty=False)  # tied by decision_sha256
    _hash_who_when(obj)
    return obj


def _hash_who_when(obj: dict) -> None:
    if not isinstance(obj["decision_sha256"], str) or not SHA_RE.fullmatch(obj["decision_sha256"]):
        raise Invalid("decision_sha256: not a SHA-256 hex digest")
    check_comment(obj["comment"])
    check_identity(obj["identity"])
    _time(obj["at"], "at")


# --- reading untrusted files ------------------------------------------------------------

def read_bytes(path: Path, cap: int) -> bytes:
    """A regular file owned by this user, at most ``cap`` bytes. Never follows a symlink, never
    blocks on a FIFO. ``Invalid`` (or ``FileNotFoundError``) otherwise."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        raise
    except OSError as e:
        raise Invalid(f"cannot open: {e.strerror}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Invalid("not a regular file")
        if st.st_uid != os.getuid():
            raise Invalid("not owned by this user")
        if st.st_size > cap:
            raise Invalid(f"larger than {cap} bytes")
        data = os.read(fd, cap + 1)
    finally:
        os.close(fd)
    if len(data) > cap:
        raise Invalid(f"larger than {cap} bytes")
    return data


def parse(data: bytes) -> Any:
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as e:
        raise Invalid(f"not JSON: {type(e).__name__}") from None


def read_json(path: Path, cap: int) -> Any:
    return parse(read_bytes(path, cap))


def load_decision_hashed(d: Path, did: str) -> tuple[dict, str]:
    """(the decision, the SHA-256 of the very bytes it was parsed from)."""
    data = read_bytes(decision_path(d, did), MAX_FILE)
    return validate_decision(parse(data), did), hashlib.sha256(data).hexdigest()


def load_decision(d: Path, did: str) -> dict:
    return load_decision_hashed(d, did)[0]


def load_answer(d: Path, decision: dict) -> dict:
    return validate_answer(read_json(answer_path(d, decision["id"]), MAX_ANSWER_FILE), decision)


def audit_record(answer: dict) -> dict:
    """The audit record of an answer or an objection: everything but the comment (P56); ``scope``
    only when the answer carries it."""
    if "objection" in answer:
        rec = {"action": AUDIT_OBJECT, "id": answer["id"], "decision_sha256": answer["decision_sha256"],
               "identity": answer["identity"], "at": answer["at"]}
    else:
        rec = {"action": AUDIT_ACTION, "id": answer["id"], "option": answer["option"], "label": answer["label"],
               "decision_sha256": answer["decision_sha256"], "identity": answer["identity"], "at": answer["at"]}
    if "scope" in answer:
        rec["scope"] = answer["scope"]
    return rec


def audit_records(d: Path) -> Iterator[dict]:
    """The records in ``audit.jsonl``; unreadable lines are skipped, an oversized file yields none."""
    try:
        fd = os.open(d / AUDIT_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > MAX_AUDIT_FILE:
            return
        for line in f.read(MAX_AUDIT_FILE).splitlines():
            try:
                rec = json.loads(line)
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            if isinstance(rec, dict):
                yield rec


def verified(d: Path, answer: dict) -> bool:
    """True when ``audit.jsonl`` holds this answer's record (same id, option, label, decision hash,
    identity, time)."""
    want = audit_record(answer)
    return any(rec == want for rec in audit_records(d))


def answer_state(d: Path, dec: dict, sha: str) -> tuple[str, dict | None, str | None]:
    """(``open`` | ``answered`` | ``unverified``, the answer or None, the problem or None) for a
    decision loaded with hash ``sha``. Answered only when the answer file is well formed, its audit
    record matches, and the decision file still has the bytes the user answered. For a flag:
    ``objected`` in place of ``answered``, and ``expired`` when nobody objected within FLAG_DAYS."""
    flag = kind_of(dec) == "flag"
    if not os.path.lexists(answer_path(d, dec["id"])):
        return ("expired" if flag and _now() >= flag_expires(dec) else "open"), None, None
    try:
        ans = load_answer(d, dec)
    except Exception as e:  # noqa: BLE001 - untrusted file: any failure is "not verified"
        return "unverified", None, f"answer file: {e}"
    if not verified(d, ans):
        return "unverified", ans, "no matching decisions.answer record in the audit log"
    if ans["decision_sha256"] != sha:
        return "unverified", ans, "the decision file changed after it was answered"
    return ("objected" if flag else "answered"), ans, None
