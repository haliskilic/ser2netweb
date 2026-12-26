"""What an assistant token's call writes to a serial port (3.14.0): handed over so that it can
still be stopped.

A port takes thousands of bytes at once, and then sends them for as long as its speed makes it
take: 4000 bytes at 1200 baud are 33 s in which nobody could stop them. So a write that takes
longer than PIECE_S on the line goes in pieces of about that much, each after a look whether it
may still go out, and each LEAD_S before the one before has left the port: the bytes stay
together on the line. Other writers' bytes are handed over whole, as ever. A client's or an MQTT
write can come between two pieces (and the look before the next one stops there), what ser2netweb
sends by itself can't (MappingRunner.undivided).

    out = Pieces(data, byte_s)              # byte_s 0: all of it at once
    await out.send(port.link, look, 5.0)    # look() raises when no more may go out
    out.sent, out.whole, out.said()         # 192, False, "192 of 4001 bytes"

What was cut off in the middle stays at the device's prompt: unfinished.py."""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from typing import Any, Optional

from .. import asyncwait
from .engine import LinkError

PIECE_S = 0.2       # of line time in one piece
LEAD_S = 0.1        # a piece is handed over so long before the port runs out of bytes
_LOOK_S = 0.01      # how often a port that is behind is looked at


class Pieces:
    """One write. `byte_s`: what a byte takes on the line (port.frame_seconds); `pause_s`: the
    pause between two characters, which then go out one at a time."""

    def __init__(self, data: bytes, byte_s: float = 0.0, pause_s: float = 0.0) -> None:
        self.data, self.byte_s, self.pause_s = data, byte_s, pause_s
        self.sent = 0       # what the port took
        self.at = 0.0       # ... and when, the last of it (monotonic)
        self.writer = ""    # ... and what it was told of who writes (port.RunnerLink.label)
        size = 1 if pause_s else max(1, int(PIECE_S / byte_s)) if byte_s > 0 else len(data)
        self.parts = [data[i:i + size] for i in range(0, len(data), max(1, size))]

    @property
    def whole(self) -> bool:
        return self.sent == len(self.data)

    @property
    def behind_s(self) -> float:
        """What may still be on its way to the device when send() returns, in seconds."""
        n = len(self.data)
        return self.byte_s * n if len(self.parts) < 2 else min(self.byte_s * n, PIECE_S + LEAD_S)

    def said(self) -> str:
        """How much went out: "12 bytes", or "5 of 12 bytes"."""
        n = len(self.data)
        return ("" if self.whole else f"{self.sent} of ") + f"{n} byte{'' if n == 1 else 's'}"

    async def send(self, link: Any, look: Callable[[], None], stall_s: float,
                   within_s: Optional[float] = None) -> None:
        """Hands everything to the port (`link`: port.RunnerLink). `look` is called right before
        each piece, with nothing awaited between. Raises what it raises, the port's errors, and
        asyncio.TimeoutError when the port took nothing more for `stall_s` or all of it took
        longer than `within_s`; `sent` says what had gone out."""
        with link.runner.undivided() if len(self.parts) > 1 else contextlib.nullcontext():
            await self._send(link, look, stall_s, within_s)

    async def _send(self, link: Any, look: Callable[[], None], stall_s: float,
                    within_s: Optional[float]) -> None:
        begun, port = time.monotonic(), None
        self.writer = getattr(link, "label", "")
        end = begun + within_s if within_s is not None else float("inf")

        async def one(part: bytes) -> None:
            nonlocal port
            look()   # (from here to the port nothing is awaited)
            now = link.runner.serial_instance
            if self.sent and now is not None and now is not port:
                # (the device may have started anew, and got the mapping's open string)
                raise LinkError("port", "the serial port was closed and opened again")
            port = now
            self.sent += len(part)
            try:
                await link.write(part)
            except LinkError:   # (it took nothing)
                self.sent -= len(part)
                raise
            finally:
                self.at = time.monotonic()
        for i, part in enumerate(self.parts):
            if i and self.pause_s:
                await asyncio.sleep(self.byte_s + self.pause_s)
            elif i:
                await self._room(link.runner, begun, stall_s, end)
            await asyncwait.wait_for(one(part), max(0.01, min(
                stall_s + 1.5 * self.byte_s * len(part), end - time.monotonic())))

    async def _room(self, runner: Any, begun: float, stall_s: float, end: float) -> None:
        """Waits until the next piece is due: by the time the bytes before it take on the line,
        and by what the port still holds of them (a device that holds it up: flow control)."""
        await asyncio.sleep(max(0.0, begun + self.sent * self.byte_s - LEAD_S - time.monotonic()))
        few, by = LEAD_S / self.byte_s, time.monotonic() + stall_s
        held = runner.status.bytes_out - runner.port_sent()
        while held > few:
            await asyncio.sleep(_LOOK_S)
            now, before = time.monotonic(), held
            held = runner.status.bytes_out - runner.port_sent()
            if held < before:
                by = now + stall_s
            if now >= min(by, end):
                raise asyncio.TimeoutError
