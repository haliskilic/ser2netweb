"""The signals of a CAN bus (ser2netweb/can/signals.py): the edges.

Checked: a value JSON can't carry is null; a value without a minimum/maximum that does not
fit its bits is refused (or cut); a frame too short for its multiplexer selects none of the
signals it switches; the index finds J1939 messages by their PGN (another source address,
not one a database before it already defined) and lists the senders the node list left
out; counter/checksum rules on floating-point or missing signals are warned about and left
out, a counter goes on where it was when the rules are read again; the store: a file that
can't be read or is over the size cap, the model of a stored file; a bus without a folder
for files refuses uploads and says why its attached files are not loaded; a parser that
crashes is the file's error; listeners (state, database, signal) that raise are logged and
the others go on; the hub's "closed" ends the decoding; error frames and remote requests
are not decoded, NaN values have no minimum/maximum and no history point; the history
since a time; a snapshot of messages by name leaves out unknown ones; an unknown base is
refused; an FD message is padded to an FD length; a full queue drops whole batches first,
counted; drain() gives up at its deadline.

Starts a parser process for the database; the hub runs on the simulated bus (no sockets).
Run: python3 tests/can/test_can_signals_edge.py
"""
from __future__ import annotations

import json
import logging
import math
import os
import shutil
import struct
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import make_hub, wait

from ser2netweb.can import signals as sg
from ser2netweb.can.config import CanBusConfig, E2eRule
from ser2netweb.can.decode import dbc
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, Frame
from ser2netweb.can.sim import SimBus

DBC = '''VERSION "edge"

NS_ :

BS_:

BU_: ECU

BO_ 256 Plain: 8 OTHER
 SG_ Nib : 0|4@1+ (1,0) [0|0] "" Vector__XXX
 SG_ Cnt : 4|4@1+ (1,0) [0|15] "" Vector__XXX
 SG_ Flt : 8|32@1- (1,0) [0|0] "" Vector__XXX
 SG_ Crc : 56|8@1+ (1,0) [0|255] "" Vector__XXX

BO_ 257 Muxed: 8 ECU
 SG_ Sub m1 : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ Low : 8|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ BF : 16|32@1- (1,0) [0|0] "" Vector__XXX
 SG_ MuxSel M : 56|8@1+ (1,0) [0|255] "" Vector__XXX

BO_ 2566844672 J1939Msg: 8 ECU
 SG_ Eng : 0|16@1+ (0.125,0) [0|8031.875] "rpm" Vector__XXX

BO_ 512 FdMsg: 10 ECU
 SG_ Tail : 72|8@1+ (1,0) [0|255] "" Vector__XXX

BA_DEF_ BO_  "VFrameFormat" ENUM  "StandardCAN","ExtendedCAN","reserved","J1939PG","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","reserved","StandardCAN_FD","ExtendedCAN_FD";
BA_DEF_DEF_  "VFrameFormat" "StandardCAN";
BA_ "VFrameFormat" BO_ 2566844672 3;
BA_ "VFrameFormat" BO_ 512 14;
SIG_VALTYPE_ 256 Flt : 1;
SIG_VALTYPE_ 257 BF : 1;
'''
# a second database: its own J1939 message of the same PGN (the first one wins)
DBC2 = DBC.replace('VERSION "edge"', 'VERSION "two"').replace("J1939Msg", "J1939Other")

_DB = {}


def _db(text=DBC):
    if text not in _DB:
        _DB[text] = dbc.load(text.encode(), "dbc")
    return _DB[text]


def _frame(seq, can_id, data, ts=None):
    return Frame(seq, ts if ts is not None else time.time_ns(), 0, can_id, 0, len(data),
                 bytes(data), 0)


def _err(fn, cls, code=None, text=""):
    try:
        fn()
    except cls as e:
        if code is not None:
            assert e.code == code, (e.code, e)
        assert text in str(e), (text, str(e))
        return str(e)
    raise AssertionError(f"no {cls.__name__} {text!r}")


class Catch(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)

    def messages(self, level=logging.ERROR):
        return [r.getMessage() for r in self.records if r.levelno >= level]


def _logger(name):
    log = logging.getLogger(name)
    log.propagate = False
    catch = Catch()
    log.addHandler(catch)
    log.setLevel(logging.DEBUG)
    return log, catch


# ------------------------------------------------------------------------ pure parts
def test_values_bits_and_multiplexers():
    db = _db()
    plain, muxed = db.message("Plain"), db.message("Muxed")
    assert sg.json_number(float("nan")) is None and sg.json_number(float("-inf")) is None
    assert sg.json_number(2.5) == 2.5 and sg.json_number(7) == 7
    nib = plain.signal("Nib")
    assert nib.minimum is None and nib.maximum is None
    _err(lambda: sg.raw_value(nib, 20), dbc.EncodeError,
         text="signal Nib: raw value 20 does not fit in 4 bits")
    _err(lambda: sg.raw_value(nib, -1), dbc.EncodeError, text="raw value -1 does not fit")
    assert sg.raw_value(nib, 20, strict=False) == 15 and sg.raw_value(nib, -1,
                                                                     strict=False) == 0
    assert sg.raw_value(plain.signal("Flt"), 1e30) == 1e30, "a float has no raw range"
    # a value whose raw value is no finite number, one past a 32-bit float: refused (EncodeError,
    # what the callers turn into a bad-value answer), also when out-of-range values are cut
    tenth = dbc.SignalDef("Tenth", 0, 16, scale=0.1)
    for strict in (True, False):
        _err(lambda st=strict: sg.raw_value(tenth, 1e308, strict=st), dbc.EncodeError,
             text="signal Tenth: 1e+308 gives no finite raw value")
        _err(lambda st=strict: sg.raw_value(plain.signal("Flt"), 1e39, strict=st),
             dbc.EncodeError, text="signal Flt: 1e+39 does not fit in a 32-bit float")
        # an integer from JSON past a float's range (math.isfinite would raise): refused
        huge = json.loads("1" + "0" * 400)
        for sig in (plain.signal("Cnt"), tenth, plain.signal("Flt")):
            for v in (huge, -huge):
                _err(lambda s=sig, v=v, st=strict: sg.raw_value(s, v, strict=st),
                     dbc.EncodeError, text=f"signal {sig.name}: a number or a value name is "
                     f"needed, not {'-' if v < 0 else ''}1000000000")
                assert "(401 digits)" in str(_err(lambda s=sig, v=v: sg.raw_value(s, v),
                                                  dbc.EncodeError))
    # the number of a named raw value goes past minimum..maximum (the only way to give one of
    # several equal names), also when it lies at the maximum but for its rounding; a number
    # that only rounds to such a raw value does not
    torque = dbc.SignalDef("Torque", 0, 8, scale=0.4, minimum=0, maximum=100,
                           choices={254: "SNA", 255: "SNA"})
    for raw in (254, 255):
        assert sg.raw_value(torque, raw * 0.4) == raw
    assert sg.raw_value(torque, 100) == 250
    for v in (101.2, 101.5, 101.7, 102.1, -0.4):
        _err(lambda v=v: sg.raw_value(torque, v), dbc.EncodeError,
             text=f"signal Torque: {v:g} is outside 0..100")
    tenths = dbc.SignalDef("Tenths", 0, 10, scale=0.1, minimum=0, maximum=102.3,
                           choices={1022: "x", 1023: "x"})
    assert 1023 * 0.1 > 102.3 and sg.raw_value(tenths, 1023 * 0.1) == 1023
    # a frame too short for the multiplexer: the signals it switches are not there
    got = {s.name: v for s, _r, v in sg.unpack(muxed, bytes([9, 7, 0, 0]))}
    assert got == {"Low": 7}, got
    got = {s.name: v for s, _r, v in sg.unpack(muxed, bytes([9, 7, 0, 0, 0, 0, 0, 1]))}
    assert got == {"Sub": 9, "Low": 7, "BF": 0.0, "MuxSel": 1}, got
    data = sg.pack(muxed, {"MuxSel": 2, "Sub": 9, "Low": 3})
    assert bytes(data) == bytes([0, 3, 0, 0, 0, 0, 0, 2]), "Sub is not selected by 2"
    print("bits: NaN/inf as null, raw range without min/max (refused or cut), a short frame "
          "selects nothing of its multiplexer  OK")


def test_index_j1939_and_senders():
    one, two = _db(), _db(DBC2)
    index = sg.SignalIndex([("one.dbc", one), ("two.dbc", two)])
    assert index.nodes == ["ECU", "OTHER"], index.nodes
    j = index.find(0x18FEF1AA | CAN_EFF_FLAG)             # the same PGN, another sender
    assert j is not None and j.name == "J1939Msg"
    assert index.find(0x18FEF100 | CAN_EFF_FLAG).name == "J1939Msg"
    assert index.find(0x18FEF200 | CAN_EFF_FLAG) is None, "another PGN"
    assert index.message(0x18FEF1AA | CAN_EFF_FLAG).name == "J1939Msg"
    assert len(index.warnings) == 4 and "J1939Other" in index.warnings[2], index.warnings
    # only the second database: its own message is found by PGN
    alone = sg.SignalIndex([("two.dbc", two)])
    assert alone.find(0x18FEF1AA | CAN_EFF_FLAG).name == "J1939Other"
    # a database whose J1939 message lost to the first one: not found through it
    first = sg.SignalIndex([("one.dbc", one)])
    mixed = sg.SignalIndex([("one-copy.dbc", dbc.Database.from_dict(
        {**one.to_dict(), "messages": [m.to_dict() for m in one.messages
                                       if m.name != "J1939Msg"]})), ("two.dbc", two)])
    assert mixed.find(0x18FEF1AA | CAN_EFF_FLAG).name == "J1939Other"
    assert first.find(0x18FEF1AA | CAN_EFF_FLAG).name == "J1939Msg"
    print("index: J1939 by PGN (another source address; the first database wins), senders "
          "the node list left out  OK")


def test_e2e_rules_warned_and_counters_kept():
    index = sg.SignalIndex([("one.dbc", _db())])
    filler = sg.E2eFiller()
    rules = [E2eRule(message="Plain", counter="Flt", checksum="Crc", method="sum"),
             E2eRule(message="Muxed", counter="Low", checksum="BF"),
             E2eRule(message="FdMsg", counter="Nope"),
             E2eRule(message="J1939Msg", checksum="Eng", method="md5")]
    filler.configure(rules, index)
    assert filler.warnings == [
        "counter/checksum rule of Plain: no whole-number signal 'Flt'",
        "counter/checksum rule of Muxed: no whole-number signal 'BF'",
        "counter/checksum rule of FdMsg: no whole-number signal 'Nope'",
        "counter/checksum rule of J1939Msg: no checksum method 'md5'"], filler.warnings
    assert [d["message"] for d in filler.describe()] == ["Plain", "Muxed"]
    assert filler.describe()[0] == {"message": "Plain", "counter": "", "next": None,
                                    "checksum": "Crc", "method": "sum"}
    assert filler.describe()[1] == {"message": "Muxed", "counter": "Low", "next": 0,
                                    "checksum": "", "method": ""}
    assert not filler.has("FdMsg") and not filler.has("J1939Msg")
    muxed = index.by_name["Muxed"]
    for i in range(3):
        data = bytearray(8)
        filler.apply(muxed, data)
        assert data[1] == i
    plain = index.by_name["Plain"]
    data = bytearray([1, 2, 3, 4, 5, 6, 7, 0])
    filler.apply(plain, data)
    assert data[7] == sum([1, 2, 3, 4, 5, 6, 7]) & 0xFF, data.hex()
    # the rules read again: the counter goes on where it was (cut to a smaller top)
    filler.configure(rules, index)
    assert filler.describe()[1]["next"] == 3
    filler.configure([E2eRule(message="Muxed", counter="Low", counter_max=1)], index)
    assert filler.describe() == [{"message": "Muxed", "counter": "Low", "next": 1,
                                  "checksum": "", "method": ""}]
    # no database: nothing to say yet
    filler.configure(rules, sg.SignalIndex([]))
    assert filler.describe() == [] and filler.warnings == []
    print("E2E: floating-point and missing signals and unknown methods warned and left out, "
          "a counter goes on where it was across a reconfigure  OK")


def test_store_errors():
    d = tempfile.mkdtemp(prefix="s2n_can_sig_store_")
    try:
        store = sg.DatabaseStore(d, limits=dbc.Limits(max_bytes=4096),
                                 loader=lambda data, **kw: dbc.load(data, **kw))
        os.mkdir(os.path.join(d, "dir.dbc"))
        _err(lambda: store.load("dir.dbc"), sg.SignalsError, "not-found",
             "the database file dir.dbc can't be read: ")
        assert store.names() == [], "a folder is no file"
        with open(os.path.join(d, "big.dbc"), "wb") as f:
            f.write(b" " * 4097)
        _err(lambda: store.load("big.dbc"), sg.SignalsError, "too-large",
             "the database file big.dbc is larger than 0 MB")
        _err(lambda: store.put("big2.dbc", b" " * 4097), sg.SignalsError, "too-large")
        _err(lambda: store.load("gone.dbc"), sg.SignalsError, "not-found", "is not there")
        assert store.info("gone.dbc") is None and store.remove("gone.dbc") is False
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("store: a file that can't be read, over the size cap, missing  OK")


# ------------------------------------------------------------------------ on a hub
def test_bus_without_a_folder():
    name = "sig-edge-nofolder"
    hub = make_hub(name, signals={"databases": ["a.dbc"]})
    log, catch = _logger("test_can_signals_edge.nofolder")
    sig = sg.BusSignals(hub, log=log)
    try:
        assert sig.store is None
        _err(lambda: sig.put_database("a.dbc", DBC.encode()), sg.SignalsError, "no-database",
             "this bus has no folder for database files")
        assert sig.remove_database("a.dbc") is False
        sig.start()
        assert sig.wait_loaded(10)
        dbs = sig.databases()
        assert [(x["name"], x["attached"], x["loaded"], x["error"]) for x in dbs] == \
            [("a.dbc", True, False, "this bus has no folder for database files")], dbs
        assert sig.snapshot()["decoding"] is False
    finally:
        sig.stop()
        hub.stop()
        SimBus.discard(name)
    print("no folder: uploads refused, attached files not loaded with the reason  OK")


def test_live_edges():
    name = "sig-edge-live"
    data_dir = tempfile.mkdtemp(prefix="s2n_can_sig_live_")
    hub = make_hub(name, data_dir=data_dir,
                   signals={"databases": ["a.dbc", "broken.dbc"], "sample_ms": 0,
                            "history": 50})
    log, catch = _logger("test_can_signals_edge.live")

    def loader(data, *, filename="", limits=None):
        if filename == "broken.dbc":
            raise RuntimeError("the parser crashed")
        return dbc.load(data, filename=filename, limits=limits)
    sig = sg.BusSignals(hub, log=log, loader=loader)
    try:
        sig.store.put("a.dbc", DBC.encode())
        with open(sig.store.path("broken.dbc"), "wb") as f:
            f.write(DBC.encode())
        seen_index = []

        def bad_index_listener(index):
            raise ValueError("listener bug")
        sig.add_index_listener(bad_index_listener)
        sig.add_index_listener(seen_index.append)
        sig.start()
        worker = sig._worker
        sig.start()
        assert sig._worker is worker, "started once"
        assert sig.wait_loaded(15)
        assert len(seen_index) == 1 and len(seen_index[0]) == 4, "the next listener got it"
        assert "CAN bus sig-edge-live: a database listener failed" in catch.messages()
        assert "CAN bus sig-edge-live: reading database broken.dbc failed" in catch.messages()
        errors = {x["name"]: x["error"] for x in sig.databases()}
        assert errors == {"a.dbc": "", "broken.dbc": "the parser crashed"}, errors
        # listeners that raise: logged, the others still called
        got = []

        def bad_listener(updates):
            raise RuntimeError("listener bug")
        sig.add_listener(bad_listener)
        sig.add_listener(got.append)
        states = []

        def bad_state(summary):
            raise KeyError("state bug")
        sig.add_state_listener(bad_state)
        sig.add_state_listener(states.append)
        sig.event("state", {"state": "running"})
        assert states == [{"state": "running"}]
        assert "CAN bus sig-edge-live: a state listener failed" in catch.messages()
        t0 = time.time_ns()
        nan = struct.pack("<f", float("nan"))
        sig.feed([_frame(1, 0x100, bytes([0x21]) + struct.pack("<f", 1.5) + bytes(3), t0),
                  _frame(2, 0x100 | CAN_RTR_FLAG, b"", t0 + 1),
                  _frame(3, CAN_ERR_FLAG | 0x40, bytes(8), t0 + 2),
                  _frame(4, 0x100, bytes([0x21]) + nan + bytes(3), t0 + 10),
                  _frame(5, 0x100, bytes([0x22]) + struct.pack("<f", -4.0) + bytes(3),
                         t0 + 20)])
        assert "CAN bus sig-edge-live: a signal listener failed" in catch.messages()
        assert sum(len(b) for b in got) == 3, "remote requests and error frames not decoded"
        snap = sig.snapshot()
        assert snap["decoded"] == 3 and snap["unknown"] == 0, snap
        flt = sig.value("Plain", "Flt")
        assert flt["value"] == -4.0 and flt["min"] == -4.0 and flt["max"] == 1.5, flt
        hist = sig.history("Plain", "Flt")
        assert hist["values"] == [1.5, -4.0], "NaN: no history point"
        assert sig.history("Plain", "Flt", since_ns=t0 + 5)["values"] == [-4.0]
        assert sig.history("Plain", "Flt", since_ns=t0 + 20)["values"] == []
        sig.feed([_frame(6, 0x100, bytes([0x23]) + nan + bytes(3), t0 + 30)])
        v = sig.value("Plain", "Flt")
        assert v["value"] is None and v["raw"] is None and math.isnan(sig.values("Plain")["Flt"])
        json.dumps(sig.snapshot())
        # a snapshot of messages by name: unknown names left out, unseen ones listed
        snap = sig.snapshot(["Nope", "FdMsg", "Plain"])
        assert [m["name"] for m in snap["messages"]] == ["FdMsg", "Plain"]
        assert snap["messages"][0]["count"] == 0 and snap["messages"][0]["signals"] == []
        # encoding: an unknown base, an FD message padded to an FD length
        _err(lambda: sig.raws(sig.message("Plain"), base="first"), sg.SignalsError,
             "bad-value", "base is start or last, not 'first'")
        _err(lambda: sig.encode("Plain", {"Flt": -1e39}), sg.SignalsError, "bad-value",
             "signal Flt: -1e+39 does not fit in a 32-bit float")
        _err(lambda: sig.encode("Plain", {"Cnt": 10 ** 400}), sg.SignalsError, "bad-value",
             "(401 digits)")
        req = sig.encode("FdMsg", {"Tail": 0xAB})
        assert req.length == 12 and req.data[9] == 0xAB and req.data[10:] == b"\0\0", req
        # the hub's "closed": no decoding session any more
        assert sig.snapshot()["decoding"] is True
        sig.event("closed", {"reason": "bus stopped"})
        assert sig.snapshot()["decoding"] is False
        # an attached file removed: read again, missing now
        assert sig.remove_database("a.dbc") is True
        assert wait(lambda: {x["name"]: x["error"] for x in sig.databases()}.get("a.dbc", "")
                    .endswith("is not there"), 15), sig.databases()
        assert len(sig.index) == 0
    finally:
        sig.stop()
        hub.stop()
        SimBus.discard(name)
        shutil.rmtree(data_dir, ignore_errors=True)
    print("live: a crashing parser is the file's error; failing listeners logged, the others "
          "called; error frames / remote requests not decoded; NaN without min/max/history; "
          "history since; snapshot by name; base refused; FD padding; closed; removal  OK")


def test_queue_bounds_and_drain():
    name = "sig-edge-queue"
    hub = make_hub(name, start=False)
    sig = sg.BusSignals(hub, bus=CanBusConfig.from_dict({"name": name}))
    f = _frame(1, 0x100, bytes(8))
    sig.frames([f])
    sig.frames([f] * (sg.QUEUE_FRAMES - 1))
    assert sig.dropped == 0 and sig._queued == sg.QUEUE_FRAMES
    sig.frames([f, f])
    # two over: the oldest batch (one frame) goes whole, then one of the next
    assert sig.dropped == 2 and sig._queued == sg.QUEUE_FRAMES, (sig.dropped, sig._queued)
    assert [len(b) for b in sig._queue] == [sg.QUEUE_FRAMES - 2, 2]
    t = time.monotonic()
    assert sig.drain(0.2) is False, "nobody decodes: it gives up"
    assert 0.15 <= time.monotonic() - t < 5
    SimBus.discard(name)
    print("queue: a full queue drops its oldest batch whole (counted); drain gives up at "
          "its deadline  OK")


def main():
    test_values_bits_and_multiplexers()
    test_index_j1939_and_senders()
    test_e2e_rules_warned_and_counters_kept()
    test_store_errors()
    test_bus_without_a_folder()
    test_live_edges()
    test_queue_bounds_and_drain()
    print("\nPASS: CAN signals edges")


if __name__ == "__main__":
    main()
