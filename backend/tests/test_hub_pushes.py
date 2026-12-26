"""The hub's phone pushes and the mutes per machine (``hub/pushes.py``, ``hub/ntfy.py``): when one is sent and when
not, what leaves, what is stored, who may mute. The clock is the test's own; ntfy is a list, or a server on
loopback: no test reaches a real one. The machines speak over memory pairs, as in ``test_hub_collector.py``."""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import socket
import ssl
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi import Request

from panescope import __version__, config
from panescope.cli import cert
from panescope.config import ConfigError, Settings
from panescope.hub import Link, collector, memory_pair, ntfy, pushes, server
from panescope.hub import handshake as hs
from panescope.hub.collector import Collector
from panescope.hub.pushes import Pushes
from panescope.hub.registry import Registry
from panescope.hub.store import HubStore
from panescope.main import create_app
from panescope.security import COLLECTOR
from tests.conftest import ORIGIN, SECRET
from tests.test_google_login import ALICE
from tests.test_hub_collector import (CARDS, HANG, SUMMARY, Clock, Speaker, _no_real_drives, critical, get,  # noqa: F401
                                      good, hub)
from tests.test_hub_passthrough import Linked, head, http, hubs, login, run  # noqa: F401
from tests.test_route_security import CONTROLS, CRED_CASES, creds, scoped_creds, world  # noqa: F401

MUTE, UNMUTE = "/api/machines/mute", "/api/machines/unmute"
TOPIC = "s3cret-topic_0123456789abcdef"
WALL = 1_800_000_000
MIN = 60
GONE = head(status=403) + b'{"detail": "no such route"}'        # how an older release says that it lacks the route


class Desk:
    """A hub under a clock of its own. ``wait`` lets time pass in rounds of ``step`` seconds, as ``Collector.run``
    does them; ``pushed`` holds the times (since the start) of the pushes ntfy took."""

    def __init__(self, hub, step=10):
        self.hub, self.step, self.clock = hub, step, Clock()
        self.t0 = self.clock.t
        self.pushed: list[float] = []
        self.asked = 0
        self.asks: list[float] = []                         # the times of all tries, refused ones too
        self.fails = self.unsure = False                    # ``unsure``: ntfy takes it, and its answer gets lost
        self.links: dict[str, tuple] = {}
        self.restart()
        (self.p.root / "pushes.json").unlink(missing_ok=True)       # the hub fixture's folder is the module's
        hub.state.summary = None                            # the hub's own answer serves for 2 real seconds: no other test's

    def restart(self):
        self.t1 = self.clock.t
        self.c = self.hub.state.collector = Collector(self.hub, self.hub.state.hub, clock=self.clock)
        self.p = self.c.pushes = Pushes(self.c, "http://ntfy.test", "/none", "https://hub.test/machines",
                                        wall=lambda: WALL + self.clock.t - self.t0, send=self.send)

    def send(self, server, topic_file, link, turn):
        self.asked += 1
        self.asks.append(self.now)
        if self.fails:
            raise ntfy.NotSent("HTTP 500")
        self.pushed.append(self.clock.t - self.t0)
        if self.unsure:
            raise ntfy.NotSent("TimeoutError", unsure=True)

    @property
    def now(self):
        return self.clock.t - self.t0

    async def up(self, name="box", says=None) -> Speaker:
        """Link the machine ``name`` (joined the first time, the same key after that)."""
        store, reg = self.hub.state.hub.store, self.hub.state.hub.registry
        a = says or Speaker()
        m = store.get(name) or store.join(store.invite(name), hs.public_raw(hs.generate()), __version__)
        x, y = memory_pair()
        link = Link(x, odd=True)
        runs = [asyncio.ensure_future(link.run()), asyncio.ensure_future(Link(y, odd=False, on_open=a).run())]
        await reg.attach(m, __version__, link)
        self.links[name] = (link, runs)
        return a

    async def down(self, name="box"):
        link, runs = self.links.pop(name)
        await link.close()
        await asyncio.wait(runs, timeout=5)
        await self.hub.state.hub.registry.detach(name, link)

    async def wait(self, seconds):
        for _ in range(int(seconds / self.step)):
            self.clock.t += self.step
            await self.round()

    async def round(self):
        listed = True
        try:
            await self.c.sync()
        except OSError:
            listed = False
        for m in self.c._all():
            self.c.start(m, m.summary, collector.SLOW)
        out = [m.summary.task for m in self.c._all() if m.summary.out]
        if out:
            await asyncio.wait(out, timeout=5)
        self.p.judge(listed)
        while self.p.task is not None and not self.p.task.done():
            await self.p.task

    async def close(self):
        for name in list(self.links):
            await self.down(name)


def play(hub, story, **kw) -> Desk:
    async def go():
        d = Desk(hub, **kw)
        try:
            await story(d)
        finally:
            await d.close()
        return d
    return run(go(), 60)


async def settled(d, seconds=20 * MIN, **kw):
    """One machine, linked and fine for long."""
    a = await d.up(**kw)
    await d.wait(seconds)
    assert d.pushed == []
    return a


# --- when a push is sent ------------------------------------------------------------------------------

def test_five_minutes_offline_is_one_push(hub):
    async def story(d):
        await settled(d)
        await d.down()
        await d.wait(5 * MIN)
        assert d.pushed == []
        await d.wait(10)
        assert d.pushed == [d.now]
        await d.wait(3 * 3600)
        assert len(d.pushed) == 1
    play(hub, story)


@pytest.mark.parametrize("said", [HANG, {"x": 1}, b"junk"])
def test_five_minutes_without_a_good_summary_is_one_push(hub, said):
    async def story(d):
        a = await settled(d)
        d.c.machines["box"].summary.q = replace(collector.SUMMARY, deadline=0.02)
        a.says[SUMMARY] = said
        await d.wait(7 * MIN)
        assert len(d.pushed) == 1
        await d.wait(60 * MIN)
        assert len(d.pushed) == 1
    play(hub, story)


def test_five_minutes_critical_is_one_push(hub):
    async def story(d):
        a = await settled(d)
        a.says[SUMMARY] = critical(1)
        t = d.now
        await d.wait(5 * MIN)
        assert d.pushed == []
        await d.wait(70)
        assert len(d.pushed) == 1 and d.pushed[0] - t <= 370
        a.says[SUMMARY] = critical(3)
        await d.wait(3 * 3600)
        assert len(d.pushed) == 1
    play(hub, story)


def test_the_hubs_own_critical_alarm_is_pushed_too(hub, monkeypatch):
    from panescope.system import summary

    async def alarms(_netdata):
        return critical(1)["alarms"]
    monkeypatch.setattr(summary, "read_alarms", alarms)

    async def story(d):
        await d.wait(10 * MIN)
        assert len(d.pushed) == 1
    play(hub, story)


@pytest.mark.parametrize("says", [
    good(alarms={"state": "ok", "critical": 0, "warning": 9, "muted": 2}),           # muted on the machine itself
    good(alarms={"state": "none", "critical": None, "warning": None, "muted": None}),
    good(alarms={"state": "no-answer", "critical": 5, "warning": 0, "muted": 0}),
])
def test_what_is_no_trouble(hub, says):
    async def story(d):
        await settled(d, 60 * MIN, says=Speaker(says))
    play(hub, story)


def test_a_machine_that_needs_an_update_is_no_trouble(hub):
    async def story(d):
        await settled(d, 60 * MIN, says=Speaker(GONE))
        assert d.c.machines["box"].summary.state == "update"
    play(hub, story)


def test_a_new_push_only_after_it_was_over_for_ten_minutes(hub):
    async def story(d):
        await settled(d)
        await d.down()
        await d.wait(6 * MIN)
        for good_for, count in ((9 * MIN, 1), (9 * MIN + 50, 1), (10 * MIN + 10, 2)):
            await d.up()
            await d.wait(good_for)
            await d.down()
            await d.wait(6 * MIN)
            assert len(d.pushed) == count, good_for
    play(hub, story)


def test_offline_and_critical_are_two_troubles(hub):
    async def story(d):
        a = await settled(d)
        a.says[SUMMARY] = critical(1)
        await d.wait(7 * MIN)
        assert len(d.pushed) == 1
        await d.down()
        await d.wait(6 * MIN)
        assert len(d.pushed) == 2
        await d.up(says=a)                                 # back, the alarm still there: the same two
        await d.wait(60 * MIN)
        assert len(d.pushed) == 2
    play(hub, story)


def test_restarts_of_a_machine_are_no_trouble(hub):
    async def story(d):
        await settled(d)
        for seconds in (10, 60, 4 * MIN):                   # a restart of its service, a reboot, a slow one
            await d.down()
            await d.wait(seconds)
            await d.up()
            await d.wait(4 * MIN)
        for _ in range(4):                                  # several quick ones in a row
            await d.down()
            await d.wait(10)
            await d.up()
            await d.wait(2 * MIN)
        assert d.pushed == []
    play(hub, story)


# --- a machine that flaps or lies -----------------------------------------------------------------------

@pytest.mark.parametrize("off, on", [(60, 60), (30, 170), (10, 50), (200, 100)])
def test_flapping_hides_no_trouble_and_makes_no_flood(hub, off, on):
    async def story(d):
        await settled(d)
        t = d.now
        while d.now - t < 60 * MIN:
            await d.down()
            await d.wait(off)
            await d.up()
            await d.wait(on)
        assert len(d.pushed) == 1 and d.pushed[0] - t <= 30 * MIN
    play(hub, story)


def test_an_alarm_that_flaps_with_the_questions(hub):
    async def story(d):
        a = await settled(d)
        for i in range(20):
            a.says[SUMMARY] = critical((i + 1) % 2)
            await d.wait(MIN)
        assert len(d.pushed) == 1
    play(hub, story)


def test_lies_about_the_route_end_no_trouble(hub):
    async def story(d):
        a = await settled(d)
        for i in range(10):
            a.says[SUMMARY] = {"x": 1} if i % 2 else GONE
            await d.wait(MIN)
        assert len(d.pushed) == 1
    play(hub, story)


def test_the_worst_a_machine_can_do_is_bounded(hub):
    """It times both troubles for the most pushes; two more machines do as well."""
    async def story(d):
        names = ("aaa", "bbb", "ccc")
        for n in names:
            await d.up(n)
        await d.wait(20 * MIN)
        t = d.now
        for _ in range(12):
            for n in names:
                await d.down(n)
                await d.wait(20)
            await d.wait(6 * MIN)
            for n in names:
                await d.up(n, Speaker(critical(1)))
            await d.wait(7 * MIN)
            for n in names:
                await d.down(n)
                await d.up(n)
            await d.wait(11 * MIN)
        gaps = [b - a for a, b in zip(d.pushed, d.pushed[1:])]
        assert min(gaps) >= pushes.SPACING
        hours = (d.now - t) / 3600
        assert len(names) < len(d.pushed) <= 12 * hours
    play(hub, story, step=20)


def test_what_falls_due_together_or_soon_shares_a_push(hub):
    async def story(d):
        for n in ("aaa", "bbb", "ccc"):
            await d.up(n)
        await d.wait(20 * MIN)
        await d.down("aaa")
        await d.down("bbb")
        await d.wait(MIN)
        await d.down("ccc")
        await d.wait(5 * MIN)
        assert len(d.pushed) == 1
        await d.wait(6 * MIN)
        assert len(d.pushed) == 2 and d.pushed[1] - d.pushed[0] == pushes.SPACING     # late, not lost
        await d.wait(60 * MIN)
        assert len(d.pushed) == 2 and all(v == {"failing"} for v in d.p.sent.values()) and len(d.p.sent) == 3
    play(hub, story)


# --- the hub's own restarts, and what is stored --------------------------------------------------------------

def stored(d) -> dict:
    return json.loads((d.p.root / "pushes.json").read_text())


def test_a_restart_of_the_hub_pushes_nothing_and_repeats_nothing(hub):
    async def story(d):
        await d.up("fine")
        await settled(d)
        await d.down()
        await d.wait(6 * MIN)
        assert len(d.pushed) == 1
        assert os.stat(d.p.root / "pushes.json").st_mode & 0o777 == 0o600
        link, runs = d.links.pop("fine")
        for _ in range(3):
            d.restart()
            d.hub.state.hub.registry._online.pop("fine", None)       # every link went with the old process
            await d.wait(4 * MIN)
            await d.up("fine")
            await d.wait(20 * MIN)
            await d.down("fine")
        assert len(d.pushed) == 1
        await link.close()
        await asyncio.wait(runs, timeout=5)
    play(hub, story)


def test_nothing_is_judged_right_after_a_start(hub):
    async def story(d):
        await d.up()
        await d.down()                                      # it was off before the hub started
        await d.wait(pushes.QUIET)
        assert d.asked == 0
        await d.wait(MIN)
        assert len(d.pushed) == 1
        d.restart()
        assert d.p.sent == {}
        await d.wait(30 * MIN)
        assert len(d.pushed) == 1
        await d.up()
        await d.wait(11 * MIN)
        assert stored(d)["sent"] == {}                      # over: a restart now forgets nothing it needs
        d.restart()
        await d.down()
        await d.wait(6 * MIN)
        assert len(d.pushed) == 2
    play(hub, story)
    from panescope.member.client import MAX_PAUSE
    assert pushes.QUIET >= MAX_PAUSE + 30 >= 5 * MIN


def test_a_failed_push_is_tried_again_and_not_doubled(hub, caplog):
    async def story(d):
        await settled(d)
        await d.down()
        d.fails = True
        await d.wait(5 * MIN + 10)
        assert d.asked == 1
        await d.wait(50)
        assert d.asked == 1
        await d.wait(10)
        assert d.asked == 2
        await d.wait(3600)
        assert d.pushed == [] and 13 <= d.asked <= 15       # more slowly, down to one in SPACING seconds
        d.fails = False
        await d.wait(3 * 3600)
        assert len(d.pushed) == 1
    play(hub, story)
    assert "HTTP 500" in caplog.text


def gaps(times):
    return [b - a for a, b in zip(times, times[1:])]


async def lost(d, tries):
    """The machine goes off, and the answers to its first ``tries`` pushes get lost; ntfy is well after that."""
    d.unsure = True
    await d.down()
    while len(d.pushed) < tries:
        await d.wait(d.step)
    d.unsure = False


def test_a_short_stall_of_ntfy_loses_no_push(hub):
    async def story(d):
        await settled(d)
        await lost(d, 2)
        assert gaps(d.pushed) == [60]
        await d.wait(30 * MIN)
        assert gaps(d.pushed) == [60, 600]                  # this one arrived
        assert list(stored(d)["sent"].values()) == [["failing"]] and stored(d)["unsure"] == {}
        await d.wait(24 * 3600)
        assert len(d.pushed) == 3
    play(hub, story)


def test_a_push_whose_answer_always_gets_lost_is_sent_five_times_and_not_again(hub, caplog):
    async def story(d):
        await settled(d)
        d.unsure = True
        await d.down()
        await d.wait(3 * 24 * 3600)
        assert gaps(d.pushed) == [60, 600, 3600, 8 * 3600] == list(pushes.UNSURE)
        assert list(stored(d)["sent"].values()) == [["failing"]] and stored(d)["unsure"] == {}
        d.restart()
        await d.wait(3600)
        assert len(d.pushed) == 5
        d.unsure = False
        await d.up()
        await d.wait(11 * MIN)
        await d.down()                                      # another trouble: pushed as ever
        await d.wait(6 * MIN)
        assert len(d.pushed) == 6
    play(hub, story, step=60)
    assert "sent 5 times without an answer" in caplog.text


def test_the_count_and_the_wait_survive_restarts_of_the_hub(hub):
    async def story(d):
        await settled(d)
        d.unsure = True
        await d.down()
        for _ in range(12):                                 # each one soon after a push, or while one waits
            n = len(d.pushed)
            while len(d.pushed) == n and d.now - (d.pushed or [d.now])[-1] < 2 * 3600:
                await d.wait(d.step)
            d.restart()
        await d.wait(3 * 24 * 3600)
        assert len(d.pushed) == 5 and all(a >= b for a, b in zip(gaps(d.pushed), pushes.UNSURE))
    play(hub, story, step=60)


def test_a_wall_clock_set_back_does_not_stretch_a_wait(hub):
    async def story(d):
        await settled(d)
        await lost(d, 3)
        d.t0 += 7 * 24 * 3600                               # a week back; ``pushed`` counts from there too
        await d.wait(6 * MIN)
        assert len(d.pushed) == 4
    play(hub, story)


def test_a_file_without_the_counts_still_loads(hub):
    async def story(d):
        await settled(d)
        await d.down()
        await d.wait(6 * MIN)
        doc = stored(d)
        del doc["unsure"]
        (d.p.root / "pushes.json").write_text(json.dumps(doc))
        d.restart()
        await d.wait(60 * MIN)
        assert len(d.pushed) == 1 and not d.p.broken
    play(hub, story)


def test_a_trouble_that_waits_long_holds_back_no_other(hub):
    async def story(d):
        await d.up("other")
        await settled(d)
        await lost(d, 4)                                    # the next one for it: in 8 hours
        await d.wait(MIN)
        d.unsure = True
        t = d.now
        await d.down("other")
        await d.wait(5 * MIN + 10)
        assert len(d.pushed) == 5 and d.pushed[-1] - t <= 5 * MIN + 10
        box, other = (d.c.machines[n].id for n in ("box", "other"))
        assert {k: v["failing"][0] for k, v in d.p.unsure.items()} == {box: 4, other: 1}      # counted for its own
        d.unsure = False
        await d.wait(pushes.SPACING)
        assert len(d.pushed) == 6 and set(d.p.sent) == {box, other}                           # one that worked serves both
        await d.wait(24 * 3600)
        assert len(d.pushed) == 6
    play(hub, story)


def test_refusals_are_not_counted_as_lost_answers(hub):
    async def story(d):
        await settled(d)
        await lost(d, 1)
        d.fails = True                                      # refused now: no push was made
        await d.wait(24 * 3600)
        assert len(d.pushed) == 1 and d.asked > 200
        assert [v["failing"][0] for v in d.p.unsure.values()] == [1] and d.p.sent == {}
        d.fails = False
        await d.wait(5 * MIN)
        assert len(d.pushed) == 2 and len(d.p.sent) == 1
    play(hub, story, step=60)


def test_an_error_of_the_sender_itself_is_a_refusal(hub, caplog):
    asks: list = []

    def odd(*a):
        asks.append(1)
        raise RuntimeError("odd")

    async def story(d):
        await settled(d)
        d.p.send = odd
        await d.down()
        await d.wait(24 * 3600)
        assert len(asks) > 200 and d.p.unsure == {} and d.p.sent == {}
        d.p.send = d.send
        await d.wait(5 * MIN)
        assert len(d.pushed) == 1
    play(hub, story, step=60)
    assert "RuntimeError" in caplog.text


def test_giving_up_one_trouble_leaves_the_pauses_of_the_rest_as_they_are(hub):
    """The last push for ``box`` may have arrived, ``other``'s first one too: the pauses between tries go on as after
    any failure, whether every trouble at hand was given up or only one."""
    async def story(d):
        await d.up("other")
        await settled(d)
        d.p.unsure[d.c.machines["box"].id] = {"failing": [4, 0]}       # four before, long ago
        d.unsure = True
        await d.down()
        await d.down("other")                               # both are due at once
        await d.wait(5 * MIN + 10)
        assert len(d.pushed) == 1 and len(d.p.sent) == 1 and len(d.p.unsure) == 2
        d.unsure, d.fails = False, True
        await d.wait(20 * MIN)
        assert gaps(d.asks)[:4] == [60, 120, 240, 300]      # not from the start, and no 5 minutes for the first

    async def alone(d):
        await d.up("other")
        await settled(d)
        d.p.unsure[d.c.machines["box"].id] = {"failing": [4, 0]}
        d.unsure = True
        await d.down()
        await d.wait(4 * MIN)
        await d.down("other")
        await d.wait(70)
        assert len(d.pushed) == 1 and len(d.p.sent) == 1
        d.unsure, d.fails = False, True
        await d.wait(20 * MIN)
        assert gaps(d.asks)[1:3] == [120, 240]              # ntfy is still in trouble: the pauses grow on
    play(hub, story)
    play(hub, alone)


@pytest.mark.parametrize("good_for, more", [(5 * MIN, 4), (11 * MIN, 5)])
def test_the_count_of_lost_answers_ends_with_the_trouble(hub, good_for, more):
    async def story(d):
        await settled(d)
        await lost(d, 1)
        d.unsure = True
        await d.up()
        await d.wait(good_for)
        assert len(d.pushed) == 1
        await d.down()
        await d.wait(24 * 3600)
        assert len(d.pushed) == 1 + more
        d.p.unsure["gone"] = {"failing": [1, 1]}
        await d.wait(d.step)
        assert not any(d.p.unsure.values()) and "gone" not in d.p.unsure
    play(hub, story, step=60)


def test_a_trouble_waits_no_longer_after_a_failed_push_than_after_one_that_worked(hub):
    async def story(d):
        await d.up("other")
        await settled(d)
        d.fails = True
        await d.down()
        await d.wait(3 * 3600)

        async def next_try():
            asked = d.asked
            while d.asked == asked:
                await d.wait(10)
        await next_try()
        await d.down("other")                               # due just after the next try, which fails too
        await next_try()
        await d.up()
        d.fails = False
        t = d.now
        await d.wait(20 * MIN)
        assert len(d.pushed) == 1 and d.pushed[0] - t <= pushes.SPACING
    play(hub, story)


def test_an_alarm_is_pushed_though_its_source_dies(hub):
    async def story(d):
        a = await settled(d)
        a.says[SUMMARY] = critical(1)
        await d.wait(4 * MIN)
        a.says[SUMMARY] = critical(0, "none")
        await d.wait(3 * MIN)
        assert len(d.pushed) == 1
        await d.wait(24 * 3600)                             # the source never comes back
        assert len(d.pushed) == 1
        a.says[SUMMARY] = critical(0)
        await d.wait(12 * MIN)
        a.says[SUMMARY] = critical(0, "none")               # it was over before the source went
        await d.wait(3600)
        assert len(d.pushed) == 1 and stored(d)["sent"] == {}
    play(hub, story, step=20)


def test_a_short_alarm_of_a_machine_that_goes_off_is_no_push_of_its_own(hub):
    async def story(d):
        a = await settled(d)
        a.says[SUMMARY] = critical(1)
        while d.c.machines["box"].critical.run is None:
            await d.wait(10)
        await d.down()
        await d.wait(60 * MIN)
        assert len(d.pushed) == 1 and list(d.p.sent.values()) == [{"failing"}]
    play(hub, story)


def test_a_failed_push_for_a_trouble_that_ended_is_dropped(hub):
    async def story(d):
        await settled(d)
        await d.down()
        d.fails = True
        await d.wait(5 * MIN + 10)
        d.fails = False
        await d.up()
        await d.wait(60 * MIN)
        assert d.asked == 1 and d.pushed == []
    play(hub, story)


def test_a_hub_that_cannot_store_still_pushes_once(hub, monkeypatch, caplog):
    def full(*a):
        raise OSError(28, "No space left on device")

    async def story(d):
        await settled(d)
        with monkeypatch.context() as mp:
            mp.setattr(d.p, "_write_file", full)
            await d.down()
            await d.wait(20 * MIN)
            assert len(d.pushed) == 1 and d.p.dirty
            assert len([r for r in caplog.records if "cannot be stored" in r.message]) <= 17      # once a minute
        await d.wait(2 * MIN)
        assert not d.p.dirty and list(stored(d)["sent"].values()) == [["failing"]]
    play(hub, story)


@pytest.mark.parametrize("raw", [b"", b"[]", b"{", b'{"v": 2, "sent": {}, "mutes": {}}', b'{"v": 1, "sent": {"hub": ["x"]}, "mutes": {}}',
                                 b'{"v": 1, "sent": {}, "mutes": {"hub": {"until": "x", "at": 1}}}', b'{"v": 1, "sent": []}',
                                 b'{"v": 1, "sent": {"a": 5}, "mutes": {}}', b'{"v": 1, "sent": {}, "mutes": {"hub": null}}',
                                 *(b'{"v": 1, "sent": {}, "mutes": {}, "unsure": %s}' % x for x in (
                                     b"[]", b'{"a": 1}', b'{"a": {"x": [1, 1]}}', b'{"a": {"failing": [0, 1]}}',
                                     b'{"a": {"failing": [1]}}', b'{"a": {"failing": ["1", 1]}}',
                                     b'{"a": {"failing": [1, 1e400]}}'))])
def test_a_broken_file_silences_nothing_and_is_kept(hub, raw):
    async def story(d):
        f = d.p.root / "pushes.json"
        d.p.root.mkdir(mode=0o700, exist_ok=True)
        f.write_bytes(raw)
        await settled(d)
        assert f.read_bytes() == raw                        # nothing to say yet: left as it is
        await d.down()
        await d.wait(6 * MIN)
        assert len(d.pushed) == 1 and len(stored(d)["sent"]) == 1
        broken = d.p.root / "pushes.json.broken"
        assert broken.read_bytes() == raw
        broken.unlink()
    play(hub, story)


def test_a_machine_that_leaves_or_joins_again_leaves_nothing_behind(hub):
    async def story(d):
        await settled(d)
        await d.p.set_mute(d.c.machines["box"], {"until": None, "at": 1})
        await d.down()
        await d.wait(6 * MIN)
        assert d.pushed == [] and len(stored(d)["mutes"]) == 1
        hub.state.hub.store.remove("box")
        await d.up()                                        # the name again, another key
        await d.wait(20)
        assert stored(d) == {"v": 1, "sent": {}, "unsure": {}, "mutes": {}}
        await d.wait(10 * MIN)
        await d.down()
        await d.wait(6 * MIN)
        assert len(d.pushed) == 1
    play(hub, story)


def test_machines_cut_off_by_an_unreadable_list_are_pushed_and_their_mutes_kept(hub, monkeypatch):
    async def story(d):
        await d.up("quiet")
        await settled(d)
        await d.p.set_mute(d.c.machines["quiet"], {"until": None, "at": 1})

        def broken():
            raise OSError("odd")
        with monkeypatch.context() as mp:
            mp.setattr(hub.state.hub.store, "machines", broken)
            await d.wait(6 * MIN)
            assert d.pushed == []                           # the links are still there
            for on in list(hub.state.hub.registry._online.values()):
                await hub.state.hub.registry._cut(on.name, "the hub cannot read its machine list")
            await d.wait(6 * MIN)
            assert len(d.pushed) == 1 and len(d.p.mutes) == 1
            d.restart()                                     # a start that never read the list knows no machine
            await d.wait(MIN)
            assert len(d.p.mutes) == 1 and len(d.p.sent) == 1
    play(hub, story)


# --- mutes ----------------------------------------------------------------------------------------------

def full_login(hub):
    headers, tls = login(hub.world, "proxy")
    return {**headers, "Content-Type": "application/json"}, tls


async def post(hub, path, body, status=200, **over):
    headers, tls = full_login(hub)
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    r = await http(hub, "POST", path, {**headers, **over}, tls, parts=[raw])
    assert r.status == status, (r.status, r.body)
    return r.json()


@pytest.mark.parametrize("duration, seconds", [("1h", 3600), ("8h", 8 * 3600), ("1d", 86400), (None, None)])
def test_a_muted_machine_pushes_nothing_until_the_mute_ends(hub, duration, seconds):
    async def story(d):
        await settled(d)
        at = int(d.p.wall())
        body = {"machine": "box", **({"duration": duration} if duration else {})}
        until = None if seconds is None else at + seconds
        assert await post(hub, MUTE, body) == {"mute": {"until": until}}
        d.restart()                                         # a mute outlives a restart
        await d.down()
        await d.wait((seconds or 3 * 86400) - 2 * d.step)
        assert d.asked == 0
        row = (await get(hub, CARDS))["machines"][1]
        assert row["state"] == "offline" and row["failing_for"] > 0 and row["mute"] == {"until": until}
        if seconds is None:
            assert await post(hub, UNMUTE, {"machine": "box"}) == {"mute": None}
        await d.wait(5 * d.step)
        assert len(d.pushed) == 1                           # still off: now it is said
        assert (await get(hub, CARDS))["machines"][1]["mute"] is None
    play(hub, story, step=60 if seconds != 3600 else 10)


def test_a_mute_is_for_one_machine_and_the_hub_is_not_a_machine_with_its_name(hub, monkeypatch):
    me = config.instance_name()

    async def story(d):
        monkeypatch.setattr(d.c.me, "name", "same")
        await d.up("same")
        await d.up("other")
        await post(hub, MUTE, {"machine": "same", "self": True, "duration": "1h"})
        await post(hub, MUTE, {"machine": "other", "duration": "8h"})
        await post(hub, MUTE, {"machine": "other"})         # the second replaces the first
        ms = (await get(hub, CARDS))["machines"]
        assert [(m["self"], m["name"], m["mute"] and m["mute"]["until"] is None) for m in ms] == [
            (True, "same", False), (False, "other", True), (False, "same", None)]
        await post(hub, UNMUTE, {"machine": "same"})        # the machine: it was not muted, and the hub stays so
        assert (await get(hub, CARDS))["machines"][0]["mute"] is not None
        await post(hub, UNMUTE, {"machine": "same", "self": True})
        assert (await get(hub, CARDS))["machines"][0]["mute"] is None
        await post(hub, MUTE, {"machine": "nobody"}, 404)
        await post(hub, UNMUTE, {"machine": "nobody"}, 404)
        for path in (MUTE, UNMUTE):
            await post(hub, path, {"machine": me + "x", "self": True}, 404)
            await post(hub, path, {"machine": "other", "self": True}, 404)       # ``self`` with a machine's name
    play(hub, story)


@pytest.mark.parametrize("path, body", [
    (MUTE, b""), (MUTE, b"[]"), (MUTE, b"\xff"), (MUTE, {}), (MUTE, {"machine": 5}), (MUTE, {"machine": ["box"]}),
    (MUTE, {"machine": "box", "duration": "2h"}), (MUTE, {"machine": "box", "duration": ["1h"]}),
    (MUTE, {"machine": "box", "duration": 3600}), (MUTE, {"machine": "box", "self": 1}),
    (MUTE, {"machine": "box", "duration": None}), (MUTE, {"machine": "box", "duration": ""}),
    (MUTE, {"machine": "box", "self": False}), (UNMUTE, {"machine": "box", "self": False}), (UNMUTE, {"machine": "box", "x": 1}),
    (MUTE, {"machine": "box", "self": None}), (MUTE, {"machine": "box", "x": 1}), (MUTE, {"machine": "b" * 5000}),
    (UNMUTE, {"machine": "box", "duration": "1h"}), (UNMUTE, {}), (MUTE, b"[" * 4000),
])
def test_a_wrong_body_changes_nothing_and_is_not_echoed(hub, path, body):
    async def story(d):
        await d.up()
        got = await post(hub, path, body, 422)
        assert set(got) == {"detail"} and "box" not in got["detail"] and d.p.mutes == {}
        await post(hub, MUTE, {"machine": "\ud800"}, 404)
    play(hub, story)


def test_a_mute_that_cannot_be_stored_is_not_there(hub, monkeypatch):
    async def story(d):
        await d.up()

        def full(*a):
            raise OSError(28, "No space left on device")
        monkeypatch.setattr(d.p, "_write_file", full)
        await post(hub, MUTE, {"machine": "box"}, 503)
        assert (await get(hub, CARDS))["machines"][1]["mute"] is None
    play(hub, story)


def test_a_browser_that_leaves_ends_neither_the_change_nor_its_audit_line(hub, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")

    async def story(d):
        await d.up()
        gate, writing, real = threading.Event(), threading.Event(), d.p._write_file

        def slow(*a):
            writing.set()
            gate.wait(5)
            real(*a)
        monkeypatch.setattr(d.p, "_write_file", slow)

        async def receive():
            return {"type": "http.request", "body": b'{"machine": "box"}', "more_body": False}
        t = asyncio.ensure_future(pushes.mute(Request(
            {"type": "http", "headers": [], "app": hub, "client": None, "method": "POST", "path": MUTE,
             "state": {"scope": "full", "identity": ALICE}}, receive)))
        while not writing.is_set():
            await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        gate.set()
        while pushes._running:
            await asyncio.sleep(0.01)
        assert len(d.p.mutes) == 1 and len(stored(d)["mutes"]) == 1
    play(hub, story)
    assert "machines.mute" in caplog.text


def test_a_change_is_audited_with_the_identity(hub, caplog):
    caplog.set_level(logging.INFO, logger="panescope.audit")

    async def story(d):
        await d.up()
        await post(hub, MUTE, {"machine": "box", "duration": "1h"})
        await post(hub, UNMUTE, {"machine": "box"})
    play(hub, story)
    lines = [r.getMessage() for r in caplog.records if r.name == "panescope.audit"]
    muted, = [x for x in lines if "machines.mute" in x]
    assert muted.startswith(f"{ALICE} machines.mute ") and '"machine": "box"' in muted and '"duration": "1h"' in muted
    assert [x for x in lines if x.startswith(f'{ALICE} machines.unmute {{"machine": "box"')]


@pytest.mark.parametrize("mode", list(CONTROLS))
def test_only_a_full_login_from_the_hubs_own_page_may_mute(hubs, mode):
    app, w = hubs.apps[mode], hubs.world

    async def go():
        c = app.state.collector = Collector(app, app.state.hub)
        c.pushes = Pushes(c, "http://ntfy.test", "/none", None, send=lambda *a: None)
        me = {"machine": c.me.name, "self": True}

        async def ask(path, headers, tls):
            r = await http(app, "POST", path, {"Content-Type": "application/json", **headers}, tls,
                           parts=[json.dumps(me).encode()])
            return r.status
        ok, tls = login(w, mode)
        for path in (MUTE, UNMUTE):
            for headers, bad_tls in [creds(w, mode, x) for x in CRED_CASES[mode]] + scoped_creds(w, mode, "decisions"):
                assert await ask(path, {**headers, "Origin": ORIGIN, "Accept": "application/json"}, bad_tls) in (401, 403)
            for over in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}):
                assert await ask(path, {**ok, **over}, tls) == 403, over
            assert await ask(path, {k: v for k, v in ok.items() if k != "Origin"}, tls) == 403
            assert await ask(path, {**ok, "Content-Type": "text/plain"}, tls) == 415
            asked = Speaker()
            async with Linked(app, on_open=asked):
                assert await ask(f"/m/box{path}", ok, tls) == 403 and asked.headers == []      # never a machine's
            assert c.pushes.mutes == {}
        assert await ask(MUTE, ok, tls) == 200 and c.pushes.mutes
        assert await ask(UNMUTE, ok, tls) == 200 and not c.pushes.mutes
    run(go())


@pytest.mark.parametrize("state", [{}, {"scope": "decisions", "identity": "cert:x"}, {"scope": "none"}, {"scope": "full"},
                                   {"scope": "full", "identity": COLLECTOR}, {"scope": "full", "identity": "panescope:x"}])
def test_the_routes_refuse_behind_the_gate_too(state):
    for route in (pushes.mute, pushes.unmute):
        assert run(route(Request({"type": "http", "headers": [], "state": state}))).status_code == 403


# --- off by default --------------------------------------------------------------------------------------

def test_without_the_settings_nothing_is_sent_and_no_row_has_the_key(hub):
    async def story(d):
        d.c.pushes = None
        await d.up()
        assert all("mute" not in m for m in (await get(hub, CARDS))["machines"])
        for path in (MUTE, UNMUTE):
            await post(hub, path, {"machine": "box"}, 404)
        assert not (d.p.root / "pushes.json").exists()
    play(hub, story)


@pytest.fixture
def toml(tmp_path, monkeypatch):
    def write(text):
        f = tmp_path / "panescope.toml"
        f.write_text(f'[paths]\nstate_dir = "{tmp_path / "state"}"\n' + text)
        monkeypatch.setenv("PANESCOPE_CONFIG", str(f))
        config.reload()
        return f
    yield write
    monkeypatch.undo()
    config.reload()


def topic(tmp_path, text=TOPIC + "\n", mode=0o600):
    f = tmp_path / "topic"
    f.write_text(text)
    f.chmod(mode)
    return f


def test_the_settings(toml, tmp_path, caplog):
    hub_on = "[hub]\nenabled = true\n"
    settings = Settings(SECRET, ORIGIN)
    toml(hub_on)
    assert create_app(settings).state.collector.pushes is None
    toml(hub_on + '[notify]\nntfy_server = "https://ntfy.example.org"\n')            # the server alone turns nothing on
    assert create_app(settings).state.collector.pushes is None
    toml(hub_on + f'[notify]\nntfy_topic_file = "{topic(tmp_path)}"\n')
    p = create_app(settings).state.collector.pushes
    assert (p.server, p.link) == ("https://ntfy.sh", f"{ORIGIN}/machines") and "no push can be sent" not in caplog.text
    toml(hub_on + f'[notify]\nntfy_topic_file = "{tmp_path / "none"}"\n')
    assert create_app(settings).state.collector.pushes is not None and "no push can be sent" in caplog.text
    toml(f'[notify]\nntfy_topic_file = "{tmp_path / "none"}"\n')                      # no hub: they do nothing
    assert not hasattr(create_app(settings).state, "collector")


@pytest.mark.parametrize("line, ok", [
    ('ntfy_server = "https://ntfy.example.org:8443/"', True), ('ntfy_server = "http://192.0.2.7"', True),
    ('ntfy_server = "http://[::1]:80"', True), ('ntfy_server = ""', False), ('ntfy_server = "ntfy.sh"', False),
    ('ntfy_server = "https://ntfy.sh/topic"', False), ('ntfy_server = "https://a:b@ntfy.sh"', False),
    ('ntfy_server = "https://ntfy.sh?x"', False), ('ntfy_server = "https://ntfy.sh:99999"', False),
    ('ntfy_server = "https://a\\nb"', False), ('ntfy_server = 5', False), ('ntfy_topic_file = ""', False), ('x = 1', False),
])
def test_a_bad_setting_refuses_to_start(toml, line, ok):
    toml(f"[notify]\n{line}\n")
    if ok:
        config.validate_all()
        return
    with pytest.raises(ConfigError, match="notify"):
        config.validate_all()


# --- what leaves, and what never does -----------------------------------------------------------------------

class Ntfy:
    """A server on loopback that keeps what it is sent, raw, and answers ``reply``: bytes, None (nothing: it
    holds the connection), or "drip" (a byte now and then)."""

    def __init__(self, reply=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}", tls=None):
        self.reply, self.tls, self.got = reply, tls, []
        self.s = socket.create_server(("127.0.0.1", 0))
        self.url = f"http{'s' if tls else ''}://127.0.0.1:{self.s.getsockname()[1]}"
        self.held: list = []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self.one, args=(c,), daemon=True).start()

    def one(self, c):
        try:
            if self.tls:
                c = self.tls.wrap_socket(c, server_side=True)
            raw = b""
            while b"\r\n\r\n" not in raw or len(raw.split(b"\r\n\r\n", 1)[1]) < len(ntfy.TEXT):
                part = c.recv(4096)
                if not part:
                    return
                raw += part
            self.got.append(raw)
            if self.reply == "drip":
                for _ in range(200):
                    c.sendall(b"H")
                    time.sleep(0.05)
            elif self.reply is None:
                self.held.append(c)
                return
            else:
                c.sendall(self.reply)
            c.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.s.close()
        for c in self.held:
            c.close()


def test_only_the_fixed_text_and_the_link_leave(tmp_path):
    with Ntfy() as n:
        ntfy.send(n.url, str(topic(tmp_path)), "https://hub.test/machines")
        ntfy.send(n.url, str(topic(tmp_path)), None)
    head, body = n.got[0].split(b"\r\n\r\n")
    lines = head.decode().split("\r\n")
    assert lines[0] == f"POST /{TOPIC} HTTP/1.1" and body == b"A machine needs a look"
    assert dict(x.split(": ", 1) for x in lines[1:]) == {
        "Host": n.url[7:], "Accept-Encoding": "identity", "Content-Length": str(len(body)), "Connection": "close",
        "Content-Type": "text/plain; charset=utf-8", "User-Agent": "panescope", "Click": "https://hub.test/machines"}
    assert b"Click" not in n.got[1]


@pytest.mark.parametrize("reply, why", [
    (b"HTTP/1.1 500 " + TOPIC.encode() + b"\r\n\r\n", "HTTP 500"), (b"HTTP/1.1 429 x\r\n\r\n", "HTTP 429"),
    (b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/\r\n\r\n", "HTTP 302"), (b"", "the server gave no HTTP answer"),
    (TOPIC.encode() * 60, "the server gave no HTTP answer"), (None, "TimeoutError"), ("drip", "TimeoutError"),
    (b"HTTP/1.1 502 x\r\n\r\n", "HTTP 502"), (b"HTTP/1.1 504 x\r\n\r\n", "HTTP 504"),
])
def test_a_push_the_server_does_not_take(tmp_path, monkeypatch, reply, why):
    monkeypatch.setattr(ntfy, "DEADLINE", 0.5)
    with Ntfy(reply) as n:
        t0 = time.monotonic()
        with pytest.raises(ntfy.NotSent) as e:
            ntfy.send(n.url, str(topic(tmp_path)), None)
        assert str(e.value) == why and time.monotonic() - t0 < 2 and len(n.got) == 1
        assert e.value.unsure is (why not in ("HTTP 429", "HTTP 302", "HTTP 502"))        # else the phone may have it


def test_the_next_address_is_tried_only_while_none_took_the_request(tmp_path, monkeypatch):
    """One address refuses; another connects and never shakes hands (as one of a real server's did)."""
    with Ntfy() as n, socket.create_server(("127.0.0.2", 0)) as mute:
        port = int(n.url.rsplit(":", 1)[1])
        tried = []
        real = socket.create_connection

        def dial(addr, *a, **kw):
            tried.append(addr[0])
            return real(("127.0.0.1", port) if addr[0] == "10.0.0.3" else addr, *a, **kw)
        monkeypatch.setattr(ntfy.socket, "create_connection", dial)
        monkeypatch.setattr(ntfy, "_addresses", lambda h, p: [("127.0.0.3", 1), ("10.0.0.3", port), ("127.0.0.4", 1)])
        ntfy.send(n.url, str(topic(tmp_path)), None)
        assert tried == ["127.0.0.3", "10.0.0.3"] and len(n.got) == 1
        ntfy.send(n.url, str(topic(tmp_path)), None, turn=4)
        assert tried[2:] == ["10.0.0.3"]                                  # another try starts at the next one
        n.reply = b"HTTP/1.1 500 x\r\n\r\n"
        with pytest.raises(ntfy.NotSent):
            ntfy.send(n.url, str(topic(tmp_path)), None, turn=1)
        assert tried[3:] == ["10.0.0.3"] and len(n.got) == 3              # it had the request: nobody else gets it
        monkeypatch.setattr(ntfy, "EACH", 0.2)
        monkeypatch.setattr(ntfy, "_addresses", lambda h, p: [mute.getsockname()])
        with pytest.raises(ntfy.NotSent, match="TimeoutError"):
            ntfy.send(f"https://127.0.0.2:{mute.getsockname()[1]}", str(topic(tmp_path)), None)


def test_a_push_that_never_left_is_surely_not_there(tmp_path, monkeypatch):
    monkeypatch.setattr(ntfy, "_addresses", lambda h, p: [("127.0.0.3", 1)])
    with pytest.raises(ntfy.NotSent, match="ConnectionRefusedError") as e:
        ntfy.send("http://ntfy.test", str(topic(tmp_path)), None)
    assert e.value.unsure is False


def test_the_servers_certificate_is_checked(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PANESCOPE_CONFIG", str(tmp_path / "p.toml"))
    cert.init(out=io.StringIO())
    cert.server(["127.0.0.1"], out=io.StringIO())
    ca = config.ca_dir()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(ca / cert.SERVER_DIR / "cert.pem", ca / cert.SERVER_DIR / "key.pem")
    with Ntfy(tls=ctx) as n:
        with pytest.raises(ntfy.NotSent, match="SSLCertVerificationError"):
            ntfy.send(n.url, str(topic(tmp_path)), None)
        assert n.got == []
        monkeypatch.setenv("SSL_CERT_FILE", str(ca / "ca.crt"))
        ntfy.send(n.url, str(topic(tmp_path)), None)
        assert len(n.got) == 1


def test_the_topic_file(tmp_path):
    assert ntfy.read_topic(str(topic(tmp_path))) == TOPIC
    assert ntfy.read_topic(str(topic(tmp_path, mode=0o400) if os.getuid() == 0 else tmp_path / "topic")) == TOPIC
    f = tmp_path / "topic"
    (tmp_path / "link").symlink_to(f)
    os.mkfifo(tmp_path / "fifo", 0o600)
    for path in (tmp_path / "none", tmp_path / "link", tmp_path / "fifo", tmp_path):
        with pytest.raises(ntfy.NotSent):
            ntfy.read_topic(str(path))
    for mode in (0o640, 0o604, 0o620):
        f.chmod(mode)
        with pytest.raises(ntfy.NotSent, match="0600"):
            ntfy.read_topic(str(f))
    for text in ("", "a b", "a/b", "a\nb", "é", "x" * 65, "x" * 5000):
        f.chmod(0o600)
        f.write_text(text)
        with pytest.raises(ntfy.NotSent) as e:
            ntfy.read_topic(str(f))
        assert not text or text not in str(e.value)


def test_the_topic_file_of_another_user_is_refused(tmp_path, monkeypatch):
    f, me = str(topic(tmp_path)), os.getuid()
    monkeypatch.setattr(ntfy.os, "getuid", lambda: me + 1)
    with pytest.raises(ntfy.NotSent, match="of this user"):
        ntfy.read_topic(f)


def test_the_topic_is_nowhere_but_in_the_request(hub, tmp_path, caplog, monkeypatch):
    """The real rounds and the real sender, through a failure and a success: not in a log, an answer or a file."""
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(collector, "TICK", 0.01)
    clock = Clock()

    async def go(n):
        d = Desk(hub)
        d.c.clock = clock
        d.p.server, d.p.topic_file, d.p.send = n.url, str(topic(tmp_path)), ntfy.send
        await d.up()
        t = asyncio.ensure_future(d.c.run())
        try:
            await asyncio.sleep(0.2)
            await d.down()
            answers = [await get(hub, CARDS)]
            clock.t += 20
            await asyncio.sleep(0.2)
            for _ in range(2):
                clock.t += 1000
                for _ in range(200):
                    if len(n.got) and d.p.task.done():
                        break
                    await asyncio.sleep(0.01)
                n.reply = b"HTTP/1.1 200 OK\r\n\r\n"
                await asyncio.sleep(0.2)
            answers += [await get(hub, CARDS), await post(hub, MUTE, {"machine": "box"}), await get(hub, "/api/instance")]
            assert len(n.got) == 2 and list(d.p.sent.values()) == [{"failing"}]
            assert TOPIC not in json.dumps(answers) + json.dumps(stored(d))
        finally:
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
            await d.p.stop()
            await d.close()
    with Ntfy(b"HTTP/1.1 403 " + TOPIC.encode() + b"\r\n\r\n") as n:
        run(go(n))
    assert "HTTP 403" in caplog.text and "a push was sent for box (failing)" in caplog.text and TOPIC not in caplog.text


# --- the hub stops ----------------------------------------------------------------------------------------

def test_a_push_on_its_way_when_the_hub_stops_is_stored(hub):
    async def go():
        d = Desk(hub)
        gate = threading.Event()
        d.p.send = lambda *a: gate.wait(5)
        await d.up()
        await d.wait(20)
        d.p.task = asyncio.ensure_future(d.p._push([(d.c.machines["box"], "failing")]))
        await asyncio.sleep(0.05)
        asyncio.get_running_loop().call_later(0.1, gate.set)
        await d.p.stop()
        assert list(stored(d)["sent"].values()) == [["failing"]]
        await d.close()
    run(go())


def test_what_is_not_stored_yet_is_stored_when_the_hub_stops(hub):
    async def go():
        d = Desk(hub)
        await d.up()
        await d.wait(20)
        d.p.sent[d.c.machines["box"].id] = {"failing"}
        d.p.dirty = True
        await d.p.stop()
        assert list(stored(d)["sent"].values()) == [["failing"]] and not d.p.dirty
        await d.close()
    run(go())


def test_a_push_that_never_answers_does_not_hold_the_stop(hub, monkeypatch):
    monkeypatch.setattr(pushes, "STOP_WAIT", 0.1)

    async def go():
        d = Desk(hub)
        gate = threading.Event()
        d.p.send = lambda *a: gate.wait(5)
        d.p.task = asyncio.ensure_future(d.p._push([]))
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        await d.p.stop()
        assert time.monotonic() - t0 < 1
        gate.set()
    run(go())


def test_last_seen_is_stored_when_the_hub_stops(tmp_path, monkeypatch):
    now = [1000]
    store = HubStore(tmp_path / "hub", now=lambda: now[0])
    m = store.join(store.invite("box"), hs.public_raw(hs.generate()), __version__)
    reg = Registry(store, __version__)
    ran = []

    async def forever(self):
        try:
            await asyncio.Event().wait()
        finally:
            ran.append("rounds ended")
    monkeypatch.setattr(Collector, "run", forever)

    async def stop(self):
        ran.append("pushes stopped")
    monkeypatch.setattr(Pushes, "stop", stop)

    async def go():
        the_hub = SimpleNamespace(store=store, registry=reg)
        app = SimpleNamespace(state=SimpleNamespace(hub=the_hub))
        c = app.state.collector = Collector(app, the_hub)
        c.pushes = Pushes(c, "http://ntfy.test", "/none", None)
        async with server._lifespan(app):
            await reg.attach(m, __version__, Link(memory_pair()[0], odd=True))
            await asyncio.sleep(0.01)
            assert store.get("box").last_seen == 1000
            now[0] = 9000
        assert store.get("box").last_seen == 9000 and reg.get("box") is None
    run(go())
    assert ran == ["rounds ended", "pushes stopped"]
