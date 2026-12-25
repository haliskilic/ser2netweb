"""A CAN bus on MQTT (ser2netweb/can/mqtt.py) at its edges, the bus on the simulated bus:

  * pure parts: booleans as numbers, a message's signals that are no object or unknown,
    a command's ref that is no scalar, a Sparkplug Double;
  * a frame of a command with a number as its id or data, or with rtr / fd / brs that are
    no booleans, is refused (as the REST API does);
  * the plain bridge with a stand-in publisher (no broker, no paho): an mqtt.frame_ids it
    can't read publishes no frame; with mqtt.signals off no signal is published; the bus's
    state goes out again when it changes; frames beyond the queue are dropped and counted;
    a publishing step that fails is logged and the next one runs; a command while the bus
    has no session is answered "stopped"; one whose frame is never acknowledged is
    answered "pending" after RESULT_TIMEOUT_S, one whose frame a settings change drops
    "failed" with the reason, one whose frame still waits at the stop "stopped"; batches
    of BATCH_MAX frames go out at once, the last, unfinished one at the stop; while paho
    still sends what it has, frames wait here (OUT_MAX bytes handed over at a time, the
    oldest dropped and counted), those that come while the broker is away are counted as
    dropped (QoS 0), at QoS 1 what paho keeps unacknowledged is limited, with room for the
    rest, and what it refuses is dropped, not published; a value published again after a
    reconnect or a refused DCMD keeps the time of its frame; every page of a multiplexed
    message is published, also at a reconnect; the listeners go with the bridge;
  * Sparkplug B through the test broker (paho-mqtt): with a primary host, the node
    subscribes to its STATE topics and births only once it is online (values seen before
    are in the DBIRTH); DCMDs for an unknown device, that can't be decoded, with an unknown
    or null metric (ignored, logged), a boolean, a signed value carried in the unsigned
    field without a datatype, a value out of the signal's range (refused, the bus's value
    reported back; nothing reported for a message never seen); databases read again: the
    devices of the new ones are born again, the old ones' values forgotten; a reading that
    ends while the bridge starts (before it listens for new databases) gives the node its
    devices all the same (stand-in publisher);
  * (#280) while the bus reads its databases (its start, an attach), commands on <base>/send
    that name a message and Sparkplug DCMDs wait for the reading, the commands after them
    behind them (sent in the order they came), one by identifier with none waiting at
    once; past signals.LOAD_WAIT_S handled with what there is; after a reading that failed
    refused as before; still waiting at the stop: answered "stopped" (with why: the bus's
    stop, a restart for new settings); handed on one per step of the event loop when the
    reading ends (150: in order, the loop free between two); a command or DCMD too large
    to be read refused as it comes, never held (stand-in publishers, no broker).

The broker part needs paho-mqtt (SKIP without it; SER2NETWEB_OPTIONAL_TESTS=1 makes that a
failure) and binds 127.0.0.1. Run: python3 tests/can/test_can_mqtt_edges.py
"""
import asyncio
import json
import logging
import os
import sys
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import DBC, RATE, load_db, make_hub
from tests._optional import need

from ser2netweb.can import mqtt as cm
from ser2netweb.can import signals as sg
from ser2netweb.can.backend import BusSettings
from ser2netweb.can.decode import dbc
from ser2netweb.can.frame import Frame
from ser2netweb.can.hub import CollectSink
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.engine import sparkplug, sparkplug_node


class _Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def lines(self):
        return [r.getMessage() for r in list(self.records)]


def _logger(name):
    log = logging.getLogger(f"test_can_mqtt_edges.{name}")
    log.setLevel(logging.DEBUG)
    log.propagate = False
    records = _Records()
    log.handlers = [records]
    return log, records


async def until(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def _refused(fn, fragment):
    try:
        fn()
    except cm.CommandError as e:
        assert fragment in str(e), (fragment, str(e))
        return
    raise AssertionError(f"not refused: {fragment}")


def test_pure_parts():
    assert cm.number_text(True) == "1" and cm.number_text(False) == "0"
    assert cm.number_text(float("nan")) == "nan" and cm.number_text(7) == "7"
    name = "mqtte-pure"
    SimNode(name, "peer", RATE)
    hub = make_hub(name)
    sig = sg.BusSignals(hub)
    sig.start()
    try:
        sig.attach_models([("bus.dbc", load_db())])
        assert sig.wait_loaded(10)
        _refused(lambda: cm.parse_frame({"message": "Fast", "signals": [1, 2]}, sig, 1),
                 "signals is an object")
        _refused(lambda: cm.parse_frame({"message": "Fast", "signals": {"Nope": 1}}, sig, 1),
                 "message Fast has no signal 'Nope'")
        _refused(lambda: cm.parse_frame({"message": "Fast", "signals": {"Speed": 1e9}}, sig, 1),
                 "")
        req = cm.parse_frame({"message": "Fast", "signals": {"Speed": 12.5}}, sig, 9)
        assert req.ref == 9 and req.can_id == 0x100 and req.length == 8
    finally:
        sig.stop()
        hub.stop()
        SimBus.discard(name)
    # whole numbers by their digits, as 3.12.0 took them (a data of 0: none)
    for item, can_id, data in (({"id": 123, "data": "0102"}, 0x123, b"\x01\x02"),
                               ({"id": 0}, 0, b""), ({"id": "123", "data": 10}, 0x123, b"\x10"),
                               ({"id": 7, "data": 0}, 7, b"")):
        req = cm.parse_frame(item, None, 1)
        assert (req.can_id, req.data) == (can_id, data), (item, req)
    # any other number, and a text "true" (it would be false): refused
    for item, why in (({"id": -1, "data": "01"}, "id is text"),
                      ({"id": 12.0}, "id is text"), ({"id": True}, "id is text"),
                      ({"id": 800}, "at most 7FF"),
                      ({"id": "123", "data": -1}, "data is hex text"),
                      ({"id": "123", "data": 1.5}, "data is hex text"),
                      ({"id": "123", "data": 102}, "Not hex bytes"),
                      ({"data": "01"}, ""),
                      ({"id": "123", "rtr": "true"}, "rtr is true or false"),
                      ({"id": "123", "data": "01", "fd": "true"}, "fd is true or false"),
                      ({"id": "123", "data": "01", "fd": True, "brs": 1},
                       "brs is true or false")):
        _refused(lambda item=item: cm.parse_frame(item, None, 1), why)
    req = cm.parse_frame({"id": "123", "data": None, "fd": None, "rtr": False}, None, 3)
    assert (req.can_id, req.data, req.flags) == (0x123, b"", 0), req
    sent = cm.frame_dict(Frame(1, 5, 0, 0x123, 0, 2, b"\x01\x02", 0))   # (one read, sent back)
    assert cm.parse_frame(sent, None, 4).data == b"\x01\x02"
    ref, items, single = cm.parse_command(b'{"ref": {"a": 1}, "id": "1"}')
    assert ref is None and single and items == [{"ref": {"a": 1}, "id": "1"}], \
        "a ref that is no scalar is dropped"
    ref, items, single = cm.parse_command(b'[{"id": "1"}, {"id": "2"}]')
    assert ref is None and not single and len(items) == 2
    assert cm.metric_value(sparkplug.DataType.Double, "1.5") == 1.5
    assert cm.metric_value(sparkplug.DataType.Boolean, 2) is True
    assert cm.metric_value(sparkplug.DataType.UInt64, 3.0) == 3
    print("pure parts: booleans as numbers, signals refused (not an object, unknown, out of "
          "range), a ref that is no scalar, Sparkplug values  OK")


# ------------------------------------------------------------------ the plain bridge
class FakePub:
    """MqttPublisher as the bridge uses it, recording what it publishes."""

    def __init__(self, cfg, logger=None, subscriptions=None, accept_retained=False,
                 on_connect=None, **_kw):
        self.cfg, self.subs, self.on_connect = cfg, dict(subscriptions or {}), on_connect
        self.state = {"state": "connected", "error": ""}
        self._lock = threading.Lock()
        self.out = []

    def connect(self):
        if self.on_connect is not None:
            self.on_connect()
        return True

    def publish_raw(self, topic, payload, qos=None, retain=False):
        with self._lock:
            self.out.append((topic, payload, qos, retain))

    async def aclose(self, **_kw):   # (a Sparkplug node's: final=NDEATH)
        self.state = {"state": "off", "error": ""}

    def payloads(self, topic):
        with self._lock:
            return [p for t, p, _q, _r in self.out if t == topic]

    def json(self, topic):
        return [json.loads(p) for p in self.payloads(topic)]

    def command(self, body):
        self.subs[f"{self.cfg.base_topic}/send"](f"{self.cfg.base_topic}/send",
                                                 json.dumps(body).encode())


async def plain_bridge():
    name = "mqtte-plain"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "port": 1883, "base_topic": "t",
                               "frames": "json", "frame_ids": "zz", "commands": True,
                               "signals": False})
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    log, records = _logger("plain")
    bridge = cm.CanMqttBridge(hub, signals=sig, log=log, publisher_factory=FakePub)
    saved = (cm.FRAME_QUEUE, cm.RESULT_TIMEOUT_S)
    try:
        assert await bridge.start()
        pub = bridge.pub
        assert await until(lambda: pub.json("t/bus"))
        assert pub.json("t/bus")[-1]["state"] == "running"
        db = load_db()
        peer.send(0x100, dbc.encode(db, "Fast", {"Counter": 1, "Speed": 10, "Mode": 1,
                                                 "Crc": 0}))
        assert await until(lambda: hub.snapshot()["totals"]["rx"] >= 1
                           and sig.last_data("Fast") is not None and not bridge._frames)
        await asyncio.sleep(0.2)   # (a few publishing steps: nothing for the frame)
        assert not [t for t, *_ in pub.out if t.startswith("t/frames/")], \
            "frame_ids it can't read: no frame"
        assert not [t for t, *_ in pub.out if t.startswith("t/signals/")], "signals off"
        # the bus's state changes: published again
        SimBus.get(name).set_present(False)
        assert await until(lambda: pub.json("t/bus")[-1]["state"] == "adapter-missing", 5)
        SimBus.get(name).set_present(True)
        assert await until(lambda: pub.json("t/bus")[-1]["state"] == "running", 5)
        # more frames than the queue holds: the oldest are dropped and counted
        cm.FRAME_QUEUE = 3
        batch = [Frame(i, 0, 0, 0x100, 0, 1, b"\x01", 0) for i in range(5)]
        bridge.frames(batch)
        assert bridge.counts["frames_dropped"] >= 5, bridge.counts
        assert bridge.status()["frames_dropped"] == bridge.counts["frames_dropped"]
        cm.FRAME_QUEUE = saved[0]
        # a failing publishing step is logged, the next ones run
        real, calls = bridge._publish_status, []

        def once(now):
            calls.append(now)
            if len(calls) == 1:
                raise RuntimeError("a bug while publishing")
            return real(now)

        bridge._publish_status = once
        assert await until(lambda: len(calls) >= 3)
        assert any("publishing to MQTT failed" in m for m in records.lines()), records.lines()
        bridge._publish_status = real
        # a command while the bridge has no session: answered "stopped"
        s, bridge.session = bridge.session, None
        pub.command({"ref": "x", "id": "123", "data": "01"})
        reply = pub.json("t/send/result")[-1]
        assert reply == {"result": "stopped", "error": "the bus is not running", "ok": False,
                         "ref": "x"}, reply
        bridge.session = s
        # nobody acknowledges: answered "pending" once RESULT_TIMEOUT_S is over
        peer.close()
        cm.RESULT_TIMEOUT_S = 0.3
        pub.command({"ref": "late", "frames": [{"id": "124", "data": "02"}]})
        assert await until(lambda: any(r.get("ref") == "late" for r in pub.json(
            "t/send/result")), 5)
        late = [r for r in pub.json("t/send/result") if r.get("ref") == "late"][0]
        assert late == {"ref": "late", "ok": False, "results": [{"result": "pending"}]}, late
        cm.RESULT_TIMEOUT_S = saved[1]
        # a frame a settings change drops: failed, with the reason (the change before it
        # drops the late one: its command was answered already, nothing more is said)
        admin = hub.open_session("api", "root", "admin", "", True, CollectSink())
        same = BusSettings(bitrate=RATE, listen_only=False, berr_reporting=False)
        hub.settings_set(admin, same)
        assert await until(lambda: hub.sched.snapshot()["in_flight"] == 0, 5)
        pub.command({"ref": "drop", "id": "125", "data": "03"})
        assert await until(lambda: (hub.sched.snapshot()["stuck_frame"] or {}).get("id")
                           == "125", 5), hub.sched.snapshot()
        hub.settings_set(admin, same)
        assert await until(lambda: any(r.get("ref") == "drop" for r in pub.json(
            "t/send/result")), 5), (pub.json("t/send/result"), hub.sched.snapshot())
        drop = [r for r in pub.json("t/send/result") if r.get("ref") == "drop"][0]
        assert drop["ok"] is False and drop["result"] == "failed" and \
            drop["error"] == "settings", drop
        hub.close_session(admin)
        await bridge.stop()
        assert bridge.status()["connection"]["state"] == "off"
    finally:
        cm.FRAME_QUEUE, cm.RESULT_TIMEOUT_S = saved
        sig.stop()
        hub.stop()
        SimBus.discard(name)


async def number_commands():
    """An id as a number is sent by its digits, as 3.12.0 did; the log names the documented
    form once per start of the bridge."""
    name = "mqtte-number"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "base_topic": "n",
                               "frames": "off", "commands": True, "status": False})
    log, records = _logger("number")
    bridge = cm.CanMqttBridge(hub, log=log, publisher_factory=FakePub)

    def said():
        return len([m for m in records.lines() if "documented form is text" in m])

    try:
        for start in (1, 2):
            assert await bridge.start()
            pub = bridge.pub
            assert await until(lambda: hub.state == "running")
            pub.command({"id": "123", "data": "01"})
            assert said() == start - 1, records.lines()
            pub.command({"id": 123, "data": "01"})
            pub.command([{"id": 124}, {"id": "125", "data": 10}])
            assert await until(lambda: len(pub.json("n/send/result")) == 3), pub.out
            assert all(r["ok"] for r in pub.json("n/send/result")), pub.json("n/send/result")
            assert said() == start, records.lines()
            await bridge.stop()
    finally:
        peer.close()
        hub.stop()
        SimBus.discard(name)


async def batch_bridge():
    name = "mqtte-batch"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "base_topic": "b",
                               "frames": "batch", "batch_ms": 60000, "status": False})
    bridge = cm.CanMqttBridge(hub, publisher_factory=FakePub)
    saved = cm.BATCH_MAX
    cm.BATCH_MAX = 3
    try:
        assert await bridge.start()
        for i in range(7):
            peer.send(0x300, bytes([i]))
        assert await until(lambda: len(bridge.pub.payloads("b/frames")) == 2)
        batches = bridge.pub.json("b/frames")
        assert [[f["data"] for f in b] for b in batches] == [["00", "01", "02"],
                                                              ["03", "04", "05"]], batches
        await asyncio.sleep(0.2)
        pub = bridge.pub
        assert len(pub.payloads("b/frames")) == 2, "the 7th waits for batch_ms"
        await bridge.stop()
        batches = pub.json("b/frames")
        assert [f["data"] for f in batches[-1]] == ["06"], ("lost at the stop", len(batches))
        assert bridge.counts["frames"] == 7 and not bridge.counts["frames_dropped"], \
            bridge.counts
    finally:
        cm.BATCH_MAX = saved
        hub.stop()
        SimBus.discard(name)


async def slow_connection():
    """paho still has something to send (want_write()): the frames wait here, bounded."""
    name = "mqtte-slow"
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "base_topic": "s",
                               "frames": "json", "frame_ids": "100", "status": False})
    bridge = cm.CanMqttBridge(hub, publisher_factory=FakePub)
    saved = cm.FRAME_QUEUE
    cm.FRAME_QUEUE = 1000

    def frames(n, can_id=0x100):
        return [Frame(i, 0, 0, can_id, 0, 1, b"\x01", 0) for i in range(n)]
    try:
        assert await bridge.start()
        pub, busy = bridge.pub, [True]
        pub._client = SimpleNamespace(want_write=lambda: busy[0])
        await asyncio.sleep(0.2)
        for _ in range(30):
            bridge.frames(frames(100))
        await asyncio.sleep(0.3)      # (a few publishing steps)
        assert not pub.payloads("s/frames/100"), (
            "handed to a paho that still sends", len(pub.payloads("s/frames/100")))
        assert bridge.counts["frames_dropped"] == 2000 and not bridge.counts["frames"], \
            bridge.counts
        busy[0] = False
        assert await until(lambda: bridge.counts["frames"] == 1000), bridge.counts
        assert len(pub.payloads("s/frames/100")) == 1000
        # at most OUT_MAX bytes at a time
        saved_max, cm.OUT_MAX = cm.OUT_MAX, 1000
        try:
            pub._client = SimpleNamespace(want_write=lambda: len(pub.out) > 1000)
            bridge.frames(frames(100))
            assert await until(lambda: len(pub.out) > 1000)
            await asyncio.sleep(0.2)
            size = sum(len(p) for p in pub.payloads("s/frames/100")[1000:])
            assert 1000 <= size < 1300, size
            pub._client = SimpleNamespace(want_write=lambda: False)
            assert await until(lambda: bridge.counts["frames"] == 1100), bridge.counts
        finally:
            cm.OUT_MAX = saved_max
        # the broker away: dropped and counted (those of frame_ids), not "published"
        pub.state["state"] = "down"
        bridge.frames(frames(40))
        bridge.frames(frames(40, 0x200))
        assert await until(lambda: bridge.counts["frames_dropped"] == 2040), bridge.counts
        await asyncio.sleep(0.2)
        assert bridge.counts["frames"] == 1100 and bridge.counts["frames_dropped"] == 2040, \
            bridge.counts
        await bridge.stop()
    finally:
        cm.FRAME_QUEUE = saved
        hub.stop()
        SimBus.discard(name)


async def slow_connection_qos1():
    """QoS 1: paho keeps what the broker has not acknowledged (_out_messages) and refuses
    more than its limit; want_write() says nothing of it. Frames wait here all the same,
    answers and signals find room, and what paho refuses counts as dropped."""
    name = "mqtte-slow1"
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "base_topic": "q", "qos": 1,
                               "frames": "json", "status": False})
    bridge = cm.CanMqttBridge(hub, publisher_factory=FakePub)
    saved = (cm.FRAME_QUEUE, cm.OUT_MESSAGES, cm.AWAY_MESSAGES, cm.OUT_MAX)
    cm.FRAME_QUEUE, cm.OUT_MESSAGES, cm.AWAY_MESSAGES = 1000, 100, 300

    def frames(n):
        return [Frame(i, 0, 0, 0x100, 0, 1, b"\x01", 0) for i in range(n)]
    try:
        assert await bridge.start()
        pub, kept, limit = bridge.pub, {}, [10_000]
        pub.state["dropped"] = 0
        pub._client = SimpleNamespace(want_write=lambda: False, _out_messages=kept,
                                      _out_message_mutex=threading.RLock())
        record = pub.publish_raw

        def publish_raw(topic, payload, qos=None, retain=False):
            with pub._client._out_message_mutex:
                if len(kept) >= limit[0]:
                    pub.state["dropped"] += 1
                    return
                kept[len(pub.out)] = SimpleNamespace(payload=payload)
            record(topic, payload, qos=qos, retain=retain)
        pub.publish_raw = publish_raw

        def acknowledged():
            with pub._client._out_message_mutex:
                kept.clear()
        await asyncio.sleep(0.2)
        for _ in range(20):
            bridge.frames(frames(100))
        assert await until(lambda: len(kept) >= 100)
        await asyncio.sleep(0.3)      # (a few publishing steps)
        counts = bridge.counts
        assert len(kept) == 100 and counts["frames"] == 100, (len(kept), counts)
        assert await until(lambda: counts["frames_dropped"] + bridge._queued == 1900), counts
        dropped = counts["frames_dropped"]
        assert dropped >= 900, counts
        acknowledged()
        assert await until(lambda: counts["frames"] == 200), counts
        # the bytes are limited too
        cm.OUT_MAX = 1000
        acknowledged()
        assert await until(lambda: kept)
        await asyncio.sleep(0.2)
        size = sum(len(m.payload) for m in kept.values())
        assert 1000 <= size < 1300, size
        cm.OUT_MAX = saved[3]
        # the broker away: paho keeps more, up to its own limit less what others need
        pub.state["state"] = "down"
        acknowledged()
        assert await until(lambda: len(kept) == 300), len(kept)
        await asyncio.sleep(0.2)
        assert len(kept) == 300 and counts["frames_dropped"] == dropped, (len(kept), counts)
        # what paho refuses is not "published"
        pub.state["state"] = "connected"
        acknowledged()
        assert await until(lambda: len(kept) == 100)
        published, limit[0] = counts["frames"], 0
        waiting = bridge._queued
        assert waiting, "nothing left to refuse"
        acknowledged()
        assert await until(lambda: not bridge._queued), bridge._queued
        await asyncio.sleep(0.1)
        assert counts["frames"] == published and \
            counts["frames_dropped"] == dropped + waiting, (published, waiting, counts)
        # the bridge stops while the broker is away: nothing of it goes out any more
        limit[0] = 10_000
        pub.state["state"] = "down"
        cm.AWAY_MESSAGES = 0
        bridge.frames(frames(10))
        await bridge.stop()
        assert counts["frames"] == published and \
            counts["frames_dropped"] == dropped + waiting + 10, counts
    finally:
        cm.FRAME_QUEUE, cm.OUT_MESSAGES, cm.AWAY_MESSAGES, cm.OUT_MAX = saved
        hub.stop()
        SimBus.discard(name)


async def commands_at_the_stop():
    """Commands whose frames have no result yet when the bridge stops are answered."""
    name = "mqtte-cmdstop"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "base_topic": "t",
                               "commands": True, "status": False}, tx={"window": 1})
    bridge = cm.CanMqttBridge(hub, publisher_factory=FakePub)
    try:
        assert await bridge.start()
        pub = bridge.pub
        peer.close()                  # (nobody acknowledges)
        pub.command({"ref": 1, "id": "123", "data": "01"})
        pub.command({"ref": 2, "frames": [{"id": "124", "ref": "a"}, {"id": "zz"}]})
        await asyncio.sleep(0.1)
        assert not pub.json("t/send/result"), pub.json("t/send/result")
        await bridge.stop("MQTT was switched off for this CAN bus")
        got = {r["ref"]: r for r in pub.json("t/send/result")}
        why = "MQTT was switched off for this CAN bus"
        assert set(got) == {1, 2}, ("never answered", {1, 2} - set(got))
        assert got[1] == {"ref": 1, "ok": False, "result": "stopped", "error": why}, got[1]
        assert got[2]["results"][0] == {"ref": "a", "result": "stopped", "error": why}, got[2]
        assert got[2]["results"][1]["result"] == "bad-request" and not got[2]["ok"], got[2]
        assert len(pub.json("t/send/result")) == 2, "answered once"
    finally:
        hub.stop()
        SimBus.discard(name)


async def values_keep_their_time():
    """What is published again after a reconnect, or reported back after a refused DCMD,
    has the time of its frame."""
    name = "mqtte-ts"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "base_topic": "t",
                               "value_format": "json", "status": False, "signals_ms": 0})
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    bridge = cm.CanMqttBridge(hub, signals=sig, publisher_factory=FakePub)
    try:
        assert await bridge.start()
        pub = bridge.pub
        db = load_db()
        peer.send(0x100, dbc.encode(db, "Fast", {"Counter": 1, "Speed": 10, "Mode": 1,
                                                 "Crc": 0}))
        assert await until(lambda: pub.json("t/signals/Fast/Speed"))
        first = pub.json("t/signals/Fast/Speed")[-1]
        await asyncio.sleep(0.1)
        n = len(pub.payloads("t/signals/Fast/Speed"))
        pub.on_connect()              # (the connection came back)
        assert await until(lambda: len(pub.payloads("t/signals/Fast/Speed")) > n)
        again = pub.json("t/signals/Fast/Speed")[-1]
        assert again == first, ("another time", again["ts"] - first["ts"], "ms later")
        reported = []
        bridge._sparkplug_values = lambda due, keys=(): reported.append(due)
        bridge._read_back(db.message("Fast"), ("Fast/Speed",))
        ts = reported[0]["Fast"].values["Speed"][3]
        assert ts // 1_000_000 == first["ts"], ("reported back with another time", ts, first["ts"])
        del bridge._sparkplug_values
        await bridge.stop()
    finally:
        sig.stop()
        hub.stop()
        SimBus.discard(name)


def test_plain_bridge():
    asyncio.run(plain_bridge())
    asyncio.run(batch_bridge())
    asyncio.run(number_commands())
    asyncio.run(slow_connection())
    asyncio.run(slow_connection_qos1())
    asyncio.run(commands_at_the_stop())
    asyncio.run(values_keep_their_time())
    print("the plain bridge: unreadable frame_ids, signals off, the bus's state again, the "
          "queue's drops, a failing step, commands stopped / pending / failed with the "
          "reason, batches of BATCH_MAX and the last one at the stop, a slow or absent "
          "broker's frames bounded and counted, values with their frame's time  OK")


# ------------------------------------------------------------------ Sparkplug B
SMALL_DBC = """VERSION ""

NS_ :

BS_:

BU_: SIM DUT

BO_ 259 Event: 2 SIM
 SG_ Code : 0|8@1+ (1,0) [0|255] "" DUT

BO_ 1024 Other: 1 SIM
 SG_ Level : 0|8@1+ (1,0) [0|255] "" DUT
"""


def node_topic(kind, dev=None):
    return sparkplug.topic("plant", kind, "can1", dev)


def _metrics(broker, kind, dev=None):
    return [sparkplug.decode_payload(p) for p in broker.payloads(node_topic(kind, dev))]


def _command(*metrics, include_datatype=True):
    return sparkplug.encode_payload(sparkplug.Payload(timestamp=1, seq=None,
                                                      metrics=list(metrics)),
                                    include_datatype=include_datatype)


async def sparkplug_edges(broker, tmp):
    name = "mqtte-spb"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "127.0.0.1", "port": broker.port,
                               "payload_format": "sparkplug_b", "base_topic": "",
                               "sparkplug_group_id": "plant", "sparkplug_node_id": "can1",
                               "sparkplug_primary_host_id": "scada", "commands": True,
                               "signals_ms": 0}, data_dir=tmp)
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    log, records = _logger("spb")
    bridge = cm.CanMqttBridge(hub, signals=sig, log=log)
    db = load_db()
    try:
        assert await bridge.start()
        state = sparkplug.state_topic("scada")
        assert await until(lambda: state in broker.subscriptions
                           and "STATE/scada" in broker.subscriptions)
        # values before the primary host is online: kept, nothing born or published
        peer.send(0x102, dbc.encode(db, "Slow", {"Flag": 1, "Value": 33}))
        assert await until(lambda: sig.last_data("Slow") is not None)
        await asyncio.sleep(0.2)
        assert not broker.payloads(node_topic("NBIRTH")) and not _metrics(broker, "DDATA",
                                                                          "Slow")
        assert any("waiting for primary host 'scada'" in m for m in records.lines())
        broker.publish(state, json.dumps({"online": True, "timestamp": 1}).encode())
        assert await until(lambda: len([t for t, *_ in broker.messages if "/DBIRTH/" in t])
                           == 6)
        births = {t.rsplit("/", 1)[1]: sparkplug.decode_payload(p)
                  for t, p, _q, _r in broker.messages if "/DBIRTH/" in t}
        assert {m.name: m.value for m in births["Slow"].metrics} == {"Flag": True,
                                                                     "Value": 33}
        dcmd = "spBv1.0/plant/DCMD/can1/+"
        assert await until(lambda: dcmd in broker.subscriptions)

        def sent(can_id):
            return [f for f in peer.frames() if f.can_id == can_id]

        # an unknown device, a payload that is none
        broker.publish(node_topic("DCMD", "Nope"), _command(sparkplug.Metric(
            name="X", datatype=sparkplug.DataType.Int64, value=1)))
        broker.publish(node_topic("DCMD", "Medium"), b"\xff\xff\xff")
        assert await until(lambda: any("unknown device 'Nope'" in m for m in records.lines())
                           and any("DCMD for Medium ignored" in m for m in records.lines()))
        # an unknown metric (ignored), the value in the unsigned field (no datatype); a
        # DCMD has at most as many metrics as its device has signals
        broker.publish(node_topic("DCMD", "Slow"), _command(
            sparkplug.Metric(name="Nope", datatype=sparkplug.DataType.Int64, value=1),
            sparkplug.Metric(name="Value", datatype=sparkplug.DataType.Int64, value=-5),
            include_datatype=False))
        assert await until(lambda: len(sent(0x102)) == 1, 3), records.lines()
        assert dbc.decode_message(db.message("Slow"), sent(0x102)[0].data) == {
            "Flag": 1, "Value": -5}, "Flag as the bus had it, Value -5 from the wire field"
        assert any("Nope" in m and "ignored (no such signal)" in m for m in records.lines())
        # a null metric: nothing to send
        broker.publish(node_topic("DCMD", "Slow"), _command(sparkplug.Metric(
            name="Flag", datatype=sparkplug.DataType.Boolean, is_null=True)))
        assert await until(lambda: any("Flag" in m and "null, no value to send" in m
                                       for m in records.lines()), 3), records.lines()
        # a boolean
        broker.publish(node_topic("DCMD", "Slow"), _command(sparkplug.Metric(
            name="Flag", datatype=sparkplug.DataType.Boolean, value=False)))
        assert await until(lambda: len(sent(0x102)) == 2, 3)
        assert dbc.decode_message(db.message("Slow"), sent(0x102)[1].data)["Flag"] == 0
        # out of the signal's range: refused, the bus's value comes back
        assert await until(lambda: sig.last_data("Slow") is not None and dbc.decode_message(
            db.message("Slow"), sig.last_data("Slow"))["Flag"] == 0, 3)
        n = len(_metrics(broker, "DDATA", "Slow"))

        def value_back():
            # (the DDATA of the boolean above, {"Flag": False}, may still arrive after n
            # was taken: only a report naming Value answers the refused command)
            return [{m.name: m.value for m in p.metrics}
                    for p in _metrics(broker, "DDATA", "Slow")[n:]
                    if any(m.name == "Value" for m in p.metrics)]
        broker.publish(node_topic("DCMD", "Slow"), _command(sparkplug.Metric(
            name="Value", datatype=sparkplug.DataType.Int64, value=5000)))
        assert await until(lambda: value_back(), 3)
        back = value_back()[-1]
        # (the boolean's late report may come in the same DDATA: Flag as the bus has it)
        assert back.get("Value") == -5 and set(back) <= {"Flag", "Value"} and \
            back.get("Flag", False) is False, back
        assert len(sent(0x102)) == 2, "nothing sent"
        assert any("DCMD for Slow refused" in m for m in records.lines())
        # ... for a message never seen on the bus: refused, nothing to report back
        broker.publish(node_topic("DCMD", "Event"), _command(sparkplug.Metric(
            name="Code", datatype=sparkplug.DataType.Int64, value=999)))
        assert await until(lambda: any("DCMD for Event refused" in m
                                       for m in records.lines()), 3)
        await asyncio.sleep(0.2)
        assert not _metrics(broker, "DDATA", "Event") and not sent(0x103)
        # the databases are read again: born again with the new devices only
        births_before = len(_metrics(broker, "NBIRTH"))
        sig.attach_models([("small.dbc", load_db(SMALL_DBC))])
        assert await until(lambda: len(_metrics(broker, "NBIRTH")) > births_before, 5)
        assert await until(lambda: "Other" in bridge.node.devices, 3)
        assert set(bridge.node.devices) == {"Event", "Other"}
        assert not [k for k in bridge.node.values if k.startswith("Slow/")], "forgotten"
        assert await until(lambda: any(t.endswith("/DBIRTH/plant/can1/Other") or
                                       t == node_topic("DBIRTH", "Other")
                                       for t, *_ in broker.messages), 3)
        await bridge.stop()
    finally:
        sig.stop()
        hub.stop()
        SimBus.discard(name)


def test_sparkplug_with_broker():
    if not need("paho.mqtt.client", what="CAN on MQTT (Sparkplug B) through a broker"):
        return
    import tempfile

    from tests._mqtt_broker import MqttBroker
    with tempfile.TemporaryDirectory() as tmp, MqttBroker() as broker:
        asyncio.run(sparkplug_edges(broker, tmp))
    print("Sparkplug B: a primary host gates the births (values kept), DCMDs for an unknown "
          "device / undecodable / unknown and null metrics / a boolean / the unsigned field / "
          "out of range, databases read again  OK")


# ------------------------------------------------------------------ during a reading
class _Held:
    """A bus's signals whose database readings wait at a gate (the test opens it), or
    fail there."""

    def __init__(self, sig):
        self.sig, self.gate, self.failing = sig, threading.Event(), False
        self.load_once, sig._load_once = sig._load_once, self.load

    def load(self):
        assert self.gate.wait(30), "the test's gate was never opened"
        if self.failing:
            raise RuntimeError("the reading failed (for the test)")
        self.load_once()


async def plain_commands_wait():
    # (#280) commands on <base>/send that name a message while the bus reads its databases
    # (its start, an attach) wait for that reading, those after them behind them; one by
    # identifier with none waiting goes at once
    name = "mqtte-wait"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "port": 1883, "base_topic": "t",
                               "commands": True, "signals": False, "status": False})
    sig = sg.BusSignals(hub)
    held = _Held(sig)
    failures, hook = [], threading.excepthook
    threading.excepthook = lambda args: failures.append(str(args.exc_value))
    bridge = cm.CanMqttBridge(hub, signals=sig, publisher_factory=FakePub)
    bound = sg.LOAD_WAIT_S
    try:
        held.failing = True
        sig.start()                         # (its first reading: held, then it fails)
        assert await bridge.start()
        pub = bridge.pub

        def results():
            return {r.get("ref"): r for r in pub.json("t/send/result")}

        def sent():
            return [f.can_id for f in peer.frames()]
        # the bus's first reading fails: the command that waited for it is refused as before
        pub.command({"ref": "f", "message": "Fast", "signals": {"Speed": 1}})
        assert sig.reading and results() == {}, ("answered while the databases are read",
                                                 results())
        held.gate.set()
        assert await until(lambda: "f" in results())
        assert results()["f"]["ok"] is False and "no database" in results()["f"]["error"], \
            results()
        assert await until(lambda: failures) and sig.wait_loaded(10)
        assert failures == ["the reading failed (for the test)"], failures
        # an attach: read at the gate; by identifier at once, then those after a message
        # wait, in order
        held.failing = False
        held.gate.clear()
        sig.attach_models([("bus.dbc", load_db())])
        pub.command({"ref": "id", "id": "123", "data": "01"})
        assert await until(lambda: "id" in results())
        pub.command({"ref": "a", "message": "Fast", "signals": {"Speed": 1}})
        pub.command({"ref": "b", "id": "124", "data": "02"})
        pub.command({"ref": "c", "frames": [{"message": "Slow", "signals": {"Value": 5}}]})
        assert sig.reading and set(results()) == {"f", "id"}, (
            "answered while the databases are read", results())
        held.gate.set()
        assert await until(lambda: {"a", "b", "c"} <= set(results()))
        assert [results()[r]["ok"] for r in "abc"] == [True] * 3, results()
        assert await until(lambda: len(sent()) == 4)
        assert sent() == [0x123, 0x100, 0x124, 0x102], [hex(i) for i in sent()]
        # a reading longer than the wait: handled with what there is after LOAD_WAIT_S
        held.gate.clear()
        sg.LOAD_WAIT_S = 0.2
        sig.attach_models([("bus.dbc", load_db())])
        pub.command({"ref": "late", "message": "Fast", "signals": {"Speed": 2}})
        assert await until(lambda: "late" in results())
        assert results()["late"]["ok"] is True and sig.reading, results()
        sg.LOAD_WAIT_S = bound
        # stopped while commands wait: answered "stopped"
        pub.command({"ref": "stop", "message": "Fast"})
        assert "stop" not in results()
        await bridge.stop()
        assert results()["stop"] == {"ref": "stop", "result": "stopped",
                                     "error": "the bus is not running", "ok": False}, results()
    finally:
        sg.LOAD_WAIT_S = bound
        held.gate.set()
        sig.wait_loaded(10)
        threading.excepthook = hook
        sig.stop()
        hub.stop()
        SimBus.discard(name)


async def sparkplug_commands_wait():
    # (#280) a DCMD while the bus reads its databases (its start) waits for that reading
    # (its device is one of their messages), a command on <base>/send after it behind it
    from ser2netweb.engine import mqtt_pub
    name = "mqtte-spb-wait"
    peer = SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "port": 1883, "base_topic": "t",
                               "payload_format": "sparkplug_b", "sparkplug_group_id": "plant",
                               "sparkplug_node_id": "can1", "commands": True,
                               "signals": False, "status": False, "signals_ms": 0})
    sig = sg.BusSignals(hub)
    held = _Held(sig)
    log, records = _logger("spb-wait")
    bridge = cm.CanMqttBridge(hub, signals=sig, log=log)
    real = mqtt_pub.MqttPublisher
    try:
        sig.start()                         # (its first reading: held)
        sig.attach_models([("bus.dbc", load_db())])
        mqtt_pub.MqttPublisher = FakePub
        try:
            assert await bridge.start()
        finally:
            mqtt_pub.MqttPublisher = real
        pub = bridge.pub
        assert sig.reading and not bridge.node.devices
        pub.subs["spBv1.0/plant/DCMD/can1/+"](node_topic("DCMD", "Slow"), _command(
            sparkplug.Metric(name="Value", datatype=sparkplug.DataType.Int64, value=7)))
        pub.command({"ref": "after", "id": "125", "data": "03"})
        assert not [m for m in records.lines() if "DCMD" in m], records.lines()
        assert sig.reading and not pub.payloads("t/send/result"), "answered while read"
        held.gate.set()
        assert await until(lambda: len(peer.frames()) == 2)
        frames = peer.frames()
        assert [f.can_id for f in frames] == [0x102, 0x125], frames
        assert dbc.decode_message(load_db().message("Slow"), frames[0].data)["Value"] == 7
        assert await until(lambda: pub.json("t/send/result"))
        assert pub.json("t/send/result")[0]["ok"] is True
        assert not [m for m in records.lines() if "DCMD" in m], records.lines()
        # a DCMD too large to be read while one waits: ignored (logged) as it comes, not held
        held.gate.clear()
        sig.attach_models([("bus.dbc", load_db())])
        dcmd = pub.subs["spBv1.0/plant/DCMD/can1/+"]
        dcmd(node_topic("DCMD", "Slow"), _command(
            sparkplug.Metric(name="Value", datatype=sparkplug.DataType.Int64, value=8)))
        dcmd(node_topic("DCMD", "Slow"), b"\0" * (sparkplug_node.CMD_MAX_BYTES + 1))
        assert len(bridge._held) == 1, ("a DCMD too large held", len(bridge._held))
        assert [m for m in records.lines() if "bytes, more than the" in m], records.lines()
        held.gate.set()
        assert await until(lambda: len(peer.frames()) == 3)
        await bridge.stop()
    finally:
        held.gate.set()
        sig.wait_loaded(10)
        sig.stop()
        hub.stop()
        SimBus.discard(name)


async def held_commands_drain():
    # (#280) the commands that waited go on one per step of the event loop (free for the
    # rest meanwhile), in the order they came; one too large to be read is refused as it
    # comes, never held; one still waiting when the bridge restarts is told so
    name = "mqtte-drain"
    SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "port": 1883, "base_topic": "t",
                               "commands": True, "signals": False, "status": False})
    sig = sg.BusSignals(hub)
    held = _Held(sig)
    bridge = cm.CanMqttBridge(hub, signals=sig, publisher_factory=FakePub)
    ticker = None
    try:
        sig.start()                         # (its first reading: held)
        sig.attach_models([("bus.dbc", load_db())])
        assert await bridge.start()
        pub = bridge.pub

        def results():
            return {r.get("ref"): r for r in pub.json("t/send/result")}
        ticks, handled, real = [0], [], bridge._command

        def counted(topic, payload):
            if len(payload) <= cm.CMD_MAX_BYTES:
                handled.append((json.loads(payload)["ref"], ticks[0]))
            real(topic, payload)
        bridge._command = counted
        n = 150
        pub.command({"ref": 0, "message": "Fast", "signals": {"Speed": 1}})
        for i in range(1, n):
            pub.command({"ref": i, "id": "123", "data": "01"})
        pub.subs["t/send"]("t/send", b"{" + b" " * cm.CMD_MAX_BYTES + b"}")
        assert len(bridge._held) == n and not handled, ("held", len(bridge._held), handled[:3])
        assert results()[None]["error"].startswith("too large"), results()

        async def tick():
            while True:
                ticks[0] += 1
                await asyncio.sleep(0)
        ticker = asyncio.create_task(tick())
        held.gate.set()
        assert await until(lambda: len(handled) == n, 20), ("handed on", len(handled))
        assert [r for r, _t in handled] == list(range(n)), "not in the order they came"
        steps = len({t for _r, t in handled})
        assert steps > n // 2, f"{n} commands handed on in {steps} steps of the event loop"
        # still waiting when the bridge restarts (new settings): answered so
        held.gate.clear()
        sig.attach_models([("bus.dbc", load_db())])
        pub.command({"ref": "r", "message": "Fast"})
        assert "r" not in results() and bridge._held
        await bridge.stop("the MQTT bridge restarted (its settings changed)")
        assert results()["r"] == {"ref": "r", "result": "stopped", "ok": False, "error":
                                  "the MQTT bridge restarted (its settings changed)"}, results()
    finally:
        if ticker is not None:
            ticker.cancel()
        held.gate.set()
        sig.wait_loaded(10)
        sig.stop()
        hub.stop()
        SimBus.discard(name)


async def sparkplug_reading_ends_at_start():
    # a Sparkplug bridge started while the bus reads its databases, the reading ending
    # after the node took the index but before the bridge listens for new ones: the node
    # has the devices of the databases read all the same
    from ser2netweb.engine import mqtt_pub
    name = "mqtte-spb-start"
    SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "port": 1883, "base_topic": "t",
                               "payload_format": "sparkplug_b", "sparkplug_group_id": "plant",
                               "sparkplug_node_id": "can1", "commands": True,
                               "signals": False, "status": False, "signals_ms": 0})
    sig = sg.BusSignals(hub)
    held = _Held(sig)
    bridge = cm.CanMqttBridge(hub, signals=sig)
    real = mqtt_pub.MqttPublisher

    class SlowPub(FakePub):
        """Made a moment after the node (paho's first import, a TLS set-up): the reading
        ends meanwhile."""

        def __init__(self, *a, **k):
            held.gate.set()
            assert sig.wait_loaded(10), "the reading did not end"
            super().__init__(*a, **k)
    try:
        sig.start()                         # (its first reading: held)
        sig.attach_models([("bus.dbc", load_db())])
        mqtt_pub.MqttPublisher = SlowPub
        try:
            assert await bridge.start()
        finally:
            mqtt_pub.MqttPublisher = real
        assert len(sig.index), "read"
        assert sorted(bridge.node.message_device) == sorted(
            m.name for m in sig.index.messages()), (
            "no devices after a reading that ended at the start", sorted(bridge.node.devices))
        await bridge.stop()
    finally:
        held.gate.set()
        sig.wait_loaded(10)
        sig.stop()
        hub.stop()
        SimBus.discard(name)


def test_sparkplug_devices_at_start():
    asyncio.run(sparkplug_reading_ends_at_start())
    print("Sparkplug B: a reading that ends while the bridge starts gives the node its "
          "devices  OK")


def test_commands_wait_for_the_reading():
    asyncio.run(plain_commands_wait())
    asyncio.run(sparkplug_commands_wait())
    asyncio.run(held_commands_drain())
    print("(#280) MQTT commands and Sparkplug DCMDs that name a message wait for the "
          "databases' reading, those after them behind them (in order), bounded; refused as "
          "before after a reading that failed; answered \"stopped\" at the stop (why: a "
          "restart); handed on one per loop step; too large: refused at once  OK")


MUX_DBC = '''VERSION ""
BU_: BMS
BO_ 256 Cells: 2 BMS
 SG_ Page M : 0|8@1+ (1,0) [0|255] "" Vector__XXX
''' + "".join(f' SG_ Cell{i} m{i - 1} : 8|8@1+ (1,0) [0|255] "" Vector__XXX\n'
              for i in range(1, 5))


def test_multiplexed_pages():
    async def run():
        name = "mqtte-mux"
        hub = make_hub(name, mqtt={"enabled": True, "host": "h", "port": 1883, "base_topic": "t",
                                   "signals": True, "signals_ms": 100_000})
        sig = sg.BusSignals(hub)
        sig.start()
        sig.attach_models([("bus.dbc", load_db(MUX_DBC))])
        assert sig.wait_loaded(10)
        bridge = cm.CanMqttBridge(hub, signals=sig, publisher_factory=FakePub)
        for _ in range(2):    # (a bridge before it leaves no listener behind)
            assert await bridge.start()
            assert (len(sig._listeners), len(sig._index_listeners)) == (1, 1)
            await bridge.stop()
            assert not sig._listeners and not sig._index_listeners
        bridge = cm.CanMqttBridge(hub, signals=sig, publisher_factory=FakePub)
        assert await bridge.start()
        pub = bridge.pub

        def page(i, value):
            return Frame(i, 10**18 + i, 0, 0x100, 0, 2, bytes([i, value]), 0)

        def cells():
            return [len(pub.payloads(f"t/signals/Cells/Cell{i}")) for i in range(1, 5)]
        sig.feed([page(i, 10 + i) for i in range(4)])
        assert await until(lambda: cells() == [1] * 4), cells()
        bridge._on_connect()      # (connected again: every page's latest value)
        assert await until(lambda: cells() == [2] * 4), cells()
        await bridge.stop()
        sig.stop()
        hub.stop()
        SimBus.discard(name)
    asyncio.run(run())
    print("a multiplexed message: the values of every page are published; no listener stays "
          "behind  OK")


def main():
    assert DBC
    test_pure_parts()
    test_plain_bridge()
    test_multiplexed_pages()
    test_sparkplug_with_broker()
    test_sparkplug_devices_at_start()
    test_commands_wait_for_the_reading()
    print("\nPASS: CAN on MQTT at its edges")


if __name__ == "__main__":
    main()
