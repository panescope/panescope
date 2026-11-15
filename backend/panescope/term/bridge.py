"""D23 — browser terminal on one pane via a per-terminal control-mode client.

tmux 3.8 removed the ``active-pane`` client flag, so a normal attached client can
no longer have a pane of its own: ``select-pane`` always moves the *window's*
active pane, which the user's own client uses. The bridge therefore never
attaches a normal client. Lifecycle of one browser terminal on pane ``%n``:

1. Resolve ``%n`` to a user session that contains it (``list-panes -a``;
   ``panescope-*`` sessions are never a target).
2. ``new-session -d -t <session> -s panescope-<tag>-<12 hex>`` (grouped, so the pane stays
   reachable if it moves between the group's windows; ``<tag>``: see "Several instances" below).
3. ``tmux -C attach-session -t =panescope-…`` over pipes, then ``destroy-unattached on``
   (only once attached, see ``_open``). A control client that never
   sends ``refresh-client -C`` takes no part in window sizing, and nothing here
   selects a window or pane, so the user's size, current window, active pane
   and zoom are untouched.
4. One command line ``display-message ; capture-pane ; capture-pane -a`` gives an
   atomic snapshot (cursor, modes, size, history, screen); ``%output`` that
   arrives before its reply is already in it and is dropped. The snapshot is
   painted as terminal bytes, then ``%output %n`` is forwarded raw. Output of the
   group's other panes is switched off (``refresh-client -A '%m:off'``) the first
   time it shows up.
5. Browser input → ``send-keys -t %n -H <hex>`` (raw bytes, explicit target).
6. The pane's size comes from ``%layout-change`` (visible layout first, so a
   zoomed pane reports the window size); the browser only follows it.
7. On close: EOF on the client's stdin (detach), ``kill-session panescope-…``, reap.
   Never a signal to a tmux process.

Verified on tmux 3.8 (D23) with a real second client.

Several instances on one tmux server: every name this module creates carries the instance's tag, eight hex
digits of the sha256 of its resolved state directory (``instance_tag``), so the session prefix is
``panescope-<tag>-`` and the pin option ``@panescope_pinned_<tag>``. An instance collects and restores only
its own. Every ``panescope-*`` session stays hidden from every instance and is never a target.
Names from versions before the tag (``panescope-<12 hex>``, ``@panescope_pinned``) belong to the instance
whose state directory already held data when it first ran with the tag: the file ``tmux-legacy`` in the
state directory records that once (``owner`` / ``none``), and only that instance collects them, and only on
the default server (versions before the tag knew no other).

Several servers: every function and terminal takes the server (``cli.Server`` from the registry's
``ServerInfo.ref``; None = the default server, as before). Every command to another server runs its version
check first (``servers.gate``); a refusal means nothing was sent and the command reads as failed. Pins and the
active set are keyed by (server, id), since ``@N`` and ``%N`` repeat across servers.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .. import config
from ..statelock import LOCK_FILE   # written by the server's start before this runs: not data
from ..tmux import cli, servers
from ..tmux.control import Block, ControlParser, Notification, Output

log = logging.getLogger("panescope.term")

# Base tmux command: the same binary + socket as panescope/tmux/cli.py
# (PANESCOPE_TMUX_BIN / PANESCOPE_TMUX_SOCKET). Tests may point it at another private server.
TMUX: tuple[str, ...] = tuple(cli.base_argv())
MAX_TERMINALS = 8
READ_CHUNK = 64 * 1024          # max bytes per websocket message (coalesced %output)
MAX_INPUT = 64 * 1024           # browser -> pane frames larger than this are dropped
INPUT_CHUNK = 256               # bytes per send-keys -H command
QUEUE_MAX = 64                  # reader blocks when this many items wait (backpressure)
HISTORY = 2000                  # scrollback lines painted on open
READ_LIMIT = 16 * 1024 * 1024
# Terminal sessions of a version before the tag (``own_session_re`` is this instance's).
LEGACY_SESSION_RE = re.compile(r"^panescope-[0-9a-f]{12}$")
LEGACY_FILE = "tmux-legacy"
DIM_MIN, DIM_MAX = 1, 500
TMUX_TIMEOUT = 5.0

_LAYOUT_CELL = re.compile(r"(\d+)x(\d+),\d+,\d+,(\d+)(?=[,}\]]|$)")
_SNAP_FIELDS = (
    "pane_width", "pane_height", "cursor_x", "cursor_y", "cursor_flag", "alternate_on",
    "keypad_cursor_flag", "keypad_flag", "insert_flag", "origin_flag", "wrap_flag",
    "bracket_paste_flag", "mouse_standard_flag", "mouse_button_flag", "mouse_all_flag",
    "mouse_utf8_flag", "mouse_sgr_flag", "scroll_region_upper", "scroll_region_lower",
)
_SNAP_FMT = " ".join(f"#{{{f}}}" for f in _SNAP_FIELDS)

_ACTIVE: set["TermBridge"] = set()


class TermError(Exception):
    code = 1011


class PaneNotFound(TermError):
    code = 4404


class Forbidden(TermError):
    code = 4403


def clamp_dim(value, default: int) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        return default
    return max(DIM_MIN, min(DIM_MAX, v))


def active_count() -> int:
    return len(_ACTIVE)


REFUSED = 126   # the return code of a command the version check stopped (nothing was sent)


def _argv(server: cli.Server | None, start_guard: bool = False) -> tuple[str, ...]:
    """The tmux command for ``server``. ``start_guard``: add ``-N`` (another server's argv always has it)."""
    if server is not None:
        return tuple(cli.base_argv(server))
    return (*TMUX, "-N") if start_guard else TMUX


async def tmux(*args: str, timeout: float = TMUX_TIMEOUT, server: cli.Server | None = None,
               start_guard: bool = False) -> tuple[int, str, str]:
    if server is not None:
        try:
            await servers.gate(server)
        except cli.ServerRefused as e:
            log.warning("term: %s", e)
            return REFUSED, "", "refused"
    proc = await asyncio.create_subprocess_exec(
        *_argv(server, start_guard), *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=_child_env())
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        # Our own short-lived tmux *client* command (never the server), stuck: give up on it.
        proc.kill()
        await proc.wait()
        return 124, "", "timeout"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("TMUX", None)        # never "inside" the user's tmux
    env.pop("TMUX_PANE", None)
    for name in config.SECRET_ENV_NAMES:   # the secret never reaches a tmux client
        env.pop(name, None)
    return env


# ---- the instance's tag (several instances on one tmux server) ------------------------
def instance_tag(state: Path | None = None) -> str:
    """Eight hex digits of the sha256 of the resolved state directory (it need not exist yet)."""
    p = os.path.realpath(os.path.expanduser(str(state if state is not None else config.state_dir())))
    return hashlib.sha256(p.encode()).hexdigest()[:8]


def session_prefix() -> str:
    return f"panescope-{instance_tag()}-"


def own_session_re() -> re.Pattern[str]:
    return re.compile("^" + re.escape(session_prefix()) + "[0-9a-f]{12}$")


_LEGACY: bool = False   # set by claim_legacy() at start: this instance collects the names before the tag


def claim_legacy(state: Path | None = None) -> bool:
    """Does this instance own the names from before the tag? Decided once and kept in ``tmux-legacy``.

    First run with the tag: the owner is the instance whose state directory already holds something (it ran
    an older version); a new or empty directory is not. Unreadable or unwritable: not the owner (touching
    another instance's names is worse than leaving a stale one)."""
    global _LEGACY
    d = Path(os.path.expanduser(str(state if state is not None else config.state_dir())))
    f = d / LEGACY_FILE
    try:
        _LEGACY = f.read_text().strip() == "owner"
        return _LEGACY
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("cannot read %s (%s): names from before the tag are left alone", f, e)
        _LEGACY = False
        return False
    try:
        owner = any(e.name not in (LEGACY_FILE, LOCK_FILE) for e in os.scandir(d)) if d.is_dir() else False
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f".{LEGACY_FILE}.{secrets.token_hex(4)}.tmp"
        tmp.write_text("owner\n" if owner else "none\n")
        os.replace(tmp, f)
    except OSError as e:
        log.warning("cannot write %s (%s): names from before the tag are left alone", f, e)
        owner = False
    log.info("instance tag %s; names from before the tag: %s", instance_tag(d), "mine" if owner else "not mine")
    _LEGACY = owner
    return owner


async def gc_stale_sessions(server: cli.Server | None = None) -> list[str]:
    """Kill this instance's ``panescope-<tag>-<12 hex>`` sessions left over from a previous run on ``server``,
    and the ``panescope-<12 hex>`` ones from before the tag when this instance owns them (``claim_legacy``) and
    ``server`` is the default one: on any other server the untagged names are never touched."""
    rc, out, _ = await tmux("list-sessions", "-F", "#{session_name}", server=server)
    if rc != 0:  # no server running (or refused) -> nothing to collect
        return []
    legacy = _LEGACY and server is None
    mine = {b.session for b in _ACTIVE if b.server == server}
    own = own_session_re()
    killed = []
    for name in out.split():
        if (own.match(name) or (legacy and LEGACY_SESSION_RE.match(name))) and name not in mine:
            await tmux("kill-session", "-t", f"={name}", server=server)
            killed.append(name)
    if killed:
        log.info("gc: killed stale terminal sessions %s%s", killed, f" on {server.name}" if server else "")
    return killed


# ---- explicit window size (the user's choice from the browser) ----------------------
# A tmux window has ONE size for every client, so this changes what other tmux clients see too:
# the user asks for it explicitly; it lasts while a browser terminal holds it.
# ``resize-window -x/-y`` sets the window's local ``window-size`` to manual; releasing
# restores the window's previous local value (usually none = inherit the global
# ``latest``), so it follows the other clients again at once. The previous value is kept in
# the window user option ``@panescope_pinned_<tag>`` ("-" = none) so a backend crash/restart can
# restore it too (``restore_pinned_windows`` on start). Several instances may pin one window: the first
# saves the window's own value, a later one copies it from the other's mark, and only the last one to let go
# restores the window (``_restore_mark``).
PIN_BASE = "@panescope_pinned"   # also the option of versions before the tag
_PIN_ANY = re.compile(r"^@panescope_pinned(?:_[0-9a-f]{8})?$")
PIN_COLS = (20, 500)
PIN_ROWS = (5, 200)
_PINS: dict[tuple[cli.Server | None, str], set["TermBridge"]] = {}   # (server, window id) -> terminals holding a size


def clamp_pin(cols, rows) -> tuple[int, int] | None:
    try:
        c, r = int(cols), int(rows)
    except (TypeError, ValueError):
        return None
    return max(PIN_COLS[0], min(PIN_COLS[1], c)), max(PIN_ROWS[0], min(PIN_ROWS[1], r))


def pin_opt() -> str:
    return f"{PIN_BASE}_{instance_tag()}"


async def _marks(window: str, server: cli.Server | None = None) -> dict[str, str]:
    """Every instance's pin mark on a window: option name -> saved value."""
    rc, out, _ = await tmux("show-options", "-w", "-t", window, server=server)
    marks = {}
    if rc == 0:
        for line in out.splitlines():
            name, _, val = line.partition(" ")
            if _PIN_ANY.match(name):
                marks[name] = val.strip().strip('"')
    return marks


async def _restore_mark(window: str, opt: str, server: cli.Server | None = None) -> None:
    """Drop the mark ``opt``; restore the window's own size only when no other instance still holds it."""
    marks = await _marks(window, server)
    prev = marks.pop(opt, "")
    if not marks:
        if prev and prev != "-":
            await tmux("set-option", "-w", "-t", window, "window-size", prev, server=server)
        else:
            await tmux("set-option", "-w", "-u", "-t", window, "window-size", server=server)
    await tmux("set-option", "-w", "-u", "-t", window, opt, server=server)


async def restore_pinned_windows(server: cli.Server | None = None) -> list[str]:
    """Undo sizes pinned by a previous run of this instance on ``server`` (windows marked
    ``@panescope_pinned_<tag>``, and ``@panescope_pinned`` too when this instance owns the names from before the
    tag and ``server`` is the default one)."""
    opts = [pin_opt()] + ([PIN_BASE] if _LEGACY and server is None else [])
    fmt = "#{window_id}" + "".join("\t#{" + o + "}" for o in opts)
    rc, out, _ = await tmux("list-windows", "-a", "-F", fmt, server=server)
    if rc != 0:
        return []
    held = {w for s, w in _PINS if s == server}
    done = []
    seen = set()
    for line in out.splitlines():
        wid, *vals = line.split("\t")
        if wid in held or wid in seen:
            continue
        seen.add(wid)
        # the old name first, so the window is restored by this instance's own mark if it has both
        for opt, val in sorted(zip(opts, vals), key=lambda ov: ov[0] != PIN_BASE):
            if val:
                await _restore_mark(wid, opt, server)
                if wid not in done:
                    done.append(wid)
    if done:
        log.info("restored pinned window sizes %s%s", done, f" on {server.name}" if server else "")
    return done


async def on_watcher_start(server: cli.Server) -> None:
    """A watcher of another server started (the registry's hook): collect and restore what a previous run of
    this instance left there. Never the untagged names (``claim_legacy`` is the default server's only)."""
    try:
        await gc_stale_sessions(server)
        await restore_pinned_windows(server)
    except Exception:   # never block a watcher on tmux trouble
        log.exception("term gc on %s failed", server.name)


async def close_all() -> None:
    for b in list(_ACTIVE):
        await b.close()


@dataclass
class Target:
    pane: str        # "%7"
    session_id: str  # "$3"
    session: str     # user session name
    window: str      # "@5"
    display: str     # "webapp:1.1"


async def resolve(pane_n: int, server: cli.Server | None = None) -> Target:
    pane = f"%{pane_n}"
    rc, out, _ = await tmux("list-panes", "-a", "-F",
                            "#{pane_id}\t#{session_id}\t#{session_name}\t#{window_id}\t"
                            "#{window_index}\t#{pane_index}", server=server)
    if rc != 0:
        raise PaneNotFound(pane)
    rows = [line.split("\t") for line in out.splitlines()]
    rows = [r for r in rows if len(r) == 6 and r[0] == pane]
    if not rows:
        raise PaneNotFound(pane)
    # A linked window is listed once per session; any user session will do.
    for pid, sid, sname, wid, widx, pidx in rows:
        if not sname.startswith(cli.PANESCOPE_PREFIX):  # any instance's terminal sessions
            return Target(pid, sid, sname, wid, f"{sname}:{widx}.{pidx}")
    raise Forbidden(f"{pane} is only in panescope-* sessions")


def pane_size_from_layout(layout: str, pane: str) -> tuple[int, int] | None:
    """``(cols, rows)`` of ``%n`` in a tmux layout string, or None if it is not in it."""
    n = pane.lstrip("%")
    for m in _LAYOUT_CELL.finditer(layout):
        if m.group(3) == n:
            return int(m.group(1)), int(m.group(2))
    return None


def paint_snapshot(info: dict[str, int], screen: list[bytes], saved: list[bytes]) -> bytes:
    """Terminal bytes that reproduce a pane in a fresh terminal of its size.

    ``screen`` = ``capture-pane -e -S -HISTORY`` (history then the visible rows);
    ``saved`` = ``capture-pane -e -a`` (the normal screen while the alternate one is on).
    """
    h = max(1, info["pane_height"])
    hist, vis = screen[:-h] if len(screen) > h else [], screen[-h:]
    vis += [b""] * (h - len(vis))
    rows = lambda lines: b"\r\n".join(b"\x1b[0m" + ln for ln in lines)
    out = [b"\x1bc"]  # RIS: clean slate (also clears a reused xterm)
    if info["alternate_on"]:
        normal = (saved + [b""] * h)[:h]
        out += [rows(hist + normal), b"\x1b[0m\x1b[?1049h\x1b[H\x1b[2J", rows(vis)]
    else:
        out.append(rows(hist + vis))
    out.append(b"\x1b[0m")
    up, low = info["scroll_region_upper"], info["scroll_region_lower"]
    if (up, low) != (0, h - 1) and 0 <= up < low < h:
        out.append(b"\x1b[%d;%dr" % (up + 1, low + 1))
    y = info["cursor_y"]
    if info["origin_flag"]:
        out.append(b"\x1b[?6h")
        y -= up
    out.append(b"\x1b[%d;%dH" % (y + 1, info["cursor_x"] + 1))
    modes = [("cursor_flag", b"", b"\x1b[?25l"), ("keypad_cursor_flag", b"\x1b[?1h", b""),
             ("keypad_flag", b"\x1b=", b""), ("insert_flag", b"\x1b[4h", b""),
             ("wrap_flag", b"", b"\x1b[?7l"), ("bracket_paste_flag", b"\x1b[?2004h", b""),
             ("mouse_standard_flag", b"\x1b[?1000h", b""), ("mouse_button_flag", b"\x1b[?1002h", b""),
             ("mouse_all_flag", b"\x1b[?1003h", b""), ("mouse_utf8_flag", b"\x1b[?1005h", b""),
             ("mouse_sgr_flag", b"\x1b[?1006h", b"")]
    for key, on, off in modes:
        out.append(on if info[key] else off)
    return b"".join(out)


Reply = Callable[[Block], None] | None


class TermBridge:
    def __init__(self, pane_n: int, cols: int, rows: int, server: cli.Server | None = None) -> None:
        self.server = server                    # None: the default server; else the registry's ServerInfo.ref
        self.pane_n = pane_n
        self.pane = f"%{pane_n}"
        self.cols, self.rows = cols, rows       # browser's size: informational only
        self.pane_cols = self.pane_rows = 0     # the pane's size; the browser follows it
        self.session = f"{session_prefix()}{secrets.token_hex(6)}"
        self.target: Target | None = None
        self.proc: asyncio.subprocess.Process | None = None
        self._queue: asyncio.Queue[bytes | dict | None] = asyncio.Queue(QUEUE_MAX)
        self._held: bytes | dict | None = None  # item read ahead while coalescing
        self._replies: deque[Reply] = deque()
        self._off: set[str] = set()
        self._synced = False
        self._snap: dict = {}
        self._snap_lines: list[bytes] = []
        self._ready: asyncio.Future | None = None
        self._reader: asyncio.Task | None = None
        self._wlock = asyncio.Lock()
        self._closed = False
        self.pinned: str | None = None          # window id whose size this terminal holds

    # ---- lifecycle -------------------------------------------------------
    async def open(self) -> None:
        if len(_ACTIVE) >= MAX_TERMINALS:
            raise Forbidden(f"max {MAX_TERMINALS} terminals")
        _ACTIVE.add(self)  # reserve the slot before any await
        try:
            await self._open()
        except BaseException:
            await self.close()
            raise

    async def _open(self) -> None:
        loop = asyncio.get_running_loop()
        srv = self.server
        self.target = t = await resolve(self.pane_n, srv)
        # -N on both: a terminal never starts a tmux server (P54). If the server is gone (a stale click), the
        # command fails instead of starting one in the service's cgroup, where the user's tmux.conf could keep it.
        rc, _, err = await tmux("new-session", "-d", "-t", t.session_id, "-s", self.session, server=srv,
                                start_guard=True)
        if rc != 0:
            raise TermError(f"new-session failed: {err.strip()}")
        if srv is not None:
            # P12/P22: the listener is checked again right before the control-mode attach (fails closed).
            try:
                await servers.gate(srv)
            except cli.ServerRefused as e:
                raise TermError(f"not attached: {e.reason}") from None

        self.proc = await asyncio.create_subprocess_exec(
            *_argv(srv, start_guard=True), "-C", "attach-session", "-t", f"={self.session}",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=_child_env(), limit=READ_LIMIT)
        self._ready = loop.create_future()
        self._replies.append(None)  # the attach-session itself
        self._reader = asyncio.create_task(self._read_loop(), name=f"term-{self.session}")
        # Safety net: if this backend dies, stdin closes, the client exits, the session goes.
        # Set only once attached: tmux collects unattached destroy-unattached sessions whenever
        # *any* client exits (even a one-shot command client). The target needs the ':' —
        # set-option takes a pane target and "=name" alone does not resolve there.
        self._command(f"set-option -t ={self.session}: destroy-unattached on", [self._check_ok])
        # One line = one command list, run without pane output in between (atomic snapshot).
        p = self.pane
        self._command(
            f"display-message -p -t {p} '{_SNAP_FMT}' ; "
            f"capture-pane -p -e -S -{HISTORY} -t {p} ; capture-pane -q -p -e -a -t {p}",
            [self._snap_info, self._snap_screen, self._snap_saved])
        try:
            await asyncio.wait_for(asyncio.shield(self._ready), TMUX_TIMEOUT)
        except asyncio.TimeoutError:
            raise TermError("no snapshot from tmux") from None
        log.info("term open %s -> %s (%s) pane %dx%d pid=%s", self.session, t.pane, t.display,
                 self.pane_cols, self.pane_rows, self.proc.pid)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            try:
                await self.release_size()
            except Exception:
                log.exception("term %s: restoring the window size failed", self.session)
            proc = self.proc
            if proc is not None and proc.stdin is not None and not proc.stdin.is_closing():
                proc.stdin.close()  # EOF on stdin = the control client detaches
            await tmux("kill-session", "-t", f"={self.session}", server=self.server)
            if proc is not None and proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), 3.0)
                except asyncio.TimeoutError:  # never signal a tmux process; it exits with its session
                    log.warning("term %s: control client pid %s still running", self.session, proc.pid)
            if self._reader is not None:
                self._reader.cancel()
                await asyncio.gather(self._reader, return_exceptions=True)
        finally:
            _ACTIVE.discard(self)
            if self._ready is not None and not self._ready.done():
                self._ready.set_exception(TermError("closed"))
                self._ready.exception()  # mark retrieved
            self._drain_put(None)
            log.info("term closed %s", self.session)

    # ---- control-mode protocol --------------------------------------------
    def _command(self, line: str, replies: list[Reply] | None = None) -> None:
        """Queue one command line; ``replies`` = one handler per command in it."""
        proc = self.proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            return
        self._replies.extend(replies if replies is not None else [None])
        try:
            proc.stdin.write(line.encode() + b"\n")
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            pass

    async def _read_loop(self) -> None:
        parser = ControlParser()
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while True:
                try:
                    line = await self.proc.stdout.readline()
                except ValueError:  # overlong line: skip it
                    continue
                if not line:
                    break
                ev = parser.feed(line)
                if isinstance(ev, Output):
                    await self._on_output(ev)
                elif isinstance(ev, Block):
                    handler = self._replies.popleft() if self._replies else None
                    if handler is not None:
                        handler(ev)
                elif isinstance(ev, Notification):
                    if ev.name == "exit":
                        break
                    if ev.name == "layout-change" and self._synced and len(ev.args) >= 2:
                        await self._on_layout(ev.args)
        finally:
            if self._ready is not None and not self._ready.done():
                self._ready.set_exception(TermError("tmux exited"))
            if not self._closed:
                await self._queue.put(None)

    async def _on_output(self, ev: Output) -> None:
        if ev.pane != self.pane:
            if ev.pane not in self._off:
                self._off.add(ev.pane)
                self._command(f"refresh-client -A '{ev.pane}:off'")
            return
        if self._synced and ev.data:  # earlier output is already in the snapshot
            await self._queue.put(ev.data)

    async def _on_layout(self, args: list[str]) -> None:
        size = None
        for layout in (args[2] if len(args) > 2 else "", args[1]):  # visible first (zoom)
            size = pane_size_from_layout(layout, self.pane)
            if size:
                break
        if size and size != (self.pane_cols, self.pane_rows):
            self.pane_cols, self.pane_rows = size
            await self._queue.put({"t": "size", "cols": size[0], "rows": size[1]})

    def _check_ok(self, b: Block) -> None:
        if not b.ok:
            log.warning("term %s: %s", self.session, b"/".join(b.lines)[:200].decode(errors="replace"))

    def _snap_info(self, b: Block) -> None:
        vals = b.lines[0].decode(errors="replace").split() if b.ok and b.lines else []
        if len(vals) != len(_SNAP_FIELDS):
            self._fail(PaneNotFound(f"{self.pane}: {b'/'.join(b.lines)[:200]!r}"))
            return
        self._snap = {k: int(v) if v.lstrip("-").isdigit() else 0 for k, v in zip(_SNAP_FIELDS, vals)}

    def _snap_screen(self, b: Block) -> None:
        self._snap_lines = list(b.lines) if b.ok else []

    def _snap_saved(self, b: Block) -> None:
        if not self._snap or self._ready is None or self._ready.done():
            return
        info = self._snap
        saved = list(b.lines) if b.ok and info["alternate_on"] else []
        self.pane_cols, self.pane_rows = info["pane_width"], info["pane_height"]
        self._queue.put_nowait(paint_snapshot(info, self._snap_lines, saved))  # queue is empty here
        self._synced = True
        self._ready.set_result(None)

    def _fail(self, exc: Exception) -> None:
        if self._ready is not None and not self._ready.done():
            self._ready.set_exception(exc)

    def _drain_put(self, item) -> None:
        try:
            self._queue.put_nowait(item)
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
            self._queue.put_nowait(item)

    # ---- I/O -------------------------------------------------------------
    async def read(self) -> bytes | dict | None:
        """Next output: pane bytes (coalesced, ≤ READ_CHUNK), a ``{"t":"size",…}`` event,
        or None on EOF/close."""
        item = self._held if self._held is not None else await self._queue.get()
        self._held = None
        if not isinstance(item, bytes):
            return item
        buf = bytearray(item)
        while len(buf) < READ_CHUNK:
            try:
                nxt = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not isinstance(nxt, bytes):
                self._held = nxt
                break
            buf += nxt
        return bytes(buf)

    async def write(self, data: bytes) -> None:
        """Browser keystrokes -> the pane, as raw bytes (``send-keys -H``)."""
        proc = self.proc
        if self._closed or proc is None or proc.stdin is None:
            return
        async with self._wlock:
            for i in range(0, len(data), INPUT_CHUNK):
                chunk = data[i:i + INPUT_CHUNK]
                self._command(f"send-keys -t {self.pane} -H " + " ".join(f"{c:02x}" for c in chunk))
            try:
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, RuntimeError):
                pass

    async def set_window_size(self, cols: int, rows: int) -> tuple[int, int]:
        """Resize the pane's window to cols x rows (the user's explicit choice)."""
        srv = self.server
        rc, out, err = await tmux("display-message", "-p", "-t", self.pane, "#{window_id}", server=srv)
        window = out.strip()
        if rc != 0 or not window.startswith("@"):
            raise TermError(f"pane gone: {err.strip()}")
        if self.pinned and self.pinned != window:  # pane moved to another window meanwhile
            await self.release_size()
        key = (srv, window)
        if key not in _PINS:
            opt = pin_opt()
            marks = await _marks(window, srv)
            if not marks.get(opt):  # not already marked (e.g. by a crashed run)
                others = [v for k, v in sorted(marks.items()) if v]
                if others:  # another instance holds it: its mark has the window's own value
                    prev = others[0]
                else:
                    rc, prev, _ = await tmux("show-options", "-w", "-v", "-t", window, "window-size", server=srv)
                await tmux("set-option", "-w", "-t", window, opt, prev.strip() or "-", server=srv)
            _PINS[key] = set()
        _PINS[key].add(self)
        self.pinned = window
        rc, _, err = await tmux("resize-window", "-t", window, "-x", str(cols), "-y", str(rows), server=srv)
        if rc != 0:
            raise TermError(f"resize-window failed: {err.strip()}")
        return cols, rows

    async def release_size(self) -> bool:
        """Give the window back to automatic sizing once no terminal holds it."""
        window, self.pinned = self.pinned, None
        if not window:
            return False
        key = (self.server, window)
        holders = _PINS.get(key, set())
        holders.discard(self)
        if holders:
            return False
        _PINS.pop(key, None)
        await _restore_mark(window, pin_opt(), self.server)
        return True

    def resize(self, cols: int, rows: int) -> None:
        """The browser's size is recorded only: the browser never sizes a pane (D23)."""
        self.cols, self.rows = cols, rows

    async def alive_reason(self) -> str | None:
        """None while the target is fine, else why the terminal should end."""
        t, srv = self.target, self.server
        rc, out, _ = await tmux("display-message", "-p", "-t", t.pane, "#{pane_id}", server=srv)
        if rc == REFUSED:
            return "server not watchable"
        if rc != 0 or out.strip() != t.pane:
            return "pane gone"
        rc, _, _ = await tmux("has-session", "-t", t.session_id, server=srv)
        if rc != 0:
            return "session gone"
        rc, out, _ = await tmux("list-panes", "-s", "-t", f"={self.session}", "-F", "#{pane_id}", server=srv)
        if rc == 0 and t.pane not in out.split():
            return "pane moved"  # out of the session group: no more output reaches us
        return None
