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
With `who` (the job's starter: jobs.Who) the job is a session of kind "job" in the line's
traffic history, in that user's name: what it sends, its BREAKs, the DTR / RTS lines it
sets (serial-setting, as an RFC 2217 client's) and what it receives are recorded and
counted there (never as session 0, ser2netweb's own). An exclusive job's hold is a
hold-start and a hold-end event in its session, the end with what other writers sent
meanwhile and was discarded or refused (WriterHold.report(): by whom, how many bytes);
each of those sessions gets a write-refused event (why "held") at its first refusal.
"""
from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

from .. import asyncwait
from ..config import line_action
from ..engine.bridge import LINES_IDLE_S, LineRefused, MappingRunner
from ..engine.serial_compat import read_lines, set_lines
from ..engine.writerhold import WriterHold
from ..history.capture import Actor
from ..history.capture import Session as LineSession
from ..linesteps import parse as parse_lines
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
    if runner.stopping or runner.status.state == "error":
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
    writer named `label`); in the traffic history in the name of `session` (the job's;
    None: ser2netweb's own, session 0)."""

    def __init__(self, runner: MappingRunner, label: str, hold: Optional[WriterHold],
                 session: Optional[LineSession] = None) -> None:
        self.runner, self.label, self.hold, self.session = runner, label, hold, session
        self.on_break: Callable[[], None] = lambda: None   # one of its BREAKs is on the line

    def _sid(self) -> int:
        return self.session.sid if self.session is not None else 0

    def event(self, what: str, **details: Any) -> None:
        """A LINE_EVENT in the job's session (ser2netweb's own, session 0, without one).
        The history only queues; it never keeps a job from going on."""
        try:
            if self.session is not None:
                self.session.event(what, self.session.user, **details)
            else:
                history = getattr(self.runner, "history", None)
                if history is not None:
                    history.event(what, "", 0, **details)
        except Exception:
            pass

    def _check(self) -> None:
        held = self.runner.writer_hold
        if held is not None and held is not self.hold:
            raise LinkError("busy", f"{held.label} holds the serial port")
        if self.runner.stopping:
            raise LinkError("mapping_stopped", "the mapping stopped")

    async def write(self, data: bytes) -> None:
        self._check()
        # (the runner records it in the session's name once the port has it)
        if not await self.runner.serial_write(data, self.label, sid=self._sid(),
                                              hold=self.hold):
            self._check()
            raise LinkError("port", "the serial port is not open")
        if self.session is not None:
            self.session.bytes_in += len(data)

    async def send_break(self, ms: Optional[int] = None,
                         before: Callable[[], None] = lambda: None) -> None:
        self._check()
        begun = False

        def on_begin() -> None:
            nonlocal begun
            begun = True
            self.on_break()
        if not await self.runner.send_break(
                self.label, self._sid(),
                self.session.user if self.session is not None else "", hold=self.hold, ms=ms,
                on_begin=on_begin, before=before):
            if begun:
                self._check()
                raise LinkError("port", "the serial BREAK was cut short: the serial port closed")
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
        was = read_lines(ser)
        try:
            set_lines(ser, dtr, rts)
        except Exception:
            return False
        self.runner.lines_moved = time.monotonic()
        # (in the line's history as an RFC 2217 client's line change is: a board's reset)
        for name, value in (("dtr", dtr), ("rts", rts)):
            if value is not None:
                self.event("serial-setting", setting=name, value=value, was=was[name])
        return True

    async def play_lines(self, what: str, action: bool = False) -> None:
        """Play the pattern `what` on DTR / RTS, or the mapping's line action of that name."""
        self._check()
        text = what
        if action:
            named = line_action(self.runner.mapping.options, what)
            if named is None:
                raise LinkError("failed", f"the mapping has no line action “{what}”")
            text = named.steps
        try:
            await self.runner.play_lines(
                parse_lines(text), self.label, self._sid(),
                self.session.user if self.session is not None else "", hold=self.hold,
                action=what if action else "")
        except ValueError as e:   # (a stored action that is none)
            raise LinkError("failed", f"line action “{what}”: {e}") from None
        except LineRefused as e:
            self._check()
            raise LinkError(e.code if e.code in ("port", "busy") else "failed",
                            str(e)) from None

    async def wait_open(self, timeout: float = PORT_OPEN_WAIT_S) -> bool:
        """Wait until the serial port is open (at most `timeout`)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while self.runner.serial_instance is None:
            if loop.time() >= end or self.runner.stopping:
                return False
            await asyncio.sleep(0.05)
        return True


class _Monitor:
    """A job's view of the device's output (runner.add_monitor, as a console's); counted
    as received in the job's traffic history session."""

    def __init__(self, inbox: Inbox, session: Optional[LineSession] = None) -> None:
        self.inbox, self.session = inbox, session

    def feed(self, data: bytes) -> None:
        self.inbox.feed(data)
        if self.session is not None:
            self.session.received(len(data))

    def port_lost(self) -> None:
        self.inbox.port_lost()

    def close(self) -> None:
        self.inbox.close("the mapping stopped or restarted")


@dataclass
class Attached:
    link: RunnerLink
    inbox: Inbox
    hold: Optional[WriterHold]
    session: Optional[LineSession] = None   # the job's in the traffic history (`who`)


class Stopped(Exception):
    """The job was stopped before it had the port to itself (attach's `stopped`)."""


async def lines_free(runner: MappingRunner, hold: WriterHold, timeout: float = LINES_IDLE_S,
                     stopped: Optional[asyncio.Event] = None) -> None:
    """After `hold` was taken: a pattern on DTR / RTS or a BREAK under way ends first (at
    most `timeout` seconds), so the lines don't move under the job. Releases the hold and
    raises when that can't be (Busy), or `stopped` is set meanwhile (Stopped)."""
    try:
        idle = asyncio.ensure_future(runner.lines_idle(timeout))
        waits: set[asyncio.Future[Any]] = {idle}
        if stopped is not None:
            waits.add(asyncio.ensure_future(stopped.wait()))
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            if not idle.done():
                raise Stopped
            free = idle.result()
        finally:
            for w in waits:
                w.cancel()
        if not free:
            raise Busy("a pattern on DTR / RTS or a BREAK")
        if runner.stopping:
            raise Gone("the mapping stopped or restarted")
    except BaseException:
        runner.release_writers(hold)
        raise


@contextlib.asynccontextmanager
async def attach(runner: MappingRunner, label: str, *, exclusive: bool = True,
                 encoding: str = "utf-8", job: str = "", who: Any = None,
                 meta: Optional[dict[str, Any]] = None, start: Optional[dict[str, Any]] = None,
                 keep_session: bool = False, quiet: bool = False,
                 wait_s: Optional[float] = None,
                 stopped: Optional[asyncio.Event] = None) -> AsyncIterator[Attached]:
    """The runner's port for a job (module docstring). Raises Busy when another job
    holds it, Gone when the runner stopped (nothing would feed or close its inbox). An
    exclusive job first waits for what the previous hold left to do (runner.deferred_done:
    its last bytes out, a leaving client's line settings put back). `who`: the job's
    session in the line's traffic history (`meta`: more of its attributes; `start`: the
    details of its job-start event, first in it), closed here unless `keep_session` (the
    caller closes it, with the job's end: jobs.py). `quiet`: a hold of moments (exchange.py):
    in the log and as a hold-end event only when it discarded something. `wait_s`:
    how long it waits at most, for the previous hold and for a pattern on DTR / RTS under way
    (None: as long as these last at most); Busy after it. `stopped` ends the wait for a pattern
    (lines_free)."""
    until = time.monotonic() + wait_s if wait_s is not None else None
    if runner.stopping:
        raise Gone("the mapping stopped or restarted")
    if exclusive:
        try:   # (no time left: an idle port is still taken)
            await asyncwait.wait_for(runner.deferred_done(),
                                     None if wait_s is None else max(wait_s, 0.01))
        except asyncio.TimeoutError:
            raise Busy("the end of the last job") from None
        if runner.stopping:
            raise Gone("the mapping stopped or restarted")
    hold = WriterHold(label, job, quiet) if exclusive else None
    if hold is not None:
        other = runner.hold_writers(hold)
        if other is not None:
            raise Busy(other.label)
        await lines_free(runner, hold, LINES_IDLE_S if until is None
                         else max(0.0, until - time.monotonic()), stopped)
    elif runner.writer_hold is not None:
        raise Busy(runner.writer_hold.label)
    inbox = Inbox(encoding)
    session = _history_session(runner, label, job, who, meta)
    mon = _Monitor(inbox, session)
    link = RunnerLink(runner, label, hold, session)
    runner.add_monitor(mon)
    if session is not None and start is not None:
        link.event("job-start", **start)
    if hold is not None and not quiet:
        link.event("hold-start", job=job, label=label)
    try:
        yield Attached(link, inbox, hold, session)
    finally:
        runner.discard_monitor(mon)
        if hold is not None:
            runner.release_writers(hold)
            report = hold.report()   # (who sent what meanwhile: discarded or refused)
            if report["sources"] or not quiet:
                link.event("hold-end", job=job, label=label, discarded=report["bytes"],
                           sources=report["sources"])
        if session is not None and not keep_session:
            session.close("job ended")


def _history_session(runner: MappingRunner, label: str, job: str, who: Any,
                     meta: Optional[dict[str, Any]] = None) -> Optional[LineSession]:
    """The job's session in the line's traffic history (kind "job", `who`'s name, address
    and role), or None without a starter or a line."""
    line = getattr(runner, "history", None)
    if who is None or line is None:
        return None
    actor = getattr(who, "actor", None)
    if not isinstance(actor, str) or not actor:
        actor = Actor(who.user, "token") if getattr(who, "rest", False) else who.user
    try:   # (the history only queues; it never keeps a job from running)
        return LineSession(line, "job", who.ip, actor, who.role, job=job, label=label,
                           may_write=True, **(meta or {}))
    except Exception:
        return None
