"""What starts, ends and times a capture or a timeline rule on the CAN side.

Checked: text sent to a serial device (a password typed at a prompt) that a trigger looks in
is never quoted to viewers: not in the capture's status, its note, the bus's log; a serial
start text only starts a capture and a stop text only ends it (one text for both: the first
match starts it, the next ends it), also when the stop text comes right behind the start text
or is found first; a compressed or BLF file still being written is not replayed; lines that end with CR alone, or a CR LF cut between two
reads, are lines; a regular expression runs in a worker process: one that is slow on test
texts is refused, one that turns out slow on a line is given up after a few and says so while
the server goes on, no worker is left; a capture triggered by the bus's first frame has each
frame once; one started late by a timeline rule with no time before has the frame that fired
it, and the stop trigger is looked for in the frames taken from the ring; the time after the
trigger is right when the wall clock is set meanwhile; texts and numbers no answer can carry
are refused as bad requests; the ring is kept as a file while the adapter is away; a rule's
list of captures and a timeline's items stay cheap; finished jobs and timelines let go of the
hub.

Pure Python on stand-ins (no sockets). Run: python3 tests/can/test_can_record_triggers.py
"""
from __future__ import annotations

import gc
import itertools
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import weakref
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb import clockwatch
from ser2netweb.can import record as rec
from ser2netweb.can import textregex
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import read_frames
from ser2netweb.can.frame import Frame
from ser2netweb.can.jobs import JobError, JobRegistry
from ser2netweb.can.record import Capture, CaptureSpec, ExportJob, ExportSpec, RecordManager
from ser2netweb.can.timeline import (FROM_DEVICE, TO_DEVICE, SerialTrigger, TextMatcher,
                                     Timeline, TimelineSpec)
from ser2netweb.config import AppConfig

LAB, MID = "lab000000001", "ser000000001"
SECRET = "S3cret-Pa55"
SLOW = r"^(\w+\s?)+: assert"


def _wait(predicate, timeout=10.0, what=""):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or predicate}")
        time.sleep(0.005)


def _refused(fn, code="bad-request", text=""):
    try:
        fn()
    except JobError as e:
        assert e.code == code and text in e.detail, (e.code, e.detail)
        e.detail.encode("utf-8")
        return
    raise AssertionError(f"no JobError {code} {text!r}")


class Hub:
    """What a recording needs of a CanHub: its bus, state, ring and sessions."""

    def __init__(self, bus=None):
        self.bus = bus or CanBusConfig.from_dict({"id": LAB, "name": "lab", "adapter": {
            "backend": "sim", "channel": "fake0"}})
        self.state = "running"
        self.ring: list[Frame] = []
        self.sinks: dict = {}
        self._ids = itertools.count(1)
        self._seq = 0
        self._lock = threading.Lock()

    def open_session(self, kind, user, role, peer, may_tx, sink, **_kw):
        s = SimpleNamespace(id=next(self._ids), user=user)
        with self._lock:
            self.sinks[s.id] = sink
        return s

    def close_session(self, s):
        with self._lock:
            self.sinks.pop(s.id, None)

    def recent(self, after, count):
        with self._lock:
            return [f for f in self.ring if f.seq > after][:count]

    def make(self, can_id, data=b"", ts=None):
        self._seq += 1
        return Frame(self._seq, ts if ts is not None else time.time_ns(), 0, can_id, 0,
                     len(data), bytes(data), 0)

    def add(self, frames, deliver=True):
        with self._lock:
            self.ring += frames
            sinks = list(self.sinks.values())
        if deliver:
            for s in sinks:
                s.frames(list(frames))


class Runner:
    def __init__(self):
        self.monitors = []

    def add_traffic_monitor(self, m):
        self.monitors.append(m)

    def discard_traffic_monitor(self, m):
        if m in self.monitors:
            self.monitors.remove(m)

    def feed(self, data, direction=FROM_DEVICE):
        for m in list(self.monitors):
            m.feed_traffic(direction, data)


class Loop:
    """An event loop stand-in that runs a call at once."""

    def call_soon_threadsafe(self, fn, *args):
        fn(*args)

    def call_later(self, _delay, _fn):
        return SimpleNamespace(cancel=lambda: None)


class Logs(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())


class Env:
    """A RecordManager on a stand-in hub and one serial mapping."""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="s2n_can_trig_")
        self.runner = Runner()
        cfg = AppConfig.from_dict({
            "mappings": [{"id": MID, "name": "console", "enabled": False,
                          "serial": {"port": "/dev/nope"},
                          "network": {"bind_ip": "127.0.0.1", "port": 45999}}],
            "can_buses": [{"id": LAB, "name": "lab",
                           "adapter": {"backend": "sim", "channel": "x"}}]})
        self.bus = Hub(cfg.get_can_bus(LAB))
        self.logs = Logs()
        log = logging.getLogger("test_can_record_triggers.bus")
        log.propagate = False
        log.setLevel(logging.DEBUG)
        log.handlers = [self.logs]
        self.traces_dir = os.path.join(self.dir, "traces")
        self.jobs = JobRegistry(per_bus=4)
        self.loggers = {LAB: log}
        self.state = SimpleNamespace(config=cfg, history=None, supervisor=SimpleNamespace(
            get_runner=lambda _mid: self.runner))
        self.records = RecordManager(self)
        self.records.loop = Loop()

    # what RecordManager asks a CanManager
    def hub(self, _bid):
        return self.bus

    def extras(self, _bid):
        return None

    def job_audit(self, _bid):
        return lambda *a: None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        for job in self.jobs.jobs():
            job.cancel()
            job.wait(5)
        self.records.stop_all(5)
        rec.set_signal_hook(None)
        shutil.rmtree(self.dir, ignore_errors=True)

    def capture(self, spec):
        return self.records.capture(LAB, spec, user="op", role="operator")

    def timeline(self, spec):
        return self.records.timeline(spec, user="op", role="operator")


def _serial(pattern, **kw):
    return {"kind": "serial", "mapping": MID, "pattern": pattern, **kw}


def _result(cap):
    return cap.status()["result"]


def _datas(env, cap):
    return [r.frame.data for name in _result(cap)["files"]
            for r in read_frames(os.path.join(env.traces_dir, name))]


# ------------------------------------------------------------------------ serial text
def test_sent_text_is_not_quoted():
    with Env() as env:
        cap = env.capture({"start": _serial("reboot", direction="both"), "post_s": 0})
        env.runner.feed(f"root\r{SECRET}\rmysql --passwd={SECRET} reboot\r".encode(), TO_DEVICE)
        assert cap.wait(10), cap.status()
        assert _result(cap)["trigger"]["detail"] == \
            f"serial: {MID}: text 'reboot' in what was sent to it", _result(cap)["trigger"]
        # a timeline rule: the capture it starts (its trigger, its note)
        tl = env.timeline({"buses": [LAB], "mappings": [MID], "hold_ms": 0, "rules": [
            _serial("reboot", direction="tx") | {"capture": {"post_s": 0}}]})
        env.runner.feed(f"{SECRET} reboot\r".encode(), TO_DEVICE)
        _wait(lambda: len(env.jobs.jobs()) == 2, what="the rule's capture")
        assert env.jobs.jobs()[1].wait(10)
        shown = json.dumps(env.jobs.status())
        assert SECRET not in shown, shown
        log = "\n".join(env.logs.lines)
        assert "triggered (serial" in log and "triggered (timeline" in log, log
        assert SECRET not in log, log
        # the timeline itself (operators only) has the line, and text the device sent stays
        marks = [i["text"] for i in tl.items(0, 100)["items"] if i["kind"] == "mark"]
        assert any(SECRET in m for m in marks), marks
        tl.stop()
        cap = env.capture({"start": _serial("PANIC", direction="both"), "post_s": 0})
        env.runner.feed(b"PANIC at 0x10\n")
        assert cap.wait(10)
        assert _result(cap)["trigger"]["detail"] == f"serial: {MID}: PANIC at 0x10"
    print("a trigger on text sent to a device: the status, the note and the log name the "
          "pattern, not the text  OK")


def test_start_and_stop_text_keep_their_roles():
    with Env() as env:
        cap = env.capture({"start": _serial("BOOT"), "stop": _serial("DONE")})
        start, stop = cap.watchers
        env.runner.feed(b"DONE\n")
        _wait(lambda: stop.matches == 1)
        env.bus.add([env.bus.make(0x100, b"\x01")])
        _wait(lambda: cap._last_seq == 1, what="the frame looked at")
        assert _result(cap)["phase"] == "armed", "the stop text starts nothing"
        env.runner.feed(b"BOOT\n")
        _wait(lambda: _result(cap)["phase"] == "recording")
        start.holdoff_s = stop.holdoff_s = 0
        env.runner.feed(b"BOOT\n")
        _wait(lambda: start.matches == 2)
        env.bus.add([env.bus.make(0x100, b"\x02")])
        _wait(lambda: _result(cap)["frames"] == 1)
        assert not cap.finished and _result(cap)["stop_trigger"] is None, "a second BOOT"
        env.runner.feed(b"DONE\n")
        assert cap.wait(10) and _result(cap)["stop_trigger"]["detail"].endswith("DONE")
        # one text for both: the first starts it, the next ends it
        cap = env.capture({"start": _serial("MARK"), "stop": _serial("MARK")})
        assert len(cap.watchers) == 1
        cap.watchers[0].holdoff_s = 0
        env.runner.feed(b"MARK\n")
        _wait(lambda: _result(cap)["phase"] == "recording")
        assert not cap.finished
        env.runner.feed(b"MARK\n")
        assert cap.wait(10) and cap.state == "done", cap.status()
    print("a serial start text only starts a capture, a stop text only ends it  OK")


def test_stop_text_right_after_the_start_text():
    for rx in (False, True):
        start = _serial("BOOT", regex=rx)
        for texts in ((b"BOOT ok\nDONE\n",), (b"BOOT DONE\n",), (b"BOOT ok\n", b"DONE\n"),
                      (b"DONE\n", b"BOOT ok\n", b"DONE\n")):
            for _ in range(3):
                with Env() as env:
                    cap = env.capture({"start": start, "stop": _serial("DONE")})
                    before = time.time_ns()
                    for text in texts:
                        env.runner.feed(text)
                    fed = time.time_ns()
                    assert cap.wait(15), (rx, texts, cap.status())
                    r = _result(cap)
                    assert r["end_reason"] == "stop trigger", (rx, texts, r)
                    assert before <= int(r["trigger"]["ts"]) <= int(r["stop_trigger"]["ts"]) \
                        <= fed, "the times are those of the texts"
        # a stop text before the start text, in one read, is not its end
        with Env() as env:
            cap = env.capture({"start": start, "stop": _serial("DONE", regex=rx)})
            env.runner.feed(b"DONE\nBOOT\n")
            env.bus.add([env.bus.make(0x100, b"\x01")])     # (since the text: from the ring)
            _wait(lambda cap=cap: _result(cap)["frames"] == 1)
            assert not cap.wait(1.0) and _result(cap)["stop_trigger"] is None, _result(cap)
            env.runner.feed(b"DONE\n")
            assert cap.wait(10) and _datas(env, cap) == [b"\x01"]
    print("a stop text right behind the start text ends the capture; one before it does not  OK")


def test_stop_text_found_before_the_start():
    """(The two texts of two mappings, or a start that is a frame: no common order.)"""
    ms = 1_000_000
    with Env() as env:
        hub = env.bus
        spec = {"start": {"kind": "external"}, "stop": {"kind": "external"}}
        now = time.time_ns()
        hub.add([hub.make(0x100, bytes([i]), ts=now - (10 - i) * 10 * ms) for i in range(10)])
        cap = env.capture(spec)
        for n in (1, 6, 8):            # (one before the start, two after it: the first counts)
            cap.fire("serial", f"DONE {n}", role="stop", ts=hub.ring[n].ts + ms)
        cap.fire("serial", "BOOT", role="start", ts=hub.ring[3].ts - ms)
        assert cap.wait(10), cap.status()
        r = _result(cap)
        assert r["stop_trigger"]["detail"] == "serial: DONE 6", r
        assert r["end_reason"] == "stop trigger", r
        assert _datas(env, cap) == [bytes([i]) for i in range(3, 7)], _datas(env, cap)
        # a start that is a frame
        cap = env.capture({"start": {"kind": "frame", "can_id": "555"},
                           "stop": {"kind": "external"}})
        trig = hub.make(0x555, b"\xaa")
        cap.fire("serial", "DONE", role="stop", ts=trig.ts + 5 * ms)
        hub.add([trig, hub.make(0x100, b"\xbb", ts=trig.ts + 2 * ms),
                 hub.make(0x100, b"\xcc", ts=trig.ts + 9 * ms)])
        assert cap.wait(10), cap.status()
        assert _datas(env, cap) == [b"\xaa", b"\xbb"], _datas(env, cap)
        # a stop text of long before the trigger, told after it
        cap = env.capture(spec)
        cap.fire("external")
        _wait(lambda: _result(cap)["phase"] == "recording")
        cap.fire("serial", "old", role="stop", ts=time.time_ns() - 2000 * ms)
        hub.add([hub.make(0x100, b"\x20")])
        _wait(lambda: _result(cap)["frames"] == 1)
        assert not cap.finished and _result(cap)["stop_trigger"] is None
        cap.fire("serial", "new", role="stop", ts=time.time_ns())
        assert cap.wait(10) and _result(cap)["stop_trigger"]["detail"] == "serial: new"
    # the clock set back an hour while it was armed: a stop text of before it stays "before"
    real = time.time_ns
    shift = [0]
    time.time_ns = lambda: real() + shift[0]
    try:
        with Env() as env:
            cap = env.capture(spec)
            cap.fire("serial", "DONE", role="stop", ts=time.time_ns())
            _wait(lambda: len(cap._early) == 1)
            time.sleep(0.02)
            shift[0] = -3600 * 10**9
            cap.fire("serial", "BOOT", role="start", ts=time.time_ns())
            _wait(lambda: _result(cap)["phase"] == "recording")
            assert _result(cap)["stop_trigger"] is None, _result(cap)
            shift[0] = -7200 * 10**9
            cap.fire("serial", "DONE", role="stop", ts=time.time_ns())
            assert cap.wait(10), "one after another step back ends it"
    finally:
        time.time_ns = real
    print("a stop text found before the start it follows ends the capture where it came  OK")


def test_worker_runs_from_the_arming():
    with Env() as env:
        cap = env.capture({"start": _serial("BOOT", regex=True)})
        _wait(lambda: textregex.WORKER.running, 20, "the worker of an armed capture")
        cap.stop()
        assert cap.wait(10)
        _wait(lambda: not textregex.WORKER.running, 20, "its end")
        tl = env.timeline({"mappings": [MID], "rules": [_serial("BOOT", regex=True)]})
        _wait(lambda: textregex.WORKER.running, 20, "the worker of a timeline's rule")
        tl.stop()
        assert tl.wait(20)
        _wait(lambda: not textregex.WORKER.running, 20, "its end")
    print("the worker of regular expressions runs from the arming on  OK")


def test_files_being_written_are_not_replayed_compressed():
    formats: list[dict] = [{"gzip": True}, {"format": "pcapng", "gzip": True}]
    try:
        rec._format("blf")
        formats.append({"format": "blf"})
    except JobError:       # (no python-can here)
        pass
    with Env() as env:
        for spec in formats:
            cap = env.capture(spec)
            env.bus.add([env.bus.make(0x100, bytes([i])) for i in range(3)])
            _wait(lambda cap=cap: _result(cap)["frames"] == 3)
            path = os.path.join(env.traces_dir, _result(cap)["files"][0])

            def replay(path=path):
                env.records.replay(LAB, path, {"format": "none such"}, user="op",
                                   role="operator")
            _refused(replay, text="still being written")
            cap.stop()
            assert cap.wait(10)
            try:
                replay()
            except JobError as e:       # (closed: only the made-up format is refused)
                assert "being written" not in e.detail and "ormat" in e.detail, e.detail
            else:
                raise AssertionError("replayed with a format that does not exist")
    print("a compressed or BLF file still being written: refused with the reason  OK")


def test_line_ends():
    for end in (b"\n", b"\r\n", b"\r"):
        m = TextMatcher("reboot")
        got = [m.feed(FROM_DEVICE, b"reboot" + end) for _ in range(4)]
        assert got == [["reboot"]] * 4, (end, got)
    m = TextMatcher("x")
    assert m.feed(FROM_DEVICE, b"x 1\r") == ["x 1"]
    assert m.feed(FROM_DEVICE, b"\nx 2\r\nx") == ["x 2", "x"], "a CR LF cut in two"
    m = TextMatcher("^$", regex=True)
    try:
        m.feed(FROM_DEVICE, b"a\r")
        assert m.feed(FROM_DEVICE, b"\n") == [], "... is one line end"
    finally:
        m.close()
    print("lines end with LF, CR LF or CR alone  OK")


def test_slow_expressions():
    for spec in ({"start": _serial(SLOW, regex=True)}, {"stop": _serial(SLOW, regex=True)}):
        _refused(lambda spec=spec: CaptureSpec.from_dict(spec), text="too slow")
    _refused(lambda: TimelineSpec.from_dict({"mappings": [MID], "rules": [
        _serial(SLOW, regex=True)]}), text="too slow")
    for bad in ("(", "a{99999999999999999999}"):
        _refused(lambda bad=bad: CaptureSpec.from_dict({"start": _serial(bad, regex=True)}),
                 text="capture.start.pattern:")
    assert CaptureSpec.from_dict({"start": _serial(r"ASSERT\(\w+\)", regex=True)})
    assert not textregex.WORKER.running, "the worker goes with its last user"
    # one that passes the test texts and is slow on a line all the same: this process goes
    # on meanwhile, the line is passed over, after a few it is given up (and said)
    real, textregex.check = textregex.check, lambda _pattern: None
    from ser2netweb.can import timeline
    timeline.check_regex, old = textregex.check, timeline.check_regex
    said: list[str] = []
    trig = None
    try:
        runner = Runner()
        trig = SerialTrigger(SimpleNamespace(get_runner=lambda _m: runner), Loop(),
                             rec.Trigger(kind="serial", mapping=MID, pattern=SLOW, regex=True),
                             lambda _text, _ts: None, on_notice=said.append).start()
        runner.feed(b"loading the configuration of the display (x)\n" * 5)
        worst, last = 0.0, time.monotonic()
        while not said:
            time.sleep(0.002)
            now = time.monotonic()
            worst, last = max(worst, now - last), now
            assert trig._thread.is_alive()
        assert trig.matcher.off and trig.matcher.slow == TextMatcher.SLOW_MAX, said
        assert "took too long on 3 lines" in said[0] and "loading" not in said[0], said
        assert worst < 3.0, f"this process stood still for {worst:.1f} s"
    finally:
        textregex.check, timeline.check_regex = real, old
        if trig is not None:
            trig.stop()
            trig._thread.join(10)
    assert not textregex.WORKER.running
    print("regular expressions: a slow one refused; slow on a line: in the worker, given up "
          "after 3 lines, no worker left  OK")


# ------------------------------------------------------------------------ the frames
def test_first_frame_of_the_bus():
    with Env() as env:
        cap = env.capture({"start": {"kind": "frame"}, "pre_s": 5, "post_s": 60})
        env.bus.add([env.bus.make(0x100, bytes([i])) for i in range(5)])
        env.bus.add([env.bus.make(0x100, b"\xff")])
        _wait(lambda: _result(cap)["frames"] >= 6)
        cap.stop()
        assert cap.wait(10)
        got = _datas(env, cap)
        assert got == [b"\x00", b"\x01", b"\x02", b"\x03", b"\x04", b"\xff"], got
        assert _result(cap)["pre_frames"] == 0, _result(cap)
    print("triggered by the bus's first frame: each frame once  OK")


def test_late_start_takes_the_ring():
    with Env() as env:
        hub = env.bus
        now = time.time_ns()
        hub.add([hub.make(0x100, bytes([i]), ts=now - (10 - i) * 10_000_000)
                 for i in range(10)])
        cap = env.capture({"start": {"kind": "external"}, "post_s": 60})
        cap.fire("timeline", "rule", ts=hub.ring[4].ts)
        hub.add([hub.make(0x100, b"\x0a")])
        _wait(lambda: _result(cap)["frames"] >= 7, what="the frames since the trigger")
        cap.stop()
        assert cap.wait(10)
        assert _datas(env, cap) == [bytes([i]) for i in range(4, 11)], _datas(env, cap)
        assert _result(cap)["pre_frames"] == 0 and _result(cap)["lost"] == 0
        # the stop trigger may be among them
        cap = env.capture({"start": {"kind": "external"}, "pre_s": 0.015,
                           "stop": {"kind": "frame", "data": "06"}})
        cap.fire("timeline", "rule", ts=hub.ring[4].ts)
        assert cap.wait(10), cap.status()
        assert _datas(env, cap) == [bytes([i]) for i in range(3, 7)], _datas(env, cap)
        assert _result(cap)["pre_frames"] == 1
        # a trigger of now with no time before: only what comes from now on
        cap = env.capture({"start": {"kind": "external"}, "post_s": 60})
        cap.fire("external")
        hub.add([hub.make(0x100, b"\x0b")])
        _wait(lambda: _result(cap)["frames"] >= 1)
        cap.stop()
        assert cap.wait(10) and _datas(env, cap) == [b"\x0b"]
    print("a capture told late of its trigger has the frames since then  OK")


def test_clock_set_during_the_post_time():
    real, steady = time.time_ns, clockwatch._read_reference
    shift, late = [0], [0.0]
    time.time_ns = lambda: real() + shift[0]
    clockwatch._read_reference = lambda: steady() - (late[0] if shift[0] else 0.0)
    try:
        # (late: Windows' steady clock moves in ticks of 16 ms, the step reads that much off;
        # more here, for a thread that wakes up later than a tick)
        for step, late[0] in ((3600, 0.0), (-3600, 0.0), (-3600, 0.08), (3600, 0.08)):
            with Env() as env:
                hub = env.bus
                shift[0] = 0
                cap = env.capture({"start": {"kind": "frame", "can_id": "555"}, "post_s": 1.0})
                begun = time.monotonic()
                hub.add([hub.make(0x555)])
                _wait(lambda cap=cap: _result(cap)["phase"] == "recording")
                before = hub.make(0x100, b"\x01")       # (stamped before the step ...)
                shift[0] = step * 10**9
                hub.add([before, hub.make(0x100, b"\x02")])    # (... delivered after it)
                _wait(lambda cap=cap: _result(cap)["frames"] == 3 or cap.finished)
                assert _result(cap)["frames"] == 3, (step, _result(cap))
                assert cap.wait(15), f"clock {step} s: no end in sight"
                took = time.monotonic() - begun
                assert took >= 0.9, f"clock {step} s: ended after {took:.2f} s"
                assert _result(cap)["end_reason"] == "post-trigger time over", _result(cap)
    finally:
        time.time_ns, clockwatch._read_reference = real, steady
    print("the wall clock set an hour forward or back: the time after the trigger holds  OK")


# ------------------------------------------------------------------------ requests, limits
def test_requests_no_answer_can_carry():
    signal = {"message": "M", "signal": "s"}
    for bad in ({"start": {"note": "\ud800"}}, {"start": {"classes": ["\ud800"]}},
                {"start": {"kind": "signal", "signal": {**signal, "value": float("nan")}}},
                {"start": {"kind": "signal", "signal": {**signal, "low": float("inf")}}},
                {"start": {"kind": "signal", "signal": {**signal, "\udc00": 1}}},
                {"\ud800": 1}):
        _refused(lambda bad=bad: CaptureSpec.from_dict(bad))
    _refused(lambda: TimelineSpec.from_dict({"buses": [LAB], "label": "\udc00"}))
    _refused(lambda: TimelineSpec.from_dict({"buses": [LAB], "rules": [
        {"kind": "can", "bus": LAB, "mark": ["\ud800"], "trigger": {"kind": "error"}}]}))
    for ns in ("\u00b2", 10**22, "9" * 5000):
        _refused(lambda ns=ns: ExportSpec.from_dict({"start_ns": ns}))
    assert ExportSpec.from_dict({"start_ns": "123"}).start_ns == 123
    with Env() as env:
        cap = env.capture({"start": {"kind": "external"}, "post_s": 0})
        cap.fire("external", "half \ud800")
        assert cap.wait(10)
        json.dumps(cap.status(), allow_nan=False, ensure_ascii=False).encode("utf-8")
    print("NaN, half a surrogate pair, odd digits and impossible times are bad requests  OK")


def test_export_while_the_adapter_is_away():
    d = tempfile.mkdtemp(prefix="s2n_can_away_")
    try:
        hub = Hub()
        hub.add([hub.make(0x100, bytes([i])) for i in range(5)])
        hub.state = "adapter-missing"
        job = ExportJob(hub, {}, user="op", role="operator", folder=d).start()
        assert job.wait(10) and job.state == "done", job.status()
        assert job.status()["result"]["frames"] == 5
        _refused(lambda: Capture(hub, {}, user="op", role="operator", folder=d).start(),
                 code="stopped")
        hub.state = "stopped"
        _refused(lambda: ExportJob(hub, {}, user="op", role="operator", folder=d).start(),
                 code="stopped")
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the ring is kept as a file while the adapter is away  OK")


def test_rule_captures_are_bounded():
    with Env() as env:
        tl = env.timeline({"buses": [LAB], "hold_ms": 0, "rules": [
            {"kind": "can", "bus": LAB, "holdoff_ms": 0, "trigger": {"kind": "frame"},
             "capture": {"stop": {"kind": "external"}}}]})
        env.bus.add([env.bus.make(0x100) for _ in range(60)])
        _wait(lambda: tl.spec.rules[0].fired == 60)
        _wait(lambda: "56" in str(tl.spec.rules[0].to_dict()["captures"]),
              what="the refused ones counted")
        caps = tl.status()["params"]["rules"][0]["captures"]
        assert len(caps) == 5 and caps[4] == f"{LAB}: busy × 56", caps
        rule = tl.spec.rules[0]
        rule.captures, rule.refused = [], {}
        tl.records = SimpleNamespace(capture=lambda *a, **k: SimpleNamespace(
            id=f"t{rule.fired}", fire=lambda *a, **k: None))
        env.bus.add([env.bus.make(0x100) for _ in range(60)])
        _wait(lambda: rule.captures and rule.captures[-1] == "t120")
        assert rule.captures == [f"t{n}" for n in range(101, 121)], rule.captures
        tl.stop()
        assert tl.wait(10)
    print("a rule names its newest 20 captures and counts the refused ones  OK")


def test_running_timelines_are_limited():
    with Env() as env:
        r = env.records
        mine = [env.timeline({"buses": [LAB]}) for _ in range(r.TIMELINES_PER_USER)]
        try:
            env.timeline({"buses": [LAB]})
            raise AssertionError("one too many")
        except JobError as e:
            assert e.code == "busy" and "4 timelines of op" in e.detail, e.detail
        for n in range(r.TIMELINES_RUNNING - len(mine)):
            r.timeline({"buses": [LAB]}, user=f"u{n}", role="operator")
        try:
            r.timeline({"buses": [LAB]}, user="late", role="operator")
            raise AssertionError("one too many in all")
        except JobError as e:
            assert e.code == "busy" and "16 timelines run" in e.detail, e.detail
        mine[0].stop("op")
        assert mine[0].wait(5)
        env.timeline({"buses": [LAB]})
        # an ended one is kept for a day
        assert mine[0] in r.timeline_jobs()
        mine[0].ended -= r.KEEP_TIMELINES_S + 1
        assert mine[0] not in r.timeline_jobs()
    print("timelines: some may run at once, per user and in all; an ended one expires  OK")


def test_one_text_and_its_echo():
    with Env() as env:
        cap = env.capture({"start": _serial("reboot", direction="both"),
                           "stop": _serial("reboot", direction="both")})
        env.runner.feed(b"reboot\n", TO_DEVICE)
        env.runner.feed(b"reboot\r\n")
        _wait(lambda: _result(cap)["phase"] == "recording")
        time.sleep(0.3)
        assert not cap.finished, "its echo ended the capture"
    print("one text that starts and ends a capture: its echo does not end it  OK")


def test_trace_with_other_settings():
    """What comes between the trace of the old settings and the new one is in the new one."""
    with Env() as env:
        folder = os.path.join(env.dir, "trace")
        old = rec.ContinuousTrace(env.bus, env.bus.bus, folder).start()
        env.bus.add([env.bus.make(0x100, b"\x01")])
        _wait(lambda: old.written == 1)
        assert old.stop(5)
        env.bus.add([env.bus.make(0x101, b"\x02")])
        new = rec.ContinuousTrace(env.bus, env.bus.bus, folder)
        new.follow(old)
        new.start()
        env.bus.add([env.bus.make(0x102, b"\x03")])
        _wait(lambda: new.written == 2, what=f"{new.written} written")
        assert new.stop(5) and new.recovered == 1 and not new.lost
    print("the continuous trace with other settings goes on where the old one ended  OK")


def test_items_of_a_long_timeline():
    tl = Timeline(TimelineSpec.from_dict({"buses": [LAB], "max_items": 200_000,
                                          "max_mb": 100}), {}, None, None, user="op")
    f = Hub().make(0x100)
    from ser2netweb.can.timeline import Item
    for n in range(1, 200_001):
        tl._final.append((n, Item(f.ts, f"can:{LAB}", "frame", "rx", f, b"", ""), False))
    tl._seq = 200_000
    begun = time.process_time()
    assert sum(1 for e in tl._final if e[1].source in ("serial:x",)) == 0
    pass_s = time.process_time() - begun
    begun = time.process_time()
    assert tl.items(0, 100, ["serial:x"])["items"] == []
    took = time.process_time() - begun
    # (one pass over them, not a walk from an end for each: ~100 passes' time)
    assert took < 15 * pass_s + 0.05, f"{took:.2f} s, one pass {pass_s:.3f} s"
    got = tl.items(150_000, 3)
    assert [i["seq"] for i in got["items"]] == [150_001, 150_002, 150_003]
    assert got["first_seq"] == 1 and got["last_seq"] == 200_000
    assert tl.items(0, 0)["items"] == []
    print("a timeline's items with a source filter: one pass  OK")


def test_finished_jobs_let_go_of_the_hub():
    d = tempfile.mkdtemp(prefix="s2n_can_gone_")
    try:
        reg = JobRegistry()
        hub = Hub()
        gone = weakref.ref(hub)
        cap = reg.add(Capture(hub, {}, user="op", role="operator", folder=d))
        hub.add([hub.make(0x100)])
        _wait(lambda: _result(cap)["frames"] == 1)
        cap.stop()
        ended = reg.add(Capture(hub, {}, user="op", role="operator", folder=d))
        export = reg.add(ExportJob(hub, {}, user="op", role="operator", folder=d))
        tl = Timeline(TimelineSpec.from_dict({"buses": [LAB]}), {LAB: hub}, None, None,
                      user="op").start()
        for sink in list(hub.sinks.values()):
            sink.event("closed", {"reason": "stopped"})
        tl.stop()
        for job in (cap, ended, export, tl):
            assert job.wait(10), job.status()
            thread = job._thread
            thread.join(10)
        del hub, sink
        _wait(lambda: gc.collect() >= 0 and gone() is None, what="the hub to go")
        assert {s["bus"] for s in reg.status(LAB)} == {LAB} and len(reg.jobs(LAB)) == 3
        cap.stop("late")           # (calls to a job that ended do nothing)
        cap.fire()
        cap.cancel()
        assert cap.status()["result"]["frames"] == 1 and tl.status()["state"] == "done"
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("finished jobs and timelines keep the bus, not the hub  OK")


def main():
    test_sent_text_is_not_quoted()
    test_start_and_stop_text_keep_their_roles()
    test_stop_text_right_after_the_start_text()
    test_stop_text_found_before_the_start()
    test_worker_runs_from_the_arming()
    test_files_being_written_are_not_replayed_compressed()
    test_line_ends()
    test_slow_expressions()
    test_first_frame_of_the_bus()
    test_late_start_takes_the_ring()
    test_clock_set_during_the_post_time()
    test_requests_no_answer_can_carry()
    test_export_while_the_adapter_is_away()
    test_rule_captures_are_bounded()
    test_items_of_a_long_timeline()
    test_running_timelines_are_limited()
    test_one_text_and_its_echo()
    test_trace_with_other_settings()
    test_finished_jobs_let_go_of_the_hub()
    print("\nPASS: CAN capture triggers")


if __name__ == "__main__":
    main()
