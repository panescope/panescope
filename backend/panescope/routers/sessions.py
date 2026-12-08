"""Sessions cockpit REST + ``/ws/events`` (D17–D24).

* Ids in URLs are numbers (``/api/panes/7`` = ``%7``), D17.
* ``?server=<name>`` picks the tmux server (omitted: the default one, as before). The name must be a listed,
  not hidden, watchable server, else 404 without repeating it; it is looked up in the registry and never turned
  into a path. Every call to another server runs its version check first (``cli.run``); a refusal is a 404.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .. import slowio
from ..files.paths import PathError, root_of_path, validate_rel
from ..security import audit
from ..tmux import TmuxService, cli, get_registry, get_service
from ..tmux.model import TmuxModel, is_user_session

log = logging.getLogger("panescope.sessions")

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
ALLOWED_KEYS = frozenset(
    "Enter Escape Tab BTab BSpace Up Down Left Right Home End PageUp PageDown "
    "C-c C-d C-z C-l C-a C-e C-u C-r C-j y n 1 2 3".split())
PRESETS = {"shell": None, "claude": "claude", "codex": "codex", "agy": "agy"}
CWD_VAR = "PANESCOPE_CWD"            # a new session's folder on a marked drive, in the session's environment
CD_LINE = f'cd -- "${CWD_VAR}"'      # typed into its pane: the same text in sh, bash, zsh and fish


def _literal(path: str) -> str:
    """``path`` as tmux must be given it where it expands formats (``new-session -c``): ``#(...)`` in a
    folder's name would run as a command. A doubled ``#`` is read as one literal ``#``; a run of ``#``
    right before ``[`` is kept by tmux as it is, whatever its length, so such a run is left alone."""
    return re.sub(r"#(?!#*\[)", "##", path)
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
    reg = get_registry(app)
    await reg.start()   # the default server's watcher, as before, and the scan for the others
    try:
        yield
    finally:
        await reg.stop()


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


# --- the server ----------------------------------------------------------------------------

SERVER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


@dataclass(frozen=True)
class On:
    """The server a request acts on."""
    name: str
    ref: cli.Server | None        # what the tmux calls take: None = the default server; else ServerInfo.ref
    svc: TmuxService | None       # its running watcher (the default server's always)


async def resolve_server(app, name: str | None) -> On | None:
    """``?server=`` -> the server, or None when it is not a listed, not hidden, watchable server."""
    reg = get_registry(app)
    if name is None:
        return On(reg.default_name, None, reg.default)
    if not SERVER_RE.fullmatch(name):
        return None
    info = await reg.find(name)
    if info is None:
        return None
    if info.default:
        return On(info.name, None, reg.default)
    if not info.watchable:
        return None
    return On(info.name, info.ref, reg.service(info.name))


async def on_server(request: Request, server: str | None = Query(None)) -> On:
    """Dependency of every sessions route. No constraint on the Query itself: a 422 would echo the value."""
    on = await resolve_server(request.app, server)
    if on is None:
        raise HTTPException(404, "not found")
    return on


def _tmux_failed(e: cli.TmuxError) -> HTTPException:
    if isinstance(e, cli.ServerRefused):   # failed its version check just now: nothing was sent
        return HTTPException(404, "not found")
    return HTTPException(503, f"tmux unavailable: {e}")


# --- target resolution -----------------------------------------------------------------

def _scope(request: Request):
    return get_service(request.app).model.scope


async def _rows(on: On) -> list[cli.PaneRow]:
    try:
        return await cli.list_panes(server=on.ref)
    except cli.TmuxError as e:
        raise _tmux_failed(e) from None


def _pick(rows: list[cli.PaneRow], key, scope) -> cli.PaneRow:
    """First row matching ``key`` in a user session; 403 if only panescope-*/out of scope; 404 if none."""
    matches = [r for r in rows if key(r)]
    if not matches:
        raise HTTPException(404, "not found")
    for r in matches:
        if is_user_session(r.session_name, scope):
            return r
    raise HTTPException(403, "forbidden target")


async def _pane(request: Request, on: On, n: int) -> cli.PaneRow:
    pid = f"%{n}"
    return _pick(await _rows(on), lambda r: r.pane_id == pid, _scope(request))


async def _window(request: Request, on: On, n: int) -> cli.PaneRow:
    wid = f"@{n}"
    return _pick(await _rows(on), lambda r: r.window_id == wid, _scope(request))


async def _session(request: Request, on: On, n: int) -> tuple[str, str]:
    sid = f"${n}"
    try:
        sessions = await cli.list_sessions(server=on.ref)
    except cli.TmuxError as e:
        raise _tmux_failed(e) from None
    for s_id, name, _ in sessions:
        if s_id == sid:
            if not is_user_session(name, _scope(request)):
                raise HTTPException(403, "forbidden target")
            return s_id, name
    raise HTTPException(404, "not found")


async def _name_taken(on: On, name: str) -> bool:
    try:
        return any(n == name for _, n, _ in await cli.list_sessions(server=on.ref))
    except cli.TmuxError as e:
        raise _tmux_failed(e) from None


async def _tmux(on: On, *args: str, input: bytes | None = None, runner=None) -> bytes:
    try:
        return await (runner(*args, server=on.ref) if runner else cli.run(*args, input=input, server=on.ref))
    except cli.ServerRefused as e:
        raise _tmux_failed(e) from None
    except cli.TmuxError as e:
        log.warning("tmux action failed: %s", e)
        raise HTTPException(409 if "duplicate" in str(e) else 500, str(e)) from None


def _resolve_cwd(cwd: str | None) -> str:
    if not cwd:
        return str(HOME)
    if "\0" in cwd or len(cwd) > 4096:
        raise HTTPException(422, "invalid cwd")
    # resolved by the slow-drive walk (``os.path.realpath`` itself when no drive is marked): no Python
    # version's resolver decides whether a path leads onto a marked drive
    p = Path(slowio.realpath(os.path.expanduser(cwd)))
    home = Path(slowio.realpath(os.fspath(HOME)))
    if p == home or home in p.parents:
        try:
            is_dir = p.is_dir()
        except OSError:  # a part longer than the file system allows ("name too long")
            is_dir = False
        if not is_dir:
            raise HTTPException(422, "cwd does not exist")
        return str(p)
    # D61: a cwd lexically inside the projects root that passes D48 is accepted even when
    # a symlink inside the root takes it elsewhere (D49). Kept lexical, never normalised;
    # "~" and "~/…" are judged as their absolute form, nothing else.
    lex = _projects_cwd(_home_form(cwd))
    if lex is None:
        raise HTTPException(422, "cwd must be under the home directory")
    if not os.path.isdir(lex):
        raise HTTPException(422, "cwd does not exist")
    return lex


_REFUSED = "refused"   # _cwd_drive: the route refuses this cwd whatever the drive holds


def _cwd_drive(cwd: str | None) -> str | None:
    """The marked drive (``[storage] slow``) that ``_resolve_cwd(cwd)`` would touch, or None; found without
    touching it (``slowio.drive_of``): the typed path, the home folder, and the lexical form D61 checks.

    ``_REFUSED`` when the typed path leads onto a marked drive that is mounted outside the home folder and the
    path is not lexically inside a projects root (D61): the route refuses it as it refuses any path outside
    (``_resolve_cwd``'s 422), so the answer never says that a path outside leads onto a drive. (A link on
    that drive back into the home folder is refused too: it is not followed.)"""
    mk = slowio.marked() if cwd and "\0" not in cwd and len(cwd) <= 4096 else None
    if mk is None:
        return None
    ex = os.path.expanduser(cwd)
    if not ex.startswith("/"):
        ex = os.path.join(os.getcwd(), ex)
    lex = _home_form(cwd)
    home_d, home = slowio.reach(str(HOME), mk)
    if home_d is not None:
        return home_d
    ex_d = slowio.reach(ex, mk)[0]
    entered = slowio.walk(ex, mk).drive if ex_d is not None else None   # not one reach only assumes (a loop)
    lex_in_root = lex.startswith("/") and _projects_cwd(lex) is not None
    if entered is not None and not lex_in_root and not (entered == home or entered.startswith(home.rstrip("/") + "/")):
        return _REFUSED
    return ex_d or (slowio.reach(lex, mk)[0] if lex.startswith("/") else None)


class _OnDrive:
    def __init__(self, drive: str) -> None:
        self.drive = drive


def _no_answer(e: slowio.NoAnswer) -> JSONResponse:
    return JSONResponse(slowio.error_body(e.drive), status_code=slowio.STATUS)


async def resolve_cwd(cwd: str | None) -> str:
    """``_resolve_cwd`` off the event loop: in the shared pool, or, for a directory that leads onto a drive
    marked as slow, in that drive's pool under its limit (``slowio.NoAnswer`` when it passes)."""
    return (await resolve_cwd_on(cwd))[0]


async def resolve_cwd_on(cwd: str | None) -> tuple[str, str | None]:
    """:func:`resolve_cwd`, with the marked drive the folder leads onto (or None)."""
    def first():
        d = _cwd_drive(cwd)
        if d is _REFUSED:
            raise HTTPException(422, "cwd must be under the home directory")
        return _OnDrive(d) if d is not None else _resolve_cwd(cwd)
    res = await asyncio.to_thread(first)
    if isinstance(res, _OnDrive):
        return await slowio.run(res.drive, _resolve_cwd, cwd), res.drive
    return res, None


def _start_folder() -> str:
    """Where tmux starts a session whose folder lies on a marked drive: the home folder, or ``/`` when that
    lies on one too (found without touching it)."""
    return "/" if slowio.drive_of(os.fspath(HOME)) is not None else os.fspath(HOME)


def _home_form(p: str) -> str:
    """``~`` and ``~/…`` with the home folder put in front, lexically (as the dialog's ``expandHome``
    does); any other text unchanged."""
    if p == "~" or p.startswith("~/"):
        return str(HOME).rstrip("/") + p[1:]
    return p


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


MAX_SUGGEST = 50          # folders offered at most
MAX_SCAN = 10_000         # folders that match the typed start collected from one folder at most
MAX_READ = 200_000        # names read from one folder at most (a huge folder cannot stall the call)


def _accepted(cwd: str) -> str | None:
    """What ``POST /api/sessions`` would use for ``cwd``, or None where it would refuse."""
    try:
        return _resolve_cwd(cwd)
    except (HTTPException, OSError, ValueError):
        return None


def suggest_dirs(text: str) -> list[str]:
    """The folders under what is typed that a new session would accept (``_suggest``)."""
    got = _suggest(text)
    return [] if got is None else _offers(*got[:3], [])


def _offers(base: str, real: str, names: list[str], more: list[str]) -> list[str]:
    """``names`` (accepted, sorted) and ``more`` (accepted elsewhere) as offers in the typed form."""
    return [base + n for n in sorted({*names, *more}, key=lambda s: (s.lower(), s))[:MAX_SUGGEST]]


def _suggest(text: str, mk=None):
    """The folders under what is typed that a new session would accept as its directory.

    ``text`` (absolute or ``~``) is split at its last ``/`` into a folder and the start of a name. The
    folder must itself be accepted by ``_resolve_cwd``, so nothing outside the home folder and the
    projects roots is ever listed, and each offer ``<folder>/<name>`` is checked by ``_resolve_cwd`` again
    before it is offered: a symlink out of the home folder is left out, one inside a projects root stays
    (D61). Every refusal, error or odd input gives ``[]``, so the answer never tells whether a path
    exists. Hidden folders only when the typed name starts with a dot. Sorted, at most ``MAX_SUGGEST``.

    ``(base, real, the accepted names, the names that lead onto a marked drive [(name, drive)])``, or None for
    ``[]``. With ``mk`` (``slowio.Marked``), nothing on a marked drive is touched: a typed folder that leads
    onto one gives ``_OnDrive``, and the names that do are left to the caller, unchecked."""
    if (not isinstance(text, str) or "\0" in text or len(text) > 4096 or "/" not in text
            or not text.startswith(("/", "~"))):
        return None
    cut = text.rindex("/") + 1
    base, start = text[:cut], text[cut:]
    if start == ".." or any(p in (".", "..") for p in base.split("/")):
        return None
    if not os.path.isabs(os.path.expanduser(base)):   # "~nosuchuser/" stays relative: never the process's cwd
        return None
    # "~/" is judged as the dialog sends it at create (expandHome, the instance's home), so a folder
    # lexically inside a projects root under the home folder (D61) is found in the "~" form too; the
    # offers keep the typed form.
    real = _home_form(base)
    if mk is not None and (d := _cwd_drive(real.rstrip("/") or "/")) is not None:
        return None if d is _REFUSED else _OnDrive(d)
    folder = _accepted(real.rstrip("/") or "/")
    if folder is None:
        return None
    walked = slowio.reach(folder, mk)[1] if mk is not None else folder
    names: list[str] = []
    slow: list[tuple[str, str]] = []
    checked = 0
    try:
        with os.scandir(folder) as it:
            for i, e in enumerate(it):
                if i >= MAX_READ or checked >= MAX_SCAN:
                    break
                n = e.name
                if not n.startswith(start) or (n.startswith(".") and not start.startswith(".")):
                    continue
                if mk is not None and (d := _slow_child(e, mk, walked)) is not None:
                    checked += 1
                    slow.append((n, d))
                    continue
                try:
                    if not e.is_dir():   # follows a symlink; where it leads is judged by _accepted below
                        continue
                except OSError:
                    continue
                checked += 1   # folders only: the files of a large folder never hide its folders
                names.append(n)
    except (OSError, ValueError):
        return None
    out: list[str] = []
    for n in sorted(names, key=lambda s: (s.lower(), s)):
        if _accepted(real + n) is not None:
            out.append(n)
            if len(out) >= MAX_SUGGEST:
                break
    return base, real, out, slow


def _slow_child(e: os.DirEntry, mk, walked: str) -> str | None:
    """The marked drive a folder's entry leads onto: a mount point of it by the path's text, a link into it
    by its walk; None otherwise (nothing on a marked drive is touched). A link whose walk meets a loop and
    no drive is an ordinary entry: the kernel gives up on it within the steps the walk took."""
    child = f"{walked.rstrip('/')}/{e.name}"
    if (d := mk.test(child)) is not None:
        return d
    try:
        if not e.is_symlink():
            return None
    except OSError:
        return None
    return slowio.walk(child, mk).drive


def _accepted_names(real: str, names: list[str]) -> list[str]:
    return [n for n in names if _accepted(real + n) is not None]


async def suggest(text: str):
    """``suggest_dirs`` off the event loop, nothing on a marked drive touched in the shared pool: a typed
    folder on one is listed in its pool (``slowio.NoAnswer`` when the limit passes); names in an ordinary
    folder that lead onto one are checked there, and left out when their drive does not answer."""
    mk = await asyncio.to_thread(slowio.marked)
    if mk is None:
        return await asyncio.to_thread(suggest_dirs, text)
    got = await asyncio.to_thread(_suggest, text, mk)
    if isinstance(got, _OnDrive):
        return await slowio.run(got.drive, suggest_dirs, text)
    if got is None:
        return []
    base, real, names, slow = got
    groups: dict[str, list[str]] = {}
    for n, d in slow:
        groups.setdefault(d, []).append(n)

    async def one(d: str, ns: list[str]) -> list[str]:
        try:
            return await slowio.run(d, _accepted_names, real, ns)
        except slowio.NoAnswer:
            return []
    more = [n for got_ in await asyncio.gather(*(one(d, ns) for d, ns in groups.items())) for n in got_]
    return _offers(base, real, names, more)


def _changed(on: On) -> None:
    if on.svc is not None:
        on.svc.model.structure_changed()


def _tagged(app, on: On, snap: dict) -> dict:
    """A snapshot with ``server`` on each session and the list of every server found."""
    return {**snap, "sessions": [{**s, "server": on.name} for s in snap["sessions"]],
            "servers": get_registry(app).hub.server_list()}


async def _snapshot(app, on: On) -> dict:
    """The server's sessions: from its watcher, or (a server nobody watches) one listing, no control client."""
    if on.ref is None:
        await on.svc.ensure_fresh()   # the default server: as before
        return on.svc.model.snapshot()
    try:
        if on.svc is not None:
            await on.svc.ensure_fresh()
            return on.svc.model.snapshot()
        model = TmuxModel(None, server=on.ref)
        await model.refresh()
        return model.snapshot()
    except cli.TmuxError as e:
        raise _tmux_failed(e) from None


# --- read ---------------------------------------------------------------------------

@api.get("/sessions")
async def list_sessions(request: Request, on: On = Depends(on_server)) -> dict:
    return _tagged(request.app, on, await _snapshot(request.app, on))


@api.get("/sessions/dirs")
async def session_dirs(path: str = Query("")) -> dict:
    """Folder suggestions for the new-session dialog: only what ``POST /api/sessions`` would accept,
    ``[]`` for anything else (``suggest_dirs``). No constraint on the Query: a 422 would echo the value."""
    try:
        return {"dirs": await suggest(path)}
    except slowio.NoAnswer as e:
        return _no_answer(e)


@api.get("/panes/{n}/capture")
async def capture(request: Request, n: int, lines: int = Query(200, ge=0, le=2000),
                  on: On = Depends(on_server)) -> dict:
    row = await _pane(request, on, n)
    try:
        cap = await cli.capture(row.pane_id, lines=lines, escapes=True, join=True, server=on.ref)
    except cli.TmuxError:
        raise HTTPException(404, "not found") from None
    return {"pane": row.pane_id, "server": on.name, "data": cap.data.decode("utf-8", "replace"), "width": cap.width,
            "height": cap.height, "cursor": {"x": cap.cursor_x, "y": cap.cursor_y}}


# --- actions --------------------------------------------------------------------------

@api.post("/panes/{n}/keys")
async def send_keys(request: Request, n: int, body: KeysBody, on: On = Depends(on_server)) -> dict:
    row = await _pane(request, on, n)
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
        await _tmux(on, *args, input=data if data else None)
        # P56: never the text itself, not even its start (a pasted password would sit in journald)
        audit(request, "tmux.keys", server=on.name, pane=p, target=row.target, text_len=len(body.text),
              enter=body.enter)
    else:
        await _tmux(on, "send-keys", "-t", p, *body.keys)
        audit(request, "tmux.keys", server=on.name, pane=p, target=row.target, keys=body.keys)
    return {"ok": True}


@api.post("/sessions", status_code=201)
async def new_session(request: Request, body: NewSessionBody, on: On = Depends(on_server)) -> dict:
    scope = _scope(request)
    if not is_user_session(body.name, scope):
        raise HTTPException(403, "name outside the panel's scope")
    try:
        cwd, drive = await resolve_cwd_on(body.cwd)
    except slowio.NoAnswer as e:
        return _no_answer(e)
    start = cwd
    if drive is not None:
        # tmux's server changes into a new session's folder itself: on a drive that stops answering, the
        # server (and every session on it) would wait there. It starts elsewhere; the pane's shell goes there.
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in cwd):
            raise HTTPException(422, "invalid cwd")
        start = await asyncio.to_thread(_start_folder)
    if await _name_taken(on, body.name):
        raise HTTPException(409, "session name already exists")
    # P54: a server it has to start lives outside the service's cgroup (cli.new_session)
    # (another server: never started, cli.new_session)
    # A folder on a marked drive reaches the pane's shell through the session's environment (tmux does not
    # expand ``-e`` values): the typed line is a constant, so no byte of the folder's name is ever shell text.
    env = ("-e", f"{CWD_VAR}={cwd}") if drive is not None else ()
    out = await _tmux(on, "-d", "-s", body.name, *env, "-c", _literal(start), "-P", "-F",
                      "#{session_id} #{pane_id}", runner=cli.new_session)
    sid, _, pane = out.decode().strip().partition(" ")
    try:
        if drive is not None:
            await _tmux(on, "send-keys", "-t", f"{sid}:", "-l", CD_LINE, ";", "send-keys", "-t", f"{sid}:", "Enter")
        cmd = PRESETS[body.preset]
        if cmd:
            await _tmux(on, "send-keys", "-t", f"{sid}:", "-l", cmd, ";", "send-keys", "-t", f"{sid}:", "Enter")
    finally:   # the session exists from here on, whatever the keys did (D24)
        audit(request, "tmux.new_session", server=on.name, session=sid, name=body.name, cwd=cwd,
              preset=body.preset)
    if on.svc is not None:
        try:
            await on.svc.model.refresh()
        except cli.TmuxError as e:
            raise _tmux_failed(e) from None
        snap = on.svc.model.snapshot()
    else:
        snap = await _snapshot(request.app, on)
    sess = next((s for s in snap["sessions"] if s["id"] == sid), None)
    if sess is None:
        sess = {"id": sid, "name": body.name, "attached": 0, "created": 0, "windows": []}
    # the new session's only pane, so the SPA can open its terminal at once
    return {"session": {**sess, "server": on.name}, "pane": pane if pane.startswith("%") else None}


@api.patch("/sessions/{n}")
async def rename_session(request: Request, n: int, body: RenameBody, on: On = Depends(on_server)) -> dict:
    sid, old = await _session(request, on, n)
    if body.name != old:
        if not is_user_session(body.name, _scope(request)):
            raise HTTPException(403, "name outside the panel's scope")
        if await _name_taken(on, body.name):
            raise HTTPException(409, "session name already exists")
        await _tmux(on, "rename-session", "-t", sid, body.name)
    audit(request, "tmux.rename_session", server=on.name, session=sid, old=old, new=body.name)
    _changed(on)
    return {"ok": True}


@api.patch("/windows/{n}")
async def rename_window(request: Request, n: int, body: RenameBody, on: On = Depends(on_server)) -> dict:
    row = await _window(request, on, n)
    await _tmux(on, "rename-window", "-t", row.window_id, body.name)
    audit(request, "tmux.rename_window", server=on.name, window=row.window_id, session=row.session_name,
          old=row.window_name, new=body.name)
    _changed(on)
    return {"ok": True}


@api.delete("/sessions/{n}")
async def kill_session(request: Request, n: int, on: On = Depends(on_server)) -> dict:
    sid, name = await _session(request, on, n)
    await _tmux(on, "kill-session", "-t", sid)
    audit(request, "tmux.kill_session", server=on.name, session=sid, name=name)
    _changed(on)
    return {"ok": True}


@api.delete("/windows/{n}")
async def kill_window(request: Request, n: int, on: On = Depends(on_server)) -> dict:
    row = await _window(request, on, n)
    await _tmux(on, "kill-window", "-t", row.window_id)
    audit(request, "tmux.kill_window", server=on.name, window=row.window_id, session=row.session_name,
          name=row.window_name)
    _changed(on)
    return {"ok": True}


@api.delete("/panes/{n}")
async def kill_pane(request: Request, n: int, on: On = Depends(on_server)) -> dict:
    row = await _pane(request, on, n)
    await _tmux(on, "kill-pane", "-t", row.pane_id)
    audit(request, "tmux.kill_pane", server=on.name, pane=row.pane_id, target=row.target)
    _changed(on)
    return {"ok": True}


# --- events -----------------------------------------------------------------------------

@ws.websocket("/events")
async def events(websocket: WebSocket) -> None:
    if not await ws_tmux_gate(websocket):
        return
    reg = get_registry(websocket.app)
    svc = reg.default
    await websocket.accept()
    # The first snapshot must reflect tmux: a client connecting right after startup
    # used to get the empty pre-refresh model and then the real one as a "change".
    # One connection serves every server: the client names them ({"t": "servers"}, tmux/hub.py).
    try:
        if svc.running:
            await asyncio.wait_for(svc.model.ready.wait(), 5.0)
        else:
            await svc.model.refresh()
    except Exception:
        pass
    await reg.hub.serve(websocket)
