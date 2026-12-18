"""Streams and the send allowance over one link, with a well-behaved peer and a hostile one.

Every test runs a ``Link`` against either another ``Link`` (hub and member in one loop) or a
raw transport end through which the test writes frames by hand, the way a broken or hostile
peer would.
"""
import asyncio

import pytest

from panescope.hub import frames as fr
from panescope.hub.link import Link, StreamReset
from panescope.hub.transport import CLOSE_PROTOCOL, TransportClosed, memory_pair

W = 64 * 1024   # a small window keeps the tests fast; both ends use it


def run(coro, timeout=10):
    async def bounded():
        async with asyncio.timeout(timeout):
            return await coro
    return asyncio.run(bounded())


async def echo(stream):
    async for chunk in stream:
        await stream.send(chunk)
    await stream.end()


async def pair(on_open=echo, **kw):
    a, b = memory_pair()
    hub = Link(a, odd=True, window=kw.get("window", W))
    member = Link(b, odd=False, on_open=on_open, window=kw.get("window", W),
                  max_streams=kw.get("max_streams", 128))
    tasks = [asyncio.ensure_future(hub.run()), asyncio.ensure_future(member.run())]
    return hub, member, tasks


async def raw_peer(link_odd, on_open=None, **kw):
    """A Link on one end, the bare transport on the other for the test to drive."""
    a, b = memory_pair(depth=kw.pop("depth", 64))
    link = Link(a, odd=link_odd, on_open=on_open, window=kw.pop("window", W), **kw)
    task = asyncio.ensure_future(link.run())
    return link, b, task


async def next_frame(t):
    return fr.decode(await t.recv())


async def read_all(stream):
    out = bytearray()
    async for chunk in stream:
        out += chunk
    return bytes(out)


# --- a well-behaved peer --------------------------------------------------------------

def test_echo_round_trip_and_the_stream_is_forgotten():
    async def go():
        hub, member, tasks = await pair()
        s = await hub.open({"kind": "test"})
        await s.send(b"hello")
        await s.end()
        assert await read_all(s) == b"hello"
        await asyncio.sleep(0.01)
        assert hub.streams == [] and member.streams == []
        await hub.close()
        await asyncio.gather(*tasks)
    run(go())


def test_more_than_the_window_flows_both_ways():
    body = bytes(range(256)) * (16 * 1024)        # 4 MiB, 64 windows
    async def go():
        hub, member, tasks = await pair()
        s = await hub.open({"kind": "bulk"})
        sender = asyncio.ensure_future(s.send(body))
        got = bytearray()
        while len(got) < len(body):
            got += await s.recv()
        await sender
        assert bytes(got) == body
        await hub.close()
    run(go())


def test_the_header_reaches_the_handler():
    seen = {}
    async def handler(s):
        seen.update(s.header)
        await s.end()
    async def go():
        hub, member, tasks = await pair(on_open=handler)
        s = await hub.open({"kind": "http", "path": "/api/x"})
        await s.end()
        assert await s.recv() is None
        assert seen == {"kind": "http", "path": "/api/x"}
        await hub.close()
    run(go())


def test_a_stalled_download_does_not_stall_a_terminal():
    sent = {"n": 0}
    async def handler(s):
        if s.header["kind"] == "download":
            while True:                              # sends until the allowance runs out
                await s.send(b"d" * fr.MAX_DATA)
                sent["n"] += fr.MAX_DATA
        else:
            await echo(s)
    async def go():
        hub, member, tasks = await pair(on_open=handler)
        dl = await hub.open({"kind": "download"})    # never read by the hub
        await asyncio.sleep(0.05)
        term = await hub.open({"kind": "terminal"})
        for i in range(200):                         # keys typed while the download is stuck
            await term.send(b"k%d" % i)
            assert await term.recv() == b"k%d" % i
        assert sent["n"] <= W                        # the download stopped at its allowance
        assert sum(map(len, dl._inbox)) <= W         # and the hub buffers at most one window
        await hub.close()
    run(go())


def test_peer_reset_reaches_the_reader_with_its_reason():
    async def handler(s):
        s.reset(fr.R_REFUSED, "sessions are off here")
    async def go():
        hub, member, tasks = await pair(on_open=handler)
        s = await hub.open({"kind": "terminal"})
        with pytest.raises(StreamReset) as e:
            await s.recv()
        assert (e.value.code, e.value.reason) == (fr.R_REFUSED, "sessions are off here")
        assert hub.streams == []
        await hub.close()
    run(go())


def test_a_failing_handler_resets_its_stream_with_an_error():
    async def handler(s):
        raise RuntimeError("boom")
    async def go():
        hub, member, tasks = await pair(on_open=handler)
        s = await hub.open({"kind": "x"})
        with pytest.raises(StreamReset) as e:
            await s.recv()
        assert e.value.code == fr.R_ERROR
        await hub.close()
    run(go())


def test_reset_wakes_a_sender_waiting_for_allowance():
    async def handler(s):
        await asyncio.sleep(3600)                    # never reads
    async def go():
        hub, member, tasks = await pair(on_open=handler)
        s = await hub.open({"kind": "upload"})
        sender = asyncio.ensure_future(s.send(b"u" * (3 * W)))
        await asyncio.sleep(0.05)
        assert not sender.done()                     # stuck after one window
        s.reset()
        with pytest.raises(StreamReset):
            await sender
        await asyncio.sleep(0.01)
        assert member.streams == []                  # the member heard the RESET
        await hub.close()
    run(go())


def test_leaving_async_with_resets_the_stream():
    got = asyncio.Event()
    async def handler(s):
        try:
            await s.recv()
        except StreamReset as e:
            got.code = e.code
            got.set()
    async def go():
        hub, member, tasks = await pair(on_open=handler)
        with pytest.raises(KeyError):
            async with await hub.open({"kind": "x"}):
                raise KeyError
        await got.wait()
        assert got.code == fr.R_ERROR
        await hub.close()
    run(go())


def test_close_ends_every_stream_and_handler_at_once():
    started, cancelled = [], []
    async def handler(s):
        started.append(s.id)
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(s.id)
            raise
    async def go():
        hub, member, tasks = await pair(on_open=handler)
        streams = [await hub.open({"kind": "terminal"}) for _ in range(5)]
        await asyncio.sleep(0.02)
        assert len(started) == 5
        await hub.close(1001, "removed")             # what removing a machine does
        for s in streams:
            with pytest.raises(StreamReset) as e:
                await s.recv()
            assert e.value.code == fr.R_LINK
            with pytest.raises(StreamReset):
                await s.send(b"x")
        assert await asyncio.gather(*tasks) == [(1001, "removed"), (1001, "removed")]
        assert sorted(cancelled) == sorted(started)
        assert hub.streams == [] and member.streams == []
        with pytest.raises(StreamReset):
            await hub.open({"kind": "late"})
    run(go())


def test_ids_grow_and_keep_their_parity():
    async def go():
        hub, member, tasks = await pair()
        ids = []
        for _ in range(3):
            s = await hub.open({})
            ids.append(s.id)
            s.reset()
        assert ids == [1, 3, 5]
        await hub.close()
    run(go())


def test_local_open_beyond_the_limit_is_refused():
    async def go():
        a, b = memory_pair()
        link = Link(a, odd=True, max_streams=2)
        task = asyncio.ensure_future(link.run())
        await link.open({})
        await link.open({})
        with pytest.raises(StreamReset) as e:
            await link.open({})
        assert e.value.code == fr.R_REFUSED
        await link.close()
    run(go())


# --- a hostile or broken peer ---------------------------------------------------------

def test_hub_refuses_a_stream_the_member_opens():
    async def go():
        link, peer, task = await raw_peer(link_odd=True)       # the hub; on_open=None
        await peer.send(fr.open_frame(2, {"kind": "http", "path": "/api/whatever"}))
        f = await next_frame(peer)
        assert (f.kind, f.stream) == (fr.RESET, 2)
        assert fr.reset_reason(f)[0] == fr.R_REFUSED
        assert link.streams == [] and not link.closed
        await peer.send(fr.data_frame(2, b"x"))                # crossed the RESET: dropped
        await asyncio.sleep(0.01)
        assert not link.closed
        await link.close()
    run(go())


@pytest.mark.parametrize("raw", [
    b"\x02\x00\x00",                                  # short
    b"\x02\x00\x00\x00\x01" + b"x" * (fr.MAX_DATA + 1),  # oversized
    b"\x02\x00\x00\x00\x01" + b"x" * (4 * 1024 * 1024),  # far oversized
    b"\x07\x00\x00\x00\x01abc",                       # unknown type
    b"\x02\x00\x00\x00\x00abc",                       # stream 0
    "a text message",
])
def test_malformed_or_oversized_frames_close_the_link(raw):
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=echo)
        await peer.send(fr.open_frame(1, {}))
        await asyncio.sleep(0.01)
        (s,) = link.streams
        await peer.send(raw)
        code, reason = await task
        assert code == CLOSE_PROTOCOL
        assert link.closed and link.streams == []
        assert peer.close_code[0] == CLOSE_PROTOCOL
    run(go())


@pytest.mark.parametrize("raw", [
    fr.data_frame(7, b"x"),             # a hub-side id that was never opened
    fr.credit_frame(9, 10),
    fr.reset_frame(11, 0),
    fr.end_frame(3),
])
def test_frames_for_a_stream_never_opened_close_the_link(raw):
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=echo)
        await peer.send(raw)
        assert (await task)[0] == CLOSE_PROTOCOL
    run(go())


def test_frames_for_a_stream_never_opened_by_us_close_the_link():
    async def go():
        link, peer, task = await raw_peer(link_odd=True)      # the hub; it opened nothing
        await peer.send(fr.data_frame(1, b"answer to nothing"))
        assert (await task)[0] == CLOSE_PROTOCOL
    run(go())


def test_frames_for_a_stream_that_is_over_are_dropped():
    async def handler(s):
        s.reset()                                    # we end it at once
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=handler)
        await peer.send(fr.open_frame(1, {}))
        f = await next_frame(peer)
        assert f.kind == fr.RESET
        for raw in (fr.data_frame(1, b"late"), fr.credit_frame(1, 5), fr.end_frame(1), fr.reset_frame(1, 0)):
            await peer.send(raw)
        await asyncio.sleep(0.01)
        assert not link.closed
        await link.close()
    run(go())


@pytest.mark.parametrize("second", [1, 3])
def test_a_replayed_or_shrinking_open_closes_the_link(second):
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=lambda s: asyncio.sleep(3600))
        await peer.send(fr.open_frame(5, {}))
        await peer.send(fr.open_frame(second, {}))
        assert (await task)[0] == CLOSE_PROTOCOL
    run(go())


def test_an_open_with_our_parity_closes_the_link():
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=echo)
        await peer.send(fr.open_frame(2, {}))
        assert (await task)[0] == CLOSE_PROTOCOL
    run(go())


def test_a_bad_open_header_closes_the_link():
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=echo)
        await peer.send(fr.encode(fr.Frame(fr.OPEN, 1, b"[1,2,3]")))
        assert (await task)[0] == CLOSE_PROTOCOL
    run(go())


def test_data_past_the_allowance_closes_the_link():
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=lambda s: asyncio.sleep(3600))
        await peer.send(fr.open_frame(1, {}))
        for _ in range(W // fr.MAX_DATA):            # exactly the window: allowed
            await peer.send(fr.data_frame(1, b"x" * fr.MAX_DATA))
        await asyncio.sleep(0.01)
        assert not link.closed
        await peer.send(fr.data_frame(1, b"x"))      # one byte more
        code, reason = await task
        assert code == CLOSE_PROTOCOL and "allowance" in reason
    run(go())


def test_a_peer_flooding_data_is_cut_and_memory_stays_bounded():
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=lambda s: asyncio.sleep(3600))
        await peer.send(fr.open_frame(1, {}))
        await asyncio.sleep(0.01)
        (s,) = link.streams
        with pytest.raises(TransportClosed):
            for _ in range(10_000):
                await peer.send(fr.data_frame(1, b"x" * fr.MAX_DATA))
        assert (await task)[0] == CLOSE_PROTOCOL
        assert sum(map(len, s._inbox)) <= W
    run(go())


def test_data_or_end_after_end_closes_the_link():
    for tail in (fr.data_frame(1, b"x"), fr.end_frame(1)):
        async def go():
            link, peer, task = await raw_peer(link_odd=False, on_open=lambda s: asyncio.sleep(3600))
            await peer.send(fr.open_frame(1, {}))
            await peer.send(fr.end_frame(1))
            await peer.send(tail)
            assert (await task)[0] == CLOSE_PROTOCOL
        run(go())


def test_an_allowance_overflow_closes_the_link():
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=lambda s: asyncio.sleep(3600))
        await peer.send(fr.open_frame(1, {}))
        await peer.send(fr.credit_frame(1, fr.MAX_CREDIT))
        assert (await task)[0] == CLOSE_PROTOCOL
    run(go())


def test_opens_beyond_the_limit_are_refused_and_the_link_stays():
    async def go():
        link, peer, task = await raw_peer(link_odd=False, on_open=lambda s: asyncio.sleep(3600),
                                          max_streams=3)
        for i in range(5):
            await peer.send(fr.open_frame(1 + 2 * i, {}))
        await asyncio.sleep(0.01)
        assert len(link.streams) == 3
        resets = [await next_frame(peer) for _ in range(2)]
        assert [(f.kind, f.stream, fr.reset_reason(f)[0]) for f in resets] == \
            [(fr.RESET, 7, fr.R_REFUSED), (fr.RESET, 9, fr.R_REFUSED)]
        assert not link.closed
        await link.close()
    run(go())


def test_an_open_flood_from_a_peer_that_does_not_read_is_cut():
    async def go():
        # The peer opens streams on the hub (each refused with a RESET) and never reads: the
        # RESETs pile up behind a full transport until the link gives up on the peer.
        link, peer, task = await raw_peer(link_odd=True, depth=4, max_control=32)
        with pytest.raises(TransportClosed):
            for i in range(10_000):
                await peer.send(fr.open_frame(2 + 2 * i, {}))
        code, reason = await task
        assert code == CLOSE_PROTOCOL and "not reading" in reason
        assert len(link._ctl) == 0
    run(go())


def test_an_open_cancelled_before_it_went_out_never_reaches_the_peer():
    async def go():
        link, peer, task = await raw_peer(link_odd=True, depth=1)   # the peer reads nothing yet
        first = await link.open({"n": 1})                    # fills the peer's one-message queue
        second = asyncio.ensure_future(link.open({"n": 2}))  # the writer is stuck sending this one
        third = asyncio.ensure_future(link.open({"n": 3}))   # still queued behind it
        await asyncio.sleep(0.01)
        third.cancel()
        second.cancel()
        await asyncio.sleep(0.01)
        got = [await next_frame(peer) for _ in range(3)]
        assert [(f.kind, f.stream) for f in got] == [(fr.OPEN, 1), (fr.OPEN, 3), (fr.RESET, 3)]
        await asyncio.sleep(0.01)
        assert peer._inbox.empty()                           # nothing ever names stream 5
        assert [s.id for s in link.streams] == [first.id]
        await link.close()
    run(go())


def test_close_does_not_hang_on_a_handler_that_ignores_cancel(monkeypatch):
    import panescope.hub.link as link_mod
    monkeypatch.setattr(link_mod, "GRACE", 0.05)
    finished = asyncio.Event()
    async def stubborn(s):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(0.5)                         # swallows the cancel, keeps going a while
        finished.set()
    async def go():
        hub, member, tasks = await pair(on_open=stubborn)
        await hub.open({})
        await asyncio.sleep(0.01)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await member.close()
        assert loop.time() - t0 < 0.4                        # GRACE, not the handler's 0.5 s
        assert not finished.is_set()
        await asyncio.gather(*tasks)
        await finished.wait()                                # let it end before asyncio.run does
    run(go())


# --- the writer, the reader and the inbox at the edges ---------------------------------

async def _blocked(op, link):
    """Start ``op`` so that its frame is the one the writer is stuck sending (the peer's queue
    holds one message and the peer reads nothing)."""
    first = await link.open({"n": 1})                    # fills the peer's one-message queue
    if op == "send":
        job = asyncio.ensure_future(first.send(b"x" * 100))
    elif op == "end":
        job = asyncio.ensure_future(first.end())
    else:
        job = asyncio.ensure_future(link.open({"n": 2}))
    await asyncio.sleep(0.02)
    assert not job.done() and not link._data             # popped by the writer, in transport.send
    return job


@pytest.mark.parametrize("op", ["send", "end", "open"])
@pytest.mark.parametrize("how", ["close", "peer-close"])
def test_a_frame_in_flight_when_the_link_closes_does_not_hang_its_sender(op, how):
    async def go():
        link, peer, task = await raw_peer(link_odd=True, depth=1)
        job = await _blocked(op, link)
        if how == "close":
            await link.close(1001, "removed")
        else:
            await peer.close(1006, "gone")
        with pytest.raises(StreamReset) as e:
            await asyncio.wait_for(job, 2)
        assert e.value.code == fr.R_LINK
        await asyncio.wait_for(task, 2)
    run(go())


@pytest.mark.parametrize("how", ["reset", "close", "peer-reset"])
def test_buffered_data_is_not_handed_out_after_a_reset_or_close(how):
    async def go():
        link, peer, task = await raw_peer(link_odd=True)
        s = await link.open({"kind": "terminal"})
        f = await next_frame(peer)
        for _ in range(5):
            await peer.send(fr.data_frame(f.stream, b"secret-output"))
        await asyncio.sleep(0.02)
        assert s._inbox                                  # buffered, nobody read it yet
        if how == "reset":
            s.reset()
        elif how == "close":
            await link.close(1001, "removed")
        else:
            await peer.send(fr.reset_frame(f.stream, fr.R_CANCEL))
            await asyncio.sleep(0.02)
        with pytest.raises(StreamReset):
            await s.recv()
        await link.close()
    run(go())


def test_data_buffered_before_a_plain_end_is_still_delivered():
    async def go():
        link, peer, task = await raw_peer(link_odd=True)
        s = await link.open({"kind": "x"})
        f = await next_frame(peer)
        for i in range(5):
            await peer.send(fr.data_frame(f.stream, b"part%d " % i))
        await peer.send(fr.end_frame(f.stream))
        await asyncio.sleep(0.02)
        assert await read_all(s) == b"part0 part1 part2 part3 part4 "
        await link.close()
    run(go())


def test_tiny_frames_do_not_multiply_the_memory_a_slow_reader_holds():
    import sys
    async def go():
        link, peer, task = await raw_peer(link_odd=True)
        s = await link.open({"kind": "download"})        # nobody reads it
        f = await next_frame(peer)
        for _ in range(W // 2):                          # the whole window in 2-byte frames
            await peer.send(fr.data_frame(f.stream, b"ab"))
        await asyncio.sleep(0.02)
        assert not link.closed and s._recv_allow == 0
        assert len(s._inbox) <= 2 * W // fr.MAX_DATA + 1
        held = sys.getsizeof(s._inbox) + sum(sys.getsizeof(c) for c in s._inbox)
        assert held < 1.5 * W                            # about one window, not 30 of them
        got = bytearray()
        while len(got) < W:
            got += await s.recv()
        assert bytes(got) == b"ab" * (W // 2)
        await link.close()
    run(go(), timeout=60)


class _SlowCloseNews:
    """A transport end whose reader learns of the close a moment after its writer does."""

    def __init__(self, inner):
        self.inner = inner

    async def send(self, data):
        await self.inner.send(data)

    async def recv(self):
        try:
            return await self.inner.recv()
        except TransportClosed:
            await asyncio.sleep(0.05)
            raise

    async def close(self, code=1000, reason=""):
        await self.inner.close(code, reason)


def test_run_reports_the_peers_close_code_when_the_writer_saw_the_close_first():
    async def talk(s):
        while True:
            await s.send(b"o" * 1000)
    async def go():
        a, b = memory_pair(depth=2)                      # the hub side reads nothing
        member = Link(_SlowCloseNews(b), odd=False, on_open=talk, window=W)
        task = asyncio.ensure_future(member.run())
        await a.send(fr.open_frame(1, {"kind": "terminal"}))
        await asyncio.sleep(0.05)                        # the member's writer is stuck sending
        await a.close(1001, "removed")
        assert await asyncio.wait_for(task, 2) == (1001, "removed")
        assert member.close_reason == (1001, "removed")
    run(go())


class _StuckClose:
    """A transport whose close never returns until released."""

    def __init__(self):
        self.release = asyncio.Event()

    async def send(self, data):
        await asyncio.sleep(3600)

    async def recv(self):
        await asyncio.sleep(3600)

    async def close(self, code=1000, reason=""):
        await self.release.wait()


def test_a_close_cancelled_while_the_transport_closes_leaves_no_later_caller_waiting():
    async def go():
        t = _StuckClose()
        link = Link(t, odd=True)
        first = asyncio.ensure_future(link.close(1001, "removed"))
        await asyncio.sleep(0.01)                        # first is inside transport.close
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(link.close(), 1)          # returns: the first call is through
        assert link.closed and link.close_reason == (1001, "removed")
    run(go())
