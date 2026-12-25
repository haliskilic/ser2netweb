"""The echo of a two-wire RS-485 adapter on a line without a protocol of its own
(serial.advanced.local_echo "on"): takes one copy of what was written off what the port
reads, and lets everything else through in order. A Modbus gateway knows its requests and
does this itself (engine/modbus_gateway.py).

Nothing tells the echo from a device that happens to send the same bytes, so this is a
setting, never a guess, and a copy is looked for only while it can still come: until
ECHO_LATE_S after the bytes will have gone out on the line. Bytes that begin like the echo
are held back until they are it or are not, at most ECHO_SURE of them and for at most
ECHO_HOLD_S after the last one. From ECHO_SURE matching bytes on it is the echo: a byte of it
that arrives damaged is then passed on alone, and only ECHO_ODD_MAX such bytes in a row end it.
"""
from __future__ import annotations

import asyncio
from collections import deque
from typing import Callable, Optional

# how long after its line time an echo may still come: USB adapters' latency (16 ms), the
# 15.6 ms timers of Windows and a busy event loop
ECHO_LATE_S = 0.5
ECHO_HOLD_S = 0.1     # bytes that begin like the echo wait this long for the next one
ECHO_SURE = 16        # as many matching bytes in a row are the echo, no coincidence
ECHO_ODD_MAX = 3      # ... in which so many bytes in a row may be damaged
ECHO_MAX = 256 * 1024  # bytes whose echo is awaited, at most: beyond them it is given up


class EchoFilter:
    """``deliver``: gets what the device sent; ``echoed``: gets the echo that was taken out
    (both called at once from feed(), or from a timer of the running loop)."""

    def __init__(self, deliver: Callable[[bytes], None],
                 echoed: Callable[[bytes], None] = lambda _data: None) -> None:
        self._deliver, self._echoed = deliver, echoed
        # what was written and whose echo has not come: each write's bytes, how many of them
        # have come back, and until when (loop time) the rest may
        self._due: deque[tuple[bytes, float]] = deque()
        self._pos = 0           # into the first of them
        self._waiting = 0       # bytes in all
        self._out_at = 0.0      # when the last write will be out on the line
        self._held = bytearray()   # read, and equal to the echo so far
        self._sure = False      # ECHO_SURE bytes matched: the echo is under way
        self._odd = 0           # damaged bytes in a row since
        self._damaged = False   # ... and whether this write's echo had any
        self._timer: Optional[asyncio.TimerHandle] = None
        self.taken = 0          # bytes of echo taken out
        self.missed = 0         # writes whose echo did not come back whole

    def sent(self, data: bytes, char_s: float) -> None:
        """``data`` is being written to the port; ``char_s``: one character on the line."""
        if not data:
            return
        now = asyncio.get_running_loop().time()
        self._expire(now)
        self._out_at = max(now, self._out_at) + len(data) * char_s
        self._due.append((bytes(data), self._out_at + ECHO_LATE_S))
        self._waiting += len(data)
        while self._waiting > ECHO_MAX:
            self._give_up()

    def feed(self, data: bytes) -> None:
        """Bytes read from the port."""
        self._stop_timer()
        self._expire(asyncio.get_running_loop().time())
        out, echo = bytearray(), bytearray()
        todo = deque([bytes(data)])
        while todo:
            part = todo.popleft()
            i = 0
            while i < len(part):
                if not self._due:       # nothing (more) to look for
                    out += part[i:]
                    break
                if not self._held and not self._sure:   # skip to where it can begin
                    at = part.find(self._due[0][0][self._pos:self._pos + 1], i)
                    if at < 0:
                        out += part[i:]
                        break
                    out += part[i:at]
                    i = at
                if self._sure:
                    want = self._due[0][0]
                    n = _common(want, self._pos, part, i)
                    if n:
                        echo += part[i:i + n]
                        self._odd = 0
                        self._came(n)
                        i += n
                        continue
                    out.append(part[i])
                    i += 1
                    self._odd += 1
                    if self._odd > ECHO_ODD_MAX:
                        self._give_up()
                    else:
                        self._came(1, whole=False)
                    continue
                want = self._due[0][0]
                if part[i] == want[self._pos + len(self._held)]:
                    self._held.append(part[i])
                    i += 1
                    whole = self._pos + len(self._held) == len(want)
                    if whole or len(self._held) == ECHO_SURE:
                        echo += self._held
                        n = len(self._held)
                        self._held.clear()
                        self._sure = not whole
                        self._came(n)
                    continue
                # not the echo: its first byte is the device's, the rest may begin it
                out.append(self._held[0])
                todo.appendleft(part[i:])
                todo.appendleft(bytes(self._held[1:]))
                self._held.clear()
                break
        if out:
            self._deliver(bytes(out))
        if echo:
            self.taken += len(echo)
            self._echoed(bytes(echo))
        if self._held:
            self._timer = asyncio.get_running_loop().call_later(ECHO_HOLD_S, self._release)

    def reset(self) -> None:
        """The port was closed: what was held back is the device's, and no echo comes."""
        self._stop_timer()
        self._release()
        self._due.clear()
        self._pos = self._waiting = self._odd = 0
        self._out_at = 0.0
        self._sure = self._damaged = False

    # ---- internals
    def _came(self, n: int, whole: bool = True) -> None:
        """``n`` more bytes of the first write's echo are over."""
        self._pos += n
        self._waiting -= n
        if not whole:
            self._damaged = True
        if self._pos >= len(self._due[0][0]):
            self._due.popleft()
            self._pos = self._odd = 0
            self._sure = False
            self.missed += self._damaged
            self._damaged = False

    def _give_up(self) -> None:
        """No (more) echo of the first write is looked for."""
        self._release()     # (what was held back was not it)
        data, _until = self._due.popleft()
        self._waiting -= len(data) - self._pos
        self._pos = self._odd = 0
        self._sure = self._damaged = False
        self.missed += 1

    def _expire(self, now: float) -> None:
        while self._due and self._due[0][1] < now:
            self._give_up()

    def _release(self) -> None:
        held, self._held = bytes(self._held), bytearray()
        if held:
            self._deliver(held)

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None


def _common(want: bytes, at: int, got: bytes, start: int) -> int:
    """How many bytes of ``got`` from ``start`` on equal ``want`` from ``at`` on."""
    n = min(len(want) - at, len(got) - start)
    if want[at:at + n] == got[start:start + n]:
        return n
    for k in range(n):
        if want[at + k] != got[start + k]:
            return k
    return n
