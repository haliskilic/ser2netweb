"""The regular expressions people give the CAN side for serial text (a capture's "serial"
trigger, a timeline rule), run in a worker process.

Python's re holds the GIL while it matches and has no timeout, so an expression that
backtracks a lot would stop the event loop and every bridge with it, whatever thread it runs
in. This uses the console's worker (sequences/regexwork.py: a limit of processor time per
match, a stuck process ended) with a process of its own, so that a busy console text never
keeps the console's sequences waiting. The process is started with the first search (a
trigger makes one when it is armed) and ended with the last user of WORKER.

    check(pattern)               ValueError: no expression, or too slow on test texts
    with WORKER: WORKER.search(pattern, line)

Blocking: worker threads only, never the event loop."""
from __future__ import annotations

import threading
from typing import Any, Optional

from ..sequences import regexwork
from ..sequences.regexwork import RegexInvalid, RegexTimeout, RegexUnavailable

KNOWN_MAX = 256        # expressions remembered as checked


class _Worker:
    """The shared process. `with` keeps it for a while: it is stopped with its last user."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._users = 0
        self._pool: Optional[regexwork.Pool] = None

    def __enter__(self) -> _Worker:
        with self._lock:
            self._users += 1
            if self._pool is None:
                self._pool = regexwork.Pool(size=1)
        return self

    def __exit__(self, *exc: object) -> None:
        with self._lock:
            self._users -= 1
            if not self._users and self._pool is not None:
                self._pool.stop()      # (its process; started again when needed)

    @property
    def running(self) -> bool:
        pool = self._pool
        return pool is not None and any(p.running for p in pool.procs)

    def _call(self, req: dict[str, Any]) -> dict[str, Any]:
        pool = self._pool
        if pool is None:
            raise RegexUnavailable("is not in use")
        return pool._call(req)     # (the blocking half of the pool's async methods)

    def search(self, pattern: str, text: str) -> bool:
        """Whether `pattern` is found in `text`. RegexTimeout, RegexUnavailable."""
        return bool(self._call({"op": "search", "p": pattern, "t": text}).get("m"))

    def probe(self, pattern: str) -> None:
        self._call({"op": "probe", "p": pattern, "probes": list(regexwork.PROBES)})


WORKER = _Worker()
_known: dict[str, None] = {}      # expressions check() accepted, the oldest first
_known_lock = threading.Lock()


def check(pattern: str) -> None:
    """ValueError (with the reason) for a text that is no regular expression or one that
    takes too long on test texts; RegexUnavailable when that can't be told now."""
    with _known_lock:
        if pattern in _known:
            return
    with WORKER:
        for attempt in range(2):
            try:
                WORKER.probe(pattern)
                break
            except RegexInvalid as e:
                raise ValueError(str(e)) from None
            except RegexTimeout as e:
                # (no answer in time may also be a machine that held the process up)
                if attempt or not str(e).startswith("no answer"):
                    raise ValueError(
                        "the regular expression is too slow (it took more than "
                        f"{regexwork.LIMIT_S * 1000:g} ms on a test text): make it "
                        "simpler") from None
    with _known_lock:
        _known[pattern] = None
        while len(_known) > KNOWN_MAX:
            del _known[next(iter(_known))]


__all__ = ["WORKER", "RegexTimeout", "RegexUnavailable", "check"]
