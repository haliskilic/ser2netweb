"""A CAN bus on MQTT (ser2netweb/can/mqtt.py): the bridge's own start() with the real
paho-mqtt client against the in-process test broker (tests/_mqtt_broker.py), the bus on the
simulated bus. Checked:
  * the parts without a broker: frames as the REST API writes them, topic levels made of
    database names, commands parsed and refused (not JSON, too large, too many frames, a
    bad identifier, a remote frame with data), Sparkplug datatypes of signals;
  * plain topics: the retained <base>/status online (offline at the stop), the retained
    <base>/bus state, each frame on <base>/frames/<id> (only those of mqtt.frame_ids) or
    batched on <base>/frames, each decoded signal on <base>/signals/<message>/<signal>
    (text or JSON, retained with mqtt.retain, only when it changed, at most once per
    signals_ms per message); a command on <base>/send goes through the transmit policy and
    is answered on <base>/send/result at QoS 1 (sent with its seq; refused with the code;
    a message by its signals; several frames at once); a retained command is not sent;
    with commands off nothing is subscribed; after the broker drops the link, paho
    connects again and the values are published again;
  * Sparkplug B: the NDEATH Will, NBIRTH with bdSeq, a DBIRTH per message with its
    signals' datatypes, DDATA when a value changes; a DCMD sends a frame of its message
    with the value through the policy and the value comes back in a DDATA; with commands
    off it is refused and the bus's value comes back; NDEATH at the stop; a bdSeq kept in
    the bus's folder.
Needs paho-mqtt for the broker parts (SKIP without it; SER2NETWEB_OPTIONAL_TESTS=1 makes
that a failure). Binds 127.0.0.1: run it through tests/run_all.py or in a network
namespace. Run: python3 tests/can/test_can_mqtt.py
"""
import asyncio
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import RATE, load_db, make_hub
from tests._optional import need

from ser2netweb.can import mqtt as cm
from ser2netweb.can import signals as sg
from ser2netweb.can.decode import dbc
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_RTR_FLAG, F_FD, F_TX, Frame
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.engine import sparkplug


def test_pure_parts():
    f = Frame(7, 1_700_000_000_123_456_789, 42, 0x18DAF110 | CAN_EFF_FLAG, F_FD | F_TX, 12,
              bytes(range(12)), 3)
    d = cm.frame_dict(f)
    assert d == {"seq": 7, "ts": "1700000000123456789", "hw": "42", "id": "18DAF110x",
                 "rtr": False, "fd": True, "brs": False, "esi": False, "err": False,
                 "tx": True, "origin": 3, "len": 12, "data": bytes(range(12)).hex()}, d
    assert cm.topic_part("a/b+c#d\x01e") == "a_b_c_d_e" and cm.topic_part("") == "_"
    for payload, fragment in ((b"nope", "not JSON"), (b"x" * (cm.CMD_MAX_BYTES + 1),
                                                       "too large"),
                              (json.dumps([{"id": "1"}] * 65).encode(), "1 to 64"),
                              (b"5", "object or a list"), (b"[]", "1 to 64"),
                              (b'{"frames": 3}', "frames is a list")):
        try:
            cm.parse_command(payload)
        except cm.CommandError as e:
            assert fragment in str(e), (payload[:20], str(e))
        else:
            raise AssertionError(payload[:20])
    ref, items, single = cm.parse_command(b'{"ref": "r1", "id": "123", "data": "0102"}')
    assert ref == "r1" and single and len(items) == 1
    req = cm.parse_frame(items[0], None, 5)
    assert (req.ref, req.can_id, req.data, req.length) == (5, 0x123, b"\x01\x02", 2)
    rtr = cm.parse_frame({"id": "7DF", "rtr": True, "len": 8}, None, 1)
    assert rtr.can_id == 0x7DF | CAN_RTR_FLAG and rtr.length == 8 and rtr.data == b""
    for item, fragment in (({"id": "800"}, "11-bit"), ({"id": "1", "data": "zz"}, "hex"),
                           ({"id": "1", "rtr": True, "data": "01"}, "remote frame"),
                           ({"message": "Fast"}, "no database"), (5, "JSON object")):
        try:
            cm.parse_frame(item, None, 1)
        except cm.CommandError as e:
            assert fragment in str(e), (item, str(e))
        else:
            raise AssertionError(item)
    db = load_db()
    types = {s.name: cm.metric_type(s) for m in db.messages for s in m.signals}
    assert types["Flag"] == sparkplug.DataType.Boolean
    assert types["Counter"] == types["Value"] == types["Temp"] == sparkplug.DataType.Int64
    assert types["Speed"] == types["Level"] == sparkplug.DataType.Double
    sig = db.message("Fast").signal("Mode")
    assert cm.value_payload("text", sig, 2, 2, 0) == b"2"
    assert json.loads(cm.value_payload("json", sig, 2, 2, 5_000_000)) == {
        "value": 2, "raw": 2, "unit": "", "text": "Sport", "ts": 5}
    assert cm.number_text(12.300000000000001) == "12.3"
    print("pure parts: frames as JSON, topic levels, commands parsed and refused, "
          "Sparkplug datatypes  OK")


async def until(predicate, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def _bus(name, broker, mqtt=None, **kw):
    peer = SimNode(name, "peer", RATE)
    m = {"enabled": True, "host": "127.0.0.1", "port": broker.port, "base_topic": "lab/can",
         **(mqtt or {})}
    hub = make_hub(name, mqtt=m, **kw)
    sig = sg.BusSignals(hub)
    sig.start()
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    return peer, hub, sig


def _done(name, hub, sig):
    sig.stop()
    hub.stop()
    SimBus.discard(name)


def _json(broker, topic):
    return [json.loads(p) for p in broker.payloads(topic)]


async def plain(broker):
    name = "mqtt-plain"
    peer, hub, sig = _bus(name, broker, {"frames": "json", "frame_ids": "100-1FF",
                                         "commands": True, "value_format": "json",
                                         "retain": True, "signals_ms": 300})
    bridge = cm.CanMqttBridge(hub, signals=sig)
    assert await bridge.start()
    assert await until(lambda: broker.topics("lab/can/status") and broker.topics("lab/can/bus"))
    assert broker.topics("lab/can/status")[0] == (b"online", 0, True)
    state = json.loads(broker.topics("lab/can/bus")[-1][0])
    assert state["state"] == "running" and broker.topics("lab/can/bus")[-1][2], state
    assert await until(lambda: "lab/can/send" in broker.subscriptions)
    db = load_db()
    for speed in (10, 10, 20):
        peer.send(0x100, dbc.encode(db, "Fast", {"Counter": 0, "Speed": speed, "Mode": 1,
                                                 "Crc": 0}))
        await asyncio.sleep(0.05)
    peer.send(0x200, dbc.encode(db, "DutStatus", {"State": 1, "Voltage": 5}))
    assert await until(lambda: len(broker.payloads("lab/can/frames/100")) == 3)
    assert not broker.payloads("lab/can/frames/200"), "only the ids of frame_ids"
    assert _json(broker, "lab/can/frames/100")[0]["data"] == dbc.encode(db, "Fast", {
        "Counter": 0, "Speed": 10, "Mode": 1, "Crc": 0}).hex()
    assert await until(lambda: any(json.loads(p)["value"] == 20.0
                                   for p in broker.payloads("lab/can/signals/Fast/Speed")))
    speeds = broker.topics("lab/can/signals/Fast/Speed")
    assert [json.loads(p)["value"] for p, _q, _r in speeds] == [10.0, 20.0], speeds
    assert all(r for _p, _q, r in speeds), "retained with mqtt.retain"
    mode = _json(broker, "lab/can/signals/Fast/Mode")
    assert mode == [{"value": 1, "raw": 1, "unit": "", "text": "Eco", "ts": mode[0]["ts"]}]
    assert len(mode) == 1, "a signal only when it changed"
    assert await until(lambda: broker.payloads("lab/can/signals/DutStatus/Voltage"))
    # commands: a frame, a message by its signals, several, a refused one
    broker.publish("lab/can/send", json.dumps({"ref": 1, "id": "123", "data": "a1b2"}).encode())
    assert await until(lambda: broker.topics("lab/can/send/result"))
    answer, qos, retain = broker.topics("lab/can/send/result")[-1]
    reply = json.loads(answer)
    assert reply["ok"] and reply["ref"] == 1 and reply["result"] == "sent" and reply["seq"], reply
    assert qos == 1 and not retain
    assert await until(lambda: any(f.can_id == 0x123 and f.data == b"\xa1\xb2"
                                   for f in peer.frames()), 2)
    broker.publish("lab/can/send", json.dumps({"ref": "batch", "frames": [
        {"message": "Slow", "signals": {"Value": -9}, "ref": "s"},
        {"id": "800"}, {"id": "7FF", "data": "01"}]}).encode())
    assert await until(lambda: len(broker.topics("lab/can/send/result")) == 2)
    reply = json.loads(broker.topics("lab/can/send/result")[-1][0])
    assert reply["ref"] == "batch" and not reply["ok"], reply
    assert [r["result"] for r in reply["results"]] == ["sent", "bad-request", "sent"], reply
    assert reply["results"][0]["ref"] == "s" and "11-bit" in reply["results"][1]["error"]
    assert await until(lambda: any(f.can_id == 0x102 for f in peer.frames()), 2)
    slow = [f for f in peer.frames() if f.can_id == 0x102][-1]
    assert dbc.decode_message(db.message("Slow"), slow.data)["Value"] == -9
    broker.publish("lab/can/send", b"not json")
    assert await until(lambda: len(broker.topics("lab/can/send/result")) == 3)
    assert "not JSON" in json.loads(broker.topics("lab/can/send/result")[-1][0])["error"]
    # the transmit policy: off -> refused with its code
    off = dict(hub.bus.to_dict())
    off["tx"]["enabled"] = False
    from ser2netweb.can.config import CanBusConfig
    hub.update(CanBusConfig.from_dict(off))
    broker.publish("lab/can/send", b'{"id": "124", "data": "01"}')
    assert await until(lambda: len(broker.topics("lab/can/send/result")) == 4)
    reply = json.loads(broker.topics("lab/can/send/result")[-1][0])
    assert reply == {"result": "tx-disabled", "ok": False}, reply
    # a command published retained: sent when it comes live, not again when the broker
    # hands out its copy after the reconnect below
    on = dict(hub.bus.to_dict())
    on["tx"]["enabled"] = True
    hub.update(CanBusConfig.from_dict(on))
    broker.publish("lab/can/send", b'{"id": "125", "data": "01"}', retain=True)
    assert await until(lambda: len(broker.topics("lab/can/send/result")) == 5)
    assert await until(lambda: any(f.can_id == 0x125 for f in peer.frames()), 2)
    # the link dropped: paho connects again, the retained command comes, not sent; the
    # values are published again
    before = len(broker.payloads("lab/can/signals/Fast/Speed"))
    broker.drop()
    assert await until(lambda: len(broker.payloads("lab/can/status")) >= 2
                       and broker.payloads("lab/can/status")[-1] == b"online", 10)
    assert await until(lambda: len(broker.payloads("lab/can/signals/Fast/Speed")) > before, 5)
    await asyncio.sleep(0.3)
    assert len([f for f in peer.frames() if f.can_id == 0x125]) == 1, "the retained copy"
    assert len(broker.topics("lab/can/send/result")) == 5
    st = bridge.status()
    assert st["connection"]["state"] == "connected" and st["commands"] >= 4, st
    assert any(s.kind == "mqtt" and s.user == f"mqtt:127.0.0.1:{broker.port}"
               for s in hub.sessions())
    await bridge.stop()
    assert await until(lambda: broker.payloads("lab/can/status")[-1] == b"offline")
    assert not any(s.kind == "mqtt" for s in hub.sessions())
    _done(name, hub, sig)
    print("plain: status, bus state, frames per id, signals (JSON, retained, on change), "
          "commands through the policy with answers, a retained copy not sent again, reconnect  OK")


async def batched(broker):
    name = "mqtt-batch"
    peer, hub, sig = _bus(name, broker, {"base_topic": "b", "frames": "batch",
                                         "batch_ms": 200, "signals": False, "status": False})
    bridge = cm.CanMqttBridge(hub, signals=sig)
    assert await bridge.start()
    assert await until(lambda: broker.topics("b/status"))
    assert "b/send" not in broker.subscriptions, "commands off: not subscribed"
    for i in range(30):
        peer.send(0x300 + (i % 3), bytes([i]))
    assert await until(lambda: sum(len(json.loads(p)) for p in broker.payloads("b/frames"))
                       == 30, 5)
    batches = [json.loads(p) for p in broker.payloads("b/frames")]
    assert len(batches) <= 3 and [f["data"] for b in batches for f in b] == [
        f"{i:02x}" for i in range(30)], batches
    assert not [t for t, *_ in broker.messages if t.startswith("b/signals")]
    assert not broker.payloads("b/bus")
    await bridge.stop()
    _done(name, hub, sig)
    print("batched: the frames of each batch_ms in one message; commands off: no "
          "subscription  OK")


def node_topic(kind, dev=None):
    return sparkplug.topic("plant", kind, "can1", dev)


def _metrics(broker, kind, dev=None):
    return [sparkplug.decode_payload(p) for p in broker.payloads(node_topic(kind, dev))]


def _command(*metrics):
    return sparkplug.encode_payload(sparkplug.Payload(timestamp=1, seq=None,
                                                      metrics=list(metrics)))


async def sparkplug_b(broker, tmp):
    name = "mqtt-spb"
    peer, hub, sig = _bus(name, broker, {"payload_format": "sparkplug_b", "base_topic": "",
                                         "sparkplug_group_id": "plant",
                                         "sparkplug_node_id": "can1", "commands": True,
                                         "signals_ms": 0}, data_dir=tmp)
    bridge = cm.CanMqttBridge(hub, signals=sig)
    assert await bridge.start()
    assert await until(lambda: broker.payloads(node_topic("NBIRTH"))
                       and len([t for t, *_ in broker.messages if "/DBIRTH/" in t]) == 6)
    births = {t.rsplit("/", 1)[1]: sparkplug.decode_payload(p)
              for t, p, _q, _r in broker.messages if "/DBIRTH/" in t}
    assert set(births) == {"Fast", "Medium", "Slow", "Event", "DutStatus", "Wide"}, births
    fast = {m.name: m for m in births["Fast"].metrics}
    assert fast["Speed"].datatype == sparkplug.DataType.Double and fast["Speed"].is_null
    assert {m.name: m.datatype for m in births["Slow"].metrics} == {
        "Flag": sparkplug.DataType.Boolean, "Value": sparkplug.DataType.Int64}
    nbirth = _metrics(broker, "NBIRTH")[0]
    assert {m.name: m.value for m in nbirth.metrics}["bdSeq"] == 0
    assert os.path.isfile(os.path.join(tmp, "sparkplug-bdseq.json")), "kept in the bus's folder"
    db = load_db()
    peer.send(0x102, dbc.encode(db, "Slow", {"Flag": 1, "Value": 33}))
    assert await until(lambda: _metrics(broker, "DDATA", "Slow"))
    data = {m.name: m.value for m in _metrics(broker, "DDATA", "Slow")[-1].metrics}
    assert data == {"Flag": True, "Value": 33}, data
    peer.send(0x102, dbc.encode(db, "Slow", {"Flag": 1, "Value": 33}))
    await asyncio.sleep(0.3)
    assert len(_metrics(broker, "DDATA", "Slow")) == 1, "report by exception"
    # DCMD: a frame of Slow with the new value (the others as the bus had them)
    dcmd = "spBv1.0/plant/DCMD/can1/+"
    assert await until(lambda: dcmd in broker.subscriptions)
    broker.publish(node_topic("DCMD", "Slow"), _command(sparkplug.Metric(
        name="Value", datatype=sparkplug.DataType.Int64, value=-200)))
    assert await until(lambda: any(f.can_id == 0x102 for f in peer.frames()), 2)
    assert await until(lambda: any(m.name == "Value" and m.value == -200
                                   for d in _metrics(broker, "DDATA", "Slow")
                                   for m in d.metrics))
    sent = [f for f in peer.frames() if f.can_id == 0x102][-1]
    assert dbc.decode_message(db.message("Slow"), sent.data) == {"Flag": 1, "Value": -200}
    # an unknown signal is ignored (logged), a refused frame sends back what the bus has
    off = dict(hub.bus.to_dict())
    off["tx"]["allow_ids"] = "7FF"
    from ser2netweb.can.config import CanBusConfig
    hub.update(CanBusConfig.from_dict(off))
    n = len(_metrics(broker, "DDATA", "Slow"))
    broker.publish(node_topic("DCMD", "Slow"), _command(sparkplug.Metric(
        name="Value", datatype=sparkplug.DataType.Int64, value=5)))
    assert await until(lambda: len(_metrics(broker, "DDATA", "Slow")) > n)
    back = {m.name: m.value for m in _metrics(broker, "DDATA", "Slow")[-1].metrics}
    assert back == {"Value": -200}, back
    frames = len([f for f in peer.frames() if f.can_id == 0x102])
    await asyncio.sleep(0.2)
    assert len([f for f in peer.frames() if f.can_id == 0x102]) == frames
    # NCMD rebirth
    broker.publish(node_topic("NCMD"), _command(sparkplug.Metric(
        name=sparkplug.REBIRTH, datatype=sparkplug.DataType.Boolean, value=True)))
    assert await until(lambda: len(_metrics(broker, "NBIRTH")) == 2, 5)
    await bridge.stop()
    assert await until(lambda: _metrics(broker, "NDEATH"))
    assert {m.name: m.value for m in _metrics(broker, "NDEATH")[-1].metrics}["bdSeq"] == 0
    _done(name, hub, sig)
    print("Sparkplug B: NBIRTH / DBIRTH per message, DDATA by exception, a DCMD sends its "
          "frame and the value comes back, a refused one reports the bus's, rebirth, NDEATH  OK")


async def commands_off(broker):
    name = "mqtt-spb-off"
    peer, hub, sig = _bus(name, broker, {"payload_format": "sparkplug_b", "base_topic": "",
                                         "sparkplug_group_id": "plant",
                                         "sparkplug_node_id": "can1", "signals_ms": 0})
    bridge = cm.CanMqttBridge(hub, signals=sig, state_dir="")
    assert await bridge.start()
    db = load_db()
    # (a value decoded before the births would be in them, and no DDATA would come)
    assert await until(lambda: _metrics(broker, "DBIRTH", "Slow"))
    peer.send(0x102, dbc.encode(db, "Slow", {"Flag": 0, "Value": 4}))
    assert await until(lambda: _metrics(broker, "DDATA", "Slow"))
    n = len(_metrics(broker, "DDATA", "Slow"))
    broker.publish(node_topic("DCMD", "Slow"), _command(sparkplug.Metric(
        name="Value", datatype=sparkplug.DataType.Int64, value=99)))
    assert await until(lambda: len(_metrics(broker, "DDATA", "Slow")) > n)
    assert {m.name: m.value for m in _metrics(broker, "DDATA", "Slow")[-1].metrics} == {
        "Value": 4}
    assert not [f for f in peer.frames() if f.can_id == 0x102 and f.flags & F_TX]
    await bridge.stop()
    _done(name, hub, sig)
    print("Sparkplug B with commands off: a DCMD is refused, the bus's value comes back  OK")


def test_with_broker():
    if not need("paho.mqtt.client", what="CAN on MQTT through a broker"):
        return
    from tests._mqtt_broker import MqttBroker
    with MqttBroker() as broker:
        asyncio.run(plain(broker))
    with MqttBroker() as broker:
        asyncio.run(batched(broker))
    with tempfile.TemporaryDirectory() as tmp, MqttBroker() as broker:
        asyncio.run(sparkplug_b(broker, tmp))
    with MqttBroker() as broker:
        asyncio.run(commands_off(broker))


def test_without_paho():
    """paho-mqtt missing: start() says so and returns False (as a mapping's MQTT)."""
    name = "mqtt-nopaho"

    class Off:
        state = {"state": "off", "error": "paho-mqtt is not installed"}

        def __init__(self, *a, **kw):
            pass

        def connect(self):
            return False

    SimNode(name, "peer", RATE)
    hub = make_hub(name, mqtt={"enabled": True, "host": "h", "base_topic": "x"})

    async def run():
        bridge = cm.CanMqttBridge(hub, publisher_factory=Off)
        assert not await bridge.start()
        assert bridge.status()["connection"] == {"state": "off",
                                                 "error": "paho-mqtt is not installed"}
        assert not any(s.kind == "mqtt" for s in hub.sessions())
        await bridge.stop()
        off = cm.CanMqttBridge(make_hub(name + "2"))
        assert not await off.start(), "mqtt.enabled off: nothing"
        off.hub.stop()
    asyncio.run(run())
    hub.stop()
    SimBus.discard(name)
    SimBus.discard(name + "2")
    print("without paho / switched off: start() says why, nothing runs  OK")


def main():
    test_pure_parts()
    test_without_paho()
    test_with_broker()
    print("\nPASS: CAN on MQTT")


if __name__ == "__main__":
    main()
