"""One CPU budget for the traffic history's heavy work (#226): the History tab's and the
REST API's events pages, searches and session lists, downloads, archive files, the calls
other nodes make for their History overview and downloads, and replays all read the
history in threads, in Python that is mostly CPU-bound. Each alone left the event loop
responsive; together they held the GIL so much that the event loop (the bridges, every web
request) waited 0.4 s and more for its turns: it gives the GIL away at every system call
and waits for it again behind threads that want it all the time.

So each such piece of work runs holding a place (slot(kind), call(kind, fn)):

  * SLOTS places for the whole process: 1 where the GIL is on (a second thread of Python
    bytecode is no faster, and every thread more that wants the GIL lengthens each of the
    event loop's turns); on a free-threaded Python half the CPUs, 2 to 4;
  * the event loop goes first: while work holds a place, the loop notes the time every
    BEAT_S (follow()); the long loops of the work (each block read, each segment, each
    session) call tick(), and work that finds the loop's beat LATE_S late sleeps until it
    beats again (at most YIELD_S, then it works on for at least RUN_S whatever the loop
    does: a loop that is busy by itself never stops the history's work);
  * a holder keeps its place for QUANTUM_S at a time, then gives it to the next waiter,
    sleeps PAUSE_S and waits for a place again;
  * the waiters are served by kind (KINDS; within a kind the oldest first), the kind that
    held places for the least time first: each kind with work gets an equal share of the
    places' time (a kind that comes back after a pause starts level with the others, no
    credit saved up), so many calls of one kind never starve another, short calls (a
    download's next piece) are not stuck behind long turns, and a waiter has its place
    after at most a turn of each kind ahead of it;
  * work that holds a place but does not use it (it waits for a disk, a lock, a client: no
    tick() for STALL_S) holds nobody up for longer: once every holder is so still, the
    waiters get places of their own (lent, beyond SLOTS) - what waits uses no CPU.

Work that waits sleeps on an Event or a Condition (never a loop that looks again and
again; a wait whose time is up ends). Nested use is free: a thread that holds a place takes
no second one. A thread that holds none (the command line, a test) is never held back:
tick() does nothing there."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import os
import sys
import threading
import time
from typing import Any, Callable, Iterator, Optional, Protocol

KINDS = ("export", "search", "archive", "relay", "replay")
QUANTUM_S = 0.02      # a holder's turn
PAUSE_S = 0.002       # ... after which it sleeps so long
BEAT_S = 0.005        # the event loop notes the time so often (follow())
LATE_S = 0.01         # a beat so late: the work sleeps until the next one ...
YIELD_S = 0.05        # ... at most so long
RUN_S = 0.005         # ... and then works on at least so long
STALL_S = 0.5         # a holder without a tick() for so long: still (the waiters go on)
LINGER_S = 1.0        # the beat goes on so long after the last work held a place
CANCEL_LOOK_S = 0.25  # a waiter with a cancel flag looks at it so often


class Flag(Protocol):
    """A cancel flag (a threading.Event, or anything with is_set())."""

    def is_set(self) -> bool: ...


def default_slots() -> int:
    """1 where the GIL is on, else half the CPUs (2 to 4)."""
    gil = getattr(sys, "_is_gil_enabled", None)
    if gil is None or gil():
        return 1
    return max(2, min(4, (os.cpu_count() or 2) // 2))


class _Waiter:
    __slots__ = ("kind", "event", "granted")

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.event = threading.Event()
        self.granted = False


class _Held:
    """What a thread holds: its kind, when its turn began, when it looks at the loop's beat
    next, when it last ticked."""
    __slots__ = ("kind", "since", "look", "last")

    def __init__(self, kind: str, now: float) -> None:
        self.kind, self.since, self.look, self.last = kind, now, now, now


class Budget:
    """See the module docstring."""

    def __init__(self, slots: Optional[int] = None, quantum_s: float = QUANTUM_S,
                 pause_s: float = PAUSE_S) -> None:
        self.slots = max(1, slots if slots is not None else default_slots())
        self.quantum_s = quantum_s
        self.pause_s = pause_s
        self._lock = threading.Lock()
        self._free = self.slots
        self._queues: dict[str, collections.deque[_Waiter]] = {}
        self._turn: collections.deque[str] = collections.deque()   # kinds waiting
        self._used: dict[str, float] = {}      # per kind: seconds its work held places
        self._holding: dict[str, int] = {}     # per kind: places held now
        self._holders: set[_Held] = set()
        self._local = threading.local()
        # per kind: turns taken, seconds waited for them, the longest wait (stats())
        self._stats: dict[str, list[float]] = {}
        # the event loop's beat (follow())
        self._beat = threading.Condition(threading.Lock())
        self._beat_at = 0.0
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._beating = False
        self._busy_at = 0.0
        self.yields = 0   # the times work slept for the loop (tests)
        self.lent = 0     # the times the waiters got places of their own (tests)

    # ------------------------------------------------------------------ the loop's beat
    def follow(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """(In the event loop, as it hands work over.) The work defers to this loop: it beats
        every BEAT_S while work holds or waits for a place, and LINGER_S after."""
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
        self._busy_at = time.monotonic()
        if self._loop is not loop:
            self._loop, self._beating = loop, False
        if not self._beating:
            self._beating = True
            with self._beat:
                self._beat_at = time.monotonic()
            loop.call_soon(self._tick_loop, loop)

    def _tick_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        now = time.monotonic()
        with self._beat:
            self._beat_at = now
            self._beat.notify_all()
        if self._loop is not loop:
            return
        if self._free < self.slots or self._turn:
            self._busy_at = now
        if now - self._busy_at < LINGER_S:
            loop.call_later(BEAT_S, self._tick_loop, loop)
        else:
            self._beating = False

    def _late(self, now: float) -> bool:
        """Is the loop's beat late (and the loop running)?"""
        loop = self._loop
        return self._beating and loop is not None and loop.is_running() and \
            now - self._beat_at > LATE_S

    def _defer(self, now: float) -> None:
        """Sleep until the loop beats again, at most YIELD_S."""
        self.yields += 1
        deadline = now + YIELD_S
        with self._beat:
            while self._beat_at <= now:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._beat.wait(left)

    # ------------------------------------------------------------------ places
    def _note(self, kind: str, waited: float) -> None:
        st = self._stats.setdefault(kind, [0, 0.0, 0.0])
        st[0] += 1
        st[1] += waited
        st[2] = max(st[2], waited)

    def _grant(self) -> None:
        """Free places to the next waiters, the kind that used the least first (self._lock
        held)."""
        while self._free > 0 and self._turn:
            kind = min(self._turn, key=lambda k: self._used.get(k, 0.0))
            queue = self._queues[kind]
            w = queue.popleft()
            if not queue:
                del self._queues[kind]
                self._turn.remove(kind)
            self._take(kind)
            w.granted = True
            w.event.set()

    def _take(self, kind: str) -> None:
        """A place to `kind` (self._lock held)."""
        self._free -= 1
        self._holding[kind] = self._holding.get(kind, 0) + 1

    def _level(self, kind: str) -> None:
        """A kind that had no work starts level with those that have (self._lock held)."""
        active = [self._used.get(k, 0.0) for k in set(self._turn) | {
            k for k, n in self._holding.items() if n}]
        if active:
            self._used[kind] = max(self._used.get(kind, 0.0), min(active))

    def _drop(self, w: _Waiter) -> None:
        """A waiter that gave up (self._lock held)."""
        queue = self._queues.get(w.kind)
        if queue is not None and w in queue:
            queue.remove(w)
            if not queue:
                del self._queues[w.kind]
                self._turn.remove(w.kind)

    def _acquire(self, kind: str, cancel: Optional[Flag] = None) -> bool:
        """A place (blocking); False when `cancel` was set first."""
        t0 = time.monotonic()
        with self._lock:
            if not self._holding.get(kind) and kind not in self._queues:
                self._level(kind)
            if self._free > 0 and not self._turn:
                self._take(kind)
                self._note(kind, 0.0)
                return True
            w = _Waiter(kind)
            queue = self._queues.get(kind)
            if queue is None:
                queue = self._queues[kind] = collections.deque()
                self._turn.append(kind)
            queue.append(w)
        look = STALL_S if cancel is None else min(STALL_S, CANCEL_LOOK_S)
        while not w.event.wait(look):
            if cancel is not None and cancel.is_set():
                with self._lock:
                    if not w.granted:
                        self._drop(w)
                        return False
                break   # (handed its place just now: it keeps it)
            with self._lock:
                if not w.granted and self._still(time.monotonic()):
                    self._lend()
        with self._lock:
            self._note(kind, time.monotonic() - t0)
        return True

    def _still(self, now: float) -> bool:
        """Is every holder still (no tick() for STALL_S; self._lock held)?"""
        return bool(self._holders) and all(now - h.last > STALL_S for h in self._holders)

    def _lend(self) -> None:
        """Every waiter a place of its own, beyond SLOTS (self._lock held)."""
        for kind in list(self._turn):
            for w in self._queues.pop(kind):
                self._take(kind)
                w.granted = True
                w.event.set()
        self._turn.clear()
        self.lent += 1

    def _hold(self, kind: str) -> "_Held":
        held = self._local.held = _Held(kind, time.monotonic())
        with self._lock:
            self._holders.add(held)
        return held

    def _release(self, held: "_Held") -> None:
        with self._lock:
            self._holders.discard(held)
            self._free += 1
            self._holding[held.kind] -= 1
            self._used[held.kind] = self._used.get(held.kind, 0.0) + \
                time.monotonic() - held.since
            self._grant()

    def holds(self) -> bool:
        """Does this thread hold a place?"""
        return getattr(self._local, "held", None) is not None

    @contextlib.contextmanager
    def slot(self, kind: str, cancel: Optional[Flag] = None) -> Iterator[None]:
        """Holds a place for `kind` (one of KINDS) while the block runs. A thread that holds
        one already takes no second. When `cancel` is set while it waits, the block runs
        without a place (the work, told to end, ends at its next block)."""
        if self.holds():
            yield
            return
        if not self._acquire(kind, cancel):
            yield
            return
        held = self._hold(kind)
        try:
            yield
        finally:
            held = self._local.held or held   # (tick() gave it a new turn)
            self._local.held = None
            self._release(held)

    def call(self, kind: str, fn: Callable[..., Any], *args: Any) -> Any:
        """fn(*args) holding a place for `kind` (blocking: in a worker thread)."""
        with self.slot(kind):
            return fn(*args)

    def tick(self) -> None:
        """In a long loop of work that holds a place: it sleeps while the event loop is late
        (see the module docstring); once its turn (QUANTUM_S) is over, the place goes to the
        next waiter and this work waits for a place again. Does nothing in a thread that
        holds none."""
        held: Optional[_Held] = getattr(self._local, "held", None)
        if held is None:
            return
        now = held.last = time.monotonic()
        if now >= held.look and self._late(now):
            self._defer(now)
            now = time.monotonic()
            held.look = now + RUN_S
        if now - held.since < self.quantum_s:
            return
        kind = held.kind
        self._local.held = None
        self._release(held)
        time.sleep(self.pause_s)
        self._acquire(kind)
        self._hold(kind)

    def stats(self) -> dict[str, dict[str, float]]:
        """Per kind: the turns taken, the seconds waited for them in all, the longest wait."""
        with self._lock:
            return {k: {"turns": int(v[0]), "waited_s": round(v[1], 6),
                        "max_wait_s": round(v[2], 6)} for k, v in self._stats.items()}

    def waiting(self) -> int:
        with self._lock:
            return sum(len(q) for q in self._queues.values())


BUDGET = Budget()


def slot(kind: str, cancel: Optional[Flag] = None) -> Any:
    """BUDGET.slot()."""
    return BUDGET.slot(kind, cancel)


def call(kind: str, fn: Callable[..., Any], *args: Any) -> Any:
    """BUDGET.call()."""
    return BUDGET.call(kind, fn, *args)


def tick() -> None:
    """BUDGET.tick()."""
    BUDGET.tick()


def follow() -> None:
    """BUDGET.follow() (in the event loop)."""
    BUDGET.follow()


async def run(executor: Any, kind: str, fn: Callable[..., Any], *args: Any) -> Any:
    """fn(*args) in `executor`, holding a place for `kind`, deferring to this event loop."""
    loop = asyncio.get_running_loop()
    BUDGET.follow(loop)
    return await loop.run_in_executor(executor, BUDGET.call, kind, fn, *args)
