"""tmux control mode (D18): one ``tmux -C attach-session -t $N`` per user session.

Verified on tmux 3.8 (private socket, captured lines in
tests/test_tmux_control.py): the protocol is unchanged from 3.2a for everything we
use. ``%begin``/``%end``/``%error`` framing (time, number, flags; the attach reply
has flags 0, replies to our commands flags 1); ``%session-changed $id name`` right
after the attach block; ``%output`` (``%extended-output %p <age> : data`` once
``pause-after`` is set); ``%pause %p`` / ``%continue %p``; ``%layout-change @w
<layout> <visible-layout> <flags>`` (``*``, ``*Z``, ``-``); ``%window-add/close/
renamed``, ``%window-pane-changed @w %p``, ``%session-window-changed $s @w``,
``%unlinked-window-add/close/renamed``, ``%sessions-changed``, ``%session-renamed
$id name`` (the man page says ``name`` only; both are parsed), ``%pane-mode-changed``,
``%paste-buffer-changed/deleted``, ``%subscription-changed``, and a bare ``%exit``
when the client's session is killed. The 3.8 "events" (``wait-for -E``,
``set-hook -B`` monitors) add nothing to the control stream. The ``new-layouts``
client flag only switches the layout fields of ``%layout-change`` (and
``list-windows``) to JSON (``{"V":2,"L":{...}}``); we do not set it (we never
parse layouts; the window id is the first argument either way).

Verified on tmux 3.2a (throwaway ``pstest-ev-*`` sessions with a
real PTY client of 150x40, see tests/test_tmux_integration.py::test_no_resize):
a control client that never sends ``refresh-client -C`` does not change any
window size, neither when it attaches alone nor next to a normal client, nor
while output flows; ``list-clients`` reports it with ``client_control_mode=1``
and it *is* counted in ``#{session_attached}`` (so Session.attached is computed
from ``list-clients`` instead). ``%output`` is delivered only for panes of
windows linked into the client's own session; ``%sessions-changed`` and
``%session-renamed`` are delivered to every control client.

The parser works on raw bytes: ``%output`` payloads are octal-unescaped to the
pane's exact bytes (UTF-8 sequences may be split across lines; consumers
concatenate bytes and never decode per line).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from ..aio import wait_event
from . import cli, servers

log = logging.getLogger("panescope.tmux.control")

# Notifications that change what a snapshot would contain.
STRUCTURAL = frozenset({
    "window-add", "window-close", "window-renamed", "layout-change",
    "session-changed", "session-renamed", "sessions-changed", "session-window-changed",
    "unlinked-window-add", "unlinked-window-close", "unlinked-window-renamed",
    "pane-mode-changed", "window-pane-changed", "client-session-changed", "client-detached",
})
# Notifications after which the set of sessions may differ (start/stop control clients).
SESSION_SET = frozenset({"sessions-changed", "session-renamed", "exit"})

# Notifications whose last argument is free text (may contain spaces): name -> number of
# leading single-word arguments. Verified on tmux 3.8: "%session-renamed $1 new name"
# (id + name, as in 3.2a, although the 3.8 man page documents only the name).
_NAMED = {
    "session-renamed": 1, "window-renamed": 1, "unlinked-window-renamed": 1,
    "session-changed": 1, "client-session-changed": 2,
    "exit": 0, "message": 0, "config-error": 0, "client-detached": 0,
    "paste-buffer-changed": 0, "paste-buffer-deleted": 0,
}

PAUSE_AFTER_S = 5          # tmux pauses a pane whose output we have not read for this long
READ_LIMIT = 16 * 1024 * 1024
_OCTAL = re.compile(rb"\\([0-7]{3})")


def unescape(data: bytes) -> bytes:
    """Undo tmux's control-mode escaping (bytes < 0x20 and backslash as ``\\ooo``)."""
    if b"\\" not in data:
        return data
    return _OCTAL.sub(lambda m: bytes((int(m.group(1), 8) & 0xFF,)), data)


@dataclass
class Output:
    pane: str
    data: bytes


@dataclass
class Notification:
    name: str              # without the leading '%', e.g. "window-add"
    args: list[str]


@dataclass
class Block:
    time: int
    number: int
    flags: int
    ok: bool = True
    lines: list[bytes] = field(default_factory=list)


Event = Output | Notification | Block


class ControlParser:
    """Line-oriented parser of tmux control-mode output (lines without the trailing newline)."""

    def __init__(self) -> None:
        self._block: Block | None = None

    @property
    def in_block(self) -> bool:
        return self._block is not None

    def feed(self, line: bytes) -> Event | None:
        if line.endswith(b"\n"):
            line = line[:-1]
        if self._block is not None:
            if line.startswith((b"%end ", b"%error ")):
                parts = line.split(b" ")
                if len(parts) >= 3 and parts[2] == str(self._block.number).encode():
                    blk, self._block = self._block, None
                    blk.ok = line.startswith(b"%end ")
                    return blk
            self._block.lines.append(line)
            return None
        if not line.startswith(b"%"):
            return None  # stray line outside a block (should not happen)
        if line.startswith(b"%output "):
            parts = line.split(b" ", 2)
            if len(parts) < 2 or not parts[1].startswith(b"%"):
                return None
            return Output(parts[1].decode("ascii", "replace"), unescape(parts[2] if len(parts) > 2 else b""))
        if line.startswith(b"%extended-output "):
            # %extended-output %<pane> <age> ... : <data>
            head, sep, data = line.partition(b" : ")
            parts = head.split(b" ")
            if len(parts) < 2 or not parts[1].startswith(b"%"):
                return None
            if not sep and line.endswith(b" :"):
                data = b""
            return Output(parts[1].decode("ascii", "replace"), unescape(data))
        if line.startswith(b"%begin "):
            parts = line.split(b" ")
            try:
                self._block = Block(int(parts[1]), int(parts[2]), int(parts[3]) if len(parts) > 3 else 0)
            except (IndexError, ValueError):
                self._block = None
            return None
        text = line[1:].decode("utf-8", "replace")
        name, _, rest = text.partition(" ")
        if name in ("output", "extended-output", "begin", "end", "error"):
            return None  # malformed
        if name in _NAMED:
            # leading ids, then a name/text that may contain spaces
            n_ids = _NAMED[name]
            if name == "session-renamed" and not rest.startswith("$"):
                n_ids = 0  # the man page's documented form "%session-renamed name"
            return Notification(name, rest.split(" ", n_ids) if n_ids else ([rest] if rest else []))
        if name == "subscription-changed":
            # name $s @w index %p [future args...] : value  (value may contain spaces/" : ")
            head, sep, value = rest.partition(" : ")
            if not sep and rest.endswith(" :"):
                head, value = rest[:-2], ""
            return Notification(name, head.split(" ")[:5] + [value])
        return Notification(name, rest.split(" ") if rest else [])


OnOutput = Callable[[str, bytes], None]
OnNotify = Callable[[str, Notification], None]


class ControlClient:
    """One control-mode connection to one session (by immutable ``$id``)."""

    def __init__(self, session_id: str, on_output: OnOutput, on_notify: OnNotify,
                 pause_after: int | None = PAUSE_AFTER_S,
                 on_ready: Callable[[], None] | None = None, server: cli.Server | None = None) -> None:
        self.session_id = session_id
        self.server = server
        self.refused: str | None = None   # why the version check refused the last attach
        self._on_ready = on_ready
        self._on_output = on_output
        self._on_notify = on_notify
        self._pause_after = pause_after
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: deque[asyncio.Future] = deque()
        self.ready = asyncio.Event()
        self.pid: int | None = None

    async def run(self) -> int | None:
        """Attach and pump events until tmux closes the connection. Returns the exit code, or None when the
        version check refused the server (``refused`` says why; nothing was sent to it)."""
        # P12/P22: the listener's binary is checked right before every attach, the default server's too: a socket
        # name can get a new listener (an old tmux) between two scans, and control mode crashes tmux < 3.8.
        try:
            await servers.gate(self.server)
        except cli.ServerRefused as e:
            self.refused = e.reason
            log.warning("control %s: not attached, %s", self.session_id, e)
            return None
        self.refused = None
        # -N: attach never starts a server (P54). If the server died since the listing, a new one would sit in
        # the service's cgroup, and the user's tmux.conf could give it a session; this attach just fails instead.
        argv = cli.base_argv(self.server) if self.server is not None else [*cli.base_argv(), "-N"]
        self._proc = proc = await asyncio.create_subprocess_exec(
            *argv, "-C", "attach-session", "-t", self.session_id,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=cli.child_env(), limit=READ_LIMIT,
        )
        self.pid = proc.pid
        parser = ControlParser()
        first_block = True
        try:
            if self._pause_after:
                self._write(f"refresh-client -f pause-after={int(self._pause_after)}\n", expect_reply=True)
            assert proc.stdout is not None
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:  # line longer than READ_LIMIT: skip it
                    log.warning("control %s: overlong line skipped", self.session_id)
                    continue
                if not line:
                    break
                ev = parser.feed(line)
                if ev is None:
                    continue
                if isinstance(ev, Output):
                    self._on_output(ev.pane, ev.data)
                elif isinstance(ev, Notification):
                    if ev.name == "pause" and ev.args:
                        self._write(f"refresh-client -A '{ev.args[0]}:continue'\n", expect_reply=True)
                    self._on_notify(self.session_id, ev)
                    if ev.name == "exit":
                        break
                elif isinstance(ev, Block):
                    if first_block:
                        # reply to the attach-session itself (flags 0)
                        first_block = False
                        self._mark_ready()
                        if not (ev.flags & 1):
                            continue
                    if ev.flags & 1 and self._pending:
                        fut = self._pending.popleft()
                        if not fut.done():
                            fut.set_result(ev)
                self._mark_ready()
        finally:
            await self._terminate()
            for fut in self._pending:
                if not fut.done():
                    fut.cancel()
            self._pending.clear()
        return proc.returncode

    def _mark_ready(self) -> None:
        if not self.ready.is_set():
            self.ready.set()
            if self._on_ready:
                self._on_ready()

    def _write(self, line: str, expect_reply: bool = False) -> asyncio.Future | None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdin.is_closing():
            return None
        fut = None
        if expect_reply:
            fut = asyncio.get_running_loop().create_future()
            self._pending.append(fut)
        try:
            proc.stdin.write(line.encode())
        except (BrokenPipeError, ConnectionResetError, RuntimeError):
            return None
        return fut

    async def command(self, line: str, timeout: float = 5.0) -> Block | None:
        """Send one command line (trusted, constant strings only) and await its reply block."""
        fut = self._write(line.rstrip("\n") + "\n", expect_reply=True)
        if fut is None:
            return None
        return await asyncio.wait_for(fut, timeout)

    async def _terminate(self) -> None:
        proc = self._proc
        if proc is None:
            return
        if proc.returncode is None:
            # Never signal a tmux process by PID (a server carries the command line of the client that started it): EOF on stdin detaches;
            # if the client hangs, ask the server to detach it (by client name).
            try:
                if proc.stdin and not proc.stdin.is_closing():
                    proc.stdin.close()
                await asyncio.wait_for(proc.wait(), 2.0)
                return
            except (asyncio.TimeoutError, Exception):
                pass
            try:
                for c in await cli.list_clients(server=self.server):
                    if c.control and c.pid == proc.pid:
                        await cli.run("detach-client", "-t", c.name, timeout=2.0, check=False, server=self.server)
                await asyncio.wait_for(proc.wait(), 2.0)
            except (asyncio.TimeoutError, Exception) as e:
                log.warning("control client %s (pid %s) did not exit: %s", self.session_id, proc.pid, e)

    async def close(self) -> None:
        await self._terminate()


class ControlManager:
    """Keeps one ControlClient per user session, with reconnect/backoff (D18).

    ``state`` is "ok" when every user session has a connected client and
    tmux answered the last reconcile, "polling" otherwise.
    """

    RECONCILE_EVERY = 5.0
    BACKOFF = (1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
    STARTUP_GRACE = 3.0

    def __init__(self, on_output: OnOutput, on_structure: Callable[[], None],
                 on_pause: Callable[[str], None], on_state: Callable[[str], None],
                 *, session_filter: Callable[[str], bool] | None = None,
                 pause_after: int | None = PAUSE_AFTER_S, server: cli.Server | None = None) -> None:
        self.server = server
        self._on_output_cb = on_output
        self._on_structure = on_structure
        self._on_pause = on_pause
        self._on_state = on_state
        self._filter = session_filter or (lambda name: not name.startswith(cli.PANESCOPE_PREFIX))
        self._pause_after = pause_after
        self._tasks: dict[str, asyncio.Task] = {}
        self._clients: dict[str, ControlClient] = {}
        self._owner: dict[str, str] = {}   # pane id -> session id whose client forwards its output
        self._kick = asyncio.Event()
        self._since: dict[str, float] = {}   # session id -> when its task was started
        self._failed: set[str] = set()       # sessions whose client ended while the session exists
        self._tmux_ok = False
        self.state = "polling"
        self.started_at = time.monotonic()

    # -- callbacks from clients --
    def _on_output(self, session_id: str, pane: str, data: bytes) -> None:
        # A window linked into two watched sessions would deliver %output twice: first wins.
        owner = self._owner.setdefault(pane, session_id)
        if owner == session_id:
            self._on_output_cb(pane, data)

    def _on_notify(self, session_id: str, ev: Notification) -> None:
        if ev.name == "pause" and ev.args:
            self._on_pause(ev.args[0])
        if ev.name in SESSION_SET:
            self._kick.set()
        if ev.name in STRUCTURAL or ev.name in SESSION_SET:
            self._on_structure()

    def kick(self) -> None:
        self._kick.set()

    # -- lifecycle --
    async def run(self) -> None:
        try:
            while True:
                await self._reconcile()
                self._update_state()
                await wait_event(self._kick, self.RECONCILE_EVERY)
                self._kick.clear()
                await asyncio.sleep(0.05)  # let bursts of notifications settle
        finally:
            await self.stop()

    async def _reconcile(self) -> None:
        try:
            sessions = await cli.list_sessions(server=self.server)
            self._tmux_ok = True
        except Exception as e:  # tmux missing/hung: keep what we have
            log.warning("list-sessions failed: %s", e)
            self._tmux_ok = False
            return
        wanted = {sid for sid, name, _ in sessions if self._filter(name)}
        for sid in list(self._tasks):
            if sid not in wanted:
                self._tasks.pop(sid).cancel()
                self._clients.pop(sid, None)
                self._since.pop(sid, None)
                self._failed.discard(sid)
                self._drop_owner(sid)
        for sid in wanted:
            if sid not in self._tasks or self._tasks[sid].done():
                self._since[sid] = time.monotonic()
                self._tasks[sid] = asyncio.create_task(self._keep(sid), name=f"tmux-control-{sid}")

    async def _keep(self, sid: str) -> None:
        attempt = 0
        while True:
            client = ControlClient(sid, lambda p, d, s=sid: self._on_output(s, p, d), self._on_notify,
                                   pause_after=self._pause_after, on_ready=self._update_state, server=self.server)
            self._clients[sid] = client
            t0 = time.monotonic()
            try:
                rc = await client.run()
            except asyncio.CancelledError:
                await client.close()
                raise
            except Exception as e:
                log.warning("control client %s failed: %s", sid, e)
                rc = None
            finally:
                self._drop_owner(sid)
            self._clients.pop(sid, None)
            if not await self._session_exists(sid):
                # session gone (killed/exited): not a failure; reconcile forgets it
                if self._tasks.get(sid) is asyncio.current_task():
                    del self._tasks[sid]
                    self._since.pop(sid, None)
                self._update_state()
                return
            self._failed.add(sid)
            self._update_state()
            if time.monotonic() - t0 > 30:
                attempt = 0
            delay = self.BACKOFF[min(attempt, len(self.BACKOFF) - 1)]
            attempt += 1
            log.info("control client %s ended (rc=%s); retry in %.0fs", sid, rc, delay)
            self._kick.set()  # the session may be gone: reconcile cancels us then
            await asyncio.sleep(delay)

    async def _session_exists(self, sid: str) -> bool:
        try:
            await cli.run("has-session", "-t", sid, timeout=3.0, server=self.server)
            return True
        except cli.ServerRefused:
            return True   # nothing sent; retry with backoff, every attach is checked again
        except cli.TmuxError as e:
            return e.returncode is None  # timeout: assume it exists, retry with backoff
        except Exception:
            return True

    def _drop_owner(self, sid: str) -> None:
        for p in [p for p, s in self._owner.items() if s == sid]:
            del self._owner[p]

    def _update_state(self) -> None:
        now = time.monotonic()

        def up(sid: str) -> bool:
            c = self._clients.get(sid)
            if c is not None and c.ready.is_set():
                self._failed.discard(sid)
                return True
            # a brand-new session whose client is still attaching does not *degrade* an "ok"
            # state, but never makes "polling" claim "ok" (e.g. at start-up, before any
            # client attached: the first snapshot must not say "ok" prematurely)
            return (self.state == "ok" and sid not in self._failed
                    and now - self._since.get(sid, 0) < self.STARTUP_GRACE)

        ok = self._tmux_ok and all(up(sid) for sid in self._tasks)
        new = "ok" if ok else "polling"
        if new != self.state:
            self.state = new
            log.info("control state -> %s", new)
            self._on_state(new)

    def client_pids(self) -> list[int]:
        return [c.pid for c in self._clients.values() if c.pid]

    async def stop(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._clients.clear()
        self._owner.clear()
