"""Unit tests for the /ws/events hub: coalescing, rate cap, subscriptions, slow clients."""
import asyncio
import base64
import json

from panescope.tmux import hub as hubmod
from panescope.tmux.hub import Conn, Hub


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send_text(self, s):
        self.sent.append(json.loads(s))


def make(rate_cap=hubmod.RATE_CAP):
    clock = Clock()
    captures = []

    async def capture(pane, server=None):
        captures.append(pane)
        return {"data": base64.b64encode(b"SCREEN").decode(), "width": 80, "height": 24, "cursor": {"x": 0, "y": 0}}
    h = Hub(snapshot=lambda: {"ts": 1, "control": "ok", "sessions": []}, capture=capture, clock=clock,
            rate_cap=rate_cap, default="default")
    return h, clock, captures


def attach(h):
    c = Conn(FakeWS(), h.clock, (h.default,))
    h.conns.add(c)
    return c


def drain(c):
    out = []
    while not c.queue.empty():
        out.append(json.loads(c.queue.get_nowait()))
    return out


def run(coro):
    return asyncio.run(coro)


def test_subscribe_sends_reset_then_coalesced_output():
    h, clock, captures = make()
    c = attach(h)
    h.subscribe(c, ["%1", "bogus", 5])
    assert c.subs == {"%1"}
    run(h.flush_once())
    msgs = drain(c)
    assert [m["t"] for m in msgs] == ["reset"] and msgs[0]["pane"] == "%1" and captures == ["%1"]
    for chunk in (b"he", b"llo ", "wörld".encode()[:2], "wörld".encode()[2:]):
        h.on_output("%1", chunk)
    h.on_output("%2", b"not subscribed")
    run(h.flush_once())
    msgs = drain(c)
    assert len(msgs) == 1 and msgs[0]["t"] == "output" and msgs[0]["pane"] == "%1"
    assert base64.b64decode(msgs[0]["data"]).decode() == "hello wörld"
    run(h.flush_once())
    assert drain(c) == []


def test_unsubscribe_stops_output():
    h, clock, _ = make()
    c = attach(h)
    h.subscribe(c, ["%1"])
    run(h.flush_once()); drain(c)
    h.subscribe(c, [])
    h.on_output("%1", b"x")
    run(h.flush_once())
    assert drain(c) == [] and h.subscribed_panes() == set()


def test_rate_cap_drops_then_resets_within_a_second():
    h, clock, captures = make(rate_cap=1000)
    c = attach(h)
    h.subscribe(c, ["%1"])
    run(h.flush_once()); drain(c); captures.clear()
    h.on_output("%1", b"a" * 600)
    h.on_output("%1", b"b" * 600)     # exceeds the cap -> dropped, reset scheduled
    h.on_output("%1", b"c" * 10)      # still dropped until the reset
    run(h.flush_once())
    assert drain(c) == []              # pending was discarded, reset not yet due
    clock.t += 0.5
    run(h.flush_once())
    assert drain(c) == []
    clock.t += 0.5                     # 1 s after the window started
    run(h.flush_once())
    msgs = drain(c)
    assert [m["t"] for m in msgs] == ["reset"] and captures == ["%1"]
    h.on_output("%1", b"after")
    run(h.flush_once())
    assert base64.b64decode(drain(c)[0]["data"]) == b"after"


def test_rate_cap_is_per_connection():
    h, clock, _ = make(rate_cap=1000)
    fast, other = attach(h), attach(h)
    h.subscribe(fast, ["%1"]); h.subscribe(other, ["%1"])
    run(h.flush_once()); drain(fast); drain(other)
    h.on_output("%1", b"x" * 900)
    run(h.flush_once())
    assert len(drain(fast)) == 1 and len(drain(other)) == 1
    clock.t += 1.0                      # new window: allowed again
    h.on_output("%1", b"y" * 900)
    run(h.flush_once())
    assert drain(fast)[0]["t"] == "output"


def test_request_reset_on_resize_or_pause():
    h, clock, captures = make()
    c = attach(h)
    h.subscribe(c, ["%3"])
    run(h.flush_once()); drain(c); captures.clear()
    h.on_output("%3", b"stale")
    h.request_reset("%3")
    run(h.flush_once())
    assert [m["t"] for m in drain(c)] == ["reset"] and captures == ["%3"]


def test_one_capture_shared_by_connections():
    h, clock, captures = make()
    a, b = attach(h), attach(h)
    h.subscribe(a, ["%1"]); h.subscribe(b, ["%1"])
    run(h.flush_once())
    assert captures == ["%1"] and drain(a)[0]["t"] == "reset" and drain(b)[0]["t"] == "reset"


def test_deltas_batched_once_per_second_and_snapshot_supersedes():
    h, clock, _ = make()
    c = attach(h)
    h.publish_delta("%1", {"cpu": 1})
    h.publish_delta("%1", {"status": "idle"})
    h.publish_delta("%2", {"title": "x"})
    run(h.flush_once())
    msgs = drain(c)
    assert msgs == [{"t": "panes", "panes": [{"id": "%1", "server": "default", "cpu": 1, "status": "idle"},
                                             {"id": "%2", "server": "default", "title": "x"}]}]
    h.publish_delta("%1", {"cpu": 2})
    clock.t += 0.5
    run(h.flush_once())
    assert drain(c) == []              # ≤ 1 per second
    clock.t += 0.6
    run(h.flush_once())
    assert drain(c)[0]["panes"] == [{"id": "%1", "server": "default", "cpu": 2}]
    h.publish_delta("%1", {"cpu": 3})
    h.publish_snapshot()
    clock.t += 2
    run(h.flush_once())
    assert [m["t"] for m in drain(c)] == ["snapshot"]


def test_control_and_ping():
    h, clock, _ = make()
    c = attach(h)
    h.set_control("polling")
    clock.t += hubmod.PING_EVERY
    run(h.flush_once())
    assert drain(c) == [{"t": "control", "state": "polling", "server": "default"}, {"t": "ping"}]


def test_slow_client_overflow_resyncs_without_blocking_others():
    h, clock, captures = make()
    slow, ok = attach(h), attach(h)
    h.subscribe(slow, ["%1"]); h.subscribe(ok, ["%1"])
    run(h.flush_once()); drain(ok)       # `slow` never drains its queue
    for i in range(hubmod.QUEUE_MAX + 5):
        h.on_output("%1", b"z")
        clock.t += 0.1
        run(h.flush_once())
        drain(ok)
    assert slow.queue.qsize() <= hubmod.QUEUE_MAX
    msgs = drain(slow)
    # after the overflow the backlog was discarded and a snapshot + reset resynced it
    types = [m["t"] for m in msgs]
    assert "snapshot" in types and "reset" in types[types.index("snapshot"):]


def test_serve_over_fake_websocket():
    """serve(): initial snapshot, subscribe message, reset + output delivered via the sender task."""
    h, clock, _ = make()
    h.clock = __import__("time").monotonic

    class WS:
        def __init__(self):
            self.inbox = asyncio.Queue()
            self.sent = []

        async def receive(self):
            return await self.inbox.get()

        async def send_text(self, s):
            self.sent.append(json.loads(s))

        async def close(self):
            pass

    async def go():
        ws = WS()
        task = asyncio.create_task(h.serve(ws))
        await ws.inbox.put({"type": "websocket.receive", "text": "not json"})
        await ws.inbox.put({"type": "websocket.receive", "text": json.dumps({"t": "subscribe", "panes": ["%4"]})})
        await asyncio.sleep(0.05)
        await h.flush_once()
        h.on_output("%4", b"hi")
        await h.flush_once()
        await asyncio.sleep(0.05)
        await ws.inbox.put({"type": "websocket.disconnect"})
        await task
        return ws.sent
    sent = run(go())
    # the current control state follows the first snapshot (a client connecting after the
    # last transition must not wait for one)
    assert [m["t"] for m in sent if m["t"] != "ping"] == ["snapshot", "control", "reset", "output"]
    assert sent[1] == {"t": "control", "state": "ok", "server": "default"}
    assert h.conns == set() and h.subscribed_panes() == set()


def test_run_idles_without_connections_and_wakes_on_connect():
    """No 10-Hz flush loop while nobody is connected (idle CPU); a connection wakes it."""
    h, _, _ = make()
    h.clock = __import__("time").monotonic
    flushes = []
    orig = h.flush_once

    async def counting():
        flushes.append(1)
        await orig()
    h.flush_once = counting

    async def go():
        task = asyncio.create_task(h.run())
        await asyncio.sleep(0.5)
        idle = len(flushes)
        c = attach(h)
        h._wake.set()
        await asyncio.sleep(0.5)
        busy = len(flushes) - idle
        h._remove(c)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return idle, busy
    idle, busy = run(go())
    assert idle <= 2 and busy >= 3
