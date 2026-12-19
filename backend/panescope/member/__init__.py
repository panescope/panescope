"""This instance as a member of a hub (``[member] hub``, off by default).

``panescope join INVITE`` (``join.py``) makes the member's key, sends its public half to the hub with
the invite's one-time code over verified TLS, checks the hub's key against the fingerprint in the
invite and stores both (``state.py``). With ``[member] hub`` set to that hub, the app's lifespan runs
the link client (``client.py``): one outbound websocket, reconnected by itself. A stream the hub opens
on it is served by the member's own app (``serve.py``) through ``security.enter_from_link``, after the
member's switches (``[member] refuse``, ``groups.py``). ``panescope leave`` deletes the keys; the
running client stops within a second.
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


def configured_hub() -> str | None:
    return config.value("member.hub")


def store_from_config():
    from .state import MemberStore
    return MemberStore(Path(config.state_dir()) / "member")


def client_for(app):
    """The link client for ``app``, or None without the role."""
    hub = configured_hub()
    if not hub:
        return None
    from .. import security
    from .client import MemberClient
    security.beneath_gate(app)                 # no gate in the stack: no link (RuntimeError)
    return MemberClient(store_from_config(), app, hub=hub,
                        refuse=config.value("member.refuse"))


@asynccontextmanager
async def _lifespan(app):
    client = client_for(app)
    task = asyncio.ensure_future(client.run()) if client is not None else None
    if client is not None:
        app.state.member = client
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await client.close()


api = APIRouter(lifespan=_lifespan)    # no routes: the member listens on nothing new
