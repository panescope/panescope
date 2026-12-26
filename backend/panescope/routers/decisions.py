"""Decisions REST. Agents on this machine post with ``panescope decide``; an agent on another
machine posts and withdraws here with a decisions certificate, through the same code
(``decisions.posting``). These routes read decisions and record the user's answer.

* ``POST /api/decisions`` ``{the post's JSON, folder required}`` → 201 and the decision as ``GET``
  returns it. The same validation as ``panescope decide post``, so both refuse the same things
  (422 with the reason; 413 for a body over 64 KiB). With a decisions certificate the server
  writes the certificate's name into ``machine`` (the poster cannot), and the machine is held to
  ``[decisions] max_open_per_machine`` open posts and as many posts per hour (429). Audited as
  ``decisions.post`` in the journal (``panescope.audit``), never in the answers' ``audit.jsonl``.
* ``DELETE /api/decisions/{id}`` → ``{id, withdrawn: true}``: moves an unanswered post into
  ``withdrawn/``, as ``panescope decide withdraw`` does. A decisions certificate withdraws only its
  own machine's posts (403); 404 unknown, 409 answered. Audited as ``decisions.withdraw``, likewise.
* ``GET /api/decisions?machine=NAME`` → only that machine's posts; with ``folder`` a folder of that
  machine. ``folder`` alone is a folder of this server: machines are kept apart. Every entry carries
  ``machine`` (null: posted on this server).

* ``GET /api/decisions`` → ``{decisions: [summary], open: n, flags: [flag], flags_open: n}``, open
  ones first, newest first; ``decisions`` and ``open`` hold decisions and risks, flags are apart and
  an expired flag is in neither. Each entry carries ``folder``: the one it was posted from, or
  ``[decisions] unfiled_folder`` for a file without one, or ``null``.
* ``GET /api/decisions?folder=<absolute path>`` → the same, only the entries connected to that folder
  (``decisions.folders``: the same folder, below it, or above it up to the home folder); the counts
  count those. 422 for a path that is not absolute, too long, has control or format characters or is
  given twice, without echoing it.
* ``GET /api/decisions/open`` → ``{entries, more, refuses}``: only what is open, decisions, risks and flags
  together, newest first (``store.list_open``), and the groups this machine refuses over its link. A hub
  reads it for the list of all machines; a decisions certificate does not reach it.
* ``GET /api/decisions/{id}`` → the decision with ``kind``, ``status`` (``open`` | ``answered`` |
  ``unverified``; a flag: ``open`` | ``objected`` | ``expired`` | ``unverified``) and ``answer``
  (a flag: ``objection`` and ``expires``), ``null`` while open.
* ``POST /api/decisions/{id}/answer`` ``{option, comment, sha256?}`` → the answered decision. 404 for a
  bad or unknown id (a malformed file is unknown), 422 for an option that was not posted, a comment
  over 4 000 characters or with control characters or lone surrogates, or a malformed body; 409 when
  it is already answered (an answer is final) or when ``sha256`` (the hash the page loaded with the
  decision) no longer matches the file: the decision changed, reload; 403 when the gate's identity
  cannot be recorded. Errors carry a plain ``detail`` string and never echo the input. Origin + JSON
  are enforced by the gate (D8, D24); audited as ``decisions.answer`` with the identity, the option's
  label and the decision's hash, without the comment (P56). An answer to a flag is 422. An answer
  given with a decisions certificate carries ``scope: "decisions"`` in its file, its record and
  every view of it: a machine's answer, never a person's.
* ``POST /api/decisions/{id}/object`` ``{comment?, sha256?}`` → the objected flag: the same checks,
  the same file and the same finality as an answer; 422 for anything but a flag, 409 when it is
  already objected, expired (accepted) or changed; audited as ``decisions.object``.

The body is parsed here rather than by FastAPI: its 422 echoes the input, and a lone surrogate in
it cannot be encoded, which turned a refusal into a 500.
"""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, Path, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from ..decisions import folders, posting, schema, store
from ..member import groups
from ..security import audit

api = APIRouter(prefix="/api/decisions", tags=["decisions"])
ID_PATH = Path(..., max_length=64)
BODY_MAX = 64 * 1024


class AnswerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    option: str = Field(max_length=32)
    comment: str = Field(default="", max_length=schema.COMMENT_MAX)
    sha256: str | None = Field(default=None, pattern=f"^{schema.SHA_RE.pattern}$")

    @field_validator("comment")
    @classmethod
    def _plain(cls, v: str) -> str:
        return schema.check_comment(v)


class ObjectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    comment: str = Field(default="", max_length=schema.COMMENT_MAX)
    sha256: str | None = Field(default=None, pattern=f"^{schema.SHA_RE.pattern}$")

    @field_validator("comment")
    @classmethod
    def _plain(cls, v: str) -> str:
        return schema.check_comment(v)


def _refusal(e: ValidationError) -> str:
    """A plain message from the field names only: the input is never echoed."""
    fields = sorted({".".join(str(x) for x in err["loc"]) or "body" for err in e.errors()})
    return "invalid body: " + ", ".join(schema._safe(f) for f in fields)


async def _read(request: Request) -> bytes:
    """The body, never more than BODY_MAX of it in memory: a Content-Length over the cap is refused
    before anything is read, and the stream is cut off at the cap, so a body sent without a length
    (chunked) or with a false one stops there too."""
    cl = request.headers.get("content-length")
    if cl is not None:
        cl = cl.strip()
        if not (cl.isascii() and cl.isdigit()):
            raise HTTPException(400, "invalid Content-Length")
        if int(cl) > BODY_MAX:
            raise HTTPException(413, "body too large")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > BODY_MAX:
            raise HTTPException(413, "body too large")
    return bytes(buf)


async def _body(request: Request, model: type[BaseModel] = AnswerBody):
    raw = await _read(request)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(422, "invalid answer: not JSON") from None
    if not isinstance(obj, dict):
        raise HTTPException(422, "invalid answer: expected an object")
    try:
        return model.model_validate(obj)
    except ValidationError as e:
        raise HTTPException(422, _refusal(e)) from None


@api.get("")
async def decisions_list(request: Request) -> dict:
    # read by hand, not as a FastAPI Query: its 422 would echo the input
    raw = request.query_params.getlist("folder")
    folder = None
    if raw:
        if len(raw) > 1:
            raise HTTPException(422, "invalid folder: give it once")
        try:
            folder = folders.normalize(raw[0])
        except folders.BadFolder as e:
            raise HTTPException(422, f"invalid {e}") from None
    raw = request.query_params.getlist("machine")
    machine: object = folders.ANY
    if raw:
        if len(raw) > 1:
            raise HTTPException(422, "invalid machine: give it once")
        try:
            machine = schema.check_machine(raw[0])
        except schema.Invalid:
            raise HTTPException(422, "invalid machine: not a machine name") from None
    return await asyncio.to_thread(store.list_decisions, None, folder, machine)


def _who(request: Request) -> tuple[str, str | None]:
    """(identity, machine): the machine is the name of a decisions certificate (``cert:<name>``),
    None for full access. Anything else (no scope, an unknown one, a scoped identity that is not a
    certificate's name) is refused: the gate set all three, so this only fails closed."""
    identity = getattr(request.state, "identity", None)
    scope = getattr(request.state, "scope", None)
    if not isinstance(identity, str):
        raise HTTPException(403, "your identity cannot be recorded")
    if scope == "full":
        return identity, None
    if scope == schema.SCOPE_DECISIONS and identity.startswith("cert:"):
        try:
            return identity, schema.check_machine(identity[5:])
        except schema.Invalid:
            pass
    raise HTTPException(403, "your identity cannot be recorded")


def _invalid(e: Exception) -> str:
    """A refusal's reason, printable and short (the validators name fields, not values)."""
    return "refused: " + schema._safe(str(e))[:300]


@api.post("", status_code=201)
async def decision_post(request: Request) -> dict:
    identity, machine = _who(request)
    raw = await _read(request)
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(422, "refused: not JSON") from None
    try:
        full = await asyncio.to_thread(store.post, obj, machine)
    except store.TooMany as e:
        raise HTTPException(429, f"this machine is at its cap ({e}): withdraw posts or wait for answers") from None
    except schema.Invalid as e:
        raise HTTPException(422, _invalid(e)) from None
    except (TypeError, ValueError, KeyError, AttributeError, UnicodeError) as e:  # backstop, as the command's
        raise HTTPException(422, f"refused: {type(e).__name__}") from None
    audit(request, schema.AUDIT_POST, id=full["id"], kind=full["kind"], machine=machine)
    return full


@api.delete("/{did}")
async def decision_withdraw(request: Request, did: str = ID_PATH) -> dict:
    identity, machine = _who(request)
    try:
        schema.check_id(did)
    except schema.Invalid:
        raise HTTPException(404, "no such decision") from None
    try:
        await asyncio.to_thread(posting.withdraw, schema.decisions_dir(), did, machine)
    except FileNotFoundError:
        raise HTTPException(404, "no such decision") from None
    except posting.NotOwner:
        raise HTTPException(403, "not a post of this machine") from None
    except schema.Invalid as e:
        raise HTTPException(409, _invalid(e)) from None
    audit(request, schema.AUDIT_WITHDRAW, id=did, machine=machine)
    return {"id": did, "withdrawn": True}


@api.get("/open")                      # before /{did}
async def decisions_open(request: Request) -> dict:
    return {**await asyncio.to_thread(store.list_open), "refuses": sorted(groups.refused(request.scope))}


@api.get("/{did}")
async def decision_get(did: str = ID_PATH) -> dict:
    try:
        return await asyncio.to_thread(store.get, did)
    except store.NotFound:
        raise HTTPException(404, "no such decision") from None


@api.post("/{did}/answer")
async def decision_answer(request: Request, did: str = ID_PATH) -> dict:
    body = await _body(request)
    identity, machine = _who(request)
    scope = None if machine is None else schema.SCOPE_DECISIONS
    try:
        full, rec = await asyncio.to_thread(store.answer, did, body.option, body.comment, identity,
                                            None, body.sha256, scope)
    except store.NotFound:
        raise HTTPException(404, "no such decision") from None
    except store.BadOption:
        raise HTTPException(422, "option was not posted") from None
    except store.WrongKind:
        raise HTTPException(422, "this is a flag: it takes an objection, not an answer") from None
    except (store.AlreadyAnswered, store.Changed, store.BadIdentity, store.Expired) as e:
        raise _conflict(e) from None
    audit(request, schema.AUDIT_ACTION, id=rec["id"], option=rec["option"], label=rec["label"],
          decision_sha256=rec["decision_sha256"], at=rec["at"], **_scope_of(rec))
    return full


def _scope_of(rec: dict) -> dict:
    return {"scope": rec["scope"]} if "scope" in rec else {}


def _conflict(e: Exception) -> HTTPException:
    if isinstance(e, store.AlreadyAnswered):
        return HTTPException(409, "already answered; an answer is final")
    if isinstance(e, store.Expired):
        return HTTPException(409, "this flag expired: it was accepted")
    if isinstance(e, store.Changed):
        return HTTPException(409, "the decision changed since the page loaded it; reload")
    return HTTPException(403, "your identity cannot be recorded with an answer")


@api.post("/{did}/object")
async def decision_object(request: Request, did: str = ID_PATH) -> dict:
    body = await _body(request, ObjectBody)
    identity, machine = _who(request)
    scope = None if machine is None else schema.SCOPE_DECISIONS
    try:
        full, rec = await asyncio.to_thread(store.object_to, did, body.comment, identity, None, body.sha256,
                                            scope)
    except store.NotFound:
        raise HTTPException(404, "no such decision") from None
    except store.WrongKind:
        raise HTTPException(422, "only a flag takes an objection") from None
    except store.AlreadyAnswered:
        raise HTTPException(409, "already objected; an objection is final") from None
    except (store.AlreadyAnswered, store.Changed, store.BadIdentity, store.Expired) as e:
        raise _conflict(e) from None
    audit(request, schema.AUDIT_OBJECT, id=rec["id"], decision_sha256=rec["decision_sha256"], at=rec["at"],
          **_scope_of(rec))
    return full
