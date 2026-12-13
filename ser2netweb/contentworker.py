"""The process that runs the content rules' regular expressions (contentwatch.py runs the
rules; contentrules.py says what they match and cuts the traffic into segments).

Python's re has no timeout, and it holds the GIL while it searches: in the server process a
regular expression that takes very long would stop every other rule, and the rest of the
server with them. Here it can only hold up this process, which is ended and started afresh.

The server (RegexWorker) starts the process when a mapping has a regular expression rule:
the same Python, isolated (-I, a bare environment: child_env); a frozen build runs itself
with WORKER_ARG, which cli.main hands to worker_main() before anything else, and keeps its
PyInstaller variables, so the child runs from the bundle the parent unpacked. Only
contentwatch's own thread talks to it (never a thread of the event loop's default
executor), over stdin and stdout, one JSON object per line. The process keeps nothing of a
rule between requests but its compiled expression: the lines are the server's (Lines), so
a rule switched on again, a gap or a restart of the process leaves nothing behind.

A request is a batch: segments of one direction of one mapping's traffic (at most PIECE
characters, cut at line ends; more goes in several requests) and its regex rules. For each
rule, in order, the process answers one line: how many matches, the first SAMPLES of them
(where, the excerpt), the longest search, and why a search was stopped (a strike). One
search reads at most WINDOW characters: whole lines together up to WINDOW characters (one
finditer; searched again line by line when a match crossed a line end), a longer line in
windows of WINDOW characters WINDOW_STEP apart. Each search has LIMIT_S of processor time:
on POSIX a CPU timer (ITIMER_VIRTUAL) stops it when its time is up (re looks for signals
while it searches); elsewhere its time is measured when it ends. A search over its time is
a strike for the rule (contentwatch switches a rule off after STRIKES of them within
STRIKE_WINDOW_S); the rule's other lines of the request are then not searched. The
process writes a progress line at least every PROGRESS_S while it searches; when neither
an answer nor progress comes for KILL_S (wall time), the process is killed and the rule
and those after it run again in a new process. Stuck again on the same text, the rule gets
a strike only where there is no CPU timer; on POSIX the timer is the only verdict (a
process that says nothing is held up by the machine: load, a suspend), and the rule's
search of that text is skipped (logged). A process that ended or went out of step is
treated alike: never the rule's strike.

An idle process is stopped by closing its stdin (it exits by itself) and killed only when
it is still there after STOP_S; a stuck one is killed at once; either is waited for and its
pipes closed (as ser2netweb/workerproc.py of #207 does; it replaces this code at the 3.6.0
integration). A start does not hold up the caller longer than START_WAIT_S: until the
process says it is ready, regular expression rules find nothing (the text and hex rules go
on), and one that never gets ready is tried again after RETRY_S, logged once per streak.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator, NamedTuple, Optional

from . import contentrules
from .contentrules import LIMIT_S, SAMPLES, WINDOW, WINDOW_STEP, Segment

WORKER_ARG = "--content-regex-worker"
_WORKER = "ser2netweb.contentworker:worker_main"
KILL_S = 5.0          # no answer nor progress this long (wall time) ends the process
START_S = 15.0        # the process says it is ready within this long, or it is no use
START_WAIT_S = 2.0    # ... and a batch waits for that at most this long
RETRY_S = 60.0        # one that could not be started is not tried again before this long
STOP_S = 2.0          # an idle process, its stdin closed, gets this long to end by itself
PIECE = 16 * 1024     # characters of text per request (cut at line ends)
PROGRESS_S = 0.1      # the process says it is still searching at least this often

_BOOT = ("import sys, json\n"
         "sys.path[:] = json.loads(sys.argv[1])\n"
         "mod, _, fn = sys.argv[2].partition(':')\n"
         "import importlib\n"
         "raise SystemExit(getattr(importlib.import_module(mod), fn)())\n")


class Rule(NamedTuple):
    """A regex rule as the process gets it."""
    key: str
    pattern: str


class Result(NamedTuple):
    """A rule's answer for a batch: matches (count, samples: (time ns, excerpt)), its
    longest single search in seconds, and why a search of it was stopped ("": none)."""
    key: str
    found: contentrules.Found
    slowest: float
    strike: str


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
    return (f"one search of a line took {took:.2f} s of processor time, more than the "
            f"{LIMIT_S * 1000:g} ms a search may take")


def stuck_reason(kill_s: float = KILL_S) -> str:
    return (f"one search of a line gave no answer within {kill_s:g} s, twice, and was "
            "stopped")


def _pieces(segs: list[Segment]) -> list[list[tuple[int, int, Segment]]]:
    """The requests a batch takes: lists of (segment index, offset, part of the segment),
    at most PIECE characters each, cut at line ends (a single line longer than that stays
    whole: the process searches it in windows)."""
    parts: list[tuple[int, int, Segment]] = []
    for si, seg in enumerate(segs):
        text, at = seg.text, 0
        while at < len(text):
            end = len(text)
            if end - at > PIECE:
                cut = text.rfind("\n", at, at + PIECE)
                end = cut + 1 if cut >= 0 else (text.find("\n", at + PIECE) + 1 or len(text))
            parts.append((si, at, Segment(text[at:end], seg.cut0 and at == 0,
                                          seg.cut1 and end == len(text),
                                          seg.skip - at if at < seg.skip else 0, (),
                                          seg.defer if end == len(text) else 0)))
            at = end
    out: list[list[tuple[int, int, Segment]]] = []
    size = 0
    for part in parts:
        if not out or size + len(part[2].text) > PIECE:
            out.append([])
            size = 0
        out[-1].append(part)
        size += len(part[2].text)
    return out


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
        self._ready = threading.Event()
        self._started_at = 0.0
        self._failed_at = -1e18    # time.monotonic() of a start that failed
        self._failing = False      # (logged once per streak)
        self.starts = 0
        self.ended: Optional[int] = None   # the exit status of the last process ended
        self.skipped: list[str] = []   # rules not searched (not their doing), of the last run

    # ------------------------------------------------------------------ the process
    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _usable(self) -> bool:
        """A process that is ready (started when there is none, waiting at most start_wait
        for it to say so); False while it is not (yet)."""
        wait = self.start_wait
        if self.aborted:
            return False
        if self._proc is not None and self._proc.poll() is not None:
            self._end(graceful=False)
        if self._proc is not None and not self._ready.is_set():
            wait = 0.0     # (only the call that started it waits: the others go on)
        if self._proc is None:
            if time.monotonic() - self._failed_at < RETRY_S:
                return False
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" \
                else 0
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
            ready = threading.Event()
            threading.Thread(target=_read, args=(proc, lines, ready),
                             name="content-regex-read", daemon=True).start()
            self._proc, self._lines, self._ready = proc, lines, ready
            self._started_at = time.monotonic()
            self.starts += 1
        if self._ready.wait(wait):
            if self._failing:
                self._failing = False
                self.log("content rules: the process for regular expressions runs again")
            return True
        if time.monotonic() - self._started_at >= START_S:
            self._end(graceful=False)
            self._fail(f"did not start (it said nothing within {START_S:g} s)")
        return False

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
    def run(self, segs: list[Segment], rules: list[Rule], slow: bool = False) -> list[Result]:
        """Each rule's result for the segments, in the order of `rules`; a rule the process
        could not run finds nothing. `slow`: search line by line throughout (the probe:
        each search measured)."""
        self.skipped = []
        counts = {r.key: 0 for r in rules}
        samples: dict[str, list[tuple[int, str]]] = {r.key: [] for r in rules}
        slowest = {r.key: 0.0 for r in rules}
        strikes = {r.key: "" for r in rules}
        for request in _pieces(segs):
            todo = [r for r in rules if not strikes[r.key]]
            for key, (count, found, took, strike) in self._request(request, todo, slow).items():
                counts[key] += count
                for si, start, _end, excerpt in found:
                    if len(samples[key]) < SAMPLES:
                        seg_index, offset, _part = request[si]
                        samples[key].append((segs[seg_index].time_at(offset + start), excerpt))
                slowest[key] = max(slowest[key], took)
                strikes[key] = strikes[key] or strike
        return [Result(r.key, contentrules.Found(counts[r.key], samples[r.key]),
                       slowest[r.key], strikes[r.key]) for r in rules]

    def _request(self, request: list[tuple[int, int, Segment]], rules: list[Rule],
                 slow: bool) -> dict[str, tuple[int, list, float, str]]:
        """One request's answers per rule key. A rule whose answer does not come in time
        while the process runs (it makes no progress) gets a strike and the rules after it
        run again in a new process; a process that ended or went out of step is started
        afresh and the rule tried once more before it is blamed."""
        out: dict[str, tuple[int, list, float, str]] = {}
        todo, retried, attempts = list(rules), "", 0
        budget = self.kill_s
        while todo and not self.aborted:
            attempts += 1
            if attempts > len(rules) + 2 or not self._usable():
                return out
            stdin = self._proc.stdin if self._proc is not None else None
            try:
                if stdin is None:
                    raise OSError("no process")
                stdin.write(json.dumps({
                    "segs": [[p.text, p.cut0, p.cut1, p.skip, p.defer]
                             for _si, _o, p in request],
                    "rules": [[r.key, r.pattern] for r in todo], "n": SAMPLES,
                    "i": self.interrupt, "slow": slow}) + "\n")
                stdin.flush()
            except (OSError, ValueError):
                self._end(graceful=False)
                continue
            stuck, why = None, ""
            for i, rule in enumerate(todo):
                answer = self._answer(rule.key, budget)
                if isinstance(answer, str):
                    stuck, why = i, answer
                    break
                out[rule.key] = answer
            if stuck is None:
                if not self._end_marker(budget):
                    self._end(graceful=False)   # (out of step: it is not trusted further)
                return out
            rule = todo[stuck]
            alive = self.running
            self._end(graceful=False)
            if self.aborted:
                return out
            if retried != rule.key:   # (once more, in a new process, before any verdict)
                retried, todo = rule.key, todo[stuck:]
                continue
            if why == "timeout" and alive and not self.timer:
                # stuck twice on the same text, and no CPU timer to say it is slow: a strike
                out[rule.key] = (0, [], self.kill_s, stuck_reason(self.kill_s))
            else:
                # (the CPU timer stops a slow search: a process that says nothing is held up
                # by the machine (load, a suspend), or it ended or went out of step: none of
                # it the rule's doing)
                out[rule.key] = (0, [], 0.0, "")
                self.skipped.append(rule.key)
            todo = todo[stuck + 1:]
        return out

    def _answer(self, key: str, budget: float) -> Any:
        """The rule's answer (count, samples, slowest, strike); progress lines move the
        deadline on. "timeout" when it did not come in time (or the process ended),
        "broken" when something else came."""
        deadline = time.monotonic() + budget
        while True:
            line = self._next(deadline - time.monotonic())
            if line is None:
                return "timeout"
            try:
                d = json.loads(line)
            except ValueError:
                return "broken"
            if not isinstance(d, dict):
                return "broken"
            if d.get("p"):
                deadline = time.monotonic() + self.kill_s
                continue
            if d.get("k") != key:
                return "broken"
            try:
                return (int(d["n"]), [(int(a), int(b), int(c), str(e)) for a, b, c, e in d["s"]],
                        float(d.get("t", 0.0)), str(d.get("x") or ""))
            except (KeyError, TypeError, ValueError):
                return "broken"

    def _end_marker(self, budget: float) -> bool:
        deadline = time.monotonic() + budget
        while True:
            line = self._next(deadline - time.monotonic())
            if line is None:
                return False
            if line == '{"end": true}':
                return True
            if '"p"' not in line:
                return False


def _read(proc: subprocess.Popen[str], lines: queue.Queue[Optional[str]],
          ready: threading.Event) -> None:
    out = proc.stdout
    try:
        for line in out if out is not None else ():
            if not ready.is_set():
                if line.strip() == '{"ready": true}':
                    ready.set()
                continue
            lines.put(line)
    except (OSError, ValueError):
        pass
    lines.put(None)


# ---------------------------------------------------------------------- the edit's probe
def _probe_lines() -> list[str]:
    """Texts a costly expression takes long on, each a whole WINDOW (the most one search
    reads) as the traffic gives one: runs of one character class, two that alternate,
    words, a hex dump, base64, key=value pairs, without what would end a match; and short
    ones for what grows exponentially with the line."""
    n = WINDOW
    shapes = ["a", "0", " ", "ab", "a1", "word ", "a=", "x,", "0A ", "Zm9v", "key=value ",
              "AB12", "-", "a b"]
    out = []
    for shape in shapes:
        for size in (48, n):
            out.append((shape * (size // len(shape) + 1))[:size - 1] + "!")
    return out


class Prober:
    """An edit's test of its regular expressions (ops.check_content_rules): each new pattern
    is searched over _probe_lines() line by line in a worker process of its own (started
    for the test and ended after it) under the same LIMIT_S per search. One that takes
    longer is refused (it would get strikes at once); the longest search of each is kept
    (contentrules.PROBED) for the edit's warning when it comes near the limit. On one thread
    of its own (never the event loop's default executor); the answers are kept per
    pattern. A worker that can't be started refuses nothing."""

    def __init__(self, target: str = _WORKER) -> None:
        self.target = target
        self._lock = threading.Lock()
        self._known: dict[str, str] = {}        # pattern -> why it is too slow ("": it isn't)
        self._pool: Optional[Any] = None

    def slow(self, patterns: list[str]) -> dict[str, str]:
        """The patterns of `patterns` whose search of a probe took longer than LIMIT_S, with
        the reason (blocking: probe() runs it off the event loop)."""
        with self._lock:
            todo = list(dict.fromkeys(p for p in patterns if p not in self._known))
            if todo:
                worker = RegexWorker(lambda msg: None, self.target)
                worker.start_wait = START_S
                text = "\n".join(_probe_lines()) + "\n"
                try:
                    results = worker.run([Segment(text, False, False, 0, ((len(text), 0),))],
                                         [Rule(f"p{i}", p) for i, p in enumerate(todo)],
                                         slow=True)
                finally:
                    worker.stop()
                if worker.starts:
                    for pattern, res in zip(todo, results, strict=True):
                        self._known[pattern] = res.strike
                        contentrules.PROBED[pattern] = res.slowest
                    while len(self._known) > contentrules.PROBED_MAX:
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


# ---------------------------------------------------------------------- the process
class _Slow(Exception):
    def __init__(self, took: float) -> None:
        super().__init__(took)
        self.took = took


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
    most WINDOW characters (see the module docstring) and has LIMIT_S of processor time
    (_limit; raises _Slow)."""

    def __init__(self, regex: Any, n: int, interrupt: bool, progress: _Progress) -> None:
        self.regex, self.n, self.interrupt, self.progress = regex, n, interrupt, progress
        self.count = 0
        self.samples: list[list[Any]] = []
        self.slowest = 0.0

    def _add(self, si: int, text: str, start: int, end: int, cut0: bool, cut1: bool) -> None:
        self.count += 1
        if len(self.samples) < self.n:
            excerpt = Segment(text, cut0, cut1, 0, ()).excerpt(start, end)
            self.samples.append([si, start, end, excerpt])

    def _search(self, text: str, lo: int, hi: int, pre: bool, post: bool,
                pos: int = 0) -> list[tuple[int, int]]:
        """The matches in text[lo:hi] from `pos` on, as offsets in `text` (pre / post: it
        goes on before / after, where ^ / $ must not match); one search, at most LIMIT_S."""
        off = 1 if pre else 0
        subject = ("\0" if pre else "") + text[lo:hi] + ("\0" if post else "")
        with _limit(self.interrupt, LIMIT_S) as took:
            found = [(m.start() - off + lo, m.end() - off + lo)
                     for m in self.regex.finditer(subject, off + max(0, pos - lo))]
        self.slowest = max(self.slowest, took[0])
        self.progress.tick()
        return [(s, e) for s, e in found if e > s and s >= lo and e <= hi]

    def segment(self, si: int, seg: list[Any], lines: list[tuple[int, int]],
                slow: bool) -> None:
        """The segment's lines: whole lines together up to WINDOW characters (one search;
        searched again line by line when a match crossed a line end), a longer line in
        windows; `slow` (the probe): each line on its own."""
        text, cut0, cut1, skip = str(seg[0]), bool(seg[1]), bool(seg[2]), int(seg[3])
        last = len(text) - (int(seg[4]) if len(seg) > 4 else 0)
        group: list[tuple[int, int]] = []

        def flush() -> None:
            if group:
                lo, hi = group[0][0], group[-1][1]
                pre, post = cut0 and lo == 0, cut1 and hi == len(text)
                found = self._search(text, lo, hi, pre, post)
                if len(group) > 1 and any("\n" in text[s:e] for s, e in found):
                    found = [hit for a, b in group
                             for hit in self._search(text, a, b, cut0 and a == 0,
                                                     cut1 and b == len(text))]
                for s, e in found:
                    if skip < e <= last:
                        self._add(si, text, s, e, cut0, cut1)
                group.clear()
        for a, b in lines:
            if b - a > WINDOW:
                flush()
                self._windows(si, text, a, b, cut0 and a == 0, cut1 and b == len(text), skip,
                              last)
                continue
            if group and (slow or b - group[0][0] > WINDOW):
                flush()
            group.append((a, b))
        flush()

    def _windows(self, si: int, text: str, a: int, b: int, cut0: bool, cut1: bool,
                 skip: int, last: int) -> None:
        """A line longer than WINDOW: windows of WINDOW characters WINDOW_STEP apart; a match
        beginning in the next window's part is that one's to find (it may go on beyond
        this one), and none is found twice."""
        done = a
        for w in range(a, max(a + 1, b - (WINDOW - WINDOW_STEP)), WINDOW_STEP):
            hi = min(b, w + WINDOW)
            until = hi if hi == b else w + WINDOW_STEP
            for s, e in self._search(text, w, hi, cut0 or w > a, cut1 or hi < b, done):
                if s >= until:
                    break
                if s < done:
                    continue
                done = e
                if skip < e <= last:
                    self._add(si, text, s, e, cut0, cut1)
            if hi == b:
                break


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
    if hasattr(signal, "SIGVTALRM"):
        signal.signal(signal.SIGVTALRM, _alarm)
    inp, out = sys.stdin, sys.stdout
    compiled: dict[str, Any] = {}
    out.write('{"ready": true}\n')
    out.flush()
    for line in inp:
        try:
            req = json.loads(line)
            segs = list(req["segs"])
            rules = [(str(k), str(p)) for k, p in req["rules"]]
            n, interrupt, slow = int(req["n"]), bool(req.get("i", True)), bool(req.get("slow"))
        except (ValueError, KeyError, TypeError):
            return 2
        progress = _Progress(out)
        lines = [_line_ranges(str(seg[0])) for seg in segs]
        for key, pattern in rules:
            if pattern not in compiled:
                if len(compiled) > 256:
                    compiled.clear()
                try:
                    compiled[pattern] = re.compile(pattern, re.MULTILINE)
                except Exception:      # (an edit refuses such a pattern)
                    compiled[pattern] = None
            search = _Search(compiled[pattern], n, interrupt, progress)
            strike = ""
            if search.regex is not None:
                try:
                    for si, seg in enumerate(segs):
                        search.segment(si, seg, lines[si], slow)
                except _Slow as e:
                    took = e.took if e.took > 0 else LIMIT_S
                    search.slowest = max(search.slowest, took)
                    strike = slow_reason(took)
            out.write(json.dumps({"k": key, "n": search.count, "s": search.samples,
                                  "t": round(search.slowest, 4), "x": strike}) + "\n")
            out.flush()
        out.write('{"end": true}\n')
        out.flush()
    return 0
