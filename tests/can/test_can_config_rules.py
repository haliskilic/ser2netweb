"""The rules of a CAN bus's settings sections that an edit checks (ser2netweb/can/config.py
CanBusConfig.validate_input and its helpers), beyond the adapter, bus and tx sections of
test_can_config.py:

  * the record section (trace format, gzip with BLF, rotation and retention limits), the
    signals section (databases, simulated nodes, start values, counter and checksum
    rules, history, sampling), the alerts section (how many, the rate, a rule's name and
    times, a missing identifier's periods) and the MQTT section (host, port, QoS,
    version, payload format, base topic, Sparkplug B ids, frames, values, the time
    limits): each refusal says what is wrong, at both ends of each range, and the value
    at the limit is taken;
  * an id that is not one (set after reading) is refused by validate() itself;
  * warnings that are not refusals: a trace whose retention holds fewer than two files, a
    BLF trace without python-can (the trace then is candump), lending on a loopback
    address (and none for a name that is no IP address, or off Linux the usbipd-win
    hint instead);
  * reading: a list section that is no list, or an entry that is no object, is left out
    with a note naming its place; segments_bitrate without a time quantum or a phase
    segment is 0.

Pure Python. Run: python3 tests/can/test_can_config_rules.py
"""
from __future__ import annotations

import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import config as can_config
from ser2netweb.can.config import (ALERT_RULES_MAX, DATABASES_MAX, E2E_MAX, START_VALUES_MAX,
                                   CanBusConfig, segments_bitrate)
from ser2netweb.config import ConfigError


def bus(**over) -> dict:
    """A usable bus on the simulated adapter, with `over` merged in section by section."""
    d = {"id": "lab", "name": "lab-can", "adapter": {"backend": "sim", "channel": "sim0"}}
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(d.get(key), dict):
            d[key] = {**d[key], **value}
        else:
            d[key] = value
    return d


def refusal(d: dict) -> str:
    """The message validate_input() refuses `d` with ("" when it takes it)."""
    b = CanBusConfig.from_dict(d)
    try:
        b.validate_input()
    except ConfigError as e:
        return str(e)
    return ""


def check(cases: list[tuple[dict, str]]) -> None:
    for over, text in cases:
        got = refusal(bus(**over))
        assert got and text in got, (over, text, got)


def mqtt(**kw) -> dict:
    return {"mqtt": {"enabled": True, "host": "broker.lab", "base_topic": "lab/can0", **kw}}


def alert(**kw) -> dict:
    return {"alerts": {"enabled": True, "rules": [{"kind": "bus_off", **kw}]}}


def test_record_section():
    check([
        ({"record": {"format": "mdf4"}}, "The trace format must be one of candump"),
        ({"record": {"format": "blf", "gzip": True}}, "A BLF trace is compressed already"),
        ({"record": {"rotate_mb": 0.001}}, "record.rotate_mb must be between 0.01 and"),
        ({"record": {"rotate_minutes": -1}}, "record.rotate_minutes must be between 0 and"),
        ({"record": {"keep_days": -0.5}}, "record.keep_days must be between 0 and"),
        ({"record": {"keep_mb": 10 ** 12}}, "record.keep_mb must be between 0 and"),
        ({"record": {"ring_frames": 10 ** 9}}, "record.ring_frames must be between"),
    ])
    # the limits themselves are taken, and gzip goes with every text format
    for over in ({"record": {"rotate_mb": 0.01, "rotate_minutes": 0, "keep_days": 0,
                             "keep_mb": 0}},
                 {"record": {"format": "asc", "gzip": True}},
                 {"record": {"format": "blf", "gzip": False}}):
        assert refusal(bus(**over)) == "", over
    print("record: a trace format it has no writer for, gzip on BLF and each rotation and "
          "retention value out of range are refused; the limits are taken  OK")


def test_signals_section():
    many = [f"db{i}.dbc" for i in range(DATABASES_MAX + 1)]
    check([
        ({"signals": {"databases": many}}, f"At most {DATABASES_MAX} databases"),
        ({"signals": {"databases": ["../etc/passwd.dbc"]}}, "Not a database file name"),
        ({"signals": {"databases": ["con.dbc"]}}, "Not a database file name"),
        ({"signals": {"databases": ["a.dbc", "a.dbc"]}}, "A database is attached twice"),
        ({"signals": {"simulate": ["SIM", "  "]}}, "Name the nodes the rest-bus"),
        ({"signals": {"start_values": {f"M.S{i}": 1 for i in range(START_VALUES_MAX + 1)}}},
         f"At most {START_VALUES_MAX} start values"),
        ({"signals": {"start_values": {"Speed": 1}}}, "A start value is named Message.Signal"),
        ({"signals": {"start_values": {".Speed": 1}}}, "A start value is named Message.Signal"),
        ({"signals": {"start_values": {"Fast.Speed": float("nan")}}},
         "must be a number or a value's name"),
        ({"signals": {"start_values": {"Fast.Speed": [1]}}},
         "must be a number or a value's name"),
        ({"signals": {"e2e": [{"message": f"M{i}", "counter": "C"}
                              for i in range(E2E_MAX + 1)]}},
         f"At most {E2E_MAX} counter and checksum rules"),
        ({"signals": {"e2e": [{"message": " ", "counter": "C"}]}},
         "names its message and its counter or checksum"),
        ({"signals": {"e2e": [{"message": "Fast"}]}},
         "names its message and its counter or checksum"),
        ({"signals": {"e2e": [{"message": "Fast", "counter": "C"},
                              {"message": "Fast", "checksum": "X"}]}},
         'Message "Fast" has two counter and checksum rules'),
        ({"signals": {"e2e": [{"message": "Fast", "checksum": "X", "method": "md5"}]}},
         "The checksum method must be one of xor"),
        ({"signals": {"e2e": [{"message": "Fast", "counter": "C", "counter_step": 0}]}},
         "A counter steps by 1 to 255"),
        ({"signals": {"e2e": [{"message": "Fast", "counter": "C", "counter_step": 256}]}},
         "A counter steps by 1 to 255"),
        ({"signals": {"e2e": [{"message": "Fast", "counter": "C", "counter_max": -1}]}},
         "A counter steps by 1 to 255"),
        ({"signals": {"e2e": [{"message": "Fast", "checksum": "X", "data_id": 0x10000}]}},
         "A data id is 0 to 65535"),
        ({"signals": {"e2e": [{"message": "Fast", "checksum": "X", "data_id": -2}]}},
         "A data id is 0 to 65535"),
        ({"signals": {"history": 9}}, "signals.history must be between 10 and"),
        ({"signals": {"sample_ms": 60_001}}, "signals.sample_ms must be between 0 and 60000"),
        ({"signals": {"sample_ms": -1}}, "signals.sample_ms must be between 0 and 60000"),
    ])
    fine = {"signals": {"databases": [f"db{i}.dbc" for i in range(DATABASES_MAX)],
                        "simulate": ["SIM"], "start_values": {"Fast.Speed": 12.5,
                                                              "Fast.Mode": "Sport"},
                        "e2e": [{"message": "Fast", "counter": "Counter", "checksum": "Crc",
                                 "counter_step": 255, "data_id": 0xFFFF},
                                {"message": "Medium", "checksum": "Sum", "method": "sum",
                                 "data_id": -1}],
                        "history": 10, "sample_ms": 60_000}}
    assert refusal(bus(**fine)) == ""
    print("signals: too many databases, a bad file name, one attached twice, unnamed "
          "nodes, start values and counter/checksum rules out of shape, history and "
          "sampling out of range are refused; a full section at its limits is taken  OK")


def test_alerts_section():
    check([
        ({"alerts": {"rules": [{"kind": "bus_off"}] * (ALERT_RULES_MAX + 1)}},
         f"At most {ALERT_RULES_MAX} alerts per CAN bus"),
        ({"alerts": {"max_per_minute": 0}}, "alerts.max_per_minute must be between 1 and 600"),
        ({"alerts": {"max_per_minute": 601}}, "alerts.max_per_minute must be between 1 and 600"),
        (alert(kind="smoke"), "An alert's kind must be one of bus_off"),
        (alert(delay_s=-1), "An alert's times, rates and hysteresis are numbers of 0 or more"),
        (alert(value=float("inf")), "alerts.rules[0].value: Infinity is not a finite number"),
        (alert(name="n" * 65), "An alert's name is at most 64 characters"),
        (alert(kind="silent", seconds=0.4), "between 0.5 s and one day"),
        (alert(kind="error_rate", seconds=86401), "between 0.5 s and one day"),
        (alert(kind="error_rate", rate=0), "An error rate alert needs a rate above 0"),
        (alert(kind="id_missing", can_id="zz"), 'Not a CAN identifier: "zz"'),
        (alert(kind="id_missing", can_id="123", periods=0.5),
         "A missing identifier is missing for 1 period or more"),
        (alert(kind="signal", message="Fast"), "A signal alert names its message and"),
        (alert(kind="signal", message="Fast", signal="Speed", op="between"),
         "A signal alert's test must be one of above"),
        (alert(kind="signal", message="Fast", signal="Speed", op="inside", low=5, high=1),
         "A range's low end can't be above its high end"),
    ])
    for rule in ({"kind": "silent", "seconds": 0.5}, {"kind": "error_rate", "seconds": 86400,
                                                       "rate": 0.1},
                 {"kind": "id_missing", "can_id": "18DAF110x", "periods": 1},
                 {"kind": "signal", "message": "Fast", "signal": "Speed", "op": "outside",
                  "low": 1, "high": 1, "name": "n" * 64}):
        assert refusal(bus(alerts={"rules": [rule], "max_per_minute": 600})) == "", rule
    print("alerts: too many rules, the notification rate, an unknown kind, negative or "
          "endless times, a long name, a time outside 0.5 s..1 day, a zero error rate, a bad "
          "or never-missing identifier, a signal rule without its signal, test or a sane "
          "range are refused; the limits are taken  OK")


def test_mqtt_section():
    check([
        (mqtt(host=" "), "MQTT is enabled but no broker host is set"),
        (mqtt(port=0), "MQTT port must be between 1 and 65535"),
        (mqtt(port=65536), "MQTT port must be between 1 and 65535"),
        (mqtt(qos=3), "MQTT QoS must be 0, 1 or 2"),
        (mqtt(protocol="3.1"), "The MQTT version must be 3.1.1 or 5"),
        (mqtt(payload_format="protobuf"), "MQTT payload format must be one of plain"),
        (mqtt(base_topic=""), "MQTT is enabled but no base topic is set"),
        (mqtt(base_topic="lab/+/can"), "can't have '+', '#' or a NUL"),
        (mqtt(base_topic="lab/#"), "can't have '+', '#' or a NUL"),
        (mqtt(payload_format="sparkplug_b", sparkplug_group_id="a/b"),
         "Sparkplug ids must not contain"),
        (mqtt(payload_format="sparkplug_b", sparkplug_node_id="n#"),
         "Sparkplug ids must not contain"),
        (mqtt(payload_format="sparkplug_b", sparkplug_primary_host_id="h+"),
         "Sparkplug ids must not contain"),
        (mqtt(payload_format="sparkplug_b", sparkplug_group_id=" "),
         "Sparkplug B needs a group ID"),
        (mqtt(frames="all"), "mqtt.frames must be one of off, json, batch"),
        (mqtt(value_format="xml"), "mqtt.value_format must be one of text, json"),
        (mqtt(frame_ids="100-zz"), "Not an identifier or a range of them"),
        (mqtt(batch_ms=9), "mqtt.batch_ms must be between 10 and 60000"),
        (mqtt(signals_ms=3_600_001), "mqtt.signals_ms must be between 0 and 3600000"),
        (mqtt(status_s=0), "mqtt.status_s must be between 1 and 86400"),
        (mqtt(session_expiry_s=-1), "mqtt.session_expiry_s must be between 0 and"),
        (mqtt(message_expiry_s=2 ** 32), "mqtt.message_expiry_s must be between 0 and"),
    ])
    # off: nothing of it is checked; Sparkplug B needs no base topic
    assert refusal(bus(mqtt={"enabled": False, "port": 0, "qos": 9})) == ""
    assert refusal(bus(**mqtt(payload_format="sparkplug_b", base_topic=""))) == ""
    assert refusal(bus(**mqtt(protocol="5", qos=2, frames="batch", frame_ids="100-1FF",
                              batch_ms=60_000, signals_ms=0, status_s=86_400,
                              session_expiry_s=2 ** 32 - 1, value_format="json"))) == ""
    print("mqtt: each setting out of range or of the wrong kind is refused (only while it "
          "is on); Sparkplug B goes without a base topic; the limits are taken  OK")


def test_invalid_id():
    b = CanBusConfig.from_dict(bus())
    b.id = "not an id!"
    for check_it in (b.validate, b.validate_input):
        try:
            check_it()
        except ConfigError as e:
            assert 'Invalid CAN bus id: "not an id!"' in str(e), str(e)
        else:
            raise AssertionError("an invalid id was taken")
    print("an id that is no id is refused by validate() and validate_input()  OK")


def test_warnings():
    def warnings(**over) -> list[str]:
        return CanBusConfig.from_dict(bus(**over)).input_warnings()

    trace = {"trace": True, "rotate_mb": 64, "keep_mb": 100}
    assert any("holds fewer than two trace files" in w for w in warnings(record=trace))
    assert not any("fewer than two" in w for w in warnings(record=dict(trace, keep_mb=128)))
    assert not any("fewer than two" in w for w in warnings(record=dict(trace, keep_mb=0)))
    # a BLF trace: python-can writes it; without it the trace is written as candump
    blf = {"trace": True, "format": "blf"}
    real = importlib.util.find_spec
    try:
        importlib.util.find_spec = lambda name, *a: None if name == "can" else real(name, *a)
        got = warnings(record=blf)
    finally:
        importlib.util.find_spec = real
    assert any("A BLF trace needs python-can" in w for w in got), got
    if real("can") is not None:
        assert not any("python-can" in w for w in warnings(record=blf))
    # lending: on a loopback address only an SSH tunnel reaches it; a host name is no IP
    lend = {"enabled": True, "bind_ip": "127.0.0.1"}
    platform = sys.platform
    try:
        can_config.sys.platform = "linux"
        assert any("loopback address" in w for w in warnings(lend=lend))
        assert not any("loopback" in w for w in warnings(lend=dict(lend, bind_ip="0.0.0.0")))
        assert not any("loopback" in w for w in warnings(lend=dict(lend, bind_ip="lab-pc")))
        can_config.sys.platform = "win32"
        got = warnings(lend=lend)
        assert any("usbipd-win" in w for w in got) and not any("loopback" in w for w in got)
    finally:
        can_config.sys.platform = platform
    print("warnings: retention below two trace files, a BLF trace without python-can, "
          "lending on loopback (not for 0.0.0.0 or a host name), off Linux usbipd-win  OK")


def test_reading_lists():
    notes: list = []
    b = CanBusConfig.from_dict(bus(signals={"e2e": {"message": "Fast"}},
                                   alerts={"rules": ["bus_off", {"kind": "silent"}]}), notes)
    assert b.signals.e2e == [] and [r.kind for r in b.alerts.rules] == ["silent"]
    got = {(n.path, n.kind) for n in notes}
    assert ("signals.e2e", "invalid") in got and ("alerts.rules[0]", "invalid") in got, got
    # (and a bus read with them is refused by an edit, with the place named)
    assert "signals.e2e" in refusal(bus(signals={"e2e": {"message": "Fast"}}))
    assert segments_bitrate(0, 1, 6, 1) == 0 and segments_bitrate(125, 1, 6, 0) == 0
    assert segments_bitrate(125, 1, 5, 1) == 1_000_000 and segments_bitrate(125, 1, 6, 1) == 888_889
    print("a list section that is no list and an entry that is no object are left out with "
          "a note; segments_bitrate without tq or phase_seg2 is 0  OK")


def main():
    test_record_section()
    test_signals_section()
    test_alerts_section()
    test_mqtt_section()
    test_invalid_id()
    test_warnings()
    test_reading_lists()
    print("\nPASS: the rules of a CAN bus's settings sections")


if __name__ == "__main__":
    main()
