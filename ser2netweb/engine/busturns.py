"""Turns on a line that carries one request at a time (a Modbus gateway's serial bus): first
come, first served, but urgent requests go ahead of the others that wait, at most
URGENT_IN_A_ROW of them in a row while any other waits. How long each waited for its turn is
kept for WAITS_KEPT_S (waits()).

An asyncio.Lock with two queues: a waiter that is cancelled gives its place, or the turn it was
just handed, to the next one.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from typing import AsyncIterator, Optional

URGENT_IN_A_ROW = 4
WAITS_KEPT_S = 60.0
WAITS_MAX = 4096    # ... of at most so many turns


class BusTurns:
    def __init__(self) -> None:
        self._taken = False
        self._urgent: deque[asyncio.Future] = deque()
        self._others: deque[asyncio.Future] = deque()
        self._in_a_row = 0      # urgent turns in a row while others waited
        self._waits: deque[tuple[float, float]] = deque(maxlen=WAITS_MAX)  # (when, seconds)

    def locked(self) -> bool:
        return self._taken

    @contextlib.asynccontextmanager
    async def turn(self, urgent: bool = False) -> AsyncIterator[None]:
        """``async with``: the line is the caller's meanwhile."""
        asked = time.monotonic()
        await self.acquire(urgent)
        now = time.monotonic()
        self._waits.append((now, now - asked))
        try:
            yield
        finally:
            self.release()

    def waits(self) -> Optional[tuple[float, float]]:
        """The median and the longest wait of the last minute's turns, in seconds (None: there
        were no turns)."""
        since = time.monotonic() - WAITS_KEPT_S
        while self._waits and self._waits[0][0] < since:
            self._waits.popleft()
        if not self._waits:
            return None
        waits = sorted(w for _at, w in self._waits)
        return waits[len(waits) // 2], waits[-1]

    async def acquire(self, urgent: bool = False) -> None:
        if not self._taken:     # (then nobody waits)
            self._taken = True
            return
        queue = self._urgent if urgent else self._others
        mine = asyncio.get_running_loop().create_future()
        queue.append(mine)
        try:
            await mine
        except asyncio.CancelledError:
            if mine.done() and not mine.cancelled():
                self.release()     # it had been handed the turn already
            else:
                with contextlib.suppress(ValueError):
                    queue.remove(mine)
            raise

    def release(self) -> None:
        """The caller's turn is over: the next one's begins."""
        while self._urgent or self._others:
            urgent = bool(self._urgent) and not (
                self._others and self._in_a_row >= URGENT_IN_A_ROW)
            waiter = (self._urgent if urgent else self._others).popleft()
            if waiter.done():       # (cancelled)
                continue
            self._in_a_row = self._in_a_row + 1 if urgent and self._others else 0
            waiter.set_result(None)
            return
        self._taken = False
        self._in_a_row = 0
