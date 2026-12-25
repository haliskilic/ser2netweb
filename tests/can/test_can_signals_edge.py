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
counted; drain() gives up at its deadline. Multiplexed messages: the snapshot has the latest
value of every page seen, a value sent chooses its page or is refused with what it needs.
A message longer than 8 bytes goes out as CAN FD whatever its database says (not a J1939
one). The store: a DBC without messages is refused and the file there stays, a file that
can't be put in place leaves nothing behind, one whose model can't be kept is stored, a
model of another reader version is made anew. The plots' length follows signals.history
live; one message that can't be decoded doesn't cost the others; the last frame's data is
read while the decoder works; many node names are indexed quickly.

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
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import bus_config, make_hub, wait
from tests._optional import need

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


PAGES = '''VERSION "pages"

BS_:

BU_: BMS GW

BO_ 256 Cells: 8 BMS
 SG_ Page M : 0|8@1+ (1,0) [0|255] "" GW
 SG_ Cell1 m0 : 8|16@1+ (0.001,0) [0|65] "V" GW
 SG_ Temp1 m0 : 24|8@1+ (1,0) [0|255] "" GW
 SG_ Cell2 m1 : 8|16@1+ (0.001,0) [0|65] "V" GW
 SG_ Temp2 m1 : 24|8@1+ (1,0) [0|255] "" GW
 SG_ Spare m7 : 24|8@1+ (1,0) [0|255] "" GW
 SG_ Alive : 56|8@1+ (1,0) [0|255] "" GW

BO_ 257 Long: 32 BMS
 SG_ Tail : 248|8@1+ (1,0) [0|255] "" GW

BO_ 258 Nine: 9 BMS
 SG_ N : 64|8@1+ (1,0) [0|255] "" GW

BO_ 2566844672 Parts: 40 BMS
 SG_ P : 0|8@1+ (1,0) [0|255] "" GW

BO_ 259 Huge: 8 BMS
 SG_ H : 0|8@1+ (1E+307,0) [0|0] "" GW

BA_DEF_ BO_ "VFrameFormat" ENUM "StandardCAN","ExtendedCAN","reserved","J1939PG";
BA_ "VFrameFormat" BO_ 2566844672 3;
SG_MUL_VAL_ 256 Spare Page 3-6, 7-7;
'''


def _pages(name, *, log=None, **signals):
    """BusSignals with PAGES on a hub that does not run (frames through feed())."""
    hub = make_hub(name, start=False, signals=signals,
                   bus={"fd": True, "data_bitrate": 500000})
    sig = sg.BusSignals(hub, log=log)
    sig.attach_models([("pages.dbc", _db(PAGES))])
    assert sig.wait_loaded(15)
    return sig


def test_pages_of_a_multiplexed_message():
    sig = _pages("sig-edge-pages")

    def listed():
        (m,) = sig.snapshot()["messages"]
        return {s["name"]: (s["value"], s["ts"]) for s in m["signals"]}

    sig.feed([_frame(1, 0x100, bytes.fromhex("00740E1400000001"), 1000)])
    assert listed() == {"Page": (0, "1000"), "Cell1": (3.7, "1000"), "Temp1": (20, "1000"),
                        "Alive": (1, "1000")}, listed()
    sig.feed([_frame(2, 0x100, bytes.fromhex("01750E1500000002"), 2000)])
    # the page before keeps its values and their time
    assert listed() == {"Page": (1, "2000"), "Cell1": (3.7, "1000"), "Temp1": (20, "1000"),
                        "Cell2": (3.701, "2000"), "Temp2": (21, "2000"),
                        "Alive": (2, "2000")}, listed()
    print("snapshot: the latest value of every page of a multiplexed message  OK")


def test_values_choose_their_page():
    sig = _pages("sig-edge-choose")

    def sent(values, **kw):
        return sig.encode("Cells", values, **kw).data.hex()

    assert sent({"Cell2": 3.7}) == "01740e0000000000", sent({"Cell2": 3.7})
    assert sent({"Cell1": 3.7}) == "00740e0000000000" and sent({"Alive": 9})[-2:] == "09"
    assert sent({"Page": 1, "Cell2": 3.7}) == "01740e0000000000"
    assert sent({"Page": 5, "Spare": 1}) == "0500000100000000"
    for values, text in (
            ({"Page": 0, "Cell2": 3.7}, "signal Cell2 is only in the frame while Page has the "
                                        "raw value 1"),
            ({"Spare": 1}, "signal Spare is only in the frame while Page has the raw value 3-7"),
            ({"Cell1": 1, "Cell2": 1}, "signals Cell1 and Cell2 are never in the same frame")):
        _err(lambda v=values: sig.encode("Cells", v), sg.SignalsError, "bad-value", text)
    assert sent({"Page": 0, "Cell2": 3.7}, strict=False) == "0000000000000000"
    # base last: the page chosen goes on from what the bus last carried on it
    sig.feed([_frame(1, 0x100, bytes.fromhex("01750E1500000002")),
              _frame(2, 0x100, bytes.fromhex("00740E1400000003"))])
    assert sent({"Cell2": 3.8}, base="last") == "01d80e1500000003"
    assert sent({"Alive": 4}, base="last") == "00740e1400000004"
    print("sending: a value chooses its multiplexer's page, or the refusal says what it "
          "needs  OK")


def test_long_messages_are_can_fd():
    sig = _pages("sig-edge-fd")
    fd = sg.F_FD | sg.F_BRS
    for name, length, flags in (("Long", 32, fd), ("Nine", 12, fd), ("Cells", 8, 0),
                                ("Parts", 40, 0)):   # (J1939: by its transport protocol)
        req = sig.encode(name)
        assert (req.length, len(req.data), req.flags) == (length, length, flags), (name, req)
    if need("cantools", what="KCD and SYM messages longer than 8 bytes"):
        kcd = (b'<?xml version="1.0"?><NetworkDefinition xmlns="http://kayak.2codeornot2code.org'
               b'/1.0"><Document name="d"/><Bus name="B"><Message id="0x101" name="K" length="32">'
               b'<Signal name="S" offset="248" length="8"/></Message></Bus></NetworkDefinition>')
        sym = (b'FormatVersion=6.0 // x\r\nTitle="t"\r\n\r\n{SENDRECEIVE}\r\n\r\n[Y]\r\nID=102h\r\n'
               b'Type=FDStandard\r\nLen=32\r\nVar=S unsigned 248,8\r\n')
        sig.attach_models([("k.kcd", dbc.load(kcd, "kcd")), ("y.sym", dbc.load(sym, "sym"))])
        assert sig.wait_loaded(15)
        for name in ("K", "Y"):
            req = sig.encode(name, {"S": 7})
            assert (req.length, req.data[31], req.flags) == (32, 7, fd), (name, req)
    print("sending: messages longer than 8 bytes as CAN FD without a word of the database, "
          "J1939 ones as they are  OK")


def test_one_message_that_fails():
    log, catch = _logger("test_can_signals_edge.fails")
    sig = _pages("sig-edge-fails", log=log, sample_ms=0)
    got = []
    sig.add_listener(got.extend)
    cells = [_frame(i, 0x100, bytes([0, i, 0, 0, 0, 0, 0, i]), 1000 * i) for i in range(1, 6)]
    # a value past a float's range: infinite, null in JSON, no history; the others go on
    sig.feed([*cells[:2], _frame(9, 0x103, b"\xff" * 8, 9), *cells[2:4]])
    assert len(got) == 5 and sig.value("Cells", "Alive")["value"] == 4, len(got)
    assert sig.value("Huge", "H")["raw"] == 255
    json.dumps(sig.snapshot(), allow_nan=False)
    # one whose decoding raises: no values, logged once, the others of the chunk decoded
    real = sg.unpack

    def broken(m, data):
        if m.name == "Huge":
            raise ArithmeticError("no value")
        return real(m, data)
    sg.unpack = broken
    try:
        sig.feed([_frame(10, 0x103, b"\x01" * 8, 10), _frame(11, 0x103, b"\x02" * 8, 11), cells[4]])
    finally:
        sg.unpack = real
    assert len(got) == 8 and sig.value("Cells", "Alive")["value"] == 5, len(got)
    assert catch.messages() == ["CAN bus sig-edge-fails: message Huge could not be decoded"], \
        catch.messages()
    print("decoding: a value past a float's range and a message that fails cost no other  OK")


def test_history_length_live():
    sig = _pages("sig-edge-history", sample_ms=0, history=20)

    def feed(first, n):
        sig.feed([_frame(i, 0x100, bytes([0, i % 256, 0, 0, 0, 0, 0, i % 256]), i * 1000)
                  for i in range(first, first + n)])
        return sig.history("Cells", "Alive")["values"]

    assert feed(1, 50) == list(range(31, 51))
    sig.configure(bus_config("sig-edge-history", signals={"sample_ms": 0, "history": 60}))
    assert feed(51, 20) == list(range(31, 71)), "the values there are kept"
    assert feed(71, 100) == list(range(111, 171)), "60 now"
    sig.configure(bus_config("sig-edge-history", signals={"sample_ms": 0, "history": 15}))
    assert feed(171, 1) == list(range(157, 172)), "the newest 15"
    assert feed(172, 5) == list(range(162, 177))
    # a signal first seen after the change
    sig.feed([_frame(i, 0x101, bytes(31) + bytes([i]), i * 1000) for i in range(1, 60)])
    assert len(sig.history("Long", "Tail")["values"]) == 15
    print("history: signals.history changed live, the newest values kept  OK")


def test_last_data_while_decoding():
    sig = _pages("sig-edge-lock")
    data = bytes.fromhex("00740E1400000003")
    sig.feed([_frame(1, 0x100, data)])
    got = []
    with sig._lock:              # (the decoder in the middle of a chunk)
        t = threading.Thread(target=lambda: got.append(
            (sig.last_data("Cells"), sig.encode("Cells", {"Alive": 7}, base="last").data)),
            daemon=True)
        t.start()
        t.join(10)
        assert got == [(data, data[:7] + b"\x07")], ("waited for the decoder", got)
    print("sending from the last frame does not wait for the decoder  OK")


def test_many_nodes():
    base = _db(PAGES).to_dict()
    msg = {**base["messages"][0], "signals": []}
    names = [f"N{i}" for i in range(20000)]

    def index(n):
        db = dbc.Database.from_dict({**base, "nodes": names[:2], "messages": [
            {**msg, "name": f"M{i}", "frame_id": i, "extended": True,
             "senders": ["Vector__XXX", *names[i * 200:(i + 1) * 200]]} for i in range(n // 200)]})
        t = time.process_time()
        made = sg.SignalIndex([("many.dbc", db)])
        return made, time.process_time() - t
    made, _cpu = index(4000)
    assert made.nodes == names[:4000] and made.warnings == [], made.warnings
    made, cpu = index(20000)
    assert made.nodes == names[:sg.NODES_MAX] and made.warnings == [
        "the databases name 20000 nodes; the first 4096 can be simulated"], made.warnings
    assert cpu < 1, cpu          # (looked up in a list: over 5 s)
    print("index: 20000 node names in well under a second, 4096 of them kept  OK")


# ------------------------------------------------------------------------ the store
def test_store_refuses_a_file_without_messages():
    with tempfile.TemporaryDirectory(prefix="s2n_can_sig_none_") as d:
        store = sg.DatabaseStore(d)
        store.put("a.dbc", PAGES.encode())
        for data in (b"<!DOCTYPE html>\n<html><body>engine.dbc</body></html>\n", b"hello\n",
                     b'{"a": 1}', b"\x89PNG\r\n\x1a\n" + bytes(64), b'VERSION ""\nBU_: ECU\n'):
            _err(lambda x=data: store.put("a.dbc", x), sg.SignalsError, "bad-database",
                 "a.dbc: no message (BO_) found in it")
        assert len(store.load("a.dbc").messages) == 5, "the file there stays"
        # one stored before is loaded as it was
        with open(store.path("old.dbc"), "wb") as f:
            f.write(b'VERSION ""\n')
        assert store.load("old.dbc").messages == []
    print("store: a file in which no message is found is refused, the one there stays  OK")


def test_store_that_can_not_write():
    with tempfile.TemporaryDirectory(prefix="s2n_can_sig_full_") as d:
        log, catch = _logger("test_can_signals_edge.store")
        store = sg.DatabaseStore(d, log=log)
        store.put("a.dbc", PAGES.encode())
        newer = PAGES.replace('"pages"', '"newer"').encode()
        real = sg.replace_when_free

        def refuse(what):
            def replace(src, dst):
                if dst.endswith(what):
                    raise PermissionError(13, "in use")
                real(src, dst)
            return replace
        try:
            sg.replace_when_free = refuse("a.dbc")
            _err(lambda: store.put("a.dbc", newer), sg.SignalsError, "save-failed",
                 "the database file a.dbc could not be stored: in use")
            assert sorted(os.listdir(d)) == [".models", "a.dbc"], os.listdir(d)
            assert store.load("a.dbc").version == "pages"
            # only the model can't be kept: the file is stored, and read again next time
            sg.replace_when_free = refuse(".json")
            assert store.put("a.dbc", newer).version == "newer"
            assert os.listdir(os.path.join(d, ".models")) == ["a.dbc.json"]
            assert store.load("a.dbc").version == "newer"
            assert any("its model could not be kept" in m for m in catch.messages(
                logging.WARNING)), catch.messages(logging.WARNING)
        finally:
            sg.replace_when_free = real
        assert store.load("a.dbc").version == "newer"
    print("store: a file that can't be put in place leaves the old one and no .tmp; a model "
          "that can't be kept does not fail the upload  OK")


def test_models_of_another_reader():
    calls = []

    def loader(data, **kw):
        calls.append(kw["filename"])
        if fail:
            raise dbc.DbcError("refused now")
        return dbc.load(data, **kw)

    fail = False
    with tempfile.TemporaryDirectory(prefix="s2n_can_sig_reader_") as d:
        log, catch = _logger("test_can_signals_edge.reader")
        store = sg.DatabaseStore(d, loader=loader, log=log)
        store.put("a.dbc", PAGES.encode())
        model = os.path.join(d, ".models", "a.dbc.json")

        def age(**keys):
            """The model as an earlier reader left it (3.12 wrote no "reader")."""
            with open(model, encoding="utf-8") as f:
                saved = json.load(f)
            saved.pop("reader")
            saved["model"]["version"] = "misread"
            with open(model, "w", encoding="utf-8") as f:
                json.dump({**saved, **keys}, f)

        for keys in ({}, {"reader": "1"}):
            age(**keys)
            calls.clear()
            assert store.load("a.dbc").version == "pages" and calls == ["a.dbc"], (keys, calls)
            assert store.load("a.dbc").version == "pages" and calls == ["a.dbc"], "once"
        # this reader refuses the file: the bus goes on with the model it had
        age()
        fail = True
        assert store.load("a.dbc").version == "misread"
        assert "refused now" in catch.messages(logging.WARNING)[-1], catch.messages(0)
        with open(store.path("a.dbc"), "ab") as f:
            f.write(b"\n")
        _err(lambda: store.load("a.dbc"), sg.SignalsError, "bad-database", "refused now")
    print("store: a model made by another version of the reader is made anew, kept when the "
          "file is refused now  OK")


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
    test_store_refuses_a_file_without_messages()
    test_store_that_can_not_write()
    test_models_of_another_reader()
    test_pages_of_a_multiplexed_message()
    test_values_choose_their_page()
    test_long_messages_are_can_fd()
    test_one_message_that_fails()
    test_history_length_live()
    test_last_data_while_decoding()
    test_many_nodes()
    test_bus_without_a_folder()
    test_live_edges()
    test_queue_bounds_and_drain()
    print("\nPASS: CAN signals edges")


if __name__ == "__main__":
    main()
