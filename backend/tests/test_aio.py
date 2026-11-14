"""wait_event: a timed Event wait whose cancellation is never lost (Python 3.11's wait_for loses it)."""
import asyncio

import pytest

from panescope.aio import wait_event


def test_returns_true_when_set_and_false_on_timeout():
    async def go():
        evt = asyncio.Event()
        assert await wait_event(evt, 0.01) is False
        evt.set()
        assert await wait_event(evt, 5) is True
    asyncio.run(go())


def test_cancel_in_the_same_step_as_the_event_is_not_swallowed():
    async def go():
        evt = asyncio.Event()
        t = asyncio.ensure_future(wait_event(evt, 30))
        await asyncio.sleep(0.01)            # t is now waiting
        evt.set()
        t.cancel()                           # same loop step: 3.11's wait_for would return True here
        with pytest.raises(asyncio.CancelledError):
            await t
    asyncio.run(go())


def test_no_waiter_task_is_left_behind():
    async def go():
        evt = asyncio.Event()
        await wait_event(evt, 0.01)
        await asyncio.sleep(0)
        assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []
    asyncio.run(go())
