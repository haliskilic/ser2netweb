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
    and allow-lists that are not addresses compared as they are;
  * a merge matches ids before names and updates each mapping once; it keeps the settings
    the file doesn't have (content rules and a CAN bus's too; one that no longer fits takes
    its default) and the secrets it has only the mask of; the preview lists every change;
  * a classic file merged again disables only what it turns off itself, ends a USB identity
    with the device, and never makes a connect-out or a serial bridge listen again;
  * values that can't be stored or are too large are refused with a printable reason.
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


def merged(current, doc, name="export.json"):
    """(the plan, the preview rows, the mappings after merging it), checked to agree."""
    raw = doc.encode() if isinstance(doc, str) else json.dumps(doc).encode()
    plan = importer.parse_mappings_file(raw, name)
    rows = importer.plan_rows(current, plan.mappings, "merge", classic=plan.classic,
                              absent=plan.absent)
    result, touched = importer.apply_import(current, plan.mappings, "merge",
                                            classic=plan.classic, absent=plan.absent)
    changed = sum(r["action"] in ("add", "update") for r in rows)
    assert len(touched) == changed, (len(touched), [(r["name"], r["action"]) for r in rows])
    assert len(result) == len(current) + sum(r["action"] == "add" for r in rows), "preview"
    return plan, rows, result


def merged_buses(current, *buses):
    plan = importer.parse_mappings_file(json.dumps(
        {"mappings": [], "can_buses": list(buses)}).encode())
    rows = importer.can_rows(current, plan.can_buses, "merge")
    result, touched = importer.apply_can_import(current, plan.can_buses, "merge")
    assert len(touched) == sum(r["action"] in ("add", "update") for r in rows), rows
    assert len(result) == len(current) + sum(r["action"] == "add" for r in rows), "preview"
    return plan, rows, result


def test_merge_targets():
    # two of one name in the file: both are there afterwards, into an empty node or not
    two = {"mappings": [mapping("console", 4001, id="aa1"), mapping("console", 4002, id="aa2")]}
    _p, _r, result = merged([], two)
    assert [m.network.port for m in result] == [4001, 4002], [m.network.port for m in result]
    here = MappingConfig.from_dict(mapping("console", 4009, id="bb1"))
    _p, rows, result = merged([here], two)
    assert [r["action"] for r in rows] == ["update", "add"], rows
    assert [(m.id, m.network.port) for m in result] == [("bb1", 4001), ("aa2", 4002)], result
    # one renamed, a new one with its former name: by id first, whatever the file's order
    here = MappingConfig.from_dict(mapping("press", 4002, id="aa2"))
    new, old = mapping("press", 4003, id="aa9"), mapping("press-old", 4002, id="aa2")
    for order in ([new, old], [old, new]):
        _p, rows, result = merged([here], {"mappings": order})
        assert {m.id: m.name for m in result} == {"aa2": "press-old", "aa9": "press"}, result
        assert {r["name"]: r["action"] for r in rows} == {"press": "add",
                                                          "press-old": "update"}, rows
    # one id twice in the file: two mappings, as the preview says
    _p, _r, result = merged([], {"mappings": [mapping("a", 4001, id="aa1"),
                                              mapping("b", 4002, id="aa1")]})
    assert [m.name for m in result] == ["a", "b"] and result[0].id != result[1].id, result
    # CAN buses alike
    _p, _r, buses = merged_buses([], bus("b", id="c1"), bus("b", id="c2"))
    assert [b.id for b in buses] == ["c1", "c2"], buses
    b2 = CanBusConfig.from_dict(bus("press", id="c2"))
    _p, _r, buses = merged_buses([b2], bus("press", id="c9"), bus("press-old", id="c2"))
    assert {b.id: b.name for b in buses} == {"c2": "press-old", "c9": "press"}, buses
    print("merge: ids first, then names, each mapping and CAN bus updated once at most: none "
          "of the file's is lost and the preview counts them right  OK")


HELD = """connection: &tls
  accepter: telnet,ssl(key=/nonexistent/k.pem,cert=/nonexistent/c.pem),tcp,4001
  connector: serialdev,/dev/ttyS1,9600n81
connection: &first
  accepter: tcp,4002
  connector: serialdev,/dev/ttyS2,9600n81
connection: &second
  accepter: tcp,4003
  connector: serialdev,/dev/ttyS2,9600n81
connection: &off
  accepter: tcp,4004
  connector: serialdev,/dev/ttyS4,9600n81
  enable: off
"""


def test_classic_held_connections():
    _p, _r, here = merged([], HELD, "ser2net.yaml")
    assert [m.enabled for m in here] == [False, True, False, False], here
    here[0].enabled = here[2].enabled = here[3].enabled = True   # fixed, chosen, switched on
    here[1].enabled = False
    _p, rows, result = merged(here, HELD, "ser2net.yaml")
    assert [m.enabled for m in result] == [True, False, True, False], result
    assert [r["action"] for r in rows] == ["same", "same", "same", "update"], rows
    # ... and the rows of those that stay enabled say so, next to why the file's are not
    stays = "this mapping is enabled here and stays enabled: the file does not turn it off"
    assert [stays in [n["text"] for n in r["notes"]] for r in rows] == [
        True, False, True, False], rows
    # ... the one the file has first on the device was deleted here: it comes back disabled
    _p, rows, result = merged([here[0], here[2]], HELD, "ser2net.yaml")
    by = {m.name: m.enabled for m in result}
    assert by == {"tls": True, "second": True, "first": False, "off": False}, by
    note = next(r for r in rows if r["name"] == "first")["notes"]
    assert [n["text"] for n in note] == ["disabled: /dev/ttyS2 is used by 'second' here"], note
    # a mapping that shares the device with another enabled one from now on is disabled
    a = MappingConfig.from_dict(mapping("first", 4002, serial={"port": "/dev/ttyS2"}))
    b = MappingConfig.from_dict(mapping("second", 4003, serial={"port": "/dev/ttyS3"}))
    _p, rows, result = merged([a, b], HELD, "ser2net.yaml")
    assert {m.name: m.enabled for m in result if m.name in ("first", "second")} == {
        "first": True, "second": False}, result
    assert not any(stays in [n["text"] for n in r["notes"]] for r in rows), rows
    print("classic merge: only what the file turns off is disabled; one held for its TLS "
          "files or a shared device stays as it was set here  OK")


MASK = "********"


def test_masked_key_password():
    try:
        from tests._pki import TestCA
        folder = tempfile.mkdtemp(prefix="s2n_plans_")
        ca = TestCA(folder)
    except ImportError:
        print("SKIP (part): the certificates need cryptography")
        return
    try:
        cert, key = ca.issue(folder, "gw", ["gateway"], password=b"pw")
        m = MappingConfig.from_dict(mapping("m1", 4001, id="aa1", network={
            "mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1", "port": 4001,
            "tls": True, "tls_cert": cert, "tls_key": key, "tls_key_password": "pw"},
            mqtt={"enabled": True, "host": "broker", "tls": True, "client_cert": cert,
                  "client_key": key, "client_key_password": "pw"}))
        seen = m.to_dict()

        def said():
            plan, rows, _result = merged([m], {"mappings": [seen]})
            return rows[0]["action"], [w for w in plan.warnings if "key" in w or "TLS" in w]
        assert said() == ("same", []), said()
        seen["network"]["tls_key_password"] = seen["mqtt"]["client_key_password"] = MASK
        action, warnings = said()   # (the mask is no wrong password)
        assert action == "same" and len(warnings) == 1 and MASK in warnings[0], warnings
        # a wrong password, and a file that is not here, are still named
        seen["network"]["tls_key_password"] = seen["mqtt"]["client_key_password"] = "no"
        assert len([w for w in said()[1] if "can't be used with its key" in w]) == 2, said()
        seen["mqtt"]["client_key_password"] = MASK
        seen["network"].update(tls=False, tls_cert="", tls_key="", tls_key_password="")
        os.unlink(cert)
        assert len([w for w in said()[1] if "can't be read" in w]) == 1, said()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("a masked key password: no warning about the certificate's key, one about a file "
          "that is not here  OK")


def test_masked_secrets():
    m = MappingConfig.from_dict(mapping("m1", 4001, id="aa1", mqtt={
        "enabled": True, "host": "broker", "password": "pw", "client_key_password": "ck"}))
    m.network.tls_key_password = "tk"
    seen = m.to_dict()
    for section, key in (("mqtt", "password"), ("mqtt", "client_key_password"),
                         ("network", "tls_key_password")):
        seen[section][key] = MASK
    plan, rows, result = merged([m], {"mappings": [seen]})
    assert rows[0]["action"] == "same" and result[0].to_dict() == m.to_dict(), rows
    assert any("mqtt.password, mqtt.client_key_password, network.tls_key_password" in w
               for w in plan.warnings), plan.warnings
    replaced, _t = importer.apply_import([m], plan.mappings, "replace")
    assert (replaced[0].mqtt.password, replaced[0].network.tls_key_password) == ("pw", "tk")
    _p, _r, result = merged([], {"mappings": [seen]})   # nothing stored: none
    assert (result[0].mqtt.password, result[0].mqtt.client_key_password,
            result[0].network.tls_key_password) == ("", "", ""), result[0].mqtt.password
    b = CanBusConfig.from_dict(bus("b1", id="c1", mqtt={"host": "broker", "password": "pw"}))
    seen = b.to_dict()
    seen["mqtt"]["password"] = MASK
    plan, rows, buses = merged_buses([b], seen)
    assert rows[0]["action"] == "same" and buses[0].mqtt.password == "pw", buses[0].mqtt
    assert any("mqtt.password" in w and "CAN bus #1 (b1)" in w for w in plan.warnings)
    _p, _r, buses = merged_buses([], seen)
    assert buses[0].mqtt.password == "", buses[0].mqtt.password
    print("the mask of a secret in a file: the stored one stays, none for a new mapping or "
          "CAN bus, with a warning  OK")


def test_content_rules_kept():
    m = MappingConfig.from_dict(mapping("m1", 4001, id="aa1", options={
        "content_rules": [{"name": "fault", "match": "text", "pattern": "FAULT"}]}))
    without = m.to_dict()
    del without["options"]["content_rules"]
    plan, rows, result = merged([m], {"mappings": [without]})
    assert len(result[0].options.content_rules) == 1, "content rules lost"
    assert rows[0]["action"] == "same" and [n["text"] for n in rows[0]["notes"]] == [
        "the file has no content alerts: the mapping keeps its own (1)"], rows
    assert not any("content" in w for w in plan.warnings), plan.warnings
    # an empty list says there are none
    without["options"]["content_rules"] = []
    _p, rows, result = merged([m], {"mappings": [without]})
    assert not result[0].options.content_rules and rows[0]["action"] == "update"
    assert any(c["what"].startswith("options.content_rules") for c in rows[0]["changes"]), rows
    print("content rules: kept when the file has none, removed by an empty list (listed)  OK")


def test_line_actions_kept():
    m = MappingConfig.from_dict(mapping("m1", 4001, id="aa1", options={
        "line_actions": [{"name": "Reset", "steps": "dtr off, 100 ms, dtr on"}]}))
    without = m.to_dict()
    del without["options"]["line_actions"]
    plan, rows, result = merged([m], {"mappings": [without]})
    assert len(result[0].options.line_actions) == 1, "line actions lost"
    assert rows[0]["action"] == "same" and [n["text"] for n in rows[0]["notes"]] == [
        "the file has no DTR / RTS actions: the mapping keeps its own (1)"], rows
    assert not any("line_actions" in w for w in plan.warnings), plan.warnings
    without["options"]["line_actions"] = []
    _p, rows, result = merged([m], {"mappings": [without]})
    assert not result[0].options.line_actions and rows[0]["action"] == "update", rows
    print("line actions: kept when the file has none, removed by an empty list  OK")


def test_can_bus_settings_kept():
    now = CanBusConfig.from_dict(bus("line", id="c1", bus={"listen_only": False},
                                     tx={"enabled": True, "burst_ms": 0},
                                     mqtt={"enabled": True, "host": "broker", "password": "pw",
                                           "base_topic": "can/line"},
                                     signals={"databases": ["line.dbc"]}, record={"trace": True}))
    older = now.to_dict()
    del older["tx"]["burst_ms"]
    plan, rows, buses = merged_buses([now], older)
    assert buses[0].tx.burst_ms == 0 and rows[0]["action"] == "same", (buses[0].tx, rows)
    assert any("the file has no tx.burst_ms (" in w for w in plan.warnings), plan.warnings
    part = bus("line", id="c1", bus={"listen_only": False, "bitrate": 250000},
               tx={"enabled": True})
    _p, rows, buses = merged_buses([now], part)
    want = now.to_dict()
    want["bus"]["bitrate"] = 250000
    assert buses[0].to_dict() == want, "a setting the file doesn't have was changed"
    assert [c["what"] for c in rows[0]["changes"]] == ["Bit rate"], rows
    # what a file does change is listed, a secret masked
    full = now.to_dict()
    full["mqtt"].update(enabled=False, password="other")
    full["record"]["trace"] = False
    full["lend"]["enabled"] = True
    _p, rows, _b = merged_buses([now], full)
    changes = {c["what"]: (c["before"], c["after"], c["security"]) for c in rows[0]["changes"]}
    assert changes == {"lend.enabled": ("off", "on", True), "record.trace": ("on", "off", False),
                       "mqtt.enabled": ("on", "off", False),
                       "mqtt.password": (MASK, MASK, False)}, changes
    print("a CAN bus merge keeps the settings the file doesn't have (named in a warning) and "
          "lists all it changes  OK")


PLC = "connection: &plc\n  accepter: tcp,14001\n  connector: serialdev,{0},9600n81\n{1}"


def test_classic_merge_identity_and_signature():
    _p, _r, (here,) = merged([], PLC.format("/dev/ttyUSB0", ""), "ser2net.yaml")
    here.serial.match = {"vid": "0403", "pid": "6001", "serial": "A1"}
    _p, rows, (m,) = merged([here], PLC.format("/dev/ttyUSB0", ""), "ser2net.yaml")
    assert m.serial.match == here.serial.match and rows[0]["action"] == "same", rows
    _p, rows, (m,) = merged([here], PLC.format("/dev/ttyUSB1", ""), "ser2net.yaml")
    assert (m.serial.port, m.serial.match) == ("/dev/ttyUSB1", {}), m.serial
    assert "no longer bound to the USB device" in rows[0]["notes"][0]["text"], rows
    text = PLC.format("/dev/ttyUSB0", "  options:\n    signature: {0}\n")
    _p, _r, (here,) = merged([], text.format("Rack 1").replace("tcp,", "telnet(rfc2217),tcp,"),
                             "ser2net.yaml")
    assert here.options.rfc2217_signature == "Rack 1", here.options
    _p, rows, (m,) = merged([here], text.format("Rack 2").replace("tcp,", "telnet(rfc2217),tcp,"),
                            "ser2net.yaml")
    assert m.options.rfc2217_signature == "Rack 2" and rows[0]["action"] == "update", rows
    print("classic merge: another device ends the USB identity, a changed RFC 2217 signature "
          "is taken  OK")


def test_classic_merge_direction():
    text = PLC.format("/dev/ttyUSB0", "")
    _p, _r, (first,) = merged([], text, "ser2net.yaml")
    out, bridge = first.to_dict(), first.to_dict()
    out["network"].update(mode="client", remote_host="192.0.2.7", remote_port=9)
    bridge.update(kind="serialbridge", serial_b={"port": "/dev/ttyUSB9"})
    for d, note in ((out, "connects out"), (bridge, "serial-to-serial bridge")):
        here = MappingConfig.from_dict(d)
        _p, rows, (m,) = merged([here], text, "ser2net.yaml")
        assert (m.kind, m.network.mode) == (here.kind, here.network.mode), "listens again"
        assert m.to_dict() == here.to_dict() and rows[0]["action"] == "same", rows
        assert any(note in n["text"] for n in rows[0]["notes"]), rows
        assert any(c["kept"] and c["security"] and c["what"] == "Protocol"
                   for c in rows[0]["changes"]), rows
        # an export may make it a listener again: marked
        _p, rows, (m,) = merged([here], {"mappings": [first.to_dict()]})
        assert m.kind == "net" and m.network.mode == "server"
        marked = {c["what"] for c in rows[0]["changes"] if c["security"]}
        assert "Protocol" in marked, rows
    print("classic merge: a mapping made a connect-out or a serial bridge here stays one; an "
          "export that makes it listen is marked  OK")


def test_preview_lists_every_change():
    old = MappingConfig.from_dict(mapping("m1", 4001, id="aa1"))
    n = old.network
    n.tls, n.tls_cert, n.tls_key, n.tls_client_ca = True, "/c.pem", "/k.pem", "/ca.pem"
    n.writer_client_ips = ["10.0.0.5"]
    new = MappingConfig.from_dict(old.to_dict())
    new.network.tls_client_ca, new.network.writer_client_ips = "", []
    new.mqtt.tx_enabled, new.mqtt.password, new.options.trace_max_mb = True, "pw", 3.5
    rows = importer.plan_rows([old], [new], "merge")
    changes = {c["what"]: (c["before"], c["after"], c["security"]) for c in rows[0]["changes"]}
    assert changes == {
        "Client CA certificate file": ("/ca.pem", "—", True),
        "Writer client IPs / CIDRs": ("10.0.0.5", "any client", True),
        "MQTT writes to the device": ("off", "on", True),
        "mqtt.password": ("—", MASK, False),
        "options.trace_max_mb": ("10.0", "3.5", False)}, changes
    print("preview: every changed setting is listed, a secret masked; no client CA, more "
          "writers and MQTT writes are marked  OK")


def test_kept_setting_that_does_not_fit():
    here = MappingConfig.from_dict(mapping("m1", 4001, id="aa1", network={
        "mode": "server", "protocol": "raw", "bind_ip": "0.0.0.0", "dual_stack": True,
        "port": 4001}))
    older = here.to_dict()
    del older["network"]["dual_stack"]
    _p, rows, (m,) = merged([here], {"mappings": [older]})
    assert m.network.dual_stack is True and rows[0]["action"] == "same", rows
    older["network"]["bind_ip"] = "192.168.1.5"
    _p, rows, (m,) = merged([here], {"mappings": [older]})
    m.validate_input()   # (as the next edit does)
    assert (m.network.bind_ip, m.network.dual_stack) == ("192.168.1.5", False), m.network
    assert rows[0]["notes"][0]["text"].startswith("network.dual_stack takes its default"), rows
    print("a kept setting that doesn't fit the file's takes its default, and the row says "
          "so  OK")


def test_values_that_cannot_be_read():
    huge = int("9" * 401)
    refused({"mappings": [mapping("pump \ud83d")]}, "Mapping #1 (pump \\ud83d): ")
    refused({"mappings": [mapping("m", options={"idle_timeout_s": huge})]}, "Mapping #1 (m): ")
    refused({"mappings": [], "can_buses": [bus(tx={"max_age_ms": huge})]}, "CAN bus #1 (b1): ")
    refused({"mappings": [], "can_buses": [bus(record={"keep_mb": huge})]}, "CAN bus #1 (b1): ")
    for doc in ({"mappings": [mapping("pump \ud83d")]},
                {"mappings": [mapping("m", **{"later \ud83d": 1})]}):
        try:
            said = plan_of(doc).warnings
        except ConfigError as e:
            said = [str(e)]
        "\n".join(said).encode()   # (an answer, a page and the log are UTF-8)
    print("an unpaired surrogate or a number too large: refused with a reason that can be "
          "shown  OK")


def main():
    test_can_buses_in_a_file()
    test_can_buses_left_out()
    test_classic_files()
    test_classic_merge_overlay()
    test_apply_modes()
    test_can_preview_marks_opening_up()
    test_preview_details()
    test_merge_targets()
    test_classic_held_connections()
    test_masked_secrets()
    test_masked_key_password()
    test_content_rules_kept()
    test_line_actions_kept()
    test_can_bus_settings_kept()
    test_classic_merge_identity_and_signature()
    test_classic_merge_direction()
    test_preview_lists_every_change()
    test_kept_setting_that_does_not_fit()
    test_values_that_cannot_be_read()
    print("\nPASS: import plans")


if __name__ == "__main__":
    main()
