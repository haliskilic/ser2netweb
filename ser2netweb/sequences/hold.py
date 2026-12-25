"""The exclusive-writer hold on a mapping's serial port, as a public API: for any feature
that must write to a device alone while it works (this package's jobs through
port.attach; a replay of recorded traffic; ...).

    from ser2netweb.sequences import hold

    why = hold.unsupported(mapping, runner)       # "" when a hold can be taken there
    print(hold.other_writers(runner))             # who would be refused: [{"kind", "label"}]
    try:
        async with hold.held(runner, "replay “boot.log” (job 1a2b…, admin)", job="1a2b…") as h:
            await hold.write(runner, h, b"...", sid=session.sid)  # False: the port is not open
            await hold.send_break(runner, h, sid=session.sid, user=session.user)
        print(h.report())   # {"bytes": n, "sources": [{"source", "bytes", "breaks",
                            #  "settings", "messages"}]}: what the others were refused
    except hold.Busy as e:
        print(f"{e} holds the port")              # another holder (its label)

While a hold is in place (engine/writerhold.py has the rules): bytes other writers send —
TCP and UDP clients, web consoles, the poll string — are discarded and counted; an MQTT
write is refused with "error: <holder> holds the serial port" on <base_topic>/tx/result; a
serial BREAK and an RFC 2217 request that changes the line settings are not applied
(answered as on a read-only mapping); a command or sequence started meanwhile is refused
(REST 409 busy, with the holder's job id). The mapping's own close and open strings and
what a client's leaving puts back on the line wait until the hold ended and its last bytes
left the port. Everyone keeps receiving the device's output. A
Modbus gateway, whose Sparkplug NCMD / DCMD write to its bus, and a serial-to-serial
bridge take no hold (unsupported). One hold per mapping at a time; it ends with the
`async with` block, and a mapping that stops or restarts ends it too (a new runner has
none). What the holder sends is recorded in the line's traffic history in the name of the
session given (`sid`: its history.capture.Session, of kind "job" in its starter's name, as
port.attach opens one); without one, as ser2netweb's own (session 0).
"""
from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from ..engine.bridge import MappingRunner
from ..engine.writerhold import COUNTS, WriterHold
from .port import Busy, Gone, lines_free, unsupported

__all__ = ["COUNTS", "Busy", "Gone", "WriterHold", "held", "other_writers", "send_break",
           "unsupported", "write"]


@contextlib.asynccontextmanager
async def held(runner: MappingRunner, label: str, job: str = "") -> AsyncIterator[WriterHold]:
    """Hold `runner`'s port for the block (`label` names the holder in the other writers'
    refusals and the mapping's log; `job`: its job id, which a refused REST call gets).
    Raises Busy (the other holder's label) when the port is held already, Gone when the
    runner stopped."""
    if runner.status.state == "stopped":
        raise Gone("the mapping stopped or restarted")
    await runner.deferred_done()   # (the previous hold's last bytes out, the line put back)
    if runner.status.state == "stopped":
        raise Gone("the mapping stopped or restarted")
    h = WriterHold(label, job)
    other = runner.hold_writers(h)
    if other is not None:
        raise Busy(other.label)
    await lines_free(runner, h)
    try:
        yield h
    finally:
        runner.release_writers(h)


async def write(runner: MappingRunner, h: WriterHold, data: bytes, *, sid: int = 0) -> bool:
    """Write as the holder (drain()ed); False when the port is not open. `sid`: the
    holder's session in the line's traffic history (history.capture.Session.sid), which
    the bytes are recorded in the name of (0: ser2netweb's own)."""
    return await runner.serial_write(data, h.label, sid=sid, hold=h)


async def send_break(runner: MappingRunner, h: WriterHold, *, sid: int = 0,
                     user: str = "") -> bool:
    """A serial BREAK as the holder (a LINE_EVENT "break" by session `sid` / `user`);
    False when none was sent."""
    return await runner.send_break(h.label, sid, user, hold=h)


def other_writers(runner: Any) -> list[dict]:
    """Who else may write to the device now: what a hold would refuse."""
    fn = getattr(runner, "other_writers", None)
    return fn() if fn is not None else []
