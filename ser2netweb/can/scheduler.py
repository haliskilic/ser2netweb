"""The transmit side of a CAN hub: one queue per session, the frames handed to the adapter
a few at a time, periodic jobs.

What this answers: an adapter's transmit queue is first in, first out (a Kvaser Leaf holds
about 128 frames in the device and 10 in the kernel), nothing in it can be taken back but
by taking the interface down, and a frame nobody acknowledges is retried forever, in front
of everybody else's. So the hub keeps the frames itself and lets at most `tx.window` of them
into the adapter ("in flight"); a slot frees when the frame's echo comes back (the
transmission completed), or, for a backend without echoes, after the frame's estimated
time on the wire. When a slot is free, the frame that goes next is the one with the lowest
identifier among the heads of the session queues, as arbitration between the sessions
would pick it if each were a node of its own; sessions with the same identifier take turns.
An in-flight frame without an echo for `tx.stuck_ms` marks the bus stuck (nobody
acknowledges): nothing more goes in until an echo arrives or the hub flushes. When the layer
below lost received frames meanwhile (echoes_lost()), the echo may have been one of them:
such a frame fails as `lost` instead, and the next one goes in. A frame the
adapter does not take because it is away (AdapterMissing: an interface down, a bus being
opened again) stays queued and is tried again a little later; only the hub's reader
decides that the adapter is gone (detach()).

(3.12.0) A burst for a lone sender: the window alone keeps a bus at a fraction of its rate,
since each next frame waits for an echo to cross three threads (the adapter, the hub's
reader, this one) and a few frames cover less than a millisecond of bus time. So on an
adapter that confirms each frame (echoes), while exactly one session has frames waiting,
no periodic job runs, and the path confirmed frames since its last trouble (`window`
echoes in a row since it was stuck, lost or failed a frame, and since the last error frame
the hub saw: a node that stops acknowledging shows up as error frames at once), up to
`tx.burst_ms` of bus time may be inside the adapter, at most BURST_MAX frames and what the
adapter's queue holds (its tx_capacity, or for BURST_FORGET_NS what it held when it said
it was full). The window comes back at the next frame handed over once a second session
queues, a periodic job starts or the path has trouble; what is inside the adapter then goes
first, so another session's frame waits behind at most one burst. Each session's order and
the arbitration between sessions stay as they were; a frame whose max_age would be over
before the burst ahead of it is on the bus is not handed over (it expires as before).
`tx.burst_ms` 0 is the window alone. An adapter without echoes never bursts: the scheduler
only estimates what went out there, and an estimate running ahead of the wire (the
adapter's delay, a bit rate it runs other than configured, other nodes' frames, error
frames it does not report) would lose frames silently, reported as sent.

Periodic jobs run in this module's thread at absolute deadlines (t0 + n * period): the
kernel's CAN_BCM re-arms relative to "now" and drifts (+2.6 % measured at 1 ms), and it
would bypass the hub's queues and accounting. A beat that finds the previous frame still
waiting is skipped and counted.

Everything here is guarded by one condition variable; results go out through the host
(the hub) after it is released. It is also let go while the adapter takes a frame
(_hand_over): a slow adapter (a serial line, python-can's slcan) holds up this module's
thread only, never the hub's others or the event loop. That one frame counts as in flight
from the start, since its echo may come before backend.send() returns."""
from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Optional, Protocol

from .backend import (AdapterMissing, BackendError, CanBackend, NotPermitted, NotSupported,
                      TxQueueFull)
from .frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, F_BRS,
                    F_FD, F_RAW_DLC_SHIFT, TxRequest, fmt_id, frame_bits, len_ok)
from .config import BURST_MS_MAX
from .sim import arbitration_key

# The scheduler's own clock (queue times, gaps, deadlines, periodic beats). perf_counter: the
# monotonic clock with the finest steps everywhere; time.monotonic on Windows before Python
# 3.13 moves in 15.6 ms steps, which a 60 ms gap or a 10 ms period can't live with.
_now_ns = time.perf_counter_ns

if TYPE_CHECKING:
    from .config import CanBusConfig
    from .hub import Session

WINDOW_MAX = 8
BURST_MAX = 32                       # frames inside the adapter during a burst, at most
BURST_FORGET_NS = 60_000_000_000     # what an adapter held when it was full: kept this long
PERIOD_MIN_NS = 100_000              # 0.1 ms, as the config's periodic list
# frames of one periodic job inside the adapter at a time: a confirmation late by more than
# a period (Windows, a busy computer) does not cost the next beat, a bus that takes nothing
# does not fill the adapter with one job's beats
JOB_IN_FLIGHT_MAX = 2
PERIOD_MAX_NS = 3_600 * 1_000_000_000
_EXPIRY_SCAN_NS = 10_000_000         # how often every queued frame's age is looked at
_LOAD_RECHECK_NS = 20_000_000        # generated traffic held back: look again this soon
_ROUND_NS = 1_000_000                # frames are handed over for at most this long in one go
_FULL_RETRY_NS = 1_000_000           # the adapter said TxQueueFull: try again this soon
_MISSING_RETRY_NS = 100_000_000      # ... AdapterMissing (an interface down, a bus reopening)
_RAW_DLC_BITS = 0x0F << F_RAW_DLC_SHIFT
# Windows: a timed wait on a lock has the system timer's resolution (15.6 ms), time.sleep()
# a high resolution one (Python 3.11 on): the last stretch before something that must be on
# time (a periodic beat, the end of a gap) sleeps instead. Nothing ends a sleep, so a submit
# then waits at most that long, and while echoes are expected (each frees a place in the
# window) it sleeps _SLICE_S at a time. Python 3.10's time.sleep() on Windows is as coarse as
# the wait, which an echo or a submit ends: there it waits
def _fine_sleep_s(platform: str, version: tuple[int, ...]) -> float:
    return 0.02 if platform == "win32" and version >= (3, 11) else 0.0


_FINE_SLEEP_S = _fine_sleep_s(sys.platform, sys.version_info[:2])
_SLICE_S = 0.001
_NEVER = 1 << 63                     # a time (ns) that does not come


class TxOutcome(NamedTuple):
    """The end of one request: what the session's `tx` event says, and the frame (for the
    traffic history: can/history.py)."""
    sid: int
    ref: int
    result: str      # sent | expired | flushed | failed | a refusal code
    error: str = ""  # for failed: no-ack, bus-off, adapter-missing, lost, settings, restarted, ...
    seq: int = 0
    ts: int = 0
    hw: int = 0
    can_id: int = 0
    flags: int = 0
    data: bytes = b""
    job: bool = False   # a periodic job's beat: for the traffic history only (no tx event)
    length: int = 0     # (a remote request's: the length it asks for)


class Pending:
    """A request on its way: queued, then in flight."""
    __slots__ = ("sid", "ref", "can_id", "flags", "length", "data", "gap_ns", "deadline_ns",
                 "job", "queued_ns", "sent_ns", "done_ns", "bus_ns", "ahead_ns", "unsure",
                 "number")

    def __init__(self, sid: int, req: TxRequest, deadline_ns: int, job: Optional[_Job],
                 now: int) -> None:
        self.sid = sid
        self.ref = req.ref
        self.can_id = req.can_id
        self.flags = req.flags
        self.length = req.length
        self.data = bytes(req.data)
        self.gap_ns = max(0, req.gap_ns)
        self.deadline_ns = deadline_ns
        self.job = job
        self.queued_ns = now
        self.sent_ns = 0
        self.done_ns = 0
        self.bus_ns = 0     # its time on the wire, estimated when it was handed over
        self.ahead_ns = 0   # handed over in a burst: the bus time inside the adapter before it
        self.number = 0     # of its hand-over (TxScheduler._handed_over)
        self.unsure = False  # received frames were lost while it was in flight: maybe its echo

    def outcome(self, result: str, error: str = "", seq: int = 0, ts: int = 0,
                hw: int = 0) -> TxOutcome:
        return TxOutcome(self.sid, self.ref, result, error, seq, ts, hw, self.can_id,
                         self.flags, self.data, self.job is not None, self.length)

    def describe(self) -> dict[str, Any]:
        return {"id": fmt_id(self.can_id), "len": self.length, "data": self.data.hex(),
                "fd": bool(self.flags & F_FD), "session": self.sid}


class _Queue:
    """One session's transmit queue and what the scheduler keeps about the session."""
    __slots__ = ("session", "items", "tokens", "refill_ns", "last_done_ns", "in_flight",
                 "served", "latest_ns", "scan_ns")

    def __init__(self, session: Session, now: int) -> None:
        self.session = session
        self.items: deque[Pending] = deque()
        self.tokens = -1.0        # rate limit bucket, filled on first use
        self.refill_ns = now
        self.last_done_ns = 0     # when its previous frame went out (for gap_ns)
        self.in_flight = 0
        self.served = 0           # tick it was last picked at (equal identifiers take turns)
        self.latest_ns = 0        # the latest deadline among `items`
        # the earliest deadline (or an earlier time) of a frame that waits behind one with a
        # later deadline: the head alone does not show its end, so the queue is looked
        # through then (with one max_age for all: never)
        self.scan_ns = _NEVER

    def add(self, p: Pending) -> None:
        if not self.items:
            self.latest_ns, self.scan_ns = 0, _NEVER
        if p.deadline_ns < self.latest_ns:
            self.scan_ns = min(self.scan_ns, p.deadline_ns)
        else:
            self.latest_ns = p.deadline_ns
        self.items.append(p)

    def put_back(self, p: Pending) -> None:
        """First in the queue again (the adapter did not take it)."""
        if not self.items:
            self.latest_ns, self.scan_ns = p.deadline_ns, _NEVER
        elif p.deadline_ns > self.items[0].deadline_ns:
            self.latest_ns = max(self.latest_ns, p.deadline_ns)
            self.scan_ns = 0      # (those behind it are looked through again)
        self.items.appendleft(p)

    def expired(self, now: int) -> list[Pending]:
        """Takes every frame whose age is over out of the queue."""
        out: list[Pending] = []
        keep: deque[Pending] = deque()
        latest, scan = 0, _NEVER
        for p in self.items:
            if p.deadline_ns <= now:
                out.append(p)
                continue
            if p.deadline_ns < latest:
                scan = min(scan, p.deadline_ns)
            else:
                latest = p.deadline_ns
            keep.append(p)
        self.items, self.latest_ns, self.scan_ns = keep, latest, scan
        return out


class _Job:
    __slots__ = ("id", "session", "req", "period_ns", "count", "t0_ns", "beat", "next_ns",
                 "created", "sent", "skipped", "failed", "pending", "owned", "last_echo_ns",
                 "intervals", "iv_sum", "note", "source", "source_failed", "in_flight")

    def __init__(self, job_id: str, session: Session, req: TxRequest, period_ns: int,
                 count: int, owned: bool, now: int, note: str = "",
                 source: Optional[Callable[[], Optional[bytes]]] = None) -> None:
        self.id = job_id
        # the data of each beat (None: skip it), asked for with the scheduler's lock held:
        # it must return at once and never call into the hub or the scheduler
        self.source = source
        self.source_failed = False   # it raised (logged once)
        self.session = session
        self.req = req
        self.period_ns = period_ns
        self.count = count
        self.t0_ns = now
        self.beat = 0             # beats that are due or past
        self.next_ns = now
        self.created = 0          # frames it put in the queue
        self.sent = 0
        self.skipped = 0
        self.failed = 0
        self.pending: Optional[Pending] = None
        self.in_flight = 0        # its frames inside the adapter, not confirmed yet
        self.owned = owned        # the hub's own (tx.periodic of the bus config)
        self.last_echo_ns = 0
        self.intervals: deque[int] = deque(maxlen=64)
        self.iv_sum = 0
        self.note = note

    def done(self) -> bool:
        return bool(self.count) and self.created >= self.count and self.pending is None


class SchedulerHost(Protocol):
    """What the scheduler needs from its hub. tx_refusal() and load_percent() are called
    with the scheduler's lock held: they must not wait for a lock of the hub's (the hub
    calls into the scheduler while holding its own); the others are called without it."""
    bus: CanBusConfig
    log: logging.Logger

    def tx_refusal(self, session: Session, can_id: int, flags: int,
                   generated: bool) -> Optional[str]: ...

    def tx_outcomes(self, outcomes: list[TxOutcome]) -> None: ...
    # (a host with handles_handing true gets tx_outcomes(outcomes, handed=[sids]) for
    # results of frames taken out of the adapter's list, and gives the scheduler's
    # handed() back itself, for those and for tx_estimated's entries)

    def tx_estimated(self, entries: list[Pending]) -> None: ...

    def tx_state_changed(self) -> None: ...

    def load_percent(self) -> float: ...
    # (3.12.0, optional) tx_clean() -> own frames acknowledged since the last error frame:
    # read with the scheduler's lock held, without a lock of the host's; a host without it
    # gives the burst rule no such signal


def frame_problem(can_id: int, flags: int, length: int, data: bytes) -> Optional[str]:
    """"bad-frame" or "bad-length" for a request that is no CAN frame, else None."""
    if can_id & CAN_ERR_FLAG or can_id < 0 or can_id > 0xFFFFFFFF:
        return "bad-frame"
    ident = can_id & ~(CAN_EFF_FLAG | CAN_RTR_FLAG)
    if ident > (CAN_EFF_MASK if can_id & CAN_EFF_FLAG else CAN_SFF_MASK):
        return "bad-frame"
    fd = bool(flags & F_FD)
    if flags & ~(F_FD | F_BRS | _RAW_DLC_BITS):
        return "bad-frame"
    if flags & F_BRS and not fd:
        return "bad-frame"
    if fd and can_id & CAN_RTR_FLAG:
        return "bad-frame"      # CAN FD has no remote frames
    if flags & _RAW_DLC_BITS and (fd or length != 8
                                  or not 9 <= (flags >> F_RAW_DLC_SHIFT) & 0x0F <= 15):
        return "bad-frame"
    if not len_ok(length, fd):
        return "bad-length"
    if can_id & CAN_RTR_FLAG:
        return "bad-length" if data else None
    return None if len(data) == length else "bad-length"


class TxScheduler:
    """The transmit queues of one hub, and the thread that feeds the adapter."""

    def __init__(self, host: SchedulerHost) -> None:
        self._host = host
        self._cv = threading.Condition()
        self._queues: dict[int, _Queue] = {}
        self._in_flight: deque[Pending] = deque()
        # the frame the adapter is taking now (the last of _in_flight; the lock is let go
        # meanwhile), and what becomes of it if the adapter does not take it ("": it waits
        # again; else its result: the queued frames were refused or flushed meanwhile)
        self._over: Optional[Pending] = None
        self._over_code = ""
        self._handed_over = 0   # frames given to an adapter so far
        self._over_unsure = False    # echoes_lost() came while the adapter was taking it
        self._unstuck = False        # the stuck state ended with it: to be told
        # sid -> frames taken out of _in_flight whose result the host has not had yet
        # (counted in close_session's frames in flight)
        self._handing: dict[int, int] = {}
        self._jobs: dict[str, _Job] = {}
        self._backend: Optional[CanBackend] = None
        self._confirms = True
        self._capacity = 0           # frames the adapter's queue holds (0: not known)
        self._learned = 0            # ... what it held when it said it was full (0: none)
        self._learned_until = 0      # ... kept until then
        self._ok = 0                 # frames confirmed in a row since the last trouble
        self._paused: set[str] = set()
        self._flush_dropped = 0      # in-flight frames a flush's down and up dropped
        self._stuck_since = 0.0           # time.time() it got stuck, 0: not stuck
        self._stuck_frame: Optional[dict[str, Any]] = None
        self._tick = 0
        self._next_scan = 0
        self._retry_ns = 0
        self._recheck_ns = 0
        self._job_seq = 0
        # the hub's reader has read what the adapter received up to here (time.time_ns())
        self.read_ts = 0
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        self.sent = 0
        self.expired = 0
        self.flushed = 0
        self.failed = 0

    # ------------------------------------------------------------------ lifecycle
    def start(self, name: str = "can-tx") -> None:
        with self._cv:
            if self._thread is not None:
                return
            self._stop = False
            self._thread = threading.Thread(target=self._run, name=name, daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 1.0) -> None:
        with self._cv:
            self._stop = True
            thread, self._thread = self._thread, None
            self._cv.notify_all()
        if thread is not None:
            thread.join(timeout)

    def attach(self, backend: CanBackend) -> None:
        """The adapter is open: feed it."""
        with self._cv:
            self._backend = backend
            self._confirms = bool(getattr(backend, "confirms_tx", True))
            capacity = getattr(backend, "tx_capacity", None)
            self._capacity = capacity if isinstance(capacity, int) and capacity > 0 else 0
            self._learned = self._learned_until = 0
            self._ok = 0
            self._retry_ns = 0   # (a wait for the adapter before is over)
            self._cv.notify_all()

    def detach(self, error: str = "adapter-missing", wait: float = 0.0) -> None:
        """The adapter is gone: what was in it failed; queued frames wait (until max_age).
        `wait`: as pause()'s, before the caller closes the adapter."""
        taken: list[int] = []
        with self._cv:
            self._backend = None
            self._wait_over(wait)
            out = self._fail_in_flight_locked(error, taken)
        self._emit_taken(out, taken)

    def pause(self, reason: str, wait: float = 0.0) -> None:
        """Nothing goes to the adapter until resume(reason). `wait`: not even the frame it is
        taking now: for at most this many seconds until it has it (or refused it)."""
        with self._cv:
            self._paused.add(reason)
            self._wait_over(wait)

    def _wait_over(self, wait: float) -> None:
        """(under _cv) Waits until the adapter has the frame it is taking now."""
        if wait > 0 and threading.current_thread() is not self._thread:
            self._cv.wait_for(lambda: self._over is None, wait)

    def resume(self, reason: str) -> Optional[int]:
        """Ends pause(reason): the number of frames handed over until now (for
        fail_in_flight), None when there was no such pause."""
        with self._cv:
            if reason not in self._paused:
                return None
            self._paused.discard(reason)
            self._cv.notify_all()
            return self._handed_over

    def paused(self) -> frozenset[str]:
        with self._cv:
            return frozenset(self._paused)

    def kick(self) -> None:
        with self._cv:
            self._cv.notify_all()

    # ------------------------------------------------------------------ sessions
    def submit(self, session: Session, requests: list[TxRequest]) -> list[str]:
        """Queues requests of `session`: per request "queued" or the refusal code. Every
        refused request also gets its tx outcome now."""
        host = self._host
        tx = host.bus.tx
        now = _now_ns()
        codes: list[str] = []
        refused: list[TxOutcome] = []
        with self._cv:
            q = self._queue(session, now)
            for req in requests:
                code = (host.tx_refusal(session, req.can_id, req.flags, False)
                        or frame_problem(req.can_id, req.flags, req.length, req.data)
                        or self._rate_check(q, tx.rate_limit, now)
                        or (None if len(q.items) < max(1, tx.session_queue) else "queue-full"))
                if code is not None:
                    codes.append(code)
                    refused.append(TxOutcome(session.id, req.ref, code, can_id=req.can_id,
                                             flags=req.flags, data=bytes(req.data),
                                             length=req.length))
                    continue
                age = req.max_age_ns if req.max_age_ns > 0 else max(1, tx.max_age_ms) * 1_000_000
                q.add(Pending(session.id, req, now + age, None, now))
                codes.append("queued")
            if len(codes) != len(refused):
                self._cv.notify_all()
        self._emit(refused)
        return codes

    def close_session(self, sid: int) -> tuple[list[Pending], int]:
        """Drops a session's queue and jobs (no outcomes: the session is gone). Returns
        the queued requests it dropped and how many of its frames are in the adapter now
        (their echoes come after the close), for the traffic history."""
        with self._cv:
            q = self._queues.pop(sid, None)
            for job_id in [j.id for j in self._jobs.values() if j.session.id == sid]:
                del self._jobs[job_id]
            in_flight = sum(1 for p in self._in_flight if p.sid == sid) + \
                self._handing.get(sid, 0)
            return (list(q.items) if q is not None else []), in_flight

    def handed(self, sids: Any) -> None:
        """The host has the results of these sessions' frames taken out of the adapter's
        list (one sid per frame)."""
        with self._cv:
            handing = self._handing
            for sid in sids:
                n = handing.get(sid, 0) - 1
                if n > 0:
                    handing[sid] = n
                else:
                    handing.pop(sid, None)

    def _taking(self, p: Pending, taken: list[int]) -> None:
        """(under _cv) A frame taken out of _in_flight whose result goes out later."""
        self._handing[p.sid] = self._handing.get(p.sid, 0) + 1
        taken.append(p.sid)

    def _emit_taken(self, outcomes: list[TxOutcome], taken: list[int]) -> None:
        """Results that include frames taken out of the adapter's list (`taken`: their
        sids): the host hands them on and gives handed() back (under its delivery lock,
        so a session's close counts each such frame once)."""
        if getattr(self._host, "handles_handing", False):
            if outcomes or taken:
                self._host.tx_outcomes(outcomes, handed=taken)  # type: ignore[call-arg]
            return
        self._emit(outcomes)
        if taken:
            self.handed(taken)

    def refuse_queued(self, code: str, keep_user: Optional[str] = None) -> int:
        """Fails every queued frame (of every user but `keep_user`) with `code`, and skips
        the periodic beats that wait: the transmit lock was taken, transmission was switched
        off, the adapter only listens."""
        out: list[TxOutcome] = []
        with self._cv:
            for q in self._queues.values():
                if keep_user is not None and q.session.user == keep_user:
                    continue
                out += [p.outcome(code) for p in q.items]
                q.items.clear()
                if self._over is not None and self._over.sid == q.session.id:
                    self._over_code = code
            for job in self._jobs.values():
                if keep_user is None or job.session.user != keep_user:
                    self._skip_waiting(job)
        self._emit(out)
        return len(out)

    # ------------------------------------------------------------------ the reader's side
    def on_echo(self, can_id: int, flags: int, length: int, data: bytes,
                failed: bool = False) -> tuple[Optional[Pending], list[TxOutcome], bool]:
        """An echo came back: the in-flight request it confirms (None: not ours), the
        outcomes of requests before it that were lost on the way (for the caller to
        emit), and whether the stuck state ended. Frees the slot."""
        now = _now_ns()
        lost: list[TxOutcome] = []
        changed = False
        with self._cv:
            index = None
            key = flags & (F_FD | F_BRS)
            for i, p in enumerate(self._in_flight):
                if (p.can_id == can_id and (p.flags & (F_FD | F_BRS)) == key
                        and p.length == length and p.data == data):
                    index = i
                    break
            if self._stuck_since:
                self._stuck_since, self._stuck_frame, changed = 0.0, None, True
            if index is None:
                return None, lost, changed
            for _ in range(index):
                lost.append(self._lose_first(now).outcome("failed", "lost"))
            entry = self._in_flight.popleft()
            self._done(entry, now)
            if failed or index:
                self._ok = 0
            else:
                self._ok += 1
            if failed:
                self.failed += 1
            else:
                self.sent += 1
            job = entry.job
            if job is not None:
                if failed:
                    job.failed += 1
                else:
                    job.sent += 1
                    if job.last_echo_ns:
                        if len(job.intervals) == job.intervals.maxlen:
                            job.iv_sum -= job.intervals[0]
                        interval = now - job.last_echo_ns
                        job.intervals.append(interval)
                        job.iv_sum += interval
                    job.last_echo_ns = now
            self._cv.notify_all()
        return entry, lost, changed

    def echoes_lost(self) -> None:
        """The layer below lost received frames (a socket or adapter that ran over): the
        echoes of what is in flight now may be among them. Such a frame fails as `lost` once
        its time is over and the reader has read past it (read_ts); it does not mean that
        nobody acknowledges. That also ends a stuck state that began before the loss was
        told (it is told only with the next frame that gets through). An adapter without
        echoes has none to lose."""
        with self._cv:
            if not self._confirms:
                return
            for p in self._in_flight:
                if p is self._over:   # (the adapter may have it already: told by _hand_over)
                    self._over_unsure = True
                else:
                    p.unsure = True
            self._cv.notify_all()

    def check(self) -> None:
        """For the hub's reader, now and then: while the adapter is still taking a frame (its
        send() does not return), this module's thread can't look after the rest: the path
        counts as stuck after tx.stuck_ms, and queued frames expire."""
        out: list[TxOutcome] = []
        taken: list[int] = []
        with self._cv:
            if self._over is None:
                return
            now = _now_ns()
            changed = self._check_stuck(now, out, taken)
            self._expire(now, out)
        self._emit_taken(out, taken)
        if changed:
            self._host.tx_state_changed()

    def fail_in_flight(self, error: str, upto: Optional[int] = None) -> None:
        """What is inside the adapter will not come back (bus-off, reconfigured). `upto`: only
        the frames handed over until resume() gave this number."""
        taken: list[int] = []
        with self._cv:
            if upto is not None and not (self._in_flight and self._in_flight[0].number <= upto):
                return
            out = self._fail_in_flight_locked(error, taken, upto)
            self._cv.notify_all()
        self._emit_taken(out, taken)

    def flush(self, in_flight: bool = True) -> int:
        """Fails everything queued (and, when the adapter's queue was flushed too,
        everything in flight) with `flushed`; the stuck state ends."""
        out: list[TxOutcome] = []
        taken: list[int] = []
        changed = False
        with self._cv:
            for q in self._queues.values():
                out += [p.outcome("flushed") for p in q.items]
                q.items.clear()
            for job in self._jobs.values():
                job.pending = None
            self._ok = 0
            self._over_code = "flushed"   # (one the adapter is taking and then refuses)
            if in_flight:
                now = _now_ns()
                while self._in_flight:
                    p = self._in_flight.popleft()
                    self._done(p, now)
                    self._taking(p, taken)
                    if p.job is not None:   # (a periodic job's beat: counted too)
                        self._flush_dropped += 1
                    out.append(p.outcome("flushed"))
                if self._stuck_since:
                    self._stuck_since, self._stuck_frame, changed = 0.0, None, True
            dropped, self._flush_dropped = self._flush_dropped, 0
            count = sum(1 for o in out if not o.job) + dropped
            self.flushed += count
            self._cv.notify_all()
        self._emit_taken(out, taken)
        if changed:
            self._host.tx_state_changed()
        return count

    # ------------------------------------------------------------------ periodic jobs
    def add_job(self, session: Session, req: TxRequest, period_ns: int, count: int = 0, *,
                job_id: str = "", owned: bool = False, note: str = "",
                source: Optional[Callable[[], Optional[bytes]]] = None) -> str:
        """A periodic job; `source`: gives the data of every beat instead of req.data
        (called in the scheduler's thread with its lock held: it must return at once and
        never call into the hub or the scheduler; None skips that beat)."""
        with self._cv:
            if not job_id:
                self._job_seq += 1
                job_id = f"j{self._job_seq}"
            self._jobs[job_id] = _Job(job_id, session, req, period_ns, max(0, count), owned,
                                      _now_ns(), note, source)
            self._cv.notify_all()
        return job_id

    def update_job(self, job_id: str, req: TxRequest) -> bool:
        """Another frame for a job from its next beat on (its timer is kept)."""
        with self._cv:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            job.req = req
            return True

    def remove_job(self, job_id: str) -> Optional[Session]:
        """Removes a job; its session, None when there was none."""
        with self._cv:
            job = self._jobs.pop(job_id, None)
            return job.session if job is not None else None

    def job_session(self, job_id: str) -> Optional[Session]:
        with self._cv:
            job = self._jobs.get(job_id)
            return job.session if job is not None else None

    def jobs(self, sid: Optional[int] = None) -> list[dict[str, Any]]:
        with self._cv:
            out = []
            for job in self._jobs.values():
                if sid is not None and job.session.id != sid:
                    continue
                measured = (job.iv_sum / len(job.intervals) / 1e6) if job.intervals else None
                out.append({"id": job.id, "session": job.session.id,
                            "owned": job.owned, "can_id": fmt_id(job.req.can_id),
                            "fd": bool(job.req.flags & F_FD), "brs": bool(job.req.flags & F_BRS),
                            "data": bytes(job.req.data).hex(), "len": job.req.length,
                            "period_ms": job.period_ns / 1e6, "count": job.count,
                            "sent": job.sent, "skipped": job.skipped, "failed": job.failed,
                            "measured_period_ms": measured, "note": job.note})
            return out

    def job_counts(self, sid: int) -> tuple[int, int]:
        """How many periodic frames of clients there are: of session `sid`, of every session
        (without the hub's own list and the jobs that make their own data, the rest-bus
        simulation's: a database limits those)."""
        with self._cv:
            sids = [j.session.id for j in self._jobs.values() if not j.owned and j.source is None]
        return sids.count(sid), len(sids)

    def senders(self) -> set[int]:
        """The sessions of clients that have periodic frames (job_counts), or a simulation."""
        with self._cv:
            return {j.session.id for j in self._jobs.values() if not j.owned}

    def owned_jobs(self) -> dict[str, tuple[Any, ...]]:
        """The hub's own jobs: id -> (can_id, flags, data, period_ns)."""
        with self._cv:
            return {j.id: (j.req.can_id, j.req.flags, bytes(j.req.data), j.period_ns)
                    for j in self._jobs.values() if j.owned}

    # ------------------------------------------------------------------ status
    def snapshot(self) -> dict[str, Any]:
        with self._cv:
            return {"queued": sum(len(q.items) for q in self._queues.values()),
                    "in_flight": len(self._in_flight),
                    "stuck": bool(self._stuck_since),
                    "stuck_since": self._stuck_since or None,
                    "stuck_frame": dict(self._stuck_frame) if self._stuck_frame else None,
                    "window": self._window(), "confirms": self._confirms,
                    "paused": sorted(self._paused),
                    "sent": self.sent, "expired": self.expired, "flushed": self.flushed,
                    "failed": self.failed}

    def stuck(self) -> bool:
        with self._cv:
            return bool(self._stuck_since)

    def session_counts(self, sid: int) -> tuple[int, int]:
        """(queued, in flight) of one session."""
        with self._cv:
            q = self._queues.get(sid)
            return (len(q.items), q.in_flight) if q is not None else (0, 0)

    # ------------------------------------------------------------------ inside
    def _queue(self, session: Session, now: int) -> _Queue:
        q = self._queues.get(session.id)
        if q is None:
            q = self._queues[session.id] = _Queue(session, now)
        return q

    @staticmethod
    def _rate_check(q: _Queue, rate: int, now: int) -> Optional[str]:
        if rate <= 0:
            return None
        if q.tokens < 0:
            q.tokens = float(rate)
        else:
            q.tokens = min(float(rate), q.tokens + (now - q.refill_ns) * rate / 1e9)
        q.refill_ns = now
        if q.tokens < 1.0:
            return "rate-limit"
        q.tokens -= 1.0
        return None

    def _window(self) -> int:
        return max(1, min(WINDOW_MAX, int(self._host.bus.tx.window or 1)))

    def _done(self, p: Pending, now: int) -> None:
        q = self._queues.get(p.sid)
        if q is not None:
            q.in_flight = max(0, q.in_flight - 1)
            q.last_done_ns = now
        if p.job is not None:
            if p.sent_ns:
                p.job.in_flight = max(0, p.job.in_flight - 1)
            if p.job.pending is p:
                p.job.pending = None

    def _fail_in_flight_locked(self, error: str, taken: list[int],
                               upto: Optional[int] = None) -> list[TxOutcome]:
        out = []
        now = _now_ns()
        flushing = "flush" in self._paused
        self._ok = 0
        while self._in_flight and (upto is None or self._in_flight[0].number <= upto):
            p = self._in_flight.popleft()
            self._done(p, now)
            self._taking(p, taken)
            if flushing:   # (the adapter went down and up for a flush: dropped by it)
                self._flush_dropped += 1
                out.append(p.outcome("flushed"))
                continue
            self.failed += 1
            if p.job is not None:
                p.job.failed += 1
            out.append(p.outcome("failed", error))
        if self._stuck_since:
            self._stuck_since, self._stuck_frame = 0.0, None
        return out

    def _lose_first(self, now: int) -> Pending:
        """(under _cv) The first frame in flight: its echo was lost on the way."""
        p = self._in_flight.popleft()
        self._done(p, now)
        self._ok = 0
        self.failed += 1
        if p.job is not None:
            p.job.failed += 1
        return p

    @staticmethod
    def _skip_waiting(job: _Job) -> None:
        """(under _cv) A periodic job's beat that never got into the adapter is skipped."""
        if job.pending is not None and job.pending.sent_ns == 0:
            job.pending = None
            job.skipped += 1
            job.created -= 1

    def _emit(self, outcomes: list[TxOutcome]) -> None:
        if outcomes:
            self._host.tx_outcomes(outcomes)

    def _run(self) -> None:
        while True:
            out: list[TxOutcome] = []
            taken: list[int] = []
            estimated: list[Pending] = []
            fine = 0.0
            with self._cv:
                if self._stop:
                    return
                now = _now_ns()
                changed = self._check_stuck(now, out, taken)
                self._expire(now, out)
                self._fire_jobs(now)
                self._complete_estimated(now, estimated)
                more = self._feed(now, out, taken)
                changed, self._unstuck = changed or self._unstuck, False
                if not (out or estimated or changed or more or self._stop):
                    wait, exact = self._wait_s(_now_ns())
                    if exact > _FINE_SLEEP_S:
                        # (Windows: a timed wait wakes up to a timer tick (15.6 ms) late,
                        # which a periodic beat would carry: wake that much early and sleep
                        # the rest finely)
                        self._cv.wait(min(wait, exact - _FINE_SLEEP_S))
                    else:
                        fine = min(wait, exact)
                        if self._confirms and self._in_flight and not self._stuck_since:
                            fine = min(fine, _SLICE_S)
            if fine:
                time.sleep(fine)
            try:
                if taken:
                    self._emit_taken(out, taken)
                else:
                    self._emit(out)
                if estimated:
                    self._host.tx_estimated(estimated)
                    if not getattr(self._host, "handles_handing", False):
                        self.handed(p.sid for p in estimated)
                if changed:
                    self._host.tx_state_changed()
            except Exception:  # a host callback must not end transmission for good
                self._host.log.exception("CAN transmit: reporting a result failed")

    def _check_stuck(self, now: int, out: list[TxOutcome], taken: list[int]) -> bool:
        """Whether the path got stuck now, or is no longer. A frame whose echo was lost on the
        way (echoes_lost()) fails instead."""
        changed = False
        while self._in_flight and self._echo_lost(self._in_flight[0], now):
            p = self._lose_first(now)
            self._taking(p, taken)
            out.append(p.outcome("failed", "lost"))
            if self._stuck_since:
                self._stuck_since, self._stuck_frame, changed = 0.0, None, True
        if self._stuck_since:
            return changed
        # (without echoes there are none to miss, but an adapter may never take a frame; that
        # one is the oldest also when a flush has ended it already)
        oldest = self._in_flight[0] if self._in_flight and self._confirms else self._over
        if oldest is None or not self._overdue(oldest, now):
            return changed
        self._ok = 0
        self._stuck_since = time.time()
        self._stuck_frame = oldest.describe()
        return True

    def _echo_lost(self, p: Pending, now: int) -> bool:
        """Received frames were lost while `p` was in flight, and those that came up to its
        time have been read (a reader far behind may still find the echo)."""
        return p.unsure and self._overdue(p, now) and \
            time.time_ns() - self.read_ts <= now - p.sent_ns - self._stuck_ns(p)

    def _stuck_ns(self, p: Pending) -> int:
        """How long a frame in flight may go without its echo before the path counts as
        stuck: tx.stuck_ms, and for one handed over in a burst the bus time before it."""
        return max(10, self._host.bus.tx.stuck_ms) * 1_000_000 + p.ahead_ns

    def _overdue(self, p: Pending, now: int) -> bool:
        return now - p.sent_ns >= self._stuck_ns(p)

    def _expire(self, now: int, out: list[TxOutcome]) -> None:
        # the heads (where it matters first; with one max_age for all, no other frame of a
        # queue ends before its head) ...
        for q in self._queues.values():
            while q.items and q.items[0].deadline_ns <= now:
                out.append(q.items.popleft().outcome("expired"))
                self.expired += 1
        if now < self._next_scan:
            return
        # ... and now and then a queue that has frames which end before one ahead of them
        self._next_scan = now + _EXPIRY_SCAN_NS
        for q in self._queues.values():
            if q.items and q.scan_ns <= now:
                gone = q.expired(now)
                out += [p.outcome("expired") for p in gone]
                self.expired += len(gone)

    def _fire_jobs(self, now: int) -> None:
        for job_id in [j.id for j in self._jobs.values() if j.done()]:
            del self._jobs[job_id]
        for job in self._jobs.values():
            if now < job.next_ns or (job.count and job.created >= job.count):
                continue
            beats = (now - job.next_ns) // job.period_ns + 1
            job.beat += beats
            job.next_ns = job.t0_ns + job.beat * job.period_ns
            req = job.req
            # (the frame of the beat before never got into the adapter: that beat is
            # skipped, this one takes its place)
            self._skip_waiting(job)
            # (a beat before inside the adapter, not confirmed yet: this one goes too, up
            # to JOB_IN_FLIGHT_MAX of them)
            if (job.pending is not None and job.in_flight >= JOB_IN_FLIGHT_MAX) or \
                    self._host.tx_refusal(job.session, req.can_id, req.flags, True):
                job.skipped += beats
                continue
            q = self._queue(job.session, now)
            if self._rate_check(q, self._host.bus.tx.rate_limit, now):
                job.skipped += beats
                continue
            job.skipped += beats - 1
            if job.source is not None:
                data = self._beat_data(job)
                if data is None:
                    job.skipped += 1
                    continue
                req = job.req = req._replace(data=data, length=len(data))
            job.pending = Pending(job.session.id, req, job.next_ns, job, now)
            job.created += 1

    def _beat_data(self, job: _Job) -> Optional[bytes]:
        """The data of a job's beat from its source (None: skip the beat)."""
        try:
            data = job.source() if job.source is not None else None
        except Exception:
            if not job.source_failed:   # once per job: it would say the same every beat
                job.source_failed = True
                self._host.log.exception("CAN transmit: periodic frame %s: its data could "
                                         "not be made; those beats are skipped", job.id)
            return None
        if data is None:
            return None
        data = bytes(data)
        req = job.req
        if frame_problem(req.can_id, req.flags, len(data), data):
            return None
        return data

    def _complete_estimated(self, now: int, out: list[Pending]) -> None:
        if self._confirms:
            return
        while self._in_flight and self._in_flight[0].done_ns <= now:
            p = self._in_flight.popleft()
            self._done(p, now)
            self._handing[p.sid] = self._handing.get(p.sid, 0) + 1   # (until tx_estimated)
            self.sent += 1
            self._ok += 1
            if p.job is not None:
                p.job.sent += 1
            out.append(p)

    def _feed(self, now: int, out: list[TxOutcome], taken: list[int]) -> bool:
        """Hands frames to the adapter (under _cv, which is let go while it takes each one:
        everything is looked at anew after it). True: there may be more to hand over now.
        One call hands over at most as many frames as may be inside the adapter, and for at
        most _ROUND_NS: beats that are due and results are not kept waiting by a sender
        whose echoes come as fast."""
        started, handed = now, 0
        while True:
            backend = self._backend
            if (backend is None or self._stop or self._paused or self._stuck_since
                    or now < self._retry_ns):
                return False
            window = self._window()
            burst_ns = self._burst_ns(now, window)
            limit = self._burst_limit(window, now) if burst_ns else window
            inside = len(self._in_flight)
            if inside >= limit:
                return False
            if handed >= limit or now - started >= _ROUND_NS:
                return True
            pick = self._pick(now)
            if pick is None:
                return False
            q, p = pick
            s = self._host.bus.bus
            nominal, data = frame_bits(p.can_id, p.flags, p.length)
            est = nominal * 1e9 / max(1, s.bitrate)
            if data:
                est += data * 1e9 / max(1, s.data_bitrate)
            bus_ns = int(est)
            busy = sum(x.bus_ns for x in self._in_flight) if burst_ns else 0
            beyond = inside >= window   # (in a burst: beyond the window)
            if beyond and (busy + bus_ns > burst_ns or p.deadline_ns < now + busy):
                # the burst's bus time is used up, or the frame's max_age would be over
                # before what is ahead of it is on the bus: it waits (and expires as it
                # would have behind the window)
                return False
            error = self._hand_over(backend, q, p, now, bus_ns, busy)
            now = _now_ns()
            handed += 1
            if error is None:
                continue
            # TxQueueFull: it waits. AdapterMissing: so it does, as queued frames do while
            # the adapter is away (until its max_age; a periodic beat is skipped). The
            # backend stays: an interface that is down (ENETDOWN) and set up again, or a bus
            # that is opened again, takes frames again without the reader seeing an error;
            # an adapter that is really gone is the reader's to find out (detach()).
            # Beyond the window any other error is most likely a full queue the backend did
            # not recognise as one (python-can's interfaces each say it their own way): the
            # frame waits as for TxQueueFull, the bursts stay below what the adapter held,
            # and the window is back until `window` frames are confirmed; a real fault fails
            # the frame there, as always.
            missing = isinstance(error, AdapterMissing)
            full = isinstance(error, TxQueueFull) or (
                beyond and not missing and not isinstance(error, (NotSupported, NotPermitted)))
            self._not_taken(q, p, "" if missing or full else str(error) or "send failed",
                            out, taken)
            if not missing and not full:
                continue
            if self._backend is not backend:
                return True   # (another adapter by now: this one's trouble is over)
            if missing or not isinstance(error, TxQueueFull):
                self._ok = 0
            if full and beyond:
                self._learn_capacity(now, inside)
            self._retry_ns = now + (_MISSING_RETRY_NS if missing else _FULL_RETRY_NS)
            return False

    def _hand_over(self, backend: CanBackend, q: _Queue, p: Pending, now: int, bus_ns: int,
                   ahead_ns: int) -> Optional[Exception]:
        """(under _cv, which is let go while the adapter takes the frame) Gives `p` to the
        adapter; what it raised, None when it took it. The frame is in flight from here on;
        meanwhile its echo may come, or a flush or a lost adapter may have ended it."""
        self._take(q, p)
        # no echoes: the slot frees after the frame's estimated time on the wire and 0.2 ms
        # for the adapter (and never a burst: _burst_ns)
        before = self._in_flight[-1].done_ns if self._in_flight else 0
        extra = bus_ns + 200_000
        p.sent_ns, p.bus_ns, p.ahead_ns = now, bus_ns, ahead_ns
        if not self._confirms:
            p.done_ns = max(now, before) + extra
        if p.job is not None:
            p.job.in_flight += 1
        self._handed_over += 1
        p.number = self._handed_over
        self._in_flight.append(p)
        q.in_flight += 1
        self._over, self._over_code, self._over_unsure = p, "", False
        error: Optional[Exception] = None
        self._cv.release()
        try:
            backend.send(p.can_id, p.flags, p.length, p.data)
        except (BackendError, OSError) as e:
            error = e
        finally:
            self._cv.acquire()
            self._over = None
            if self._stuck_since:   # (check(): it took long; the next round looks again)
                self._stuck_since, self._stuck_frame, self._unstuck = 0.0, None, True
            if self._paused or self._backend is not backend:
                self._cv.notify_all()   # (_wait_over())
        if error is None:   # the adapter has it only now: its times count from here
            self._tick += 1
            q.served = self._tick
            p.sent_ns = _now_ns()
            p.unsure = p.unsure or self._over_unsure
            if p.done_ns:
                p.done_ns = max(p.sent_ns, before) + extra
        return error

    def _not_taken(self, q: _Queue, p: Pending, error: str, out: list[TxOutcome],
                   taken: list[int]) -> None:
        """(under _cv) The adapter did not take `p`. With an `error` it fails; without one it
        waits again, first in its queue (a periodic beat: with its job), unless its session
        closed or what waits was refused or flushed meanwhile."""
        if not self._in_flight or self._in_flight[-1] is not p:
            return   # (its result is out already: a flush, a lost adapter)
        self._in_flight.pop()
        q.in_flight = max(0, q.in_flight - 1)
        p.sent_ns = p.done_ns = p.bus_ns = p.ahead_ns = 0
        job, code = p.job, self._over_code
        if job is not None:
            job.in_flight = max(0, job.in_flight - 1)
        if not error and self._queues.get(p.sid) is not q:
            error = "session-closed"   # (the close counted it among those in flight)
        if not error and job is not None:
            if code and job.pending is p:
                self._skip_waiting(job)
            return
        if not error and not code:
            q.put_back(p)
            return
        if error:
            self.failed += 1
            if job is not None:
                job.failed += 1
                if job.pending is p:
                    job.pending = None
        elif code == "flushed":
            self.flushed += 1
        self._taking(p, taken)
        out.append(p.outcome("failed", error) if error else p.outcome(code))

    def _learn_capacity(self, now: int, held: int) -> None:
        """The adapter said its queue is full with `held` frames in flight inside: no burst
        asks for more for a while (BURST_FORGET_NS; it may have been full of another
        program's frames)."""
        self._learned = held
        self._learned_until = now + BURST_FORGET_NS

    def _burst_limit(self, window: int, now: int) -> int:
        """The frames a burst may have inside the adapter."""
        limit = min(BURST_MAX, self._capacity or BURST_MAX)
        if self._learned and now < self._learned_until:
            limit = min(limit, self._learned)
        return max(window, limit)

    def _burst_ns(self, now: int, window: int) -> int:
        """The bus time a lone sender may have inside the adapter now; 0: the window alone
        (an adapter without echoes, tx.burst_ms 0, a periodic job, not exactly one session
        waiting, trouble since the last `window` confirmed frames, an error frame since)."""
        if not self._confirms:
            return 0
        try:
            ms = min(max(int(getattr(self._host.bus.tx, "burst_ms", 0)), 0), BURST_MS_MAX)
        except (TypeError, ValueError, OverflowError):
            return 0
        if not ms or self._jobs or self._ok < window:
            return 0
        lone = False
        for q in self._queues.values():
            if q.items:
                if lone:
                    return 0
                lone = True
        if not lone:
            return 0
        clean = getattr(self._host, "tx_clean", None)
        if clean is not None and clean() < window:
            return 0
        return ms * 1_000_000

    def _take(self, q: _Queue, p: Pending) -> None:
        if p.job is None:
            q.items.popleft()

    def _pick(self, now: int) -> Optional[tuple[_Queue, Pending]]:
        best: Optional[tuple[tuple[int, int], _Queue, Pending]] = None
        for q in self._queues.values():
            if not q.items:
                continue
            p = q.items[0]
            if p.gap_ns and (q.in_flight or now < q.last_done_ns + p.gap_ns):
                continue
            key = (arbitration_key(p.can_id, p.flags), q.served)
            if best is None or key < best[0]:
                best = (key, q, p)
        held = False
        ceiling = float(self._host.bus.tx.max_load_percent or 0)
        for job in self._jobs.values():
            jp = job.pending
            if jp is None or jp.sent_ns:
                continue
            if ceiling and self._host.load_percent() > ceiling:
                held = True
                continue
            q = self._queue(job.session, now)
            key = (arbitration_key(jp.can_id, jp.flags), q.served)
            if best is None or key < best[0]:
                best = (key, q, jp)
        self._recheck_ns = now + _LOAD_RECHECK_NS if held else 0
        return (best[1], best[2]) if best is not None else None

    def _wait_s(self, now: int) -> tuple[float, float]:
        """(seconds until there is something to do, unless something wakes the thread;
        seconds until the next thing that must be on time: a beat, the end of a gap or of a
        frame's estimated time, another try)."""
        times = [now + 500_000_000]
        exact = [_NEVER]
        for job in self._jobs.values():
            if not job.count or job.created < job.count:
                exact.append(job.next_ns)
        if self._in_flight:
            if self._confirms and not self._stuck_since:
                head = self._in_flight[0]
                times.append(head.sent_ns + self._stuck_ns(head))
            elif not self._confirms:
                exact.append(self._in_flight[0].done_ns)
        queued = False
        for q in self._queues.values():
            if q.items:
                queued = True
                times.append(q.items[0].deadline_ns)
                gap = q.items[0].gap_ns
                # (a gap that is over already is no reason to wake: when the frame could
                # not go anyway, paused, stuck or without an adapter, that would spin;
                # resume(), attach() and an echo wake the thread)
                if gap and not q.in_flight and q.last_done_ns + gap > now:
                    exact.append(q.last_done_ns + gap)
        if queued:
            times.append(self._next_scan)
        if self._retry_ns > now:
            exact.append(self._retry_ns)
        if self._recheck_ns > now:
            times.append(self._recheck_ns)
        return max(0.0, (min(times) - now) / 1e9), max(0.0, (min(exact) - now) / 1e9)
