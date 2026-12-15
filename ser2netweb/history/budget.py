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
  * the waiters are served by kind (KINDS; within a kind the oldest first), the kind whose
    calls held places for the least time each first: a kind's time is counted divided by
    its calls running then (holding or waiting), so every call gets an equal share of the
    places' time, four downloads four shares and one replay one, and no kind is starved
    (a kind that comes back after a pause starts level with the others, no credit saved
    up); short calls (a download's next piece) are not stuck behind long turns;
  * urgent work (urgent=True: an archive file for a destination whose line is about to drop
    records it has not got, archive_behind) goes before every other: it is served first,
    a holder of another kind gives its place up at its next tick() for it, and it keeps
    its place past QUANTUM_S while no other urgent work waits - losing records weighs more
    than a fast download. It still defers to the event loop;
  * work that holds a place but does not use it (it waits for a disk, a lock, a client: no
    tick() for STALL_S) holds nobody up for longer: its place is lent back once so one
    active waiter runs in its stead (not a crowd of them), and reclaimed only when it
    ticks again (never charging its wait as CPU time).

Work that waits sleeps on an Event or a Condition (never a loop that looks again and
again; a wait whose time is up ends). Nested use is free: a thread that holds a place takes
no second one. A thread that holds none (the command line, a test) is never held back:
tick() does nothing there."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import functools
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
URGENT_LATE_S = 0.04  # urgent work: a beat so late ...
URGENT_RUN_S = 0.02   # ... and then works on at least so long
URGENT_LOOK_S = 0.25  # whether work is urgent is asked again so often (urgent= a function)
STALL_S = 0.5         # a holder without a tick() for so long: still (the waiters go on)
LINGER_S = 1.0        # the beat goes on so long after the last work held a place
CANCEL_LOOK_S = 0.25  # a waiter with a cancel flag looks at it so often
# perf_counter() is monotonic and sub-microsecond on Windows Python 3.10-3.12, where
# time.monotonic() has a 15.625 ms tick (larger than PAUSE_S, BEAT_S, LATE_S and short turns)
_clock = time.perf_counter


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
    __slots__ = ("kind", "event", "granted", "urgent")

    def __init__(self, kind: str, urgent: bool = False) -> None:
        self.kind = kind
        self.event = threading.Event()
        self.granted = False
        self.urgent = urgent


class _Held:
    """What a thread holds: its kind, when its turn began, when it looks at the loop's beat
    next, when it last ticked."""
    __slots__ = ("kind", "since", "look", "last", "urgent", "ask", "asked", "cancel", "stalled")

    def __init__(self, kind: str, now: float, urgent: bool = False,
                 ask: Optional[Callable[[], bool]] = None,
                 cancel: Optional[Flag] = None) -> None:
        self.kind, self.since, self.look, self.last = kind, now, now, now
        self.urgent, self.ask, self.asked, self.cancel = urgent, ask, now, cancel
        self.stalled = False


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
        self._urgent: collections.deque[_Waiter] = collections.deque()   # served first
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
        self._busy_at = _clock()
        if self._loop is not loop:
            self._loop, self._beating = loop, False
        if not self._beating:
            self._beating = True
            with self._beat:
                self._beat_at = _clock()
            loop.call_soon(self._tick_loop, loop)

    def _tick_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._loop is not loop:
            return
        now = _clock()
        with self._beat:
            self._beat_at = now
            self._beat.notify_all()
        with self._lock:
            busy = self._free < self.slots or bool(self._turn) or bool(self._urgent)
        if busy:
            self._busy_at = now
        if now - self._busy_at < LINGER_S:
            loop.call_later(BEAT_S, self._tick_loop, loop)
        else:
            self._beating = False

    def _late(self, now: float, late_s: float = LATE_S) -> bool:
        """Is the loop's beat late_s late (and the loop running)?"""
        loop = self._loop
        return self._beating and loop is not None and loop.is_running() and \
            now - self._beat_at > late_s

    def _defer(self, now: float) -> None:
        """Sleep until the loop beats again, at most YIELD_S."""
        deadline = now + YIELD_S
        with self._beat:
            self.yields += 1
            while self._beat_at <= now:
                left = deadline - _clock()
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
        """Free places to the next waiters: urgent work first, then the kind whose calls
        used the least (self._lock held)."""
        while self._free > 0 and (self._urgent or self._turn):
            if self._urgent:
                w = self._urgent.popleft()
            else:
                kind = min(self._turn, key=lambda k: self._used.get(k, 0.0))
                queue = self._queues[kind]
                w = queue.popleft()
                if not queue:
                    del self._queues[kind]
                    self._turn.remove(kind)
            self._take(w.kind)
            w.granted = True
            w.event.set()

    def _take(self, kind: str) -> None:
        """A place to `kind` (self._lock held)."""
        self._free -= 1
        self._holding[kind] = self._holding.get(kind, 0) + 1

    def _level(self, kind: str) -> None:
        """A kind that had no work starts level with those that have (no credit saved up,
        and no stale debt from an earlier solo run; self._lock held)."""
        active = [self._used.get(k, 0.0) for k in set(self._turn) | {
            k for k, n in self._holding.items() if n}]
        if not active:
            self._used.clear()
            return
        cur = self._used.get(kind, 0.0)
        self._used[kind] = min(max(cur, min(active)), max(active) + self.quantum_s)

    def _drop(self, w: _Waiter) -> None:
        """A waiter that gave up (self._lock held)."""
        if w.urgent:
            if w in self._urgent:
                self._urgent.remove(w)
            return
        queue = self._queues.get(w.kind)
        if queue is not None and w in queue:
            queue.remove(w)
            if not queue:
                del self._queues[w.kind]
                self._turn.remove(w.kind)

    def _acquire(self, kind: str, cancel: Optional[Flag] = None, urgent: bool = False) -> bool:
        """A place (blocking); False when `cancel` was set first."""
        if cancel is not None and cancel.is_set():
            return False
        t0 = _clock()
        with self._lock:
            if not self._holding.get(kind) and kind not in self._queues \
                    and not any(w.kind == kind for w in self._urgent):
                self._level(kind)
            if self._free > 0 and not self._turn and not self._urgent:
                self._take(kind)
                self._note(kind, 0.0)
                return True
            w = _Waiter(kind, urgent)
            if urgent:
                self._urgent.append(w)
            else:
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
                if not w.granted:
                    self._reclaim_stalled(_clock())
        with self._lock:
            self._note(kind, _clock() - t0)
        return True

    def _reclaim_stalled(self, now: float) -> None:
        """A holder without a tick() for STALL_S is still (waiting on I/O, a lock, a
        client): lend its place back once so one active waiter runs in its stead, not a
        crowd of them (self._lock held)."""
        gained = 0
        for h in self._holders:
            if not h.stalled and now - h.last > STALL_S:
                h.stalled = True
                self._free += 1
                self._holding[h.kind] -= 1
                gained += 1
        if gained:
            self.lent += gained
            if not any(self._holding.values()) and not self._turn and not self._urgent:
                self._used.clear()
            self._grant()

    def _hold(self, kind: str, urgent: bool = False,
              ask: Optional[Callable[[], bool]] = None,
              cancel: Optional[Flag] = None) -> "_Held":
        held = self._local.held = _Held(kind, _clock(), urgent, ask, cancel)
        with self._lock:
            self._holders.add(held)
        return held

    def _release(self, held: "_Held") -> None:
        now = _clock()
        with self._lock:
            self._holders.discard(held)
            if not held.stalled:
                self._free += 1
                self._charge(held, now)
                self._holding[held.kind] -= 1
            if not any(self._holding.values()) and not self._turn and not self._urgent:
                self._used.clear()
            self._grant()

    def _charge(self, held: "_Held", now: float) -> None:
        """A turn's time to its kind, divided by the kind's calls running (holding or
        waiting): a kind with more calls is charged less per second (self._lock held).
        Urgent work is not charged so an emergency archive run never builds debt that
        starves healthy destinations afterwards."""
        if held.urgent:
            return
        dt = min(max(0.0, now - held.since), STALL_S)
        calls = self._holding.get(held.kind, 0) + len(self._queues.get(held.kind, ())) + \
            sum(1 for w in self._urgent if w.kind == held.kind)
        self._used[held.kind] = self._used.get(held.kind, 0.0) + dt / max(1, calls)

    def holds(self) -> bool:
        """Does this thread hold a place?"""
        return getattr(self._local, "held", None) is not None

    @contextlib.contextmanager
    def slot(self, kind: str, cancel: Optional[Flag] = None,
             urgent: "bool | Callable[[], bool]" = False) -> Iterator[None]:
        """Holds a place for `kind` (one of KINDS) while the block runs (`urgent`: before
        every other work, see the module docstring; a function: asked when the place is
        taken and every URGENT_LOOK_S while it is held). A thread that holds one already
        takes no second. When `cancel` is set while it waits, the block runs without a
        place (the work, told to end, ends at its next block)."""
        if self.holds():
            yield
            return
        ask = urgent if callable(urgent) else None
        if ask is not None:
            try:
                now_urgent = bool(ask())
            except Exception:
                now_urgent = False
        else:
            now_urgent = bool(urgent)
        if not self._acquire(kind, cancel, now_urgent):
            yield
            return
        self._hold(kind, now_urgent, ask, cancel)
        try:
            yield
        finally:
            held: Optional[_Held] = getattr(self._local, "held", None)
            if held is not None:
                self._local.held = None
                self._release(held)

    @contextlib.contextmanager
    def suspend(self) -> Iterator[None]:
        """Give up this thread's place while it waits on I/O or a queue (0 CPU), and take
        it back afterwards. Does nothing in a thread that holds none."""
        held: Optional[_Held] = getattr(self._local, "held", None)
        if held is None:
            yield
            return
        kind, urgent, ask, cancel = held.kind, held.urgent, held.ask, held.cancel
        self._local.held = None
        self._release(held)
        try:
            yield
        finally:
            if self._acquire(kind, cancel, urgent=urgent):
                self._hold(kind, urgent, ask, cancel)

    def call(self, kind: str, fn: Callable[..., Any], *args: Any,
             cancel: Optional[Flag] = None) -> Any:
        """fn(*args) holding a place for `kind` (blocking: in a worker thread)."""
        with self.slot(kind, cancel):
            return fn(*args)

    def tick(self) -> None:
        """In a long loop of work that holds a place: it sleeps while the event loop is late
        (see the module docstring); once its turn (QUANTUM_S) is over, the place goes to the
        next waiter and this work waits for a place again. Does nothing in a thread that
        holds none."""
        held: Optional[_Held] = getattr(self._local, "held", None)
        if held is None:
            return
        now = _clock()
        with self._lock:
            held.last = now
            need_reacquire = False
            if held.stalled:
                if self._free > 0:
                    if not self._holding.get(held.kind) and held.kind not in self._queues \
                            and not any(w.kind == held.kind for w in self._urgent):
                        self._level(held.kind)
                    held.stalled = False
                    self._free -= 1
                    self._holding[held.kind] = self._holding.get(held.kind, 0) + 1
                    held.since = now
                else:
                    need_reacquire = True
            has_urgent = bool(self._urgent)
        if need_reacquire:
            kind, urgent, ask, cancel = held.kind, held.urgent, held.ask, held.cancel
            self._local.held = None
            self._release(held)
            if not self._acquire(kind, cancel, urgent=urgent):
                return
            self._hold(kind, urgent, ask, cancel)
            return
        if held.ask is not None and now - held.asked >= URGENT_LOOK_S:
            held.asked = now
            try:
                held.urgent = bool(held.ask())
            except Exception:  # (never a reason for the work to fail)
                held.urgent = False
        if now >= held.look and self._late(now, URGENT_LATE_S if held.urgent else LATE_S):
            before = now
            self._defer(now)
            now = _clock()
            held.since += max(0.0, now - before)   # (waiting on the loop is not CPU time)
            with self._lock:
                held.last = now
                has_urgent = bool(self._urgent)
            held.look = now + (URGENT_RUN_S if held.urgent else RUN_S)
        turn_over = now - held.since >= self.quantum_s
        if held.urgent and not has_urgent:   # (no other urgent work waits: it goes on)
            if turn_over:
                held.since = now
            return
        if not turn_over and (held.urgent or not has_urgent):
            return   # (urgent work waiting: a holder of another kind gives way at once)
        kind, urgent, ask, cancel = held.kind, held.urgent, held.ask, held.cancel
        self._local.held = None
        self._release(held)
        time.sleep(self.pause_s)
        if not self._acquire(kind, cancel, urgent=urgent):
            return
        self._hold(kind, urgent, ask, cancel)

    def stats(self) -> dict[str, dict[str, float]]:
        """Per kind: the turns taken, the seconds waited for them in all, the longest wait."""
        with self._lock:
            return {k: {"turns": int(v[0]), "waited_s": round(v[1], 6),
                        "max_wait_s": round(v[2], 6)} for k, v in self._stats.items()}

    def waiting(self) -> int:
        with self._lock:
            return sum(len(q) for q in self._queues.values()) + len(self._urgent)


BUDGET = Budget()


def slot(kind: str, cancel: Optional[Flag] = None,
         urgent: "bool | Callable[[], bool]" = False) -> Any:
    """BUDGET.slot()."""
    return BUDGET.slot(kind, cancel, urgent)


def suspend() -> Any:
    """BUDGET.suspend()."""
    return BUDGET.suspend()


def call(kind: str, fn: Callable[..., Any], *args: Any,
         cancel: Optional[Flag] = None) -> Any:
    """BUDGET.call()."""
    return BUDGET.call(kind, fn, *args, cancel=cancel)


def tick() -> None:
    """BUDGET.tick()."""
    BUDGET.tick()


def follow() -> None:
    """BUDGET.follow() (in the event loop)."""
    BUDGET.follow()


async def run(executor: Any, kind: str, fn: Callable[..., Any], *args: Any,
              cancel: Optional[Flag] = None) -> Any:
    """fn(*args) in `executor`, holding a place for `kind`, deferring to this event loop."""
    loop = asyncio.get_running_loop()
    BUDGET.follow(loop)
    return await loop.run_in_executor(
        executor, functools.partial(BUDGET.call, kind, fn, *args, cancel=cancel))
