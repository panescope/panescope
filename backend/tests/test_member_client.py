"""The member's link client: one outbound connection, the stored hub key as the only one it accepts,
reconnects with a growing, capped pause, stops after ``leave`` or a removal (and the keys are gone),
and, over real TLS against a real hub, the join and the link end to end."""
import asyncio
import io
import json
import socket
import ssl
import time
from types import SimpleNamespace

import pytest
import uvicorn

from panescope import config, wscap
from panescope.config import Settings
from panescope.hub import CLOSE_GONE, CLOSE_POLICY, HandshakeError, Link, hub_handshake, memory_pair
from panescope.hub import handshake as hs
from panescope.hub.frames import MAX_FRAME
from panescope.hub.registry import REMOVED, UNREADABLE
from panescope.member import client as mc
from panescope.member import join as mj
from panescope.member import net
from panescope.member.state import MemberStore
from panescope.security import GateMiddleware
from tests.conftest import ORIGIN, SECRET
from tests.test_member_serve import Recorder, header, read_head

HUB = "https://hub.example.org"


def gated(asgi):
    return SimpleNamespace(middleware_stack=GateMiddleware(asgi, settings=Settings(SECRET, ORIGIN), hub=False))


class FakeHub:
    """A hub in the test's loop: ``connect`` hands the client one end of a memory pair and runs the hub's
    handshake and link on the other."""

    def __init__(self, known: set[bytes], key=None):
        self.key = key or hs.generate()
        self.known = known
        self.links: list[Link] = []
        self.refused = 0
        self.urls = []

    async def connect(self, url, ctx):
        assert isinstance(ctx, ssl.SSLContext) and ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
        self.urls.append(url)
        a, b = memory_pair()
        asyncio.ensure_future(self._serve(a))
        return b

    async def _serve(self, t):
        try:
            await hub_handshake(t, key=self.key, version="0.2.0", lookup=lambda k: "m" if k in self.known else None)
        except HandshakeError as e:
            self.refused += 1
            await t.close(CLOSE_POLICY, e.code)
            return
        link = Link(t, odd=True)
        self.links.append(link)
        await link.run()

    @property
    def link(self):
        return self.links[-1] if self.links and not self.links[-1].closed else None


async def until(cond, timeout=5.0):
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < timeout, "condition not met in time"
        await asyncio.sleep(0.01)


def joined_store(tmp_path, hub_key, hub=HUB):
    store = MemberStore(tmp_path / "member")
    key = hs.generate()
    store.save(key, hub, "labbox", hub_key, None)
    return store, key


def a_client(store, fake, app=None, **kw):
    kw = {"min_pause": 0.02, "max_pause": 0.16, "poll": 0.05, "stable": 30.0, **kw}
    return mc.MemberClient(store, gated(app or Recorder()), hub=HUB, connect=fake.connect, **kw)


def run(coro, timeout=30):
    return asyncio.run(asyncio.wait_for(coro, timeout))


def test_the_client_links_and_serves_the_hubs_streams(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))
    app = Recorder()

    async def go():
        c = a_client(store, fake, app)
        task = asyncio.ensure_future(c.run())
        await until(lambda: fake.link is not None)
        assert fake.urls == ["wss://hub.example.org/hub/link"]
        async with await fake.link.open(header(path="/api/whoami")) as s:
            await s.end()
            head, rest = await read_head(s)
            body = rest + b"".join([x async for x in s])
        assert head["status"] == 200
        assert json.loads(body)["state"]["identity"] == "hub:hub.example.org/alice@example.org"
        assert c.state == "online" and store.status()["state"] == "online"
        task.cancel()
    run(go())


def test_a_hub_with_another_key_is_refused_and_the_pause_grows_to_its_cap(tmp_path):
    fake = FakeHub(set())                              # the hub that answers is not the one of the join
    store, key = joined_store(tmp_path, hs.public_raw(hs.generate()))
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake)
        task = asyncio.ensure_future(c.run())
        await asyncio.sleep(1.2)
        task.cancel()
        assert fake.links == []                        # no link: the handshake failed on the hub's signature
        assert 5 <= c.attempts <= 14, c.attempts       # no spin: about 1.2 s of 0.02, 0.04, ... 0.16 pauses
        assert max(c.pauses) <= 0.16 and c.pauses[-1] >= 0.16 * 0.75
        assert all(b >= a * 0.75 for a, b in zip(c.pauses, c.pauses[1:]))
        assert store.status()["state"] == "offline"
    run(go())


def test_a_refused_key_does_not_spin(tmp_path):
    fake = FakeHub(set())                              # the hub no longer knows this member's key
    store, _ = joined_store(tmp_path, hs.public_raw(fake.key))

    async def go():
        c = a_client(store, fake)
        task = asyncio.ensure_future(c.run())
        await asyncio.sleep(1.2)
        task.cancel()
        assert c.attempts - fake.refused in (0, 1) and c.attempts <= 14     # the last one may be in flight
        assert store.load() is not None                # an unauthenticated refusal keeps the keys
    run(go())


def test_removal_deletes_the_keys_and_stops_the_client(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake)
        task = asyncio.ensure_future(c.run())
        await until(lambda: fake.link is not None)
        await fake.link.close(CLOSE_GONE, REMOVED)
        await until(lambda: c.state == "removed")
        assert store.load() is None and not (tmp_path / "member" / "key.pem").exists()
        n = c.attempts
        await asyncio.sleep(0.3)
        assert c.attempts == n                          # it dials no more
        task.cancel()
    run(go())


def test_a_removal_whose_keys_cannot_be_deleted_is_recorded_and_never_dials_again(tmp_path, monkeypatch):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))

    def broken():
        raise OSError("read-only file system")

    async def go():
        c = a_client(store, fake)
        monkeypatch.setattr(store, "clear", broken)
        task = asyncio.ensure_future(c.run())
        await until(lambda: fake.link is not None)
        await fake.link.close(CLOSE_GONE, REMOVED)
        await until(lambda: fake.link is None)
        await asyncio.sleep(0.3)                       # many polls: a client that forgot the removal dials now
        assert len(fake.links) == 1 and fake.refused == 0 and c.attempts == 1 and not task.done()
        st = store.status()
        assert c.state == "removed" and st["state"] == "removed" and "could not be deleted" in st["detail"], st
        n = c.attempts
        monkeypatch.undo()
        store.clear()                                  # `panescope leave`, then a new join
        key2 = hs.generate()
        fake.known.add(hs.public_raw(key2))
        store.save(key2, HUB, "labbox", hs.public_raw(fake.key), None)
        await until(lambda: c.attempts > n and c.state == "online")
        task.cancel()
    run(go())


def test_an_unexpected_failure_is_logged_recorded_and_the_client_keeps_trying(tmp_path, monkeypatch, caplog):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))
    calls = []

    async def go():
        c = a_client(store, fake)
        real = c._once

        async def flaky(joined):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("a bug")
            return await real(joined)

        c._once = flaky
        task = asyncio.ensure_future(c.run())
        await until(lambda: fake.link is not None)
        assert c.state == "online" and not task.done()
        task.cancel()
    with caplog.at_level("ERROR", logger="panescope.member"):
        run(go())
    assert any("the link client failed" in r.getMessage() for r in caplog.records)


def test_doctor_reports_a_failed_attempt_and_a_removal_it_could_not_finish(tmp_path, monkeypatch):
    from panescope.cli import doctor
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    monkeypatch.setattr("panescope.member.store_from_config", lambda: store)
    monkeypatch.setattr(config, "value", lambda k, *a, **kw: HUB if k == "member.hub" else
                        ([] if k == "member.refuse" else None))
    for state, detail in (("offline", "the link client failed: RuntimeError: a bug"),
                          ("removed", "the hub removed this machine, but its keys could not be deleted (x)")):
        store.write_status(state, detail)
        check = doctor._member_check()
        assert check["status"] == "warn" and detail in check["detail"], check


@pytest.mark.parametrize("code, reason", [(CLOSE_GONE, UNREADABLE), (CLOSE_GONE, "replaced by a new connection"),
                                          (1000, REMOVED), (CLOSE_GONE, "the hub is stopping")])
def test_other_closes_keep_the_keys_and_reconnect(tmp_path, code, reason):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake)
        task = asyncio.ensure_future(c.run())
        await until(lambda: fake.link is not None)
        await fake.link.close(code, reason)
        await until(lambda: len(fake.links) == 2 and fake.link is not None)
        assert store.load() is not None
        task.cancel()
    run(go())


def test_leave_closes_the_link_and_stops_dialling(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake)
        task = asyncio.ensure_future(c.run())
        await until(lambda: fake.link is not None)
        link = fake.link
        assert mj.leave(MemberStore(tmp_path / "member"))[0] is True     # `panescope leave`, another process
        await until(lambda: link.closed, 2)
        n = c.attempts
        await asyncio.sleep(0.3)
        assert c.attempts == n and store.load() is None
        task.cancel()
    run(go())


def test_a_join_for_another_hub_is_not_used(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key), hub="https://other.example.org")
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake)
        task = asyncio.ensure_future(c.run())
        await asyncio.sleep(0.3)
        assert c.attempts == 0 and c.state == "not joined"
        task.cancel()
    run(go())


def test_the_link_sends_no_browser_header_and_caps_messages(monkeypatch):
    seen = {}

    async def connect(url, **kw):
        seen.update(kw, url=url)
        return object()
    import websockets.asyncio.client as wac
    monkeypatch.setattr(wac, "connect", connect)
    asyncio.run(mc.ws_connect("wss://hub.example.org/hub/link", net.client_context(None)))
    assert seen["max_size"] == MAX_FRAME and seen["compression"] is None
    assert not {"origin", "additional_headers", "extra_headers"} & set(seen)


# --- over real TLS against a real hub (standalone, its own CA pinned by the invite) ------------

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def real_hub(tmp_path, monkeypatch):
    from panescope import tls, tlsctx
    from panescope.cli import cert, serve
    from panescope.hub import server as hub_server
    from panescope.main import create_app
    port = free_port()
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[auth]\nmode = "standalone"\n[hub]\nenabled = true\n'
                   f'[paths]\nstate_dir = "{tmp_path / "hubstate"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    monkeypatch.setenv("PANESCOPE_ALLOWED_ORIGIN", f"https://localhost:{port}")
    config.reload()
    q = io.StringIO()
    cert.init(out=q)
    cert.server([], out=q)
    app = create_app(Settings("", f"https://localhost:{port}", "standalone"), google=None)
    http, ws = tls.protocol_classes()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="critical",
                                           lifespan="off", http=http, ws=ws,
                                           ssl_context_factory=tlsctx.uvicorn_factory(),
                                           ws_max_size=serve.WS_MAX_SIZE))
    yield SimpleNamespace(app=app, server=server, port=port, invite=lambda name: hub_server.new_invite(
        app.state.hub.store, name)[0])
    config.reload()


async def serving(server):
    task = asyncio.ensure_future(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    return task


def test_join_and_link_over_real_tls(real_hub, tmp_path):
    hub = real_hub.app.state.hub
    store = MemberStore(tmp_path / "member")
    app = Recorder()

    async def go():
        task = await serving(real_hub.server)
        try:
            text = real_hub.invite("labbox")
            res = await asyncio.to_thread(mj.join, text, store)
            assert res.joined.name == "labbox" and res.joined.ca.startswith("-----BEGIN CERTIFICATE-----")
            assert res.joined.hub_key == hub.store.public_key()
            with pytest.raises(mj.JoinError, match="already a member"):
                await asyncio.to_thread(mj.join, real_hub.invite("other"), store)
            c = mc.MemberClient(store, gated(app), hub=f"https://localhost:{real_hub.port}", poll=0.05)
            ct = asyncio.ensure_future(c.run())
            await until(lambda: hub.registry.get("labbox") is not None, 10)
            async with await hub.registry.get("labbox").link.open(header(path="/api/files/list")) as s:
                await s.end()
                head, _ = await read_head(s)
            assert head["status"] == 200 and app.calls[0]["state"]["identity"].startswith("hub:localhost:")
            await hub.registry.remove("labbox")
            await until(lambda: c.state == "removed", 5)
            assert store.load() is None
            ct.cancel()
        finally:
            real_hub.server.should_exit = True
            await task
    run(go(), 60)


def test_tls_is_verified_against_the_pinned_ca(real_hub, tmp_path):
    from panescope.hub import invite as inv
    other = tmp_path / "other"

    async def go():
        task = await serving(real_hub.server)
        try:
            text = real_hub.invite("labbox")
            i = inv.parse(text)
            bad = inv.encode(inv.Invite(i.hub, i.code, i.key, hs.fingerprint(b"another CA")))
            with pytest.raises(mj.JoinError, match="CA the invite names"):
                await asyncio.to_thread(mj.join, bad, MemberStore(other))
            unpinned = inv.encode(inv.Invite(i.hub, i.code, i.key, None))    # the system's trust: refused
            with pytest.raises(mj.JoinError, match="verified TLS"):
                await asyncio.to_thread(mj.join, unpinned, MemberStore(other))
            assert MemberStore(other).load() is None
            assert real_hub.app.state.hub.store.invites() != []              # the code never left the member
            # the link verifies TLS too: without the hub's CA (the system's trust) it fails before anything is sent
            url = f"wss://localhost:{real_hub.port}/hub/link"
            with pytest.raises(ssl.SSLCertVerificationError):
                await mc.ws_connect(url, net.client_context(None))
            ca = await asyncio.to_thread(net.fetch_ca, i.hub, i.ca)
            t = await mc.ws_connect(url, net.client_context(ca))                            # with it: fine
            await t.close()
        finally:
            real_hub.server.should_exit = True
            await task
    run(go(), 60)


def test_the_apps_lifespan_runs_the_client_only_with_the_role(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from panescope.main import create_app
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'[member]\nhub = "{HUB}"\nrefuse = ["code"]\n[paths]\nstate_dir = "{tmp_path / "s"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    try:
        app = create_app(Settings(SECRET, ORIGIN))
        with TestClient(app) as tc:
            c = app.state.member
            assert isinstance(c, mc.MemberClient) and c.app is app and c.refuse == {"code"}
            assert c.store.root == tmp_path / "s" / "member"
            t0 = time.monotonic()
            while c.state != "not joined" and time.monotonic() - t0 < 5:
                time.sleep(0.02)
            assert c.state == "not joined" and c.attempts == 0
            r = tc.get("/api/health", headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "a@example.org"})
            assert r.status_code == 200                                     # the panel itself as before
    finally:
        config.reload()
