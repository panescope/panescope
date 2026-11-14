"""VS Code server lifecycle (D76/D79/D82).

The server is the user systemd unit ``panescope-code.service`` (Microsoft ``code serve-web``)
listening on a unix socket in a mode-700 runtime dir; the socket's file permissions are
the access control (D76 as amended: no connection token). This module starts it on demand,
counts the websockets the proxy holds open, stops it after ``idle_s`` without one, and
writes the start/stop/open/close audit lines. The unit itself is not enabled at boot.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from .. import config

log = logging.getLogger("panescope.code")
audit_log = logging.getLogger("panescope.audit")

UNIT = "panescope-code.service"
DEFAULT_IDLE_S = 2 * 3600  # D79
CHECK_EVERY_S = 60
START_TIMEOUT_S = 30


def _runtime_dir() -> str:
    return os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"


@dataclass
class CodeConfig:
    enabled: bool
    socket_path: str
    install_dir: str
    idle_s: float
    systemctl: list[str]

    @classmethod
    def from_env(cls) -> "CodeConfig":
        return cls(
            enabled=config.value("vscode.enabled"),
            socket_path=config.value("vscode.socket") or f"{_runtime_dir()}/panescope-code/code.sock",
            install_dir=config.value("vscode.install_dir"),
            idle_s=float(config.value("vscode.idle_s")),
            systemctl=config.value("vscode.systemctl").split(),
        )


def audit(identity: str, action: str, **details) -> None:
    audit_log.info("%s %s %s", identity, action, json.dumps(details, default=str, sort_keys=True))


@dataclass
class _Conn:
    identity: str
    opened: float = field(default_factory=time.time)


class CodeManager:
    def __init__(self, cfg: CodeConfig, clock=time.monotonic) -> None:
        self.cfg = cfg
        self._clock = clock
        self._conns: dict[int, _Conn] = {}
        self._next_id = 0
        self._last_activity = clock()  # a backend restart counts as activity (D79)
        self._session_started: float | None = None  # wall time of the first ws after none
        self._folders: list[str] = []  # folders opened since the last time no editor was open
        self._start_lock = asyncio.Lock()
        self._starting: asyncio.Task | None = None
        self._idle_task: asyncio.Task | None = None

    # ── state ────────────────────────────────────────────────────────────────
    def running(self) -> bool:
        """True when something accepts connections on the socket. A leftover socket
        file (server killed without cleanup) is not "running"."""
        try:
            if not stat.S_ISSOCK(os.stat(self.cfg.socket_path).st_mode):
                return False
        except OSError:
            return False
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(0.5)
        try:
            s.connect(self.cfg.socket_path)
            return True
        except OSError:
            return False
        finally:
            s.close()

    def _remove_stale_socket(self) -> None:
        with contextlib.suppress(OSError):
            if stat.S_ISSOCK(os.lstat(self.cfg.socket_path).st_mode):
                os.unlink(self.cfg.socket_path)
                log.info("removed stale socket %s", self.cfg.socket_path)

    def commit(self) -> str | None:
        try:
            name = os.readlink(os.path.join(self.cfg.install_dir, "current"))
        except OSError:
            return None
        return name.removeprefix("code-") or None

    @property
    def connections(self) -> int:
        return len(self._conns)

    def touch(self) -> None:
        self._last_activity = self._clock()

    def note_open(self, folder: str) -> None:
        """A workbench page was served for ``folder`` (the proxy audits the open)."""
        if folder and folder not in self._folders:
            self._folders.append(folder)

    @property
    def folders(self) -> list[str]:
        return list(self._folders)

    # ── websockets (called by the proxy) ─────────────────────────────────────
    def ws_opened(self, identity: str) -> int:
        self._next_id += 1
        if not self._conns:
            self._session_started = time.time()
        self._conns[self._next_id] = _Conn(identity)
        self.touch()
        return self._next_id

    def ws_closed(self, cid: int) -> None:
        conn = self._conns.pop(cid, None)
        self.touch()
        if conn is not None and not self._conns and self._session_started is not None:
            audit(conn.identity, "code.close", duration_s=round(time.time() - self._session_started),
                  folders=self._folders)
            self._session_started = None
            self._folders = []

    # ── systemd ──────────────────────────────────────────────────────────────
    async def _systemctl(self, *args: str) -> tuple[int, str]:
        proc = await asyncio.create_subprocess_exec(
            *self.cfg.systemctl, *args,
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await proc.communicate()
        return proc.returncode or 0, out.decode(errors="replace").strip()

    def ensure_started(self, identity: str) -> None:
        """Kick off a start if the server is down; never blocks the request. Never when disabled."""
        if not self.cfg.enabled or self.running() or (self._starting and not self._starting.done()):
            return
        self._starting = asyncio.create_task(self._start(identity))

    async def _start(self, identity: str) -> bool:
        if not self.cfg.enabled:
            return False
        async with self._start_lock:
            if self.running():
                return True
            self._remove_stale_socket()
            rc, out = await self._systemctl("start", UNIT)
            if rc != 0:
                log.error("start %s failed (%s): %s", UNIT, rc, out)
                return False
            deadline = self._clock() + START_TIMEOUT_S
            while not self.running():
                if self._clock() > deadline:
                    log.error("%s started but no socket at %s after %ss", UNIT, self.cfg.socket_path, START_TIMEOUT_S)
                    return False
                await asyncio.sleep(0.2)
            self.touch()
            audit(identity, "code.start", reason="on-demand", commit=self.commit())
            return True

    async def stop(self, identity: str, reason: str) -> None:
        if not self.cfg.enabled:  # the unit may belong to another instance on this machine
            return
        rc, out = await self._systemctl("stop", UNIT)
        if rc != 0:
            log.error("stop %s failed (%s): %s", UNIT, rc, out)
        audit(identity, "code.stop", reason=reason, connections=self.connections)

    def disabled_status(self) -> dict:
        """Status while disabled: built without the socket, the unit or the install dir."""
        return {"enabled": False, "running": False, "since": None, "connections": 0, "idle_s": None,
                "folders": [], "rss": None, "commit": None, "idle_stop_s": int(self.cfg.idle_s)}

    async def status(self) -> dict:
        if not self.cfg.enabled:
            return self.disabled_status()
        running = self.running()
        since = rss = None
        if running:
            rc, out = await self._systemctl("show", UNIT, "-p", "ActiveEnterTimestampMonotonic",
                                            "-p", "MemoryCurrent")
            if rc == 0:
                props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
                mono = props.get("ActiveEnterTimestampMonotonic", "")
                if mono.isdigit() and int(mono) > 0:  # systemd's CLOCK_MONOTONIC, in µs
                    since = int(time.time() - (time.monotonic() - int(mono) / 1e6))
                mem = props.get("MemoryCurrent", "")
                rss = int(mem) if mem.isdigit() else None  # whole cgroup: server + extension hosts + terminals
        return {
            "enabled": True,
            "running": running,
            "since": since,
            "connections": self.connections,
            # VS Code's websocket URLs carry no type/folder, so tabs cannot be counted;
            # "in use" = any editor connection, else how long idle and when it stops.
            "idle_s": None if self._conns or not running else int(self._clock() - self._last_activity),
            "folders": self.folders,
            "rss": rss,
            "commit": self.commit(),
            "idle_stop_s": int(self.cfg.idle_s),
        }

    # ── idle stop (D79) ──────────────────────────────────────────────────────
    async def check_idle(self) -> bool:
        if not self.cfg.enabled or self._conns or not self.running():
            return False
        if self._clock() - self._last_activity < self.cfg.idle_s:
            return False
        await self.stop("panescope", "idle")
        return True

    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(CHECK_EVERY_S)
            try:
                await self.check_idle()
            except Exception:  # never let the loop die
                log.exception("idle check failed")

    def start_background(self) -> None:
        if self.cfg.enabled and self._idle_task is None:
            self._idle_task = asyncio.create_task(self._idle_loop())

    async def close(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_task
            self._idle_task = None


def get_manager(app) -> CodeManager:
    mgr = getattr(app.state, "code_manager", None)
    if mgr is None:
        mgr = app.state.code_manager = CodeManager(CodeConfig.from_env())
    return mgr
