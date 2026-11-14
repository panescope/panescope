"""Sessions cockpit REST + ``/ws/events`` (D17–D24).

* Ids in URLs are numbers (``/api/panes/7`` = ``%7``), D17.
* Every target must belong to a user session: ``panescope-*`` (the terminal
  bridge's linked sessions) → 403, also when a pane/window is only reachable
  through one. ``PANESCOPE_TMUX_SCOPE`` (tests) narrows the user sessions further.
* Mutating requests: Origin + JSON content type are enforced by the security
  middleware (D24); every action is audited here with the identity.
* Text input goes through ``load-buffer -`` (stdin) + ``paste-buffer -p``:
  tmux's argv parser treats a lone ``;`` and a trailing ``\\;`` specially, so
  ``send-keys -l <text>`` would silently alter such text. ``-p`` uses bracketed
  paste when the application asked for it (agents: multi-line input is not
  submitted line by line).
* Presets: ``shell`` = the default shell; ``claude``/``codex``/``agy`` = a shell
  in which the agent's name is typed + Enter, so the pane survives the agent
  exiting and the agent gets the user's interactive PATH.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..files.paths import PathError, root_of_path, validate_rel
from ..security import audit
from ..tmux import cli, get_service
from ..tmux.model import is_user_session

log = logging.getLogger("panescope.sessions")

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ALLOWED_KEYS = frozenset(
    "Enter Escape Tab BTab BSpace Up Down Left Right Home End PageUp PageDown "
    "C-c C-d C-z C-l C-a C-e C-u C-r C-j y n 1 2 3".split())
PRESETS = {"shell": None, "claude": "claude", "codex": "codex", "agy": "agy"}
MAX_TEXT = 64 * 1024
HOME = Path(os.path.expanduser("~"))


@contextlib.asynccontextmanager
async def lifespan(app):
    """Merged into the app lifespan by include_router: start/stop the tmux service.

    P22: on a missing or too old tmux the service never starts (no control-mode
    client is attached); the routes answer 503 ``tmux_unsupported`` instead."""
    try:
        log.info("tmux: %s, socket %s", cli.require_supported_tmux(), cli.TMUX_SOCKET or "default")
    except cli.TmuxUnsupported as e:
        log.error("sessions view and terminals off: %s", e)
        yield
        return
    svc = get_service(app)
    await svc.start()
    try:
        yield
    finally:
        await svc.stop()


TMUX_UNSUPPORTED = "tmux_unsupported"


def tmux_gate() -> None:
    """Dependency of every sessions route (P22)."""
    st = cli.tmux_status()
    if not st["ok"]:
        raise HTTPException(503, detail={"code": TMUX_UNSUPPORTED, "message": st["detail"],
                                         "version": st["version"], "need": st["need"], "bin": st["bin"]})


async def ws_tmux_gate(websocket: WebSocket) -> bool:
    """Accept-then-close 4503 when tmux is unsupported; True if the socket may proceed."""
    if cli.tmux_status()["ok"]:
        return True
    await websocket.accept()
    await websocket.close(code=4503, reason=TMUX_UNSUPPORTED)
    return False


api = APIRouter(prefix="/api", tags=["sessions"], lifespan=lifespan, dependencies=[Depends(tmux_gate)])
ws = APIRouter(prefix="/ws", tags=["sessions"])


# --- bodies -------------------------------------------------------------------------

def _check_name(v: str) -> str:
    if not NAME_RE.match(v):
        raise ValueError("name must match ^[A-Za-z0-9._-]{1,64}$")
    if v.startswith(cli.PANESCOPE_PREFIX):
        raise ValueError("names starting with panescope- are reserved")
    return v


class KeysBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str | None = Field(default=None, max_length=MAX_TEXT)
    enter: bool = False
    keys: list[str] | None = Field(default=None, min_length=1, max_length=32)

    @model_validator(mode="after")
    def _one_of(self):
        if (self.text is None) == (self.keys is None):
            raise ValueError("exactly one of text or keys is required")
        if self.keys is not None:
            bad = [k for k in self.keys if k not in ALLOWED_KEYS]
            if bad:
                raise ValueError(f"keys not allowed: {bad[:5]}")
            if self.enter:
                raise ValueError("enter is only valid with text")
        if self.text is not None and len(self.text.encode("utf-8", "surrogatepass")) > MAX_TEXT:
            raise ValueError("text longer than 64 KiB")
        if self.text == "" and not self.enter:
            raise ValueError("empty text")
        return self


class NewSessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    cwd: str | None = None
    preset: Literal["shell", "claude", "codex", "agy"] = "shell"

    _name = field_validator("name")(lambda cls, v: _check_name(v))


class RenameBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str

    _name = field_validator("name")(lambda cls, v: _check_name(v))


# --- target resolution -----------------------------------------------------------------

def _scope(request: Request):
    return get_service(request.app).model.scope


async def _rows() -> list[cli.PaneRow]:
    try:
        return await cli.list_panes()
    except cli.TmuxError as e:
        raise HTTPException(503, f"tmux unavailable: {e}") from None


def _pick(rows: list[cli.PaneRow], key, scope) -> cli.PaneRow:
    """First row matching ``key`` in a user session; 403 if only panescope-*/out of scope; 404 if none."""
    matches = [r for r in rows if key(r)]
    if not matches:
        raise HTTPException(404, "not found")
    for r in matches:
        if is_user_session(r.session_name, scope):
            return r
    raise HTTPException(403, "forbidden target")


async def _pane(request: Request, n: int) -> cli.PaneRow:
    pid = f"%{n}"
    return _pick(await _rows(), lambda r: r.pane_id == pid, _scope(request))


async def _window(request: Request, n: int) -> cli.PaneRow:
    wid = f"@{n}"
    return _pick(await _rows(), lambda r: r.window_id == wid, _scope(request))


async def _session(request: Request, n: int) -> tuple[str, str]:
    sid = f"${n}"
    try:
        sessions = await cli.list_sessions()
    except cli.TmuxError as e:
        raise HTTPException(503, f"tmux unavailable: {e}") from None
    for s_id, name, _ in sessions:
        if s_id == sid:
            if not is_user_session(name, _scope(request)):
                raise HTTPException(403, "forbidden target")
            return s_id, name
    raise HTTPException(404, "not found")


async def _name_taken(name: str) -> bool:
    try:
        return any(n == name for _, n, _ in await cli.list_sessions())
    except cli.TmuxError as e:
        raise HTTPException(503, f"tmux unavailable: {e}") from None


async def _tmux(*args: str, input: bytes | None = None, runner=None) -> bytes:
    try:
        return await (runner(*args) if runner else cli.run(*args, input=input))
    except cli.TmuxError as e:
        log.warning("tmux action failed: %s", e)
        raise HTTPException(409 if "duplicate" in str(e) else 500, str(e)) from None


def _resolve_cwd(cwd: str | None) -> str:
    if not cwd:
        return str(HOME)
    if "\0" in cwd or len(cwd) > 4096:
        raise HTTPException(422, "invalid cwd")
    p = Path(os.path.realpath(os.path.expanduser(cwd)))
    home = Path(os.path.realpath(HOME))
    if p == home or home in p.parents:
        if not p.is_dir():
            raise HTTPException(422, "cwd does not exist")
        return str(p)
    # D61: a cwd lexically inside the projects root that passes D48 is accepted even when
    # a symlink inside the root takes it elsewhere (D49). Kept lexical, never normalised.
    lex = _projects_cwd(cwd)
    if lex is None:
        raise HTTPException(422, "cwd must be under the home directory")
    if not os.path.isdir(lex):
        raise HTTPException(422, "cwd does not exist")
    return lex


def _projects_cwd(cwd: str) -> str | None:
    """``cwd`` if it is lexically inside any projects root (P19) and passes D48."""
    hit = root_of_path(cwd)
    if hit is None:
        return None
    rel = hit[1]
    try:
        validate_rel(rel)
    except PathError:
        return None
    return cwd


def _changed(request: Request) -> None:
    get_service(request.app).model.structure_changed()


# --- read ---------------------------------------------------------------------------

@api.get("/sessions")
async def list_sessions(request: Request) -> dict:
    svc = get_service(request.app)
    await svc.ensure_fresh()
    return svc.model.snapshot()


@api.get("/panes/{n}/capture")
async def capture(request: Request, n: int, lines: int = Query(200, ge=0, le=2000)) -> dict:
    row = await _pane(request, n)
    try:
        cap = await cli.capture(row.pane_id, lines=lines, escapes=True, join=True)
    except cli.TmuxError:
        raise HTTPException(404, "not found") from None
    return {"pane": row.pane_id, "data": cap.data.decode("utf-8", "replace"), "width": cap.width,
            "height": cap.height, "cursor": {"x": cap.cursor_x, "y": cap.cursor_y}}


# --- actions --------------------------------------------------------------------------

@api.post("/panes/{n}/keys")
async def send_keys(request: Request, n: int, body: KeysBody) -> dict:
    row = await _pane(request, n)
    if row.dead:
        raise HTTPException(409, "pane is dead")
    p = row.pane_id
    if body.text is not None:
        args: list[str] = []
        data = body.text.encode("utf-8", "surrogateescape")
        if data:
            buf = f"panescope-paste-{secrets.token_hex(6)}"
            args += ["load-buffer", "-b", buf, "-", ";", "paste-buffer", "-d", "-p", "-b", buf, "-t", p]
        if body.enter:
            args += ([";"] if args else []) + ["send-keys", "-t", p, "Enter"]
        await _tmux(*args, input=data if data else None)
        # P56: never the text itself, not even its start (a pasted password would sit in journald)
        audit(request, "tmux.keys", pane=p, target=row.target, text_len=len(body.text), enter=body.enter)
    else:
        await _tmux("send-keys", "-t", p, *body.keys)
        audit(request, "tmux.keys", pane=p, target=row.target, keys=body.keys)
    return {"ok": True}


@api.post("/sessions", status_code=201)
async def new_session(request: Request, body: NewSessionBody) -> dict:
    scope = _scope(request)
    if not is_user_session(body.name, scope):
        raise HTTPException(403, "name outside the panel's scope")
    cwd = _resolve_cwd(body.cwd)
    if await _name_taken(body.name):
        raise HTTPException(409, "session name already exists")
    # P54: a server it has to start lives outside the service's cgroup (cli.new_session)
    out = await _tmux("-d", "-s", body.name, "-c", cwd, "-P", "-F", "#{session_id}", runner=cli.new_session)
    sid = out.decode().strip()
    cmd = PRESETS[body.preset]
    if cmd:
        await _tmux("send-keys", "-t", f"{sid}:", "-l", cmd, ";", "send-keys", "-t", f"{sid}:", "Enter")
    audit(request, "tmux.new_session", session=sid, name=body.name, cwd=cwd, preset=body.preset)
    svc = get_service(request.app)
    await svc.model.refresh()
    snap = svc.model.snapshot()
    sess = next((s for s in snap["sessions"] if s["id"] == sid), None)
    if sess is None:
        sess = {"id": sid, "name": body.name, "attached": 0, "created": 0, "windows": []}
    return {"session": sess}


@api.patch("/sessions/{n}")
async def rename_session(request: Request, n: int, body: RenameBody) -> dict:
    sid, old = await _session(request, n)
    if body.name != old:
        if not is_user_session(body.name, _scope(request)):
            raise HTTPException(403, "name outside the panel's scope")
        if await _name_taken(body.name):
            raise HTTPException(409, "session name already exists")
        await _tmux("rename-session", "-t", sid, body.name)
    audit(request, "tmux.rename_session", session=sid, old=old, new=body.name)
    _changed(request)
    return {"ok": True}


@api.patch("/windows/{n}")
async def rename_window(request: Request, n: int, body: RenameBody) -> dict:
    row = await _window(request, n)
    await _tmux("rename-window", "-t", row.window_id, body.name)
    audit(request, "tmux.rename_window", window=row.window_id, session=row.session_name,
          old=row.window_name, new=body.name)
    _changed(request)
    return {"ok": True}


@api.delete("/sessions/{n}")
async def kill_session(request: Request, n: int) -> dict:
    sid, name = await _session(request, n)
    await _tmux("kill-session", "-t", sid)
    audit(request, "tmux.kill_session", session=sid, name=name)
    _changed(request)
    return {"ok": True}


@api.delete("/windows/{n}")
async def kill_window(request: Request, n: int) -> dict:
    row = await _window(request, n)
    await _tmux("kill-window", "-t", row.window_id)
    audit(request, "tmux.kill_window", window=row.window_id, session=row.session_name, name=row.window_name)
    _changed(request)
    return {"ok": True}


@api.delete("/panes/{n}")
async def kill_pane(request: Request, n: int) -> dict:
    row = await _pane(request, n)
    await _tmux("kill-pane", "-t", row.pane_id)
    audit(request, "tmux.kill_pane", pane=row.pane_id, target=row.target)
    _changed(request)
    return {"ok": True}


# --- events -----------------------------------------------------------------------------

@ws.websocket("/events")
async def events(websocket: WebSocket) -> None:
    if not await ws_tmux_gate(websocket):
        return
    svc = get_service(websocket.app)
    await websocket.accept()
    # The first snapshot must reflect tmux: a client connecting right after startup
    # used to get the empty pre-refresh model and then the real one as a "change".
    try:
        if svc.running:
            await asyncio.wait_for(svc.model.ready.wait(), 5.0)
        else:
            await svc.model.refresh()
    except Exception:
        pass
    await svc.hub.serve(websocket)
