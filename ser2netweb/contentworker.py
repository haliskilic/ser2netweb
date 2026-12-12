"""The process that runs the content rules' regular expressions (contentwatch.py runs the
rules; contentrules.py says what they match).

Python's re has no timeout, and it holds the GIL while it searches: in the server process a
regular expression that takes very long would stop every other rule, and the rest of the
server with them. Here it can only hold up this process, which is ended and started afresh.

The server (RegexWorker, in contentwatch's thread) starts the process when a mapping has a
regular expression rule (the same Python, isolated: -I, a bare environment; a frozen build
runs itself with WORKER_ARG, which cli.main hands to worker_main() before anything else)
and talks to it over stdin and stdout, one JSON object per line. A request is a batch: one
direction of one mapping's traffic, decoded (at most PIECE characters; more goes in several
requests), and its regex rules (a key, the pattern, the directions); the process keeps each
rule's line (contentrules.LineMatcher) between requests and answers one line per rule, in
order: what it found and, for a rule it switched off, why.

Each search gets LIMIT_S of processor time. On POSIX a CPU timer (ITIMER_VIRTUAL) stops a
search when the time is up (re looks for signals while it searches); elsewhere the time is
measured when the search ends. A rule over the limit is switched off. A rule that gives no
answer within KILL_S (the timer did not stop it) ends the process: that rule is the one
switched off, and the process is started afresh for the rules after it in the batch (the
lines kept there start afresh too, as after a gap in the traffic)."""
from __future__ import annotations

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

from .contentrules import LIMIT_S, SIDES, Hit, LineMatcher, regex_spans

WORKER_ARG = "--content-regex-worker"
_WORKER = "ser2netweb.contentworker:worker_main"
KILL_S = 1.0          # a rule without an answer this long ends the process
START_S = 15.0        # the process says it is ready within this long, or it is no use
RETRY_S = 60.0        # ... and is not started again before this long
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


def _child_env() -> dict[str, str]:
    """A bare environment: nothing of the server's (tokens, paths) but what starting a
    program needs."""
    keep = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG",
            "LC_ALL", "LC_CTYPE", "HOME", "USERPROFILE")
    return {k: v for k, v in os.environ.items() if k in keep}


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
                                    env=_child_env(), cwd=tempfile.gettempdir(),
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

    def _kill(self) -> None:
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

    def stop(self) -> None:
        """End the process (it is started again when a batch needs it)."""
        self._kill()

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
