"""The device's last output of a mapping, kept in memory for a web console that opens
(MappingOptions.console_replay_kb): a console starts with what the device sent before it.

    buf = ReplayBuffer(16 * 1024)      # 0: keeps nothing
    buf.feed(data)                     # from the serial read loop (never waits)
    kept = buf.snapshot()              # None, or Replay(data, since, until, rest)

When the limit cut its beginning off, it starts after a line break close to the front, else
after a CR or at an escape sequence (a progress line, a full-screen program), else where the
limit is: never inside an escape sequence or a UTF-8 character. An escape sequence its end
cuts is not in `data` but in `rest`, for the live data to end. The buffer is gone with its runner: a mapping
that restarts begins an empty one.
"""
from __future__ import annotations

import collections
import re
import time
from dataclasses import dataclass
from typing import Optional

CUT_WITHIN = 4096   # a line break this near the front is where a cut buffer starts
LEAD = 256          # bytes kept before the front, to see whether it is in an escape sequence
# a whole escape sequence: CSI, a string (OSC, DCS, ...) up to BEL or ST, another one
_SEQUENCE = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|[\]PX^_].*?(?:\x07|\x1b\\)"
                       rb"|[ -/]+[0-~]|[0-OQ-WYZ`-~\\])", re.DOTALL)
MARKS_MAX = 256   # times kept along the buffer: one per this part of it, and per second


@dataclass(frozen=True)
class Replay:
    data: bytes
    since: float   # when its first byte came (Unix time; to about 1/256 of the buffer)
    until: float   # when its last byte came
    rest: bytes = b""   # the beginning of an escape sequence that has not ended yet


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
        keep = self.size + LEAD
        buf += data[-keep:]
        if len(buf) > keep:
            del buf[:len(buf) - keep]
            start = self._total - len(buf)
            while len(marks) > 1 and marks[1][0] <= start:
                marks.popleft()

    def snapshot(self) -> Optional[Replay]:
        """What is kept now, or None when that is nothing."""
        if not self._buf:
            return None
        front = max(0, len(self._buf) - self.size)
        data = bytes(self._buf[front:])
        if self._total > self.size:           # (its beginning is gone)
            data = data[self._start(data, front):]
        start = self._total - len(data)
        since = self._marks[0][1]
        for offset, at in self._marks:
            if offset > start:
                break
            since = at
        last = data.rfind(b"\x1b", max(0, len(data) - LEAD))
        end = len(data) if last < 0 or _SEQUENCE.match(data, last) else last
        return Replay(data[:end], since, self._last, data[end:])

    def _start(self, data: bytes, front: int) -> int:
        """Where a cut buffer begins in `data` (what is kept from `front` on)."""
        near = min(CUT_WITHIN, len(data) // 4)   # (at most a quarter of it is given up)
        line = data.find(b"\n", 0, near)
        if line >= 0:
            return line + 1
        ends = [at for at in (data.find(b"\r", 0, near) + 1 or -1,
                              data.find(b"\x1b", 0, near)) if at >= 0]
        if ends:
            return min(ends)
        lead = bytes(self._buf[:front])       # (inside a sequence begun before the front?)
        esc = lead.rfind(b"\x1b")
        if esc >= 0 and (m := _SEQUENCE.match(lead + data, esc)) and m.end() > front:
            return min(m.end() - front, len(data) - 1)
        cut = 0
        while cut < min(3, len(data) - 1) and data[cut] & 0xC0 == 0x80:
            cut += 1
        return cut
