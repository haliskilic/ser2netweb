"""The console's regex worker (ser2netweb/sequences/regexwork.py) and the helpers' process
handling (ser2netweb/workerproc.py): the parts tests/serial/test_console_regex.py can't
reach or measure (a worker process runs without the coverage hook):

  * the worker's side, run in this process: search / fullmatch / probe / compile answer as
    re does (groups, named groups, a group that took no part), an invalid or too large
    pattern, an unknown request, a request line that is no request; the compile limit
    (an over-limit pattern answers "slow" and is not kept); the least recently used
    pattern leaves the cache first; the CPU timer stops a catastrophic search (POSIX) and
    the worker answers the next request; a body over its limit measured after it ends;
  * the server's side when the process misbehaves: it can't be started (not tried again
    for RETRY_S), it ends or says something else before it is ready, it answers garbage,
    its input is gone (no process, a broken or closed pipe); the reader thread when the
    pipe fails;
  * the validation helpers' paths and messages for an invalid, a slow and an unavailable
    expression, and the order they are tried in (a stand-in pool: nothing waits for a time
    limit);
  * workerproc: a helper's environment and folder, stop() of a helper that does not end
    when its input closes (killed after the grace time), kill() of one already gone, the
    Windows job object (kill_job / in_kill_job) against a stand-in kernel32.

Run: python3 tests/serial/test_console_regex_worker.py
"""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import io
import itertools
import json
import os
import queue
import signal
import sys
import tempfile
import threading
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb import workerproc
from ser2netweb.sequences import model, regexwork
from ser2netweb.sequences.model import SequenceError
from ser2netweb.sequences.regexwork import RegexInvalid, RegexTimeout, RegexUnavailable

HAS_TIMER = hasattr(signal, "setitimer") and hasattr(signal, "SIGVTALRM")
SLOW = r"(a+)+b"


def _burn(seconds: float) -> None:
    """Use `seconds` of processor time."""
    end = time.process_time() + seconds
    while time.process_time() < end:
        pass


@contextlib.contextmanager
def _signals_kept():
    """The handlers worker_main changes (SIGINT, SIGTERM, SIGVTALRM) put back after."""
    names = [n for n in ("SIGINT", "SIGTERM", "SIGVTALRM") if hasattr(signal, n)]
    saved = {n: signal.getsignal(getattr(signal, n)) for n in names}
    try:
        yield
    finally:
        if HAS_TIMER:
            signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        for n, handler in saved.items():
            signal.signal(getattr(signal, n), handler)


@contextlib.contextmanager
def _watchdog(seconds: float):
    """Fail (instead of hanging) when a search the CPU timer should stop runs on."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def bark(_signum, _frame):
        raise AssertionError(f"not stopped within {seconds:g} s")

    old = signal.signal(signal.SIGALRM, bark)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _worker(lines: list, **patches) -> tuple[int, list]:
    """worker_main() in this process over `lines` (dicts as JSON, str as they are): its
    exit status and its answers (the ready line first)."""
    text = "".join((json.dumps(x) if isinstance(x, dict) else x) + "\n" for x in lines)
    out = io.StringIO()
    with _signals_kept(), mock.patch.object(sys, "stdin", io.StringIO(text)), \
            contextlib.redirect_stdout(out), \
            contextlib.ExitStack() as stack:
        for name, value in patches.items():
            stack.enter_context(mock.patch.object(regexwork, name, value))
        status = regexwork.worker_main()
        if hasattr(signal, "SIGTERM"):
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN, \
                "a helper leaves SIGTERM to the server"
        assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
        if HAS_TIMER:
            assert signal.getsignal(signal.SIGVTALRM) is regexwork._alarm
    return status, [json.loads(line) for line in out.getvalue().splitlines()]


# ------------------------------------------------------------------ the worker's side
def test_answers():
    """_answer: each request as re answers it; an invalid pattern is an error answer and
    not kept; the values given are converted (a number as the text)."""
    cache: dict = {}
    a = regexwork._answer

    def ask(**req):
        return a({"i": False, **req}, cache)

    assert ask(op="compile", p=r"\d+") == {"ok": True} and list(cache) == [r"\d+"]
    assert ask(op="search", p=r"(?P<k>\w+)=(\d+)", t="x ipaddr=42 y", pos=2) == \
        {"m": [2, 11, ["ipaddr", "42"], {"k": "ipaddr"}]}
    assert ask(op="search", p=r"(?P<k>\w+)=(\d+)", t="x ipaddr=42 y", pos=5) == \
        {"m": [5, 11, ["ddr", "42"], {"k": "ddr"}]}
    assert ask(op="search", p="a", t="ba", pos=None) == {"m": [1, 2, [], {}]}
    assert ask(op="search", p="z", t="abc") == {"m": None}
    assert ask(op="search", p="(x)?b", t="b") == {"m": [0, 1, [None], {}]}, "no part: None"
    assert ask(op="fullmatch", p=r"\d+", t="123") == {"m": True}
    assert ask(op="fullmatch", p=r"\d+", t="12a") == {"m": False}
    assert ask(op="fullmatch", p=r"\d+", t=42) == {"m": True}, "a number is matched as text"
    assert ask(op="probe", p="=> $", probes=list(regexwork.PROBES)) == {"ok": True}
    assert ask(op="probe", p="x") == {"ok": True}, "no probes: nothing to try"
    assert ask(op="nope", p="x") == {"err": "unknown request 'nope'"}
    for bad, words in (("(", "missing )"), ("(?P<n>a)(?P<n>b)", "redefinition"),
                       ("a{99999999999999999999}", "too large")):
        out = ask(op="search", p=bad, t="x")
        assert set(out) == {"err"} and words in out["err"], (bad, out)
        assert bad not in cache, f"{bad!r}: an invalid pattern is not kept"
    try:
        ask(op="search", p="x")
        raise AssertionError("a search without its text")
    except KeyError:
        pass       # (worker_main answers it as a bad request)
    print("_answer: search (groups, named, pos, no part), fullmatch, probe, compile, an "
          "invalid / too large pattern (not kept), an unknown request  OK")


def test_cache_lru():
    """The worker keeps CACHE compiled patterns: the least recently used goes first, and a
    pattern used again is the most recent."""
    cache: dict = {}
    with mock.patch.object(regexwork, "CACHE", 3):
        for p in ("a", "b", "c"):
            regexwork._answer({"op": "compile", "p": p, "i": False}, cache)
        assert list(cache) == ["a", "b", "c"]
        compiled_a = cache["a"]
        regexwork._answer({"op": "fullmatch", "p": "a", "t": "a", "i": False}, cache)
        assert list(cache) == ["b", "c", "a"] and cache["a"] is compiled_a, "a reused, kept"
        regexwork._answer({"op": "compile", "p": "d", "i": False}, cache)
        assert list(cache) == ["c", "a", "d"], list(cache)
        for p in ("e", "f", "g", "h"):
            regexwork._answer({"op": "compile", "p": p, "i": False}, cache)
        assert list(cache) == ["f", "g", "h"], list(cache)
    print("cache: at most CACHE patterns, the least recently used dropped first  OK")


def test_limit_measured():
    """_limit without the timer: a body over its processor time raises _Slow when it
    ends; one within it, nothing; an error in the body passes through."""
    with regexwork._limit(False, 30.0):
        _burn(0.001)
    try:
        with regexwork._limit(False, 0.005):
            _burn(0.03)
        raise AssertionError("over its limit, not noticed")
    except regexwork._Slow:
        pass
    try:
        with regexwork._limit(True, 30.0):
            raise ValueError("inside")
    except ValueError as e:
        assert str(e) == "inside"
    if HAS_TIMER:
        assert signal.getitimer(signal.ITIMER_VIRTUAL) == (0.0, 0.0), "the timer is left set"
    print("_limit: a body over its processor time is slow when it ends; the timer is "
          "cleared after an error  OK")


def test_limit_timer():
    """POSIX: the CPU timer stops a catastrophic search after its limit (re looks for
    signals while it matches), and is cleared after."""
    if not HAS_TIMER:
        print("SKIP: no CPU timer (setitimer / SIGVTALRM) here: Windows measures after")
        return
    import re
    rx = re.compile(SLOW)
    with _signals_kept(), _watchdog(20):
        signal.signal(signal.SIGVTALRM, regexwork._alarm)
        cpu0, t0 = time.process_time(), time.monotonic()
        try:
            with regexwork._limit(True, 0.05):
                rx.search("a" * 40 + "!")
            raise AssertionError("a catastrophic search ran to its end")
        except regexwork._Slow:
            pass
        used, took = time.process_time() - cpu0, time.monotonic() - t0
        assert signal.getitimer(signal.ITIMER_VIRTUAL) == (0.0, 0.0)
    assert used < 1.0, f"stopped after {used:.2f} s of processor time"
    print(f"_limit: the CPU timer stopped (a+)+b after {used * 1000:.0f} ms of processor "
          f"time ({took * 1000:.0f} ms)  OK")


def test_worker_main():
    """worker_main: ready first, one answer a line in order, a line that is no request
    answered as a bad one (the worker goes on), 0 when its input ends; SIGINT / SIGTERM
    ignored (the server stops it)."""
    status, out = _worker([
        {"op": "compile", "p": r"\d+", "i": False},
        {"op": "search", "p": r"(\d+)", "t": "ab 12", "i": False},
        "{this is no JSON",
        {"op": "search", "t": "x", "i": False},
        {"op": "search", "p": "x", "t": "x", "pos": "far", "i": False},
        "[1, 2]",
        {"op": "fullmatch", "p": "(", "t": "(", "i": False},
        {"op": "fullmatch", "p": r"\d+", "t": "7", "i": False}])
    assert status == 0
    assert out[0] == {"ready": True}, out[0]
    assert out[1] == {"ok": True} and out[2] == {"m": [3, 5, ["12"], {}]}, out[1:3]
    for i, words in ((3, "bad request"), (4, "bad request: 'p'"), (5, "bad request"),
                     (6, "bad request")):
        assert set(out[i]) == {"err"} and out[i]["err"].startswith(words), (i, out[i])
    assert "missing )" in out[7]["err"] and out[8] == {"m": True}, out[7:]
    assert len(out) == 9, out
    print("worker_main: ready, answers in order, bad lines answered (it goes on), exit 0 "
          "at the end of its input, stop signals ignored  OK")


def test_worker_main_slow():
    """A pattern over the compile limit answers "slow" and is not kept (asked again, it
    is compiled again); POSIX: a catastrophic search stopped by the timer answers "slow"
    and the worker answers the next request."""
    status, out = _worker([{"op": "compile", "p": "abc", "i": False},
                           {"op": "fullmatch", "p": "abc", "t": "abc", "i": False}],
                          COMPILE_S=-1.0)
    assert status == 0 and out[1:] == [{"slow": True}, {"slow": True}], out
    if not HAS_TIMER:
        print("worker_main: over the compile limit answers slow, not kept  OK")
        print("SKIP: the CPU timer part (no setitimer here)")
        return
    with _watchdog(20):
        t0 = time.monotonic()
        status, out = _worker([{"op": "search", "p": SLOW, "t": "a" * 40 + "!"},
                               {"op": "search", "p": SLOW, "t": "aab"}])
        took = time.monotonic() - t0
    assert status == 0 and out[1] == {"slow": True}, out
    assert out[2] == {"m": [0, 3, ["aa"], {}]}, out[2]
    print(f"worker_main: over the compile limit answers slow, not kept; a catastrophic "
          f"search stopped by the timer ({took:.2f} s), the next one answered  OK")


# ------------------------------------------------------------------ the server's side
class FakeProc:
    """A process whose stdin is given (None: no pipe); it ends when it is waited for."""

    def __init__(self, stdin=None, stdout=None):
        self.stdin, self.stdout, self.stderr = stdin, stdout, None
        self.returncode = None
        self.waited = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        self.waited = True
        self.returncode = 0
        return 0

    def kill(self):
        self.returncode = -9


class BrokenPipe:
    closed = False

    def write(self, _text):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        pass

    def close(self):
        self.closed = True


def _refused(p: regexwork._Proc, words: str) -> str:
    try:
        p.request({"op": "compile", "p": "x"})
    except RegexUnavailable as e:
        assert words in str(e), (words, str(e))
        return str(e)
    raise AssertionError(f"answered, expected: {words}")


def test_start_failures():
    """A process that can't be started, ends before it is ready, or says something else:
    RegexUnavailable, and no new start for RETRY_S (then one again)."""
    started = []
    real_popen = workerproc.popen

    def spy(cmd, **kw):
        started.append(cmd[-1])
        return real_popen(cmd, **kw)

    def refuse(cmd, **kw):
        started.append(cmd[-1])
        raise OSError(2, "no such program")

    with mock.patch.object(workerproc, "popen", refuse):
        p = regexwork._Proc("tests._regex_worker:quits")
        msg = _refused(p, "could not be started: ")
        assert "no such program" in msg and started == ["tests._regex_worker:quits"], msg
        _refused(p, "could not be started a moment ago")
        assert len(started) == 1, "started again within RETRY_S"
    started.clear()
    with mock.patch.object(workerproc, "popen", spy):
        for target in ("quits", "not_ready"):
            p = regexwork._Proc(f"tests._regex_worker:{target}")
            proc_seen = []
            real_kill = workerproc.kill
            with mock.patch.object(workerproc, "kill",
                                   lambda proc: proc_seen.append(proc) or real_kill(proc)):
                msg = _refused(p, "did not start within")
            assert p.starts == 0 and p._proc is None and not p.running, target
            assert len(proc_seen) == 1 and proc_seen[0].returncode is not None, \
                f"{target}: the process is ended and waited for"
            _refused(p, "a moment ago")
            assert len(started) == 1, (target, started)
            with mock.patch.object(regexwork, "RETRY_S", 0.0):
                _refused(p, "did not start within")
            assert len(started) == 2, f"{target}: tried again after RETRY_S"
            started.clear()
    print("start: a program that can't be started, a process that ends or is not ready: "
          "RegexUnavailable, no new start for RETRY_S  OK")


def test_held_up():
    """No answer in time from a process that hardly used the processor: the machine held it
    up. It gets HELD_UP_S, and is then unavailable, never "too slow"; one that worked all the
    time is too slow after KILL_S."""
    class Proc(FakeProc):
        def __init__(self):
            super().__init__(stdin=io.StringIO())

        def wait(self, timeout=None):
            return self.returncode

    def ask(cpu, answer_after=None):
        p, proc = regexwork._Proc("x:y"), Proc()
        p._proc = proc
        used = iter(cpu)
        timer = None
        if answer_after is not None:
            timer = threading.Timer(answer_after, p._lines.put, ['{"m": null}'])
            timer.start()
        with mock.patch.object(regexwork, "_cpu_s", lambda _proc: next(used)), \
                mock.patch.object(regexwork, "KILL_S", 0.05), \
                mock.patch.object(regexwork, "HELD_UP_S", 0.6 if timer is None else 20.0):
            try:
                return p.request({"op": "search", "p": "=> $", "t": "x"})
            finally:
                if timer is not None:
                    timer.join()

    assert ask(itertools.repeat(1.0), answer_after=0.3) == {"m": None}, "answered late"
    for cpu, exc in ((itertools.repeat(1.0), RegexUnavailable),
                     (itertools.count(1.0, 1.0), RegexTimeout),
                     (itertools.repeat(None), RegexTimeout)):
        try:
            ask(cpu)
            raise AssertionError("answered")
        except (RegexUnavailable, RegexTimeout) as e:
            assert type(e) is exc, (exc, e)
            assert exc is RegexTimeout or "the machine held it up" in str(e), e
    print("a worker held up by the machine: waited for longer, then unavailable; one that "
          "keeps the processor busy: too slow  OK")


def test_garbage_and_dead_input():
    """A process that answers garbage is stopped (it ends by its input closing) and a new
    one started at the next request; an input pipe that is gone (none, broken, closed):
    RegexUnavailable "ended", the process stopped."""
    p = regexwork._Proc("tests._regex_worker:garbage")
    try:
        _refused(p, "its process answered garbage")
        assert p._proc is None and p.starts == 1
        _refused(p, "its process answered garbage")
        assert p.starts == 2, "started afresh after garbage"
    finally:
        p.stop()
    for stdin in (None, BrokenPipe(), io.StringIO()):
        if isinstance(stdin, io.StringIO):
            stdin.close()
        fake = FakeProc(stdin)
        q = regexwork._Proc("unused:never")
        q._proc = fake
        assert q.running
        _refused(q, "its process ended")
        assert q._proc is None and fake.waited, "the process was stopped and waited for"
        assert stdin is None or stdin.closed, "its pipe closed"
    print("garbage: stopped, started afresh next time; no / broken / closed input pipe: "
          "'its process ended', stopped  OK")


def test_reader():
    """_read: every line in order, then None; a pipe that fails ends with None too."""
    class Failing:
        def __iter__(self):
            yield "one\n"
            raise OSError(5, "I/O error")

    for stdout, want in ((io.StringIO("a\nb\n"), ["a\n", "b\n", None]),
                         (Failing(), ["one\n", None]), (None, [None])):
        q: queue.Queue = queue.Queue()
        regexwork._read(FakeProc(stdout=stdout), q)
        got = []
        while not q.empty():
            got.append(q.get_nowait())
        assert got == want, (want, got)
    print("reader: lines in order then None (also after an error or without a pipe)  OK")


# ------------------------------------------------------------------ validation
class StandInPool:
    """A pool that answers from tables (no process): `fail` pattern -> exception,
    `match` pattern -> fullmatch answer; every call recorded."""

    def __init__(self, fail=None, match=None):
        self.fail, self.match = fail or {}, match or {}
        self.calls: list[tuple[str, str]] = []

    def _maybe_fail(self, op, pattern):
        self.calls.append((op, pattern))
        if pattern in self.fail:
            raise self.fail[pattern]

    async def fullmatch(self, pattern, text):
        self._maybe_fail("fullmatch", pattern)
        return self.match.get(pattern, True)

    async def compile(self, pattern):
        self._maybe_fail("compile", pattern)

    async def probe(self, pattern):
        self._maybe_fail("probe", pattern)


SEQ = {"name": "v", "params": [{"name": "a", "pattern": "a+", "default": "aa"},
                               {"name": "b", "pattern": "b+"}],
       "errors": [{"regex": "ERR.*"}, {"text": "Unknown"}],
       "steps": [{"type": "wait", "regex": "ip={a}"}, {"type": "send", "text": "{b}"}]}


def _error(coro) -> SequenceError:
    try:
        asyncio.run(coro)
    except SequenceError as e:
        return e
    raise AssertionError("accepted")


def test_validation_messages():
    """check_params / check_regexes / probe_sequence: an invalid pattern names where it
    is (a parameter's pattern by its index), a slow one says so with the limit, an
    unavailable worker says it can't check now; everything is tried in order."""
    seq = model.parse_sequence(SEQ)
    values = {"a": "aa", "b": "bb"}
    cases = [(RegexInvalid("bad escape"), "params[1].pattern",
              "is not a valid regular expression: bad escape"),
             (RegexTimeout("over"), "params.b", "is too slow"),
             (RegexUnavailable("ended"), "params.b",
              "regular expressions can't be checked now: ended")]
    for exc, path, words in cases:
        e = _error(regexwork.check_params(seq, values, pool=StandInPool({"b+": exc})))
        assert e.path == path and words in e.message, (path, e)
    e = _error(regexwork.check_params(seq, values, pool=StandInPool(match={"b+": False})))
    assert e.path == "params.b" and e.message == "does not match the pattern b+", e
    pool = StandInPool()
    asyncio.run(regexwork.check_params(seq, values, path="vals", pool=pool))
    assert pool.calls == [("fullmatch", "a+"), ("fullmatch", "b+")], pool.calls
    e = _error(regexwork.check_params(seq, values, path="vals",
                                      pool=StandInPool(match={"a+": False})))
    assert e.path == "vals.a", e
    for check, op in ((regexwork.check_regexes, "compile"),
                      (regexwork.probe_sequence, "probe")):
        for exc, words in ((RegexInvalid("nothing to repeat"),
                            "is not a valid regular expression: nothing to repeat"),
                           (RegexTimeout("over"), "the regular expression ERR.* is too slow "
                                                  "(it took more than 100 ms"),
                           (RegexUnavailable("could not be started"),
                            "regular expressions can't be checked now: could not be "
                            "started")):
            e = _error(check(seq, pool=StandInPool({"ERR.*": exc})))
            assert e.path == "errors[0].regex" and words in e.message, (check, e)
        pool = StandInPool()
        asyncio.run(check(seq, pool=pool))
        want = [(op, "a+"), (op, "b+"), (op, "ip=x"), (op, "ERR.*")]
        if check is regexwork.probe_sequence:   # (then the defaults against their patterns)
            want.append(("fullmatch", "a+"))
        assert pool.calls == want, (check, pool.calls)
    e = _error(regexwork.probe_sequence(seq, pool=StandInPool(match={"a+": False})))
    assert e.path == "params.a" and "does not match" in e.message, e
    print("validation: invalid (at its parameter's index) / slow / unavailable messages and "
          "paths, the order checked, defaults against their patterns  OK")


# ------------------------------------------------------------------ workerproc
def test_popen_environment():
    """A helper starts in the temp folder with the bare environment (nothing of the
    server's: a token in it does not reach the helper)."""
    probe = ("import json, os, sys; sys.stdout.write(json.dumps([os.getcwd(), "
             "sorted(os.environ)]))")
    with mock.patch.dict(os.environ, {"SER2NETWEB_TEST_SECRET": "do-not-pass",
                                      "PATH": os.environ.get("PATH", "")}):
        proc = workerproc.popen([sys.executable, "-c", probe], text=True)
        out, _err = proc.communicate(timeout=60)
    cwd, names = json.loads(out)
    def norm(p):
        return os.path.normcase(os.path.realpath(p))

    assert norm(cwd) == norm(tempfile.gettempdir()), (cwd, tempfile.gettempdir())
    assert "SER2NETWEB_TEST_SECRET" not in names and "PATH" in names, names
    if sys.platform != "win32":
        # (under tests/coverage_run.py its .pth line sets the coverage variables in the
        # helper itself: they are not the server's)
        cov = {"COVERAGE_PROCESS_START", "SER2NETWEB_COV_DATA"}
        extra = set(names) - set(workerproc.KEEP) - (cov if "SER2NETWEB_COV_DATA" in os.environ
                                                     else set())
        assert not extra, extra
    assert proc.returncode == 0
    print("popen: the temp folder, a bare environment (the server's variables stay)  OK")


def test_stop_and_kill():
    """stop(): a helper that ends when its input closes exits 0; one that doesn't is
    killed after the grace time; either way its pipes are closed. kill() of a helper
    already gone is quiet."""
    reads = workerproc.popen([sys.executable, "-c", "import sys; sys.stdin.read()"])
    workerproc.stop(reads, grace=30)
    assert reads.returncode == 0 and reads.stdin.closed and reads.stdout.closed
    stubborn = workerproc.popen([sys.executable, "-c", "import time; time.sleep(60)"])
    t0 = time.monotonic()
    workerproc.stop(stubborn, grace=0.3)
    took = time.monotonic() - t0
    assert stubborn.returncode not in (None, 0), stubborn.returncode
    if sys.platform != "win32":
        assert stubborn.returncode == -signal.SIGKILL, stubborn.returncode
    assert 0.25 <= took < 10, took
    assert stubborn.stdin.closed and stubborn.stdout.closed
    workerproc.kill(stubborn)          # (gone already: nothing raised)
    workerproc.stop(stubborn)          # (ended: only its pipes, closed already)
    assert stubborn.returncode not in (None, 0)
    print(f"stop: exit 0 when the input closes; a helper that ignores it killed after the "
          f"grace time ({took:.2f} s); kill / stop of one gone are quiet  OK")


class _Fn:
    """A kernel32 function: its calls recorded, restype / argtypes settable."""

    def __init__(self, impl):
        self.impl = impl
        self.calls: list[tuple] = []

    def __call__(self, *args):
        self.calls.append(args)
        return self.impl(*args)


class FakeKernel32:
    def __init__(self, handle=0x1234, set_ok=True, assign_ok=True):
        self.info = None
        self.CreateJobObjectW = _Fn(lambda _attrs, _name: handle)
        self.SetInformationJobObject = _Fn(self._set)
        self.CloseHandle = _Fn(lambda _h: True)
        self.AssignProcessToJobObject = _Fn(lambda _job, _h: assign_ok)
        self._set_ok = set_ok

    def _set(self, handle, info_class, ref, size):
        self.info = (handle, info_class, ref._obj, size)
        return self._set_ok


@contextlib.contextmanager
def _windows(k32: FakeKernel32):
    loaded = []

    def windll(name, use_last_error=False):
        loaded.append((name, use_last_error))
        return k32

    saved = workerproc._job
    workerproc._job = None
    try:
        with mock.patch.object(sys, "platform", "win32"), \
                mock.patch.object(ctypes, "WinDLL", windll, create=True):
            yield loaded
    finally:
        workerproc._job = saved


def test_kill_job():
    """The Windows job object, against a stand-in kernel32: made once with
    KILL_ON_JOB_CLOSE, kept; a failed CreateJobObject or SetInformationJobObject gives 0
    (the handle closed), also remembered; a helper is assigned by its handle. Elsewhere
    neither does anything."""
    if sys.platform != "win32":
        assert workerproc.kill_job() == 0
        assert workerproc.in_kill_job(FakeProc()) is False
    try:
        from ctypes import wintypes  # noqa: F401  (kill_job imports it)
    except (ImportError, ValueError) as e:
        print(f"SKIP: ctypes.wintypes can't be imported here ({e})")
        return
    k32 = FakeKernel32()
    with _windows(k32) as loaded:
        job = workerproc.kill_job()
        assert job == 0x1234 and loaded == [("kernel32", True)], (job, loaded)
        handle, info_class, info, size = k32.info
        assert handle == 0x1234 and info_class == workerproc.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION
        assert info.BasicLimitInformation.LimitFlags == 0x2000 and size == ctypes.sizeof(info)
        assert workerproc.kill_job() == 0x1234 and len(k32.CreateJobObjectW.calls) == 1, \
            "made once"
        proc = FakeProc()
        assert workerproc.in_kill_job(proc) is False, "a process without a handle"
        assert not k32.AssignProcessToJobObject.calls
        proc._handle = 77
        assert workerproc.in_kill_job(proc) is True
        assert k32.AssignProcessToJobObject.calls == [(0x1234, 77)]
    k32 = FakeKernel32(assign_ok=False)
    with _windows(k32):
        proc = FakeProc()
        proc._handle = 78
        assert workerproc.in_kill_job(proc) is False, "a job of the server's that allows none"
    k32 = FakeKernel32(handle=0)
    with _windows(k32):
        assert workerproc.kill_job() == 0 and workerproc.kill_job() == 0
        assert len(k32.CreateJobObjectW.calls) == 1 and not k32.CloseHandle.calls
        proc = FakeProc()
        proc._handle = 79
        assert workerproc.in_kill_job(proc) is False and not k32.AssignProcessToJobObject.calls
    k32 = FakeKernel32(set_ok=False)
    with _windows(k32):
        assert workerproc.kill_job() == 0
        assert k32.CloseHandle.calls == [(0x1234,)], "the job's handle closed"
        assert workerproc.kill_job() == 0 and len(k32.CreateJobObjectW.calls) == 1
    print("kill_job / in_kill_job (stand-in kernel32): KILL_ON_JOB_CLOSE, made once, "
          "failures give 0 and close the handle, a helper assigned by its handle  OK")


def main() -> None:
    test_answers()
    test_cache_lru()
    test_limit_measured()
    test_limit_timer()
    test_worker_main()
    test_worker_main_slow()
    test_start_failures()
    test_held_up()
    test_garbage_and_dead_input()
    test_reader()
    test_validation_messages()
    test_popen_environment()
    test_stop_and_kill()
    test_kill_job()
    print("\nPASS: the console's regex worker and process handling")


if __name__ == "__main__":
    main()
