"""The echo of a two-wire RS-485 adapter on a line without a protocol of its own
(serial.advanced.local_echo "on"): takes one copy of what was written off what the port
reads, and lets everything else through in order. A Modbus gateway knows its requests and
does this itself (engine/modbus_gateway.py).

Nothing tells the echo from a device that happens to send the same bytes, so this is a
setting, never a guess. What is taken out, and what never is:

  * only bytes equal to a write whose echo is still due, each write once: until ECHO_LATE_S
    after its bytes will have gone out (longer while its echo is coming in), and no longer than
    ECHO_IDLE_S when something else is written after it;
  * the oldest write first. One whose echo is damaged or lost does not hold up the later ones:
    bytes that are not its echo but the whole echo of a later write (its first ECHO_SURE bytes),
    one of at least ECHO_LATER_MIN bytes, are that one's, and the writes before it are given up.
    A shorter one is no proof (a device's answer may well hold the same two bytes): its echo is
    then passed on;
  * so with short or equal frames an echo may be passed on, and the device's data is lost only
    where an echo did not come and the device sends exactly the bytes of that write while it is
    still due (an answer that repeats the request; or up to ECHO_RUN_MIN - 1 bytes that go
    on where the echo of a long one was cut off, with silence after them). That costs this one answer: each write takes out one copy at
    most, and the next echoes are found again.

Bytes that begin like an echo are held back until they are it or are not, at most ECHO_SURE of
them and until nothing has come for ECHO_HOLD_S (three characters on a slow line). From
ECHO_SURE matching bytes on it is the echo: a byte of it that arrives damaged is then passed on
(with up to ECHO_RUN_MIN - 1 good ones before it), and only more than ECHO_ODD_MAX such bytes in
a row end it.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from itertools import islice
from typing import Callable, Optional

# how long after its line time an echo may still come: USB adapters' latency (16 ms), the
# 15.6 ms timers of Windows and a busy event loop
ECHO_LATE_S = 0.5
ECHO_IDLE_S = 0.1     # ... and when something else is written meanwhile
ECHO_HOLD_S = 0.1     # bytes that begin like the echo wait this long for the next one
ECHO_SURE = 16        # as many matching bytes in a row are the echo, no coincidence
ECHO_ODD_MAX = 3      # ... in which so many bytes in a row may be damaged
ECHO_RUN_MIN = 4      # ... and after a pause or a damaged byte, so many are it again
ECHO_LATER_MIN = 4    # a write this long is recognised although older echoes are missing
ECHO_LATER_MAX = 32   # ... among this many after the oldest
ECHO_MAX = 256 * 1024  # bytes whose echo is awaited, at most: beyond them it is given up


@dataclass(eq=False)
class _Due:
    """A write whose echo has not come (whole)."""
    data: bytes
    char_s: float       # one character on the line
    out_at: float       # when it will have gone out (loop time)
    until: float        # until when its echo may come


class EchoFilter:
    """``deliver``: gets what the device sent; ``echoed``: gets the echo that was taken out
    (both called at once from feed(), or from a timer of the running loop)."""

    def __init__(self, deliver: Callable[[bytes], None],
                 echoed: Callable[[bytes], None] = lambda _data: None) -> None:
        self._deliver, self._echoed = deliver, echoed
        self._due: deque[_Due] = deque()    # oldest first
        self._pos = 0           # how much of the first of them has come back
        self._waiting = 0       # bytes in all
        self._held = bytearray()   # read, and equal to the beginning of an echo so far
        self._sure = False      # ECHO_SURE bytes matched: the first's echo is under way
        self._odd = 0           # damaged bytes in a row since
        self._damaged = False   # ... and whether this write's echo had any
        self._hold_s = ECHO_HOLD_S
        # how the later writes in _due begin (None: to be worked out again)
        self._heads: Optional[tuple[tuple[int, bytes], ...]] = None
        self._timer: Optional[asyncio.TimerHandle] = None
        self.taken = 0          # bytes of echo taken out
        self.missed = 0         # writes whose echo did not come back whole

    def sent(self, data: bytes, char_s: float) -> None:
        """``data`` is being written to the port; ``char_s``: one character on the line."""
        if not data:
            return
        now = asyncio.get_running_loop().time()
        self._expire(now)
        # (the line was idle since: an echo that has not begun to come is not coming)
        while self._due and not (self._pos or self._held) \
                and self._due[0].out_at + ECHO_IDLE_S < now:
            self._give_up()
        out_at = max(now, self._due[-1].out_at if self._due else 0.0) + len(data) * char_s
        self._due.append(_Due(bytes(data), char_s, out_at, out_at + ECHO_LATE_S))
        self._heads = None
        self._hold_s = max(ECHO_HOLD_S, 3 * char_s)
        self._waiting += len(data)
        while self._waiting > ECHO_MAX:
            self._give_up()

    def feed(self, data: bytes) -> None:
        """Bytes read from the port."""
        self._stop_timer()
        now = asyncio.get_running_loop().time()
        self._expire(now)
        before = len(self._held)
        todo, self._held = bytes(self._held) + bytes(data), bytearray()
        out, echo = bytearray(), bytearray()
        i = 0
        while i < len(todo):
            if not self._due:       # nothing (more) to look for
                out += todo[i:]
                break
            if self._sure:
                first = self._due[0]
                n = _common(first.data, self._pos, todo, i)
                if n >= ECHO_RUN_MIN or (n and self._pos + n == len(first.data)):
                    echo += todo[i:i + n]
                    i += n
                    self._odd = 0
                    self._came(n, now)
                elif self._later(todo, i, ECHO_LATER_MIN):
                    self._give_up()     # (its end was lost: the next one's echo begins here)
                elif n and i + n == len(todo):  # (too few to tell yet)
                    self._held += todo[i:]
                    break
                else:       # damaged, or the device's: passed on either way
                    # (good ones right before the first damaged byte are not counted: a run is
                    # also cut short where the beginning ends and at the end of a read)
                    if not n or self._odd:
                        self._odd += n or 1
                    n = n or 1
                    out += todo[i:i + n]
                    i += n
                    if self._odd > ECHO_ODD_MAX:
                        self._give_up()
                    else:
                        self._damaged = True
                        self._came(n, now)
                continue
            at = self._next_start(todo, i)
            out += todo[i:at]
            i = at
            if i == len(todo):
                break
            taken = self._begins(todo, i)
            if taken is None:       # not the echo's beginning: the device's
                out.append(todo[i])
                i += 1
            elif taken == 0:        # it may be: more bytes tell
                self._held += todo[i:]
                break
            else:
                echo += todo[i:i + taken]
                i += taken
                self._sure = self._pos + taken < len(self._due[0].data)
                self._came(taken, now)
        if out:
            self._deliver(bytes(out))
        if echo:
            self.taken += len(echo)
            self._echoed(bytes(echo))
        if self._held:
            if 0 < before < len(self._held):    # (it goes on coming in)
                self._prolong(now)
            self._timer = asyncio.get_running_loop().call_later(self._hold_s, self._silence)

    def purged(self) -> None:
        """The port's buffers were emptied (an RFC 2217 client's PURGE-DATA): the echo of what
        was written before may never come. (reset() does the same when the port closes.)"""
        self.reset()

    def reset(self) -> None:
        """No echo comes any more: what was held back is the device's."""
        self._stop_timer()
        self._release()
        self._due.clear()
        self._heads = None
        self._pos = self._waiting = self._odd = 0
        self._sure = self._damaged = False

    # ---- internals
    def _silence(self) -> None:
        """Nothing has come for a while after what is held back. Right after a recognised part of
        an echo it is the next piece of it (the adapter pauses); else it was the device's."""
        if not self._sure:
            self._release()
            return
        piece, self._held = bytes(self._held), bytearray()
        self.taken += len(piece)
        self._came(len(piece), asyncio.get_running_loop().time())
        self._echoed(piece)

    def _later_heads(self) -> tuple[tuple[int, bytes], ...]:
        """The later writes that are recognised: (their place, how they begin)."""
        if self._heads is None:
            self._heads = tuple(
                (k, due.data[:ECHO_SURE])
                for k, due in enumerate(islice(self._due, 1, 1 + ECHO_LATER_MAX), 1)
                if len(due.data) >= ECHO_LATER_MIN)
        return self._heads

    def _next_start(self, got: bytes, at: int) -> int:
        """Where in ``got`` from ``at`` on an echo may begin (its end: nowhere)."""
        first = self._due[0].data[:ECHO_SURE]
        end = got.find(first, at)
        if end == at:       # (as a rule: the echoes come one after the other)
            return at
        if end < 0:
            end = len(got)
        heads = self._later_heads()
        for _k, head in heads:
            found = got.find(head, at, end + len(head) - 1)
            if found >= 0:
                end = found
        # (near the end only a part of a beginning may be there)
        for i in range(max(at, len(got) - ECHO_SURE + 1), end):
            part = got[i:]
            if first.startswith(part) or any(head.startswith(part) for _k, head in heads):
                return i
        return end

    def _begins(self, got: bytes, at: int) -> Optional[int]:
        """Whether ``got`` from ``at`` on is the echo of a write: how many of its bytes are for
        certain (the whole write, or ECHO_SURE), 0 while more bytes have to tell, None: it is
        not. A later write counts once all of it is there (see the module docstring); the
        writes before it are then given up."""
        first = self._due[0].data[:ECHO_SURE]
        n = _common(first, 0, got, at)
        if n == len(first):
            return n
        if at + n == len(got):
            return 0
        k = self._later(got, at, 0)
        if k == 0:
            return None
        size = min(len(self._due[k].data), ECHO_SURE)
        if len(got) - at < size:
            return 0
        for _ in range(k):
            self._give_up()
        return size

    def _later(self, got: bytes, at: int, least: int) -> int:
        """The first write after the oldest whose echo ``got`` from ``at`` on is or begins, with
        at least ``least`` bytes there (0: none)."""
        there = len(got) - at
        if there < least:
            return 0
        heads = self._later_heads()
        for k, head in heads:
            if got.startswith(head[:there], at):
                return k
        return 0

    def _came(self, n: int, now: float) -> None:
        """``n`` more bytes of the first write's echo are over."""
        self._pos += n
        self._waiting -= n
        if self._pos >= len(self._due[0].data):
            self._due.popleft()
            self._heads = None
            self.missed += self._damaged
            self._pos = self._odd = 0
            self._sure = self._damaged = False
        self._prolong(now)

    def _prolong(self, now: float) -> None:
        """An echo is coming in, maybe later than the baud rate says (the line is slower, the
        adapter pauses): the first write's has its line time from now on."""
        if self._due:
            first = self._due[0]
            left = (len(first.data) - self._pos) * first.char_s
            first.out_at = max(first.out_at, now + left)
            first.until = max(first.until, now + left + ECHO_LATE_S)

    def _give_up(self) -> None:
        """No (more) echo of the first write is looked for."""
        self._release()     # (what was held back was not it)
        self._waiting -= len(self._due.popleft().data) - self._pos
        self._heads = None
        self._pos = self._odd = 0
        self._sure = self._damaged = False
        self.missed += 1

    def _expire(self, now: float) -> None:
        while self._due and self._due[0].until < now:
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
