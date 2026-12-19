"""The hub's registry of open links: attach, replace, detach, removal, the watcher, versions."""
import asyncio

import pytest

from panescope.hub import CLOSE_GONE, Link, StreamReset, memory_pair
from panescope.hub import handshake as hs
from panescope.hub import registry as rg
from panescope.hub import store as st


@pytest.mark.parametrize("a, b, same", [
    ("0.2.0", "0.2.0", True), ("0.2.0", "0.2.9", True), ("0.2.0rc1", "0.2.3", True),
    ("0.2.0", "0.3.0", False), ("1.2.0", "0.2.0", False), ("0.2.0+local", "0.2.1.dev3", True),
    ("x", "0.2.0", False), ("0.2", "0.2.0", True), ("", "", False), (None, "0.2.0", False),
    ("0.20.0", "0.2.0", False),
])
def test_same_minor(a, b, same):
    assert rg.same_minor(a, b) is same


def _link():
    a, b = memory_pair()
    hub = Link(a, odd=True)
    member = Link(b, odd=False, on_open=None)
    return hub, member


async def _setup(tmp_path, name="labbox"):
    store = st.HubStore(tmp_path / "hub")
    k = hs.public_raw(hs.generate())
    m = store.join(store.invite(name), k, "0.2.0")
    return store, m


def test_attach_tracks_online_last_seen_and_version(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.5")
        hub, member = _link()
        runs = [asyncio.ensure_future(hub.run()), asyncio.ensure_future(member.run())]
        await reg.attach(m, "0.2.1", hub)
        on = reg.get("labbox")
        assert on.link is hub and on.version == "0.2.1"
        s, = [x for x in reg.status() if x["name"] == "labbox"]
        assert s["online"] and s["version"] == "0.2.1" and s["compatible"] and s["last_seen"] is not None
        assert store.get("labbox").version == "0.2.1"
        await reg.detach("labbox", hub)
        assert reg.get("labbox") is None
        s, = reg.status()
        assert not s["online"] and s["last_seen"] is not None
        await hub.close()
        await asyncio.gather(*runs)
    asyncio.run(go())


def test_update_needed_is_not_compatible(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.3.0")
        hub, member = _link()
        await reg.attach(m, "0.2.1", hub)
        s, = reg.status()
        assert s["online"] and not s["compatible"]
        await reg.close_all()
    asyncio.run(go())


def test_a_second_connect_replaces_the_first(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0")
        first, _ = _link()
        second, _ = _link()
        await reg.attach(m, "0.2.0", first)
        await reg.attach(m, "0.2.0", second)
        assert first.closed and first.close_reason[0] == CLOSE_GONE
        assert reg.get("labbox").link is second
        await reg.detach("labbox", first)                  # the old one's ending does not drop the new
        assert reg.get("labbox").link is second
        await reg.close_all()
        assert second.closed
    asyncio.run(go())


def test_remove_deletes_the_key_and_closes_the_link_and_its_streams_at_once(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0")
        a, b = memory_pair()
        hub = Link(a, odd=True)
        started = asyncio.Event()

        async def serve(stream):
            started.set()
            await asyncio.sleep(3600)
        member = Link(b, odd=False, on_open=serve)
        runs = [asyncio.ensure_future(hub.run()), asyncio.ensure_future(member.run())]
        await reg.attach(m, "0.2.0", hub)
        s = await hub.open({"kind": "term"})
        await started.wait()
        assert await reg.remove("labbox") is True
        assert hub.closed and hub.close_reason[0] == CLOSE_GONE
        with pytest.raises(StreamReset):
            await s.recv()
        assert store.by_key(m.key) is None and reg.get("labbox") is None
        await asyncio.wait_for(asyncio.gather(*runs), 5)
        assert member.closed
        assert await reg.remove("labbox") is False
    asyncio.run(go())


def test_attach_refuses_a_machine_removed_meanwhile(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0")
        store.remove("labbox")
        hub, _ = _link()
        with pytest.raises(rg.Gone):
            await reg.attach(m, "0.2.0", hub)
        assert hub.closed and reg.get("labbox") is None
    asyncio.run(go())


def test_the_watcher_closes_a_link_removed_by_another_process(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0", interval=0.05)
        hub, _ = _link()
        await reg.attach(m, "0.2.0", hub)
        watch = asyncio.ensure_future(reg.watch())
        st.HubStore(store.root).remove("labbox")            # the command's process
        for _ in range(100):
            if hub.closed:
                break
            await asyncio.sleep(0.02)
        assert hub.closed and hub.close_reason[0] == CLOSE_GONE and reg.get("labbox") is None
        watch.cancel()
    asyncio.run(go())


def test_the_watcher_closes_everything_when_the_list_breaks(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0")
        hub, _ = _link()
        await reg.attach(m, "0.2.0", hub)
        (store.root / st.MACHINES).write_text("broken")
        await reg.sweep()
        assert hub.closed and reg.get("labbox") is None
        assert hub.close_reason == (CLOSE_GONE, rg.UNREADABLE)   # not "removed": the member keeps its keys
    asyncio.run(go())


def test_a_real_removal_says_removed(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0")
        hub, _ = _link()
        await reg.attach(m, "0.2.0", hub)
        st.HubStore(store.root).remove("labbox")
        await reg.sweep()
        assert hub.close_reason == (CLOSE_GONE, rg.REMOVED) == (CLOSE_GONE, "removed")
    asyncio.run(go())


def test_the_watcher_keeps_a_listed_machine(tmp_path):
    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0")
        hub, _ = _link()
        await reg.attach(m, "0.2.0", hub)
        await reg.sweep()
        assert not hub.closed and reg.get("labbox").link is hub
        await reg.close_all()
    asyncio.run(go())


class _StuckClose:
    async def send(self, data):
        await asyncio.sleep(3600)

    async def recv(self):
        await asyncio.sleep(3600)

    async def close(self, code=1000, reason=""):
        await asyncio.sleep(3600)


def test_removal_does_not_wait_on_a_peer_that_holds_the_close(tmp_path, monkeypatch):
    monkeypatch.setattr(rg, "CLOSE_WAIT", 0.05)

    async def go():
        store, m = await _setup(tmp_path)
        reg = rg.Registry(store, "0.2.0")
        hub = Link(_StuckClose(), odd=True)
        await reg.attach(m, "0.2.0", hub)
        await asyncio.wait_for(reg.remove("labbox"), 2)
        assert hub.closed and reg.get("labbox") is None and store.by_key(m.key) is None
    asyncio.run(go())
