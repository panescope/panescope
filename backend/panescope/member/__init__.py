"""This instance as a member of a hub: a stored join turns the role on; none is stored by default.

``panescope join INVITE`` (``join.py``) makes the member's key, sends its public half to the hub with
the invite's one-time code over verified TLS, checks the hub's key against the fingerprint in the
invite and stores both (``state.py``). Only that command, run by this user, stores a join. The app's
lifespan runs a ``MemberWatch``: it looks every ``POLL`` seconds whether a join is stored (one look at
``<state>/member/hub.json``, nothing else while there is none) and, once one is, runs the link client
(``client.py``) for as long as it stays: one outbound websocket, reconnected by itself. A folder that
cannot be used is no join (logged once; ``panescope doctor`` says why), and after a client ends, for
whatever reason, the watch waits a full ``POLL`` before it looks again: it never spins. So a join
links within about a second in a panel that is running, and at the start of one started later, with no
setting and no restart. A stream the hub opens on the link is served by the member's own app
(``serve.py``) through ``security.enter_from_link``, after the member's switches (``[member] refuse``,
``groups.py``). ``panescope leave`` deletes the keys; the running client closes its link within about
a second and the watch goes back to looking.

``[member] hub`` is optional: a pin. When set, only a join for that hub links (``client.pin_mismatch``
says why not); ``join`` refuses an invite for another hub before it sends anything. ``[member] refuse``
works with or without it.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter

from .. import config

log = logging.getLogger("panescope.member")

POLL = 1.0


def pinned_hub() -> str | None:
    """``[member] hub``: the one hub this machine may link to, or None (any hub it joined)."""
    return config.value("member.hub")


def store_from_config():
    from .state import MemberStore
    return MemberStore(Path(config.state_dir()) / "member")


class MemberWatch:
    """Runs the link client while a join is stored, and nothing but a look at the folder while none is."""

    def __init__(self, store, app, *, pin: str | None = None, refuse=(), poll: float = POLL, **client) -> None:
        self.store, self.app, self.pin, self.refuse, self.poll = store, app, pin, list(refuse), poll
        self.client_kw = client              # tests: connect=, min_pause=, ...
        self.client = None                   # the running MemberClient, None without a join
        self.runs = 0                        # clients started (tests)
        self.said: str | None = None         # the folder trouble logged last, so each is logged once
        self.failed: str | None = None       # the client failure logged last

    def _say(self, why: str | None) -> None:
        """Log ``why`` once: again only after it changed (None: all is well again)."""
        if why is not None and why != self.said:
            log.error("member: %s", why)
        self.said = why

    def _joined(self) -> bool:
        from ..hub.store import StoreError
        try:
            got = self.store.has_join()
        except (OSError, StoreError) as e:
            # Fail closed: no link while the folder cannot be used; logged once, ``panescope doctor`` says why.
            self._say(f"the member's folder {self.store.root} cannot be used, no link runs: {e}")
            return False
        self._say(None)
        return got

    async def run(self) -> None:
        from .client import MemberClient
        while True:
            if await asyncio.to_thread(self._joined):
                self.client = MemberClient(self.store, self.app, pin=self.pin, refuse=self.refuse,
                                           **self.client_kw)
                self.runs += 1
                try:
                    await self.client.run()          # returns once no join is stored
                    self.failed = None
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001 - the watch outlives a client that failed
                    why = f"{type(e).__name__}: {e}"
                    if why != self.failed:           # logged once, again only when it changes
                        log.exception("member: the link client failed; the watch starts it again")
                    self.failed = why
                finally:
                    client, self.client = self.client, None
                    await client.close()
            # Whatever the client returned, a full poll before the next look: a state the client gives up on
            # at once (one that reads as joined, then as no join) costs one look a poll, never a spin.
            await asyncio.sleep(self.poll)

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()


def watch_for(app) -> MemberWatch | None:
    """The watch for ``app``; None when the app has no gate (``security.beneath_gate``): such an app
    never links, and refuses to start with a join stored."""
    from .. import security
    store = store_from_config()
    try:
        security.beneath_gate(app)
    except RuntimeError:
        if store.has_join():
            raise
        return None
    return MemberWatch(store, app, pin=pinned_hub(), refuse=config.value("member.refuse"))


@asynccontextmanager
async def _lifespan(app):
    watch = watch_for(app)
    task = asyncio.ensure_future(watch.run()) if watch is not None else None
    app.state.member_watch = watch
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


api = APIRouter(lifespan=_lifespan)    # no routes: the member listens on nothing new
