"""The member's link client: one outbound connection, the stored hub key as the only one it accepts,
reconnects with a growing, capped pause, stops after ``leave`` or a removal (and the keys are gone),
and, over real TLS against a real hub, the join and the link end to end."""
import asyncio
import contextlib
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
    return mc.MemberClient(store, gated(app or Recorder()), connect=fake.connect, **kw)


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
        await until(lambda: task.done())               # the keys are gone: the client returns, dials no more
        assert c.state == "removed" and c.attempts == 1
        assert store.load() is None and not (tmp_path / "member" / "key.pem").exists()
    run(go())


def test_a_removal_whose_keys_cannot_be_deleted_is_recorded_and_never_dials_again(tmp_path, monkeypatch):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))

    def broken(*_):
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

        async def flaky(joined, stamp):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("a bug")
            return await real(joined, stamp)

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
        await until(lambda: task.done(), 2)            # no join left: the client returns
        assert c.state == "not joined" and store.load() is None and task.result() is None
        assert not (tmp_path / "member" / "key.pem").exists()
    run(go())


def test_a_join_for_another_hub_than_the_pin_is_not_used(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key), hub="https://other.example.org")
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake, pin=HUB)
        task = asyncio.ensure_future(c.run())
        await asyncio.sleep(0.3)
        assert c.attempts == 0 and c.state == "pinned" and fake.urls == []
        st = store.status()
        assert st["state"] == "pinned" and "[member] hub in panescope.toml is https://hub.example.org, but this " \
            "machine joined https://other.example.org: no link runs" in st["detail"], st
        store.clear()                                  # leave, and join the pinned hub: it links at once
        key2 = hs.generate()
        fake.known.add(hs.public_raw(key2))
        store.save(key2, HUB, "labbox", hs.public_raw(fake.key), None)
        await until(lambda: c.state == "online", 2)
        assert fake.urls == ["wss://hub.example.org/hub/link"]
        task.cancel()
    run(go())


def test_without_a_pin_the_stored_join_alone_says_where_to_link(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key), hub="https://other.example.org:8765")
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake)
        task = asyncio.ensure_future(c.run())
        await until(lambda: c.state == "online")
        assert fake.urls == ["wss://other.example.org:8765/hub/link"]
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
            c = mc.MemberClient(store, gated(app), poll=0.05)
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


# --- a pause cut short, a join while dialling -----------------------------------------------

def test_a_new_join_cuts_the_pause_short(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(hs.generate()))   # old keys: the handshake fails
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake, min_pause=30.0, max_pause=300.0)
        task = asyncio.ensure_future(c.run())
        await until(lambda: c.pauses)                  # refused, now in a pause of 22.5 to 30 s
        assert fake.links == [] and c.state == "offline"
        store.clear()                                  # `panescope leave`, then `panescope join` again
        key2 = hs.generate()
        fake.known.add(hs.public_raw(key2))
        store.save(key2, HUB, "labbox", hs.public_raw(fake.key), None)
        t0 = time.monotonic()
        await until(lambda: c.state == "online", 3)
        assert time.monotonic() - t0 < 1.0 and c.woken == 1 and c.attempts == 2
        await fake.link.close(1000, "hub restart")     # the next failure starts from the shortest pause
        await until(lambda: len(c.pauses) == 2)
        assert c.pauses[-1] <= 30.0
        task.cancel()
    run(go())


def test_a_leave_during_the_pause_ends_the_client_at_once(tmp_path):
    fake = FakeHub(set())
    store, _ = joined_store(tmp_path, hs.public_raw(fake.key))        # the hub does not know this key

    async def go():
        c = a_client(store, fake, min_pause=30.0)
        task = asyncio.ensure_future(c.run())
        await until(lambda: c.pauses)
        store.clear()
        await until(lambda: task.done(), 1)
        assert c.state == "not joined" and c.attempts == 1
    run(go())


def test_a_new_join_while_dialling_drops_that_attempt(tmp_path):
    fake = FakeHub(set())
    store, _ = joined_store(tmp_path, hs.public_raw(fake.key), hub="https://gone.example.org")
    dialled = []

    async def connect(url, ctx):
        dialled.append(url)
        if "gone" in url:
            await asyncio.sleep(3600)                  # a hub that never answers (up to the open timeout)
        return await fake.connect(url, ctx)

    async def go():
        c = mc.MemberClient(store, gated(Recorder()), connect=connect, min_pause=0.02, max_pause=0.16, poll=0.05)
        task = asyncio.ensure_future(c.run())
        await until(lambda: dialled)
        store.clear()
        key2 = hs.generate()
        fake.known.add(hs.public_raw(key2))
        store.save(key2, HUB, "labbox", hs.public_raw(fake.key), None)
        await until(lambda: c.state == "online", 2)
        assert dialled == ["wss://gone.example.org/hub/link", "wss://hub.example.org/hub/link"]
        task.cancel()
    run(go())


def test_a_join_is_never_replaced(tmp_path):
    from panescope.member.state import AlreadyJoined
    store, key = joined_store(tmp_path, hs.public_raw(hs.generate()))
    before = (tmp_path / "member" / "key.pem").read_bytes(), (tmp_path / "member" / "hub.json").read_bytes()
    with pytest.raises(AlreadyJoined):
        store.save(hs.generate(), "https://other.example.org", "x", hs.public_raw(hs.generate()), None)
    assert ((tmp_path / "member" / "key.pem").read_bytes(), (tmp_path / "member" / "hub.json").read_bytes()) == before


def test_only_the_join_command_stores_a_join():
    """Nothing the link serves or the client runs writes a join: ``MemberStore.save`` is called from
    ``member/join.py`` alone (the ``panescope join`` command), and the stream handler never touches the store."""
    import ast
    import pathlib
    import panescope
    root = pathlib.Path(panescope.__file__).parent
    callers = set()
    for f in root.rglob("*.py"):
        if "web" in f.relative_to(root).parts:
            continue
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "save" \
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "store":
                callers.add(str(f.relative_to(root)))
    assert callers == {"member/join.py"}, callers
    assert "state" not in (root / "member" / "serve.py").read_text().split("import", 1)[1].split("\n\n", 1)[0]


# --- the app's lifespan: a stored join turns the role on --------------------------------------

def _app(tmp_path, monkeypatch, extra=""):
    from panescope.main import create_app
    cfg = tmp_path / "panescope.toml"
    cfg.write_text(f'{extra}[paths]\nstate_dir = "{tmp_path / "s"}"\n')
    monkeypatch.setenv("PANESCOPE_CONFIG", str(cfg))
    config.reload()
    return create_app(Settings(SECRET, ORIGIN))


def _wait(cond, timeout=5.0):
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < timeout, "condition not met in time"
        time.sleep(0.02)


HEADERS = {"X-Panescope-Secret": SECRET, "X-Auth-Email": "a@example.org"}


def test_without_a_join_the_lifespan_starts_no_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from panescope.member import MemberWatch
    dialled = []

    async def connect(url, ctx):
        dialled.append(url)
        raise OSError("no network in this test")
    monkeypatch.setattr(mc, "ws_connect", connect)
    try:
        app = _app(tmp_path, monkeypatch, '[member]\nrefuse = ["code"]\n')
        with TestClient(app) as tc:
            w = app.state.member_watch
            assert isinstance(w, MemberWatch) and w.app is app and w.pin is None and w.refuse == ["code"]
            assert w.store.root == tmp_path / "s" / "member"
            time.sleep(1.5)                                                   # a poll or two
            assert w.client is None and w.runs == 0 and dialled == []
            assert not (tmp_path / "s" / "member").exists()                   # looked at, never created
            assert tc.get("/api/health", headers=HEADERS).status_code == 200  # the panel itself as before
    finally:
        config.reload()


def test_a_join_stored_while_the_panel_runs_links_without_a_restart(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    fake = FakeHub(set())
    monkeypatch.setattr(mc, "ws_connect", lambda url, ctx: fake.connect(url, ctx))
    try:
        app = _app(tmp_path, monkeypatch, '[member]\nrefuse = ["code"]\n')    # no [member] hub
        with TestClient(app):
            w = app.state.member_watch
            store = MemberStore(tmp_path / "s" / "member")                  # `panescope join`, another process
            key = hs.generate()
            fake.known.add(hs.public_raw(key))
            t0 = time.monotonic()
            store.save(key, HUB, "labbox", hs.public_raw(fake.key), None)
            _wait(lambda: w.client is not None and w.client.state == "online")
            assert time.monotonic() - t0 < 3.0, time.monotonic() - t0
            assert w.client.refuse == {"code"} and w.client.app is app and fake.urls == [
                "wss://hub.example.org/hub/link"]
            link = fake.link
            assert mj.leave(store)[0] is True                               # `panescope leave`
            _wait(lambda: link.closed and w.client is None)
            assert not (tmp_path / "s" / "member" / "key.pem").exists() and w.runs == 1
            key2 = hs.generate()                                            # and a new join, still no restart
            fake.known.add(hs.public_raw(key2))
            store.save(key2, HUB, "labbox", hs.public_raw(fake.key), None)
            _wait(lambda: w.client is not None and w.client.state == "online")
            assert w.runs == 2 and len(fake.links) == 2
    finally:
        config.reload()


def test_a_panel_started_with_a_join_links_and_the_pin_is_kept(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    fake = FakeHub(set())
    monkeypatch.setattr(mc, "ws_connect", lambda url, ctx: fake.connect(url, ctx))
    store = MemberStore(tmp_path / "s" / "member")
    key = hs.generate()
    fake.known.add(hs.public_raw(key))
    store.save(key, HUB, "labbox", hs.public_raw(fake.key), None)
    try:
        app = _app(tmp_path, monkeypatch, f'[member]\nhub = "{HUB}"\n')       # a pin that agrees
        with TestClient(app):
            w = app.state.member_watch
            _wait(lambda: w.client is not None and w.client.state == "online")
        app = _app(tmp_path, monkeypatch, '[member]\nhub = "https://other.example.org"\n')
        with TestClient(app):
            w = app.state.member_watch
            _wait(lambda: w.client is not None and w.client.state == "pinned")
            time.sleep(0.5)
            assert len(fake.urls) == 1 and w.client.attempts == 0
            assert "but this machine joined https://hub.example.org: no link runs" in store.status()["detail"]
    finally:
        config.reload()


# --- a removal deletes the join it was announced for, never a newer one -------------------------

def test_clear_with_a_stamp_deletes_only_that_join(tmp_path):
    hub_key = hs.public_raw(hs.generate())
    store, _ = joined_store(tmp_path, hub_key)
    old = store.stamp()
    assert store.clear() is True                                       # `panescope leave`
    key_b = hs.generate()
    store.save(key_b, "https://b.example.org", "labbox", hub_key, None)  # `panescope join <hub B>`
    assert store.clear(old) is False                                   # the removal of the first join
    assert store.load().hub == "https://b.example.org"                 # B's join is still there
    assert store.clear(("unreadable",)) is False and store.load() is not None
    assert store.clear(store.stamp()) is True and store.load() is None
    assert store.clear(old) is False                                   # nothing stored: nothing to do


def test_a_removal_arriving_after_a_leave_and_a_new_join_keeps_the_new_join(tmp_path):
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))

    async def go():
        c = a_client(store, fake, poll=30.0)           # the client does not notice the change before the removal
        task = asyncio.ensure_future(c.run())
        await until(lambda: fake.link is not None)
        link = fake.link
        assert mj.leave(MemberStore(tmp_path / "member"))[0] is True     # `panescope leave`, another process
        key_b = hs.generate()
        fake.known.add(hs.public_raw(key_b))
        MemberStore(tmp_path / "member").save(key_b, HUB, "labbox", hs.public_raw(fake.key), None)   # a new join
        await link.close(CLOSE_GONE, REMOVED)          # the old link's removal, arriving now
        await until(lambda: len(fake.links) == 2 and c.state == "online")   # links again, with the new key
        got = store.load()
        assert got is not None and hs.public_raw(got.key) == hs.public_raw(key_b)
        assert not task.done()
        task.cancel()
    run(go())


# --- an odd member folder: no spin, logged once, doctor says why --------------------------------

def _watch(store, seconds=0.6, poll=0.05, connect=None):
    """Run a MemberWatch for ``seconds``; the watch (``runs``: clients started)."""
    from panescope.member import MemberWatch
    dialled = []

    async def refuse(url, ctx):
        dialled.append(url)
        raise OSError("no network in this test")

    async def go():
        w = MemberWatch(store, gated(Recorder()), poll=poll, connect=connect or refuse,
                        min_pause=0.02, max_pause=0.16)
        task = asyncio.ensure_future(w.run())
        await asyncio.sleep(seconds)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        w.dialled = dialled
        return w
    return run(go())


def _folder(tmp_path):
    d = tmp_path / "member"
    d.mkdir(mode=0o700)
    return d


@pytest.mark.parametrize("form", ["empty", "key.pem a symlink", "key.pem a folder", "key.pem too large"])
def test_without_hub_json_no_client_starts_whatever_key_pem_is(tmp_path, form):
    from panescope.hub.store import MAX_FILE
    d = _folder(tmp_path)
    if form == "key.pem a symlink":
        (d / "key.pem").symlink_to("/etc/passwd")
    elif form == "key.pem a folder":
        (d / "key.pem").mkdir()
    elif form == "key.pem too large":
        (d / "key.pem").write_bytes(b"x" * (MAX_FILE + 1))
        (d / "key.pem").chmod(0o600)
    store = MemberStore(d)
    assert store.has_join() is False
    w = _watch(store)
    assert w.runs == 0 and w.dialled == [], w.runs


@pytest.mark.parametrize("form", ["mode 0755", "a symlink"])
def test_a_folder_that_cannot_be_used_is_no_join_and_is_logged_once(tmp_path, form, caplog):
    hub_key = hs.public_raw(hs.generate())
    real, _ = joined_store(tmp_path / "real", hub_key)            # a whole join inside, still not used
    if form == "mode 0755":
        real.root.chmod(0o755)
        store = real
    else:
        (tmp_path / "member").symlink_to(real.root)
        store = MemberStore(tmp_path / "member")
    with caplog.at_level("ERROR", logger="panescope.member"):
        w = _watch(store)
    said = [r for r in caplog.records if "cannot be used, no link runs" in r.getMessage()]
    assert w.runs == 0 and w.dialled == [] and len(said) == 1, (w.runs, len(said))


@pytest.mark.parametrize("form", ["hub.json a folder", "hub.json a symlink"])
def test_a_hub_json_that_cannot_be_read_starts_one_client_that_waits(tmp_path, form, caplog):
    hub_key = hs.public_raw(hs.generate())
    elsewhere, _ = joined_store(tmp_path / "other", hub_key)
    d = _folder(tmp_path)
    if form == "hub.json a folder":
        (d / "hub.json").mkdir()
    else:
        (d / "hub.json").symlink_to(elsewhere.root / "hub.json")
    with caplog.at_level("ERROR", logger="panescope.member"):
        w = _watch(MemberStore(d))
    said = [r for r in caplog.records if "cannot be read" in r.getMessage()]
    assert w.runs == 1 and w.dialled == [] and len(said) == 1, (w.runs, len(said))


def test_a_status_json_that_cannot_be_written_does_not_stop_the_link(tmp_path, monkeypatch):
    from panescope.cli import doctor
    fake = FakeHub(set())
    store, key = joined_store(tmp_path, hs.public_raw(fake.key))
    fake.known.add(hs.public_raw(key))
    (tmp_path / "member" / "status.json").mkdir()
    w = _watch(store, seconds=0.8, connect=fake.connect)
    assert w.runs == 1 and len(fake.links) == 1, (w.runs, len(fake.links))
    monkeypatch.setattr("panescope.member.store_from_config", lambda: store)
    monkeypatch.setattr(config, "value", lambda k, *a, **kw: [] if k == "member.refuse" else None)
    check = doctor._member_check()
    assert check["status"] == "warn" and "status.json" in check["detail"], check


def test_doctor_names_a_key_left_in_a_form_that_cannot_be_used(tmp_path, monkeypatch):
    from panescope.cli import doctor
    d = _folder(tmp_path)
    (d / "key.pem").mkdir()
    monkeypatch.setattr("panescope.member.store_from_config", lambda: MemberStore(d))
    monkeypatch.setattr(config, "value", lambda k, *a, **kw: [] if k == "member.refuse" else None)
    check = doctor._member_check()
    assert check["status"] == "warn" and "no join is stored" in check["detail"] and "key.pem" in check["detail"], check
    (d / "key.pem").rmdir()
    assert doctor._member_check() is None                              # an empty folder: nothing to say


@pytest.mark.parametrize("how", ["returns", "raises"])
def test_the_watch_waits_a_poll_before_it_starts_a_client_again(tmp_path, monkeypatch, how, caplog):
    store, _ = joined_store(tmp_path, hs.public_raw(hs.generate()))

    async def at_once(self):
        if how == "raises":
            raise RuntimeError("a bug")
    monkeypatch.setattr(mc.MemberClient, "run", at_once)
    with caplog.at_level("ERROR", logger="panescope.member"):
        w = _watch(store, seconds=0.6, poll=0.05)
    assert 1 <= w.runs <= 14, w.runs                                    # about 0.6 s / 0.05 s, never thousands
    if how == "raises":
        assert sum("the link client failed" in r.getMessage() for r in caplog.records) == 1
