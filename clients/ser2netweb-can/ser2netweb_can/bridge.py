"""A bridge between a remote CAN bus and a local CAN interface of this computer, both ways:
every frame the server delivers is written to the local interface (error frames too, when
asked), every frame a local program writes there is sent to the server through this
client's session (so the server's locks, audit and rights apply to the user of the token).

No echo loop: the bridge's own writes are not read back (the local port never returns
them), and the server does not send this session's own transmissions back (own=False).
Pacing: when a local program writes frames with gaps of less than `max_gap` between them
(an ISO-TP sender keeping STmin, a flash tool), the gap goes along with the frame, so the
server keeps it even when the network delivered the frames in one burst (see pacing.py for
a program that never pauses)."""
from __future__ import annotations

import collections
import logging
import threading
import time
from typing import Any, Deque, Dict, List, NamedTuple, Optional, Protocol, Tuple

from .attachlock import AttachLock
from .client import SyncCanClient, _settings_of
from .frames import CAN_ERR_FLAG, F_BRS, F_FD, F_RAW_DLC, Event, Frame, Outgoing, TxResult
from .pacing import Pacer

log = logging.getLogger("ser2netweb_can")

LOCAL_KEPT = 256         # of the last local frames, to find them again among the server's
# this many of them found again within so many seconds: the server uses the same interface
# (two clocks can show one nanosecond by chance, a frame that goes round comes at once again)
SAME_FRAMES, SAME_WITHIN_S = 10, 10.0
# ... this many when the frame is the same too, not only its time stamp: that is no chance,
# however long it takes
SAME_WHOLE = 3
MAX_AGE_S = 1.0          # after a break, an older frame of the bus is not written any more


class BridgeError(Exception):
    """The local side cannot be opened or used (the text says what to do)."""


class LocalFrame(NamedTuple):
    """A frame a local program wrote to the local interface."""
    can_id: int        # with CAN_EFF_FLAG / CAN_RTR_FLAG
    flags: int         # F_FD, F_BRS; a classic frame's DLC of 9..15 (F_RAW_DLC)
    length: int
    data: bytes
    ts_ns: int         # when it was written (any clock, used for the gaps between frames)


class LocalPort(Protocol):
    name: str
    # frames of local programs that were gone before the port could read them
    lost: int
    # ts_ns is the kernel's own time stamp, the same for every program that reads the frame
    kernel_stamps: bool

    def device(self) -> str:
        """What the port is on, by a name all its users share (two bridges between one
        device and one bus would send each other's frames round and round)."""
        ...

    def open(self, settings: Dict[str, Any]) -> None:
        """settings: the remote bus's actual settings (bitrate, fd, data_bitrate, ...)."""
        ...

    def read(self, timeout: float) -> List[LocalFrame]:
        """Frames local programs wrote (never the port's own writes), up to `timeout` s."""
        ...

    def write(self, frame: Frame) -> bool:
        """Writes a frame from the server; False when the interface did not take it."""
        ...

    def reconfigure(self, settings: Dict[str, Any]) -> None:
        """The remote bus's settings changed."""
        ...

    def close(self) -> None: ...


class Bridge:
    def __init__(self, client: SyncCanClient, port: LocalPort, *, errors: bool = True,
                 pacing: bool = True, max_gap: float = 0.1, replay: bool = False) -> None:
        """replay: after a break of the connection, write every frame the server kept
        meanwhile, however old (else those older than MAX_AGE_S are left out: local programs
        would take them for new ones, and answer them onto the bus)."""
        self.client = client
        self.port = port
        self.replay = replay
        self._late: Optional[int] = None     # frames left out since the reconnect
        self.errors = errors
        self.pacing = pacing
        inner = client.client
        self.pacer = Pacer(int(max_gap * 1e6), inner.tx_option("max_age_ms", 0),
                           lambda: inner.clock.rtt_ns / 1e9 if inner.clock else 0.0)
        # from_local: frames read from the local port and handed to the server; to_server:
        # those it confirmed as sent; refused: those it did not send (or did not confirm)
        self.stats: Dict[str, int] = {"to_local": 0, "from_local": 0, "to_server": 0,
                                      "refused": 0, "local_dropped": 0, "local_errors": 0,
                                      "local_lost": 0, "lost": 0, "missed": 0}
        self.refusals: Dict[str, int] = {}
        self.error: Optional[str] = None     # why the bridge stopped by itself
        self._stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._lock = threading.Lock()
        self._settings: Dict[str, Any] = {}
        self._last_note: Dict[str, float] = {}
        self._attach_lock: Optional[AttachLock] = None
        # the last local frames by their kernel time stamp, and when one came from the server
        self._local: Dict[int, Tuple[int, int, bytes]] = {}
        self._same: Deque[float] = collections.deque(maxlen=SAME_FRAMES)
        self._same_whole = 0

    # ------------------------------------------------------------------ life cycle
    def start(self) -> None:
        lock = AttachLock(f"{self.port.device()}-{self.client.bus_id}")
        if not lock.acquire():
            raise BridgeError(f"another ser2netweb-can on this computer already attaches bus "
                              f"{self.client.bus_name} to {self.port.name}: the two would send "
                              "each other's frames onto the bus without end. End the other one "
                              "first, or use another interface")
        self._attach_lock = lock
        self._settings = dict(_settings_of(self.client.snapshot))
        try:
            self.port.open(self._settings)
        except BaseException:
            self._unlock()
            raise
        for name, target in (("down", self._down), ("up", self._up)):
            t = threading.Thread(target=self._guard, args=(target,), daemon=True,
                                 name=f"ser2netweb-can-{name}")
            self._threads.append(t)
            t.start()

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(5)
        self._threads = []
        self.port.close()
        self._unlock()

    def _unlock(self) -> None:
        lock, self._attach_lock = self._attach_lock, None
        if lock is not None:
            lock.release()

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        """True once the bridge stopped (by stop() or by itself: see .error)."""
        return self._stop.wait(timeout)

    def summary(self) -> str:
        s = self.stats
        waiting = max(0, s["from_local"] - s["to_server"] - s["refused"])
        text = (f"to {self.port.name}: {s['to_local']}, from {self.port.name}: "
                f"{s['from_local']} (sent {s['to_server']}, not sent {s['refused']}"
                f"{f', waiting {waiting}' if waiting else ''}), lost: "
                f"{s['lost'] + s['missed']}")
        if s["local_lost"]:
            text += f", written to {self.port.name} faster than read here: {s['local_lost']} lost"
        if s["local_errors"]:
            text += f", its error frames left out: {s['local_errors']}"
        if s["local_dropped"]:
            text += f", {self.port.name} did not take {s['local_dropped']}"
        if self.refusals:
            text += " [" + ", ".join(f"{k} {v}" for k, v in sorted(self.refusals.items())) + "]"
        return text

    def _guard(self, target: Any) -> None:
        try:
            target()
        except Exception as e:  # one side failed: the bridge stops, and says why
            self.error = f"{type(e).__name__}: {e}"
            log.exception("bridge %s: stopped", self.port.name)
            self._stop.set()

    def _note(self, key: str, message: str, *args: Any) -> None:
        """A warning, at most once per 10 s for the same key."""
        now = time.monotonic()
        if now - self._last_note.get(key, -1e9) >= 10.0:
            self._last_note[key] = now
            log.warning(message, *args)

    # ------------------------------------------------------------------ server -> local
    def _down(self) -> None:
        while not self._stop.is_set():
            item = self.client.recv(0.5)
            if item is None:
                if self.client.closed:
                    self.error = self.error or self.client.client.closed_reason or "closed"
                    self._stop.set()
                continue
            if isinstance(item, Frame):
                if self.client.is_own(item) or item.error and not self.errors:
                    continue
                if self._from_here(item.ts, (item.can_id, item.length, item.data)):
                    continue      # (it is on the interface already)
                if self._late is not None and self._too_old(item):
                    continue
                if self.port.write(item):
                    self.stats["to_local"] += 1
                else:
                    self.stats["local_dropped"] += 1
                    self._note("drop", "bridge: %s did not take a frame (%d so far)",
                               self.port.name, self.stats["local_dropped"])
            else:
                self._event(item)

    def _too_old(self, frame: Frame) -> bool:
        """After a reconnect: whether a frame is one of the break's, left out and counted;
        False from the first new one on."""
        if time.time_ns() - self.client.to_local_ns(frame.ts) > MAX_AGE_S * 1e9:
            self._late = (self._late or 0) + 1
            self.stats["missed"] += 1
            return True
        late, self._late = self._late, None
        if late:
            log.warning("bridge: %d frame(s) of the bus from the time without a connection "
                        "were not written to %s", late, self.port.name)
        return False

    def _from_here(self, ts: int, content: Optional[Tuple[int, int, bytes]] = None) -> bool:
        """Whether a frame at the server is one read here (one kernel stamps it once, to the
        ns, for every program). Ends the bridge when that is so again and again: the server
        uses the very same interface. content: None for a frame this bridge sent, of which
        the server tells the time stamp only."""
        with self._lock:
            local = self._local.get(ts)
            if local is None or content is not None and content != local:
                return False
            now = time.monotonic()
            self._same.append(now)
            self._same_whole += content is not None
            if self._same_whole < SAME_WHOLE and (
                    len(self._same) < SAME_FRAMES or now - self._same[0] > SAME_WITHIN_S):
                return True
        self.error = (f"the server uses {self.port.name} itself, as the adapter of bus "
                      f"{self.client.bus_name}: every frame would go round without end. "
                      "Programs here can use the interface as it is")
        self._stop.set()
        return True

    def _event(self, ev: Event) -> None:
        if ev.kind == "lost":
            n = int(ev.data.get("count") or 0)
            self.stats["lost"] += n
            self._note("lost", "bridge: %d frame(s) of the bus were lost on the way (%s)", n,
                       ev.data.get("where", "server"))
        elif ev.kind == "gap":
            n = int(ev.data.get("missed") or 0)
            self.stats["missed"] += n
            if ev.data.get("reset"):
                log.warning("bridge: the bus started anew while the connection was down%s",
                            f"; the server no longer had {n} frame(s) of it" if n else "")
            else:
                log.warning("bridge: the server no longer had %s%d frame(s) of the bus after "
                            "the reconnect", "up to " if ev.data.get("filtered") else "", n)
        elif ev.kind == "disconnected":
            log.warning("bridge: %s; connecting again", ev.data.get("reason"))
        elif ev.kind == "reconnected":
            log.warning("bridge: connected again")
            self._late = None if self.replay else 0
            self._follow_settings()      # (the bus may have started anew with others)
        elif ev.kind in ("settings", "state"):
            self._follow_settings()
        elif ev.kind == "closed":
            self.error = str(ev.data.get("reason") or "the server ended the stream")
            self._stop.set()

    def _follow_settings(self) -> None:
        actual = dict(_settings_of(self.client.snapshot))
        if actual and actual != self._settings:
            self._settings = actual
            self.port.reconfigure(actual)

    # ------------------------------------------------------------------ local -> server
    def _up(self) -> None:
        while not self._stop.is_set():
            frames = self.port.read(0.5)
            if self.port.lost != self.stats["local_lost"]:
                self.stats["local_lost"] = self.port.lost
                self._note("local-lost", "bridge: frames written to %s came faster than they "
                           "could be read and are lost (%d so far): the bus does not get them",
                           self.port.name, self.port.lost)
            out = []
            if self.port.kernel_stamps:
                with self._lock:
                    for lf in frames[-LOCAL_KEPT:]:
                        self._local[lf.ts_ns] = (lf.can_id, lf.length, lf.data)
                    while len(self._local) > LOCAL_KEPT:
                        del self._local[next(iter(self._local))]
            for lf in frames:
                if lf.can_id & CAN_ERR_FLAG:   # (a CAN adapter can't send error frames)
                    with self._lock:
                        self.stats["local_errors"] += 1
                    self._note("local-error", "bridge: error frames from %s are left out: a "
                               "CAN adapter can't send them", self.port.name)
                    continue
                gap = self.pacer.gap_us(lf.ts_ns) if self.pacing else 0
                try:
                    out.append(Outgoing(lf.can_id, lf.data,
                                        lf.flags & (F_FD | F_BRS | F_RAW_DLC), lf.length,
                                        gap_us=gap).checked())
                except ValueError as e:
                    self._result(TxResult(0, "bad-frame", detail=str(e)))
            if out:
                with self._lock:
                    self.stats["from_local"] += len(out)
                self.pacer.handed(len(out))
                self.client.submit(out, self._answered)

    def _answered(self, r: TxResult) -> None:
        self.pacer.result(r)
        self._result(r)
        if r.ok:     # (read here again once the server wrote it: the way round a loop takes)
            self._from_here(r.ts)

    def _result(self, r: TxResult) -> None:
        with self._lock:
            if r.ok:
                self.stats["to_server"] += 1
                return
            self.stats["refused"] += 1
            self.refusals[r.result] = self.refusals.get(r.result, 0) + 1
        if r.result == "timeout":   # (no answer yet: it may still wait on the bus)
            self._note("refused:timeout", "bridge: frames from %s are not confirmed: %s; "
                       "they may wait on the bus, nobody acknowledging them (%d so far)",
                       self.port.name, r.detail or "no answer", self.refusals[r.result])
            return
        self._note("refused:" + r.result, "bridge: frames from %s are not sent: %s%s (%d so "
                   "far)", self.port.name, r.result, f" ({r.detail})" if r.detail else "",
                   self.refusals[r.result])

    # ------------------------------------------------------------------ running it
    def run(self, stats_every: float = 0.0) -> None:
        """Starts the bridge and blocks until it stops (Ctrl+C stops it too)."""
        self.start()
        try:
            next_stats = time.monotonic() + stats_every if stats_every > 0 else None
            while not self.wait(0.5):
                if next_stats is not None and time.monotonic() >= next_stats:
                    log.warning("bridge: %s", self.summary())
                    next_stats += stats_every
        finally:
            self.stop()
