"""The member's link client: one outbound websocket to its hub, kept open.

Runs while a join is stored (``member/__init__.py`` starts it as soon as ``panescope join`` stored one,
also in a panel that is already running); without a join nothing here runs. It listens on no port: it
dials ``wss://<hub>/hub/link`` with TLS verified (``net.client_context``: the system's trust, or the
hub's CA stored at the join), sends no ``Origin`` (the hub refuses a browser's headers on that route),
caps messages at ``frames.MAX_FRAME``, and runs the handshake with the hub key stored at the join: no
other key is accepted, so streams come from that hub alone. Each stream the hub opens is served by
``serve.serve_stream``; the member opens none.

**The pin.** With ``[member] hub`` set (``pin``), a join for any other hub is not used: no dial, the
state ``pinned`` with both addresses in ``status.json`` (``panescope doctor`` says the same), until the
join changes. Without it the stored join alone says where to link.

**Reconnect.** After a failed connect, a refused handshake or a lost link it waits and tries again,
the pause doubling from ``MIN_PAUSE`` up to ``MAX_PAUSE`` (with jitter); it starts again from
``MIN_PAUSE`` only after a link that stayed up ``STABLE`` seconds. So a hub that refuses this machine
(removed while it was off, or broken) is asked at most every ``MAX_PAUSE`` seconds. The pause is cut
short when the join changes (a new join, a leave): the client then looks again at once, from
``MIN_PAUSE``.

**The join changing.** The client looks at the stored join (``state.MemberStore.stamp``: the two files'
identities) every ``POLL`` seconds the whole time: while dialling, while linked and while it pauses.
After ``panescope leave`` (another process) or a new join it drops the attempt or closes the link,
reads the join again, and links to the new hub or, with no join left, returns. When the hub closes the
authenticated link as removed (code 1001, ``registry.REMOVED``), the client deletes the stored keys and
returns; only those keys: a join stored since (a leave and a new join before the client noticed) stays
(``MemberStore.clear`` checks under the folder's lock).

**Failures.** A removal whose keys cannot be deleted is recorded (``status.json``: ``removed``, with
why) and those keys are never dialled with again; ``panescope doctor`` reports it. A stored join that
cannot be read is logged and not used until it changes. Any other failure of one attempt is logged,
recorded as ``offline`` with its reason, and the client tries again after its pause: it never ends
silently while ``status.json`` says online.
"""
from __future__ import annotations

import asyncio
import contextlib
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
UNREADABLE = ("unreadable",)         # the stamp of a folder or file that cannot be used


async def ws_connect(url: str, ctx: ssl.SSLContext) -> WebsocketsTransport:
    """The link's websocket: no Origin or other browser header, no compression, messages capped."""
    from websockets.asyncio.client import connect
    conn = await connect(url, ssl=ctx, max_size=MAX_FRAME, compression=None, open_timeout=OPEN_TIMEOUT,
                         ping_interval=20, ping_timeout=20, close_timeout=5,
                         user_agent_header=f"panescope/{__version__}")
    return WebsocketsTransport(conn)


def pin_mismatch(pin: str | None, hub: str) -> str | None:
    """Why ``[member] hub`` (``pin``) keeps a join for ``hub`` from linking, in plain words; None when
    it does not."""
    if pin is None or pin == hub:
        return None
    return (f"[member] hub in panescope.toml is {pin}, but this machine joined {hub}: no link runs. "
            f"Remove [member] hub (it is optional) or set it to {hub}, then restart the panel; "
            "or leave and join that hub")


def stamp_of(store: MemberStore):
    """``store.stamp()``, with ``UNREADABLE`` for a folder or file that cannot be used."""
    try:
        return store.stamp()
    except (OSError, StoreError):
        return UNREADABLE


class MemberClient:
    def __init__(self, store: MemberStore, app, *, pin: str | None = None, refuse=(), version: str = __version__,
                 connect=None, min_pause: float = MIN_PAUSE, max_pause: float = MAX_PAUSE,
                 stable: float = STABLE, poll: float = POLL) -> None:
        self.store = store
        self.app = app                       # the application (served beneath its gate, security.enter_from_link)
        self.pin = pin                       # [member] hub, or None
        self.refuse = frozenset(refuse)
        self.version = version
        self.connect = connect if connect is not None else ws_connect
        self.min_pause, self.max_pause, self.stable, self.poll = min_pause, max_pause, stable, poll
        self.link: Link | None = None
        self.state = "starting"
        self.attempts = 0                    # dial attempts (tests)
        self.pauses: list[float] = []        # the pauses taken (tests)
        self.woken = 0                       # pauses cut short by a changed join (tests)

    def _status(self, state: str, detail: str = "") -> None:
        if state != self.state:
            log.info("member: %s%s", state, f" ({detail})" if detail else "")
        self.state = state
        try:
            self.store.write_status(state, detail)
        except (OSError, StoreError):
            pass

    async def _changed(self, stamp, timeout: float | None) -> bool:
        """Wait up to ``timeout`` seconds (None: for ever); True as soon as the join's stamp differs from
        ``stamp``."""
        end = None if timeout is None else time.monotonic() + timeout
        while True:
            left = None if end is None else end - time.monotonic()
            if left is not None and left <= 0:
                return False
            await asyncio.sleep(self.poll if left is None else min(self.poll, left))
            if await asyncio.to_thread(stamp_of, self.store) != stamp:
                return True

    async def run(self) -> None:
        """Link while a join is stored; return once there is none (a leave, a removal)."""
        pause = self.min_pause
        stuck = None                         # the join's stamp when the hub removed it but it could not be deleted
        while True:
            stamp = await asyncio.to_thread(stamp_of, self.store)
            t0 = time.monotonic()
            try:
                try:
                    joined = await asyncio.to_thread(self.store.load)
                except (OSError, StoreError) as e:
                    log.error("member: the stored join cannot be read, no link until it changes: %s", e)
                    self.state = "unreadable"
                    await self._changed(stamp, None)
                    continue
                if joined is None:
                    self.state = "removed" if self.state == "removed" else "not joined"
                    return
                if stuck is not None:
                    if stamp == stuck:
                        await self._changed(stamp, None)     # removed: never dial with those keys again
                        continue
                    stuck = None                             # a new join replaced it
                why = pin_mismatch(self.pin, joined.hub)
                if why is not None:
                    log.warning("member: %s", why)
                    self._status("pinned", why)
                    await self._changed(stamp, None)
                    pause = self.min_pause
                    continue
                outcome = await self._once(joined, stamp)
                if outcome == REMOVED:
                    try:
                        deleted = await asyncio.to_thread(self.store.clear, stamp)   # that join, never a newer one
                    except (OSError, StoreError) as e:
                        log.error("member: the hub %s removed this machine, but its keys could not be deleted: %s",
                                  joined.hub, e)
                        self._status("removed", f"the hub removed this machine, but its keys could not be deleted "
                                                f"({e}); run `panescope leave`")
                        stuck = stamp
                    else:
                        if deleted:
                            log.warning("member: the hub %s removed this machine; its keys are deleted", joined.hub)
                            self.state = "removed"
                        else:
                            log.warning("member: the hub %s removed this machine, but the join stored now is not the "
                                        "one it removed: that one stays", joined.hub)
                    continue
                if outcome == LEFT:
                    pause = self.min_pause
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
            if await self._changed(stamp, wait):
                self.woken += 1                  # a new join or a leave: look again now, from the shortest pause
                pause = self.min_pause

    async def _dial(self, joined: Joined):
        """Connect and run the handshake: the transport, or why it failed (a string)."""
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
        except BaseException:
            with contextlib.suppress(Exception):
                await t.close(CLOSE_NORMAL, "the join changed")
            raise
        return t

    async def _once(self, joined: Joined, stamp) -> str:
        """One connection; returns why it ended (``REMOVED``, ``LEFT`` or a reason to retry). A change of
        the stored join (its ``stamp``) ends it at once, while dialling or linked: ``LEFT``."""
        self.attempts += 1
        changed = asyncio.ensure_future(self._changed(stamp, None))
        dial = asyncio.ensure_future(self._dial(joined))
        run = None
        try:
            await asyncio.wait({dial, changed}, return_when=asyncio.FIRST_COMPLETED)
            if changed.done():
                if dial.done() and not dial.cancelled() and not isinstance(dial.result(), str):
                    await dial.result().close(CLOSE_NORMAL, "the join changed")
                return LEFT
            got = dial.result()
            if isinstance(got, str):
                return got
            link = Link(got, odd=False, on_open=lambda s: serve.serve_stream(
                s, self.app, hub=joined.label, refuse=self.refuse))
            self.link = link
            self._status("online", joined.hub)
            run = asyncio.ensure_future(link.run())
            await asyncio.wait({run, changed}, return_when=asyncio.FIRST_COMPLETED)
            if not run.done():                   # the join changed while linked
                await link.close(CLOSE_GONE, "left")
                with contextlib.suppress(Exception):
                    await run
                return LEFT
            code, reason = run.result()
            if changed.done():
                return LEFT
            if code == CLOSE_GONE and reason == REMOVED:
                return REMOVED
            return f"link closed ({code} {reason})"[:300]
        finally:
            self.link = None
            for task in (changed, dial, run):
                if task is not None and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task

    async def close(self) -> None:
        if self.link is not None:
            await self.link.close(CLOSE_GONE, "the member is stopping")
