"""The hub's open links, one per machine, and the watcher that cuts removed machines.

After a successful handshake the link route ``attach``es the member's ``Link`` here; the pass-through
finds it with ``get(name)``. A second connect of the same machine replaces the first (the old link is
closed). ``remove(name)`` deletes the machine's key from the list and closes its link, and with it
every stream on it, at once. A machine removed by ``panescope hub remove`` (another process) is cut
by ``watch`` within ``interval`` seconds: it compares the open links with the list on disk, and a
list that cannot be read closes them all (fail closed).

``status()`` is what a machine picker shows: online or not, when last seen, the member's version and
whether it shares the hub's minor version (``same_minor``: otherwise nothing is passed through).
Everything runs on the event loop; the store's file work goes to a thread.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import re
import time
from dataclasses import dataclass

from .link import Link
from .store import HubStore, Machine, StoreError
from .transport import CLOSE_GONE

log = logging.getLogger("panescope.hub")

INTERVAL = 1.0
CLOSE_WAIT = 5.0
# The close reason of a link whose machine was removed (with code 1001). A member that reads it on its
# authenticated link deletes its keys (``member/client.py``), so it is used for a real removal only.
REMOVED = "removed"
UNREADABLE = "the hub cannot read its machine list"
_MINOR = re.compile(r"(\d+)\.(\d+)(?![0-9])")


def same_minor(a: str | None, b: str | None) -> bool:
    """Whether two versions share major and minor (``0.2.0`` and ``0.2.9rc1``: yes)."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    ma, mb = _MINOR.match(a), _MINOR.match(b)
    return bool(ma and mb) and ma.groups() == mb.groups()


async def _close(link: Link, reason: str) -> None:
    """Close ``link``: its streams are cut before the first await; the transport's own close (a peer
    that stopped reading can hold it) is waited for at most ``CLOSE_WAIT`` seconds."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(link.close(CLOSE_GONE, reason), CLOSE_WAIT)


class Gone(Exception):
    """The machine left the list before its link was attached."""


@dataclass
class Online:
    name: str
    key: bytes
    version: str
    since: float
    link: Link


class Registry:
    def __init__(self, store: HubStore, version: str, interval: float = INTERVAL) -> None:
        self.store = store
        self.version = version
        self.interval = interval
        self._online: dict[str, Online] = {}

    def get(self, name: str) -> Online | None:
        on = self._online.get(name)
        return on if on is not None and not on.link.closed else None

    def status(self) -> list[dict]:
        try:
            machines = self.store.machines()
        except (OSError, StoreError):
            machines = []
        out = []
        for m in machines:
            on = self.get(m.name)
            version = on.version if on else m.version
            out.append({"name": m.name, "online": on is not None, "last_seen": m.last_seen,
                        "version": version, "compatible": on is not None and same_minor(self.version, version)})
        return out

    async def attach(self, machine: Machine, version: str, link: Link) -> Online:
        """Make ``link`` the machine's link; ``Gone`` (and the link closed) when it was removed meanwhile."""
        current = await asyncio.to_thread(self.store.get, machine.name)
        if current is None or not hmac.compare_digest(current.key, machine.key):
            await _close(link, REMOVED)
            raise Gone(machine.name)
        old = self._online.pop(machine.name, None)
        on = Online(machine.name, machine.key, version, time.time(), link)
        self._online[machine.name] = on
        if old is not None and old.link is not link:
            await _close(old.link, "replaced by a new connection")
        log.info("hub: %s connected (version %s)", machine.name, version)
        await self._seen(on)
        return on

    async def detach(self, name: str, link: Link) -> None:
        """The link ended; forget it unless a newer one replaced it."""
        on = self._online.get(name)
        if on is None or on.link is not link:
            return
        del self._online[name]
        log.info("hub: %s disconnected", name)
        await self._seen(on)

    async def _seen(self, on: Online) -> None:
        try:
            await asyncio.to_thread(self.store.seen, on.name, on.key, on.version)
        except (OSError, StoreError) as e:
            log.warning("hub: could not record when %s was seen: %s", on.name, e)

    async def _cut(self, name: str, reason: str) -> None:
        on = self._online.pop(name, None)
        if on is not None:
            log.info("hub: closing the link of %s: %s", name, reason)
            await _close(on.link, reason)

    async def remove(self, name: str) -> bool:
        """Delete the machine and its key, close its link and every stream on it now."""
        removed = await asyncio.to_thread(self.store.remove, name)
        await self._cut(name, REMOVED)
        return removed

    async def sweep(self) -> None:
        """Close every link whose machine is no longer listed with the same key."""
        try:
            listed = {m.name: m.key for m in await asyncio.to_thread(self.store.machines)}
            why = REMOVED
        except (OSError, StoreError) as e:
            log.error("hub: the machine list cannot be read, closing every link: %s", e)
            listed, why = {}, UNREADABLE          # not "removed": the members keep their keys
        for name, on in list(self._online.items()):
            k = listed.get(name)
            if k is None or not hmac.compare_digest(k, on.key):
                await self._cut(name, why)

    async def watch(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 - the watcher must outlive one bad round
                log.exception("hub: the removal watcher failed one round")

    async def close_all(self) -> None:
        """The hub stops: every machine linked now was seen now, stored before a close that may take long."""
        for on in list(self._online.values()):
            await self._seen(on)
        for name in list(self._online):
            with contextlib.suppress(Exception):
                await self._cut(name, "the hub is stopping")
