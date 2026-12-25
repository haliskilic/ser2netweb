"""Protocol decoders (ser2netweb/can/decode): ISO-TP, UDS, J1939, CANopen.

  * ISO-TP: single / first / consecutive / flow control frames, classic and CAN FD (escape
    sequences, CAN_DL > 8), extended addressing, normal fixed 29-bit pairs; sequence errors,
    overflow, WAIT, interrupted transfers; STmin, block size, N_Bs and N_Cr judged by the
    frames' own time stamps;
  * UDS: service and response code names, response pending, request / response pairing with
    P2 and P2*, suppressed responses, time-outs, functional requests;
  * J1939: identifier parts (PDU1 / PDU2, data pages), names, address claim NAME, request,
    TP.CM BAM and RTS/CTS with TP.DT, aborts, sequence errors, time-outs, DM1 codes;
  * CANopen: COB-IDs, NMT, heartbeat / boot-up / node guarding, EMCY, SYNC, TIME, PDOs, SDO
    expedited / segmented / block transfers both ways with toggle, sequence, CRC and abort.

Pure: binds nothing. Run: python3 tests/can/test_can_decode.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.can.decode import canopen, isotp, j1939, uds
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_RTR_FLAG, F_FD, F_BRS, FD_LENGTHS, Frame

MS = 1_000_000
T0 = 1_700_000_000 * 10**9


def fr(can_id: int, data: bytes | str, t_ms: float = 0.0, *, fd: bool = False, pad: int | None = None,
       rtr: bool = False) -> Frame:
    if isinstance(data, str):
        data = bytes.fromhex(data)
    if pad is not None:
        n = len(data) if fd else 8
        if fd:
            n = next(x for x in FD_LENGTHS if x >= len(data))
        data = data.ljust(n, bytes([pad]))
    flags = (F_FD | F_BRS) if fd else 0
    return Frame(0, T0 + int(t_ms * MS), 0, can_id | (CAN_RTR_FLAG if rtr else 0), flags,
                 len(data), b"" if rtr else data, 0)


# ------------------------------------------------------------------ ISO-TP
def test_isotp_single_and_multi_frame():
    d = isotp.IsoTpDecoder(isotp.obd_pairs())
    out = d.feed(fr(0x7E0, "0210035555555555"))
    assert len(out) == 1 and out[0].data == b"\x10\x03" and out[0].complete, out
    assert out[0].can_id == 0x7E0 and out[0].reply_id == 0x7E8 and out[0].frames == 1
    vin = b"\x62\xF1\x90" + b"WVWZZZ1KZAW123456"          # 20 bytes
    assert d.feed(fr(0x7E8, b"\x10\x14" + vin[:6], 0)) == []
    assert d.feed(fr(0x7E0, "300A0A", 5, pad=0)) == []       # FC: CTS, BS 10, STmin 10 ms
    assert d.feed(fr(0x7E8, b"\x21" + vin[6:13], 16)) == []
    out = d.feed(fr(0x7E8, b"\x22" + vin[13:20], 21))        # 5 ms after the previous: < STmin
    assert len(out) == 1, out
    p = out[0]
    assert p.data == vin and p.complete and p.frames == 3 and p.length == 20
    assert (p.start_ns, p.end_ns) == (T0, T0 + 21 * MS) and p.stmin == 0x0A and p.block_size == 10
    assert [v.kind for v in p.violations] == ["stmin"], p.violations
    # functional request (7DF): single frames only
    out = d.feed(fr(0x7DF, "02010C", 30, pad=0xCC))
    assert out[0].data == b"\x01\x0C" and out[0].reply_id is None
    print("ISO-TP: single frames, first + flow control + consecutive frames, STmin violation, "
          "functional requests  OK")


def test_isotp_fd_escapes():
    d = isotp.IsoTpDecoder([(0x700, 0x708)])
    payload = bytes(range(62))
    out = d.feed(fr(0x700, b"\x00\x3E" + payload, fd=True))      # SF escape: SF_DL in byte 2
    assert out and out[0].data == payload and out[0].fd, out
    big = bytes(i & 0xFF for i in range(5000))
    t = 0.0
    assert d.feed(fr(0x700, b"\x10\x00" + (5000).to_bytes(4, "big") + big[:58], t, fd=True)) == []
    t += 1
    d.feed(fr(0x708, "300000", t, pad=0))
    pos, sn = 58, 1
    out = []
    while pos < len(big):
        t += 1
        chunk = big[pos:pos + 63]
        out = d.feed(fr(0x700, bytes([0x20 | sn]) + chunk, t, fd=True, pad=0xAA))
        pos += 63
        sn = (sn + 1) & 0x0F
    assert len(out) == 1 and out[0].data == big and out[0].complete and out[0].frames == 80, out[0:1]
    assert out[0].violations == [], out[0].violations
    print("ISO-TP over CAN FD: single frame escape (CAN_DL > 8), 32-bit first frame length, "
          "sequence numbers wrapping  OK")


def test_isotp_extended_and_fixed_addressing():
    d = isotp.IsoTpDecoder([(0x6F1, 0x612, 0x12, 0xF1)])
    assert d.feed(fr(0x6F1, "12021003", pad=0)) and d.feed(fr(0x6F1, "13021003", pad=0)) == []
    data = bytes(range(1, 13))
    d.feed(fr(0x6F1, b"\x12\x10\x0C" + data[:5], 0))
    d.feed(fr(0x612, "F1300000", 1, pad=0))
    d.feed(fr(0x6F1, b"\x12\x21" + data[5:11], 2))
    out = d.feed(fr(0x6F1, b"\x12\x22" + data[11:], 3, pad=0))
    assert out and out[0].data == data and out[0].address == 0x12, out
    # normal fixed addressing: 18DA<TA><SA>, its flow control on 18DA<SA><TA>
    d = isotp.IsoTpDecoder(normal_fixed=True)
    req, resp = 0x18DA10F1 | CAN_EFF_FLAG, 0x18DAF110 | CAN_EFF_FLAG
    d.feed(fr(req, b"\x10\x0A" + data[:6], 0))
    d.feed(fr(resp, "300000", 1, pad=0))
    out = d.feed(fr(req, b"\x21" + data[6:10], 2, pad=0))
    assert out and out[0].data == data[:10] and out[0].reply_id == resp, out
    print("ISO-TP: extended addressing (address byte per direction), normal fixed 29-bit pairs  OK")


def test_isotp_errors_and_timing():
    data = bytes(range(30))

    def start(d: isotp.IsoTpDecoder, t: float = 0) -> None:
        d.feed(fr(0x7E8, b"\x10\x1E" + data[:6], t))

    d = isotp.IsoTpDecoder(isotp.obd_pairs())
    start(d)
    d.feed(fr(0x7E0, "300000", 1, pad=0))
    out = d.feed(fr(0x7E8, b"\x22" + data[6:13], 2))
    assert out and out[0].error == "sequence" and not out[0].complete, out
    # overflow
    start(d, 10)
    out = d.feed(fr(0x7E0, "320000", 11, pad=0))
    assert out and out[0].error == "overflow", out
    # WAIT, then clear to send: completes, waits counted
    start(d, 20)
    d.feed(fr(0x7E0, "310000", 21, pad=0))
    d.feed(fr(0x7E0, "300000", 22, pad=0))
    for i, t in enumerate((23, 24, 25, 26)):
        out = d.feed(fr(0x7E8, bytes([0x21 + i]) + data[6 + 7 * i:13 + 7 * i], t, pad=0))
    assert out and out[0].complete and out[0].waits == 1, out
    # block size 2, then a consecutive frame without the next flow control
    start(d, 40)
    d.feed(fr(0x7E0, "300200", 41, pad=0))
    for i, t in enumerate((42, 43, 44, 45)):
        out = d.feed(fr(0x7E8, bytes([0x21 + i]) + data[6 + 7 * i:13 + 7 * i], t, pad=0))
    assert out and out[0].complete and [v.kind for v in out[0].violations] == ["block-size"], out
    # no flow control within N_Bs: the next frame's time ends it
    start(d, 100)
    out = d.feed(fr(0x123, "00", 1200))
    assert out and out[0].error == "timeout" and out[0].violations[0].kind == "n_bs", out
    # no consecutive frame within N_Cr: expire() at the caller's time
    start(d, 2000)
    d.feed(fr(0x7E0, "300000", 2001, pad=0))
    d.feed(fr(0x7E8, b"\x21" + data[6:13], 2002))
    assert d.expire(T0 + 2900 * MS) == []
    out = d.expire(T0 + 3100 * MS)
    assert out and out[0].error == "timeout" and out[0].violations[-1].kind == "n_cr", out
    # a new single frame in the middle of a transfer ends it as interrupted
    start(d, 4000)
    out = d.feed(fr(0x7E8, "03410C00", 4001, pad=0))
    assert [p.error for p in out] == ["interrupted", ""] and out[1].data == b"\x41\x0C\x00", out
    # a consecutive frame before any flow control
    start(d, 5000)
    d.feed(fr(0x7E8, b"\x21" + data[6:13], 5001))
    d.feed(fr(0x7E0, "300000", 5002, pad=0))
    for i, t in enumerate((5003, 5004, 5005)):
        out = d.feed(fr(0x7E8, bytes([0x22 + i]) + data[13 + 7 * i:20 + 7 * i], t, pad=0))
    assert out and out[0].complete and out[0].violations[0].kind == "cf-before-fc", out
    assert [isotp.stmin_ns(v) for v in (0, 0x7F, 0x80, 0xF1, 0xF9, 0xFA)] == \
        [0, 127 * MS, 127 * MS, 100_000, 900_000, 127 * MS]
    print("ISO-TP: sequence errors, overflow, WAIT, block size, N_Bs / N_Cr time-outs by frame "
          "time, interrupted transfers, early consecutive frames, STmin values  OK")


# ------------------------------------------------------------------ UDS
def test_uds_parse():
    m = uds.parse(bytes.fromhex("1003"))
    assert (m.kind, m.sid, m.sub, m.service) == ("request", 0x10, 3, "DiagnosticSessionControl")
    assert m.summary == "DiagnosticSessionControl extendedDiagnosticSession"
    m = uds.parse(bytes.fromhex("5003003201F4"))
    assert m.kind == "response" and m.sid == 0x10 and m.data == bytes.fromhex("003201F4")
    m = uds.parse(bytes.fromhex("7F2231"))
    assert m.kind == "negative" and m.nrc_name == "requestOutOfRange" and not m.pending
    assert uds.parse(bytes.fromhex("7F3178")).pending
    m = uds.parse(bytes.fromhex("22F190"))
    assert m.did == 0xF190 and m.summary == "ReadDataByIdentifier 0xF190"
    m = uds.parse(bytes.fromhex("3101FF0001"))
    assert (m.sub, m.did, m.data) == (1, 0xFF00, b"\x01") and "startRoutine" in m.summary
    m = uds.parse(bytes.fromhex("3E80"))
    assert m.suppress and m.sub == 0
    assert uds.parse(bytes.fromhex("010C")).service == "OBD ShowCurrentData"
    assert uds.parse(bytes.fromhex("410C1AF8")).kind == "response"
    assert uds.nrc_name(0x40).startswith("reserved") and uds.nrc_name(0xF5).startswith("vehicleManufacturer")
    assert uds.parse(b"").kind == "empty"
    print("UDS: requests, responses, negative responses (names, pending), identifiers, "
          "sub-functions, suppress bit, OBD modes  OK")


def test_uds_tracker_through_isotp():
    tp = isotp.IsoTpDecoder(isotp.obd_pairs())
    tr = uds.UdsTracker(p2_ms=50, p2_star_ms=1000, timeout_ms=5000)
    done: list[uds.Exchange] = []

    def feed(f: Frame) -> None:
        for pdu in tp.feed(f):
            done.extend(tr.feed(pdu))

    feed(fr(0x7E0, "0322F190", 0, pad=0))
    feed(fr(0x7E8, "037F2278", 20, pad=0))        # response pending
    vin = b"\x62\xF1\x90" + b"WVWZZZ1KZAW123456"
    feed(fr(0x7E8, b"\x10\x14" + vin[:6], 1520))  # 1.5 s after the pending: P2* exceeded
    feed(fr(0x7E0, "300000", 1521, pad=0))
    feed(fr(0x7E8, b"\x21" + vin[6:13], 1522))
    feed(fr(0x7E8, b"\x22" + vin[13:], 1523))
    assert len(done) == 1, done
    ex = done[0]
    assert ex.complete and ex.p2_ns == 20 * MS and not ex.p2_exceeded
    assert ex.p2_star_ns == [1500 * MS] and ex.p2_star_exceeded
    assert [m.kind for m, *_ in ex.responses] == ["negative", "response"] and ex.responses[1][0].did == 0xF190
    # P2 exceeded
    feed(fr(0x7E0, "021001", 2000, pad=0))
    feed(fr(0x7E8, "065001003201F4", 2100, pad=0))
    assert done[-1].p2_exceeded and done[-1].p2_ns == 100 * MS
    # no positive response wanted, none comes
    feed(fr(0x7E0, "023E80", 3000, pad=0))
    done += tr.expire(T0 + 3100 * MS)
    assert done[-1].request.suppress and done[-1].complete and not done[-1].responses
    # no response at all
    feed(fr(0x7E0, "021101", 4000, pad=0))
    assert tr.expire(T0 + 8500 * MS) == []
    done += tr.expire(T0 + 9100 * MS)
    assert done[-1].timed_out and not done[-1].complete
    # functional request: answers of two servers, ended P2* after the last one
    feed(fr(0x7DF, "02010C", 10000, pad=0))
    feed(fr(0x7E8, "04410C1AF8", 10010, pad=0))
    feed(fr(0x7E9, "04410C1B00", 10012, pad=0))
    done += tr.expire(T0 + 11100 * MS)
    ex = done[-1]
    assert ex.functional and ex.complete and [r[1] for r in ex.responses] == [0x7E8, 0x7E9], ex
    # a new request before the answer supersedes the old one
    feed(fr(0x7E0, "0322F190", 12000, pad=0))
    feed(fr(0x7E0, "0322F187", 12010, pad=0))
    assert done[-1].superseded
    print("UDS pairing: P2 and P2* measured (pending, exceeded), suppressed responses, "
          "time-outs, functional requests with several servers, superseded requests  OK")


# ------------------------------------------------------------------ J1939
def test_j1939_ids_and_names():
    j = j1939.split(0x18FEF100 | CAN_EFF_FLAG)
    assert (j.priority, j.pgn, j.sa, j.da, j.pdu1) == (6, 0xFEF1, 0x00, 0xFF, False)
    j = j1939.split(0x18EA00F9)
    assert (j.pgn, j.sa, j.da, j.pdu1) == (0xEA00, 0xF9, 0x00, True)
    j = j1939.split(0x0DFE1234)            # data page 1
    assert j.dp == 1 and j.pgn == 0x1FE12 and j.priority == 3
    for pgn, sa, da, prio in ((0xFEF1, 0, 0xFF, 6), (0xEA00, 0xF9, 0x00, 6), (0x1FE12, 0x34, 0xFF, 3),
                              (0xEF00, 0x80, 0x21, 7)):
        cid = j1939.make_id(pgn, sa, da, prio)
        j = j1939.split(cid)
        assert cid & CAN_EFF_FLAG and (j.pgn, j.sa, j.priority) == (pgn, sa, prio), (hex(cid), j)
        assert j.da == (da if pgn >> 8 & 0xFF < 240 else 0xFF)
    assert j1939.pgn_name(0xFECA).startswith("DM1") and j1939.pgn_name(0xFF42) == "Proprietary B"
    fields = dict(identity=0x12345, manufacturer=0x2AB, ecu_instance=3, function_instance=5,
                  function=0x81, vehicle_system=0x7F, vehicle_system_instance=9, industry_group=2,
                  arbitrary_address_capable=True)
    raw = (fields["identity"] | fields["manufacturer"] << 21 | fields["ecu_instance"] << 32 |
           fields["function_instance"] << 35 | fields["function"] << 40 | fields["vehicle_system"] << 49 |
           fields["vehicle_system_instance"] << 56 | fields["industry_group"] << 60 | 1 << 63)
    name = j1939.parse_name(raw.to_bytes(8, "little"))
    assert name.raw == raw and all(getattr(name, k) == v for k, v in fields.items()), name
    assert name.industry_group_name == "agricultural and forestry"
    claim = Frame(1, T0, 0, 0x18EEFFFE | CAN_EFF_FLAG, 0, 8, raw.to_bytes(8, "little"), 0)
    info = j1939.describe(claim)
    assert info["claim"]["cannot_claim"] and info["claim"]["manufacturer"] == 0x2AB
    req = Frame(1, T0, 0, 0x18EAFF00 | CAN_EFF_FLAG, 0, 3, bytes.fromhex("ECFE00"), 0)
    assert j1939.describe(req)["request"]["pgn"] == 0xFEEC
    print("J1939: priority / PGN / SA / DA of PDU1 and PDU2 (and data pages), names, NAME "
          "fields of an address claim, request PGN  OK")


DM1 = bytes([0x44, 0x00, 0x64, 0x00, 0x01, 0x03, 0x00, 0xF0, 0xEC, 0x05, 0xBE, 0x00, 0x02, 0x01])


def test_j1939_transport():
    d = j1939.J1939Decoder()
    out = d.feed(fr(0x1CECFF00 | CAN_EFF_FLAG, "200E0002FFCAFE00"))         # BAM: 14 bytes, DM1
    assert out == []
    d.feed(fr(0x1CEBFF00 | CAN_EFF_FLAG, b"\x01" + DM1[:7], 50))
    out = d.feed(fr(0x1CEBFF00 | CAN_EFF_FLAG, b"\x02" + DM1[7:] + b"\xFF", 100))
    assert len(out) == 1, out
    m = out[0]
    assert (m.pgn, m.sa, m.da, m.transport, m.complete, m.data) == (0xFECA, 0, 0xFF, "BAM", True, DM1)
    dm = j1939.parse_dm1(m.data)
    assert (dm.mil, dm.red_stop, dm.amber_warning, dm.protect) == (1, 0, 1, 0)
    assert [(c.spn, c.fmi, c.oc) for c in dm.dtcs] == [(100, 1, 3), (520192, 12, 5), (190, 2, 1)]
    # RTS / CTS with two windows and the end of message acknowledgement
    data = bytes(range(20))
    d.feed(fr(0x1CECF900 | CAN_EFF_FLAG, "10140003" "0200EF00", 1000))
    d.feed(fr(0x1CEC00F9 | CAN_EFF_FLAG, "110201FFFF00EF00", 1001))
    d.feed(fr(0x1CEBF900 | CAN_EFF_FLAG, b"\x01" + data[0:7], 1002))
    d.feed(fr(0x1CEBF900 | CAN_EFF_FLAG, b"\x02" + data[7:14], 1003))
    d.feed(fr(0x1CEC00F9 | CAN_EFF_FLAG, "110103FFFF00EF00", 1004))
    out = d.feed(fr(0x1CEBF900 | CAN_EFF_FLAG, b"\x03" + data[14:] + b"\xFF", 1005))
    assert out and (out[0].pgn, out[0].da, out[0].transport, out[0].data) == (0xEF00, 0xF9, "RTS/CTS", data)
    assert d.feed(fr(0x1CEC00F9 | CAN_EFF_FLAG, "13140003FF00EF00", 1006)) == []
    # aborted by the receiver
    d.feed(fr(0x1CECF900 | CAN_EFF_FLAG, "10140003FF00EF00", 2000))
    out = d.feed(fr(0x1CEC00F9 | CAN_EFF_FLAG, "FF03FFFFFF00EF00", 2001))
    assert out and out[0].error == "aborted: a timeout occurred" and not out[0].complete, out
    # a packet out of sequence
    d.feed(fr(0x1CECFF00 | CAN_EFF_FLAG, "200E0002FFCAFE00", 3000))
    d.feed(fr(0x1CEBFF00 | CAN_EFF_FLAG, b"\x01" + DM1[:7], 3050))
    out = d.feed(fr(0x1CEBFF00 | CAN_EFF_FLAG, b"\x03" + DM1[7:] + b"\xFF", 3100))
    assert out and out[0].error == "sequence", out
    # a broadcast that stops: T1 by the caller's time
    d.feed(fr(0x1CECFF00 | CAN_EFF_FLAG, "200E0002FFCAFE00", 4000))
    d.feed(fr(0x1CEBFF00 | CAN_EFF_FLAG, b"\x01" + DM1[:7], 4050))
    assert d.expire(T0 + 4700 * MS) == []
    out = d.expire(T0 + 4900 * MS)
    assert out and out[0].error == "timeout" and out[0].data == DM1[:7], out
    # single frames pass through; TP.CM described on its own
    out = d.feed(fr(0x18FEF100 | CAN_EFF_FLAG, "FFFF0F00FFFFFFFF", 5000))
    assert out and out[0].pgn == 0xFEF1 and out[0].name.startswith("CCVS1")
    info = j1939.describe(fr(0x1CECFF00 | CAN_EFF_FLAG, "200E0002FFCAFE00"))
    assert info["tp_cm"]["kind"] == "BAM" and info["tp_cm"]["name"].startswith("DM1")
    single = j1939.describe(fr(0x18FECA00 | CAN_EFF_FLAG, "0400640001030000"))
    assert single["dm1"]["amber_warning"] == "on" and single["dm1"]["dtcs"][0]["spn"] == 100
    print("J1939 transport: BAM and RTS/CTS (two windows, EoMA) reassembled, abort reasons, "
          "sequence errors, T1 time-out; DM1 lamps and SPN / FMI / OC; single frames  OK")


# ------------------------------------------------------------------ CANopen
def test_canopen_frames():
    names = {0x000: "NMT", 0x080: "SYNC", 0x085: "EMCY node 5", 0x100: "TIME", 0x185: "TPDO1 node 5",
             0x205: "RPDO1 node 5", 0x285: "TPDO2 node 5", 0x485: "TPDO4 node 5", 0x505: "RPDO4 node 5",
             0x585: "SDO tx node 5", 0x605: "SDO rx node 5", 0x705: "heartbeat node 5",
             0x7E5: "LSS master request", 0x7E4: "LSS slave response"}
    for cob, name in names.items():
        assert canopen.object_name(cob) == name, (hex(cob), canopen.object_name(cob))
    assert canopen.split(0x58A) == (11, 10)
    nmt = canopen.describe(fr(0x000, "0100"))
    assert nmt["command"] == "start remote node" and nmt["target"] == 0
    hb = canopen.describe(fr(0x705, "05"))
    assert hb["kind"] == "heartbeat" and hb["state"] == "operational" and not hb["boot_up"]
    assert canopen.describe(fr(0x705, "00"))["boot_up"] and canopen.describe(fr(0x705, "7F"))["state"] == \
        "pre-operational"
    assert canopen.describe(fr(0x705, "85"))["toggle"] == 1         # a node guarding answer
    assert canopen.describe(fr(0x705, "", rtr=True))["kind"] == "node guarding request"
    em = canopen.describe(fr(0x085, "1081110102030405"))
    assert (em["error_code"], em["text"], em["register_bits"], em["vendor"]) == \
        (0x8110, "CAN overrun (objects lost)", ["generic", "communication"], "0102030405")
    assert canopen.emcy_text(0x8111) == "CAN overrun (objects lost)" and canopen.emcy_text(0x2345) == \
        "current, device output side"
    assert canopen.describe(fr(0x080, "07"))["counter"] == 7
    days, ms = 15000, 3_600_000
    t = canopen.describe(fr(0x100, ms.to_bytes(4, "little") + days.to_bytes(2, "little")))
    assert t["time"] == "2025-01-25T01:00:00+00:00", t
    assert canopen.describe(fr(0x385, "0011"))["pdo"] == "TPDO3"
    sdo = canopen.describe(fr(0x605, "2300100011223344"))
    assert sdo["sdo"]["command"] == "initiate download" and sdo["sdo"]["data"] == "11223344"
    ab = canopen.describe(fr(0x585, "8000990000000206"))
    assert ab["sdo"]["abort_text"] == "Object does not exist in the object dictionary"
    assert canopen.describe(fr(0x123 | CAN_EFF_FLAG, "00")) == {}
    assert canopen.crc16_ccitt(b"123456789") == 0x31C3
    print("CANopen: COB-IDs by the predefined set, NMT, heartbeat / boot-up / node guarding, "
          "EMCY codes and register, SYNC, TIME, PDOs, single SDO frames  OK")


def test_canopen_sdo_transfers():
    tr = canopen.SdoTracker()

    def run(*frames: Frame) -> list[canopen.SdoTransfer]:
        out: list[canopen.SdoTransfer] = []
        for f in frames:
            out += tr.feed(f)
        return out

    # expedited download and upload
    out = run(fr(0x605, "2300100011223344"), fr(0x585, "6000100000000000", 1))
    assert len(out) == 1 and (out[0].direction, out[0].mode, out[0].data, out[0].index) == \
        ("download", "expedited", bytes.fromhex("11223344"), 0x1000) and out[0].complete
    out = run(fr(0x605, "4018100100000000", 2), fr(0x585, "4B18100134120000", 3))   # n=2: 2 bytes
    assert out[0].data == b"\x34\x12" and out[0].mode == "expedited" and out[0].subindex == 1
    # segmented upload ("Hello Worl", 10 bytes)
    out = run(fr(0x605, "4008100000000000", 10), fr(0x585, "410810000A000000", 11),
              fr(0x605, "6000000000000000", 12), fr(0x585, b"\x00Hello W", 13),
              fr(0x605, "7000000000000000", 14), fr(0x585, b"\x19orl\x00\x00\x00\x00", 15))
    assert out and out[0].data == b"Hello Worl" and out[0].mode == "segmented" and out[0].size == 10, out
    # segmented download (11 bytes)
    data = bytes(range(11))
    out = run(fr(0x605, "210020000B000000", 20), fr(0x585, "6000200000000000", 21),
              fr(0x605, b"\x00" + data[:7], 22), fr(0x585, "2000000000000000", 23),
              fr(0x605, b"\x17" + data[7:] + b"\x00\x00\x00", 24), fr(0x585, "3000000000000000", 25))
    assert out and out[0].data == data and out[0].direction == "download" and out[0].complete, out
    # toggle bit not alternated
    out = run(fr(0x605, "210020000B000000", 30), fr(0x585, "6000200000000000", 31),
              fr(0x605, b"\x00" + data[:7], 32), fr(0x585, "2000000000000000", 33),
              fr(0x605, b"\x07" + data[7:] + b"\x00\x00\x00", 34))
    assert out and out[0].error == "toggle", out
    # abort by the server
    out = run(fr(0x605, "4000990000000000", 40), fr(0x585, "8000990000000206", 41))
    assert out and out[0].error == "abort" and out[0].abort_code == 0x06020000 and out[0].aborted_by == "server"
    # block download with CRC (20 bytes, one sub-block)
    blob = bytes(range(100, 120))
    crc = canopen.crc16_ccitt(blob).to_bytes(2, "little")
    out = run(fr(0x605, "C6001F0114000000", 50), fr(0x585, "A4001F017F000000", 51),
              fr(0x605, b"\x01" + blob[0:7], 52), fr(0x605, b"\x02" + blob[7:14], 53),
              fr(0x605, b"\x83" + blob[14:20] + b"\x00", 54), fr(0x585, "A2037F0000000000", 55),
              fr(0x605, b"\xC5" + crc + bytes(5), 56), fr(0x585, "A100000000000000", 57))
    assert out and out[0].mode == "block" and out[0].data == blob and out[0].crc_ok, out
    # block download in sub-blocks of 2, the second one sent again after a partial ack
    out = run(fr(0x605, "C2001F0114000000", 60), fr(0x585, "A0001F0102000000", 61),
              fr(0x605, b"\x01" + blob[0:7], 62), fr(0x605, b"\x02" + blob[7:14], 63),
              fr(0x585, "A2020200", 64),
              fr(0x605, b"\x81" + blob[14:20] + b"\x00", 65), fr(0x585, "A2000200", 66),   # nothing taken
              fr(0x605, b"\x81" + blob[14:20] + b"\x00", 67), fr(0x585, "A2010200", 68),
              fr(0x605, b"\xC5\x00\x00", 69), fr(0x585, "A1", 70))
    assert out and out[0].data == blob and out[0].complete and out[0].crc_ok is None, out
    # block upload with CRC (10 bytes)
    up = b"0123456789"
    crc = canopen.crc16_ccitt(up).to_bytes(2, "little")
    out = run(fr(0x605, "A4001F017F000000", 80), fr(0x585, "C6001F010A000000", 81),
              fr(0x605, "A300000000000000", 82), fr(0x585, b"\x01" + up[:7], 83),
              fr(0x585, b"\x82" + up[7:] + bytes(4), 84), fr(0x605, "A2027F0000000000", 85),
              fr(0x585, b"\xD1" + crc + bytes(5), 86), fr(0x605, "A100000000000000", 87))
    assert out and out[0].direction == "upload" and out[0].data == up and out[0].crc_ok, out
    # a wrong CRC
    out = run(fr(0x605, "A4001F017F000000", 90), fr(0x585, "C6001F010A000000", 91),
              fr(0x605, "A300000000000000", 92), fr(0x585, b"\x01" + up[:7], 93),
              fr(0x585, b"\x82" + up[7:] + bytes(4), 94), fr(0x605, "A2027F0000000000", 95),
              fr(0x585, b"\xD1\x00\x00" + bytes(5), 96), fr(0x605, "A100000000000000", 97))
    assert out and out[0].error == "crc" and out[0].crc_ok is False, out
    # no answer: the caller's time ends it
    run(fr(0x60A, "4000100000000000", 100))
    assert tr.expire(T0 + 600 * MS) == []
    out = tr.expire(T0 + 1200 * MS)
    assert out and out[0].node == 10 and out[0].error == "timeout", out
    print("CANopen SDO: expedited, segmented and block transfers both ways (sub-blocks, "
          "repeated segments, CRC), toggle errors, aborts with their text, time-outs  OK")


def main():
    test_isotp_single_and_multi_frame()
    test_isotp_fd_escapes()
    test_isotp_extended_and_fixed_addressing()
    test_isotp_errors_and_timing()
    test_uds_parse()
    test_uds_tracker_through_isotp()
    test_j1939_ids_and_names()
    test_j1939_transport()
    test_canopen_frames()
    test_canopen_sdo_transfers()
    print("\nPASS: CAN protocol decoders")


if __name__ == "__main__":
    main()
