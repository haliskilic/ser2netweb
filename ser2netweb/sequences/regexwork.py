"""The console's regular expressions (waits, verifies, error patterns, parameter patterns)
run in a worker process, never in the server process.

Python's re has no timeout and holds the GIL while it matches: a costly expression in the
server would stop the event loop, and every bridge with it (a thread does not help). Here
it can only hold up the worker, which is ended and started afresh.

The worker (the same Python, isolated: -I, a bare environment; a frozen build runs itself
with WORKER_ARG, which cli.main hands to worker_main()) reads one JSON request per line on
stdin and answers one line on stdout:
  {"op": "search", "p": pattern, "t": text, "pos": n}  -> {"m": [start, end, groups, named]}
                                                          or {"m": null}
  {"op": "fullmatch", "p": pattern, "t": text}         -> {"m": true | false}
  {"op": "probe", "p": pattern, "probes": [texts]}     -> {"ok": true}
  any                                                  -> {"slow": true} (over LIMIT_S),
                                                          {"err": "..."} (no valid pattern)
Each request gets LIMIT_S of processor time: on POSIX a CPU timer (ITIMER_VIRTUAL) stops a
match when it is up (re looks for signals while it matches); elsewhere the time is measured
when it ends. A request without an answer within KILL_S ends the process (the next request
starts a new one). Both raise RegexTimeout here, and the caller fails the step or refuses the
pattern with a clear message. POOL holds WORKERS processes (started when first needed), each
used by one request at a time, from a worker thread (asyncio.to_thread): the event loop only
waits.

The same approach as the content alerts' worker (contentworker.py, its own module there);
the two are kept apart until they are merged.

Validation helpers for the console (model.py stays free of I/O):
  await check_params(seq, values)   the values against their parameters' patterns;
  await probe_sequence(seq)         every regular expression of a sequence (and its
                                    parameters' patterns with their defaults) against
                                    PROBES: one that is too slow is refused when it is saved.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Iterator, Optional

from ..i18n import _
from .model import Sequence, SequenceError, pattern_checks, regexes

WORKER_ARG = "--console-regex-worker"
_WORKER = "ser2netweb.sequences.regexwork:worker_main"
LIMIT_S = 0.1         # processor time one request may take
KILL_S = 1.0          # a request without an answer this long ends the process
START_S = 15.0        # the process says it is ready within this long, or it is no use
RETRY_S = 30.0        # ... and is not started again before this long
WORKERS = 2
CACHE = 128           # compiled patterns a process keeps
# texts a slow ("catastrophic") pattern takes long on: runs of one character class and
# repeated words without what would end the match
PROBES = ("a" * 48 + "!", "0" * 48 + "!", " " * 48 + "!", "ab" * 24 + "!", "a1" * 24 + "!",
          "word " * 16 + "!", "x\n" * 24 + "!", "=> " * 16 + "x", "a=" * 24 + "\n")

_BOOT = ("import sys, json\n"
         "sys.path[:] = json.loads(sys.argv[1])\n"
         "mod, _, fn = sys.argv[2].partition(':')\n"
         "import importlib\n"
         "raise SystemExit(getattr(importlib.import_module(mod), fn)())\n")


class RegexTimeout(Exception):
    """The expression took longer than LIMIT_S (or gave no answer within KILL_S)."""


class RegexUnavailable(Exception):
    """No worker process could be started."""


class RegexInvalid(Exception):
    """Not a valid regular expression (the worker's re.error)."""


def worker_command(target: str = _WORKER) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, WORKER_ARG]
    path = [os.path.abspath(p) for p in sys.path]      # (it runs in another folder)
    return [sys.executable, "-I", "-B", "-c", _BOOT, json.dumps(path), target]


def _child_env() -> dict[str, str]:
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG",
            "LC_ALL", "LC_CTYPE", "HOME", "USERPROFILE")
    return {k: v for k, v in os.environ.items() if k in keep}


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
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(worker_command(self.target), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env=_child_env(), cwd=tempfile.gettempdir(),
                                    creationflags=flags, text=True, encoding="ascii",
                                    bufsize=1)
        except OSError as e:
            self._failed_at = time.monotonic()
            raise RegexUnavailable(f"its process could not be started: {e}") from None
        lines: queue.Queue[Optional[str]] = queue.Queue()
        threading.Thread(target=_read, args=(proc, lines), name="console-regex-read",
                         daemon=True).start()
        self._proc, self._lines = proc, lines
        if self._next(START_S) != '{"ready": true}':
            self.kill()
            self._failed_at = time.monotonic()
            raise RegexUnavailable(f"its process did not start within {START_S:g} s")
        self.starts += 1

    def _next(self, timeout: float) -> Optional[str]:
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            return None
        return None if line is None else line.strip()

    def kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is None:
            return
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout):
            with contextlib.suppress(Exception):
                if stream is not None:
                    stream.close()

    def request(self, req: dict[str, Any]) -> dict[str, Any]:
        """One request's answer; raises RegexTimeout, RegexUnavailable, RegexInvalid."""
        if not self.running:
            self.kill()
            self._start()
        req["i"] = self.interrupt
        try:
            stdin = self._proc.stdin if self._proc is not None else None
            if stdin is None:
                raise OSError("no process")
            stdin.write(json.dumps(req) + "\n")
            stdin.flush()
        except (OSError, ValueError):
            self.kill()
            raise RegexUnavailable("its process ended") from None
        line = self._next(KILL_S)
        if line is None:      # stuck past the timer (or gone): started afresh next time
            self.kill()
            raise RegexTimeout(f"no answer within {KILL_S:g} s")
        try:
            out = json.loads(line)
        except ValueError:
            self.kill()
            raise RegexUnavailable("its process answered garbage") from None
        if out.get("slow"):
            raise RegexTimeout(f"over {LIMIT_S * 1000:g} ms")
        if "err" in out:
            raise RegexInvalid(str(out["err"]))
        return out


def _read(proc: subprocess.Popen[str], lines: queue.Queue[Optional[str]]) -> None:
    out = proc.stdout
    try:
        for line in out if out is not None else ():
            lines.put(line)
    except (OSError, ValueError):
        pass
    lines.put(None)


class Pool:
    """WORKERS processes, started when needed; the async methods run a request in a worker
    thread (the event loop never matches a user's expression)."""

    def __init__(self, size: int = WORKERS, target: str = _WORKER) -> None:
        self._idle: queue.Queue[_Proc] = queue.Queue()
        self.procs = [_Proc(target) for _ in range(size)]
        for p in self.procs:
            self._idle.put(p)

    def _call(self, req: dict[str, Any]) -> dict[str, Any]:
        proc = self._idle.get()
        try:
            return proc.request(req)
        finally:
            self._idle.put(proc)

    async def _run(self, req: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(self._call, req)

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

    def stop(self) -> None:
        """End the processes (started again when needed)."""
        for p in self.procs:
            p.kill()


POOL = Pool()


# ---------------------------------------------------------------------- validation
def _slow(pattern: str) -> str:
    return _("the regular expression {0} is too slow (it took more than {1} ms on a test "
             "text): make it simpler").format(pattern, f"{LIMIT_S * 1000:g}")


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
        except (RegexUnavailable, RegexInvalid) as e:
            raise SequenceError(where, _unavailable(e)) from None
        if not ok:
            raise SequenceError(where, _("does not match the pattern {0}").format(pattern))


async def probe_sequence(seq: Sequence, pool: Optional[Pool] = None) -> None:
    """Every regular expression of `seq` against PROBES, and the parameters' defaults
    against their patterns: one that is too slow (or a default that does not match) is
    refused. Raises SequenceError."""
    pool = pool or POOL
    for where, pattern in regexes(seq):
        try:
            await pool.probe(pattern)
        except RegexTimeout:
            raise SequenceError(where, _slow(pattern)) from None
        except RegexInvalid as e:
            raise SequenceError(where, _("is not a valid regular expression: {0}").format(e)) \
                from None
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
def _limit(interrupt: bool) -> Iterator[None]:
    timer = getattr(signal, "setitimer", None) if interrupt else None   # (POSIX)
    which = getattr(signal, "ITIMER_VIRTUAL", 0)
    begun = time.process_time()
    if timer is not None:
        timer(which, LIMIT_S)
    try:
        yield
    finally:
        if timer is not None:
            timer(which, 0)
    if time.process_time() - begun > LIMIT_S:
        raise _Slow()


def _answer(req: dict[str, Any], cache: dict[str, Any]) -> dict[str, Any]:
    import re
    pattern = str(req["p"])
    rx = cache.get(pattern)
    if rx is None:
        try:
            rx = re.compile(pattern)
        except (re.error, RecursionError, OverflowError, ValueError) as e:
            return {"err": str(e)}
        if len(cache) >= CACHE:
            cache.clear()
        cache[pattern] = rx
    op = req.get("op")
    with _limit(bool(req.get("i", True))):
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
