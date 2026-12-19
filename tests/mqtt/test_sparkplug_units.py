"""Sparkplug B devices of units that come and go (ser2netweb/engine/sparkplug_node.py), what
test_sparkplug_node.py leaves out:

  * a unit that has no points (no device) going offline or online: nothing is sent;
  * a unit that goes offline twice: one DDEATH; its values that still come in (a poll
    under way) are not sent as DDATA until its DBIRTH, which carries them;
  * a unit online again: DBIRTH with the values just read, DDATA after it as before.

Run: python3 tests/mqtt/test_sparkplug_units.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb.config import MappingConfig
from ser2netweb.engine import sparkplug
from ser2netweb.engine.sparkplug_node import SparkplugNode

POINTS = [
    {"name": "temp", "unit": 1, "fn": 4, "address": 0, "dtype": "float32"},
    {"name": "level", "unit": 2, "fn": 3, "address": 30, "dtype": "uint16"},
]


class FakeClient:
    def __init__(self):
        self.published = []

    def will_set(self, *a, **k):
        pass

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, bytes(payload)))

    def subscribe(self, topic, qos=0):
        pass


def _node():
    m = MappingConfig.from_dict({
        "name": "Line 4", "kind": "net", "serial": {"port": "fake"},
        "network": {"mode": "server", "protocol": "modbus", "bind_ip": "127.0.0.1",
                    "port": 1503},
        "mqtt": {"enabled": True, "host": "broker", "base_topic": "plant/b",
                 "payload_format": "sparkplug_b"},
        "modbus_poll": {"interval_s": 1, "points": POINTS}})
    m.validate()
    node = SparkplugNode(m, lambda _m: None, lambda point, value, refused=None: None)
    pub = node.publisher()
    client = FakeClient()
    pub._client = client
    pub.connect()
    pub.handle_connect()  # CONNACK: NBIRTH + DBIRTHs
    return node, client


def _sent(client, kind, dev=None):
    t = sparkplug.topic("ser2net", kind, "Line_4", dev)
    return [sparkplug.decode_payload(p) for topic, p in client.published if topic == t]


def _values(payload):
    return {m.name: (None if m.is_null else m.value) for m in payload.metrics}


def test_units_without_a_device():
    node, client = _node()
    before = list(client.published)
    node.device_offline(9)
    node.device_online(9, {"temp": 1.0}, {})
    assert client.published == before, "a unit without points has no device to report"
    assert node.dead == set()
    print("a unit without points going offline / online: nothing sent  OK")


def test_offline_twice_and_values_meanwhile():
    node, client = _node()
    node.update({"temp": 20.5, "level": 3})
    assert [_values(p) for p in _sent(client, "DDATA", "unit2")] == [{"level": 3}]
    node.device_offline(2)
    node.device_offline(2)
    assert len(_sent(client, "DDEATH", "unit2")) == 1, "one DDEATH per outage"
    node.update({"temp": 21.0, "level": 4})  # a poll under way when the unit went away
    assert [_values(p) for p in _sent(client, "DDATA", "unit2")] == [{"level": 3}], \
        "an offline unit's value was sent as DDATA"
    assert [_values(p) for p in _sent(client, "DDATA", "unit1")][-1] == {"temp": 21.0}
    births = len(_sent(client, "DBIRTH", "unit2"))
    node.device_online(2, {"level": 5}, {"level": 1234})  # (the unit's reads only)
    birth = _sent(client, "DBIRTH", "unit2")
    assert len(birth) == births + 1 and _values(birth[-1]) == {"level": 5}, _values(birth[-1])
    assert [m.timestamp for m in birth[-1].metrics] == [1234]
    node.update({"level": 6})
    assert _values(_sent(client, "DDATA", "unit2")[-1]) == {"level": 6}
    print("a unit offline twice: one DDEATH, its values held back until its DBIRTH  OK")


def main():
    test_units_without_a_device()
    test_offline_twice_and_values_meanwhile()
    print("\nPASS: Sparkplug devices of units that come and go")


if __name__ == "__main__":
    main()
