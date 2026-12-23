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
acknowledges): nothing more goes in until an echo arrives or the hub flushes. A frame the
adapter does not take because it is away (AdapterMissing: an interface down, a bus being
opened again) stays queued and is tried again a little later; only the hub's reader
decides that the adapter is gone (detach()).

(3.12.0) A burst for a lone sender: the window alone keeps a bus at a fraction of its rate,
since each next frame waits for an echo to cross three threads (the adapter, the hub's
reader, this one) and a few frames cover less than a millisecond of bus time. So while
exactly one session has frames waiting, no periodic job runs, and the path confirmed
frames since its last trouble (`window` echoes in a row since it was stuck, lost or failed
a frame, and since the last error frame the hub saw: a node that stops acknowledging
shows up as error frames at once), up to `tx.burst_ms` of bus time may be inside the
adapter, at most BURST_MAX frames and what the adapter's queue holds (its tx_capacity, or
the most it held when it said TxQueueFull). The window comes back at the next frame handed
over once a second session queues, a periodic job starts or the path has trouble; what is
inside the adapter then goes first, so another session's frame waits at most one burst.
Each session's order, the arbitration between sessions and max_age stay as they were;
`tx.burst_ms` 0 is the window alone.

Periodic jobs run in this module's thread at absolute deadlines (t0 + n * period): the
kernel's CAN_BCM re-arms relative to "now" and drifts (+2.6 % measured at 1 ms), and it
would bypass the hub's queues and accounting. A beat that finds the previous frame still
waiting is skipped and counted.

Everything here is guarded by one condition variable; results go out through the host
(the hub) after it is released."""
from __future__ import annotations

import logging
import sys
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Optional, Protocol

from .backend import AdapterMissing, BackendError, CanBackend, TxQueueFull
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
# a backend without echoes: what the estimate of a frame's end adds for what it can't see
# (the adapter's delay, other nodes' frames in between; see _feed)
_SLOT_PAD_NS = 200_000
# ... and a burst runs only after this long without a frame of another node
_QUIET_NS = 500_000_000
PERIOD_MIN_NS = 100_000              # 0.1 ms, as the config's periodic list
# frames of one periodic job inside the adapter at a time: a confirmation late by more than
# a period (Windows, a busy computer) does not cost the next beat, a bus that takes nothing
# does not fill the adapter with one job's beats
JOB_IN_FLIGHT_MAX = 2
PERIOD_MAX_NS = 3_600 * 1_000_000_000
_EXPIRY_SCAN_NS = 10_000_000         # how often every queued frame's age is looked at
_LOAD_RECHECK_NS = 20_000_000        # generated traffic held back: look again this soon
_FULL_RETRY_NS = 1_000_000           # the adapter said TxQueueFull: try again this soon
_MISSING_RETRY_NS = 100_000_000      # ... AdapterMissing (an interface down, a bus reopening)
_RAW_DLC_BITS = 0x0F << F_RAW_DLC_SHIFT
# Windows: a timed wait on a lock has the system timer's resolution (15.6 ms), time.sleep()
# a high resolution one (Python 3.11 on): short waits sleep instead (a submit then waits at
# most that long)
_FINE_SLEEP_S = 0.02 if sys.platform == "win32" else 0.0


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
                 "job", "queued_ns", "sent_ns", "done_ns", "bus_ns", "ahead_ns")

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
                 "served")

    def __init__(self, session: Session, now: int) -> None:
        self.session = session
        self.items: deque[Pending] = deque()
        self.tokens = -1.0        # rate limit bucket, filled on first use
        self.refill_ns = now
        self.last_done_ns = 0     # when its previous frame went out (for gap_ns)
        self.in_flight = 0
        self.served = 0           # tick it was last picked at (equal identifiers take turns)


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
    # (3.12.0, optional) burst_signals() -> (own frames acknowledged since the last error
    # frame, frames received from other nodes so far): read with the scheduler's lock held,
    # without a lock of the host's; a host without it gives the burst rule no such signal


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
        # sid -> frames taken out of _in_flight whose result the host has not had yet
        # (counted in close_session's frames in flight)
        self._handing: dict[int, int] = {}
        self._jobs: dict[str, _Job] = {}
        self._backend: Optional[CanBackend] = None
        self._confirms = True
        self._capacity = 0           # frames the adapter's queue holds (0: not known)
        self._ok = 0                 # frames confirmed in a row since the last trouble
        self._rx_seen = -1           # the host's count of other nodes' frames, last seen ...
        self._quiet_since = 0        # ... and since when it has not changed
        self._paused: set[str] = set()
        self._flush_dropped = 0      # in-flight frames a flush's down and up dropped
        self._stuck_since = 0.0           # time.time() it got stuck, 0: not stuck
        self._stuck_frame: Optional[dict[str, Any]] = None
        self._tick = 0
        self._next_scan = 0
        self._retry_ns = 0
        self._recheck_ns = 0
        self._job_seq = 0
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
            self._ok = 0
            self._retry_ns = 0   # (a wait for the adapter before is over)
            self._cv.notify_all()

    def detach(self, error: str = "adapter-missing") -> None:
        """The adapter is gone: what was in it failed; queued frames wait (until max_age)."""
        taken: list[int] = []
        with self._cv:
            self._backend = None
            out = self._fail_in_flight_locked(error, taken)
        self._emit_taken(out, taken)

    def pause(self, reason: str) -> None:
        with self._cv:
            self._paused.add(reason)

    def resume(self, reason: str) -> None:
        with self._cv:
            if reason in self._paused:
                self._paused.discard(reason)
                self._cv.notify_all()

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
                q.items.append(Pending(session.id, req, now + age, None, now))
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
        """Fails every queued frame (of every user but `keep_user`) with `code`: the
        transmit lock was taken, transmission was switched off."""
        out: list[TxOutcome] = []
        with self._cv:
            for q in self._queues.values():
                if keep_user is not None and q.session.user == keep_user:
                    continue
                out += [p.outcome(code) for p in q.items]
                q.items.clear()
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
                skipped = self._in_flight.popleft()
                self._done(skipped, now)
                self.failed += 1
                if skipped.job is not None:
                    skipped.job.failed += 1
                lost.append(skipped.outcome("failed", "lost"))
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

    def fail_in_flight(self, error: str) -> None:
        """What is inside the adapter will not come back (bus-off, reconfigured)."""
        taken: list[int] = []
        with self._cv:
            out = self._fail_in_flight_locked(error, taken)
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

    def _fail_in_flight_locked(self, error: str, taken: list[int]) -> list[TxOutcome]:
        out = []
        now = _now_ns()
        flushing = "flush" in self._paused
        self._ok = 0
        while self._in_flight:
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

    def _emit(self, outcomes: list[TxOutcome]) -> None:
        if outcomes:
            self._host.tx_outcomes(outcomes)

    def _run(self) -> None:
        while True:
            out: list[TxOutcome] = []
            estimated: list[Pending] = []
            fine = 0.0
            with self._cv:
                if self._stop:
                    return
                now = _now_ns()
                changed = self._check_stuck(now)
                self._expire(now, out)
                self._fire_jobs(now)
                self._complete_estimated(now, estimated)
                self._feed(now, out)
                if not out and not estimated and not changed:
                    wait = self._wait_s(_now_ns())
                    if 0 < wait < _FINE_SLEEP_S:
                        fine = wait
                    elif wait > _FINE_SLEEP_S > 0:
                        # Windows: a timed wait wakes up to a timer tick (15.6 ms) late,
                        # which a periodic beat would carry: wake that much early and
                        # sleep the rest finely
                        self._cv.wait(wait - _FINE_SLEEP_S)
                    else:
                        self._cv.wait(wait)
            if fine:
                time.sleep(fine)
            try:
                self._emit(out)
                if estimated:
                    self._host.tx_estimated(estimated)
                    if not getattr(self._host, "handles_handing", False):
                        self.handed(p.sid for p in estimated)
                if changed:
                    self._host.tx_state_changed()
            except Exception:  # a host callback must not end transmission for good
                self._host.log.exception("CAN transmit: reporting a result failed")

    def _check_stuck(self, now: int) -> bool:
        if self._stuck_since or not self._in_flight or not self._confirms:
            return False
        oldest = self._in_flight[0]
        if now - oldest.sent_ns < self._stuck_ns(oldest):
            return False
        self._ok = 0
        self._stuck_since = time.time()
        self._stuck_frame = oldest.describe()
        return True

    def _stuck_ns(self, p: Pending) -> int:
        """How long a frame in flight may go without its echo before the path counts as
        stuck: tx.stuck_ms, and for one handed over in a burst the bus time before it."""
        return max(10, self._host.bus.tx.stuck_ms) * 1_000_000 + p.ahead_ns

    def _expire(self, now: int, out: list[TxOutcome]) -> None:
        if now < self._next_scan:
            # between full scans, only the heads (where it matters first)
            for q in self._queues.values():
                while q.items and q.items[0].deadline_ns <= now:
                    out.append(q.items.popleft().outcome("expired"))
                    self.expired += 1
            return
        self._next_scan = now + _EXPIRY_SCAN_NS
        for q in self._queues.values():
            if any(p.deadline_ns <= now for p in q.items):
                keep = deque(p for p in q.items if p.deadline_ns > now)
                for p in q.items:
                    if p.deadline_ns <= now:
                        out.append(p.outcome("expired"))
                        self.expired += 1
                q.items = keep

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
            if job.pending is not None and job.pending.sent_ns == 0:
                # the frame of the beat before never got into the adapter: that beat is
                # skipped, this one takes its place
                job.pending = None
                job.skipped += 1
                job.created -= 1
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

    def _feed(self, now: int, out: list[TxOutcome]) -> None:
        backend = self._backend
        if backend is None or self._paused or self._stuck_since or now < self._retry_ns:
            return
        window = self._window()
        burst_ns = self._burst_ns(now, window)
        limit, busy = window, 0
        if burst_ns:
            limit, busy = self._burst_limit(window), sum(p.bus_ns for p in self._in_flight)
        s = self._host.bus.bus
        while True:
            if len(self._in_flight) >= limit:
                if burst_ns:
                    return
                # (the window is full: what went in may have left one session waiting)
                burst_ns = self._burst_ns(now, window)
                if not burst_ns:
                    return
                limit, busy = self._burst_limit(window), sum(p.bus_ns for p in self._in_flight)
                continue
            pick = self._pick(now)
            if pick is None:
                return
            q, p = pick
            nominal, data = frame_bits(p.can_id, p.flags, p.length)
            bus_ns = int(nominal * 1e9 / max(1, s.bitrate))
            if data:
                bus_ns += int(data * 1e9 / max(1, s.data_bitrate))
            if len(self._in_flight) >= window and busy + bus_ns > burst_ns:
                return   # (the burst's bus time is used up)
            try:
                backend.send(p.can_id, p.flags, p.length, p.data)
            except TxQueueFull:
                if len(self._in_flight) > window:
                    # the most this adapter holds, as it says: no burst asks for more
                    self._capacity = len(self._in_flight)
                self._retry_ns = now + _FULL_RETRY_NS
                return
            except AdapterMissing:
                # The frame was not handed over: it waits, as queued frames do while the
                # adapter is away (until its max_age; a periodic beat is skipped). The
                # backend stays: an interface that is down (ENETDOWN) and set up again, or a
                # bus that is opened again, takes frames again without the reader seeing
                # an error; an adapter that is really gone is the reader's to find out
                # (detach()).
                self._retry_ns = now + _MISSING_RETRY_NS
                self._ok = 0
                return
            except (BackendError, OSError) as e:
                self._take(q, p)
                self.failed += 1
                if p.job is not None:
                    p.job.pending = None
                    p.job.failed += 1
                out.append(p.outcome("failed", str(e) or "send failed"))
                continue
            self._take(q, p)
            p.sent_ns = now
            p.bus_ns = bus_ns
            if burst_ns:
                p.ahead_ns = busy
            busy += bus_ns
            if p.job is not None:
                p.job.in_flight += 1
            if not self._confirms:
                # No echo: the slot frees at the frame's estimated end on the wire (worst-
                # case stuffing: never before its real end on a bus it has to itself) plus
                # _SLOT_PAD_NS for what the estimate can't see: the adapter's delay before
                # it starts, other nodes' frames that win arbitration in between, a frame
                # sent again. Outside a burst every frame pays it, which keeps the estimate
                # behind the wire while the others take less than pad / (frame + pad) of
                # the bus (60 % at 1 Mbit/s, 43 % at 500k): the adapter never holds more
                # than the window. In a burst it is paid once, by the frame that finds the
                # adapter (by the estimate) about to run dry, and the frames after it follow
                # back to back: still safe, because a burst runs only while no other node's
                # frame was seen for _QUIET_NS and no error frame since `window` frames
                # (_burst_ns), so nothing comes between them and the adapter sends what it
                # holds one after the other; the pad still covers its delay before the
                # first. The first frame of another node or an error frame ends the burst
                # at the next hand-over, with at most burst_ms of bus time in the adapter
                # by the estimate, and the pad per frame is back from there on; a queue the
                # adapter says is full (TxQueueFull) caps the bursts at what it held.
                tail = self._in_flight[-1].done_ns if self._in_flight else 0
                if burst_ns:
                    p.done_ns = max(now + _SLOT_PAD_NS, tail) + bus_ns
                else:
                    p.done_ns = max(now, tail) + bus_ns + _SLOT_PAD_NS
            self._in_flight.append(p)
            q.in_flight += 1
            self._tick += 1
            q.served = self._tick

    def _burst_limit(self, window: int) -> int:
        """The frames a burst may have inside the adapter."""
        return max(window, min(BURST_MAX, self._capacity or BURST_MAX))

    def _burst_ns(self, now: int, window: int) -> int:
        """The bus time a lone sender may have inside the adapter now; 0: the window alone
        (tx.burst_ms 0, a periodic job, not exactly one session waiting, trouble since the
        last `window` confirmed frames, an error frame since; without echoes also a frame
        of another node within _QUIET_NS)."""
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
        signals = getattr(self._host, "burst_signals", None)
        if signals is not None:
            clean, rx = signals()
            if clean < window:
                return 0
            if not self._confirms:
                if rx != self._rx_seen:
                    # (the first look: nothing received at all is quiet; else from now)
                    first = self._rx_seen < 0
                    self._rx_seen = rx
                    self._quiet_since = now - _QUIET_NS if first and not rx else now
                if now - self._quiet_since < _QUIET_NS:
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

    def _wait_s(self, now: int) -> float:
        times = [now + 500_000_000]
        for job in self._jobs.values():
            if not job.count or job.created < job.count:
                times.append(job.next_ns)
        if self._in_flight:
            if self._confirms and not self._stuck_since:
                head = self._in_flight[0]
                times.append(head.sent_ns + self._stuck_ns(head))
            elif not self._confirms:
                times.append(self._in_flight[0].done_ns)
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
                    times.append(q.last_done_ns + gap)
        if queued:
            times.append(self._next_scan)
        for t in (self._retry_ns, self._recheck_ns):
            if t > now:
                times.append(t)
        return max(0.0, (min(times) - now) / 1e9)
