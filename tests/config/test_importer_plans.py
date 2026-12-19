"""Import plans (ser2netweb/importer.py): what a file brings, how a merge or replace
applies it, and what the preview shows - the parts the server-level import tests reach
rarely.

Checks:
  * the CAN buses of an export or a config.json: the note about a config.json, and the
    refusals (can_buses not a list, too many, an entry that is no object or does not
    validate: named with the bus's name); left out for a non-admin with the note in the
    page's language and in English for the log;
  * a classic ser2net file with nothing to import is refused with its warnings; one whose
    TLS files are on this host but don't load is imported with a warning in that
    mapping's preview row;
  * a classic file merged into a mapping (_overlay) takes its UDP targets, packing and
    trace file;
  * apply_import / apply_can_import: an unknown mode is refused, a replace gives a mapping
    or bus whose id is used twice a new one, a merge leaves an identical bus untouched;
  * the CAN preview marks a bus that is started, takes part in the bus, or offers a
    network service it didn't as opening it up;
  * the preview's kind of a serial bridge; how far a bind IP that is no address reaches,
    and allow-lists that are not addresses compared as they are.
Pure functions: no server, no network.

Run: python3 tests/config/test_importer_plans.py
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import i18n, importer
from ser2netweb.can.config import CAN_BUSES_MAX, CanBusConfig
from ser2netweb.config import ConfigError, MappingConfig


def mapping(name="m1", port=4001, **over):
    d = {"name": name, "enabled": True, "kind": "net",
         "serial": {"port": f"/dev/ttyS{port % 10}"},
         "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                     "port": port}}
    d.update(over)
    return d


def bus(name="b1", **over):
    d = {"name": name, "adapter": {"backend": "socketcan", "channel": "can0"}}
    for key, value in over.items():
        d[key] = value
    return d


def plan_of(doc):
    return importer.parse_mappings_file(json.dumps(doc).encode(), "config.json")


def refused(doc, *want):
    try:
        plan_of(doc)
    except ConfigError as e:
        for w in want:
            assert w in str(e), (want, str(e))
        return
    raise AssertionError(f"accepted {doc!r}")


def test_can_buses_in_a_file():
    plan = plan_of({"users": [], "mappings": [mapping()], "can_buses": [bus()]})
    assert [b.name for b in plan.can_buses] == ["b1"]
    assert plan.source == "ser2netweb config.json"
    assert "Only the mappings and the CAN buses are imported from a config.json; users, " \
           "passwords and settings stay as they are." in plan.warnings, plan.warnings
    plan = plan_of({"mappings": [mapping()]})
    assert plan.can_buses is None and plan.source == "ser2netweb export"
    refused({"mappings": [], "can_buses": {"b1": {}}}, "can_buses must be a JSON list, not ")
    refused({"mappings": [], "can_buses": [bus(f"b{i}") for i in range(CAN_BUSES_MAX + 1)]},
            f"The file has {CAN_BUSES_MAX + 1} CAN buses; at most {CAN_BUSES_MAX} can be set up.")
    refused({"mappings": [], "can_buses": [bus(), "b2"]}, "CAN bus #2 is not an object.")
    refused({"mappings": [], "can_buses": [bus("slow\n", bus={"bitrate": -5})]},
            "CAN bus #1 (slow\\n): ", "bit rate")
    refused({"mappings": [], "can_buses": [bus(adapter={"backend": "nope"})]},
            "CAN bus #1 (b1): ", "backend must be one of")
    print("CAN buses in a file: config.json note; not a list, too many, not an object, "
          "invalid (named, control characters shown escaped) refused  OK")


def test_can_buses_left_out():
    raw = json.dumps({"mappings": [mapping()], "can_buses": [bus()]}).encode()
    # a page in English: the log lines are the warnings themselves
    plan = importer.parse_for_preview(raw, "export.json")
    importer.without_can_buses(plan)
    note = "The file's CAN buses are left out: only an admin can import CAN buses."
    assert plan.can_buses is None and plan.warnings[-1] == note
    assert plan.log_warnings[-1] == note and plan.log_source == plan.source
    # in Turkish: the page's note is Turkish, the log's English
    token = i18n.set_language("tr")
    try:
        plan = importer.parse_for_preview(raw, "export.json")
        importer.without_can_buses(plan)
    finally:
        i18n.reset(token)
    assert plan.can_buses is None and plan.log_warnings[-1] == note, plan.log_warnings
    assert plan.warnings[-1] != note and plan.warnings[-1], plan.warnings
    assert plan.log_source == "ser2netweb export" and plan.source != plan.log_source
    # a file without CAN buses: nothing said
    plan = importer.parse_for_preview(json.dumps({"mappings": [mapping()]}).encode())
    importer.without_can_buses(plan)
    assert plan.can_buses is None and not any("CAN" in w for w in plan.warnings)
    print("CAN buses left out for a non-admin: the note on the page (Turkish too) and in "
          "English for the log; nothing said for a file without them  OK")


def test_classic_files():
    # nothing importable: refused with the file's warnings
    try:
        importer.parse_mappings_file(b"connection: &c\n  accepter: tcp,ipv4\n"
                                     b"  connector: serialdev,/dev/ttyS0\n", "ser2net.yaml")
    except ConfigError as e:
        assert str(e) == ("c: skipped: the accepter has no port The file has no ser2net "
                          "connections to import."), str(e)
    else:
        raise AssertionError("an import of nothing was accepted")
    # TLS files that are on this host but don't load: imported, with the reason in the
    # mapping's own row of the preview
    tmp = tempfile.mkdtemp(prefix="s2n_imp_")
    try:
        key, cert = os.path.join(tmp, "k.pem"), os.path.join(tmp, "c.pem")
        for path in (key, cert):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("not a PEM file\n")
        text = (f"connection: &plain\n  accepter: tcp,4001\n  connector: serialdev,/dev/ttyS0\n"
                f"connection: &tls\n  accepter: ssl(key={key},cert={cert}),tcp,4002\n"
                f"  connector: serialdev,/dev/ttyS1\n")
        plan = importer.parse_mappings_file(text.encode(), "ser2net.yaml")
        assert [m.name for m in plan.mappings] == ["plain", "tls"] and plan.classic
        assert plan.mappings[1].network.tls is True
        general, per = plan.split_warnings()
        assert any("Mapping #2 (tls):" in w and "It can't start until that is fixed." in w
                   for w in per[1]), per
        assert not any("It can't start" in w for w in general + per[0])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("classic files: nothing to import refused with the reasons; TLS files that don't "
          "load noted in that mapping's preview row  OK")


def test_classic_merge_overlay():
    current = [MappingConfig.from_dict(mapping("udpline", 4001, network={
        "mode": "udp", "protocol": "raw", "bind_ip": "127.0.0.1", "port": 4001}))]
    text = ("connection: &udpline\n  accepter: udp,127.0.0.1,4001\n"
            "  connector: serialdev,/dev/ttyS1\n  options:\n    connback: 127.0.0.9,7000\n"
            "    chardelay: true\n    sendon: '\\r'\n    trace-both: /var/log/t.log\n"
            "    trace-hexdump: true\n")
    plan = importer.parse_mappings_file(text.encode(), "ser2net.yaml")
    result, touched = importer.apply_import(current, plan.mappings, "merge", classic=True)
    assert len(result) == 1 and len(touched) == 1 and result[0].id == current[0].id
    m = result[0]
    assert m.network.udp_targets == ["127.0.0.9:7000"], m.network.udp_targets
    assert m.options.pack_gap_ms >= 1 and m.options.pack_delimiter == "\\r" and \
        m.options.pack_max_bytes == 64, m.options
    assert (m.options.trace_both, m.options.trace_hexdump) == ("t.log", True)
    rows = importer.plan_rows(current, plan.mappings, "merge", classic=True)
    assert rows[0]["action"] == "update" and rows[0]["target"] == "udpline"
    print("classic merge: UDP targets, packing (chardelay / sendon) and the trace file "
          "are taken over  OK")


def test_apply_modes():
    a = MappingConfig.from_dict(mapping("a", 4001))
    b = MappingConfig.from_dict(mapping("b", 4002))
    b.id = a.id
    for call in (lambda: importer.apply_import([], [a], "append"),
                 lambda: importer.apply_can_import([], [], "append")):
        try:
            call()
        except ConfigError as e:
            assert "Import mode must be one of merge, replace." in str(e), str(e)
        else:
            raise AssertionError("an unknown mode was taken")
    result, touched = importer.apply_import([], [a, b], "replace")
    assert [m.name for m in result] == ["a", "b"] and result[0].id == a.id
    assert result[1].id != a.id and len({m.id for m in result}) == 2, "a new id for the twin"
    assert a.id == b.id, "the inputs stay as they were"

    b1, b2 = CanBusConfig.from_dict(bus("b1")), CanBusConfig.from_dict(bus("b2"))
    b2.id = b1.id
    out, changed = importer.apply_can_import([], [b1, b2], "replace")
    assert [x.name for x in out] == ["b1", "b2"] and out[1].id != out[0].id
    assert len(changed) == 2 and b2.id == b1.id
    current = [CanBusConfig.from_dict(bus("b1"))]
    same = CanBusConfig.from_dict(bus("b1"))
    out, changed = importer.apply_can_import(current, [same], "merge")
    assert changed == [] and [x.id for x in out] == [current[0].id], "identical: untouched"
    out, changed = importer.apply_can_import(current, None, "merge")
    assert changed == [] and [x.name for x in out] == ["b1"]
    print("apply: unknown modes refused; a replace gives an id used twice a new one; an "
          "identical bus is left alone  OK")


def test_can_preview_marks_opening_up():
    old = CanBusConfig.from_dict(bus("b1", enabled=False))
    assert old.bus.listen_only is True and old.tx.enabled is not True
    new = CanBusConfig.from_dict(bus("b1", enabled=True, bus={"listen_only": False},
                                     tx={"enabled": True},
                                     services={"socketcand": {"enabled": True}}))
    rows = importer.can_rows([old], [new], "merge")
    assert len(rows) == 1 and rows[0]["action"] == "update" and rows[0]["can"] is True
    changes = {c["what"]: c for c in rows[0]["changes"]}
    for what in ("State", "Mode", "Transmission", "Network services"):
        assert changes[what]["security"] is True, (what, changes)
    assert changes["Network services"]["after"] == "socketcand", changes
    # the other way round closes it: nothing marked
    rows = importer.can_rows([new], [old], "merge")
    assert rows[0]["changes"] and not any(c["security"] for c in rows[0]["changes"])
    rows = importer.can_rows([old], [CanBusConfig.from_dict(bus("b9"))], "replace")
    assert [r["action"] for r in rows] == ["add", "remove"], rows
    print("CAN preview: started, taking part, transmitting, a network service marked as "
          "opening the bus up; closing it marks nothing  OK")


def test_preview_details():
    bridge = MappingConfig.from_dict({"name": "br", "kind": "serialbridge",
                                      "serial": {"port": "/dev/ttyUSB0"},
                                      "serial_b": {"port": "/dev/ttyUSB1"}})
    rows = importer.plan_rows([], [bridge], "merge")
    assert rows[0]["kind"] == "/dev/ttyUSB0 ↔ /dev/ttyUSB1" and rows[0]["action"] == "add"
    assert rows[0]["after"]["clients"] is None, "a bridge does not listen"
    # how far a listener reaches: a bind IP that is no address counts as one address
    assert importer._bind_reach("host.example") == 1
    assert (importer._bind_reach("127.0.0.1"), importer._bind_reach("0.0.0.0"),
            importer._bind_reach("10.1.2.3")) == (0, 2, 1)
    # allow-lists with entries that are no addresses: the same entries, else not within
    assert importer._within(["lab-a", "lab-b"], ["lab-b", "lab-a"]) is True
    assert importer._within(["lab-a"], ["lab-b"]) is False
    assert importer._within(["10.0.0.5"], ["10.0.0.0/8"]) is True
    assert importer._within([], ["10.0.0.0/8"]) is False and importer._within(["x"], []) is True
    print("preview: a serial bridge's kind; bind IPs and allow-lists that are no addresses  OK")


def main():
    test_can_buses_in_a_file()
    test_can_buses_left_out()
    test_classic_files()
    test_classic_merge_overlay()
    test_apply_modes()
    test_can_preview_marks_opening_up()
    test_preview_details()
    print("\nPASS: import plans")


if __name__ == "__main__":
    main()
