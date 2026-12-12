"""A CAN bus's traffic history (ser2netweb/history/): what its hub sees and does, written
into the bus's line of the history (state.history.line("c-<bus id>")).

CanManager gives each hub a BusHistory (hub.history) before the hub starts. The hub calls
its methods from its own threads (the reader, the scheduler, the status thread, the callers
of its methods); each of them only queues (a deque append, and a wake-up of the feed's
thread when it sleeps). One thread per hub (can-hist-<name>) takes what was queued, in
order, and hands it to the line, whose store queues it again for the history's writers:

  * every frame the hub delivers: received frames, error frames and frames another program
    of this computer sent through the adapter (F_TX, origin -1) are CAN_RX records (sid 0);
    the echo of a frame a session sent (origin > 0) is a CAN_TX record "ok" of that
    session, with the time its transmission completed;
  * every frame a session sent that never reached the bus is a CAN_TX record "refused" (a
    refusal of the transmit policy), "expired" or "failed" (failed, flushed);
  * sessions (web pages, REST calls, native streams, socketcand / slcan / cannelloni /
    pcap clients, MQTT, jobs): SESSION_OPEN with kind, user, role, peer, may_tx and the
    hub's own number of the session (hub_session); SESSION_CLOSE with the reason and
    frames_in (frames delivered to it), frames_out (sent), refused, expired, failed, lost
    (what its own buffer dropped) and refusals ({code: count});
  * LINE_EVENTs (`what`): bus-start / bus-stop, adapter (open, missing, failed), bus-state
    (error-active, error-warning, error-passive, bus-off), bus-restarted (the controller's
    restart counter), bus-restart (asked for by a user), settings (bit timing and modes
    set, by whom), lock (taken, released, expired: tx and config), flush, identify,
    <job kind>-start / <job kind>-end (replay-, capture-, export-, the driver tests', the
    bit-rate scan's), restbus-start / restbus-stop; from outside the hub (bus_event()):
    lease-begin / lease-extend / lease-end (USB/IP), live-change (change: added, changed,
    removed), start, stop, restart — each with the user who did it. (save-default and
    revert of a bus are live.py's, as for the mappings.)

The history session numbers are the store's (they go on across restarts); the hub's own
numbers start at 1 with every start of the hub. Session.history_sid has the session's
number in the history once it is open there.

Loss is never silent. The queue holds at most QUEUE_FRAMES frames; beyond that a batch of
the hub is dropped and counted. The feed's thread finds the gap by the sequence numbers,
takes those frames from the hub's ring while it still has them, and writes a GAP record
{"why": "hub-queue-full", "frames": n, "first_seq": a, "last_seq": b} for the rest (the
sequence numbers are the hub's: they start again with every start of the hub). Frames the
adapter or the kernel dropped before the hub saw them are a GAP record "adapter-dropped".
When the history's memory budget has no room (its writers are behind), the thread holds
the frames and offers them again every RETRY_S, so its own queue fills up first and the
ring covers what it then drops.

A line whose history is off (or not open yet) takes nothing. A session already open when
the history comes on is opened in it when it next does something (SESSION_OPEN with
"late": true and "since", the time it was opened in the hub); so is every session open
when the line's store is replaced (history switched off and on again).
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Iterable, NamedTuple, Optional

from .frame import F_TX

if TYPE_CHECKING:
    from .backend import LinkInfo
    from .hub import Session
    from .scheduler import TxOutcome

LOG = logging.getLogger("ser2net.can.history")

QUEUE_FRAMES = 100_000   # frames waiting for the feed's thread, at most (then dropped, counted)
OFFER_FRAMES = 4096      # frames handed to the line at a time
OFFER_MIN = 64           # ... at least, when the history's memory budget is short of room
RING_CHUNK = 5000        # frames taken from the ring at a time to fill a gap
RETRY_S = 0.05           # how often frames the history had no room for are offered again
TICK_S = 0.5             # the thread looks for frames dropped at the end of a burst this often
GATHER_S = 0.02          # after frames, the thread lets more gather this long (fewer wake-ups
                         # in a busy reader); a session or an event cuts it short
STOP_S = 2.0             # how long stop() waits for what is queued to reach the line

# the queue's items (the first element of each tuple)
_FRAMES, _TX, _OPEN, _CLOSE, _EVENT, _SYNC = range(6)

# the hub's states the adapter event leaves out (bus-start / bus-stop say so)
_QUIET_STATES = frozenset({"starting", "stopped"})


class _Tx(NamedTuple):
    """A frame of a CAN_TX record that did not reach the bus (line.can_tx() reads these)."""
    ts: int
    can_id: int
    flags: int
    data: bytes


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
        self._queued = 0           # frames in _q (under _mu)
        self._dropped = 0          # frames dropped since the thread last looked (under _mu)
        self._closed = False       # stop(): nothing more is taken
        self._thread: Optional[threading.Thread] = None
        # what was said last (under _mu)
        self._link_state: Optional[str] = None
        self._restarts: Optional[int] = None
        self._adapter: Optional[tuple[str, str]] = None
        # the thread's own
        self._last_seq = int(getattr(hub, "_seq", 0) or 0)
        self._rx: list[Any] = []                 # frames to hand over, in order
        self._sids: dict[int, int] = {}          # hub session id -> history session id
        self._open: dict[int, Session] = {}      # the hub's open sessions
        self._refusals: dict[int, dict[str, int]] = {}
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
        end, from the ring) and ends the thread: at most `timeout` seconds."""
        with self._mu:
            self._closed = True
            thread = self._thread
        self._give_up = time.monotonic() + max(0.0, timeout - 0.2)
        self._urgent.set()
        self._wake.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.1, timeout))

    def sync(self, timeout: float = STOP_S) -> bool:
        """Waits until what was queued before the call is handed to the line (a replay
        about to read the history, a test); False when that took longer than `timeout`."""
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
            queued = self._queued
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
            if n and self._queued + n > self.queue_frames:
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
        CAN_TX records (the others are the echoes frames() has)."""
        now = time.time_ns()
        for o in outcomes:
            if o.result != "sent":
                self._put((_TX, o.sid, _Tx(o.ts or now, o.can_id, o.flags, o.data), o.result))

    def session_open(self, s: Session) -> None:
        self._put((_OPEN, s))

    def session_close(self, s: Session, reason: str = "") -> None:
        lost = getattr(s.sink, "lost", None)
        counters = {"frames_in": s.rx_frames, "frames_out": s.tx_ok,
                    "refused": s.tx_refused, "expired": s.tx_expired, "failed": s.tx_failed,
                    "lost": lost if isinstance(lost, int) else s.rx_lost}
        self._put((_CLOSE, s, reason or "closed", counters))

    def event(self, what: str, user: str = "", hub_sid: int = 0, **details: Any) -> None:
        """A LINE_EVENT of the bus: what happened, by whom (and which hub session did it)."""
        self._put((_EVENT, what, user, hub_sid, details))

    def link(self, link: LinkInfo) -> None:
        """The link as the hub reads it now (twice a second, and after an error frame):
        a bus-state event when its state changed, bus-restarted when the controller's
        restart counter went up."""
        state, restarts = link.state, link.restarts
        with self._mu:
            previous = self._link_state
            changed = state != previous
            self._link_state = state
            before = self._restarts
            more = restarts is not None and before is not None and restarts > before
            if restarts is not None:
                self._restarts = restarts
        if changed and state != "unknown":
            self.event("bus-state", state=state, previous=previous, tec=link.tec, rec=link.rec)
        if more and restarts is not None and before is not None:
            self.event("bus-restarted", restarts=restarts, count=restarts - before)

    def adapter(self, state: str, error: str = "") -> None:
        """The hub's state changed (running: the adapter is open; adapter-missing, error,
        lent): an adapter event, once per state and error text."""
        if state in _QUIET_STATES:
            return
        with self._mu:
            if self._adapter == (state, error):
                return
            self._adapter = (state, error)
        self.event("adapter", state=state, error=error)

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
            try:
                self._drain()
                if self._closed:
                    self._catch_up()
                    self._offer()
                    if not self._q:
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
        while True:
            try:
                item = q.popleft()
            except IndexError:
                break
            kind = item[0]
            if kind == _FRAMES:
                _k, frames, dropped = item
                with self._mu:
                    self._queued -= len(frames)
                if dropped:
                    self._gap(dropped, "adapter-dropped")
                if frames:
                    self._take(frames)
                continue
            self._offer()   # (what came before goes first)
            self._check_store()
            if kind == _TX:
                _k, hub_sid, tx, result = item
                code = tx_result(result)
                if code == "refused":
                    counts = self._refusals.setdefault(hub_sid, {})
                    counts[result] = counts.get(result, 0) + 1
                self.line.can_tx(self._sid(hub_sid), tx, code)
            elif kind == _OPEN:
                s = item[1]
                self._open[s.id] = s
                if self.recording:
                    self._open_in_line(s)
            elif kind == _CLOSE:
                _k, s, reason, counters = item
                hsid = self._sid(s.id)
                refusals = self._refusals.pop(s.id, None)
                if refusals:
                    counters = {**counters, "refusals": refusals}
                if hsid:
                    self.line.close_session(hsid, reason, **counters)
                self._sids.pop(s.id, None)
                self._open.pop(s.id, None)
            elif kind == _EVENT:
                _k, what, user, hub_sid, details = item
                self.line.event(what, user, self._sid(hub_sid) if hub_sid else 0, **details)
            elif kind == _SYNC:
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
            self._rx.extend(frames)
            return
        for f in frames:
            if f.origin > 0 and f.flags & F_TX:
                self._offer()
                self._check_store()
                self.line.can_tx(self._sid(f.origin), f, "ok")
                if self.recording:
                    self.recorded += 1
            else:
                self._rx.append(f)

    def _offer(self) -> None:
        """Hands the frames collected to the line; while its memory budget has no room,
        tries again every RETRY_S (stopping: until stop()'s time is up, then they are a
        GAP record)."""
        rx = self._rx
        if not rx:
            return
        offer = getattr(self.line, "offer_can_rx", None)
        size = OFFER_FRAMES
        while rx:
            chunk = rx[:size]
            if offer is None:
                self.line.can_rx(chunk)
                taken = True
            else:
                taken = bool(offer(chunk))
            if taken:
                if self.recording:
                    self.recorded += len(chunk)
                del rx[:len(chunk)]
                continue
            if size > OFFER_MIN:   # (a smaller part may fit while other lines take room)
                size = max(OFFER_MIN, size // 4)
                continue
            if self._closed and time.monotonic() >= self._give_up:
                count = len(rx)
                first, last = rx[0].seq, rx[-1].seq
                rx.clear()
                self._gap(count, "history-busy", first, last)
                return
            time.sleep(RETRY_S)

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

    def _gap(self, count: int, why: str, first: int = 0, last: int = 0) -> None:
        self._offer_now()
        self.lost += count
        details = {"first_seq": first, "last_seq": last} if first else {}
        self.line.lost(count, "frames", why, 0, **details)

    def _offer_now(self) -> None:
        """_offer(), but what does not fit is not waited for here (a GAP goes after the
        frames before it; held frames stay held)."""
        if self._rx:
            self._offer()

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
        the line records), 0 when it has none."""
        hsid = self._sids.get(hub_sid)
        if hsid:
            return hsid
        s = self._open.get(hub_sid)
        if s is None or not self.recording:
            return 0
        return self._open_in_line(s, late=True)

    def _open_in_line(self, s: Session, late: bool = False) -> int:
        attrs: dict[str, Any] = {"may_tx": s.may_tx, "hub_session": s.id}
        if late:
            attrs.update(late=True, since=int(s.opened * 1e9))
        hsid = int(self.line.open_session(s.kind, s.peer, s.user, s.role, **attrs) or 0)
        if hsid:
            self._sids[s.id] = hsid
            s.history_sid = hsid
        return hsid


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
