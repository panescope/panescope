"""tmux sessions cockpit: model + control mode + events hub.

``TmuxService`` wires the model and the hub together; ``routers/sessions.py``
starts/stops it in its (merged) lifespan and reaches it via ``get_service(app)``.
"""
from __future__ import annotations

import asyncio
import logging

from .hub import Hub
from .model import TmuxModel

log = logging.getLogger("panescope.tmux")


class TmuxService:
    def __init__(self) -> None:
        self.hub = Hub()
        self.model = TmuxModel(self.hub)
        self.hub._snapshot = self.model.snapshot
        self._tasks: list[asyncio.Task] = []

    @property
    def running(self) -> bool:
        return any(not t.done() for t in self._tasks)

    async def start(self) -> None:
        if self.running:
            return
        self._tasks = [asyncio.create_task(self.model.run(), name="tmux-model"),
                       asyncio.create_task(self.hub.run(), name="tmux-hub")]

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.model.control.stop()  # kill control clients even if the model task died early

    async def ensure_fresh(self, max_age: float = 2.5) -> None:
        """For requests served without the background loops (tests, early startup)."""
        import time
        if not self.running or time.monotonic() - self.model.refreshed_at > max_age:
            await self.model.refresh()


def get_service(app) -> TmuxService:
    svc = getattr(app.state, "tmux", None)
    if svc is None:
        svc = app.state.tmux = TmuxService()
    return svc
