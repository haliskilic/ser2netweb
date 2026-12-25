"""The content rules' regex process (ser2netweb/contentworker.py), both sides, in this
process (no worker process is started: the process side runs here with stdin and stdout
replaced, the server side talks to stand-in processes that answer at once):

  * worker_main: the request lines (segments with their defaults, rules with their touch
    and slow budget), one answer per rule and the end marker, a pattern that doesn't
    compile finds nothing, the warm-up, the compiled-pattern cache, a broken request ends
    it (2), the end of its input ends it (0); SIGINT / SIGTERM ignored, the CPU timer's
    handler set; a stray timer signal outside a search is a strike, not a crash; on POSIX a
    catastrophic search is stopped by the CPU timer and the rule's other lines searched;
  * _limit (the CPU timer where there is one, else the time measured after), _Progress,
    _Search's windows of a long line (a slow window skipped, the others searched) and its
    `stop` (the probe's last search); _cpu_s (/proc, the Windows API's 100 ns units, a
    process that is gone);
  * RegexWorker against stand-in processes: one that can't be started (logged once, not
    tried again within RETRY_S, "runs again" after), one that never says it is ready, an
    abort, one that ended between batches, no stdin / a broken pipe, answers that are not
    JSON, not an object or malformed (tried once more, then skipped: out of step), a
    missing end marker or another line in its place (the process is not trusted further:
    killed), progress before the end marker (kept), output that fails while read; the
    fields of an answer in the Result, a rule's slow searches across the requests of one
    batch (the rest not searched for it, counted);
  * Prober: a worker that can't be started, or never gets ready, refuses (also when that
    happens between its two rounds) and keeps nothing; the edit is refused, its rule
    named.

Run: python3 tests/history/test_content_worker.py
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import queue
import re
import signal
import sys
import time
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb import contentrules, contentworker, workerproc
from ser2netweb.contentrules import WINDOW, Lines

TIMER = hasattr(signal, "setitimer") and hasattr(signal, "SIGVTALRM")


# ------------------------------------------------------------------ the process, here
@contextlib.contextmanager
def signals_kept():
    """The handlers worker_main changes (SIGINT, SIGTERM ignored; SIGVTALRM) and the CPU
    timer put back afterwards."""
    sigs = [getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGVTALRM") if hasattr(signal, n)]
    saved = {s: signal.getsignal(s) for s in sigs}
    try:
        yield
    finally:
        if TIMER:
            signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        for s, handler in saved.items():
            if handler is not None:
                signal.signal(s, handler)


def worker(requests: list, seen: dict | None = None) -> tuple[int, list]:
    """worker_main() in this process: `requests` (dicts, or raw lines) on its stdin; its
    exit status and answers (without its progress lines, which a slow machine gets between
    them). `seen` gets the signal handlers it left in place."""
    text = "".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in requests)
    saved = sys.stdin, sys.stdout
    sys.stdin, out = io.StringIO(text), io.StringIO()
    sys.stdout = out
    try:
        with signals_kept():
            code = contentworker.worker_main()
            if seen is not None:
                for name in ("SIGINT", "SIGTERM", "SIGVTALRM"):
                    if hasattr(signal, name):
                        seen[name] = signal.getsignal(getattr(signal, name))
    finally:
        sys.stdin, sys.stdout = saved
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    return code, [a for a in answers if a != {"p": 1}]


def request(segs, rules, **kw) -> dict:
    return {"segs": segs, "rules": rules, "n": kw.pop("n", contentrules.SAMPLES),
            "i": kw.pop("i", False), **kw}


def test_worker_main_requests():
    text = "boot ok\nALARM 7 hot\nALARM 8\n"
    seen: dict = {}
    code, out = worker([
        request([[text, False, False, 0, 0, 1000, -1]],
                [["a", r"ALARM (\d+)", -1, 3], ["b", "nothing"], ["c", "("]], n=1),
        # an old request's short segment and rule: the defaults (no cut, nothing skipped,
        # base 0, the line began at its start); a line searched at a pause (no LF)
        request([["PANIC now"]], [["p", "now"]]),
        # ... and again with the touch it gave: the match counted at the pause is not again
        request([["PANIC now"]], [["p", "now", 9]]),
    ], seen)
    assert code == 0, code
    assert out[0] == {"ready": True}, out[0]
    a, b, c, end = out[1:5]
    assert (a["k"], a["n"], a["x"], a["c"], a["u"], a["e"], a["sl"]) == \
        ("a", 2, "", 0, 0, -1, -1), a
    assert a["s"] == [[0, 8, 15, "ALARM 7 hot"]], "n=1: the first match's place and line"
    assert 0 <= a["t"] < 1, a
    assert (b["k"], b["n"], b["s"]) == ("b", 0, []), b
    assert (c["k"], c["n"], c["x"]) == ("c", 0, ""), "a pattern that doesn't compile: nothing"
    assert end == {"end": True}, end
    p1, end1, p2, end2 = out[5:9]
    assert (p1["n"], p1["e"], p1["s"]) == (1, 9, [[0, 6, 9, "PANIC now"]]), p1
    assert (p2["n"], p2["e"]) == (0, -1), "counted at the pause already"
    assert end1 == end2 == {"end": True}
    assert len(out) == 9, out
    if hasattr(signal, "SIGTERM"):
        assert seen["SIGTERM"] == signal.SIG_IGN and seen["SIGINT"] == signal.SIG_IGN, seen
    if TIMER:
        assert seen["SIGVTALRM"] is contentworker._alarm, seen
    print("worker_main: answers per rule (count, first samples, touch), the end marker; "
          "short segments and rules get their defaults; a touch keeps a match from counting "
          "twice; SIGINT / SIGTERM ignored  OK")


def test_worker_main_cache_warm_and_ends():
    # more patterns than the cache keeps (it is emptied): each still answers right
    rules = [[f"r{i}", rf"K{i}\b"] for i in range(260)]
    code, out = worker([request([["K3 K259 K100x\n"]], rules)])
    assert code == 0 and len(out) == 1 + 260 + 1, len(out)
    found = {a["k"]: a["n"] for a in out[1:-1]}
    assert {k for k, n in found.items() if n} == {"r3", "r259"}, found
    # the warm-up: the process works that long (processor time) before it searches
    begun = time.process_time()
    code, out = worker([request([["x\n"]], [["w", "x"]], w=0.05)])
    assert code == 0 and out[1]["n"] == 1 and time.process_time() - begun >= 0.05
    # a broken request ends the process (2) after what it answered; so does a missing field
    for bad in ("not json", json.dumps({"segs": [], "rules": []}),
                json.dumps({"segs": [["x"]], "rules": [["k"]], "n": 1}),
                json.dumps({"segs": [["x"]], "rules": [["k", "x"]], "n": "many"})):
        code, out = worker([request([["ALARM 1\n"]], [["k", "ALARM"]]), bad,
                            request([["ALARM 2\n"]], [["k", "ALARM"]])])
        assert code == 2 and len(out) == 3 and out[1]["n"] == 1 and out[2] == {"end": True}, \
            (bad, code, out)
    code, out = worker([])
    assert code == 0 and out == [{"ready": True}], "its input ended: done"
    print("worker_main: the compiled-pattern cache emptied past 256, every rule still right; "
          "the warm-up works first; a broken request ends it (2) after its answers, the "
          "end of its input (0)  OK")


def test_worker_main_strikes():
    # a stray timer signal outside a search (as SIGVTALRM would raise it): a strike for
    # the rule, the end marker, and the next request answered
    real = contentworker._Search.segment

    def stray(self, *args):
        contentworker._alarm(0, None)

    contentworker._Search.segment = stray
    try:
        code, out = worker([request([["ALARM 1\n"]], [["k", "ALARM"]], l=0.05)])
    finally:
        contentworker._Search.segment = real
    assert code == 0 and out[1]["x"] == contentworker.slow_reason(0.05, 0.05), out
    assert out[1]["n"] == 0 and out[2] == {"end": True}, out
    code, out = worker([request([["ALARM 1\n"]], [["k", "ALARM"]])])
    assert out[1]["n"] == 1 and out[1]["x"] == "", out
    if not TIMER:
        print("SKIP: worker_main's CPU timer (no setitimer here: the server kills the "
              "process instead)")
        print("worker_main: a stray timer signal outside a search is a strike  OK")
        return
    # the CPU timer stops a catastrophic search: a strike, the rule's other lines searched
    slow = "a" * 40 + "!"
    t0 = time.process_time()
    code, out = worker([request([[f"{slow}\nPANIC 1\nok\nPANIC 2\n", False, False, 0, 0,
                                  500, -1]], [["x", r"(a+)+$|PANIC \d"]], i=True, l=0.02)])
    took = time.process_time() - t0
    x = out[1]
    assert code == 0 and x["n"] == 2 and x["c"] == 1 and x["u"] == 0, x
    assert x["x"].startswith("one search of a line took") and x["sl"] == 500, x
    assert 0.02 <= x["t"] < 1 and took < 2, (x, took)
    print(f"worker_main: a stray timer signal is a strike; the CPU timer stopped a "
          f"catastrophic search ({x['t'] * 1000:.0f} ms), the rule's other lines searched  OK")


def spin(seconds: float) -> None:
    """Keep the processor busy (this thread) for `seconds` of processor time."""
    end = time.process_time() + seconds
    while time.process_time() < end:
        pass


def test_limit_and_progress():
    with contentworker._limit(False, 1.0) as took:
        pass
    assert len(took) == 1 and 0 <= took[0] < 1.0, took
    # no CPU timer: the time is measured when the search ends; over the budget: _Slow
    try:
        with contentworker._limit(False, 0.01):
            spin(0.05)
        raise AssertionError("not slow")
    except contentworker._Slow as e:
        assert e.took >= 0.04, e.took
    if TIMER:
        handler = signal.signal(signal.SIGVTALRM, contentworker._alarm)
        try:
            begun = time.monotonic()
            try:
                with contentworker._limit(True, 0.02):
                    # (a catastrophic search, as the worker's are stopped: the re module
                    # checks for signals while it searches. Not a busy Python loop: there
                    # Python 3.13 and 3.14 can let an exception a signal handler raises
                    # pass by the try around it.)
                    re.match(r"(a+)+$", "a" * 40 + "b")
                raise AssertionError("the CPU timer did not stop it")
            except contentworker._Slow as e:
                assert e.took >= 0.02 and time.monotonic() - begun < 5, e.took
            assert signal.getitimer(signal.ITIMER_VIRTUAL) == (0.0, 0.0), "timer left on"
            with contentworker._limit(True, 5.0):
                pass
            assert signal.getitimer(signal.ITIMER_VIRTUAL) == (0.0, 0.0), "timer left on"
        finally:
            signal.setitimer(signal.ITIMER_VIRTUAL, 0)
            signal.signal(signal.SIGVTALRM, handler)
    else:
        print("SKIP: _limit's CPU timer (no setitimer here)")
    # progress: a line at most every PROGRESS_S while it searches
    out = io.StringIO()
    p = contentworker._Progress(out)
    p.tick()
    assert out.getvalue() == "", "not yet"
    # (more than PROGRESS_S back: Windows' coarse clock before Python 3.13 may give the
    # same time twice, and now - (now - PROGRESS_S) can come out a hair under it)
    p.last -= 2 * contentworker.PROGRESS_S
    p.tick()
    p.tick()
    assert out.getvalue() == '{"p": 1}\n', repr(out.getvalue())
    print("_limit: the time measured after (over the budget: slow), the CPU timer stops a "
          "search and is switched off after; progress at most every PROGRESS_S  OK")


class SlowWhere:
    """A compiled expression that takes `cost` of processor time on a subject holding
    `marker` (a slow search, without a catastrophic pattern)."""

    def __init__(self, pattern: str, marker: str, cost: float) -> None:
        self.rx = re.compile(pattern, re.MULTILINE)
        self.pattern, self.marker, self.cost = pattern, marker, cost
        self.subjects: list[str] = []

    def finditer(self, subject, pos=0):
        self.subjects.append(subject)
        if self.marker in subject:
            spin(self.cost)
        return self.rx.finditer(subject, pos)


class Quiet:
    ticks = 0

    def tick(self) -> None:
        Quiet.ticks += 1


def seg_list(text: str, base: int = 0) -> list:
    return [text, False, False, 0, 0, base, -1]


def test_search_windows_and_stop():
    # a line longer than WINDOW: windows WINDOW_STEP apart; the slow ones are skipped (a
    # strike, the line's start as where), the others searched, every match once
    line = "NEEDLE-1 " + "x" * 1500 + "SLOW" + "y" * 1500 + " NEEDLE-2"
    text = line + "\n"
    # (limits well above a Windows clock tick, 15.6 ms: a fast search may be charged one)
    rx = SlowWhere(r"NEEDLE-\d", "SLOW", 0.1)
    s = contentworker._Search(rx, rx.pattern, 10, False, 0.04, Quiet(), slow_left=10)
    s.segment(0, seg_list(text, 7000), contentworker._line_ranges(text), False)
    slow_windows = sum(1 for sub in rx.subjects if "SLOW" in sub)
    assert s.count == 2 and [x[3][:8] for x in s.samples] == ["NEEDLE-1", "…yyyyyyy"], \
        s.samples
    assert "NEEDLE-2" in s.samples[1][3], s.samples
    assert slow_windows >= 1 and s.slows == slow_windows, (slow_windows, s.slows)
    assert s.strike.startswith("one search of a line took") and s.slow_line == 7000, s.strike
    assert all(len(sub) <= WINDOW + 2 * contentworker.CONTEXT + 2 for sub in rx.subjects)
    assert s.pos == len(text), s.pos
    # out of slow searches for the batch: _GiveUp, how far it got kept in pos
    rx = SlowWhere(r"NEEDLE-\d", "SLOW", 0.1)
    s = contentworker._Search(rx, rx.pattern, 10, False, 0.04, Quiet(), slow_left=1)
    try:
        s.segment(0, seg_list(text), contentworker._line_ranges(text), False)
        raise AssertionError("no give-up")
    except contentworker._GiveUp:
        pass
    assert s.slows == 1 and s.count == 1 and 0 < s.pos < len(line), (s.slows, s.count, s.pos)
    # the probe's `stop`: a search that took longer than it is the last (no strike: under
    # the limit)
    rx = SlowWhere(r"ALARM", "ALARM", 0.1)
    s = contentworker._Search(rx, rx.pattern, 10, False, 5.0, Quiet(), stop=0.04)
    lines = "ALARM 1\n" + "ok\n"
    try:
        s.segment(0, seg_list(lines), contentworker._line_ranges(lines), True)
        raise AssertionError("not stopped")
    except contentworker._GiveUp:
        pass
    assert s.strike == "" and s.slowest >= 0.09 and len(rx.subjects) == 1, \
        (s.strike, s.slowest, rx.subjects)
    print(f"_Search: a {len(line)}-character line in windows, {slow_windows} slow one(s) "
          "skipped with a strike, both needles found; out of slow searches it gives up; "
          "the probe's stop ends it after its slow search  OK")


def test_cpu_s():
    gone = SimpleNamespace(pid=-1, _handle=0)
    assert contentworker._cpu_s(gone) is None
    if sys.platform.startswith("linux"):
        me = SimpleNamespace(pid=os.getpid())
        before = contentworker._cpu_s(me)
        spin(0.1)
        after = contentworker._cpu_s(me)
        assert before is not None and after is not None and after - before >= 0.05, \
            (before, after)
    # the Windows API's answer: kernel and user time in 100 ns units
    import ctypes

    class Kernel32:
        ok = True

        def GetProcessTimes(self, handle, created, exited, kernel, user):
            self.handle = handle.value
            kernel._obj.value = 2_500_000      # 0.25 s
            user._obj.value = 12_500_000       # 1.25 s
            return self.ok

    k32 = Kernel32()
    had = hasattr(ctypes, "windll")
    saved = getattr(ctypes, "windll", None)
    ctypes.windll = SimpleNamespace(kernel32=k32)
    real_sys = contentworker.sys
    contentworker.sys = SimpleNamespace(platform="win32")
    try:
        assert contentworker._cpu_s(SimpleNamespace(_handle=77)) == 1.5 and k32.handle == 77
        k32.ok = False
        assert contentworker._cpu_s(SimpleNamespace(_handle=77)) is None
    finally:
        contentworker.sys = real_sys
        if had:
            ctypes.windll = saved
        else:
            del ctypes.windll
    print("_cpu_s: a process's processor time (/proc here; the Windows API's 100 ns "
          "units), None for one that is gone or when the API refuses  OK")


# ------------------------------------------------------------------ the server's side
class FakeOut:
    def __init__(self) -> None:
        self.q: queue.Queue = queue.Queue()

    def __iter__(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    def close(self) -> None:
        self.q.put(None)


class FakeIn:
    def __init__(self, proc: "FakeProc") -> None:
        self.proc = proc

    def write(self, text: str) -> int:
        if self.proc.broken:
            raise BrokenPipeError(32, "Broken pipe")
        req = json.loads(text)
        self.proc.requests.append(req)
        for line in self.proc.answer(req):
            self.proc.stdout.q.put(line if isinstance(line, BaseException) else line + "\n")
        return len(text)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.proc.exit(0)      # (its input ended: it exits by itself)


class FakeProc:
    """A worker process stand-in: says it is ready (unless `ready` is false) and answers each
    request at once with answer(req), a list of lines."""

    def __init__(self, answer=None, ready=True, stdin=True, broken=False) -> None:
        self.answer = answer or good()
        self.broken = broken
        self.pid, self._handle = -1, 0
        self.stdout = FakeOut()
        self.stdin = FakeIn(self) if stdin else None
        self.stderr = None
        self.returncode = None
        self.requests: list = []
        self.killed = False
        if ready:
            self.stdout.q.put('{"ready": true}\n')

    def exit(self, code: int) -> None:
        if self.returncode is None:
            self.returncode = code
        self.stdout.close()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def kill(self) -> None:
        self.killed = True
        self.exit(-9)


def good(n: int = 1, end: bool = True, **fields):
    """Answers as the process gives them: n matches of each rule, the end marker."""
    def answer(req):
        out = [json.dumps({"k": r[0], "n": n, "s": [[0, 0, 5, "ALARM 1"]] if n else [],
                           "t": 0.001, **fields}) for r in req["rules"]]
        return out + (['{"end": true}'] if end else [])
    return answer


def lines(*items):
    return lambda req: list(items)


@contextlib.contextmanager
def spawning(*makers):
    """workerproc.popen hands out these in turn: a FakeProc maker, or an exception to raise.
    Yields the list of what was started; an unexpected start fails the test."""
    todo, made = list(makers), []

    def popen(cmd, **kw):
        assert cmd == contentworker.worker_command(), cmd
        assert kw.get("text") and kw.get("encoding") == "ascii", kw
        if not todo:
            raise AssertionError("a process started that the test did not expect")
        item = todo.pop(0)
        if isinstance(item, BaseException):
            raise item
        proc = item()
        made.append(proc)
        return proc

    with mock.patch.object(workerproc, "popen", popen):
        yield made
    assert not todo, f"not started: {todo}"


SEGS = Lines().feed([("ALARM 1\n", 1_000)])
RULES = [contentworker.Rule("a", r"ALARM (\d+)")]


def test_start_failures():
    logs: list[str] = []
    w = contentworker.RegexWorker(logs.append)
    w.start_wait = 0.5
    with spawning(OSError(2, "no python here")) as made:
        res = w.run(SEGS, RULES)
        assert res[0].found.total == 0 and res[0].unsearched == len(SEGS[0].text), res
        assert w.skipped == {"a": contentworker.NOT_READY} and w.starts == 0, w.skipped
        res = w.run(SEGS, RULES)   # (within RETRY_S: not tried again, not logged again)
        assert res[0].found.total == 0 and not made
    assert len(logs) == 1 and "could not be started: [Errno 2] no python here" in logs[0] and \
        f"tried again every {contentworker.RETRY_S:g} s" in logs[0], logs
    with mock.patch.object(contentworker, "RETRY_S", 0.0), spawning(FakeProc) as made:
        res = w.run(SEGS, RULES)
        assert res[0].found.total == 1 and res[0].found.samples == [(1_000, "ALARM 1")], res
        assert logs[1:] == ["content rules: the process for regular expressions runs again"], \
            logs
        w.stop()
        assert made[0].returncode == 0 and not made[0].killed, "ended by its input closing"
    # a process that never says it is ready: killed once START_S is up, the failure logged
    logs.clear()
    w = contentworker.RegexWorker(logs.append)
    w.start_wait = 0.05
    with mock.patch.object(contentworker, "START_S", 0.0), \
            spawning(lambda: FakeProc(ready=False)) as made:
        res = w.run(SEGS, RULES)
        assert res[0].found.total == 0 and w.skipped == {"a": contentworker.NOT_READY}
        assert made[0].killed and w._proc is None, "not ready in time: killed"
    assert len(logs) == 1 and "did not start (it said nothing within 0 s)" in logs[0], logs
    # an abort: nothing is started or asked any more, until resume()
    w = contentworker.RegexWorker(lambda msg: None)
    w.abort()
    with spawning():
        assert not w._usable()
        res = w.run(SEGS, RULES)
        assert res[0].found.total == 0 and res[0].unsearched == len(SEGS[0].text), res
    w.resume()
    with spawning(FakeProc):
        assert w.run(SEGS, RULES)[0].found.total == 1
        w.stop()
    print("RegexWorker: a process that can't be started is logged once, not tried again "
          "within RETRY_S, 'runs again' when it is; one never ready is killed after START_S; "
          "an abort starts and asks nothing until resume()  OK")


def test_died_at_start():
    """A process that ends before it is ready counts as one that can't be started: said once
    with its exit status, no new start within RETRY_S, and nobody waits for it."""
    logs: list[str] = []
    w = contentworker.RegexWorker(logs.append)
    w.start_wait = 30.0

    def dies():
        proc = FakeProc(ready=False)
        proc.exit(3)
        return proc

    begun = time.monotonic()
    with spawning(dies) as made:
        for _ in range(3):
            res = w.run(SEGS, RULES)
            assert res[0].found.total == 0 and w.skipped == {"a": contentworker.NOT_READY}
    assert time.monotonic() - begun < 10 and len(made) == 1, (time.monotonic() - begun, made)
    assert len(logs) == 1 and "ended at its start (exit status 3)" in logs[0], logs
    print("RegexWorker: a process that ends before it is ready: logged once with its exit "
          "status, not started again within RETRY_S  OK")


def matches(pattern: str, parts: list[str], pauses: bool = False) -> int:
    """The matches counted of a stream that comes in `parts` (`pauses`: the line so far is
    looked at after each), as the watcher runs the process."""
    feed, touch, total = Lines(), -1, 0
    regex = re.compile(pattern, re.MULTILINE)
    for i, part in enumerate(parts):
        looks = [feed.feed([(part, i + 1)])]
        if pauses and (seg := feed.idle()) is not None:
            looks.append([seg])
        for segs in looks:
            for request_ in contentrules.split(segs, contentworker.PIECE):
                s = contentworker._Search(regex, pattern, 10, False, 10.0, Quiet(), 3, touch)
                for k, g in enumerate(request_):
                    s.segment(k, [g.text, g.cut0, g.cut1, g.skip, g.defer, g.base, g.start0],
                              contentworker._line_ranges(g.text), False)
                total, touch = total + s.count, s.touch
    return total


def test_long_and_paused_lines():
    # a match that runs past its window (a greedy end), wherever it begins, read at once or
    # as it arrives: counted once
    for length in (1025, 1500, 3000, 4097, 9000):
        for at in (0, 1, 500, 511, 512, 1000, 1023, 1024, 2047, 2990, 5000, 8990):
            if at + 10 > length:
                continue
            line = "x" * at + "ERROR" + "y" * (length - at - 5) + "\n"
            for pattern in ("ERROR", "ERROR.*", ".*ERROR.*", "ERROR.*$", r"ERROR\w+"):
                for size in (len(line), 700):
                    parts = [line[i:i + size] for i in range(0, len(line), size)]
                    got = matches(pattern, parts)
                    assert got == 1, (got, pattern, length, at, size)
    # ... a match its window sees, but not the whole line, is none
    assert matches(r"OK[^,]*$", ["OK" + "x" * 2000 + ", degraded\n"]) == 0
    assert matches(r"OK[^,]*$", ["OK" + "x" * 2000 + "\n"]) == 1
    # one that goes on over several windows is one; the others in the line are found too
    assert matches(r"\w+", ["a" * 3000 + " " + "b" * 3000 + " c\n"]) == 3
    assert matches(r"A\d+", ["A" + "1" * 700 + " A2 " + "x" * 900 + " A3\n"]) == 3
    # a stream without line ends: an alarm in it is found (it can't wait for the line's end)
    record = "<STX>" + "r" * 40 + "<ETX>"
    stream = [record] * 200 + ["<STX>ALARM 7<ETX>"] + [record] * 200
    assert matches(r"ALARM.*", stream) == 1
    # a pause in a line: a lookahead that needed what came after it, and a match that grew
    for pattern, parts, want in ((r"panic(?=:)", ["kernel panic", ": oops\n"], 1),
                                 (r"panic(?=:)", ["x" * 2000 + "panic", ": oops\n"], 1),
                                 (r"A.*B", ["AB ", "AB\n"], 1),
                                 (r"TEMP=\d+.*ALARM", ["TEMP=9 ALARM ", "TEMP=8 ALARM\n"], 1),
                                 (r"(?:AB)+", ["ABA", "B\n"], 1),
                                 (r"ERROR \d+", ["ERROR 1 x", " ERROR 2\n", "ERROR 3\n"], 3),
                                 (r".*ERROR.*", ["x" * 900, "x" * 900 + "ERROR", "y" * 3000,
                                                 "z\n"], 1)):
        got = matches(pattern, parts, pauses=True)
        assert got == want, (got, want, pattern)
    print("matches in long lines (a greedy end, wherever it begins, whole or in parts) and "
          "in lines that pause (a lookahead, a match that grows): each once  OK")


def test_compile_in_the_process():
    """An expression that isn't valid or takes too long to compile is the process's to find
    out: said why, and a slow one is a strike each time (compiled once)."""
    code, out = worker([request([["x\n"]], [["k", "("]])])
    assert code == 0 and "unterminated" in out[1]["bad"] and out[1]["n"] == 0, out[1]
    real, calls = re.compile, []

    def slow(pattern, flags=0):
        if pattern == "SLOW":
            calls.append(pattern)
            spin(0.1)
        return real(pattern, flags)

    with mock.patch.object(contentworker, "COMPILE_S", 0.04), \
            mock.patch.object(contentworker.re, "compile", slow):
        code, out = worker([request([["SLOW\n"]], [["k", "SLOW"], ["n", "OW"]], i=TIMER)] * 2)
    assert code == 0 and len(calls) == 1, calls
    for k, n in (out[1:3], out[4:6]):
        assert k["x"].startswith("compiling it took more than") and k["n"] == 0 and \
            k["c"] == 1, k
        assert n["n"] == 1 and n["x"] == "", n
    bad = json.dumps({"k": "a", "n": 0, "s": [], "bad": "no good"})
    w = contentworker.RegexWorker(lambda msg: None)
    with spawning(lambda: FakeProc(lines(bad, '{"end": true}'))):
        w.run(SEGS, RULES)
        w.stop()
    assert w.skipped == {"a": "not a valid regular expression: no good"}, w.skipped
    print("worker_main: an expression that isn't valid says why; one slow to compile is a "
          "strike, compiled once  OK")


def test_process_trouble():
    w = contentworker.RegexWorker(lambda msg: None)
    w.kill_s = 0.2
    # a process that ended between batches: its status kept, a new one started
    with spawning(FakeProc, FakeProc) as made:
        assert w.run(SEGS, RULES)[0].found.total == 1
        made[0].exit(1)
        assert not w.running
        assert w.run(SEGS, RULES)[0].found.total == 1 and w.starts == 2 and w.ended == 1
        w.stop()
    # no stdin, a broken pipe: the process is ended and the request goes to a new one
    for first in (lambda: FakeProc(stdin=False), lambda: FakeProc(broken=True)):
        w = contentworker.RegexWorker(lambda msg: None)
        with spawning(first, FakeProc) as made:
            res = w.run(SEGS, RULES)
            assert res[0].found.total == 1 and w.starts == 2 and not w.skipped, (res, w.skipped)
            assert made[0].returncode is not None and len(made[1].requests) == 1
            w.stop()
    # answers out of step (not JSON, not an object, malformed, another rule's): tried once
    # more in a new process, then skipped with the reason (no strike)
    for bad in ("garbage", "[1, 2]", json.dumps({"k": "a", "n": "many", "s": []}),
                json.dumps({"k": "a", "n": 1, "s": [[0, 0]]}),
                json.dumps({"k": "zz", "n": 1, "s": []})):
        w = contentworker.RegexWorker(lambda msg: None)
        w.kill_s = 0.2
        with spawning(lambda: FakeProc(lines(bad)), lambda: FakeProc(lines(bad))) as made:
            res = w.run(SEGS, RULES)
        assert res[0].found.total == 0 and res[0].strike == "" and \
            w.skipped == {"a": contentworker.OUT_OF_STEP}, (bad, res, w.skipped)
        assert all(p.killed for p in made), "not trusted further"
    # its output fails while it is read: the rule tried again in a new process
    w = contentworker.RegexWorker(lambda msg: None)
    w.kill_s = 0.2
    with spawning(lambda: FakeProc(lines(OSError(5, "I/O error"))), FakeProc) as made:
        res = w.run(SEGS, RULES)
        assert res[0].found.total == 1 and w.starts == 2 and not w.skipped, (res, w.skipped)
        w.stop()
    print("RegexWorker: a process that ended is replaced; no stdin or a broken pipe: the "
          "request goes to a new one; answers out of step (not JSON, not an object, "
          "malformed, another rule's) skipped after one more try; output that fails "
          "while read  OK")


def test_end_marker():
    # the answers came but no end marker: they count, the process is killed (out of step)
    w = contentworker.RegexWorker(lambda msg: None)
    w.kill_s = 0.2
    with spawning(lambda: FakeProc(good(end=False)), FakeProc) as made:
        begun = time.monotonic()
        res = w.run(SEGS, RULES)
        assert res[0].found.total == 1 and made[0].killed and w._proc is None, res
        assert time.monotonic() - begun < 2, "waited kill_s for the end marker, not more"
        assert w.run(SEGS, RULES)[0].found.total == 1 and w.starts == 2
        w.stop()
    # another line in its place: not trusted further either
    w = contentworker.RegexWorker(lambda msg: None)
    with spawning(lambda: FakeProc(lambda req: good(end=False)(req) + ['{"x": 1}'])) as made:
        assert w.run(SEGS, RULES)[0].found.total == 1 and made[0].killed
    # progress lines before it: the process is kept
    w = contentworker.RegexWorker(lambda msg: None)
    with spawning(lambda: FakeProc(lambda req: good(end=False)(req) +
                                   ['{"p": 1}', '{"p": 1}', '{"end": true}'])) as made:
        assert w.run(SEGS, RULES)[0].found.total == 1
        assert not made[0].killed and w.running and w.starts == 1
        w.stop()
    print("RegexWorker: no end marker within kill_s, or another line in its place: the "
          "answers count, the process is killed; progress before it keeps it  OK")


def test_answer_fields_and_batches():
    """What an answer says lands in the Result; a rule's slow searches are counted across
    the requests of one batch: once it is out of them, the rest is not searched for it."""
    w = contentworker.RegexWorker(lambda msg: None)
    strike = contentworker.slow_reason(0.2)
    with spawning(lambda: FakeProc(good(n=4, x=strike, t=0.2, c=1, u=3, e=77, sl=12))):
        res = w.run(SEGS, RULES)[0]
        w.stop()
    assert (res.key, res.found.total, res.slowest, res.strike, res.unsearched, res.touch,
            res.slow_line) == ("a", 4, 0.2, strike, 3, 77, 12), res
    assert res.found.samples == [(1_000, "ALARM 1")], "one sample given: one kept"
    # a batch over PIECE characters goes in two requests
    big = Lines().feed([(("ALARM 1 " + "z" * 60 + "\n") * 400, 5)])   # ~27 KB of lines
    assert len(contentrules.split(big, contentworker.PIECE)) == 2
    second = sum(len(p.text) for p in contentrules.split(big, contentworker.PIECE)[1])
    rules = RULES + [contentworker.Rule("b", "never")]
    for slows, sent_again in ((2, True), (3, False)):
        w = contentworker.RegexWorker(lambda msg: None)

        def answer(req, slows=slows):
            out = []
            for key, _p, _touch, left in req["rules"]:
                hit = key == "a"
                out.append(json.dumps({"k": key, "n": 1 if hit else 0,
                                       "s": [[0, 0, 5, "ALARM 1"]] if hit else [],
                                       "t": 0.2 if hit else 0.0,
                                       "x": strike if hit else "", "c": slows if hit else 0,
                                       "u": 0}))
            return out + ['{"end": true}']

        with spawning(lambda: FakeProc(answer)) as made:
            res = w.run(big, rules)
            w.stop()
        reqs = made[0].requests
        assert [len(r["segs"]) > 0 for r in reqs] == [True, True], len(reqs)
        assert [r[0] for r in reqs[0]["rules"]] == ["a", "b"] and \
            [r[3] for r in reqs[0]["rules"]] == [3, 3], reqs[0]["rules"]
        if sent_again:
            assert [(r[0], r[3]) for r in reqs[1]["rules"]] == [("a", 1), ("b", 3)], \
                "what is left of its slow searches"
            assert res[0].found.total == 2 and res[0].unsearched == 0, res[0]
        else:
            assert [r[0] for r in reqs[1]["rules"]] == ["b"], "out of slow searches: not sent"
            assert res[0].found.total == 1 and res[0].unsearched == second, (res[0], second)
        assert res[1].found.total == 0 and res[1].unsearched == 0, res[1]
    print("RegexWorker: an answer's fields in the Result; a rule's slow searches counted "
          "across a batch's requests, the rest not searched for it once out of them  OK")


def _unavailable(p, patterns, **kw) -> None:
    try:
        p.slow(patterns, **kw)
    except contentworker.ProbeUnavailable:
        return
    raise AssertionError("a verdict without a process")


def test_prober_without_worker():
    """No process runs the test: the probe refuses (ProbeUnavailable), the edit is refused
    with a message that says so (the patterns are not taken untested), and nothing is kept
    for them."""
    contentrules.PROBED.pop("NOPROC(\\d+)", None)
    p = contentworker.Prober()
    p.kill_s = 0.3
    with spawning(OSError(2, "no python here")):
        begun = time.monotonic()
        _unavailable(p, ["NOPROC(\\d+)"])
        assert time.monotonic() - begun < 1
    with spawning(lambda: FakeProc(ready=False)):
        _unavailable(p, ["NOPROC(\\d+)"], budget=0.3)
    assert "NOPROC(\\d+)" not in contentrules.PROBED
    # slow in the first round, and then the process ends and none can be started for the
    # second (how slow): refused, nothing kept
    strike = contentworker.slow_reason(0.15)

    def once(req):
        return good(n=0, t=0.15, x=strike)(req)

    def then_ends():
        proc = FakeProc(once)
        real = proc.answer

        def answer(req):
            out = real(req)
            proc.returncode = 1      # (gone after this answer)
            return out
        proc.answer = answer
        return proc

    with spawning(then_ends, OSError(2, "gone")) as made:
        _unavailable(p, ["NOPROC(\\d+)"])
    assert len(made[0].requests) == 1 and made[0].requests[0]["slow"] is True, made[0].requests
    assert made[0].requests[0]["w"] == contentworker.WARM_S, "the first request warms up"
    assert "NOPROC(\\d+)" not in contentrules.PROBED
    # the edit (the form, the REST API, a cluster peer's save) is refused, its rule named
    from ser2netweb.config import ConfigError, MappingConfig
    from ser2netweb.web.routes import ops
    m = MappingConfig.from_dict({
        "name": "line", "serial": {"port": "/dev/s2n-noproc"},
        # fixed port: never listened on (only the edit's check runs)
        "network": {"bind_ip": "127.0.0.1", "port": 4802},
        "options": {"content_rules": [{"match": "text", "pattern": "ok"},
                                      {"name": "Boot", "match": "regex",
                                       "pattern": "NOPROC(\\d+)"}]}})
    with spawning(OSError(2, "no python here")):
        try:
            asyncio.run(ops.check_content_rules(m))
            raise AssertionError("taken untested")
        except ConfigError as e:
            assert str(e) == ("Content rule 2 (Boot): its regular expression could not be "
                              "tested: the process that tests regular expressions could not "
                              "be started; try again in a moment."), str(e)
    assert "NOPROC(\\d+)" not in contentrules.PROBED
    print("Prober: a worker that can't be started or never gets ready refuses "
          "(ProbeUnavailable; also between its two rounds), nothing kept; the edit is refused "
          "with its rule named  OK")


def main() -> None:
    t0 = time.monotonic()
    test_worker_main_requests()
    test_worker_main_cache_warm_and_ends()
    test_worker_main_strikes()
    test_limit_and_progress()
    test_search_windows_and_stop()
    test_cpu_s()
    test_start_failures()
    test_died_at_start()
    test_long_and_paused_lines()
    test_compile_in_the_process()
    test_process_trouble()
    test_end_marker()
    test_answer_fields_and_batches()
    test_prober_without_worker()
    print(f"\nPASS: the content rules' regex process, both sides ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
