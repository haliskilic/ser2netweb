"""Replay of a serial or network line's traffic history as a virtual device (#205).

A replay job opens a temporary TCP port where ser2netweb plays the recorded device side of
a time range (or one session) of a mapping's history; nothing goes to a real serial port.

Where it listens (`binding`):
  * an enabled mapping that listens itself (a TCP server, a UDP mapping without a fixed
    reply address): as that mapping does (its bind IP, both address families when it takes
    them, its allowed_client_ips; a TCP server's TLS certificate);
  * a mapping that does not (connect-out, a UDP mapping with a reply address, a serial
    pair, a disabled one), and a deleted mapping's history (kept until an admin deletes
    it): 127.0.0.1 only;
  * either way an admin may give an explicit bind address AND allowed client IPs instead
    (a TLS server mapping's replay keeps its TLS then).
The job ends when the mapping is deleted or what it listens like changes (address,
allow-list, TLS, enabled), when a mapping is set to its port, when the line's history is
cleared or deleted (HistoryManager.on_clear -> ReplayManager.history_cleared) or no longer
has the start of what it plays (a smaller size, the history going round: "history
trimmed"), once no client has been connected for `idle_s`, and after `max_s` at the latest
(REPLAY_MAX_S: 24 h). At most CLIENTS_MAX clients (and the mapping's max_connections) at
once; at most REPLAYS_MAX replays on a node, whose indexes and caches share MEMORY_MAX. The
history is read on READ_THREADS threads of the replays' own (not asyncio's default
executor); reply indexes are built one at a time on a thread of their own. The line's events
say nothing of the port, its address or the clients' addresses (viewers read them): the
audit log and the operators' jobs list have the port, the app log the clients.

Modes:
  timed    each client gets the device side as recorded (FROM_DEVICE; a serial pair's
           A>B) from the start, on a monotonic schedule of the recorded times (without
           the steps of the wall clock between them: _Pace) divided by
           `speed` (0: as fast as possible), what is due within SLICE_S in one write and
           one wake-up, again and again with `loop` (a pass takes LOOP_PASS_MIN_S at least). The range is fixed when the
           job starts. One reader per job (_Source): the batches from the start of the
           range are kept for all its clients and passes up to TIMED_CACHE_MAX (counted in
           MEMORY_MAX), past that each client reads on with an iterator of its own. It yields
           to the event loop every YIELD_BYTES and waits for the client to take what was sent
           (backpressure). What a client sends is dropped; a client that closes its sending
           side (a half-close) still gets the stream, and counts against the max
           connections while it streams; one that got nothing for `idle_s` since is let go
           (a client gone during a long gap), as is one whose connection is lost.
  reply    request/response, for polled protocols, from an index built off the event loop
           (at most INDEX_MAX_BYTES of estimated memory, and what MEMORY_MAX has left; at
           most BUILD_MAX_S and SCAN_MAX_BYTES of recorded traffic, else truncated; given up
           when its start is, when the line is cleared, at shutdown). Answers to one read
           are written with backpressure (a long answer, a full buffer, every 64). Raw
           lines: what went to the device from one session, its chunks less than
           REQUEST_JOIN_S apart and up to the device's first answer, is a request (at most
           REQUEST_MAX bytes; the last chunk alone is a request too), the device's answer
           what came back before the next request or a silence of ANSWER_GAP_S (at most
           ANSWER_MAX bytes). A request with no answer is left out, never glued to the next
           one. The answers to a request are kept each once, with the order they came in
           (runs): it gets its next recorded answer, round and round. A client's bytes are
           matched in linear time (_Matcher: an Aho-Corasick automaton of the requests over
           every byte once): at the first place not taken yet, the longest recorded request
           that starts there is answered once no longer one can still grow there (a request
           that can't grow at once; the start of a longer one waits REQUEST_GAP_S for the
           rest), then the next; bytes no request starts with are skipped; a client that
           sends UNMATCHED_MAX bytes that match nothing is let go. Modbus gateway lines
           speak Modbus/TCP: each recorded request (its unit as the master sent it, the
           PDU) is paired with the reply that went to the same session and transaction
           (one transaction at a time is on the bus: the request waiting is the last one),
           a request without one (an offline unit, a broadcast, a timeout) stays
           unanswered; a client's request gets the recorded reply's PDU under its own
           transaction id, a broadcast write its echo (as the gateway answers it), one never
           recorded exception 0x0B.

ReplayManager (state.replays) runs the jobs: start, stop and the automatic end are audited
(replay_start / replay_stop / replay_end) and LINE_EVENTs of the line (replay-start,
replay-client, replay-end); a finished job keeps only its summary.
"""
from __future__ import annotations

import array
import asyncio
import collections
import concurrent.futures
import contextlib
import copy
import dataclasses
import datetime
import ipaddress
import itertools
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncIterator, Optional, Sequence

from ..config import (ConfigError, MappingConfig, client_networks, host_port, modbus_unit_map,
                      tls_file_message, udp_peer_address)
from ..history import budget
from ..history import records as R
from ..history.capture import line_of, mapping_event
from ..history.reader import HistoryReader
from ..history.segment import read_manifest
from ..i18n import _
from . import modbus, netguard
from .access import AccessPolicy, ip_in_nets, parse_nets, server_ssl
from .tls import TlsFileError

if TYPE_CHECKING:
    from ..config import NetworkSettings

REPLAY_MAX_S = 24 * 3600        # a replay's port is open at most this long
REPLAY_DEFAULT_S = 3600
IDLE_DEFAULT_S = 600            # ... and closes after this long without a client
IDLE_MIN_S = 10
REPLAYS_MAX = 8                 # replays running at once on a node
CLIENTS_MAX = 8                 # clients of one replay at once
SPEED_RANGE = (0.01, 1000.0)
FINISHED_KEPT = 50              # finished jobs listed (their summaries)
MODES = ("timed", "reply")
CHUNK = 4096
MB = 1024 * 1024
# memory: the replays' indexes and timed caches on a node in all (a replay starts with at
# least MEMORY_MIN of it free); the history is read on READ_THREADS threads of their own
MEMORY_MAX = 64 * MB
MEMORY_MIN = 1 * MB
READ_THREADS = 2
# reply indexes are built one at a time on a thread of their own (the timed reads always
# have theirs), each for at most BUILD_MAX_S and SCAN_MAX_BYTES of traffic (then it is
# truncated), and stop when given up (a cancel flag looked at every CHECK_EVERY records)
BUILD_MAX_S = 30.0
SCAN_MAX_BYTES = 2 * 32 * MB
CHECK_EVERY = 1024
# timed: what is fetched from the history at a time, what is kept of it for the job's
# clients and passes, how often the playback yields, the shortest pass of a loop
BATCH_RECORDS = 512
BATCH_BYTES = 256 * 1024
TIMED_CACHE_MAX = 8 * MB
RECORD_COST = 12                # memory of a kept record beyond its data (_Batch: 8 + 4 B)
BATCH_COST = 400                # ... and of a kept batch
YIELD_BYTES = 64 * 1024
LOOP_PASS_MIN_S = 0.1
SLICE_S = 0.01                  # records due within this long of each other: one write
# reply: the index
INDEX_MAX_BYTES = 32 * MB
ENTRY_COST = 160                # estimated memory of a stored bytes object beyond its data
NODE_COST = 140                 # ... of a node of the requests' automaton (measured)
RUN_COST = 8                    # ... of a run in an answer's cycle
REQUEST_MAX = 4096
ANSWER_MAX = 64 * 1024
REQUEST_JOIN_S = 0.05
ANSWER_GAP_S = 1.0
OUTPUTS_MAX = 16                # requests that end at one place looked at (the longest first)
# reply: per client (an answer this long is taken by the client before the next one)
DRAIN_ANSWER = 4096
REQUEST_GAP_S = 0.2
UNMATCHED_MAX = 1024 * 1024


class ReplayRefused(Exception):
    """A replay that can't be started: `code` (for the REST API: invalid, forbidden,
    not_found, busy, empty, port) and the text (the UI shows it)."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code = code


def parse_time(value: Any) -> Optional[int]:
    """A time of the REST API and the forms: epoch ns (a number, or digits), or RFC 3339
    ("2026-12-13T10:00:00Z", "...+03:00"; one without a zone is UTC). None for None or
    "". Raises ValueError."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{value!r} is no time")
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    when = datetime.datetime.fromisoformat(text)
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return int(when.timestamp() * 1e9)


def _ip_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [p for p in re.split(r"[\s,]+", value) if p]
    if isinstance(value, list):
        return [str(p).strip() for p in value if str(p).strip()]
    raise ReplayRefused("invalid", _("The allowed client IPs are a list of IP addresses or "
                                     "networks."))


@dataclass
class ReplaySpec:
    """What to replay and how (see the module docstring)."""
    key: str                        # "m-<mapping id>"
    from_ns: Optional[int] = None
    to_ns: Optional[int] = None
    session: Optional[int] = None   # one session (and the device side of its time)
    mode: str = "timed"
    speed: float = 1.0              # timed: 1 = as recorded, 2 = twice as fast, 0 = asap
    loop: bool = False
    port: int = 0                   # 0: any free port
    idle_s: float = IDLE_DEFAULT_S
    max_s: float = REPLAY_DEFAULT_S
    bind: str = ""                  # an admin's explicit bind address ...
    allowed: list[str] = field(default_factory=list)   # ... and allowed client IPs

    @classmethod
    def of(cls, key: str, given: dict) -> "ReplaySpec":
        """From a REST body or a form (text values); raises ReplayRefused("invalid")."""
        def number(name: str, default: float, lo: float, hi: float) -> float:
            raw = given.get(name)
            if raw is None or raw == "":
                return default
            try:
                value = float(raw)
            except (TypeError, ValueError, OverflowError):
                raise ReplayRefused("invalid", _("{0} is not a number.").format(name)) from None
            if isinstance(raw, bool) or not lo <= value <= hi:
                raise ReplayRefused("invalid", _("{0} is from {1} to {2}.").format(
                    name, f"{lo:g}", f"{hi:g}"))
            return value

        try:
            from_ns, to_ns = parse_time(given.get("from")), parse_time(given.get("to"))
        except (TypeError, ValueError, OverflowError):
            raise ReplayRefused("invalid", _("A time is epoch nanoseconds or RFC 3339 "
                                             "(2026-12-13T10:00:00Z).")) from None
        if from_ns is not None and to_ns is not None and to_ns < from_ns:
            raise ReplayRefused("invalid", _("The end of the range is before its start."))
        mode = str(given.get("mode") or "timed")
        if mode not in MODES:
            raise ReplayRefused("invalid", _("The mode is timed or reply."))
        session = given.get("session")
        if session in (None, ""):
            sid = None
        else:
            try:
                sid = int(session)
            except (TypeError, ValueError, OverflowError):
                sid = -1
            if isinstance(session, bool) or sid < 0:
                raise ReplayRefused("invalid", _("The session is a session number."))
        speed = number("speed", 1.0, 0.0, SPEED_RANGE[1])
        if 0 < speed < SPEED_RANGE[0]:
            raise ReplayRefused("invalid", _("speed is 0 (as fast as possible) or from {0} "
                                             "to {1}.").format(f"{SPEED_RANGE[0]:g}",
                                                               f"{SPEED_RANGE[1]:g}"))
        bind = str(given.get("bind") or "").strip()
        allowed = _ip_list(given.get("allowed"))
        if bind or allowed:
            if not bind or not allowed:
                raise ReplayRefused("invalid", _("A bind address and allowed client IPs go "
                                                 "together: give both, or neither."))
            try:
                ipaddress.ip_address(bind)
            except ValueError:
                raise ReplayRefused("invalid", _("The bind address {0} is not an IP "
                                                 "address.").format(bind)) from None
            _nets, bad = client_networks(allowed)
            if bad:
                raise ReplayRefused("invalid", _("Not an IP address or network: {0}").format(
                    ", ".join(bad)))
        loop = given.get("loop")
        return cls(key=key, from_ns=from_ns, to_ns=to_ns, session=sid, mode=mode,
                   speed=speed, loop=loop is True or str(loop).lower() in ("1", "true",
                                                                          "on", "yes"),
                   port=int(number("port", 0, 0, 65535)),
                   idle_s=number("idle_s", IDLE_DEFAULT_S, IDLE_MIN_S, REPLAY_MAX_S),
                   max_s=number("max_s", REPLAY_DEFAULT_S, 60, REPLAY_MAX_S),
                   bind=bind, allowed=allowed)


# ---------------------------------------------------------------------------- reading
def _device_side(ev: R.Event) -> Optional[bool]:
    """True: the device sent it, False: it went to the device, None: neither."""
    if ev.type == R.FROM_DEVICE:
        return True
    if ev.type == R.TO_DEVICE:
        return False
    if ev.type == R.PAIR:
        return ev.direction == "A>B"
    return None


_DATA_TYPES = ("to_device", "from_device", "pair")
_DEVICE_TYPES = ("from_device", "pair")
_POOL: list[concurrent.futures.ThreadPoolExecutor] = []
_BUILD_POOL: list[concurrent.futures.ThreadPoolExecutor] = []


async def _off_loop(fn: Any, *args: Any) -> Any:
    """fn(*args) on the replays' own threads (READ_THREADS: the reads of every replay,
    out of the way of asyncio's default executor that the rest of the app uses)."""
    if not _POOL:
        _POOL.append(concurrent.futures.ThreadPoolExecutor(
            READ_THREADS, thread_name_prefix="replay-read"))
    return await budget.run(_POOL[0], "replay", fn, *args)   # (the CPU budget's)


async def _build_off_loop(fn: Any, *args: Any) -> Any:
    """fn(*args) on the reply indexes' own thread: one build at a time on a node, never in
    the way of the timed replays' reads."""
    if not _BUILD_POOL:
        _BUILD_POOL.append(concurrent.futures.ThreadPoolExecutor(
            1, thread_name_prefix="replay-index"))
    return await budget.run(_BUILD_POOL[0], "replay", fn, *args)


class BuildCancelled(Exception):
    """A reply index's build was given up (its start cancelled, the line cleared, the
    node stopping)."""


class _Pace:
    """The times a timed replay's schedule goes by: the recorded wall-clock times with the
    steps of the clock (CLOCK records) taken out, so that a clock set forward while the line
    recorded is no silence of that length and one set back no burst."""

    __slots__ = ("shift", "last", "old")

    LATE_NS = 10**9         # a record written after the CLOCK record may be this much older
    BACK_NS = 10**9         # a time this much before the last one is a step no record told of

    def __init__(self) -> None:
        self.shift = 0
        self.last: Optional[int] = None
        self.old: Optional[tuple[int, int, int]] = None   # the clock before the last step

    def clock(self, attrs: dict[str, Any]) -> None:
        step = attrs.get("step_ns")
        if self.last is None or type(step) is not int:   # (nothing played before it)
            return
        begin, end = attrs.get("ref_from_ns"), attrs.get("ref_ns")
        offset = attrs.get("offset_before_ns")
        if isinstance(begin, int) and isinstance(end, int) and isinstance(offset, int):
            self.old = (begin + offset - self.LATE_NS, end + offset, self.shift)
        self.shift += step

    def at(self, ts: int) -> int:
        """The time of the next record, dated `ts`, on the schedule."""
        shift = self.shift
        if self.old is not None:
            if self.old[0] <= ts <= self.old[1]:   # (taken before the step, written after)
                shift = self.old[2]
            else:
                self.old = None
        t = ts - shift
        if self.last is not None and t < self.last - self.BACK_NS:
            self.shift, self.old, t = ts - self.last, None, self.last
        self.last = t if self.last is None else max(self.last, t)
        return t


class _Batch:
    """A batch of device-side records, kept compactly: their times (_Pace) and where each
    ends in one joined bytes object; iterated as (time, bytes). `last`: the number of its
    last record, `stepped`: the clock was set by then in what is played."""

    __slots__ = ("times", "ends", "blob", "last", "stepped")

    def __init__(self, records: list[tuple[int, bytes]], last: Optional[int] = None,
                 stepped: bool = False) -> None:
        self.last, self.stepped = last, stepped
        self.times = array.array("q", [ts for ts, _d in records])
        self.ends = array.array("I")
        end = 0
        for _ts, data in records:
            end += len(data)
            self.ends.append(end)
        self.blob = b"".join(d for _t, d in records)

    def __len__(self) -> int:
        return len(self.times)

    def __iter__(self) -> Any:
        start, blob = 0, self.blob
        for ts, end in zip(self.times, self.ends, strict=True):
            yield ts, blob[start:end]
            start = end

    def cost(self) -> int:
        return len(self.blob) + len(self.times) * RECORD_COST + BATCH_COST


def _reader(folder: str) -> HistoryReader:
    """A reader of the line's folder (its decoded blocks share the process's bounded cache:
    reader.CACHE_BYTES)."""
    return HistoryReader(folder)


class _Source:
    """The device side of a timed replay's range for all of the job's clients: one
    HistoryReader (a small block cache), read in batches on the replays' threads. The
    batches from the start of the range are kept for the job's clients and later passes,
    up to TIMED_CACHE_MAX (counted in the replays' memory budget): each is read from the
    history once, by whichever client needs it first while the others wait for it, so a
    short range is read once for all clients and passes. Past the cache a client reads on
    with an iterator of its own (about one block and one batch at a time)."""

    def __init__(self, folder: str, spec: ReplaySpec, budget: "ReplayManager",
                 last_no: Optional[int] = None) -> None:
        """`last_no`: the record the range ends with, by its number (records dated later may
        come before it, when the clock was set back); None: spec.to_ns alone ends it."""
        self.folder, self.spec, self.budget = folder, spec, budget
        self.last_no = last_no
        self._reader: Optional[HistoryReader] = None
        # (batch, the number of its last record, the schedule after it)
        self.cache: list[tuple[_Batch, int, _Pace]] = []
        self.cached = 0             # memory counted for the cache
        self.complete = False       # the cache holds the whole range
        self.caching = True         # (False once the next batch would not fit)
        self.reads = 0              # batches read from the history
        self.closed = False
        self._it: Any = None        # the iterator the cache is read on with
        self._loading: Optional[asyncio.Future] = None   # the next batch being read for it

    def _iterator(self, after: Optional[int]) -> Any:
        if self._reader is None:
            self._reader = _reader(self.folder)
        events = self._reader.iter_events(
            self.spec.from_ns, self.spec.to_ns if self.last_no is None else None,
            session=self.spec.session, types=(*_DEVICE_TYPES, "clock"),
            cursor=None if after is None else str(after))
        if self.last_no is None:
            return events
        end = self.last_no
        return itertools.takewhile(lambda ev: ev.no <= end, events)

    @staticmethod
    def _take(it: Any, pace: _Pace) -> tuple[_Batch, Optional[int]]:
        out: list[tuple[int, bytes]] = []
        size = 0
        last: Optional[int] = None
        for ev in it:
            last = ev.no
            if ev.type == R.CLOCK:
                pace.clock(ev.attrs)
            elif _device_side(ev) and ev.data and not ev.is_echo:
                out.append((pace.at(ev.ts), ev.data))
                size += len(ev.data)
                if len(out) >= BATCH_RECORDS or size >= BATCH_BYTES:
                    break
        return _Batch(out, last, pace.shift != 0), last

    async def _load(self) -> None:
        """The next batch into the cache (or: the range is all in it, or it would not fit);
        a client that comes while it is read waits for it."""
        if self._loading is not None:
            await asyncio.shield(self._loading)
            return
        fut = self._loading = asyncio.get_running_loop().create_future()
        it, self._it = self._it, None   # (this load's while it reads: never read twice)
        try:
            if it is None:
                it = await _off_loop(self._iterator, self.cache[-1][1] if self.cache else None)
            pace = copy.copy(self.cache[-1][2]) if self.cache else _Pace()
            batch, last = await _off_loop(self._take, it, pace)
            self.reads += 1
            if self.closed:
                return
            if not batch:
                self.complete = True
                return
            cost = batch.cost()
            if self.cached + cost <= TIMED_CACHE_MAX and self.budget.reserve(cost):
                self.cache.append((batch, last if last is not None else -1, pace))
                self.cached += cost
                self._it = it
            else:
                self.caching = False   # (the clients read on with iterators of their own)
        finally:
            self._loading = None
            if not fut.done():
                fut.set_result(None)

    async def batches(self) -> AsyncIterator[_Batch]:
        """One pass over the range, batch by batch."""
        k = 0
        after: Optional[int] = None
        pace = _Pace()
        it: Any = None
        while not self.closed:
            if it is None:
                if k < len(self.cache):
                    batch, after, pace = self.cache[k]
                    k += 1
                    yield batch
                    continue
                if self.complete:
                    return
                if self.caching:
                    await self._load()
                    continue
                it, pace = await _off_loop(self._iterator, after), copy.copy(pace)
            batch, last = await _off_loop(self._take, it, pace)
            self.reads += 1
            if not batch:
                return
            after = last
            yield batch

    def drop(self) -> None:
        """At the job's end (on the event loop): the cache goes, its memory is given back."""
        self.closed = True
        self.budget.release(self.cached)
        self.cached = 0
        self.cache = []
        self._it = None

    def close_reader(self) -> None:
        """... and the reader (blocking)."""
        reader, self._reader = self._reader, None
        if reader is not None:
            reader.close()


def _segment_of(reader: HistoryReader, no: int) -> int:
    """The segment (its seq) that holds the record numbered `no` (0: none any more)."""
    return next((i.seq for i in reader.segments()
                 if i.blocks and i.blocks[0].first_no <= no <= i.blocks[-1].last_no), 0)


@dataclass
class _Span:
    """The first and the last record of what is played: their times and numbers, and the
    segment of the first (its seq)."""
    first: Optional[int] = None
    last: Optional[int] = None
    first_no: Optional[int] = None
    last_no: Optional[int] = None
    segment: Optional[int] = None


def probe(folder: str, spec: ReplaySpec) -> _Span:
    """Timed: the first and the last device-side record of the range (first None: nothing
    to play). Blocking; reads a block or two at each end."""
    found: list[tuple[int, int]] = []
    with _reader(folder) as reader:
        for order in ("asc", "desc"):
            hit = None
            for ev in reader.iter_events(spec.from_ns, spec.to_ns, session=spec.session,
                                         types=_DEVICE_TYPES, order=order):
                if _device_side(ev) and ev.data and not ev.is_echo:
                    hit = ev.ts, ev.no
                    break
            if hit is None:
                return _Span()
            found.append(hit)
        (first, first_no), (last, last_no) = found
        return _Span(first, last, first_no, last_no, _segment_of(reader, first_no))


class _Answers:
    """The answers recorded to one request: each different one kept once, and the order
    they came in as runs (which one, how many times in a row), played round and round."""

    __slots__ = ("unique", "where", "idx", "runs")

    def __init__(self) -> None:
        self.unique: list[bytes] = []
        self.where: Optional[dict[bytes, int]] = {}   # (while the index is built)
        self.idx = array.array("I")
        self.runs = array.array("I")

    def cost(self, answer: bytes) -> int:
        """The estimated memory add(answer) takes."""
        i = self.where.get(answer) if self.where is not None else None
        cost = 0 if i is not None else len(answer) + 2 * ENTRY_COST
        if i is None or not self.idx or self.idx[-1] != i:
            cost += RUN_COST
        return cost

    def add(self, answer: bytes) -> None:
        assert self.where is not None  # noqa: S101 - (only while it is built)
        i = self.where.get(answer)
        if i is None:
            i = self.where[answer] = len(self.unique)
            self.unique.append(answer)
        if self.idx and self.idx[-1] == i:
            self.runs[-1] += 1
        else:
            self.idx.append(i)
            self.runs.append(1)

    def count(self) -> int:
        return sum(self.runs)


class ReplyIndex:
    """Reply mode: the recorded requests and their answers (see the module docstring).
    Built in a worker thread (build()); matched on the event loop (_Matcher for raw lines,
    by key for Modbus). Raw lines' requests are the patterns of an Aho-Corasick automaton
    (goto: node << 8 | byte -> node; depth, term: the request ending at a node or -1,
    fail; dlink: the next node on the fail chain where a request ends; grow: the deepest
    node on the fail chain, itself included, that has a child: where a request may still
    grow), built as the requests come (its nodes count in `size`) and finished by
    _finish_raw()."""

    def __init__(self, modbus_tcp: bool, budget: int = INDEX_MAX_BYTES) -> None:
        self.modbus_tcp = modbus_tcp
        self.budget = budget
        self.answers: dict[Any, _Answers] = {}      # request (bytes / (unit, pdu)) -> answers
        self.pats: list[bytes] = []                 # raw: the requests by their number
        self.goto: dict[int, int] = {}
        self.depth = array.array("i", [0])
        self.term = array.array("i", [-1])
        self.fail = array.array("i")
        self.dlink = array.array("i")
        self.grow = array.array("i")
        self._parent: Optional[array.array] = array.array("i", [0])   # (while it is built)
        self._byte: Optional[array.array] = array.array("B", [0])
        self.longest = 0
        self.first_bytes: Optional[re.Pattern] = None
        self.size = 0                               # estimated memory
        self.truncated = False
        self.first_ns: Optional[int] = None
        self.last_ns: Optional[int] = None
        self.first_no: Optional[int] = None         # (the first record's number)
        self.segment: Optional[int] = None          # ... and its segment

    def __len__(self) -> int:
        return len(self.answers)

    # ---- building
    def _new_nodes(self, pat: bytes) -> int:
        node, goto = 0, self.goto
        for i, b in enumerate(pat):
            nxt = goto.get(node << 8 | b)
            if nxt is None:
                return len(pat) - i
            node = nxt
        return 0

    def _insert(self, pat: bytes) -> None:
        node, goto, depth, term = 0, self.goto, self.depth, self.term
        parent, byte = self._parent, self._byte
        assert parent is not None and byte is not None  # noqa: S101 - (while it is built)
        for b in pat:
            k = node << 8 | b
            nxt = goto.get(k)
            if nxt is None:
                nxt = goto[k] = len(depth)
                depth.append(depth[node] + 1)
                term.append(-1)
                parent.append(node)
                byte.append(b)
            node = nxt
        term[node] = len(self.pats)
        self.pats.append(pat)
        self.longest = max(self.longest, len(pat))

    def _add(self, key: Any, answer: bytes) -> bool:
        known = self.answers.get(key)
        if known is not None:
            cost = known.cost(answer)
        else:
            cost = len(answer) + 3 * ENTRY_COST + RUN_COST
            if self.modbus_tcp:
                cost += len(key[1]) + 2 * ENTRY_COST
            else:
                cost += len(key) + 2 * ENTRY_COST + self._new_nodes(key) * NODE_COST
        if self.size + cost > self.budget:
            self.truncated = True
            return False
        self.size += cost
        if known is None:
            known = self.answers[key] = _Answers()
            if not self.modbus_tcp:
                self._insert(key)
        known.add(answer)
        return True

    def build(self, folder: str, spec: ReplaySpec,
              cancel: Optional[threading.Event] = None) -> "ReplyIndex":
        """Raises BuildCancelled once `cancel` is set (looked at every CHECK_EVERY
        records); stops (truncated) after BUILD_MAX_S or SCAN_MAX_BYTES of traffic."""
        with _reader(folder) as reader:
            events = self._scan(reader.iter_events(spec.from_ns, spec.to_ns,
                                                   session=spec.session, types=_DATA_TYPES),
                                cancel)
            if self.modbus_tcp:
                self._pair_modbus(events)
            else:
                self._pair_raw(events)
            if self.first_no is not None:
                self.segment = _segment_of(reader, self.first_no)
        if not self.modbus_tcp:
            self._finish_raw()
        for answers in self.answers.values():
            answers.where = None
        return self

    def _scan(self, events: Any, cancel: Optional[threading.Event]) -> Any:
        deadline = time.monotonic() + BUILD_MAX_S
        scanned = 0
        for n, ev in enumerate(events):
            if not n % CHECK_EVERY:
                if cancel is not None and cancel.is_set():
                    raise BuildCancelled()
                if time.monotonic() > deadline:
                    self.truncated = True
                    return
            scanned += len(ev.data or b"")
            if scanned > SCAN_MAX_BYTES:
                self.truncated = True
                return
            yield ev

    def _pair_raw(self, events: Any) -> None:
        join, gap = int(REQUEST_JOIN_S * 1e9), int(ANSWER_GAP_S * 1e9)
        req = bytearray()
        last_chunk = b""
        req_sid: Optional[int] = None
        req_ts = 0
        req_bad = False
        ans = bytearray()
        ans_ts: Optional[int] = None

        def commit() -> bool:
            if req and not req_bad and ans:
                if not self._add(bytes(req), bytes(ans)):
                    return False
                if last_chunk != bytes(req):   # (the last chunk alone too: see the docstring)
                    self._add(last_chunk, bytes(ans))
            return True

        for ev in events:
            side, data = _device_side(ev), ev.data
            if side is None or not data:
                continue
            if self.first_ns is None:
                self.first_ns, self.first_no = ev.ts, ev.no
            self.last_ns = ev.ts
            if not side:
                if ans_ts is not None or ev.sid != req_sid or ev.ts - req_ts > join:
                    if not commit():
                        return
                    req, req_bad, ans, ans_ts = bytearray(), False, bytearray(), None
                if len(req) + len(data) > REQUEST_MAX:
                    req_bad = True
                else:
                    req += data
                last_chunk, req_sid, req_ts = data, ev.sid, ev.ts
            elif req and not req_bad and not (ev.meta and ev.meta.get("dropped")):
                if ans_ts is not None and ev.ts - ans_ts > gap:  # (output on its own)
                    if not commit():
                        return
                    req, req_bad, ans, ans_ts = bytearray(), False, bytearray(), None
                    continue
                ans += data[:max(0, ANSWER_MAX - len(ans))]
                ans_ts = ev.ts
        commit()

    def _pair_modbus(self, events: Any) -> None:
        # The gateway puts one transaction at a time on the bus and records a late reply
        # as dropped: only the last request can be answered. So one request is waiting at a
        # time ((session, tid, key)); a reply of that session and transaction answers it.
        waiting: Optional[tuple[int, Any, tuple]] = None
        for ev in events:
            if ev.type not in (R.TO_DEVICE, R.FROM_DEVICE) or not ev.data:
                continue
            if self.first_ns is None:
                self.first_ns, self.first_no = ev.ts, ev.no
            self.last_ns = ev.ts
            meta = ev.meta or {}
            try:
                unit, pdu = modbus.rtu_unwrap(ev.data)
            except ValueError:
                continue
            if ev.type == R.TO_DEVICE:
                given = meta.get("unit")
                waiting = (ev.sid, meta.get("tid"),
                           (given if isinstance(given, int) else unit, pdu))
            elif not meta.get("dropped") and waiting is not None and \
                    waiting[0] == ev.sid and waiting[1] == meta.get("tid"):
                key, waiting = waiting[2], None
                if not self._add(key, pdu):
                    return

    def _finish_raw(self) -> None:
        goto, depth, term = self.goto, self.depth, self.term
        parent, byte = self._parent, self._byte
        assert parent is not None and byte is not None  # noqa: S101 - (once)
        n = len(depth)
        fail = self.fail = array.array("i", bytes(4 * n))
        dlink = self.dlink = array.array("i", bytes(4 * n))
        grow = self.grow = array.array("i", bytes(4 * n))
        parents = array.array("B", bytes(n))   # (has a child)
        for k in goto:
            parents[k >> 8] = 1
        # the nodes by depth (a counting sort: a node's fail is found from its parent's,
        # which is shallower)
        starts = array.array("i", bytes(4 * (self.longest + 2)))
        for d in depth:
            starts[d + 1] += 1
        for d in range(1, len(starts)):
            starts[d] += starts[d - 1]
        order = array.array("i", bytes(4 * n))
        for node in range(n):
            d = depth[node]
            order[starts[d]] = node
            starts[d] += 1
        for child in order:
            if not child:
                continue
            up, b = parent[child], byte[child]
            f = 0
            if up:
                f = fail[up]
                while f and (f << 8 | b) not in goto:
                    f = fail[f]
                f = goto.get(f << 8 | b, 0)
            fail[child] = f
            dlink[child] = f if term[f] >= 0 else dlink[f]
            grow[child] = child if parents[child] else grow[f]
        self._parent = self._byte = None
        firsts = sorted(k & 0xFF for k in goto if not k >> 8)
        if firsts:
            self.first_bytes = re.compile(b"[" + b"".join(
                re.escape(bytes((b,))) for b in firsts) + b"]")


class _Matcher:
    """A reply-mode client's bytes as they come (raw lines): the index's automaton runs over
    every byte once (Aho-Corasick), and each place is decided once no recorded request
    that starts there can still grow: at the first place not taken yet, the longest
    recorded request that starts there is answered (and its bytes taken), a place where
    none starts is skipped. Linear in what the client sends: a byte costs one transition
    (amortized) and at most OUTPUTS_MAX looks at the requests that end there."""

    __slots__ = ("index", "state", "pos", "cursor", "found", "unmatched")

    def __init__(self, index: ReplyIndex) -> None:
        self.index = index
        self.state = 0
        self.pos = 0                    # bytes taken in all
        self.cursor = 0                 # the first place not decided yet
        self.found: dict[int, int] = {}  # place -> the longest request found to start there
        self.unmatched = 0              # bytes no request took

    @property
    def waiting(self) -> bool:
        """A request that starts in what came may still grow (more of it may come)."""
        return self.cursor < self.pos

    def feed(self, data: bytes, out: list[int]) -> None:
        """The client's next bytes: the numbers of the requests to answer go to `out`."""
        ix = self.index
        goto, fail, depth, term, dlink, grow = ix.goto, ix.fail, ix.depth, ix.term, \
            ix.dlink, ix.grow
        first = ix.first_bytes
        state, pos, cursor, found = self.state, self.pos, self.cursor, self.found
        i, n = 0, len(data)
        while i < n:
            if not state:   # (nothing pending: on to where a request can begin, in one step)
                m = first.search(data, i) if first is not None else None
                j = m.start() if m is not None else n
                if j > i:
                    self.unmatched += j - i
                    pos += j - i
                    cursor = pos
                    i = j
                    continue
            b = data[i]
            while state and (state << 8 | b) not in goto:
                state = fail[state]
            state = goto.get(state << 8 | b, 0)
            # the requests that end here, the longest first: each the longest known so
            # far that starts at its place
            v = state if term[state] >= 0 else dlink[state]
            looked = 0
            while v and looked < OUTPUTS_MAX:
                s = pos - depth[v] + 1
                if s >= cursor:
                    found[s] = term[v]
                v = dlink[v]
                looked += 1
            pos += 1
            i += 1
            # (a place before where a request may still grow is decided: a request that
            # is complete and can't grow is answered at once)
            # (what starts before the first place not decided is of no use any more: the
            # state is cut to what starts there or later, so a taken request's tail never
            # holds the next one back, and the looks go to requests that may still count;
            # each cut makes the state shallower: amortized, as the fail links are)
            while True:
                cursor = self._decide(pos - depth[grow[state]], cursor, out)
                if not state or pos - depth[state] >= cursor:
                    break
                while state and pos - depth[state] < cursor:
                    state = fail[state]
        self.state, self.pos, self.cursor = state, pos, cursor

    def _decide(self, upto: int, cursor: int, out: list[int]) -> int:
        """Decide the places before `upto` (no request that starts there can grow)."""
        found, pats = self.found, self.index.pats
        while cursor < upto:
            pid = found.pop(cursor, None)
            if pid is None:
                self.unmatched += 1
                cursor += 1
                continue
            out.append(pid)
            end = cursor + len(pats[pid])
            if found:
                for s in range(cursor + 1, end):
                    found.pop(s, None)
            cursor = end
        return cursor

    def finish(self, out: list[int]) -> None:
        """What waits for more is taken as it is (REQUEST_GAP_S passed, the client is
        done sending): decided now, and matching starts afresh."""
        self.cursor = self._decide(self.pos, self.cursor, out)
        self.state = 0
        self.found.clear()


# ---------------------------------------------------------------------------- binding
@dataclass
class Binding:
    """Where a replay listens: hosts, the allow-list test (None: everyone, loopback only),
    the TLS context, the address shown, and what it was decided from (fingerprint: a change
    of it ends the replay)."""
    hosts: list[str]
    allowed: Any
    ssl: Any
    shown: str
    local: bool
    fingerprint: tuple


def _listens(m: MappingConfig) -> bool:
    """Does the mapping listen itself (an enabled TCP server; an enabled UDP mapping without
    a fixed reply address)? A disabled one does not: its replay is local like a connect-out
    mapping's (so editing a mapping into a disabled server gives no network port)."""
    net = m.network
    if m.kind != "net" or not m.enabled:
        return False
    if net.mode == "server":
        return True
    if net.mode == "udp":
        try:
            return udp_peer_address(net) is None
        except ValueError:
            return False
    return False


def _net_print(net: NetworkSettings) -> tuple:
    return (net.mode, net.bind_ip, net.both_families, tuple(net.allowed_client_ips or ()),
            bool(net.tls), net.tls_cert, net.tls_key, net.tls_client_ca,
            net.udp_peer_host, net.udp_peer_port)


def _tls(m: Optional[MappingConfig]) -> bool:
    return m is not None and m.kind == "net" and m.network.mode == "server" and \
        bool(m.network.tls)


def _tls_print(m: Optional[MappingConfig]) -> tuple:
    if not _tls(m):
        return ()
    assert m is not None  # noqa: S101 - (_tls)
    net = m.network
    return (net.tls_cert, net.tls_key, net.tls_client_ca)


def _server_ssl(net: Any) -> Any:
    """server_ssl(net), its TLS files' TlsFileError (a ValueError) as the ConfigError that
    binding()'s callers refuse the replay with (as an edit's check_tls_files says it)."""
    try:
        return server_ssl(net)
    except TlsFileError as e:
        raise ConfigError(tls_file_message(e)) from None


def binding(m: Optional[MappingConfig], spec: ReplaySpec) -> Binding:
    """See the module docstring. Raises ConfigError (TLS files that can't be used)."""
    exists = m is not None
    if spec.bind:   # (a TLS server mapping's replay keeps its TLS)
        nets = parse_nets(spec.allowed)
        ssl = _server_ssl(m.network) if m is not None and _tls(m) else None
        return Binding([spec.bind], lambda ip: ip_in_nets(ip, nets), ssl, spec.bind, False,
                       ("explicit", exists, _tls_print(m)))
    if m is not None and _listens(m):
        net = m.network
        policy = AccessPolicy(net)
        ssl = _server_ssl(net) if net.mode == "server" else None
        return Binding(netguard.listen_hosts(net), policy.allowed, ssl,
                       "*" if net.both_families else net.bind_ip, False,
                       ("mapping", _net_print(net)))
    return Binding(["127.0.0.1"], None, None, "127.0.0.1", True, ("local", exists))


def _fingerprint(m: Optional[MappingConfig], spec: ReplaySpec) -> tuple:
    if spec.bind:
        return ("explicit", m is not None, _tls_print(m))
    if m is not None and _listens(m):
        return ("mapping", _net_print(m.network))
    return ("local", m is not None)


# ---------------------------------------------------------------------------- the job
class _Client:
    """A client of a replay. `done_sending`: it closed its sending side (a half-close, as
    `nc -N` and `socat -u` do, or its whole connection: told apart only by the next write);
    a timed client goes on getting the stream then. It counts against the replay's max
    connections while it streams (a write went through since: `wrote` after `done_at`);
    one that got nothing for the idle time since is let go (a client gone in a gap)."""

    __slots__ = ("writer", "peer", "sent", "position", "batch", "loops", "done_sending",
                 "lost", "done_at", "wrote")

    def __init__(self, writer: asyncio.StreamWriter, peer: str) -> None:
        self.writer, self.peer = writer, peer
        self.sent = 0
        self.position: Optional[int] = None
        self.batch: Optional[_Batch] = None     # (timed: the one being played)
        self.loops = 0
        self.done_sending = False
        self.lost: Optional[asyncio.Future] = None   # (timed: done when the connection is)
        self.done_at = 0.0          # (time.monotonic() of done_sending)
        self.wrote = 0.0            # (... of the last write that went through)

    @property
    def counted(self) -> bool:
        """Does it hold one of the max connections (it sends, or it streams)?"""
        return not self.done_sending or self.wrote > self.done_at

    def abort(self) -> None:
        with contextlib.suppress(Exception):
            self.writer.transport.abort()


class ReplayJob:
    """One replay: its port, clients and progress (see the module docstring)."""

    def __init__(self, manager: "ReplayManager", spec: ReplaySpec,
                 mapping: Optional[MappingConfig], user: str, *, name: str = "",
                 modbus_tcp: bool = False, index: Optional[ReplyIndex] = None,
                 span: Optional[_Span] = None, last_no: Optional[int] = None,
                 reserved: int = 0) -> None:
        """`mapping`: None for a deleted mapping's history (`name`: its label, `modbus_tcp`:
        it was a Modbus gateway). `last_no`: as _Source's. `reserved`: the memory counted for it in the manager's
        budget (its index), given back at its end."""
        self.id = secrets.token_hex(8)
        self.manager = manager
        self.spec = spec
        self.mapping_id = spec.key[2:]
        self.name = mapping.name if mapping is not None else (name or self.mapping_id)
        self.deleted = mapping is None
        self.user = user
        self.folder = os.path.join(manager.state.history.folder, spec.key) if \
            getattr(manager.state, "history", None) is not None else ""
        self.index = index
        self.span = span = span or _Span()
        self.first_ns, self.end_ns = span.first, span.last
        # the segment that holds the start of what is played, and the store's oldest time
        # when the segments kept were last looked at (_trimmed)
        self._segment = index.segment if index is not None else span.segment
        self._oldest: Optional[int] = None
        self._reserved = reserved
        self.source = _Source(self.folder, spec, manager, last_no) if \
            spec.mode == "timed" else None
        self.recorded = {"requests": len(index) if index is not None else None,
                         "bytes": index.size if index is not None else None,
                         "truncated": bool(index is not None and index.truncated),
                         "first": index.first_ns if index is not None else span.first,
                         "last": index.last_ns if index is not None else span.last}
        self.started = time.time()
        self.ended: Optional[float] = None
        self.why = ""                       # why it ended
        self.state = "starting"             # starting | running | ended
        self.port = 0
        self.address = ""
        self.clients: set[_Client] = set()
        self.served = 0                     # clients served in all
        self.sent = 0                       # bytes sent to clients
        self.answered = 0                   # reply mode: requests answered
        self.unmatched = 0                  # reply mode: bytes no request matched
        self.loops = 0                      # timed: plays finished
        self.reached: Optional[float] = None    # timed: the furthest a client got (0..1)
        self._server: Optional[netguard.Listener] = None
        self._task: Optional[asyncio.Task] = None
        self._idle_since = time.monotonic()
        self._deadline = time.monotonic() + spec.max_s
        self._end_lock = asyncio.Lock()
        if mapping is not None:
            modbus_tcp = mapping.kind == "net" and mapping.network.protocol == "modbus"
        self.modbus_tcp = modbus_tcp and spec.mode == "reply"
        self._unit_map = modbus_unit_map(mapping.options) if (
            self.modbus_tcp and mapping is not None) else {}
        self.binding = binding(mapping, spec)
        self.local = self.binding.local
        self._max_clients = CLIENTS_MAX if mapping is None or spec.bind else \
            max(1, min(int(mapping.network.max_connections or 1), CLIENTS_MAX))
        self._next: dict[Any, tuple[int, int]] = {}   # answers given: (run, in it)

    # ---- life
    async def open(self) -> None:
        """Bind the port (raises ReplayRefused("port")) and begin watching for the end."""
        b = self.binding
        port = self.spec.port
        wanted = getattr(self.manager, "port_wanted", None)   # (a stand-in has none)
        # (Windows gives free ports in their order: those of all mappings may be next)
        last = 4 + (len(self.manager.state.config.mappings) if wanted is not None else 0)
        for attempt in range(last + 1):
            try_port = port or (_free_port() if len(b.hosts) > 1 else 0)
            try:
                self._server = await netguard.start_server(
                    self._on_client, b.hosts, try_port, ssl=b.ssl, allowed=b.allowed,
                    log=self.manager.log)
            except netguard.BindError as e:
                if port or attempt >= 4:
                    raise ReplayRefused("port", _("The port can't be opened: {0}").format(
                        e)) from None
                continue
            got = self._server.sockets[0].getsockname()[1]
            if port or attempt == last or wanted is None or not wanted(got):
                break
            # (any free port: not one a mapping that is not running now is set to, which
            # would end this replay as soon as it was noticed)
            self._server.close()
            self._server = None
        assert self._server is not None  # noqa: S101 - (the loop breaks or raises)
        self.port = self._server.sockets[0].getsockname()[1]
        self.address = host_port(b.shown, self.port)
        self.state = "running"
        self._idle_since = time.monotonic()
        self._task = asyncio.create_task(self._watch(), name=f"replay:{self.id}")

    async def end(self, why: str, user: str = "") -> bool:
        """Close the port and the clients; False when it had ended already."""
        async with self._end_lock:
            if self.state == "ended":
                return False
            self.state, self.why, self.ended = "ended", why, time.time()
        if self._server is not None:
            self._server.close()
        for c in list(self.clients):
            c.abort()
        task = self._task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 5)
        self.index = None            # (a finished job keeps its summary only)
        self._next.clear()
        self.manager.release(self._reserved)
        self._reserved = 0
        if self.source is not None:
            self.source.drop()
            with contextlib.suppress(Exception):
                self.source.close_reader()   # (a folder's reader: nothing to wait for)
        # (the line's events say nothing of the port: viewers read them; the audit log has it)
        mapping_event(self.manager.state, self.mapping_id, "replay-end", user, job=self.id,
                      why=why, clients=self.served, bytes=self.sent)
        self.manager.ended(self, user)
        return True

    async def _watch(self) -> None:
        while self.state == "running":
            await asyncio.sleep(1.0)
            why = self._over()
            if why:
                await self.end(why)
                return

    def _over(self) -> str:
        """Why the job ends now ("" while it goes on)."""
        now = time.monotonic()
        if now >= self._deadline:
            return "time limit"
        for c in list(self.clients):   # (done sending, and nothing went to it since)
            if c.done_sending and c.wrote <= c.done_at and \
                    now - c.done_at >= self.spec.idle_s:
                c.abort()
        if not self.clients and now - self._idle_since >= self.spec.idle_s:
            return "idle"
        if self._trimmed():
            return "history trimmed"
        cfg = self.manager.state.config
        m = cfg.get_mapping(self.mapping_id)
        if not self.deleted and m is None:
            return "mapping deleted"
        if _fingerprint(m, self.spec) != self.binding.fingerprint:
            return "mapping changed"
        for other in cfg.mappings:
            if other.enabled and other.kind == "net" and other.network.mode == "server" and \
                    other.network.port == self.port:
                return "port taken by a mapping"
        return ""

    def forget(self, why: str) -> None:
        """Stop serving now (no await: from a callback before a clear): the port closed,
        the clients let go, what it keeps in memory dropped; end(why) follows in a task."""
        if self.state == "ended":
            return
        if self._server is not None:
            self._server.close()
        for c in list(self.clients):
            c.abort()
        self.index = None
        self._next.clear()
        self.manager.release(self._reserved)
        self._reserved = 0
        if self.source is not None:
            self.source.drop()
        with contextlib.suppress(RuntimeError):   # (no loop: the watch ends it)
            asyncio.get_running_loop().create_task(self.end(why),
                                                   name=f"replay-end:{self.id}")

    def _trimmed(self) -> bool:
        """Has the line's history dropped the start of what this replay plays (a smaller
        size, or the history going round)? What it keeps in memory must not outlive it. By
        its segment, not by times: records dated later may be older (the clock was set
        back). The manifest is read when the oldest time kept has changed only."""
        history = getattr(self.manager.state, "history", None)
        store = history.store(self.spec.key) if history is not None else None
        first = self.first_ns if self.index is None else self.index.first_ns
        if store is None or first is None:
            return False
        oldest = store.usage().get("oldest")
        if oldest is None or oldest == self._oldest:
            return False
        if self._segment is not None:
            with contextlib.suppress(OSError):
                manifest = read_manifest(self.folder)
                if manifest is not None:
                    self._oldest = oldest
                    return manifest["anchor_seq"] > self._segment
        return oldest > first

    # ---- clients
    async def _on_client(self, reader: asyncio.StreamReader,
                         writer: asyncio.StreamWriter) -> None:
        ip, port = netguard.peer_address(writer)
        label = netguard.client_label(ip, port)
        allowed = self.binding.allowed
        active = sum(1 for c in self.clients if c.counted)
        if self.state != "running" or active >= self._max_clients or \
                len(self.clients) >= 2 * CLIENTS_MAX or (allowed is not None and
                                                         not allowed(ip)):
            writer.close()
            return
        client = _Client(writer, label)
        self.clients.add(client)
        self.served += 1
        self.manager.log(f"{self.id}: client {label}")
        # (its address stays out of the line's events, as the port does: viewers read them)
        mapping_event(self.manager.state, self.mapping_id, "replay-client", job=self.id,
                      clients=len(self.clients))
        try:
            if self.spec.mode == "timed":
                await self._play(client, reader)
            elif self.modbus_tcp:
                await self._answer_modbus(client, reader)
            else:
                await self._answer(client, reader)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.clients.discard(client)
            got = self.progress(client)
            if got is not None:
                self.reached = max(self.reached or 0.0, got)
            if not self.clients:
                self._idle_since = time.monotonic()
            with contextlib.suppress(Exception):
                writer.close()

    def _write(self, client: _Client, data: bytes) -> None:
        client.writer.write(data)
        client.sent += len(data)
        self.sent += len(data)

    async def _play(self, client: _Client, reader: asyncio.StreamReader) -> None:
        source = self.source
        if source is None:
            return
        listening = asyncio.ensure_future(self._listen(client, reader))
        client.lost = asyncio.ensure_future(client.writer.wait_closed())
        loop = asyncio.get_running_loop()
        speed = self.spec.speed
        try:
            while True:
                start = loop.time()
                first: Optional[int] = None
                out: list[bytes] = []       # (what is due now goes in one write)
                pending = 0
                async for batch in source.batches():
                    client.batch = batch
                    for ts, data in batch:
                        if client.writer.is_closing():
                            return
                        if first is None:   # (the schedule starts with the first record)
                            first, start = ts, loop.time()
                        if speed:
                            # (records due within SLICE_S go together: one wake-up of the
                            # loop and one write per slice, not per recorded chunk)
                            wait = start + max(0, ts - first) / 1e9 / speed - loop.time()
                            if wait > SLICE_S:
                                if out:
                                    await self._send(client, out)
                                    out, pending = [], 0
                                if await self._pause(client, wait):
                                    return
                        out.append(data)
                        pending += len(data)
                        client.position = ts
                        if pending >= YIELD_BYTES:  # (always yields, and backpressure)
                            await self._send(client, out)
                            out, pending = [], 0
                            await asyncio.sleep(0)
                    if out:
                        await self._send(client, out)
                        out, pending = [], 0
                    await asyncio.sleep(0)
                client.loops += 1
                self.loops += 1
                self.reached = 1.0
                if not self.spec.loop:
                    break
                if await self._pause(client, max(0.0, start + LOOP_PASS_MIN_S - loop.time())):
                    return
            # played: the connection stays until the client closes it
            while not client.writer.is_closing() and not client.done_sending:
                await self._pause(client, 1.0)
        finally:
            for task in (listening, client.lost):
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task

    async def _send(self, client: _Client, out: list[bytes]) -> None:
        """What is due, in one write; then the client takes it (backpressure)."""
        self._write(client, out[0] if len(out) == 1 else b"".join(out))
        await client.writer.drain()
        client.wrote = time.monotonic()

    async def _listen(self, client: _Client, reader: asyncio.StreamReader) -> None:
        """A timed client: what it sends is dropped; its end of sending is noted."""
        with contextlib.suppress(Exception):
            while await reader.read(CHUNK):
                pass
        client.done_at = time.monotonic()
        client.done_sending = True

    @staticmethod
    async def _pause(client: _Client, seconds: float) -> bool:
        """Wait `seconds` (also 0: a yield), with plain sleeps (one timer each, at most a
        second long); True when the connection is lost meanwhile (a client that only
        stopped sending is not gone: the next write tells)."""
        loop = asyncio.get_running_loop()
        end = loop.time() + seconds
        while True:
            if client.writer.is_closing() or client.lost is None or client.lost.done():
                return True
            left = end - loop.time()
            if left <= 0:
                return False
            await asyncio.sleep(min(left, 1.0))

    async def _answer(self, client: _Client, reader: asyncio.StreamReader) -> None:
        index = self.index
        if index is None:
            return
        matcher = _Matcher(index)
        pats = index.pats
        while True:
            final = done = False
            try:
                data = await asyncio.wait_for(reader.read(CHUNK),
                                              REQUEST_GAP_S if matcher.waiting else None)
            except asyncio.TimeoutError:
                data, final = b"", True   # (what waits for more is taken as it is)
            else:
                done = final = not data
            before = matcher.unmatched
            hits: list[int] = []
            if data:
                matcher.feed(data, hits)
            if final:
                matcher.finish(hits)
            self.unmatched += matcher.unmatched - before
            transport = client.writer.transport
            for k, pid in enumerate(hits):   # (the client takes what was written before
                # more is: a short request with a long answer sent many times in one read
                # can't fill memory; after a long answer, a full buffer, every 64 answers:
                # a TLS transport's own buffer does not show what waits under it)
                answer = self._pick(pats[pid])
                self._write(client, answer)
                self.answered += 1
                if len(answer) >= DRAIN_ANSWER or k & 63 == 63 or \
                        transport.get_write_buffer_size() >= YIELD_BYTES:
                    await client.writer.drain()
            await client.writer.drain()
            if done or matcher.unmatched >= UNMATCHED_MAX:
                return  # (done sending; or one that sends what was never recorded: let go)
            await asyncio.sleep(0)

    async def _answer_modbus(self, client: _Client, reader: asyncio.StreamReader) -> None:
        index = self.index
        if index is None:
            return
        buf = bytearray()
        while True:
            data = await reader.read(CHUNK)
            if not data:
                return
            buf += data
            while True:
                try:
                    frame = modbus.take_tcp_adu(buf)
                except ValueError:
                    return  # (not Modbus/TCP: as the gateway, the connection ends)
                if frame is None:
                    break
                txn, unit, pdu = frame
                key = (unit, pdu)
                if key not in index.answers:
                    key = (self._unit_map.get(unit, unit), pdu)
                if key in index.answers:
                    rpdu = self._pick(key)
                    self.answered += 1
                elif unit == modbus.BROADCAST:
                    # (as the gateway: a write's echo, what each slave would answer it;
                    # nothing answers a broadcast read)
                    rpdu = modbus.broadcast_reply(pdu) or modbus.exception_pdu(
                        pdu[0] if pdu else 0, modbus.GATEWAY_TARGET_FAILED)
                else:
                    rpdu = modbus.exception_pdu(pdu[0] if pdu else 0,
                                                modbus.GATEWAY_TARGET_FAILED)
                    self.unmatched += len(pdu)
                self._write(client, modbus.build_tcp_adu(txn, unit, rpdu))
                if client.writer.transport.get_write_buffer_size() >= YIELD_BYTES:
                    await client.writer.drain()
            await client.writer.drain()
            await asyncio.sleep(0)

    def _pick(self, key: Any) -> bytes:
        """The next recorded answer to a request (in the recorded order, round and round)."""
        answers = self.index.answers.get(key) if self.index is not None else None
        if answers is None or not answers.idx:
            return b""
        run, k = self._next.get(key, (0, 0))
        out = answers.unique[answers.idx[run]]
        k += 1
        if k >= answers.runs[run]:
            run, k = (run + 1) % len(answers.idx), 0
        self._next[key] = (run, k)
        return out

    # ---- what the pages and the REST API show
    def progress(self, client: _Client) -> Optional[float]:
        if self.spec.mode != "timed":
            return None
        first, end = self.first_ns, self.end_ns
        if client.position is None or first is None:
            return 0.0
        a, b, batch = self.span.first_no, self.span.last_no, client.batch
        if batch is not None and batch.last is not None and a is not None and \
                b is not None and b > a and (batch.stepped or not end or end <= first):
            # (the clock was set within the range: by the records played, not the times)
            return max(0.0, min(1.0, (batch.last - a) / (b - a)))
        if not end or end <= first:
            return 1.0
        return max(0.0, min(1.0, (client.position - first) / (end - first)))

    def to_dict(self, content: bool = True) -> dict[str, Any]:
        """The job as JSON; without `content` (a viewer) no port or address (the port gives
        the recorded traffic to whoever may connect)."""
        s = self.spec
        clients = list(self.clients)
        progs = [self.progress(c) for c in clients]
        players = [{"peer": c.peer, "sent": c.sent, "loops": c.loops,
                    "sending": not c.done_sending,
                    "progress": p} for c, p in zip(clients, progs, strict=True)]
        out = {"id": self.id, "kind": "replay", "line": s.key, "mapping_id": self.mapping_id,
               "deleted": self.deleted, "name": self.name, "state": self.state,
               "why": self.why, "user": self.user, "mode": s.mode, "speed": s.speed,
               "loop": s.loop, "from": s.from_ns, "to": s.to_ns, "session": s.session,
               "port": self.port, "address": self.address, "local": self.local,
               "explicit": bool(s.bind), "modbus_tcp": self.modbus_tcp,
               "started": self.started, "ended": self.ended,
               "closes_at": None if self.state == "ended" else self.started + s.max_s,
               "idle_s": s.idle_s, "clients": len(self.clients), "served": self.served,
               "sent": self.sent, "answered": self.answered, "unmatched": self.unmatched,
               "loops": self.loops, "players": players, "recorded": dict(self.recorded),
               "progress": max((x for x in [*progs, self.reached] if x is not None),
                               default=0.0) if s.mode == "timed" else None}
        if not content:
            out.update(port=None, address=None, players=[
                {k: v for k, v in p.items() if k != "peer"} for p in players])
        return out


def _free_port() -> int:
    """A port free on IPv4 and IPv6 alike right now, for a listener on both wildcards (a
    port 0 there would give each its own)."""
    if socket.has_ipv6:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
                with contextlib.suppress(OSError, AttributeError):
                    s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                s.bind(("::", 0))
                return int(s.getsockname()[1])
        except OSError:  # (IPv6 switched off on this host)
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # (a probe for a free port, closed at once; on the loopback: one taken on another
        # address makes the bind fail, and open() tries another)
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _gone_line(folder: str) -> tuple[str, bool]:
    """A deleted mapping's history: its label (manifest.json), and whether it was a Modbus
    gateway (its sessions were Modbus/TCP masters). Blocking."""
    with _reader(folder) as reader:
        label = str((reader.manifest() or {}).get("label") or "")
        infos = reader.segments()   # (one session at a time: a line may have very many)
        modbus = any((reader.session(sid, infos) or {}).get("kind") == "modbus-tcp"
                     for sid in reader._sids(infos, None))
    return label, modbus


# ---------------------------------------------------------------------------- the manager
class ReplayManager:
    """The replays of an AppState (state.replays); see the module docstring."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.jobs: dict[str, ReplayJob] = {}
        self.finished: collections.deque = collections.deque(maxlen=FINISHED_KEPT)
        self._starting = 0      # starts under way (they hold a place under REPLAYS_MAX)
        self.memory = 0         # of MEMORY_MAX: the replays' indexes and timed caches
        self._builds: dict[threading.Event, str] = {}   # indexes being built: their line
        history = getattr(state, "history", None)
        if history is not None and isinstance(getattr(history, "on_clear", None), list):
            history.on_clear.append(self.history_cleared)

    def history_cleared(self, key: str, why: str) -> None:
        """A line's history is about to be cleared or deleted (HistoryManager.on_clear,
        `why` "cleared" | "deleted"; whatever deletes a line's history some other way calls
        it too): at once, its replays stop serving (port closed, clients let go, their
        caches and indexes dropped) and an index being built for it is given up; each job
        then ends ("history cleared" / "history deleted") in a task of its own."""
        reason = {"cleared": "history cleared", "deleted": "history deleted"}.get(why, why)
        for cancel, line in list(self._builds.items()):
            if line == key:
                cancel.set()
        for job in self.running():
            if job.spec.key == key:
                job.forget(reason)

    def log(self, msg: str) -> None:
        self.state.log(f"replay: {msg}")

    # ---- the memory budget (on the event loop's thread, also from a timed replay's reads)
    def free(self) -> int:
        return max(0, MEMORY_MAX - self.memory)

    def reserve(self, n: int) -> bool:
        if self.memory + n > MEMORY_MAX:
            return False
        self.memory += n
        return True

    def release(self, n: int) -> None:
        self.memory = max(0, self.memory - n)

    def running(self) -> list[ReplayJob]:
        return [j for j in self.jobs.values() if j.state != "ended"]

    def get(self, jid: str) -> Optional[ReplayJob]:
        job = self.jobs.get(jid)
        if job is not None:
            return job
        return next((j for j in self.finished if j.id == jid), None)

    def list(self, key: Optional[str] = None, content: bool = True) -> list[dict[str, Any]]:
        """The jobs running and the last FINISHED_KEPT finished, newest first."""
        jobs = list(self.jobs.values()) + [j for j in self.finished if j.id not in self.jobs]
        return [j.to_dict(content) for j in sorted(jobs, key=lambda j: -j.started)
                if key is None or j.spec.key == key]

    def _mapping(self, key: str) -> Optional[MappingConfig]:
        """The mapping of a line key; None for a deleted mapping's history (still on disk).
        Raises ReplayRefused for a key that is no mapping's, or has no history."""
        if not key.startswith("m-"):
            raise ReplayRefused("invalid", _("Only the history of a mapping can be replayed "
                                             "as a virtual device."))
        m = self.state.config.get_mapping(key[2:])
        if m is None and not self.state.history.exists(key):
            raise ReplayRefused("not_found", _("There is no mapping with the traffic history "
                                               "key {0}.").format(key))
        return m

    def port_wanted(self, port: int) -> bool:
        """Is `port` an enabled server mapping's (which takes it once it runs)?"""
        return any(m.enabled and m.kind == "net" and m.network.mode == "server" and
                   m.network.port == port for m in self.state.config.mappings)

    def _check_port(self, port: int, hosts: Sequence[str]) -> None:
        """A port asked for: not one of ser2netweb's own listeners (the web UI, a port pool,
        a CAN bus's services), nor another mapping's or replay's."""
        if not port:
            return
        cfg = self.state.config
        _ip, ui_port, _tls = self.state.admin_serving()
        if port == ui_port:
            raise ReplayRefused("port", _("Port {0} is the web UI's.").format(port))
        for host in hosts:
            probe_m = MappingConfig.from_dict({"name": "replay", "network": {
                "mode": "server", "bind_ip": host, "port": port}})
            if clash := cfg.own_port_conflict(probe_m):
                raise ReplayRefused("port", clash)
        for other in cfg.mappings:
            if other.kind == "net" and other.network.listens and other.network.port == port:
                raise ReplayRefused("port", _("Port {0} is the port of the mapping “{1}”.")
                                    .format(port, other.name))
        for job in self.running():
            if job.port == port:
                raise ReplayRefused("port", _("Port {0} is taken by another replay.")
                                    .format(port))

    async def start(self, spec: ReplaySpec, *, user: str = "", ip: str = "local",
                    admin: bool = False) -> ReplayJob:
        """Prepare what to play, open the port, record it. Raises ReplayRefused. `admin`:
        the caller may give an explicit bind address (spec.bind)."""
        if spec.bind and not admin:
            raise ReplayRefused("forbidden", _("Only an admin may give a replay its own bind "
                                               "address and allowed client IPs."))
        m = self._mapping(spec.key)
        # (a place under the limit, taken before the first await: starts at once can't
        # all pass the check)
        if len(self.running()) + self._starting >= REPLAYS_MAX:
            raise ReplayRefused("busy", _("{0} replays are running already: stop one "
                                          "first.").format(REPLAYS_MAX))
        self._starting += 1
        try:
            return await self._start(spec, m, user, ip)
        finally:
            self._starting -= 1

    async def _start(self, spec: ReplaySpec, m: Optional[MappingConfig], user: str,
                     ip: str) -> ReplayJob:
        try:
            hosts = binding(m, spec).hosts
        except ConfigError as e:  # (its TLS files)
            raise ReplayRefused("port", str(e)) from None
        self._check_port(spec.port, hosts)
        folder = os.path.join(self.state.history.folder, spec.key)
        flush = getattr(line_of(self.state, spec.key), "flush", None)
        if flush is not None:  # (the traffic its capture points hold)
            flush()
        store = self.state.history.store(spec.key)
        if store is not None:  # (what it collected in the last second too)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.wrap_future(store.flush()), 10)
        label, was_modbus = "", False
        if spec.mode == "reply" and self.free() < MEMORY_MIN:   # (timed: streams without)
            raise ReplayRefused("busy", _("The replays running take the memory set aside for "
                                          "them: stop one first."))
        # (the index's room is taken before it is built: starts at once can't overdraw it)
        budget = min(INDEX_MAX_BYTES, self.free()) if spec.mode == "reply" else 0
        self.reserve(budget)
        kept = 0
        try:
            try:
                if m is None:
                    label, was_modbus = await _off_loop(_gone_line, folder)
                modbus_tcp = was_modbus if m is None else (
                    m.kind == "net" and m.network.protocol == "modbus")
                index: Optional[ReplyIndex] = None
                span, last_no = _Span(), None
                if spec.mode == "reply":
                    index = await self._build(ReplyIndex(modbus_tcp, budget), folder, spec)
                    empty = not index.answers
                else:
                    span = await _off_loop(probe, folder, spec)
                    empty = span.first is None
                    if not empty and spec.to_ns is None:   # (what is played stays the same)
                        spec, last_no = dataclasses.replace(spec, to_ns=span.last), span.last_no
            except OSError as e:
                raise ReplayRefused("empty", _("The history can't be read: {0}").format(e)) \
                    from None
            if empty:
                raise ReplayRefused("empty", _("Nothing to replay: the history has no traffic "
                                               "of the device side there."))
            kept = index.size if index is not None else 0
            try:
                job = ReplayJob(self, spec, m, user, name=label, modbus_tcp=modbus_tcp,
                                index=index, span=span, last_no=last_no, reserved=kept)
            except ConfigError as e:  # (its TLS files)
                raise ReplayRefused("port", str(e)) from None
        except BaseException:
            kept = 0
            raise
        finally:
            self.release(budget - kept)
        try:
            await job.open()
        except BaseException:
            self.release(kept)
            raise
        self.jobs[job.id] = job
        what = (f"{job.name} ({spec.key}{', deleted' if job.deleted else ''}): {spec.mode}, "
                f"on {job.address}"
                + (f", allowed {', '.join(spec.allowed)}" if spec.bind else "")
                + (f", session {spec.session}" if spec.session is not None else ""))
        self.log(f"started {job.id}: {what}" + (f" by {user}" if user else ""))
        self.state.audit(ip, "replay_start", what, user=user)
        # (no port or address in the line's events: viewers read them; the audit log and
        # the jobs list for operators have them)
        mapping_event(self.state, job.mapping_id, "replay-start", user, job=job.id,
                      mode=spec.mode, speed=spec.speed, loop=spec.loop, local=job.local,
                      explicit=bool(spec.bind), session=spec.session, from_ns=spec.from_ns,
                      to_ns=spec.to_ns, requests=job.recorded["requests"],
                      truncated=job.recorded["truncated"])
        return job

    async def stop(self, jid: str, *, user: str = "", ip: str = "local") -> Optional[ReplayJob]:
        """Stop a replay (None: no such job); one that ended already is left as it is."""
        job = self.get(jid)
        if job is None:
            return None
        if await job.end("stopped", user):
            self.state.audit(ip, "replay_stop", f"{job.name} ({job.spec.key}): "
                             f"{job.address}", user=user)
        return job

    async def _build(self, index: ReplyIndex, folder: str, spec: ReplaySpec) -> ReplyIndex:
        """index.build() on the indexes' thread, given up when this start is (its request
        gone), when the line is cleared meanwhile, or at shutdown."""
        cancel = threading.Event()
        self._builds[cancel] = spec.key
        try:
            return await _build_off_loop(index.build, folder, spec, cancel)
        except asyncio.CancelledError:
            cancel.set()
            raise
        except BuildCancelled:
            raise ReplayRefused("empty", _("The history was cleared, or ser2netweb is "
                                           "stopping: nothing to replay.")) from None
        finally:
            self._builds.pop(cancel, None)

    def ended(self, job: ReplayJob, user: str) -> None:
        """A job's end (ReplayJob.end): kept in the finished list (its summary)."""
        self.jobs.pop(job.id, None)
        self.finished.append(job)
        self.log(f"ended {job.id} ({job.name}, {job.address}): {job.why}")
        if job.why not in ("stopped", "shutdown"):
            self.state.audit("local", "replay_end", f"{job.name} ({job.spec.key}): "
                             f"{job.address}, {job.why}")

    async def close(self) -> None:
        """At shutdown: every replay ends, and the index builds are given up (their thread
        is free at once: nothing keeps the process from ending)."""
        for cancel in list(self._builds):
            cancel.set()
        await asyncio.gather(*(j.end("shutdown") for j in self.running()),
                             return_exceptions=True)


__all__ = ["MODES", "REPLAYS_MAX", "REPLAY_MAX_S", "ReplayJob", "ReplayManager",
           "ReplayRefused", "ReplaySpec", "ReplyIndex", "binding", "parse_time", "probe"]
