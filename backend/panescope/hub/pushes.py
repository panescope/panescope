"""The hub's phone pushes about its machines, and the machines whose pushes are muted.

Only on a hub, and off until ``[notify] ntfy_topic_file`` is set (``from_config``); without it nothing is sent,
no row carries ``mute`` and the two routes answer 404. ``Collector.run`` calls ``judge`` every round.

**When.** A trouble (``Collector.troubles``: a machine fails, or has a critical alarm) gives one push when

* it began ``LONG`` seconds ago, short good moments included, it is there right now, and it took ``LEAST``
  seconds in all: a few quick restarts in a row are no trouble, and flapping does not hide one;
* the hub has run for ``QUIET`` seconds: after a longer stop a machine may take 5 minutes to try it again
  (``MAX_PAUSE`` in ``member/client.py``), and it needs a moment to answer;
* the machine is not muted. When a mute ends and the trouble is still there, the push comes then;
* no push was made for this trouble. It may have another one only after it was over for ``AGAIN`` seconds.

After a push that worked the next one waits ``SPACING`` seconds, whatever the machines do; what is due by then
shares one push (its text names no machine). A failed one is tried again after ``RETRY``, never later than
``SPACING``: a trouble that falls due meanwhile waits no longer than after a push that worked.

A push that may have arrived (``ntfy.NotSent.unsure``: its answer got lost or came too late) is tried again too,
but not without end: the trouble it was for waits ``UNSURE[n - 1]`` seconds after its n-th such push, and the one
after the last wait counts as made. The waits grow, so that a stall of the server costs time and not the push.
Only that trouble waits: another one that falls due is pushed by the rules above. If that push works, it serves
the waiting one too; if it may have arrived, it counts only for the troubles that were not waiting.

**What leaves** is ``ntfy.TEXT`` and the address of this hub's Machines page, nothing else.

**On disk**, ``<state>/hub/pushes.json``, ``{"v": 1, "sent": {ID: [kind]}, "unsure": {ID: {kind: [n, at]}},
"mutes": {ID: {"until", "at"}}}``: what was pushed and what may have been (``n`` times, the last one ``at``), so a
restart repeats nothing and starts no count again, and the mutes. ``unsure`` may be missing. ID is ``Machine.id``
(its key, so a machine that joins again starts anew). A file that cannot be read counts as empty, which means
pushes, not silence; it is kept as ``pushes.json.broken`` when the next one is written.

**The routes** (a login of full scope, JSON, audited; never served to another hub):
``POST /api/machines/mute {"machine", "duration"?: "1h" | "8h" | "1d", "self"?: true}`` (no duration: until
unmuted; a second mute replaces the first) and ``POST /api/machines/unmute {"machine", "self"?: true}``. ``self``
means the hub itself: a machine may have its name. Any other key or value is refused, a ``duration`` that is null
or empty too: a slip must not mute for good. Both answer ``{"mute": {"until"} | null}``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import threading
import time
from functools import partial
from typing import Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect

from .. import config
from ..security import SCOPE_FULL, audit, reserved_identity
from ..system.mutes import DURATIONS, MAX_TIME
from . import ntfy
from .collector import Collector, Episode, Machine
from .store import StoreError, open_dir, read_file, write_file

log = logging.getLogger("panescope.hub")

FILE = "pushes.json"
FORMAT = 1
LONG, LEAST, QUIET, AGAIN, SPACING = 300.0, 60.0, 330.0, 600.0, 300.0
RETRY = (60.0, 120.0, 240.0, SPACING)
UNSURE = (60.0, 600.0, 3600.0, 8 * 3600.0)    # so at most 5 pushes for a trouble, over about 9 hours
STORE_AGAIN = 60.0
STOP_WAIT = 3.0            # a push on its way when the hub stops: so long for its answer, so that it is stored
KINDS = ("failing", "critical")
MAX_BODY = 4096


def _time(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= MAX_TIME


def _parse(raw: bytes) -> tuple[dict[str, set[str]], dict[str, dict[str, list[int]]], dict[str, dict]]:
    """(sent, unsure, mutes) of the file's bytes; ``StoreError`` for anything this module does not write."""
    try:
        doc = json.loads(raw.decode("utf-8"))
        if doc["v"] != FORMAT or isinstance(doc["v"], bool):
            raise ValueError
        sent = {k: set(v) for k, v in doc["sent"].items()}
        unsure = {k: {kind: [n, at] for kind, (n, at) in v.items()} for k, v in doc.get("unsure", {}).items()}
        mutes = {k: {"until": m["until"], "at": m["at"]} for k, m in doc["mutes"].items()}
        if not all(v <= set(KINDS) for v in sent.values()) \
                or not all(v.keys() <= set(KINDS) and all(_time(n) and n and _time(at) for n, at in v.values())
                           for v in unsure.values()) \
                or not all(_time(m["at"]) and (m["until"] is None or _time(m["until"])) for m in mutes.values()):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise StoreError(f"{FILE} has a shape this version does not know") from None
    return sent, unsure, mutes


async def _in_thread(fn: Callable[[], None]) -> ntfy.NotSent | None:
    """Run ``fn`` in a thread of its own that never holds up the exit; None, or why it failed."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()

    def tell(why: ntfy.NotSent | None) -> None:
        if not done.done():
            done.set_result(why)

    def run() -> None:
        why = None
        try:
            fn()
        except ntfy.NotSent as e:
            why = e
        except BaseException as e:  # noqa: BLE001 - only its kind is told
            why = ntfy.NotSent(type(e).__name__)
        with contextlib.suppress(RuntimeError):             # the loop is closed: nobody is left to tell
            loop.call_soon_threadsafe(tell, why)

    threading.Thread(target=run, name="ntfy", daemon=True).start()
    return await done


class Pushes:
    def __init__(self, collector: Collector, server: str, topic_file: str, link: str | None,
                 wall: Callable[[], float] = time.time, send: Callable = ntfy.send) -> None:
        self.collector, self.root = collector, collector.hub.store.root
        self.server, self.topic_file, self.link = server, topic_file, link
        self.wall, self.send = wall, send
        self.sent: dict[str, set[str]] = {}
        self.unsure: dict[str, dict[str, list[int]]] = {}
        self.mutes: dict[str, dict] = {}
        self.loaded = self.broken = False
        self.dirty = False                         # one of the three changed since the file was written
        self.started: float | None = None
        self.next = self.store_at = 0.0            # no push, no try to store before (the collector's clock)
        self.tries = 0
        self.task: asyncio.Task | None = None      # one push, or one try to store, at a time
        self.writing = asyncio.Lock()

    # --- the file ---------------------------------------------------------------------------------

    def load(self) -> None:
        """Read the file, once, when it is first needed (the server holds its state folder's lock by then)."""
        if self.loaded:
            return
        self.loaded = True
        try:
            dfd = open_dir(self.root, create=False)
            if dfd is None:
                return
            try:
                got = read_file(dfd, FILE)
            finally:
                os.close(dfd)
            if got is not None:
                self.sent, self.unsure, self.mutes = _parse(got[1])
        except (OSError, StoreError) as e:
            self.broken = True
            log.error("hub: what was pushed and muted cannot be read, starting with neither: %s", e)

    def _write_file(self, body: bytes, keep: bool) -> None:
        dfd = open_dir(self.root, create=True)
        try:
            if keep:
                with contextlib.suppress(OSError):
                    os.replace(FILE, FILE + ".broken", src_dir_fd=dfd, dst_dir_fd=dfd)
            write_file(dfd, FILE, body)
        finally:
            os.close(dfd)

    async def write(self) -> None:
        """Store what is known now (the caller holds ``writing``); ``OSError`` or ``StoreError``."""
        self.dirty = False
        doc = {"v": FORMAT, "sent": {k: sorted(v) for k, v in self.sent.items() if v},
               "unsure": {k: v for k, v in self.unsure.items() if v},
               "mutes": {k: m for k, m in self.mutes.items() if self._live(m)}}
        try:
            await asyncio.to_thread(self._write_file, json.dumps(doc, indent=1).encode() + b"\n", self.broken)
        except BaseException:
            self.dirty = True
            raise
        self.broken = False

    async def store(self) -> None:
        async with self.writing:
            try:
                await self.write()
            except (OSError, StoreError) as e:
                self.store_at = self.collector.clock() + STORE_AGAIN
                log.error("hub: what was pushed cannot be stored: %s", e)

    # --- mutes --------------------------------------------------------------------------------------

    def _live(self, m: dict) -> bool:
        return m["until"] is None or m["until"] > self.wall()

    def mute_of(self, m: Machine) -> dict | None:
        self.load()
        got = self.mutes.get(m.id)
        return {"until": got["until"]} if got is not None and self._live(got) else None

    async def set_mute(self, m: Machine, mute: dict | None) -> None:
        """Set or remove the mute of ``m``, stored before this returns; else nothing changed."""
        self.load()
        async with self.writing:
            before = self.mutes.get(m.id)

            def put(v: dict | None) -> None:
                self.mutes.pop(m.id, None)
                if v is not None:
                    self.mutes[m.id] = v
            put(mute)
            try:
                await self.write()
            except (OSError, StoreError):
                put(before)
                raise

    # --- judging -----------------------------------------------------------------------------------

    @staticmethod
    def due(e: Episode, now: float) -> bool:
        return e.run is not None and now - e.since >= LONG and e.lasted(now) >= LEAST

    def ready(self, m: Machine, kind: str) -> bool:
        """No push for this trouble may have arrived so lately that it still waits (by the wall clock: the wait
        goes on over a restart; a clock that was set back ends it)."""
        n, at = self.unsure.get(m.id, {}).get(kind, (0, 0))
        return not n or not 0 <= self.wall() - at < UNSURE[min(n, len(UNSURE)) - 1]

    def judge(self, listed: bool = True) -> None:
        """One round; never waits. ``listed``: the machine list was read, so what it lacks is forgotten."""
        self.load()
        now = self.collector.clock()
        if self.started is None:
            self.started = now
        due, known = [], set()
        for m, kind, e in self.collector.troubles():
            known.add(m.id)
            over = e.fine is not None and now - e.fine >= AGAIN
            if over and self.unsure.get(m.id, {}).pop(kind, None):
                self.dirty = True
            if kind in self.sent.get(m.id, ()):
                if over:
                    self.sent[m.id].discard(kind)
                    self.dirty = True
            elif self.due(e, now) and self.mute_of(m) is None:
                due.append((m, kind))
        if listed:
            for held in (self.sent, self.unsure, self.mutes):
                for gone in held.keys() - known:
                    del held[gone]
                    self.dirty = True
        if self.task is not None and not self.task.done():
            return
        if now >= self.next and now - self.started >= QUIET and any(self.ready(*x) for x in due):
            self.task = asyncio.ensure_future(self._push(due))
        elif self.dirty and now >= self.store_at:
            self.task = asyncio.ensure_future(self.store())

    @staticmethod
    def _names(due: list[tuple[Machine, str]]) -> str:
        return ", ".join(f"{m.name} ({kind})" for m, kind in due)

    async def _push(self, due: list[tuple[Machine, str]]) -> None:
        """One push for all of ``due``; what still waits after an unsure one gains from it and loses nothing."""
        ready = [x for x in due if self.ready(*x)]
        why = await _in_thread(partial(self.send, self.server, self.topic_file, self.link, self.tries))
        now = self.collector.clock()
        if why is None:
            made, self.tries, self.next = due, 0, now + SPACING
            log.info("hub: a push was sent for %s", self._names(made))
        else:
            wait = RETRY[min(self.tries, len(RETRY) - 1)]
            made, self.tries, self.next = [], self.tries + 1, now + wait
            log.warning("hub: a push was not sent%s: %s; no other try for %d s",
                        ", or its answer got lost" if why.unsure else "", why, wait)
            if not why.unsure:
                return
            for m, kind in ready:
                counts = self.unsure.setdefault(m.id, {})
                n = counts.get(kind, (0, 0))[0] + 1
                counts[kind] = [n, int(self.wall())]
                if n > len(UNSURE):
                    made.append((m, kind))
            if made:
                log.warning("hub: a push for %s was sent %d times without an answer (%s): it is not sent again",
                            self._names(made), len(UNSURE) + 1, why)
        for m, kind in made:
            self.sent.setdefault(m.id, set()).add(kind)
            self.unsure.get(m.id, {}).pop(kind, None)
        await self.store()

    async def stop(self) -> None:
        """The hub stops: an answer still out is waited for a moment, and what changed is stored."""
        if self.task is not None and not self.task.done():
            await asyncio.wait({self.task}, timeout=STOP_WAIT)
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.dirty:
            await self.store()


def from_config(collector: Collector, origin: str) -> Pushes | None:
    """The hub's pushes, or None when no topic file is set. A topic file that cannot be used is said now;
    it is read again at every push."""
    topic_file = config.value("notify.ntfy_topic_file")
    if topic_file is None:
        return None
    try:
        ntfy.read_topic(topic_file)
    except ntfy.NotSent as e:
        log.error("hub: no push can be sent: %s", e)
    link = f"{origin}/machines" if re.fullmatch(r"https?://[A-Za-z0-9.\-:\[\]]+", origin) else None
    return Pushes(collector, config.value("notify.ntfy_server"), topic_file, link)


# --- the routes ------------------------------------------------------------------------------------

_running: set[asyncio.Task] = set()


def _no(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


async def _body(request: Request, keys: set[str]) -> dict | None:
    """The request's JSON object with ``machine`` and otherwise only ``keys``, each of its type; else None."""
    raw = bytearray()
    try:
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return None
        doc = json.loads(raw.decode("utf-8"))
    except (ClientDisconnect, ValueError, RecursionError):
        return None
    if not isinstance(doc, dict) or not {"machine"} <= doc.keys() <= {"machine", "self"} | keys:
        return None
    duration = doc.get("duration", "1h")            # left out: fine
    if not isinstance(doc["machine"], str) or doc.get("self", True) is not True \
            or not isinstance(duration, str) or duration not in DURATIONS:
        return None
    return doc


async def _change(request: Request, action: str, keys: set[str]) -> JSONResponse:
    state = request.state
    if getattr(state, "scope", None) != SCOPE_FULL or reserved_identity(getattr(state, "identity", "") or "panescope:"):
        return _no(403, "forbidden")
    collector: Collector = request.app.state.collector
    pushes = collector.pushes
    if pushes is None:
        return _no(404, "this hub sends no pushes")
    doc = await _body(request, keys)
    if doc is None:
        return _no(422, "expected a machine and, to mute, a duration of 1h, 8h or 1d (none: until unmuted)")
    me, name, duration = doc.get("self", False), doc["machine"], doc.get("duration")
    try:
        await collector.sync()
    except (OSError, StoreError):
        return _no(503, "the hub cannot read its machine list")
    m = collector.machines.get(name) if not me else collector.me if name == collector.me.name else None
    if m is None:
        return _no(404, "no such machine")
    mute = None
    if action == "machines.mute":
        at = int(pushes.wall())
        mute = {"until": None if duration is None else at + DURATIONS[duration], "at": at}

    async def save() -> JSONResponse:
        try:
            await pushes.set_mute(m, mute)
        except (OSError, StoreError) as e:
            log.warning("hub: a machine's mute could not be stored: %s", e)
            return _no(503, "the change was not saved: the hub cannot write its state folder")
        told = {} if mute is None else {"duration": duration or "until_unmuted", "until": mute["until"]}
        audit(request, action, machine=name, self=me, **told)
        return JSONResponse({"mute": None if mute is None else {"until": mute["until"]}})

    task = asyncio.ensure_future(save())       # a browser that leaves cancels neither the change nor its audit line
    _running.add(task)
    task.add_done_callback(_running.discard)
    return await asyncio.shield(task)


async def mute(request: Request) -> JSONResponse:
    return await _change(request, "machines.mute", {"duration"})


async def unmute(request: Request) -> JSONResponse:
    return await _change(request, "machines.unmute", set())


def install(router) -> None:
    """Add the two routes to ``router`` (a hub's, before the pages' catch-all)."""
    router.add_api_route("/api/machines/mute", mute, methods=["POST"], include_in_schema=False)
    router.add_api_route("/api/machines/unmute", unmute, methods=["POST"], include_in_schema=False)
