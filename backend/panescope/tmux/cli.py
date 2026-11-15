"""Async wrapper around the ``tmux`` binary.

* Argument lists only, never shell strings; every call has a timeout.
* ``TMUX``/``TMUX_PANE`` are removed from the child environment so a backend
  started from inside a tmux pane behaves like the systemd service (no
  "current client" leaking into commands). The default socket is used (D12)
  unless ``PANESCOPE_TMUX_SOCKET`` names a private server (``tmux -L <name>``);
  tests and dev servers always set it (a private ``-L`` socket). Other servers of the user (``servers.py``)
  are reached with ``server=`` (``-S <socket> -N``), each call behind the version check.
* ``PANESCOPE_TMUX_BIN`` picks the binary; tmux < 3.8 is refused (P12/P22): 3.2a–3.6a
  segfault when a control client is mid-handshake during a notification.
* ``-F`` formats use ASCII unit separator ``\\x1f``: tmux escapes control
  characters in session/window names and pane titles (``\\037``), so it cannot
  occur inside a field. Records with the wrong field count are skipped.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

from .. import config

SEP = "\x1f"
DEFAULT_TIMEOUT = 5.0
TMUX_BIN = os.path.expanduser(config.value("tmux.bin"))
TMUX_SOCKET = config.value("tmux.socket")
if TMUX_SOCKET is not None and not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", TMUX_SOCKET):
    raise config.ConfigError(f"tmux.socket must match [A-Za-z0-9._-]{{1,64}}, got {TMUX_SOCKET!r}")
MIN_VERSION = (3, 8)  # P12/P22: 3.2a-3.6a segfault in control mode; 3.8 is what the panel is tested on
PANESCOPE_PREFIX = "panescope-"  # linked sessions of the terminal bridge (D23)


class TmuxError(RuntimeError):
    def __init__(self, msg: str, returncode: int | None = None, stderr: str = "") -> None:
        super().__init__(msg)
        self.returncode = returncode
        self.stderr = stderr


class ServerRefused(TmuxError):
    """The server failed the version check (``servers.gate``): no command was sent to it."""

    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"tmux server {name}: {reason}")
        self.name = name
        self.reason = reason


@dataclass(frozen=True)
class Server:
    """A tmux server other than the default one: its name and the socket discovery found (``servers.py``).
    The default server is ``None`` everywhere, so every call without a server behaves as before."""
    name: str
    socket: str


def base_argv(server: Server | None = None) -> list[str]:
    """``tmux`` plus the socket selection; every tmux invocation starts with this.

    Another server is reached by its socket (``-S``) and ``-N``: the panel never starts a server but the default."""
    if server is not None:
        return [TMUX_BIN, "-S", server.socket, "-N"]
    return [TMUX_BIN, "-L", TMUX_SOCKET] if TMUX_SOCKET else [TMUX_BIN]


def parse_version(text: str) -> tuple[int, int] | None:
    """``tmux 3.8`` / ``tmux 3.2a`` / ``tmux next-3.9`` -> (major, minor)."""
    m = re.search(r"(\d+)\.(\d+)", text)
    return (int(m.group(1)), int(m.group(2))) if m else None


class TmuxUnsupported(RuntimeError):
    """tmux missing or older than MIN_VERSION: the sessions view and terminals stay off (P22)."""


_status: dict | None = None


def tmux_status(refresh: bool = False) -> dict:
    """``{ok, version, need, bin, detail}`` for ``TMUX_BIN``.

    The first result is the gate for the whole process lifetime (P22): the model and
    the terminals start only if it passed. ``refresh`` re-runs ``-V`` for display
    (``/api/instance?recheck=1``) without changing the gate."""
    global _status
    if _status is not None and not refresh:
        return _status
    st = _probe_tmux()
    if _status is None:
        _status = st
    return st


def _probe_tmux() -> dict:
    need = f"{MIN_VERSION[0]}.{MIN_VERSION[1]}"
    st: dict = {"ok": False, "version": None, "need": need, "bin": TMUX_BIN, "detail": None}
    try:
        r = subprocess.run([TMUX_BIN, "-V"], capture_output=True, text=True, timeout=5)
        out = (r.stdout or r.stderr).strip()
    except FileNotFoundError:
        st["detail"] = f"{TMUX_BIN} not found"
    except (OSError, subprocess.TimeoutExpired) as e:
        st["detail"] = f"cannot run {TMUX_BIN} -V: {e}"
    else:
        v = parse_version(out)
        st["version"] = out.removeprefix("tmux ").strip() or None
        if v is None:
            st["detail"] = f"{TMUX_BIN} -V printed {out[:80]!r}"
        elif v < MIN_VERSION:
            st["detail"] = (f"{TMUX_BIN} is tmux {st['version']}; tmux >= {need} is required "
                            "(older control mode can crash the tmux server)")
        else:
            st["ok"] = True
    return st


def require_supported_tmux() -> str:
    """Raise TmuxUnsupported unless ``TMUX_BIN`` is tmux >= MIN_VERSION; returns ``tmux <version>``."""
    st = tmux_status()
    if not st["ok"]:
        raise TmuxUnsupported(st["detail"] + ". Set [tmux] bin in panescope.toml.")
    return f"tmux {st['version']}"


def child_env() -> dict[str, str]:
    """The environment of every tmux client we run. A client that starts a server hands it this environment, and
    the server hands it to every pane, so the secret is never in it."""
    drop = {"TMUX", "TMUX_PANE", *config.SECRET_ENV_NAMES}
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env.setdefault("LANG", "C.UTF-8")
    return env


async def run(*args: str, timeout: float = DEFAULT_TIMEOUT, check: bool = True,
              input: bytes | None = None, prefix: tuple[str, ...] = (), may_start_server: bool = False,
              server: Server | None = None) -> bytes:
    """Run ``tmux <args>`` and return stdout bytes. Raises TmuxError on failure/timeout.
    ``server``: another server than the default; its version check runs right before the call and a refusal
    (ServerRefused) means nothing was sent.
    ``prefix`` goes before tmux (``systemd-run ... --``, see ``new_session``). ``may_start_server``: the client's
    output goes to temporary files and only its exit is awaited, because a server it forks keeps the write end
    of an output pipe under uvloop (which the service runs on), so the pipe would never reach EOF."""
    for a in args:
        if not isinstance(a, str):
            raise TypeError(f"tmux argument must be str, got {type(a).__name__}")
    if server is not None:
        from . import servers
        await servers.gate(server)
        if may_start_server or prefix:
            raise ServerRefused(server.name, "the panel starts no server but the default")
    argv = base_argv(server) if server is not None else base_argv()
    with contextlib.ExitStack() as files:
        if may_start_server:
            o, e = files.enter_context(tempfile.TemporaryFile()), files.enter_context(tempfile.TemporaryFile())
        else:
            o = e = asyncio.subprocess.PIPE
        try:
            proc = await asyncio.create_subprocess_exec(
                *prefix, *argv, *args,
                stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
                stdout=o, stderr=e, env=child_env(),
            )
        except FileNotFoundError as ex:
            raise TmuxError(f"tmux {args[0] if args else ''}: cannot run "
                            f"{ex.filename or (prefix or argv)[0]}: {ex.strerror}") from None
        try:
            if may_start_server:
                await asyncio.wait_for(proc.wait(), timeout)
                o.seek(0)
                e.seek(0)
                out, err = o.read(), e.read()
            else:
                out, err = await asyncio.wait_for(proc.communicate(input), timeout)
        except asyncio.TimeoutError:
            _kill(proc)
            await proc.wait()
            raise TmuxError(f"tmux {args[0] if args else ''} timed out") from None
        except asyncio.CancelledError:
            _kill(proc)
            raise
    if check and proc.returncode != 0:
        msg = err.decode("utf-8", "replace").strip()
        raise TmuxError(f"tmux {args[0] if args else ''}: {msg or 'failed'}", proc.returncode, msg)
    return out


# --- a new server outside the panel's own unit (P54) -----------------------------

SYSTEMD_RUN = "systemd-run"
SCOPE_ARGV = ("--user", "--scope", "--quiet", "--collect", "--description=tmux server started by panescope", "--")


def in_service_unit(cgroup_file: str = "/proc/self/cgroup") -> bool:
    """True when this process lives in a systemd service's cgroup (``.../panescope.service``): stopping or
    restarting that unit ends every process in it, a tmux server forked from here included (KillMode
    control-group). Without /proc (no systemd either) it is False."""
    try:
        with open(cgroup_file) as f:
            lines = f.read().splitlines()
    except OSError:
        return False
    return any(ln.split(":", 2)[-1].rstrip("/").endswith(".service") for ln in lines)


async def server_running(server: Server | None = None) -> bool:
    try:
        await run("list-sessions", "-F", "#{session_id}", server=server)
        return True
    except TmuxError:
        return False


async def new_session(*args: str, server: Server | None = None) -> bytes:
    """``tmux new-session <args>``. When no server runs and the backend lives in a systemd service, the server
    this starts would be a child of the service and die at its next restart (P54); so the command runs through
    ``systemd-run --user --scope``, which puts it, and the server it forks, in a transient scope of its own.
    The unit keeps KillMode=control-group for its other children. A missing or failing systemd-run is an
    error (TmuxError naming systemd-run), never a silent fallback to a server inside the unit.
    On another server (``server``) it never starts one (``-N``)."""
    if server is not None:
        return await run("new-session", *args, server=server)
    if in_service_unit() and not await server_running():
        try:
            return await run("new-session", *args, timeout=15, prefix=(SYSTEMD_RUN, *SCOPE_ARGV),
                             may_start_server=True)
        except TmuxError as e:
            if "duplicate session" in str(e):
                raise
            raise TmuxError(f"{e}. No tmux server runs, and the panel starts one only in its own systemd scope "
                            f"({SYSTEMD_RUN} --user --scope), so that a restart of the service cannot end it. "
                            "Start tmux once from a shell (tmux new-session -d), then try again.",
                            e.returncode, e.stderr) from None
    return await run("new-session", *args, may_start_server=True)


def _kill(proc: asyncio.subprocess.Process) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _lines(out: bytes) -> list[str]:
    return [ln for ln in out.decode("utf-8", "replace").split("\n") if ln]


def _int(s: str, default: int = 0) -> int:
    try:
        return int(s)
    except ValueError:
        return default


# --- panes ------------------------------------------------------------------

PANE_FIELDS = (
    "session_id", "session_name", "session_created",
    "window_id", "window_index", "window_name", "window_active", "window_zoomed_flag",
    "pane_id", "pane_index", "pane_width", "pane_height", "pane_active", "pane_pid",
    "pane_dead", "pane_in_mode", "pane_current_command", "pane_current_path", "pane_title",
)
PANE_FORMAT = SEP.join("#{%s}" % f for f in PANE_FIELDS)


@dataclass
class PaneRow:
    session_id: str
    session_name: str
    session_created: int
    window_id: str
    window_index: int
    window_name: str
    window_active: bool
    window_zoomed: bool
    pane_id: str
    pane_index: int
    width: int
    height: int
    active: bool
    pane_pid: int
    dead: bool
    in_mode: bool
    current_command: str
    cwd: str
    title: str

    @property
    def target(self) -> str:
        return f"{self.session_name}:{self.window_index}.{self.pane_index}"


def parse_panes(out: bytes) -> list[PaneRow]:
    rows: list[PaneRow] = []
    for ln in _lines(out):
        f = ln.split(SEP)
        if len(f) != len(PANE_FIELDS):
            continue
        if not (f[0].startswith("$") and f[3].startswith("@") and f[8].startswith("%")):
            continue
        rows.append(PaneRow(
            session_id=f[0], session_name=f[1], session_created=_int(f[2]),
            window_id=f[3], window_index=_int(f[4]), window_name=f[5],
            window_active=f[6] == "1", window_zoomed=f[7] == "1",
            pane_id=f[8], pane_index=_int(f[9]), width=_int(f[10]), height=_int(f[11]),
            active=f[12] == "1", pane_pid=_int(f[13]), dead=f[14] == "1", in_mode=f[15] == "1",
            current_command=f[16], cwd=f[17], title=f[18],
        ))
    return rows


async def list_panes(server: Server | None = None) -> list[PaneRow]:
    """All panes of all sessions (``list-panes -a``); [] when no server is running."""
    try:
        out = await run("list-panes", "-a", "-F", PANE_FORMAT, server=server)
    except TmuxError as e:
        if _no_server(e):
            return []
        raise
    return parse_panes(out)


# --- sessions / clients -----------------------------------------------------

SESSION_FIELDS = ("session_id", "session_name", "session_created")
SESSION_FORMAT = SEP.join("#{%s}" % f for f in SESSION_FIELDS)


def parse_sessions(out: bytes) -> list[tuple[str, str, int]]:
    res = []
    for ln in _lines(out):
        f = ln.split(SEP)
        if len(f) == 3 and f[0].startswith("$"):
            res.append((f[0], f[1], _int(f[2])))
    return res


async def list_sessions(server: Server | None = None) -> list[tuple[str, str, int]]:
    try:
        out = await run("list-sessions", "-F", SESSION_FORMAT, server=server)
    except TmuxError as e:
        if _no_server(e):
            return []
        raise
    return parse_sessions(out)


CLIENT_FIELDS = ("client_name", "client_session", "client_control_mode", "client_pid")
CLIENT_FORMAT = SEP.join("#{%s}" % f for f in CLIENT_FIELDS)


@dataclass
class ClientRow:
    name: str
    session: str
    control: bool
    pid: int


def parse_clients(out: bytes) -> list[ClientRow]:
    res = []
    for ln in _lines(out):
        f = ln.split(SEP)
        if len(f) == len(CLIENT_FIELDS):
            res.append(ClientRow(f[0], f[1], f[2] == "1", _int(f[3])))
    return res


async def list_clients(server: Server | None = None) -> list[ClientRow]:
    try:
        out = await run("list-clients", "-F", CLIENT_FORMAT, server=server)
    except TmuxError as e:
        if _no_server(e):
            return []
        raise
    return parse_clients(out)


def user_attached(clients: list[ClientRow]) -> dict[str, int]:
    """Session name -> number of *user* clients (no control clients, no panescope-* sessions)."""
    counts: dict[str, int] = {}
    for c in clients:
        if c.control or not c.session or c.session.startswith(PANESCOPE_PREFIX):
            continue
        counts[c.session] = counts.get(c.session, 0) + 1
    return counts


async def list_panes_clients(server: Server | None = None) -> tuple[list[PaneRow], list[ClientRow]]:
    """``list-panes -a`` and ``list-clients`` in ONE tmux invocation (the structure poll).

    Each record is tagged (``P``/``C`` + SEP) so the two outputs can be told apart;
    halves the forks of the 2-s poll. ([], []) when no server/sessions exist."""
    try:
        out = await run("list-panes", "-a", "-F", "P" + SEP + PANE_FORMAT, ";",
                        "list-clients", "-F", "C" + SEP + CLIENT_FORMAT, server=server)
    except TmuxError as e:
        if _no_server(e):
            return [], []
        raise
    tag_p, tag_c = ("P" + SEP).encode(), ("C" + SEP).encode()
    panes, clients = [], []
    for ln in out.split(b"\n"):
        if ln.startswith(tag_p):
            panes.append(ln[2:])
        elif ln.startswith(tag_c):
            clients.append(ln[2:])
    return parse_panes(b"\n".join(panes)), parse_clients(b"\n".join(clients))


def _no_server(e: TmuxError) -> bool:
    s = e.stderr.lower()
    # "no current target": a server kept alive with exit-empty off but no sessions (tmux 3.8)
    return ("no server running" in s or "error connecting" in s or "no sessions" in s
            or "no current target" in s)


# --- capture ----------------------------------------------------------------

@dataclass
class Capture:
    data: bytes
    width: int
    height: int
    cursor_x: int
    cursor_y: int
    cursor_visible: bool = True
    alternate: bool = False
    extra: dict = field(default_factory=dict)


_CAP_INFO = SEP.join(["CAPINFO", "#{cursor_x}", "#{cursor_y}", "#{pane_width}", "#{pane_height}",
                      "#{cursor_flag}", "#{alternate_on}"])


async def capture(pane_id: str, *, lines: int = 0, escapes: bool = True, join: bool = False,
                  server: Server | None = None) -> Capture:
    """capture-pane plus cursor/size in one tmux invocation.

    ``lines`` = scrollback lines above the visible screen (``-S -lines``).
    The trailing info line is produced by ``display -p`` chained with ``;``.
    """
    args = ["capture-pane", "-p", "-t", pane_id]
    if escapes:
        args.append("-e")
    if join:
        args.append("-J")
    if lines > 0:
        args += ["-S", f"-{int(lines)}"]
    args += [";", "display-message", "-p", "-t", pane_id, _CAP_INFO]
    out = await run(*args, server=server)
    body, sep, info = out.rstrip(b"\n").rpartition(b"\n")
    if not sep:  # empty capture: only the info line
        body, info = b"", out.rstrip(b"\n")
    f = info.decode("utf-8", "replace").split(SEP)
    if len(f) != 7 or f[0] != "CAPINFO":
        raise TmuxError("unexpected capture output")
    return Capture(data=body, cursor_x=_int(f[1]), cursor_y=_int(f[2]), width=_int(f[3]),
                   height=_int(f[4]), cursor_visible=f[5] != "0", alternate=f[6] == "1")


async def capture_screen_lines(pane_id: str, server: Server | None = None) -> list[str]:
    """Visible screen as plain text lines (``capture-pane -p -J``) for the classifier (D21)."""
    out = await run("capture-pane", "-p", "-J", "-t", pane_id, server=server)
    return out.decode("utf-8", "replace").split("\n")[:-1] if out.endswith(b"\n") else \
        out.decode("utf-8", "replace").split("\n")


def reset_bytes(cap: Capture) -> bytes:
    """Terminal bytes that redraw a preview of exactly ``width`` x ``height``:
    clear, rows joined with CRLF (rows are not -J joined, so exact-width rows wrap
    correctly), SGR reset, cursor position and visibility."""
    rows = cap.data.split(b"\n")
    out = bytearray(b"\x1b[0m\x1b[H\x1b[2J\x1b[3J")
    out += b"\x1b[0m\r\n".join(rows)
    out += b"\x1b[0m"
    out += f"\x1b[{cap.cursor_y + 1};{cap.cursor_x + 1}H".encode()
    out += b"\x1b[?25h" if cap.cursor_visible else b"\x1b[?25l"
    return bytes(out)
