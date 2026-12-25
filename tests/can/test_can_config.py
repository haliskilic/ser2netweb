"""The settings of a CAN bus in config.json (can_buses) and how the rest of the configuration
treats them.

  * a bus read from nothing has the safe defaults: listens only, transmits nothing, no
    network service on;
  * values of the wrong type are read as the setting's type where that needs no guess, else
    as its default, with a note in the log; keys that are no setting are noted (also under a
    bus) and left out at the next save; nothing in it makes config.json fail to load;
  * an edit (validate_input) refuses each thing it can't take, with a message that says
    what; a bus survives to_dict / from_dict unchanged; tx.allow_ids reads ids and ranges;
  * the driver-test modes and transmitter delay compensation are off (not asked for) by
    default, stored and read back, and refused where they contradict each other (non-ISO
    or TDC without CAN FD, manual TDC without tdcv and tdco, a filter window without tdco,
    values out of range ...); auto TDC without tdco is taken (the driver computes it);
  * a config.json of 3.1.1 (no can_buses) loads, saves and starts unchanged: the key is
    written only when there are buses, so the file is not rewritten;
  * ids: an invalid one, or one a bus before it has, becomes one derived from it (the
    same at every load);
  * a listening port of a bus's network services can't also be another of them, another
    bus's, a mapping's, a port pool's, the admin UI's or the cluster's discovery port
    (validate(), the mapping edits, can_bus_problem), a stored clash is tolerated at
    start-up as for mappings; no more than CAN_BUSES_MAX buses can be added;
  * the data directory's "can" folder is ser2netweb's own, and /can is a page of the UI;
  * tx.burst_ms (3.12.0): 8 when absent, 0 to 50 at an edit, out of range in config.json
    the nearest value with a load note, never refused;
  * a fraction where a whole number belongs, and tx.allow_ids that is no text: refused at an
    edit, read with a note from config.json (never as "no limit" or "every identifier");
  * a long periodic list is read in linear time, its entries' ids as in earlier versions.

Run: python3 tests/can/test_can_config.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lib"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import i18n
from ser2netweb.can import config as can_config
from ser2netweb.can.config import (CAN_BUSES_MAX, CanBusConfig, allow_ids_ranges, bus_settings,
                                   id_allowed)
from ser2netweb.can.frame import CAN_EFF_FLAG
from ser2netweb.can.hub import CanHub
from ser2netweb.config import (OWN_NAMES, RESERVED_PATHS, AppConfig, ConfigError, ConfigStore,
                               foreign_entries, public_url_problem)


def bus(**over) -> dict:
    """A usable bus (the simulated adapter), with `over` merged in section by section."""
    d = {"id": "lab", "name": "lab-can", "adapter": {"backend": "sim", "channel": "sim0"}}
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(d.get(key), dict):
            d[key] = {**d[key], **value}
        else:
            d[key] = value
    return d


def service(name: str, port: int, **kw) -> dict:
    return {name: {"enabled": True, "bind_ip": "0.0.0.0", "port": port, **kw}}


def refused(d: dict, text: str) -> None:
    b = CanBusConfig.from_dict(d)
    try:
        b.validate_input()
    except ConfigError as e:
        assert text in str(e), (text, str(e), d)
        return
    raise AssertionError(f"accepted: {d}")


def test_defaults():
    b = CanBusConfig.from_dict({})
    assert b.name == "" and b.enabled is True and len(b.id) == 12 and not b.input_notes
    assert b.adapter.backend == "auto" and b.adapter.pythoncan.interface == "kvaser"
    assert b.bus.listen_only is True and b.bus.bitrate == 500000 and b.bus.manage is True
    assert b.tx.enabled is False and b.tx.window == 4 and b.tx.max_age_ms == 2000
    assert b.tx.periodic == [] and b.tx.allow_ids == ""
    ports = {n: getattr(b.services, n).port for n in can_config.SERVICE_PORTS}
    assert ports == {"socketcand": 29536, "slcan": 3333, "cannelloni": 20000, "pcap": 0}, ports
    assert not any(getattr(b.services, n).enabled for n in can_config.SERVICE_PORTS)
    assert b.listeners() == [] and b.record.ring_frames == 100000 and b.locks.max_minutes == 240
    settings = bus_settings(b.bus)
    assert settings.listen_only is True and not hasattr(settings, "manage")
    assert not CanBusConfig().input_warnings()
    print("defaults: listen only, no transmission, no network service  OK")


def test_normalised_with_notes():
    raw = bus(bus={"bitrate": "250000", "listen_only": "false", "sample_point": "x"},
              tx={"enabled": "yes", "window": 4.0, "periodic": 5, "extra": 1},
              services={"slcan": {"enabled": True, "port": "3334", "colour": "red"},
                        "telnet": {}},
              record={"ring_frames": None}, wheels=4)
    b = CanBusConfig.from_dict(raw)
    assert b.bus.bitrate == 250000 and b.bus.listen_only is False and b.bus.sample_point == 0.0
    assert b.tx.enabled is False and b.tx.window == 4 and b.tx.periodic == []
    assert b.services.slcan.port == 3334 and b.record.ring_frames == 100000
    kinds = {n.path: n.kind for n in b.input_notes}
    assert kinds == {"wheels": "unknown", "bus.bitrate": "converted",
                     "bus.listen_only": "converted", "bus.sample_point": "invalid",
                     "tx.enabled": "invalid", "tx.extra": "unknown", "tx.periodic": "invalid",
                     "services.slcan.port": "converted", "services.slcan.colour": "unknown",
                     "services.telnet": "unknown"}, kinds
    periodic = next(n for n in b.input_notes if n.path == "tx.periodic")
    assert periodic.text() == "tx.periodic 5 is not a JSON list: [] is used", periodic.text()
    assert "a JSON list" in periodic.error()
    # in config.json: notes in the log, the unknown keys for Settings, nothing refused
    cfg = AppConfig.from_dict({"can_buses": [raw]})
    notes = "\n".join(cfg.load_notes)
    assert "CAN bus 'lab-can': bus.bitrate \"250000\" is read as 250000" in notes, notes
    assert "CAN bus 'lab-can': tx.periodic 5 is not a JSON list" in notes, notes
    assert ("CAN bus 'lab-can': not settings of this version, so they are not used and are "
            "left out when config.json is next saved") in notes, notes
    assert cfg.unknown_keys == ["can_buses[0].wheels", "can_buses[0].tx.extra",
                                "can_buses[0].services.slcan.colour",
                                "can_buses[0].services.telnet"], cfg.unknown_keys
    saved = cfg.to_dict()["can_buses"][0]
    assert "wheels" not in saved and "extra" not in saved["tx"]
    assert "telnet" not in saved["services"] and "colour" not in saved["services"]["slcan"]
    assert cfg.problems() == [], cfg.problems()
    # the edit is told about the unknown keys and refuses what can't be read
    warnings = b.input_warnings()
    assert any("wheels" in w and "Not settings of this version" in w for w in warnings), warnings
    refused(raw, "bus.sample_point")
    # a periodic frame without an id gets one; ids stay unique
    b = CanBusConfig.from_dict(bus(tx={"periodic": [
        {"id": "j1", "can_id": "100"}, {"id": "j1", "can_id": "101"}, {"can_id": "102"},
        {"id": "bad id", "can_id": "103"}, "frame"]}))
    ids = [j.id for j in b.tx.periodic]
    assert ids[0] == "j1" and len(set(ids)) == 4, ids
    assert CanBusConfig.from_dict(bus(tx={"periodic": [{"id": "bad id"}]})).tx.periodic[0].id \
        == ids[3], "a derived id is the same at every load"
    assert any(n.path == "tx.periodic[4]" and n.kind == "invalid" for n in b.input_notes)
    # a section that is no object fails the load, as for mappings
    for broken in (bus(adapter="can0"), bus(services={"slcan": True}), {"can_buses": 5},
                   {"can_buses": ["x"]}):
        try:
            AppConfig.from_dict(broken if "can_buses" in broken else {"can_buses": [broken]})
        except ConfigError:
            continue
        raise AssertionError(broken)
    print("wrong types read with a note (in config.json too), unknown keys noted, a broken "
          "section fails as for mappings  OK")


def test_edit_refusals():
    good = bus()
    CanBusConfig.from_dict(good).validate_input()
    cases = [
        ({"name": "  "}, "A CAN bus needs a name."),
        ({"name": "x" * 65}, "at most 64 characters"),
        ({"name": "a\udc80"}, "can't be stored"),
        ({"adapter": {"backend": "kvaser"}}, "The CAN backend must be one of"),
        ({"adapter": {"backend": "sim", "channel": ""}}, "Choose the CAN adapter"),
        ({"adapter": {"backend": "socketcan", "channel": ""}}, "Choose the CAN adapter"),
        ({"adapter": {"backend": "socketcan", "channel": "can 0"}}, "network interface name"),
        ({"adapter": {"backend": "socketcan", "channel": "averyveryverylongname"}},
         "network interface name"),
        ({"adapter": {"backend": "pythoncan", "pythoncan": {"interface": " "}}},
         "python-can interface"),
        ({"bus": {"bitrate": 1000}}, "bit rate must be between"),
        ({"bus": {"bitrate": 2_000_000}}, "bit rate must be between"),
        ({"bus": {"fd": True, "data_bitrate": 100_000}}, "CAN FD data bit rate"),
        ({"bus": {"fd": True, "data_bitrate": 20_000_000}}, "CAN FD data bit rate"),
        ({"bus": {"sample_point": 0.3}}, "sample point"),
        ({"bus": {"data_sample_point": 0.99}}, "sample point"),
        ({"bus": {"sjw": -1}}, "can't be negative"),
        ({"bus": {"tq": 50, "phase_seg1": 5}}, "both phase segments"),
        ({"bus": {"data_tq": 25, "data_phase_seg2": 3}}, "both phase segments"),
        # values no controller takes, and that don't even fit Linux's netlink request
        ({"bus": {"sjw": 2**32}}, "bit timing value is too large"),
        ({"bus": {"data_sjw": 129}}, "bit timing value is too large"),
        ({"bus": {"tq": 125, "prop_seg": 1, "phase_seg1": 257, "phase_seg2": 2}},
         "bit timing value is too large"),
        ({"bus": {"data_tq": 2_000_000, "data_phase_seg1": 1, "data_phase_seg2": 1}},
         "bit timing value is too large"),
        # a time quantum gives the bit rate: it is checked as a bit rate is
        ({"bus": {"tq": 1_000_000, "prop_seg": 1, "phase_seg1": 1, "phase_seg2": 1}},
         "give 250 bit/s; the bit rate must be between"),
        ({"bus": {"tq": 10, "prop_seg": 1, "phase_seg1": 6, "phase_seg2": 1}},
         "give 11111111 bit/s"),
        ({"bus": {"fd": True, "data_tq": 10, "data_prop_seg": 1, "data_phase_seg1": 1,
                  "data_phase_seg2": 1}}, "CAN FD time quantum and segments give 25000000"),
        ({"bus": {"fd": True, "data_tq": 1000, "data_prop_seg": 1, "data_phase_seg1": 6,
                  "data_phase_seg2": 1}}, "give 111111 bit/s; the data bit rate"),
        ({"bus": {"restart_ms": -5}}, "restart time after bus-off"),
        ({"bus": {"restart_ms": 70_000}}, "restart time after bus-off"),
        ({"tx": {"allow_ids": "100-zz"}}, "Not an identifier or a range"),
        ({"tx": {"window": 0}}, "transmit window"),
        ({"tx": {"window": 9}}, "transmit window"),
        ({"tx": {"rate_limit": -1}}, "tx.rate_limit must be between 0 and 100000"),
        ({"tx": {"max_age_ms": 5}}, "tx.max_age_ms"),
        ({"tx": {"stuck_ms": 10}}, "tx.stuck_ms"),
        ({"tx": {"session_queue": 0}}, "tx.session_queue"),
        ({"tx": {"max_load_percent": 101}}, "tx.max_load_percent"),
        ({"tx": {"enabled": "true"}}, "tx.enabled"),
        ({"tx": {"periodic": [{"can_id": "800", "data": ""}]}}, "Not a CAN identifier"),
        ({"tx": {"periodic": [{"can_id": "100", "data": "0g"}]}}, "Not hex bytes"),
        ({"tx": {"periodic": [{"can_id": "100", "fd": True}]}}, "needs a bus with CAN FD"),
        ({"tx": {"periodic": [{"can_id": "100", "brs": True}]}}, "Bit rate switch"),
        ({"tx": {"periodic": [{"can_id": "100", "data": "00" * 9}]}}, "0 to 8 bytes"),
        ({"bus": {"fd": True}, "tx": {"periodic": [{"can_id": "100", "fd": True,
                                                     "data": "00" * 9}]}}, "0 to 8 bytes"),
        ({"tx": {"periodic": [{"can_id": "100", "period_ms": 0.01}]}}, "The period"),
        ({"tx": {"periodic": [{"can_id": "100"}] * 257}}, "At most 256 periodic frames"),
        ({"services": service("slcan", 3333, bind_ip="10.0.0.300")}, "bind IP"),
        ({"services": service("slcan", 0)}, "TCP/UDP port must be between 1 and 65535"),
        ({"services": service("pcap", -1)}, "TCP/UDP port must be between 1 and 65535"),
        ({"services": service("slcan", 3333, allowed_client_ips=["lab"])},
         "Not an IP address or network: lab"),
        ({"services": service("slcan", 3333, max_clients=0)}, "1 to 64 clients"),
        ({"services": service("slcan", 3333, tx="yes")}, "services.slcan.tx"),
        ({"services": service("cannelloni", 20000)}, "needs the address of the other end"),
        ({"services": service("cannelloni", 20000, peer="10.0.0.2")}, "IP:port"),
        ({"services": service("cannelloni", 20000, peer="0.0.0.0:20000")}, "IP:port"),
        ({"services": service("cannelloni", 20000, udp=False)}, "UDP, TCP or both"),
        ({"record": {"ring_frames": 10}}, "record.ring_frames"),
        ({"locks": {"max_minutes": 0}}, "locks.max_minutes"),
    ]
    for over, text in cases:
        refused(bus(**over), text)
    # what is fine: an FD frame on an FD bus, pcap without a port (off), explicit segments
    for over in ({"bus": {"fd": True}, "tx": {"periodic": [{"can_id": "18DAF110x", "fd": True,
                                                            "brs": True, "data": "00" * 12}]}},
                 {"services": service("pcap", 0)},
                 {"services": service("cannelloni", 20000, peer="[fd00::2]:20000", tcp=True)},
                 {"services": service("cannelloni", 20000, udp=False, tcp=True)},
                 {"bus": {"bitrate": 0, "tq": 125, "prop_seg": 1, "phase_seg1": 6,
                          "phase_seg2": 1}},
                 {"bus": {"fd": True, "tq": 25, "prop_seg": 1, "phase_seg1": 60,
                          "phase_seg2": 18, "sjw": 18, "data_tq": 25, "data_prop_seg": 1,
                          "data_phase_seg1": 12, "data_phase_seg2": 6, "data_sjw": 6}},
                 {"adapter": {"backend": "socketcan", "channel": "can0"}},
                 {"adapter": {"backend": "pythoncan"}}):
        CanBusConfig.from_dict(bus(**over)).validate_input()
    # in Turkish too, as the UI asks
    tok = i18n.set_language("tr")
    try:
        try:
            CanBusConfig.from_dict(bus(name="")).validate_input()
        except ConfigError as e:
            assert str(e) == "CAN hattının bir adı olmalı.", str(e)
        else:
            raise AssertionError("CanBusConfig.from_dict: not refused")
    finally:
        i18n.reset(tok)
    # warnings, not refusals
    b = CanBusConfig.from_dict(bus(tx={"enabled": True}))
    assert any("only listens" in w for w in b.input_warnings())
    b = CanBusConfig.from_dict(bus(bus={"listen_only": False}))
    assert any("acknowledges every frame" in w for w in b.input_warnings())
    print(f"an edit refuses each of {len(cases)} kinds of bad value, with its reason  OK")


def test_test_modes_and_tdc():
    """The driver-test modes and transmitter delay compensation: off by default (not asked
    for), read and written like the rest, refused where they contradict each other."""
    b = CanBusConfig.from_dict(bus())
    s = bus_settings(b.bus)
    assert not (s.fd_non_iso or s.cc_len8_dlc or s.loopback or s.presume_ack
                or s.triple_sampling), s
    assert (s.tdc_mode, s.tdcv, s.tdco, s.tdcf) == ("", 0, 0, 0), s
    fd = {"fd": True, "data_bitrate": 2_000_000}
    cases = [
        ({"fd_non_iso": True}, "CAN FD non-ISO is a CAN FD setting"),
        ({**fd, "tdc_mode": "on"}, "The TDC mode is auto, manual, off"),
        ({**fd, "tdc_mode": 1}, "The TDC mode is auto, manual, off"),   # (read as "1")
        ({**fd, "tdc_mode": "auto", "tdco": 128}, "tdco must be 0 to 127"),
        ({**fd, "tdc_mode": "manual", "tdcv": -1, "tdco": 5}, "tdcv must be 0 to 127"),
        ({**fd, "tdc_mode": "auto", "tdco": 10, "tdcf": 200}, "tdcf must be 0 to 127"),
        ({"tdc_mode": "auto", "tdco": 10}, "TDC) is a CAN FD setting"),
        ({"tdc_mode": "off"}, "TDC) is a CAN FD setting"),
        ({"tdco": 10}, "TDC) is a CAN FD setting"),
        ({**fd, "tdco": 10}, "need the TDC mode auto or manual"),
        ({**fd, "tdc_mode": "off", "tdcf": 3}, "need the TDC mode auto or manual"),
        ({**fd, "tdc_mode": "manual", "tdco": 10}, "Manual TDC needs tdcv"),
        ({**fd, "tdc_mode": "manual", "tdcv": 10}, "Manual TDC needs tdcv"),
        ({**fd, "tdc_mode": "auto", "tdcv": 5, "tdco": 10}, "measures tdcv itself"),
        ({**fd, "tdc_mode": "auto", "tdcf": 5}, "filter window (tdcf) needs tdco"),
    ]
    for over, text in cases:
        refused(bus(bus=over), text)
    good = [{"cc_len8_dlc": True, "loopback": True, "presume_ack": True,
             "triple_sampling": True, "listen_only": False},
            {**fd, "fd_non_iso": True, "tdc_mode": "auto", "tdco": 30, "tdcf": 40},
            {**fd, "tdc_mode": "manual", "tdcv": 12, "tdco": 30},
            {**fd, "tdc_mode": "off"}, {**fd, "tdc_mode": ""},
            # auto without tdco: the driver computes it (Linux: the data sample point)
            {**fd, "tdc_mode": "auto"}]
    for over in good:
        b = CanBusConfig.from_dict(bus(bus=over))
        b.validate_input()
        again = CanBusConfig.from_dict(json.loads(json.dumps(b.to_dict())))
        assert again.to_dict() == b.to_dict() and not again.input_notes
        s = bus_settings(again.bus)
        assert all(getattr(s, k) == v for k, v in over.items()), (s, over)
    # loopback: said, not refused
    b = CanBusConfig.from_dict(bus(bus={"loopback": True}))
    assert any("Loopback is on" in w for w in b.input_warnings()), b.input_warnings()
    tok = i18n.set_language("tr")
    try:
        refused(bus(bus={"fd_non_iso": True}), "CAN FD")
        try:
            CanBusConfig.from_dict(bus(bus={**fd, "tdc_mode": "auto", "tdcf": 5})
                                   ).validate_input()
            raise AssertionError("tdcf without tdco taken")
        except ConfigError as e:
            assert "tdco" in str(e) and "filtre" in str(e), str(e)
    finally:
        i18n.reset(tok)
    print(f"test modes and TDC: off by default, stored and read back, {len(cases)} "
          "contradictions refused (in Turkish too), loopback said  OK")


def test_round_trip():
    full = bus(bus={"fd": True, "data_bitrate": 4_000_000, "listen_only": False},
               tx={"enabled": True, "allow_ids": "100-1FF, 7DF",
                   "periodic": [{"id": "p1", "can_id": "123", "data": "0102", "period_ms": 50}]},
               services=service("cannelloni", 20000, tcp=True, peer="10.0.0.2:20000"),
               adapter={"match": {"serial": "12345"},
                        "pythoncan": {"interface": "pcan", "channel": "PCAN_USBBUS1",
                                      "args": {"fd": True}}},
               notes="bench")
    b = CanBusConfig.from_dict(full)
    d = b.to_dict()
    assert CanBusConfig.from_dict(d).to_dict() == d and not CanBusConfig.from_dict(d).input_notes
    assert json.loads(json.dumps(d)) == d
    assert b.listeners() == [("udp", "0.0.0.0", 20000, "cannelloni"),
                             ("tcp", "0.0.0.0", 20000, "cannelloni")], b.listeners()
    cfg = AppConfig.from_dict({"can_buses": [full]})
    again = AppConfig.from_dict(json.loads(json.dumps(cfg.to_dict())))
    assert again.to_dict() == cfg.to_dict() and again.get_can_bus("lab").notes == "bench"
    assert cfg.get_can_bus("nope") is None and not again.load_notes
    print("a bus survives to_dict / from_dict and config.json unchanged  OK")


def test_allow_ids():
    ranges = allow_ids_ranges("100-1FF, 7DF; 18DA0000x-18DAFFFFx,0x10")
    assert ranges == [(0x100, 0x1FF), (0x7DF, 0x7DF),
                      (0x18DA0000 | CAN_EFF_FLAG, 0x18DAFFFF | CAN_EFF_FLAG), (0x10, 0x10)]
    assert allow_ids_ranges("") == [] and allow_ids_ranges(" , ") == []
    assert id_allowed([], 0x123) and id_allowed(ranges, 0x150) and id_allowed(ranges, 0x7DF)
    assert not id_allowed(ranges, 0x200) and not id_allowed(ranges, 0x150 | CAN_EFF_FLAG)
    assert id_allowed(ranges, 0x18DAF110 | CAN_EFF_FLAG)
    for bad in ("800", "1FF-100", "100-18DA0000x", "zz", "100-", "-100", "20000000x"):
        try:
            allow_ids_ranges(bad)
        except ConfigError as e:
            assert "Not an identifier or a range of them" in str(e), str(e)
            continue
        raise AssertionError(bad)
    # mqtt.frame_ids that is no text must not become "every identifier"
    for value, want in ((["100", "7DF"], "100, 7DF"), (None, ""), ("100-1FF", "100-1FF")):
        notes = []
        b = CanBusConfig.from_dict({"name": "x", "mqtt": {"frame_ids": value}}, notes)
        assert b.mqtt.frame_ids == want and len(notes) == isinstance(value, list), (value, notes)
    print("tx.allow_ids: ids, ranges, 29-bit ones; anything else refused  OK")


def test_old_config_unchanged():
    """A config.json of 3.1.1 has no can_buses: it loads with no note, matches what this
    version would write (so the start-up doesn't rewrite it) and saves without the key."""
    d = tempfile.mkdtemp(prefix="s2n_can_cfg_")
    try:
        old = AppConfig().to_dict()
        old["written_by"] = "3.1.1"
        assert "can_buses" not in old
        path = os.path.join(d, "config.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(old, fh, indent=2)
        before = open(path, encoding="utf-8").read()
        mtime = os.stat(path).st_mtime_ns
        store = ConfigStore(path)
        cfg = store.load()
        assert cfg.can_buses == [] and cfg.load_notes == [] and cfg.unknown_keys == []
        assert store.matches(cfg), "a 3.1.1 file is what this version would write"
        assert "can_buses" not in cfg.to_dict()
        from ser2netweb import runtime
        _store, loaded = runtime.prepare_config(path)
        assert open(path, encoding="utf-8").read() == before and \
            os.stat(path).st_mtime_ns == mtime, "the start-up rewrote config.json"
        assert loaded.can_buses == []
        # with a bus the key is there; without one again it is gone
        cfg.can_buses.append(CanBusConfig.from_dict(bus()))
        store.save(cfg)
        assert json.load(open(path, encoding="utf-8"))["can_buses"][0]["id"] == "lab"
        cfg.can_buses.clear()
        store.save(cfg)
        assert "can_buses" not in json.load(open(path, encoding="utf-8"))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a 3.1.1 config.json loads with no note, matches and is not rewritten; can_buses "
          "only written when there are buses  OK")


def test_ids():
    cfg = AppConfig.from_dict({"can_buses": [bus(id="a-b", name="one"), bus(id="lab", name="two"),
                                             bus(id="lab", name="three"), bus(id="", name="four")]})
    ids = [b.id for b in cfg.can_buses]
    assert ids[1] == "lab" and len(set(ids)) == 4 and all(len(i) == 12 for i in (ids[0], ids[2]))
    notes = "\n".join(cfg.load_notes)
    assert "CAN bus 'one': its id \"a-b\" is not a valid id" in notes, notes
    assert f"CAN bus 'three': its id lab is the id of a CAN bus before it, so it is now {ids[2]}" \
        in notes, notes
    again = AppConfig.from_dict({"can_buses": [bus(id="a-b"), bus(id="lab"), bus(id="lab")]})
    assert [b.id for b in again.can_buses] == ids[:3], "derived ids are the same at every load"
    many = AppConfig.from_dict({"can_buses": [bus(id=f"b{i}") for i in range(CAN_BUSES_MAX + 1)]})
    assert len(many.can_buses) == CAN_BUSES_MAX + 1, "kept, never dropped"
    assert any("no more can be added" in n for n in many.load_notes), many.load_notes
    assert "At most 32 CAN buses" in many.can_bus_problem(CanBusConfig.from_dict(bus(id="new")))
    assert many.can_bus_problem(many.can_buses[0]) == "", "an existing one may change"
    print("an invalid or doubled bus id becomes a derived one (the same at every load); "
          "more buses than the limit are kept but none added  OK")


def _config(**extra) -> AppConfig:
    d = {"admin_ui": {"bind_ip": "0.0.0.0", "port": 8080}, **extra}
    return AppConfig.from_dict(d)


def mapping(mid, port, mode="server", bind_ip="0.0.0.0"):
    return {"id": mid, "name": mid, "serial": {"port": f"/dev/s2n-{mid}"},
            "network": {"mode": mode, "protocol": "raw", "bind_ip": bind_ip, "port": port,
                        **({"remote_host": "10.0.0.9", "remote_port": port}
                           if mode == "client" else {})}}


def test_port_clashes():
    two = _config(can_buses=[bus(id="a", name="A", services=service("slcan", 4000)),
                             bus(id="b", name="B", services=service("socketcand", 4000))])
    assert two.problems() == ["CAN buses 'A' and 'B' both use TCP port 4000 on overlapping "
                              "addresses (0.0.0.0 / 0.0.0.0)."], two.problems()
    # another address, another protocol, a service that is off: no clash
    for buses in ([bus(id="a", services=service("slcan", 4000, bind_ip="127.0.0.1")),
                   bus(id="b", services=service("slcan", 4000, bind_ip="10.1.1.1"))],
                  [bus(id="a", services=service("slcan", 4000, bind_ip="::")),
                   bus(id="b", services=service("slcan", 4000))],
                  [bus(id="a", services=service("cannelloni", 4000)),
                   bus(id="b", services=service("slcan", 4000))],
                  [bus(id="a", services={"slcan": {"enabled": False, "port": 4000}}),
                   bus(id="b", services=service("slcan", 4000))],
                  [bus(id="a", services=service("pcap", 0)), bus(id="b", services=service("pcap", 0))]):
        assert _config(can_buses=buses).problems() == [], buses
    one = _config(can_buses=[bus(services={**service("slcan", 4000),
                                           **service("socketcand", 4000)})])
    assert one.problems() == ["CAN bus 'lab-can': its socketcand and slcan services both use "
                              "TCP port 4000."], one.problems()
    udp = _config(can_buses=[bus(services=service("cannelloni", 4000, tcp=True))])
    assert udp.problems() == [], "cannelloni on UDP and TCP of one port"
    # a mapping's listener, both ways round
    cfg = _config(mappings=[mapping("m1", 4000)], can_buses=[bus(services=service("slcan", 4000))])
    assert cfg.problems() == ["Mapping 'm1' and the slcan service of CAN bus 'lab-can' both use "
                              "TCP port 4000 on overlapping addresses (0.0.0.0 / 0.0.0.0)."], \
        cfg.problems()
    assert cfg.own_port_conflict(cfg.mappings[0]) == (
        "Mapping 'm1': TCP port 4000 is the port of the slcan service of CAN bus 'lab-can'. "
        "Pick another port.")
    assert "Mapping 'm1'" in cfg.can_bus_problem(cfg.can_buses[0])
    udp_map = _config(mappings=[mapping("u1", 20000, mode="udp")],
                      can_buses=[bus(services=service("cannelloni", 20000))])
    assert "UDP port 20000" in udp_map.problems()[0], udp_map.problems()
    assert "UDP port 20000" in udp_map.own_port_conflict(udp_map.mappings[0])
    assert _config(mappings=[mapping("c1", 4000, mode="client")],
                   can_buses=[bus(services=service("slcan", 4000))]).problems() == []
    # a port pool, the admin UI, the cluster's discovery
    pool = _config(pools=[{"name": "lab", "port": 4000}],
                   can_buses=[bus(services=service("slcan", 4000))])
    assert pool.problems() == ["CAN bus 'lab-can': TCP port 4000 of its slcan service is the port "
                               "of the port pool \"lab\". Pick another port."], pool.problems()
    admin = _config(can_buses=[bus(services=service("slcan", 8080, bind_ip="127.0.0.1"))])
    assert admin.problems() == ["CAN bus 'lab-can': TCP port 8080 of its slcan service is the "
                                "admin UI's port. Pick another port."], admin.problems()
    cluster = {"enabled": True, "key": "k" * 32, "discovery": True, "discovery_port": 20000}
    disc = _config(cluster=cluster, can_buses=[bus(services=service("cannelloni", 20000))])
    assert len(disc.problems()) == 1 and "discovery port" in disc.problems()[0], disc.problems()
    assert _config(cluster=dict(cluster, discovery=False),
                   can_buses=[bus(services=service("cannelloni", 20000))]).problems() == []
    # a stored clash: tolerated at start-up, the save of another change goes ahead, a new one
    # is refused
    two.tolerate_problems()
    two.session_timeout_s += 60
    two.validate_for_save()
    two.can_buses.append(CanBusConfig.from_dict(bus(id="c", name="C",
                                                    services=service("slcan", 4000))))
    try:
        two.validate_for_save()
    except ConfigError as e:
        assert "'C'" in str(e), str(e)
    else:
        raise AssertionError("a new clash was saved")
    # a bus's enabled flag is no part of its content: stopping one changes nothing it checks
    cfg = _config(can_buses=[bus()])
    contents = {key: content() for key, _l, content, _c in cfg._parts()}
    cfg.can_buses[0].enabled = False
    assert {key: content() for key, _l, content, _c in cfg._parts()} == contents
    assert ("can bus lab", "CAN bus 'lab-can'") in [(k, lab) for k, lab, _c, _v in cfg._parts()]
    print("a CAN service port can't be another service's, another bus's, a mapping's, a pool's, "
          "the admin UI's or the discovery port; stored clashes tolerated as for mappings  OK")


def test_names_of_its_own():
    assert "can" in OWN_NAMES and "can" in RESERVED_PATHS
    d = tempfile.mkdtemp(prefix="s2n_can_cfg_")
    try:
        os.makedirs(os.path.join(d, "can", "lab"))
        assert foreign_entries(d) == []
    finally:
        shutil.rmtree(d, ignore_errors=True)
    assert "/can" in (public_url_problem("https://gw.example.com/can") or "")
    # whichever module is imported first, the other one loads
    for first in ("ser2netweb.can.config", "ser2netweb.config", "ser2netweb.state",
                  "ser2netweb.importer"):
        p = subprocess.run([sys.executable, "-c", f"import {first}; import ser2netweb.config as c; "
                            "print(c.AppConfig.from_dict({'can_buses': [{'name': 'x'}]})"
                            ".can_buses[0].name)"],
                           cwd=ROOT, capture_output=True, text=True, timeout=60)
        assert p.returncode == 0 and p.stdout.strip() == "x", (first, p.stdout, p.stderr)
    print("the data directory's can/ is ser2netweb's own, /can is a page; the modules load in "
          "any order  OK")


def test_burst_ms():
    """(3.12.0) tx.burst_ms: optional, 8 when absent (a file of 3.11.0 has none) and read
    without a note; 0 to 50 at an edit; out of that range in config.json the nearest value
    with a load note, never refused; kept through to_dict / from_dict."""
    assert CanBusConfig().tx.burst_ms == 8 == can_config.BURST_MS_DEFAULT
    b = CanBusConfig.from_dict(bus(tx={"enabled": True}))
    assert b.tx.burst_ms == 8 and not b.input_notes, b.input_notes
    for value in (0, 1, 50):
        b = CanBusConfig.from_dict(bus(tx={"burst_ms": value}))
        assert b.tx.burst_ms == value and not b.input_notes, (value, b.input_notes)
        b.validate_input()
        assert CanBusConfig.from_dict(b.to_dict()).tx.burst_ms == value
    for value, used in ((51, 50), (10**9, 50), (-1, 0)):
        b = CanBusConfig.from_dict(bus(tx={"burst_ms": value}))
        assert b.tx.burst_ms == used, (value, b.tx.burst_ms)
        assert [(n.path, n.kind, n.value, n.used) for n in b.input_notes] == \
            [("tx.burst_ms", "replaced", value, used)], b.input_notes
        refused(bus(tx={"burst_ms": value}), "tx.burst_ms must be between 0 and 50")
        cfg = AppConfig.from_dict({"can_buses": [bus(tx={"burst_ms": value})]})
        assert cfg.problems() == [], cfg.problems()
        assert f"CAN bus 'lab-can': tx.burst_ms {value} is not 0..50 ms: {used} is used" \
            in cfg.load_notes, cfg.load_notes
        assert cfg.to_dict()["can_buses"][0]["tx"]["burst_ms"] == used
    # another type: read as the setting's type where that needs no guess, as every key
    b = CanBusConfig.from_dict(bus(tx={"burst_ms": "12"}))
    assert b.tx.burst_ms == 12 and [n.kind for n in b.input_notes] == ["converted"]
    b = CanBusConfig.from_dict(bus(tx={"burst_ms": "lots"}))
    assert b.tx.burst_ms == 8 and [n.kind for n in b.input_notes] == ["invalid"]
    refused(bus(tx={"burst_ms": "lots"}), "tx.burst_ms")
    print("tx.burst_ms: 8 when absent, 0..50 at an edit, out of range in config.json the "
          "nearest value with a load note (never refused)  OK")


def test_whole_numbers():
    """A fraction where a whole number belongs: an edit refuses it, config.json is read with
    the number below it (never 0 for more than 0: that is "no limit") and a note."""
    for section, key, value, used in (
            ("tx", "rate_limit", 0.5, 1), ("tx", "window", 2.5, 2),
            ("bus", "bitrate", 500000.5, 500000), ("record", "ring_frames", 5000.5, 5000),
            ("locks", "max_minutes", "7.5", 7), ("alerts", "max_per_minute", 9.9, 9)):
        d = bus(**{section: {key: value}})
        b = CanBusConfig.from_dict(d)
        got = getattr(getattr(b, section), key)
        assert got == used and isinstance(got, int), (key, got)
        assert [(n.path, n.used) for n in b.input_notes] == [(f"{section}.{key}", used)], \
            b.input_notes
        refused(d, f"{section}.{key}")
        refused(d, "a whole number")
    d = bus(services={"slcan": {"enabled": True, "port": 3333.5}})
    b = CanBusConfig.from_dict(d)
    assert b.services.slcan.port == 3333 and b.listeners(), b.services.slcan
    refused(d, "services.slcan.port: 3333.5 is not a whole number")
    cfg = AppConfig.from_dict({"can_buses": [d]})
    assert cfg.problems() == [] and any("services.slcan.port 3333.5 is not a whole number: 3333 "
                                        "is used" in n for n in cfg.load_notes), cfg.load_notes
    # (a whole number written as 4.0 is one, and a setting that takes fractions keeps them)
    b = CanBusConfig.from_dict(bus(tx={"window": 4.0, "max_load_percent": 12.5}))
    b.validate_input()
    assert b.tx.window == 4 and b.tx.max_load_percent == 12.5
    print("whole numbers: a fraction is refused at an edit, cut with a note on load  OK")


def test_allow_ids_of_another_type():
    """tx.allow_ids that is no text never becomes "" (every identifier)."""
    for value, allowed, not_allowed in (
            (["100-1FF"], (0x100, 0x1FF), (0x7DF,)),
            (["100-1FF", "7DF"], (0x100, 0x7DF), (0x200,)),
            ([True], (), (0x100, 0x7DF)), ([""], (), (0x100,)), ({"a": 1}, (), (0x100,)),
            ({}, (), (0x100,)), (True, (), (0x100,)), (False, (), (0x100,))):
        d = bus(tx={"allow_ids": value})
        b = CanBusConfig.from_dict(d)
        ranges = CanHub._allow_list(b)
        assert all(id_allowed(ranges, i) for i in allowed) and \
            not any(id_allowed(ranges, i) for i in not_allowed), (value, b.tx.allow_ids)
        assert [n.path for n in b.input_notes] == ["tx.allow_ids"], (value, b.input_notes)
        refused(d, "tx.allow_ids")
        cfg = AppConfig.from_dict({"can_buses": [d]})
        assert cfg.problems() == [] and cfg.can_buses[0].tx.allow_ids == b.tx.allow_ids
        again = CanBusConfig.from_dict(b.to_dict())     # (as saved: a text)
        assert again.tx.allow_ids == b.tx.allow_ids and not again.input_notes
    for value in ("", None, []):     # (nothing given: every identifier, as before)
        assert id_allowed(CanHub._allow_list(CanBusConfig.from_dict(
            bus(tx={"allow_ids": value}))), 0x7DF), value
    print("tx.allow_ids: a list is read as its entries, another type allows nothing; an edit "
          "refuses them  OK")


EARLIER_IDS = ["a", "7d107f0a93e7", "68d71e42d319", "3a73ec930602", "cf61802cef5a"]   # (of 3.12.0)


def test_long_lists():
    """Reading a list takes a time in proportion to its length (its limit is checked later)."""
    def cost(entries):
        t0 = time.thread_time()
        b = CanBusConfig.from_dict(bus(tx={"periodic": entries}))
        spent = time.thread_time() - t0
        assert len({j.id for j in b.tx.periodic}) == len(entries)
        return spent
    cost([{}] * 100)
    for what, make in (("alike", lambda n: [{}] * n), ("one id", lambda n: [{"id": "a"}] * n)):
        short, long = cost(make(1000)), cost(make(16000))
        assert long < 60 * max(short, 0.005), f"{what}: 1000 {short:.3f} s, 16000 {long:.3f} s"
    refused(bus(tx={"periodic": [{}] * 300}), "At most 256 periodic frames")
    # the ids are what they were in earlier versions
    ids = [j.id for j in CanBusConfig.from_dict(bus(tx={"periodic": [
        {"id": "a"}, {"id": "a"}, {"id": "a"}, {"can_id": "1"}, {"can_id": "1"}]})).tx.periodic]
    assert ids == EARLIER_IDS, ids
    print("long lists are read in linear time; the entries' ids are as before  OK")


def main():
    test_defaults()
    test_normalised_with_notes()
    test_edit_refusals()
    test_test_modes_and_tdc()
    test_round_trip()
    test_allow_ids()
    test_old_config_unchanged()
    test_ids()
    test_port_clashes()
    test_names_of_its_own()
    test_burst_ms()
    test_whole_numbers()
    test_allow_ids_of_another_type()
    test_long_lists()
    print("\nPASS: CAN bus settings")


if __name__ == "__main__":
    main()
