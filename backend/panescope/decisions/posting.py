"""Posting and withdrawing: the one code behind ``panescope decide post | withdraw`` and the routes
``POST /api/decisions`` and ``DELETE /api/decisions/{id}``, so both doors refuse the same things.

* ``post`` validates a decision (``schema.validate_post``), files it under its folder, gives it an
  id and a time and writes it exclusively. ``machine`` is the name of the machine that posted it
  over the API with a decisions certificate (the gate's ``cert:<name>``); it is set by the
  server, never by the poster, and a post that carries it is refused like one that carries an id.
* ``withdraw`` moves an unanswered post into ``withdrawn/``; with ``owner`` only a post of that
  machine.
* ``open_by(d, machine)`` counts a machine's open posts, for the route's cap.

Post and withdraw write nothing to ``audit.jsonl``: that file holds answers only, so posting
cannot fill it. The routes log them to ``panescope.audit`` (D24).
"""
from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

from . import folders, schema
from .schema import Invalid


class NotOwner(Exception):
    """A machine asked to withdraw another machine's post, or one posted on the server."""


def new_id(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    return f"{now:%Y%m%d-%H%M%S}-{secrets.token_hex(3)}"


def _folder(v: object, name: str) -> str:
    try:
        return folders.normalize(v, name)
    except folders.BadFolder as e:
        raise Invalid(str(e)) from None


def post_folder(obj: object, folder: str | None = None, *, current: bool = True) -> str:
    """The folder a post is filed under: the JSON's own ``folder`` or ``folder`` (``--folder``; both
    given must agree), else (``current``) the current folder as the user sees it
    (``folders.current_folder``). Without ``current`` (the API) a post without a folder is refused."""
    own = obj.get("folder") if isinstance(obj, dict) else None
    if isinstance(obj, dict) and "folder" in obj:
        own = _folder(own, "folder")
    given = _folder(folder, "--folder") if folder is not None else None
    if own is not None and given is not None and own != given:
        raise Invalid("folder: the JSON and --folder name different folders")
    if own is not None or given is not None:
        return own or given
    if not current:
        raise Invalid("folder: missing (the absolute folder it is posted from)")
    try:
        return folders.current_folder()
    except (folders.BadFolder, OSError) as e:
        raise Invalid(f"folder: {e}; pass --folder") from None


def post(obj: object, d: Path, folder: str | None = None, *, machine: str | None = None,
         current: bool = True) -> str:
    """Validate a decision, file it under its folder (``post_folder``), give it an id, a time and
    (from the server) the ``machine`` that posted it, write it exclusively; the id."""
    if isinstance(obj, dict):
        obj = {**obj, "folder": post_folder(obj, folder, current=current)}
    body = schema.validate_post(obj)
    now = datetime.now(timezone.utc)
    dec = {**body, "id": new_id(now), "created": now.isoformat(timespec="seconds")}
    if machine is not None:
        dec["machine"] = schema.check_machine(machine)
    dec = schema.validate_decision(dec)
    data = json.dumps(dec, ensure_ascii=False, indent=1).encode()
    if len(data) > schema.MAX_FILE:
        raise Invalid(f"decision larger than {schema.MAX_FILE} bytes")
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = schema.decision_path(d, dec["id"])
    tmp = d / f".{dec['id']}.post.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.link(tmp, path)  # atomic; never replaces an existing file
    finally:
        tmp.unlink(missing_ok=True)
    return dec["id"]


def withdraw(d: Path, did: str, owner: str | None = None) -> None:
    """Move an unanswered, un-objected post to ``withdrawn/<id>.json``: a hard link (never replaces
    a file there) and then the unlink, under the directory lock the backend holds while it answers.
    ``owner``: only a post whose ``machine`` is that name (``NotOwner`` otherwise, also for a file
    that cannot be read). Invalid (or FileNotFoundError) when refused."""
    src = schema.decision_path(d, did)  # the id is checked here
    if not os.path.lexists(src):
        raise FileNotFoundError(did)
    out = d / schema.WITHDRAWN
    with schema.locked(d):
        if owner is not None:
            try:
                dec = schema.load_decision(d, did)
            except FileNotFoundError:
                raise
            except Exception:  # noqa: BLE001 - an unreadable file is nobody's to withdraw over the API
                raise NotOwner() from None
            if dec.get("machine") != owner:
                raise NotOwner()
        if os.path.lexists(schema.answer_path(d, did)):
            raise Invalid("answered or objected: it cannot be withdrawn")
        out.mkdir(mode=0o700, exist_ok=True)   # only once nothing refuses: a refusal changes nothing
        if out.is_symlink() or not out.is_dir():
            raise Invalid("withdrawn/ is not a plain directory")
        try:
            os.link(src, out / f"{did}.json", follow_symlinks=False)
        except FileExistsError:
            raise Invalid("already in withdrawn/; nothing changed") from None
        os.unlink(src)
    _fsync(out)
    _fsync(d)


def _fsync(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def open_by(d: Path, machine: str) -> int:
    """How many posts of ``machine`` are open: no answer file yet, and for a flag not expired. A
    file that cannot be read is skipped, as every list skips it (the server writes a machine's
    posts itself, so a machine cannot leave one)."""
    try:
        names = os.listdir(d)
    except (FileNotFoundError, NotADirectoryError):
        return 0
    n = 0
    for name in names:
        did = name[:-5]
        if not name.endswith(".json") or not schema.ID_RE.fullmatch(did):
            continue
        if os.path.lexists(schema.answer_path(d, did)):
            continue
        try:
            dec = schema.load_decision(d, did)
        except FileNotFoundError:
            continue
        except Exception:  # noqa: BLE001 - a bad file is skipped by every list; it does not count
            continue
        if dec.get("machine") != machine:
            continue
        if schema.kind_of(dec) == "flag" and datetime.now(timezone.utc) >= schema.flag_expires(dec):
            continue
        n += 1
    return n
