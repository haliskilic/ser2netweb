"""Home Assistant's MQTT discovery (ser2netweb/engine/ha_discovery.py, mqtt.ha_discovery).

  * the messages: a device for the mapping and one per Modbus unit, the kind of entity of
    each point, its limits, its availability, the keys Home Assistant asks for; ids that
    don't depend on the mapping's name and never meet; nothing with Sparkplug B, MQTT off or
    the setting off (the default);
  * the value templates give what Home Assistant reads as the state (rendered with Jinja and
    stand-ins for its filters), as text and as JSON, a failed read included;
  * against a broker: published retained after each connect and again after Home Assistant's
    "online"; the units' states come with it; a command as Home Assistant sends it is
    written;
  * leftovers: a removed point (platform alone, then without it), a removed unit, discovery
    switched off, a deleted mapping, another prefix or broker, a mapping deleted while the
    broker was away; a restart, a stop and a disabled mapping take nothing back; a file that
    can't be read;
  * settings: checks of an edit, text for the switch, what the form keeps.

Needs paho-mqtt for the parts with a broker. Run: python3 tests/mqtt/test_ha_discovery.py
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import socket
import sys
import tempfile
from unittest import mock

import jinja2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._mqtt_broker import MqttBroker
from tests._optional import need
from tests._server import free_port
from tests.modbus.test_modbus_mqtt_broker import Slave

from ser2netweb.config import ConfigError, MappingConfig, _mqtt_topics
from ser2netweb.engine import ha_discovery, serial_io
from ser2netweb.engine.supervisor import Supervisor
from ser2netweb.web.routes import forms

INST = "0123456789abcdef"
POINTS = [
    {"name": "temp", "unit": 1, "fn": 4, "address": 0, "dtype": "float32",
     "unit_of_measurement": "°C", "device_class": "temperature", "state_class": "measurement"},
    {"name": "setpoint", "unit": 1, "fn": 3, "address": 10, "dtype": "int16", "scale": 0.1,
     "writable": True, "min": 5, "max": 80},
    {"name": "pump", "unit": 2, "fn": 1, "address": 0, "dtype": "bool", "writable": True},
]


def gw(points=None, name="PLC 1", mid="m1", network=None, enabled=True, **mqtt) -> MappingConfig:
    # fixed port: Site.put() gives a mapping it starts a free one
    m = MappingConfig.from_dict({
        "id": mid, "name": name, "enabled": enabled, "serial": {"port": "fake"},
        "network": {"protocol": "modbus", "bind_ip": "127.0.0.1", "port": 1502,
                    **(network or {})},
        "mqtt": {"enabled": True, "host": "127.0.0.1", "base_topic": "plant/a",
                 "ha_discovery": True, **mqtt},
        "modbus_poll": {"interval_s": 0.2, "points": POINTS if points is None else points}})
    return m


def point(**p) -> dict:
    """The component of one point."""
    out = ha_discovery.messages(gw([{"name": "p", "unit": 1, **p}],
                                   network={"read_only": p.pop("ro", False)}), INST)
    parts = [c for d in out.values() for k, c in d["components"].items()
             if k not in ("status", "unit_status")]
    assert len(parts) <= 1, parts
    return parts[0] if parts else {}


# ---------------------------------------------------------------- the messages
def test_messages() -> None:
    out = ha_discovery.messages(gw(), INST)
    node = f"homeassistant/device/{INST}_m1"
    assert list(out) == [f"{node}/config", f"{node}_u1/config", f"{node}_u2/config"], list(out)
    own, one, two = out.values()
    assert own["components"] == {"status": {
        "platform": "binary_sensor", "device_class": "connectivity",
        "entity_category": "diagnostic", "state_topic": "plant/a/status",
        "payload_on": "online", "payload_off": "offline", "unique_id": f"{INST}_m1_status"}}
    assert own["device"]["name"] == "PLC 1" and own["origin"]["name"] == "ser2netweb"
    assert one["device"]["identifiers"] == [f"{INST}_m1_u1"]
    assert one["device"]["via_device"] == f"{INST}_m1" == own["device"]["identifiers"][0]
    assert one["device"]["name"] == "PLC 1 unit 1"
    assert set(one["components"]) == {"sensor_temp", "number_setpoint", "unit_status"}
    temp = one["components"]["sensor_temp"]
    assert temp["availability"] == [{"topic": "plant/a/status"},
                                    {"topic": "plant/a/unit1/status"}]
    assert temp["availability_mode"] == "all" and temp["name"] == "temp"
    assert (temp["unit_of_measurement"], temp["device_class"], temp["state_class"]) == (
        "°C", "temperature", "measurement")
    assert temp["state_topic"] == "plant/a/temp" and "command_topic" not in temp
    number = one["components"]["number_setpoint"]
    assert (number["min"], number["max"], number["step"]) == (5, 80, 0.1), number
    assert number["command_topic"] == "plant/a/setpoint/set" and "state_class" not in number
    # the unit's own state is there while the unit isn't
    assert one["components"]["unit_status"]["availability"] == [{"topic": "plant/a/status"}]
    pump = two["components"]["switch_pump"]
    assert (pump["payload_on"], pump["payload_off"], pump["state_on"]) == ("1", "0", "1")
    # the rules of Home Assistant's page: ids, a platform and a unique id each, JSON
    seen = set()
    for topic, d in out.items():
        assert re.fullmatch(r"homeassistant/device/[A-Za-z0-9_-]+/config", topic), topic
        assert d["device"] and d["origin"]["name"] and d["components"]
        for c in d["components"].values():
            assert c["platform"] and c["unique_id"] not in seen, c
            seen.add(c["unique_id"])
        json.dumps(d, allow_nan=False)
    # another name, prefix or base topic: the same ids
    renamed = ha_discovery.messages(gw(name="x", ha_prefix="/ha/", base_topic="b"), INST)
    assert [t.replace("ha/", "homeassistant/", 1) for t in renamed] == list(out)
    assert {c["unique_id"] for d in renamed.values() for c in d["components"].values()} == seen
    # ... another instance's or mapping's are others
    for other in (ha_discovery.messages(gw(), "ffff"), ha_discovery.messages(gw(mid="m2"), INST)):
        assert not set(other) & set(out)
    # names that leave the same letters don't meet
    names = ["a b", "a-b", "a_b", "a/b", "ş", "ğ", "A b", "a  b"]
    d = ha_discovery.messages(gw([{"name": n} for n in names]), INST)
    keys = [k for m in d.values() for k in m["components"] if k.startswith("sensor_")]
    assert len(set(keys)) == len(names) and all(
        re.fullmatch(r"[A-Za-z0-9_-]+", k) for k in keys), keys
    print("messages: a device per mapping and unit, ids that don't depend on the name  OK")


def test_kinds() -> None:
    for p, platform in (
            ({"fn": 1, "dtype": "bool"}, "binary_sensor"), ({"fn": 2, "dtype": "bool"}, "binary_sensor"),
            ({"fn": 3, "dtype": "bool", "bit": 3}, "binary_sensor"),
            ({"fn": 3}, "sensor"), ({"fn": 3, "dtype": "string", "length": 4}, "sensor"),
            ({"fn": 1, "dtype": "bool", "writable": True}, "switch"),
            ({"fn": 3, "writable": True}, "number"),
            ({"fn": 3, "writable": True, "allowed": [0, 1, 2]}, "select"),
            ({"fn": 3, "writable": True, "allowed": list(range(60))}, "number"),
            ({"fn": 3, "writable": True, "min": 5, "max": 5}, "sensor"),
            # never writable on a read-only mapping; a write-only point is nothing then
            ({"fn": 1, "dtype": "bool", "writable": True, "ro": True}, "binary_sensor"),
            ({"fn": 3, "writable": True, "ro": True}, "sensor"),
            ({"fn": 3, "writable": True, "poll": False, "ro": True}, None),
            # stored ones the edits refuse: read only
            ({"fn": 4, "writable": True}, "sensor"),
            ({"fn": 3, "dtype": "string", "length": 2, "writable": True}, "sensor")):
        c = point(**p)
        assert c.get("platform") == platform, (p, c)
        assert ("command_topic" in c) == (platform in ("switch", "number", "select")), (p, c)
    # write-only, or a broadcast: no state, and no unit state to wait for
    for p in ({"poll": False}, {"unit": 0}):
        c = point(**{"fn": 3, "writable": True, **p})
        assert "state_topic" not in c and c["availability"] == [{"topic": "plant/a/status"}], c
    # what a number offers: its type's range, scaled, within its own limits
    for p, want in (({}, (0, 65535, 1)), ({"dtype": "int16", "scale": -0.5}, (-16383.5, 16384, 0.5)),
                    ({"dtype": "int16", "min": -5}, (-5, 32767, 1)),
                    ({"scale": 0.0001}, (0, 6.5535, 0.001)), ({"scale": 0, "max": 9}, (0, 9, 1)),
                    ({"dtype": "uint32", "min": -9, "max": 1e12}, (0, 4294967295, 1))):
        c = point(fn=3, writable=True, **p)
        got = (c["min"], c["max"], c["step"])
        assert all(math.isclose(a, b, abs_tol=1e-9) for a, b in zip(got, want, strict=True)), (p, got)
    c = point(fn=3, dtype="float64", writable=True)
    assert c["min"] < -1e38 and c["max"] > 1e38 and c["mode"] == "box"
    # keys that don't suit the entity are left out
    keys = {"unit_of_measurement": "V", "device_class": "voltage", "state_class": "total"}
    for p, want in (({"fn": 3}, set(keys)), ({"fn": 3, "writable": True}, set(keys) - {"state_class"}),
                    ({"fn": 2, "dtype": "bool"}, {"device_class"}),
                    ({"fn": 1, "dtype": "bool", "writable": True}, set()),
                    ({"fn": 3, "dtype": "string", "length": 2}, set()),
                    ({"fn": 3, "writable": True, "allowed": [1, 2]}, set())):
        assert set(point(**p, **keys)) & set(keys) == want, (p, want)
    assert point(fn=3, scale=0.01)["suggested_display_precision"] == 2
    assert "suggested_display_precision" not in point(fn=3, scale=10)
    print("kinds: sensors, switches, numbers and selects; read-only and write-only points  OK")


def test_off() -> None:
    def none(m):
        assert ha_discovery.messages(m, INST) == {}
        assert not ha_discovery.HaDiscovery(m, print).subscriptions()
    for off in (gw(ha_discovery=False), gw(enabled=False, **{"ha_discovery": "yes"}),
                gw(payload_format="sparkplug_b"), gw([]), gw(ha_prefix="a/#"), gw(base_topic="a/+")):
        none(off)
    m = gw()
    m.mqtt.enabled = False
    none(m)
    assert MappingConfig().mqtt.ha_discovery is False
    # a serial line: its state and the last line
    m = gw([], network={"protocol": "raw"})
    (topic, d), = ha_discovery.messages(m, INST).items()
    assert topic == f"homeassistant/device/{INST}_m1/config" and set(d["components"]) == {
        "status", "line"}
    assert d["components"]["line"]["state_topic"] == "plant/a"
    # the units' states count among the topics (a point named so is refused)
    assert ("plant/a/unit1/status", "unit", 1) in _mqtt_topics(gw())
    assert not [t for t in _mqtt_topics(gw(ha_discovery=False)) if t[1] == "unit"]
    print("off by default, and with Sparkplug B, without points or MQTT; serial lines  OK")


def test_control_characters() -> None:
    """A name Home Assistant takes in no topic: that point is left out, not its whole unit."""
    names = ["a\nb", "a\x01b", "a\x85b", "a\ufdd0", "a\uffff", "good", "~", "{{x}}", "ş/ö"]
    m = gw([{"name": n} for n in names], name="PLC\n1")
    unit = ha_discovery.messages(m, INST)[f"homeassistant/device/{INST}_m1_u1/config"]
    assert {c.get("name") for c in unit["components"].values()} == {None, *names[5:]}, unit
    assert "\n" not in unit["device"]["name"]
    assert ha_discovery.unfit_points(m) == names[:5]
    for change in ({"base_topic": "a\nb"}, {"ha_prefix": "a\x01b"}):
        assert ha_discovery.messages(gw(**change), INST) == {}, change
    print("names with control characters: those points are left out  OK")


def render(template: str, payload: str) -> str:
    """As Home Assistant renders a value_template (its float filter and is_number)."""
    def to_float(value, default=0.0):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    def is_number(value):
        n = to_float(value, None)
        return n is not None and math.isfinite(n)
    env = jinja2.Environment(autoescape=False)
    env.filters["float"] = to_float
    env.globals["is_number"] = is_number
    variables = {"value": payload}
    with contextlib.suppress(ValueError):
        variables["value_json"] = json.loads(payload)
    return env.from_string(template).render(**variables).strip()


def test_templates() -> None:
    from ser2netweb.engine.modbus_gateway import encode_value
    bit = {"fn": 1, "dtype": "bool"}
    select = {"fn": 3, "writable": True, "allowed": [0, 0.3, 10.0, -5]}
    for p, value, want in (
            ({"fn": 3}, 42, "42"), ({"fn": 3, "dtype": "float32"}, 21.5, "21.5"),
            ({"fn": 3, "dtype": "float32"}, math.nan, "None"),
            ({"fn": 3, "dtype": "float32"}, math.inf, "None"),
            (bit, True, "1"), (bit, False, "0"), ({**bit, "writable": True}, True, "1"),
            ({"fn": 3, "writable": True}, 7, "7"),
            (select, 0.1 + 0.2, "0.3"), (select, 10, "10"), (select, 0, "0"), (select, -5.0, "-5"),
            (select, 0.31, "None"), (select, 4, "None"),
            ({"fn": 3, "dtype": "string", "length": 125}, "ş" * 300, "ş" * 255),
            ({"fn": 3, "dtype": "string", "length": 5}, "{{ 1 }}", "{{ 1 }}")):
        for fmt in ("text", "json"):
            m = gw([{"name": "p", **p}], value_format=fmt)
            c = next(c for d in ha_discovery.messages(m, INST).values()
                     for k, c in d["components"].items() if k.endswith("_p"))
            payload = encode_value(value, fmt, 1).decode()
            got = render(c["value_template"], payload) if "value_template" in c else payload
            assert got == want, (p, fmt, value, got)
            if c["platform"] == "select" and want != "None":
                assert want in c["options"], c["options"]
            if fmt == "json":   # a read that failed: unknown
                bad = encode_value(None, fmt, 1, good=False).decode()
                assert render(c["value_template"], bad) == "None", (p, c["value_template"])
    line = ha_discovery.messages(gw([], network={"protocol": "raw"}), INST)
    template = next(iter(line.values()))["components"]["line"]["value_template"]
    assert render(template, "x" * 300) == "x" * 255
    print("value templates: text and JSON, options, a failed read, long text  OK")


# ---------------------------------------------------------------- with a broker
class Site:
    """A supervisor with its data folder, mappings by id, and a slave as the serial port."""

    def __init__(self, tmp: str, slave: Slave, instance: str = INST) -> None:
        self.maps: dict[str, MappingConfig] = {}
        self.logs: list[str] = []
        self.tmp, self.slave = tmp, slave
        self.sup = Supervisor(logger=self.logs.append, state_dir=tmp, lookup=self.maps.get)
        self.sup.instance = lambda: instance

    async def put(self, m: MappingConfig, port: int) -> None:
        m.mqtt.port, m.network.port = port, free_port()
        m.validate()
        m.validate_input()
        self.maps[m.id] = m
        ok, why = await self.sup.apply_mapping(m)
        assert ok, why
        client = getattr(getattr(self.sup._runners[m.id], "_mqtt", None), "_client", None)
        if client is not None:
            client.reconnect_delay_set(min_delay=0.2, max_delay=0.5)
            ha = self.sup._runners[m.id].ha   # connected, and its round has ended
            if ha is not None and ha._mqtt is not None:
                await until(lambda: ha._task is not None and ha._task.done(), note="a round")

    async def delete(self, mid: str) -> None:
        del self.maps[mid]
        await self.sup.remove_mapping(mid)

    def stored(self) -> dict:
        return ha_discovery.load(os.path.join(self.tmp, ha_discovery.STATE_FILE))


async def until(what, timeout: float = 15.0, note="") -> None:
    end = asyncio.get_running_loop().time() + timeout
    while not what():
        assert asyncio.get_running_loop().time() < end, f"timed out: {note or what}"
        await asyncio.sleep(0.02)


def retained(broker: MqttBroker) -> dict[str, dict]:
    """The discovery messages the broker keeps, by object id: component id -> its config."""
    kept: dict[str, bytes] = {}
    for topic, payload, _qos, retain in list(broker.messages):
        if topic.endswith("/config"):
            assert retain, topic
            kept[topic] = payload
    return {t.split("/")[-2]: json.loads(p)["components"] for t, p in kept.items() if p}


def ids(broker: MqttBroker) -> dict[str, set[str]]:
    return {t: set(c) for t, c in retained(broker).items()}


@contextlib.asynccontextmanager
async def site():
    async with Slave() as slave:
        async def open_bus(settings, *a, **kw):
            r, w = await asyncio.open_connection("127.0.0.1", slave.port)
            return r, w, None, settings.port
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(serial_io, "open_serial", open_bus), \
                mock.patch.object(ha_discovery, "BIRTH_DELAY_S", (0.05, 0.1)):
            s = Site(tmp, slave)
            try:
                yield s
            finally:
                await s.sup.stop_all()


ALL = {f"{INST}_m1": {"status"}, f"{INST}_m1_u1": {"sensor_temp", "number_setpoint", "unit_status"},
       f"{INST}_m1_u2": {"switch_pump", "unit_status"}}
ONE = {k: v for k, v in ALL.items() if not k.endswith("_u2")}


async def test_published() -> None:
    async with site() as s:
        with MqttBroker() as broker:
            await s.put(gw(), broker.port)
            await until(lambda: ids(broker) == ALL, note="the messages")
            await until(lambda: b"online" in broker.payloads("plant/a/unit1/status"),
                        note="the units' states, without unit_status")
            await until(lambda: broker.payloads("plant/a/temp"), note="a value")
            await until(lambda: s.stored(), note="the file")
            assert set(s.stored()) == {f"127.0.0.1:{broker.port}"}, s.stored()
            # Home Assistant (re)starts: once more, once for several; its "offline": nothing
            topic = f"homeassistant/device/{INST}_m1/config"
            assert len(broker.topics(topic)) == 1
            broker.publish("homeassistant/status", b"offline")
            for _ in range(3):
                broker.publish("homeassistant/status", b"online")
            await until(lambda: len(broker.topics(topic)) == 2, note="after online")
            await asyncio.sleep(0.4)
            assert len(broker.topics(topic)) == 2, "one answer to several"
            # a new connection: again
            broker.drop()
            await until(lambda: len(broker.topics(topic)) == 3, note="after a reconnect")
            # commands as Home Assistant's switch and number send them
            pump = retained(broker)[f"{INST}_m1_u2"]["switch_pump"]
            broker.publish(pump["command_topic"], pump["payload_on"].encode())
            await until(lambda: broker.payloads("plant/a/pump/set/result") == [b"ok"],
                        note="the switch")
            broker.publish("plant/a/setpoint/set", b"21.5")
            await until(lambda: s.slave.regs[10] == 215, note="the number")
            said = [x for x in s.logs if "Home Assistant" in x]
            assert len(said) == 1 and "3 device(s) with 6 entities" in said[0], said
            # stopped, started again: nothing is taken back
            before = len(broker.messages)
            await s.sup.stop_all()
            assert not [m for m in broker.messages[before:] if m[0].endswith("/config")]
            assert ids(broker) == ALL and broker.payloads("plant/a/status")[-1] == b"offline"
    print("published retained after each connect and Home Assistant's start; commands  OK")


async def test_leftovers() -> None:
    async with site() as s:
        with MqttBroker() as broker, MqttBroker() as other:
            port = broker.port
            await s.put(gw(), port)
            await until(lambda: ids(broker) == ALL)
            await until(lambda: s.stored())
            # a point goes: first its platform alone, then without it; one that changes its
            # kind the same way
            before = len(broker.messages)
            points = [dict(p) for p in POINTS[1:]]
            points[0].pop("writable"), points[0].pop("min"), points[0].pop("max")
            await s.put(gw(points), port)
            await until(lambda: ids(broker).get(f"{INST}_m1_u1") == {"sensor_setpoint",
                                                                    "unit_status"})
            steps = [json.loads(m[1])["components"] for m in broker.messages[before:]
                     if m[0].endswith("_u1/config")]
            assert steps[0]["sensor_temp"] == {"platform": "sensor"}, steps[0]
            assert steps[0]["number_setpoint"] == {"platform": "number"}, steps[0]
            assert len(steps) == 2 and "sensor_temp" not in steps[1], steps
            # a unit goes
            await s.put(gw(POINTS[:2]), port)
            await until(lambda: ids(broker) == ONE, note="unit 2 gone")
            # switched off (the connection stays): all of it; and on again
            await s.put(gw(ha_discovery=False), port)
            await until(lambda: ids(broker) == {}, note="switched off")
            await until(lambda: s.stored() == {}, note="the file")
            await s.put(gw(), port)
            await until(lambda: ids(broker) == ALL)
            # another prefix
            await s.put(gw(ha_prefix="ha2"), port)
            await until(lambda: {t for t, p, _q, _r in broker.messages if t.startswith("ha2/")
                                 and p} == {f"ha2/device/{i}/config" for i in ALL})
            await until(lambda: not [t for t in ALL if broker.payloads(
                f"homeassistant/device/{t}/config")[-1]], note="the old prefix's")
            await until(lambda: len(s.stored()[f"127.0.0.1:{port}"]["m1"]) == 3)
            # another broker: taken back from this one at the stop
            await s.put(gw(ha_prefix="ha2"), other.port)
            await until(lambda: ids(broker) == {} and ids(other) == ALL, note="moved")
            # disabled: kept (unavailable); MQTT off, or Sparkplug B: taken back
            await s.put(gw(ha_prefix="ha2", enabled=False), other.port)
            assert ids(other) == ALL
            for change in ({"enabled": False}, {"payload_format": "sparkplug_b"}):
                await s.put(gw(ha_prefix="ha2"), other.port)
                await until(lambda: ids(other) == ALL)
                await until(lambda: s.stored().get(f"127.0.0.1:{other.port}"))
                m = gw(ha_prefix="ha2")
                for key, value in change.items():
                    setattr(m.mqtt, key, value)
                await s.put(m, other.port)
                await until(lambda: ids(other) == {}, note=str(change))
            # deleted
            await s.put(gw(ha_prefix="ha2"), other.port)
            await until(lambda: ids(other) == ALL)
            await until(lambda: s.stored())
            await s.delete("m1")
            await until(lambda: ids(other) == {} and s.stored() == {}, note="deleted")
    print("leftovers: points, units, switched off, prefix, broker, MQTT off, deleted  OK")


async def test_broker_away() -> None:
    """Deleted while the broker can't be reached: another mapping of the instance takes its
    devices back once it is connected there; those of mappings that exist stay."""
    async with site() as s:
        with MqttBroker() as broker:
            port = broker.port
            key = f"127.0.0.1:{port}"
            for mid in ("m1", "m2"):
                await s.put(gw(mid=mid, base_topic=f"plant/{mid}"), port)
            await until(lambda: len(ids(broker)) == 6)
            await until(lambda: set(s.stored().get(key, {})) == {"m1", "m2"})
            # (as when the broker is gone: the runner's connection is down at the delete)
            with mock.patch.object(ha_discovery.HaDiscovery, "_up", lambda self: False):
                await s.delete("m1")
            assert len(ids(broker)) == 6 and set(s.stored()[key]) == {"m1", "m2"}
            await s.put(gw([], mid="m3", network={"protocol": "raw"}, base_topic="plant/m3",
                           ha_discovery=False), port)
            await until(lambda: {i.split("_")[1] for i in ids(broker)} == {"m2"},
                        note="m1's taken back by m3")
            await until(lambda: set(s.stored()[key]) == {"m2"})
            # a file that makes no sense or can't be read: discovery goes on
            path = os.path.join(s.tmp, ha_discovery.STATE_FILE)
            for text in ("not json", "[1]", '{"%s": {"m2": {"t": {"c": 5}, "u": 3}, "m9": 1}}' % key):
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(text)
                ha_discovery.load(path)
                n = len(broker.topics(f"homeassistant/device/{INST}_m2/config"))
                broker.publish("homeassistant/status", b"online")
                await until(lambda n=n: len(broker.topics(
                    f"homeassistant/device/{INST}_m2/config")) > n, note=text)
                await until(lambda: len(s.stored().get(key, {}).get("m2", {})) == 3, note=text)
            os.remove(path)
            os.mkdir(path)   # (can't be opened, on any system)
            n = len(broker.topics(f"homeassistant/device/{INST}_m2/config"))
            broker.publish("homeassistant/status", b"online")
            await until(lambda: len(broker.topics(
                f"homeassistant/device/{INST}_m2/config")) > n)
            await until(lambda: any("can't be used" in x for x in s.logs))
            os.rmdir(path)
    print("a mapping deleted while its broker was away; an unusable file  OK")


async def test_together() -> None:
    """Mappings that connect at the same time write the file next to each other; what one
    removes is never what another has just published (M4). One broker under two names: another
    mapping's devices stay (L2)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "f.json")
        change = ha_discovery._change
        change(path, "b", {}, {"m1": {"t1": {"a": "sensor"}, "t2": {"a": "sensor"}}})
        change(path, "b", {}, {"m1": {"t3": {"c": "sensor"}}})      # m1's own, meanwhile
        change(path, "b", {"m1": ["t2"], "m9": ["x"]}, {"m2": {"t": {"c": "switch"}}})
        assert ha_discovery.load(path) == {"b": {"m1": {"t1": {"a": "sensor"},
                                                        "t3": {"c": "sensor"}},
                                                 "m2": {"t": {"c": "switch"}}}}
        change(path, "b", {"m1": ["t1", "t3"], "m2": ["t"]}, {})
        assert ha_discovery.load(path) == {}
    async with site() as s:
        with MqttBroker() as broker:
            key = f"127.0.0.1:{broker.port}"
            for mid in ("m1", "m2", "m3"):
                await s.put(gw(mid=mid, base_topic=f"plant/{mid}"), broker.port)
            await until(lambda: set(s.stored().get(key, {})) == {"m1", "m2", "m3"})
            # m1 changes while its connection is down; then all connect at once
            points = [dict(p) for p in POINTS]
            points[2]["unit"] = 3
            m = gw(points, base_topic="plant/m1")
            for _ in range(5):
                with mock.patch.object(ha_discovery.HaDiscovery, "_up", lambda self: False):
                    await s.put(m, broker.port)
                for r in s.sup._runners.values():
                    r.ha.connected()
                want = {f"{INST}_m1", f"{INST}_m1_u1",
                        f"{INST}_m1_u{m.modbus_poll.points[2].unit}"}
                await until(lambda want=want: {t.split("/")[-2] for t in s.stored()[key]["m1"]}
                            == want == {i for i in ids(broker) if "_m1" in i}, note="m1's")
                m = gw([*points[:2], {**points[2], "unit": m.modbus_poll.points[2].unit + 1}],
                       base_topic="plant/m1")
            await s.delete("m1")
            await until(lambda: not [i for i in ids(broker) if "_m1" in i], note="m1 deleted")
    async with site() as s:
        with MqttBroker() as broker:
            m = gw()
            m.mqtt.host = "localhost"
            await s.put(m, broker.port)
            await until(lambda: ids(broker) == ALL and s.stored())
            with mock.patch.object(ha_discovery.HaDiscovery, "_up", lambda self: False):
                await s.sup.remove_mapping("m1")
            await s.put(gw(), broker.port)   # (the same broker by its other name)
            third = gw([], mid="m3", network={"protocol": "raw"}, base_topic="x",
                       ha_discovery=False)
            third.mqtt.host = "localhost"
            await s.put(third, broker.port)
            await asyncio.sleep(0.5)
            assert ids(broker) == ALL, ids(broker)
    print("several mappings at once, and one broker under two names: nothing lost  OK")


async def test_unanswered() -> None:
    """A broker that answers nothing and drops the connection: one round waits at most (L3)."""
    async with site() as s:
        with MqttBroker() as broker, mock.patch.object(ha_discovery, "ACK_CHECK_S", 0.1):
            await s.put(gw(), broker.port)
            ha = s.sup._runners["m1"].ha
            client = ha._mqtt._client
            client.reconnect_delay_set(0.05, 0.05)
            sessions = ha._mqtt._sessions

            def deaf(self, *args, **kwargs):
                raise OSError("dropped")
            with mock.patch.object(MqttBroker, "_published", deaf), \
                    mock.patch("threading.excepthook", lambda args: None):
                broker.drop()
                await until(lambda: ha._mqtt._sessions >= sessions + 12, timeout=40)
                waiting = [m.topic for m in list(client._out_messages.values())
                           if m.topic.endswith("/config")]
            assert len(waiting) <= 3, waiting
            n = len(broker.messages)
            await until(lambda: len({m[0] for m in broker.messages[n:]
                                     if m[0].endswith("/config")}) == 3, note="answered again")
            await until(lambda: ha._wait is None and ha._task is not None and ha._task.done())
            broker.publish("homeassistant/status", b"online")
            n = len(broker.messages)
            await until(lambda: len([m for m in broker.messages[n:]
                                     if m[0].endswith("/config")]) >= 3, note="a new round")
    print("a broker that answers nothing: no backlog of discovery messages  OK")


async def test_units_and_failed_start() -> None:
    """The units' states published for discovery only go with it (L5), also when the changed
    mapping can't start (L4)."""
    def kept(broker, unit):
        return broker.retained.get(f"plant/a/unit{unit}/status", (b"",))[0]
    async with site() as s:
        with MqttBroker() as broker:
            for unit_status in (False, True):
                await s.put(gw(unit_status=unit_status), broker.port)
                await until(lambda: kept(broker, 1) == kept(broker, 2) == b"online")
                await s.put(gw(POINTS[:2], unit_status=unit_status), broker.port)
                await until(lambda: ids(broker) == ONE)
                assert bool(kept(broker, 2)) is unit_status and kept(broker, 1), unit_status
                # off, by a save whose start fails: its port is in use
                m = gw(ha_discovery=False, unit_status=unit_status)
                with socket.create_server(("127.0.0.1", 0)) as taken:
                    m.mqtt.port, m.network.port = broker.port, taken.getsockname()[1]
                    s.maps["m1"] = m
                    ok, _why = await s.sup.apply_mapping(m)
                    assert not ok
                    await until(lambda: ids(broker) == {}, note="taken back at the stop")
                    assert bool(kept(broker, 1)) is unit_status, unit_status
    print("switched off with a start that fails; the units' states go too  OK")


# ---------------------------------------------------------------- settings
def test_settings() -> None:
    def refused(m: MappingConfig) -> str:
        try:
            m.validate_input()
        except ConfigError as e:
            return str(e)
        raise AssertionError("taken")
    gw().validate_input()
    gw(ha_prefix="").validate_input()
    gw(ha_prefix="/home/ha/").validate_input()
    assert "no line breaks" in refused(gw(base_topic="a\nb"))
    assert "prefix can't contain" in refused(gw(ha_prefix="ha/#"))
    assert "can't be the Home Assistant" in refused(gw(base_topic="homeassistant/"))
    gw(base_topic="homeassistant", ha_discovery=False).validate_input()
    assert "already" in refused(gw([{"name": "unit1/status"}]))
    base = {"name": "p"}
    for more, want in (({"unit_of_measurement": "x" * 33}, "at most 32"),
                       ({"unit_of_measurement": "a\nb"}, "at most 32"),
                       ({"device_class": "Temperature"}, "device classes"),
                       ({"device_class": 'x"}'}, "device classes"),
                       ({"state_class": "max"}, "state_class must be one of")):
        assert want in refused(gw([{**base, **more}])), more
    # text in place of the switch: off, as noted; keys unknown to a form are kept
    m = MappingConfig.from_dict({"mqtt": {"ha_discovery": "true"}})
    assert m.mqtt.ha_discovery is False
    stored = gw(ha_prefix="ha")
    typed = json.loads(forms._modbus_points_json(stored))
    assert typed[0]["device_class"] == "temperature" and "device_class" not in typed[1]
    older = [{k: v for k, v in p.items() if k not in (
        "unit_of_measurement", "device_class", "state_class")} for p in typed]

    def save(points: list, **fields) -> MappingConfig:
        form = {"name": "PLC 1", "kind": "net", "serial_port": "fake", "network_protocol": "modbus",
                "network_port": "1502", "mqtt_enabled": "on", "mqtt_host": "127.0.0.1",
                "mqtt_base_topic": "plant/a", "modbus_points": json.dumps(points),
                "modbus_point_options_shown": "1", "modbus_point_safety_shown": "1", **fields}
        new = MappingConfig.from_dict(forms._build_mapping_dict(form, strict=True))
        forms._preserve_unmanaged_fields(new, stored, form)
        return new
    kept = save(older)
    assert kept.mqtt.ha_discovery and kept.mqtt.ha_prefix == "ha"
    assert kept.modbus_poll.points[0].device_class == "temperature", "an older node's form"
    shown = save(older, modbus_point_ha_shown="1", mqtt_ha_shown="1", mqtt_ha_prefix=" ")
    assert not shown.mqtt.ha_discovery and shown.mqtt.ha_prefix == "homeassistant"
    assert shown.modbus_poll.points[0].device_class == ""
    on = save(typed, modbus_point_ha_shown="1", mqtt_ha_shown="1", mqtt_ha_discovery="on")
    assert on.mqtt.ha_discovery and on.modbus_poll.points[0].state_class == "measurement"
    assert "ha_discovery" in forms.blocks_not_read((3, 12, 1))
    assert "ha_discovery" not in forms.blocks_not_read((3, 13, 0))
    print("settings: an edit's checks, the form and an older node's form  OK")


def main() -> None:
    test_messages()
    test_kinds()
    test_off()
    test_control_characters()
    test_templates()
    test_settings()
    if need("paho.mqtt", what="Home Assistant discovery over a broker"):
        asyncio.run(test_published())
        asyncio.run(test_leftovers())
        asyncio.run(test_broker_away())
        asyncio.run(test_together())
        asyncio.run(test_unanswered())
        asyncio.run(test_units_and_failed_start())
    print("\nPASS: Home Assistant discovery")


if __name__ == "__main__":
    main()
