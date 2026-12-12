"""What the traffic histories of all lines share: a few writer threads, one memory budget
for what waits to be written, and the free space of the disk.

  * THREADS threads write for every line: a store with something to do (records queued, a
    block to flush, a retry, a delete to try again) is put in line and taken by the next
    free thread, which handles up to HistoryStore.BATCH of its items and puts it back in
    line if more wait (one store is only ever handled by one thread at a time);
  * BUDGET bytes of traffic may wait in memory for all lines together, at most LINE_MAX
    of them for one line (so a line that floods can't keep the others from recording);
    what does not fit is counted per line and written as a GAP record of that line;
  * below storage.floor() free space no line pauses while there is something to delete:
    make_room() deletes the oldest closed segment of all lines (each live line keeps at
    least one segment; the line gets a MARK record "disk-low") until there is 10% more
    free space than the floor again, and only a line that finds nothing left to delete
    pauses. The folders of lines without a store (`dormant`: deleted lines, which need keep
    nothing, and lines whose history is off) take part in the same oldest-first order;
    their manifest notes what was dropped and when.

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
THREADS = max(1, min(4, os.cpu_count() or 2))
BUDGET = 64 * MB
LINE_MAX = 16 * MB


class WriterPool:
    """See the module docstring. threads / budget / line_max: for tests."""

    def __init__(self, threads: int = THREADS, budget: int = BUDGET,
                 line_max: Optional[int] = None,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.threads = max(1, threads)
        self.budget = budget
        self.line_max = min(budget, line_max if line_max is not None else LINE_MAX)
        self.queued = 0                     # bytes waiting, all lines (under _mem)
        self._log = log or (lambda _m: None)
        self._mem = threading.Lock()
        self._cv = threading.Condition()
        self._ready: collections.deque = collections.deque()
        self._timers: list[tuple[float, int, Any]] = []
        self._count = itertools.count()
        self._workers: list[threading.Thread] = []
        self._stopping = False
        self._stores: "weakref.WeakSet[HistoryStore]" = weakref.WeakSet()
        # make_room, and what must not run beside it: a store opening on a dormant folder,
        # a folder deleted (HistoryManager)
        self.room_lock = threading.RLock()
        # the folders of lines without a store: () -> [(folder, keep one segment)]
        self.dormant: Optional[Callable[[], list[tuple[str, bool]]]] = None

    # ---------------------------------------------------------------- stores
    def register(self, store: "HistoryStore") -> None:
        with self._cv:
            self._stores.add(store)
            if not self._workers:
                self._stopping = False
                for n in range(self.threads):
                    t = threading.Thread(target=self._run, daemon=True,
                                         name=f"history-writer-{n + 1}")
                    t.start()
                    self._workers.append(t)

    def unregister(self, store: "HistoryStore") -> None:
        with self._cv:
            self._stores.discard(store)

    def stores(self) -> list["HistoryStore"]:
        with self._cv:
            return list(self._stores)

    def stop(self, timeout: float = 5.0) -> None:
        """End the threads (once the stores are closed; a later register starts them
        again)."""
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

    # ---------------------------------------------------------------- scheduling
    def schedule(self, store: "HistoryStore") -> None:
        """Put a store in line (the caller has marked it scheduled)."""
        with self._cv:
            self._ready.append(store)
            self._cv.notify()

    def wake_at(self, store: "HistoryStore", when: float) -> None:
        """Have the store handled at time.monotonic() `when` (a flush, a retry)."""
        with self._cv:
            heapq.heappush(self._timers, (when, next(self._count), store))
            if self._timers[0][2] is store:
                self._cv.notify()

    def _run(self) -> None:
        while True:
            store = None
            due: list[Any] = []
            with self._cv:
                while True:
                    if self._stopping:
                        return
                    now = time.monotonic()
                    while self._timers and self._timers[0][0] <= now:
                        due.append(heapq.heappop(self._timers)[2])
                    if due:
                        break
                    if self._ready:
                        store = self._ready.popleft()
                        break
                    wait = self._timers[0][0] - now if self._timers else None
                    self._cv.wait(wait)
            for st in due:
                st._kick()
            if store is not None:
                try:
                    store._work()
                except Exception as e:  # (never end a writer thread)
                    self._log(f"history {store.key}: writer failed: {e!r}")

    # ---------------------------------------------------------------- free space
    def make_room(self, folder: str) -> bool:
        """Delete the oldest closed segments of all lines until the disk `folder` is on
        has 10% more free space than storage.floor() again (each line keeps at least one
        segment): True once it has, False when nothing more can be deleted. Blocking."""
        from .store import dormant_oldest, drop_dormant
        with self.room_lock:
            skip: set[Any] = set()
            while True:
                try:
                    storage.check_space(folder, resuming=True)
                    return True
                except storage.LowSpace:
                    pass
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
                        if not drop_dormant(*victim):
                            skip.add(victim[0])
                        else:
                            self._log(f"history: a segment of {victim[0]} deleted, the disk "
                                      "is almost full")
                    elif not victim._drop_for_room():
                        skip.add(id(victim))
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
