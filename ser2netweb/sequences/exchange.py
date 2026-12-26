"""One question to a device and its answer (3.13.0; POST /api/v1/mappings/{id}/exchange):
send bytes, take what comes back until it ends, give the exact bytes back.

    reply = await exchange(runner, b"P\\r\\n", Until(delimiter=b"\\r\\n"), 5.0, 4096, who, "utf-8")
    reply.data, reply.ended      # b"  12.40 kg\\r\\n", "delimiter"

It holds the port alone for as long as it takes (port.attach), so no other writer's bytes get
between; everyone keeps receiving. Exchanges on one mapping take turns, and wait for
what the last job left to do and a pattern on DTR / RTS under way: `timeout` seconds at most in
all (a port that opens on connect has PORT_OPEN_WAIT_S more to open). What is read begins as
the bytes are handed to the port: a device that speaks by itself can put its own text into the
answer. No job is stored; the line's traffic history has a session in the caller's name.

The answer ends (`ended`) at the first of: delimiter (the answer ends with it), length (that
many bytes), regex (found in what came, decoded in the mapping's console encoding), gap (the
device was quiet that long after its last byte), max (max_bytes came), timeout (`timeout`
seconds after the bytes were handed over). Bytes that came in the same read after a delimiter,
a length or max are counted (`more`), not given.

An assistant token's bytes are handed over in pieces when they take long on the line, so that it can
be stopped in between (`out`: pieces.py); its `timeout` counts from the last of them.
"""
from __future__ import annotations

import asyncio
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional

from .. import asyncwait
from ..engine.bridge import MappingRunner
from .engine import Inbox, LinkError
from .pieces import Pieces
from .port import PORT_OPEN_WAIT_S, attach
from .regexwork import POOL

SEND_MAX = 64 * 1024
REPLY_MAX = 64 * 1024
TIMEOUT_RANGE_S = (0.05, 60.0)
TIMEOUT_DEFAULT_S = 5.0
GAP_RANGE_MS = (1, 10_000)
GAP_DEFAULT_MS = 100
DELIMITER_MAX = 64
REGEX_MAX = 500

# the exchanges of a runner take turns (a new runner, after a restart, has its own)
_turns: weakref.WeakKeyDictionary[MappingRunner, asyncio.Lock] = weakref.WeakKeyDictionary()


@dataclass(frozen=True)
class Until:
    """What ends an answer: any of them, whichever comes first."""
    gap_ms: float = 0
    delimiter: bytes = b""
    length: int = 0
    regex: str = ""


@dataclass
class Reply:
    data: bytes
    ended: str        # delimiter, length, regex, gap, max, timeout
    ms: int           # from handing the bytes over to the end
    more: int = 0


class NoTurn(Exception):
    """Other exchanges kept the mapping busy for the whole timeout."""


async def exchange(runner: MappingRunner, data: bytes, until: Until, timeout: float,
                   max_bytes: int, who: Any, encoding: str,
                   on_sent: Callable[[], None] = lambda: None,
                   before: Callable[[], None] = lambda: None,
                   out: Optional[Pieces] = None) -> Reply:
    """See the module docstring. Raises port.Busy (a job holds the port), port.Gone, LinkError
    ("port": not open, or not sending for `timeout`; "mapping_stopped"), NoTurn and the
    regex worker's errors (regexwork.RegexTimeout ...). `on_sent` is called once the bytes
    were handed to the port, whatever comes after; `before` just before they are, once the
    port is this call's: what it raises ends the call with nothing sent. `out`: `data` in
    pieces, `before` comes before each; on_sent() then finds in it how much went out."""
    turn = _turns.setdefault(runner, asyncio.Lock())
    mine, until_s = False, time.monotonic() + timeout

    async def take() -> None:
        nonlocal mine
        await turn.acquire()
        mine = True
    try:
        await asyncwait.wait_for(take(), timeout)
    except BaseException as e:
        if mine:   # (cancelled just as the turn came)
            turn.release()
        if isinstance(e, asyncio.TimeoutError):
            raise NoTurn from None
        raise
    try:
        async with attach(runner, f"exchange ({who.label})", encoding=encoding, who=who,
                          quiet=True, wait_s=max(0.0, until_s - time.monotonic())) as port:
            if runner.on_demand:   # (open on connect: opened for this call)
                await port.link.wait_open(PORT_OPEN_WAIT_S)
            return await _exchange(port.link, port.inbox, out or Pieces(data), until, timeout,
                                   max_bytes, encoding, on_sent, before)
    finally:
        turn.release()


async def _exchange(link: Any, inbox: Inbox, out: Pieces, until: Until, timeout: float,
                    max_bytes: int, encoding: str, on_sent: Callable[[], None],
                    before: Callable[[], None]) -> Reply:
    came = inbox.subscribe()
    try:
        inbox.take_raw()   # (what came before is no answer)
        inbox.lost = False
        start = time.monotonic()

        try:
            await out.send(link, before, timeout)
        except asyncio.TimeoutError:
            raise LinkError("port", "the bytes were handed to the port, which is not sending "
                                    f"(for {timeout:g} s; flow control?)") from None
        except OSError as e:   # (it failed while the write waited)
            raise LinkError("port", f"the serial port went away: {e}") from None
        finally:
            if link.hold.written:
                on_sent()
        end = time.monotonic() + timeout
        got, seen, last = bytearray(), 0, 0.0

        def reply(ended: str, size: Optional[int] = None) -> Reply:
            size = len(got) if size is None else size
            return Reply(bytes(got[:size]), ended, int((time.monotonic() - start) * 1000),
                         len(got) - size)
        while True:
            came.clear()
            if inbox.raw:
                got += inbox.take_raw()
                last = time.monotonic()
                ends = []   # (where the answer would end, by each)
                if until.delimiter:
                    at = got.find(until.delimiter, max(0, seen - len(until.delimiter) + 1))
                    if at >= 0:
                        ends.append((at + len(until.delimiter), "delimiter"))
                if until.length and len(got) >= until.length:
                    ends.append((until.length, "length"))
                if len(got) >= max_bytes:
                    ends.append((max_bytes, "max"))
                if ends:
                    size, why = min(ends, key=lambda e: e[0])   # (the first listed of equals)
                    return reply(why, size)
                seen = len(got)
                if until.regex and await POOL.search(until.regex,
                                                     got.decode(encoding, "replace")):
                    return reply("regex")
                if inbox.raw and time.monotonic() < end:
                    continue   # (more came while the worker looked)
            if inbox.closed:
                raise LinkError("mapping_stopped", inbox.closed)
            if inbox.lost:
                raise LinkError("port", "the serial port went away")
            now = time.monotonic()
            quiet = last + until.gap_ms / 1000 if until.gap_ms and got else end
            if now >= min(quiet, end):
                return reply("gap" if quiet <= now and quiet < end else "timeout")
            try:
                await asyncwait.wait_for(came.wait(), min(quiet, end) - now)
            except asyncio.TimeoutError:
                pass
    finally:
        inbox.unsubscribe(came)
