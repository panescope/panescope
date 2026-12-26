"""The hub asks every linked machine for its summary and its open decisions, and keeps the last answers.

Only on a hub (``app.state.collector``; ``install`` adds the two routes). Everything is in memory.

**The questions.** ``GET /api/system/summary`` goes to each machine in rounds: every ``FAST`` seconds while
somebody looks (a page asked within ``LOOKED``), every ``SLOW`` seconds otherwise. ``GET /api/decisions/open``
goes out only when a page asks. Each question is one stream on the machine's link, with a deadline and a
size cap of its own; a machine has one question at a time, and no machine waits for another. No person is
behind them: they carry the fixed identity ``security.COLLECTOR``, which no login can be, and the member
serves it nothing but these two. The answers are checked and rebuilt field by field (``answers.py``).

**The routes** (a login of full scope; never passed on to another hub). A page's request starts the
questions that are due and waits at most ``LOOK_WAIT`` for them, and not at all for a machine whose last
question failed: a hung machine delays no other. Ask again after 10 seconds (sooner while a row says
``asking``).

``GET /api/machines/summary``::

    {"machines": [{"name", "self", "base",      the hub first (self, base ""), then by name (base "/m/NAME")
                   "state",                     see below
                   "last_seen",                 the hub's clock (Unix time) or null; for a machine that is linked, when
                                                it connected
                   "version", "hub_version",
                   "failing_for",               seconds without a good summary (offline counts), or null
                   "age",                       seconds since the answer, by the hub's clock, or null
                   "summary": {...} | null,     as ``system/summary.py`` says; null unless state is "ok"
                   "mute"}]}                    only on a hub with pushes (``pushes.py``): null, or {"until": Unix time |
                                                null (until unmuted)}

``GET /api/machines/decisions``::

    {"machines": [{"name", "self", "base", "state", "last_seen", "version", "hub_version", "age",
                   "answerable",                false: it refuses ``system-actions``, its entries are read-only; null
                                                unless state is "ok"
                   "more"}],                    open ones it left out of a too long answer
     "entries": [{"key",                        unique in the list: use it, never the id alone
                  "stored_on", "self", "base",  the machine that has it, as the hub knows it
                  "posted_by",                  a name or null: what THAT MACHINE says of who posted it
                  "answerable",
                  "id", "kind", "status": "open", "created", "asked_by": {"phase", "step"}, "folder",
                  "question"                    a decision or a risk
                  "chosen", "why", "sha256", "expires"}]}      a flag; newest first

Only machines in state ``ok`` have entries: every other one is missing from the list and must be named so.
Details, answers and objections go through ``{base}/api/decisions/{id}[/answer|/object]``, the machine's own
routes. An answer passed on that way makes the hub ask that machine again (``changed``).

``failing_for`` is about now: it is null while the last answer was a good one.

``state``: ``ok``; ``asking`` (no answer yet: show nothing, ask again soon); ``offline`` (no link);
``no-answer`` (linked, but not in time); ``bad-answer`` (it answered what the hub does not accept);
``update-needed`` (another minor version: nothing is passed to it); ``update`` (the same minor version, but it
does not have this route yet: "update for details", it can be opened; asked again every ``SLOW`` seconds).
Said on a link where the machine gave a good answer before, that is a ``bad-answer``.

**Trouble** (``troubles()``, for whoever watches): two per machine, that it gives no good summary (``offline``,
``no-answer``, ``bad-answer``, a link replaced before it answered) and that it has a critical alarm. A trouble
keeps its start through short good moments and is over after ``OVER`` seconds without it (``Episode``), so a
machine that flaps does not start from zero each time. A summary that cannot tell the alarms ends no alarm:
only one that counts zero does. An alarm that was critical when its source stopped answering goes on, with every
summary that cannot tell, until the source counts zero again. If it never comes back, that is one trouble that
does not end (one push), until the machine joins again or the hub restarts, which starts from "nobody can tell".
While the machine itself gives no summary, no time is counted for the alarm. Alarms muted on the machine are not
counted.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Callable, Iterator

from fastapi import Request
from fastapi.responses import JSONResponse

from .. import config
from ..decisions import store as decisions_store
from ..security import COLLECTOR, OPEN_DECISIONS_PATH, SCOPE_FULL, SUMMARY_PATH
from . import answers
from . import handshake as hs
from .link import StreamReset
from .passthrough import HUB_HEADERS, BadAnswer, filter_response, parse_head, read_head
from .registry import Online, same_minor
from .store import StoreError

log = logging.getLogger("panescope.hub")

TICK = 1.0
FAST, SLOW = 10.0, 60.0
LOOKED = 30.0
LOOK_WAIT = 1.0
OVER = 180.0         # a trouble is over after so long without it (three of the slow rounds)
# How a member says over its link that it does not have a path (the 403's detail, ``enter_from_link``; the second
# for a GET, which its table takes for a page). Releases that are out say it so: these texts do not change.
NO_ROUTE = ("no such route", "not served over the link: open this machine's own panel")

OK, ASKING, OFFLINE, NO_ANSWER, BAD, UPDATE_NEEDED, UPDATE = (
    "ok", "asking", "offline", "no-answer", "bad-answer", "update-needed", "update")
FAILING = frozenset({OFFLINE, NO_ANSWER, BAD})


@dataclass(frozen=True)
class Question:
    path: str
    check: Callable[[dict], dict]
    deadline: float                 # above the summary's own 2.5 s for a part that hangs
    cap: int                        # bytes of the answer
    keep: float                     # an older answer is not shown


SUMMARY = Question(SUMMARY_PATH, answers.summary, deadline=5.0, cap=64 * 1024, keep=SLOW + 30)
DECISIONS = Question(OPEN_DECISIONS_PATH, answers.decisions, deadline=8.0, cap=1024 * 1024, keep=30.0)
DECISIONS_EVERY = 5.0


async def ask(on: Online, q: Question) -> tuple[int, bytes]:
    """(status, body) of one question on the machine's link; ``BadAnswer``, ``StreamReset``. The caller
    bounds the time; leaving for any reason resets the stream, so the machine stops working on it."""
    async with await on.link.open({"kind": "http", "method": "GET", "path": q.path, "query": "", "headers": [],
                                   "identity": COLLECTOR}) as s:
        await s.end()
        data, rest = await read_head(s)
        status, headers, _ = parse_head(data)
        filter_response(status, headers, inner=q.path)       # JSON, no redirect
        body = bytearray(rest)
        while len(body) <= q.cap and (chunk := await s.recv()) is not None:
            body += chunk
        if len(body) > q.cap:
            raise BadAnswer("its answer is too large")
        return status, bytes(body)


def read(status: int, body: bytes, q: Question) -> dict | None:
    """The checked answer, None when the machine does not have the route; ``BadAnswer``."""
    if status == 404 or (status == 403 and answers.parse(body).get("detail") in NO_ROUTE):
        return None
    if status != 200:
        raise BadAnswer(f"status {status}")
    return q.check(answers.parse(body))


class Episode:
    """One trouble of a machine. ``since`` is its start, kept until ``OVER`` seconds went by without it; ``run``
    the start of the stretch that goes on now, None while it is fine or nobody can tell; ``fine`` since when it
    is known to be fine (still, when nobody can tell since)."""

    def __init__(self) -> None:
        self.since: float | None = None
        self.run: float | None = None
        self.fine: float | None = None
        self._before = 0.0                         # the stretches of this trouble that ended

    def _settle(self, now: float) -> None:
        if self.fine is not None and now - self.fine >= OVER:
            self.since, self._before = None, 0.0

    def bad(self, now: float) -> None:
        self._settle(now)
        self.since = now if self.since is None else self.since
        self.run = now if self.run is None else self.run
        self.fine = None

    def good(self, now: float) -> None:
        self.unknown(now)
        self.fine = now if self.fine is None else self.fine
        self._settle(now)

    def unknown(self, now: float) -> None:
        """Nobody can tell just now: what was last known stays, and no time of trouble is counted."""
        if self.run is not None:
            self._before += now - self.run
            self.run = None

    @property
    def held(self) -> bool:
        """Trouble is the last thing that was known."""
        return self.since is not None and self.fine is None

    def lasted(self, now: float) -> float:
        """Seconds of trouble since ``since``, without the good moments between."""
        return self._before + (0.0 if self.run is None else now - self.run)


class Slot:
    """One question to one machine: its last outcome, and the task while it is out."""

    def __init__(self, q: Question) -> None:
        self.q = q
        self.state, self.answer = ASKING, None
        self.at = 0.0                              # when the last outcome came
        self.asked: float | None = None            # when the last question went out
        self.changes = self.seen = 0               # what it asks about changed; the last question knew of so many
        self.task: asyncio.Task | None = None
        self.proper = False                        # a good answer came over this link
        self.waited = True                         # a page waits for its answer: not after one that failed or was late

    @property
    def out(self) -> bool:
        return self.task is not None and not self.task.done()

    def due(self, now: float, every: float) -> bool:
        if self.out:
            return False
        if self.asked is None or self.changes != self.seen:
            return True
        return now - self.asked >= (max(every, SLOW) if self.state == UPDATE else every)

    def forget(self) -> None:
        self.state, self.answer = ASKING, None
        self.changes += 1


class Machine:
    """What the hub knows of one machine. ``on`` is the link its answers came over (None: no usable one)."""

    def __init__(self, name: str, key: bytes = b"", me: bool = False) -> None:
        self.name, self.key, self.me = name, key, me
        self.link = OK if me else ASKING           # OK, OFFLINE or UPDATE_NEEDED
        self.on: Online | None = None
        self.last_seen: int | None = None
        self.version: str | None = None
        self.summary, self.decisions = Slot(SUMMARY), Slot(DECISIONS)
        self.one = asyncio.Lock()                  # one question at a time
        self.failing, self.critical = Episode(), Episode()

    @property
    def id(self) -> str:
        """What is stored of a machine is stored under this: another key is another machine."""
        return "hub" if self.me else hs.b64e(self.key)

    @property
    def base(self) -> str:
        return "" if self.me else f"/m/{self.name}"

    def drop(self) -> None:
        for slot in (self.summary, self.decisions):
            if slot.task is not None:
                slot.task.cancel()
                slot.task = None
            slot.proper = False
            slot.forget()


class Collector:
    def __init__(self, app, hub, clock: Callable[[], float] = time.monotonic) -> None:
        self.app, self.hub, self.clock = app, hub, clock
        self.me = Machine(config.instance_name(), me=True)
        self.machines: dict[str, Machine] = {}
        self.pushes = None                         # ``pushes.Pushes``, when they are on
        self.looked: float | None = None
        self._said: str | None = None

    # --- who there is ------------------------------------------------------------------------

    async def sync(self) -> None:
        """Bring ``machines`` in line with the list and the open links; ``OSError`` or ``StoreError`` when
        the list cannot be read (a machine whose link is gone is offline then too). An answer never outlives
        the link it came over."""
        reg = self.hub.registry
        try:
            listed = await asyncio.to_thread(self.hub.store.machines)
        except (OSError, StoreError):
            for m in self.machines.values():
                if m.on is None or reg.get(m.name) is not m.on:
                    self._link(m, None, OFFLINE)
            raise
        for name in set(self.machines) - {m.name for m in listed}:
            self.machines.pop(name).drop()
        for row in listed:
            m = self.machines.get(row.name)
            if m is None or m.key != row.key:                  # new, or joined again: nothing of the old one stays
                if m is not None:
                    m.drop()
                m = self.machines[row.name] = Machine(row.name, row.key)
            on = reg.get(row.name)
            if on is not None and not hmac.compare_digest(on.key, row.key):
                on = None
            m.last_seen, m.version = row.last_seen, on.version if on is not None else row.version
            self._link(m, on, OFFLINE if on is None else OK if same_minor(reg.version, on.version) else UPDATE_NEEDED)

    def _link(self, m: Machine, on: Online | None, link: str) -> None:
        now, m.link = self.clock(), link
        if on is not m.on:
            if m.summary.out:
                m.failing.bad(now)                             # the link went before the machine answered on it
            m.drop()
            m.on = on
        if link == OFFLINE:
            m.failing.bad(now)
        elif link == UPDATE_NEEDED:
            m.failing.good(now)
        if link != OK:
            m.critical.unknown(now)

    # --- asking --------------------------------------------------------------------------------

    def start(self, m: Machine, slot: Slot, every: float) -> None:
        now = self.clock()
        if m.link == OK and slot.due(now, every):
            slot.asked = now
            slot.task = asyncio.ensure_future(self._question(m, slot))

    async def _question(self, m: Machine, slot: Slot) -> None:
        while True:
            async with m.one:
                slot.asked, slot.seen = self.clock(), slot.changes
                state, answer, why = await self._outcome(m, slot.q)
            if slot.seen == slot.changes:
                break                                          # else it changed meanwhile: that answer is old
        now = self.clock()
        if state == OK:
            slot.proper = True
        elif state == UPDATE and slot.proper:
            state, why = BAD, "it had this route before on the same link"
        slot.waited = state not in FAILING
        if state in FAILING and state != slot.state:
            log.warning("hub: %s: %s: %s (%s)", m.name, slot.q.path, state, why)
        slot.state, slot.answer, slot.at = state, answer, now
        if slot is not m.summary:
            return
        if m.me or state not in FAILING:
            m.failing.good(now)
        else:
            m.failing.bad(now)
        critical = answer["alarms"]["critical"] if answer is not None else None
        if critical == 0:
            m.critical.good(now)
        elif critical is not None or (answer is not None and m.critical.held):
            m.critical.bad(now)                    # an alarm whose source went silent is still there
        else:
            m.critical.unknown(now)

    async def _outcome(self, m: Machine, q: Question) -> tuple[str, dict | None, str]:
        try:
            async with asyncio.timeout(q.deadline):
                if m.me:
                    from ..routers.system import get_summary
                    return OK, q.check(await get_summary(self.app).answer(refuses=[], sessions=True)), ""
                status, body = await ask(m.on, q)
                got = await asyncio.to_thread(read, status, body, q)
                return (OK, got, "") if got is not None else (UPDATE, None, "")
        except TimeoutError:
            return NO_ANSWER, None, f"nothing within {q.deadline:g} s"
        except StreamReset as e:
            return NO_ANSWER, None, f"the stream ended ({e.code})"
        except BadAnswer as e:
            return BAD, None, str(e)
        except Exception as e:  # noqa: BLE001 - one machine never takes the others down
            log.exception("hub: a question to %s failed", m.name)
            return BAD, None, type(e).__name__

    def changed(self, name: str) -> None:
        """A decision was answered, posted or withdrawn on ``name`` through the hub: what the hub has is old."""
        m = self.machines.get(name)
        if m is not None:
            m.decisions.forget()

    async def run(self) -> None:
        """The rounds, for as long as the app runs."""
        try:
            while True:
                try:
                    unread = None
                    try:
                        await self.sync()
                    except (OSError, StoreError) as e:
                        unread = e                             # the machines known so far are still judged
                    looked = self.looked is not None and self.clock() - self.looked < LOOKED
                    for m in (self.me, *self.machines.values()):
                        self.start(m, m.summary, FAST if looked else SLOW)
                    if self.pushes is not None:
                        self.pushes.judge(listed=unread is None)
                    if unread is not None:
                        raise unread
                    self._said = None
                except Exception as e:  # noqa: BLE001 - the rounds outlive one that failed
                    why = f"{type(e).__name__}: {e}"
                    if why != self._said:                      # once, again only after it changed
                        log.error("hub: a round over the machines failed: %s", why)
                    self._said = why
                await asyncio.sleep(TICK)
        finally:
            out = [s.task for m in (self.me, *self.machines.values()) for s in (m.summary, m.decisions) if s.out]
            for t in out:
                t.cancel()
            await asyncio.gather(*out, return_exceptions=True)

    # --- telling ---------------------------------------------------------------------------------

    async def _look(self, slots: list[tuple[Machine, Slot]], every: float) -> None:
        wait = []
        for m, slot in slots:
            self.start(m, slot, every)
            if slot.out and slot.waited:
                wait.append(slot)
        if wait:
            await asyncio.wait([s.task for s in wait], timeout=LOOK_WAIT)
        for s in wait:
            if s.out or s.state == ASKING:
                s.waited = False             # late, or its link was replaced: the next page does not wait for it

    def _all(self) -> list[Machine]:
        return [self.me, *(self.machines[n] for n in sorted(self.machines))]

    def _row(self, m: Machine, slot: Slot) -> tuple[dict, dict | None]:
        """(the fields both routes have, the answer when there is one to show)."""
        now = self.clock()
        state = m.link if m.link != OK else slot.state
        if m.link == OK and not m.me and self.hub.registry.get(m.name) is not m.on:
            state = OFFLINE                                    # the link went while we waited
        if state == OK and now - slot.at > slot.q.keep:
            state = ASKING
        answer = slot.answer if state == OK else None
        return {"name": m.name, "self": m.me, "base": m.base, "state": state, "last_seen": m.last_seen,
                "version": self.hub.registry.version if m.me else m.version, "hub_version": self.hub.registry.version,
                "age": int(now - slot.at) if answer is not None else None}, answer

    async def summaries(self) -> dict:
        self.looked = self.clock()
        await self.sync()
        await self._look([(m, m.summary) for m in self._all()], FAST)
        rows = []
        for m in self._all():
            row, answer = self._row(m, m.summary)
            failing = None if m.failing.run is None else int(self.clock() - m.failing.run)
            rows.append({**row, "failing_for": failing, "summary": answer,
                         **({} if self.pushes is None else {"mute": self.pushes.mute_of(m)})})
        return {"machines": rows}

    async def _own_decisions(self) -> None:
        """The hub's own, read now: they are on its disk, so nothing is kept."""
        slot = self.me.decisions
        try:
            got = await asyncio.to_thread(decisions_store.list_open)
            slot.state, slot.answer = OK, answers.decisions({**got, "refuses": []})
        except Exception as e:  # noqa: BLE001 - the machines' lists stay
            log.warning("hub: its own open decisions cannot be read: %s: %s", type(e).__name__, e)
            slot.state, slot.answer = BAD, None
        slot.at = self.clock()

    async def open_decisions(self) -> dict:
        await self.sync()
        await asyncio.gather(self._own_decisions(),
                             self._look([(m, m.decisions) for m in self.machines.values()], DECISIONS_EVERY))
        rows, entries = [], []
        for m in self._all():
            row, answer = self._row(m, m.decisions)
            may = None if answer is None else "system-actions" not in answer["refuses"]
            rows.append({**row, "answerable": may, "more": 0 if answer is None else answer["more"]})
            for e in answer["entries"] if answer is not None else ():
                entries.append({**e, "key": f"{m.base}/{e['id']}", "stored_on": m.name, "self": m.me, "base": m.base,
                                "answerable": may})
        entries.sort(key=lambda e: e["id"], reverse=True)      # an id starts with the time of the post
        return {"machines": rows, "entries": entries}

    def troubles(self) -> Iterator[tuple[Machine, str, Episode]]:
        """Both troubles of every machine, the hub first (its own ``failing`` never starts)."""
        for m in self._all():
            yield m, "failing", m.failing
            yield m, "critical", m.critical


# --- the routes ------------------------------------------------------------------------------------

_HEADERS = {**{k.decode(): v.decode() for k, v in HUB_HEADERS}, "cache-control": "no-store"}


async def _serve(request: Request, tell: Callable) -> JSONResponse:
    if getattr(request.state, "scope", None) != SCOPE_FULL:
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    try:
        return JSONResponse(await tell(request.app.state.collector), headers=_HEADERS)
    except (OSError, StoreError):
        return JSONResponse({"detail": "the hub cannot read its machine list"}, status_code=503)


async def summaries(request: Request) -> JSONResponse:
    return await _serve(request, Collector.summaries)


async def open_decisions(request: Request) -> JSONResponse:
    return await _serve(request, Collector.open_decisions)


def install(router) -> None:
    """Add the two routes to ``router`` (a hub's, before the pages' catch-all)."""
    router.add_api_route("/api/machines/summary", summaries, methods=["GET"], include_in_schema=False)
    router.add_api_route("/api/machines/decisions", open_decisions, methods=["GET"], include_in_schema=False)
