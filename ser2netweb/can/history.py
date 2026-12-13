"""A CAN bus's traffic history (ser2netweb/history/): what its hub sees and does, written
into the bus's line of the history (state.history.line("c-<bus id>")).

CanManager gives each hub a BusHistory (hub.history) before the hub starts. The hub calls
its methods from its own threads (the reader, the scheduler, the status thread, the callers
of its methods); each of them only queues (a deque append, and a wake-up of the feed's
thread when it sleeps), stamped with the time it happened. One thread per hub
(can-hist-<name>) takes what was queued, in order, and hands it to the line, whose store
queues it again for the history's writers:

  * every frame the hub delivers: received frames, error frames and frames another program
    of this computer sent through the adapter (F_TX, origin -1) are CAN_RX records (sid 0);
    the echo of a frame a session sent (origin > 0) is a CAN_TX record "ok" of that
    session, with the time its transmission completed (on an adapter without echoes,
    confirms_tx false in the adapter event: once its time on the wire is over);
  * every frame a session sent that never reached the bus is a CAN_TX record of it:
    "expired", "failed" (failed, flushed, still queued when the session closed: error
    session-closed; also a periodic beat's) or "refused" (the transmit policy). Refusals are
    recorded one by one up to REFUSED_EACH per session and REFUSED_S; beyond that they are
    counted and a LINE_EVENT tx-refused {count, refusals {code: n}, first_id, last_id,
    first_ts, last_ts} of the session says so (a client that may not send can't roll the
    history over);
  * sessions (web pages, REST calls, native streams, socketcand / slcan / cannelloni /
    pcap clients, MQTT, jobs): SESSION_OPEN with kind, user, role, peer, may_tx and the
    hub's own number of the session (hub_session); SESSION_CLOSE with the reason and
    frames_in (frames delivered to it), frames_out (sent), refused, expired, failed, lost
    (what its own buffer dropped) and refusals ({code: count}). A session that closes with
    frames in the adapter has its SESSION_CLOSE written after their echoes (or failures),
    at most CLOSE_GRACE_S later, so they are its records; a frame of it that ends even
    later is still recorded under it (after its close). Refusals of a session that closed
    (its client still sending) are not recorded. Only the identity of a closed session is
    kept (never its buffers);
  * LINE_EVENTs (`what`): bus-start / bus-stop, adapter (running with confirms_tx, missing,
    failed), bus-state (error-active, error-warning, error-passive, bus-off),
    bus-restarted (the controller's restart counter), bus-restart (asked for by a user),
    settings (bit timing and modes set, by whom), lock (taken, released, expired: tx and
    config), flush, identify, tx-refused, <job kind>-start / <job kind>-end (replay-,
    capture-, export-, the driver tests', the bit-rate scan's), restbus-start /
    restbus-stop; from outside the hub (bus_event()): lease-begin / lease-extend /
    lease-end (USB/IP), live-change (change: added, changed, removed), start, stop,
    restart — each with the user who did it. (save-default and revert of a bus are
    live.py's, as for the mappings.)

The history session numbers are the store's (they go on across restarts); the hub's own
numbers start at 1 with every start of the hub. Session.history_sid has the session's
number in the history once it is open there.

Loss is never silent. The queue and the frames held for the line together hold at most
QUEUE_FRAMES frames (and transmit results); beyond that a batch of the hub is dropped and
counted. The feed's thread finds the gap by the sequence numbers, takes those frames from
the hub's ring while it still has them, and writes a GAP record {"why": "hub-queue-full",
"frames": n, "first_seq": a, "last_seq": b} for the rest (the sequence numbers are the
hub's: they start again with every start of the hub). Frames the adapter or the kernel
dropped before the hub saw them are a GAP record "adapter-dropped". When the history's
memory budget has no room (its writers are behind), the thread holds the frames and the
transmit results and offers them again (smaller parts first, then every RETRY_S), so its
own queue fills up first and the ring covers what it then drops. Frames and transmit
results are handed over in runs (offer_can_rx, offer_can_tx_many), and the thread lets the
GIL go after BREATHE_EVERY_S of work in a row (not while it is behind).

A line whose history is off (or not open yet) takes nothing. A session already open when
the history comes on is opened in it when it next does something (SESSION_OPEN with
"late": true and "since", the time it was opened in the hub); so is every session open
when the line's store is replaced (history switched off and on again).
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict, deque
from typing import TYPE_CHECKING, Any, Iterable, NamedTuple, Optional

from .frame import F_TX, fmt_id

if TYPE_CHECKING:
    from .backend import LinkInfo
    from .hub import Session
    from .scheduler import TxOutcome

LOG = logging.getLogger("ser2net.can.history")

QUEUE_FRAMES = 100_000   # frames queued and held for the line, at most (then dropped, counted)
OFFER_FRAMES = 512       # frames handed to the line at a time (the writer packs one at a go)
OFFER_MIN = 64           # ... at least, when the history's memory budget is short of room
OFFER_TX = 128           # transmit results at a time (their records are built in this thread:
                         # about 0.3 ms of CPU for 128, so the thread yields that often)
RING_CHUNK = 5000        # frames taken from the ring at a time to fill a gap
RETRY_S = 0.05           # how often frames the history had no room for are offered again
TICK_S = 0.5             # the thread looks for frames dropped at the end of a burst this often
GATHER_S = 0.05          # after frames, the thread lets more gather this long (fewer wake-ups
                         # in a busy reader); a session or an event cuts it short
STOP_S = 2.0             # how long stop() waits for what is queued to reach the line
REFUSED_EACH = 20        # refusals of one session recorded one by one per REFUSED_S ...
REFUSED_S = 1.0          # ... the rest counted into one tx-refused event
CLOSE_GRACE_S = 1.0      # a closed session's SESSION_CLOSE waits this long for its frames
CLOSED_KEPT = 4096       # closed sessions whose identity is kept (late echoes; ~200 B each)
BREATHE_EVERY_S = 0.001  # the thread works this long in a row at most, then lets the GIL go
BREATHE_S = 0.0001       # ... for this long (unless it is behind)

# the queue's items (the first element of each tuple)
_FRAMES, _TX, _OPEN, _CLOSE, _EVENT, _SYNC = range(6)

# the hub's states the adapter event leaves out (bus-start / bus-stop say so)
_QUIET_STATES = frozenset({"starting", "stopped"})


class _Who(NamedTuple):
    """What the history needs of a closed hub session (its frames that end later): never
    the Session itself, which holds the client's buffers."""
    id: int
    kind: str
    peer: str
    user: str
    role: str
    may_tx: bool
    opened: float


class _Tx(NamedTuple):
    """A frame of a CAN_TX record that did not reach the bus (line.can_tx() reads these)."""
    ts: int
    can_id: int
    flags: int
    data: bytes
    length: int = 0   # (a remote request's DLC)


class _Refused:
    """One session's refusals in the current REFUSED_S window."""

    __slots__ = ("start", "each", "held", "codes", "first_id", "last_id", "first_ts",
                 "last_ts")

    def __init__(self, start: float) -> None:
        self.start = start
        self.each = 0            # recorded one by one in this window
        self.held = 0            # counted only
        self.codes: dict[str, int] = {}
        self.first_id = self.last_id = 0
        self.first_ts = self.last_ts = 0

    def summary(self) -> dict[str, Any]:
        return {"count": self.held, "refusals": dict(self.codes),
                "first_id": fmt_id(self.first_id), "last_id": fmt_id(self.last_id),
                "first_ts": self.first_ts, "last_ts": self.last_ts}


def tx_result(result: str) -> str:
    """The CAN_TX record's result (history.records.CAN_RESULTS) of a scheduler result."""
    if result == "sent":
        return "ok"
    if result == "expired":
        return "expired"
    if result in ("failed", "flushed"):
        return "failed"
    return "refused"


class BusHistory:
    """The history feed of one hub (see the module docstring). `line`: the bus's
    history.manager.Line (or anything with its methods); `queue_frames`: for tests."""

    def __init__(self, hub: Any, line: Any, *, queue_frames: int = QUEUE_FRAMES,
                 log: Optional[logging.Logger] = None) -> None:
        self.hub = hub
        self.line = line
        self.queue_frames = max(1, int(queue_frames))
        self.log = log or LOG
        self._q: deque[tuple[Any, ...]] = deque()
        self._mu = threading.Lock()
        self._wake = threading.Event()
        self._urgent = threading.Event()   # a session or an event waits: no gathering
        self._queued = 0           # frames and transmit results in _q (under _mu)
        self._held = 0             # ... and in _pending (the thread's; read by frames())
        self._dropped = 0          # frames dropped since the thread last looked (under _mu)
        self._closed = False       # stop(): nothing more is taken
        self._thread: Optional[threading.Thread] = None
        # what was said last (under _mu)
        self._link_state: Optional[str] = None
        self._restarts: Optional[int] = None
        self._adapter: Optional[tuple[str, str]] = None
        self._refused: dict[int, _Refused] = {}           # hub sid -> this window's
        self._refusals: dict[int, dict[str, int]] = {}    # hub sid -> every refusal by code
        self._gone: OrderedDict[int, None] = OrderedDict()  # closed hub sids (under _mu)
        # the thread's own
        self._last_seq = int(getattr(hub, "_seq", 0) or 0)
        # what waits to be handed to the line, in order: frames (CAN_RX) and
        # ("tx", history sid, frame, result, hub sid) items (CAN_TX)
        self._pending: list[Any] = []
        self._sids: dict[int, int] = {}          # hub session id -> history session id
        self._open: dict[int, Session] = {}      # the hub's open sessions
        # closed sessions: hub sid -> [_Who, history sid, the store it is in]
        self._closed_sessions: OrderedDict[int, list[Any]] = OrderedDict()
        self._slice_end = 0.0      # _breathe(): when the thread lets the GIL go next
        # closes waiting for frames still in the adapter: hub sid -> its close
        self._closing: dict[int, dict[str, Any]] = {}
        self._store: Any = getattr(line, "store", None)
        self._give_up = 0.0        # stopping: monotonic time held frames are given up
        # what it did (for the hub's status)
        self.recorded = 0          # frames handed to the line while it recorded
        self.recovered = 0         # frames taken from the ring after the queue dropped them
        self.lost = 0              # frames in GAP records

    # ---------------------------------------------------------------- life
    def start(self) -> None:
        with self._mu:
            if self._thread is not None:
                return
            self._closed = False
            name = getattr(getattr(self.hub, "bus", None), "label", lambda: "bus")()
            self._thread = threading.Thread(target=self._run, name=f"can-hist-{name}",
                                            daemon=True)
        self._thread.start()

    def stop(self, timeout: float = STOP_S) -> None:
        """Takes nothing more, hands what is queued to the line (and frames dropped at the
        end, from the ring; the closes waiting for frames) and ends the thread: at most
        `timeout` seconds."""
        self._give_up = time.monotonic() + max(0.0, timeout - 0.2)   # (before _closed)
        with self._mu:
            self._closed = True
            thread = self._thread
        self._urgent.set()
        self._wake.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.1, timeout))

    def sync(self, timeout: float = STOP_S) -> bool:
        """Waits until what was queued before the call is handed to the line (frames the
        queue dropped at the end of a burst included, from the ring); for a replay about to
        read the history, a test. False when that took longer than `timeout`."""
        with self._mu:
            running = self._thread is not None and not self._closed
        if not running:
            return True
        done = threading.Event()
        self._put((_SYNC, done))
        return done.wait(timeout)

    @property
    def recording(self) -> bool:
        return bool(getattr(self.line, "recording", False))

    def describe(self) -> dict[str, Any]:
        """For the hub's status: recording (the line has a store), frames (handed to it),
        recovered (from the ring), lost (in GAP records), queued (waiting now)."""
        with self._mu:
            queued = self._queued + self._held
        return {"recording": self.recording, "frames": self.recorded,
                "recovered": self.recovered, "lost": self.lost, "queued": queued}

    # ---------------------------------------------------------------- the hub's side
    def frames(self, frames: list[Any], dropped: int = 0) -> None:
        """A batch the hub delivered (its reader, or the scheduler for an adapter without
        echoes; with the hub's delivery lock held, so in the order of their sequence
        numbers), and how many frames the adapter dropped before them."""
        n = len(frames)
        with self._mu:
            if self._closed:
                return
            if n and self._queued + self._held + n > self.queue_frames:
                self._dropped += n
                if not dropped:
                    return
                frames, n = [], 0
            self._queued += n
            self._q.append((_FRAMES, frames, dropped))
        if not self._wake.is_set():
            self._wake.set()

    def outcomes(self, outcomes: Iterable[TxOutcome]) -> None:
        """The results of the hub's transmit path; those that did not reach the bus become
        CAN_TX records (the others are the echoes frames() has); refusals within bounds
        (see the module docstring)."""
        now = time.time_ns()
        summaries: list[tuple[int, dict[str, Any]]] = []
        with self._mu:
            if self._closed:
                return
            for o in outcomes:
                if o.result == "sent":
                    continue
                tx = _Tx(o.ts or now, o.can_id, o.flags, o.data, o.length)
                if tx_result(o.result) == "refused":
                    if o.sid in self._gone:   # (its client still sending after the close)
                        continue
                    codes = self._refusals.setdefault(o.sid, {})
                    codes[o.result] = codes.get(o.result, 0) + 1
                    if not self._count_refused(o.sid, o.result, tx, summaries):
                        continue
                self._queued += 1
                self._q.append((_TX, o.sid, tx, o.result))
            for sid, details in summaries:
                self._q.append((_EVENT, "tx-refused", "", sid, details, now))
        if summaries:
            self._urgent.set()
        if not self._wake.is_set():
            self._wake.set()

    def _count_refused(self, sid: int, code: str, tx: _Tx,
                       summaries: list[tuple[int, dict[str, Any]]]) -> bool:
        """(under _mu) Whether this refusal is recorded on its own; else it is counted in
        its session's window (a window that ended goes into `summaries`)."""
        mono = time.monotonic()
        w = self._refused.get(sid)
        if w is None or mono - w.start >= REFUSED_S:
            if w is not None and w.held:
                summaries.append((sid, w.summary()))
            w = self._refused[sid] = _Refused(mono)
        if w.each < REFUSED_EACH and self._queued + self._held < self.queue_frames:
            w.each += 1
            return True
        if not w.held:
            w.first_id, w.first_ts = tx.can_id, tx.ts
        w.held += 1
        w.codes[code] = w.codes.get(code, 0) + 1
        w.last_id, w.last_ts = tx.can_id, tx.ts
        return False

    def session_open(self, s: Session) -> None:
        self._put((_OPEN, s, time.time_ns()))

    def session_close(self, s: Session, reason: str = "", in_flight: int = 0) -> None:
        """The session closed; `in_flight`: its frames still in the adapter (their echoes
        or failures come later, and the close is written after them)."""
        ts = time.time_ns()
        lost = getattr(s.sink, "lost", None)
        counters: dict[str, Any] = {
            "frames_in": s.rx_frames, "frames_out": s.tx_ok, "refused": s.tx_refused,
            "expired": s.tx_expired, "failed": s.tx_failed,
            "lost": lost if isinstance(lost, int) else s.rx_lost}
        with self._mu:
            if self._closed:
                return
            w = self._refused.pop(s.id, None)
            if w is not None and w.held:
                self._q.append((_EVENT, "tx-refused", "", s.id, w.summary(), ts))
            refusals = self._refusals.pop(s.id, None)
            if refusals:
                counters["refusals"] = refusals
            self._gone[s.id] = None
            while len(self._gone) > CLOSED_KEPT:
                self._gone.popitem(last=False)
            self._q.append((_CLOSE, s, reason or "closed", counters, in_flight, ts))
        self._urgent.set()
        if not self._wake.is_set():
            self._wake.set()

    def event(self, what: str, user: str = "", hub_sid: int = 0, **details: Any) -> None:
        """A LINE_EVENT of the bus: what happened, by whom (and which hub session did it)."""
        self._put((_EVENT, what, user, hub_sid, details, time.time_ns()))

    def link(self, link: LinkInfo) -> None:
        """The link as the hub reads it now (twice a second, and after an error frame):
        a bus-state event when its state changed, bus-restarted when the controller's
        restart counter went up (compared and queued under one lock: in the order seen)."""
        state, restarts = link.state, link.restarts
        tec, rec = link.tec, link.rec
        with self._mu:
            if self._closed:
                return
            previous = self._link_state
            self._link_state = state
            before = self._restarts
            if restarts is not None:
                self._restarts = restarts
            now = time.time_ns()
            queued = False
            if state != previous and state != "unknown":
                self._q.append((_EVENT, "bus-state", "", 0, {
                    "state": state, "previous": previous, "tec": tec, "rec": rec}, now))
                queued = True
            if restarts is not None and before is not None and restarts > before:
                self._q.append((_EVENT, "bus-restarted", "", 0, {
                    "restarts": restarts, "count": restarts - before}, now))
                queued = True
        if queued:   # (a reading that changed nothing leaves the frames gathering)
            self._urgent.set()
            if not self._wake.is_set():
                self._wake.set()

    def adapter(self, state: str, error: str = "", **details: Any) -> None:
        """The hub's state changed (running: the adapter is open; adapter-missing, error,
        lent): an adapter event, once per state and error text."""
        if state in _QUIET_STATES:
            return
        with self._mu:
            if self._closed or self._adapter == (state, error):
                return
            self._adapter = (state, error)
            self._q.append((_EVENT, "adapter", "", 0, {"state": state, "error": error,
                                                       **details}, time.time_ns()))
        self._urgent.set()
        if not self._wake.is_set():
            self._wake.set()

    def _put(self, item: tuple[Any, ...]) -> None:
        if self._closed:
            return
        self._q.append(item)
        self._urgent.set()
        if not self._wake.is_set():
            self._wake.set()

    # ---------------------------------------------------------------- the thread
    def _run(self) -> None:
        while True:
            self._wake.wait(TICK_S)
            self._wake.clear()
            if not self._urgent.is_set():   # (only frames so far: let more of them gather)
                self._urgent.wait(GATHER_S)
            self._urgent.clear()
            self._slice_end = time.perf_counter() + BREATHE_EVERY_S
            try:
                self._drain()
                self._expire()
                if self._closed:
                    self._catch_up()
                    self._offer()
                    if not self._q:
                        self._flush_refused(everything=True)
                        self._close_all()
                        return
                else:
                    with self._mu:
                        dropped = self._dropped and not self._q
                    if dropped:
                        self._catch_up()
                        self._offer()
            except Exception:  # (never end the feed unnoticed: log it, go on)
                self.log.exception("CAN history of %s: handing over failed",
                                   getattr(getattr(self.hub, "bus", None), "id", "?"))
                if self._closed:
                    return

    def _drain(self) -> None:
        q = self._q
        n = 0
        while True:
            try:
                item = q.popleft()
            except IndexError:
                break
            n += 1
            kind = item[0]
            if kind == _FRAMES or not n & 15:   # (a batch of frames is up to 256 of them)
                self._breathe()
            if kind == _FRAMES:
                _k, frames, dropped = item
                with self._mu:
                    self._queued -= len(frames)
                if dropped:
                    self._gap(dropped, "adapter-dropped")
                if frames:
                    self._take(frames)
                self._held = len(self._pending)
                continue
            if kind == _TX:
                _k, hub_sid, tx, result = item
                with self._mu:
                    self._queued -= 1
                self._check_store()
                self._add_tx(hub_sid, tx, tx_result(result))
                self._held = len(self._pending)
                continue
            self._offer()   # (what came before goes first)
            self._check_store()
            if kind == _OPEN:
                _k, s, ts = item
                self._open[s.id] = s
                if self.recording:
                    self._open_in_line(s, ts=ts)
            elif kind == _CLOSE:
                _k, s, reason, counters, in_flight, ts = item
                self._close(s, reason, counters, in_flight, ts)
            elif kind == _EVENT:
                _k, what, user, hub_sid, details, ts = item
                self.line.event(what, user, self._sid(hub_sid) if hub_sid else 0, ts=ts,
                                **details)
            elif kind == _SYNC:
                self._catch_up()
                self._offer()
                item[1].set()
        self._offer()

    def _take(self, frames: list[Any]) -> None:
        """A batch in order of the sequence numbers: what the feed had already (from the
        ring) left out, a gap before it filled from the ring."""
        last = self._last_seq
        if frames[0].seq <= last:
            frames = [f for f in frames if f.seq > last]
            if not frames:
                return
        first = frames[0].seq
        if first > last + 1:
            self._fill(last, first - 1)
        self._last_seq = frames[-1].seq
        self._record(frames)

    def _record(self, frames: list[Any]) -> None:
        if not any(f.origin > 0 for f in frames):
            self._pending.extend(frames)
            return
        for f in frames:
            if f.origin > 0 and f.flags & F_TX:
                self._check_store()
                self._add_tx(f.origin, f, "ok")
            else:
                self._pending.append(f)

    def _add_tx(self, hub_sid: int, frame: Any, result: str) -> None:
        """A CAN_TX record of a hub session, in turn with the frames before it; one of a
        session whose close waits for its frames counts towards that close."""
        self._pending.append(("tx", self._sid(hub_sid), frame, result, hub_sid))

    def _offer(self) -> None:
        """Hands what waits to the line, in order, in runs: up to OFFER_FRAMES frames
        (offer_can_rx), up to OFFER_TX transmit results (offer_can_tx_many; one at a time
        through offer_can_tx on a line without it). While the line's memory budget has no room,
        tries smaller runs, then again every RETRY_S (stopping: until stop()'s time is up,
        then what is left is a GAP record). The handed-over head is removed once."""
        pending = self._pending
        if not pending:
            return
        line = self.line
        offer_rx = getattr(line, "offer_can_rx", None)
        size = OFFER_FRAMES
        n_all = len(pending)
        i = 0
        try:
            while i < n_all:
                is_tx = type(pending[i]) is tuple
                j = i + 1
                end = min(n_all, i + (min(size, OFFER_TX) if is_tx else size))
                while j < end and (type(pending[j]) is tuple) is is_tx:
                    j += 1
                run = pending[i:j]
                if is_tx:
                    taken = self._offer_tx(run)
                elif offer_rx is None:
                    line.can_rx(run)
                    taken = len(run)
                else:
                    taken = len(run) if offer_rx(run) else 0
                if taken:
                    if self.recording:
                        self.recorded += taken
                    if is_tx:   # (a close these frames complete is written right after them)
                        for item in run[:taken]:
                            self._tx_done(item[4], item[3])
                    i += taken
                    self._held = n_all - i
                    self._breathe()
                    continue
                if size > OFFER_MIN:
                    size = max(OFFER_MIN, size // 4)   # (a smaller run may fit)
                    continue
                if self._closed and time.monotonic() >= self._give_up:
                    rest = pending[i:]
                    i = n_all
                    seqs = [x.seq for x in rest if type(x) is not tuple] + \
                           [getattr(x[2], "seq", 0) for x in rest if type(x) is tuple]
                    seqs = [q for q in seqs if q]
                    self._gap(len(rest), "history-busy", min(seqs) if seqs else 0,
                              max(seqs) if seqs else 0, offer=False)
                    break
                self._held = n_all - i
                time.sleep(RETRY_S)
        finally:
            del pending[:i]
            self._held = len(pending)

    def _offer_tx(self, run: list[Any]) -> int:
        """A run of CAN_TX items to the line: how many it took (all or none in one call;
        one by one on a line without offer_can_tx_many)."""
        items = [(it[1], it[2], it[3]) for it in run]
        line = self.line
        many = getattr(line, "offer_can_tx_many", None)
        if many is not None:
            return len(items) if many(items) else 0
        one = getattr(line, "offer_can_tx", None)
        if one is None:
            for sid, frame, result in items:
                line.can_tx(sid, frame, result)
            return len(items)
        k = 0
        for sid, frame, result in items:
            if not one(sid, frame, result):
                break
            k += 1
        return k

    def _breathe(self) -> None:
        """After BREATHE_EVERY_S of work in a row, sleep BREATHE_S: the GIL goes to the
        threads that wait for it (the hub's reader). Not while the thread is behind."""
        now = time.perf_counter()
        if now >= self._slice_end:
            if self._queued + self._held < self.queue_frames // 4:
                time.sleep(BREATHE_S)
                now = time.perf_counter()
            self._slice_end = now + BREATHE_EVERY_S

    def _fill(self, after: int, upto: int) -> None:
        """Frames after..upto the queue dropped: from the ring while it still has them, the
        rest a GAP record."""
        recent = getattr(self.hub, "recent", None)
        while after < upto and recent is not None:
            chunk = [f for f in recent(after, min(RING_CHUNK, upto - after)) if f.seq <= upto]
            if not chunk or chunk[-1].seq <= after:
                break
            chunk = [f for f in chunk if f.seq > after]
            if chunk[0].seq > after + 1:
                self._gap(chunk[0].seq - after - 1, "hub-queue-full", after + 1,
                          chunk[0].seq - 1)
            self.recovered += len(chunk)
            self._record(chunk)
            after = chunk[-1].seq
        if after < upto:
            self._gap(upto - after, "hub-queue-full", after + 1, upto)

    def _catch_up(self) -> None:
        """Frames the queue dropped at the end of a burst (no batch came after them to tell
        the gap): from the ring up to the hub's newest frame."""
        with self._mu:
            dropped, self._dropped = self._dropped, 0
        if not dropped:
            return
        newest = getattr(self.hub, "last_seq", None)
        upto = int(newest()) if callable(newest) else 0
        if upto > self._last_seq:
            last, self._last_seq = self._last_seq, upto
            self._fill(last, upto)

    def _gap(self, count: int, why: str, first: int = 0, last: int = 0,
             offer: bool = True) -> None:
        """A GAP record, after the frames before it (handed over first: waited for)."""
        if offer:
            self._offer()
        self.lost += count
        details = {"first_seq": first, "last_seq": last} if first else {}
        self.line.lost(count, "frames", why, 0, **details)

    def _flush_refused(self, everything: bool = False) -> None:
        """The tx-refused events of windows that ended (`everything`: of all)."""
        mono = time.monotonic()
        out: list[tuple[int, dict[str, Any]]] = []
        with self._mu:
            for sid in list(self._refused):
                w = self._refused[sid]
                if everything or mono - w.start >= REFUSED_S:
                    del self._refused[sid]
                    if w.held:
                        out.append((sid, w.summary()))
        if out:
            self._offer()
            self._check_store()
            for sid, details in out:
                self.line.event("tx-refused", "", self._sid(sid),
                                ts=details.get("last_ts") or None, **details)

    # ---------------------------------------------------------------- sessions
    def _check_store(self) -> None:
        """A new store of the line (history switched off and on again): its session numbers
        are its own, the open sessions are opened in it again when they next do something."""
        store = getattr(self.line, "store", None)
        if store is not self._store:
            self._store = store
            self._sids.clear()
            for s in self._open.values():
                s.history_sid = 0

    def _sid(self, hub_sid: int) -> int:
        """The history's number of a hub session (opened there now when it is not yet and
        the line records; a closed one's that it had, or opened and closed now), 0 when it
        has none."""
        hsid = self._sids.get(hub_sid)
        if hsid:
            return hsid
        s = self._open.get(hub_sid)
        if s is not None:
            return self._open_in_line(s, late=True) if self.recording else 0
        gone = self._closed_sessions.get(hub_sid)
        if gone is None:
            return 0
        s, hsid, store = gone
        if hsid and store is self._store:
            return int(hsid)
        if not self.recording:
            return 0
        # (closed before the history came on, or in a store replaced since: its frame that
        # ends now still is its own)
        hsid = self._open_in_line(s, late=True, keep=False)
        if hsid:
            self.line.close_session(hsid, "closed", after_close=True)
            gone[1], gone[2] = hsid, self._store
        return hsid

    def _open_in_line(self, s: Session, late: bool = False, ts: Optional[int] = None,
                      keep: bool = True) -> int:
        attrs: dict[str, Any] = {"may_tx": s.may_tx, "hub_session": s.id}
        if late:
            attrs.update(late=True, since=int(s.opened * 1e9))
        hsid = int(self.line.open_session(s.kind, s.peer, s.user, s.role, ts=ts, **attrs)
                   or 0)
        if hsid and keep:
            self._sids[s.id] = hsid
            s.history_sid = hsid
        return hsid

    def _close(self, s: Session, reason: str, counters: dict[str, Any], in_flight: int,
               ts: int) -> None:
        hsid = self._sid(s.id)
        self._sids.pop(s.id, None)
        self._open.pop(s.id, None)
        who = _Who(s.id, s.kind, s.peer, s.user, s.role, s.may_tx, s.opened)
        self._closed_sessions[s.id] = [who, hsid, self._store]
        while len(self._closed_sessions) > CLOSED_KEPT:
            self._closed_sessions.popitem(last=False)
        if not hsid:
            return
        close = {"hsid": hsid, "reason": reason, "counters": counters, "ts": ts,
                 "left": in_flight, "ok": 0, "failed": 0, "store": self._store,
                 "deadline": time.monotonic() + CLOSE_GRACE_S}
        if in_flight > 0:
            self._closing[s.id] = close   # (written when its frames are in, _tx_done)
        else:
            self._write_close(close)

    def _tx_done(self, hub_sid: int, result: str) -> None:
        close = self._closing.get(hub_sid)
        if close is None or result not in ("ok", "failed"):
            return   # (only the end of a frame that was in the adapter)
        close["left"] -= 1
        close["ok" if result == "ok" else "failed"] += 1
        if close["left"] <= 0:
            del self._closing[hub_sid]
            self._write_close(close, offer=False)   # (from _offer: its frames are in)

    def _write_close(self, close: dict[str, Any], offer: bool = True) -> None:
        if close["store"] is not getattr(self.line, "store", None):
            return   # (the store it was opened in is gone: it closed the session itself)
        counters = dict(close["counters"])
        counters["frames_out"] = counters.get("frames_out", 0) + close["ok"]
        counters["failed"] = counters.get("failed", 0) + close["failed"]
        if close["left"] > 0:
            counters["in_flight"] = close["left"]   # (still in the adapter at the grace end)
        if offer:
            self._offer()
        self.line.close_session(close["hsid"], close["reason"], ts=close["ts"], **counters)

    def _expire(self) -> None:
        """Closes whose frames did not come within CLOSE_GRACE_S, and refusal windows
        that ended."""
        if self._closing:
            mono = time.monotonic()
            for hub_sid in [k for k, c in self._closing.items() if c["deadline"] <= mono]:
                self._write_close(self._closing.pop(hub_sid))
        if self._refused:
            self._flush_refused()

    def _close_all(self) -> None:
        for hub_sid in list(self._closing):
            self._write_close(self._closing.pop(hub_sid))


# ---------------------------------------------------------------------------- outside the hub
def bus_event(state: Any, bus_id: str, what: str, user: str = "", sid: int = 0,
              **details: Any) -> None:
    """A LINE_EVENT in a CAN bus's history from outside its hub (the web layer, lending),
    by `user` (in session `sid`). Never raises; nothing when its history is off. The same
    call as history/capture.py's bus_event() (the serial lines' capture points)."""
    history = getattr(state, "history", None)
    if history is None:
        return
    try:
        from ..history.manager import bus_key
        history.line(bus_key(bus_id)).event(what, user, sid, **details)
    except Exception:
        LOG.exception("CAN history of %s: the %s event was not recorded", bus_id, what)


def attach(hub: Any, line: Any, log: Optional[logging.Logger] = None) -> Optional[BusHistory]:
    """Gives `hub` (a CanHub that has not started) a BusHistory of `line`; None for a hub
    without the hook (a stand-in of the tests) or without a line."""
    if line is None or getattr(hub, "history", False) is not None:
        return None
    feed = BusHistory(hub, line, log=log)
    hub.history = feed
    return feed
