"""The device's last output of a mapping, kept in memory for a web console that opens
(MappingOptions.console_replay_kb): a console starts with what the device sent before it.

    buf = ReplayBuffer(16 * 1024)      # 0: keeps nothing
    buf.feed(data)                     # from the serial read loop (never waits)
    kept = buf.snapshot()              # None, or Replay(data, since, until)

What was cut off at the front (the limit) starts at the next line break, or at a whole
UTF-8 character when no line ends in it. The buffer is gone with its runner: a mapping
that restarts begins an empty one.
"""
from __future__ import annotations

import collections
import time
from dataclasses import dataclass
from typing import Optional

MARKS_MAX = 256   # times kept along the buffer: one per this part of it, and per second


@dataclass(frozen=True)
class Replay:
    data: bytes
    since: float   # when its first byte came (Unix time; to about 1/256 of the buffer)
    until: float   # when its last byte came


class ReplayBuffer:
    def __init__(self, size: int) -> None:
        self.size = max(0, size)
        self._buf = bytearray()
        self._total = 0                       # bytes fed in all: the end's offset
        self._marks: collections.deque[tuple[int, float]] = collections.deque()  # (offset, time)
        self._last = 0.0

    def clear(self) -> None:
        self._buf.clear()
        self._marks.clear()
        self._total = 0

    def feed(self, data: bytes) -> None:
        if not self.size or not data:
            return
        now, marks = time.time(), self._marks
        if not marks or (now - marks[-1][1] >= 1.0
                         and self._total - marks[-1][0] >= self.size // MARKS_MAX):
            marks.append((self._total, now))
        self._last = now
        self._total += len(data)
        buf = self._buf
        buf += data[-self.size:]
        if len(buf) > self.size:
            del buf[:len(buf) - self.size]
            start = self._total - len(buf)
            while len(marks) > 1 and marks[1][0] <= start:
                marks.popleft()

    def snapshot(self) -> Optional[Replay]:
        """What is kept now, or None when that is nothing."""
        data = bytes(self._buf)
        if not data:
            return None
        if self._total > len(data):           # (its beginning is gone)
            line = data.find(b"\n")
            if 0 <= line < len(data) - 1:
                data = data[line + 1:]
            else:
                cut = 0
                while cut < min(3, len(data) - 1) and data[cut] & 0xC0 == 0x80:
                    cut += 1
                data = data[cut:]
        start = self._total - len(data)
        since = self._marks[0][1]
        for offset, at in self._marks:
            if offset > start:
                break
            since = at
        return Replay(data, since, self._last)
