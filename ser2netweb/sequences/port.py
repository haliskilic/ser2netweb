"""A mapping's serial port as the step engine's Link and Inbox (engine.py).

    why = unsupported(mapping, runner)          # "" when jobs can run there
    async with attach(runner, "sequence 3f2a… (admin)", encoding="utf-8") as port:
        session = Session(port.link, port.inbox, ...)
        ...
        port.hold.report()                      # what other writers sent meanwhile

attach() takes the runner's exclusive-writer hold (bridge.MappingRunner.hold_writers;
exclusive=False for a single command, which writes like any client) and watches the
device's output as a console does (runner.add_monitor: an open-on-connect port opens for
it). The mapping stopping or restarting closes the inbox: the job ends ("mapping_stopped").
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from ..engine.bridge import MappingRunner
from ..engine.writerhold import WriterHold
from .engine import Inbox, LinkError

if TYPE_CHECKING:
    from ..config import MappingConfig

# a port that opens for the job (open on connect, reconnecting) gets this long
PORT_OPEN_WAIT_S = 5.0


class Busy(Exception):
    """Another job holds the port (its label)."""


class Gone(Exception):
    """The runner stopped (the mapping was stopped or restarted: a new runner runs it)."""


def unsupported(mapping: MappingConfig, runner: Any) -> str:
    """Why commands, sequences and transfers can't run on this mapping ("" when they
    can), in English (the web layer has its own texts for the codes in REASON_CODES)."""
    return unsupported_code(mapping, runner)[1]


def unsupported_code(mapping: MappingConfig, runner: Any) -> tuple[str, str]:
    """(code, text) of why not, ("", "") when they can: kind (a serial-to-serial bridge),
    modbus (the Modbus gateway), read_only, stopped (not running)."""
    if mapping.kind != "net":
        return "kind", ("a serial-to-serial bridge passes data between its two ports: "
                        "nothing is sent to it from here")
    if mapping.network.protocol == "modbus":
        return "modbus", ("the Modbus gateway frames everything on its bus: raw commands "
                          "would corrupt its requests")
    if mapping.network.read_only:
        return "read_only", "the mapping is read-only: nothing is written to its device"
    if not isinstance(runner, MappingRunner):
        return "stopped", "the mapping is not running"
    if runner.status.state in ("stopped", "error"):
        return "stopped", "the mapping is not running"
    return "", ""


def frame_seconds(ser: Any, conf: Any) -> float:
    """Seconds one byte takes on a serial line: (1 start + data + parity + stop bits) /
    baud, read from the open port `ser` (pyserial's attributes), else from the mapping's
    settings `conf`; 0 when neither says."""
    def pick(name: str, default: Any) -> Any:
        value = getattr(ser, name, None)
        return value if value not in (None, "", 0) else getattr(conf, name, default)
    try:
        baud = float(pick("baudrate", 0))
        bits = 1 + int(pick("bytesize", 8)) + float(pick("stopbits", 1))
        bits += 0 if str(pick("parity", "N")).upper()[:1] in ("N", "") else 1
    except (TypeError, ValueError):
        return 0.0
    return bits / baud if baud > 0 else 0.0


class RunnerLink:
    """engine.Link on a runner: writes as the hold's owner (or, without a hold, as any
    writer named `label`)."""

    def __init__(self, runner: MappingRunner, label: str, hold: Optional[WriterHold]) -> None:
        self.runner, self.label, self.hold = runner, label, hold

    def _check(self) -> None:
        held = self.runner.writer_hold
        if held is not None and held is not self.hold:
            raise LinkError("busy", f"{held.label} holds the serial port")
        if self.runner.status.state == "stopped":
            raise LinkError("mapping_stopped", "the mapping stopped")

    async def write(self, data: bytes) -> None:
        self._check()
        if not await self.runner.serial_write(data, self.label, hold=self.hold):
            self._check()
            raise LinkError("port", "the serial port is not open")

    async def send_break(self) -> None:
        self._check()
        if not await self.runner.send_break(self.label, hold=self.hold):
            raise LinkError("port", "no serial BREAK was sent: the serial port is not open, "
                                    "or it can't send one")

    @property
    def byte_s(self) -> float:
        """The time one byte takes on the line: its frame (a start bit, the data bits, a
        parity bit if any, the stop bits) at the port's baud rate, as the port is set now
        (else as the mapping says); 0 when it is not known. (xmodem.py: how long a resent
        block's other copy takes to reach the device.)"""
        return frame_seconds(self.runner.serial_instance, self.runner.mapping.serial)

    def set_lines(self, dtr: Optional[bool] = None, rts: Optional[bool] = None) -> bool:
        """Set the port's DTR / RTS lines (a board's reset); False when the port is not
        open or can't."""
        ser = self.runner.serial_instance
        if ser is None:
            return False
        try:
            if dtr is not None:
                ser.dtr = dtr
            if rts is not None:
                ser.rts = rts
        except Exception:
            return False
        return True

    async def wait_open(self, timeout: float = PORT_OPEN_WAIT_S) -> bool:
        """Wait until the serial port is open (at most `timeout`)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while self.runner.serial_instance is None:
            if loop.time() >= end or self.runner.status.state == "stopped":
                return False
            await asyncio.sleep(0.05)
        return True


class _Monitor:
    """A job's view of the device's output (runner.add_monitor, as a console's)."""

    def __init__(self, inbox: Inbox) -> None:
        self.inbox = inbox

    def feed(self, data: bytes) -> None:
        self.inbox.feed(data)

    def close(self) -> None:
        self.inbox.close("the mapping stopped or restarted")


@dataclass
class Attached:
    link: RunnerLink
    inbox: Inbox
    hold: Optional[WriterHold]


@contextlib.asynccontextmanager
async def attach(runner: MappingRunner, label: str, *, exclusive: bool = True,
                 encoding: str = "utf-8", job: str = "") -> AsyncIterator[Attached]:
    """The runner's port for a job (module docstring). Raises Busy when another job
    holds it, Gone when the runner stopped (nothing would feed or close its inbox). An
    exclusive job first waits for what the previous hold left to do (runner.deferred_done:
    its last bytes out, a leaving client's line settings put back)."""
    if runner.status.state == "stopped":
        raise Gone("the mapping stopped or restarted")
    if exclusive:
        await runner.deferred_done()
        if runner.status.state == "stopped":
            raise Gone("the mapping stopped or restarted")
    hold = WriterHold(label, job) if exclusive else None
    if hold is not None:
        other = runner.hold_writers(hold)
        if other is not None:
            raise Busy(other.label)
    elif runner.writer_hold is not None:
        raise Busy(runner.writer_hold.label)
    inbox = Inbox(encoding)
    mon = _Monitor(inbox)
    runner.add_monitor(mon)
    try:
        yield Attached(RunnerLink(runner, label, hold), inbox, hold)
    finally:
        runner.discard_monitor(mon)
        if hold is not None:
            runner.release_writers(hold)
