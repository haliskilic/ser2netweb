"""Serial + CAN timeline (ser2netweb/can/timeline.py): the edges, against stand-ins for the
hub (open_session / close_session / link, frames and events pushed into the port the
timeline opened), for a mapping's runner and for the event loop (one that runs a call at
once, and a closed one).

Checked: every refusal of a timeline's spec and of a rule (with its message); a bus that
stops (a mark, the port let go) and a hub that started afresh (taken again, a stopped one
not); bus states from events and from error frames fire "state" rules (none on the first
state without a list, none outside the list); frames and serial bytes the timeline could
not take are counted per source with a "lost" item; an item that comes after a later one
was placed is put at the end as `late`; a rule's own mark targets, a capture without a
record manager, a capture the record manager refuses (its code kept); the time limit
ends it (done, "max_s reached"); a failure in its thread ends it in "error" with the
reason and lets go of every port; the serial tap: a closed loop, a stopped tap, a runner
replaced while attached, a runner whose discard fails; the text matcher's bounds; a
serial trigger's bad regex, holdoff and a callback that raises; export: an unknown format,
error frames as text, CSV cells that a spreadsheet would run as a formula.

Pure Python, no sockets, no event loop thread. Run: python3 tests/can/test_can_timeline_edge.py
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.can.errors import CAN_ERR_BUSOFF, CAN_ERR_CRTL
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_TX, Frame
from ser2netweb.can.jobs import JobError
from ser2netweb.can.record import Trigger
from ser2netweb.can.timeline import (FROM_DEVICE, PATTERN_MAX, RULES_MAX, SOURCES_MAX,
                                     TO_DEVICE, Item, Rule, SerialTap, SerialTrigger,
                                     TextMatcher, Timeline, TimelineSpec, _call_in_loop,
                                     _item_text, item_json)


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


def _refused(fn, code="bad-request", text=""):
    try:
        fn()
    except JobError as e:
        assert e.code == code, (e.code, e.detail)
        assert text in e.detail, (text, e.detail)
        return e.detail
    raise AssertionError(f"no JobError {code} {text!r}")


class FakeHub:
    """What a timeline needs of a hub: sessions (the port is the sink), link(), state."""

    def __init__(self, bid, link_state="", state="running", close_fails=False):
        self.bus = SimpleNamespace(id=bid)
        self.state = state
        self.link_state = link_state
        self.sinks = []
        self.closed = []
        self.close_fails = close_fails

    def open_session(self, kind, user, role, peer, may_tx, sink, **kw):
        assert kind == "job" and may_tx is False and kw["want_errors"] is True
        self.sinks.append(sink)
        return len(self.sinks)

    def close_session(self, session):
        self.closed.append(session)
        if self.close_fails:
            raise RuntimeError("close failed")

    def link(self):
        return SimpleNamespace(state=self.link_state)

    @property
    def sink(self):
        return self.sinks[-1]


class SyncLoop:
    """An event loop stand-in that runs a call at once; call_later is kept, not run."""

    def __init__(self):
        self.later = []

    def call_soon_threadsafe(self, fn, *args):
        fn(*args)

    def call_later(self, delay, fn):
        handle = SimpleNamespace(cancelled=False, fn=fn)
        handle.cancel = lambda: setattr(handle, "cancelled", True)
        self.later.append(handle)
        return handle


class Runner:
    def __init__(self, discard_fails=False):
        self.monitors = set()
        self.discard_fails = discard_fails
        self.tracer = SimpleNamespace(active=True, notes=[])
        self.tracer.annotate = self.tracer.notes.append

    def add_traffic_monitor(self, mon):
        self.monitors.add(mon)

    def discard_traffic_monitor(self, mon):
        if self.discard_fails:
            raise RuntimeError("discard failed")
        self.monitors.discard(mon)

    def feed(self, direction, data):
        for mon in list(self.monitors):
            mon.feed_traffic(direction, data)


class Supervisor:
    def __init__(self, **runners):
        self.runners = dict(runners)

    def get_runner(self, mid):
        return self.runners.get(mid)


def _frame(can_id, data=b"", ts=None, flags=0, seq=1):
    return Frame(seq, time.time_ns() if ts is None else ts, 0, can_id, flags, len(data),
                 data, 0)


def _timeline(spec, hubs, **kw):
    kw.setdefault("supervisor", None)
    kw.setdefault("loop", None)
    supervisor, loop = kw.pop("supervisor"), kw.pop("loop")
    spec = TimelineSpec.from_dict(spec) if isinstance(spec, dict) else spec
    return Timeline(spec, hubs, supervisor, loop, user="op", role="operator", **kw)


def _items(tl, kind=None):
    return [it for it in tl.items(0, 10_000)["items"] if kind is None or it["kind"] == kind]


# ------------------------------------------------------------------------ specs and rules
def test_spec_and_rule_refusals():
    ok = {"buses": ["can0"], "mappings": ["m1"]}
    _refused(lambda: TimelineSpec.from_dict([]), text="timeline must be an object")
    _refused(lambda: TimelineSpec.from_dict({**ok, "colour": 1}), text="unknown key(s) colour")
    _refused(lambda: TimelineSpec.from_dict({"buses": "can0"}),
             text="timeline.buses must be a list of ids")
    _refused(lambda: TimelineSpec.from_dict({"mappings": ["bad id!"]}),
             text="timeline.mappings must be a list of ids")
    _refused(lambda: TimelineSpec.from_dict({}), text="needs a CAN bus or a mapping")
    _refused(lambda: TimelineSpec.from_dict({"buses": [], "mappings": []}),
             text="needs a CAN bus or a mapping")
    many = {"buses": [f"b{i}" for i in range(9)], "mappings": [f"m{i}" for i in range(8)]}
    _refused(lambda: TimelineSpec.from_dict(many), text=f"at most {SOURCES_MAX} sources")
    # duplicates are one source: 16 different ones are allowed
    spec = TimelineSpec.from_dict({"buses": [f"b{i}" for i in range(8)] + ["b0", "b1"],
                                   "mappings": [f"m{i}" for i in range(8)]})
    assert len(spec.buses) == 8 and spec.buses[:2] == ["b0", "b1"]
    _refused(lambda: TimelineSpec.from_dict({**ok, "rules": {"kind": "serial"}}),
             text=f"rules must be a list of at most {RULES_MAX}")
    rule = {"kind": "serial", "mapping": "m1", "pattern": "x"}
    _refused(lambda: TimelineSpec.from_dict({**ok, "rules": [rule] * (RULES_MAX + 1)}),
             text=f"rules must be a list of at most {RULES_MAX}")
    assert len(TimelineSpec.from_dict({**ok, "rules": [rule] * RULES_MAX}).rules) == RULES_MAX
    for bad in (True, 99, 2_000_001, 100.0, "1000"):
        _refused(lambda bad=bad: TimelineSpec.from_dict({**ok, "max_items": bad}),
                 text="max_items must be 100 to 2000000")
    for good in (100, 2_000_000):
        assert TimelineSpec.from_dict({**ok, "max_items": good}).max_items == good
    _refused(lambda: TimelineSpec.from_dict({**ok, "max_mb": 0}), text="max_mb must be between")
    _refused(lambda: TimelineSpec.from_dict({**ok, "hold_ms": -1}), text="hold_ms must be")
    _refused(lambda: TimelineSpec.from_dict({**ok, "label": "x" * 65}), text="label must be")
    # a rule's sources must be the timeline's own
    _refused(lambda: TimelineSpec.from_dict({**ok, "rules": [{**rule, "mapping": "m2"}]}),
             text="rules[0].mapping is not a source")
    can_rule = {"kind": "can", "bus": "can1", "trigger": {"kind": "frame", "can_id": "100"}}
    _refused(lambda: TimelineSpec.from_dict({**ok, "rules": [rule, can_rule]}),
             text="rules[1].bus is not a source")
    _refused(lambda: TimelineSpec.from_dict({**ok, "rules": [
        {**rule, "capture": {"post_s": 1}, "capture_bus": "can9"}]}),
        text="rules[0].capture_bus is not a source")
    # capture_bus without a capture is not looked at
    spec = TimelineSpec.from_dict({**ok, "rules": [{**rule, "capture_bus": "can9"}]})
    assert spec.rules[0].capture is None and spec.rules[0].id == "r1"
    # rules themselves
    w = "timeline.rules[0]"
    for bad, text in (
            ({**rule, "kind": "modbus"}, f"{w}.kind must be serial or can"),
            ({**rule, "mark": "can:can0"}, f"{w}.mark must be a list of sources"),
            ({**rule, "mark": ["can:can0", 3]}, f"{w}.mark must be a list of sources"),
            ({**rule, "capture": [1]}, f"{w}.capture must be an object"),
            ({**rule, "capture": {"post_s": "long"}}, "post_s must be a number"),
            ({**rule, "regex": "yes"}, f"{w}.regex must be true or false"),
            ({**rule, "holdoff_ms": 3_600_001}, f"{w}.holdoff_ms must be between"),
            ({**rule, "pattern": ""}, ".pattern must not be empty"),
            ({**rule, "pattern": "(", "regex": True}, ".pattern:"),
            ({**rule, "direction": "up"}, ".direction must be rx, tx or both"),
            ({**rule, "pattern": "x" * (PATTERN_MAX + 1)}, f"{w}.pattern must be a text"),
            ({"kind": "can", "bus": "not a bus!", "trigger": {"kind": "frame"}},
             f"{w}.bus must be a CAN bus id"),
            ({"kind": "can", "bus": "can0", "trigger": {"kind": "external"}},
             f"{w}.trigger.kind must be frame, error or state"),
            ({"kind": "can", "bus": "can0", "trigger": {"kind": "serial", "mapping": "m1",
                                                        "pattern": "x"}},
             f"{w}.trigger.kind must be frame, error or state"),
            ({"kind": "can", "bus": "can0", "trigger": {"kind": "state",
                                                        "states": ["sleepy"]}},
             "Not a bus state: sleepy")):
        _refused(lambda bad=bad: TimelineSpec.from_dict({**ok, "rules": [bad]}), text=text)
    # the start of a rule's capture is the rule's own: a given one is dropped
    spec = TimelineSpec.from_dict({**ok, "rules": [
        {**rule, "capture": {"start": {"kind": "frame", "can_id": "1"}, "post_s": 0.5}}]})
    assert spec.rules[0].capture == {"post_s": 0.5}
    d = spec.to_dict()
    assert d["rules"][0]["trigger"] is None and d["rules"][0]["id"] == "r1"
    assert json.loads(json.dumps(d)) == d
    can = Rule.from_dict(can_rule)
    assert can.to_dict()["trigger"]["kind"] == "frame" and can.to_dict()["mark"] == []
    print("spec and rules: every refusal with its message, bounds, duplicates, a rule's "
          "sources, the capture's start dropped  OK")


# ------------------------------------------------------------------------ the CAN side
def test_bus_stops_restarts_and_states():
    hub = FakeHub("can0", link_state="error-active")
    hubs = {"can0": hub}
    tl = _timeline({"buses": ["can0"], "hold_ms": 0, "rules": [
        {"kind": "can", "bus": "can0", "label": "any-state",
         "trigger": {"kind": "state"}, "holdoff_ms": 0},
        {"kind": "can", "bus": "can0", "label": "off", "mark": ["can:can0"],
         "trigger": {"kind": "state", "states": ["bus-off"]}, "holdoff_ms": 0},
        {"kind": "can", "bus": "can0", "label": "frame", "holdoff_ms": 0,
         "trigger": {"kind": "frame", "can_id": "7E8"}}]},
        hubs, resolve=lambda bid: hubs.get(bid))
    tl.start()
    assert tl._link["can0"] == "error-active", "the link's state when it attached"
    try:
        port = hub.sink
        # the same state again: nothing; error-passive: "any change" fires, bus-off's not
        port.event("state", {"link": {"state": "error-active"}})
        port.event("state", {"link": {"state": "error-passive"}})
        port.event("state", {"link": {}})                    # no state: ignored
        port.event("state", {"link": {"state": "sleeping"}})  # not a state: ignored
        assert _wait(lambda: len(_items(tl, "mark")) >= 1), tl.status()
        # an error frame that reports bus-off: both rules (one to its own mark target)
        port.frames([_frame(CAN_ERR_FLAG | CAN_ERR_BUSOFF, bytes(8))])
        assert _wait(lambda: len(_items(tl, "mark")) >= 3), _items(tl)
        # an error frame that reports no state (a bus error alone): no rule
        port.frames([_frame(CAN_ERR_FLAG | 0x008, bytes(8))])
        # a controller warning: error-warning ("any change" again)
        port.frames([_frame(CAN_ERR_FLAG | CAN_ERR_CRTL, bytes([0, 0x04, 0, 0, 0, 0, 0, 0]))])
        assert _wait(lambda: len(_items(tl, "mark")) >= 4), _items(tl)
        marks = [(m["source"], m["text"]) for m in _items(tl, "mark")]
        assert marks == [("can:can0", "any-state: bus state error-passive"),
                         ("can:can0", "any-state: bus state bus-off"),
                         ("can:can0", "off: bus state bus-off"),
                         ("can:can0", "any-state: bus state error-warning")], marks
        rules = tl.status()["params"]["rules"]
        assert [r["fired"] for r in rules] == [3, 1, 0] and rules[1]["last_fired"]
        errs = [it for it in _items(tl, "frame") if it["err"]]
        assert len(errs) == 3 and errs[0]["id"] == f"{CAN_ERR_BUSOFF:08X}" and not errs[0]["rtr"]
        # the bus stops: a mark, the port let go; its hub "stopped": not taken again
        hub.state = "stopped"
        port.event("closed", {"reason": "the bus stopped"})
        assert _wait(lambda: any(m["text"] == "the CAN bus stopped"
                                 for m in _items(tl, "mark")))
        assert _wait(lambda: tl.status()["result"]["sources"] ==
                     [{"source": "can:can0", "attached": False}])
        tl._next_check = 0
        time.sleep(3 * tl.TICK_S)
        assert len(hub.sinks) == 1, "a stopped hub is not taken again"
        # the hub started afresh (a new object): taken again, its frames come in
        hub2 = FakeHub("can0", link_state="bus-off")
        hubs["can0"] = hub2
        tl._next_check = 0
        assert _wait(lambda: hub2.sinks), "attached to the new hub"
        assert tl.hubs["can0"] is hub2 and tl._link["can0"] == "bus-off"
        hub2.sink.frames([_frame(0x321, b"\x01")])
        assert _wait(lambda: any(f["id"] == "321" for f in _items(tl, "frame")))
        # and once more while it holds the port of the second: the old one is closed (a
        # close that fails does not keep the new hub out)
        hub2.close_fails = True
        hub3 = FakeHub("can0")
        hubs["can0"] = hub3
        tl._next_check = 0
        assert _wait(lambda: hub3.sinks) and _wait(lambda: hub2.closed == [1])
    finally:
        tl.stop("op")
        assert tl.wait(3) and tl.state == "done" and tl.finished
    st = tl.status()
    assert st["result"]["stopped_by"] == "op" and st["result"]["end_reason"] == "stopped by op"
    assert hub3.closed == [1], "let go when it ends"
    print("CAN side: states from events and error frames fire state rules (not the first, "
          "not outside the list); a stopped bus is marked and let go; a new hub is taken "
          "again, a stopped one not  OK")


def test_lost_frames_late_items_and_marks():
    hub = FakeHub("can0")
    tl = _timeline({"buses": ["can0"], "hold_ms": 0, "rules": [
        {"kind": "can", "bus": "can0", "label": "hit", "mark": ["serial:elsewhere"],
         "trigger": {"kind": "frame", "can_id": "7DF"}, "holdoff_ms": 60_000,
         "capture": {"post_s": 0.1}}]}, {"can0": hub})
    tl.PORT_FRAMES = 3
    tl.start()
    try:
        port = hub.sink
        now = time.time_ns()
        port.frames([_frame(0x100 + i, bytes([i]), ts=now + i, seq=i + 1) for i in range(5)])
        assert _wait(lambda: _items(tl, "lost")), tl.status()
        lost = _items(tl, "lost")
        assert lost[0]["text"] == "2 frame(s) not taken (the timeline could not keep up)"
        assert tl.status()["result"]["lost"] == {"can:can0": 2}
        assert [f["id"] for f in _items(tl, "frame")] == ["100", "101", "102"]
        # a frame older than one already placed: at the end, counted as late
        port.frames([_frame(0x0AA, b"", ts=now - 5_000_000_000)])
        assert _wait(lambda: tl.status()["result"]["late"] == 1)
        last = tl.items(0, 10_000)["items"][-1]
        assert last["id"] == "0AA" and last["late"] is True
        assert all("late" not in it for it in _items(tl)[:-1])
        # a rule's own mark target; its capture: no record manager, nothing started
        port.frames([_frame(0x7DF, b"\x02\x01\x00"), _frame(0x7DF, b"\x02\x01\x00")])
        assert _wait(lambda: _items(tl, "mark"))
        time.sleep(3 * tl.TICK_S)
        marks = _items(tl, "mark")
        assert [(m["source"], m["text"][:9]) for m in marks] == [("serial:elsewhere",
                                                                  "hit: fram")], marks
        r = tl.status()["params"]["rules"][0]
        assert r["fired"] == 1 and r["captures"] == [], "holdoff: once; no capture"
    finally:
        tl.cancel("op")
        assert tl.wait(3) and tl.state == "cancelled"
    print("CAN side: frames a full port drops are counted with a lost item; a late item is "
          "placed at the end and flagged; a rule's own mark target, holdoff, no records  OK")


class Records:
    """The record manager's capture() for a timeline: refuses bus "busy"."""

    def __init__(self):
        self.started = []

    def capture(self, bid, spec, *, user, role, peer="", wait=True):
        if bid == "busy":
            raise JobError("busy", "The bus has a capture running.")
        job = SimpleNamespace(id=f"c{len(self.started) + 1}", bid=bid, spec=spec, fires=[],
                              wait=wait)
        job.fire = lambda kind, text, ts=None: job.fires.append((kind, text, ts))
        self.started.append(job)
        return job


def test_captures_refused_and_started():
    hubs = {"can0": FakeHub("can0"), "busy": FakeHub("busy")}
    records = Records()
    tl = _timeline({"buses": ["can0", "busy"], "hold_ms": 0, "rules": [
        {"kind": "can", "bus": "can0", "label": "x", "holdoff_ms": 0,
         "trigger": {"kind": "frame", "can_id": "123"}, "capture": {"post_s": 0.2}}]},
        hubs, records=records, resolve=hubs.get)
    tl.start()
    try:
        ts = time.time_ns()
        hubs["can0"].sink.frames([_frame(0x123, b"\x09", ts=ts)])
        assert _wait(lambda: tl.status()["params"]["rules"][0]["captures"]), tl.status()
        caps = tl.status()["params"]["rules"][0]["captures"]
        assert caps == ["c1", "busy: busy"], caps
        job = records.started[0]
        assert job.bid == "can0" and job.spec["start"]["kind"] == "external"
        assert job.wait is False, "the timeline's thread waits for no database reading"
        assert job.spec["post_s"] == 0.2 and job.spec["start"]["note"].startswith("x: frame")
        assert job.fires == [("timeline", job.spec["start"]["note"], ts)]
        # the marks went to the other side: there is none, so to the bus itself
        assert [m["source"] for m in _items(tl, "mark")] == ["can:can0"]
    finally:
        tl.stop()
        assert tl.wait(3)
    assert tl.status()["result"]["end_reason"] == "stopped"
    print("captures: one per bus of the timeline; a refusal keeps its code, the others "
          "start and are fired at the frame's time  OK")


def test_time_limit_and_failure():
    tl = _timeline({"buses": ["can0"], "max_s": 0.15}, {"can0": FakeHub("can0")})
    tl.start()
    assert tl.wait(5) and tl.state == "done", tl.status()
    assert tl.status()["result"]["end_reason"] == "max_s reached"
    assert tl.status()["error"] is None
    # a failure in its thread: "error" with the reason, every port let go even when the
    # hub's close fails
    hub = FakeHub("can0", close_fails=True)

    def resolve(bid):
        raise RuntimeError("the manager is gone")
    tl = _timeline({"buses": ["can0"]}, {"can0": hub}, resolve=resolve)
    tl.start()
    assert tl.wait(5) and tl.state == "error", tl.status()
    st = tl.status()
    assert st["error"] == {"code": "internal", "detail": "the manager is gone"}, st["error"]
    assert hub.closed == [1] and tl._ports == {}
    assert st["ended"] and st["result"]["sources"] == [{"source": "can:can0",
                                                        "attached": False}]
    # a failure without a text gives its type
    tl = _timeline({"buses": ["can0"]}, {"can0": FakeHub("can0")},
                   resolve=lambda bid: (_ for _ in ()).throw(KeyError()))
    tl.start()
    assert tl.wait(5) and tl.status()["error"] == {"code": "internal", "detail": "KeyError"}
    # a rule whose pattern was changed after the checks: refused when it starts
    spec = TimelineSpec.from_dict({"mappings": ["m1"], "rules": [
        {"kind": "serial", "mapping": "m1", "pattern": "x"}]})
    spec.rules[0].pattern, spec.rules[0].regex = "(", True
    tl = _timeline(spec, {}, supervisor=Supervisor(), loop=SyncLoop())
    _refused(tl.start, text="rule r1:")
    assert tl.state == "starting" and not tl.taps
    print("life: the time limit ends it (done, max_s reached); a failure in its thread ends "
          "it in error with the reason (or the type) and lets go; a bad rule refused  OK")


# ------------------------------------------------------------------------ the serial side
def test_serial_tap_edges():
    # a closed loop (the application is ending): nothing raised, nothing attached
    loop = asyncio.new_event_loop()
    loop.close()
    _call_in_loop(loop, lambda: None)
    tap = SerialTap(Supervisor(m1=Runner()), loop, "m1").start()
    tap.stop()
    assert tap.attaches == 0 and not tap.attached
    # a runner replaced while the tap is attached: let go of the old one
    r1, r2 = Runner(), Runner()
    sup = Supervisor(m1=r1)
    sl = SyncLoop()
    tap = SerialTap(sup, sl, "m1").start()
    assert tap.attached and r1.monitors == {tap} and tap.attaches == 1
    assert len(sl.later) == 1, "checks again later"
    sup.runners["m1"] = r2
    tap._check()
    assert r1.monitors == set() and r2.monitors == {tap} and tap.attaches == 2
    tap._check()
    assert tap.attaches == 2, "the same runner: nothing to do"
    # the mapping is gone: not attached, looked for again
    del sup.runners["m1"]
    tap._check()
    assert not tap.attached and r2.monitors == set()
    sup.runners["m1"] = r2
    tap._check()
    assert tap.attached and tap.attaches == 3
    # stopped: what still comes is not taken, a check does nothing, the handle is cancelled
    r2.feed(FROM_DEVICE, b"before")
    tap.stop()
    assert sl.later[-1].cancelled and r2.monitors == set() and not tap.attached
    r2.monitors.add(tap)
    r2.feed(FROM_DEVICE, b"after")
    assert [d for _t, _d, d in tap.take()] == [b"before"]
    n = len(sl.later)
    tap._check()
    assert len(sl.later) == n and not tap.attached
    # a runner whose discard fails: the tap lets go of it anyway
    bad = Runner(discard_fails=True)
    tap = SerialTap(Supervisor(m1=bad), SyncLoop(), "m1").start()
    assert tap.attached
    tap.stop()
    assert not tap.attached and tap._runner is None
    # empty data is not an item
    tap = SerialTap(Supervisor(), SyncLoop(), "m1")
    tap.feed_traffic(FROM_DEVICE, b"")
    assert tap.take() == [] and not tap.ready.is_set()
    print("serial tap: a closed loop, a runner replaced while attached (old let go), a "
          "mapping gone and back, stopped (nothing taken), a failing discard  OK")


def test_text_matcher_bounds():
    for bad in ("", "x" * (PATTERN_MAX + 1)):
        try:
            TextMatcher(bad)
        except ValueError as e:
            assert f"1 to {PATTERN_MAX} characters" in str(e)
        else:
            raise AssertionError(f"pattern of {len(bad)} accepted")
    assert TextMatcher("x" * PATTERN_MAX)
    m = TextMatcher("ok", ignore_case=True, direction="tx")
    assert m.feed(TO_DEVICE, b"\xc3") == [], "half a character: no text yet"
    assert m.feed(TO_DEVICE, b"\xa9 OK\n") == ["é OK"]
    assert m.feed(FROM_DEVICE, b"ok\n") == [], "tx only"
    # undecodable bytes are replaced; a CR LF line ends without the CR
    m = TextMatcher("bad")
    assert m.feed(FROM_DEVICE, b"\xff\xfebad\r\n") == ["��bad"]
    # the reported line is the last 200 characters of it
    assert m.feed(FROM_DEVICE, b"y" * 300 + b"bad\n") == ["y" * 197 + "bad"]
    print("text matcher: pattern length bounds, a cut character, case, direction, "
          "replacement characters, the line reported cut to 200  OK")


def test_serial_trigger_edges():
    _refused(lambda: SerialTrigger(Supervisor(), SyncLoop(),
                                   Trigger(kind="serial", mapping="m1", pattern="(",
                                           regex=True), lambda line, ts: None),
             text="serial trigger:")
    _refused(lambda: SerialTrigger(Supervisor(), SyncLoop(),
                                   Trigger(kind="serial", mapping="m1", pattern=""),
                                   lambda line, ts: None),
             text="serial trigger: a pattern of 1 to")
    runner = Runner()
    calls = []

    def on_match(line, _ts):
        calls.append(line)
        raise RuntimeError("the capture is gone")
    trig = SerialTrigger(Supervisor(m1=runner), SyncLoop(),
                         Trigger(kind="serial", mapping="m1", pattern="PANIC"), on_match,
                         holdoff_s=60).start()
    try:
        assert runner.monitors == {trig.tap}
        runner.feed(FROM_DEVICE, b"PANIC one\n")
        assert _wait(lambda: trig.matches == 1)
        runner.feed(FROM_DEVICE, b"PANIC two\n")        # within the holdoff
        assert _wait(lambda: not trig.tap.ready.is_set())
        time.sleep(0.05)
        assert trig.matches == 1 and calls == ["m1: PANIC one"]
        assert trig._thread.is_alive(), "a failing callback does not end the thread"
        trig.holdoff_s = 0
        runner.feed(FROM_DEVICE, b"PANIC three\n")
        assert _wait(lambda: trig.matches == 2) and calls[-1] == "m1: PANIC three"
    finally:
        trig.stop()
    trig._thread.join(3)
    assert not trig._thread.is_alive() and runner.monitors == set()
    print("serial trigger: bad patterns refused as bad-request; at most one match per "
          "holdoff; a callback that raises does not end it  OK")


def test_serial_lost_annotate_and_mark():
    runner = Runner()
    sup = Supervisor(m1=runner)
    hub = FakeHub("can0")
    tl = _timeline({"buses": ["can0"], "mappings": ["m1"], "hold_ms": 0, "rules": [
        {"kind": "serial", "mapping": "m1", "pattern": "ERR", "label": "err",
         "mark": ["serial:m1"], "annotate": True, "holdoff_ms": 0},
        {"kind": "can", "bus": "can0", "label": "frame", "annotate": True, "holdoff_ms": 0,
         "trigger": {"kind": "frame", "can_id": "1ABCDEF0x"}}]},
        {"can0": hub}, supervisor=sup, loop=SyncLoop())
    tl.start()
    try:
        tap = tl.taps["m1"]
        assert runner.monitors == {tap}
        tap.MAX_BYTES = 8
        runner.feed(FROM_DEVICE, b"ERR 1\n")
        runner.feed(FROM_DEVICE, b"0123456789")          # more than it holds: dropped
        assert _wait(lambda: _items(tl, "lost")), tl.status()
        lost = _items(tl, "lost")
        assert lost == [{**lost[0], "source": "serial:m1",
                         "text": "10 byte(s) not taken (the timeline could not keep up)"}]
        assert tl.status()["result"]["lost"] == {"serial:m1": 10}
        # its own mark target (the serial side), and a note in its own trace
        marks = _items(tl, "mark")
        assert [(m["source"], m["text"]) for m in marks] == [("serial:m1", "err: m1: ERR 1")]
        assert runner.tracer.notes == ["CAN timeline mark: err: m1: ERR 1"]
        # an extended identifier frame marks the serial side and notes it there
        hub.sink.frames([_frame(0x1ABCDEF0 | CAN_EFF_FLAG, b"\x01")])
        assert _wait(lambda: len(runner.tracer.notes) == 2), runner.tracer.notes
        assert runner.tracer.notes[1].startswith("CAN timeline mark: frame: ")
        # a tracer that is not active, a runner gone: no note, no failure
        runner.tracer.active = False
        hub.sink.frames([_frame(0x1ABCDEF0 | CAN_EFF_FLAG, b"\x02")])
        assert _wait(lambda: len(_items(tl, "mark")) == 3)
        del sup.runners["m1"]
        hub.sink.frames([_frame(0x1ABCDEF0 | CAN_EFF_FLAG, b"\x03")])
        assert _wait(lambda: len(_items(tl, "mark")) == 4)
        assert len(runner.tracer.notes) == 2
        frames = _items(tl, "frame")
        assert frames[0]["id"] == "1ABCDEF0x" and frames[0]["dir"] == "rx"
    finally:
        tl.stop()
        assert tl.wait(3) and tl.state == "done"
    assert runner.monitors == set()
    print("serial side: bytes a full tap drops are counted with a lost item; a rule's own "
          "mark target; notes only into an active tracer of a running mapping  OK")


# ------------------------------------------------------------------------ export
def test_export_edges():
    tl = _timeline({"buses": ["can0"], "mappings": ["m1"], "hold_ms": 0},
                   {"can0": FakeHub("can0")}, supervisor=Supervisor(), loop=SyncLoop())
    _refused(lambda: tl.export(io.BytesIO(), "xlsx"), text="format must be one of text, csv")
    ts = 1_700_000_000_123_456_789
    rows = [
        Item(ts, "can:can0", "frame", "rx", _frame(CAN_ERR_FLAG | CAN_ERR_BUSOFF,
                                                    bytes([0, 1, 2, 3, 4, 5, 6, 7]), ts=ts),
             b"", ""),
        Item(ts + 1, "can:can0", "frame", "tx", _frame(0x123 | CAN_RTR_FLAG, b"", ts=ts + 1,
                                                       flags=F_TX)._replace(length=4), b"",
             ""),
        Item(ts + 2, "can:can0", "frame", "rx", _frame(0x7FF, b"", ts=ts + 2), b"", ""),
        Item(ts + 3, "serial:m1", "data", "rx", None, b"=1+1\n", "=1+1\n"),
        Item(ts + 4, "serial:m1", "data", "tx", None, b"@cmd", "@cmd"),
        Item(ts + 5, "serial:m1", "mark", "", None, b"", "-crash: m1: x"),
        Item(ts + 6, "serial:m1", "mark", "", None, b"", "+one"),
        Item(ts + 7, "can:can0", "lost", "", None, b"", "3 frame(s) not taken"),
    ]
    with tl._lock:
        for i, it in enumerate(rows, 1):
            tl._final.append((i, it, i == 8))
        tl._seq = len(rows)
    out = io.BytesIO()
    assert tl.export(out, "text") == len(rows)
    lines = out.getvalue().decode("utf-8").splitlines()
    assert lines[0].endswith("can:can0 RX ERROR 00 01 02 03 04 05 06 07"), lines[0]
    assert ".123456 " in lines[0], "microseconds in the time"
    assert lines[1].endswith("can:can0 TX       123 [4] remote"), lines[1]
    assert lines[2].endswith("can:can0 RX       7FF [0]"), lines[2]
    assert lines[3].endswith("serial:m1 RX '=1+1\\n'"), lines[3]
    assert lines[5].endswith("serial:m1 !! -crash: m1: x"), lines[5]
    out = io.BytesIO()
    tl.export(out, "csv")
    table = list(csv.reader(io.StringIO(out.getvalue().decode("utf-8"))))
    cells = [r[8] for r in table[1:]]
    assert cells[3:7] == ["'=1+1\n", "'@cmd", "'-crash: m1: x", "'+one"], cells
    assert cells[7] == "3 frame(s) not taken"
    assert table[1][5] == f"{CAN_ERR_BUSOFF:08X}" and table[2][5] == "123"
    out = io.BytesIO()
    tl.export(out, "json", start_ns=ts + 1, end_ns=ts + 7, sources=["can:can0"])
    got = json.loads(out.getvalue())
    assert [g["seq"] for g in got] == [2, 3, 8] and got[0]["rtr"] is True
    assert got[-1]["late"] is True and got[-1]["kind"] == "lost"
    # nothing in the window: an empty array, still JSON
    out = io.BytesIO()
    assert tl.export(out, "json", start_ns=ts + 100) == 0 and json.loads(out.getvalue()) == []
    # item_json of a late data item; the window by source
    j = item_json(9, rows[3], late=True)
    assert j == {"seq": 9, "ts": str(ts + 3), "source": "serial:m1", "kind": "data",
                 "dir": "rx", "data": b"=1+1\n".hex(), "text": "=1+1\n", "late": True}
    assert _item_text(rows[7]).endswith("can:can0 !! 3 frame(s) not taken")
    assert [s for s, _i, _l in tl.window(sources=["serial:m1"])] == [4, 5, 6, 7]
    print("export: unknown format refused; error frames, remote requests and empty frames "
          "as text; CSV cells starting = + - @ quoted; a JSON window by time and source  OK")


def main():
    test_spec_and_rule_refusals()
    test_bus_stops_restarts_and_states()
    test_lost_frames_late_items_and_marks()
    test_captures_refused_and_started()
    test_time_limit_and_failure()
    test_serial_tap_edges()
    test_text_matcher_bounds()
    test_serial_trigger_edges()
    test_serial_lost_annotate_and_mark()
    test_export_edges()
    print("\nPASS: CAN timeline edges")


if __name__ == "__main__":
    main()
