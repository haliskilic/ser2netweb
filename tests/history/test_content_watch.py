"""Content rules: the edges of the matching (ser2netweb/contentrules.py) and of the watcher
(ser2netweb/contentwatch.py) that tests/history/test_content_alerts.py leaves out:

  * contentrules: hex patterns with leading separators or no bytes at all; regex_warning on
    sets (negated, ranges past Latin-1), scoped flags ((?i:...), (?-i:...)), possessive
    repeats and atomic groups (Python 3.11+: no backtracking into them), alternatives that
    begin with an anchor, an always-failing (?!), a pattern that doesn't compile, and the
    parser of Python 3.10 (sre_parse) where re._parser is missing; HexMatcher with no
    bytes and with more matches than samples (each counted once across reads); an
    unknown console encoding decodes as UTF-8;
  * contentwatch: a serial-to-serial bridge's directions in a notification's text; a
    monitor fed nothing; a failing check at start and in the periodic checks (logged, the
    watch runs once it can), one mapping's not keeping the others from being watched; a restarted
    mapping's new runner watched at once; a line that arrives while the thread is held up;
    a notifier whose queue is full; at most RULES_MAX rules (the rest logged), the plain logger of
    a state without mapping loggers; the content thread survives a mapping whose scan
    fails and stops between mappings when asked; the regular expressions' backlog (over
    it: not searched, counted, logged at most once a minute), a regex job that fails, a job
    whose rule changed while it waited; a notification given back waits for its rule's
    interval from the later one; strikes older than STRIKE_WINDOW_S don't count; a rule
    switched off for a mapping gone, a configuration that can't be written (off until a
    restart, logged), a check that fails after it, stop() waiting for a switch-off being
    written; the node name when the configuration has none, calls into a closed loop.

Run: python3 tests/history/test_content_watch.py
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import importlib.util
import random
import sys
import threading
import time
import warnings
from types import SimpleNamespace
from unittest import mock

import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import free_port

from ser2netweb import contentrules, contentwatch, contentworker
from ser2netweb.config import AppConfig, MappingConfig
from ser2netweb.contentrules import FROM_DEVICE, SAMPLES, TO_DEVICE, Found, HexMatcher
from ser2netweb.contentwatch import ContentMatch, ContentWatch
from ser2netweb.notify import Notifier as Notify

SAME = "two repeats that can take the same characters"


# ------------------------------------------------------------------ contentrules
def test_hex_patterns_and_decoder():
    assert contentrules.parse_hex(",02 ff") == b"\x02\xff"
    assert contentrules.parse_hex(": 0x1B-5b") == b"\x1b\x5b"
    for empty in ("-", ",;", " : "):
        assert contentrules.parse_hex(empty) == b""
        assert contentrules.pattern_problem("hex", empty) == "it needs a pattern", empty
    # no bytes: nothing found, nothing kept
    m = HexMatcher(b"AB")
    assert m.feed([], SAMPLES) == Found(0, []) and m.feed([(b"", 1)], SAMPLES) == Found(0, [])
    assert m.tail == b"" and m.free == 0
    # more matches than samples in a read: the count is all of them, and the match that
    # the next read completes is counted once
    found = m.feed([(b"ABABABABA", 10, 11)], 2)
    assert found.total == 4 and [s[0] for s in found.samples] == [10, 10] and \
        found.monos == (11, 11), found
    assert found.samples[0][1] == "[41 42] 41 42 41 42 41 42 41", found.samples
    found = m.feed([(b"B", 20)], 2)
    assert found.total == 1 and found.samples[0][1].endswith("41 42 41 42 [41 42]"), found
    assert 4 + 1 == b"ABABABABAB".count(b"AB")
    # an encoding Python doesn't know: UTF-8, bad bytes replaced
    dec = contentrules.decoder("no-such-codec")
    assert dec.decode(b"\xc3") == "" and dec.decode(b"\xa7 \xff") == "ç �"
    assert contentrules.decoder("latin-1").decode(b"\xe7") == "ç"
    print("hex patterns: leading separators skipped, none at all refused; HexMatcher with no "
          "bytes, with more matches than samples (each once across reads); an unknown "
          "encoding decodes as UTF-8  OK")


def test_hex_split_counts():
    """A hex pattern's count does not depend on where the reads split: also for one that
    overlaps itself (00 00, AB AB) and with more matches in a read than samples (seeded:
    random data, splits and sample counts; as data.count() counts the whole at once)."""
    seed = int(os.environ.get("SER2NETWEB_FUZZ_SEED", "20261219"))
    r = random.Random(seed)
    m = HexMatcher(b"\x00\x00")
    assert sum(m.feed([(data, i)], SAMPLES).total
               for i, data in enumerate((b"\x00" * 23, b"\x00"))) == 12, "23 + 1 zero bytes"
    for needle in (b"\x00\x00", b"ABAB", b"AAA", b"ABA", b"\xaa\xbb", b"AB\x00AB"):
        alphabet = sorted(set(needle)) + [0x7E]
        for i in range(150):
            data = bytes(r.choice(alphabet[:-1] if r.random() < 0.8 else alphabet)
                         for _ in range(r.randint(0, 120)))
            cuts = sorted(r.sample(range(1, len(data)), min(len(data) - 1, r.randint(0, 6)))) \
                if len(data) > 1 else []
            reads = [data[a:b] for a, b in zip([0, *cuts], [*cuts, len(data)])]
            samples = r.choice([0, 1, 2, SAMPLES])
            m = HexMatcher(needle)
            got = sum(m.feed([(chunk, t)], samples).total for t, chunk in enumerate(reads))
            assert got == data.count(needle), (seed, needle, i, reads, samples, got)
    print(f"hex counts: the same however the reads split (self-overlapping patterns, more "
          f"matches than samples), seed {seed}  OK")


def warns(pattern: str, why: str | None) -> None:
    got = contentrules.regex_warning(pattern)
    if why is None:
        assert got is None, (pattern, got)
    else:
        assert got and why in got, (pattern, got)


class _NewOp:
    name = "SOMETHING_NEW"


def _unknown_op(sub) -> list:
    """A parsed pattern with each \\x01 in it given back as an op the analysis doesn't
    know (as a newer Python's parser may)."""
    out = []
    for op, av in sub:
        name = contentrules._name(op)
        if name == "LITERAL" and av == 1:
            out.append((_NewOp(), ()))
            continue
        if name in ("MAX_REPEAT", "MIN_REPEAT"):
            av = (av[0], av[1], _unknown_op(av[2]))
        elif name == "SUBPATTERN":
            av = (*av[:3], _unknown_op(av[3]))
        out.append((op, av))
    return out


def test_regex_warnings():
    # sets: negated, ranges, characters past Latin-1 (any of them may overlap another)
    warns(r"[^ab]+[^ab]+x", SAME)
    warns(r"[a-c]+[x-z]+!", None)
    warns(r"[^a-z]+[a-z]+!", None)
    warns("[Ā-Ȁ]+Ő+x", SAME)
    warns("[Ā-Ȁ]+a+x", None)
    # scoped flags: (?i:...) folds its part only, (?-i:...) takes the fold off its part
    warns(r"x+X+!", None)
    warns(r"x+(?i:X)+!", SAME)
    warns(r"(?i)a+A+!", SAME)
    warns(r"(?i)(?-i:a)+(?-i:A)+!", None)
    warns(r"(?i)[a-c]+[A-C]+!", SAME)
    warns(r"[a-c]+[A-C]+!", None)
    # alternatives in a repeat: an anchor before them is looked past
    warns(r"(?:\ba|^b)+x", None)
    warns(r"(?:\ba|^a)+x", "begin alike")
    # (?!) never matches: on its own nothing to warn about. How the parser gives it back
    # depends on the Python version: an empty negative lookahead (zero width: nothing to
    # warn about in a repeat either) or, in newer ones, a FAILURE node, which the analysis
    # doesn't know and so takes as wide as it gets (in a repeat: a repeat inside)
    real_parser, consts = contentrules._sre()
    failure = contentrules._name(real_parser.parse("(?!)").data[0][0]) == "FAILURE"
    warns(r"x(?!)", None)
    warns(r"(?:(?!)a)+b", "repeat inside" if failure else None)
    # ... and on every version: a node a newer parser may give back, unknown to the
    # analysis, is taken as wide as it gets (here \x01 stands for it)
    with mock.patch.object(contentrules, "_sre", lambda: (
            SimpleNamespace(parse=lambda p: _unknown_op(real_parser.parse(p))), consts)):
        warns("(?:\x01a)+b", "repeat inside")
        warns("(?:\x01)+", "repeat inside")
        warns("x\x01", None)
    # a pattern that doesn't compile: regex_problem's, not a warning
    warns("(", None)
    assert contentrules.regex_problem("(").startswith("not a valid regular expression")
    if sys.version_info >= (3, 11):
        # nothing is given back from a possessive repeat or an atomic group
        warns(r"\w+\d+x", SAME)
        warns(r"\w++\d+x", None)
        warns(r"(?:a+b)++c", None)
        warns(r"(?>\w+)\d+x", None)
        warns(r"(?>(a+)+)b", "repeat inside")      # (inside it, it still backtracks)
        warns(r"(?>a|a)+b", None)
    else:
        print("SKIP: possessive repeats and atomic groups (Python 3.11+)")
    # Python 3.10's parser (sre_parse) where re._parser is missing: the same verdicts
    if importlib.util.find_spec("sre_parse") is None:
        print("SKIP: sre_parse is gone from this Python")
    else:
        real = contentrules.importlib

        def import_module(name: str):
            if name.startswith("re._"):
                raise ImportError(name)
            return real.import_module(name)

        cases = {r"(a+)+$": "repeat inside", r"[^ab]+[^ab]+x": SAME, r"(?:\ba|^a)+x":
                 "begin alike", r"(x)\1": "back reference", r"TEMP=(\d+)": None,
                 r"(?i)(?-i:a)+(?-i:A)+!": None}
        contentrules.importlib = SimpleNamespace(import_module=import_module)
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                parser, _consts = contentrules._sre()
                assert parser.__name__ == "sre_parse", parser
                for p, why in cases.items():
                    warns(p, why)
        finally:
            contentrules.importlib = real
    print("regex warnings: negated sets and ranges (past Latin-1 too), scoped flags, "
          "possessive repeats and atomic groups, anchored alternatives, (?!), an invalid "
          "pattern; the same verdicts with Python 3.10's parser  OK")


# ------------------------------------------------------------------ contentwatch
def mapping(rules, **extra) -> MappingConfig:
    base = {"name": "line", "serial": {"port": "/dev/s2n-content-watch"},
            # (never listened on: the runners here are stand-ins)
            "network": {"bind_ip": "127.0.0.1", "port": free_port()}}
    return MappingConfig.from_dict({**base, **extra, "options": {"content_rules": rules}})


class Runner:
    def __init__(self) -> None:
        self.monitors: set = set()

    def add_traffic_monitor(self, mon) -> None:
        self.monitors.add(mon)

    def discard_traffic_monitor(self, mon) -> None:
        self.monitors.discard(mon)

    def send(self, direction: int, data: bytes) -> None:
        for mon in list(self.monitors):
            mon.feed_traffic(direction, data)


class Notifier:
    def __init__(self) -> None:
        self.emitted: list[tuple] = []

    def emit(self, event, key, mapping, detail="", **kwargs) -> bool:
        self.emitted.append((event, key, mapping, detail, kwargs))
        return True


class FakeState:
    def __init__(self, mappings: list[MappingConfig]) -> None:
        self.config = AppConfig.from_dict({})
        self.config.mappings = mappings
        self.runners = {m.id: Runner() for m in mappings}
        self.supervisor = SimpleNamespace(get_runner=lambda mid: self.runners.get(mid))
        self.notifier = Notifier()
        self.logs: list[str] = []

    def log(self, msg: str) -> None:
        self.logs.append(msg)

    def make_mapping_logger(self, m):
        return lambda msg: self.logs.append(f"[{m.name}] {msg}")


class PlainState(FakeState):
    make_mapping_logger = None    # (a state without mapping loggers: state.log only)


async def until(cond, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.01)
    return bool(cond())


def logged(st: FakeState, text: str) -> bool:
    return any(text in line for line in st.logs)


def built(cw: ContentWatch, m: MappingConfig):
    """The watched mapping without the threads (as the tests of test_content_alerts do)."""
    w = cw._build(m, list(enumerate(m.options.content_rules)), ("utf-8", m.kind, ()), None)
    cw._watched[m.id], cw._view = w, (w,)
    return w


def test_texts_tap_node_and_calls():
    m = ContentMatch("cwb1", "bridge", "serialbridge", 0, "R", "text", "X", "from_device",
                     1765530000123000000, "X here", "text", 1, "")
    assert m.where() == "what port A sent"
    assert m._replace(direction="to_device").where() == "what port B sent"
    assert "matched what port A sent at " in m.detail() and \
        m.detail().endswith(":\nX here\n(1 more match since the last notification)"), m.detail()
    assert m._replace(more_matches=2).detail().endswith("(2 more matches since the last "
                                                        "notification)")
    # a monitor fed nothing queues nothing and wakes nobody
    ready = threading.Event()
    tap = contentwatch._Tap(ready)
    tap.feed_traffic(FROM_DEVICE, b"")
    assert tap.take() == ([], 0) and not ready.is_set()
    tap.feed_traffic(FROM_DEVICE, b"x")
    items, dropped = tap.take()
    assert ready.is_set() and [(i[1], i[2]) for i in items] == [(FROM_DEVICE, b"x")] and \
        dropped == 0
    # no node name where the configuration has none; nothing called without a loop, or
    # into one that is closed (the application ending)
    cw = ContentWatch(SimpleNamespace(config=SimpleNamespace(), log=lambda msg: None))
    assert cw._node() == ""
    called: list = []
    cw._call(called.append, 1)
    loop = asyncio.new_event_loop()
    loop.close()
    cw.loop = loop
    cw._call(called.append, 2)
    assert called == []
    print("a bridge's directions in words (port A / port B), more matches counted; a monitor "
          "fed nothing; no node name without one; no call without a loop or into a closed "
          "one  OK")


async def start_and_checks():
    m = mapping([{"pattern": "ERR", "min_interval_s": 60}])
    st = FakeState([m])

    asked: list = []

    def broken(mid):
        asked.append(mid)
        raise RuntimeError("no supervisor yet")
    st.supervisor = SimpleNamespace(get_runner=broken)
    cw = ContentWatch(st)
    with mock.patch.object(contentwatch, "CHECK_S", 0.02):
        await cw.start()
        try:
            assert await until(lambda: len(asked) >= 4), "the periodic check stopped"
            assert st.logs == ["content rules of 'line': RuntimeError('no supervisor yet')"], \
                f"logged once: {st.logs}"
            assert not cw._task.done(), "the periodic check task died"
            st.supervisor = SimpleNamespace(get_runner=lambda mid: st.runners.get(mid))
            assert await until(lambda: bool(st.runners[m.id].monitors))
            st.runners[m.id].send(FROM_DEVICE, b"ERR 1\n")
            assert await until(lambda: logged(
                st, "[line] content rule 'ERR' matched what the device sent: ERR 1")), st.logs
        finally:
            await cw.stop()
    assert cw._task is None and not st.runners[m.id].monitors


async def one_mapping_fails():
    """A stored rule that can't be used, or a mapping whose check fails, leaves the other
    mappings' rules running."""
    first = mapping([{"match": "regex", "pattern": r"(?a)(?u)x"}], name="first")
    second = mapping([{"pattern": "PANIC", "min_interval_s": 60}], name="second")
    st = FakeState([first, second])
    cw = ContentWatch(st)
    with mock.patch.object(contentwatch, "CHECK_S", 0.02):
        await cw.start()
        try:
            assert logged(st, "[first] content rule 1 ((?a)(?u)x) is not used: not a valid "
                              "regular expression"), st.logs
            real, tries = cw._build, []

            def build(m, *args):
                if m.name == "first":
                    tries.append(m.name)
                    raise RuntimeError("odd rule")
                return real(m, *args)
            cw._build = build
            first.options.content_rules[0].pattern = "x"
            assert await until(lambda: len(tries) >= 3), "not tried again"
            st.runners[second.id].send(FROM_DEVICE, b"PANIC\n")
            assert await until(lambda: logged(st, "[second] content rule 'PANIC' matched")), \
                st.logs
        finally:
            await cw.stop()
    failed = [ln for ln in st.logs if "odd rule" in ln]
    assert len(failed) == 1 and "'first'" in failed[0], f"logged once: {failed}"


async def runner_replaced():
    """A mapping restarts and its device speaks right after its port opened: the monitor is
    on the new runner long before the next check."""
    m = mapping([{"pattern": "BOOT", "min_interval_s": 60}])
    st = FakeState([m])
    cw = ContentWatch(st)
    with mock.patch.object(contentwatch, "CHECK_S", 30.0):
        await cw.start()
        try:
            for _ in range(3):
                old = st.runners.pop(m.id)
                assert len(old.monitors) == 1
                for mon in list(old.monitors):       # (it stops: it lets go of its monitors)
                    old.monitors.clear()
                    mon.close()
                await asyncio.sleep(0.05)
                new = st.runners[m.id] = Runner()
                assert await until(lambda: new.monitors, 10), "not attached before the check"
            new.send(FROM_DEVICE, b"BOOT\n")
            assert await until(lambda: logged(st, "content rule 'BOOT' matched")), st.logs
        finally:
            await cw.stop()


async def busy_thread_no_pause():
    """The content thread held up while a line arrives: the line's rest waits in the tap, so
    its beginning is no line that paused."""
    m = mapping([{"pattern": "status OK", "min_interval_s": 1}])
    st = FakeState([m])
    cw = ContentWatch(st)
    w = built(cw, m)
    clock, looks = [10 ** 12], []
    real = cw._batch

    def slow(*args):
        out = real(*args)
        clock[0] += int(0.2e9)
        w.tap.feed_traffic(FROM_DEVICE, b", but degraded\n")
        clock[0] += int(1.3e9)
        cw._batch = real
        return out

    cw._batch = slow
    cw._match = lambda w, side, segs, chunks: looks.extend(s.text for s in segs) or []
    with mock.patch.object(contentwatch, "mono_ns", lambda: clock[0]):
        w.tap.feed_traffic(FROM_DEVICE, b"status OK")
        cw._scan(w)
        cw._scan(w)
        assert looks == ["status OK, but degraded\n"], looks
        w.tap.feed_traffic(FROM_DEVICE, b"login:")
        cw._scan(w)
        clock[0] += int(1.1e9)
        cw._scan(w)
        assert looks[1:] == ["login:"], looks       # (a real pause: searched)


def test_watch_replaced_and_busy():
    asyncio.run(one_mapping_fails())
    asyncio.run(runner_replaced())
    asyncio.run(busy_thread_no_pause())
    print("watch: a mapping whose rules fail doesn't stop the others' (logged once); a new "
          "runner gets the monitor at once; a line that arrives while the thread is held up "
          "is not taken for a paused one  OK")


async def rules_max_and_plain_logger():
    rules = [{"pattern": f"R{i:02d}", "min_interval_s": 60} for i in range(21)]
    m = mapping(rules)
    st = PlainState([m])
    cw = ContentWatch(st)
    await cw.start()
    try:
        assert "[line] content rule 21 and later are not used: a mapping has at most 20" \
            in st.logs, st.logs
        assert [r.label for r in cw._watched[m.id].rules] == [f"R{i:02d}" for i in range(20)]
        st.runners[m.id].send(FROM_DEVICE, b"R19 up\n")
        assert await until(lambda: logged(
            st, "[line] content rule 'R19' matched what the device sent: R19 up")), st.logs
    finally:
        await cw.stop()


def test_watch_start_and_rules():
    asyncio.run(start_and_checks())
    asyncio.run(rules_max_and_plain_logger())
    print("watch: a failing check at start and in the periodic checks is logged, the watch "
          "runs once it can; rules past RULES_MAX logged and left out; the plain logger  OK")


async def content_thread():
    m1 = mapping([{"pattern": "ERR", "min_interval_s": 1}], name="m1")
    m2 = mapping([{"pattern": "ERR", "min_interval_s": 1}], name="m2")
    st = FakeState([m1, m2])
    now = [100.0]
    cw = ContentWatch(st, clock=lambda: now[0])
    await cw.start()
    try:
        w1, w2 = cw._watched[m1.id], cw._watched[m2.id]
        real1, real2 = w1.tap.take, w2.tap.take

        def broken():
            raise RuntimeError("tap broke")
        w1.tap.take = broken
        st.runners[m2.id].send(FROM_DEVICE, b"ERR on m2\n")
        assert await until(lambda: logged(st, "content rules of 'm1': RuntimeError('tap broke')"))
        assert await until(lambda: logged(st, "[m2] content rule 'ERR' matched what the device "
                                              "sent: ERR on m2")), st.logs
        w1.tap.take = real1
        st.runners[m1.id].send(FROM_DEVICE, b"ERR on m1\n")
        assert await until(lambda: logged(st, "[m1] content rule 'ERR' matched what the device "
                                              "sent: ERR on m1")), st.logs
        # asked to stop while at the first mapping: the second is not scanned after that
        after_quit: list[bool] = []

        def quitting():
            cw._quit.set()
            return real1()

        def counting():
            after_quit.append(cw._quit.is_set())
            return real2()
        w1.tap.take, w2.tap.take = quitting, counting
        done = cw._thread_done
        cw._ready.set()
        assert await until(done.is_set, 5), "the content thread runs on"
        assert True not in after_quit, after_quit
    finally:
        await cw.stop()


class StubWorker:
    """contentworker.RegexWorker's place: finds the rules' pattern as text; held at `gate`
    while it searches; raises `fail` once."""

    def __init__(self) -> None:
        self.running = False
        self.skipped: dict = {}
        self.calls: list = []
        self.gate = threading.Event()
        self.gate.set()
        self.fail: Exception | None = None

    def run(self, segs, rules, **kw):
        self.calls.append([r.key for r in rules])
        self.gate.wait(10)
        if self.fail is not None:
            e, self.fail = self.fail, None
            raise e
        return [contentworker.Result(r.key, contentrules.find_text(segs, r.pattern, SAMPLES),
                                     0.0, "") for r in rules]

    def stop(self) -> None:
        pass

    def abort(self) -> None:
        self.gate.set()

    def resume(self) -> None:
        pass


async def regex_backlog():
    m = mapping([{"name": "E", "match": "regex", "pattern": "ERR", "min_interval_s": 1}])
    st = FakeState([m])
    now = [1000.0]
    cw = ContentWatch(st, clock=lambda: now[0])
    stub = cw.worker = StubWorker()
    send = st.runners[m.id].send
    with mock.patch.object(contentwatch, "REGEX_BACKLOG", 100):
        await cw.start()
        try:
            w = cw._watched[m.id]
            stub.gate.clear()
            send(FROM_DEVICE, b"ERR " + b"a" * 95 + b"\n")        # 100: the backlog full
            assert await until(lambda: len(stub.calls) == 1)
            send(FROM_DEVICE, b"b" * 99 + b"\n")                  # over it: not searched
            assert await until(lambda: logged(
                st, "[line] content rules: 100 character(s) were not searched by the regular "
                    "expression rules (they could not keep up)")), st.logs
            lines = len(st.logs)
            send(FROM_DEVICE, b"c" * 29 + b"\n")                  # within GAP_LOG_S: counted
            assert await until(lambda: w.backlog_dropped == 30)
            assert len(st.logs) == lines, st.logs[lines:]
            now[0] += contentwatch.GAP_LOG_S
            send(FROM_DEVICE, b"d" * 19 + b"\n")                  # a minute on: logged
            assert await until(lambda: logged(st, "[line] content rules: 50 character(s) were "
                                                  "not searched")), st.logs
            assert await until(lambda: w.backlog_dropped == 0) and w.backlog == 100
            stub.gate.set()
            assert await until(lambda: logged(st, "[line] content rule 'E' matched what the "
                                                  "device sent: ERR aaaa"))
            assert await until(lambda: w.backlog == 0)
            assert stub.calls == [["0"]], "the pieces over the backlog were not searched"
            # a regex job that fails: logged, its backlog given back, the next one runs
            stub.fail = RuntimeError("worker bug")
            send(FROM_DEVICE, b"ERR x\n")
            assert await until(lambda: logged(st, "content rules of 'line': "
                                                  "RuntimeError('worker bug')")), st.logs
            assert await until(lambda: w.backlog == 0)
            now[0] += 2
            send(FROM_DEVICE, b"ERR y\n")
            assert await until(lambda: logged(st, "matched what the device sent: ERR y"))
            # a piece whose rule changed while it waited (now for what is sent to the
            # device): not searched with the old rule
            stub.gate.clear()
            calls = len(stub.calls)
            send(FROM_DEVICE, b"ERR z1\n")
            assert await until(lambda: len(stub.calls) == calls + 1)
            send(FROM_DEVICE, b"ERR z2\n")
            assert await until(lambda: w.backlog == 14), w.backlog
            st.config.mappings[0].options.content_rules[0].direction = "to_device"
            cw.check()
            assert cw._watched[m.id] is not w and cw._watched[m.id].rules[0].sides == (TO_DEVICE,)
            stub.gate.set()
            assert await until(lambda: w.backlog == 0)
            assert len(stub.calls) == calls + 1, stub.calls[calls:]
        finally:
            await cw.stop()


def test_watch_threads():
    asyncio.run(content_thread())
    asyncio.run(regex_backlog())
    print("watch threads: a mapping whose scan fails is logged and the others are scanned; "
          "asked to stop, the content thread stops between mappings; the regex backlog (over "
          "it: counted, logged at most once a minute), a failing regex job, a job whose rule "
          "changed meanwhile  OK")


async def given_back():
    m = mapping([{"name": "door", "pattern": "DOOR", "min_interval_s": 1}])
    st = FakeState([m])
    st.config.notifications.enabled = True
    st.config.notifications.events = ["content_match"]
    now = [100.0]
    cw = ContentWatch(st, clock=lambda: now[0])
    cw.loop = asyncio.get_running_loop()
    w = built(cw, m)
    r = w.rules[0]
    # tokens for a mapping or rule that is gone: dropped
    cw._given_back.extend([("gone", 0, r.key, 1.0, 3, None), (m.id, 4, r.key, 1.0, 3, None)])
    cw._take_back()
    assert not cw._given_back and r.waiting is None and r.held == 0
    queued = [False]

    def emit(event, key, mapping, detail="", **kw):
        st.notifier.emitted.append((event, key, mapping, detail, kw))
        return queued.pop(0) if queued else True
    st.notifier.emit = emit
    cw._found(w, r, FROM_DEVICE, Found(1, [(1, "DOOR 1")]))      # due: notified
    now[0] = 101.5
    cw._found(w, r, FROM_DEVICE, Found(1, [(2, "DOOR 2")]))      # its interval up: again
    await asyncio.sleep(0)
    excerpts = [e[4]["extra"]["excerpt"] for e in st.notifier.emitted]
    assert excerpts == ["DOOR 1", "DOOR 2"] and len(cw._given_back) == 1, excerpts
    # the first was not queued: it waits again, now for the rule's interval from the second
    now[0] = 101.6
    cw._take_back()
    with cw._lock:
        cw._serve(now[0])
    await asyncio.sleep(0)
    assert len(st.notifier.emitted) == 2 and r.waiting is not None
    now[0] = 102.6
    with cw._lock:
        cw._serve(now[0])
    await asyncio.sleep(0)
    excerpts = [e[4]["extra"]["excerpt"] for e in st.notifier.emitted]
    assert excerpts == ["DOOR 1", "DOOR 2", "DOOR 1"] and r.waiting is None, excerpts
    assert st.notifier.emitted[2][4]["extra"]["more_matches"] == 0
    reports = [ln for ln in st.logs if "matched what the device sent" in ln]
    assert len(reports) == 2, "the one given back was logged when it was reported first"


async def queue_full():
    """The notifier's queue is full for a while: a waiting match is not tried (each try is a
    Syslog alert too) until there is room, then it is notified."""
    m = mapping([{"name": "door", "pattern": "DOOR", "min_interval_s": 1}])
    st = FakeState([m])
    st.config.notifications.enabled = True
    st.config.notifications.events = ["content_match"]
    alerts: list = []
    st.syslog = SimpleNamespace(emit_alert=lambda event, **kw: alerts.append(event))
    st.notifier = notifier = Notify(st)
    while not notifier._content_queue.full():
        notifier._content_queue.put_nowait(None)
    cw = ContentWatch(st)
    with mock.patch.object(contentwatch, "TICK_S", 0.005):
        await cw.start()
        try:
            st.runners[m.id].send(FROM_DEVICE, b"DOOR\n")
            assert await until(lambda: len(alerts) >= 1)
            await asyncio.sleep(0.5)       # (about 100 ticks)
            assert len(alerts) == 1, f"{len(alerts)} alerts for one match"
            while not notifier._content_queue.empty():
                notifier._content_queue.get_nowait()
            assert await until(lambda: notifier._content_queue.qsize() == 1), "not notified"
            assert len(alerts) == 2, alerts
        finally:
            await cw.stop()


async def strike_window():
    m = mapping([{"name": "slow", "match": "regex", "pattern": "S+", "min_interval_s": 1}])
    st = FakeState([m])
    now = [0.0]
    cw = ContentWatch(st, clock=lambda: now[0])
    cw.loop = asyncio.get_running_loop()
    w = built(cw, m)
    r = w.rules[0]
    for t, unsearched in ((0.0, 0), (10.0, 0), (700.0, 123)):
        now[0] = t
        cw._strike(w, r, "too slow", unsearched)
    await asyncio.sleep(0)
    assert r.off == "" and len(r.strikes) == 1, (r.off, r.strikes)
    head = "[line] content rule 1 (slow): too slow ({0} of 3 within 10 minutes switch it off; "
    assert st.logs == [head.format(1) + "its other lines were searched)",
                       head.format(2) + "its other lines were searched)",
                       head.format(1) + "the rest of this batch (123 characters) was not "
                                        "searched for it)"], st.logs
    for t in (701.0, 702.0):
        now[0] = t
        cw._strike(w, r, "too slow")
    assert r.off == "too slow"
    assert await until(lambda: m.options.content_rules[0].enabled is False)
    assert logged(st, "content rule 1 (slow) was switched off: too slow (3 times within 10 "
                      "minutes)")
    await cw.stop()


def test_notify_and_strikes():
    asyncio.run(given_back())
    asyncio.run(queue_full())
    asyncio.run(strike_window())
    print("a notification given back waits for its rule's interval from a later one (tokens "
          "for rules gone are dropped); strikes older than STRIKE_WINDOW_S don't count  OK")


async def write_off():
    key = ("regex", "S+", "from_device")
    # a mapping gone meanwhile (and no default layer): nothing to write, nothing logged
    m = mapping([{"name": "slow", "match": "regex", "pattern": "S+"}])
    st = FakeState([m])
    entered: list = []

    @contextlib.asynccontextmanager
    async def edit_config(backup=True):
        entered.append(backup)
        yield
    st.edit_config = edit_config
    cw = ContentWatch(st)
    cw.loop = asyncio.get_running_loop()
    await cw._write_off("gone", 0, key, "too slow")
    await cw.stop()
    assert entered == [False] and st.logs == [] and m.options.content_rules[0].enabled is True
    # config.json can't be written: off in the live configuration (until a restart), said
    # so; a check that fails after it is logged too
    other = mapping([{"pattern": "OK"}], name="other")
    st = FakeState([m, other])

    @contextlib.asynccontextmanager
    async def failing(backup=True):
        raise OSError(28, "No space left on device")
        yield

    def broken(mid):
        raise RuntimeError("supervisor gone")
    st.edit_config = failing
    st.supervisor = SimpleNamespace(get_runner=broken)
    cw = ContentWatch(st)
    cw.loop = asyncio.get_running_loop()
    await cw._write_off(m.id, 0, key, "too slow")
    await cw.stop()
    rule = m.options.content_rules[0]
    assert rule.enabled is False and rule.disabled_reason.endswith(" too slow"), rule
    assert st.logs == [
        "content rules: rule 1 could not be written as switched off: [Errno 28] No space "
        "left on device; it is off until ser2netweb restarts",
        "content rules of 'other': RuntimeError('supervisor gone')"], st.logs
    # stop() waits for a switch-off being written (its default layer too)
    m = mapping([{"name": "slow", "match": "regex", "pattern": "S+"}])
    st = FakeState([m])
    st.saved = AppConfig.from_dict({})
    st.saved.mappings = [copy.deepcopy(m)]
    gate = asyncio.Event()

    @contextlib.asynccontextmanager
    async def slow_edit(backup=True):
        await gate.wait()
        yield
    st.edit_config = slow_edit
    cw = ContentWatch(st)
    cw.loop = asyncio.get_running_loop()
    cw.switched_off(m.id, m.name, 0, key, "slow", "too slow")
    assert len(cw._offs) == 1
    asyncio.get_running_loop().call_later(0.05, gate.set)
    begun = time.monotonic()
    await cw.stop()
    assert time.monotonic() - begun < contentwatch.STOP_WAIT_S, "waited past the write"
    assert not cw._offs
    assert m.options.content_rules[0].enabled is False and \
        st.saved.mappings[0].options.content_rules[0].enabled is False
    assert st.notifier.emitted[0][0] == "content_rule_off", st.notifier.emitted


def test_write_off():
    asyncio.run(write_off())
    print("switch-off: a mapping gone is left alone; a configuration that can't be written "
          "keeps the rule off in the live one (logged), a check failing after it is logged; "
          "stop() waits for a switch-off being written  OK")


def main() -> None:
    t0 = time.monotonic()
    test_hex_patterns_and_decoder()
    test_hex_split_counts()
    test_regex_warnings()
    test_texts_tap_node_and_calls()
    test_watch_start_and_rules()
    test_watch_replaced_and_busy()
    test_watch_threads()
    test_notify_and_strikes()
    test_write_off()
    print(f"\nPASS: content rules and the watcher, edges ({time.monotonic() - t0:.1f} s)")


if __name__ == "__main__":
    main()
