"""The process that runs the content rules' regular expressions (contentwatch.py runs the
rules; contentrules.py says what they match).

Python's re has no timeout, and it holds the GIL while it searches: in the server process a
regular expression that takes very long would stop every other rule, and the rest of the
server with them. Here it can only hold up this process, which is ended and started afresh.

The server (RegexWorker) starts the process when a mapping has a regular expression rule:
the same Python, isolated (-I, a bare environment: child_env); a frozen build runs itself
with WORKER_ARG, which cli.main hands to worker_main() before anything else, and keeps its
PyInstaller variables, so the child runs from the bundle the parent unpacked. Only
contentwatch's own thread talks to it (never a thread of the event loop's default
executor), over stdin and stdout, one JSON object per line. A request is a batch: one
direction of one mapping's traffic, decoded (at most PIECE characters; more goes in several
requests), and its regex rules (a key, the pattern, the directions); the process keeps each
rule's line (contentrules.LineMatcher) between requests and answers one line per rule, in
order: what it found and, for a rule it switched off, why.

Each search gets LIMIT_S of processor time. On POSIX a CPU timer (ITIMER_VIRTUAL) stops a
search when the time is up (re looks for signals while it searches); elsewhere the time is
measured when the search ends. A rule over the limit is switched off. A rule that gives no
answer within KILL_S (the timer did not stop it) ends the process: that rule is the one
switched off, and the process is started afresh for the rules after it in the batch (the
lines kept there start afresh too, as after a gap in the traffic).

An idle process is stopped by closing its stdin (it exits by itself) and killed only when
it is still there after STOP_S; a stuck one is killed at once; either is waited for and its
pipes closed (as ser2netweb/workerproc.py of #207 does; it replaces this code at the 3.6.0
integration)."""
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
from typing import Any, Callable, Iterator, NamedTuple, Optional

from .contentrules import FROM_DEVICE, LIMIT_S, LINE_MAX, SIDES, Hit, LineMatcher, regex_spans

WORKER_ARG = "--content-regex-worker"
_WORKER = "ser2netweb.contentworker:worker_main"
KILL_S = 1.0          # a rule without an answer this long ends the process
START_S = 15.0        # the process says it is ready within this long, or it is no use
RETRY_S = 60.0        # ... and is not started again before this long
STOP_S = 2.0          # an idle process, its stdin closed, gets this long to end by itself
PIECE = 64 * 1024     # characters of text per request
IDLE_S = 600.0        # a rule's line not used this long is forgotten by the process

_BOOT = ("import sys, json\n"
         "sys.path[:] = json.loads(sys.argv[1])\n"
         "mod, _, fn = sys.argv[2].partition(':')\n"
         "import importlib\n"
         "raise SystemExit(getattr(importlib.import_module(mod), fn)())\n")


class Rule(NamedTuple):
    """A regex rule as the process gets it."""
    key: str                 # names the rule's line in the process
    pattern: str
    direction: str           # contentrules.DIRECTIONS


class Result(NamedTuple):
    key: str
    hit: Optional[Hit]
    off: str                 # why the rule was switched off ("" while it runs)


def worker_command(target: str = _WORKER) -> list[str]:
    """The command line of the process."""
    if getattr(sys, "frozen", False):
        return [sys.executable, WORKER_ARG]
    path = [os.path.abspath(p) for p in sys.path]      # (it runs in another folder)
    return [sys.executable, "-I", "-B", "-c", _BOOT, json.dumps(path), target]


# what starting a program needs; nothing else of the server's (tokens, paths)
_ENV_KEEP = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG",
             "LC_ALL", "LC_CTYPE", "HOME", "USERPROFILE")
# a frozen (PyInstaller) build's bootloader variables (_PYI_*, and _MEIPASS2 of older
# releases): with them the child runs from the bundle the parent unpacked; without them a
# one-file build unpacks the whole bundle again at every start and leaves it behind when
# the child is killed (PYINSTALLER_RESET_ENVIRONMENT, which asks for exactly that, is never
# passed on). The same rules as workerproc.child_env (#207), which replaces this at the
# 3.6.0 integration.
_FROZEN_PREFIXES = ("_PYI_",)
_FROZEN_NAMES = ("_MEIPASS2",)


def child_env(environ: Any = None) -> dict[str, str]:
    """The process's environment: _ENV_KEEP of `environ` (os.environ), and in a frozen build
    (sys.frozen) its bootloader variables too."""
    environ = os.environ if environ is None else environ
    env = {k: v for k, v in environ.items() if k in _ENV_KEEP}
    if getattr(sys, "frozen", False):
        env.update({k: v for k, v in environ.items()
                    if k.startswith(_FROZEN_PREFIXES) or k in _FROZEN_NAMES})
    return env


def slow_reason(took: float) -> str:
    return (f"one search took {took:.2f} s of processor time, more than the "
            f"{LIMIT_S * 1000:g} ms a search may take")


class RegexWorker:
    """The server's side (see the module docstring). Used by one thread; run() blocks for
    as long as the batch takes (with a stuck rule: KILL_S more, and a restart)."""

    def __init__(self, log: Callable[[str], None], target: str = _WORKER) -> None:
        self.log = log
        self.target = target
        self.interrupt = True      # the CPU timer where there is one (tests: off)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lines: queue.Queue[Optional[str]] = queue.Queue()
        self._failed_at = -1e18    # time.monotonic() of a start that failed
        self.starts = 0
        self.ended: Optional[int] = None   # the exit status of the last process ended

    # ------------------------------------------------------------------ the process
    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _start(self) -> bool:
        if time.monotonic() - self._failed_at < RETRY_S:
            return False
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        try:
            proc = subprocess.Popen(worker_command(self.target), stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env=child_env(), cwd=tempfile.gettempdir(),
                                    creationflags=flags, text=True, encoding="ascii",
                                    bufsize=1)
        except OSError as e:
            self._fail(f"could not be started: {e}")
            return False
        lines: queue.Queue[Optional[str]] = queue.Queue()
        threading.Thread(target=_read, args=(proc, lines), name="content-regex-read",
                         daemon=True).start()
        self._proc, self._lines = proc, lines
        if self._next(START_S) != '{"ready": true}':
            self._kill()
            self._fail(f"did not start (it said nothing within {START_S:g} s)")
            return False
        self.starts += 1
        return True

    def _fail(self, why: str) -> None:
        self._failed_at = time.monotonic()
        self.log(f"content rules: the process for regular expressions {why}; regular "
                 f"expression rules don't match until it can be started (tried again in "
                 f"{RETRY_S:g} s)")

    def _next(self, timeout: float) -> Optional[str]:
        """The process's next line; None when it said nothing that long or ended."""
        try:
            line = self._lines.get(timeout=timeout)
        except queue.Empty:
            return None
        return None if line is None else line.strip()

    def _end(self, graceful: bool) -> None:
        """End the process (as workerproc.stop / kill, #207): `graceful` (it is idle) by
        closing its stdin, which ends its loop, killed only when it is still there after
        STOP_S; else (a stuck search) killed at once. Then waited for, its pipes closed."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        if graceful and proc.poll() is None:
            with contextlib.suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=STOP_S)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(Exception):
            proc.wait(timeout=5)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            with contextlib.suppress(Exception):
                if stream is not None:
                    stream.close()
        self.ended = proc.returncode

    def _kill(self) -> None:
        """End a process that is stuck or gone, at once."""
        self._end(graceful=False)

    def stop(self) -> None:
        """End the process when nothing is asked of it (it is started again when a batch
        needs it): its stdin is closed and it exits by itself."""
        self._end(graceful=True)

    # ------------------------------------------------------------------ a batch
    def run(self, direction: int, text: str, rules: list[Rule],
            reset: bool = False) -> list[Result]:
        """Each rule's result for `text` (one direction's traffic), in the order of `rules`:
        what it found (merged over the pieces of a long text), or why it was switched off.
        A rule the process could not run (it can't be started) finds nothing. `reset`: the
        traffic does not follow on from what the rules saw before (a gap)."""
        found: dict[str, Optional[Hit]] = {r.key: None for r in rules}
        off: dict[str, str] = {}
        for at in range(0, max(len(text), 1), PIECE):
            todo = [r for r in rules if r.key not in off]
            if not todo:
                break
            for res in self._piece(direction, text[at:at + PIECE], todo, reset):
                if res.off:
                    off[res.key] = res.off
                if res.hit is not None:
                    was = found[res.key]
                    found[res.key] = res.hit if was is None else Hit(
                        was.excerpt, was.matches + res.hit.matches)
            reset = False
        return [Result(r.key, found[r.key], off.get(r.key, "")) for r in rules]

    def _piece(self, direction: int, text: str, rules: list[Rule], reset: bool) -> list[Result]:
        out: list[Result] = []
        todo = list(rules)
        while todo:
            if not self.running:
                if self._proc is not None:
                    self._kill()
                if not self._start():
                    return out
                reset = True        # (a new process keeps no lines)
            request = json.dumps({"d": direction, "text": text, "reset": reset,
                                  "interrupt": self.interrupt,
                                  "rules": [list(r) for r in todo]})
            stdin = self._proc.stdin if self._proc is not None else None
            try:
                if stdin is None:
                    raise OSError("no process")
                stdin.write(request + "\n")
                stdin.flush()
            except (OSError, ValueError):
                self._kill()
                continue
            stuck = None
            for i, rule in enumerate(todo):
                line = self._next(KILL_S)
                answer = _answer(line)
                if answer is None or answer.key != rule.key:
                    stuck = i
                    break
                out.append(answer)
            if stuck is None:
                self._next(KILL_S)   # {"end": true}
                return out
            rule = todo[stuck]
            ended = not self.running
            self._kill()
            why = ("the process running its search stopped" if ended else
                   f"one search gave no answer within {KILL_S:g} s and was stopped")
            out.append(Result(rule.key, None, why))
            todo = todo[stuck + 1:]
            reset = True
        return out


# ---------------------------------------------------------------------- the edit's probe
# texts a costly expression takes long on: runs of one character class, two that alternate,
# words, without what would end a match; short ones for what grows exponentially with the
# line, a whole window (LINE_MAX) for what grows with a power of it
PROBES = tuple(s for n in (48, LINE_MAX) for s in (
    "a" * n + "!", "0" * n + "!", " " * n + "!", "ab" * (n // 2) + "!", "a1" * (n // 2) + "!",
    "word " * (n // 5) + "!", "a=" * (n // 2) + "\t", "x," * (n // 2) + "y"))
_PROBED_MAX = 512


class Prober:
    """An edit's test of its regular expressions (ops.check_content_rules): each new pattern
    is run over PROBES in a worker process of its own (started for the test and ended
    after it) under the same LIMIT_S; one that takes longer is refused, since it would be
    switched off at once. On one thread of its own (never the event loop's default
    executor); the answers are kept per pattern. A worker that can't be started refuses
    nothing (the running rule is still under the limit)."""

    def __init__(self, target: str = _WORKER) -> None:
        self.target = target
        self._lock = threading.Lock()
        self._known: dict[str, str] = {}        # pattern -> why it is too slow ("": it isn't)
        self._pool: Optional[Any] = None

    def slow(self, patterns: list[str]) -> dict[str, str]:
        """The patterns of `patterns` that took longer than LIMIT_S on a probe, with the
        worker's reason (blocking: probe() runs it off the event loop)."""
        with self._lock:
            todo = list(dict.fromkeys(p for p in patterns if p not in self._known))
            if todo:
                worker = RegexWorker(lambda msg: None, self.target)
                try:
                    results = worker.run(FROM_DEVICE, "\n".join(PROBES) + "\n",
                                         [Rule(f"p{i}", p, "from_device")
                                          for i, p in enumerate(todo)])
                finally:
                    worker.stop()
                if worker.starts:
                    for pattern, res in zip(todo, results, strict=True):
                        self._known[pattern] = res.off
                    while len(self._known) > _PROBED_MAX:
                        del self._known[next(iter(self._known))]
            return {p: self._known[p] for p in patterns if self._known.get(p)}

    async def probe(self, patterns: list[str]) -> dict[str, str]:
        if not patterns:
            return {}
        if self._pool is None:
            from concurrent.futures import ThreadPoolExecutor
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="content-probe")
        return await asyncio.get_running_loop().run_in_executor(self._pool, self.slow,
                                                                list(patterns))


PROBE = Prober()


def _read(proc: subprocess.Popen[str], lines: queue.Queue[Optional[str]]) -> None:
    out = proc.stdout
    try:
        for line in out if out is not None else ():
            lines.put(line)
    except (OSError, ValueError):
        pass
    lines.put(None)


def _answer(line: Optional[str]) -> Optional[Result]:
    if not line:
        return None
    try:
        d = json.loads(line)
        hit = d.get("hit")
        return Result(str(d["k"]), Hit(str(hit[0]), int(hit[1])) if hit else None,
                      str(d.get("off") or ""))
    except (ValueError, KeyError, TypeError, IndexError):
        return None


# ---------------------------------------------------------------------- the process
class _Slow(Exception):
    pass


def _alarm(_signum: int, _frame: Any) -> None:
    raise _Slow()


@contextlib.contextmanager
def _limit(interrupt: bool) -> Iterator[None]:
    """One search's time limit: LIMIT_S of processor time (see the module docstring)."""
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


class _State:
    def __init__(self, pattern: str, direction: str) -> None:
        import re
        self.pattern, self.direction = pattern, direction
        self.off = ""
        try:
            self.matcher: Optional[LineMatcher] = LineMatcher(
                regex_spans(re.compile(pattern)), SIDES.get(direction, SIDES["from_device"]))
        except Exception as e:    # (an edit refuses such a pattern)
            self.matcher, self.off = None, f"not a valid regular expression: {e}"
        self.used = time.monotonic()


def worker_main() -> int:
    """The process (WORKER_ARG of a frozen build runs this): requests from stdin, answers to
    stdout, until stdin ends."""
    if hasattr(signal, "SIGVTALRM"):
        signal.signal(signal.SIGVTALRM, _alarm)
    inp, out = sys.stdin, sys.stdout
    states: dict[str, _State] = {}
    out.write('{"ready": true}\n')
    out.flush()
    for line in inp:
        try:
            req = json.loads(line)
            direction, text = int(req["d"]), str(req["text"])
            rules = [(str(k), str(p), str(d)) for k, p, d in req["rules"]]
        except (ValueError, KeyError, TypeError):
            return 2
        interrupt = bool(req.get("interrupt", True))

        def guard(interrupt: bool = interrupt) -> contextlib.AbstractContextManager[None]:
            return _limit(interrupt)
        now = time.monotonic()
        for key, pattern, wanted in rules:
            st = states.get(key)
            if st is None or st.pattern != pattern or st.direction != wanted:
                st = states[key] = _State(pattern, wanted)
            elif req.get("reset") and st.matcher is not None:
                st.matcher.reset()
            st.used = now
            hit = None
            if not st.off and st.matcher is not None:
                begun = time.process_time()
                try:
                    hit = st.matcher.feed(direction, text, guard)
                except _Slow:
                    st.off = slow_reason(max(time.process_time() - begun, LIMIT_S))
                    hit = None
            out.write(json.dumps({"k": key, "hit": list(hit) if hit else None,
                                  "off": st.off}) + "\n")
            out.flush()
        out.write('{"end": true}\n')
        out.flush()
        for key in [k for k, st in states.items() if now - st.used > IDLE_S]:
            del states[key]
    return 0
