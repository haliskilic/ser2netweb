"""The console's regular expressions run in a worker process with a time limit
(ser2netweb/sequences/regexwork.py), never in the server process:

  * search / fullmatch / probe answer as re does (groups, named groups, an invalid pattern);
  * a catastrophic expression is stopped (the CPU timer, or — where it can't stop it — the
    process is killed after KILL_S and started afresh) and reported as too slow, while the
    event loop keeps running;
  * a parameter's pattern is checked in the worker (a slow one, a value that doesn't match),
    a sequence's expressions are tried before it is saved (a slow parameter pattern, wait
    regex or error regex is refused);
  * a wait with a costly expression on a device's output fails its step (reason "regex")
    without holding up the event loop; parsing and listing an item never runs its patterns
    (the event loop is not held up by one stored with a catastrophic pattern);
  * the server never compiles a user's expression: parsing, listing and compiling a
    sequence leave its patterns as text; the worker compiles them (an invalid one is
    refused at a preview or run, and fails its step at run time with reason "regex");
  * a worker process that ends is reported as such (RegexUnavailable, reason
    "regex_unavailable"), not as a slow expression; stopping the pool lets the processes
    end by themselves (their input closed), not killed;
  * requests wait as futures on the pool's own threads: many in flight don't hold up the
    server's default executor, and those whose caller gave up before their turn are dropped;
  * a wait whose match is longer than REGEX_OVERLAP and came in pieces is found by the last
    look when its time is up;
  * a frozen build's worker command line and environment (the bootloader's variables kept,
    nothing else of the server's), and cli.main handing --console-regex-worker to it.

Run: python3 tests/serial/test_console_regex.py
"""
from __future__ import annotations

import asyncio
import os
import re
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb import workerproc
from ser2netweb.sequences import engine, library, model, regexwork
from ser2netweb.sequences.model import SequenceError
from ser2netweb.sequences.regexwork import RegexInvalid, RegexTimeout, RegexUnavailable

SLOW = r"(a+)+b"
SLOW_TEXT = "a" * 34 + "!"


class Ticker:
    """How long the event loop was away at most while it ran."""

    def __init__(self) -> None:
        self.worst = 0.0
        self._task = None

    async def _tick(self) -> None:
        loop = asyncio.get_running_loop()
        last = loop.time()
        while True:
            await asyncio.sleep(0.01)
            now = loop.time()
            self.worst = max(self.worst, now - last - 0.01)
            last = now

    def __enter__(self) -> "Ticker":
        self._task = asyncio.ensure_future(self._tick())
        return self

    def __exit__(self, *exc) -> None:
        self._task.cancel()


async def _basics(pool):
    m = await pool.search(r"(?P<k>\w+)=(\d+)", "x ipaddr=42 y", 2)
    assert m == (2, 11, ("ipaddr", "42"), {"k": "ipaddr"}), m
    assert await pool.search(r"nope", "abc") is None
    assert await pool.fullmatch(r"\d+", "123") and not await pool.fullmatch(r"\d+", "12a")
    await pool.probe(r"=> $")
    try:
        await pool.search("(", "x")
        raise AssertionError("an invalid pattern")
    except RegexInvalid:
        pass
    print("worker: search (groups, named), fullmatch, probe, an invalid pattern  OK")


async def _slow(pool, interrupt: bool):
    for p in pool.procs:
        p.interrupt = interrupt
    starts = sum(p.starts for p in pool.procs)
    with Ticker() as t:
        t0 = time.monotonic()
        try:
            await pool.search(SLOW, SLOW_TEXT)
            raise AssertionError("not stopped")
        except RegexTimeout:
            took = time.monotonic() - t0
        await asyncio.sleep(0.05)
    assert took < regexwork.KILL_S + 1.5, took
    assert t.worst < 0.25, f"the event loop was held up {t.worst:.2f} s"
    # the worker still answers (killed and started afresh when the timer could not stop it)
    assert await pool.fullmatch(r"\d+", "7")
    if not interrupt:
        assert sum(p.starts for p in pool.procs) > starts, "a stuck process is started afresh"
    for p in pool.procs:
        p.interrupt = True
    how = "the CPU timer" if interrupt else "a kill after KILL_S"
    print(f"worker: a catastrophic pattern stopped by {how} in {took:.2f} s, the event loop "
          f"away at most {t.worst * 1000:.0f} ms, the worker answers after  OK")


async def _validation(pool):
    seq = model.parse_sequence({"name": "p", "params": [
        {"name": "slow", "pattern": SLOW}, {"name": "ip", "pattern": r"10\.\d+\.\d+\.\d+"}],
        "steps": [{"type": "send", "text": "{slow} {ip}"}]})
    values = model.resolve_params(seq, {"slow": SLOW_TEXT, "ip": "10.1.2.3"})
    with Ticker() as t:
        try:
            await regexwork.check_params(seq, values, pool=pool)
            raise AssertionError("a slow pattern accepted")
        except SequenceError as e:
            assert e.path == "params.slow" and "too slow" in e.message, e
    assert t.worst < 0.25, t.worst
    try:
        await regexwork.check_params(seq, {"slow": "aab", "ip": "11.1.2.3"}, pool=pool)
        raise AssertionError("a value that doesn't match")
    except SequenceError as e:
        assert e.path == "params.ip" and "does not match" in e.message, e
    await regexwork.check_params(seq, {"slow": "aab", "ip": "10.0.0.1"}, pool=pool)
    # probing before a sequence is saved: slow expressions refused, sane ones kept
    for raw, where in (
            ({"params": [{"name": "x", "pattern": SLOW}],
              "steps": [{"type": "send", "text": "{x}"}]}, "params[0].pattern"),
            ({"steps": [{"type": "wait", "regex": r"(\w+\s?)+=> $"}]}, "steps[0].regex"),
            ({"errors": [{"regex": r"(a|a)+$"}], "steps": [{"type": "delay", "seconds": 0}]},
             "errors[0].regex")):
        seq = model.parse_sequence({"name": "s", **raw})
        try:
            await regexwork.probe_sequence(seq, pool=pool)
            raise AssertionError(f"{where} accepted")
        except SequenceError as e:
            assert e.path == where and "too slow" in e.message, (where, e)
    good = model.parse_sequence({"name": "g", "errors": [{"regex": "## Error.*"}],
                                 "params": [{"name": "ip", "kind": "ipv4",
                                             "pattern": r"10\..*", "default": "10.0.0.9"}],
                                 "steps": [{"type": "wait", "regex": r"(?m)^ipaddr={ip}\r?$"}]})
    await regexwork.probe_sequence(good, pool=pool)
    bad_default = model.parse_sequence({"name": "d", "params": [
        {"name": "ip", "pattern": r"10\..*", "default": "192.168.0.1"}],
        "steps": [{"type": "send", "text": "{ip}"}]})
    try:
        await regexwork.probe_sequence(bad_default, pool=pool)
        raise AssertionError("a default its pattern refuses")
    except SequenceError as e:
        assert e.path == "params.ip", e
    print("validation: parameter patterns in the worker (slow, not matching); slow parameter "
          "patterns, wait and error regexes refused before saving  OK")


class Chatty:
    """A device that keeps printing words, never a prompt."""

    def __init__(self, inbox):
        self.inbox = inbox

    async def write(self, data):
        self.inbox.feed(("word " * 30).encode())

    async def send_break(self):
        pass


async def _engine_wait(pool):
    seq = model.parse_sequence({"name": "w", "steps": [
        {"type": "send", "text": "go"},
        {"type": "wait", "regex": r"(\w+\s?)+=> $", "timeout_s": 10}]})
    inbox = engine.Inbox()
    s = engine.Session(Chatty(inbox), inbox, regex_pool=pool)
    with Ticker() as t:
        t0 = time.monotonic()
        res = await engine.SequenceRun(s, model.compile_sequence(seq, {})).run()
    assert res.state == "failed" and res.reason == "regex" and res.step == 1, res.to_dict()
    assert "took longer than" in res.detail and time.monotonic() - t0 < 5, res.detail
    assert t.worst < 0.25, t.worst
    # a sane regex still matches, looking again as more comes (not over everything kept)
    seq = model.parse_sequence({"name": "ok", "steps": [
        {"type": "wait", "regex": r"ready (\d+)", "timeout_s": 5}]})
    inbox = engine.Inbox()
    s = engine.Session(Chatty(inbox), inbox, regex_pool=pool)
    run = asyncio.ensure_future(engine.SequenceRun(s, model.compile_sequence(seq, {})).run())
    for _ in range(20):
        inbox.feed(b"noise " * 200)
        await asyncio.sleep(0.01)
    inbox.feed(b"ready 42\n")
    res = await asyncio.wait_for(run, 10)
    assert res.state == "done", res.to_dict()
    print(f"engine: a costly wait regex fails its step (reason regex) in "
          f"{time.monotonic() - t0:.1f} s, the event loop away at most {t.worst * 1000:.0f} ms; "
          "a sane one matches as the output grows  OK")


def test_no_regex_on_the_loop():
    """Parsing, listing and compiling an item never compiles or runs its patterns in this
    process: an item stored with a catastrophic parameter pattern and default, and one
    with many long distinct expressions, are cheap to list."""
    item = {"kind": "sequence", "name": "x", "id": "0123456789abcdef",
            "params": [{"name": "p", "pattern": SLOW, "default": SLOW_TEXT}],
            "steps": [{"type": "send", "text": "{p}"}]}
    long_ones = [f"(?:x{i}" + "[ab]c?" * 600 + ")" for i in range(15)]   # ~3600 chars each
    big = {"kind": "sequence", "name": "big", "id": "fedcba9876543210",
           "errors": [{"regex": r} for r in long_ones[:5]],
           "steps": [{"type": "wait", "regex": r} for r in long_ones[5:]]}
    seen: list[str] = []
    real = re._compile

    def spy(pattern, flags):
        seen.append(pattern if isinstance(pattern, str) else "")
        return real(pattern, flags)

    re._compile = spy
    try:
        t0 = time.monotonic()
        for it in (item, big):
            library.clean_item(it)
            seq = model.parse_sequence(it)
            model.compile_sequence(seq, model.resolve_params(seq, {}))
            model.compile_errors(seq)
            view = library.view(it, "shared")
            assert "problem" not in view, view
        took = time.monotonic() - t0
    finally:
        re._compile = real
    users = {SLOW, *long_ones}
    assert not users & set(seen), "a user's expression was compiled in the server process"
    assert took < 0.5, took
    # the total of a sequence's expressions is limited
    try:
        model.parse_sequence({"name": "huge", "steps": [{"type": "wait", "regex": "a" * 4000}]
                              * (model.REGEX_TOTAL_MAX // 4000 + 1)})
        raise AssertionError("over REGEX_TOTAL_MAX")
    except SequenceError as e:
        assert e.path == "sequence", e
    print(f"parse, compile and list items with a catastrophic pattern and 54 KB of long "
          f"expressions: {took * 1000:.0f} ms, none compiled in the server process  OK")


def test_frozen_worker_command():
    """A frozen build starts a helper as `<executable> <its argument>` with the bootloader's
    variables kept (it runs from the server's unpacked bundle: a onefile build unpacks
    nothing more, leaves nothing behind) and nothing else of the server's environment;
    cli.main hands --console-regex-worker to worker_main() before argparse sees it."""
    from ser2netweb import cli
    from ser2netweb.can.decode import dbc
    env = {"PATH": "/bin", "HOME": "/home/s", "TMPDIR": "/tmp/x",
           "SER2NETWEB_ADMIN_PASSWORD": "do-not-pass", "LD_LIBRARY_PATH": "/tmp/_MEIabc",
           "LD_LIBRARY_PATH_ORIG": "/opt/lib", "PYTHONPATH": "/elsewhere",
           "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEIabc", "_PYI_ARCHIVE_FILE": "/opt/s2n/s2n",
           "_PYI_PARENT_PROCESS_LEVEL": "1", "_MEIPASS2": "/tmp/_MEIabc"}
    bare = {"PATH": "/bin", "HOME": "/home/s", "TMPDIR": "/tmp/x"}
    cmd = regexwork.worker_command()
    assert cmd[:4] == [sys.executable, "-I", "-B", "-c"], cmd
    assert cmd[-1] == "ser2netweb.sequences.regexwork:worker_main", cmd
    assert workerproc.child_env(env) == bare, "not frozen: no bootloader variables"
    had = hasattr(sys, "frozen")
    saved = getattr(sys, "frozen", None)
    sys.frozen = True
    try:
        assert regexwork.worker_command() == [sys.executable, "--console-regex-worker"]
        assert dbc.worker_command() == [sys.executable, "--can-database-worker"]
        # (and the library path the bootloader set: the bundle's shared libraries)
        assert workerproc.child_env(env) == {
            **bare, "_PYI_APPLICATION_HOME_DIR": "/tmp/_MEIabc",
            "_PYI_ARCHIVE_FILE": "/opt/s2n/s2n", "_PYI_PARENT_PROCESS_LEVEL": "1",
            "_MEIPASS2": "/tmp/_MEIabc", "LD_LIBRARY_PATH": "/tmp/_MEIabc",
            "LD_LIBRARY_PATH_ORIG": "/opt/lib"}, workerproc.child_env(env)
    finally:
        if had:
            sys.frozen = saved
        else:
            del sys.frozen
    called = []
    real = regexwork.worker_main
    regexwork.worker_main = lambda: called.append(True) or 5
    try:
        assert cli.main([regexwork.WORKER_ARG]) == 5 and called == [True]
    finally:
        regexwork.worker_main = real
    print("frozen build: helpers run as <executable> --console-regex-worker / "
          "--can-database-worker with the bootloader's variables only; cli.main reaches the "
          "regex worker  OK")


async def _compiled_in_worker(pool):
    seq = model.parse_sequence({"name": "bad", "steps": [
        {"type": "send", "text": "go"}, {"type": "wait", "regex": "(", "timeout_s": 2}]})
    for check in (regexwork.check_regexes, regexwork.probe_sequence):
        try:
            await check(seq, pool=pool)
            raise AssertionError(f"{check.__name__}: an invalid expression")
        except SequenceError as e:
            assert e.path == "steps[1].regex" and "not a valid regular" in e.message, e
    await regexwork.check_regexes(model.parse_sequence({"name": "ok", "steps": [
        {"type": "wait", "regex": r"ip=(\d+)"}]}), pool=pool)
    # at run time (a sequence run without the checks): the step fails, reason "regex"
    inbox = engine.Inbox()
    s = engine.Session(Chatty(inbox), inbox, regex_pool=pool)
    res = await engine.SequenceRun(s, model.compile_sequence(seq, {})).run()
    assert res.state == "failed" and res.reason == "regex" and "not valid" in res.detail, \
        res.to_dict()
    # an error pattern given compiled (re.Pattern) is matched in the worker by its text
    inbox = engine.Inbox()
    s = engine.Session(Chatty(inbox), inbox, regex_pool=pool,
                       errors=[("", re.compile(r"wo+rd"))])
    s.start()
    inbox.feed(b"a word\n")
    await asyncio.sleep(0.5)
    assert s.failure is not None and s.failure.reason == "error_pattern", s.failure
    await s.close()
    print("compiled in the worker: an invalid expression refused by the checks, failing its "
          "step at run time (reason regex)  OK")


async def _dead_worker():
    dead = regexwork.Pool(size=1, target="tests._regex_worker:dies")
    try:
        try:
            await dead.search("x", "x")
            raise AssertionError("an answer from a dead worker")
        except RegexUnavailable as e:
            assert "ended" in str(e), e
        inbox = engine.Inbox()
        s = engine.Session(Chatty(inbox), inbox, regex_pool=dead)
        s.start()
        inbox.feed(b"output")
        try:
            await s.wait(engine.Regex("never"), 5)
            raise AssertionError("waited past a dead worker")
        except engine.StepFailed as e:
            assert e.reason == "regex_unavailable" and "ended" in e.detail, (e.reason, e)
        await s.close()
    finally:
        await asyncio.to_thread(dead.stop)
    print("a worker process that ends: RegexUnavailable, the step fails with reason "
          "regex_unavailable (not 'too slow')  OK")


async def _graceful_stop(pool):
    assert await pool.fullmatch(r"\d+", "1")
    proc = pool.procs[0]._proc
    assert proc is not None and proc.poll() is None
    await asyncio.to_thread(pool.stop)
    assert proc.returncode == 0, f"killed ({proc.returncode}), not ended by its input closing"
    assert await pool.fullmatch(r"\d+", "2"), "started again when needed"
    print("stop: the worker ends by itself when its input closes (exit 0), started again "
          "when needed  OK")


async def _stop_signals_and_close(pool):
    """A helper ignores SIGINT / SIGTERM (a Ctrl+C or a service stop reaches the whole
    process group; the server stops its helpers after its jobs). A closed pool (shutdown)
    starts no process again until it is opened."""
    assert await pool.fullmatch(r"\d+", "4")
    proc = pool.procs[0]._proc
    assert proc is not None
    if sys.platform != "win32":
        for sig in (signal.SIGINT, signal.SIGTERM):
            os.kill(proc.pid, sig)
        await asyncio.sleep(0.3)
        assert proc.poll() is None, "a helper ended on a signal meant for the server"
        assert pool.procs[0]._proc is proc and await pool.fullmatch(r"\d+", "5")
    else:  # every helper is in the job object that ends it with the server
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE,
                                       ctypes.POINTER(wintypes.BOOL)]
        inside = wintypes.BOOL()
        assert workerproc.kill_job(), "no job object"
        assert k32.IsProcessInJob(int(proc._handle), workerproc.kill_job(),
                                  ctypes.byref(inside)) and inside.value, "not in the job"
    await asyncio.to_thread(pool.close)
    assert proc.returncode == 0, proc.returncode
    try:
        await pool.fullmatch(r"\d+", "6")
        raise AssertionError("a closed pool started a process")
    except RegexUnavailable as e:
        assert "stopping" in str(e), e
    assert all(p._proc is None for p in pool.procs)
    pool.open()
    assert await pool.fullmatch(r"\d+", "7")
    print("helpers ignore SIGINT / SIGTERM (Windows: in the kill-on-close job object); a "
          "closed pool starts none again until opened  OK")


async def _own_threads(pool):
    loop = asyncio.get_running_loop()
    many = [asyncio.ensure_future(pool.search(SLOW, SLOW_TEXT)) for _ in range(48)]
    await asyncio.sleep(0.2)
    t0 = loop.time()
    await asyncio.to_thread(lambda: None)
    waited = loop.time() - t0
    assert waited < 0.5, f"the default executor waited {waited:.2f} s behind regex requests"
    for f in many:
        f.cancel()
    await asyncio.gather(*many, return_exceptions=True)
    t0 = loop.time()
    assert await pool.fullmatch(r"\d+", "3")
    took = loop.time() - t0
    assert took < 1.5, f"requests given up were still run ({took:.2f} s)"
    print(f"48 regex requests in flight: the default executor answers in {waited * 1000:.0f} "
          f"ms; given up, they are dropped (next answer in {took * 1000:.0f} ms)  OK")


async def _long_match_at_timeout(pool):
    inbox = engine.Inbox()
    s = engine.Session(Chatty(inbox), inbox, regex_pool=pool)
    s.start()

    async def boot():
        inbox.feed(b"Starting kernel ...\n")
        for _ in range(30):
            inbox.feed(b"x" * 400 + b"\n")
            await asyncio.sleep(0.01)
        inbox.feed(b"login: ")

    feeder = asyncio.ensure_future(boot())
    found = await s.wait(engine.Regex(r"Starting kernel[\s\S]*login: $"), 1.5)
    await feeder
    assert found.text.startswith("Starting kernel") and len(found.text) > engine.REGEX_OVERLAP
    await s.close()
    print(f"a {len(found.text)}-character match that came in pieces: found by the last look "
          "when the wait's time was up  OK")


def test_worker():
    pool = regexwork.Pool(size=1)

    async def main():
        try:
            await _basics(pool)
            await _slow(pool, interrupt=True)
            await _slow(pool, interrupt=False)
            await _validation(pool)
            await _engine_wait(pool)
            await _compiled_in_worker(pool)
            await _graceful_stop(pool)
            await _stop_signals_and_close(pool)
            await _own_threads(pool)
            await _long_match_at_timeout(pool)
            await _dead_worker()
        finally:
            await asyncio.to_thread(pool.stop)

    asyncio.run(asyncio.wait_for(main(), 120))


if __name__ == "__main__":
    test_no_regex_on_the_loop()
    test_frozen_worker_command()
    test_worker()
    print("\nPASS: the console's regexes in a worker process with a time limit")
