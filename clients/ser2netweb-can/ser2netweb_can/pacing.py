"""The gaps between the frames a program writes, for the server to keep (gap_us of a frame:
not before this long after the end of the previous one).

What can be measured here is the time from one write to the next, start to start. Sent as
it is, every frame would fall behind by its own time on the bus, and a program that never
pauses (a frame every 10 ms) would be later and later until its frames expire. So the gaps
are kept as they are for a burst, a transfer with a separation time, and given up little by
little once the frames wait longer than such a burst makes them wait."""
from __future__ import annotations

import collections
import threading
import time
from typing import Callable, Deque, Optional

from .frames import TxResult

MAX_GAP_US = 100_000     # a longer pause is no spacing of a burst
# a shorter one is a program that writes as fast as it can (ISO-TP's shortest separation time
# is 100 us); any gap at all makes the server send the frames one by one
MIN_GAP_US = 100
# how far behind the frames may be with their gaps whole (a 4095 byte ISO-TP transfer with
# 1 ms between its frames gets there at 500 kbit/s), and where nothing is left of the gaps
FULL_LAG_S, NO_GAP_LAG_S = 0.3, 0.6
MAX_AGE_S = 2.0          # the bus's usual tx.max_age_ms: a shorter one scales the two above
# what became of a frame that waited in the server's queue; any other result is a refusal,
# which comes at once
_WAITED = frozenset(("sent", "expired", "flushed", "failed", "timeout", "disconnected"))


class Pacer:
    """gap_us() for every frame a program writes, handed() as they go to the server,
    result() for each result. Usable from any thread."""

    def __init__(self, max_gap_us: int = MAX_GAP_US, max_age_ms: int = 0,
                 round_trip: Callable[[], float] = lambda: 0.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_gap_us = max_gap_us
        self._scale = min(1.0, max_age_ms / 1000.0 / MAX_AGE_S) if max_age_ms > 0 else 1.0
        self._round_trip = round_trip     # s: the network's part of the wait for a result
        self._clock = clock
        self._prev_ns: Optional[int] = None
        self._waiting: Deque[float] = collections.deque()   # when each was handed over
        self._lock = threading.Lock()

    def gap_us(self, ts_ns: int) -> int:
        """The gap to send along with the frame written at ts_ns (any clock)."""
        prev, self._prev_ns = self._prev_ns, ts_ns
        if prev is None:
            return 0
        gap = (ts_ns - prev) // 1000
        if not MIN_GAP_US <= gap < self.max_gap_us:
            return 0
        full, none = FULL_LAG_S * self._scale, NO_GAP_LAG_S * self._scale
        return int(gap * min(1.0, max(0.0, (none - self.lag()) / (none - full))))

    def lag(self) -> float:
        """How long the oldest frame without a result waits, in s, less the round trip."""
        with self._lock:
            since = self._waiting[0] if self._waiting else None
        return 0.0 if since is None else max(0.0, self._clock() - since - self._round_trip())

    def handed(self, count: int = 1) -> None:
        """count frames go to the server now."""
        with self._lock:
            self._waiting.extend([self._clock()] * count)

    def result(self, r: TxResult) -> None:
        with self._lock:
            if self._waiting:
                if r.result in _WAITED:
                    self._waiting.popleft()
                else:
                    self._waiting.pop()


__all__ = ["Pacer", "MAX_GAP_US", "MIN_GAP_US"]
