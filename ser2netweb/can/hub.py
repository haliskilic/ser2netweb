"""One CAN bus shared by everybody who uses it: the adapter is read by one thread here, every
frame gets its sequence number once, and the sessions (web pages, API clients, network
services) get the frames they asked for; what they send goes through the TxScheduler.

Threads: the reader (opens the adapter, re-opens it when it is gone, adapter -> sessions),
the scheduler (sessions -> adapter, periodic jobs; scheduler.py), and the status thread
(the link twice a second, the rates once a second, lock expiry, the transmit audit). All
public methods are thread-safe. They return at once, except settings_set(), flush() and
bus_restart(), which wait for the adapter (up to about a second with the helper): call
those from a worker thread (asyncio.to_thread), not from the event loop.

Loss is never silent: the backend's drops (kernel socket overflow, adapter overrun) are
counted in the totals, and a LoopSink that has to drop frames for a slow reader says how
many, in order, with a `lost` event.

The traffic history (history.BusHistory, hub.history: given by CanManager before start())
gets every frame, every transmit result, the sessions and what happens to the bus; the
hub's threads only queue for it."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import threading
import time
from array import array
from collections import deque
from dataclasses import dataclass, field
from itertools import islice
from typing import Any, Callable, Collection, Iterator, Optional, Protocol

from .backend import (AdapterMissing, BackendError, BusSettings, CanBackend, LinkInfo,
                      NotPermitted, NotSupported, RawRx, make_backend)
from .config import (PERIODIC_MAX, CanBusConfig, ConfigError, allow_ids_ranges, hex_bytes,
                     id_allowed, segments_bitrate)
from .errors import (CAN_ERR_BUSOFF, CAN_ERR_RESTARTED, CLASS_NAMES, counters_fit,
                     reported_state, trusted_counters)
from .frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_TX, ORIGIN_BUS,
                    ORIGIN_LOCAL, Frame, TxRequest, fmt_id, frame_bits, parse_id, raw_dlc)
from .history import BusHistory
from .scheduler import (PERIOD_MAX_NS, PERIOD_MIN_NS, Pending, TxOutcome, TxScheduler,
                        frame_problem)
from .sim import settings_of

ROLE_RANK = {"viewer": 0, "operator": 1, "admin": 2}
LOCK_KINDS = ("tx", "config")
IDS_MAX = 8192            # identifiers the per-identifier table keeps (a fuzzer sends them all)
IDS_SLICE = 256           # ... of which ids() copies this many at a time
# who sends gets a can_send audit record at once, then one in this time with what was sent
# since: a script that sends a frame per call would push everything else out of the audit log
TX_AUDIT_S = 60.0
# an identifier counts as gone silent only after it came steadily (no pause of more than 3
# average periods) for this long: a request and its answer, or a short test run, stop
# without anything going missing
STEADY_MIN_NS = 10_000_000_000
BUS_OFF_LOG_S = 10.0     # a bus-off loop: one log line this often
# A controller leaves error passive (warning) by itself as its error counters fall: each
# frame of its own that is acknowledged takes one off the transmit counter, a received
# one brings the receive counter below 128 (one off below that). Some drivers report the
# way in but not the way out (kvaser_usb with a Leaf v3, which reports no counters):
# with no counters to read, this much clean traffic since the last error frame (own
# frames, received frames) means the controller is error active again.
RECOVERED_AFTER = {"error-passive": (128, 1), "error-warning": (32, 32)}


def recovered(link: LinkInfo, clean_tx: int, clean_rx: int, errors_seen: bool) -> LinkInfo:
    """`link`, error active when the driver still reports error passive / warning without
    counters but the traffic since the last error frame (`clean_tx` own frames
    acknowledged, `clean_rx` received) means it can't be any more. `errors_seen`: bus
    errors reach ser2netweb as error frames (berr-reporting), so none were missed."""
    need = RECOVERED_AFTER.get(link.state)
    if need is None or link.tec is not None or link.rec is not None or not errors_seen:
        return link
    if clean_tx < need[0] or clean_rx < need[1]:
        return link
    return dataclasses.replace(link, state="error-active",
                               detail={**link.detail, "reported_state": link.state})
STATUS_S = 0.5            # link info this often
RESTART_LATE_S = 10.0     # a restart the status told first: its error frame comes by then
# how long a change of the adapter waits for the frame it is taking right now (a call, the
# reader): usually microseconds, longer on a slow serial adapter
HAND_OVER_S, READER_HAND_OVER_S = 1.0, 0.2
# an adapter that fails this soon after it opened (a SocketCAN interface that is down opens,
# then reports ENETDOWN at once) is looked for again after reopen_s, not at once
QUICK_FAIL_S = 1.0
JOB_USER = "periodic"     # the user of the hub's own periodic list
# periodic frames the clients of a bus may have running together (each: PERIODIC_MAX)
CLIENT_JOBS_MAX = 1024
IDENTIFY_S, IDENTIFY_MAX_S = 5, 60   # how long the LED blinks: by default, at most (the helper's)


class HubError(Exception):
    """A refused call: `code` for programs (the refusal codes of the scheduler, plus
    bad-request, not-managed, not-permitted, not-supported, failed), the text for people."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


class FrameSink(Protocol):
    """Where a session's frames and events go. frames() is called by the hub's delivery
    (one thread at a time, mostly the reader) and must return fast: a slow consumer must
    buffer and drop on its own (LoopSink does); event() may come from any hub thread."""

    def frames(self, batch: list[Frame]) -> None: ...

    def event(self, kind: str, data: dict[str, Any]) -> None: ...


@dataclass(eq=False)
class Session:
    id: int                  # unique per hub, from 1
    kind: str                # web | api | native | socketcand | slcan | cannelloni | pcap | mqtt | job
    user: str                # account, token name, or the peer address for services without login
    role: str                # admin | operator | viewer
    peer: str                # "ip:port" or ""
    may_tx: bool             # after the service's own switch and the role
    want_own: bool = False   # this session's own echoes as frames too (monitors: True)
    want_errors: bool = True
    filters: tuple[tuple[int, int], ...] = ()   # (can_id, mask) pairs, OR-ed; () = every frame
    want_frames: bool = True   # False: events only
    rx_frames: int = 0
    rx_lost: int = 0
    tx_ok: int = 0
    tx_refused: int = 0
    tx_expired: int = 0
    tx_failed: int = 0
    sink: Optional[FrameSink] = field(default=None, repr=False)
    opened: float = field(default_factory=time.time)
    closed: bool = False
    sink_errors: int = 0     # calls of its sink that raised (logged the first time only)
    history_sid: int = 0     # its number in the bus's traffic history (0: none yet)

    def describe(self) -> dict[str, Any]:
        lost = getattr(self.sink, "lost", None)
        return {"id": self.id, "kind": self.kind, "user": self.user, "role": self.role,
                "peer": self.peer, "may_tx": self.may_tx, "want_own": self.want_own,
                "want_errors": self.want_errors,
                "filters": [[fid, mask] for fid, mask in self.filters],
                "rx_frames": self.rx_frames,
                "rx_lost": lost if isinstance(lost, int) else self.rx_lost,
                "tx_ok": self.tx_ok, "tx_refused": self.tx_refused,
                "tx_expired": self.tx_expired, "tx_failed": self.tx_failed,
                "sink_errors": self.sink_errors, "opened": self.opened,
                "history_sid": self.history_sid}


@dataclass
class Lock:
    kinds: tuple[str, ...]
    user: str
    until: float             # time.time()
    note: str = ""
    since: float = 0.0
    peer: str = ""

    def describe(self) -> dict[str, Any]:
        return {"kinds": list(self.kinds), "user": self.user, "until": self.until,
                "note": self.note, "since": self.since}


# ---------------------------------------------------------------------------- sinks
class LoopSink:
    """The bridge to asyncio: a bounded buffer the hub fills and a coroutine empties.

    Holds at most `maxlen` frames; beyond that the oldest are dropped, counted (`lost`)
    and reported before what is left, as a ("event", "lost", {"count": n}) item. Events are
    kept (at most `max_events`; beyond that the oldest are dropped and counted in the same
    item as "events"). The loop is woken with call_soon_threadsafe once per batch that
    finds the buffer empty. Taking a batch or an event costs the same however full the
    buffer is (the hub's reader fills it): frames and events have a queue each, and a
    common number says which came first."""

    def __init__(self, loop: asyncio.AbstractEventLoop, maxlen: int = 20000,
                 max_batch: int = 4096, max_events: int = 20000) -> None:
        self._loop = loop
        self.maxlen = max(1, maxlen)
        self.max_batch = max(1, max_batch)
        self.max_events = max(1, max_events)
        self._mutex = threading.Lock()
        self._batches: deque[tuple[int, list[Frame]]] = deque()         # (number, frames)
        self._events: deque[tuple[int, str, dict[str, Any]]] = deque()  # (number, kind, data)
        self._number = 0
        self._frames = 0
        self._untold = [0, 0]   # frames, events dropped and not reported yet
        self._wake_pending = False
        self._ready = asyncio.Event()
        self.lost = 0
        self.lost_events = 0

    def frames(self, batch: list[Frame]) -> None:
        if not batch:
            return
        with self._mutex:
            self._number += 1
            self._batches.append((self._number, batch))
            self._frames += len(batch)
            while self._frames > self.maxlen:
                excess = self._frames - self.maxlen
                number, oldest = self._batches.popleft()
                if len(oldest) > excess:   # (never cut in place: sinks share a batch)
                    self._batches.appendleft((number, oldest[excess:]))
                n = min(excess, len(oldest))
                self._frames -= n
                self.lost += n
                self._untold[0] += n
            wake = not self._wake_pending
            self._wake_pending = True
        if wake:
            self._call_wake()

    def event(self, kind: str, data: dict[str, Any]) -> None:
        with self._mutex:
            self._number += 1
            self._events.append((self._number, kind, data))
            if len(self._events) > self.max_events:
                self._events.popleft()
                self.lost_events += 1
                self._untold[1] += 1
            wake = not self._wake_pending
            self._wake_pending = True
        if wake:
            self._call_wake()

    async def get(self) -> tuple[Any, ...]:
        """The next item: ("frames", [Frame, ...]) (consecutive batches merged up to
        max_batch frames) or ("event", kind, data)."""
        while True:
            with self._mutex:
                item = self._pop()
                if item is None:
                    self._wake_pending = False
                    self._ready.clear()
            if item is not None:
                return item
            await self._ready.wait()

    def get_nowait(self) -> Optional[tuple[Any, ...]]:
        """The next item, None when there is none."""
        with self._mutex:
            return self._pop()

    def pending(self) -> int:
        with self._mutex:
            return self._frames

    def pending_events(self) -> int:
        return len(self._events)

    def _pop(self) -> Optional[tuple[Any, ...]]:
        frames, events = self._untold
        if frames or events:
            self._untold = [0, 0]
            return ("event", "lost", {"count": frames, **({"events": events} if events else {})})
        batches = self._batches
        before = self._events[0][0] if self._events else self._number + 1
        if not batches or batches[0][0] > before:
            if not self._events:
                return None
            _number, kind, data = self._events.popleft()
            return ("event", kind, data)
        out = batches.popleft()[1]
        while (batches and batches[0][0] < before
               and len(out) + len(batches[0][1]) <= self.max_batch):
            out = out + batches.popleft()[1]
        self._frames -= len(out)
        return ("frames", out)

    def _call_wake(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._ready.set)
        except RuntimeError:   # the loop is closed: nobody reads any more
            pass


class CollectSink:
    """A FrameSink that keeps every frame and event it gets, for tests that collect a
    session's traffic and results (wait() blocks: a thread's, never the event loop's; a
    call of the web layer waits with a TxResultSink)."""

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self.batches: list[list[Frame]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []

    def frames(self, batch: list[Frame]) -> None:
        with self._cv:
            self.batches.append(batch)
            self._cv.notify_all()

    def event(self, kind: str, data: dict[str, Any]) -> None:
        with self._cv:
            self.events.append((kind, data))
            self._cv.notify_all()

    def all_frames(self) -> list[Frame]:
        with self._cv:
            return [f for batch in self.batches for f in batch]

    def of_kind(self, kind: str) -> list[dict[str, Any]]:
        with self._cv:
            return [data for k, data in self.events if k == kind]

    def wait(self, predicate: Callable[[CollectSink], bool], timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        with self._cv:
            while not predicate(self):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(min(left, 0.05))
        return True


_I64 = 1 << 63


def _i64(value: Any) -> int:
    """`value` as it fits a signed 64-bit slot (0 for anything else)."""
    return value if isinstance(value, int) and -_I64 <= value < _I64 else 0


class _Codes:
    """Texts by a small number for a bytearray (0: none), at most 255 of them."""

    def __init__(self, *first: str) -> None:
        self.texts = ["", *first]
        self._number = {text: n for n, text in enumerate(self.texts) if text}

    def of(self, text: str) -> int:
        """The number of `text` (a new one for a new text); 0 when the table is full."""
        n = self._number.get(text)
        if n is None:
            if len(self.texts) > 255:
                return 0
            n = self._number[text] = len(self.texts)
            self.texts.append(text)
        return n


class TxResultSink:
    """A FrameSink for a caller on an event loop that waits for the results of the frames
    it submitted with the refs 1..count (a REST send): it keeps the first `tx` event of
    each ref and sets `done`, a future of `loop`, once every frame has its result or the
    session closed (a `closed` event: the bus stopped). The loop is woken once
    (call_soon_threadsafe), never per event, and nobody waits in a thread; an event costs
    O(1) under a short lock. It takes no frames.

    Results are kept compactly: a frame's result code and error as small numbers (the hub
    has a few dozen of each; a text beyond 255 of them is kept apart), seq, ts and hw in
    arrays, so a call of 4096 frames holds about 115 KiB whatever its results; the frames
    per result are counted as they come (summary()). close() ends the taking: the frames
    without a result get the one it gives, and what comes later is not kept."""

    def __init__(self, loop: asyncio.AbstractEventLoop, count: int) -> None:
        self._loop = loop
        self.count = max(0, count)
        self._mutex = threading.Lock()
        self._codes = _Codes("failed")           # result codes ("failed": 1)
        self._counts = [0] * 256                 # frames per result code
        self._result = bytearray(self.count)     # per frame (ref - 1): its result code
        self._errs = _Codes()                    # error texts
        self._error = bytearray(self.count)      # per frame: its error text (0: none)
        self._error_apart: dict[int, str] = {}   # (errors beyond 255 texts: never)
        self._seq = array("q", bytes(8 * self.count))
        self._ts = array("q", bytes(8 * self.count))
        self._hw = array("q", bytes(8 * self.count))
        self.final = 0             # frames with their result
        self.closed = ""           # the reason of the session's `closed` event
        self._shut = False         # close() was called
        self._woken = False
        self.done: asyncio.Future[None] = loop.create_future()
        if not self.count:
            self._woken = True
            self.done.set_result(None)

    @property
    def complete(self) -> bool:
        """Every frame has its result, or the session closed."""
        return self.final >= self.count or bool(self.closed) or self._shut

    def frames(self, batch: list[Frame]) -> None:
        pass

    def event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "tx":
            ref = data.get("ref")
            if not isinstance(ref, int) or not 0 < ref <= self.count:
                return
            i = ref - 1
            with self._mutex:
                if self._shut or self._result[i]:
                    return
                self._put(i, str(data.get("result") or "failed"), str(data.get("error") or ""))
                self._seq[i] = _i64(data.get("seq"))
                self._ts[i] = _i64(data.get("ts"))
                self._hw[i] = _i64(data.get("hw"))
                wake = self.final >= self.count and not self._woken
                self._woken = self._woken or wake
        elif kind == "closed":
            with self._mutex:
                if self._shut or self.closed:
                    return
                self.closed = str(data.get("reason") or "closed")
                wake = not self._woken
                self._woken = True
        else:
            return
        if wake:
            try:
                self._loop.call_soon_threadsafe(self._resolve)
            except RuntimeError:   # the loop is closed: nobody waits any more
                pass

    def _put(self, i: int, result: str, error: str) -> None:
        """(under _mutex) Frame i's result."""
        code = self._codes.of(result)
        if not code:   # (never: the hub has a few dozen result codes)
            result, error, code = "failed", error or result, 1
        self._result[i] = code
        self._counts[code] += 1
        if error:
            number = self._errs.of(error)
            if number:
                self._error[i] = number
            else:
                self._error_apart[i] = error
        self.final += 1

    def _resolve(self) -> None:
        if not self.done.done():
            self.done.set_result(None)

    def close(self, result: str = "failed", error: str = "session-closed") -> None:
        """Ends the taking: every frame without a result gets `result` (with `error`). On
        the loop."""
        with self._mutex:
            if self._shut:
                return
            self._shut = True
            for i in range(self.count):
                if not self._result[i]:
                    self._put(i, result, error)
        self._resolve()

    def summary(self) -> dict[str, int]:
        """Frames per result; "queued": those without one yet. O(1) in the frames."""
        with self._mutex:
            texts = self._codes.texts
            out = {texts[n]: c for n, c in enumerate(self._counts) if c}
            if self.final < self.count:
                out["queued"] = self.count - self.final
            return out

    def rows(self) -> list[Optional[tuple[str, str, int, int, int]]]:
        """Per frame (by ref) (result, error, seq, ts, hw), None while it has none."""
        with self._mutex:
            codes, errs, apart = self._codes.texts, self._errs.texts, self._error_apart
            return [(codes[c], errs[self._error[i]] or apart.get(i, ""), self._seq[i],
                     self._ts[i], self._hw[i]) if c else None
                    for i, c in enumerate(self._result)]


# ---------------------------------------------------------------------------- statistics
class _IdStat:
    __slots__ = ("count", "tx", "last_ts", "last_data", "length", "flags", "intervals",
                 "iv_sum", "steady_since")

    def __init__(self) -> None:
        self.count = 0
        self.tx = 0
        self.last_ts = 0
        self.last_data = b""
        self.length = 0
        self.flags = 0
        self.intervals: deque[int] = deque(maxlen=64)
        self.iv_sum = 0
        self.steady_since = 0    # the first frame after the last pause (ns)


class _Stats:
    def __init__(self) -> None:
        self.rx = 0
        self.tx = 0
        self.rx_bytes = 0   # payload bytes of those frames (socketcand's statistics)
        self.tx_bytes = 0
        self.errors = 0
        self.dropped = 0
        self.error_classes: dict[str, int] = {}
        self.bits_nominal = 0
        self.bits_data = 0
        self.ids_overflow = 0
        # once a second, by the status thread
        self.rx_fps = 0.0
        self.tx_fps = 0.0
        self.err_fps = 0.0
        self.load_percent = 0.0
        self._mark: tuple[float, int, int, int, int, int] = (time.monotonic(), 0, 0, 0, 0, 0)

    def roll(self, bitrate: int, data_bitrate: int) -> None:
        now = time.monotonic()
        t0, rx, tx, err, nominal, data = self._mark
        span = now - t0
        if span <= 0:
            return
        self.rx_fps = (self.rx - rx) / span
        self.tx_fps = (self.tx - tx) / span
        self.err_fps = (self.errors - err) / span
        busy = (self.bits_nominal - nominal) / max(1, bitrate)
        if self.bits_data - data:
            busy += (self.bits_data - data) / max(1, data_bitrate)
        self.load_percent = min(100.0, 100.0 * busy / span)
        self._mark = (now, self.rx, self.tx, self.errors, self.bits_nominal, self.bits_data)


def _settings_dict(s: Optional[BusSettings]) -> Optional[dict[str, Any]]:
    return dataclasses.asdict(s) if s is not None else None


_COMPARED = ("fd", "listen_only", "one_shot", "restart_ms", "berr_reporting",
             "cc_len8_dlc", "loopback", "presume_ack")
RATE_TOLERANCE = 0.01   # 83000 asked for runs at 83333 (CANlib's preset), 666667 at 666666


def bit_rates(s: BusSettings) -> tuple[int, int]:
    """The nominal and data bit rate `s` asks for: what its segments make where they are
    given (a time quantum), as config.validate has it."""
    return (segments_bitrate(s.tq, s.prop_seg, s.phase_seg1, s.phase_seg2) or s.bitrate,
            segments_bitrate(s.data_tq, s.data_prop_seg, s.data_phase_seg1,
                             s.data_phase_seg2) or s.data_bitrate)


def _rate_differs(wanted: BusSettings, actual: BusSettings, data: bool) -> bool:
    """(the adapter's rate as it tells it, or as its own segments make it: a quantum of
    12.5 ns is told as 13)"""
    rate = bit_rates(wanted)[data]
    return not any(abs(rate - a) <= RATE_TOLERANCE * a
                   for a in (actual.data_bitrate if data else actual.bitrate,
                             bit_rates(actual)[data]))


def settings_differ(wanted: BusSettings, actual: Optional[BusSettings]) -> bool:
    """Whether an adapter runs other settings than the wanted ones (values left 0 in
    `wanted` are the adapter's choice and not compared, a TDC mode left "" too)."""
    if actual is None:
        return False
    if any(getattr(wanted, k) != getattr(actual, k) for k in _COMPARED):
        return True
    if _rate_differs(wanted, actual, False):
        return True
    # triple sampling not asked for is the adapter's choice, like a sample point left 0
    # (CANlib's preset bit rates sample three times on a Kvaser Leaf v3)
    if wanted.triple_sampling and not actual.triple_sampling:
        return True
    if wanted.fd and (wanted.fd_non_iso != actual.fd_non_iso or _tdc_differs(wanted, actual)):
        return True
    if wanted.fd and _rate_differs(wanted, actual, True):
        return True
    for key, tolerance in (("sample_point", 0.006), ("sjw", 0)):
        w, a = getattr(wanted, key), getattr(actual, key)
        if w and a and abs(w - a) > tolerance:
            return True
    if wanted.fd:
        for key, tolerance in (("data_sample_point", 0.006), ("data_sjw", 0)):
            w, a = getattr(wanted, key), getattr(actual, key)
            if w and a and abs(w - a) > tolerance:
                return True
    return False


def _tdc_differs(wanted: BusSettings, actual: BusSettings) -> bool:
    """Whether a CAN FD adapter runs another transmitter delay compensation than wanted:
    the mode (off is also what an adapter without TDC runs), tdco and tdcf where both
    say, tdcv in manual mode (in auto mode the controller measures it)."""
    mode = wanted.tdc_mode
    if not mode:
        return False
    if mode == "off":
        return actual.tdc_mode not in ("off", "")
    if actual.tdc_mode != mode:
        return True
    names = ("tdcv", "tdco", "tdcf") if mode == "manual" else ("tdco", "tdcf")
    return any(getattr(wanted, n) and getattr(actual, n) and getattr(wanted, n) !=
               getattr(actual, n) for n in names)


def _short(s: Optional[BusSettings]) -> str:
    if s is None:
        return "unknown"
    text = f"{s.bitrate} bit/s"
    if s.fd:
        text += f", CAN FD {s.data_bitrate} bit/s" + (" non-ISO" if s.fd_non_iso else "")
        if s.tdc_mode in ("auto", "manual", "off"):
            text += f", TDC {s.tdc_mode}"
    modes = [name for name, on in (("listen-only", s.listen_only), ("one-shot", s.one_shot),
                                   ("loopback", s.loopback), ("presume-ack", s.presume_ack),
                                   ("triple-sampling", s.triple_sampling),
                                   ("cc-len8-dlc", s.cc_len8_dlc))
             if on]
    text += ", " + (", ".join(modes) if modes else "normal")
    return text + f", restart {s.restart_ms} ms"


# ---------------------------------------------------------------------------- the hub
class CanHub:
    """The engine of one configured CAN bus (see the module docstring)."""

    reopen_s = 2.0     # how often a missing adapter is looked for (tests make it shorter)
    recv_s = 0.2       # the reader's longest wait in backend.recv()

    def __init__(self, bus: CanBusConfig, *,
                 backend_factory: Optional[Callable[[CanBusConfig], CanBackend]] = None,
                 log: logging.Logger,
                 audit: Optional[Callable[[str, str, str, str], None]] = None,
                 data_dir: str = "") -> None:
        self.bus = bus
        self.log = log
        self.data_dir = data_dir
        # audit(user, action, detail, peer): the detail does not name the bus (the caller
        # that keeps the audit log does)
        self._audit = audit
        self._factory = backend_factory or (lambda b: make_backend(b, self._backend_log))
        self._lock = threading.RLock()          # sessions, locks, state, link
        # held while ser2netweb itself takes the interface down and up (settings, flush):
        # the reader, seeing the interface go down, opens it again and must not set it up
        # a second time in the middle (kvaser_usb: every such start is a down and up)
        self._reconfig = threading.Lock()
        self._no_berr = False       # the adapter was found to have no berr-reporting mode
        self._unsupported = False   # the last _apply(): the adapter can't do that at all
        self._untouched = False     # ... it refused before it changed anything
        self._deliver_lock = threading.Lock()   # seq, ring, statistics, fan-out
        self._sessions: dict[int, Session] = {}
        self._subscribers: tuple[Session, ...] = ()
        self._next_sid = 1
        self._seq = 0
        self._ring: deque[Frame] = deque(maxlen=max(1, int(bus.record.ring_frames or 1)))
        self._stats = _Stats()
        self._ids: dict[int, _IdStat] = {}
        self._state = "stopped"
        self._error = ""
        self._warning = ""
        self._backend: Optional[CanBackend] = None
        self._link = LinkInfo()
        self._wanted = settings_of(bus.bus)
        self._one_shot = self._wanted.one_shot
        self._prev_error = False
        self._bus_offs_untold = 0   # bus-offs not in the log yet (one line per 10 s)
        self._bus_off_told = 0.0
        self._bus_off_lock = threading.Lock()   # (held while the scheduler is told)
        self._bus_off_seq = 0   # bus-offs, restarts and opened adapters so far
        # a restart that a status read told before the reader came to its error frames:
        # (frames handed over until then, time.time_ns(), time.monotonic())
        self._restart_seen: Optional[tuple[int, int, float]] = None
        self._clean_tx = 0      # own frames acknowledged since the last error frame
        self._clean_rx = 0      # frames received since then
        self._locks: dict[str, Lock] = {}
        self._allow = self._allow_list(bus)
        self._stop = threading.Event()
        self._reopen = threading.Event()
        self._threads: list[threading.Thread] = []
        self._since = 0.0
        self._job_session: Optional[Session] = None
        # (user, peer) -> [frames, ids] sent since their last can_send audit record, and when
        # that was (monotonic)
        self._tx_audit: dict[tuple[str, str], tuple[list[int], set[int]]] = {}
        self._tx_audited: dict[tuple[str, str], float] = {}
        self._last_summary: dict[str, Any] = {}
        # the bus's traffic history (history.BusHistory; CanManager gives it before start)
        self.history: Optional[BusHistory] = None
        self.sched = TxScheduler(self)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Starts the threads; the adapter is opened in the background (a missing one is
        looked for every reopen_s seconds)."""
        with self._lock:
            if self._threads:
                return
            self._stop.clear()
            self._reopen.clear()
            self._since = time.time()
            self._set_state_locked("starting", "")
            name = self.bus.label()
            self._threads = [
                threading.Thread(target=self._reader, name=f"can-rx-{name}", daemon=True),
                threading.Thread(target=self._status, name=f"can-status-{name}", daemon=True)]
        hist = self.history
        if hist is not None:
            hist.start()
            wanted = self._wanted
            hist.event("bus-start", adapter=self.bus.adapter.channel, bitrate=wanted.bitrate,
                       fd=wanted.fd, data_bitrate=wanted.data_bitrate if wanted.fd else None,
                       listen_only=wanted.listen_only)
        self.sched.start(f"can-tx-{name}")
        for t in self._threads:
            t.start()

    def stop(self, timeout: float = 3.0) -> None:
        """Closes every session (a `closed` event) and stops the threads."""
        deadline = time.monotonic() + timeout
        self._stop.set()
        self._reopen.set()
        with self._lock:
            sessions = list(self._sessions.values())
            threads, self._threads = self._threads, []
        for s in sessions:
            self.close_session(s, "stopped")
        self._flush_tx_audit(final=True)
        self.sched.stop(max(0.1, deadline - time.monotonic()))
        for t in threads:
            t.join(max(0.1, deadline - time.monotonic()))
        with self._lock:
            self._set_state_locked("stopped", "")
        hist = self.history
        if hist is not None:
            hist.event("bus-stop")
            hist.stop(max(0.1, deadline - time.monotonic()))

    def update(self, bus: CanBusConfig) -> bool:
        """Takes over live changes (transmit policy, services, locks, notes, the name, the
        continuous trace's settings: the bus's extras follow those); False when the change
        needs a restart of the hub (adapter, bus, the ring's size)."""
        old = self.bus
        if old.adapter != bus.adapter or old.bus != bus.bus or \
                old.record.ring_frames != bus.record.ring_frames:
            return False
        tx_off = old.tx.enabled and not bus.tx.enabled
        with self._lock:
            self.bus = bus
            self._allow = self._allow_list(bus)
        if tx_off:
            self.sched.refuse_queued("tx-disabled")
        self._sync_jobs()
        self.sched.kick()
        self._state_event()
        return True

    @property
    def state(self) -> str:
        return self._state

    def link(self) -> LinkInfo:
        with self._lock:
            return dataclasses.replace(self._link)

    def reopen(self) -> None:
        """Look for a missing adapter now instead of at the next reopen_s (the hub looks
        by itself anyway). Returns at once; a no-op while the adapter is open."""
        if self._backend is None and self._state != "running":
            self._reopen.set()

    # ------------------------------------------------------------------ sessions
    def open_session(self, kind: str, user: str, role: str, peer: str, may_tx: bool,
                     sink: Optional[FrameSink], *, want_own: bool = False,
                     want_errors: bool = True,
                     filters: tuple[tuple[int, int], ...] = (),
                     want_frames: bool = True) -> Session:
        """A new session. On a hub that stops or has stopped (the caller looked it up just
        before) it is closed already, and its sink gets the `closed` event. `want_frames`
        False: its sink gets events only (one that just sends)."""
        with self._lock:
            s = Session(self._next_sid, kind, user, role if role in ROLE_RANK else "viewer",
                        peer, bool(may_tx) and role != "viewer", want_own=want_own,
                        want_errors=want_errors, filters=tuple(filters), sink=sink,
                        want_frames=want_frames)
            self._next_sid += 1
            s.closed = self._stop.is_set()   # (stop() closes the ones it finds, once)
            if not s.closed:
                self._sessions[s.id] = s
                self._subscribers = tuple(x for x in self._sessions.values()
                                          if x.sink is not None)
        if s.closed:
            self._call_event(s, "closed", {"reason": "stopped"})
            return s
        hist = self.history
        if hist is not None:
            hist.session_open(s)
        return s

    def close_session(self, s: Session, reason: str = "") -> list[int]:
        """Ends a session: its queue and periodic jobs go; with a `reason`, its sink gets
        a `closed` event. Returns the refs of the frames that were still queued: these never go
        out (what is in the adapter may)."""
        with self._lock:
            if s.closed or self._sessions.get(s.id) is not s:
                return []
            s.closed = True
            del self._sessions[s.id]
            self._subscribers = tuple(x for x in self._sessions.values() if x.sink is not None)
            if self._job_session is s:
                self._job_session = None
        # (under the delivery lock: an echo the scheduler has matched is then also queued for
        # the history, or still counted in flight; the reader takes the same locks in this
        # order)
        with self._deliver_lock:
            dropped, in_flight = self.sched.close_session(s.id)
        self._flush_tx_audit((s.user, s.peer))
        hist = self.history
        if hist is not None:
            # (what it had queued never goes: failed, before its close; what is in the
            # adapter is recorded when its echo comes, and the close after it)
            if dropped:
                s.tx_failed += len(dropped)
                hist.outcomes([p.outcome("failed", "session-closed") for p in dropped])
            hist.session_close(s, reason, in_flight=in_flight)
        if reason and s.sink is not None:
            self._call_event(s, "closed", {"reason": reason})
        return [p.ref for p in dropped]

    def subscribe(self, s: Session, *, filters: Optional[tuple[tuple[int, int], ...]] = None,
                  want_errors: Optional[bool] = None, want_own: Optional[bool] = None) -> None:
        """Changes what a session receives."""
        with self._lock:
            if filters is not None:
                s.filters = tuple(filters)
            if want_errors is not None:
                s.want_errors = want_errors
            if want_own is not None:
                s.want_own = want_own

    def sessions(self) -> list[Session]:
        with self._lock:
            return list(self._sessions.values())

    # ------------------------------------------------------------------ reception
    def recent(self, after_seq: int = 0, limit: int = 1000) -> list[Frame]:
        """Frames of the ring buffer with seq > after_seq, oldest first, at most limit."""
        limit = max(0, limit)
        with self._deliver_lock:
            ring = self._ring
            if not ring or limit == 0:
                return []
            count = min(ring[-1].seq - max(after_seq, 0), len(ring))
            if count <= 0:
                return []
            if count <= len(ring) // 2:
                tail = list(islice(reversed(ring), count))
                tail.reverse()
                return tail[:limit]
            start = len(ring) - count
            return list(islice(ring, start, start + limit))

    def last_seq(self) -> int:
        """The sequence number of the newest frame delivered (0: none yet)."""
        return self._seq

    def ids(self, only: Optional[Collection[int]] = None, *,
            brief: bool = False) -> list[dict[str, Any]]:
        """The per-identifier table, by identifier (`only`: just these identifiers, with
        their flags, as far as they were seen). Times: last_ts in ns since the epoch (as
        text, like the JSON frames), periods in ms; `steady_s`: how long it has come
        without a pause of more than 3 average periods; `timeout` when nothing came for
        more than 3 times the average period after it came steadily for STEADY_MIN_NS.
        `brief`: only can_id, count, tx and timeout.

        The values are copied IDS_SLICE identifiers at a time and the rows made without the
        delivery lock: with thousands of identifiers the reader would wait too long for it."""
        with self._deliver_lock:
            wanted = list(self._ids) if only is None else [i for i in set(only) if i in self._ids]
        wanted.sort()
        out: list[dict[str, Any]] = []
        for start in range(0, len(wanted), IDS_SLICE):
            with self._deliver_lock:   # (an identifier never leaves the table)
                now = time.time_ns()
                part = [(i, st.count, st.tx, st.length, st.last_data, st.flags, st.last_ts,
                         st.steady_since, st.iv_sum, len(st.intervals),
                         () if brief else tuple(st.intervals))
                        for i in wanted[start:start + IDS_SLICE] for st in (self._ids[i],)]
            for (can_id, count, tx, length, data, flags, last_ts, steady_since, iv_sum, n,
                 intervals) in part:
                avg = iv_sum / n if n else 0.0
                timeout = bool(n >= 2 and last_ts - steady_since >= STEADY_MIN_NS
                               and now - last_ts > 3 * avg)
                if brief:
                    out.append({"can_id": can_id, "count": count, "tx": tx, "timeout": timeout})
                    continue
                out.append({
                    "id": fmt_id(can_id), "can_id": can_id, "count": count, "tx": tx,
                    "len": length, "data": data.hex(),
                    "fd": bool(flags & F_FD), "brs": bool(flags & F_BRS),
                    "rtr": bool(can_id & CAN_RTR_FLAG),
                    "last_ts": str(last_ts), "age_ms": (now - last_ts) / 1e6,
                    "period_min_ms": min(intervals) / 1e6 if n else None,
                    "period_avg_ms": avg / 1e6 if n else None,
                    "period_max_ms": max(intervals) / 1e6 if n else None,
                    "steady_s": (last_ts - steady_since) / 1e9, "timeout": timeout})
        return out

    # ------------------------------------------------------------------ transmission
    def submit(self, s: Session, requests: list[TxRequest]) -> list[str]:
        """Queues frames to send. Per request "queued" or its refusal code; every request
        gets one `tx` event with its result (a refusal at once)."""
        codes = self.sched.submit(s, requests)
        ok = [r for r, c in zip(requests, codes, strict=True) if c == "queued"]
        if ok:
            with self._lock:
                count, ids = self._tx_audit.setdefault((s.user, s.peer), ([0], set()))
                count[0] += len(ok)
                if len(ids) < 16:
                    ids.update(r.can_id for r in ok)
        return codes

    def flush(self, s: Session) -> dict[str, Any]:
        """Drops everything not on the wire yet: the adapter's queue (backend.flush_tx())
        and every session's queued frames (`flushed`). Operators (not while somebody
        else holds the transmit lock) and admins."""
        if ROLE_RANK.get(s.role, 0) < 1:
            raise HubError("not-allowed", "Flushing the transmit queue needs the operator role.")
        held = self._holder("tx")
        if held is not None and held.user != s.user and s.role != "admin":
            raise HubError("locked", f"{held.user} holds the transmit lock.")
        backend = self._backend
        error = ""
        self.sched.pause("flush", HAND_OVER_S)   # nothing goes in between the adapter's flush and ours
        try:
            with self._reconfig:
                if backend is not None:
                    try:
                        backend.flush_tx()
                    except (BackendError, OSError) as e:
                        error = str(e) or type(e).__name__
                count = self.sched.flush(in_flight=not error)
        finally:
            self.sched.resume("flush")
        self._audit_record(s.user, "can_flush", f"{count} frame(s) dropped"
                           + (f"; the adapter's queue stays: {error}" if error else ""), s.peer)
        self._history("flush", s.user, s.id, flushed=count, error=error)
        self._state_event()
        return {"ok": not error, "flushed": count, "error": error}

    def bus_restart(self, s: Session) -> None:
        """Leaves bus-off now (backend.restart()). Operators and admins."""
        if ROLE_RANK.get(s.role, 0) < 1:
            raise HubError("not-allowed", "Restarting the bus needs the operator role.")
        backend = self._backend
        if backend is None:
            raise HubError("stopped", "The adapter is not open.")
        state = self._link.state
        if state in ("error-active", "error-warning", "error-passive"):
            raise HubError("not-bus-off", f"{self._link.name or 'The adapter'} is not in "
                           f"bus-off ({state}): there is nothing to restart.")
        self.sched.pause("restart", HAND_OVER_S)   # nothing goes in while the adapter starts anew
        try:
            try:
                backend.restart()
            except NotPermitted as e:
                raise HubError("not-permitted", str(e)) from None
            except NotSupported as e:
                raise HubError("not-supported", str(e)) from None
            except (BackendError, OSError) as e:
                raise HubError("failed", str(e)) from None
            # a restart drops what was inside the adapter (Linux drops the echoes it waits
            # for, python-can opens a bus that reports no state again): it won't come back
            self.sched.fail_in_flight("restarted")
        finally:
            self.sched.resume("restart")
        self._audit_record(s.user, "can_busrestart", "left bus-off", s.peer)
        self._history("bus-restart", s.user, s.id)

    def identify(self, s: Session, seconds: int = IDENTIFY_S) -> dict[str, Any]:
        """Blinks the adapter's LED for `seconds` (1..IDENTIFY_MAX_S), to find it among
        others (adapters with the "identify" capability: a Kvaser through the helper on
        Linux, through CANlib with python-can). Operators and admins; audited."""
        if ROLE_RANK.get(s.role, 0) < 1:
            raise HubError("not-allowed", "Blinking the adapter's LED needs the operator role.")
        if isinstance(seconds, bool) or not isinstance(seconds, int) or \
                not 1 <= seconds <= IDENTIFY_MAX_S:
            raise HubError("bad-request", f"seconds must be 1 to {IDENTIFY_MAX_S}.")
        backend = self._backend
        if backend is None:
            raise HubError("stopped", "The adapter is not open.")
        blink = getattr(backend, "identify", None)
        if blink is None:
            raise HubError("not-supported", "This adapter has no LED to blink.")
        try:
            blink(seconds)
        except NotPermitted as e:
            raise HubError("not-permitted", str(e)) from None
        except NotSupported as e:
            raise HubError("not-supported", str(e)) from None
        except (BackendError, OSError) as e:
            raise HubError("failed", str(e) or type(e).__name__) from None
        self._audit_record(s.user, "can_identify", f"the adapter's LED blinks for {seconds} s",
                           s.peer)
        self._history("identify", s.user, s.id, seconds=seconds)
        return {"ok": True, "seconds": seconds}

    def periodic_add(self, s: Session, request: TxRequest, period_ns: int,
                     count: int = 0, *, source: Optional[Callable[[], Optional[bytes]]] = None,
                     note: str = "", audit: bool = True) -> str:
        """Sends `request` every period_ns (count times, 0: until removed) from the
        scheduler thread, at absolute deadlines. The job belongs to the session and ends
        with it. Raises HubError with a refusal code.

        `source`: makes the data of every beat instead (counters, checksums, values edited
        live): called in the scheduler's thread with its lock held, so it must return at
        once and never call into the hub; None skips that beat, data that is no frame of
        the request's identifier and flags too. `audit` False: the caller writes one record
        for its jobs (the rest-bus simulation)."""
        if not PERIOD_MIN_NS <= period_ns <= PERIOD_MAX_NS:
            raise HubError("bad-request", "The period must be between 0.1 ms and one hour.")
        code = (self.tx_refusal(s, request.can_id, request.flags, False)
                or frame_problem(request.can_id, request.flags, request.length, request.data))
        if code:
            raise HubError(code, f"This frame can't be sent periodically: {code}.")
        if source is None:   # (the rest-bus simulation has as many as its databases)
            mine, every = self.sched.job_counts(s.id)
            if mine >= PERIODIC_MAX or every >= CLIENT_JOBS_MAX:
                raise HubError("too-many", (
                    f"At most {PERIODIC_MAX} periodic frames per client."
                    if mine >= PERIODIC_MAX else
                    f"At most {CLIENT_JOBS_MAX} periodic frames of all clients of a CAN bus."))
        job_id = self.sched.add_job(s, request, period_ns, count, note=note, source=source)
        if audit:
            self._audit_record(s.user, "can_periodic_add",
                               f"{fmt_id(request.can_id)} every {period_ns / 1e6:g} ms", s.peer)
        return job_id

    def periodic_update(self, s: Session, job_id: str, request: TxRequest) -> bool:
        """Gives a periodic job of the session other data (its timer goes on as it was);
        False when the session has no such job. Raises HubError with a refusal code."""
        if self.sched.job_session(job_id) is not s:
            return False
        code = (self.tx_refusal(s, request.can_id, request.flags, False)
                or frame_problem(request.can_id, request.flags, request.length, request.data))
        if code:
            raise HubError(code, f"This frame can't be sent periodically: {code}.")
        return self.sched.update_job(job_id, request)

    def periodic_remove(self, s: Session, job_id: str) -> bool:
        """Ends a periodic job of the session (an admin's session: any job)."""
        owner = self.sched.job_session(job_id)
        if owner is None:
            return False
        if owner is not s and s.role != "admin":
            raise HubError("not-allowed", "That periodic frame belongs to another session.")
        self.sched.remove_job(job_id)
        return True

    def periodic_list(self, s: Optional[Session] = None) -> list[dict[str, Any]]:
        return self.sched.jobs(s.id if s is not None else None)

    # ------------------------------------------------------------------ locks
    def lock_take(self, user: str, kinds: tuple[str, ...] | list[str], seconds: float,
                  note: str = "", *, role: str = "operator", peer: str = "",
                  force: bool = False) -> Lock:
        """Takes the transmit ("tx") and/or settings ("config") lock for `seconds` (at
        most locks.max_minutes). Held by another user: HubError("locked"), unless an admin
        breaks it with force. Taking the transmit lock fails the other users' queued
        frames with `locked`."""
        if isinstance(kinds, str):
            kinds = (kinds,)
        wanted = tuple(k for k in LOCK_KINDS if k in set(kinds))
        if not wanted or set(kinds) - set(LOCK_KINDS):
            raise HubError("bad-request", "The lock kinds are tx and config.")
        if ROLE_RANK.get(role, 0) < 1:
            raise HubError("not-allowed", "Taking a lock needs the operator role.")
        longest = max(1, int(self.bus.locks.max_minutes or 1)) * 60
        seconds = min(max(1.0, float(seconds)), float(longest))
        now = time.time()
        with self._lock:
            self._expire_locks_locked(now)
            for kind in wanted:
                held = self._locks.get(kind)
                if held is not None and held.user != user and not (force and role == "admin"):
                    raise HubError("locked", f"{held.user} holds the {kind} lock until "
                                   f"{time.strftime('%H:%M:%S', time.localtime(held.until))}.")
            lock = Lock(wanted, user, now + seconds, note[:200], now, peer)
            for kind in wanted:
                self._unlock_locked(kind)
            for kind in wanted:
                self._locks[kind] = lock
        if "tx" in wanted:
            self.sched.refuse_queued("locked", keep_user=user)
        self._audit_record(user, "can_lock", f"{', '.join(wanted)} for {int(seconds)} s"
                           + (f" ({note[:100]})" if note else ""), peer)
        self._history("lock", user, action="take", kinds=list(wanted), until=lock.until,
                      note=lock.note, peer=peer)
        self._broadcast("lock", {"action": "take", **lock.describe()})
        return lock

    def lock_release(self, user: str, kinds: tuple[str, ...] | list[str] = LOCK_KINDS, *,
                     role: str = "operator", peer: str = "", force: bool = False) -> list[str]:
        """Releases the user's locks of these kinds (an admin with force: anybody's);
        the kinds released."""
        if isinstance(kinds, str):
            kinds = (kinds,)
        released = []
        holders = set()
        with self._lock:
            for kind in LOCK_KINDS:
                held = self._locks.get(kind)
                if kind in kinds and held is not None and (
                        held.user == user or (force and role == "admin")):
                    self._unlock_locked(kind)
                    released.append(kind)
                    holders.add(held.user)
        if released:
            self._audit_record(user, "can_unlock", ", ".join(released), peer)
            self._history("lock", user, action="release", kinds=released,
                          holders=sorted(holders), peer=peer)
            self._broadcast("lock", {"action": "release", "kinds": released, "user": user})
        return released

    def _unlock_locked(self, kind: str) -> None:
        """Takes one kind out of the lock that has it: what stays locked says so alone."""
        gone = self._locks.pop(kind, None)
        rest = [k for k, lock in self._locks.items() if lock is gone]
        if gone is not None and rest:
            left = dataclasses.replace(gone, kinds=tuple(k for k in LOCK_KINDS if k in rest))
            for k in rest:
                self._locks[k] = left

    def share_locks(self, table: dict[str, Lock]) -> None:
        """Before start(): the locks are kept in `table` (kind -> Lock), which outlives this
        hub: they hold over a restart of the bus, and a job of the stopped hub that ends a
        little later still releases its own (CanManager)."""
        with self._lock:
            self._locks = table

    def locks(self) -> list[Lock]:
        with self._lock:
            self._expire_locks_locked(time.time())
            out: list[Lock] = []
            for lock in self._locks.values():
                if not any(x is lock for x in out):
                    out.append(lock)
            return out

    def lock_holder(self, kind: str) -> Optional[str]:
        held = self._holder(kind)
        return held.user if held is not None else None

    # ------------------------------------------------------------------ settings
    def settings_set(self, s: Session, settings: BusSettings) -> dict[str, Any]:
        """Sets the adapter up anew (admins; operators when tx.operators_may_configure and
        nobody else holds the settings lock). An adapter that may not be changed from
        here (NotPermitted) becomes a status warning, not an error."""
        rank = ROLE_RANK.get(s.role, 0)
        if rank < 1 or (rank == 1 and not self.bus.tx.operators_may_configure):
            raise HubError("not-allowed", "Changing the bus settings needs the admin role.")
        held = self._holder("config")
        if held is not None and held.user != s.user and s.role != "admin":
            raise HubError("locked", f"{held.user} holds the settings lock.")
        if not self.bus.bus.manage:
            raise HubError("not-managed", "This bus leaves the adapter's settings alone "
                           "(bus.manage is off).")
        backend = self._backend
        if backend is None:
            raise HubError("stopped", "The adapter is not open.")
        with self._lock:
            previous, self._wanted = self._wanted, dataclasses.replace(settings)
        self.sched.pause("settings", HAND_OVER_S)
        try:
            with self._reconfig:
                warning = self._apply(backend, self._wanted)
                untouched = self._untouched
                if warning and self._unsupported:
                    # what the adapter can't do at all stays out of the wanted settings
                    # (another program holding them, NotPermitted, may let go later)
                    with self._lock:
                        self._wanted = previous
            if not untouched:
                # the adapter was set up anew (or part way): what was inside it is gone; a
                # refusal before anything changed leaves those frames on their way
                self.sched.fail_in_flight("settings")
            link = self._safe_link(backend)
            if link is not None:
                with self._lock:
                    self._link = link
                    self._update_modes_locked()
            if self._listen_only():   # (the adapter would drop them without an echo)
                self.sched.refuse_queued("listen-only")
        finally:
            self.sched.resume("settings")
        self._sync_jobs()   # (the bus's own periodic frames follow the mode it runs now)
        actual = link.settings if link is not None else None
        result = {"ok": not warning, "warning": warning,
                  "wanted": _settings_dict(self._wanted), "actual": _settings_dict(actual),
                  "differs": self._differs(link), "user": s.user}
        self._audit_record(s.user, "can_settings", _short(settings)
                           + (f" (not applied: {warning})" if warning else ""), s.peer)
        self._history("settings", s.user, s.id, previous=_settings_dict(previous),
                      wanted=result["wanted"], actual=result["actual"],
                      differs=result["differs"], warning=warning)
        self._broadcast("settings", result)
        return result

    # ------------------------------------------------------------------ status
    def snapshot(self) -> dict[str, Any]:
        """The status, JSON-ready (section 4.6 of the CAN contract)."""
        sched = self.sched.snapshot()
        with self._lock:
            self._expire_locks_locked(time.time())
            link = self._link
            actual = link.settings
            sessions = [x.describe() for x in self._sessions.values()]
            locks = [x.describe() for x in self.locks()]
            st = self._stats
            snap = {
                "id": self.bus.id, "name": self.bus.name, "state": self._state,
                "error": self._error_text_locked(),
                "adapter": {"name": link.name, "hardware": link.hardware,
                            "caps": sorted(link.caps)},
                "link": {"state": link.state, "up": link.up, "tec": link.tec, "rec": link.rec,
                         "restarts": link.restarts, "bus_errors": link.bus_errors,
                         "arbitration_lost": link.arbitration_lost,
                         "detail": dict(link.detail)},
                "settings": {"wanted": _settings_dict(self._wanted),
                             "actual": _settings_dict(actual),
                             "differs": self._differs(link),
                             "manage": bool(self.bus.bus.manage), "warning": self._warning},
                "rates": {"rx_fps": round(st.rx_fps, 1), "tx_fps": round(st.tx_fps, 1),
                          "err_fps": round(st.err_fps, 1),
                          "load_percent": round(st.load_percent, 2)},
                "totals": {"rx": st.rx, "tx": st.tx, "errors": st.errors,
                           "dropped": st.dropped, "rx_bytes": st.rx_bytes,
                           "tx_bytes": st.tx_bytes, "error_classes": dict(st.error_classes),
                           "ids_overflow": st.ids_overflow},
                "tx": {"enabled": bool(self.bus.tx.enabled), **sched},
                "sessions": sessions, "locks": locks,
                "since": self._since}
        snap["periodic"] = self.sched.jobs()
        hist = self.history
        snap["history"] = hist.describe() if hist is not None else None
        with self._deliver_lock:
            ring = self._ring
            snap["ring"] = {"frames": len(ring), "first_seq": ring[0].seq if ring else 0,
                            "last_seq": ring[-1].seq if ring else 0,
                            "size": ring.maxlen}
        return snap

    def load_percent(self) -> float:
        return self._stats.load_percent

    def tx_clean(self) -> int:
        """(3.12.0) For the scheduler's burst rule (lock-free: it asks with its own lock
        held): own frames acknowledged since the last error frame."""
        return self._clean_tx

    def fd_on(self) -> bool:
        """Whether the bus carries CAN FD frames (what the adapter runs, else what is
        wanted)."""
        return self._fd_on()

    # ------------------------------------------------------------------ the scheduler's host
    def tx_refusal(self, s: Session, can_id: int, flags: int,
                   generated: bool) -> Optional[str]:
        """The hub's part of the policy checks, in their order (lock-free: the scheduler
        calls it with its own lock held)."""
        if self._state != "running" or self._backend is None:
            return "stopped"
        if self._listen_only():
            return "listen-only"
        if not self.bus.tx.enabled:
            return "tx-disabled"
        if not s.may_tx or s.closed:
            return "not-allowed"
        held = self._holder("tx")
        if held is not None and held.user != s.user:
            return "locked"
        if not can_id & CAN_ERR_FLAG and not id_allowed(self._allow, can_id & ~CAN_RTR_FLAG):
            return "id-not-allowed"
        if flags & F_FD and not self._fd_on():
            return "fd-on-classic-bus"
        if raw_dlc(flags) and not self._raw_dlc_on():
            return "raw-dlc-off"
        return None

    # the scheduler's results of frames it took out of the adapter's list come with
    # handed= (and tx_estimated's): the hub hands them to the history and gives handed()
    # back under the delivery lock, so a session's close counts each of them once
    handles_handing = True

    def tx_outcomes(self, outcomes: list[TxOutcome], handed: Optional[list[int]] = None,
                    history: bool = True) -> None:
        """Results of the transmit path: to the history (`history` false: _handle gave
        them already), the sessions' counters and their sinks."""
        hist = self.history
        if handed is not None:
            with self._deliver_lock:
                if hist is not None and outcomes:
                    hist.outcomes(outcomes)
                if handed:
                    self.sched.handed(handed)
        elif history and hist is not None:
            hist.outcomes(outcomes)
        sessions = self._sessions
        for o in outcomes:
            s = sessions.get(o.sid)
            if s is None or o.job:   # (a periodic beat's end: the history's only)
                continue
            if o.result == "sent":
                s.tx_ok += 1
            elif o.result == "expired":
                s.tx_expired += 1
            elif o.result in ("failed", "flushed"):
                s.tx_failed += 1
            else:
                s.tx_refused += 1
            if s.sink is not None:
                data: dict[str, Any] = {"ref": o.ref, "result": o.result, "seq": o.seq,
                                        "ts": o.ts, "hw": o.hw}
                if o.error:
                    data["error"] = o.error
                self._call_event(s, "tx", data)

    def tx_estimated(self, entries: list[Pending]) -> None:
        """Frames a backend without echoes has (by now) sent: shown as if echoed."""
        raws = [RawRx(time.time_ns(), 0, p.can_id, p.flags, p.length, p.data, False, 0)
                for p in entries]
        self._handle(raws, estimated=entries)

    def tx_state_changed(self) -> None:
        self._state_event()

    # ------------------------------------------------------------------ the reader
    def _reader(self) -> None:
        told = ""   # a failure right after opening: logged once while it repeats
        while not self._stop.is_set():
            backend = self._open(quiet=bool(told))
            if backend is None:
                break
            opened = time.monotonic()
            quick = False
            try:
                while not self._stop.is_set():
                    batch = backend.recv(self.recv_s)
                    if batch:
                        self._handle(batch)
                    else:
                        self.sched.read_ts = time.time_ns()   # (nothing waits to be read)
                    self.sched.check()   # (a send() that does not return)
                    if told and time.monotonic() - opened >= QUICK_FAIL_S:
                        told = ""   # it stays open this time
                        self._told_open(backend)
            except Exception as e:  # the reader must go on: log it, open the adapter again
                if isinstance(e, AdapterMissing):
                    state, text = "adapter-missing", str(e)
                else:
                    state, text = "error", str(e) or type(e).__name__
                    if not isinstance(e, BackendError) and text != told:
                        self.log.exception("CAN bus %s: reading the adapter failed",
                                           self.bus.label())
                quick = time.monotonic() - opened < QUICK_FAIL_S
                self._adapter_gone(state, text, quick=quick, quiet=quick and text == told)
                told = text if quick else ""
            finally:
                self._detach_backend(backend)
            if quick:
                # it opened, then failed at once (a SocketCAN interface that is down, a vcan
                # down): look again after reopen_s, as for one that does not open, not in a
                # loop that opens it thousands of times a second
                self._reopen.wait(self.reopen_s)
                self._reopen.clear()

    def _open(self, quiet: bool = False) -> Optional[CanBackend]:
        """Opens the adapter, looking for it every reopen_s until it opens; None when the hub
        stops. `quiet`: it failed right after it opened the time before, and that was
        logged: what is the same again goes to the debug log only."""
        said = ""   # what the log was last told (once per reason, not every retry)
        while not self._stop.is_set():
            try:
                backend = self._factory(self.bus)
                backend.open()
            except AdapterMissing as e:
                state, text = "adapter-missing", str(e)
            except BackendError as e:
                state, text = "error", str(e)
            except Exception as e:
                state, text = "error", str(e) or type(e).__name__
                if text != said:
                    self.log.exception("CAN bus %s: opening the adapter failed",
                                       self.bus.label())
                    said = text
            else:
                try:
                    attached = self._attach_backend(backend, quiet)
                except Exception as e:
                    # (a bug: the reader must not end over it, and the adapter is closed)
                    state, text = "error", str(e) or type(e).__name__
                    if text != said:
                        self.log.exception("CAN bus %s: setting up the opened adapter failed",
                                           self.bus.label())
                        said = text
                    self._detach_backend(backend)
                else:
                    if attached:
                        return backend
                    self._detach_backend(backend)
                    return None
            if text != said:
                self.log.warning("CAN bus %s: %s (looking for it every %g s)",
                                 self.bus.label(), text, self.reopen_s)
                said = text
            self._set_state(state, text)
            self._reopen.wait(self.reopen_s)
            self._reopen.clear()
        return None

    def _attach_backend(self, backend: CanBackend, quiet: bool = False) -> bool:
        """Starts using an opened backend; False when the hub is stopping."""
        if hasattr(backend, "reset_guard"):
            # (python-can: a bus it opens again by itself, see _backend_resets)
            backend.reset_guard = self._backend_resets
        with self._reconfig:   # (our own change of the settings is over first)
            link = self._safe_link(backend)
            warning = ""
            if self.bus.bus.manage and link is not None and self._needs_apply(link):
                warning = self._apply(backend, self._wanted, quiet)
                link = self._safe_link(backend) or link
        with self._lock:
            if self._stop.is_set():
                return False
            self._backend = backend
            if link is not None:
                self._link = link
            self._warning = warning
            self._prev_error = False
            self._update_modes_locked()
            self._set_state_locked("running", "")
        hist = self.history
        if hist is not None and link is not None:
            hist.link(link)
        if not quiet:
            self._told_open(backend, link)
        self._bus_off_state(link is not None and link.state == "bus-off")
        if self._listen_only():
            self.sched.refuse_queued("listen-only")
        self.sched.attach(backend)
        self._sync_jobs()
        self._state_event()
        return True

    def _told_open(self, backend: CanBackend, link: Optional[LinkInfo] = None) -> None:
        if link is None:
            link = self._link if self._backend is backend else None
        self.log.info("CAN bus %s: adapter %s open", self.bus.label(),
                      (link.name if link is not None else "") or self.bus.adapter.channel)

    @contextlib.contextmanager
    def _backend_resets(self, error: str) -> Iterator[None]:
        """What a backend sets its adapter up anew inside when that is not a call of the
        hub's (python-can opening a Kvaser channel again once another program let go of its
        settings): nothing is sent meanwhile, and what was inside the adapter is gone (it
        fails with `error`). The scheduler keeps the backend."""
        self.sched.pause("reset", READER_HAND_OVER_S)
        try:
            yield
        finally:
            self.sched.fail_in_flight(error)
            self.sched.resume("reset")

    def _detach_backend(self, backend: CanBackend) -> None:
        with self._lock:
            if self._backend is backend:
                self._backend = None
                # what the adapter said no longer holds; its name and caps still help
                old = self._link
                self._link = LinkInfo(name=old.name, hardware=old.hardware, caps=old.caps)
        if hasattr(backend, "reset_guard"):
            backend.reset_guard = None   # (a closed one holds nothing back of the next)
        self.sched.detach("adapter-missing", READER_HAND_OVER_S)
        try:
            backend.close()
        except Exception:
            self.log.debug("CAN bus %s: closing the adapter failed", self.bus.label(),
                           exc_info=True)

    def _adapter_gone(self, state: str, text: str, *, quick: bool = False,
                      quiet: bool = False) -> None:
        """The open adapter failed (`quick`: right after it opened; `quiet`: as the time
        before, which the log has)."""
        if self._stop.is_set():
            return
        if quiet:
            self.log.debug("CAN bus %s: %s", self.bus.label(), text)
        elif quick:
            self.log.warning("CAN bus %s: %s (right after it opened; looking for it every "
                             "%g s)", self.bus.label(), text, self.reopen_s)
        else:
            self.log.warning("CAN bus %s: %s", self.bus.label(), text)
        self._set_state(state, text)

    def _handle(self, batch: list[RawRx], estimated: Optional[list[Pending]] = None) -> None:
        """Turns what the backend read into Frames and hands them out."""
        outcomes: list[TxOutcome] = []
        bus_off = restarted = unstuck = False
        off_now = False   # the last of them was the bus-off
        off_ts = 0        # its time
        new_link: Optional[tuple[Optional[str], Optional[tuple[int, int]]]] = None
        stats = self._stats
        ids = self._ids
        with self._deliver_lock:
            frames: list[Frame] = []
            p: Optional[Pending]
            one_shot = self._one_shot
            prev_error = self._prev_error
            seq = self._seq
            below = 0   # frames the adapter / the kernel dropped before these
            for i, raw in enumerate(batch):
                if raw.dropped:
                    stats.dropped += raw.dropped
                    below += raw.dropped
                can_id = raw.can_id
                if can_id & CAN_ERR_FLAG:
                    seq += 1
                    f = Frame(seq, raw.ts, raw.hw, can_id, 0, raw.length, raw.data, ORIGIN_BUS)
                    stats.errors += 1
                    for bit, name in CLASS_NAMES.items():
                        if can_id & bit:
                            stats.error_classes[name] = stats.error_classes.get(name, 0) + 1
                    if can_id & CAN_ERR_RESTARTED:
                        restarted, off_now = True, False
                    if can_id & CAN_ERR_BUSOFF:
                        bus_off = off_now = True
                    if can_id & (CAN_ERR_RESTARTED | CAN_ERR_BUSOFF):
                        off_ts = raw.ts
                    new_link = (reported_state(can_id, raw.data),
                                trusted_counters(can_id, raw.data))
                    prev_error = True
                    self._clean_tx = self._clean_rx = 0
                    frames.append(f)
                    continue
                if estimated is not None:
                    p = estimated[i]
                    origin = p.sid if p is not None else ORIGIN_LOCAL
                    flags = raw.flags | F_TX
                elif raw.own:
                    failed = one_shot and prev_error
                    p, lost, changed = self.sched.on_echo(can_id, raw.flags, raw.length,
                                                          raw.data, failed)
                    outcomes += lost
                    unstuck = unstuck or changed
                    prev_error = False
                    if failed:
                        # one-shot: tried once, not acknowledged; it never was on the bus
                        # (a periodic beat's: for the traffic history only)
                        if p is not None:
                            outcomes.append(p.outcome("failed", "no-ack"))
                        continue
                    origin = p.sid if p is not None else ORIGIN_LOCAL
                    flags = raw.flags | F_TX
                else:
                    p = None
                    prev_error = False
                    flags = raw.flags
                    origin = ORIGIN_LOCAL if flags & F_TX else ORIGIN_BUS
                seq += 1
                f = Frame(seq, raw.ts, raw.hw, can_id, flags, raw.length, raw.data, origin)
                frames.append(f)
                if p is not None and p.job is None:
                    outcomes.append(p.outcome("sent", "", seq, raw.ts, raw.hw))
                nominal, data_bits = frame_bits(can_id, flags, raw.length)
                stats.bits_nominal += nominal
                stats.bits_data += data_bits
                if flags & F_TX:
                    stats.tx += 1
                    stats.tx_bytes += raw.length
                    self._clean_tx += 1
                else:
                    stats.rx += 1
                    stats.rx_bytes += raw.length
                    self._clean_rx += 1
                st = ids.get(can_id)
                if st is None:
                    if len(ids) >= IDS_MAX:
                        stats.ids_overflow += 1
                        continue
                    st = ids[can_id] = _IdStat()
                st.count += 1
                if flags & F_TX:
                    st.tx += 1
                if not st.last_ts:
                    st.steady_since = raw.ts
                elif raw.ts > st.last_ts:
                    interval = raw.ts - st.last_ts
                    if st.intervals and interval * len(st.intervals) > 3 * st.iv_sum:
                        st.steady_since = raw.ts      # after a pause: a new steady run
                    if len(st.intervals) == 64:
                        st.iv_sum -= st.intervals[0]
                    st.intervals.append(interval)
                    st.iv_sum += interval
                st.last_ts = raw.ts
                st.last_data = raw.data
                st.length = raw.length
                st.flags = flags
            self._seq = seq
            self._prev_error = prev_error
            if frames:
                self._ring.extend(frames)
                self._fan_out(frames)
            hist = self.history
            if hist is not None and (frames or below):
                hist.frames(frames, below)
            # (under the same lock as their frames: a session's close counts them in flight
            # or finds them queued for the history, never neither)
            if hist is not None and outcomes:
                hist.outcomes(outcomes)
            if estimated is not None:
                self.sched.handed(p.sid for p in estimated if p is not None)
        if estimated is None:
            self.sched.read_ts = batch[-1].ts
            if below:
                self.sched.echoes_lost()   # (echoes of our own frames may be among them)
        if new_link is not None:
            self._note_error_frame(*new_link)
        if bus_off or restarted:
            # (a restart drops what is inside the adapter without an echo: nothing of it may
            # stay in flight, also what went in between the bus-off and the restart)
            self._bus_off_state(off_now, "bus-off" if bus_off else "restarted", ts=off_ts)
        if bus_off:
            self._tell_bus_off()
        if outcomes:
            self.tx_outcomes(outcomes, history=False)
        if unstuck:
            self._state_event()

    def _fan_out(self, frames: list[Frame]) -> None:
        senders = {f.origin for f in frames if f.origin > 0}
        errors = any(f.can_id & CAN_ERR_FLAG for f in frames)
        for s in self._subscribers:
            sink = s.sink
            if sink is None or s.closed or not s.want_frames:
                continue
            if (s.filters or (errors and not s.want_errors)
                    or (not s.want_own and s.id in senders)):
                out = [f for f in frames if self._wants(s, f)]
            else:
                out = frames
            if not out:
                continue
            s.rx_frames += len(out)
            try:
                sink.frames(out)
            except Exception:
                self._sink_failed(s, "frames")

    @staticmethod
    def _wants(s: Session, f: Frame) -> bool:
        can_id = f.can_id
        if can_id & CAN_ERR_FLAG:
            return s.want_errors
        if f.origin == s.id and not s.want_own:
            return False
        if not s.filters:
            return True
        return any((can_id & mask) == (fid & mask) for fid, mask in s.filters)

    def _bus_off_state(self, off: bool, failed: str = "", *, seen: Optional[int] = None,
                       ts: int = 0) -> None:
        """Transmission waits while the adapter is bus-off. `failed`: what was inside the
        adapter fails with this error first. `seen`: the state comes from a status read that
        began when _bus_off_seq was this; it is left out when the reader (or a newly opened
        adapter) told another one meanwhile, which is newer. `ts`: when the error frame that
        tells it came (ns since the epoch). One from before a restart that a status read has
        told already is late: it ends only what was handed over before that, and
        transmission goes on."""
        with self._bus_off_lock:
            if seen is not None:
                if seen != self._bus_off_seq:
                    return
                if off:
                    self._restart_seen = None
                    self.sched.pause("bus-off")
                    return
                upto = self.sched.resume("bus-off")
                if upto is not None:
                    self._restart_seen = (upto, time.time_ns(), time.monotonic())
                return
            told = self._restart_seen
            if told is not None and failed and ts <= told[1] and \
                    time.monotonic() - told[2] < RESTART_LATE_S:
                self.sched.fail_in_flight(failed, told[0])
                if not off:
                    self._restart_seen = None
                return
            self._restart_seen = None
            self._bus_off_seq += 1
            if off:
                self.sched.pause("bus-off")
            if failed:
                self.sched.fail_in_flight(failed)
            if not off:
                self.sched.resume("bus-off")

    def _tell_bus_off(self) -> None:
        """A log line for a bus-off: at most one per BUS_OFF_LOG_S, with the count."""
        self._bus_offs_untold += 1
        now = time.monotonic()
        if now - self._bus_off_told >= BUS_OFF_LOG_S:
            n, self._bus_offs_untold, self._bus_off_told = self._bus_offs_untold, 0, now
            self.log.warning("CAN bus %s: bus-off%s (restart_ms %s)", self.bus.label(),
                             f", {n} times since the last note" if n > 1 else "",
                             (self._link.settings or self._wanted).restart_ms)

    def _note_error_frame(self, state: Optional[str], counts: Optional[tuple[int, int]]) -> None:
        with self._lock:
            link = self._link
            if state is not None and state != link.state:
                link.state = state
            if counts is not None:
                # (a "restarted" frame with 0 / 0 while the status still says error
                # passive: counters that don't fit the state are not known)
                fit = counters_fit(link.state, *counts)
                link.tec, link.rec = counts if fit else (None, None)
        hist = self.history
        if hist is not None:
            hist.link(link)

    # ------------------------------------------------------------------ the status thread
    def _status(self) -> None:
        next_roll = time.monotonic() + 1.0
        while not self._stop.wait(STATUS_S):
            try:
                self._status_step()
                if time.monotonic() >= next_roll:
                    next_roll += 1.0
                    actual = self._link.settings or self._wanted
                    self._stats.roll(actual.bitrate, actual.data_bitrate)
                    self._flush_tx_audit()
            except Exception:
                self.log.exception("CAN bus %s: status update failed", self.bus.label())

    def _status_step(self) -> None:
        backend = self._backend
        if backend is not None:
            seen = self._bus_off_seq
            link = self._safe_link(backend)
            if link is not None:
                link = recovered(link, self._clean_tx, self._clean_rx,
                                 (link.settings or self._wanted).berr_reporting)
                with self._lock:
                    current = self._backend is backend
                    if current:
                        self._link = link
                        self._update_modes_locked()
                        if self._warning and link.settings is not None and \
                                not self._differs(link):
                            self._warning = ""   # (the adapter runs them now after all)
                hist = self.history
                if hist is not None and current:
                    hist.link(link)
                if current:
                    self._bus_off_state(link.state == "bus-off", seen=seen)
        expired = []
        with self._lock:
            expired = self._expire_locks_locked(time.time())
        for lock in expired:
            self._broadcast("lock", {"action": "expired", **lock.describe()})
        self._state_event()

    def _safe_link(self, backend: CanBackend) -> Optional[LinkInfo]:
        try:
            link = backend.link_info()
        except Exception as e:
            self.log.debug("CAN bus %s: link info failed: %s", self.bus.label(), e)
            return None
        if not counters_fit(link.state, link.tec, link.rec):
            link = dataclasses.replace(link, tec=None, rec=None)   # (not known, not 0 / 0)
        return link

    # ------------------------------------------------------------------ inside
    def _backend_log(self, text: str) -> None:
        self.log.info("CAN bus %s: %s", self.bus.label(), text)

    def _apply(self, backend: CanBackend, settings: BusSettings, quiet: bool = False) -> str:
        """Applies settings; the warning text when the adapter could not take them. Sets
        _unsupported (it can't do that at all) and _untouched (it refused before it changed
        anything: NotPermitted, NotSupported). `quiet`: the warning goes to the debug log
        (the same one as at the attempt before)."""
        self._unsupported = self._untouched = False
        bug: Optional[Exception] = None   # (logged with its traceback)
        try:
            self._apply_modes(backend, settings)
        except (NotPermitted, NotSupported) as e:
            self._unsupported = isinstance(e, NotSupported)
            self._untouched = True
            actual = (self._safe_link(backend) or LinkInfo()).settings
            warning = f"wanted {_short(settings)} / adapter has {_short(actual)}: {e}"
        except (BackendError, OSError) as e:
            warning = f"setting the adapter up failed: {e}"
        except Exception as e:
            # no refusal of the backend's: values its driver can't even put into a request
            # (or a bug). They don't stay wanted, else every reopen would fail the same way.
            self._unsupported, bug = True, e
            kind = type(e).__name__
            if type(e).__module__ != "builtins":
                kind = f"{type(e).__module__}.{kind}"   # (struct.error)
            warning = f"setting the adapter up failed: {kind}: {e}"
        else:
            with self._lock:
                self._warning = ""
            return ""
        if quiet:
            self.log.debug("CAN bus %s: %s", self.bus.label(), warning)
        else:
            self.log.warning("CAN bus %s: %s", self.bus.label(), warning, exc_info=bug)
        with self._lock:
            self._warning = warning
        return warning

    def _apply_modes(self, backend: CanBackend, settings: BusSettings) -> None:
        """backend.apply(); an adapter whose driver has no berr-reporting mode (an MCP2515,
        a Kvaser before Linux 6.14) is set up without it: only state changes are reported."""
        if not settings.berr_reporting:
            backend.apply(settings)
            return
        without = dataclasses.replace(settings, berr_reporting=False)
        link = self._safe_link(backend)
        if self._lacks_berr(link):
            backend.apply(without)
        else:
            try:
                backend.apply(settings)
                return
            except (NotPermitted, AdapterMissing):
                raise
            except BackendError as e:
                # (before Linux 6.0 the driver's modes are not told: only the try shows it)
                if not isinstance(e, NotSupported) and "not supported" not in str(e).lower():
                    raise
                try:
                    backend.apply(without)
                except (BackendError, OSError):
                    raise e from None   # (it is something else)
        if not self._no_berr:
            self._no_berr = True
            self.log.info("CAN bus %s: the adapter can't report every bus error "
                          "(berr-reporting): it runs without, only changes of the error "
                          "state are reported", self.bus.label())

    def _lacks_berr(self, link: Optional[LinkInfo]) -> bool:
        """Whether the adapter is known to have no berr-reporting mode."""
        return self._no_berr or (link is not None and "ctrlmode_supported" in link.detail
                                 and "berr-reporting" not in link.caps)

    def _differs(self, link: Optional[LinkInfo]) -> bool:
        """Whether the adapter runs other settings than the wanted ones (reporting every bus
        error is not counted where it can't)."""
        if link is None or link.settings is None:
            return False
        wanted = self._wanted
        if wanted.berr_reporting and not link.settings.berr_reporting and self._lacks_berr(link):
            wanted = dataclasses.replace(wanted, berr_reporting=False)
        return settings_differ(wanted, link.settings)

    def _needs_apply(self, link: LinkInfo) -> bool:
        """Whether a managed adapter must be set up (again): it runs other settings than
        the wanted ones, or it is down, or it is a CAN controller without bit timing yet
        (a USB adapter plugged in again comes up down and unconfigured)."""
        if link.settings is not None:
            return not link.up or self._differs(link)
        return not link.up or link.detail.get("kind") == "can"

    def _update_modes_locked(self) -> None:
        actual = self._link.settings
        self._one_shot = actual.one_shot if actual is not None else self._wanted.one_shot

    def _listen_only(self) -> bool:
        """Listen-only: what the adapter runs says so, or (while ser2netweb manages it,
        or the adapter does not tell) what is wanted."""
        actual = self._link.settings
        if actual is not None and actual.listen_only:
            return True
        return bool(self._wanted.listen_only) if self.bus.bus.manage or actual is None else False

    def _fd_on(self) -> bool:
        actual = self._link.settings
        if actual is not None:
            return bool(actual.fd) and (bool(self._wanted.fd) or not self.bus.bus.manage)
        if self._link.caps and "fd" not in self._link.caps:
            return False
        return bool(self._wanted.fd)

    def _raw_dlc_on(self) -> bool:
        """Whether a classic frame may carry a DLC of 9..15 (cc-len8-dlc: what the adapter
        runs, else what is wanted; else the adapter sends DLC 8)."""
        actual = self._link.settings
        return bool((actual if actual is not None else self._wanted).cc_len8_dlc)

    def _holder(self, kind: str) -> Optional[Lock]:
        held = self._locks.get(kind)
        if held is not None and held.until <= time.time():
            return None
        return held

    def _expire_locks_locked(self, now: float) -> list[Lock]:
        gone: list[Lock] = []
        for kind in list(self._locks):
            lock = self._locks.get(kind)   # (the table is shared: share_locks())
            if lock is not None and lock.until <= now:
                self._locks.pop(kind, None)
                if not any(x is lock for x in gone):
                    gone.append(lock)
        for lock in gone:   # (whoever noticed it first: the status thread, a status read)
            self._history("lock", action="expired", kinds=list(lock.kinds), holders=[lock.user])
        return gone

    @staticmethod
    def _allow_list(bus: CanBusConfig) -> list[tuple[int, int]]:
        try:
            return allow_ids_ranges(bus.tx.allow_ids)
        except ConfigError:
            # a stored list this release can't read: nothing is allowed rather than all
            return [(-1, -1)]

    def sends_own_frames(self) -> bool:
        """Whether the bus sends its own periodic frames now: it runs, transmission is on
        and the adapter takes part in the bus."""
        return bool(self.bus.tx.enabled) and self.takes_part()

    def takes_part(self) -> bool:
        """Whether the bus runs and its adapter takes part in it (not listen-only)."""
        return self._state == "running" and not self._listen_only()

    def _sync_jobs(self) -> None:
        """The hub's own periodic jobs follow tx.periodic of the bus config while
        transmission is allowed."""
        wanted: dict[str, tuple[Any, ...]] = {}
        if self.sends_own_frames():
            for job in self.bus.tx.periodic:
                if not job.enabled:
                    continue
                try:
                    spec = periodic_spec(job)
                except (ValueError, ConfigError):
                    self.log.warning("CAN bus %s: periodic frame %s is not a valid frame; "
                                     "skipped", self.bus.label(), job.id)
                    continue
                if spec is None:
                    self.log.warning("CAN bus %s: periodic frame %s can't be sent; skipped",
                                     self.bus.label(), job.id)
                    continue
                wanted[job.id] = (*spec, job.note)
        have = self.sched.owned_jobs()
        for job_id, spec in have.items():
            if wanted.get(job_id, (None,))[:4] != spec:
                self.sched.remove_job(job_id)
        if not wanted:
            return
        with self._lock:
            s = self._job_session
            if s is None:
                s = self._job_session = self.open_session("job", JOB_USER, "admin", "", True,
                                                          None)
        have = self.sched.owned_jobs()
        for job_id, (can_id, flags, data, period, note) in wanted.items():
            if job_id not in have:
                req = TxRequest(0, can_id, flags, len(data), data, 0, 0)
                self.sched.add_job(s, req, period, job_id=job_id, owned=True, note=note)

    def _error_text_locked(self) -> str:
        # (a link never read has no name: nothing known, nothing said)
        if self._error or self._state != "running" or self._link.up or not self._link.name:
            return self._error
        return f"The interface {self._link.name} is down."

    def _set_state(self, state: str, error: str) -> None:
        with self._lock:
            self._set_state_locked(state, error)
        self._state_event()

    def _set_state_locked(self, state: str, error: str) -> None:
        if self._stop.is_set() and state != "stopped":
            return   # (a reader thread late to notice the stop)
        self._state = state
        self._error = error
        hist = self.history
        if hist is not None:
            # (confirms_tx false: the adapter gives no echoes, a frame counts as sent once
            # its time on the wire is over, nobody may have acknowledged it)
            backend = self._backend
            hist.adapter(state, error, **({"confirms_tx": bool(getattr(
                backend, "confirms_tx", True))} if state == "running" and backend is not None
                else {}))

    def _summary(self) -> dict[str, Any]:
        sched = self.sched.snapshot()
        with self._lock:
            link = self._link
            return {"state": self._state, "error": self._error_text_locked(),
                    "warning": self._warning,
                    "link": {"state": link.state, "up": link.up, "tec": link.tec,
                             "rec": link.rec},
                    "tx": {"enabled": bool(self.bus.tx.enabled), "stuck": sched["stuck"], "stuck_since": sched["stuck_since"],
                           "stuck_frame": sched["stuck_frame"], "paused": sched["paused"]}}

    def _state_event(self) -> None:
        """A `state` event to every session when the summary changed."""
        summary = self._summary()
        with self._lock:
            if summary == self._last_summary:
                return
            self._last_summary = summary
        self._broadcast("state", summary)

    def _broadcast(self, kind: str, data: dict[str, Any]) -> None:
        for s in self._subscribers:
            self._call_event(s, kind, data)

    def _call_event(self, s: Session, kind: str, data: dict[str, Any]) -> None:
        sink = s.sink
        if sink is None:
            return
        try:
            sink.event(kind, data)
        except Exception:
            self._sink_failed(s, "an event")

    def _sink_failed(self, s: Session, what: str) -> None:
        s.sink_errors += 1
        if s.sink_errors == 1:   # once: the next ones only count
            self.log.exception("CAN bus %s: session %d (%s) failed to take %s",
                               self.bus.label(), s.id, s.kind, what)

    def record_audit(self, user: str, action: str, detail: str, peer: str = "") -> None:
        """An audit record through the manager's callback, for the parts that act on the
        bus for a user (the rest-bus simulation, MQTT commands); the detail does not name
        the bus. The traffic history gets it as a LINE_EVENT (can_restbus_start:
        restbus-start)."""
        self._audit_record(user, action, detail, peer)
        self._history(action.removeprefix("can_").replace("_", "-"), user, detail=detail,
                      peer=peer)

    def _history(self, what: str, user: str = "", hub_sid: int = 0, **details: Any) -> None:
        """A LINE_EVENT in the bus's traffic history (only queued)."""
        hist = self.history
        if hist is not None:
            hist.event(what, user, hub_sid, **details)

    def _audit_record(self, user: str, action: str, detail: str, peer: str) -> None:
        if self._audit is None:
            return
        try:
            self._audit(user, action, detail, peer)
        except Exception:
            self.log.exception("CAN bus %s: writing the audit record failed",
                               self.bus.label())

    def _flush_tx_audit(self, only: Optional[tuple[str, str]] = None, *,
                        final: bool = False) -> None:
        """The can_send records that are due: "N frames, ids ..." for each user and address,
        the first at once, then one per TX_AUDIT_S. `only`: just theirs (a session of
        theirs ends); `final`: all, due or not (the hub stops)."""
        now = time.monotonic()
        with self._lock:
            told = self._tx_audited
            due = [k for k in ([only] if only is not None else list(self._tx_audit))
                   if k in self._tx_audit
                   and (final or k not in told or now - told[k] >= TX_AUDIT_S)]
            pending = [(k, *self._tx_audit.pop(k)) for k in due]
            for k in due:
                told[k] = now
            if only is None:
                for k in [k for k, at in told.items() if now - at >= TX_AUDIT_S]:
                    del told[k]   # (their next record goes at once again)
        for (user, peer), (count,), ids in pending:
            shown = ", ".join(fmt_id(i) for i in sorted(ids, key=lambda x: x & ~CAN_EFF_FLAG)[:8])
            more = " …" if len(ids) > 8 else ""
            self._audit_record(user, "can_send", f"{count} frame(s), ids {shown}{more}", peer)


def periodic_spec(job: Any) -> Optional[tuple[int, int, bytes, int]]:
    """What the scheduler runs for periodic frame `job` (a PeriodicJob): (identifier, flags,
    data, period in ns), as TxScheduler.owned_jobs() tells it; None when it can't be sent.
    Raises ValueError (ConfigError) for an identifier or data that is none."""
    can_id = parse_id(job.can_id)
    data = hex_bytes(job.data)
    flags = (F_FD if job.fd else 0) | (F_BRS if job.fd and job.brs else 0)
    period = int(float(job.period_ms) * 1e6)
    if frame_problem(can_id, flags, len(data), data) or not \
            PERIOD_MIN_NS <= period <= PERIOD_MAX_NS:
        return None
    return can_id, flags, data, period
