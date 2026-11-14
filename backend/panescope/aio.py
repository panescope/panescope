"""asyncio helpers."""
from __future__ import annotations

import asyncio


async def wait_event(evt: asyncio.Event, timeout: float) -> bool:
    """Wait up to ``timeout`` s for ``evt``; True if it was set.

    Use this instead of ``asyncio.wait_for(evt.wait(), timeout)`` in loops that are stopped by
    cancelling them: on Python 3.11 (``requires-python >= 3.11``) ``wait_for`` returns normally
    when the event fires in the same loop step as the cancel, the cancel is lost and the loop never
    ends (fixed in 3.12). ``asyncio.wait`` always lets the cancel through.
    """
    waiter = asyncio.ensure_future(evt.wait())
    try:
        done, _ = await asyncio.wait({waiter}, timeout=timeout)
    finally:
        waiter.cancel()
    return bool(done)
