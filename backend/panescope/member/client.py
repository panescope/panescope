"""The member's link client: one outbound websocket to its hub, kept open.

Runs in the app's lifespan when ``[member] hub`` is set (``member/__init__.py``); without it nothing
here runs. It listens on no port: it dials ``wss://<hub>/hub/link`` with TLS verified
(``net.client_context``: the system's trust, or the hub's CA stored at the join), sends no
``Origin`` (the hub refuses a browser's headers on that route), caps messages at
``frames.MAX_FRAME``, and runs the handshake with the hub key stored at the join: no other key is
accepted, so streams come from that hub alone. Each stream the hub opens is served by
``serve.serve_stream``; the member opens none.

**Reconnect.** After a failed connect, a refused handshake or a lost link it waits and tries again,
the pause doubling from ``MIN_PAUSE`` up to ``MAX_PAUSE`` (with jitter); it starts again from
``MIN_PAUSE`` only after a link that stayed up ``STABLE`` seconds. So a hub that refuses this machine
(removed while it was off, or broken) is asked at most every ``MAX_PAUSE`` seconds.

**Leaving.** The client reads the join from disk (``state.MemberStore``) before every attempt and
every ``POLL`` seconds while linked: after ``panescope leave`` (another process) or a new join it
closes the link and stops dialling. When the hub closes the authenticated link as removed (code 1001,
``registry.REMOVED``), the client deletes the stored keys and stops. A join made for another hub than
``[member] hub`` is not used.

**Failures.** A removal whose keys cannot be deleted is recorded (``status.json``: ``removed``, with
why) and those keys are never dialled with again; ``panescope doctor`` reports it. Any other failure
of one attempt is logged, recorded as ``offline`` with its reason, and the client tries again after
its pause: it never ends silently while ``status.json`` says online.
"""
from __future__ import annotations

import asyncio
import logging
import random
import ssl
import time

from .. import __version__
from ..hub.frames import MAX_FRAME
from ..hub.handshake import HandshakeError, member_handshake
from ..hub.link import Link
from ..hub.registry import REMOVED
from ..hub.store import StoreError
from ..hub.transport import CLOSE_GONE, CLOSE_NORMAL, WebsocketsTransport
from . import net, serve
from .state import Joined, MemberStore

log = logging.getLogger("panescope.member")

MIN_PAUSE = 1.0
MAX_PAUSE = 300.0
STABLE = 60.0
POLL = 1.0
OPEN_TIMEOUT = 20.0
LEFT = "left"


async def ws_connect(url: str, ctx: ssl.SSLContext) -> WebsocketsTransport:
    """The link's websocket: no Origin or other browser header, no compression, messages capped."""
    from websockets.asyncio.client import connect
    conn = await connect(url, ssl=ctx, max_size=MAX_FRAME, compression=None, open_timeout=OPEN_TIMEOUT,
                         ping_interval=20, ping_timeout=20, close_timeout=5,
                         user_agent_header=f"panescope/{__version__}")
    return WebsocketsTransport(conn)


class MemberClient:
    def __init__(self, store: MemberStore, app, *, hub: str, refuse=(), version: str = __version__,
                 connect=ws_connect, min_pause: float = MIN_PAUSE, max_pause: float = MAX_PAUSE,
                 stable: float = STABLE, poll: float = POLL) -> None:
        self.store = store
        self.app = app                       # the application (served beneath its gate, security.enter_from_link)
        self.hub = hub                       # [member] hub
        self.refuse = frozenset(refuse)
        self.version = version
        self.connect = connect
        self.min_pause, self.max_pause, self.stable, self.poll = min_pause, max_pause, stable, poll
        self.link: Link | None = None
        self.state = "starting"
        self.attempts = 0                    # dial attempts (tests)
        self.pauses: list[float] = []        # the pauses taken (tests)

    def _status(self, state: str, detail: str = "") -> None:
        if state != self.state:
            log.info("member: %s%s", state, f" ({detail})" if detail else "")
        self.state = state
        try:
            self.store.write_status(state, detail)
        except (OSError, StoreError):
            pass

    def _load(self) -> Joined | None:
        try:
            joined = self.store.load()
        except (OSError, StoreError) as e:
            log.error("member: the stored join cannot be read, no link: %s", e)
            return None
        return joined if joined is not None and joined.hub == self.hub else None

    async def run(self) -> None:
        pause = self.min_pause
        stuck = None                         # the join's stamp when the hub removed it but it could not be deleted
        while True:
            t0 = time.monotonic()
            try:
                joined = await asyncio.to_thread(self._load)
                if joined is not None and stuck is not None:
                    if await asyncio.to_thread(self.store.stamp) == stuck:
                        await asyncio.sleep(self.poll)   # removed: never dial with those keys again
                        continue
                    stuck = None                         # a new join (or a leave) replaced it
                if joined is None:
                    self.state = "removed" if self.state == "removed" else "not joined"
                    pause = self.min_pause
                    await asyncio.sleep(self.poll)
                    continue
                outcome = await self._once(joined)
                if outcome == REMOVED:
                    stamp = None
                    try:
                        stamp = await asyncio.to_thread(self.store.stamp)
                        await asyncio.to_thread(self.store.clear)
                    except (OSError, StoreError) as e:
                        log.error("member: the hub %s removed this machine, but its keys could not be deleted: %s",
                                  joined.hub, e)
                        self._status("removed", f"the hub removed this machine, but its keys could not be deleted "
                                                f"({e}); run `panescope leave`")
                        stuck = stamp
                    else:
                        log.warning("member: the hub %s removed this machine; its keys are deleted", joined.hub)
                        self.state = "removed"
                    continue
                if outcome == LEFT:
                    continue
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - the client must outlive one bad attempt
                log.exception("member: the link client failed; it tries again")
                outcome = f"the link client failed: {type(e).__name__}: {e}"[:300]
            self._status("offline", outcome)
            if time.monotonic() - t0 >= self.stable:
                pause = self.min_pause
            wait = pause * random.uniform(0.75, 1.0)
            self.pauses.append(wait)
            pause = min(pause * 2, self.max_pause)
            await asyncio.sleep(wait)

    async def _once(self, joined: Joined) -> str:
        """One connection; returns why it ended (``REMOVED``, ``LEFT`` or a reason to retry)."""
        self.attempts += 1
        stamp = await asyncio.to_thread(self.store.stamp)
        try:
            ctx = net.client_context(joined.ca)
            t = await asyncio.wait_for(self.connect(joined.link_url, ctx), OPEN_TIMEOUT + 5)
        except Exception as e:  # noqa: BLE001 - DNS, TCP, TLS, HTTP refusal: all a retry
            return f"connect failed: {type(e).__name__}: {e}"[:300]
        try:
            await member_handshake(t, key=joined.key, hub_key=joined.hub_key, version=self.version)
        except HandshakeError as e:
            await t.close(CLOSE_NORMAL, "handshake failed")
            return f"the hub refused the handshake ({e.code})"
        link = Link(t, odd=False, on_open=lambda s: serve.serve_stream(
            s, self.app, hub=joined.label, refuse=self.refuse))
        self.link = link
        self._status("online", joined.hub)
        left = asyncio.Event()
        watch = asyncio.ensure_future(self._watch(link, stamp, left))
        try:
            code, reason = await link.run()
        finally:
            watch.cancel()
            self.link = None
        if left.is_set():
            return LEFT
        if code == CLOSE_GONE and reason == REMOVED:
            return REMOVED
        return f"link closed ({code} {reason})"[:300]

    async def _watch(self, link: Link, stamp, left: asyncio.Event) -> None:
        while not link.closed:
            await asyncio.sleep(self.poll)
            try:
                now = await asyncio.to_thread(self.store.stamp)
            except (OSError, StoreError):
                now = None
            if now != stamp:
                left.set()
                await link.close(CLOSE_GONE, "left")
                return

    async def close(self) -> None:
        if self.link is not None:
            await self.link.close(CLOSE_GONE, "the member is stopping")
