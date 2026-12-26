"""The hub's own questions to its machines (``hub/collector.py``, ``hub/answers.py``): the summaries and the open
decisions of all of them. A member that lies, hangs, refuses, is off, is of another version or does not have the
routes yet; the fixed identity the questions carry; who reaches the two routes; the rounds. The hub is the real
app, its links are memory pairs, and the members speak raw bytes or are the real app."""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import time
from dataclasses import replace

import pytest
from fastapi import HTTPException, Request

from panescope import __version__, config
from panescope.decisions import schema, store
from panescope.hub import answers, collector
from panescope.hub import handshake as hs
from panescope.hub.collector import Collector
from panescope.hub.passthrough import BadAnswer
from panescope.member import groups
from panescope.security import COLLECTOR, COLLECTOR_PATHS, enter_from_link, reserved_identity
from panescope.system import summary as system_summary
from tests.conftest import ORIGIN, SECRET
from tests.test_decisions_api import decision
from tests.test_google_login import ALICE
from tests.test_hub_passthrough import Linked, Probe, gated, head, http, hubs, liar, login, run  # noqa: F401
from tests.test_member_serve import World as Member
from tests.test_member_serve import http as member_http
from tests.test_route_security import CONTROLS, CRED_CASES, creds, scoped_creds, world  # noqa: F401

SUMMARY, OPEN = "/api/system/summary", "/api/decisions/open"
CARDS, LIST = "/api/machines/summary", "/api/machines/decisions"
ID, ID2, ID3 = "20261111-120000-abcdef", "20261111-130000-012345", "20261112-000000-00000a"
EVIL = "<script>alert(1)</script>"


def good(**over) -> dict:
    d = {"ts": 1_790_000_000, "cpu": {"percent": 12.5, "cores": 8, "load": [0.1, 1, 2.5]},
         "memory": {"total": 1000, "used": 400, "available": 600},
         "gpus": [{"index": 0, "name": "Demo GPU", "util": 5, "mem_used": 10, "mem_total": 100, "temp": 40}],
         "disks": {"count": 2, "fullest": [{"mount": "/", "total": 10, "used": 9, "free": 1, "updated": 5}],
                   "silent": ["/mnt/x"]},
         "alarms": {"state": "ok", "critical": 0, "warning": 1, "muted": 0}, "refuses": [], "sessions": 3}
    return {**d, **over}


def entry(did=ID, kind="decision", **over) -> dict:
    d = {"id": did, "kind": kind, "created": "2026-11-11T12:00:00+00:00", "asked_by": {"phase": "p", "step": "1"},
         "status": "open", "folder": "/home/demo", "machine": None}
    d |= ({"chosen": "this", "why": "so", "sha256": "a" * 64, "expires": "2026-11-26T12:00:00+00:00", "objection": None}
          if kind == "flag" else {"question": "Which?", "answer": None})
    return {**d, **over}


def opened(*entries, more=0, refuses=()) -> dict:
    return {"entries": list(entries), "more": more, "refuses": list(refuses)}


class Speaker:
    """A member that answers the hub's questions from ``says`` ({path: a JSON value, raw bytes, or None: it
    hangs}) and keeps every OPEN header; ``most`` is how many questions were open at once."""

    def __init__(self, summary=None, decisions=None, **over):
        self.says = {SUMMARY: good() if summary is None else summary, OPEN: opened() if decisions is None else decisions}
        self.says.update(over)
        self.headers: list[dict] = []
        self.now = self.most = 0

    def count(self, path):
        return sum(h["path"] == path for h in self.headers)

    async def __call__(self, s):
        self.headers.append(s.header)
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            async for _ in s:
                pass
            said = self.says[s.header["path"]]
            if said is None or said == "hang":
                await s.wait_reset()
                return
            await s.send(said if isinstance(said, bytes) else head() + json.dumps(said).encode())
            await s.end()
            await asyncio.sleep(0)
        finally:
            self.now -= 1


HANG = "hang"


@pytest.fixture(autouse=True)
def _no_real_drives(monkeypatch):
    """The hub's own summary and the real member's: nothing asks this machine's drives, Netdata or GPUs."""
    async def none(_netdata):
        return system_summary._no_alarms("none")
    monkeypatch.setattr(system_summary, "read_disks", lambda st: good()["disks"])
    monkeypatch.setattr(system_summary, "read_alarms", none)
    monkeypatch.setattr(system_summary, "GpuReader", lambda: lambda: [])


@pytest.fixture
def hub(hubs, tmp_path, monkeypatch):
    """The proxy-mode hub with a fresh collector, no machine, and a state folder of the test's own."""
    monkeypatch.setattr(schema, "decisions_dir", lambda: tmp_path / "hub-decisions")
    app = hubs.apps["proxy"]
    for m in app.state.hub.store.machines():
        app.state.hub.store.remove(m.name)
    app.state.collector = Collector(app, app.state.hub)
    app.world = hubs.world
    return app


async def get(app, path, status=200):
    r = await http(app, "GET", path, *login(app.world, "proxy"))
    assert r.status == status, (r.status, r.body)
    return r.json()


async def rows(app, path=CARDS) -> dict:
    return {m["name"]: m for m in (await get(app, path))["machines"]}


# --- the checks ----------------------------------------------------------------------------------------

def test_a_good_summary_comes_through_as_it_is():
    assert answers.summary(good()) == good()
    bare = good(cpu=None, memory=None, gpus=None, disks=None, sessions=None,
                alarms={"state": "none", "critical": None, "warning": None, "muted": None})
    assert answers.summary(bare) == bare
    mount = {"mount": "/mnt/net", "total": 2**63, "used": 0, "free": 2**63, "updated": 5}     # what some network mounts say
    big = good(disks={"count": 1, "fullest": [mount], "silent": []})
    assert answers.summary(big) == big


def test_unknown_fields_are_dropped_everywhere():
    d = good(html=EVIL)
    d["cpu"]["x"] = d["gpus"][0]["x"] = d["disks"]["fullest"][0]["x"] = d["alarms"]["x"] = d["memory"]["x"] = EVIL
    d["refuses"] = ["code", "newer-group"]
    assert answers.summary(d) == good(refuses=["code"])
    got = answers.decisions({**opened(entry(x=EVIL, answer={"identity": EVIL})), "x": 1})
    assert EVIL not in json.dumps(got) and set(got) == {"entries", "more", "refuses"}


@pytest.mark.parametrize("over", [
    {"ts": "1"}, {"ts": -1}, {"ts": True}, {"ts": 1.5}, {"ts": 2**60}, {"cpu": 5}, {"cpu": {}},
    {"cpu": {"percent": 101, "cores": 1, "load": [0, 0, 0]}}, {"cpu": {"percent": "5", "cores": 1, "load": [0, 0, 0]}},
    {"cpu": {"percent": 5, "cores": 0, "load": [0, 0, 0]}}, {"cpu": {"percent": 5, "cores": 1, "load": [0, 0]}},
    {"cpu": {"percent": 5, "cores": 1, "load": [0, 0, -1]}}, {"cpu": {"percent": 5, "cores": 1, "load": "000"}},
    {"memory": {"total": 10, "used": 11, "available": 0}}, {"memory": {"total": 2**70, "used": 0, "available": 0}},
    {"memory": {"total": 10, "used": 1}}, {"memory": []}, {"gpus": {}}, {"gpus": [1]},
    {"gpus": [{**good()["gpus"][0], "name": EVIL * 50}]}, {"gpus": [{**good()["gpus"][0], "temp": 1e9}]},
    {"gpus": [{**good()["gpus"][0], "name": None}]}, {"gpus": [{**good()["gpus"][0], "index": i} for i in range(65)]}, {"gpus": good()["gpus"] * 2},
    {"disks": {"count": 2, "fullest": good()["disks"]["fullest"] * 2, "silent": []}},
    {"disks": {"count": 1, "fullest": [
        {**good()["disks"]["fullest"][0], "mount": f"/{i}"} for i in range(17)], "silent": []}},
    {"disks": {"count": 1, "fullest": [], "silent": [{}]}}, {"disks": {"count": 1, "fullest": []}},
    {"alarms": None}, {"alarms": {"state": EVIL}}, {"alarms": {"state": ["ok"]}},
    {"alarms": {"state": "ok", "critical": None, "warning": 0, "muted": 0}},
    {"alarms": {"state": "ok", "critical": -1, "warning": 0, "muted": 0}},
    {"refuses": "sessions"}, {"refuses": [1]}, {"refuses": ["x"] * 33}, {"sessions": "3"}, {"sessions": [EVIL]},
])
def test_a_wrong_field_refuses_the_summary(over):
    with pytest.raises(BadAnswer) as e:
        answers.summary(good(**over))
    assert "script" not in str(e.value)


@pytest.mark.parametrize("key", list(good()))
def test_a_missing_field_refuses_the_summary(key):
    d = good()
    del d[key]
    with pytest.raises(BadAnswer):
        answers.summary(d)


def test_a_refused_count_is_not_passed_on_even_when_it_is_sent():
    got = answers.summary(good(refuses=["sessions"], sessions=7))
    assert "sessions" not in got and got["refuses"] == ["sessions"]


def test_counts_of_alarms_nobody_reads_are_not_numbers():
    got = answers.summary(good(alarms={"state": "no-answer", "critical": 0, "warning": 0, "muted": 0}))
    assert got["alarms"] == {"state": "no-answer", "critical": None, "warning": None, "muted": None}


def test_text_stays_text_and_can_always_be_sent():
    d = good()
    d["gpus"][0]["name"], d["disks"]["silent"] = EVIL + "\u202e\ud800\n", ["/m"] * 100
    got = answers.summary(d)
    assert got["gpus"][0]["name"] == EVIL + "\ufffd" * 3 and len(got["disks"]["silent"]) == answers.MAX_SILENT
    json.dumps(got, ensure_ascii=False).encode()


@pytest.mark.parametrize("body", [b"", b"[]", b"x", b"\xff", b'{"ts": NaN}', b'{"ts": Infinity}', b"[" * 100_000,
                                  b'{"ts": ' + b"9" * 5000 + b"}"])
def test_what_is_not_a_json_object(body):
    with pytest.raises(BadAnswer):
        answers.parse(body)


def test_a_number_too_large_for_a_float_is_refused():
    raw = json.dumps(good()).replace("12.5", "1e999").encode()
    with pytest.raises(BadAnswer):
        answers.summary(answers.parse(raw))


@pytest.mark.parametrize("bad", [
    entry("../../etc"), entry(status="answered"), entry(kind="other"), entry(question=None), entry(question="x" * 501),
    entry(question="a\u202eb"), entry(question="\ud800"), entry(created="yesterday"), entry(created=5),
    entry(folder="relative"), entry(folder="/a/../b"), entry(machine="Not A Name"), entry(machine=["a"]),
    entry(asked_by="x"), entry(asked_by={"phase": 1, "step": "1"}), entry(kind="flag", sha256="x"),
    entry(kind="flag", sha256=None), entry(kind="flag", expires=None), entry(kind="flag", why="x" * 2001), 5, None,
])
def test_a_wrong_entry_refuses_the_list(bad):
    with pytest.raises(BadAnswer):
        answers.decisions(opened(entry(ID2), bad))


def test_an_id_twice_or_too_many_entries_refuse_the_list():
    with pytest.raises(BadAnswer, match="twice"):
        answers.decisions(opened(entry(), entry(question="another")))
    many = [entry(f"20261111-120000-{i:06x}") for i in range(answers.MAX_ENTRIES + 1)]
    assert len(answers.decisions(opened(*many[:-1]))["entries"]) == answers.MAX_ENTRIES == store.OPEN_MAX
    with pytest.raises(BadAnswer):
        answers.decisions(opened(*many))


# --- the cards ----------------------------------------------------------------------------------------

def test_every_machine_has_a_card_the_hub_first(hub):
    a, b = Speaker(good(sessions=1)), Speaker(good(refuses=["sessions", "system-actions"], sessions=9))

    async def go():
        async with Linked(hub, on_open=b, name="bbb"), Linked(hub, on_open=a, name="aaa"):
            r = await http(hub, "GET", CARDS, *login(hub.world, "proxy"))
            assert dict(r.headers)[b"cache-control"] == b"no-store" and dict(r.headers)[b"x-content-type-options"] == b"nosniff"
            ms = r.json()["machines"]
            assert [(m["name"], m["self"], m["base"], m["state"]) for m in ms] == [
                (config.instance_name(), True, "", "ok"), ("aaa", False, "/m/aaa", "ok"), ("bbb", False, "/m/bbb", "ok")]
            assert ms[0]["summary"]["memory"]["total"] > 0 and ms[0]["summary"]["refuses"] == []
            assert ms[1]["summary"] == good(sessions=1) and ms[1]["age"] == 0 and ms[1]["failing_for"] is None
            assert ms[2]["summary"]["refuses"] == ["sessions", "system-actions"] and "sessions" not in ms[2]["summary"]
    run(go())


def test_the_real_member_app_answers_and_what_it_refuses_is_on_its_card(hub, hubs):
    async def go():
        async with Linked(hub, hubs.plain, name="open"), Linked(hub, hubs.plain, name="shut", refuse=["sessions"]):
            g = await rows(hub)
            assert g["open"]["state"] == g["shut"]["state"] == "ok" and g["open"]["summary"]["memory"]["total"] > 0
            assert "sessions" in g["open"]["summary"] and g["open"]["summary"]["refuses"] == []
            assert "sessions" not in g["shut"]["summary"] and g["shut"]["summary"]["refuses"] == ["sessions"]
    run(go())


def test_a_question_carries_the_fixed_identity_and_nothing_of_the_person(hub):
    a = Speaker()

    async def go():
        async with Linked(hub, on_open=a):
            await get(hub, CARDS)
            await get(hub, LIST)
    run(go())
    assert a.headers == [{"kind": "http", "method": "GET", "path": p, "query": "", "headers": [], "identity": COLLECTOR}
                         for p in (SUMMARY, OPEN)]


@pytest.mark.parametrize("path", [CARDS, LIST])
def test_a_hung_machine_delays_no_other_and_gets_one_question_at_a_time(hub, monkeypatch, path):
    fast, hung = Speaker(decisions=opened(entry())), Speaker(HANG, HANG)
    monkeypatch.setattr(collector, "LOOK_WAIT", 0.4)

    async def go():
        async with Linked(hub, on_open=fast, name="fast"), Linked(hub, on_open=hung, name="hung"):
            c = hub.state.collector
            await c.sync()
            for m in c.machines.values():
                m.summary.q = replace(m.summary.q, deadline=0.8)
                m.decisions.q = replace(m.decisions.q, deadline=0.8)
            t0 = time.monotonic()
            got = await asyncio.gather(*[rows(hub, path) for _ in range(5)])
            assert time.monotonic() - t0 < 0.75
            for g in got:
                assert g["fast"]["state"] == "ok" and g["hung"]["state"] == "asking"
            assert len(hung.headers) == 1
            await asyncio.sleep(0.6)
            for slot in (c.machines["hung"].summary, c.machines["hung"].decisions):
                slot.asked = None                                       # due again
            t0 = time.monotonic()
            g = await rows(hub, path)
            assert g["hung"]["state"] == "no-answer" and time.monotonic() - t0 < 0.3     # it failed: not waited for
            await asyncio.gather(rows(hub, CARDS), rows(hub, LIST))
            assert hung.most == 1 and fast.most == 1
    run(go())


def test_the_real_deadlines_leave_room_for_a_part_that_hangs():
    assert collector.SUMMARY.deadline >= system_summary.PART_WAIT + 1.5 and collector.SUMMARY.keep > collector.SLOW


def lie(body, **kw):
    return head(**kw) + (body if isinstance(body, bytes) else json.dumps(body).encode())


@pytest.mark.parametrize("raw", [
    lie(good(ts=EVIL)), lie(EVIL.encode()), lie(b"{" + b" " * 70_000 + b"}"), lie(good(), status=500),
    lie(good(), status=302, headers=[("content-type", "application/json"), ("location", "/x")]),
    lie(good(), headers=[("content-type", "text/html")]), b"\x00\x00\x00\x02{}", b"",
    lie({"detail": EVIL}, status=403),
])
def test_a_lying_machine_has_no_card_and_the_others_do(hub, raw):
    async def go():
        async with Linked(hub, on_open=liar(raw) if raw else liar(), name="liar"), Linked(hub, on_open=Speaker(), name="ok"):
            r = await http(hub, "GET", CARDS, *login(hub.world, "proxy"))
            g = {m["name"]: m for m in r.json()["machines"]}
            assert g["liar"]["state"] == "bad-answer" and g["liar"]["summary"] is None and g["liar"]["age"] is None
            assert g["liar"]["failing_for"] == 0 and g["ok"]["state"] == "ok" and b"script" not in r.body
    run(go())


def test_an_endless_answer_is_cut_at_the_cap(hub):
    sent = []

    async def endless(s):
        async for _ in s:
            pass
        await s.send(head())
        while True:
            await s.send(b" " * 1000)
            sent.append(1000)

    async def go():
        async with Linked(hub, on_open=endless):
            assert (await rows(hub))["box"]["state"] == "bad-answer"
        assert sum(sent) < collector.SUMMARY.cap + 300 * 1024          # the cap and one window
    run(go())


def test_a_good_answer_past_the_cap_is_refused(hub):
    raw = json.dumps(good()).encode()

    async def go():
        for size, state in ((collector.SUMMARY.cap, "ok"), (collector.SUMMARY.cap + 1, "bad-answer")):
            async with Linked(hub, on_open=liar(lie(raw + b" " * (size - len(raw))))):
                assert (await rows(hub))["box"]["state"] == state
    run(go())


def test_an_offline_machine_shows_when_it_was_seen_and_no_numbers(hub):
    async def go():
        async with Linked(hub, on_open=Speaker(decisions=opened(entry()))):
            assert (await rows(hub))["box"]["summary"] and (await get(hub, LIST))["entries"]
        m = (await rows(hub))["box"]
        assert m["state"] == "offline" and m["summary"] is None and m["age"] is None
        assert abs(m["last_seen"] - time.time()) < 60 and m["failing_for"] == 0
        d = await get(hub, LIST)
        assert d["entries"] == [] and d["machines"][1]["state"] == "offline" and d["machines"][1]["answerable"] is None
        async with Linked(hub, on_open=Speaker(HANG)):                    # back, but not a word yet
            hub.state.collector.machines.clear()
            c = asyncio.ensure_future(rows(hub))
            assert (await c)["box"]["summary"] is None
        hub.state.hub.store.remove("box")
        assert "box" not in await rows(hub)
    run(go())


def test_an_answer_does_not_outlive_its_link_or_its_key(hub):
    async def go():
        async with Linked(hub, on_open=Speaker(good(sessions=1))):
            assert (await rows(hub))["box"]["summary"]["sessions"] == 1
        async with Linked(hub, on_open=Speaker(good(sessions=2))):       # joined again with a new key
            assert (await rows(hub))["box"]["summary"]["sessions"] == 2
            store_ = hub.state.hub.store
            store_.remove("box")
            store_.join(store_.invite("box"), hs.public_raw(hs.generate()), __version__)
            assert (await rows(hub))["box"]["state"] == "offline"         # the old key's link is not this machine
    run(go())


def test_a_machine_of_another_minor_version_is_not_asked(hub):
    a = Speaker()

    async def go():
        async with Linked(hub, on_open=a, version="0.0.1"):
            m = (await rows(hub))["box"]
            assert (m["state"], m["version"], m["hub_version"]) == ("update-needed", "0.0.1", __version__)
            assert m["failing_for"] is None and (await rows(hub, LIST))["box"]["state"] == "update-needed"
    run(go())
    assert a.headers == []


def test_a_machine_of_the_same_minor_version_without_the_routes(hub, hubs, monkeypatch):
    """The real member app, its table and routes as before these two existed: it can be opened, so it is not
    in trouble; it needs an update for details."""
    old = [e for e in groups._TABLE if e[3] not in (f"GET {SUMMARY}", f"GET {OPEN}")]
    monkeypatch.setattr(groups, "_TABLE", old)

    def as_an_id():                                  # there, "open" is the id of no decision
        raise HTTPException(404, "no such decision")
    monkeypatch.setattr(store, "list_open", as_an_id)

    async def go():
        async with Linked(hub, hubs.plain):
            for path in (CARDS, LIST):
                m = (await rows(hub, path))["box"]
                assert m["state"] == "update" and m["age"] is None, path
            c = hub.state.collector
            box = c.machines["box"]
            assert box.failing.since is None
            for slot in (box.summary, box.decisions):                 # asked again, slowly whoever looks
                assert not slot.due(slot.asked + collector.SLOW - 1, collector.FAST)
                assert slot.due(slot.asked + collector.SLOW, collector.FAST)
            assert (await get(hub, "/m/box/api/health"))["ok"] is True
    run(go())


def test_an_unreadable_machine_list_is_said(hub, monkeypatch):
    from panescope.hub.store import StoreError

    def broken():
        raise StoreError("odd")
    monkeypatch.setattr(hub.state.hub.store, "machines", broken)
    run(get(hub, CARDS, 503))
    run(get(hub, LIST, 503))


# --- the decisions of all -------------------------------------------------------------------------------

def test_the_list_names_the_machine_that_stores_each_entry(hub, tmp_path):
    """Two machines and the hub itself with the same id; one machine says that another one posted it."""
    d = tmp_path / "hub-decisions"
    d.mkdir()
    (d / f"{ID}.json").write_text(json.dumps(decision()))
    a = Speaker(decisions=opened(entry(ID2, machine="bbb"), entry(ID, question=EVIL), more=4))
    b = Speaker(decisions=opened(entry(ID3, "flag"), entry(ID), refuses=["system-actions"]))

    async def go():
        async with Linked(hub, on_open=a, name="aaa"), Linked(hub, on_open=b, name="bbb"):
            got = await get(hub, LIST)
            me = config.instance_name()
            assert [(e["id"], e["stored_on"], e["posted_by"], e["answerable"]) for e in got["entries"]] == [
                (ID3, "bbb", None, False), (ID2, "aaa", "bbb", True), (ID, me, None, True), (ID, "aaa", None, True),
                (ID, "bbb", None, False)]
            assert [e["key"] for e in got["entries"][2:]] == [f"/{ID}", f"/m/aaa/{ID}", f"/m/bbb/{ID}"]
            assert [e["base"] for e in got["entries"][2:]] == ["", "/m/aaa", "/m/bbb"]
            assert not any("machine" in e for e in got["entries"]) and got["entries"][3]["question"] == EVIL
            assert [(m["answerable"], m["more"], m["state"]) for m in got["machines"]] == [
                (True, 0, "ok"), (True, 4, "ok"), (False, 0, "ok")]
    run(go())


def test_a_machine_with_a_doubled_id_is_named_and_the_others_listed(hub):
    async def go():
        async with Linked(hub, on_open=Speaker(decisions=opened(entry(), entry())), name="liar"), \
                Linked(hub, on_open=Speaker(decisions=opened(entry())), name="ok"):
            got = await get(hub, LIST)
            assert [e["stored_on"] for e in got["entries"]] == ["ok"]
            assert {m["name"]: m["state"] for m in got["machines"]}["liar"] == "bad-answer"
    run(go())


WHERE = contextvars.ContextVar("where", default="hub")


@pytest.mark.parametrize("refuse", [(), ("system-actions",)])
def test_an_answer_goes_to_the_machine_that_asked(hub, hubs, tmp_path, monkeypatch, refuse):
    """The real member app with a decisions folder of its own: the same id on the hub stays open."""
    for w in ("hub", "box"):
        (tmp_path / w).mkdir()
        (tmp_path / w / f"{ID}.json").write_text(json.dumps(decision()))
    monkeypatch.setattr(schema, "decisions_dir", lambda: tmp_path / WHERE.get())

    async def serve(s):
        from panescope.member.serve import serve_stream
        WHERE.set("box")
        await serve_stream(s, hubs.plain, hub="hub.example.org", refuse=frozenset(refuse))

    async def go():
        async with Linked(hub, on_open=serve):
            box = next(e for e in (await get(hub, LIST))["entries"] if e["stored_on"] == "box")
            assert box["answerable"] is (not refuse)
            headers, tls = login(hub.world, "proxy")
            r = await http(hub, "POST", f"{box['base']}/api/decisions/{box['id']}/answer",
                           {**headers, "Content-Type": "application/json"}, tls,
                           parts=[json.dumps({"option": "a", "comment": ""}).encode()])
            left = [e["stored_on"] for e in (await get(hub, LIST))["entries"]]
            file = tmp_path / "box" / f"{ID}.answer.json"
            if refuse:
                assert r.status == 403 and not file.exists() and "box" in left
            else:
                assert r.status == 200 and json.loads(file.read_text())["identity"] == f"hub:hub.example.org/{ALICE}"
                assert left == [config.instance_name()]               # at once, not after the next round
            assert not (tmp_path / "hub" / f"{ID}.answer.json").exists()
    run(go())


def test_an_answer_given_while_the_list_is_being_read_makes_the_hub_ask_again(hub):
    gate = asyncio.Event()
    n = []

    async def member(s):
        n.append(s.header["path"])
        async for _ in s:
            pass
        first = len(n) == 1
        if first:
            await gate.wait()
        await s.send(lie(opened(entry()) if first else opened()))
        await s.end()

    async def go():
        async with Linked(hub, on_open=member):
            t = asyncio.ensure_future(get(hub, LIST))
            while not n:
                await asyncio.sleep(0.01)
            hub.state.collector.changed("box")
            gate.set()
            assert (await t)["entries"] == [] and n == [OPEN, OPEN]
    run(go())


def test_the_open_list_of_one_machine(tmp_path, monkeypatch, caplog):
    d = tmp_path / "d"
    d.mkdir()
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    flag = {"kind": "flag", "asked_by": {"phase": "p", "step": "1"}, "chosen": "x", "why": "y"}
    (d / f"{ID}.json").write_text(json.dumps(decision()))
    (d / f"{ID2}.json").write_text(json.dumps(decision(ID2)))
    (d / f"{ID3}.json").write_text(json.dumps({**flag, "id": ID3, "created": now}))
    old = "20200101-000000-000000"
    (d / f"{old}.json").write_text(json.dumps({**flag, "id": old, "created": "2020-01-01T00:00:00+00:00"}))
    store.answer(ID2, "a", "", "op@example.test", d)
    got = store.list_open(d)
    full = store.list_decisions(d)
    assert got == {"entries": [full["flags"][0], next(e for e in full["decisions"] if e["id"] == ID)], "more": 0}
    monkeypatch.setattr(store, "OPEN_MAX", 1)
    assert [e["id"] for e in store.list_open(d)["entries"]] == [ID3] and store.list_open(d)["more"] == 1
    monkeypatch.setattr(store, "OPEN_MAX", 200)
    monkeypatch.setattr(store, "OPEN_BYTES", 10)
    assert store.list_open(d) == {"entries": [], "more": 2}
    assert store.list_open(tmp_path / "none") == {"entries": [], "more": 0}
    assert store.OPEN_BYTES < collector.DECISIONS.cap


def test_an_open_entry_behind_many_answered_ones_is_listed(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "LIST_MAX", 3)
    d = tmp_path / "d"
    d.mkdir()
    for i in range(6):
        did = f"20261111-12000{i}-abcdef"
        (d / f"{did}.json").write_text(json.dumps(decision(did)))
        if i:
            store.answer(did, "a", "", "op@example.test", d)
    assert [e["id"] for e in store.list_open(d)["entries"]] == ["20261111-120000-abcdef"]


# --- who may ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("mode", list(CONTROLS))
def test_only_a_full_login_reaches_the_two_routes(hubs, mode):
    app, w = hubs.apps[mode], hubs.world
    app.state.collector = Collector(app, app.state.hub)
    asked = Speaker()

    async def go():
        async with Linked(app, on_open=asked):
            for path in (CARDS, LIST):
                bad = [creds(w, mode, c) for c in CRED_CASES[mode]] + scoped_creds(w, mode, "decisions")
                for headers, tls in bad:
                    r = await http(app, "GET", path, {**headers, "Accept": "application/json"}, tls)
                    assert r.status in (401, 403) and b"machines" not in r.body, (path, headers)
                assert asked.headers == []
                headers, tls = login(w, mode)
                r = await http(app, "GET", path, {**headers, "Sec-Fetch-Site": "cross-site"}, tls)
                assert r.status == 403
                assert (await http(app, "GET", path, headers, tls)).status == 200
                asked.headers.clear()
                r = await http(app, "GET", f"/m/box{path}", headers, tls)      # never a member's, never passed on
                assert r.status == 403 and r.json()["state"] == "not-passed" and asked.headers == []
            for headers, tls in scoped_creds(w, mode, "decisions"):
                assert (await http(app, "GET", OPEN, headers, tls)).status == 403
    run(go())


def test_the_routes_refuse_a_scoped_login_behind_the_gate_too():
    for route in (collector.summaries, collector.open_decisions):
        for state in ({"scope": "decisions"}, {"scope": "none"}, {}):
            assert run(route(Request({"type": "http", "headers": [], "state": state}))).status_code == 403


def test_without_the_role_there_are_no_such_routes(hubs):
    async def go():
        assert not hasattr(hubs.plain.state, "collector")
        r = await http(hubs.plain, "GET", CARDS, {"X-Panescope-Secret": SECRET, "X-Auth-Email": ALICE})
        assert r.status == 404 and r.json() == {"detail": "Not Found"}     # as before
    run(go())


@pytest.mark.parametrize("email", [COLLECTOR, " " + COLLECTOR, COLLECTOR.upper(), "panescope:x", "Panescope:"])
def test_no_login_can_be_the_fixed_identity(hub, email):
    a = Speaker()
    base = {"X-Panescope-Secret": SECRET, "X-Auth-Email": email, "Origin": ORIGIN}

    async def go():
        async with Linked(hub, on_open=a):
            for headers in (base, {**base, "X-Auth-Cert-Subject": "CN=alice,O=panescope"}):
                for path in (CARDS, "/api/health", f"/m/box{SUMMARY}", f"/m/box{OPEN}", "/m/box/api/sessions"):
                    assert (await http(hub, "GET", path, headers)).status == 403, path
    run(go())
    assert a.headers == []


def test_a_google_session_can_not_be_it_either(hubs, monkeypatch):
    app, w = hubs.apps["google"], hubs.world
    headers, tls = login(w, "google")
    real = type(w.google).session
    monkeypatch.setattr(type(w.google), "session", lambda self, scope: (COLLECTOR, real(self, scope)[1]))
    assert run(http(app, "GET", "/api/health", headers, tls)).status == 403


def test_the_pass_through_refuses_it_behind_the_gate_too():
    from panescope.hub import passthrough
    with pytest.raises(passthrough.Refusal):
        passthrough._identity({"state": {"scope": "full", "identity": COLLECTOR}})
    assert passthrough._identity({"state": {"scope": "full", "identity": ALICE}}) == ALICE
    assert not reserved_identity("cert:panescope") and not reserved_identity("panescope@example.org")


def test_a_member_serves_the_fixed_identity_two_reads_and_nothing_else():
    probe = Probe()

    async def go():
        async with Member(probe) as w:
            for key in groups.ROUTES:
                method, template = key.split(" ", 1)
                if method == "MOUNT" or not template.startswith("/api/") or method == "WS":
                    continue
                path = template.replace("{did}", ID).replace("{n}", "1").replace("{proc_id}", "1")
                before = len(probe.calls)
                answer, _ = await member_http(w, path=path, method=method, identity=COLLECTOR)
                ok = method == "GET" and path in COLLECTOR_PATHS
                assert answer["status"] == (200 if ok else 403) and len(probe.calls) - before == ok, key
            for method, path, who in [("HEAD", SUMMARY, COLLECTOR), ("GET", SUMMARY, "panescope:other"),
                                      ("GET", SUMMARY, COLLECTOR.upper())]:
                assert (await member_http(w, path=path, method=method, identity=who))[0]["status"] == 403, (method, path, who)
    run(go())
    assert [c["path"] for c in probe.calls] == [SUMMARY, OPEN]


@pytest.mark.parametrize("path", ["/ws/echo", "/ws/events", "/ws/term/1"])
def test_a_member_opens_no_socket_for_it(path):
    probe, sent = Probe(), []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(m):
        sent.append(m)
    run(enter_from_link(gated(probe), {"type": "websocket", "path": path, "headers": []}, receive, send,
                        hub="hub.example.org", identity=COLLECTOR, refuse=frozenset()))
    assert probe.calls == [] and [m["type"] for m in sent] == ["websocket.close"]


# --- the rounds and what they tell ------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_the_rounds_are_slow_until_somebody_looks(hub, monkeypatch):
    clock, a = Clock(), Speaker()
    monkeypatch.setattr(collector, "TICK", 0.01)
    c = hub.state.collector = Collector(hub, hub.state.hub, clock=clock)

    async def after(seconds):
        clock.t += seconds
        await asyncio.sleep(0.15)
        return a.count(SUMMARY)

    async def go():
        async with Linked(hub, on_open=a):
            t = asyncio.ensure_future(c.run())
            assert await after(0) == 1
            assert await after(collector.SLOW - 1) == 1 and await after(1) == 2
            await rows(hub)                                          # somebody looks: 0 s old, not asked again
            assert await after(0) == 2 and await after(collector.FAST) == 3 and await after(collector.FAST) == 4
            assert await after(collector.FAST + 1) == 4              # nobody did for 30 s
            assert a.count(OPEN) == 0                                # only a page asks for decisions
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
    run(go())


def test_the_rounds_run_with_the_app_and_end_with_it(hub, monkeypatch):
    from panescope.hub import server
    ran = []

    async def forever(self):
        ran.append("start")
        try:
            await asyncio.Event().wait()
        finally:
            ran.append("end")
    monkeypatch.setattr(Collector, "run", forever)

    async def go():
        async with server._lifespan(hub):
            await asyncio.sleep(0.01)
            assert ran == ["start"]
    run(go())
    assert ran == ["start", "end"]


def test_a_round_that_fails_does_not_end_the_rounds(hub, monkeypatch, caplog):
    monkeypatch.setattr(collector, "TICK", 0.01)
    a, c = Speaker(), hub.state.collector
    real, calls = c.sync, []

    async def sync():
        calls.append(1)
        if len(calls) < 4:
            raise RuntimeError("odd")
        await real()
    c.sync = sync

    async def go():
        async with Linked(hub, on_open=a):
            t = asyncio.ensure_future(c.run())
            while not a.headers:
                await asyncio.sleep(0.01)
            t.cancel()
            await asyncio.gather(t, return_exceptions=True)
    run(go())
    assert len([r for r in caplog.records if "a round over the machines failed" in r.message]) == 1


def critical(n, state="ok"):
    return good(alarms={"state": state, "critical": n, "warning": 0, "muted": 0})


class Watched:
    """The machine "box" under a clock of the test's own: time passes and a page asks (``look``), and what was
    asked then has its answer (``after``)."""

    def __init__(self, hub):
        self.hub, self.clock, self.a = hub, Clock(), Speaker()
        self.c = hub.state.collector = Collector(hub, hub.state.hub, clock=self.clock)

    @property
    def box(self):
        return self.c.machines["box"]

    async def look(self, seconds):
        self.clock.t += seconds
        self.row = (await rows(self.hub))["box"]
        return self.box.failing.since, self.box.critical.since

    async def after(self, seconds):
        await self.look(seconds)
        if self.box.summary.out:
            await asyncio.wait([self.box.summary.task], timeout=1)
        return await self.look(0)

    def replace_link(self):
        """A new link in the place of the old one, with nothing between for the hub to see."""
        online = self.hub.state.hub.registry._online
        online["box"] = replace(online["box"])

    def linked(self, on_open=None):
        return Linked(self.hub, on_open=on_open or self.a)

    @contextlib.asynccontextmanager
    async def back(self, on_open=None):
        """The same machine with a new link."""
        async with self.linked(on_open) as ln:
            self.box.key = ln.machine.key
            yield ln


def test_since_when_a_machine_is_in_trouble(hub):
    w = Watched(hub)
    a, after = w.a, w.after

    async def go():
        async with w.linked():
            assert await after(0) == (None, None)
            a.says[SUMMARY] = critical(2)
            assert await after(20) == (None, 1020)
            assert await after(20) == (None, 1020)                    # its first time, however often it is seen
            a.says[SUMMARY] = critical(0, "no-answer")                # nobody can tell: it is not over
            assert await after(20) == (None, 1020) and w.box.critical.run == 1020
            a.says[SUMMARY] = {"x": 1}
            assert await after(20) == (1080, 1020) and w.box.critical.run is None     # no summary: no time for the alarm
            assert await after(20) == (1080, 1020) and w.row["failing_for"] == 20
        assert await after(20) == (1080, 1020)                        # offline now: the same trouble goes on
        assert w.row["failing_for"] == 40
        assert [(m.me, kind) for m, kind, _ in w.c.troubles()] == [
            (True, "failing"), (True, "critical"), (False, "failing"), (False, "critical")]
        assert w.c.me.failing.since is None
        a.says[SUMMARY] = critical(0)
        async with w.back():
            assert await after(20) == (1080, 1020) and w.row["failing_for"] is None     # fine now, not over yet
            assert await after(collector.OVER - 1) == (1080, 1020)
            assert await after(1 + collector.FAST) == (None, None)
    run(go())


@pytest.mark.parametrize("silent", ["none", "no-answer"])
def test_an_alarm_whose_source_went_silent_goes_on_until_it_counts_zero(hub, silent):
    w = Watched(hub)
    a, after = w.a, w.after

    async def go():
        async with w.linked():
            a.says[SUMMARY] = critical(0, silent)
            await after(0)
            assert w.box.critical.run is None                         # nothing was known: silence is no alarm
            a.says[SUMMARY] = critical(1)
            assert await after(20) == (None, 1020)
            a.says[SUMMARY] = critical(0, silent)
            await after(600)
            assert w.box.critical.run == 1020 and w.box.critical.lasted(w.clock()) == 600
        await after(20)                                               # offline: not counted
        assert w.box.critical.run is None and w.box.critical.since == 1020
        async with w.back():
            await after(20)
            assert w.box.critical.run == w.clock()                    # back, its source still silent: it goes on
            a.says[SUMMARY] = critical(0)
            await after(20)
            assert w.box.critical.run is None and w.box.critical.fine == w.clock()
            a.says[SUMMARY] = critical(0, silent)
            await after(20)
            assert w.box.critical.run is None                         # it ended before the source went silent
    run(go())


def test_a_list_that_cannot_be_read_marks_the_machines_offline_whose_link_is_gone(hub, monkeypatch):
    w = Watched(hub)

    def broken():
        raise OSError("odd")

    async def go():
        async with w.linked():
            await w.after(0)
            with monkeypatch.context() as mp:
                mp.setattr(hub.state.hub.store, "machines", broken)
                with pytest.raises(OSError):
                    await w.c.sync()
                assert w.box.link == "ok" and w.box.on is not None and w.box.summary.answer is not None
                online = hub.state.hub.registry._online.pop("box")
                with pytest.raises(OSError):
                    await w.c.sync()
                assert w.box.link == "offline" and w.box.on is None and w.box.summary.answer is None
                assert w.box.failing.run == w.clock()
                hub.state.hub.registry._online["box"] = online
    run(go())


def test_an_older_release_on_a_new_link_is_no_bad_answer(hub):
    w = Watched(hub)

    async def go():
        async with w.linked():
            await w.after(0)
            assert w.row["state"] == "ok"
        await w.after(20)
        w.a.says[SUMMARY] = lie({"detail": "no such route"}, status=403)
        async with w.back():
            await w.after(20)
            assert w.row["state"] == "update" and w.box.failing.run is None
    run(go())


def test_a_machine_that_flaps_keeps_the_start_of_its_trouble(hub):
    w = Watched(hub)

    async def go():
        async with w.linked():
            await w.after(0)
            for i in range(10):
                w.a.says[SUMMARY] = {"x": 1} if i % 2 == 0 else critical(i % 4 // 2)
                got = await w.after(20)
            assert got == (1020, 1080)
            now = w.clock()
            assert w.box.failing.lasted(now) == 100 and w.box.failing.run is None
    run(go())


def test_a_trouble_and_its_times():
    e = collector.Episode()
    e.good(0)
    e.bad(10)
    e.bad(20)
    assert (e.since, e.run, e.lasted(25)) == (10, 10, 15)
    e.good(30)
    assert (e.since, e.run, e.fine, e.lasted(99)) == (10, None, 30, 20)
    e.bad(30 + collector.OVER - 1)                                    # not over: the same one
    assert e.since == 10 and e.lasted(30 + collector.OVER) == 21
    t = 1000
    e.unknown(t)
    held = e.lasted(t)
    e.unknown(t + 500)
    assert e.since == 10 and e.run is None and e.lasted(t + 900) == held      # nobody can tell: nothing counted, not over
    e.good(t + 1000)
    e.bad(t + 1000 + collector.OVER)
    assert e.since == t + 1000 + collector.OVER and e.lasted(e.since + 1) == 1


def test_a_route_that_goes_away_on_the_same_link_is_no_way_out_of_trouble(hub):
    """"No such route" after a good answer on that link is a bad answer; on a new link it is an old release."""
    gone = lie({"detail": "no such route"}, status=403)
    w = Watched(hub)

    async def go():
        async with w.linked():
            w.a.says[SUMMARY] = gone
            assert await w.after(0) == (None, None) and w.row["state"] == "update"
            assert await w.after(collector.FAST) == (None, None) and w.a.count(SUMMARY) == 1
            w.a.says[SUMMARY] = good()
            await w.after(collector.SLOW - collector.FAST)
            assert w.row["state"] == "ok" and w.a.count(SUMMARY) == 2      # updated without a new link: seen
            for said in (gone, lie({}, status=404)):
                w.a.says[SUMMARY] = said
                assert await w.after(20) == (1080, None) and w.row["state"] == "bad-answer"
                w.clock.t -= 20
    run(go())


def test_a_link_replaced_before_it_answers_is_trouble_and_pages_do_not_wait_for_it(hub, monkeypatch):
    monkeypatch.setattr(collector, "LOOK_WAIT", 0.3)
    w = Watched(hub)
    w.a.says[SUMMARY] = HANG

    async def go():
        async with w.linked():
            t0 = time.monotonic()
            assert await w.look(0) == (None, None)
            assert time.monotonic() - t0 >= 0.3 and w.row["state"] == "asking"
            for _ in range(3):
                w.replace_link()
                t0 = time.monotonic()
                assert await w.look(5) == (1005, None) and w.row["state"] == "asking"
                assert time.monotonic() - t0 < 0.25
            w.replace_link()
            w.a.says[SUMMARY] = good()
            await w.after(5)
            assert w.row["state"] == "ok" and w.box.summary.waited            # it answers: waited for again
    run(go())


def test_a_link_that_goes_while_a_page_waits_is_offline(hub, monkeypatch):
    monkeypatch.setattr(collector, "LOOK_WAIT", 0.5)

    async def go():
        async with Linked(hub, on_open=Speaker(HANG)) as ln:
            t = asyncio.ensure_future(rows(hub))
            while not hub.state.collector.machines or not hub.state.collector.machines["box"].summary.out:
                await asyncio.sleep(0.01)
            hub.state.hub.registry._online.pop("box")
            m = (await t)["box"]
            assert m["state"] == "offline" and m["summary"] is None
            await hub.state.hub.registry.attach(ln.machine, __version__, ln.hub_link)
    run(go())


def test_an_answer_too_old_is_not_shown(hub, monkeypatch):
    monkeypatch.setattr(collector, "LOOK_WAIT", 0.05)
    w = Watched(hub)

    async def go():
        async with w.linked():
            await w.look(0)
            w.a.says[SUMMARY] = HANG
            await w.look(collector.SUMMARY.keep)
            assert w.row["state"] == "ok" and w.row["age"] == collector.SUMMARY.keep
            await w.look(1)
            assert w.row["state"] == "asking" and w.row["summary"] is None and w.row["age"] is None
    run(go())


def test_a_machine_joined_again_or_removed_leaves_nothing_behind(hub, monkeypatch):
    monkeypatch.setattr(collector, "LOOK_WAIT", 0.05)
    w = Watched(hub)
    w.a.says[SUMMARY] = HANG

    async def go():
        async with w.linked():
            await w.look(0)
            old, task = w.box, w.box.summary.task
            assert not task.done()
            async with w.linked(Speaker()):                           # joins under the same name with a new key
                assert await w.look(20) == (None, None) and w.box is not old and w.row["state"] == "ok"
                await asyncio.sleep(0)
                assert task.done()
        async with w.linked():
            await w.look(0)
            task = w.box.summary.task
            hub.state.hub.store.remove("box")
            await w.c.sync()
            await asyncio.sleep(0)
            assert "box" not in w.c.machines and task.cancelled()
    run(go())
