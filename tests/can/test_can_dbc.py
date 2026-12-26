"""CAN databases (ser2netweb/can/decode/dbc.py): safe loading, decoding and encoding.

  * a DBC is parsed in a separate, isolated process (bare environment, no bytecode writes)
    and the model that comes back is plain data; DBC needs no optional package;
  * the model, decode and encode agree with cantools on test databases: little and big
    endian, signed, float and double, scale / offset as integers and floats, value tables,
    simple and extended multiplexing, CAN FD lengths, a J1939 message found by its PGN;
    and on databases made up at random (SKIP without cantools);
  * a multiplexer with a long name (SystemSignalLongSymbol) keeps its pages (cantools
    loses them: its pages name the short one);
  * KCD and SYM through cantools (SKIP without it); XML with a document type or entities
    and absurd lengths are refused before cantools sees them;
  * pathological files are refused quickly without big memory: a message of 4 GB, a signal
    of 4 G bits, a file over the size cap; a parse that does not end is stopped by the
    wall-clock timeout, one that burns processor time by RLIMIT_CPU (POSIX), one that eats
    memory by RLIMIT_AS / the memory watch;
  * models that no parser of ours makes are refused; encode checks ranges and names, and
    its hooks write counters and checksums.

Starts parser processes (no sockets). Run: python3 tests/can/test_can_dbc.py
"""
from __future__ import annotations

import math
import os
import random
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(HERE, ".."))

from tests._optional import need

from ser2netweb.can.decode import dbc
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, Frame

FIXTURES = os.path.join(HERE, "fixtures", "can")
TEST_DBC = os.path.join(FIXTURES, "test.dbc")
HEADER = 'VERSION ""\n\nNS_ :\n\nBS_:\n\nBU_: ECU\n\n'


def _children_peak_mb() -> float | None:
    try:
        import resource
    except ImportError:
        return None
    kb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return kb / 1024 if sys.platform != "darwin" else kb / (1 << 20)


def refused(data: bytes | str, *fragments: str, fmt: str | None = "dbc", within: float = 20.0,
            **limits: object) -> str:
    raw = data.encode() if isinstance(data, str) else data
    t0 = time.monotonic()
    try:
        dbc.load(raw, fmt, limits=dbc.Limits(**limits))  # type: ignore[arg-type]
    except dbc.DbcError as e:
        took = time.monotonic() - t0
        assert took < within, f"refused, but only after {took:.1f} s: {e}"
        for frag in fragments:
            assert frag in str(e), (frag, str(e))
        return str(e)
    raise AssertionError(f"loaded, should have been refused: {fragments}")


# ------------------------------------------------------------------ pathological input
def test_pathological_files_refused_quickly():
    before = _children_peak_mb()
    huge_message = HEADER + 'BO_ 100 Huge: 4000000000 ECU\n SG_ S : 0|8@1+ (1,0) [0|0] "" ECU\n'
    refused(huge_message, "line ", "Huge", "4000000000", "at most 64", within=10)
    refused(HEADER + 'BO_ 100 Big: 1786 ECU\n', "Big", "at most 64", within=10)
    refused(HEADER + 'BO_ 100 Long: 999999999999999999999 ECU\n', "BO_", within=10)
    huge_signal = HEADER + 'BO_ 100 M: 8 ECU\n SG_ S : 0|4000000000@1+ (1,0) [0|0] "" ECU\n'
    refused(huge_signal, "signal S", "4000000000 bits", within=10)
    refused(HEADER + 'BO_ 100 M: 8 ECU\n SG_ S : 99999|8@1+ (1,0) [0|0] "" ECU\n', "starts at bit", within=10)
    refused(HEADER + 'BO_ 100 M: 8 ECU\n SG_ S M : 0|8@1+ (1,0) [0|0] "" ECU\n'
            'SG_MUL_VAL_ 100 T S 0-99999999999999999999;\n', "multiplexer range", within=10)
    # over the size cap: refused before any process starts
    t0 = time.monotonic()
    refused(b"x" * 2000, "larger than", max_bytes=1000)
    assert time.monotonic() - t0 < 0.5
    # XML formats: absurd lengths and entity declarations never reach cantools
    kcd = ('<?xml version="1.0"?><NetworkDefinition xmlns="http://kayak.2codeornot2code.org/1.0">'
           '<Bus name="b"><Message id="0x1" name="M" length="4000000000"/></Bus></NetworkDefinition>')
    refused(kcd, "4000000000", fmt="kcd", within=10)
    bomb = ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]>'
            '<AUTOSAR>&b;</AUTOSAR>')
    refused(bomb, "DOCTYPE", fmt="arxml", within=10)
    refused('<AUTOSAR><FRAME-LENGTH>5000000</FRAME-LENGTH></AUTOSAR>', "5000000", fmt="arxml", within=10)
    refused('FormatVersion=6.0\n{SENDRECEIVE}\n[M]\nID=1h\nLen=4000000000\n', "4000000000",
            fmt="sym", within=10)
    after = _children_peak_mb()
    if after is not None:
        assert after < 300, f"a parser process used {after:.0f} MB (before: {before})"
    print(f"refused quickly: a 4 GB message, a 4 G-bit signal, absurd start bits and multiplexer "
          f"ranges, oversize files, entity / absurd-length XML, absurd SYM; parser peak "
          f"{after:.0f} MB  OK" if after is not None else "refused quickly (no rusage here)  OK")


def test_timeout_and_limits_stop_the_parser():
    t0 = time.monotonic()
    try:
        dbc.load(b'VERSION ""', "dbc", limits=dbc.Limits(timeout=1.0), _target="tests._can_db_worker:sleep")
    except dbc.DbcError as e:
        err = str(e)
    else:
        raise AssertionError("a parser that hangs was not stopped")
    took = time.monotonic() - t0
    assert "longer than 1 s" in err and took < 15, (err, took)
    # a real parse that takes long: thousands of messages under a tight timeout
    lines = [HEADER]
    for m in range(15000):
        lines.append(f"BO_ {m} Message{m}: 8 ECU\n")
        lines += [f' SG_ S{m}_{s} : {s * 6}|6@1+ (0.5,{s}) [0|31.5] "unit" ECU\n' for s in range(10)]
    refused("".join(lines), "longer than 0.3 s", within=15, timeout=0.3)
    if sys.platform == "win32":
        print("SKIP RLIMIT_CPU: not on Windows (the wall-clock timeout holds there)")
    else:
        try:
            dbc.load(b'VERSION ""', "dbc", limits=dbc.Limits(timeout=60, cpu_seconds=1),
                     _target="tests._can_db_worker:spin")
        except dbc.DbcError as e:
            assert "processor time" in str(e), e
        else:
            raise AssertionError("a spinning parser was not stopped")
    print("a parser that hangs is stopped by the wall-clock timeout, a slow real parse too, one "
          "that spins by RLIMIT_CPU  OK")


def test_memory_limit():
    have_psutil = need("psutil", what="the memory watch of the parser process")
    if sys.platform != "linux" and not have_psutil:
        print("SKIP the memory limit: neither RLIMIT_AS (Linux) nor psutil here")
        return
    try:
        dbc.load(b'VERSION ""', "dbc", limits=dbc.Limits(memory_mb=128, timeout=60),
                 _target="tests._can_db_worker:hog")
    except dbc.DbcError as e:
        assert "128 MB" in str(e), e
    else:
        raise AssertionError("a parser that allocates without end was not stopped")
    print("a parser that eats memory is stopped at its limit (RLIMIT_AS / the memory watch)  OK")


def test_parser_process_is_isolated():
    os.environ["SER2NETWEB_TEST_SECRET"] = "do-not-pass"
    try:
        db = dbc.load(b'VERSION ""', "dbc", _target="tests._can_db_worker:env")
    finally:
        del os.environ["SER2NETWEB_TEST_SECRET"]
    facts = db.warnings
    assert "SER2NETWEB_TEST_SECRET" not in facts, facts
    if not getattr(sys, "frozen", False):
        assert "isolated=1" in facts and "dont_write_bytecode=True" in facts, facts
    cwd = next(f[4:] for f in facts if f.startswith("cwd="))
    assert os.path.realpath(cwd) == os.path.realpath(tempfile.gettempdir()), cwd
    cmd = dbc.worker_command()
    assert cmd[0] == sys.executable and "-I" in cmd and "-B" in cmd
    print("the parser process: isolated Python, no bytecode writes, a bare environment, "
          "another working folder  OK")


# ------------------------------------------------------------------ the fixture database
def test_model_and_decode_without_cantools():
    db = dbc.load_file(TEST_DBC)
    assert db.warnings == [], db.warnings
    names = [m.name for m in db.messages]
    assert names == ["Engine", "CCVS1", "Floats", "Muxed", "ExtMux", "BigEndian"], names
    eng = db.message("Engine")
    assert eng.cycle_time == 100 and eng.senders == ["ECU1"] and eng.comment.startswith("Engine status,\n")
    assert '"quote"' in eng.comment
    speed = eng.signal("Speed")
    assert (speed.scale, speed.unit, speed.comment, speed.receivers) == (0.1, "km/h", "Vehicle speed", ["ECU2"])
    assert eng.signal("Temp").initial == 40 and eng.signal("Gear").choices[15] == "Invalid"
    assert db.message("Floats").fd and db.message("Floats").length == 12
    ccvs = db.message("CCVS1")
    assert ccvs.extended and ccvs.protocol == "j1939" and ccvs.frame_id == 0x18FEF1FE
    data = bytes([0x10, 0x27, 0x50, 0x12, 0x34, 0x2C, 0x00, 0x80])
    got = dbc.decode(db, Frame(1, 0, 0, 0x100, 0, 8, data, 0))
    assert got == {"Speed": 1000.0, "Temp": 40, "Rpm": 0x1234 * 0.25, "Gear": "Second", "Mode": -2,
                   "Flag": 1}, got
    assert dbc.decode(db, Frame(1, 0, 0, 0x100, 0, 8, data, 0), choices=False)["Gear"] == 2
    # J1939: another source address, the same PGN
    got = dbc.decode(db, Frame(1, 0, 0, 0x18FEF100 | CAN_EFF_FLAG, 0, 8, bytes([200]) + bytes(7), 0))
    assert got == {"Torque": 75, "Big": 0, "Neg": 10.0}, got
    # data shorter than the message: the signals that fit
    assert dbc.decode(db, Frame(1, 0, 0, 0x100, 0, 2, data[:2], 0)) == {"Speed": 1000.0}
    for frame in (Frame(1, 0, 0, 0x555, 0, 0, b"", 0), Frame(1, 0, 0, 0x100 | CAN_RTR_FLAG, 0, 8, b"", 0),
                  Frame(1, 0, 0, CAN_ERR_FLAG | 4, 0, 8, bytes(8), 0)):
        assert dbc.decode(db, frame) is None, frame
    # multiplexing: simple, extended
    mux = db.message("Muxed")
    assert dbc.decode_message(mux, bytes([0, 0x34, 0x12, 9, 0, 0, 0, 7])) == {"MuxSel": "PageA", "A": 0x1234, "Always": 7}
    assert dbc.decode_message(mux, bytes([1, 0xFF, 0xFF, 9, 0, 0, 0, 7])) == \
        {"MuxSel": "PageB", "B": 3, "C": 9, "Always": 7}
    assert dbc.decode_message(mux, bytes([5, 0, 0, 0, 0, 0, 0, 7])) == {"MuxSel": 5, "Always": 7}
    ext = db.message("ExtMux")
    assert dbc.decode_message(ext, bytes([0x50, 0xAA, 0, 0xBB, 0, 0, 0, 0])) == {"S0": 0, "S1": 5, "X": 0xAA}
    assert dbc.decode_message(ext, bytes([0x23, 0xAA, 0, 0xBB, 0, 0, 0, 0])) == {"S0": 3, "Z": 0xBB}
    assert dbc.decode_message(ext, bytes([0x20, 0x34, 0x12, 0, 0, 0, 0, 0])) == {"S0": 0, "S1": 2, "Y": 0x1234}
    # the model survives its dict form
    again = dbc.Database.from_dict(db.to_dict())
    assert again.to_dict() == db.to_dict()
    # DBC needs neither cantools nor python-can: parse with both blocked
    code = ("import sys; sys.modules['cantools'] = None; sys.modules['can'] = None\n"
            "from ser2netweb.can.decode import dbc\n"
            f"m = dbc.parse_here(open({TEST_DBC!r}, 'rb').read(), 'dbc', dbc.Limits())\n"
            "print(len(m['messages']))\n"
            "try:\n"
            "    dbc.parse_here(b'<NetworkDefinition/>', 'kcd', dbc.Limits())\n"
            "except ValueError as e:\n"
            "    print(e)\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                         cwd=os.path.join(HERE, ".."), check=False)
    assert out.returncode == 0 and out.stdout.splitlines()[0] == "6", (out.stdout, out.stderr)
    assert "need cantools" in out.stdout, out.stdout
    print("DBC: messages, signals, comments over lines, attributes, value tables, float, FD, "
          "J1939 by PGN, simple / extended multiplexing, short data; no optional package "
          "needed  OK")


def _compare_with_cantools(path_or_text: str, db: dbc.Database, rounds: int = 200,
                           seed: int = 1) -> int:
    import cantools
    if os.path.exists(path_or_text):
        cdb = cantools.database.load_file(path_or_text, strict=True)
    else:
        cdb = cantools.database.load_string(path_or_text, database_format="dbc", strict=True)
    rnd = random.Random(seed)
    checked = 0
    for m in db.messages:
        cm = cdb.get_message_by_name(m.name)
        assert (m.frame_id, m.extended, m.length, m.fd) == (cm.frame_id & 0x1FFFFFFF, cm.is_extended_frame,
                                                           cm.length, cm.is_fd), m.name
        assert [s.name for s in m.signals] == [s.name for s in cm.signals], m.name
        for s in m.signals:
            cs = cm.get_signal_by_name(s.name)
            ids = sorted(cs.multiplexer_ids) if cs.multiplexer_ids else None
            ours_ids = sorted(i for lo, hi in s.multiplexer_ids for i in range(lo, hi + 1)) \
                if s.multiplexer_ids else None
            assert (s.start, s.length, s.byte_order, s.signed, s.is_float, s.scale, s.offset, s.minimum,
                    s.maximum, s.unit or None, s.is_multiplexer, s.multiplexer_signal, ours_ids,
                    s.initial) == \
                (cs.start, cs.length, cs.byte_order, cs.is_signed, cs.is_float, cs.scale, cs.offset,
                 cs.minimum, cs.maximum, cs.unit, cs.is_multiplexer, cs.multiplexer_signal, ids,
                 cs.raw_initial), (m.name, s.name)
            assert s.choices == {k: str(v) for k, v in (cs.choices or {}).items()}, (m.name, s.name)
        for _ in range(rounds):
            data = bytes(rnd.randrange(256) for _ in range(m.length))
            try:
                theirs = cm.decode(data, decode_choices=False)
            except cantools.database.errors.DecodeError:
                continue                # a multiplexer value the database does not know
            ours = dbc.decode_message(m, data, choices=False)
            assert set(ours) == set(theirs), (m.name, data.hex(), sorted(ours), sorted(theirs))
            for k, a in ours.items():
                b = theirs[k]
                if isinstance(a, float) and math.isnan(a):
                    assert math.isnan(b), (m.name, k)
                    continue
                assert a == b and type(a) is type(b), (m.name, k, data.hex(), a, b)
            named = dbc.decode_message(m, data)
            for k, v in cm.decode(data).items():
                if isinstance(v, float) and math.isnan(v):
                    continue
                assert named[k] == (str(v) if isinstance(named[k], str) else v), (m.name, k)
            if any(isinstance(v, float) and not math.isfinite(v) for v in theirs.values()):
                continue
            assert dbc.encode(db, m.name, ours, strict=False) == cm.encode(theirs, strict=False), \
                (m.name, data.hex())
            checked += 1
    return checked


def test_agrees_with_cantools():
    if not need("cantools", what="the cantools cross-check of the DBC decoder"):
        return
    db = dbc.load_file(TEST_DBC)
    n = _compare_with_cantools(TEST_DBC, db)
    # databases made up at random: every length, both byte orders, signed, floats, FD
    rnd = random.Random(7)
    lines = [HEADER]
    extra = []
    for mi in range(40):
        length = rnd.choice([1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64])
        big = rnd.random() < 0.5
        dbc_id = 0x80000000 | rnd.randrange(0x1FFFFFFF) if rnd.random() < 0.3 else 0x100 + mi
        lines.append(f"BO_ {dbc_id} R{mi}: {length} ECU\n")
        pos = 0
        si = 0
        while pos < 8 * length:
            n_bits = min(rnd.choice([1, 3, 7, 8, 12, 16, 24, 32, 33, 64]), 8 * length - pos)
            is_float = n_bits in (32, 64) and rnd.random() < 0.4
            if is_float:
                extra.append(f"SIG_VALTYPE_ {dbc_id} S{si} : {1 if n_bits == 32 else 2};\n")
            if big:
                start = (pos // 8) * 8 + (7 - pos % 8)
            else:
                start = pos
            scale, offset = rnd.choice([("1", "0"), ("2", "-5"), ("0.5", "0"), ("0.001", "-12.5"),
                                        ("1.0", "0"), ("10", "100")])
            sign = "-" if rnd.random() < 0.5 or is_float else "+"
            lines.append(f' SG_ S{si} : {start}|{n_bits}@{0 if big else 1}{sign} ({scale},{offset}) '
                         f'[0|0] "" ECU\n')
            pos += n_bits
            si += 1
    text = "".join(lines + extra)
    db = dbc.load(text.encode(), "dbc")
    assert db.warnings == [], db.warnings[:3]
    n += _compare_with_cantools(text, db, rounds=60, seed=3)
    print(f"model, decode (scaled, raw choices, value names) and encode agree with cantools: "
          f"the test database and 40 random ones, {n} payloads  OK")


def test_kcd_and_sym_through_cantools():
    if not need("cantools", what="KCD / SYM databases (cantools)"):
        return
    import cantools
    db = dbc.load_file(os.path.join(FIXTURES, "test.kcd"))
    assert db.format == "kcd" and [m.name for m in db.messages] == ["Status"]
    st = db.message(0x123)
    assert st.cycle_time == 50 and [s.name for s in st.signals] == ["Speed", "Temp", "Level", "State"]
    cdb = cantools.database.load_file(os.path.join(FIXTURES, "test.kcd"))
    data = bytes([0x10, 0x27, 0x50, 0xAB, 0xC0, 0x01, 0, 0])
    assert dbc.decode_message(st, data) == {k: (str(v) if not isinstance(v, (int, float)) else v)
                                            for k, v in cdb.decode_message(0x123, data).items()}
    sym = ('FormatVersion=6.0 // Do not edit this line!\nTitle="t"\n\n{SENDRECEIVE}\n\n[Msg1]\n'
           'ID=123h\nLen=8\nVar=Sig1 unsigned 0,8\nVar=Sig2 signed 8,16 /f:0.5\n')
    db = dbc.load(sym.encode(), "sym")
    m = db.message("Msg1")
    assert [(s.name, s.start, s.length, s.signed, s.scale) for s in m.signals] == \
        [("Sig1", 0, 8, False, 1), ("Sig2", 8, 16, True, 0.5)], m.signals
    print("KCD and SYM databases load through cantools in the parser process  OK")


# ------------------------------------------------------------------ models, encode, hooks
def test_broken_models_refused():
    good = dbc.load_file(TEST_DBC).to_dict()

    def broken(change, fragment: str) -> None:
        d = dbc.Database.from_dict(good).to_dict()
        change(d)
        try:
            dbc.Database.from_dict(d)
        except dbc.DbcError as e:
            assert fragment in str(e), (fragment, str(e))
            return
        raise AssertionError(f"accepted: {fragment}")

    broken(lambda d: d["messages"][0].update(length=65), "message length")
    broken(lambda d: d["messages"][0]["signals"][0].update(length=70), "signal length")
    broken(lambda d: d["messages"][0]["signals"][0].update(start=60, length=16), "does not fit")
    broken(lambda d: d["messages"][0]["signals"][0].update(byte_order="middle"), "byte order")
    broken(lambda d: d["messages"][0].update(frame_id=0x800), "identifier")
    broken(lambda d: d["messages"][0]["signals"][0].update(scale="x"), "broken")
    broken(lambda d: d.update(messages="nope"), "messages")
    print("models a parser of ours cannot have made are refused  OK")


def test_encode_and_hooks():
    db = dbc.load_file(TEST_DBC)
    eng = db.message("Engine")
    values = {"Speed": 1000.0, "Temp": 40, "Rpm": 1165.0, "Gear": "Second", "Mode": -2, "Flag": 1}
    data = dbc.encode(db, "Engine", values)
    assert dbc.decode_message(eng, data) == values
    assert dbc.encode(db, 0x100, values) == data and dbc.encode(None, eng, values) == data

    def fails(fragment: str, *args, **kw) -> None:
        try:
            dbc.encode(db, *args, **kw)
        except dbc.EncodeError as e:
            assert fragment in str(e), (fragment, str(e))
            return
        raise AssertionError(f"encoded: {fragment}")

    fails("no value for signal", "Engine", {"Speed": 1})
    fails("outside", "Engine", dict(values, Temp=100))
    fails("no signal Nope", "Engine", dict(values, Nope=1))
    fails("no value named", "Engine", dict(values, Gear="Fifth"))
    fails("no message", "Missing", {})
    # not strict: missing signals take their start value (Temp: raw 40 = 0 degC), values cut
    loose = dbc.decode_message(eng, dbc.encode(db, "Engine", {"Speed": 99999.0}, strict=False))
    assert loose["Temp"] == 0 and loose["Speed"] == 6553.5, loose
    # multiplexed: only the signals the multiplexer value selects
    mux = db.message("Muxed")
    raw = dbc.encode(db, "Muxed", {"MuxSel": "PageB", "B": 3, "C": 9, "Always": 7})
    assert raw == bytes([1, 0xFF, 0xFF, 9, 0, 0, 0, 7]) and dbc.decode_message(mux, raw)["B"] == 3
    # floats, big endian, 12-byte FD message
    fl = db.message("Floats")
    raw = dbc.encode(db, "Floats", {"F32": 1.5, "F64": -2.25})
    assert len(raw) == 12 and dbc.decode_message(fl, raw) == {"F32": 1.5, "F64": -2.25}
    # hooks: a rolling counter and a checksum over the rest
    hooks = [dbc.counter_hook("Counter"), dbc.checksum_hook("Check")]
    frames = [dbc.encode(db, "BigEndian", {"Value": 12.34}, strict=False, hooks=hooks) for _ in range(17)]
    be = db.message("BigEndian")
    counters = [dbc.decode_message(be, f)["Counter"] for f in frames]
    assert counters == list(range(16)) + [0], counters
    for f in frames:
        zeroed = bytearray(f)
        dbc.write_raw(be.signal("Check"), zeroed, 0)
        assert f[7] == dbc.crc8_sae_j1850(bytes(zeroed)), f.hex()
        assert math.isclose(dbc.decode_message(be, f)["Value"], 12.34)
    assert dbc.crc8_sae_j1850(b"123456789") == 0x4B
    assert dbc.xor8(b"\x01\x02\x04") == 7 and dbc.sum8(b"\xff\x02") == 1
    print("encode: values, names, multiplexing, floats; strict checks and the loose fill; "
          "counter and CRC-8 SAE J1850 hooks  OK")


LONG_MUX = "Selector_Short_Name_Of_32_Chars_"   # CANdb++ cuts a name to 32 characters
LONG_DBC = HEADER + f'''BO_ 291 LongMux: 8 ECU
 SG_ {LONG_MUX} M : 0|8@1+ (1,0) [0|0] "" ECU
 SG_ PageA m1 : 8|16@1+ (1,0) [0|0] "" ECU
 SG_ PageB m2 : 8|16@1+ (1,0) [0|0] "" ECU

BO_ 292 LongExt: 8 ECU
 SG_ Outer M : 0|4@1+ (1,0) [0|15] "" ECU
 SG_ Inner_Short m0M : 4|4@1+ (1,0) [0|15] "" ECU
 SG_ X : 8|16@1+ (1,0) [0|0] "" ECU
 SG_ Y : 8|16@1+ (1,0) [0|0] "" ECU

BA_DEF_ SG_ "SystemSignalLongSymbol" STRING ;
BA_DEF_DEF_ "SystemSignalLongSymbol" "";
BA_ "SystemSignalLongSymbol" SG_ 291 {LONG_MUX} "{LONG_MUX}And_The_Rest";
BA_ "SystemSignalLongSymbol" SG_ 291 PageA "PageA_Long_Name";
BA_ "SystemSignalLongSymbol" SG_ 292 Inner_Short "Inner_Long_Name";

SG_MUL_VAL_ 292 Inner_Short Outer 0-0;
SG_MUL_VAL_ 292 X Inner_Short 1-1;
SG_MUL_VAL_ 292 Y Inner_Short 2-2;
'''


def test_long_names_keep_multiplexing():
    """A multiplexer with a long name (SystemSignalLongSymbol) still multiplexes: M, m<n>
    and SG_MUL_VAL_ name it by its short DBC name, the model by its long one."""
    db = dbc.load(LONG_DBC.encode(), "dbc")
    assert db.warnings == [], db.warnings
    sel = LONG_MUX + "And_The_Rest"
    m = db.message("LongMux")
    assert [(s.name, s.multiplexer_signal) for s in m.signals] == \
        [(sel, None), ("PageA_Long_Name", sel), ("PageB", sel)], m.signals
    data = bytes([1, 0x34, 0x12, 0, 0, 0, 0, 0])
    assert dbc.decode_message(m, data) == {sel: 1, "PageA_Long_Name": 0x1234}
    assert dbc.decode_message(m, bytes([2]) + data[1:]) == {sel: 2, "PageB": 0x1234}
    assert dbc.encode(db, "LongMux", {sel: 2, "PageB": 0x5678}) == \
        bytes([2, 0x78, 0x56, 0, 0, 0, 0, 0])
    ext = db.message("LongExt")
    assert ext.signal("Inner_Long_Name").multiplexer_signal == "Outer"
    assert ext.signal("X").multiplexer_signal == ext.signal("Y").multiplexer_signal == \
        "Inner_Long_Name"
    assert dbc.decode_message(ext, bytes([0x10, 0x34, 0x12, 0, 0, 0, 0, 0])) == \
        {"Outer": 0, "Inner_Long_Name": 1, "X": 0x1234}
    assert dbc.decode_message(ext, bytes([0x21, 0x34, 0x12, 0, 0, 0, 0, 0])) == {"Outer": 1}
    print("DBC: a multiplexer with a long name (SystemSignalLongSymbol) keeps its pages, "
          "simple and extended  OK")


def test_detect_format():
    assert dbc.detect_format(b"", "x.DBC") == "dbc" and dbc.detect_format(b"", "a.arxml") == "arxml"
    assert dbc.detect_format(b'VERSION ""\nBO_ 1 M: 8 X') == "dbc"
    assert dbc.detect_format(b'<?xml version="1.0"?>\n<NetworkDefinition xmlns="...">') == "kcd"
    assert dbc.detect_format(b'<?xml version="1.0"?>\n<AUTOSAR>') == "arxml"
    assert dbc.detect_format(b"FormatVersion=6.0 // x\n") == "sym"
    try:
        dbc.detect_format(b"\x00\x01")
    except dbc.DbcError:
        pass
    else:
        raise AssertionError("garbage taken for a database")
    print("database formats are told from the name or the content  OK")


def test_frozen_entry_runs_the_parser():
    """A frozen build starts the parser as `<executable> --can-database-worker`: the command
    line hands that to worker_main() before argparse sees it."""
    from ser2netweb import cli
    called = []
    saved = dbc.worker_main
    dbc.worker_main = lambda: called.append(True) or 7
    try:
        assert cli.main([dbc.WORKER_ARG]) == 7 and called == [True]
    finally:
        dbc.worker_main = saved
    print("a frozen build's parser process reaches worker_main  OK")


def test_long_j1939_messages_left_out():
    """A parameter group of the transport protocol (65 to 1785 bytes) costs itself only."""
    db = dbc.load((HEADER + 'BO_ 2566843646 VI: 200 ECU\n'
                   ' SG_ Vin : 1200|64@1+ (1,0) [0|0] "" ECU\n\n'
                   'BO_ 100 Short: 8 ECU\n SG_ S : 0|8@1+ (1,0) [0|0] "" ECU\n').encode(), "dbc")
    assert [(m.name, len(m.signals)) for m in db.messages] == [("Short", 1)], db.messages
    assert any("message VI is 200 bytes long" in w for w in db.warnings), db.warnings
    print("J1939 messages of several frames are left out with a warning, the rest is read  OK")


def main():
    test_pathological_files_refused_quickly()
    test_long_j1939_messages_left_out()
    test_parser_process_is_isolated()
    test_model_and_decode_without_cantools()
    test_agrees_with_cantools()
    test_kcd_and_sym_through_cantools()
    test_broken_models_refused()
    test_encode_and_hooks()
    test_long_names_keep_multiplexing()
    test_detect_format()
    test_timeout_and_limits_stop_the_parser()
    test_memory_limit()
    test_frozen_entry_runs_the_parser()
    print("\nPASS: CAN databases")


if __name__ == "__main__":
    main()
