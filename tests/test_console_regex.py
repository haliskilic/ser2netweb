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
    (the event loop is not held up by one stored with a catastrophic pattern).

Run: python3 tests/test_console_regex.py
"""
from __future__ import annotations

import asyncio
import re
import time

import _server  # noqa: F401  (puts the repo root on sys.path)

from ser2netweb.sequences import engine, library, model, regexwork
from ser2netweb.sequences.model import SequenceError
from ser2netweb.sequences.regexwork import RegexInvalid, RegexTimeout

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
    """Parsing and listing an item never runs its patterns: an item stored with a
    catastrophic parameter pattern and default is cheap to list."""
    item = {"kind": "sequence", "name": "x", "id": "0123456789abcdef",
            "params": [{"name": "p", "pattern": SLOW, "default": SLOW_TEXT}],
            "steps": [{"type": "send", "text": "{p}"}]}
    t0 = time.monotonic()
    library.clean_item(item)
    model.resolve_params(model.parse_sequence(item), {})
    view = library.view(item, "shared")
    took = time.monotonic() - t0
    assert took < 0.2 and "problem" not in view, (took, view)
    assert re.compile(SLOW)   # (compiling is fine; matching is what takes long)
    print(f"parse, resolve and list an item with a catastrophic pattern: {took * 1000:.0f} ms  OK")


def test_worker():
    pool = regexwork.Pool(size=1)

    async def main():
        try:
            await _basics(pool)
            await _slow(pool, interrupt=True)
            await _slow(pool, interrupt=False)
            await _validation(pool)
            await _engine_wait(pool)
        finally:
            await asyncio.to_thread(pool.stop)

    asyncio.run(asyncio.wait_for(main(), 120))


if __name__ == "__main__":
    test_no_regex_on_the_loop()
    test_worker()
