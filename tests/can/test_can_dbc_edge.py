"""CAN databases (ser2netweb/can/decode/dbc.py, _dbcparse.py, _dbccantools.py): what the
parser process runs, checked in this process, and the edges of the model.

  * the DBC reader: statements it skips, warns about or refuses (messages that are no CAN
    identifier, Vector's independent signals, a second message or signal of a name, a
    scale of 0, signals that do not fit, floats of the wrong size, comments and attributes
    of every kind, long names, BO_TX_BU_, SG_MUL_VAL_ ranges merged, a multiplexer the
    message lacks), numbers that are none, a statement that does not end, the limits on
    messages, signals and value descriptions; cp1252 and a BOM; the parser process and
    this process make the same model of the same file;
  * the parser process's protocol (serve / worker_main) run here, with the limits it would
    lower recorded instead of lowered: the request load() sends, the answers for a model,
    our errors, a MemoryError and anything else, broken requests; _limit itself in a
    child process (soft and hard limits, never raised, setrlimit without prlimit, no
    resource module);
  * a parser process that cannot start, ends with an error status (its last stderr line),
    answers nothing readable or no model, or grows past its memory limit (the memory
    watch, psutil) gives a DbcError, never another exception;
  * cantools formats in this process (SKIP without cantools): KCD warnings and limits,
    the checks before cantools sees a file, the helpers that read its values;
  * the model: what no parser of ours makes is refused; decode / encode at the edges;
  * seeded fuzz: mutated DBC files parse or fail with DbcSyntaxError, their models load
    or fail with DbcError, decoding never fails and encoding what was decoded gives the
    same values; mutated KCD files through serve always get an answer.

Starts parser processes (no sockets). Run: python3 tests/can/test_can_dbc_edge.py
"""
from __future__ import annotations

import io
import json
import math
import os
import random
import re
import signal
import struct
import subprocess
import sys
import textwrap
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from tests._optional import need

from ser2netweb import workerproc
from ser2netweb.can.decode import _dbcparse, dbc
from ser2netweb.can.frame import Frame

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "can")
TEST_DBC = os.path.join(FIXTURES, "test.dbc")
HEADER = 'VERSION ""\n\nNS_ :\n\nBS_:\n\nBU_: ECU\n\n'
WORKERS = "tests.can.test_can_dbc_edge"

EDGE_DBC = r'''VERSION "edge 1"

NS_ :
	CM_
	BA_

BS_:

BU_: ECU1 ECU2

 SG_ Orphan : 0|8@1+ (1,0) [0|0] "" ECU2

BO_ 3221225472 VECTOR__INDEPENDENT_SIG_MSG: 0 Vector__XXX
 SG_ Free : 0|8@1+ (1,0) [0|0] "" ECU2

BO_ 2048 TooBigStd: 8 ECU1
 SG_ Lost : 0|8@1+ (1,0) [0|0] "" ECU2

BO_ 1610612737 Reserved: 8 ECU1

BO_ 256 First: 8 ECU1
 SG_ Old : 0|8@1+ (1,0) [0|0] "" ECU2

BO_ 256 Second: 8 Vector__XXX
 SG_ ZeroScale : 0|8@1+ (0,5) [0|0] "" ECU2
 SG_ Wide : 56|16@1+ (1,0) [0|0] "" ECU2
 SG_ Half : 8|16@1- (1,0) [0|0] "" ECU2
 SG_ Dup : 24|8@1+ (1,0) [0|0] "" ECU2
 SG_ Dup : 32|8@1+ (1,0) [0|0] "" ECU2
 SG_ Ranged : 40|8@1+ (1,0) [1e999|-5] "" ECU2

BO_ 512 Mux: 8 ECU1
 SG_ Sel M : 0|8@1+ (1,0) [0|0] "" ECU2
 SG_ A m1 : 8|8@1+ (1,0) [0|0] "" ECU2
 SG_ B m2 : 8|8@1+ (1,0) [0|0] "" ECU2

BO_ 513 Ext: 8 ECU1
 SG_ S0 M : 0|4@1+ (1,0) [0|0] "" ECU2
 SG_ S1 M : 4|4@1+ (1,0) [0|0] "" ECU2
 SG_ X : 8|8@1+ (1,0) [0|0] "" ECU2
 SG_ Y : 16|8@1+ (1,0) [0|0] "" ECU2

BO_TX_BU_ 512 : ECU2,ECU1,Vector__XXX;

CM_ EV_ SomeVar "env comment";
CM_ garbage here;
CM_ "database
comment";
BA_DEF_DEF_REL_ "x" 0;
BA_DEF_REL_ BU_SG_REL_ "y" INT 0 1;
BA_DEF_SGTYPE_ "z" INT 0 1;
BA_REL_ "y" BU_SG_REL_ ECU1 SG_ 256 Dup 1;
BA_SGTYPE_ "z" SGTYPE_ T 1;
BA_ broken;
BA_ "NodeAttr" BU_ ECU1 5;
BA_ "EvAttr" EV_ SomeVar 1;
BA_ "BusType" "CAN FD";
BA_DEF_  "ProtocolType" ENUM "StandardCAN","J1939";
BA_ "ProtocolType" 1;
BA_ "VFrameFormat" BO_ 512 StandardCAN_FD;
BA_ "SystemMessageLongSymbol" BO_ 512 "Multiplexed_Message_With_A_Long_Name";
BA_ "GenSigStartValue" SG_ 256 Dup 1e999;
BA_ "SystemSignalLongSymbol" SG_ 256 Ranged "Ranged_With_A_Long_Name";
VAL_TABLE_ Gears 0 "N" 1 "D" ;
VAL_ SomeVar 0 "off" 1 "on" ;
SIG_VALTYPE_ 256 Half : 1;
SG_MUL_VAL_ broken;
SG_MUL_VAL_ 512 A Sel 3-4, 4-6, 10-10;
SG_MUL_VAL_ 513 X S0 1-1;
SG_MUL_VAL_ 513 Y Missing 0-0;
FOO_ one;
FOO_ two;
EV_ SomeVar: 0 [0|1] "" 0 1 DUMMY_NODE_VECTOR0 Vector__XXX;
'''

EDGE_KCD = '''<?xml version="1.0" encoding="UTF-8"?>
<NetworkDefinition xmlns="http://kayak.2codeornot2code.org/1.0">
  <Document name="edge" version="2.5"/>
  <Node id="1" name="ECU1"/>
  <Node id="2" name="ECU2"/>
  <Bus name="Bus1">
    <Message id="0x1FFFFFF" format="extended" name="Ext" length="8" interval="0">
      <Notes>message note</Notes>
      <Producer><NodeRef id="2"/></Producer>
      <Signal name="Wide" offset="0" length="8"><Notes>sig note</Notes>
        <Value type="unsigned" slope="2" intercept="1" min="1" max="511" unit="V"/></Signal>
      <Signal name="TooFar" offset="60" length="16"/>
      <Signal name="F" offset="32" length="32"><Value type="single"/></Signal>
    </Message>
    <Message id="0x100" name="TooLong" length="100">
      <Signal name="X" offset="0" length="8"/>
    </Message>
    <Message id="0x200" name="Mux" length="8" interval="20">
      <Multiplex name="Sel" offset="0" length="8">
        <MuxGroup count="1"><Signal name="A" offset="8" length="8"/></MuxGroup>
        <MuxGroup count="2"><Signal name="B" offset="8" length="16"/></MuxGroup>
      </Multiplex>
      <Signal name="State" offset="40" length="2">
        <LabelSet><Label name="Off" value="0"/><Label name="On" value="1"/>
          <Label name="Err" value="3"/></LabelSet>
      </Signal>
    </Message>
  </Bus>
</NetworkDefinition>
'''


def raises(exc: type[BaseException], fn, *fragments: str) -> str:
    """Run fn(); it must raise `exc` (exactly that class or a subclass) whose text holds
    every fragment; returns the text."""
    try:
        fn()
    except exc as e:
        for frag in fragments:
            assert frag in str(e), (frag, str(e))
        return str(e)
    raise AssertionError(f"no {exc.__name__}: {fragments}")


def parse(text: str | bytes, fmt: str = "dbc", **limits: int) -> dict:
    data = text.encode() if isinstance(text, str) else text
    return dbc.parse_here(data, fmt, dbc.Limits(**limits))  # type: ignore[arg-type]


def request(data: bytes, fmt: str = "dbc", lim: dbc.Limits | None = None, *,
            size: int | None = None) -> bytes:
    """A parser process's input, as serve() documents it: u32 length, JSON header, file."""
    lim = lim or dbc.Limits()
    head = json.dumps({"format": fmt, "size": len(data) if size is None else size,
                       "cpu_seconds": lim.cpu_seconds, "memory_mb": lim.memory_mb,
                       "max_messages": lim.max_messages, "max_signals": lim.max_signals,
                       "max_choices": lim.max_choices}).encode()
    return struct.pack(">I", len(head)) + head + data


def serve_here(parse_fn, payload: bytes, *, main: bool = False) -> tuple[int, dict | None, list]:
    """dbc.serve(parse_fn) (or worker_main) in this process: stdin / stdout swapped for
    buffers, the process limits it lowers recorded instead (lowering them here would
    cripple the test process), the signal handlers it changes put back. Returns (exit
    code, the answer or None, the recorded limits)."""
    calls: list[tuple[str, int, int]] = []
    out = io.BytesIO()
    saved = dbc._limit, sys.stdin, sys.stdout
    handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    dbc._limit = lambda kind, value, hard_extra=0: calls.append((kind, value, hard_extra)) or True
    sys.stdin = types.SimpleNamespace(buffer=io.BytesIO(payload))   # type: ignore[assignment]
    sys.stdout = types.SimpleNamespace(buffer=out)                   # type: ignore[assignment]
    try:
        code = dbc.worker_main() if main else dbc.serve(parse_fn)
    finally:
        dbc._limit, sys.stdin, sys.stdout = saved
        for s, h in handlers.items():
            signal.signal(s, h)
    raw = out.getvalue()
    return code, (json.loads(raw) if raw else None), calls


# ------------------------------------------------------------------ worker stand-ins
# targets of dbc.load(..., _target=f"{WORKERS}:<name>"): parser processes that misbehave
def _read_request() -> bytes:
    return sys.stdin.buffer.read()


def worker_echo() -> int:
    """Answers a model whose warnings are the request it got, in hex."""
    hexed = _read_request().hex()
    pieces = [hexed[i:i + 900] for i in range(0, len(hexed), 900)]
    sys.stdout.buffer.write(json.dumps({"ok": True, "db": {"messages": [], "warnings": pieces}}).encode())
    return 0


def worker_exit3() -> int:
    _read_request()
    sys.stderr.write("Traceback (most recent call last):\nRuntimeError: the parser broke\n")
    return 3


def worker_silent() -> int:
    _read_request()
    return 0


def worker_garbage() -> int:
    _read_request()
    sys.stdout.buffer.write(b"this is no JSON")
    return 0


def worker_no_model() -> int:
    _read_request()
    sys.stdout.buffer.write(json.dumps({"ok": True, "db": [1, 2]}).encode())
    return 0


def worker_no_error() -> int:
    _read_request()
    sys.stdout.buffer.write(json.dumps({"ok": False}).encode())
    return 0


def worker_list() -> int:
    _read_request()
    sys.stdout.buffer.write(b"[1, 2, 3]")
    return 0


def worker_grow() -> int:
    """No process limits (it does not run serve): only the memory watch can stop it."""
    _read_request()
    chunks = [b"\x01" * (8 << 20) for _ in range(20)]     # 160 MB, every page touched
    time.sleep(60)
    return len(chunks)


# ------------------------------------------------------------------ the DBC reader
def test_dbc_reader_skips_warns_and_keeps():
    model = parse(EDGE_DBC)
    assert (model["version"], model["nodes"], model["protocol"], model["bus_type"]) == \
        ("edge 1", ["ECU1", "ECU2"], "j1939", "CAN FD"), model
    assert model["comment"] == "database\ncomment", model["comment"]
    w = model["warnings"]
    for line, text in ((11, "a signal outside any message"),
                       (16, "message TooBigStd has the identifier 2048, which is no CAN identifier"),
                       (19, "message Reserved has the identifier 1610612737"),
                       (24, "a second message with the identifier 256 (Second); the later one counts"),
                       (25, "signal ZeroScale has the scale 0; 1 is used"),
                       (46, "a comment this reader does not understand"),
                       (54, "an attribute this reader does not understand"),
                       (67, "a multiplexer value line this reader does not understand"),
                       (71, "FOO_ is not a DBC keyword this reader knows"),
                       (26, "signal Wide does not fit in message Second (8 bytes)"),
                       (27, "signal Half is a float of 16 bits"),
                       (29, "a second signal Dup in message Second")):
        assert any(x.startswith(f"line {line}: {text}") for x in w), (line, text, w)
    assert sum("FOO_" in x for x in w) == 1, w          # an unknown keyword is named once
    assert w[-1] == ("signal Y of message Ext is multiplexed by Missing, which the message "
                     "does not have; it is always decoded"), w
    assert len(w) == 13, w
    msgs = {m["name"]: m for m in model["messages"]}
    long_mux = "Multiplexed_Message_With_A_Long_Name"
    # the independent signals, the bad identifiers and the first message of id 256 are gone
    assert list(msgs) == ["Second", long_mux, "Ext"], list(msgs)
    second = msgs["Second"]
    assert second["senders"] == [] and [s["name"] for s in second["signals"]] == \
        ["ZeroScale", "Dup", "Ranged_With_A_Long_Name"]
    sigs = {s["name"]: s for s in second["signals"]}
    assert sigs["ZeroScale"]["scale"] == 1 and sigs["ZeroScale"]["offset"] == 5
    assert sigs["Dup"]["start"] == 24 and sigs["Dup"]["initial"] is None    # 1e999 is no start value
    assert (sigs["Ranged_With_A_Long_Name"]["minimum"], sigs["Ranged_With_A_Long_Name"]["maximum"]) == \
        (None, -5)
    mux = msgs[long_mux]
    # unquoted enum name for VFrameFormat; BO_TX_BU_ senders without Vector__XXX or doubles
    assert mux["fd"] and mux["senders"] == ["ECU1", "ECU2"] and mux["protocol"] == "", mux
    by = {s["name"]: s for s in mux["signals"]}
    assert by["Sel"]["is_multiplexer"] and by["A"]["multiplexer_signal"] == "Sel"
    assert by["A"]["multiplexer_ids"] == [[1, 1], [3, 6], [10, 10]], by["A"]   # m1 + 3-4, 4-6 merged
    assert by["B"]["multiplexer_ids"] == [[2, 2]]
    ext = {s["name"]: s for s in msgs["Ext"]["signals"]}
    # two multiplexers: SG_MUL_VAL_ alone says who selects what; a missing one selects nothing
    assert (ext["X"]["multiplexer_signal"], ext["X"]["multiplexer_ids"]) == ("S0", [[1, 1]])
    assert (ext["Y"]["multiplexer_signal"], ext["Y"]["multiplexer_ids"]) == (None, None)
    db = dbc.Database.from_dict(model)
    m = db.message(long_mux)
    assert dbc.decode_message(m, bytes([4, 9, 0, 0, 0, 0, 0, 0])) == {"Sel": 4, "A": 9}
    assert dbc.decode_message(m, bytes([7, 9, 0, 0, 0, 0, 0, 0])) == {"Sel": 7}
    assert dbc.decode_message(db.message("Ext"), bytes([0x21, 5, 6, 0, 0, 0, 0, 0])) == \
        {"S0": 1, "S1": 2, "X": 5, "Y": 6}
    print("DBC reader: skipped statements, 13 warnings with their lines, long names, senders, "
          "unquoted enum values, merged multiplexer ranges, a missing multiplexer  OK")


def test_dbc_reader_refuses():
    sg = 'BO_ 100 M: 8 ECU\n SG_ S : 0|8@1+ ({scale},0) [0|0] "" ECU\n'
    raises(_dbcparse.DbcSyntaxError, lambda: parse(HEADER + sg.format(scale="abc")),
           "line 10: scale 'abc' is not a number")
    raises(_dbcparse.DbcSyntaxError, lambda: parse(HEADER + sg.format(scale="1" * 70)),
           "scale 11111111111111111111... is not a number")
    raises(_dbcparse.DbcSyntaxError, lambda: parse(HEADER + "BO_ 100 M 8 ECU\n"),
           "line 9: a message (BO_) line this reader does not understand")
    raises(_dbcparse.DbcSyntaxError, lambda: parse(HEADER + "BO_ 100 M: 8 ECU\n SG_ S : 0|8@1+\n"),
           "line 10: a signal (SG_) line this reader does not understand")
    raises(_dbcparse.DbcSyntaxError,
           lambda: parse(HEADER + 'BO_ 100 M: 8 ECU\n SG_ S : 0|0@1+ (1,0) [0|0] "" E\n'),
           "signal S is 0 bits long; at most 64")
    raises(_dbcparse.DbcSyntaxError,
           lambda: parse(HEADER + 'BO_ 100 M: 8 ECU\n SG_ S M : 0|8@1+ (1,0) [0|0] "" E\n'
                         ' SG_ T m1 : 8|8@1+ (1,0) [0|0] "" E\nSG_MUL_VAL_ 100 T S 5-3;\n'),
           "the multiplexer range 5-3 is impossible")
    # a string that never closes: the statement is joined over 100000 lines, then refused
    t0 = time.monotonic()
    raises(_dbcparse.DbcSyntaxError, lambda: parse(HEADER + 'CM_ "open\n' + "x\n" * 100_001),
           "line 9: a statement that does not end")
    assert time.monotonic() - t0 < 10
    # the limits the parser process gets
    two = HEADER + "".join(f'BO_ {i} M{i}: 8 ECU\n SG_ S{i} : 0|8@1+ (1,0) [0|0] "" E\n' for i in range(2))
    raises(_dbcparse.DbcSyntaxError, lambda: parse(two, max_messages=1), "more than 1 messages")
    assert len(parse(two + "BO_ 1 Again: 8 ECU\n", max_messages=2)["messages"]) == 2  # a second id 1: no new one
    raises(_dbcparse.DbcSyntaxError, lambda: parse(two, max_signals=1), "more than 1 signals")
    vals = two + 'VAL_ 0 S0 0 "a" 1 "b" ;\nVAL_ 1 S1 0 "c" ;\n'
    raises(_dbcparse.DbcSyntaxError, lambda: parse(vals, max_choices=2), "more than 2 value descriptions")
    assert parse(vals, max_choices=3)["messages"][1]["signals"][0]["choices"] == {"0": "c"}
    # every warning counted, at most 200 kept
    many = HEADER + "".join(f"UNKNOWN{i}_ x\n" for i in range(250))
    assert len(parse(many)["warnings"]) == _dbcparse.MAX_WARNINGS == 200
    print("DBC reader refuses: numbers that are none, broken BO_ / SG_ lines, 0-bit signals, "
          "impossible multiplexer ranges, an unending statement, message / signal / value "
          "limits; 200 warnings at most  OK")


def test_values_the_model_would_refuse():
    """What the parser reads that the model check refuses (a scale or offset that is NaN or
    infinite, a cycle time past 2**31 ms) is left out with a warning naming the line, as
    other values it can't use: the file loads (here and through the parser process)."""
    text = ('VERSION ""\n\nBU_: ECU\n\n'
            'BO_ 100 M: 8 ECU\n'
            ' SG_ S : 0|8@1+ (nan,inf) [0|0] "" ECU\n'
            ' SG_ T : 8|8@1+ (1e999,-nan) [0|0] "" ECU\n'
            ' SG_ U : 16|8@1+ (-inf,2) [0|0] "" ECU\n'
            'BO_ 101 N: 8 ECU\n SG_ V : 0|8@1+ (0.5,1) [0|0] "" ECU\n'
            'BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\n'
            'BA_ "GenMsgCycleTime" BO_ 100 4294967295;\n'
            'BA_ "GenMsgCycleTime" BO_ 101 2147483648;\n')
    model = parse(text)
    assert model["warnings"] == [
        "line 6: signal S has the scale nan; 1 is used",
        "line 6: signal S has the offset inf; 0 is used",
        "line 7: signal T has the scale 1e999; 1 is used",
        "line 7: signal T has the offset -nan; 0 is used",
        "line 8: signal U has the scale -inf; 1 is used",
        "line 5: message M has the cycle time 4294967295 ms; left out"], model["warnings"]
    db = dbc.Database.from_dict(model)
    m, n = db.messages
    assert [(x.name, x.scale, x.offset) for x in m.signals] == [("S", 1, 0), ("T", 1, 0),
                                                                 ("U", 1, 2)]
    assert m.cycle_time is None and n.cycle_time == 1 << 31, "2**31 ms is the most kept"
    assert dbc.decode_message(m, bytes([7, 8, 9, 0, 0, 0, 0, 0])) == {"S": 7, "T": 8, "U": 11}
    assert dbc.load(text.encode(), "dbc").to_dict() == db.to_dict(), "the process agrees"
    if not need("cantools", what="a KCD cycle time past 2**31 ms through cantools"):
        return
    kcd = EDGE_KCD.replace('interval="20"', 'interval="4294967295"')
    model = parse(kcd, "kcd")
    assert "message Mux has the cycle time 4294967295 ms; left out" in model["warnings"], \
        model["warnings"]
    assert dbc.Database.from_dict(model).message("Mux").cycle_time is None
    assert not any("CAN buses" in w for w in model["warnings"])
    two = EDGE_KCD.replace("</NetworkDefinition>", '<Bus name="Body"><Message id="0x100" '
                           'name="Doors" length="8"><Signal name="D" offset="0" length="8"/>'
                           '</Message></Bus></NetworkDefinition>')
    warnings = parse(two, "kcd")["warnings"]
    assert any(w.startswith("the file describes 2 CAN buses (Body, Bus1)") for w in warnings), \
        warnings
    print("values the model would refuse: NaN / infinite scales and offsets, cycle times past "
          "2**31 ms left out with their lines (DBC; KCD through cantools); the file loads  OK")


VARIANT = """VERSION ""

NS_ :
{ns}
BS_:

BU_: ECU GW
{bu}
BO_ 256 Short: 8 ECU
 SG_ F : 0|32@1- (1,0) {range} "" GW
 SG_ State : 32|8@1+ (1,0) [0|0] "" GW

BO_ 512 Long: 32 ECU
 SG_ X : 0|8@1+ (1,0) [0|255] "" GW

BO_ 2566844672 CCVS1: 8 ECU
 SG_ Eng : 0|16@1+ (0.125,0) [0|0] "rpm" GW

{more}
"""


def _variant(more: str = "", **kw: str) -> dict:
    parts = {"ns": "\tNS_DESC_\n\tCM_", "bu": "", "range": "[0|0]", "more": more, **kw}
    return parse(VARIANT.format(**parts))


def test_dbc_lists_not_indented():
    """The NS_ symbols at the start of the line are no statements (the messages after them
    were joined to a CM_ that never ended); the node list may go on in the next lines."""
    want = _variant()
    assert [m["name"] for m in want["messages"]] == ["Short", "Long", "CCVS1"]
    got = _variant(ns="NS_DESC_\nCM_\nBA_DEF_\nBA_\nVAL_\n\nSG_MUL_VAL_\n")
    assert got == want, ([m["name"] for m in got["messages"]], got["warnings"])
    for more_nodes in ("\tDIAG  TOOL", "DIAG\nTOOL"):
        got = _variant(bu=more_nodes)
        assert got["nodes"] == ["ECU", "GW", "DIAG", "TOOL"] and not got["warnings"], got["nodes"]
    print("DBC lists: NS_ symbols that are not indented, a node list over several lines  OK")


def test_dbc_strings_ending_in_a_backslash():
    """A string whose last character is a backslash (a path, a Shift-JIS character) ends at its
    closing quote: the statements after it are read."""
    rest = ('BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\nBA_ "GenMsgCycleTime" BO_ 256 100;\n'
            'VAL_ 256 State 0 "Off" 1 "On" ;\nSIG_VALTYPE_ 256 F : 1;\n')

    def check(model: dict, comment: str, choices: dict[str, str]) -> None:
        m = model["messages"][0]
        f, state = m["signals"]
        assert f["float"] and state["choices"] == choices and m["cycle_time"] == 100, \
            (f["float"], state["choices"], m["cycle_time"], model["warnings"])
        assert state["comment"] == comment and model["warnings"] == [], \
            (state["comment"], model["warnings"])

    on = {"0": "Off", "1": "On"}
    check(_variant('CM_ SG_ 256 State "see \\\\server\\share\\";\n' + rest),
          "see \\\\server\\share\\", on)
    check(_variant('CM_ SG_ 256 State "two\nlines\\" ;\n\n' + rest), "two\nlines\\", on)
    # a quote written \" stays one, also at the end of a line that is not the string's last
    check(_variant('CM_ SG_ 256 State "a \\"b\\";\nc";\n' + rest), 'a "b";\nc', on)
    # Shift-JIS: the last byte of this word is 0x5C (it is read as cp1252, but read)
    word = "\u6a5f\u80fd"
    text = VARIANT.format(ns="", bu="", range="[0|0]", more='CM_ SG_ 256 State "%";\n' + rest)
    raw = text.encode().replace(b"%", word.encode("cp932"))
    assert word.encode("cp932").endswith(b"\\")
    check(parse(raw), word.encode("cp932").decode("cp1252", "replace"), on)
    # value names that end in one
    check(_variant('CM_ SG_ 256 State "c";\n' + rest.replace('"Off"', '"Off\\"')), "c",
          {"0": "Off\\", "1": "On"})
    check(_variant('CM_ SG_ 256 State "c";\n' + rest.replace('"Off"', '"Off\\"').replace(
        '"On"', '"On\\"')), "c", {"0": "Off\\", "1": "On\\"})
    print("DBC strings: a backslash before the closing quote (comments, Shift-JIS, value "
          "names) does not swallow what follows  OK")


def test_dbc_attribute_forms():
    """VFrameFormat as a number without its list, a cycle time as a FLOAT, "no range" as
    0.0, a start value a 32-bit float can't hold."""
    frame = 'BA_DEF_ BO_ "VFrameFormat" INT 0 15;\n'
    ids = "BA_ \"VFrameFormat\" BO_ 512 14;\nBA_ \"VFrameFormat\" BO_ 2566844672 3;\n"
    for text in (frame + ids, ids, frame + ids.replace("14;", "14.0;")):
        got = {m["name"]: (m["fd"], m["protocol"]) for m in _variant(text)["messages"]}
        assert got == {"Short": (False, ""), "Long": (True, ""), "CCVS1": (False, "j1939")}, got
    got = {m["name"]: m["fd"] for m in _variant(frame + 'BA_DEF_DEF_ "VFrameFormat" 14;\n')[
        "messages"]}
    assert got["Short"] and got["Long"], ("the default counts", got)
    assert not any(m["fd"] or m["protocol"] for m in _variant(
        ids.replace("14;", "99;").replace(" 3;", " 1e999;"))["messages"])

    cycle = 'BA_DEF_ BO_ "GenMsgCycleTime" FLOAT 0 60000;\nBA_DEF_DEF_ "GenMsgCycleTime" 0.0;\n'
    for given, want in (("100.0", 100), ("20", 20), ("0.4", 1), ("99.6", 100), ('"50"', 50),
                        ("0.0", None), ("0", None)):
        model = _variant(cycle + f'BA_ "GenMsgCycleTime" BO_ 256 {given};\n')
        assert [m["cycle_time"] for m in model["messages"]] == [want, None, None], (given, model)
        assert model["warnings"] == [], (given, model["warnings"])
    for given, said in (("-5", "'-5'"), ('"fast"', "'fast'"), ("1e999", "'inf'")):
        model = _variant(cycle + f'BA_ "GenMsgCycleTime" BO_ 256 {given};\n')
        assert model["messages"][0]["cycle_time"] is None and model["warnings"][0].endswith(
            f"message Short has the cycle time {said}, which is no number of ms; left out"), \
            (given, model["warnings"])

    for text, want in (("[0.0|0.0]", (None, None)), ("[0|0.0]", (None, None)),
                       ("[0|0.5]", (0, 0.5)), ("[-1|0]", (-1, 0)), ("[5|5]", (5, 5))):
        sig = _variant(range=text)["messages"][0]["signals"][0]
        assert (sig["minimum"], sig["maximum"]) == want, (text, sig["minimum"], sig["maximum"])

    model = _variant('SIG_VALTYPE_ 256 F : 1;\nBA_ "GenSigStartValue" SG_ 256 F 1E+40;\n')
    db = dbc.Database.from_dict(model)
    assert db.message("Short").signal("F").initial is None
    assert db.warnings == ["signal F of message Short has the start value 1e+40, which does not "
                           "fit in a 32-bit float; left out"], db.warnings
    assert dbc.Database.from_dict(db.to_dict()).warnings == db.warnings, "said once"
    dbc.encode(db, "Short", {}, strict=False)
    print("DBC attributes: VFrameFormat as a number, FLOAT cycle times, [0.0|0.0], a start "
          "value past a 32-bit float  OK")


def test_dbc_text_encodings():
    cp = HEADER.encode() + (b'BO_ 100 M: 8 ECU\n SG_ T : 0|8@1+ (1,0) [0|0] "\xb0C" ECU\n'
                            b'CM_ BO_ 100 "M\xfcller";\n')
    m = parse(cp)["messages"][0]
    assert (m["signals"][0]["unit"], m["comment"]) == ("\u00b0C", "M\u00fcller"), m
    bom = b'\xef\xbb\xbfVERSION "bom"\n\nBU_: ECU\n'      # UTF-8 with its BOM
    assert parse(bom)["version"] == "bom"
    for codec, mark in (("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")):
        wide = parse(mark + (HEADER + "BO_ 100 M: 8 ECU\n").encode(codec))
        assert [x["name"] for x in wide["messages"]] == ["M"], (codec, wide["warnings"])
    print("DBC text: UTF-8 and UTF-16 with a BOM, else cp1252 (a degree sign, an umlaut)  OK")


def test_process_and_here_agree():
    """The model of the parser process is the model this process makes of the same file."""
    here = dbc.Database.from_dict(parse(EDGE_DBC))
    there = dbc.load(EDGE_DBC.encode(), "dbc")
    assert there.to_dict() == here.to_dict()
    assert there.message(0x200).name == "Multiplexed_Message_With_A_Long_Name"
    raises(dbc.DbcError, lambda: dbc.load(b"x", "xml"), "unknown database format 'xml'", "dbc, arxml")
    print("the parser process and this process make the same model of a DBC; unknown "
          "formats are refused  OK")


# ------------------------------------------------------------------ the parser process
def test_serve_protocol():
    lim = dbc.Limits(cpu_seconds=7, memory_mb=300, max_messages=11, max_signals=22, max_choices=33)
    data = EDGE_DBC.encode()
    # what load() sends is what serve() reads
    sent = dbc.load(data, "dbc", limits=lim, _target=f"{WORKERS}:worker_echo")
    raw = bytes.fromhex("".join(sent.warnings))
    assert raw == request(data, "dbc", lim), raw[:200]
    (n,) = struct.unpack(">I", raw[:4])
    assert json.loads(raw[4:4 + n]) == {"format": "dbc", "size": len(data), "cpu_seconds": 7,
                                        "memory_mb": 300, "max_messages": 11, "max_signals": 22,
                                        "max_choices": 33}
    limits = [("RLIMIT_CPU", 7, 1), ("RLIMIT_AS", 300 << 20, 0), ("RLIMIT_FSIZE", 0, 0)]
    seen = []

    def parse_and_look(d: bytes, fmt: str, lm: dbc.Limits) -> dict:
        seen.append((signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM), fmt, lm))
        return dbc.parse_here(d, fmt, lm)

    code, answer, calls = serve_here(parse_and_look, raw)
    assert code == 0 and answer == {"ok": True, "db": parse(EDGE_DBC)} and calls == limits, (code, calls)
    assert seen[0][:3] == (signal.SIG_IGN, signal.SIG_IGN, "dbc") and seen[0][3].max_signals == 22, seen
    # worker_main is serve(parse_here); the limits of the header reach the parser
    code, answer, calls = serve_here(None, request(data, "dbc", dbc.Limits(max_messages=2)), main=True)
    assert code == 0 and answer == {"ok": False, "error": "more than 2 messages"}, answer
    # processor time 0 still sets a limit of a second
    code, answer, calls = serve_here(None, request(data, "dbc", dbc.Limits(cpu_seconds=0)), main=True)
    assert answer["ok"] and calls[0] == ("RLIMIT_CPU", 1, 1), calls
    # a file shorter than the header says: what came is parsed
    code, answer, _ = serve_here(None, request(b'VERSION "cut"', size=5000), main=True)
    assert code == 0 and answer["ok"] and answer["db"]["version"] == "cut", answer

    def fails(exc: BaseException):
        def fn(d: bytes, fmt: str, lm: dbc.Limits) -> dict:
            raise exc
        return fn

    code, answer, _ = serve_here(fails(MemoryError()), request(data, "dbc", dbc.Limits(memory_mb=77)))
    assert answer == {"ok": False, "error": "reading the database needed more than 77 MB of memory; "
                                            "it was stopped"}, answer
    code, answer, _ = serve_here(fails(KeyError("deep inside")), request(data, "kcd"))
    assert answer == {"ok": False, "error": "the KCD file could not be read: KeyError: 'deep inside'"}, answer
    code, answer, _ = serve_here(fails(RuntimeError("x" * 900)), request(data, "sym"))
    assert len(answer["error"]) == len("the SYM file could not be read: RuntimeError: ") + 500, answer
    # broken requests: no answer, exit status 2, no limits lowered for a broken header
    for payload in (b"", b"\x00\x00", struct.pack(">I", (1 << 16) + 1) + b"{}"):
        code, answer, calls = serve_here(dbc.parse_here, payload)
        assert (code, answer, calls) == (2, None, []), (payload, code, answer, calls)
    print("parser process protocol: the request load() sends, limits lowered first, answers "
          "for a model, our errors, MemoryError and anything else, short files, broken "
          "requests  OK")


def test_limit_in_a_child_process():
    """_limit lowers this process's limits: run it in a child (never here)."""
    code = textwrap.dedent(f"""
        import json, sys
        sys.path.insert(0, {ROOT!r})
        from ser2netweb.can.decode import dbc
        out = {{}}
        if sys.platform == "win32":
            out["win"] = dbc._limit("RLIMIT_CPU", 100, 1)
        else:
            import resource
            def now(kind):
                return list(resource.getrlimit(getattr(resource, kind)))
            out["before"] = now("RLIMIT_CPU")
            out["cpu"] = [dbc._limit("RLIMIT_CPU", 100, 1), now("RLIMIT_CPU")]
            out["raise"] = [dbc._limit("RLIMIT_CPU", 200, 1), now("RLIMIT_CPU")]
            out["fsize"] = [dbc._limit("RLIMIT_FSIZE", 1 << 30), now("RLIMIT_FSIZE")]
            out["bad"] = [dbc._limit("RLIMIT_CPU", -5), now("RLIMIT_CPU")]
            if hasattr(resource, "prlimit"):
                del resource.prlimit
                out["setrlimit"] = [dbc._limit("RLIMIT_CPU", 50, 1), now("RLIMIT_CPU")]
            sys.modules["resource"] = None
            out["no_resource"] = dbc._limit("RLIMIT_CPU", 40, 1)
        print(json.dumps(out))
    """)
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         cwd=ROOT, check=False)
    assert res.returncode == 0, (res.stdout, res.stderr)
    out = json.loads(res.stdout.strip().splitlines()[-1])
    if sys.platform == "win32":
        assert out == {"win": False}, out
        print("_limit: nothing to lower on Windows  OK")
        return
    import resource
    inf = resource.RLIM_INFINITY
    soft, hard = out["cpu"][1]
    assert out["cpu"][0] and soft <= 100 and hard <= 101, out
    if out["before"][1] == inf or out["before"][1] > 101:
        assert out["cpu"][1] == [100, 101], out
        # a hard limit is never raised: asking for more gives the hard limit as the soft one
        assert out["raise"] == [True, [101, 101]], out
        assert out["bad"] == [False, [101, 101]], out
    assert out["fsize"][0] and out["fsize"][1][0] <= 1 << 30, out
    if "setrlimit" in out:
        assert out["setrlimit"] == [True, [50, 51]], out
    assert out["no_resource"] is False, out
    print("_limit in a child: soft and hard limits lowered, never raised, refused values "
          "change nothing, setrlimit without prlimit, no resource module  OK")


def test_parser_process_failures():
    target = f"{WORKERS}:worker_"
    for name, fragment in (
            ("exit3", "the database parser stopped (exit status 3): RuntimeError: the parser broke"),
            ("garbage", "the database parser gave no readable answer"),
            ("no_model", "the database parser gave no model"),
            ("no_error", "the database could not be read"),
            ("list", "the database could not be read")):
        err = raises(dbc.DbcError, lambda n=name: dbc.load(b'VERSION ""', "dbc", _target=target + n),
                     fragment)
        if name == "exit3":
            assert err == fragment, err
    err = raises(dbc.DbcError, lambda: dbc.load(b'VERSION ""', "dbc", _target=target + "silent"))
    assert err == "the database parser stopped (exit status 0)", err
    # a Python that is not there
    saved = sys.executable
    sys.executable = os.path.join(ROOT, "no-such-folder", "python-that-is-not-there")
    try:
        raises(dbc.DbcError, lambda: dbc.load(b'VERSION ""', "dbc"),
               "the database parser could not be started: ")
    finally:
        sys.executable = saved
    print("parser process failures: an error status with its last stderr line, no answer, "
          "no model, no error text, a Python that cannot start: all DbcError  OK")


def test_memory_watch():
    if not need("psutil", what="the memory watch of the parser process"):
        return
    t0 = time.monotonic()
    raises(dbc.DbcError, lambda: dbc.load(b'VERSION ""', "dbc", limits=dbc.Limits(memory_mb=64, timeout=60),
                                          _target=f"{WORKERS}:worker_grow"),
           "reading the database needed more than 64 MB of memory; it was stopped")
    assert time.monotonic() - t0 < 30
    # a process already gone: nothing to watch
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    w = dbc._MemoryWatch(gone, 64)
    if sys.platform != "win32":       # (Windows keeps an ended process while a handle is open)
        assert w._ps is None
    w.stop()
    assert not w.killed
    # a process that ends while watched: the watch ends with it (POSIX), or when stopped
    short = workerproc.popen([sys.executable, "-c", "import sys; sys.stdin.read()"])
    w = dbc._MemoryWatch(short, 1024)
    short.communicate(b"", timeout=30)
    if sys.platform != "win32":
        w._thread.join(10)
        assert not w._thread.is_alive()
    w.stop()
    w._thread.join(10)
    assert not w._thread.is_alive() and not w.killed
    print("memory watch: a parser that grows past its limit is killed (DbcError), a process "
          "that is gone or ends is let be  OK")


# ------------------------------------------------------------------ cantools formats here
def test_cantools_formats_here():
    from ser2netweb.can.decode import _dbccantools as ct
    # the checks before cantools sees a file (they need no cantools)
    for text, fmt, frag in (
            ('<?xml version="1.0"?><!DOCTYPE x><AUTOSAR/>', "arxml", "XML DOCTYPE"),
            ('<NetworkDefinition><!ENTITY a "b"></NetworkDefinition>', "kcd", "XML ENTITY"),
            ("<AUTOSAR><BIT-POSITION>1048577</BIT-POSITION></AUTOSAR>", "arxml", "1048577"),
            ('<Signal name="s" offset="12345678" length="1"/>', "kcd", "12345678"),
            ("[M]\nLen=2000000\n", "sym", "2000000"),
            ("[M]\nVar=x unsigned 0,99999999\n", "sym", "99999999"),
            ("[M]\nSig=x unsigned 5000000\n", "sym", "5000000")):
        raises(_dbcparse.DbcSyntaxError, lambda t=text, f=fmt: ct.prescan(t, f), frag)
    ct.prescan("<AUTOSAR><FRAME-LENGTH>1048576</FRAME-LENGTH></AUTOSAR>", "arxml")   # the largest read
    ct.prescan("[M]\nVar=x unsigned 0000012,8\n", "sym")
    ct.prescan("<!DOCTYPE x>", "sym")                    # SYM is no XML
    # the values cantools gives, as the model takes them
    assert [ct._number(v) for v in (True, None, 7, 1.5, "2.5", "x", float("nan"), float("inf"),
                                    -float("inf"), [1])] == [None, None, 7, 1.5, 2.5, None, None, None,
                                                            None, None]
    assert ct._comment({"EN": "english", "DE": "deutsch"}) == "english"
    assert ct._comment({None: "plain", "FR": "fr"}) == "plain"
    assert ct._comment({"FR": "fran\u00e7ais"}) == "fran\u00e7ais" and ct._comment({}) == ""
    assert ct._comment(None) == "" and ct._comment("x" * 5000) == "x" * 4096
    if not need("cantools", what="KCD / ARXML / SYM through cantools in this process"):
        return
    model = parse(EDGE_KCD, "kcd")
    assert model["warnings"] == ["signal TooFar of message Ext does not fit in it; left out",
                                 "message TooLong is 100 bytes long; left out"], model["warnings"]
    assert (model["version"], model["nodes"]) == ("2.5", ["ECU1", "ECU2"])
    ext, mux = model["messages"]
    assert (ext["frame_id"], ext["extended"], ext["senders"], ext["comment"], ext["cycle_time"]) == \
        (0x1FFFFFF, True, ["ECU2"], "message note", None), ext
    wide, f = ext["signals"]
    assert (wide["scale"], wide["offset"], wide["minimum"], wide["maximum"], wide["unit"], wide["comment"]) == \
        (2, 1, 1, 511, "V", "sig note"), wide
    assert f["float"] and f["length"] == 32
    assert mux["cycle_time"] == 20
    sigs = {s["name"]: s for s in mux["signals"]}
    assert sigs["Sel"]["is_multiplexer"] and sigs["A"]["multiplexer_ids"] == [[1, 1]]
    assert sigs["B"]["multiplexer_signal"] == "Sel"
    assert sigs["State"]["choices"] == {"0": "Off", "1": "On", "3": "Err"}
    db = dbc.Database.from_dict(model)
    assert dbc.decode(db, Frame(1, 0, 0, 0x200, 0, 8, bytes([2, 0x34, 0x12, 0, 0, 1, 0, 0]), 0)) == \
        {"Sel": 2, "B": 0x1234, "State": "On"}
    raises(_dbcparse.DbcSyntaxError, lambda: parse(EDGE_KCD, "kcd", max_messages=1), "more than 1 messages")
    raises(_dbcparse.DbcSyntaxError, lambda: parse(EDGE_KCD, "kcd", max_signals=3), "more than 3 signals")
    raises(_dbcparse.DbcSyntaxError, lambda: parse(EDGE_KCD, "kcd", max_choices=2),
           "more than 2 value descriptions")
    # the parser process makes the same model
    assert dbc.load(EDGE_KCD.encode(), "kcd").to_dict() == db.to_dict()
    print("cantools formats here: the checks before cantools, its values and comments, KCD "
          "messages / signals left out, multiplexing, value names, limits; the process agrees  OK")


# ------------------------------------------------------------------ the model
def test_model_edges():
    good = dbc.Database.from_dict(parse(EDGE_DBC)).to_dict()

    def broken(change, fragment: str, **limits: int) -> None:
        d = json.loads(json.dumps(good))
        change(d)
        raises(dbc.DbcError, lambda: dbc.Database.from_dict(d, dbc.Limits(**limits)), fragment)

    first = lambda d: d["messages"][0]
    sig0 = lambda d: d["messages"][0]["signals"][0]
    broken(lambda d: first(d).update(name=5), "the database model is broken: TypeError: text expected, got int")
    broken(lambda d: sig0(d).update(minimum=float("nan")), "the database model is broken: ValueError: NaN")
    broken(lambda d: sig0(d).update(scale=True), "TypeError: number expected, got bool")
    broken(lambda d: sig0(d).update(float=True), "signal ZeroScale is a float of 8 bits")
    broken(lambda d: first(d).update(cycle_time=0), "a cycle time 0 (allowed 1..2147483648)")
    broken(lambda d: first(d).update(length=True), "a message length True")
    broken(lambda d: None, "a database of more than 2 signals is not loaded", max_signals=2)
    broken(lambda d: sig0(d).update(choices={"1": "a", "2": "b"}),
           "a database of more than 1 value descriptions is not loaded", max_choices=1)
    broken(lambda d: None, "a database of more than 2 messages is not loaded", max_messages=2)
    # what is kept: texts cut, the dict form round trips
    d = json.loads(json.dumps(good))
    first(d)["name"] = "N" * 300
    first(d)["comment"] = "c" * 5000
    db = dbc.Database.from_dict(d)
    assert len(db.messages[0].name) == 256 and len(db.messages[0].comment) == 4096
    assert dbc.Database.from_dict(db.to_dict()).to_dict() == db.to_dict()
    print("model: wrong types, NaN, floats of 8 bits, cycle time 0, bools for numbers and "
          "the limits refused (DbcError); long texts cut  OK")


def test_huge_scales_and_doubled_names():
    big = dbc.SignalDef("Big", 0, 16, scale=1e300)
    assert dbc.to_physical(big, 3) == 3 * 10 ** 300 or float(dbc.to_physical(big, 3)) == 3e300
    for scale in (1e300, -1e300, 1e308):     # (past a float: infinite, no huge integer)
        got = dbc.to_physical(dbc.SignalDef("Big", 0, 64, scale=scale), (1 << 64) - 1)
        assert isinstance(got, float) and abs(got) == float("inf"), (scale, str(got)[:40])
    exact = dbc.SignalDef("Exact", 0, 64, scale=10)
    assert dbc.to_physical(exact, (1 << 64) - 1) == ((1 << 64) - 1) * 10, "integers stay exact"
    gear = dbc.SignalDef("Gear", 0, 8, scale=2, choices={0: "Reserved", 1: "On", 5: "Reserved"})
    assert dbc.to_raw(gear, "On") == 1
    text = raises(dbc.EncodeError, lambda: dbc.to_raw(gear, "Reserved"))
    assert text == "signal Gear has 2 values named 'Reserved': give the number (0, 10)", text
    assert dbc.to_raw(gear, 10) == 5 and dbc.to_raw(gear, "Reserved", strict=False) == 0
    print("values: a scale past a float's range is infinite, a name of several raw values is "
          "refused  OK")


def test_decode_encode_edges():
    db = dbc.load_file(TEST_DBC)
    eng = db.message("Engine")
    raises(KeyError, lambda: eng.signal("Nope"), "message Engine has no signal Nope")
    raises(KeyError, lambda: dbc.encode(db, "Engine", {}, strict=False, hooks=[dbc.counter_hook("Nope")]),
           "no signal Nope")
    # a float signal with value names: NaN and infinity are values, not names
    f = dbc.SignalDef("F", 0, 32, is_float=True, choices={0: "Zero", 1: "One"})
    assert math.isnan(dbc.to_physical(f, float("nan"))) and dbc.to_physical(f, float("inf")) == float("inf")
    assert dbc.to_physical(f, 1.0) == "One" and dbc.to_physical(f, 1.0, choices=False) == 1.0
    # values that are no number
    for bad in (None, True, [1], {"a": 1}):
        raises(dbc.EncodeError, lambda v=bad: dbc.to_raw(eng.signal("Speed"), v),
               "signal Speed: a number or a value name is needed, not ")
    raises(dbc.EncodeError, lambda: dbc.encode(None, "Engine", {}),
           "a message name or identifier needs the database")
    # values whose raw value is no finite number (a scale of 0.1: 1e308 gives infinity),
    # NaN and infinity: refused as values, also when out-of-range values are cut
    speed = eng.signal("Speed")
    assert speed.scale == 0.1 and not speed.is_float
    for bad in (1e308, -1e308, float("inf"), float("-inf"), float("nan")):
        raises(dbc.EncodeError, lambda v=bad: dbc.to_raw(speed, v),
               f"signal Speed: {bad!r} gives no finite raw value")
        values = {"Speed": bad, "Temp": 0, "Rpm": 0, "Gear": 0, "Mode": 0, "Flag": 0}
        raises(dbc.EncodeError, lambda v=values: dbc.encode(db, "Engine", v, strict=False),
               "gives no finite raw value")
    big = dbc.SignalDef("Big", 0, 16, scale=1e-300)          # 1e10 / 1e-300: infinity
    raises(dbc.EncodeError, lambda: dbc.to_raw(big, 1e10), "gives no finite raw value")
    # a 32-bit float holds less than a Python float; infinity is a float's own value
    f32 = dbc.SignalDef("F32", 0, 32, is_float=True)
    raises(dbc.EncodeError, lambda: dbc.to_raw(f32, 1e308),
           "signal F32: 1e+308 does not fit in a 32-bit float")
    assert dbc.to_raw(f32, float("inf")) == float("inf") and dbc.to_raw(f32, 3.4e38) == 3.4e38
    m32 = dbc.MessageDef(0x12, False, "F", 4, signals=[f32])
    raises(dbc.EncodeError, lambda: dbc.encode(None, m32, {"F32": -1e39}), "32-bit float")
    f64 = dbc.SignalDef("F64", 0, 64, is_float=True, scale=0.5)
    assert dbc.to_raw(f64, 1e307) == 2e307, "a 64-bit float holds it"
    # an integer from JSON past a float's range: no float holds it, no scale makes it one
    huge = json.loads("1" + "0" * 400)
    for sig, what in ((f32, "does not fit in a 32-bit float"),
                      (dbc.SignalDef("F64", 0, 64, is_float=True),
                       "does not fit in a 64-bit float"),
                      (f64, "does not fit in a 64-bit float"),
                      (speed, "gives no finite raw value")):
        for v in (huge, -huge):
            raises(dbc.EncodeError, lambda s=sig, v=v: dbc.to_raw(s, v),
                   f"signal {sig.name}: {'-' if v < 0 else ''}1000", f"(401 digits) {what}")
    # (with no scale it is a raw value: refused as one that does not fit, or cut to it)
    mu = dbc.MessageDef(0x13, False, "U", 1, signals=[dbc.SignalDef("U", 0, 8)])
    raises(dbc.EncodeError, lambda: dbc.encode(None, mu, {"U": huge}), "signal U: raw value 1000")
    assert dbc.encode(None, mu, {"U": -huge}, strict=False) == b"\x00"
    assert dbc.encode(None, mu, {"U": huge}, strict=False) == b"\xff"
    raises(dbc.EncodeError, lambda: dbc.encode(None, 0x100, {}), "needs the database")
    # a raw value outside the signal's bits: refused when strict, else cut to them
    m = dbc.MessageDef(0x10, False, "M", 2,
                       signals=[dbc.SignalDef("U", 0, 8), dbc.SignalDef("S", 8, 8, signed=True)])
    raises(dbc.EncodeError, lambda: dbc.encode(None, m, {"U": 300, "S": 0}),
           "signal U: raw value 300 does not fit in 8 bits")
    raises(dbc.EncodeError, lambda: dbc.encode(None, m, {"U": 0, "S": -129}),
           "signal S: raw value -129 does not fit")
    assert dbc.encode(None, m, {"U": 300, "S": -129}, strict=False) == bytes([255, 0x80])
    assert dbc.encode(None, m, {"U": -5, "S": 200}, strict=False) == bytes([0, 0x7F])
    assert dbc.encode(None, m, {"U": 1.4, "S": -1.6}) == bytes([1, 0xFE])          # rounded
    # padding fills what no signal covers
    m3 = dbc.MessageDef(0x11, False, "P", 3, signals=[dbc.SignalDef("U", 8, 8)])
    assert dbc.encode(None, m3, {"U": 1}, padding=0x1AA) == bytes([0xAA, 1, 0xAA])
    print("decode / encode edges: unknown signals and hooks, NaN / infinity with value names, "
          "values that are no number or give no finite raw value, a 32-bit float's range, no "
          "database, raw values out of range, padding  OK")


# ------------------------------------------------------------------ seeded fuzz
_NUMS = ["0", "1", "7", "8", "63", "64", "65", "511", "512", "2147483648", "4294967295",
         "4294967296", "99999999999999999999", "-1", "1e999", "nan", "-0", "0.0", "1e-320",
         "3221225472", "2566844926"]
_JUNK = list(' "|@:;,()[]\n\tM-+') + ["m1", "m0M", "SG_ ", "BO_ ", "VAL_ ", '\\"', 'CM_ "']


def _mutate(rnd: random.Random, text: str, nums: list[str], junk: list[str]) -> str:
    for _ in range(rnd.randint(1, 4)):
        op = rnd.randrange(6)
        lines = text.split("\n")
        if op == 0:
            del lines[rnd.randrange(len(lines))]
            text = "\n".join(lines)
        elif op == 1:
            i = rnd.randrange(len(lines))
            lines.insert(i, lines[i])
            text = "\n".join(lines)
        elif op == 2:
            text = text[:rnd.randrange(len(text) + 1)]
        elif op == 3:
            found = list(re.finditer(r"-?\d+(?:\.\d+)?", text))
            if found:
                m = rnd.choice(found)
                text = text[:m.start()] + rnd.choice(nums) + text[m.end():]
        elif op == 4 and text:
            i = rnd.randrange(len(text))
            text = text[:i] + rnd.choice(junk) + text[i + 1:]
        else:
            i = rnd.randrange(len(text) + 1)
            text = text[:i] + rnd.choice(junk) + text[i:]
    return text


def _finite(v: object) -> bool:
    return not (isinstance(v, float) and not math.isfinite(v))


def test_fuzz_dbc():
    with open(TEST_DBC, encoding="utf-8") as f:
        bases = [f.read(), EDGE_DBC]
    counts = {"parsed": 0, "refused": 0, "model refused": 0, "round trips": 0,
              "refused encodes": 0}
    t0 = time.monotonic()
    for seed in range(500):
        rnd = random.Random(seed)
        text = _mutate(rnd, bases[seed % 2], _NUMS, _JUNK)
        try:
            try:
                model = parse(text)
            except _dbcparse.DbcSyntaxError:
                counts["refused"] += 1
                continue
            counts["parsed"] += 1
            json.dumps(model, allow_nan=True)               # plain data only
            try:
                db = dbc.Database.from_dict(model)
            except dbc.DbcError:
                counts["model refused"] += 1
                continue
            for m in db.messages:
                plain = all(_finite(s.scale) and _finite(s.offset) for s in m.signals)
                for _ in range(3):
                    data = bytes(rnd.randrange(256) for _ in range(m.length))
                    values = dbc.decode_message(m, data, choices=False)
                    dbc.decode_message(m, data)
                    dbc.decode_message(m, data[:rnd.randrange(m.length + 1)])
                    if not plain or not all(map(_finite, values.values())):
                        # (no finite raw value for some: refused as such, never another error)
                        try:
                            dbc.encode(db, m, values, strict=False)
                        except dbc.EncodeError:
                            counts["refused encodes"] += 1
                        continue
                    again = dbc.decode_message(m, dbc.encode(db, m, values, strict=False), choices=False)
                    assert set(again) == set(values), (sorted(again), sorted(values))
                    for k, v in values.items():
                        close = isinstance(v, float) and math.isclose(again[k], v, rel_tol=1e-9)
                        assert again[k] == v or close, (m.name, k, v, again[k])
                    counts["round trips"] += 1
        except Exception:
            print(f"fuzz_dbc: seed {seed} failed; text:\n{text}")
            raise
    assert counts["parsed"] > 200 and counts["refused"] > 100 and counts["round trips"] > 2000, counts
    took = time.monotonic() - t0
    print(f"fuzz: 500 mutated DBC files (seeds 0..499) in {took:.1f} s: {counts}  OK")


_KCD_NUMS = ["0", "1", "8", "63", "64", "65", "512", "1048576", "1048577", "99999999", "-1",
             "1e999", "nan", "0x7FF", "0x20000000"]
_KCD_JUNK = list('<>"=/ \n') + ["<Signal", "</Message>", "<!DOCTYPE x>", "&amp;",
                                '<Multiplex name="Q" offset="0" length="4">']


def test_fuzz_kcd_through_serve():
    if not need("cantools", what="KCD fuzz through the parser's serve()"):
        return
    kinds: dict[str, int] = {}
    t0 = time.monotonic()
    for seed in range(150):
        rnd = random.Random(1000 + seed)
        text = EDGE_KCD
        for _ in range(rnd.randint(1, 3)):
            if rnd.random() < 0.4:
                found = list(re.finditer(r'"(-?\w+)"', text))
                if found:
                    m = rnd.choice(found)
                    text = text[:m.start(1)] + rnd.choice(_KCD_NUMS) + text[m.end(1):]
            else:
                text = _mutate(rnd, text, _KCD_NUMS, _KCD_JUNK)
        try:
            code, answer, _ = serve_here(dbc.parse_here, request(text.encode(), "kcd"))
            assert code == 0 and isinstance(answer, dict), (code, answer)
            if answer["ok"]:
                try:
                    dbc.Database.from_dict(answer["db"])
                    kinds["loaded"] = kinds.get("loaded", 0) + 1
                except dbc.DbcError:
                    kinds["model refused"] = kinds.get("model refused", 0) + 1
            else:
                assert isinstance(answer["error"], str) and answer["error"], answer
                kind = "cantools" if answer["error"].startswith("the KCD file could not be read: ") else "ours"
                kinds[kind] = kinds.get(kind, 0) + 1
        except Exception:
            print(f"fuzz_kcd: seed {1000 + seed} failed; text:\n{text}")
            raise
    assert kinds.get("loaded", 0) > 10 and kinds.get("cantools", 0) > 50, kinds
    print(f"fuzz: 150 mutated KCD files through serve() (seeds 1000..1149) in "
          f"{time.monotonic() - t0:.1f} s: always an answer {kinds}  OK")


def main():
    test_dbc_reader_skips_warns_and_keeps()
    test_dbc_reader_refuses()
    test_values_the_model_would_refuse()
    test_dbc_lists_not_indented()
    test_dbc_strings_ending_in_a_backslash()
    test_dbc_attribute_forms()
    test_dbc_text_encodings()
    test_process_and_here_agree()
    test_serve_protocol()
    test_limit_in_a_child_process()
    test_parser_process_failures()
    test_memory_watch()
    test_cantools_formats_here()
    test_model_edges()
    test_huge_scales_and_doubled_names()
    test_decode_encode_edges()
    test_fuzz_dbc()
    test_fuzz_kcd_through_serve()
    print("\nPASS: CAN databases, edges")


if __name__ == "__main__":
    main()
