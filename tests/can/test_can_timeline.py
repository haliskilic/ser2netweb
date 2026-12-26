"""Serial + CAN timeline (ser2netweb/can/timeline.py) on the simulated bus, with stand-ins
for a mapping's runner (the traffic monitor protocol the console's hex view uses:
add_traffic_monitor / discard_traffic_monitor, feed_traffic(direction, data) from the
event loop, close() when the runner stops) and for the supervisor (get_runner).

Checked: frames and serial traffic come out as one stream in time order with their source
tags; the serial tap attaches in the event loop and again to a runner that replaced the
one it watched; memory is bounded (the oldest items go, counted); a serial text (also split
over chunks, once per line, a regular expression, a direction) puts a mark on the CAN side
and starts a capture whose pre-trigger time reaches back before the match; a CAN frame
condition puts a mark on the serial side and a note into the mapping's trace; a window is
exported as text, CSV and JSON; a capture's own serial trigger (SerialTrigger) fires it.

Pure Python, an event loop in a thread (no sockets). Run: python3 tests/can/test_can_timeline.py
"""
import asyncio
import csv
import io
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import read_frames
from ser2netweb.can.hub import CanHub
from ser2netweb.can.jobs import JobRegistry
from ser2netweb.can.record import Capture, Trigger
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.can.timeline import (FROM_DEVICE, TO_DEVICE, SerialTap, SerialTrigger,
                                     TextMatcher, Timeline, TimelineSpec)

RATE = 125000
LOG = logging.getLogger("test_can_timeline")


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class Tracer:
    active = True

    def __init__(self):
        self.notes = []

    def annotate(self, text):
        self.notes.append(text)


class Runner:
    """What a mapping's runner offers its traffic monitors (bridge.MappingRunner)."""

    def __init__(self, loop):
        self.loop = loop
        self.monitors = set()
        self.tracer = Tracer()
        self.adds = 0

    def add_traffic_monitor(self, mon):
        assert _in_loop(self.loop), "monitors are added in the event loop"
        self.monitors.add(mon)
        self.adds += 1

    def discard_traffic_monitor(self, mon):
        self.monitors.discard(mon)

    def feed(self, direction, data):          # (the bridge's read loop, in the event loop)
        for mon in list(self.monitors):
            mon.feed_traffic(direction, data)

    def stop(self):
        for mon in list(self.monitors):
            mon.close()
        self.monitors.clear()


def _in_loop(loop):
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


class Supervisor:
    def __init__(self):
        self.runners = {}

    def get_runner(self, mid):
        return self.runners.get(mid)


class Env:
    def __init__(self, name):
        self.name = name
        SimBus.discard(name)
        self.dir = tempfile.mkdtemp(prefix="s2n_can_tl_")
        bus = CanBusConfig.from_dict({"name": name, "adapter": {"backend": "sim", "channel": name},
                                      "bus": {"bitrate": RATE, "listen_only": False}})
        self.hub = CanHub(bus, log=LOG)
        self.hub.start()
        assert _wait(lambda: self.hub.state == "running", 5)
        self.peer = SimNode(name, "peer", RATE)
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.sup = Supervisor()
        self.runner = self.make_runner("m1")
        self.reg = JobRegistry(per_bus=8)
        self.captures = []

    def make_runner(self, mid):
        runner = Runner(self.loop)
        self.sup.runners[mid] = runner
        return runner

    def serial(self, data, direction=FROM_DEVICE, runner=None):
        runner = runner or self.runner
        done = threading.Event()

        def feed():
            runner.feed(direction, data)
            done.set()
        self.loop.call_soon_threadsafe(feed)
        assert done.wait(2)

    # what the timeline needs of the record manager (to start captures)
    def capture(self, bus_id, spec, *, user, role, peer="", wait=True):
        job = self.reg.add(Capture(self.hub, spec, user=user, role=role, folder=self.dir,
                                   log=LOG))
        self.captures.append(job)
        return job

    def timeline(self, spec, role="operator"):
        tl = Timeline(TimelineSpec.from_dict(spec), {self.hub.bus.id: self.hub}, self.sup,
                      self.loop, user="op", role=role, records=self,
                      resolve=lambda bid: self.hub)
        return tl.start()

    def close(self):
        for j in self.reg.jobs():
            j.cancel()
            j.wait(3)
        self.peer.close()
        self.hub.stop()
        SimBus.discard(self.name)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(2)
        self.loop.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def test_text_matcher():
    m = TextMatcher("HardFault")
    assert m.feed(FROM_DEVICE, b"boot ok\r\nHard") == []
    assert m.feed(FROM_DEVICE, b"Fault at 0x0800\r\n") == ["HardFault at 0x0800"]
    assert m.feed(FROM_DEVICE, b"HardFault HardFault\n") == ["HardFault HardFault"], "once a line"
    assert m.feed(TO_DEVICE, b"HardFault\n") == [], "rx only"
    m = TextMatcher(r"ASSERT\(\w+\)", regex=True, direction="both")
    assert m.feed(TO_DEVICE, b"x ASSERT(ok) y\n") == ["x ASSERT(ok) y"]
    assert m.feed(FROM_DEVICE, "über ASSERT(a)".encode()[:3]) == []   # (a UTF-8 char cut)
    assert m.feed(FROM_DEVICE, "über ASSERT(a)".encode()[3:]) == ["über ASSERT(a)"]
    m = TextMatcher("Z")
    m.feed(FROM_DEVICE, b"a" * 10000)
    assert len(m._line[FROM_DEVICE]) == TextMatcher.MAX_LINE
    print("text matcher: across chunks, once per line, regex, direction, UTF-8 cut, line cap  OK")


def test_merge_order_sources_bounds():
    env = Env("tl-merge")
    try:
        tl = env.timeline({"buses": [env.hub.bus.id], "mappings": ["m1"]}, role="viewer")
        assert _wait(lambda: env.runner.monitors, 3), "attached in the loop"
        for i in range(10):
            env.peer.send(0x100 + i, bytes([i]))
            env.serial(f"line {i}\n".encode())
            env.serial(b"cmd\n", TO_DEVICE)
            time.sleep(0.02)
        assert _wait(lambda: tl.items(0, 1000)["last_seq"] >= 30, 5), tl.status()
        items = tl.items(0, 1000)["items"]
        srcs = {it["source"] for it in items}
        assert srcs == {f"can:{env.hub.bus.id}", "serial:m1"}, srcs
        ts = [int(it["ts"]) for it in items if not it.get("late")]
        assert ts == sorted(ts), "time order"
        frames = [it for it in items if it["kind"] == "frame"]
        datas = [it for it in items if it["kind"] == "data"]
        assert [f["id"] for f in frames] == [f"{0x100 + i:03X}" for i in range(10)]
        assert [d["text"] for d in datas if d["dir"] == "rx"] == [f"line {i}\n" for i in range(10)]
        assert all(d["dir"] in ("rx", "tx") for d in datas)
        # interleaved by time, not one source after the other
        kinds = [it["kind"] for it in items]
        assert kinds.index("frame") < 5 and "frame" in kinds[-5:], kinds
        # cursors
        part = tl.items(5, 3)
        assert [it["seq"] for it in part["items"]] == [6, 7, 8]
        st = json.loads(json.dumps(tl.status()))
        assert st["kind"] == "timeline" and st["state"] == "running"
        assert st["result"]["counts"]["serial:m1"] == 20
        # the runner is replaced (the mapping restarted): the tap attaches to the new one
        old = env.runner
        env.loop.call_soon_threadsafe(old.stop)
        new = env.make_runner("m1")
        assert _wait(lambda: new.monitors, 4), "attached again"
        env.serial(b"after restart\n", runner=new)
        assert _wait(lambda: any(it.get("text") == "after restart\n"
                                 for it in tl.items(0, 1000)["items"]), 3)
        tl.stop("op")
        assert tl.wait(3) and tl.state == "done"
        assert _wait(lambda: not new.monitors, 2), "let go when it ends"
        assert tl.items(0, 5)["items"], "readable after the end"
        # bounded: 100 items at most, the oldest go
        tl = env.timeline({"buses": [env.hub.bus.id], "mappings": ["m1"], "max_items": 100},
                          role="viewer")
        for i in range(150):
            env.peer.send(0x200, bytes([i & 0xFF]))
            if i % 10 == 0:
                time.sleep(0.02)
        assert _wait(lambda: tl.items(0, 1)["last_seq"] >= 150, 10), tl.status()
        got = tl.items(0, 1000)
        assert len(got["items"]) == 100 and got["dropped"] >= 50 and got["first_seq"] > 1
        tl.cancel()
        assert tl.wait(3) and tl.state == "cancelled"
    finally:
        env.close()
    print("timeline: frames and serial traffic in time order with source tags, cursors, the "
          "tap re-attaches to a new runner, bounded memory  OK")


def test_cross_triggers_and_export():
    env = Env("tl-cross")
    try:
        bid = env.hub.bus.id
        tl = env.timeline({"buses": [bid], "mappings": ["m1"], "rules": [
            {"kind": "serial", "mapping": "m1", "pattern": "HardFault", "label": "crash",
             "capture": {"pre_s": 0.3, "post_s": 0.2, "label": "crash"}},
            {"kind": "can", "bus": bid, "trigger": {"kind": "frame", "can_id": "7DF"},
             "annotate": True, "label": "obd"}]})
        assert _wait(lambda: env.runner.monitors, 3)
        stop = threading.Event()

        def tick():
            i = 0
            while not stop.is_set():
                env.peer.send(0x100, bytes([i & 0xFF]))
                i += 1
                time.sleep(0.01)
        t = threading.Thread(target=tick, daemon=True)
        t.start()
        time.sleep(0.6)
        env.serial(b"*** Hard")
        match_ts = time.time_ns()
        env.serial(b"Fault ***\r\n")
        assert _wait(lambda: env.captures and env.captures[0].finished, 5), \
            [c.status() for c in env.captures]
        env.peer.send(0x7DF, b"\x02\x01\x00")
        assert _wait(lambda: env.runner.tracer.notes, 3), "a note in the mapping's trace"
        stop.set()
        t.join(2)
        time.sleep(0.4)
        cap = env.captures[0]
        r = cap.status()["result"]
        frames = [x.frame for x in read_frames(os.path.join(env.dir, r["files"][0]))]
        assert frames[0].ts < match_ts - 0.2e9, (match_ts - frames[0].ts) / 1e9
        assert r["trigger"]["detail"].startswith("timeline: crash: m1: *** HardFault")
        items = tl.items(0, 10000)["items"]
        marks = [it for it in items if it["kind"] == "mark"]
        assert any(m["source"] == f"can:{bid}" and "HardFault" in m["text"] for m in marks)
        assert any(m["source"] == "serial:m1" and m["text"].startswith("obd:") for m in marks)
        assert "CAN timeline mark: obd" in env.runner.tracer.notes[0]
        rules = tl.status()["params"]["rules"]
        assert rules[0]["fired"] == 1 and rules[0]["captures"] == [cap.id], rules
        # export of a window: text, CSV, JSON
        start = int(marks[0]["ts"]) - 50_000_000
        end = int(marks[0]["ts"]) + 50_000_000
        for fmt in ("text", "csv", "json"):
            out = io.BytesIO()
            n = tl.export(out, fmt, start_ns=start, end_ns=end)
            text = out.getvalue().decode("utf-8")
            assert n > 0, fmt
            if fmt == "json":
                rows = json.loads(text)
                assert len(rows) == n and any(r["kind"] == "mark" for r in rows)
            elif fmt == "csv":
                rows = list(csv.reader(io.StringIO(text)))
                assert rows[0][:4] == ["seq", "time", "source", "kind"] and len(rows) == n + 1
            else:
                assert len(text.splitlines()) == n and "!! crash" in text, text[:400]
        path = os.path.join(env.dir, "tl.txt")
        assert tl.export(path, "text") > 0 and os.path.getsize(path) > 0
        tl.stop()
        assert tl.wait(3)
    finally:
        env.close()
    print("cross triggers: a serial text starts a capture reaching back before it and marks "
          "the CAN side; a CAN frame marks the serial side and notes it in its trace; export "
          "as text, CSV, JSON  OK")


def test_serial_trigger_of_a_capture():
    env = Env("tl-strig")
    try:
        cap = env.capture(env.hub.bus.id, {"start": {"kind": "serial", "mapping": "m1",
                                                     "pattern": "ASSERT"}, "post_s": 0.1},
                          user="op", role="operator")
        trig = SerialTrigger(env.sup, env.loop, cap.spec.start,
                             lambda detail, _ts: cap.fire("serial", detail)).start()
        cap.watchers = [trig]
        assert _wait(lambda: env.runner.monitors, 3)
        env.serial(b"ASSERT failed: x > 0\n")
        assert cap.wait(5) and cap.state == "done", cap.status()
        assert cap.status()["result"]["trigger"]["detail"] == "serial: m1: ASSERT failed: x > 0"
        assert _wait(lambda: not env.runner.monitors, 2), "the tap goes with the capture"
        assert trig.matches == 1
        # a tap alone: bounded, counts what it drops
        tap = SerialTap(env.sup, env.loop, "m1")
        tap.MAX_BYTES = 10
        tap.start()
        assert _wait(lambda: env.runner.monitors, 3)
        env.serial(b"12345678")
        env.serial(b"abcdef")
        assert tap.dropped == 6 and [d for _t, _d, d in tap.take()] == [b"12345678"]
        tap.stop()
        assert _wait(lambda: not env.runner.monitors, 2)
        assert Trigger.from_dict({"kind": "serial", "mapping": "m1", "pattern": "x"})
    finally:
        env.close()
    print("serial trigger: a capture armed on a serial text fires on it; a tap is bounded "
          "and lets go  OK")


if __name__ == "__main__":
    test_text_matcher()
    test_merge_order_sources_bounds()
    test_cross_triggers_and_export()
    test_serial_trigger_of_a_capture()
    print("\nPASS: CAN timeline")
