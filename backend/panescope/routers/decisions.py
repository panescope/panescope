"""Decisions REST. Agents post with ``panescope decide``; these routes
only read decisions and record the user's answer.

* ``GET /api/decisions`` → ``{decisions: [summary], open: n, flags: [flag], flags_open: n}``, open
  ones first, newest first; ``decisions`` and ``open`` hold decisions and risks, flags are apart and
  an expired flag is in neither. Each entry carries ``folder``: the one it was posted from, or
  ``[decisions] unfiled_folder`` for a file without one, or ``null``.
* ``GET /api/decisions?folder=<absolute path>`` → the same, only the entries connected to that folder
  (``decisions.folders``: the same folder, below it, or above it up to the home folder); the counts
  count those. 422 for a path that is not absolute, too long, has control or format characters or is
  given twice, without echoing it.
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
  label and the decision's hash, without the comment (P56). An answer to a flag is 422.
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

from ..decisions import folders, schema, store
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


async def _body(request: Request, model: type[BaseModel] = AnswerBody):
    raw = await request.body()
    if len(raw) > BODY_MAX:
        raise HTTPException(413, "body too large")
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
    return await asyncio.to_thread(store.list_decisions, None, folder)


@api.get("/{did}")
async def decision_get(did: str = ID_PATH) -> dict:
    try:
        return await asyncio.to_thread(store.get, did)
    except store.NotFound:
        raise HTTPException(404, "no such decision") from None


@api.post("/{did}/answer")
async def decision_answer(request: Request, did: str = ID_PATH) -> dict:
    body = await _body(request)
    identity = getattr(request.state, "identity", "unknown")
    try:
        full, rec = await asyncio.to_thread(store.answer, did, body.option, body.comment, identity,
                                            None, body.sha256)
    except store.NotFound:
        raise HTTPException(404, "no such decision") from None
    except store.BadOption:
        raise HTTPException(422, "option was not posted") from None
    except store.WrongKind:
        raise HTTPException(422, "this is a flag: it takes an objection, not an answer") from None
    except (store.AlreadyAnswered, store.Changed, store.BadIdentity, store.Expired) as e:
        raise _conflict(e) from None
    audit(request, schema.AUDIT_ACTION, id=rec["id"], option=rec["option"], label=rec["label"],
          decision_sha256=rec["decision_sha256"], at=rec["at"])
    return full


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
    identity = getattr(request.state, "identity", "unknown")
    try:
        full, rec = await asyncio.to_thread(store.object_to, did, body.comment, identity, None, body.sha256)
    except store.NotFound:
        raise HTTPException(404, "no such decision") from None
    except store.WrongKind:
        raise HTTPException(422, "only a flag takes an objection") from None
    except store.AlreadyAnswered:
        raise HTTPException(409, "already objected; an objection is final") from None
    except (store.AlreadyAnswered, store.Changed, store.BadIdentity, store.Expired) as e:
        raise _conflict(e) from None
    audit(request, schema.AUDIT_OBJECT, id=rec["id"], decision_sha256=rec["decision_sha256"], at=rec["at"])
    return full
