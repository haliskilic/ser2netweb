"""The console's regular expressions (waits, verifies, error patterns, parameter patterns)
are compiled and run in a worker process, never in the server process.

Python's re has no timeout and holds the GIL while it matches: a costly expression in the
server would stop the event loop, and every bridge with it (a thread does not help). Its
compiler is Python code, slow on long patterns, so the server does not compile a user's
expression either. Here an expression can only hold up the worker, which is ended and
started afresh.

The worker (started and stopped by workerproc.py: the same Python, isolated, in a bare
environment; a frozen build runs itself with WORKER_ARG, which cli.main hands to
worker_main()) reads one JSON request per line on stdin and answers one line on stdout:
  {"op": "search", "p": pattern, "t": text, "pos": n}  -> {"m": [start, end, groups, named]}
                                                          or {"m": null}
  {"op": "fullmatch", "p": pattern, "t": text}         -> {"m": true | false}
  {"op": "probe", "p": pattern, "probes": [texts]}     -> {"ok": true}
  {"op": "compile", "p": pattern}                      -> {"ok": true}
  any                                                  -> {"slow": true} (over its limit),
                                                          {"err": "..."} (no valid pattern)
The worker compiles a pattern with COMPILE_S of processor time at most and keeps the CACHE
it used last. Each match gets LIMIT_S of processor time: on POSIX a CPU timer
(ITIMER_VIRTUAL) stops it when it is up (re looks for signals while it matches);
elsewhere the time is measured when it ends. A request without an answer within KILL_S
kills the process (the next request starts a new one). Both raise RegexTimeout here, and
the caller fails the step or refuses the pattern with a clear message. A process that
hardly used the processor meanwhile is held up by the machine (it swaps, it was paused),
not by the expression: it gets up to HELD_UP_S, and is then RegexUnavailable. A process that ended
(or can't be started) raises RegexUnavailable. POOL holds WORKERS processes (started when
first needed), each used by one request at a time from one of the pool's own WORKERS
threads: the event loop only waits, a request waiting for its turn is a future (it holds
no thread of the server's default executor), and one whose caller gave up before its turn
is dropped. Stopping the pool closes the processes' input (each ends by itself); only a
stuck one is killed. At shutdown the pool is closed (Jobs.stop_all, after the jobs): no
process is started again until it is opened (Jobs.load).

The same approach as the content alerts' worker (contentworker.py, its own module there);
the two are kept apart until they are merged.

Validation helpers for the console (model.py stays free of I/O):
  await check_params(seq, values)   the values against their parameters' patterns;
  await check_regexes(seq)          every regular expression of a sequence compiles (a
                                    preview, a run);
  await probe_sequence(seq)         ... and is fast enough on PROBES, and the parameters'
                                    defaults match their patterns: one that is too slow is
                                    refused when the sequence is saved.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import queue
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterator, Optional

from .. import workerproc
from ..i18n import _
from .model import Sequence, SequenceError, pattern_checks, regexes

WORKER_ARG = "--console-regex-worker"
_WORKER = "ser2netweb.sequences.regexwork:worker_main"
LIMIT_S = 0.1         # processor time one match may take
COMPILE_S = 0.25      # ... and compiling a pattern
KILL_S = 1.0          # a request without an answer this long kills the process
HELD_UP_S = 5.0       # ... this long when the process hardly worked meanwhile
BUSY_S = LIMIT_S + COMPILE_S   # ... (it is the expression when it worked this long)
START_S = 15.0        # the process says it is ready within this long, or it is no use
RETRY_S = 30.0        # ... and is not started again before this long
WORKERS = 2
CACHE = 128           # compiled patterns a process keeps (the least recently used go)
# texts a slow ("catastrophic") pattern takes long on: runs of one character class and
# repeated words without what would end the match
PROBES = ("a" * 48 + "!", "0" * 48 + "!", " " * 48 + "!", "ab" * 24 + "!", "a1" * 24 + "!",
          "word " * 16 + "!", "x\n" * 24 + "!", "=> " * 16 + "x", "a=" * 24 + "\n")


class RegexTimeout(Exception):
    """The expression took longer than its limit (or gave no answer within KILL_S)."""


class RegexUnavailable(Exception):
    """No worker process could be started, or it ended while it worked."""


class RegexInvalid(Exception):
    """Not a valid regular expression (the worker's re.error)."""


def worker_command(target: str = _WORKER) -> list[str]:
    """The worker's command line (workerproc.command)."""
    return workerproc.command(WORKER_ARG, target)


class _Ended(Exception):
    """The process's output ended (it is gone)."""


class _Proc:
    """One worker process; used by one thread at a time (Pool)."""

    def __init__(self, target: str) -> None:
        self.target = target
        self.interrupt = True        # the CPU timer where there is one (tests: off)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lines: queue.Queue[Optional[str]] = queue.Queue()
        self._failed_at = -1e18
        self.starts = 0

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start(self) -> None:
        if time.monotonic() - self._failed_at < RETRY_S:
            raise RegexUnavailable("its process could not be started a moment ago")
        try:
            proc = workerproc.popen(worker_command(self.target), text=True, encoding="ascii",
                                    bufsize=1)
        except OSError as e:
            self._failed_at = time.monotonic()
            raise RegexUnavailable(f"its process could not be started: {e}") from None
        lines: queue.Queue[Optional[str]] = queue.Queue()
        threading.Thread(target=_read, args=(proc, lines), name="console-regex-read",
                         daemon=True).start()
        self._proc, self._lines = proc, lines
        try:
            ready = self._next(START_S)
        except _Ended:
            ready = None
        if ready != '{"ready": true}':
            self.kill()
            self._failed_at = time.monotonic()
            raise RegexUnavailable(f"its process did not start within {START_S:g} s")
        self.starts += 1

    def _next(self, timeout: float) -> Optional[str]:
        """The process's next line; None when none came within `timeout`, _Ended when its
        output ended."""
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            return None
        if line is None:
            raise _Ended()
        return line.strip()

    def stop(self) -> None:
        """End the process: its input closed (it ends by itself), killed only when it is
        still there after a moment."""
        proc, self._proc = self._proc, None
        if proc is not None:
            workerproc.stop(proc)

    def kill(self) -> None:
        """End the process at once (it is stuck in a match)."""
        proc, self._proc = self._proc, None
        if proc is not None:
            workerproc.kill(proc)

    def request(self, req: dict[str, Any]) -> dict[str, Any]:
        """One request's answer; raises RegexTimeout, RegexUnavailable, RegexInvalid."""
        if not self.running:
            self.stop()          # (one that ended: its pipes closed)
            self._start()
        req["i"] = self.interrupt
        proc, cpu = self._proc, _cpu_s(self._proc)
        try:
            stdin = self._proc.stdin if self._proc is not None else None
            if stdin is None:
                raise OSError("no process")
            stdin.write(json.dumps(req) + "\n")
            stdin.flush()
        except (OSError, ValueError):
            self.stop()
            raise RegexUnavailable("its process ended") from None
        try:
            line, end, held = None, time.monotonic() + HELD_UP_S, True
            while line is None and held and time.monotonic() < end:
                line = self._next(KILL_S)
                used = _cpu_s(proc) if line is None else None
                held = cpu is not None and used is not None and used - cpu < BUSY_S
        except _Ended:        # gone (it crashed, or was ended from outside)
            self.stop()
            raise RegexUnavailable("its process ended") from None
        if line is None:      # stuck past the timer: killed, started afresh next time
            self.kill()
            if held:
                raise RegexUnavailable(f"gave no answer within {HELD_UP_S:g} s (the machine "
                                       "held it up)")
            raise RegexTimeout(f"no answer within {KILL_S:g} s")
        try:
            out = json.loads(line)
        except ValueError:
            self.stop()
            raise RegexUnavailable("its process answered garbage") from None
        if out.get("slow"):
            raise RegexTimeout(f"over {LIMIT_S * 1000:g} ms")
        if "err" in out:
            raise RegexInvalid(str(out["err"]))
        return out


def _cpu_s(proc: Any) -> Optional[float]:
    """The processor time process `proc` used so far (None: can't be told)."""
    from ..contentworker import _cpu_s as used   # (here: the process itself needs none of it)
    return used(proc)


def _read(proc: subprocess.Popen[str], lines: queue.Queue[Optional[str]]) -> None:
    out = proc.stdout
    try:
        for line in out if out is not None else ():
            lines.put(line)
    except (OSError, ValueError):
        pass
    lines.put(None)


class Pool:
    """WORKERS processes, started when needed; the async methods run a request on one of
    the pool's own threads, one per process (module docstring)."""

    def __init__(self, size: int = WORKERS, target: str = _WORKER) -> None:
        self._idle: queue.Queue[_Proc] = queue.Queue()
        self.procs = [_Proc(target) for _ in range(size)]
        for p in self.procs:
            self._idle.put(p)
        self._executor = ThreadPoolExecutor(max_workers=size,
                                            thread_name_prefix="console-regex")
        self.closed = False

    def _call(self, req: dict[str, Any]) -> dict[str, Any]:
        proc = self._idle.get()
        try:
            if self.closed:
                raise RegexUnavailable("is not available: ser2netweb is stopping")
            return proc.request(req)
        finally:
            self._idle.put(proc)

    async def _run(self, req: dict[str, Any]) -> dict[str, Any]:
        # (a request still waiting when its caller is cancelled is dropped unsent)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._call, req)

    async def search(self, pattern: str, text: str, pos: int = 0
                     ) -> Optional[tuple[int, int, tuple, dict]]:
        """re.search(pattern, text, pos): (start, end, groups, named) or None."""
        out = await self._run({"op": "search", "p": pattern, "t": text, "pos": pos})
        m = out.get("m")
        if not m:
            return None
        return int(m[0]), int(m[1]), tuple(m[2]), dict(m[3])

    async def fullmatch(self, pattern: str, text: str) -> bool:
        out = await self._run({"op": "fullmatch", "p": pattern, "t": text})
        return bool(out.get("m"))

    async def probe(self, pattern: str, texts: tuple[str, ...] = PROBES) -> None:
        """Raise RegexTimeout when `pattern` takes too long on `texts` (RegexInvalid when it
        is no expression)."""
        await self._run({"op": "probe", "p": pattern, "probes": list(texts)})

    async def compile(self, pattern: str) -> None:
        """Raise RegexInvalid when `pattern` is no expression (RegexTimeout when compiling
        it takes too long)."""
        await self._run({"op": "compile", "p": pattern})

    def stop(self) -> None:
        """End the processes, each by its input closing (started again when needed)."""
        for p in self.procs:
            p.stop()

    def close(self) -> None:
        """At shutdown: end the processes and start none again (a request then raises
        RegexUnavailable) until open()."""
        self.closed = True
        self.stop()

    def open(self) -> None:
        """At start: processes may be started again (after a close())."""
        self.closed = False


POOL = Pool()


# ---------------------------------------------------------------------- validation
def _slow(pattern: str) -> str:
    return _("the regular expression {0} is too slow (it took more than {1} ms on a test "
             "text): make it simpler").format(pattern, f"{LIMIT_S * 1000:g}")


def _invalid(e: Exception) -> str:
    return _("is not a valid regular expression: {0}").format(e)


def _unavailable(e: Exception) -> str:
    return _("regular expressions can't be checked now: {0}").format(e)


async def check_params(seq: Sequence, values: dict[str, str], path: str = "params",
                       pool: Optional[Pool] = None) -> None:
    """The values (model.resolve_params) against their parameters' patterns, in the
    worker. Raises SequenceError."""
    pool = pool or POOL
    for name, pattern, value in pattern_checks(seq, values):
        where = f"{path}.{name}"
        try:
            ok = await pool.fullmatch(pattern, value)
        except RegexTimeout:
            raise SequenceError(where, _slow(pattern)) from None
        except RegexInvalid as e:
            raise SequenceError(f"params[{_index(seq, name)}].pattern", _invalid(e)) from None
        except RegexUnavailable as e:
            raise SequenceError(where, _unavailable(e)) from None
        if not ok:
            raise SequenceError(where, _("does not match the pattern {0}").format(pattern))


def _index(seq: Sequence, name: str) -> int:
    return next((i for i, p in enumerate(seq.params) if p.name == name), 0)


async def check_regexes(seq: Sequence, pool: Optional[Pool] = None) -> None:
    """Every regular expression of `seq` (model.regexes) compiles, in the worker. Raises
    SequenceError."""
    pool = pool or POOL
    for where, pattern in regexes(seq):
        try:
            await pool.compile(pattern)
        except RegexTimeout:
            raise SequenceError(where, _slow(pattern)) from None
        except RegexInvalid as e:
            raise SequenceError(where, _invalid(e)) from None
        except RegexUnavailable as e:
            raise SequenceError(where, _unavailable(e)) from None


async def probe_sequence(seq: Sequence, pool: Optional[Pool] = None) -> None:
    """Every regular expression of `seq` against PROBES (it must compile and be fast
    enough), and the parameters' defaults against their patterns: one that is too slow
    (or a default that does not match) is refused. Raises SequenceError."""
    pool = pool or POOL
    for where, pattern in regexes(seq):
        try:
            await pool.probe(pattern)
        except RegexTimeout:
            raise SequenceError(where, _slow(pattern)) from None
        except RegexInvalid as e:
            raise SequenceError(where, _invalid(e)) from None
        except RegexUnavailable as e:
            raise SequenceError(where, _unavailable(e)) from None
    defaults = {p.name: p.default for p in seq.params if p.default}
    await check_params(seq, defaults, "params", pool)


# ---------------------------------------------------------------------- the process
class _Slow(Exception):
    pass


def _alarm(_signum: int, _frame: Any) -> None:
    raise _Slow()


@contextlib.contextmanager
def _limit(interrupt: bool, seconds: float = LIMIT_S) -> Iterator[None]:
    timer = getattr(signal, "setitimer", None) if interrupt else None   # (POSIX)
    which = getattr(signal, "ITIMER_VIRTUAL", 0)
    begun = time.process_time()
    if timer is not None:
        timer(which, seconds)
    try:
        yield
    finally:
        if timer is not None:
            timer(which, 0)
    if time.process_time() - begun > seconds:
        raise _Slow()


def _answer(req: dict[str, Any], cache: dict[str, Any]) -> dict[str, Any]:
    import re
    pattern = str(req["p"])
    interrupt = bool(req.get("i", True))
    rx = cache.pop(pattern, None)
    if rx is None:
        try:
            with _limit(interrupt, COMPILE_S):
                rx = re.compile(pattern)
        except (re.error, RecursionError, OverflowError, ValueError) as e:
            return {"err": str(e)}
        while len(cache) >= CACHE:           # the least recently used goes
            cache.pop(next(iter(cache)))
    cache[pattern] = rx                      # (the most recently used last)
    op = req.get("op")
    if op == "compile":
        return {"ok": True}
    with _limit(interrupt):
        if op == "search":
            m = rx.search(str(req["t"]), int(req.get("pos") or 0))
            return {"m": [m.start(), m.end(), list(m.groups()), m.groupdict()] if m else None}
        if op == "fullmatch":
            return {"m": rx.fullmatch(str(req["t"])) is not None}
        if op == "probe":
            for text in req.get("probes") or ():
                rx.search(str(text))
                rx.fullmatch(str(text))
            return {"ok": True}
    return {"err": f"unknown request {op!r}"}


def worker_main() -> int:
    """The process (WORKER_ARG of a frozen build runs this): requests from stdin, answers
    to stdout, until stdin ends."""
    workerproc.ignore_stop_signals()
    if hasattr(signal, "SIGVTALRM"):
        signal.signal(signal.SIGVTALRM, _alarm)
    cache: dict[str, Any] = {}
    out = sys.stdout
    out.write('{"ready": true}\n')
    out.flush()
    for line in sys.stdin:
        try:
            req = json.loads(line)
            answer = _answer(req, cache)
        except _Slow:
            answer = {"slow": True}
        except (ValueError, KeyError, TypeError) as e:
            answer = {"err": f"bad request: {e}"}
        out.write(json.dumps(answer) + "\n")
        out.flush()
    return 0
