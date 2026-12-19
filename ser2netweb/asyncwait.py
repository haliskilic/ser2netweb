"""asyncio.wait_for for the loops that are stopped by cancelling them: a cancellation is never
lost.

Before Python 3.12, asyncio.wait_for returns the result of what it waits for when a
cancellation comes in once that has finished but before wait_for itself resumes (CPython
gh-86296; 3.12 has a new wait_for): the task goes on as if it was never cancelled. A loop
that waits so for its wake-up event (`while True: wait_for(wake.wait(), t) ...`), stopped by
`task.cancel(); await task`, then never ends - when the wake-up came just before the stop,
the stop waits for it for good. wait_for() here is asyncio.wait_for on 3.12 and later, and
on 3.10 / 3.11 the same made of asyncio.wait, which never swallows a cancellation."""
from __future__ import annotations

import asyncio
import sys
from typing import Any, Awaitable, Optional, TypeVar

T = TypeVar("T")

_FIXED = sys.version_info >= (3, 12)


async def wait_for(aw: Awaitable[T], timeout: Optional[float]) -> T:
    """asyncio.wait_for(aw, timeout): its result, its exception, or asyncio.TimeoutError
    when it did not finish within `timeout` seconds (it is cancelled then, and its end is
    waited for); a cancellation of the caller cancels it and is raised, always."""
    if _FIXED:
        return await asyncio.wait_for(aw, timeout)
    fut: asyncio.Future[Any] = asyncio.ensure_future(aw)
    try:
        done, _pending = await asyncio.wait({fut}, timeout=timeout)
    except BaseException:   # (cancelled: what it waited for is too)
        fut.cancel()
        raise
    if done:
        return fut.result()
    fut.cancel()
    await asyncio.wait({fut})   # (its end, as asyncio.wait_for waits for it)
    try:
        return fut.result()
    except asyncio.CancelledError:   # (the timeout's cancellation)
        raise asyncio.TimeoutError() from None
