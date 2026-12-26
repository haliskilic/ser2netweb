"""Modbus decoding of a line's traffic history (ser2netweb/history/modbus.py, #193).

Checked:
  * RTU frames: requests and responses of the common functions (1-6, 15, 16, 22, 23) with
    their fields; an exception response with its code and name; a CRC that is wrong ("bad",
    with what it is and what it should be) and one that is right; a frame too short;
  * Modbus/TCP ADUs: the MBAP header (transaction, protocol, length, unit), several ADUs in
    one record; an RTU read of address 0, which looks like an MBAP header, is taken as RTU
    by its CRC;
  * ModbusDecoder over events in record order: an RTU frame that came in pieces (a serial
    port's reads) is put together and belongs to its last piece; pieces too far apart in
    time are not; a request is paired with its response (RTU: the same unit and function;
    TCP: the transaction id), both get the response time, a read of coils keeps only the
    bits asked for; bytes that are no frame are left out; non-data events are ignored;
  * the summaries (the text export's words).

Run: python3 tests/history/test_history_modbus_decode.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.engine.modbus import build_tcp_adu, rtu_wrap
from ser2netweb.history import records as R
from ser2netweb.history.modbus import (ModbusDecoder, decode_events, decode_pdu, decode_rtu,
                                       decode_tcp, rtu_request_length, split_tcp)
from ser2netweb.history.records import Event

T0 = 1_800_000_000 * 10**9


def ev(no, rtype, data, ms=0, sid=0, meta=None):
    return Event(no, T0 + ms * 1_000_000, rtype, sid, data, meta)


def test_echo():
    """An adapter's echo of the request is not its response."""
    req = rtu_wrap(1, bytes([3, 0, 0, 0, 2]))
    d = ModbusDecoder()
    for e in (ev(1, R.TO_DEVICE, req), ev(2, R.FROM_DEVICE, req, 5, meta={"dropped": True, "echo": True}),
              ev(3, R.FROM_DEVICE, rtu_wrap(1, bytes([3, 4, 0, 7, 0, 9])), 20)):
        d.feed(e)
    assert 2 not in d.decoded and d.decoded[1][0]["response_no"] == 3, d.decoded
    assert d.decoded[3][0]["values"] == [7, 9] and d.decoded[3][0]["rtt_ms"] == 20, d.decoded
    print("echo: left out, the reply is the response  OK")


def test_rtu_frames():
    req = decode_rtu(rtu_wrap(17, bytes([3, 0, 0x6B, 0, 3])), request=True)
    assert req["proto"] == "rtu" and req["unit"] == 17 and req["fc"] == 3, req
    assert req["kind"] == "request" and req["function"] == "Read Holding Registers", req
    assert (req["address"], req["count"], req["crc"]) == (0x6B, 3, "ok"), req
    assert req["summary"] == "RTU unit 17 FC03 Read Holding Registers addr 107 count 3", req
    resp = decode_rtu(rtu_wrap(17, bytes([3, 6, 0x02, 0x2B, 0, 0, 0, 0x64])), request=False)
    assert resp["kind"] == "response" and resp["values"] == [555, 0, 100], resp
    assert resp["byte_count"] == 6 and resp["crc"] == "ok", resp
    coils = decode_rtu(rtu_wrap(1, bytes([1, 1, 0b00000101])), request=False)
    assert coils["values"] == [1, 0, 1, 0, 0, 0, 0, 0], coils
    w5 = decode_rtu(rtu_wrap(1, bytes([5, 0, 0xAC, 0xFF, 0])), request=True)
    assert (w5["address"], w5["value"]) == (0xAC, 1), w5
    w6 = decode_rtu(rtu_wrap(1, bytes([6, 0, 1, 0, 3])), request=True)
    assert (w6["address"], w6["value"]) == (1, 3), w6
    w15 = decode_rtu(rtu_wrap(1, bytes([15, 0, 0x13, 0, 10, 2, 0xCD, 0x01])), request=True)
    assert w15["count"] == 10 and w15["values"] == [1, 0, 1, 1, 0, 0, 1, 1, 1, 0], w15
    w16 = decode_rtu(rtu_wrap(1, bytes([16, 0, 1, 0, 2, 4, 0, 0x0A, 1, 2])), request=True)
    assert w16["values"] == [10, 258] and w16["byte_count"] == 4, w16
    w16r = decode_rtu(rtu_wrap(1, bytes([16, 0, 1, 0, 2])), request=False)
    assert (w16r["address"], w16r["count"]) == (1, 2), w16r
    m22 = decode_rtu(rtu_wrap(1, bytes([22, 0, 4, 0, 0xF2, 0, 0x25])), request=True)
    assert (m22["and_mask"], m22["or_mask"]) == (0xF2, 0x25), m22
    rw = decode_rtu(rtu_wrap(1, bytes([23, 0, 3, 0, 6, 0, 0x0E, 0, 3, 6, 0, 0xFF, 0, 0xFF,
                                       0, 0xFF])), request=True)
    assert (rw["read_address"], rw["read_count"], rw["write_address"], rw["write_count"]) == \
        (3, 6, 14, 3) and rw["values"] == [255, 255, 255], rw
    print("RTU: the common functions' requests and responses with their fields  OK")


def test_exceptions_and_crc():
    ex = decode_rtu(rtu_wrap(10, bytes([0x83, 0x02])), request=False)
    assert ex["kind"] == "exception" and ex["fc"] == 3 and ex["exception"] == 2, ex
    assert ex["exception_text"] == "Illegal Data Address", ex
    assert "exception 02 Illegal Data Address" in ex["summary"], ex
    gw = decode_rtu(rtu_wrap(10, bytes([0x84, 0x0B])), request=False)
    assert gw["exception_text"] == "Gateway Target Device Failed to Respond", gw
    good = rtu_wrap(1, bytes([3, 0, 0, 0, 1]))
    bad = good[:-1] + bytes([good[-1] ^ 0xFF])
    d = decode_rtu(bad, request=True)
    assert d["crc"] == "bad" and d["crc_got"] != d["crc_want"], d
    assert d["crc_want"] == f"{good[-2] | good[-1] << 8:04X}", d
    assert "CRC bad" in d["summary"], d
    short = decode_rtu(b"\x01\x03", request=True)
    assert short["error"] == "too short", short
    cut = decode_pdu(bytes([16, 0, 1]), request=True)
    assert cut["error"] == "cut off", cut
    unknown = decode_rtu(rtu_wrap(1, bytes([65, 1, 2])), request=True)
    assert unknown["function"] == "FC 65" and unknown["data"] == "0102", unknown
    print("exceptions with their names, CRC good / bad (got, expected), short and cut-off "
          "frames, a function without a name  OK")


def test_tcp():
    adu = build_tcp_adu(0x1234, 5, bytes([3, 0, 10, 0, 2]))
    d = decode_tcp(adu, request=True)
    assert (d["proto"], d["tid"], d["pid"], d["unit"], d["fc"]) == ("tcp", 0x1234, 0, 5, 3), d
    assert (d["address"], d["count"]) == (10, 2), d
    assert d["summary"].startswith("TCP tid 4660 unit 5 FC03"), d
    two = adu + build_tcp_adu(0x1235, 5, bytes([6, 0, 1, 0, 9]))
    parts = split_tcp(two)
    assert parts is not None and len(parts) == 2, parts
    assert split_tcp(adu[:-1]) is None and split_tcp(b"hello world!") is None
    # an RTU read of address 0 is an MBAP header too: its CRC makes it RTU
    rtu = rtu_wrap(1, bytes([3, 0, 0, 0, 2]))
    assert split_tcp(rtu) is not None
    out = decode_events([ev(1, R.TO_DEVICE, rtu)])
    assert out[1][0]["proto"] == "rtu", out
    print("Modbus/TCP: the MBAP header, several ADUs in a record; an RTU frame that looks "
          "like one is RTU by its CRC  OK")


def test_pieces_and_pairing():
    req = rtu_wrap(1, bytes([3, 0, 0, 0, 2]))
    resp = rtu_wrap(1, bytes([3, 4, 0, 7, 0, 9]))
    events = [ev(1, R.TO_DEVICE, req, 0, sid=3), ev(2, R.FROM_DEVICE, resp[:2], 12),
              ev(3, R.FROM_DEVICE, resp[2:5], 14), ev(4, R.FROM_DEVICE, resp[5:], 15),
              ev(5, R.LINE_EVENT, b'{"what":"x"}', 16)]
    dec = ModbusDecoder()
    found = [dec.feed(e) for e in events]
    assert found[0] and not found[1] and not found[2] and found[3] and not found[4], found
    r = found[3][0][1]
    assert found[3][0][0] == 4 and r["pieces"] == 3 and r["values"] == [7, 9], r
    assert r["request_no"] == 1 and r["rtt_ms"] == 15.0, r
    q = found[0][0][1]
    assert q["response_no"] == 4 and q["rtt_ms"] == 15.0, q
    assert "in 15.0 ms" in r["summary"], r
    # pieces too far apart in time: not one frame
    late = decode_events([ev(1, R.FROM_DEVICE, resp[:3], 0), ev(2, R.FROM_DEVICE, resp[3:], 500)])
    assert late == {}, late
    # coils: the bits asked for, not the padding
    creq = rtu_wrap(2, bytes([1, 0, 0, 0, 3]))
    cresp = rtu_wrap(2, bytes([1, 1, 0b101]))
    out = decode_events([ev(1, R.TO_DEVICE, creq), ev(2, R.FROM_DEVICE, cresp, 5)])
    assert out[2][0]["values"] == [1, 0, 1], out
    # a reply of another unit is not paired; nor bytes that are no frame
    out = decode_events([ev(1, R.TO_DEVICE, req), ev(2, R.FROM_DEVICE, rtu_wrap(9, resp[1:-2]), 3),
                         ev(3, R.FROM_DEVICE, b"hello there, this is no modbus at all", 4)])
    assert "request_no" not in out[2][0] and 3 not in out, out
    # TCP by the transaction id (and session)
    t1 = build_tcp_adu(7, 1, bytes([3, 0, 0, 0, 1]))
    t2 = build_tcp_adu(8, 1, bytes([3, 0, 5, 0, 1]))
    a2 = build_tcp_adu(8, 1, bytes([3, 2, 0, 42]))
    a1 = build_tcp_adu(7, 1, bytes([3, 2, 0, 41]))
    out = decode_events([ev(1, R.TO_DEVICE, t1, 0, 4), ev(2, R.TO_DEVICE, t2, 1, 4),
                         ev(3, R.FROM_DEVICE, a2, 6, 4), ev(4, R.FROM_DEVICE, a1, 9, 4)])
    assert out[3][0]["request_no"] == 2 and out[3][0]["values"] == [42], out
    assert out[4][0]["request_no"] == 1 and out[4][0]["rtt_ms"] == 9.0, out
    # several RTU frames back to back in one record: all of them, the rest waits
    a, b, c = (rtu_wrap(u, bytes([6, 0, u, 0, 5])) for u in (1, 2, 3))
    units = [[f["unit"] for f in fs] for fs in decode_events(
        [ev(1, R.TO_DEVICE, a + b), ev(2, R.TO_DEVICE, c, 1000),
         ev(3, R.TO_DEVICE, a + b + c, 2000), ev(4, R.TO_DEVICE, a + b[:3], 3000),
         ev(5, R.TO_DEVICE, b[3:] + c, 3005)]).values()]
    assert units == [[1, 2], [3], [1, 2, 3], [1], [2, 3]], units
    # a whole frame with a wrong CRC is shown as such
    bad = req[:-1] + bytes([req[-1] ^ 1])
    out = decode_events([ev(1, R.TO_DEVICE, bad)])
    assert out[1][0]["crc"] == "bad", out
    assert rtu_request_length(bytes([1, 16, 0, 0, 0, 2, 4])) == 13
    print("pieces of an RTU frame put together (not when far apart), requests paired with "
          "responses and the response time (RTU, TCP), coil padding left out, no frame "
          "where there is none, a wrong CRC shown  OK")


if __name__ == "__main__":
    test_echo()
    test_rtu_frames()
    test_exceptions_and_crc()
    test_tcp()
    test_pieces_and_pairing()
    print("\nPASS: Modbus decoding of the traffic history")
