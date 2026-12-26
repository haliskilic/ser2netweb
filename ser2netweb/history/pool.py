"""What the traffic histories of all lines share: a few writer threads, one memory budget
for what waits to be written, and the free space of the disk.

  * writer threads write for every line: a store with something to do (records queued, a
    block to flush, a retry, a delete to try again) is put in line and taken by the next
    free thread, which handles up to HistoryStore.BATCH of its items and puts it back in
    line if more wait (one store is only ever handled by one thread at a time). There is
    THREADS_MIN of them (one: the writers are idle most of the time, and every thread
    more takes the GIL in turns with the event loop: on a busy machine 4 writers cut a
    bridge's throughput far more than 1); only when the writers fall behind (more than
    GROW_AT of the budget waits) and none is free another one starts, at most one per
    GROW_EVERY_S and up to THREADS (zlib and the writes then run side by side; a single
    writer that can't keep up would lose traffic), so the pool settles at the fewest that
    keep up; one that found nothing to do for IDLE_EXIT_S ends again;
  * BUDGET bytes of traffic may wait in memory for all lines together, at most LINE_MAX
    of them for one line (so a line that floods can't keep the others from recording);
    what does not fit is counted per line and written as a GAP record of that line. The
    control records (session opens and closes, line events, gaps a caller reports) have a
    budget of their own, counted in records: CONTROL_MAX for all lines, CONTROL_LINE_MAX
    for one (a flood of connections or refusals while the writer is stalled);
  * below storage.history_floor() free space (the shared floor and a headroom above it the
    others use: the archive's files being made, traces, CAN recordings; the bytes the
    archive's files hold, `credit`, count as free) no line pauses while there is something
    to delete: make_room() deletes the oldest closed segment of all lines (each live line
    keeps at least one segment; the line gets a MARK record "disk-low") until there is
    storage.history_resume() free again, and only a line that finds nothing left to delete
    pauses. The log says the first deletion of a run and then at most one line a minute
    (DROP_LOG_S) with how many more. The folders of lines without a store (`dormant`:
    deleted lines, which need keep nothing, and lines whose history is off) take part in the
    same oldest-first order; their manifest notes what was dropped and when. Some file
    systems show a deleted file's space only seconds later (btrfs, ZFS: with their next
    commit), so what was deleted counts as free until it shows, FREED_SHOWS_S at most. The
    space is looked at every WATCH_S meanwhile: the lines write it full again, and a look
    later would not tell. Where it never shows (snapshots hold the files), deleting more
    would free nothing either: the lines pause until there is more free space, and one
    segment is tried every STUCK_TRY_S.

Every HistoryStore uses default_pool() unless it is given one (HistoryManager makes its
own, closed with it).
"""
from __future__ import annotations

import collections
import heapq
import itertools
import os
import threading
import time
import weakref
from typing import TYPE_CHECKING, Any, Callable, Optional

from .. import storage

if TYPE_CHECKING:
    from .store import HistoryStore

MB = 1024 * 1024
THREADS = max(1, min(4, os.cpu_count() or 2))    # writer threads at most
THREADS_MIN = 1                                 # ... and always
IDLE_EXIT_S = 30.0    # a writer past THREADS_MIN ends after this long without work
GROW_AT = 1 / 8       # ... and one more starts while this share of the budget waits,
GROW_EVERY_S = 2.0    # at most one per this long
BUDGET = 64 * MB
LINE_MAX = 16 * MB
CONTROL_MAX = 100_000
CONTROL_LINE_MAX = 20_000
DROP_LOG_S = 60.0     # segments deleted for room: at most one log line this often
FREED_SHOWS_S = 60.0  # a deleted segment counts as free this long, until the disk says so
WATCH_S = 1.0         # ... the free space is looked at this often until it does
WATCH_GAP_S = 5.0     # ... without a look for longer, it proves nothing that it did not show
STUCK_SHARE = 1 / 4   # deleting frees nothing: less than this share of it showed
STUCK_TRY_S = 3600.0  # deleting freed nothing: one more segment is tried this often


class _Watch:
    """The pool's look at the free space in line among the stores' timers."""

    def __init__(self, look: Callable[[], None]) -> None:
        self._kick = look


class WriterPool:
    """See the module docstring. threads / min_threads: the writer threads at most and
    always (min_threads = threads: a fixed number); budget / line_max: for tests."""

    def __init__(self, threads: int = THREADS, budget: int = BUDGET,
                 line_max: Optional[int] = None,
                 log: Optional[Callable[[str], None]] = None,
                 min_threads: int = THREADS_MIN) -> None:
        self.threads = max(1, threads)
        self.min_threads = max(1, min(min_threads, self.threads))
        self.budget = budget
        self.line_max = min(budget, line_max if line_max is not None else LINE_MAX)
        self.queued = 0                     # bytes waiting, all lines (under _mem)
        self.control = 0                    # control records waiting, all lines (under _mem)
        self.control_max, self.control_line_max = CONTROL_MAX, CONTROL_LINE_MAX
        self.closed = False                 # close(): no store registers until reopen()
        self._log = log or (lambda _m: None)
        self._mem = threading.Lock()
        self._cv = threading.Condition()
        self._ready: collections.deque = collections.deque()
        self._timers: list[tuple[float, int, Any]] = []
        self._count = itertools.count()
        self._workers: list[threading.Thread] = []
        self._idle = 0                      # writers waiting for work (under _cv)
        self._grown_at = 0.0                # time.monotonic() a writer was last added
        self._names = itertools.count(1)
        self._stopping = False
        self._stores: "weakref.WeakSet[HistoryStore]" = weakref.WeakSet()
        # make_room, and what must not run beside it: a store opening on a dormant folder,
        # a folder deleted (HistoryManager)
        self.room_lock = threading.RLock()
        # the folders of lines without a store: () -> [(folder, keep one segment)]
        self.dormant: Optional[Callable[[], list[tuple[str, bool]]]] = None
        # the bytes the archive's files being made hold (counted as free: they go once
        # sent): () -> int
        self.credit: Optional[Callable[[], int]] = None
        # time.monotonic() of the last drop logged (none yet: that clock may begin at 0)
        self._drops_said = float("-inf")
        self._drops_unsaid: dict[str, int] = {}   # line -> segments deleted since
        # what make_room deleted that the disk does not show as free yet (under room_lock):
        # [time.monotonic() to stop waiting at, its bytes, those not shown yet, _risen
        # as it was deleted (-inf: the free space was not looked at all along since)]
        self._unshown: list[list[float]] = []
        self._free_seen = 0                    # the free space it saw last ...
        self._seen_at = float("-inf")          # ... and when (time.monotonic())
        self._risen = 0                        # all rises of the free space it saw, bytes
        self._watch = _Watch(self._look_again)
        self._watched = ""                     # the folder it looks at ("": no look is due)
        self._stuck: Optional[tuple[float, int]] = None   # deleting freed nothing: until
        #                                                   when, the free space then
        self._trying = False                   # ... one segment is tried again

    # ---------------------------------------------------------------- stores
    def register(self, store: "HistoryStore") -> None:
        """Raises RuntimeError once the pool is closed (a store opened as its owner shut
        down)."""
        with self._cv:
            if self.closed:
                raise RuntimeError("the history writer pool is closed")
            self._stores.add(store)
            if not self._workers:
                self._stopping = False
                for _n in range(self.min_threads):
                    self._start_worker()

    def _start_worker(self) -> None:
        """(under _cv)"""
        t = threading.Thread(target=self._run, daemon=True,
                             name=f"history-writer-{next(self._names)}")
        self._workers.append(t)
        t.start()

    @property
    def running(self) -> int:
        """The writer threads there are now."""
        with self._cv:
            return len(self._workers)

    def unregister(self, store: "HistoryStore") -> None:
        with self._cv:
            self._stores.discard(store)

    def stores(self) -> list["HistoryStore"]:
        with self._cv:
            return list(self._stores)

    def close(self, timeout: float = 5.0) -> None:
        """stop(), and no store registers until reopen() (HistoryManager.close)."""
        with self._cv:
            self.closed = True
        self.stop(timeout)

    def reopen(self) -> None:
        with self._cv:
            self.closed = False

    def stop(self, timeout: float = 5.0) -> None:
        """End the threads (once the stores are closed; a store still closing is let
        finish within `timeout`; a later register starts them again)."""
        with self._cv:
            self._stopping = True
            workers, self._workers = self._workers, []
            self._cv.notify_all()
        for t in workers:
            if t is not threading.current_thread():
                t.join(timeout)

    # ---------------------------------------------------------------- memory
    def reserve(self, store: "HistoryStore", cost: int) -> bool:
        """Count `cost` bytes as waiting for `store`; False (nothing counted) when the
        budget or the line's share has no room for them."""
        with self._mem:
            if self.queued + cost > self.budget or store._queued + cost > self.line_max:
                return False
            self.queued += cost
            store._queued += cost
            return True

    def release(self, store: "HistoryStore", freed: int) -> None:
        with self._mem:
            self.queued -= freed
            store._queued -= freed

    def reserve_control(self, store: "HistoryStore") -> bool:
        """Count one control record as waiting for `store`; False when the control budget
        or the line's share of it is full."""
        with self._mem:
            if self.control >= self.control_max or store._ctl_queued >= self.control_line_max:
                return False
            self.control += 1
            store._ctl_queued += 1
            return True

    def release_control(self, store: "HistoryStore", n: int) -> None:
        with self._mem:
            self.control -= n
            store._ctl_queued -= n

    # ---------------------------------------------------------------- scheduling
    def schedule(self, store: "HistoryStore") -> None:
        """Put a store in line (the caller has marked it scheduled)."""
        with self._cv:
            self._ready.append(store)
            if (not self._idle and self.queued > self.budget * GROW_AT
                    and not self._stopping and len(self._workers) < self.threads
                    and time.monotonic() - self._grown_at >= GROW_EVERY_S):
                self._grown_at = time.monotonic()
                self._start_worker()   # (the writers fall behind, and none is free)
            self._cv.notify()

    def wake_at(self, store: Any, when: float) -> None:
        """Have the store (or the _Watch) handled at time.monotonic() `when` (a flush, a retry)."""
        with self._cv:
            heapq.heappush(self._timers, (when, next(self._count), store))
            if self._timers[0][2] is store:
                self._cv.notify()

    def _run(self) -> None:
        me = threading.current_thread()
        while True:
            store = None
            due: list[Any] = []
            with self._cv:
                idle_since = time.monotonic()
                while True:
                    if self._stopping:   # (a store still closing is let finish first)
                        while self._ready:
                            st = self._ready.popleft()
                            if st._closing and not st._finished.is_set():
                                store = st
                                break
                        if store is None:
                            return
                        break
                    now = time.monotonic()
                    while self._timers and self._timers[0][0] <= now:
                        due.append(heapq.heappop(self._timers)[2])
                    if due:
                        break
                    if self._ready:
                        store = self._ready.popleft()
                        break
                    if now - idle_since >= IDLE_EXIT_S:
                        if len(self._workers) > self.min_threads and me in self._workers:
                            self._workers.remove(me)   # (nothing to do for a while: one less)
                            return
                        # one of the writers that stay: idle again from now (a wait of 0
                        # from here on would spin this thread until the next work)
                        idle_since = now
                    wait = IDLE_EXIT_S - (now - idle_since)
                    if self._timers:
                        wait = min(wait, self._timers[0][0] - now)
                    self._idle += 1
                    try:
                        self._cv.wait(max(0.0, wait))
                    finally:
                        self._idle -= 1
            for st in due:
                st._kick()
            if store is not None:
                try:
                    store._work()
                except Exception as e:  # (never end a writer thread)
                    self._log(f"history {store.key}: writer failed: {e!r}")

    # ---------------------------------------------------------------- free space
    def held(self) -> int:
        """The bytes `credit` says the archive's files hold (0 when it can't tell)."""
        try:
            return int(self.credit()) if self.credit is not None else 0
        except Exception:
            return 0

    def note_drop(self, what: str, seq: Any) -> None:
        """Log a segment deleted for room: the first of a run at once, the rest at most once
        a minute (DROP_LOG_S), counted per line."""
        now = time.monotonic()
        with self._mem:
            if now - self._drops_said < DROP_LOG_S:
                self._drops_unsaid[what] = self._drops_unsaid.get(what, 0) + 1
                return
            unsaid, self._drops_unsaid, self._drops_said = self._drops_unsaid, {}, now
        more = sum(unsaid.values())
        self._log(f"history {what}: segment {seq} deleted, the disk is almost full"
                  + (f" ({more} more deleted since the last such line: "
                     + ", ".join(f"{k} {n}" for k, n in sorted(unsaid.items())) + ")"
                     if more else ""))

    def _still_to_show(self, free: int) -> int:
        """The bytes make_room deleted that `free`, the free space now, does not hold yet
        (room_lock held). Those that did not show in time are given up; when the free space
        hardly rose since they were deleted although it was looked at all along, deleting
        frees nothing here (_stuck). (The last of them alone may have shown only in part:
        the lines wrote meanwhile.)"""
        now = time.monotonic()
        more, self._free_seen = max(0, free - self._free_seen), free
        self._risen += more
        gap, self._seen_at = now - self._seen_at > WATCH_GAP_S, now
        for entry in self._unshown:
            shown = min(more, entry[2])
            entry[2] -= shown
            more -= int(shown)
            if gap:
                entry[3] = float("-inf")
        late = [e for e in self._unshown if e[0] <= now]
        gone = [e for e in self._unshown if e[2] <= 0]
        self._unshown = [e for e in self._unshown if e[0] > now and e[2] > 0]
        rose = self._risen - min((e[3] for e in late), default=0)
        if late and rose < sum(e[1] for e in late) * STUCK_SHARE:
            self._stuck, self._trying = (now + STUCK_TRY_S, free), False
            self._unshown = []   # (what went right after them will not show either)
            self._log("history: the segments deleted for room freed no space on the disk "
                      "(file-system snapshots, or another program took it): no more are "
                      "deleted until there is more free space")
        elif gone or late and rose < float("inf"):
            self._trying = False   # (it frees space again)
        return int(sum(e[2] for e in self._unshown))

    def _watch_room(self, folder: str) -> None:
        """Look at the free space again in WATCH_S, by the folder room was made for last
        (room_lock held): one of before may be deleted meanwhile."""
        pending, self._watched = bool(self._watched), folder
        if not pending:
            self.wake_at(self._watch, time.monotonic() + WATCH_S)

    def _look_again(self) -> None:
        """A look at the free space while what was deleted has not shown (a writer thread)."""
        if not self.room_lock.acquire(blocking=False):   # (make_room looks itself)
            self.wake_at(self._watch, time.monotonic() + WATCH_S)
            return
        try:
            folder, self._watched = self._watched, ""
            found = storage.space(folder) if self._unshown else None
            if found is None and self._unshown:   # (deleted meanwhile: a line's that is there)
                folder = next((st.folder for st in self.stores()), folder)
                found = storage.space(folder)
            if found is not None:
                self._still_to_show(found[0])
            if self._unshown:
                self._watch_room(folder)
        finally:
            self.room_lock.release()

    def _is_stuck(self, free: int) -> bool:
        """Is there no use in deleting now (room_lock held)?"""
        if self._stuck is not None:
            until, had = self._stuck
            if free <= had + MB and time.monotonic() < until:
                return True
            self._trying = free <= had + MB   # (more free space: as usual again)
            self._stuck = None
        if not self._unshown:
            return False
        return self._trying

    def make_room(self, folder: str) -> bool:
        """Delete the oldest closed segments of all lines until the disk `folder` is on
        has storage.history_resume() free again (each line keeps at least one segment; the
        archive's files being made count as free, and what was deleted until the disk shows
        it): True once it has, False when nothing more can be deleted, or deleting frees
        nothing. Blocking."""
        from .store import dormant_oldest, dormant_size, drop_dormant
        with self.room_lock:
            skip: set[Any] = set()
            while True:
                found = storage.space(folder)
                if found is None:
                    return True
                unshown = self._still_to_show(found[0])
                try:
                    storage.check_history_space(folder, resuming=True,
                                                credit=self.held() + unshown)
                    return True
                except storage.LowSpace:
                    pass
                if self._is_stuck(found[0]):
                    return False
                victim: Any = None
                oldest: Optional[float] = None
                stores = self.stores()
                for st in stores:
                    if id(st) in skip:
                        continue
                    ts = st._droppable()
                    if ts is not None and (oldest is None or ts < oldest):
                        victim, oldest = st, ts
                open_folders = {os.path.normcase(os.path.abspath(st.folder)) for st in stores}
                for path, keep_one in (self.dormant() if self.dormant is not None else []):
                    if path in skip or os.path.normcase(os.path.abspath(path)) in open_folders:
                        continue
                    ts = dormant_oldest(path, keep_one)
                    if ts is not None and (oldest is None or ts < oldest):
                        victim, oldest = (path, keep_one), ts
                if victim is None:
                    return False
                try:
                    if isinstance(victim, tuple):
                        size = dormant_size(victim[0])
                        if not drop_dormant(*victim):
                            skip.add(victim[0])
                            continue
                        self.note_drop(os.path.basename(victim[0]), "(dormant)")
                    else:
                        size = victim._oldest_size()
                        if not victim._drop_for_room():
                            skip.add(id(victim))
                            continue
                    self._unshown.append([time.monotonic() + FREED_SHOWS_S, size, size,
                                          self._risen])
                    self._watch_room(folder)
                except OSError as e:
                    self._log(f"history: no room made in {victim if isinstance(victim, tuple) else victim.key}: {e}")
                    skip.add(victim[0] if isinstance(victim, tuple) else id(victim))


_default: Optional[WriterPool] = None
_default_lock = threading.Lock()


def default_pool() -> WriterPool:
    """The pool of the stores made without one of their own."""
    global _default
    with _default_lock:
        if _default is None:
            _default = WriterPool()
        return _default
