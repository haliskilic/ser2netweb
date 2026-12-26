"""The process that runs the content rules' regular expressions (contentwatch.py runs the
rules; contentrules.py says what they match and cuts the traffic into segments).

Python's re has no timeout, and it holds the GIL while it searches: in the server process a
regular expression that takes very long would stop every other rule, and the rest of the
server with them. Here it can only hold up this process, which is ended and started afresh.

The server (RegexWorker) starts the process when a mapping has a regular expression rule,
as the server's other helpers (ser2netweb/workerproc.py): the same Python, isolated (-I, a
bare environment); a frozen build runs itself with WORKER_ARG, which cli.main hands to
worker_main() before anything else, and keeps its PyInstaller variables, so the child runs
from the bundle the parent unpacked; on Windows it is in the job object that ends it with
the server. It ignores SIGINT and SIGTERM (the server stops it after its jobs). Only one
thread of the server talks to it (contentwatch's regex thread, or the edit's probe on a
pool of its own; never a thread of the event loop's default executor), over stdin and
stdout, one JSON object per line. The process keeps nothing of a rule between requests
but its compiled expression: the lines are the server's (Lines), so a rule switched on
again, a gap or a restart of the process leaves nothing behind. It imports little (no
asyncio), so a start takes a few tens of milliseconds.

A request is a batch: segments of one direction of one mapping's traffic (at most PIECE
characters, cut at line ends; more goes in several requests) and its regex rules. For each
rule, in order, the process answers one line: how many matches, the first SAMPLES of them
(where, the excerpt), the longest search, why a search was stopped (a strike), how many
characters it did not search, and how far a line that may still go on is settled for the
rule (`touch`: the end of its last match counted in it, else the line's start). When more of
that line comes, a match beginning before that is the one counted already, perhaps grown,
and one beginning after it is new, also where an earlier look had seen its text (a
lookahead that needed what came since). One search
reads at most WINDOW characters: whole lines together up to WINDOW characters (one
finditer; searched again line by line when a match crossed a line end; line by line
throughout for an expression with a lookaround, \\A or \\Z), a longer line in windows of
WINDOW characters WINDOW_STEP apart, each search seeing up to CONTEXT characters of the
line around it (\\b, a lookbehind and a lookahead see the real characters; "\\0" stands
where the line goes on beyond them). A match is counted in the window its beginning
belongs to, also when it runs past it (ERROR.*): what follows it directly in the next
windows is the rest of it, no other match. Each search has LIMIT_S of processor time: on POSIX a
CPU timer (ITIMER_VIRTUAL) stops it when its time is up (re looks for signals while it
searches); elsewhere its time is measured when it ends. A slow search is skipped and the
rule's other lines are searched; after SLOW_PER_BATCH slow searches in a batch the rest of
the batch is not searched for the rule (counted, logged). A batch with a slow search is a
strike for the rule (contentwatch switches a rule off after STRIKES of them within
STRIKE_WINDOW_S). The process writes a progress line at least every PROGRESS_S while it
searches; when neither an answer nor progress comes for KILL_S (wall time), the process is
killed and the rule and those after it run again in a new process (waited for up to
START_S: the batch is late anyway). Stuck again on the same text, the rule gets a strike
only where there is no CPU timer and the process used most of that time as processor time
(_cpu_s; a machine that held the process up is not the rule's doing); otherwise, and for a
process that ended or went out of step, the rule's search of that text is skipped and
logged (RegexWorker.skipped), as when the process is not ready.

An idle process is stopped by closing its stdin (it exits by itself) and killed only when
it is still there after STOP_S; a stuck one is killed at once; either is waited for and its
pipes closed (workerproc.stop / workerproc.kill). A start does not hold up the caller
longer than START_WAIT_S: until the
process says it is ready, regular expression rules find nothing (skipped, logged; the
text and hex rules go on), and one that never gets ready is tried again after RETRY_S,
logged once per streak, as is one that ends before it is ready.

The process compiles an expression (the server's never does) with COMPILE_S of processor
time at most: one that takes longer is a slow search each time it is asked for, so its rule
is switched off, and an edit refuses it.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import signal
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Iterator, NamedTuple, Optional

from . import contentrules
from .contentrules import LIMIT_S, SAMPLES, WINDOW, WINDOW_STEP, Segment

if TYPE_CHECKING:   # (the server's side imports it when it starts a process: not the process)
    import subprocess

WORKER_ARG = "--content-regex-worker"
_WORKER = "ser2netweb.contentworker:worker_main"
KILL_S = 5.0          # no answer nor progress this long (wall time) ends the process
START_S = 15.0        # the process says it is ready within this long, or it is no use
START_WAIT_S = 2.0    # ... and a batch waits for that at most this long
RETRY_S = 60.0        # one that could not be started is not tried again before this long
STOP_S = 2.0          # an idle process, its stdin closed, gets this long to end by itself
PIECE = 16 * 1024     # characters of text per request (cut at line ends)
PROGRESS_S = 0.1      # the process says it is still searching at least this often
CONTEXT = 64          # characters of the line around a window a search sees
WHOLE_MAX = 4 * contentrules.LINE_MAX   # a line this long: a match's end looked for in it
SLOW_PER_BATCH = 3    # slow searches of a rule in a batch before the rest is not searched
BUSY_PART = 0.5       # a stuck process that used this much of the time as processor time
COMPILE_S = 2.0       # processor time compiling an expression may take
REFUSE_S = 10 * LIMIT_S   # the edit's probe refuses a pattern one of whose searches is slower
WARM_S = 0.05         # the probe's process works this long first (the clock speeds up)
_LOOKAROUND = re.compile(r"\(\?<?[=!]|\\[AZz]")

class Rule(NamedTuple):
    """A regex rule as the process gets it; `touch`: up to where (as Segment.base) the line
    that may still go on is settled for it: the end of the last match counted in it, else
    the line's start (-1: it looked at none yet)."""
    key: str
    pattern: str
    touch: int = -1


class Result(NamedTuple):
    """A rule's answer for a batch: matches (count, samples: (time ns, excerpt)), its
    longest single search in seconds, why a search of it was stopped ("": none), the
    characters it did not search (after SLOW_PER_BATCH slow searches, or skipped), its new
    `touch` (see Rule), and where (as Lines.base) the line of its first slow search began
    (one line gives one strike, however often it is searched again)."""
    key: str
    found: contentrules.Found
    slowest: float
    strike: str
    unsearched: int = 0
    touch: int = -1
    slow_line: int = -1


def worker_command(target: str = _WORKER) -> list[str]:
    """The command line of the process (workerproc.command)."""
    from . import workerproc   # (here: the process itself needs none of it)
    return workerproc.command(WORKER_ARG, target)


def slow_reason(took: float, limit: float = LIMIT_S) -> str:
    return (f"one search of a line took {took:.2f} s of processor time, more than the "
            f"{limit * 1000:g} ms a search may take")


def compile_reason(limit: float = COMPILE_S) -> str:
    return f"compiling it took more than {limit:g} s of processor time"


def stuck_reason(kill_s: float = KILL_S) -> str:
    return (f"one search of a line gave no answer within {kill_s:g} s, twice, while it kept "
            "the processor busy, and was stopped")


NOT_READY = "the process for regular expressions was not ready"
HELD_UP = ("the process for regular expressions gave no answer twice, without being busy "
           "(the machine held it up)")
ENDED = "the process for regular expressions ended twice while it searched"
OUT_OF_STEP = "the process for regular expressions answered out of step twice"


def _cpu_s(proc: Any) -> Optional[float]:
    """The processor time process `proc` used so far, or None where that can't be told."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            times = [ctypes.c_ulonglong() for _ in range(4)]
            if not ctypes.windll.kernel32.GetProcessTimes(
                    wintypes.HANDLE(int(proc._handle)),
                    *[ctypes.byref(t) for t in times]):
                return None
            return (times[2].value + times[3].value) / 1e7    # kernel + user, 100 ns units
        with open(f"/proc/{proc.pid}/stat", "rb") as fh:
            fields = fh.read().rsplit(b")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    except Exception:
        return None


class RegexWorker:
    """The server's side (see the module docstring). Used by one thread (abort() from any);
    run() blocks for as long as the batch takes."""

    def __init__(self, log: Callable[[str], None], target: str = _WORKER) -> None:
        self.log = log
        self.target = target
        self.interrupt = True      # the CPU timer where there is one (tests: off)
        self.start_wait = START_WAIT_S   # how long a batch waits for a start (the probe: more)
        self.kill_s = KILL_S       # (tests: less)
        self.aborted = False       # abort(): nothing is started or asked any more
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lines: queue.Queue[Optional[str]] = queue.Queue()
        self._ready = threading.Event()     # it said it is ready
        self._woken = threading.Event()     # ... or its output ended before that
        self._started_at = 0.0
        self._failed_at = -1e18    # time.monotonic() of a start that failed
        self._failing = False      # (logged once per streak)
        self._busy: Optional[bool] = None   # the last stuck process used its time (None: ?)
        self.starts = 0
        self.ended: Optional[int] = None   # the exit status of the last process ended
        # rules not searched (not their doing), of the last run: key -> why
        self.skipped: dict[str, str] = {}
        self._bad: dict[str, str] = {}     # ... those that don't compile: key -> why

    # ------------------------------------------------------------------ the process
    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _usable(self, wait: Optional[float] = None) -> bool:
        """A process that is ready (started when there is none, waiting at most `wait`
        (start_wait) for it to say so); False while it is not (yet)."""
        wait = self.start_wait if wait is None else wait
        if self.aborted:
            return False
        if self._proc is not None and self._proc.poll() is not None:
            if not self._ready.is_set():
                self._died_at_start()
                return False
            self._end(graceful=False)
        if self._proc is not None and not self._ready.is_set():
            wait = 0.0     # (only the call that started it waits: the others go on)
        if self._proc is None:
            if time.monotonic() - self._failed_at < RETRY_S:
                return False
            from . import workerproc
            try:
                proc = workerproc.popen(worker_command(self.target), text=True,
                                        encoding="ascii", bufsize=1)
            except OSError as e:
                self._fail(f"could not be started: {e}")
                return False
            lines: queue.Queue[Optional[str]] = queue.Queue()
            ready, woken = threading.Event(), threading.Event()
            threading.Thread(target=_read, args=(proc, lines, ready, woken),
                             name="content-regex-read", daemon=True).start()
            self._proc, self._lines, self._ready, self._woken = proc, lines, ready, woken
            self._started_at = time.monotonic()
            self.starts += 1
        if self._woken.wait(wait):
            if not self._ready.is_set():
                self._died_at_start()
                return False
            if self._failing:
                self._failing = False
                self.log("content rules: the process for regular expressions runs again")
            return True
        if time.monotonic() - self._started_at >= START_S:
            self._end(graceful=False)
            self._fail(f"did not start (it said nothing within {START_S:g} s)")
        return False

    def _died_at_start(self) -> None:
        """The process ended before it said it was ready: as one that can't be started."""
        proc = self._proc
        if proc is not None:
            with contextlib.suppress(Exception):   # (its output ended: it is about to)
                proc.wait(timeout=1.0)
        self._end(graceful=False)
        if not self.aborted:
            self._fail(f"ended at its start (exit status {self.ended})")

    def _fail(self, why: str) -> None:
        self._failed_at = time.monotonic()
        if not self._failing:
            self._failing = True
            self.log(f"content rules: the process for regular expressions {why}; regular "
                     f"expression rules find nothing until it can be started (tried again "
                     f"every {RETRY_S:g} s)")

    def _next(self, timeout: float) -> Optional[str]:
        """The process's next line; None when it said nothing that long or ended."""
        try:
            line = self._lines.get(timeout=max(0.0, timeout))
        except queue.Empty:
            return None
        return None if line is None else line.strip()

    def _end(self, graceful: bool) -> None:
        """End the process: `graceful` (it is idle) by closing its stdin, which ends its
        loop, killed only when it is still there after STOP_S (workerproc.stop); else (a
        stuck search) killed at once (workerproc.kill). Either way waited for, its pipes
        closed."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        from . import workerproc
        if graceful:
            workerproc.stop(proc, STOP_S)
        else:
            workerproc.kill(proc)
        self.ended = proc.returncode

    @property
    def timer(self) -> bool:
        """A search's time is limited by a CPU timer (POSIX), not only measured after it."""
        return self.interrupt and hasattr(signal, "setitimer")

    def stop(self) -> None:
        """End the process when nothing is asked of it (it is started again when a batch
        needs it): its stdin is closed and it exits by itself."""
        self._end(graceful=True)

    def abort(self) -> None:
        """Kill the process now, from any thread (a stop of the server): a batch waiting for
        it ends at once, and nothing is started any more (until resume())."""
        self.aborted = True
        proc = self._proc
        if proc is not None:
            with contextlib.suppress(OSError):
                proc.kill()

    def resume(self) -> None:
        """After abort(): processes may be started again."""
        self.aborted = False

    # ------------------------------------------------------------------ a batch
    def run(self, segs: list[Segment], rules: list[Rule], slow: bool = False,
            limit: float = LIMIT_S, warm: float = 0.0,
            per_batch: int = SLOW_PER_BATCH, stop: float = 0.0) -> list[Result]:
        """Each rule's result for the segments, in the order of `rules`; a rule the process
        could not run finds nothing (skipped says why). `slow`: search line by line
        throughout (the probe: each search measured); `limit`: a search's processor time;
        `warm`: the process works this long before it searches; `per_batch`: slow searches
        of a rule before the rest of the batch is not searched for it; `stop` (the probe):
        a rule's search that took longer than that is its last."""
        self.skipped, self._bad = {}, {}
        keys = [r.key for r in rules]
        counts = dict.fromkeys(keys, 0)
        samples: dict[str, list[tuple[int, str]]] = {k: [] for k in keys}
        monos: dict[str, list[int]] = {k: [] for k in keys}
        slow_line = dict.fromkeys(keys, -1)
        slowest = dict.fromkeys(keys, 0.0)
        strikes = dict.fromkeys(keys, "")
        slows = dict.fromkeys(keys, 0)
        unsearched = dict.fromkeys(keys, 0)
        touch = {r.key: r.touch for r in rules}
        for request in contentrules.split(segs, PIECE):
            size = sum(len(p.text) for p in request)
            todo = []
            for r in rules:
                if slows[r.key] >= per_batch or self.aborted:
                    unsearched[r.key] += size
                else:
                    todo.append(Rule(r.key, r.pattern, touch[r.key]))
            answers = self._request(request, todo, slow, limit, warm,
                                    {k: per_batch - slows[k] for k in keys}, stop)
            warm = 0.0
            for r in todo:
                answer = answers.get(r.key)
                if answer is None:
                    unsearched[r.key] += size
                    self.skipped.setdefault(r.key, NOT_READY)
                    continue
                count, found, took, strike, nslow, left, end, line = answer
                counts[r.key] += count
                for si, start, _end, excerpt in found:
                    if len(samples[r.key]) < SAMPLES and 0 <= si < len(request):
                        samples[r.key].append((request[si].time_at(start), excerpt))
                        monos[r.key].append(request[si].mono_at(start))
                if strike and slow_line[r.key] < 0:
                    slow_line[r.key] = line
                slowest[r.key] = max(slowest[r.key], took)
                strikes[r.key] = strikes[r.key] or strike
                slows[r.key] += nslow
                unsearched[r.key] += left
                if end >= 0:
                    touch[r.key] = end
                if why := self._bad.get(r.key):
                    unsearched[r.key] += size
                    self.skipped.setdefault(r.key, f"not a valid regular expression: {why}")
        return [Result(k, contentrules.Found(counts[k], samples[k], tuple(monos[k])),
                       slowest[k], strikes[k], unsearched[k], touch[k], slow_line[k])
                for k in keys]

    def _request(self, request: list[Segment], rules: list[Rule], slow: bool, limit: float,
                 warm: float, left: dict[str, int], stop: float = 0.0) -> dict[str, tuple]:
        """One request's answers per rule key. A rule whose answer does not come in time
        while the process runs (no progress either) is tried once more in a new process
        with the rules after it; stuck again, it gets a strike where no CPU timer can stop
        a search and the process kept the processor busy, and is skipped otherwise (as when
        the process ended or went out of step)."""
        out: dict[str, tuple] = {}
        todo, retried, attempts, wait = list(rules), "", 0, None
        while todo and not self.aborted:
            attempts += 1
            if attempts > len(rules) + 2 or not self._usable(wait):
                return out
            wait = None
            stdin = self._proc.stdin if self._proc is not None else None
            try:
                if stdin is None:
                    raise OSError("no process")
                stdin.write(json.dumps({
                    "segs": [[p.text, p.cut0, p.cut1, p.skip, p.defer, p.base, p.start0]
                             for p in request],
                    "rules": [[r.key, r.pattern, r.touch, max(1, left.get(r.key, 1))]
                              for r in todo],
                    "n": SAMPLES, "i": self.interrupt, "slow": slow, "l": limit,
                    "w": warm, "stop": stop}) + "\n")
                stdin.flush()
            except (OSError, ValueError):
                self._end(graceful=False)
                continue
            stuck, why = None, ""
            for i, rule in enumerate(todo):
                answer = self._answer(rule.key)
                if isinstance(answer, str):
                    stuck, why = i, answer
                    break
                out[rule.key] = answer
            if stuck is None:
                if not self._end_marker():
                    self._end(graceful=False)   # (out of step: it is not trusted further)
                return out
            rule = todo[stuck]
            alive = self.running
            self._end(graceful=False)
            if self.aborted:
                return out
            wait = START_S          # (the batch is late anyway: wait for the new process)
            if retried != rule.key:   # (once more, in a new process, before any verdict)
                retried, todo = rule.key, todo[stuck:]
                continue
            if why == "timeout" and alive and not self.timer and self._busy is not False:
                out[rule.key] = (0, [], self.kill_s, stuck_reason(self.kill_s), 1, 0, -1, -1)
            else:
                out[rule.key] = (0, [], 0.0, "", 0, 0, -1, -1)
                self.skipped[rule.key] = (OUT_OF_STEP if why == "broken" else
                                          HELD_UP if alive else ENDED)
            todo = todo[stuck + 1:]
        return out

    def _answer(self, key: str) -> Any:
        """The rule's answer (count, samples, slowest, strike, slow searches, characters not
        searched, touch); progress lines move the deadline on. "timeout" when it did not come
        in time (or the process ended; _busy then says whether it kept the processor busy),
        "broken" when something else came."""
        proc = self._proc
        begun = time.monotonic()
        cpu = _cpu_s(proc)
        deadline = begun + self.kill_s
        while True:
            line = self._next(deadline - time.monotonic())
            if line is None:
                now, used = time.monotonic(), _cpu_s(proc)
                self._busy = (None if cpu is None or used is None else
                              used - cpu >= BUSY_PART * max(0.001, now - begun))
                return "timeout"
            try:
                d = json.loads(line)
            except ValueError:
                return "broken"
            if not isinstance(d, dict):
                return "broken"
            if d.get("p"):
                begun = time.monotonic()
                cpu = _cpu_s(proc)
                deadline = begun + self.kill_s
                continue
            if d.get("k") != key:
                return "broken"
            if d.get("bad"):
                self._bad[key] = str(d["bad"])[:200]
            try:
                return (int(d["n"]), [(int(a), int(b), int(c), str(e)) for a, b, c, e in d["s"]],
                        float(d.get("t", 0.0)), str(d.get("x") or ""), int(d.get("c", 0)),
                        int(d.get("u", 0)), int(d.get("e", -1)), int(d.get("sl", -1)))
            except (KeyError, TypeError, ValueError):
                return "broken"

    def _end_marker(self) -> bool:
        deadline = time.monotonic() + self.kill_s
        while True:
            line = self._next(deadline - time.monotonic())
            if line is None:
                return False
            if line == '{"end": true}':
                return True
            if '"p"' not in line:
                return False


def _read(proc: subprocess.Popen[str], lines: queue.Queue[Optional[str]],
          ready: threading.Event, woken: threading.Event) -> None:
    out = proc.stdout
    try:
        for line in out if out is not None else ():
            if not ready.is_set():
                if line.strip() == '{"ready": true}':
                    ready.set()
                    woken.set()
                continue
            lines.put(line)
    except (OSError, ValueError):
        pass
    lines.put(None)
    woken.set()


# ---------------------------------------------------------------------- the edit's probe
PROBE_S = 5.0         # an edit's probe of its new patterns takes at most this long (wall time)


def _probe_lines() -> list[str]:
    """Texts a costly expression takes long on, each a whole WINDOW (the most one search
    reads) as the traffic gives one: runs of one character class, two that alternate,
    words, a hex dump, base64, key=value pairs, without what would end a match; and short
    ones (first) for what grows exponentially with the line."""
    n = WINDOW
    shapes = ["a", "0", " ", "ab", "a1", "word ", "a=", "x,", "0A ", "Zm9v", "key=value ",
              "AB12", "-", "a b"]
    out = []
    for size in (48, n):
        for shape in shapes:
            out.append((shape * (size // len(shape) + 1))[:size - 1] + "!")
    return out


_CLASS_CHARS = {"d": "0", "w": "a", "s": " ", "D": "a", "W": "!", "S": "a"}


def _pattern_lines(pattern: str) -> list[str]:
    """Texts made of the pattern's own characters, for what the fixed texts don't hold: a
    run of each character it names (a literal, a class's bound, \\d as 0 ...), without
    what would end a match ((b+)+$: "bbb...b!"); at most six characters."""
    chars: list[str] = []
    i = 0
    while i < len(pattern) and len(chars) < 6:
        ch = pattern[i]
        if ch == "\\" and i + 1 < len(pattern):
            nxt = pattern[i + 1]
            ch = _CLASS_CHARS.get(nxt, "" if nxt.isalnum() else nxt)
            i += 1
        elif ch in "()[]{}|*+?^$.\\":
            ch = ""
        i += 1
        if ch and ch not in chars and ch not in "\r\n":
            chars.append(ch)
    out = []
    for size in (48, WINDOW):
        for ch in chars:
            end = "~" if ch == "!" else "!"
            out.append(ch * (size - 1) + end)
    return out


class ProbeUnavailable(Exception):
    """The edit's test could not run: no process for it could be started, or it never said it
    was ready. The edit is refused (ops.check_content_rules): its new patterns are not taken
    untested."""


class Prober:
    """An edit's test of its new regular expressions (ops.check_content_rules), in a worker
    process of its own (started for the test and ended after it; it first works WARM_S, so a
    clock that speeds up under load has), one text a request. First each pattern is searched
    over texts made of its own characters, then over _probe_lines(), each search with
    LIMIT_S: what stays under it is fast. A pattern whose search takes longer is then
    searched over that text with up to REFUSE_S, twice when it takes that long: refused
    when it does both times, or when its test could not be finished (the process was held
    up twice), else only warned about (over the limit). The test of one edit takes at most
    PROBE_S (wall time): a pattern not tested by then is reported (the edit refuses it). The
    longest search of each is kept (contentrules.PROBED) for the edit's warning
    (config.content_rule_warnings), only for a pattern tested to the end and not refused: a
    slow verdict is measured anew each time. On one thread of its own (never the event
    loop's default executor). A worker that can't be started refuses (ProbeUnavailable) and
    keeps nothing."""

    def __init__(self, target: str = _WORKER) -> None:
        self.target = target
        self.kill_s: Optional[float] = None   # (tests: less)
        self._lock = threading.Lock()
        self._pool: Optional[Any] = None

    @staticmethod
    def _one(worker: RegexWorker, pattern: str, text: str, limit: float,
             warm: float) -> Optional[tuple[float, str, bool]]:
        """(longest search, why it is slow, whether that came from a stall) of `pattern` over
        `text`, each search with `limit`; None when the worker could not run it."""
        line = text + "\n"
        res = worker.run([Segment(line, False, False, 0, ((len(line), 0),))],
                         [Rule("p", pattern)], slow=True, limit=limit, warm=warm,
                         per_batch=1)[0]
        why = worker.skipped.get("p")
        if not worker.starts or why == NOT_READY:
            return None
        if why:   # (held up twice: its search could not be stopped in time)
            return REFUSE_S, f"its test did not finish ({why})", True
        return res.slowest, res.strike, res.strike == stuck_reason(worker.kill_s)

    def slow(self, patterns: list[str],
             budget: Optional[float] = None) -> tuple[dict[str, str], list[str]]:
        """The patterns of `patterns` that are too slow (with the reason), and those it could
        not test within `budget` (PROBE_S; blocking: probe() runs it off the event loop).
        Raises ProbeUnavailable when its process could not be started."""
        known = contentrules.PROBED
        budget = PROBE_S if budget is None else budget
        end = time.monotonic() + budget
        with self._lock:
            todo = list(dict.fromkeys(p for p in patterns if p not in known))
            if not todo:
                return {}, []
            refused: dict[str, str] = {}
            untested: list[str] = []
            slowest = dict.fromkeys(todo, 0.0)
            texts = {p: _pattern_lines(p) + _probe_lines() for p in todo}
            slow_text: dict[str, str] = {}     # (a pattern over LIMIT_S: on which text)
            worker = RegexWorker(lambda msg: None, self.target)
            worker.start_wait = min(START_S, budget)
            worker.kill_s = self.kill_s or (5 * REFUSE_S if worker.timer else 2 * REFUSE_S)
            warm = WARM_S
            try:
                live, i = list(todo), 0
                while live:   # (the texts in turn, each pattern its next one)
                    for pattern in list(live):
                        if i >= len(texts[pattern]):
                            live.remove(pattern)
                            continue
                        if time.monotonic() >= end:
                            untested += live
                            live = []
                            break
                        verdict = self._one(worker, pattern, texts[pattern][i], LIMIT_S, warm)
                        warm = 0.0
                        if verdict is None:
                            raise ProbeUnavailable(NOT_READY)
                        took, why, stalled = verdict
                        slowest[pattern] = max(slowest[pattern], took)
                        if stalled:
                            refused[pattern] = why
                            live.remove(pattern)
                        elif why:
                            slow_text[pattern] = texts[pattern][i]
                            live.remove(pattern)
                    i += 1
                for pattern, text in slow_text.items():   # (how slow: refused or warned)
                    for _ in range(2):
                        if time.monotonic() >= end:
                            untested.append(pattern)
                            break
                        verdict = self._one(worker, pattern, text, REFUSE_S, 0.0)
                        if verdict is None:
                            raise ProbeUnavailable(NOT_READY)
                        took, why, _stalled = verdict
                        slowest[pattern] = max(slowest[pattern], took)
                        if not why:
                            break
                    else:
                        refused[pattern] = why
            finally:
                worker.stop()
            for pattern in todo:
                if pattern not in refused and pattern not in untested:
                    known.pop(pattern, None)
                    known[pattern] = slowest[pattern]
            while len(known) > contentrules.PROBED_MAX:
                del known[next(iter(known))]
            return ({p: refused[p] for p in patterns if p in refused},
                    list(dict.fromkeys(p for p in patterns if p in untested)))

    async def probe(self, patterns: list[str],
                    budget: Optional[float] = None) -> tuple[dict[str, str], list[str]]:
        if not patterns:
            return {}, []
        import asyncio   # (here, not at the top: the worker process never needs it)
        if self._pool is None:
            from concurrent.futures import ThreadPoolExecutor
            self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="content-probe")
        return await asyncio.get_running_loop().run_in_executor(self._pool, self.slow,
                                                                list(patterns), budget)


PROBE = Prober()


# ---------------------------------------------------------------------- the process
class _Slow(Exception):
    def __init__(self, took: float) -> None:
        super().__init__(took)
        self.took = took


class _GiveUp(Exception):
    """SLOW_PER_BATCH slow searches: the rest of the request is not searched for the rule."""


def _alarm(_signum: int, _frame: Any) -> None:
    raise _Slow(-1.0)


@contextlib.contextmanager
def _limit(interrupt: bool, budget: float) -> Iterator[list[float]]:
    """A search's time limit: `budget` seconds of processor time (see the module
    docstring); yields a list that gets the time it took."""
    timer = getattr(signal, "setitimer", None) if interrupt else None   # (POSIX)
    which = getattr(signal, "ITIMER_VIRTUAL", 0)
    took: list[float] = []
    begun = time.process_time()
    if timer is not None:
        timer(which, budget)
    try:
        yield took
    except _Slow:
        raise _Slow(max(time.process_time() - begun, budget)) from None
    finally:
        if timer is not None:
            timer(which, 0)
    took.append(time.process_time() - begun)
    if took[0] > budget:
        raise _Slow(took[0])


class _Progress:
    def __init__(self, out: Any) -> None:
        self.out = out
        self.last = time.monotonic()

    def tick(self) -> None:
        now = time.monotonic()
        if now - self.last >= PROGRESS_S:
            self.last = now
            self.out.write('{"p": 1}\n')
            self.out.flush()


class _Search:
    """One rule's search of a request's segments (in the process): every search reads at
    most WINDOW characters and has `limit` of processor time (see the module docstring).
    Lines and windows that hold nothing new (an earlier look reached past them) are not
    searched again. `stop` (the probe): after a search that took
    longer than that, no more."""

    def __init__(self, regex: Any, pattern: str, n: int, interrupt: bool, limit: float,
                 progress: Any, slow_left: int = SLOW_PER_BATCH, touch: int = -1,
                 per_line: bool = False, stop: float = 0.0) -> None:
        self.regex, self.n, self.interrupt, self.limit = regex, n, interrupt, limit
        self.progress = progress
        self.slow_left, self.touch, self.stop = slow_left, touch, stop
        self.per_line = per_line or bool(_LOOKAROUND.search(pattern))
        self.count = 0
        self.samples: list[list[Any]] = []
        self.slowest = 0.0
        self.strike = ""
        self.slows = 0
        self.floor, self.after = 0, 0   # (see _begin)
        self.open_from = 0
        self.whole = True   # a match cut by its window may be tried on its whole line
        self.slow_line = -1   # where (as Lines.base) the line of the first slow search began
        self.pos = 0        # how far the segment being searched was searched

    def _begin(self, seg: list[Any]) -> None:
        """What of the segment an earlier look settled: matches beginning before `floor` or
        ending at or before `after` are not counted. The rule looked at the first line
        before when its `touch` lies in it (then that alone decides); else (a rule that was
        not there, or not searched) nothing up to the segment's skip is."""
        text, cut1, skip, base, start0 = str(seg[0]), bool(seg[2]), int(seg[3]), int(seg[5]), \
            int(seg[6])
        looked = self.touch >= (start0 if start0 >= 0 else base)
        self.floor = max(0, self.touch - base) if looked else 0
        self.after = 0 if looked else skip
        # the line that may still go on begins here (its matches move `touch`)
        self.open_from = text.rfind("\n") + 1 if cut1 or not text.endswith("\n") else len(text)

    def _match(self, si: int, seg: list[Any], start: int, end: int) -> None:
        """A match in the segment: counted when it is new and begins before the part that is
        left to the next segment (defer)."""
        text, cut0, cut1 = str(seg[0]), seg[1], seg[2]
        if start < self.floor or end <= self.after or start >= len(text) - int(seg[4]):
            return
        self._reached(seg, start, end)
        self.count += 1
        if len(self.samples) < self.n:
            excerpt = Segment(text, cut0, cut1, 0, ()).excerpt(start, end)
            self.samples.append([si, start, end, excerpt])

    def _reached(self, seg: list[Any], start: int, end: int) -> None:
        if start >= self.open_from:
            self.touch = max(self.touch, int(seg[5]) + end)

    def _slow(self, e: _Slow, line: int) -> None:
        """A slow search of the line that began at `line`: the rule's strike for the batch,
        and one of the slow_left it may have (_GiveUp after the last)."""
        took = e.took if e.took > 0 else self.limit
        self.slowest = max(self.slowest, took)
        if not self.strike:
            self.strike, self.slow_line = slow_reason(took, self.limit), line
        self.slows += 1
        if self.slows >= self.slow_left:
            raise _GiveUp

    def _subject(self, text: str, lo: int, hi: int, a: int, b: int, pre: bool,
                 post: bool) -> tuple[str, int]:
        """text[lo:hi], part of the line text[a:b], as a search sees it: up to CONTEXT
        characters of the line before and after, "\\0" where the line goes on beyond them
        (pre: the line began before the segment; post: it goes on after it), so ^ and $
        match only at the line's real start and end; and the offset to add to a text
        position for the subject's."""
        c0, c1 = max(a, lo - CONTEXT), min(b, hi + CONTEXT)
        head = "\0" if c0 == a and pre else ""
        tail = "\0" if c1 < b or post else ""
        return head + text[c0:c1] + tail, len(head) - c0

    def _search(self, text: str, lo: int, hi: int, a: int, b: int, pre: bool, post: bool,
                pos: int) -> list[tuple[int, int]]:
        """The matches beginning in text[lo:hi], part of the line text[a:b], from `pos` on
        (one may go on into the characters after it that the search sees): one search, at
        most `limit` (raises _Slow)."""
        subject, off = self._subject(text, lo, hi, a, b, pre, post)
        with _limit(self.interrupt, self.limit) as took:
            found = [(m.start() - off, m.end() - off)
                     for m in self.regex.finditer(subject, max(lo, pos) + off)]
        self._took(took[0])
        seen = min(b, hi + CONTEXT)
        return [(s, min(e, seen)) for s, e in found if e > s and lo <= s < hi]

    def _search_lines(self, text: str, group: list[tuple[int, int]], cut0: bool,
                      cut1: bool) -> list[tuple[int, int]]:
        """The matches of each line of `group`, each its own subject (an expression with a
        lookaround must not see the next line), under one time limit for them all."""
        out: list[tuple[int, int]] = []
        with _limit(self.interrupt, self.limit) as took:
            for a, b in group:
                subject, off = self._subject(text, a, b, a, b, cut0 and a == 0,
                                             cut1 and b == len(text))
                out += [(m.start() - off, m.end() - off)
                        for m in self.regex.finditer(subject, a + off)]
        self._took(took[0])
        return [(s, e) for s, e in out if e > s]

    def _took(self, took: float) -> None:
        self.slowest = max(self.slowest, took)
        self.progress.tick()
        if self.stop and took > self.stop:
            raise _GiveUp      # (the probe: that is all it needs to know)

    def segment(self, si: int, seg: list[Any], lines: list[tuple[int, int]],
                slow: bool) -> None:
        """The segment's lines: whole lines together up to WINDOW characters (one search,
        or one time limit over a search per line for an expression with a lookaround;
        searched again line by line, each under its own limit, when a match crossed a line
        end or the search was slow: only those searches count as slow), a longer line in
        windows; `slow` (the probe): each line on its own. A line that ends where an earlier
        look reached (`skip`) holds nothing new and is not searched."""
        text, cut0, cut1, skip = str(seg[0]), bool(seg[1]), bool(seg[2]), int(seg[3])
        self._begin(seg)
        base, start0 = int(seg[5]), int(seg[6])
        group: list[tuple[int, int]] = []

        def line_at(a: int) -> int:
            return start0 if a == 0 and start0 >= 0 else base + a

        def search(lo: int, hi: int) -> list[tuple[int, int]]:
            try:
                return self._search(text, lo, hi, lo, hi, cut0 and lo == 0,
                                    cut1 and hi == len(text), lo)
            except _Slow as e:
                self._slow(e, line_at(lo))
                return []

        def flush() -> None:
            if not group:
                return
            lo, hi = group[0][0], group[-1][1]
            found: Optional[list[tuple[int, int]]] = None
            if len(group) == 1:
                found = search(lo, hi)
            else:
                try:
                    found = (self._search_lines(text, group, cut0, cut1) if self.per_line
                             else self._search(text, lo, hi, lo, hi, cut0 and lo == 0,
                                               cut1 and hi == len(text), lo))
                except _Slow:
                    found = None   # (searched again line by line: those searches count)
                if found is None or any("\n" in text[s:e] for s, e in found):
                    found = []
                    for a, b in group:
                        found += search(a, b)
                        self.pos = b
            for s, e in found:
                self._match(si, seg, s, e)
            self.pos = hi
            group.clear()
        for a, b in lines:
            if b <= skip:
                continue           # (an earlier look searched all of it)
            if b - a > WINDOW:
                flush()
                self._windows(si, seg, a, b, skip, line_at(a))
                self.pos = b
                continue
            if group and (slow or b - group[0][0] > WINDOW):
                flush()
            group.append((a, b))
        flush()
        self.pos = len(text)
        if self.open_from < len(text):   # (looked at: settled up to its start at least)
            self.touch = max(self.touch, line_at(self.open_from))

    def _windows(self, si: int, seg: list[Any], a: int, b: int, skip: int, line: int) -> None:
        """A line longer than WINDOW: windows of WINDOW characters WINDOW_STEP apart; a match
        beginning in the next window's part is that one's to find, and none is found twice.
        One that runs to the end of what its window's search sees may be longer (ERROR.*):
        its end is looked for once in the whole line (_whole_match), else what goes on
        directly after it in the next windows is taken for the rest of it. A window that
        ends well before where an earlier look reached holds nothing new and is not
        searched."""
        text, cut0, cut1 = str(seg[0]), bool(seg[1]), bool(seg[2])
        pre, post = cut0 and a == 0, cut1 and b == len(text)
        done, cut = a, False      # (cut: the match that ended at `done` may go on)
        for w in range(a, max(a + 1, b - (WINDOW - WINDOW_STEP)), WINDOW_STEP):
            hi = min(b, w + WINDOW)
            until = hi if hi == b else w + WINDOW_STEP
            if hi + CONTEXT <= skip:
                continue
            try:
                hits = self._search(text, w, hi, a, b, pre, post, done)
            except _Slow as slow:
                self._slow(slow, line)
                hits = []
            seen = min(b, hi + CONTEXT)
            goes_on = seen < b or post
            for s, e in hits:
                if cut and s == done:     # (the rest of the match before it)
                    done, cut = e, goes_on and e >= seen
                    if done > self.floor:
                        self._reached(seg, s, e)
                    continue
                if s >= until:
                    break
                if s < done:
                    continue
                cut = goes_on and e >= seen
                if cut and not post and b - s <= WHOLE_MAX:
                    end = self._whole_match(text, s, a, b, pre)
                    if end == s:          # (seen whole, the line has no match here)
                        cut = False
                        continue
                    if end is not None:
                        e, cut = end, False
                done = e
                self._match(si, seg, s, e)
            self.pos = hi
            if hi == b:
                break

    def _whole_match(self, text: str, s: int, a: int, b: int, pre: bool) -> Optional[int]:
        """Where the match beginning at `s` ends in the whole line text[a:b] (`s`: there is
        none); None when that took too long (not the rule's fault: its searches read less),
        and it is not tried again in this request."""
        if not self.whole:
            return None
        subject, off = self._subject(text, a, b, a, b, pre, False)
        try:
            with _limit(self.interrupt, self.limit):
                m = self.regex.match(subject, s + off)
        except _Slow:
            self.whole = False
            return None
        finally:
            self.progress.tick()
        return m.end() - off if m is not None else s


def _line_ranges(text: str) -> list[tuple[int, int]]:
    """(start, end) of each line of `text` that is not empty."""
    out, at = [], 0
    while at < len(text):
        e = text.find("\n", at)
        e = len(text) if e < 0 else e
        if e > at:
            out.append((at, e))
        at = e + 1
    return out


def worker_main() -> int:
    """The process (WORKER_ARG of a frozen build runs this): requests from stdin, answers to
    stdout, until stdin ends."""
    from . import workerproc
    workerproc.ignore_stop_signals()   # (the server stops it, after its jobs)
    if hasattr(signal, "SIGVTALRM"):
        signal.signal(signal.SIGVTALRM, _alarm)
    inp, out = sys.stdin, sys.stdout
    compiled: dict[str, tuple[Any, str]] = {}   # (the expression, or None and why not)
    out.write('{"ready": true}\n')
    out.flush()
    for line in inp:
        try:
            req = json.loads(line)
            segs = [list(seg) + [False, False, 0, 0, 0, -1][len(seg) - 1:]
                    for seg in req["segs"]]
            rules = [(str(r[0]), str(r[1]), int(r[2]) if len(r) > 2 else -1,
                      int(r[3]) if len(r) > 3 else SLOW_PER_BATCH) for r in req["rules"]]
            n, interrupt, slow = int(req["n"]), bool(req.get("i", True)), bool(req.get("slow"))
            limit, warm = float(req.get("l", LIMIT_S)), float(req.get("w", 0.0))
            stop = float(req.get("stop", 0.0))
        except (ValueError, KeyError, TypeError, IndexError):
            return 2
        if warm > 0:
            end = time.process_time() + warm
            while time.process_time() < end:
                pass
        progress = _Progress(out)
        lines = [_line_ranges(str(seg[0])) for seg in segs]
        for key, pattern, touch, slow_left in rules:
            if pattern not in compiled:
                if len(compiled) > 256:
                    compiled.clear()
                try:
                    with _limit(interrupt, COMPILE_S):
                        compiled[pattern] = re.compile(pattern, re.MULTILINE), ""
                except _Slow:
                    compiled[pattern] = None, "slow"
                except Exception as e:      # (an edit refuses such a pattern)
                    compiled[pattern] = None, str(e) or type(e).__name__
            regex, bad = compiled[pattern]
            search = _Search(regex, pattern, n, interrupt, limit, progress, slow_left, touch,
                             stop=stop)
            unsearched, si = 0, 0
            if search.regex is not None:
                try:
                    for si, seg in enumerate(segs):
                        search.pos = 0
                        search.segment(si, seg, lines[si], slow)
                except _GiveUp:
                    unsearched = (len(str(segs[si][0])) - search.pos
                                  + sum(len(str(seg[0])) for seg in segs[si + 1:]))
                except _Slow as e:   # (the timer, outside a search: a stray signal)
                    search.strike = search.strike or slow_reason(max(e.took, limit), limit)
            answer: dict[str, Any] = {}
            if bad == "slow":
                search.strike, search.slowest, search.slows = compile_reason(), COMPILE_S, 1
                unsearched = sum(len(str(seg[0])) for seg in segs)
            elif bad:
                answer["bad"] = bad
            out.write(json.dumps({"k": key, "n": search.count, "s": search.samples,
                                  "t": round(search.slowest, 4), "x": search.strike,
                                  "c": search.slows, "u": max(0, unsearched),
                                  "e": search.touch if search.touch != touch else -1,
                                  "sl": search.slow_line, **answer}) + "\n")
            out.flush()
        out.write('{"end": true}\n')
        out.flush()
    return 0
