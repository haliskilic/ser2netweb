"""Protocol decoders (ser2netweb/can/decode): ISO-TP, UDS, J1939, CANopen at their edges,
and seeded round trips / fuzz.

  * ISO-TP: frames that fit no transfer (a stray consecutive or flow control frame, a
    short first frame, a single frame of length 0, wrong address bytes, remote / error
    frames), a first frame too long or one a single frame holds, WAIT limit, an invalid
    flow status, a late consecutive frame (N_Cr), a short consecutive frame, more than 32
    violations, functional 0x18DB identifiers;
  * UDS: names of NRC ranges, summaries of negative / empty / suppressed messages, PDUs
    that are incomplete, empty or answer nothing;
  * J1939: Proprietary A / A2 and unknown PGN names, short NAME / request / TP.CM / DM1,
    TP.DT and acknowledgement described, unknown controls, sessions interrupted, too many,
    too long, a bad size, CTS holding the connection, an EoMA too early, stray packets;
  * CANopen: COB-IDs outside the predefined set, unknown EMCY classes, short TIME, every
    SDO frame kind described from either side, LSS; SDO tracker: aborts without a
    transfer, transfers interrupted, toggle / sequence errors, too-long transfers,
    frames out of place;
  * seeded round trips: random payloads split into ISO-TP frames (classic, extended
    addressing, CAN FD, block sizes), J1939 BAM and RTS/CTS sessions, CANopen SDO
    expedited, segmented and block transfers (both ways, sub-blocks, CRC) come back as
    sent; random frames into every decoder never raise and their results hold together.

Pure: binds nothing. Run: python3 tests/can/test_can_decode_edge.py
"""
from __future__ import annotations

import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.can.decode import canopen, isotp, j1939, uds
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD,
                                  FD_LENGTHS, Frame)

MS = 1_000_000
T0 = 1_700_000_000 * 10**9


def fr(can_id: int, data: bytes | str, t_ms: float = 0.0, *, fd: bool = False, pad: int | None = None,
       length: int | None = None) -> Frame:
    if isinstance(data, str):
        data = bytes.fromhex(data)
    if pad is not None:
        n = next(x for x in FD_LENGTHS if x >= len(data)) if fd else max(8, len(data))
        data = data.ljust(n, bytes([pad]))
    flags = (F_FD | F_BRS) if fd else 0
    return Frame(0, T0 + int(t_ms * MS), 0, can_id, flags, len(data) if length is None else length,
                 data, 0)


def ext(can_id: int) -> int:
    return can_id | CAN_EFF_FLAG


# ------------------------------------------------------------------ ISO-TP
def test_isotp_frames_that_fit_nothing():
    d = isotp.IsoTpDecoder([(0x700, 0x708)])
    assert d.feed(fr(0x700 | CAN_RTR_FLAG, "")) == [] and d.feed(fr(CAN_ERR_FLAG | 4, bytes(8))) == []
    assert d.ignored == 0                               # remote / error frames are not counted
    assert d.feed(fr(0x123, "0211")) == [] and d.ignored == 0    # an identifier of no pair
    for data in ("2101020304050607",     # a consecutive frame without a transfer
                 "300000",               # a flow control without a transfer
                 "10",                   # a first frame of one byte
                 "1000000001",           # a 32-bit first frame cut short
                 "00",                   # a single frame of length 0
                 "05010203",             # a single frame for 5 bytes holding 3
                 "",                     # nothing
                 "4011"):                # no ISO-TP frame type
        before = d.ignored
        cid = 0x708 if data.startswith("30") else 0x700
        assert d.feed(fr(cid, data)) == [], data
        assert d.ignored == before + 1, (data, d.ignored)
    # extended addressing: a frame for another address byte is no frame of this pair
    d = isotp.IsoTpDecoder([(0x6F1, 0x612, 0x12, 0xF1)])
    assert d.feed(fr(0x6F1, "13021003", pad=0)) == [] and d.feed(fr(0x6F1, "")) == []
    assert d.feed(fr(0x6F1, "12")) == []                  # the address byte alone
    assert d.ignored == 3, d.ignored
    # functional normal fixed identifiers (18DB<TA><SA>): single frames only
    d = isotp.IsoTpDecoder(normal_fixed=True)
    out = d.feed(fr(ext(0x18DB33F1), "023E80", pad=0))
    assert out and out[0].data == b"\x3E\x80" and out[0].reply_id is None, out
    assert d.feed(fr(0x7DF, "023E80", pad=0)) == []       # 11 bits: never paired by itself
    d = isotp.IsoTpDecoder(normal_fixed=True, max_channels=1)
    d.feed(fr(ext(0x18DA10F1), "0110", pad=0))
    assert d.feed(fr(ext(0x18DA11F1), "0110", pad=0)) == []     # no room for another pair
    print("ISO-TP: remote / error frames, stray consecutive and flow control frames, short "
          "first frames, empty single frames, wrong address bytes, 18DB functional pairs, "
          "channel limit  OK")


def test_isotp_first_frame_edges():
    d = isotp.IsoTpDecoder([(0x700, 0x708)], max_length=100)
    out = d.feed(fr(0x700, "10650102030405"))             # 101 bytes > 100
    assert len(out) == 1 and out[0].error == "too-long" and not out[0].complete and out[0].length == 101
    out = d.feed(fr(0x700, "1000000000C8" + "AA" * 2))     # 32-bit length 200
    assert out and out[0].error == "too-long" and out[0].length == 200, out
    # a first frame for 5 bytes (a single frame holds them): all there at once, complete
    out = d.feed(fr(0x700, "10050102030405AA", 10))
    assert len(out) == 1 and out[0].complete and out[0].data == bytes([1, 2, 3, 4, 5]), out
    assert [v.kind for v in out[0].violations] == ["length"], out[0].violations
    assert "first frame for 5 bytes, which a single frame holds" in out[0].violations[0].detail
    # CAN FD single frame escape cut short: the frame says 12 bytes, holds one
    d = isotp.IsoTpDecoder([(0x700, 0x708)])
    assert d.feed(fr(0x700, "00", fd=True, length=12)) == [] and d.ignored == 0
    print("ISO-TP first frames: too long (12 and 32-bit lengths), one a single frame holds, "
          "an FD escape cut short  OK")


def test_isotp_flow_control_edges():
    data = bytes(range(30))

    def start(d: isotp.IsoTpDecoder, t: float) -> None:
        d.feed(fr(0x7E8, b"\x10\x1E" + data[:6], t))

    d = isotp.IsoTpDecoder(isotp.obd_pairs(), wft_max=2)
    start(d, 0)
    assert d.feed(fr(0x7E0, "31", 1, pad=0)) == [] and d.feed(fr(0x7E0, "31", 2, pad=0)) == []
    out = d.feed(fr(0x7E0, "31", 3, pad=0))
    assert out and out[0].error == "wait-limit" and out[0].waits == 3 and out[0].end_ns == T0 + 3 * MS, out
    start(d, 10)
    out = d.feed(fr(0x7E0, "350000", 11, pad=0))            # flow status 5: invalid
    assert out and out[0].error == "invalid-fs" and out[0].data == data[:6], out
    start(d, 20)
    assert d.feed(fr(0x7E0, "30", 21)) == [] and d.ignored == 1   # a flow control of one byte
    print("ISO-TP flow control: WAIT limit, invalid flow status, a flow control too short  OK")


def test_isotp_consecutive_frame_edges():
    data = bytes(range(40))
    # N_Cr longer than N_Bs: a consecutive frame before the flow control, 1.5 s late
    d = isotp.IsoTpDecoder([(0x700, 0x708)], n_bs_ms=2000, n_cr_ms=500)
    d.feed(fr(0x700, b"\x10\x14" + data[:6], 0))
    d.feed(fr(0x700, b"\x21" + data[6:13], 1500))
    d.feed(fr(0x708, "300000", 1501, pad=0))
    out = d.feed(fr(0x700, b"\x22" + data[13:20], 1502, pad=0))
    assert out and out[0].complete and out[0].data == data[:20], out
    assert [v.kind for v in out[0].violations] == ["cf-before-fc", "n_cr"], out[0].violations
    assert out[0].violations[1].detail == "1500 ms after the previous frame"
    # CAN FD: a consecutive frame shorter than the first frame in the middle
    d = isotp.IsoTpDecoder([(0x700, 0x708)])
    d.feed(fr(0x700, b"\x10\x64" + data[:30] + bytes(32), 0, fd=True))     # 62 bytes of 100
    d.feed(fr(0x708, "300000", 1, pad=0))
    assert d.feed(fr(0x700, b"\x21" + bytes(11), 2, fd=True)) == []
    out = d.feed(fr(0x700, b"\x22" + bytes(63), 3, fd=True))
    assert out and out[0].complete and len(out[0].data) == 100, out
    assert [v.kind for v in out[0].violations] == ["cf-length"], out[0].violations
    assert out[0].violations[0].detail == "a consecutive frame of 12 bytes, the first had 64", out[0].violations
    # more than 32 violations: listed up to 32, the rest counted
    d = isotp.IsoTpDecoder([(0x700, 0x708)])
    long = bytes(range(256)) * 2
    d.feed(fr(0x700, b"\x11\xF4" + long[:6], 0))
    d.feed(fr(0x708, "30007F", 0, pad=0))                   # STmin 127 ms, never kept
    pos, sn, out, cfs = 6, 1, [], 0
    while not out and cfs < 100:
        out = d.feed(fr(0x700, bytes([0x20 | sn]) + long[pos:pos + 7], 1 + cfs, pad=0))
        pos += 7
        sn = (sn + 1) & 0xF
        cfs += 1
    assert cfs == 71 and out[0].complete and out[0].data == long[:500], (cfs, out)
    assert len(out[0].violations) == 32 and out[0].more_violations == 38, \
        (len(out[0].violations), out[0].more_violations)
    assert {v.kind for v in out[0].violations} == {"stmin"}
    try:
        d._end(d._data[0x700])
    except RuntimeError as e:
        assert str(e) == "no transfer to end"
    else:
        raise AssertionError("ended a transfer that is not there")
    print("ISO-TP consecutive frames: before the flow control and late (N_Cr), shorter than "
          "the first in the middle, 70 STmin violations (32 listed, 38 counted)  OK")


# ------------------------------------------------------------------ UDS
def test_uds_edges():
    assert uds.nrc_name(0x3B) == uds.nrc_name(0x4F) == "reservedByExtendedDataLinkSecurityDocument"
    assert uds.nrc_name(0x38) == "secureDataTransmissionRequired" and uds.nrc_name(0x60) == "NRC 0x60"
    assert uds.nrc_name(0x95) == uds.nrc_name(0xEF) == "reservedForSpecificConditionsNotCorrect"
    assert uds.nrc_name(0xFF) == "NRC 0xFF" and uds.nrc_name(0x01) == "NRC 0x01"
    assert uds.parse(b"").summary == "empty"
    assert uds.parse(bytes.fromhex("7F2733")).summary == "SecurityAccess negative response: securityAccessDenied"
    assert uds.parse(bytes.fromhex("1181")).summary == "ECUReset hardReset (no positive response wanted)"
    # a response has no suppress bit
    assert uds.parse(bytes.fromhex("5181")).summary == "ECUReset response hardReset"
    m = uds.parse(b"\x7F")
    assert (m.kind, m.sid, m.nrc, m.nrc_name) == ("negative", 0, 0, "NRC 0x00")
    assert uds.parse(bytes.fromhex("BA01")).service == "service 0xBA"

    class Pdu:
        def __init__(self, can_id, reply_id, data, t_ms, complete=True):
            self.can_id, self.reply_id, self.data, self.complete = can_id, reply_id, data, complete
            self.start_ns = self.end_ns = T0 + int(t_ms * MS)

    tr = uds.UdsTracker()
    assert tr.feed(Pdu(0x7E0, 0x7E8, bytes.fromhex("1003"), 0, complete=False)) == []   # broken PDU
    assert tr.feed(Pdu(0x7E8, 0x7E0, b"", 1)) == []                     # empty
    assert tr.feed(Pdu(0x7E8, 0x7E0, bytes.fromhex("5003"), 2)) == []   # answers nothing open
    assert tr._open == {}
    tr.feed(Pdu(0x7E0, 0x7E8, bytes.fromhex("1003"), 10))
    assert tr.feed(Pdu(0x7E8, 0x7E0, bytes.fromhex("6EF190"), 11)) == []   # another service's answer
    done = tr.feed(Pdu(0x7E8, 0x7E0, bytes.fromhex("5003003201F4"), 12))
    assert len(done) == 1 and done[0].complete and done[0].p2_ns == 2 * MS, done
    print("UDS: NRC ranges, summaries of negative / empty / suppressed messages, broken, empty "
          "and unanswered PDUs, an answer of another service  OK")


# ------------------------------------------------------------------ J1939
def test_j1939_describe_edges():
    assert j1939.pgn_name(0xEF00) == "Proprietary A" and j1939.pgn_name(0x1EF00) == "Proprietary A2"
    assert j1939.pgn_name(0x1234) == "PGN 4660"
    for fn, data, msg in ((j1939.parse_name, b"\x00" * 7, "a NAME has 8 bytes"),
                          (j1939.parse_request, b"\x00\x00", "a request has 3 bytes"),
                          (j1939.parse_tp_cm, b"\x10" * 7, "a TP.CM message has 8 bytes"),
                          (j1939.parse_dm1, b"\x00", "a DM1 has at least 2 bytes")):
        try:
            fn(data)
        except ValueError as e:
            assert str(e) == msg, (str(e), msg)
        else:
            raise AssertionError(msg)
    cm = j1939.parse_tp_cm(bytes.fromhex("150000000000EF00"))
    assert (cm.kind, cm.control, cm.pgn) == ("control 0x15", 0x15, 0xEF00)
    # DM1: codes of all zeros / all ones are no codes
    dm = j1939.parse_dm1(bytes.fromhex("0000") + bytes(4) + b"\xFF\xFF\xFF\xFF" + bytes.fromhex("64000103"))
    assert [(c.spn, c.fmi, c.oc) for c in dm.dtcs] == [(100, 1, 3)], dm.dtcs
    assert j1939.describe(fr(0x123, "00")) == {} and j1939.describe(fr(ext(0x1CEBFF00) | CAN_RTR_FLAG, "")) == {}
    dt = j1939.describe(fr(ext(0x1CEBFF00), "0101020304050607"))
    assert dt["tp_dt"] == {"sequence": 1, "data": "01020304050607"}, dt
    ack = j1939.describe(fr(ext(0x18E8FF00), "01FFFFFF21CAFE00"))
    assert ack["ack"] == {"control": 1, "group_function": 0xFF, "address": 0x21, "pgn": 0xFECA}, ack
    assert "ack" not in j1939.describe(fr(ext(0x18E8FF00), "01"))
    claim = j1939.describe(fr(ext(0x18EEFF21), "0102"))
    assert claim["error"] == "a NAME has 8 bytes" and "claim" not in claim, claim
    assert j1939.describe(fr(ext(0x18EAFF00), "EC"))["error"] == "a request has 3 bytes"
    print("J1939: Proprietary A / A2 and unknown PGNs, short NAME / request / TP.CM / DM1, "
          "unknown controls, empty codes, TP.DT and acknowledgement described  OK")


def test_j1939_session_edges():
    d = j1939.J1939Decoder(max_sessions=2)
    assert d.feed(fr(0x123, "00")) == [] and d.feed(fr(ext(0x18FEF100) | CAN_ERR_FLAG, bytes(8))) == []
    assert d.feed(fr(ext(0x1CECFF00), "2014")) == [] and d.ignored == 1       # TP.CM cut short
    assert d.feed(fr(ext(0x1CEC00F9), "110201FFFF00EF00")) == [] and d.ignored == 2   # CTS of no session
    assert d.feed(fr(ext(0x1CEC00F9), "13140003FF00EF00")) == [] and d.ignored == 3   # EoMA of no session
    assert d.feed(fr(ext(0x1CEBFF00), "01AABBCCDDEEFF00")) == [] and d.ignored == 4   # TP.DT of no session
    # too long, a bad size: ended at once
    out = d.feed(fr(ext(0x1CECFF00), "20FA0700FFCAFE00"))      # 2042 bytes
    assert out and out[0].error == "too-long" and not out[0].complete, out
    out = d.feed(fr(ext(0x1CECFF00), "20140001FFCAFE00"))      # 20 bytes in one packet
    assert out and out[0].error == "bad size", out
    # a second RTS of the same pair interrupts the first; a third pair finds no room
    d.feed(fr(ext(0x1CECF900), "10140003FF00EF00", 10))
    out = d.feed(fr(ext(0x1CECF900), "10140003FF00EF00", 11))
    assert out and out[0].error == "interrupted" and out[0].transport == "RTS/CTS", out
    d.feed(fr(ext(0x1CECFF01), "200E0002FFCAFE00", 12))
    assert d.feed(fr(ext(0x1CECFF02), "200E0002FFCAFE00", 13)) == [] and d.ignored == 5
    # TP.DT before the CTS: not taken; a CTS of 0 packets holds the connection (T4)
    assert d.feed(fr(ext(0x1CEBF900), "0101020304050607", 14)) == [] and d.ignored == 6
    d.feed(fr(ext(0x1CEC00F9), "1100FFFFFF00EF00", 15))
    assert d.expire(T0 + 15 * MS + 1000 * MS) == []
    out = d.expire(T0 + 15 * MS + 1100 * MS)
    assert len(out) == 1 and out[0].error == "timeout" and out[0].sa == 0, out
    # an EoMA before every byte came
    d.feed(fr(ext(0x1CECF900), "10140003FF00EF00", 2000))
    d.feed(fr(ext(0x1CEC00F9), "110301FFFF00EF00", 2001))
    d.feed(fr(ext(0x1CEBF900), "0101020304050607", 2002))
    out = d.feed(fr(ext(0x1CEC00F9), "13140003FF00EF00", 2003))
    assert out and out[0].error == "acknowledged short" and out[0].data == bytes(range(1, 8)), out
    assert out[0].end_ns == T0 + 2003 * MS
    print("J1939 sessions: non-J1939 frames, short TP.CM, stray CTS / EoMA / TP.DT, too long, "
          "bad size, interrupted, no room, CTS hold (T4), EoMA too early  OK")


# ------------------------------------------------------------------ CANopen
def test_canopen_describe_edges():
    for cob, name in ((0x180, "COB-ID 0x180"), (0x680, "COB-ID 0x680"), (0x105, "COB-ID 0x105"),
                      (0x005, "COB-ID 0x005"), (0x7FF, "COB-ID 0x7FF"), (0x8705, "heartbeat node 5")):
        assert canopen.object_name(cob) == name, (hex(cob), canopen.object_name(cob))
    assert canopen.emcy_text(0xA123) == "error code 0xA123" and canopen.emcy_text(0xFF42) == "device specific"
    assert canopen.abort_text(0x12345678) == "abort code 0x12345678"
    t = canopen.describe(fr(0x100, "0102"))
    assert t["kind"] == "time" and t["error"] == "a TIME object has 6 bytes" and "time" not in t
    assert canopen.describe(fr(0x7E4, "11"))["kind"] == canopen.describe(fr(0x7E5, "04"))["kind"] == "lss"
    assert "kind" not in canopen.describe(fr(0x680, "00"))       # outside the predefined set
    short_nmt = canopen.describe(fr(0x000, "01"))
    assert short_nmt["kind"] == "nmt" and "command" not in short_nmt
    assert canopen.sdo_frame(b"", True) == {"error": "empty SDO frame"}
    # every command specifier, from either side
    cases = [
        ("2100200014000000", True, {"command": "initiate download", "index": 0x2000, "subindex": 0,
                                    "expedited": False, "size": 20}),
        ("2000200000000000", True, {"command": "initiate download", "index": 0x2000, "subindex": 0,
                                    "expedited": False}),
        ("0B41424344000000", True, {"command": "download segment", "toggle": 0, "last": True,
                                    "data": "4142"}),
        ("1641424344454647", True, {"command": "download segment", "toggle": 1, "last": False,
                                    "data": "41424344"}),
        ("6000000000000000", True, {"command": "upload segment", "toggle": 0}),
        ("7000000000000000", True, {"command": "upload segment", "toggle": 1}),
        ("A3", True, {"command": "block upload", "subcommand": 3}),
        ("A17F400000000000", True, {"command": "block upload", "subcommand": 1}),
        ("A27F400000000000", True, {"command": "block upload", "ackseq": 127, "blksize": 64,
                                    "subcommand": 2}),
        ("A2", True, {"command": "block upload", "subcommand": 2}),
        ("A0081000147F0000", True, {"command": "block upload", "index": 0x1008, "subindex": 0,
                                    "subcommand": 0}),
        ("D534120000000000", True, {"command": "block download", "subcommand": 1}),
        ("C2001F0114000000", True, {"command": "block download", "index": 0x1F00, "subindex": 1,
                                    "subcommand": 2}),
        ("E000000000000000", True, {"command": "command specifier 7"}),
        ("4308100001020304", False, {"command": "initiate upload response", "index": 0x1008,
                                     "subindex": 0, "expedited": True, "data": "01020304"}),
        ("4108100005000000", False, {"command": "initiate upload response", "index": 0x1008,
                                     "subindex": 0, "expedited": False, "size": 5}),
        ("6000100000000000", False, {"command": "initiate download response", "index": 0x1000,
                                     "subindex": 0}),
        ("1B48690000000000", False, {"command": "upload segment", "toggle": 1, "last": True,
                                     "data": "4869"}),
        ("3000000000000000", False, {"command": "download segment response", "toggle": 1}),
        ("A2037F0000000000", False, {"command": "block download response", "ackseq": 3,
                                     "blksize": 127, "subcommand": 2}),
        ("C6001F010A000000", False, {"command": "block upload response", "index": 0x1F00,
                                     "subindex": 1, "subcommand": 2}),
        ("8000990000000206", False, {"command": "abort", "index": 0x9900, "subindex": 0,
                                     "abort_code": 0x06020000,
                                     "abort_text": "Object does not exist in the object dictionary"}),
        ("80", True, {"command": "abort", "index": None, "subindex": None, "abort_code": 0,
                      "abort_text": "abort code 0x00000000"}),
    ]
    for data, client, want in cases:
        got = canopen.sdo_frame(bytes.fromhex(data), client)
        assert got == want, (data, client, got, want)
    print("CANopen: COB-IDs outside the set, unknown EMCY classes and abort codes, short TIME, "
          "LSS, every SDO command specifier from client and server  OK")


def test_j1939_packets_sent_again():
    """A CTS that asks for a packet already sent: it takes the place of the first one."""
    data = bytes(range(20))
    cm, dt, back = ext(0x1CECF900), ext(0x1CEBF900), ext(0x1CEC00F9)
    for again in (1, 2):
        d = j1939.J1939Decoder()
        d.feed(fr(cm, "1014000303" "00EF00", 0))
        d.feed(fr(back, "110301FFFF00EF00", 1))
        d.feed(fr(dt, b"\x01" + data[0:7], 2))
        d.feed(fr(dt, b"\x02" + bytes(7), 3))                       # (damaged at the receiver)
        d.feed(fr(back, f"11{4 - again:02X}{again:02X}FFFF00EF00", 4))
        out = []
        for n in range(again, 4):
            out += d.feed(fr(dt, bytes([n]) + data[7 * (n - 1):7 * n].ljust(7, b"\xff"), 4 + n))
        assert len(out) == 1 and out[0].complete and out[0].data == data, (again, out)
    print("J1939 transport: packets sent again on request replace the first ones  OK")


def test_canopen_abort_in_a_block():
    """The sender's abort in the middle of a sub-block ends the transfer as an abort."""
    tr = canopen.SdoTracker()
    for f in (fr(0x605, "C2001F0114000000"), fr(0x585, "A4001F017F000000"),
              fr(0x605, "0101020304050607")):
        assert tr.feed(f) == []
    out = tr.feed(fr(0x605, "80001F0100000405"))
    assert len(out) == 1 and (out[0].error, out[0].abort_code, out[0].aborted_by) == \
        ("abort", 0x05040000, "client"), out
    # an upload: the server sends the segments, and may abort
    tr = canopen.SdoTracker()
    for f in (fr(0x605, "A0001F017F000000"), fr(0x585, "C2001F0114000000"), fr(0x605, "A3"),
              fr(0x585, "0101020304050607")):
        assert tr.feed(f) == []
    out = tr.feed(fr(0x585, "80001F0100000206"))
    assert len(out) == 1 and (out[0].error, out[0].abort_code, out[0].aborted_by) == \
        ("abort", 0x06020000, "server"), out
    print("CANopen: an abort by the sender inside a block transfer keeps its code  OK")


def test_canopen_tracker_edges():
    tr = canopen.SdoTracker(max_size=16)

    def run(*frames: Frame) -> list[canopen.SdoTransfer]:
        out: list[canopen.SdoTransfer] = []
        for f in frames:
            out += tr.feed(f)
        return out

    # frames the tracker does not follow
    assert run(fr(0x605 | CAN_RTR_FLAG, ""), fr(ext(0x605), "40"), fr(0x185, "00"), fr(0x580, "40"),
               fr(0x605, "")) == []
    assert tr._open == {} and tr._last == {}
    # an abort with no transfer open still ends one
    out = run(fr(0x605, "8000200100000105", 1))
    assert len(out) == 1 and (out[0].error, out[0].aborted_by, out[0].index, out[0].subindex) == \
        ("abort", "client", 0x2000, 1) and out[0].abort_text.startswith("abort code"), out
    # a client frame that continues nothing, a server frame of no transfer
    assert run(fr(0x605, "0041424344454647", 2), fr(0x585, "2000000000000000", 3)) == []
    # a new initiate interrupts the transfer before it
    out = run(fr(0x605, "4000100000000000", 4), fr(0x605, "2300100011223344", 5))
    assert [t.error for t in out] == ["interrupted"] and out[0].direction == "upload", out
    run(fr(0x585, "6000100000000000", 6))
    # segmented download: too long, then a wrong toggle in the server's answer
    out = run(fr(0x605, "2100200040000000", 10), fr(0x585, "6000200000000000", 11),
              fr(0x605, "0001020304050607", 12), fr(0x585, "2000000000000000", 13),
              fr(0x605, "1001020304050607", 14), fr(0x585, "3000000000000000", 15),
              fr(0x605, "0001020304050607", 16))
    assert out and out[0].error == "too-long" and len(out[0].data) == 21, out
    out = run(fr(0x605, "210020000B000000", 20), fr(0x585, "6000200000000000", 21),
              fr(0x605, "0001020304050607", 22), fr(0x585, "3000000000000000", 23))
    assert out and out[0].error == "toggle", out
    # segmented upload: wrong toggle in the client's request, in the server's segment, too long
    out = run(fr(0x605, "4008100000000000", 30), fr(0x585, "4108100014000000", 31),
              fr(0x605, "7000000000000000", 32))
    assert out and out[0].error == "toggle" and out[0].direction == "upload", out
    out = run(fr(0x605, "4008100000000000", 33), fr(0x585, "4108100014000000", 34),
              fr(0x605, "6000000000000000", 35), fr(0x585, "1041424344454647", 36))
    assert out and out[0].error == "toggle", out
    out = run(fr(0x605, "4008100000000000", 37), fr(0x585, "4108100040000000", 38),
              fr(0x605, "6000000000000000", 39), fr(0x585, "0041424344454647", 40),
              fr(0x605, "7000000000000000", 41), fr(0x585, "1041424344454647", 42),
              fr(0x605, "6000000000000000", 43), fr(0x585, "0041424344454647", 44))
    assert out and out[0].error == "too-long" and len(out[0].data) == 21, out
    # a server frame out of place is let be
    run(fr(0x605, "4008100000000000", 50))
    assert run(fr(0x585, "E000000000000000", 51)) == [] and 5 in tr._open
    tr._open.clear()
    # block download: a segment out of sequence; too long; an ack beyond the last segment
    blob = bytes(range(40))
    out = run(fr(0x605, "C2001F0128000000", 60), fr(0x585, "A0001F017F000000", 61),
              fr(0x605, b"\x01" + blob[0:7], 62), fr(0x605, b"\x03" + blob[7:14], 63))
    assert out and out[0].error == "sequence" and out[0].data == blob[:7], out
    out = run(fr(0x605, "C2001F0128000000", 70), fr(0x585, "A0001F017F000000", 71),
              fr(0x605, b"\x01" + blob[0:7], 72), fr(0x605, b"\x02" + blob[7:14], 73),
              fr(0x605, b"\x03" + blob[14:21], 74), fr(0x605, b"\x04" + blob[21:28], 75))
    assert out and out[0].error == "too-long" and len(out[0].data) == 28, out
    out = run(fr(0x605, "C2001F0128000000", 80), fr(0x585, "A0001F017F000000", 81),
              fr(0x605, b"\x01" + blob[0:7], 82), fr(0x605, b"\x82" + blob[7:14], 83),
              fr(0x585, "A2057F0000000000", 84))
    assert out and out[0].error == "sequence" and out[0].data == blob[:14], out
    print("CANopen SDO tracker: frames not followed, an abort without a transfer, stray "
          "segments, interrupted transfers, toggle errors both ways, too-long transfers, "
          "block sequence errors and acks beyond the last segment  OK")


# ------------------------------------------------------------------ seeded round trips
def _isotp_send(rnd: random.Random, payload: bytes, a: int, b: int, *, fd: bool, addr: tuple | None,
                t: float) -> tuple[list[Frame], float]:
    """The frames of one ISO-TP transfer of `payload` from a (flow control on b), with the
    receiver's flow control frames, as a sender and receiver that keep the rules send them."""
    dl = 64 if fd else 8
    pre, fc_pre = (bytes([addr[0]]), bytes([addr[1]])) if addr else (b"", b"")
    room = dl - len(pre)
    n = len(payload)
    frames: list[Frame] = []

    def add(cid: int, body: bytes, p: bytes) -> None:
        nonlocal t
        t += rnd.choice((0.5, 1, 2))
        frames.append(fr(cid, p + body, t, fd=fd, pad=0xCC))

    if n <= min(7, room - 1):
        add(a, bytes([n]) + payload, pre)
        return frames, t
    if fd and n <= room - 2:
        add(a, bytes([0, n]) + payload, pre)
        return frames, t
    if n <= 4095:
        head = bytes([0x10 | n >> 8, n & 0xFF])
    else:
        head = b"\x10\x00" + n.to_bytes(4, "big")
    pos = room - len(head)
    add(a, head + payload[:pos], pre)
    bs = rnd.choice((0, 0, 1, 2, 5))
    add(b, bytes([0x30, bs, 0]), fc_pre)
    sn, sent = 1, 0
    while pos < n:
        add(a, bytes([0x20 | sn]) + payload[pos:pos + room - 1], pre)
        pos += room - 1
        sn = (sn + 1) & 0xF
        sent += 1
        if bs and sent == bs and pos < n:
            add(b, bytes([0x30, bs, 0]), fc_pre)
            sent = 0
    return frames, t


def test_isotp_round_trips():
    t0 = time.monotonic()
    for seed in range(300):
        rnd = random.Random(seed)
        fd = rnd.random() < 0.3
        addr = (0x12, 0xF1) if not fd and rnd.random() < 0.3 else None
        a, b = (0x6F1, 0x612) if addr else rnd.choice(((0x7E0, 0x7E8), (0x7E8, 0x7E0),
                                                       (ext(0x18DA10F1), ext(0x18DAF110))))
        d = isotp.IsoTpDecoder([(a, b) + (addr or ())] if not a & CAN_EFF_FLAG else (),
                               normal_fixed=bool(a & CAN_EFF_FLAG))
        n = rnd.choice((1, 6, 7, 8, 62, 63, rnd.randrange(1, 300), rnd.randrange(4000, 4200) if fd
                        else rnd.randrange(300, 4096)))
        payload = bytes(rnd.randrange(256) for _ in range(n))
        frames, _t = _isotp_send(rnd, payload, a, b, fd=fd, addr=addr, t=0)
        out = []
        for f in frames:
            out += d.feed(f)
        try:
            assert len(out) == 1, out
            p = out[0]
            assert p.complete and p.error == "" and p.data == payload and p.length == n, p.error
            assert p.violations == [] and p.can_id == a and p.fd == fd, p.violations
            assert p.frames == sum(1 for f in frames if f.can_id == a), p.frames
            assert p.address == (addr[0] if addr else None)
        except AssertionError:
            print(f"isotp round trip: seed {seed} (n={n}, fd={fd}, addr={addr}) failed")
            raise
    print(f"ISO-TP round trips: 300 random payloads (seeds 0..299; classic, extended addressing, "
          f"FD, 29-bit fixed, block sizes) reassembled as sent in {time.monotonic() - t0:.1f} s  OK")


def test_j1939_round_trips():
    d = j1939.J1939Decoder()
    t = 0.0
    rts = 0
    for seed in range(200):
        rnd = random.Random(seed)
        n = rnd.choice((9, 14, 15, 1785, rnd.randrange(9, 1786)))
        payload = bytes(rnd.randrange(256) for _ in range(n))
        packets = -(-n // 7)
        pgn = rnd.choice((0xFECA, 0xFEEC, 0xEF00, 0x1EF00))
        sa, da = rnd.randrange(0xFE), rnd.randrange(0xFE)
        bam = rnd.random() < 0.5
        out: list[j1939.J1939Message] = []

        def send(cid: int, data: bytes) -> None:
            nonlocal t
            t += 1
            out.extend(d.feed(fr(cid, data, t)))

        head = n.to_bytes(2, "little")
        tail = pgn.to_bytes(3, "little")
        dt = [bytes([i + 1]) + payload[7 * i:7 * i + 7].ljust(7, b"\xFF") for i in range(packets)]
        if bam:
            send(j1939.make_id(j1939.PGN_TP_CM, sa, 0xFF, 7), b"\x20" + head + bytes([packets, 0xFF]) + tail)
            for p in dt:
                send(j1939.make_id(j1939.PGN_TP_DT, sa, 0xFF, 7), p)
        else:
            rts += 1
            send(j1939.make_id(j1939.PGN_TP_CM, sa, da, 7), b"\x10" + head + bytes([packets, 0xFF]) + tail)
            i = 0
            while i < packets:
                k = min(rnd.randrange(1, 20), packets - i)
                send(j1939.make_id(j1939.PGN_TP_CM, da, sa, 7), bytes([0x11, k, i + 1, 0xFF, 0xFF]) + tail)
                for p in dt[i:i + k]:
                    send(j1939.make_id(j1939.PGN_TP_DT, sa, da, 7), p)
                i += k
            send(j1939.make_id(j1939.PGN_TP_CM, da, sa, 7), b"\x13" + head + bytes([packets, 0xFF]) + tail)
        try:
            assert len(out) == 1, out
            m = out[0]
            assert m.complete and m.data == payload and (m.pgn, m.sa) == (pgn, sa), (m.error, m.pgn)
            assert m.transport == ("BAM" if bam else "RTS/CTS") and m.da == (0xFF if bam else da)
            assert m.packets == packets
        except AssertionError:
            print(f"j1939 round trip: seed {seed} (n={n}, bam={bam}) failed")
            raise
    # each EoMA came after the last packet had ended its session: taken for nothing
    assert d._sessions == {} and d.ignored == rts > 50, (d.ignored, rts)
    print("J1939 round trips: 200 random messages (seeds 0..199) of 9..1785 bytes by BAM and "
          "RTS/CTS (random CTS windows, EoMA) reassembled as sent  OK")


def _sdo_frames(rnd: random.Random, payload: bytes, upload: bool, mode: str) -> list[tuple[bool, bytes]]:
    """(client?, data) of one SDO transfer of `payload` as a client and server send them."""
    idx, sub = rnd.randrange(0x1000, 0x6000), rnd.randrange(256)
    mux = idx.to_bytes(2, "little") + bytes([sub])
    n = len(payload)
    out: list[tuple[bool, bytes]] = []
    if mode == "expedited":
        e = bytes([0x03 | (4 - n) << 2])           # expedited, size indicated: 1..4 bytes
        if upload:
            out += [(True, b"\x40" + mux + bytes(4)),
                    (False, bytes([0x40 | e[0]]) + mux + payload.ljust(4, b"\x00"))]
        else:
            out += [(True, bytes([0x20 | e[0]]) + mux + payload.ljust(4, b"\x00")),
                    (False, b"\x60" + mux + bytes(4))]
        return out
    size = n.to_bytes(4, "little")
    if mode == "segmented":
        segs = [payload[i:i + 7] for i in range(0, n, 7)] or [b""]
        if upload:
            out += [(True, b"\x40" + mux + bytes(4)), (False, b"\x41" + mux + size)]
        else:
            out += [(True, b"\x21" + mux + size), (False, b"\x60" + mux + bytes(4))]
        for i, s in enumerate(segs):
            toggle = (i & 1) << 4
            last = 1 if i == len(segs) - 1 else 0
            seg = bytes([toggle | (7 - len(s)) << 1 | last]) + s.ljust(7, b"\x00")
            if upload:
                out += [(True, bytes([0x60 | toggle]) + bytes(7)), (False, seg)]
            else:
                out += [(True, seg), (False, bytes([0x20 | toggle]) + bytes(7))]
        return out
    # block: sub-blocks of blksize segments, CRC
    blk = rnd.choice((1, 2, 3, 127))
    crc = canopen.crc16_ccitt(payload).to_bytes(2, "little")
    sender = not upload                     # the side that sends the data (client: True)
    if upload:
        out += [(True, b"\xA4" + mux + bytes([blk]) + bytes(3)), (False, b"\xC6" + mux + size),
                (True, b"\xA3" + bytes(7))]
    else:
        out += [(True, b"\xC6" + mux + size), (False, b"\xA4" + mux + bytes([blk]) + bytes(3))]
    segs = [payload[i:i + 7] for i in range(0, n, 7)] or [b""]
    i = 0
    while i < len(segs):
        chunk = segs[i:i + blk]
        for j, s in enumerate(chunk):
            last = 0x80 if i + j == len(segs) - 1 else 0
            out.append((sender, bytes([(j + 1) | last]) + s.ljust(7, b"\x00")))
        out.append((not sender, bytes([0xA2, len(chunk), blk]) + bytes(5)))
        i += len(chunk)
    unused = 7 - len(segs[-1])
    end = bytes([0xC1 | unused << 2]) + crc + bytes(5)
    out += [(sender, end), (not sender, b"\xA1" + bytes(7))]
    return out


def test_sdo_round_trips():
    tr = canopen.SdoTracker()
    t = 0.0
    for seed in range(240):
        rnd = random.Random(seed)
        mode = ("expedited", "segmented", "block")[seed % 3]
        n = rnd.randrange(1, 5) if mode == "expedited" else rnd.choice((0, 1, 7, 8, 14, rnd.randrange(1, 600)))
        if mode == "block" and n == 0:
            n = 1
        payload = bytes(rnd.randrange(256) for _ in range(n))
        node, upload = rnd.randrange(1, 128), rnd.random() < 0.5
        out: list[canopen.SdoTransfer] = []
        for client, data in _sdo_frames(rnd, payload, upload, mode):
            t += 1
            out += tr.feed(fr((0x600 if client else 0x580) + node, data, t))
        try:
            assert len(out) == 1, out
            x = out[0]
            assert x.complete and x.error == "" and (x.node, x.mode) == (node, mode), (x.error, x.mode)
            assert x.direction == ("upload" if upload else "download")
            assert x.data == payload, (x.data.hex(), payload.hex())
            if mode == "block":
                assert x.crc_ok is True and x.size == n
            elif mode == "segmented":
                assert x.size == n
        except AssertionError:
            print(f"sdo round trip: seed {seed} ({mode}, n={n}, upload={upload}) failed")
            raise
    assert tr._open == {}
    print("CANopen SDO round trips: 240 random transfers (seeds 0..239) expedited, segmented "
          "and block (sub-blocks of 1..127, CRC), both ways, come back as sent  OK")


# ------------------------------------------------------------------ seeded fuzz
def test_fuzz_random_frames():
    """Random frames on the identifiers the decoders follow: nothing raises, every result
    holds together, the decoders' state stays bounded."""
    ids = [0x7E0, 0x7E8, 0x7DF, 0x6F1, 0x612, 0x000, 0x080, 0x100, 0x085, 0x185, 0x585, 0x605,
           0x705, 0x7E4, ext(0x18DA10F1), ext(0x18DAF110), ext(0x18DB33F1), ext(0x1CECFF00),
           ext(0x1CEBFF00), ext(0x1CECF900), ext(0x1CEC00F9), ext(0x1CEBF900), ext(0x18EEFF21),
           ext(0x18EAFF00), ext(0x18FECA00), ext(0x18E8FF00)]
    heads = [0x00, 0x01, 0x02, 0x07, 0x10, 0x11, 0x13, 0x20, 0x21, 0x22, 0x2F, 0x30, 0x31, 0x32,
             0x3F, 0x40, 0x41, 0x43, 0x60, 0x80, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xC1, 0xC2, 0xC6, 0xFF]
    t0 = time.monotonic()
    counts = {"isotp": 0, "uds": 0, "j1939": 0, "sdo": 0}
    for seed in range(30):
        rnd = random.Random(seed)
        tp = isotp.IsoTpDecoder(isotp.obd_pairs() + [(0x6F1, 0x612, 0x12, 0xF1)], normal_fixed=True,
                                n_bs_ms=rnd.choice((50, 1000)), n_cr_ms=rnd.choice((50, 1000)),
                                wft_max=rnd.choice((0, 2)), max_length=rnd.choice((64, 1 << 20)))
        tr = uds.UdsTracker(p2_ms=10, p2_star_ms=100)
        jd = j1939.J1939Decoder(max_sessions=4)
        sd = canopen.SdoTracker(max_size=rnd.choice((32, 1 << 20)), timeout_ms=200)
        t = 0.0
        try:
            for _ in range(500):
                t += rnd.choice((0.1, 1, 5, 60, 300))
                cid = rnd.choice(ids) if rnd.random() < 0.9 else rnd.randrange(0x800)
                if rnd.random() < 0.03:
                    cid |= rnd.choice((CAN_RTR_FLAG, CAN_ERR_FLAG))
                fd = rnd.random() < 0.15
                n = rnd.choice(FD_LENGTHS) if fd else rnd.randrange(9)
                data = bytes([rnd.choice(heads)] if n else []) + bytes(rnd.randrange(256) for _ in range(n - 1))
                f = fr(cid, data, t, fd=fd)
                for p in tp.feed(f):
                    counts["isotp"] += 1
                    assert isinstance(p.data, bytes) and len(p.violations) <= isotp.MAX_VIOLATIONS
                    assert p.complete == (p.error == "")
                    assert not p.complete or len(p.data) == p.length
                    assert p.start_ns <= p.end_ns
                    for ex in tr.feed(p):
                        counts["uds"] += 1
                        assert ex.complete or ex.timed_out or ex.superseded, ex
                        assert isinstance(ex.request.summary, str)
                for m in jd.feed(f):
                    counts["j1939"] += 1
                    assert m.complete == (m.error == "") and isinstance(m.name, str)
                    assert m.start_ns <= m.end_ns and len(m.data) <= j1939.TP_MAX
                for x in sd.feed(f):
                    counts["sdo"] += 1
                    assert x.complete == (x.error == "") and x.start_ns <= x.end_ns
                    assert len(x.data) <= sd.max_size + 14
                    assert x.crc_ok is not False or x.error == "crc"
                for describe in (canopen.describe, j1939.describe):
                    info = describe(f)
                    assert isinstance(info, dict)
                uds.parse(f.data)
                assert len(jd._sessions) <= 4 and len(sd._open) <= 127
            tp.expire(T0 + 10**15), tr.expire(T0 + 10**15), jd.expire(T0 + 10**15), sd.expire(T0 + 10**15)
            assert all(ch.pdu is None for ch in tp._data.values()) and jd._sessions == {} and sd._open == {}
        except Exception:
            print(f"decoder fuzz: seed {seed} failed")
            raise
    assert all(v > 20 for v in counts.values()), counts
    print(f"fuzz: 30 x 500 random frames (seeds 0..29) through ISO-TP, UDS, J1939, CANopen in "
          f"{time.monotonic() - t0:.1f} s, results consistent {counts}  OK")


def main():
    test_isotp_frames_that_fit_nothing()
    test_isotp_first_frame_edges()
    test_isotp_flow_control_edges()
    test_isotp_consecutive_frame_edges()
    test_uds_edges()
    test_j1939_describe_edges()
    test_j1939_session_edges()
    test_j1939_packets_sent_again()
    test_canopen_describe_edges()
    test_canopen_abort_in_a_block()
    test_canopen_tracker_edges()
    test_isotp_round_trips()
    test_j1939_round_trips()
    test_sdo_round_trips()
    test_fuzz_random_frames()
    print("\nPASS: CAN protocol decoders, edges")


if __name__ == "__main__":
    main()
