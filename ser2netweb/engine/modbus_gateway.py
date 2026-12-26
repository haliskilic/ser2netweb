"""Modbus RTU<->TCP gateway runner.

A drop-in alternative to MappingRunner, selected when a mapping's network
protocol is ``modbus``. It listens as a Modbus/TCP server: each connected master
sends Modbus/TCP requests, which the gateway converts to Modbus/RTU, forwards on
the shared serial bus (one transaction at a time, since RTU is a single-master
bus), reads the slave's RTU reply, and returns it to that master as Modbus/TCP —
echoing the transaction id so concurrent masters don't get crossed wires. A request
whose slave doesn't answer in time is answered with exception 0x0B (gateway target
failed to respond); while the serial port is down, every request is answered with 0x0A
(gateway path unavailable) at once, and so is one that was on the bus when the port went
away. A broadcast (unit 0) write goes on the bus and, after
the turnaround delay, gets the echo a slave would have sent; a read of unit 0 can't get a
reply and is answered 0x0B at once, without touching the bus.

Shares the lifecycle shape (and the H3/H4 fixes) of MappingRunner: the same
supervised serial port (serial_link.SerialLink: reopened, and its USB identity
re-resolved, whenever it is lost) plus an asyncio TCP server, both torn down
cleanly on stop(). Masters are admitted by the same policy as bridge clients
(access.AccessPolicy: allow-list, max connections, priority IPs, kick_old_user);
a read-only gateway answers every request that is not known to be a read with
exception 01 and never puts it on the bus, and refuses MQTT/Sparkplug writes as well.
A banner, open/close strings and closeon don't apply: bytes outside Modbus frames
would break the framing.

Edge mode (MQTT enabled, poll points) reads the points off the bus on an interval, unit by
unit, and keeps track of each unit's health (_poll_unit): a unit that gives no reply to any
of its points in UNIT_OFFLINE_AFTER cycles in a row, or whose serial port stays gone that
long, is offline (logged once; a Sparkplug B node sends its DDEATH) and is polled with one
point per cycle until it answers; then all its points are read again (Sparkplug B: a DBIRTH
with those values). Requests from Modbus/TCP masters are not affected. Plain MQTT publishes
each value as text (1 / 0 for a bit), or with mqtt.value_format "json" as {"value", "ts"
(the read time, ms since the epoch), "quality": "good"}; then a point whose read fails, or
whose unit goes offline, is published once as {"value": null, "quality": "bad"} until it
reads again (encode_value).

A writable coil with "pulse_ms" is switched off again that long after MQTT switched it on
(_pulse_off): the off-write is a request of its own, which waits its turn on the bus like
any other (the bus is free during the pulse), and a mapping that stops during a pulse
writes it at once, before the port closes. A writable point with "safe_value" and
"safe_after_s" is written to that value once whoever commands it has been away that long
(_safe_watch): the broker connection, or for a Sparkplug B node with a primary host that
host (its STATE); never by a read-only mapping. An outage is counted from its first loss:
a connection that comes back ends it only once it has stayed up for SAFE_STEADY_S (at most
the points' longest safe_after_s), so a broker that takes the client and drops it again
(another client with its ID, an ACL plugin, a broker in a crash loop) is away all along;
nothing is written while the connection is up.

Traffic history (``history``: the mapping's line, history/capture.py): each master is a
session (modbus-tcp; closed with its reason and the bytes of its requests / replies), and
so are the writes from MQTT (mqtt) and Sparkplug B (sparkplug), opened with the first one.
Every request that goes on the bus is TO_DEVICE in the name of whoever made it (_REQUESTER:
a master, with the unit id it sent and its transaction id; the MQTT or Sparkplug session
for a write and its read-back; a web user's test read; 0 for the poll, a pulse's off-write
and a safe value), and the reply FROM_DEVICE to that same session with the same unit id and
transaction id; bytes no request was waiting for are FROM_DEVICE of session 0, marked
dropped. Port events, kicks and refused connections as in the bridge.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import math
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..config import (MODBUS_PULSE_MS, MODBUS_SAFE_AFTER_S, MappingConfig, ModbusPoint,
                      canonical_ip, host_port, local_echo, modbus_cache_ms,
                      modbus_client_framing, modbus_holdoff,
                      modbus_response_timeout, modbus_unit_map, modbus_urgent,
                      point_order, point_scale, poll_block_gap)
from ..history.capture import NULL_LINE, RefusalLimiter, Session
from . import modbus, netguard, sockopts, tls
from .access import AccessPolicy, connection_order, server_ssl
from .busturns import BusTurns
from .bridge import (
    FROM_DEVICE, TO_DEVICE, RunnerStatus, Tracer, describe_disconnect, fmt_duration,
    log_ignored_settings, open_tracer, retrace,
)
from .modbus_cache import AnswerStore
from .modbus_stats import BusStats
from .mqtt_pub import shown
from .serial_link import SerialLink

if TYPE_CHECKING:
    from .ha_discovery import HaDiscovery
    from .mqtt_pub import MqttPublisher
    from .sparkplug_node import SparkplugNode

READ_CHUNK = 512
# An RTU reply whose length its header does not give (FC8, FC43, user-defined codes), or
# that fails its CRC at that length, ends once the line has been quiet this long (or for
# 3.5 characters, if that is longer): well above the latency of USB serial adapters (16 ms
# by default on FTDI chips) and the 15.6 ms clock of the event loop on Windows.
SILENCE_S = 0.05
# After a request that got no reply in time (or bytes after its reply), the line has to
# be quiet this long (at most the response timeout) before the next request goes out: a
# reply that comes late is dropped then, not taken for the next request's.
GUARD_S = 0.25
# A request that got no reply in time may still be answered. For this long after it, a reply
# that could be the answer to it as well (nothing in a read's reply or an exception tells) is
# not taken for a later request's as it is (see _exchange).
OWED_S = 60.0
OWED_MAX = 8          # ... and at most this many such requests per unit are kept in mind
# A read made twice may leave an answer on its way too; the next read is then made twice as
# well, this many times in a row at most (a value that changes all the time looks the same)
OWED_AGAIN_MAX = 3
# After a broadcast (unit 0), which no slave answers: the time the slaves get to carry it
# out before the next request goes out (the Modbus serial line specification's turnaround
# delay, 100-200 ms; at most the response timeout).
TURNAROUND_S = 0.2
# Log lines about one slave's replies (cut short, not matching): at most one per this many
# seconds per kind and unit; the ones in between are counted into the next.
NOTE_EVERY_S = 60.0
# Edge mode: a unit none of whose points has answered in this many poll cycles in a row (or
# while the serial port is gone) is offline, and polled with one point per cycle from then on.
UNIT_OFFLINE_AFTER = 3
# options.modbus_holdoff_s: after this many requests in a row that got no reply from a unit,
# whoever sent them, masters' requests for it are answered 0x0B at once for a while; each
# such answer takes HELD_ANSWER_S, so that a master that asks again at once does not spin.
HOLDOFF_AFTER = 3
HELD_ANSWER_S = 0.02
# Writes from MQTT / Sparkplug B: one task per mapping writes them in the order they came,
# one at a time (a write and its read-back take their turns on the bus with the poll and
# the masters, whatever the number of commands). At most this many wait for the bus; a
# command beyond them is refused (busy).
WRITE_QUEUE_MAX = 32
# A write that waited this long for its turn is not written any more (expired): the bus is
# too slow for the commands coming in, and whoever sent it has likely given up on it.
WRITE_EXPIRE_S = 10.0
# A plain /set larger than this is refused unread (a backstop: a value is a few bytes).
SET_MAX_BYTES = 64 * 1024
# stop(): the write on the bus gets this long at most (and no longer than its reply can
# take) to finish before it is cancelled; the ones still waiting are answered at once.
WRITE_STOP_WAIT_S = 2.0
# A pulsed coil's off-write that fails (no reply, an exception, the port down) is tried
# again, PULSE_OFF_TRIES times PULSE_RETRY_S apart, then (the log says that the coil may
# still be on) every PULSE_RETRY_LATER_S until it is written, the coil is written again or
# the mapping stops. A stop gives it PULSE_OFF_TRIES more tries, PULSE_RETRY_S apart.
PULSE_OFF_TRIES = 3
PULSE_RETRY_S = 0.5
PULSE_RETRY_LATER_S = 10.0
# stop(): the off-writes of the pulses under way get this long in all, at most
PULSE_STOP_WAIT_S = 10.0
# A safe value that could not be written (the unit does not answer, the port is down) is
# tried again this often, until it is written or whoever commands the point is back.
SAFE_RETRY_S = 10.0
# An outage of whoever commands the points ends once it is back for this long (at most
# the longest safe_after_s of the mapping's points: a session as long as that is no
# flapping for any of them); a shorter session doesn't end it.
SAFE_STEADY_S = 10.0
# The mapping form's test read (read_now): at most this many points, for at most this long.
READ_NOW_MAX = 32
READ_NOW_S = 10.0

# Who the request being made is for, in the traffic history: (its session — a
# capture.Session, opened lazily in the line's store; None: ser2netweb's own, session 0 —,
# what the META record before its TO_DEVICE and FROM_DEVICE says: a master's unit id and
# transaction id, the point an MQTT write is for; None: nothing). Set by whoever makes the
# request, in its own task: a master's handler, the write queue, the mapping form's test
# read.
_REQUESTER: contextvars.ContextVar[tuple[Any, Optional[dict]]] = contextvars.ContextVar(
    "modbus_requester", default=(None, None))


def _next_timer(idle_s: float, deadline: Optional[float]) -> Optional[float]:
    """Seconds until a master's idle / max-connection-time timer fires (None = none)."""
    waits = [idle_s] if idle_s > 0 else []
    if deadline is not None:
        waits.append(max(0.0, deadline - time.monotonic()))
    return min(waits) if waits else None


# Requests answered without the bus (a read-only gateway's refusals, the port down) don't
# wait for anything: after this many requests of a master the event loop gets a turn.
MASTER_BURST = 32


# exceptions after which a write may have been carried out all the same: the slave failed at it
# or is still at it, or gave no usable reply, or the port went away
_MAY_BE_DONE = (0x04, 0x05, modbus.GATEWAY_TARGET_FAILED, modbus.GATEWAY_PATH_UNAVAILABLE)


@dataclass(eq=False)
class _Master:
    """A connected Modbus/TCP master (identity-hashed, so it can live in a set)."""
    writer: asyncio.StreamWriter
    peer: str
    priority: bool = False          # admitted from priority_client_ips
    seq: int = field(default_factory=connection_order)          # access.Client
    connected_at: float = field(default_factory=time.monotonic)
    close_reason: str = ""          # why the gateway dropped it (first cause wins)
    refused: int = 0                # requests refused because the mapping is read-only
    went_out: bool = False          # its request under way was put on the bus
    unsent: int = 0                 # answers it had given up on (RTU over TCP)
    from_memory: int = 0            # its reads answered without the bus (modbus_cache_ms)
    kicked: bool = False            # listed until its handler is done
    session: Any = None             # its traffic history session (capture.Session)
    bytes_in: int = 0               # the bytes of its requests (Modbus/TCP ADUs)
    bytes_out: int = 0              # the bytes of the replies it was sent
    reader: Optional[asyncio.StreamReader] = None

    @property
    def ended(self) -> bool:
        """It has closed its side, or the connection is gone (its handler notices only once
        the request under way is answered)."""
        return self.writer.is_closing() or (self.reader is not None and (
            self.reader.at_eof() or self.reader.exception() is not None))

    @property
    def closing(self) -> bool:
        """access.Client: it takes no place any more (max connections)."""
        return self.kicked or self.ended

    def kick(self, reason: str = "kicked") -> None:
        self.kicked = True
        self.close_reason = self.close_reason or reason
        with contextlib.suppress(Exception):
            self.writer.transport.abort()

    @property
    def sid(self) -> int:
        return self.session.sid if self.session is not None else 0


@dataclass(eq=False)
class _Write:
    """A write from MQTT / Sparkplug B, waiting for the bus (or on it)."""
    point: ModbusPoint
    value: Any
    done: Optional[Callable[[Optional[str], Any], None]] = None  # (error, value read back)
    refused: Optional[str] = None   # refused when it came: answered in its turn, not written
    source: str = ""                # where it came from, for the log: "MQTT <topic>", ...
    queued: float = field(default_factory=time.monotonic)
    stage: str = "queued"           # sent: its request is on the line; written: acknowledged
    origin: str = ""                # mqtt | sparkplug | safe-value (the traffic history's)
    wanted: Optional[Callable[[], bool]] = None  # asked when its turn on the bus has come
    doubtful: bool = False          # the exception it got may be an earlier request's


class NoReply(ValueError):
    """A poll point got no reply: its unit did not answer in time (or not usably), or the
    serial port is down (exception 0x0B / 0x0A, which the gateway makes up then).
    ``unit`` / ``seconds``: which one, and how long it had (None: the port is down)."""

    def __init__(self, text: str, unit: Optional[int] = None,
                 seconds: Optional[float] = None) -> None:
        super().__init__(text)
        self.unit, self.seconds = unit, seconds


class _Withdrawn(Exception):
    """A request that is not wanted any more once its turn on the bus has come (_Write.wanted,
    read_now's `wanted`)."""


class NotWritten(ValueError):
    """A write (write_now) that never went on the bus."""


class ReadError(str):
    """Why the test read (read_now) could not read a point: the text in English, and for the
    page, which words it in the user's language, its ``kind`` (unread, stopped, no-reply,
    port-down, exception, other) and ``values``."""
    kind: str
    values: dict[str, Any]

    def __new__(cls, text: str, kind: str = "other", **values: Any) -> ReadError:
        self = super().__new__(cls, text)
        self.kind, self.values = kind, values
        return self

    @classmethod
    def of(cls, e: Exception) -> ReadError:
        text = str(e) or type(e).__name__
        if isinstance(e, NoReply):
            if e.unit is None:
                return cls(text, "port-down")
            return cls(text, "no-reply", unit=e.unit, seconds=f"{e.seconds:g}")
        if isinstance(e, modbus.SlaveException):
            return cls(text, "exception", code=f"0x{e.code:02x}", number=e.code)
        return cls(text)


@dataclass(eq=False)
class _Unit:
    """A polled Modbus unit (slave address) and how it is doing (see _poll_unit)."""
    unit: int
    points: list[ModbusPoint] = field(default_factory=list)
    state: str = "unknown"      # unknown (not polled yet) | online | offline
    cause: str = ""             # offline: "no reply" (the unit) or "port down" (the port)
    misses: int = 0             # poll cycles in a row in which none of its points answered,
    miss_cause: str = ""        # ... all for this cause (another one starts the count over)
    since: float = 0.0          # time.time() when it went online / offline
    since_mono: float = 0.0     # the same by time.monotonic(): how long ago that was
    errors: int = 0             # point reads that failed, in this run
    probe: int = 0              # offline: which point the next probe reads (each in turn)
    blocks: Optional[list] = None  # block reads: its points as _Blocks (None: one by one)

    def as_dict(self) -> dict:
        """For RunnerStatus.units (the dashboard, the REST API, /metrics, notifications)."""
        return {"unit": self.unit, "state": self.state, "cause": self.cause,
                "since": int(self.since) if self.since else None, "errors": self.errors}


@dataclass(eq=False)
class _Silence:
    """How a unit answers, whoever asks it (options.modbus_holdoff_s; see _hold_left)."""
    misses: int = 0             # requests in a row that got no reply
    until: float = 0.0          # held off until (time.monotonic(); 0: it is not)
    until_wall: float = 0.0     # the same by time.time(), for the status
    held: int = 0               # requests answered at once, in this run
    answered: bool = False      # it has answered at least once
    since: float = 0.0          # time.time() of its first answer / the last change


@dataclass(eq=False)
class _Block:
    """Points of one unit and function read with one request (block reads)."""
    fn: int
    start: int                  # the first register (coil, input) read
    count: int                  # how many
    points: list = field(default_factory=list)
    single: bool = False        # its points are read one at a time (the slave refused it)


@dataclass
class _Reads:
    """What one round of point reads gave."""
    values: dict = field(default_factory=dict)
    stamps: dict = field(default_factory=dict)  # when each value was read (ms since the epoch)
    failed: list = field(default_factory=list)  # (point, error)
    answered: bool = False      # the unit answered at least once (a value or an exception)

    def drop(self, name: str) -> None:
        """A point written after it was read here: what was read before the write is out
        of date (the write's read-back has reported the point already)."""
        self.values.pop(name, None)
        self.stamps.pop(name, None)
        self.failed = [(p, e) for p, e in self.failed if p.name != name]


class ModbusGatewayRunner:
    def __init__(self, mapping: MappingConfig, logger=None, trace_dir: Optional[str] = None,
                 state_dir: Optional[str] = None, history=None):
        self.mapping = mapping
        self.trace_dir = trace_dir
        self.state_dir = state_dir  # the data folder: what a Sparkplug node keeps across runs
        self._tracer: Optional[Tracer] = None
        self.status = RunnerStatus(state="stopped")
        self.log = logger
        # the mapping's traffic history line (see the module docstring)
        self.history = history if history is not None else NULL_LINE
        self._refusals = RefusalLimiter(summary=self._refusals_held)   # refusals recorded: per address and in all
        self._sessions: dict[str, Session] = {}  # mqtt / sparkplug -> their session
        self._write_counts: dict[str, int] = {}  # ... and the writes made for each
        self._reply_to: tuple[Any, Optional[dict]] = (None, None)  # the request on the bus
        self._serial_task: Optional[asyncio.Task] = None
        self._server: Optional[netguard.Listener] = None
        self._stop = asyncio.Event()
        # the RTU bus; is_open / ready say whether requests can reach it right now
        self._link = SerialLink(mapping.serial, self.status, self._stop, self._log,
                                owner=mapping.name)
        self._link.history = self.history
        self._bus_lock = BusTurns()          # RTU is single-master: one txn at a time
        self._urgent = modbus_urgent(mapping.options)   # whose requests go first
        self._clients: set[_Master] = set()
        self._monitors: set = set()           # browser console observers (read the bus)
        self._traffic: set = set()            # live hex view observers
        self._mqtt: Optional[MqttPublisher] = None  # optional MQTT publisher for register polling
        self._sparkplug: Optional[SparkplugNode] = None  # payload format sparkplug_b
        # plain MQTT: Home Assistant's discovery (the supervisor's keeps a file)
        self.ha: Optional[HaDiscovery] = None
        self._writes: deque[_Write] = deque()  # MQTT writes waiting for the bus, in order
        self._writer: Optional[asyncio.Task] = None  # writes them, one at a time
        self._closing = False  # stop() has begun: no more MQTT writes are taken
        self._poll_task: Optional[asyncio.Task] = None
        self._publish_error = ""   # the last publishing failure logged by the poll loop
        # plain MQTT: the command topic of each writable point, matched exactly (a point
        # name is never read back out of a topic)
        base = mapping.mqtt.base_topic.rstrip("/")
        self._set_points: dict[str, ModbusPoint] = {
            f"{base}/{p.name}/set": p for p in mapping.modbus_poll.points if p.writable}
        self._access = AccessPolicy(mapping.network)
        self._refusal_log = netguard.RefusalLog(self._log)  # refused connections
        # one RTU character on the line (start bit, 8 data bits, parity or a 2nd stop bit,
        # stop bit), and the silence that ends a reply its header does not size
        baud = max(1, mapping.serial.baudrate)
        self._char_s = 11 / baud
        self._gap = max(SILENCE_S, 3.5 * self._char_s)
        self._resp_timeout = modbus_response_timeout(mapping.options)
        # the unit ids masters send that go to another RTU unit (their replies keep the id)
        self._unit_map = modbus_unit_map(mapping.options)
        # the pause for units that don't answer (modbus_holdoff_s), and how each has answered
        # on the port that is open (its reader)
        self._holdoff = modbus_holdoff(mapping.options)
        # what became of the requests on the line, per unit; of the one on it now: how long
        # its reply took, and whether one came that could not be used
        self._stats = BusStats()
        self._took: Optional[float] = None
        self._damaged = False
        # the last answers to reads (modbus_cache_ms), of the open port (its reader)
        cache_ms = modbus_cache_ms(mapping.options)
        self._answers = AnswerStore(cache_ms / 1000) if cache_ms else None
        self._answers_of: Any = None
        self._from_memory = 0   # masters' reads answered so, in this run
        self._framing = modbus_client_framing(mapping.options)   # what masters speak
        self._silences: dict[int, _Silence] = {}
        self._silences_on: Any = None
        self._notes: dict[tuple[str, int], tuple[float, int]] = {}  # see _note
        # the line may still carry a reply to an earlier request (see _settle): since when
        # (loop time; None: it does not); per unit the requests that got no reply (PDUs,
        # oldest first) and when the last of them was given up (loop time); the longest a
        # unit has taken to answer in time (seconds)
        self._dirty: Optional[float] = None
        self._owed: dict[int, tuple[float, list[bytes]]] = {}
        self._slowest: dict[int, float] = {}
        self._owed_again: dict[int, int] = {}  # reads made twice in a row (OWED_AGAIN_MAX)
        # serial.advanced.local_echo: "on" (each request comes back first), "off" (none does)
        # or "auto", learnt per open port:
        self._echo_mode = local_echo(mapping.serial)
        self.status.echo = {"on": True, "off": False}.get(self._echo_mode)
        # the open port (its reader) whose adapter echoes what is sent, None: none does; and
        # the one of which it is known whether it does (see _look_for_echo)
        self._echo_on: Any = None
        self._echo_known: Any = None
        self._refused_soon: dict[str, list[_Write]] = {}  # see _refuse_soon
        # edge mode: the polled units, in the order their first point is listed (a point on
        # unit 0, the broadcast address, is never read: no slave answers a broadcast), and the
        # points whose last read failed (True: that was logged)
        self._units: dict[int, _Unit] = {}
        for p in mapping.modbus_poll.points:
            if p.unit != modbus.BROADCAST and _polled(p):
                self._units.setdefault(p.unit, _Unit(p.unit)).points.append(p)
        self._block_gap = poll_block_gap(mapping.modbus_poll)
        if self._block_gap is not None:
            for u in self._units.values():
                u.blocks = plan_blocks(u.points, self._block_gap)
        self._failing: dict[str, bool] = {}
        # each polled point's last read, for the status (RunnerStatus.points)
        self._last: dict[str, dict] = {
            p.name: {"name": p.name, "unit": u.unit, "value": None, "ts": None, "error": ""}
            for u in self._units.values() for p in u.points}
        self._bad: set[str] = set()  # plain JSON values: points last published as "bad"
        # pulsed coils that are on: the task that writes each one off again; every such
        # task still running (also one whose coil was written again meanwhile, while its
        # request is on the line), with the job of its off-write (its stage: whether that
        # request is on the line now); stop() sets the event, and they write at once
        self._pulses: dict[str, asyncio.Task] = {}
        self._pulse_tasks: dict[asyncio.Task, _Write] = {}
        self._pulse_now = asyncio.Event()
        # safe values: the points that have one (none for a read-only mapping), whether
        # whoever commands them is there (see _supervision), and the task that writes
        # them while it is not
        self._safe_points: list[tuple[ModbusPoint, Any, float]] = [
            (p, *usable) for p in mapping.modbus_poll.points
            if (usable := _safe(p)) is not None and not mapping.network.read_only]
        self._supervised = False
        self._safe_task: Optional[asyncio.Task] = None
        self._safe_due: dict[str, float] = {}   # points still to write in this outage: when
        self._safe_again: set[str] = set()      # written in it, and commanded since: once more
        self._safe_away = asyncio.Event()  # set while whoever commands them is not there
        self._safe_steady: Optional[asyncio.TimerHandle] = None  # (see _supervision)
        self._cycle: Optional[_Reads] = None  # the reads of the unit being polled (see _Reads.drop)

    def _log(self, msg: str) -> None:
        if self.log:
            self.log(msg)

    @property
    def tracer(self) -> Optional[Tracer]:
        """The trace writer while the mapping runs with tracing on."""
        return self._tracer

    async def retrace(self) -> bool:
        """Open or close the trace as the options ask for now (bridge.retrace)."""
        return await retrace(self, self.trace_dir, self._log)

    @property
    def listener(self) -> Optional[netguard.Listener]:
        """The Modbus TCP listener while the mapping runs, else None."""
        return self._server

    # ---- console monitors (watch the raw bus) ----
    def add_monitor(self, mon) -> None:
        self._monitors.add(mon)

    def discard_monitor(self, mon) -> None:
        self._monitors.discard(mon)

    def _feed_monitors(self, data: bytes) -> None:
        for mon in list(self._monitors):
            mon.feed(data)

    def add_traffic_monitor(self, mon) -> None:
        self._traffic.add(mon)

    def discard_traffic_monitor(self, mon) -> None:
        self._traffic.discard(mon)

    def _feed_traffic(self, direction: int, data: bytes) -> None:
        for mon in list(self._traffic):
            mon.feed_traffic(direction, data)

    def wake_serial(self) -> None:
        """A serial device was plugged in (PortWatcher): try the port now if it is waiting
        to be opened again."""
        self._link.wake()

    async def serial_write(self, data: bytes, source: str = "", *, sid: int = 0) -> bool:
        # the modbus console is observe-only (injecting raw bytes would corrupt
        # the request/response framing on the shared bus)
        return False

    # ---------------- lifecycle ----------------
    async def start(self) -> None:
        self._stop.clear()
        self._closing = False
        net = self.mapping.network
        # the listener first (as MappingRunner.start): a start that fails there has opened
        # neither the serial port nor a broker connection, so it can be tried again
        self._server = await netguard.start_server(
            self._on_client, netguard.listen_hosts(net), net.port, ssl=server_ssl(net),
            allowed=self._allowed_tls, log=self._log)
        self._log(f"modbus gateway listening on {netguard.listen_where(net, self._server.sockets)}"
                  f" ({'TLS, ' if net.tls else ''}{sockopts.describe(net)})"
                  + {"rtu": "; masters speak RTU over TCP",
                     "auto": "; masters speak Modbus/TCP or RTU over TCP"}.get(self._framing, ""))
        if self._stop.is_set():  # stopped while the listener came up: it found none to close,
            await self.stop()    # and no serial port, MQTT client or polling is started
            return
        try:
            self._tracer = open_tracer(self.mapping, self.trace_dir, self._log, self.status)
            self.status.bus = self._bus_status
            self.status.state = "running"  # the serial side reports its own from here on
            self.status.last_error = ""
            # the port is read per transaction; the link only watches for it going away
            self._serial_task = asyncio.create_task(
                self._link.run(self._link.hold_open), name=f"modbus-serial:{self.mapping.name}")
            self._log_policy()
            log_ignored_settings(self.mapping, self._log)
            # optional edge mode: poll Modbus registers off the bus and publish to MQTT
            # (plain topics, or as a Sparkplug B edge node); writable points take values back
            if self.mapping.mqtt.enabled and self.mapping.modbus_poll.points:
                mq = self.mapping.mqtt
                self._pulse_now.clear()
                self._supervised = False
                if mq.payload_format == "sparkplug_b":
                    from .sparkplug_node import SparkplugNode, first_bdseq
                    # (it reads and writes a file, flushed to the disk: not on the event loop)
                    first = await asyncio.to_thread(first_bdseq, self.mapping, self.state_dir)
                    if self._stop.is_set():  # stopped meanwhile
                        await self.stop()
                        return
                    self._sparkplug = SparkplugNode(self.mapping, self._log, functools.partial(
                        self._write_soon, source="Sparkplug DCMD"), state_dir=self.state_dir,
                        supervision=self._supervision, first=first)
                    self._mqtt = self._sparkplug.publisher()
                else:
                    from .ha_discovery import HaDiscovery
                    from .mqtt_pub import MqttPublisher
                    ha = self.ha = self.ha or HaDiscovery(self.mapping, self._log)
                    self._mqtt = MqttPublisher(
                        mq, logger=self._log,
                        subscriptions={**dict.fromkeys(self._set_points, self._on_set_message),
                                       **ha.subscriptions()},
                        accept_retained=bool(mq.apply_retained_set),
                        state_topics=ha.subscriptions(),
                        on_connect=self._broker_connected,
                        on_link=self._supervision)
                    ha.attach(self._mqtt)
                self.status.mqtt = self._mqtt.state
                self._mqtt.connect()
                self._watch_safe()  # (from the start: a broker that never comes counts)
                self._report_units()
                self._poll_task = asyncio.create_task(
                    self._poll_loop(), name=f"modbus-poll:{self.mapping.name}")
        except BaseException:
            await self.stop()
            raise

    async def stop(self) -> None:
        self._closing = True  # MQTT / Sparkplug writes are refused from now on
        self._stop.set()
        self._refusals.cancel()
        if self._server is not None:
            self._server.close()
        for c in list(self._clients):
            c.kick("gateway stopped")
        for mon in list(self._monitors) + list(self._traffic):
            mon.close()
        self._monitors.clear()
        self._traffic.clear()
        if self._poll_task is not None:
            if self._pulse_tasks or (self._writer is not None and not self._writer.done()):
                # a last write follows: the slave may be answering the poll's request, and
                # would not hear a write sent into its reply
                await asyncio.wait({self._poll_task}, timeout=min(
                    self._resp_timeout + GUARD_S, WRITE_STOP_WAIT_S))
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            except Exception as e:  # it had died: say why, and still send NDEATH etc. below
                self._log(f"polling had stopped: {e!r}")
            self._poll_task = None
        if self._safe_steady is not None:
            self._safe_steady.cancel()
            self._safe_steady = None
        if self._safe_task is not None:
            self._safe_task.cancel()
            self._safe_task = None
        await self._end_writes()  # (their answers go out before the MQTT connection closes)
        await self._end_pulses()  # (a coil that is on for a pulse goes off before the port closes)
        if self._sparkplug is not None:
            sparkplug, self._sparkplug = self._sparkplug, None
            self._mqtt = None
            await sparkplug.aclose()  # NDEATH, then disconnect
        elif self._mqtt is not None:
            mqtt, self._mqtt = self._mqtt, None
            if self.ha is not None:
                await self.ha.close()
            await mqtt.aclose()
        self.status.mqtt = {}
        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), timeout=5.0)
            self._server = None
        if self._serial_task:
            self._serial_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._serial_task
            self._serial_task = None
        await self._link.close()
        if self._tracer:
            await self._tracer.aclose()
            self._tracer = None
        for origin, session in self._sessions.items():  # the MQTT / Sparkplug writes'
            session.close("mapping stopped", writes=self._write_counts.get(origin, 0),
                          bytes_in=session.bytes_in, bytes_out=session.bytes_out)
        self._sessions.clear()
        self._write_counts.clear()
        self.status.state = "stopped"
        self.status.client_count = 0
        self.status.clients = []
        self.status.units = []
        self.status.points = []
        self.status.safe = {}
        self.status.bus = None
        self._log("modbus gateway stopped")

    # ---------------- one RTU transaction on the shared bus ----------------
    async def _transaction(self, unit: int, pdu: bytes, job: Optional[_Write] = None,
                           master: Optional[_Master] = None,
                           wanted: Optional[Callable[[], bool]] = None) -> bytes:
        """One request on the RTU bus and its reply (or the exception the gateway answers in
        its place); ``job``: the MQTT write it is for (marked sent once it is on the line;
        raises _Withdrawn if it is not wanted any more when its turn has come: also a read's
        ``wanted``); ``master``: who asked, if it was a Modbus/TCP master. Once the mapping is stopping only the
        gateway's own last writes (a ``job``) still go on the bus."""
        function = pdu[0] if pdu else 0
        if self._link.down:  # the port is gone (reconnecting): answer now, don't queue
            return modbus.exception_pdu(function, modbus.GATEWAY_PATH_UNAVAILABLE)
        if unit == modbus.BROADCAST and modbus.is_read_request(pdu):
            # no slave answers a broadcast, so a read of unit 0 can't get a reply: nothing
            # goes on the bus, and the master gets at once what it got after the timeout
            return modbus.exception_pdu(function, modbus.GATEWAY_TARGET_FAILED)
        if (known := self._remembered(unit, pdu, master)) is not None:
            return known
        if master is not None and self._hold_left(unit) > 0:
            return await self._answer_held(unit, function)
        if not self._link.is_open:
            # the first open at start-up is still under way: wait a little for it, outside
            # the bus lock, so queued requests wait together and not one timeout each
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._link.ready.wait(), timeout=self._resp_timeout)
        async with self._bus_lock.turn(self._goes_first(pdu, master)):
            reader, writer = self._link.reader, self._link.writer
            if reader is None or writer is None:  # not open (yet), or lost meanwhile
                return modbus.exception_pdu(function, modbus.GATEWAY_PATH_UNAVAILABLE)
            # (another master may have asked the same while this waited for the bus)
            if (known := self._remembered(unit, pdu, master)) is not None:
                return known
            # (the unit may have gone silent meanwhile)
            if master is None or self._hold_left(unit) <= 0:
                return await self._on_the_bus(reader, writer, unit, pdu, job, master,
                                              job.wanted if job is not None else wanted)
        return await self._answer_held(unit, function)

    async def _on_the_bus(self, reader, writer, unit: int, pdu: bytes, job: Optional[_Write],
                          master: Optional[_Master],
                          wanted: Optional[Callable[[], bool]] = None) -> bytes:
        """_transaction once the bus is this request's and the port open."""
        function = pdu[0] if pdu else 0
        try:
            if (function in (5, 6, 22) and unit != modbus.BROADCAST
                    and self._echo_mode == "auto" and self._echo_known is not reader
                    and not (self._closing and job is None)):
                await self._look_for_echo(reader, writer, unit, pdu)
            if self._closing and job is None:
                return modbus.exception_pdu(function, modbus.GATEWAY_PATH_UNAVAILABLE)
            if wanted is not None and not wanted():
                raise _Withdrawn
            if (master is not None and master.writer.is_closing()
                    and modbus.is_read_request(pdu)):  # nobody is left to take the answer
                return modbus.exception_pdu(function, modbus.GATEWAY_PATH_UNAVAILABLE)
            self._reply_to = _REQUESTER.get()
            await self._settle(reader)  # drop what the line holds, then send
            # (a read longer than its function says may be more than a read to a slave, and
            # to another one)
            reads = modbus.is_read_request(pdu)
            whole = not reads or modbus.read_request_whole(pdu)
            stale = self._answers if not (reads and whole) else None
            changed = unit if whole else modbus.BROADCAST
            if stale is not None:
                stale.drop(changed)
            if master is not None:
                master.went_out = True
            try:
                rpdu = await self._exchange(reader, writer, unit, pdu, job)
            finally:    # (whatever came of it)
                if stale is not None:
                    stale.drop(changed)
        except asyncio.TimeoutError:  # (an OSError too, since Python 3.11)
            return modbus.exception_pdu(function, modbus.GATEWAY_TARGET_FAILED)
        except (ConnectionError, OSError):  # the port went away meanwhile
            return modbus.exception_pdu(function, modbus.GATEWAY_PATH_UNAVAILABLE)
        self._unit_answered(unit, rpdu is not None)
        if unit != modbus.BROADCAST:
            self._stats.count(unit, rpdu, self._took, self._damaged)
        if self._answers is not None and rpdu is not None:
            if self._answers_of is not reader:  # (another port: maybe other units)
                self._answers.drop(modbus.BROADCAST)
                self._answers_of = reader
            self._answers.keep(unit, pdu, rpdu)
        if rpdu is None:  # no reply from that slave in time
            return modbus.exception_pdu(function, modbus.GATEWAY_TARGET_FAILED)
        return rpdu

    def _remembered(self, unit: int, pdu: bytes, master: Optional[_Master]) -> Optional[bytes]:
        """The answer to a master's read from memory (modbus_cache_ms), or None: it goes to
        the unit. The poll, MQTT and the form's test read always do."""
        if self._answers is None or master is None or self._answers_of is not self._link.reader:
            return None
        known = self._answers.answer(unit, pdu)
        if known is not None:
            master.from_memory += 1
            self._from_memory += 1
        return known

    def reset_stats(self) -> None:
        """Count the requests of each unit afresh from now on."""
        self._stats.reset()

    def _goes_first(self, pdu: bytes, master: Optional[_Master]) -> bool:
        """options.modbus_urgent: whether a request goes ahead of the others that wait."""
        return ((self._urgent in ("writes", "both") and not modbus.is_read_request(pdu))
                or (self._urgent in ("priority-masters", "both")
                    and master is not None and master.priority))

    def _bus_status(self) -> dict:
        """RunnerStatus.bus: the line in the last minute (how busy it was, how long requests
        waited for it), and what became of the requests of each unit since the start."""
        waits = self._bus_lock.waits()
        return {"since": int(self._stats.since), "busy_percent": self._bus_lock.busy_percent(),
                "busy_s": round(self._bus_lock.busy_s, 3), "units": self._stats.as_list(),
                "wait_ms": None if waits is None else round(waits[0] * 1000),
                "wait_max_ms": None if waits is None else round(waits[1] * 1000),
                **({"from_memory": self._from_memory} if self._answers is not None else {})}

    # ---- units that don't answer (options.modbus_holdoff_s)
    def _hold_left(self, unit: int) -> float:
        """For how many seconds more a master's request for ``unit`` is answered without the
        bus (0: it is not held off). Another port than the units went silent on: they are
        asked again."""
        if not self._holdoff:
            return 0.0
        if self._link.reader is not self._silences_on:
            self._silences_on = self._link.reader
            for each in self._silences.values():
                each.misses, each.until = 0, 0.0
            self._report_units()
        s = self._silences.get(unit)
        return max(0.0, s.until - time.monotonic()) if s is not None else 0.0

    def _unit_answered(self, unit: int, answered: bool) -> None:
        """A request for ``unit`` was on the bus and got a reply (an exception of the slave's
        is one), or none. The one that asks it again after a hold-off, and gets none, begins
        the next."""
        if not self._holdoff or unit == modbus.BROADCAST:
            return
        self._hold_left(unit)   # (another port: counted from here)
        s = self._silences.setdefault(unit, _Silence())
        was_held, first = s.until > 0, answered and not s.answered
        if answered:
            s.misses, s.until, s.answered = 0, 0.0, True
        else:
            s.misses += 1
            if s.misses >= HOLDOFF_AFTER:
                s.until = time.monotonic() + self._holdoff
                s.until_wall = time.time() + self._holdoff
        if (s.until > 0) != was_held:
            self._note("held" if s.until else "held over", unit, (
                f"unit {unit}: no reply to {s.misses} requests in a row; masters' requests for "
                f"it are answered with exception 0x0B at once, and it is asked again every "
                f"{self._holdoff} s" if s.until else
                f"unit {unit} answers again; {s.held} request(s) were answered at once so far"))
        if first or (s.until > 0) != was_held:
            s.since = time.time()
        if first or s.until or was_held:
            self._report_units()

    async def _answer_held(self, unit: int, function: int) -> bytes:
        s = self._silences[unit]
        s.held += 1
        self._report_units()
        await asyncio.sleep(HELD_ANSWER_S)
        return modbus.exception_pdu(function, modbus.GATEWAY_TARGET_FAILED)

    async def _look_for_echo(self, reader, writer, unit: int, pdu: bytes) -> None:
        """Before the first single write (``pdu``: FC5, FC6, FC22) on an open port that has
        not shown yet whether its adapter echoes what is sent: read what it writes to, once.
        The slave's reply to such a write looks like the echo; a read's does not, and whether
        its request comes back shows even if the slave refuses it or does not answer."""
        self._reply_to = (None, None)  # (the gateway's own request, like a poll's)
        await self._settle(reader)
        await self._exchange(reader, writer, unit, bytes(
            [modbus.READ_COILS if pdu[0] == 5 else modbus.READ_HOLDING]) + pdu[1:3].ljust(
                2, b"\0") + b"\0\x01", None)
        if self._echo_known is not reader:   # (bytes, but no copy of the request: noise)
            self._learn_echo(reader, False)

    async def _send(self, writer, rtu_req: bytes, job: Optional[_Write]) -> float:
        """Put a request on the line; returns when it will have gone out (loop time)."""
        requester, meta = self._reply_to
        self._feed_monitors(b"\xbb tx " + rtu_req)
        if self._tracer:
            self._tracer.write("net>ser", rtu_req)
        if requester is not None:
            requester.bytes_in += len(rtu_req)
        self.history.to_device(requester.sid if requester is not None else 0,
                               rtu_req, **(meta or {}))
        self._feed_traffic(TO_DEVICE, rtu_req)
        writer.write(rtu_req)
        if job is not None:
            job.stage = "sent"
        await writer.drain()
        self.status.bytes_out += len(rtu_req)
        # drain() returns once the OS has the request, which then still takes its time on
        # the line: the response timeout starts after that
        return asyncio.get_running_loop().time() + len(rtu_req) * self._char_s

    async def _exchange(self, reader, writer, unit: int, pdu: bytes,
                        job: Optional[_Write]) -> Optional[bytes]:
        """Send a request and read its reply (its PDU; None: none in time).

        A reply that could also be the late answer to an earlier request which got none in
        time (_owed) is not taken as it is. A read is made once more: its first answer is
        dropped, the line has to be quiet for a while (_patience), and what then answers is
        this request's. If the two answers differ, the first was an earlier request's, and one
        of this read's own may still come: the next read is made twice as well. A write is
        never sent twice: a second reply is waited for, and the last one counts; an exception
        that stays alone marks ``job`` doubtful."""
        loop = asyncio.get_running_loop()
        rtu_req = modbus.rtu_wrap(unit, pdu)
        buf = bytearray()
        again = False  # an answer to this read, sent twice, is still on its way
        self._took, self._damaged = None, False
        try:
            sent = await self._send(writer, rtu_req, job)
            if unit == modbus.BROADCAST:
                await self._turnaround(reader, sent)
                return modbus.broadcast_reply(pdu)  # (a write: what each slave would answer)
            frame = await self._read_reply(reader, buf, unit, pdu, sent)
            self._took = loop.time() - sent
            if frame is not None and not self._could_be_late(unit, frame):
                self._slowest[unit] = max(self._slowest.get(unit, 0.0), loop.time() - sent)
            elif frame is not None and (modbus.is_read_request(pdu)
                                        and modbus.read_request_whole(pdu)):
                first = frame
                self._dropped(first + bytes(buf))
                buf.clear()
                self._dirty = loop.time()
                at, owed = self._owed[unit]  # (the oldest that ``first`` can answer: answered)
                answered = next(i for i, o in enumerate(owed)
                                if not modbus.reply_mismatch(o, first[1:-2]))
                self._owed[unit] = (at, [*owed[answered + 1:], pdu])
                await self._settle(reader, self._patience(unit))
                again = self._owed.pop(unit, None) is not None  # (none came meanwhile)
                sent = await self._send(writer, rtu_req, job)
                frame = await self._read_reply(reader, buf, unit, pdu, sent)
                self._took = loop.time() - sent
                again = again and frame is not None and frame != first
                if frame is not None and frame != first:
                    self._note("doubt", unit, f"unit {unit}: a reply to FC{pdu[0]} came while "
                               "an earlier request had got none in time, maybe the late one to "
                               "that; it was dropped and the request sent again")
            elif frame is not None:
                frame = await self._last_reply(reader, buf, unit, pdu, sent, frame, job)
        except (ConnectionError, OSError):
            raise
        except BaseException:  # cancelled: the slave may still answer
            self._give_up(unit, pdu)
            raise
        if frame is None:
            self._give_up(unit, pdu)
            return None
        self._owed.pop(unit, None)  # (a slave answers in order)
        self._owed_again[unit] = self._owed_again.get(unit, 0) + 1 if again else 0
        if 0 < self._owed_again[unit] <= OWED_AGAIN_MAX:
            self._owed[unit] = (loop.time(), [pdu])
        self._delivered(frame)
        if buf:  # bytes after the reply: more may be on its way
            self._dropped(buf)
            self._dirty = loop.time()
        return frame[1:-2]

    async def _last_reply(self, reader, buf: bytearray, unit: int, pdu: bytes, sent: float,
                          frame: bytes, job: Optional[_Write]) -> bytes:
        """``frame`` answers a write, or an earlier request that got no reply: wait for
        another one (for an exception as long as the write's own reply may take) and return
        the last, unless as many came as were owed."""
        loop = asyncio.get_running_loop()
        count = 0
        while True:
            count += 1
            owed = self._owed.get(unit, (0.0, []))[1]
            if count > sum(not modbus.reply_mismatch(o, frame[1:-2]) for o in owed):
                return frame
            refused = bool(frame[1] & 0x80)
            until = (sent + self._resp_timeout if refused
                     else loop.time() + self._patience(unit))
            later = await self._read_reply(reader, buf, unit, pdu, sent, until)
            if later is None:
                if refused and job is not None:
                    job.doubtful = True
                return frame
            self._dropped(frame)
            frame = later

    def _give_up(self, unit: int, pdu: bytes) -> None:
        """A request went out and got no reply (or was not waited for any longer)."""
        now = asyncio.get_running_loop().time()
        self._dirty = now
        if unit != modbus.BROADCAST:
            self._owed[unit] = (now, [*self._owed.get(unit, (0.0, []))[1], pdu][-OWED_MAX:])

    def _could_be_late(self, unit: int, frame: bytes) -> bool:
        """Whether a reply frame could as well answer a request that got no reply."""
        at, requests = self._owed.get(unit, (0.0, []))
        if requests and asyncio.get_running_loop().time() - at > OWED_S:
            del self._owed[unit]
            return False
        return any(not modbus.reply_mismatch(o, frame[1:-2]) for o in requests)

    def _patience(self, unit: int) -> float:
        """How long to wait for one more reply that may be on its way: well above what the
        unit has needed so far (not known yet: the response timeout)."""
        usual = self._slowest.get(unit)
        return max(min(GUARD_S, self._resp_timeout),
                   self._resp_timeout if usual is None else min(2 * usual, self._resp_timeout))

    async def _read_point(self, p, wanted: Optional[Callable[[], bool]] = None):
        """One poll point's current value off the bus (bool for coils / discrete inputs and
        a register's bit, text for a string, a number for the other registers). Raises
        NoReply if the unit did not answer (or the port is down), ValueError for an answer
        that is not a value (an exception, ...)."""
        if p.fn in (modbus.READ_COILS, modbus.READ_DISCRETE_INPUTS):
            rpdu = await self._transaction(p.unit, modbus.read_bits_pdu(p.fn, p.address, 1),
                                           wanted=wanted)
            self._check_answered(rpdu, p)
            return modbus.decode_bits(modbus.response_data(rpdu, p.fn), 1)[0]
        rpdu = await self._transaction(p.unit, modbus.read_pdu(p.fn, p.address, _registers(p)),
                                       wanted=wanted)
        self._check_answered(rpdu, p)
        return decode_point(p, modbus.response_data(rpdu, p.fn))

    def _check_answered(self, rpdu: bytes, p) -> None:
        """Raise NoReply for the exceptions the gateway answers itself when no reply came:
        0x0B (none in time, or none that could be used) and 0x0A (the port is down)."""
        if len(rpdu) == 2 and rpdu[0] & 0x80:
            if rpdu[1] == modbus.GATEWAY_TARGET_FAILED:
                raise NoReply(f"no reply from unit {p.unit} within {self._resp_timeout:g} s",
                              p.unit, self._resp_timeout)
            if rpdu[1] == modbus.GATEWAY_PATH_UNAVAILABLE:
                raise NoReply("the serial port is down")

    def _publish_values(self, values: dict, stamps: Optional[dict] = None,
                        force: bool = False) -> None:
        """Publish values read off the bus; ``stamps``: when each was read (ms since the
        epoch), which Sparkplug B reports as the metric's timestamp; ``force``: Sparkplug B
        sends them in a DDATA even if they did not change (after a DCMD)."""
        if self._sparkplug is not None:
            self._sparkplug.update(values, stamps, force=values.keys() if force else ())
        elif self._mqtt is not None:
            fmt = self.mapping.mqtt.value_format
            for name, v in values.items():
                self._bad.discard(name)
                self._mqtt.publish_value(name, encode_value(
                    v, fmt, (stamps or {}).get(name) or _now_ms()))

    def _publish_bad(self, names) -> None:
        """Plain MQTT, JSON values: points whose read failed, or whose unit stopped
        answering, are published once as quality "bad" (value null), until they read
        again (text values: nothing is published for them)."""
        if (self._sparkplug is not None or self._mqtt is None
                or self.mapping.mqtt.value_format != "json"):
            return
        now = _now_ms()
        for name in names:
            if name not in self._bad:
                self._bad.add(name)
                self._mqtt.publish_value(name, encode_value(None, "json", now, good=False))

    async def _poll_loop(self) -> None:
        """Edge mode: read the configured points off the RTU bus on an interval, unit by
        unit, and publish the decoded values (to <base_topic>/<point name>, or as Sparkplug
        B); see _poll_unit."""
        poll = self.mapping.modbus_poll
        _REQUESTER.set((None, None))  # (the poll is ser2netweb's own)
        while not self._stop.is_set():
            lost = []  # units that went offline in this cycle because the port is gone
            failed = ""  # the cycle's publishing failure (logged once, not every interval)
            for u in list(self._units.values()):
                if self._stop.is_set():
                    break
                try:
                    if await self._poll_unit(u) == "port down":
                        lost.append(u.unit)
                except Exception as e:  # nor a value the publisher can't take
                    failed = failed or f"poll: publishing failed: {e!r}"
                self._report_units()
            if failed and failed != self._publish_error:
                self._log(failed)
            self._publish_error = failed
            if lost:
                self._log(f"{_units_text(lost)}: offline, the serial port has been down for "
                          f"{UNIT_OFFLINE_AFTER} polls")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=poll.interval_s)
                break
            except asyncio.TimeoutError:
                pass

    async def _poll_unit(self, u: _Unit) -> Optional[str]:
        """Read one unit's points and publish the values. A unit that gave no reply to any of
        them in UNIT_OFFLINE_AFTER cycles in a row, or whose port stayed down that long, goes
        offline: a Sparkplug B node sends its DDEATH and drops its values, and from then on
        each cycle reads one of its points (each in turn), so a dead unit holds the bus for
        one response timeout per cycle, not one per point. When it answers, its other points
        are read too and it is online again (Sparkplug B: a DBIRTH with those values). A slave
        exception is an answer: the unit is there. Only changes of state are logged; a point
        that keeps failing on a unit that answers is logged when it starts failing (at most
        once a minute) and when it reads again. Returns the cause if the unit went offline
        in this cycle."""
        if self._link.down:  # nothing to read (the link logs the outage)
            return self._unit_missed(u, "port down")
        # what is read here is published once all of the unit's points are read; a write in
        # between drops the value of its point that was read before it (write_point)
        reads = self._cycle = _Reads()
        try:
            if u.state == "offline":
                probe = u.points[u.probe % len(u.points)]
                u.probe += 1
                await self._read_points([probe], reads)
                if reads.answered:
                    await self._read_unit(u, reads, done=probe)
            else:
                await self._read_unit(u, reads)
        finally:
            self._cycle = None
        if self._closing:  # (what was not read because of the stop says nothing about it)
            return None
        u.errors += len(reads.failed)
        self._remember(reads.values, reads.stamps, reads.failed)
        self._forget([p.name for p, _e in reads.failed])
        if not reads.answered:
            return self._unit_missed(u, "port down" if self._link.down else "no reply")
        back = u.state == "offline"
        u.misses, u.miss_cause = 0, ""
        if u.state != "online":
            if back:
                self._log(f"unit {u.unit} answers again (offline for "
                          f"{fmt_duration(time.monotonic() - u.since_mono)})")
            u.state, u.cause, u.since = "online", "", time.time()
            u.since_mono = time.monotonic()
            self._unit_state_changed(u)
        for p, e in reads.failed:
            if p.name not in self._failing:
                self._failing[p.name] = self._note(f"poll {p.name}", p.unit,
                                                   f"poll '{p.name}' (unit {p.unit}): {e}")
        for name in reads.values:
            if self._failing.pop(name, False):
                self._log(f"poll '{name}' reads again")
        self._publish_bad([p.name for p, _e in reads.failed])
        if back and self._sparkplug is not None:
            self._sparkplug.device_online(u.unit, reads.values, reads.stamps)
        elif reads.values:
            self._publish_values(reads.values, reads.stamps)
        return None

    async def _read_unit(self, u: _Unit, reads: _Reads, done=None) -> None:
        """Read ``u``'s points (but ``done``, read already): one request per point, or with
        block reads one per block of neighbouring points (a block holding ``done`` is read
        all the same)."""
        if u.blocks is None:
            await self._read_points([p for p in u.points if p is not done], reads)
            return
        for b in u.blocks:
            if self._stop.is_set():
                break
            if b.single or len(b.points) == 1:
                await self._read_points([p for p in b.points if p is not done], reads)
            else:
                await self._read_block(u, b, reads)

    async def _read_block(self, u: _Unit, b: _Block, reads: _Reads) -> None:
        """One request for the points of block ``b``. No reply is no reply for each of them
        (the unit's health counts it as for single reads); an exception 02 or 03 (an address
        or a quantity the slave does not take) makes the block single from now on, and its
        points are read one at a time right away; another exception fails them all."""
        bits = b.fn in (modbus.READ_COILS, modbus.READ_DISCRETE_INPUTS)
        pdu = (modbus.read_bits_pdu(b.fn, b.start, b.count) if bits
               else modbus.read_pdu(b.fn, b.start, b.count))
        rpdu = await self._transaction(u.unit, pdu)
        try:
            self._check_answered(rpdu, b.points[0])
            data = modbus.response_data(rpdu, b.fn)
            states = modbus.decode_bits(data, b.count) if bits else []
        except NoReply as e:
            reads.failed += [(p, e) for p in b.points]
            return
        except ValueError as e:  # an answer, but not the data asked for
            reads.answered = True
            code = rpdu[1] if len(rpdu) == 2 and rpdu[0] & 0x80 else None
            if code not in (modbus.ILLEGAL_DATA_ADDRESS, modbus.ILLEGAL_DATA_VALUE):
                reads.failed += [(p, e) for p in b.points]
                return
            b.single = True
            what = "coils or inputs" if bits else "registers"
            self._log(f"unit {u.unit}: block read of {b.count} {what} from {b.start} (FC{b.fn}) "
                      f"refused ({e}); its {len(b.points)} points are read one at a time "
                      "from now on")
            await self._read_points(b.points, reads)
            return
        stamp = _now_ms()
        reads.answered = True
        for p in b.points:
            try:
                reads.values[p.name] = (states[p.address - b.start] if bits
                                        else decode_point(p, data, p.address - b.start))
                reads.stamps[p.name] = stamp
            except Exception as e:  # (one bad point must not stop the others)
                reads.failed.append((p, e))

    async def _read_points(self, points, reads: _Reads) -> None:
        for p in points:
            if self._stop.is_set():
                break
            try:
                reads.values[p.name] = await self._read_point(p)
                reads.stamps[p.name] = _now_ms()
                reads.answered = True
            except NoReply as e:
                reads.failed.append((p, e))
            except Exception as e:  # an answer, but not a value; one bad point must not stop the loop
                reads.failed.append((p, e))
                reads.answered = True

    def _remember(self, values: dict, stamps: dict, failed=()) -> None:
        """The points' last reads, for the status: the values read (and when), and why the
        failed ones failed (their last value stays)."""
        for name, v in values.items():
            if (last := self._last.get(name)) is not None:
                last.update(value=_json_value(v), ts=stamps.get(name), error="")
        for p, e in failed:
            if (last := self._last.get(p.name)) is not None:
                last["error"] = str(e) or type(e).__name__

    def _report_units(self) -> None:
        polled = self._units if self._mqtt is not None else {}
        rows = [u.as_dict() for u in polled.values()]
        if self._holdoff:
            for row in rows:
                row.update(self._held_dict(self._silences.get(row["unit"])))
            # ... and the units only masters ask, once they have answered (a scan over all
            # ids lists none that is not there)
            rows += [{"unit": unit, "state": "held-off" if s.until else "online",
                      "cause": "no reply" if s.until else "", "since": int(s.since),
                      "errors": 0, "polled": False, **self._held_dict(s)}
                     for unit, s in sorted(self._silences.items())
                     if s.answered and unit not in polled]
        self.status.units = rows
        if polled:
            self.status.points = list(self._last.values())

    @staticmethod
    def _held_dict(s: Optional[_Silence]) -> dict:
        return {"held_until": int(s.until_wall) if s is not None and s.until else None,
                "held_requests": s.held if s is not None else 0}

    async def read_now(self, points, session: Any = None,
                       wanted: Optional[Callable[[], bool]] = None
                       ) -> list[tuple[Any, Any, str]]:
        """The mapping form's test read: ``points`` (as typed in the form, maybe not saved)
        read once now, each with a request of its own that takes its turn on the bus with
        the poll, the writes and the masters; nothing is published. At most READ_NOW_MAX
        points, for at most READ_NOW_S. Returns (point, value, error) for each, the error
        a ReadError ("": it was read). ``session``: the traffic history session
        (capture.Session) the requests are recorded for. ``wanted`` is asked right before each
        request goes out: once it says no, neither this one does nor any after it."""
        _REQUESTER.set((session, None))  # (the caller's task: its request handler)
        out: list[tuple[Any, Any, str]] = []
        end = time.monotonic() + READ_NOW_S
        ended = False
        for p in points[:READ_NOW_MAX]:
            if ended:
                out.append((p, None, ReadError("not read: it was not wanted any more")))
            elif p.unit == modbus.BROADCAST or not _polled(p):
                out.append((p, None, ReadError("not read: unit 0 (broadcast) or write-only",
                                               "unread")))
            elif time.monotonic() > end:
                out.append((p, None, ReadError(
                    f"not read: the test read stops after {READ_NOW_S:g} s", "stopped",
                    seconds=f"{READ_NOW_S:g}")))
            else:
                try:
                    out.append((p, await self._read_point(p, wanted), ""))
                except _Withdrawn:
                    ended = True
                    out.append((p, None, ReadError("not read: it was not wanted any more")))
                except Exception as e:  # (shown next to the point)
                    out.append((p, None, ReadError.of(e)))
        return out

    def _unit_state_changed(self, u: _Unit) -> None:
        if self._sparkplug is None and self._units_published():
            self._publish_unit_state(u)

    def _units_published(self) -> bool:
        """Plain MQTT: whether the units' states are published (Home Assistant's discovery
        needs them)."""
        return self.mapping.mqtt.unit_status or (self.ha is not None and self.ha.on)

    def _publish_unit_state(self, u: _Unit) -> None:
        """Plain MQTT (_units_published): <base_topic>/unit<N>/status, retained."""
        if self._mqtt is not None and u.state != "unknown":
            base = self.mapping.mqtt.base_topic.rstrip("/")
            self._mqtt.publish_raw(f"{base}/unit{u.unit}/status", u.state.encode(), retain=True)

    def _broker_connected(self) -> None:
        """Plain MQTT, after each (re)connect: what was published at QoS 0 while the broker
        was away did not reach it (at QoS 1 / 2 the publisher keeps it)."""
        if self.ha is not None:
            self.ha.connected()
        if self._units_published():
            self._publish_unit_states()
        if not self.mapping.mqtt.qos:
            bad, self._bad = self._bad, set()
            self._publish_bad(sorted(bad))

    def _publish_unit_states(self) -> None:
        """After each (re)connect: the units' states again (a change while the broker was
        away was not delivered)."""
        for u in self._units.values():
            self._publish_unit_state(u)

    def _unit_missed(self, u: _Unit, cause: str) -> Optional[str]:
        """A poll cycle in which ``u`` gave no reply, because of ``cause``; it goes offline
        after UNIT_OFFLINE_AFTER such cycles in a row. A unit that already stopped answering
        stays offline for that reason while the port is down."""
        if cause != u.miss_cause:
            u.misses, u.miss_cause = 0, cause
        u.misses += 1
        if u.misses < UNIT_OFFLINE_AFTER or (u.state == "offline"
                                              and (u.cause == cause or cause == "port down")):
            return None
        went = u.state != "offline"
        u.state, u.cause = "offline", cause
        if went:
            u.since, u.since_mono = time.time(), time.monotonic()
            if self._sparkplug is not None:
                self._sparkplug.device_offline(u.unit)
            self._publish_bad([p.name for p in u.points])
            self._unit_state_changed(u)
        if cause == "no reply":
            n = len(u.points)
            self._log(f"unit {u.unit}: offline, no reply to "
                      f"{'its point' if n == 1 else f'any of its {n} points'} in "
                      f"{UNIT_OFFLINE_AFTER} polls in a row; polling one point per cycle until "
                      "it answers")
        return cause if went else None

    def _forget(self, names: list) -> None:
        """Points whose read failed: their last value is not reported as current again."""
        if names and self._sparkplug is not None:
            self._sparkplug.forget(names)

    # ---------------- writes from MQTT (plain <topic>/<point>/set, Sparkplug DCMD) ----
    async def write_now(self, point: ModbusPoint, value: Any, *, session: Any = None,
                        source: str = "", wanted: Optional[Callable[[], bool]] = None) -> Any:
        """One write of a caller that waits for it (web/mcp_act.py), in its turn on the bus like
        read_now's; `session`: as there. `wanted` is asked right before the request goes out.
        Returns the value read back (write_point). Raises NotWritten when nothing went out;
        after any other error the device may have it."""
        _REQUESTER.set((session, {"point": point.name}))  # (the caller's task)
        job = _Write(point, value, source=source, wanted=wanted)
        try:
            return await self.write_point(point, value, job)
        except _Withdrawn:
            raise NotWritten("it was not wanted any more when its turn on the bus came") from None
        except ValueError as e:
            if job.stage == "queued":
                raise NotWritten(str(e)) from e
            raise

    async def write_point(self, point, value, job: Optional[_Write] = None,
                          source: str = "") -> Any:
        """Write one value to one writable point, and nothing beyond it: a coil takes a
        bool (FC5), a holding register a number, encoded as the point's own type (FC6 for
        a 16-bit type, FC16 for the two registers of a 32-bit one). Check the slave's
        reply, then read the point back and publish it; returns that value (None if it was
        not read back). A point on unit 0 is a broadcast, carried out by every slave and
        answered by none, so it is not read back, nor is a write-only point ("poll":
        false). A read-only mapping writes nothing, nor does a value outside the point's
        min / max / allowed (checked here, at write time, for every command path). The
        mapping's log names the write and where it came from (`source`, else the job's)."""
        if self.mapping.network.read_only:
            raise ValueError("mapping is read-only")
        if not point.writable:
            raise ValueError(f"point {point.name!r} is not writable")
        pulse: Optional[int] = None  # a coil switched on for this many ms (pulse_ms)
        if point.fn == modbus.READ_COILS:
            # only a bool: never a list (several coils), a number (a Sparkplug Int 2) or
            # text (a Sparkplug String "false")
            if not isinstance(value, bool):
                raise ValueError(f"{point.name!r} is a coil: it takes true or false, "
                                 f"not {shown(value)}")
            check_limits(point, value)
            pdu = modbus.write_single_coil_pdu(point.address, value)
            raw = ""
            pulse = _pulse_ms(point) if value else None
        else:
            if point.dtype not in modbus.DTYPES:  # (a stored point the edits refuse)
                what = "a bit of a register" if point.dtype == "bool" else shown(point.dtype)
                raise ValueError(f"{point.name!r} is {what}: MQTT can't write it")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{point.name!r} takes a number, not {shown(value)}")
            check_limits(point, value)
            regs = modbus.encode_value(value, point.dtype, point_scale(point) or 1.0,
                                       point_order(point))
            pdu = (modbus.write_single_register_pdu(point.address, regs[0]) if len(regs) == 1
                   else modbus.write_multiple_registers_pdu(point.address, regs))
            raw = _raw_text(value, regs, point)
        job = job or _Write(point, value)  # (its stage: whether the request went out)
        rpdu = b""
        try:
            rpdu = await self._transaction(point.unit, pdu, job)
            self._check_answered(rpdu, point)  # (NoReply: the unit did not answer)
            modbus.check_write_response(rpdu, pdu)
        except BaseException:  # (a stop that cancels the write too)
            # a pulse whose "on" went out and was not refused by the slave may have been
            # carried out (the reply was lost, not waited for, or an exception came that may
            # answer an earlier request): the "off" follows
            if pulse is not None and job.stage == "sent" and (
                    job.doubtful or not _slave_exception(rpdu)):
                self._start_pulse(point, pulse, unsure=True)
            raise
        job.stage = "written"
        if point.fn == modbus.READ_COILS and not value:
            self._drop_pulse(point.name)  # switched off already: no "off" to follow
        if pulse is not None:
            self._start_pulse(point, pulse)
        if self._cycle is not None:  # a poll that read the point before the write is under way
            self._cycle.drop(point.name)
        source = source or job.source
        via = f", from {source}" if source else ""
        if pulse is not None:
            via += f"; a pulse: off again in {pulse} ms"
        if point.unit == modbus.BROADCAST:
            self._log(f"wrote '{point.name}' = {value!r} (broadcast to unit 0, FC{pdu[0]}{raw}"
                      f"{via}; not read back)")
            return None
        if not _polled(point):
            self._log(f"wrote '{point.name}' = {value!r} (unit {point.unit}, FC{pdu[0]}{raw}"
                      f"{via}; write-only, not read back)")
            return None
        self._log(f"wrote '{point.name}' = {value!r} (unit {point.unit}, FC{pdu[0]}{raw}{via})")
        if self._closing:  # the mapping is stopping: no read-back
            return None
        return await self._read_back(point)

    # ---------------- pulses (a coil with pulse_ms) ----------------
    def _start_pulse(self, point, ms: int, unsure: bool = False) -> None:
        """The coil was switched on (``unsure``: its request went out, the reply did not
        come): switch it off in ``ms`` milliseconds. A pulse already under way for it
        starts over."""
        self._drop_pulse(point.name)
        if unsure:
            self._log(f"pulse '{point.name}': the write of true was sent but not confirmed; "
                      f"false is written in {ms} ms all the same")
        job = _Write(point, False)  # (registered at once: a stop that follows must see it)
        task = asyncio.create_task(self._pulse_off(point, ms, job),
                                   name=f"modbus-pulse:{self.mapping.name}:{point.name}")
        self._pulses[point.name] = task
        self._pulse_tasks[task] = job
        task.add_done_callback(functools.partial(self._pulse_done, point.name))

    def _pulse_done(self, name: str, task: asyncio.Task) -> None:
        self._pulse_tasks.pop(task, None)
        if self._pulses.get(name) is task:
            del self._pulses[name]

    def _drop_pulse(self, name: str) -> None:
        """The pulse under way for a coil is over before its time (the coil was written
        again): its "off" is not written, unless its request is on the line right now (a
        request is never abandoned half-way: its reply would be taken for the next one's;
        it is not tried again then). One that waits for the bus behind the new write is
        dropped, so it can't switch the coil off right after it was switched on again."""
        old = self._pulses.pop(name, None)
        job = self._pulse_tasks.get(old) if old is not None else None
        if old is not None and (job is None or job.stage != "sent"):
            old.cancel()

    async def _pulse_off(self, point, ms: int, job: _Write) -> None:
        """Wait out the pulse (not holding the bus: polls, masters and other writes go on),
        then write false with a request of its own; a failed one is tried again (see
        PULSE_OFF_TRIES). A stop cuts the waits short and writes at once (_end_pulses)."""
        task = asyncio.current_task()
        _REQUESTER.set((None, {"point": point.name, "by": "pulse"}))  # (ser2netweb's own)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._pulse_now.wait(), timeout=ms / 1000)
        pdu = modbus.write_single_coil_pdu(point.address, False)
        where = "broadcast to unit 0" if point.unit == modbus.BROADCAST else f"unit {point.unit}"
        failed = at_stop = 0  # tries that failed, and those of them since the stop began
        while True:
            stopping = self._pulse_now.is_set()
            rpdu = await self._transaction(point.unit, pdu, job)
            job.stage = "queued"  # (its request is not on the line any more)
            try:
                self._check_answered(rpdu, point)
                modbus.check_write_response(rpdu, pdu)
                break
            except ValueError as e:
                err = str(e) or type(e).__name__
            if self._pulses.get(point.name) is not task:  # the coil was written meanwhile
                return
            failed += 1
            at_stop += stopping
            if at_stop >= PULSE_OFF_TRIES:
                self._log(f"error: pulse '{point.name}': the mapping stopped before false "
                          f"could be written ({where}, {failed} tries: {err}); the coil may "
                          "still be ON")
                return
            if failed == PULSE_OFF_TRIES and not stopping:
                self._log(f"error: pulse '{point.name}': false could not be written ({where}, "
                          f"{failed} tries: {err}); the coil may still be ON. Tried again "
                          f"every {PULSE_RETRY_LATER_S:g} s")
            if stopping:
                await asyncio.sleep(PULSE_RETRY_S)
            else:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._pulse_now.wait(), timeout=(
                        PULSE_RETRY_S if failed < PULSE_OFF_TRIES else PULSE_RETRY_LATER_S))
        why = "the mapping is stopping" if stopping else f"pulse of {ms} ms over"
        tries = f", after {failed} failed tries" if failed else ""
        self._log(f"wrote '{point.name}' = False ({where}, FC{pdu[0]}; {why}{tries})")
        if self._cycle is not None:
            self._cycle.drop(point.name)
        if point.unit == modbus.BROADCAST or not _polled(point):
            return
        try:
            if not self._closing:
                await self._read_back(point)
            else:  # stopping (no read-back): what was written, so that a retained
                stamps = {point.name: _now_ms()}  # "on" is not the broker's last word
                self._remember({point.name: False}, stamps)
                self._publish_values({point.name: False}, stamps, force=True)
        except Exception as e:  # (nobody awaits this task: say it here)
            self._log(f"pulse '{point.name}': publishing the value failed: {e!r}")

    async def _end_pulses(self) -> None:
        """stop(): the coils that are on for a pulse are switched off now, each with a
        request of its own (the port is still open); what is not done within
        PULSE_STOP_WAIT_S is given up, and the log names the coils that may still be on."""
        self._pulse_now.set()
        tasks = {t: job.point.name for t, job in self._pulse_tasks.items()}
        if not tasks:
            return
        _done, late = await asyncio.wait(tasks, timeout=PULSE_STOP_WAIT_S)
        for t in late:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        stuck = sorted({tasks[t] for t in late})
        if stuck:
            self._log(f"error: the mapping stopped before false was written to {_names(stuck)} "
                      f"(a pulse; no answer within {PULSE_STOP_WAIT_S:g} s): the coil(s) may "
                      "still be ON")
        self._pulses.clear()
        self._pulse_tasks.clear()

    # ---------------- safe values (safe_value / safe_after_s) ----------------
    def _watching(self) -> str:
        """Whose absence the safe values go by."""
        host = self._sparkplug.primary_host if self._sparkplug is not None else ""
        return f"primary host {host!r}" if host else "broker"

    def _supervision(self, up: bool) -> None:
        """MqttPublisher / SparkplugNode, on the event loop: whoever commands the points
        (the broker connection; the Sparkplug primary host) is there / is gone. An outage
        goes on from its first loss until the link has stayed up for SAFE_STEADY_S (at most
        the longest safe_after_s): a session shorter than that doesn't end it, so a point
        with a short one does not keep the others from ever being written."""
        if self._closing or up == self._supervised:
            return
        self._supervised = up
        if not self._safe_points:
            return
        if self._safe_steady is not None:
            self._safe_steady.cancel()
            self._safe_steady = None
        if not up:
            self._safe_away.set()
            if self._safe_task is None:
                self._watch_safe()
            else:  # (the outage goes on: that session was too short)
                self._safe_once_more()
            return
        self._safe_away.clear()  # (no safe value is written while it is there)
        if self._safe_task is None:
            self._safe_status("ok", None)
            return
        steady = min(SAFE_STEADY_S, max(after for _p, _value, after in self._safe_points))
        self._safe_steady = asyncio.get_running_loop().call_later(steady, self._safe_back)

    def _safe_back(self) -> None:
        """Whoever commands the points has been back for long enough: the outage is over."""
        self._safe_steady = None
        if self._closing or not self._supervised:
            return
        if self._safe_task is not None:
            self._safe_task.cancel()
            self._safe_task = None
        self._safe_due, self._safe_again = {}, set()
        written = [p["name"] for p in self.status.safe.get("points", ()) if p.get("written")]
        if written:
            self._log(f"safe values: the {self._watching()} is back; {_names(written)} "
                      "keep(s) the safe value until a command changes it")
        self._safe_status("ok", None)

    def _safe_status(self, state: str, since: Optional[float]) -> None:
        self.status.safe = {
            "state": state, "since": int(since) if since else None,
            "watching": "primary host" if self._watching() != "broker" else "broker",
            "points": [{"name": p.name, "value": value, "after_s": after,
                        "written": None, "error": ""} for p, value, after in self._safe_points]}

    def _watch_safe(self) -> None:
        """Whoever commands the points is not there (from now): start their safe_after_s."""
        if not self._safe_points or self._closing:
            return
        if self._safe_task is not None:
            self._safe_task.cancel()
        self._safe_away.set()
        self._safe_status("waiting", time.time())
        now = asyncio.get_running_loop().time()
        self._safe_due = {p.name: now + after for p, _value, after in self._safe_points}
        self._safe_again = set()
        self._safe_task = asyncio.create_task(
            self._safe_watch(), name=f"modbus-safe:{self.mapping.name}")

    def _safe_commanded(self, name: str) -> None:
        """A command wrote the point `name` in an outage that is not over (its broker was
        back for a moment) after its safe value was written: it gets that once more,
        safe_after_s after whoever commands it is gone again."""
        rows = {row["name"]: row for row in self.status.safe.get("points", ())}
        if self._safe_task is None or name not in rows or name in self._safe_due:
            return
        rows[name]["written"] = None
        self.status.safe["state"] = "waiting"
        self._safe_again.add(name)
        if self._safe_away.is_set():   # (gone already, the command waited for the bus)
            self._safe_once_more()

    def _safe_once_more(self) -> None:
        """The points of _safe_again are due once more, from now."""
        if not self._safe_again or self._closing:
            return
        now = asyncio.get_running_loop().time()
        self._safe_due.update({p.name: now + after for p, _value, after in self._safe_points
                               if p.name in self._safe_again})
        self._safe_again.clear()
        if self._safe_task is not None:   # (it may have ended, or wait for a later point)
            self._safe_task.cancel()
        self._safe_task = asyncio.create_task(
            self._safe_watch(), name=f"modbus-safe:{self.mapping.name}")

    async def _safe_watch(self) -> None:
        """Write each point's safe value once its time (_safe_due) has come (in that order;
        through the write queue, so within the point's limits and in turn with the other
        writes), and try a failed one again every SAFE_RETRY_S. A point whose time comes
        while whoever commands it is back for a moment (not yet for SAFE_STEADY_S) is
        written when it is gone again. Cancelled once it is back for good, and when the
        mapping stops."""
        loop = asyncio.get_running_loop()
        due, watching = self._safe_due, self._watching()
        rows = {row["name"]: row for row in self.status.safe["points"]}
        points = {p.name: (p, value, after) for p, value, after in self._safe_points}
        while due:
            name = min(due, key=lambda n: due[n])
            if (wait := due[name] - loop.time()) > 0:
                await asyncio.sleep(wait)
            await self._safe_away.wait()
            p, value, after = points[name]
            task = asyncio.current_task()

            def wanted(task=task) -> bool:  # (its turn on the bus may come much later)
                return self._safe_away.is_set() and self._safe_task is task
            outcome: asyncio.Future = loop.create_future()

            def done(err, _value=None, outcome=outcome) -> None:
                if not outcome.done():
                    outcome.set_result(err)
            self._write_soon(p, value, done,
                             source=f"its safe value: no {watching} for {after:g} s",
                             wanted=wanted)
            err = await outcome
            if err == _NOT_WANTED:  # still due: written if it goes away again
                continue
            if err is None:
                del due[name]
                rows[name].update(written=int(time.time()), error="")
            else:
                rows[name]["error"] = err
                self._note(f"safe {name}", p.unit, f"safe value of '{name}' not written "
                           f"({err}); trying again every {SAFE_RETRY_S:g} s")
                due[name] = loop.time() + SAFE_RETRY_S
        if not self._safe_again:
            self.status.safe["state"] = "applied"

    async def _read_back(self, point) -> Any:
        """After a write: the point's value, read and published (Sparkplug B: in a DDATA
        even if it did not change, so the host learns how the DCMD went); None if it can't
        be read."""
        try:
            value = await self._read_point(point)
        except Exception:
            return None
        stamps = {point.name: _now_ms()}
        self._remember({point.name: value}, stamps)
        self._publish_values({point.name: value}, stamps, force=True)
        return value

    def _write_soon(self, point, value, done=None, refused: Optional[str] = None,
                    source: str = "", wanted: Optional[Callable[[], bool]] = None) -> None:
        """Queue a write from MQTT (called on the loop): the writes are made one at a time,
        in the order they came (see WRITE_QUEUE_MAX). ``done`` gets (None or the error,
        the value read back or None) once it is over; a write ``refused`` when it came (the
        error) is answered in its turn as well, so the answers keep the commands' order."""
        w = _Write(point, value, done, refused, source=source,
                   origin=("mqtt" if source.startswith("MQTT") else
                           "sparkplug" if source.startswith("Sparkplug") else
                           "safe-value" if source.startswith("its safe value") else ""),
                   wanted=wanted)
        if self._closing:
            self._note("write stopping", point.unit, f"write to '{point.name}' refused: the "
                       "mapping is stopping")
            self._write_refused(w, "mapping stopped")
            self._finish(w, "mapping stopped")
            return
        if len(self._writes) >= WRITE_QUEUE_MAX:
            self._refuse_soon("busy", w)
            self._write_refused(w, "busy")
            self._finish(w, "busy")
            return
        if refused is not None:
            self._write_refused(w, refused)
        self._writes.append(w)
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._run_writes(),
                                               name=f"modbus-write:{self.mapping.name}")

    def _refuse_soon(self, why: str, w: _Write) -> None:
        """A write that is not made because the bus is too slow (``why``: busy, expired):
        logged; those of one DCMD, which come together, are logged and reported as one."""
        if self._sparkplug is None:
            self._refused_soon[why] = [w]
            self._refused_now()
            return
        if not self._refused_soon:
            asyncio.get_running_loop().call_soon(self._refused_now)
        self._refused_soon.setdefault(why, []).append(w)

    def _refused_now(self) -> None:
        refused, self._refused_soon = self._refused_soon, {}
        for why, writes in refused.items():
            first = writes[0]
            names = list(dict.fromkeys(w.point.name for w in writes))
            listed = _names(names[:100]) + (f" and {len(names) - 100} more"
                                            if len(names) > 100 else "")
            if why == "busy":
                text = (f"write to {listed} refused: {WRITE_QUEUE_MAX} writes are waiting for "
                        "the bus already (busy)")
            else:
                waited = time.monotonic() - first.queued
                what = f"{listed} = {shown(first.value)}" if len(writes) == 1 else listed
                text = f"write {what} not made: it waited {waited:.1f} s for the bus (expired)"
            self._note(f"write {why}", first.point.unit, text)
            if self._sparkplug is not None:  # (it has no answers: the host sees the value)
                self._sparkplug.report([w.point.name for w in writes
                                        if w.origin != "safe-value" and _polled(w.point)
                                        and w.point.unit != modbus.BROADCAST])

    async def _run_writes(self) -> None:
        """The mapping's writer: the queued writes, one at a time, in the order they came
        (until the mapping stops: _end_writes answers the rest)."""
        while self._writes and not self._closing:
            w = self._writes.popleft()
            try:
                err, value = await self._run_write(w)
            except asyncio.CancelledError:  # stop() did not wait any longer for it
                if w.stage == "written":    # (only its read-back was cut short)
                    self._finish(w, None)
                    raise
                outcome = "sent, outcome unknown" if w.stage == "sent" else "not sent"
                self._log(f"write '{w.point.name}' = {shown(w.value)} cancelled (mapping "
                          f"stopped): {outcome}")
                self._finish(w, f"cancelled: mapping stopped ({outcome})")
                raise
            self._finish(w, err, value)

    async def _end_writes(self) -> None:
        """stop(): the write on the bus may finish (for as long as its reply can take, at
        most WRITE_STOP_WAIT_S), else it is cancelled, and its answer says whether its
        request had gone out; then the writes still waiting are answered "cancelled:
        mapping stopped" (none of them was sent). In that order, so the answers keep the
        order of the commands."""
        task, self._writer = self._writer, None
        if task is not None and not task.done():
            await asyncio.wait({task}, timeout=min(self._resp_timeout + GUARD_S,
                                                   WRITE_STOP_WAIT_S))
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        waiting, self._writes = list(self._writes), deque()
        for w in waiting:
            self._finish(w, w.refused or "cancelled: mapping stopped")
        dropped = [w.point.name for w in waiting if w.refused is None]
        if dropped:
            more = f" and {len(dropped) - 5} more" if len(dropped) > 5 else ""
            self._log(f"{len(dropped)} MQTT write(s) cancelled before they were sent, the "
                      f"mapping stopped: {_names(dropped[:5])}{more}")

    def _write_session(self, origin: str) -> Optional[Session]:
        """The traffic history session of the writes from MQTT or Sparkplug B (`origin`),
        made with the first one; None for ser2netweb's own (a safe value)."""
        if origin not in ("mqtt", "sparkplug"):
            return None
        session = self._sessions.get(origin)
        if session is None:
            mq = self.mapping.mqtt
            session = self._sessions[origin] = Session(
                self.history, origin, host_port(mq.host, mq.port),
                may_write=not self.mapping.network.read_only,
                **({"topic": mq.base_topic} if origin == "mqtt" else
                   {"group": mq.sparkplug_group_id}))
        return session

    def _write_refused(self, w: _Write, why: str) -> None:
        """A write from MQTT / Sparkplug B that was refused (read-only, invalid, too large,
        busy, the mapping stopping): a LINE_EVENT in its session's name (rate-limited)."""
        session = self._write_session(w.origin)
        if session is None:
            return
        details = self._refusals((w.origin, why.split(":")[0][:40]))
        if details is not None:
            self.history.event("write-refused", sid=session.sid, why=why, point=w.point.name,
                               **details)

    async def _run_write(self, w: _Write) -> tuple[Optional[str], Any]:
        session = self._write_session(w.origin)
        meta: dict[str, Any] = {"point": w.point.name}
        if w.origin == "safe-value":
            meta["by"] = "safe-value"
        _REQUESTER.set((session, meta))  # (the writer task's own: its read-back too)
        if w.refused is not None:
            await self._report(w.point)
            return w.refused, None
        waited = time.monotonic() - w.queued
        if waited > WRITE_EXPIRE_S:
            self._refuse_soon("expired", w)
            return f"expired: waited {waited:.1f} s for the bus", None
        try:
            value = await self.write_point(w.point, w.value, w, source=w.source)
            if w.origin in self._sessions:
                self._write_counts[w.origin] = self._write_counts.get(w.origin, 0) + 1
                self._safe_commanded(w.point.name)
            return None, value
        except _Withdrawn:
            return _NOT_WANTED, None
        except Exception as e:
            err = str(e) or type(e).__name__
            failed = f"write '{w.point.name}' = {shown(w.value)} failed: {err}"
            if w.stage == "queued":  # it never reached the bus: nothing slows these down
                self._note(f"write failed {w.point.name}", w.point.unit, failed)
            else:
                self._log(failed)
            if not isinstance(e, NoReply):
                await self._report(w.point)
            return err, None

    async def _report(self, point) -> None:
        """Sparkplug B, a DCMD that wrote nothing (refused, or the slave's exception): the
        point's current value in a DDATA all the same, as after a write, so the host sees
        it was not taken. Not for a unit that did not answer (it goes offline: DDEATH)."""
        if (self._sparkplug is not None and not self._closing
                and point.unit != modbus.BROADCAST and _polled(point)):
            await self._read_back(point)

    def _finish(self, w: _Write, err: Optional[str], value: Any = None) -> None:
        if w.done is not None:
            try:
                w.done(err, value)
            except Exception as e:  # (an answer that can't be sent must not stop the writer)
                self._log(f"write '{w.point.name}': the answer was not sent: {e}")

    def _on_set_message(self, topic: str, payload: bytes) -> None:
        """Plain MQTT: a value for one writable point on its <base_topic>/<point>/set; the
        outcome goes to .../set/result (ok, or error: …), at QoS 1 or the mapping's QoS. A
        JSON request {"value": …, "id": …} gets a JSON answer {"id": …, "ok": true,
        "value": <read back>} / {"id": …, "ok": false, "error": "…"} (see
        parse_write_request)."""
        point = self._set_points.get(topic)
        if point is None or self._mqtt is None:
            return
        mqtt, result = self._mqtt, topic + "/result"
        # at QoS 1 at least, as the /set subscription: paho keeps it over a reconnect
        qos = max(self.mapping.mqtt.qos if isinstance(self.mapping.mqtt.qos, int) else 0, 1)
        request: Optional[dict] = {} if payload[:64].lstrip()[:1] == b"{" else None

        def answer(err: Optional[str], value: Any = None) -> None:
            if request is None:  # plain text: ok, or error: …
                out = b"ok" if err is None else f"error: {err}".encode()
            else:  # a JSON request: its id (if it had one), and the value read back
                reply = dict(request, ok=err is None)
                if err is None:
                    reply["value"] = _json_value(value)
                else:
                    reply["error"] = err
                out = json.dumps(reply, separators=(",", ":")).encode()
            mqtt.publish_raw(result, out, qos=qos)
        if len(payload) > SET_MAX_BYTES:
            too_large = f"too large: {len(payload)} bytes (at most {SET_MAX_BYTES})"
            self._note("write too large", point.unit, f"write '{point.name}' from MQTT "
                       f"refused: {too_large}")
            self._write_soon(point, None, answer, refused=too_large, source=f"MQTT {topic}")
            return
        try:
            if request is None:
                value = parse_write_payload(payload, point)
            else:
                value = parse_write_request(payload, point, request)
        except ValueError as e:
            self._write_soon(point, None, answer, refused=str(e), source=f"MQTT {topic}")
            return
        if self.mapping.network.read_only:
            self._note("write read-only", point.unit,
                       f"write '{point.name}' from MQTT refused: the mapping is read-only")
            self._write_soon(point, None, answer, refused="mapping is read-only",
                             source=f"MQTT {topic}")
            return
        self._write_soon(point, value, answer, source=f"MQTT {topic}")

    # ---------------- reading the RTU line ----------------
    async def _settle(self, reader, quiet: Optional[float] = None) -> None:
        """Before a request goes out: drop what the line holds, bytes no request is waiting
        for. After a request that got no reply in time (or bytes after its reply), first
        make sure the line has been quiet for the guard time since then (``quiet``: for that
        long instead), so that a reply that comes late is dropped here and not taken for
        this request's (a read's reply carries no address), and say which slave answered
        late. A line that never goes quiet holds the request back by a bounded time."""
        loop = asyncio.get_running_loop()
        since = self._dirty
        guard = 0.0 if since is None else max(min(GUARD_S, self._resp_timeout),
                                              3.5 * self._char_s)
        last = loop.time() if since is None else since  # the last sign of life on the line
        end = loop.time() + guard + modbus.MAX_ADU * self._char_s
        if quiet is not None:  # (several late replies may come one after the other)
            guard = max(guard, quiet)
            end = loop.time() + guard + self._resp_timeout + modbus.MAX_ADU * self._char_s
        got = bytearray()
        while (left := end - loop.time()) > 0:
            wait = max(0.001, last + guard - loop.time())  # 1 ms: take what is buffered
            try:
                chunk = await asyncio.wait_for(reader.read(READ_CHUNK), timeout=min(wait, left))
            except asyncio.TimeoutError:
                break
            if not chunk:
                raise ConnectionError("serial EOF")
            got += chunk
            last = loop.time()
        self._dirty = None
        if not got:
            return
        self._dropped(got)
        late = self._late_replies(got)
        if late is not None:
            unit, request = late
            self._stats.late(unit)
            self._note("late", unit, f"unit {unit} answered FC{request[0]} after the response "
                       f"timeout ({self._resp_timeout:g} s); the late reply was dropped. Raise "
                       "the mapping's response timeout if the slave needs longer")
        else:
            self._note("stray", -1, f"dropped {len(got)} byte(s) on the serial line that no "
                       "request was waiting for")

    def _late_replies(self, got: bytearray) -> Optional[tuple[int, bytes]]:
        """Look in dropped bytes for the replies still owed (_owed): the ones found, and the
        requests before them, are not owed any more. Returns the last (unit, request)."""
        late = None
        for unit, (at, requests) in list(self._owed.items()):
            pos = answered = 0
            for i, request in enumerate(requests):
                span = modbus.find_reply(got[pos:], unit, request, quiet=True).span
                if span is not None:
                    pos, answered, late = pos + span[1], i + 1, (unit, request)
            if answered == len(requests):
                del self._owed[unit]
            elif answered:
                self._owed[unit] = (at, requests[answered:])
        return late

    async def _read_reply(self, reader, buf: bytearray, unit: int, request: bytes, sent: float,
                          until: Optional[float] = None) -> Optional[bytes]:
        """The reply frame from ``unit`` to ``request``, which has gone out on the line at
        ``sent`` (loop time), or None if none came in time. ``buf``: what was read off the
        line before; the bytes after the reply are left in it. ``until``: wait for one more
        reply, at most until then (not a failure if none comes).

        The reply has to begin within the response timeout and may then take as long as a
        whole frame needs. It is complete as soon as it is as long as its header says (or
        when the line goes quiet, for a reply whose header does not say), not after a fixed
        pause, and has to answer the request (function, byte count, echo): see
        modbus.find_reply. Bytes in front of it, and frames that answer something else, are
        dropped. Of an adapter known to echo what is sent (_echoes) the request's copy is
        taken off first where it could pass for the reply (a single write's)."""
        loop = asyncio.get_running_loop()
        deadline = sent + self._resp_timeout if until is None else until
        finish = deadline + modbus.MAX_ADU * self._char_s + self._gap
        dropped = 0  # bytes cut off the front of buf (no reply is that long)
        quiet = False
        rtu_req = modbus.rtu_wrap(unit, request)
        alike = not modbus.reply_mismatch(request, request)  # its echo looks like its reply
        echo_due = alike and self._echoes(reader) and until is None
        while True:
            if echo_due and (at := buf.find(rtu_req)) >= 0:
                self._dropped(buf[:at + len(rtu_req)], rtu_req)
                del buf[:at + len(rtu_req)]
                echo_due = False
            scan = modbus.find_reply(buf, unit, request, quiet=quiet)
            if scan.span is not None and echo_due and not buf[scan.span[0] + 1] & 0x80:
                scan = scan._replace(span=None)  # (part of the echo)
            if scan.span is not None:
                start, end = scan.span
                if not alike and until is None:
                    self._learn_echo(reader, rtu_req in buf[:start])
                self._dropped(buf[:start], rtu_req)
                frame = bytes(buf[start:end])
                del buf[:end]
                if dropped:
                    self._dirty = loop.time()
                return frame
            left = (finish if scan.pending else deadline) - loop.time()
            if left <= 0:
                break
            if buf and not quiet:
                left = min(left, self._gap)  # then try what came as a whole frame
            try:
                chunk = await asyncio.wait_for(reader.read(READ_CHUNK), timeout=left)
            except asyncio.TimeoutError:
                quiet = bool(buf)
                continue
            if not chunk:
                raise ConnectionError("serial EOF")
            buf += chunk
            quiet = False
            if len(buf) > 2 * modbus.MAX_ADU:  # a reply can't begin before the last MAX_ADU
                self._dropped(buf[:-modbus.MAX_ADU])
                dropped += len(buf) - modbus.MAX_ADU
                del buf[:-modbus.MAX_ADU]
        if until is not None:
            return None
        if not alike and rtu_req in buf:
            self._learn_echo(reader, True)
        elif not alike and not buf and not dropped and self._echo_known is not reader:
            self._learn_echo(reader, False)
        if buf or dropped:
            # (the adapter's echo alone is no damaged reply)
            rest = bytes(buf).replace(rtu_req, b"", 1)
            self._damaged = modbus.find_reply(rest, unit, request, quiet=True).started
            self._dropped(buf, rtu_req)
            what = scan.rejected or ("a frame from it that is cut short or fails its CRC"
                                     if scan.started else "none of them answers it")
            self._note("bad", unit, f"unit {unit}: no usable reply to FC{request[0]} within "
                       f"{self._resp_timeout:g} s; dropped {dropped + len(buf)} byte(s) "
                       f"({what})")
            buf.clear()
        return None

    def _learn_echo(self, reader, echoed: bool) -> None:
        """Whether the adapter echoes what is sent, as seen with a request whose own copy
        can't be its reply (a read, FC15, FC16). A setting (not "auto") is not overruled, but
        the log says when the line looks otherwise."""
        if self._echo_mode != "auto":
            if echoed != (self._echo_mode == "on") and self._echo_known is not reader:
                self._note("echo", -1, "the serial adapter echoes each request, but the "
                           "mapping's echo setting says it does not: a write's echo is taken "
                           "for the slave's reply" if echoed else
                           "the mapping's echo setting says that the serial adapter echoes "
                           "what is sent, but no echo came: single writes get no reply (0x0B)")
            self._echo_known = reader
            return
        self.status.echo = echoed
        if echoed and self._echo_on is not reader:
            self._echo_on = reader
            self._note("echo", -1, "the serial adapter echoes each request; the echo is not "
                       "taken for a slave's reply")
        elif not echoed and self._echo_on is reader:
            self._echo_on = None
        self._echo_known = reader

    def _echoes(self, reader) -> bool:
        """Whether the open port's adapter is known (or set) to echo what is sent."""
        return self._echo_mode == "on" or (self._echo_mode == "auto"
                                           and self._echo_on is reader)

    async def _turnaround(self, reader, sent: float) -> None:
        """After a broadcast, which no slave answers: keep the bus until the request is out
        (``sent``) and the slaves have had the turnaround time to carry it out. What comes
        meanwhile is dropped."""
        loop = asyncio.get_running_loop()
        end = sent + min(TURNAROUND_S, self._resp_timeout)
        got = bytearray()
        while (left := end - loop.time()) > 0:
            try:
                chunk = await asyncio.wait_for(reader.read(READ_CHUNK), timeout=left)
            except asyncio.TimeoutError:
                break
            if not chunk:
                raise ConnectionError("serial EOF")
            got += chunk
        if got:
            self._dropped(got)
            self._dirty = loop.time()
            self._note("stray", modbus.BROADCAST, f"dropped {len(got)} byte(s) that came after "
                       "a broadcast to unit 0, which no slave may answer")

    def _delivered(self, frame: bytes) -> None:
        self.status.bytes_in += len(frame)
        self._feed_monitors(b"\xaa rx " + frame)
        if self._tracer:
            self._tracer.write("ser>net", frame)
        requester, meta = self._reply_to  # (the request on the bus: _transaction)
        if requester is not None:
            requester.bytes_out += len(frame)
        self.history.from_device(frame, requester.sid if requester is not None else 0,
                                 **(meta or {}))
        self._feed_traffic(FROM_DEVICE, frame)

    def _dropped(self, data, echo: bytes = b"") -> None:
        """Bytes read off the line that are not a reply: counted, and shown in the trace
        (as ser>drop), the console and the hex view like any others. ``echo``: the request
        just sent, whose copy among them is the adapter's echo (ser>echo)."""
        if not data:
            return
        data = bytes(data)
        if echo and self._echo_mode != "off" and data != echo and (at := data.find(echo)) >= 0:
            for part in (data[:at], echo, data[at + len(echo):]):
                self._dropped(part, echo if part is echo else b"")
            return
        is_echo = data == echo and self._echo_mode != "off"
        self.status.bytes_in += len(data)
        self._feed_monitors((b"\xaa rx (echo) " if is_echo else b"\xaa rx (dropped) ") + data)
        if self._tracer:
            self._tracer.write("ser>echo" if is_echo else "ser>drop", data)
        self.history.from_device(data, 0, dropped=True, **({"echo": True} if is_echo else {}))
        self._feed_traffic(FROM_DEVICE, data)

    def _note(self, kind: str, unit: int, message: str) -> bool:
        """Log a note about the replies on the line, at most once per NOTE_EVERY_S for one
        kind and unit: a slave that keeps failing every request must not flood the log.
        Returns whether it was logged (or only counted)."""
        now = time.monotonic()
        last, held = self._notes.get((kind, unit), (None, 0))
        if last is not None and now - last < NOTE_EVERY_S:
            self._notes[(kind, unit)] = (last, held + 1)
            return False
        self._notes[(kind, unit)] = (now, 0)
        more = f" (and {held} more since the last such line)" if held else ""
        self._log(message + more)
        return True

    # ---------------- network side ----------------
    def _log_policy(self) -> None:
        """Log at start which of the mapping's options a Modbus gateway treats differently:
        the ones it does not use, and what read-only means here."""
        opts = self.mapping.options
        unused = [name for name, value in (("banner", opts.banner), ("openstr", opts.openstr),
                                           ("closestr", opts.closestr), ("closeon", opts.closeon))
                  if value]
        if unused:
            self._log(f"not used by a Modbus gateway: {', '.join(unused)} "
                      "(bytes outside Modbus frames would break the framing)")
        if self.mapping.network.read_only:
            self._log("read-only: requests from Modbus/TCP masters that are not reads get "
                      "exception 01 (illegal function) and never reach the bus; MQTT/Sparkplug "
                      "writes to writable points are refused too")
        umap = self.mapping.options.modbus_unit_map
        if self._unit_map:
            self._log("unit map: requests from masters for " + ", ".join(
                f"unit {sent} go to unit {unit}" for sent, unit in self._unit_map.items()))
        if not isinstance(umap, dict) or len(umap) != len(self._unit_map):
            self._log(f"warning: unit map {shown(umap)}: entries that are not a unit id 0-255 "
                      "to a unit 1-255 are ignored")
        poll = self.mapping.modbus_poll
        if poll.broadcast_points:
            self._log(f"warning: poll point(s) {_names(poll.broadcast_points)} on unit 0, the "
                      "broadcast address: never read (no slave answers a broadcast); a write "
                      "to one goes to every slave on the line and is not read back")
        if poll.reserved_unit_points:
            self._log(f"warning: poll point(s) {_names(poll.reserved_unit_points)} on units "
                      "248-255, which a Modbus serial line reserves (slave addresses are 1-247)")
        safe = [p for p in poll.points if p.safe_value is not None or p.safe_after_s is not None]
        if safe and self.mapping.mqtt.enabled:
            if self.mapping.network.read_only:
                self._log(f"safe values: not written, the mapping is read-only "
                          f"({_names([p.name for p in safe])})")
            elif self._safe_points:
                self._log(f"safe values: {len(self._safe_points)} point(s) are written to "
                          "their safe value once the broker connection (Sparkplug B with a "
                          "primary host: that host) has been away for their safe_after_s, "
                          "counted from the mapping's start too")
        if self._block_gap is not None and self.mapping.mqtt.enabled:
            blocks = [b for u in self._units.values() for b in (u.blocks or [])]
            self._log(f"block reads: {sum(len(b.points) for b in blocks)} point(s) with "
                      f"{len(blocks)} request(s) per poll (at most {self._block_gap} unused "
                      "register(s) or coil(s) within a block)")
        for p in poll.points:
            unusable = [key for key in ("min", "max", "allowed")
                        if getattr(p, key) is not None and _limit(p, key) is None]
            if p.writable and unusable:
                self._log(f"warning: point {p.name!r}: {' and '.join(unusable)} ignored (not a "
                          "number, or for allowed not a list of values of the point's type)")
            if p.pulse_ms is not None and _pulse_ms(p) is None:
                self._log(f"warning: point {p.name!r}: pulse_ms {shown(p.pulse_ms)} ignored "
                          f"(for a writable coil, {MODBUS_PULSE_MS[0]}-{MODBUS_PULSE_MS[1]} ms): "
                          "a write of true stays")
            if (p.safe_value is not None or p.safe_after_s is not None) and _safe(p) is None:
                self._log(f"warning: point {p.name!r}: safe_value {shown(p.safe_value)} / "
                          f"safe_after_s {shown(p.safe_after_s)} ignored (a writable point, a "
                          "value of its type within its min / max / allowed, "
                          f"{MODBUS_SAFE_AFTER_S[0]}-{MODBUS_SAFE_AFTER_S[1]} s)")
            if point_scale(p) is not p.scale:
                self._log(f"warning: point {p.name!r}: scale {shown(p.scale)} ignored (not a "
                          "number): its values are not scaled")
            if point_order(p) != p.word_order:
                self._log(f"warning: point {p.name!r}: word_order {shown(p.word_order)} ignored "
                          "(not ABCD, CDAB, BADC or DCBA): read as ABCD")
        mq = self.mapping.mqtt
        missing = [what for what, have in (("TLS", mq.tls), ("a username", mq.username))
                   if not have]
        if self.mapping.accepts_mqtt_writes and missing:
            self._log("warning: writable points take MQTT commands over a broker connection "
                      f"without {' or '.join(missing)}: any client the broker lets publish to "
                      "the command topics can write them; restrict those topics with the "
                      "broker's access rules (ACLs)")

    def _refuse(self, master: _Master, pdu: bytes) -> bytes:
        """Answer a request a read-only gateway does not forward: exception 01 (illegal
        function), or 03 (illegal data value) for a read request that is not as long as its
        function says. The first one per master connection is logged, the rest are counted."""
        function = pdu[0] if pdu else 0
        code = (modbus.ILLEGAL_DATA_VALUE if modbus.is_read_request(pdu)
                else modbus.ILLEGAL_FUNCTION)
        master.refused += 1
        if master.refused == 1:
            size = f" of {len(pdu)} bytes" if code == modbus.ILLEGAL_DATA_VALUE else ""
            self._log(f"read-only: refused FC{function}{size} from {master.peer} with "
                      f"exception {code:02d} "
                      "(further refusals for this master are only counted)")
            self.history.event("write-refused", sid=master.sid, why="read-only",
                               fc=function)
        return modbus.exception_pdu(function, code)

    def _refresh_clients(self) -> None:
        self.status.set_clients(self._clients)

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._stop.is_set():  # accepted while the gateway stops
            writer.close()
            return
        peer_ip, peer_port = netguard.peer_address(writer)
        peer = netguard.client_label(peer_ip, peer_port)
        net = self.mapping.network

        # allow-list, then max connections (a priority master / kick_old_user makes room)
        admission = self._access.admit(peer_ip, peer, self._clients, self._refusal_log,
                                       kicked=self._kicked)
        if not admission.admitted:
            self._refused(peer_ip, peer,
                          "max-connections" if admission.at_capacity else "allow-list")
            with contextlib.suppress(Exception):
                writer.close()
            return

        if err := sockopts.apply_keepalive(writer, net):
            self._log(f"TCP keepalive not enabled for {peer}: {err}")
        master = _Master(writer, peer, priority=admission.priority, reader=reader)
        self._clients.add(master)
        if len(self._clients) > net.max_connections:
            # masters that have closed their side, their request still waiting: their place
            # is taken (a read of theirs that has not gone out yet is not made)
            for c in self._clients:
                if c.ended and not c.kicked:
                    c.kick("closed by master")
        self._refresh_clients()
        tag = (" [priority]" if master.priority else "") + tls.client_certificate(writer)
        self._log(f"modbus master connected: {peer}{tag} ({len(self._clients)} total)")
        master.session = Session(
            self.history, "modbus-tcp", peer, tls=bool(net.tls), may_write=not net.read_only,
            tls_subject=tls.subject(writer.get_extra_info("peercert")) if net.tls else "",
            priority=master.priority,
            **({"framing": "rtu"} if self._framing == "rtu" else {}))
        opts = self.mapping.options
        deadline = (time.monotonic() + opts.max_connection_time_s
                    if opts.max_connection_time_s > 0 else None)
        reason = "closed by master"
        requests = modbus.RequestReader(self._framing)
        served = 0
        quiet = False   # the master has paused (RTU over TCP: that may end a request)
        first_by: Optional[float] = None    # when its first request has to be whole ("auto")
        try:
            while not self._stop.is_set():
                timer = _next_timer(opts.idle_timeout_s, deadline)
                first_first = False     # that time ends before the other timers
                if requests.framing or not requests.buf:
                    first_by = None
                else:
                    now = time.monotonic()
                    first_by = first_by or now + modbus.FIRST_REQUEST_S
                    if now >= first_by:
                        self._log(f"{peer} dropped: its first request is not whole after "
                                  f"{modbus.FIRST_REQUEST_S:g} s, so it does not tell whether "
                                  "it is Modbus/TCP or RTU over TCP (modbus_client_framing: "
                                  "choose the one your masters speak)")
                        reason = "first request not whole"
                        break
                    if first_first := timer is None or first_by - now < timer:
                        timer = first_by - now
                pause = (requests.wants_pause and not quiet
                         and (timer is None or timer > modbus.RTU_PAUSE_S))
                try:
                    data = await asyncio.wait_for(
                        reader.read(READ_CHUNK), timeout=modbus.RTU_PAUSE_S if pause else timer)
                    quiet = False
                    if not data:
                        break
                except asyncio.TimeoutError as e:
                    if getattr(e, "errno", None) is not None:
                        raise  # a socket error (e.g. keepalive ETIMEDOUT), not our timer
                    if pause:
                        data, quiet = b"", True
                    elif deadline is not None and time.monotonic() >= deadline:
                        reason = ("max connection time reached "
                                  f"({fmt_duration(opts.max_connection_time_s)})")
                        break
                    elif first_first:
                        first_by = time.monotonic()     # (said and ended above)
                        continue
                    else:
                        reason = f"idle timeout ({fmt_duration(opts.idle_timeout_s)} without traffic)"
                        break
                requests.buf += data
                while True:
                    known = requests.framing
                    try:
                        frame = requests.take(quiet)
                    except ValueError as e:
                        spoke = {"tcp": "Modbus/TCP", "rtu": "RTU"}.get(
                            requests.framing, "Modbus")
                        self._log(f"bad {spoke} framing from {peer}: {e}"
                                  + self._framing_hint(requests))
                        reason = f"bad {spoke} framing"
                        return
                    if requests.framing == "rtu" and not known:
                        self._log(f"modbus master {peer} speaks RTU over TCP")
                    if frame is None:
                        break
                    txn, unit, pdu = frame
                    # (the MBAP header and the PDU; RTU: the unit, the PDU and the CRC)
                    master.bytes_in += len(pdu) + (3 if txn is None else 7)
                    master.went_out = False
                    if net.read_only and not (modbus.is_read_request(pdu)
                                              and modbus.read_request_whole(pdu)):
                        rpdu = self._refuse(master, pdu)
                    else:
                        _REQUESTER.set((master.session, {
                            "unit": unit, **({} if txn is None else {"tid": txn})}))
                        rpdu = await self._transaction(self._unit_map.get(unit, unit), pdu,
                                                       master=master)
                    if (txn is None
                            and self._unit_map.get(unit, unit) == modbus.BROADCAST):
                        pass    # (RTU over TCP: nobody answers one, as on a serial line)
                    elif txn is None and (requests.buf or getattr(reader, "_buffer", False)):
                        # a master that has sent something newer has given this one up
                        self._given_up(master, unit, pdu, rpdu)
                    else:
                        adu = requests.answer(txn, unit, rpdu)
                        writer.write(adu)
                        master.bytes_out += len(adu)
                        await writer.drain()
                    served += 1
                    if served % MASTER_BURST == 0:  # (none of the awaits may have waited)
                        await asyncio.sleep(0)
        except (ConnectionError, asyncio.IncompleteReadError, OSError) as e:
            reason = describe_disconnect(e)
        finally:
            self._clients.discard(master)
            self._refresh_clients()
            with contextlib.suppress(Exception):
                writer.close()
            reason = master.close_reason or reason
            if self._stop.is_set():
                reason = "gateway stopped"
            held = fmt_duration(time.monotonic() - master.connected_at)
            refused = f", {master.refused} request(s) refused (read-only)" if master.refused else ""
            if master.unsent:
                refused += f", {master.unsent} answer(s) not sent (a newer request had come)"
            self._log(f"modbus master disconnected: {peer} after {held} — {reason}{refused} "
                      f"({len(self._clients)} total)")
            master.session.close(reason, bytes_in=master.bytes_in, bytes_out=master.bytes_out,
                                 **({"refused": master.refused} if master.refused else {}),
                                 **({"unsent": master.unsent} if master.unsent else {}),
                                 **({"from_memory": master.from_memory}
                                    if master.from_memory else {}),
                                 **({"framing": "rtu"} if requests.framing == "rtu" else {}))

    def _given_up(self, master: _Master, unit: int, pdu: bytes, rpdu: bytes) -> None:
        """RTU over TCP: the master has sent something newer while its request was under way, so
        it does not wait for this answer any more; as RTU has no transaction id, it would take
        it for the newer request's. Not sent, and counted. Of each write that went to the unit
        the log says what became of it, as nobody else is told; reads, and writes that never
        went out (read-only, a paused unit, no port), are logged once a minute.
        (Those that were on the line are in the unit's statistics too, by their result.)"""
        master.unsent += 1
        if modbus.is_read_request(pdu):
            self._note("given up", unit, f"{master.peer} sent a new request before unit {unit} "
                       "had answered its last one: that answer was not sent. Its timeout has to "
                       "be longer than the gateway needs")
            return
        what = (f"{master.peer} sent a new request before its write (FC{pdu[0]}, unit {unit}, "
                f"{pdu[1:].hex(' ')[:60]}) was answered; the answer was not sent: ")
        code = rpdu[1] if len(rpdu) == 2 and rpdu[0] & 0x80 else None
        if not master.went_out:
            self._note("write given up", unit, what + f"not done (exception 0x{code or 0:02X})")
        elif code is None:
            self._log(what + "the write was done")
        elif code in _MAY_BE_DONE:
            self._log(what + f"it may have been done (exception 0x{code:02X})")
        else:
            self._log(what + f"not done (exception 0x{code:02X})")

    def _framing_hint(self, requests: modbus.RequestReader) -> str:
        """For the log: a Modbus/TCP gateway got what reads as RTU over TCP, or the reverse."""
        if self._framing == "auto":
            return ""
        with contextlib.suppress(ValueError):
            speaks = modbus.request_framing(requests.buf, True)
            if speaks and speaks != self._framing:
                return ("; it reads as " + {"rtu": "RTU over TCP", "tcp": "Modbus/TCP"}[speaks]
                        + ": see what the mapping's masters speak (modbus_client_framing)")
        return ""

    def _refusals_held(self, details: dict) -> None:
        """The minute's refusals held back past the line's cap, recorded when it is over
        (capture.RefusalLimiter: a scan that stopped is said too)."""
        self.history.event("refused", why="held back", **details)

    def _refused(self, ip: str, label: str, why: str) -> None:
        """A LINE_EVENT for a connection turned away, as the bridge's (at most one a minute
        per address and reason)."""
        details = self._refusals((canonical_ip(ip), why))
        if details is not None:
            self.history.event("refused", peer=label, why=why, **details)

    def _kicked(self, victim, why: str) -> None:
        self.history.event("kick", sid=getattr(victim, "sid", 0), peer=victim.peer,
                           why=why)

    def _allowed_tls(self, ip: str) -> bool:
        if self._access.allowed(ip):
            return True
        self._refused(ip, ip, "allow-list")
        return False


def _now_ms() -> int:
    return int(time.time() * 1000)


def encode_value(value, fmt: str, ts: int, good: bool = True) -> bytes:
    """A polled value as a plain MQTT payload: text (1 / 0 for a bit; also for a value_format
    this version doesn't know), or for "json" {"value", "ts" (ms since the epoch),
    "quality"}: a bit is true / false, a NaN or infinite reading null; ``good`` False: the
    read failed (value null, quality "bad")."""
    if fmt != "json":
        return (("1" if value else "0") if isinstance(value, bool) else str(value)).encode()
    if not good or (isinstance(value, float) and not math.isfinite(value)):
        value = None
    return json.dumps({"value": value, "ts": ts, "quality": "good" if good else "bad"},
                      separators=(",", ":")).encode()


def _polled(point) -> bool:
    """Whether a point is read (False: "poll": false, a write-only point)."""
    return point.poll is not False


def _pulse_ms(point) -> Optional[int]:
    """A coil's pulse as the gateway can use it, or None (none set, or a stored one the
    edits refuse: see ModbusPoll.validate_input)."""
    ms = point.pulse_ms
    usable = (point.fn == modbus.READ_COILS and point.writable is True
              and isinstance(ms, int) and not isinstance(ms, bool)
              and MODBUS_PULSE_MS[0] <= ms <= MODBUS_PULSE_MS[1])
    return ms if usable else None


def _safe(point) -> Optional[tuple[Any, float]]:
    """A point's (safe value, seconds after which it is written), or None (none set, or
    stored ones the edits refuse: a value write_point would refuse too, outside the
    point's limits or its type's range, would be tried again and again)."""
    value, after = point.safe_value, point.safe_after_s
    if not (point.writable is True and _finite(after)
            and MODBUS_SAFE_AFTER_S[0] <= after <= MODBUS_SAFE_AFTER_S[1]):
        return None
    try:
        if point.fn == modbus.READ_COILS:
            if not isinstance(value, bool):
                return None
        elif not (_finite(value) and point.dtype in modbus.DTYPES):
            return None
        else:
            modbus.encode_value(value, point.dtype, point_scale(point) or 1.0,
                                point_order(point))
        check_limits(point, value)
    except ValueError:
        return None
    return value, float(after)


def _slave_exception(rpdu: bytes) -> bool:
    """Whether ``rpdu`` is a slave's own exception reply (the request was not carried
    out), not one the gateway made up for a reply that did not come."""
    return (len(rpdu) == 2 and bool(rpdu[0] & 0x80)
            and rpdu[1] not in (modbus.GATEWAY_TARGET_FAILED, modbus.GATEWAY_PATH_UNAVAILABLE))


def _limit(point, key: str):
    """A point's min / max / allowed as the gateway can use it, or None (none set, or a
    stored one that can't be used: the edits refuse such values, see
    ModbusPoll.validate_input)."""
    value = getattr(point, key)
    if key == "allowed":
        coil = point.fn in (modbus.READ_COILS, modbus.READ_DISCRETE_INPUTS)
        ok = isinstance(value, list) and value and all(
            isinstance(v, bool) if coil else _finite(v) for v in value)
        return value if ok else None
    return value if _finite(value) and point.fn not in (
        modbus.READ_COILS, modbus.READ_DISCRETE_INPUTS) else None


def _finite(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _num(v) -> str:
    return f"{v:g}" if isinstance(v, float) else str(v)


def check_limits(point, value) -> None:
    """A value MQTT writes to ``point``, against the point's allowed / min / max (in its own
    units, before the scale is undone). Raises ValueError."""
    allowed = _limit(point, "allowed")
    if allowed is not None and not any(
            (value is v) if isinstance(v, bool) else (not isinstance(value, bool) and value == v)
            for v in allowed):
        listed = ", ".join(_num(v) if not isinstance(v, bool) else str(v).lower()
                           for v in allowed[:8]) + (", …" if len(allowed) > 8 else "")
        shown_value = str(value).lower() if isinstance(value, bool) else _num(value)
        raise ValueError(f"{shown_value} is not one of the values allowed for "
                         f"{point.name!r} ({listed})")
    if isinstance(value, bool):
        return
    low, high = _limit(point, "min"), _limit(point, "max")
    if low is not None and high is not None and not low <= value <= high:
        raise ValueError(f"{_num(value)} is outside the range {_num(low)}..{_num(high)} of "
                         f"{point.name!r}")
    if low is not None and value < low:
        raise ValueError(f"{_num(value)} is below the minimum {_num(low)} of {point.name!r}")
    if high is not None and value > high:
        raise ValueError(f"{_num(value)} is above the maximum {_num(high)} of {point.name!r}")


def _raw_text(value, regs: list[int], point) -> str:
    """For the log: the raw register value written, when it is not the value itself (an
    integer type rounds a fraction, a scale divides it)."""
    raw = modbus.decode_value(b"".join(r.to_bytes(2, "big") for r in regs), point.dtype,
                              order=point_order(point))
    scale = point_scale(point)
    scaled = bool(scale) and scale != 1.0
    if not scaled and (point.dtype in ("float32", "float64") or raw == value):
        return ""
    return f", raw value {_num(raw)}"


def _registers(p) -> int:
    """How many registers a register point (fn 3, 4) reads: its string's length, one for a
    bit of a register, else its type's. ValueError for a stored type the edits refuse."""
    if p.dtype == "string":
        return p.length
    if p.dtype == "bool":
        return 1
    return modbus.dtype_registers(p.dtype)


def plan_blocks(points, gap: int) -> list[_Block]:
    """Block reads: a unit's (polled) points as the requests that read them — per function
    code, in address order, a point joins the block before it when at most ``gap`` unused
    registers (coils, inputs) lie between them and the block stays within one read (125
    registers, 2000 bits); points may overlap. A point whose address or size can't be used
    (a stored value the edits refuse) is a block of its own, read alone as before."""
    blocks: list[_Block] = []
    by_fn: dict[Any, list] = {}
    for p in points:
        by_fn.setdefault(p.fn, []).append(p)
    for fn, pts in by_fn.items():
        bits = fn in (modbus.READ_COILS, modbus.READ_DISCRETE_INPUTS)
        cap = modbus.MAX_READ_BITS if bits else modbus.MAX_READ_REGISTERS
        usable = []
        for p in pts:
            try:
                size = 1 if bits else _registers(p)
                ok = (isinstance(p.address, int) and not isinstance(p.address, bool)
                      and 0 <= p.address and p.address + size <= 0x10000
                      and isinstance(size, int) and 1 <= size <= cap)
            except (TypeError, ValueError):
                ok = False
            if ok:
                usable.append((p.address, size, p))
            else:
                blocks.append(_Block(fn, 0, 0, [p], single=True))
        current: Optional[_Block] = None
        for address, size, p in sorted(usable, key=lambda t: t[0]):
            end = address + size
            if (current is not None and address <= current.start + current.count + gap
                    and max(current.count, end - current.start) <= cap):
                current.count = max(current.count, end - current.start)
                current.points.append(p)
            else:
                current = _Block(fn, address, size, [p])
                blocks.append(current)
    return blocks


def decode_point(p, data: bytes, offset: int = 0):
    """A register point's value from read data (response_data), its registers starting at
    ``offset`` registers in: a bit of a register, a string, or a number as the point's type,
    word order and scale."""
    data = data[offset * 2:]
    if p.dtype == "bool":
        return modbus.register_bit(data, p.bit)
    if p.dtype == "string":
        if len(data) < p.length * 2:
            raise ValueError("not enough data for the string")
        return modbus.decode_string(data[:p.length * 2], point_order(p))
    return modbus.decode_value(data, p.dtype, point_scale(p), point_order(p))


def _units_text(units: list[int]) -> str:
    return (f"unit {units[0]}" if len(units) == 1
            else "units " + ", ".join(str(u) for u in units))


def _names(names: list[str]) -> str:
    return ", ".join(repr(n) for n in names)


# a holding register's value: a decimal integer, 0x hex, or a decimal fraction / exponent
_NUMBER = re.compile(r"[+-]?(?:0[xX][0-9a-fA-F]+|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")
_NUMBER_MAX_LEN = 64
_NOT_WANTED = "not wanted any more"  # _run_write's outcome for a withdrawn write


def parse_write_payload(payload: bytes, point):
    """The value of a plain-MQTT write to ``point``: one coil state (1/0, true/false or
    on/off), or one number for a holding register (decimal, 0x hex, or a decimal fraction
    or exponent; write_point encodes it as the point's type). Anything else, a JSON list
    included, raises ValueError: a command writes the point it was sent to, nothing more."""
    text = payload.decode("utf-8", "replace").strip()
    if point.fn == modbus.READ_COILS:
        return _coil(text)
    if len(text) > _NUMBER_MAX_LEN or not _NUMBER.fullmatch(text):
        raise ValueError(f"not a number: {shown(text)}")
    if "x" in text or "X" in text:
        return int(text, 16)
    return float(text) if any(c in text for c in ".eE") else int(text)


def _coil(text: str) -> bool:
    t = text.lower()
    if t in ("1", "true", "on"):
        return True
    if t in ("0", "false", "off"):
        return False
    raise ValueError(f"a coil takes one state: 1/0, true/false or on/off, not {shown(text)}")


_ID_MAX_LEN = 64


def parse_write_request(payload: bytes, point, request: dict):
    """The value of a plain-MQTT write sent as JSON, {"value": …, "id": …}: one coil state
    (true / false, or 1 / 0) or one JSON number; "id" (optional: a string of at most 64
    characters or an integer) is put into ``request`` as soon as it is read, so that even
    the answer to a request refused here carries it. Raises ValueError."""
    def no_constant(name: str):
        raise ValueError(f"{name} is not a number")
    try:
        doc = json.loads(payload.decode("utf-8"), parse_constant=no_constant)
    except (ValueError, RecursionError):  # (UnicodeDecodeError too; and deep nesting)
        raise ValueError(f"not a JSON request: {shown(payload)}") from None
    if not isinstance(doc, dict):
        raise ValueError('a JSON request is an object: {"value": …, "id": …}')
    if "id" in doc:
        rid = doc["id"]
        if not ((isinstance(rid, str) and len(rid) <= _ID_MAX_LEN)
                or (isinstance(rid, int) and not isinstance(rid, bool)
                    and abs(rid) < 1 << 63)):
            raise ValueError(f"the id must be a string of at most {_ID_MAX_LEN} characters "
                             f"or an integer, not {shown(rid)}")
        request["id"] = rid
    unknown = sorted(str(k) for k in doc if k not in ("value", "id"))
    if unknown:
        raise ValueError(f"unknown key(s) in the request: {shown(', '.join(unknown))}")
    if "value" not in doc:
        raise ValueError('the request has no "value"')
    value = doc["value"]
    if point.fn == modbus.READ_COILS:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return value == 1
        raise ValueError(f"a coil takes true / false or 1 / 0, not {shown(value)}")
    if isinstance(value, int) and abs(value) >= 10 ** _NUMBER_MAX_LEN:  # (as plain text)
        raise ValueError(f"not a number: {shown(value)}")
    return value  # write_point takes a number (and refuses anything else)


def _json_value(value):
    """A value read back, for a JSON answer: a NaN or infinite reading is null."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value
