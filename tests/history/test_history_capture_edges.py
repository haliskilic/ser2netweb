"""The capture points' edges (ser2netweb/history/capture.py) and the Modbus decoder of the
traffic history (ser2netweb/history/modbus.py), called directly (no server).

Checked:
  * Recorder: what it collected goes to its store before a gap, CAN frames or a close
    (records in the order given), set_settings writes no record of its own; traffic
    collected for one store goes to that store when the line has another one by then,
    never to the other; hand_over of nothing (no store, no records) does nothing;
  * Later: an event decided while the line had one store goes into that store when the
    line has another by then (after the traffic collected for it), never into the new one;
  * RefusalLimiter: a summary callback that fails does not break the event loop;
  * ContentRecorder: a line's cap held back in a minute with a timer pending is said when
    the next minute begins; lines whose minute is over are forgotten (and what they held
    back said); a match that can't be recorded is logged, never raised;
  * MappingLines.ready: a store that can't be opened lets the runner start all the same;
  * the Modbus decoder: every function code's request and response fields and summary,
    frames cut off / empty / too short, an RTU frame followed by the start of the next one
    in the same record (then completed by the next record: pieces), Modbus/TCP requests
    bounded (MAX_PENDING, PAIR_WINDOW_NS), a reply to everybody paired by its transaction
    id, FC23's response takes its request's read address;
  * a seeded fuzz of random, truncated and corrupted frames through decode_pdu /
    decode_rtu / decode_tcp and ModbusDecoder.feed: nothing raises, every frame says its
    kind, function code and summary, and the decoder holds less than one ADU per
    direction and at most MAX_PENDING requests.

Run: python3 tests/history/test_history_capture_edges.py
"""
from __future__ import annotations

import asyncio
import os
import random
import shutil
import sys
import tempfile
import time
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb.can.frame import Frame
from ser2netweb.engine.modbus import MAX_ADU, rtu_wrap
from ser2netweb.history import capture
from ser2netweb.history import modbus as M
from ser2netweb.history import records as R
from ser2netweb.history.capture import (Actor, ContentRecorder, Later, MappingLines, Recorder,
                                        RefusalLimiter, hand_over)
from ser2netweb.history.manager import Line
from ser2netweb.history.reader import HistoryReader
from ser2netweb.history.store import HistoryStore

KEY = "m-a00000000001"
MB = 1024 * 1024


def tmpdir() -> str:
    return tempfile.mkdtemp(prefix="s2n_hist_cap_")


def new_store(folder: str, key: str = KEY) -> HistoryStore:
    return HistoryStore(os.path.join(folder, key), key, limit=4 * MB, label="cap", kind="mapping")


def events(store: HistoryStore) -> list:
    """The records of a store's folder, the bookkeeping (snapshots, clock) left out."""
    store.flush().result(60)
    with HistoryReader(store.folder) as r:
        return [e for e in r.iter_events(types=list(R.NAMES.values()))
                if e.type not in (R.SNAPSHOT, R.CLOCK, R.MARK)]


class _Tx:
    def __init__(self, ts: int, can_id: int, data: bytes, flags: int = 0) -> None:
        self.ts, self.can_id, self.data, self.flags = ts, can_id, data, flags


# ---------------------------------------------------------------------------- capture
def test_recorder_order_and_store_switch():
    d = tmpdir()
    st1, st2 = new_store(os.path.join(d, "one")), new_store(os.path.join(d, "two"))
    try:
        line = Line(KEY)
        rec = Recorder(line)
        assert rec.key == KEY and not rec.recording and rec.store is None
        rec.from_device(b"nobody records this")   # (no store: nothing collected)

        async def main():
            line.store = st1
            assert rec.recording and rec.store is st1
            sid = rec.open_session("raw", "10.0.0.1:1", Actor("ali", "local"), "operator")
            rec.from_device(b"one")
            rec.to_device(sid, b"two")
            assert rec._buf, "collected, not handed over yet"
            rec.lost(5, "bytes", "queue-full", sid)          # (what was collected first)
            rec.set_settings({"serial": {"baudrate": 9600}})  # (no record of its own)
            now = time.time_ns()
            rec.can_rx([Frame(1, now, 0, 0x123, 0, 2, b"\x01\x02", 0)])
            rec.from_device(b"three")
            rec.can_tx(sid, _Tx(now + 1000, 0x7E0, b"\x02\x10\x03"), "ok")
            rec.from_device(b"four")
            # the history off and on: a new store; what was collected belongs to the first
            line.store = st2
            rec.from_device(b"for the second store")
            rec.flush()
            assert not rec._buf
            return sid

        sid = asyncio.run(main())
        got = [(e.name, e.data if e.is_data else e.attrs.get("why")) for e in events(st1)]
        assert got == [("session_open", None), ("from_device", b"one"), ("to_device", b"two"),
                       ("gap", "queue-full"), ("can_rx", b"\x01\x02"),
                       ("from_device", b"three"), ("can_tx", b"\x02\x10\x03"),
                       ("from_device", b"four")], got
        opened = events(st1)[0]
        assert opened.sid == sid and opened.attrs["auth"] == "local", opened.attrs
        second = [(e.name, e.data) for e in events(st2) if e.is_data]
        assert second == [("from_device", b"for the second store")], second
        # hand_over of nothing: no store or no records, no call
        boom = types.SimpleNamespace(data_batch=lambda *_a: (_ for _ in ()).throw(
            AssertionError("called")))
        hand_over(None, [(R.FROM_DEVICE, 1, 0, b"x", None)])
        hand_over(boom, [])
    finally:
        st1.close()
        st2.close()
        shutil.rmtree(d, ignore_errors=True)
    print("Recorder: collected traffic goes before a gap, CAN frames and a close, to the store "
          "it was collected for; hand_over of nothing does nothing  OK")


class _Manager:
    """A history manager stand-in for MappingLines: one Line per key."""

    def __init__(self) -> None:
        self.lines: dict[str, Line] = {}
        self.ensured: list[str] = []

    def line(self, key: str) -> Line:
        return self.lines.setdefault(key, Line(key))

    def store(self, key: str):
        return self.line(key).store

    async def ensure(self, key: str):
        self.ensured.append(key)
        raise OSError(5, "slow disk")


def test_later_into_the_store_it_had():
    d = tmpdir()
    st1, st2 = new_store(os.path.join(d, "one")), new_store(os.path.join(d, "two"))
    try:
        mgr = _Manager()
        lines = MappingLines(mgr)
        state = types.SimpleNamespace(supervisor=types.SimpleNamespace(history=lines),
                                      history=mgr)
        mgr.line(KEY).store = st1
        rec = lines.line(KEY[2:])
        assert mgr.line(KEY).settle == rec.flush   # (the manager has it hand over first)

        async def main():
            later = Later(state)
            later.add(KEY, "save-default", user=Actor("ali", "ldap"), what_changed="baud")
            rec.from_device(b"collected for the first store")
            mgr.line(KEY).store = st2   # (the history off and on meanwhile)
            later.emit()
            assert later.items == []

        asyncio.run(main())
        one = events(st1)
        assert [e.name for e in one] == ["from_device", "line_event"], one
        attrs = one[1].attrs
        assert attrs["what"] == "save-default" and attrs["user"] == "ali" \
            and attrs["auth"] == "ldap" and attrs["what_changed"] == "baud", attrs
        assert one[1].sid == 0
        assert events(st2) == [], events(st2)
    finally:
        st1.close()
        st2.close()
        shutil.rmtree(d, ignore_errors=True)
    print("Later: an event decided while the line had one store goes into that store, after "
          "the traffic collected for it  OK")


def test_mapping_lines_ready_when_the_store_cant_open():
    mgr = _Manager()
    lines = MappingLines(mgr)
    asyncio.run(asyncio.wait_for(lines.ready("a00000000005"), 10))   # (does not raise)
    assert mgr.ensured == ["m-a00000000005"], mgr.ensured
    mgr.line("m-a00000000006").store = object()
    asyncio.run(lines.ready("a00000000006"))   # (a store: no ensure)
    assert mgr.ensured == ["m-a00000000005"], mgr.ensured
    print("MappingLines.ready: a store that can't be opened lets the runner start  OK")


def test_refusal_summary_that_fails():
    said: list = []

    def summary(details):
        said.append(details)
        raise RuntimeError("the line is gone")

    async def main():
        loop = asyncio.get_running_loop()
        errors: list = []
        loop.set_exception_handler(lambda _l, ctx: errors.append(ctx))
        lim = RefusalLimiter(per_minute=1, every_s=0.05, summary=summary)
        assert lim(("192.0.2.1", "refused")) == {}
        assert lim(("192.0.2.2", "refused")) is None   # (over the cap: held, timer armed)
        assert lim(("192.0.2.3", "refused")) is None
        deadline = time.monotonic() + 10
        while not said and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert said == [{"held": 2, "addresses": 2}], said
        assert lim._timer is None and errors == [], errors
        lim.cancel()

    asyncio.run(main())
    print("RefusalLimiter: a summary that fails does not break the event loop  OK")


class _EventLine:
    def __init__(self, sink: list, key: str) -> None:
        self.sink, self.key = sink, key

    def event(self, what, user="", sid=0, **details):
        self.sink.append((self.key, what, details))


def _match(mapping_id: str, **kw):
    base = dict(mapping_id=mapping_id, rule="alarm", rule_index=0, match="text",
                direction="from_device", time_ns=time.time_ns())
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_content_recorder_minutes():
    clock = [1000.0]
    real_time = capture.time
    capture.time = types.SimpleNamespace(monotonic=lambda: clock[0], time_ns=time.time_ns)
    try:
        sink: list = []
        logs: list = []
        state = types.SimpleNamespace(
            supervisor=None, log=logs.append,
            history=types.SimpleNamespace(line=lambda key: _EventLine(sink, key)))
        cr = ContentRecorder(state)
        cr.PER_MINUTE = 2

        async def first_minute():
            for _ in range(5):
                cr(_match("a1"))
            entry = cr._lines["a1"]
            assert entry[1] == 2 and entry[2] == 3 and entry[3] is not None, entry
            clock[0] += 61   # (the minute is over before its timer ran)
            timer = entry[3]
            cr(_match("a1"))
            assert timer.cancelled()
            assert cr._lines["a1"][1] == 1 and cr._lines["a1"][3] is None

        asyncio.run(first_minute())
        whats = [(k, w, d.get("why"), d.get("held")) for k, w, d in sink]
        assert whats == [("m-a1", "content-match", None, None)] * 2 + [
            ("m-a1", "content-match", "held back", 3),
            ("m-a1", "content-match", None, None)], whats
        # without an event loop: held back with no timer; said when the line is forgotten
        sink.clear()
        clock[0] += 61
        for _ in range(4):
            cr(_match("a1"))   # (2 recorded, 2 held: no loop, no timer)
        assert cr._lines["a1"][3] is None and cr._lines["a1"][2] == 2
        cr(_match("b2"))
        clock[0] += 61
        cr(_match("b2"))   # (a1's minute is over: said and forgotten)
        assert sorted(cr._lines) == ["b2"], cr._lines
        held = [(k, d["held"]) for k, w, d in sink if d.get("why") == "held back"]
        assert held == [("m-a1", 2)], sink
        # a rule switched off is never held back
        cr(_match("b2", reason="too many matches"))
        assert sink[-1][1] == "content-rule-off" and sink[-1][2]["reason"] == "too many matches"
        # a match that can't be recorded: logged, never raised
        state.history = types.SimpleNamespace(line=lambda key: (_ for _ in ()).throw(
            RuntimeError("no such line")))
        cr(_match("c3"))
        assert logs and "a content match was not recorded" in logs[-1] \
            and "no such line" in logs[-1], logs
    finally:
        capture.time = real_time
    print("ContentRecorder: a minute's held-back matches said when the next begins, lines "
          "whose minute is over forgotten, a failure to record logged  OK")


# ---------------------------------------------------------------------------- Modbus
def tcp(tid: int, unit: int, pdu: bytes, length: int | None = None) -> bytes:
    n = len(pdu) + 1 if length is None else length
    return tid.to_bytes(2, "big") + b"\x00\x00" + n.to_bytes(2, "big") + bytes([unit]) + pdu


def ev(no: int, ts: int, to: bool, data: bytes, sid: int = 0) -> R.Event:
    return R.Event(no, ts, R.TO_DEVICE if to else R.FROM_DEVICE, sid, data)


def test_modbus_fields():
    # (pdu, request, the fields expected in the decoded dict)
    cases = [
        (b"", True, {"kind": "request", "fc": 0, "error": "empty"}),
        (b"\x83", False, {"kind": "exception", "fc": 3, "error": "cut off"}),
        (b"\x83\x0c", False, {"kind": "exception", "exception": 12,
                              "exception_text": "exception 12"}),
        (b"\x08\x00\x00\xab\xcd", True, {"sub_function": 0, "data": "abcd"}),
        (b"\x18\x04\x00", True, {"address": 0x400}),
        (bytes([15, 0, 1, 0, 10, 2, 0xFF]), True,
         {"address": 1, "count": 10, "byte_count": 2, "values": [1] * 8,
          "error": "cut off"}),
        (bytes([16, 0, 2, 0, 2, 4, 0, 7]), True,
         {"address": 2, "count": 2, "byte_count": 4, "values": [7], "error": "cut off"}),
        (bytes([1, 2, 0x05]), False, {"byte_count": 2, "values": [1, 0, 1, 0, 0, 0, 0, 0],
                                      "error": "cut off"}),
        (bytes([3, 4, 0, 9]), False, {"byte_count": 4, "values": [9], "error": "cut off"}),
        (bytes([5, 0, 16, 0xFF, 0]), False, {"address": 16, "value": 1}),
        (bytes([5, 0, 16, 0, 0]), False, {"address": 16, "value": 0}),
        (bytes([5, 0, 16, 0x12, 0x34]), False, {"address": 16, "value": 0x1234}),
        (bytes([6, 0, 3, 1, 0]), False, {"address": 3, "value": 256}),
        (bytes([16, 0, 3, 0, 4]), False, {"address": 3, "count": 4}),
        (bytes([22, 0, 4, 0xF0, 0xF2, 0x00, 0x25]), False,
         {"address": 4, "and_mask": 0xF0F2, "or_mask": 0x25}),
        (bytes([7, 0x6D]), False, {"value": 0x6D}),
        (bytes([8, 0, 1, 0xBE, 0xEF]), False, {"sub_function": 1, "data": "beef"}),
        (bytes([11, 0, 0, 1, 8]), False, {"value": 0, "count": 264}),
        (bytes([24, 0, 6, 0, 2, 1, 0xB8, 0x12, 0x84]), False,
         {"byte_count": 6, "count": 2, "values": [440, 4740]}),
        (bytes([65, 1, 2, 3]), False, {"function": "FC 65", "data": "010203"}),
        (bytes([6, 0]), False, {"error": "cut off"}),
    ]
    for pdu, request, want in cases:
        got = M.decode_pdu(pdu, request)
        for k, v in want.items():
            assert got.get(k) == v, (pdu.hex(), request, k, got)
    # summaries (RTU frames)
    s = M.decode_rtu(rtu_wrap(1, bytes([5, 0, 16, 0xFF, 0])), False)
    assert s["crc"] == "ok" and s["summary"] == \
        "RTU unit 1 FC05 Write Single Coil response addr 16 value 1", s
    s = M.decode_rtu(rtu_wrap(9, b"\x83"), False)
    assert s["summary"] == "RTU unit 9 FC03 Read Holding Registers exception (cut off)", s
    s = M.decode_rtu(rtu_wrap(2, bytes([22, 0, 4, 0xF0, 0xF2, 0, 0x25])), False)
    assert "addr 4 and 61682 or 37" in s["summary"], s
    bad = bytearray(rtu_wrap(2, bytes([6, 0, 3, 1, 0])))
    bad[-1] ^= 0xFF
    s = M.decode_rtu(bytes(bad), False)
    assert s["crc"] == "bad" and s["crc_want"] != s["crc_got"] and "CRC bad" in s["summary"], s
    assert M.decode_rtu(b"\x01\x03", True)["error"] == "too short"
    assert M.decode_rtu(b"", True)["unit"] == 0
    # Modbus/TCP: too short, an empty PDU, cut off
    s = M.decode_tcp(b"\x00\x01\x00\x00\x00", True)
    assert s["error"] == "too short" and s["summary"] == "TCP (too short)", s
    s = M.decode_tcp(tcp(1, 1, b"\x03\x00", length=1) + b"\x03", True)
    assert s["error"] == "empty" and s["fc"] == 0, s
    s = M.decode_tcp(tcp(7, 1, bytes([3, 0, 0, 0, 2]), length=12), True)
    assert s["error"] == "cut off" and s["tid"] == 7 and s["address"] == 0, s
    assert "tid 7" in s["summary"] and "(cut off)" in s["summary"], s
    # request lengths
    assert M.rtu_request_length(b"") == 4 and M.rtu_request_length(b"\x01") == 4
    assert M.rtu_request_length(b"\x01\x10") == 9    # (FC16: its byte count not there yet)
    assert M.rtu_request_length(b"\x01\x41") is None
    print("Modbus: every function code's fields and summary, frames cut off, empty, too "
          "short  OK")


def test_modbus_decoder_pieces_and_pairs():
    # an RTU request followed in the same record by the start of the next one
    first = rtu_wrap(1, bytes([3, 0x10, 0x20, 0, 2]))
    second = rtu_wrap(1, bytes([3, 0x10, 0x30, 0, 4]))
    dec = M.ModbusDecoder()
    got = dec.feed(ev(1, 10**9, True, first + second[:3]))
    assert [f["address"] for _no, f in got] == [0x1020], got
    assert bytes(dec._pieces["to"][0]) == second[:3]
    got = dec.feed(ev(2, 10**9 + 10**6, True, second[3:]))
    assert len(got) == 1 and got[0][0] == 2, got
    f = got[0][1]
    assert f["address"] == 0x1030 and f["count"] == 4 and f["pieces"] == 2 \
        and f["crc"] == "ok", f
    reply = rtu_wrap(1, bytes([3, 8]) + bytes(range(8)))
    got = dec.feed(ev(3, 10**9 + 5 * 10**6, False, reply))
    resp = got[0][1]
    assert resp["request_no"] == 2 and resp["rtt_ms"] == 4.0 and resp["address"] == 0x1030, resp
    assert dec.decoded[2][0]["response_no"] == 3
    # FC23: the response takes its request's read address
    dec = M.ModbusDecoder()
    req = rtu_wrap(4, bytes([23, 0, 0x20, 0, 2, 0, 0x40, 0, 1, 2, 0x12, 0x34]))
    dec.feed(ev(1, 0, True, req))
    got = dec.feed(ev(2, 2 * 10**6, False, rtu_wrap(4, bytes([23, 4, 0, 5, 0, 6]))))
    resp = got[0][1]
    assert resp["address"] == 0x20 and resp["values"] == [5, 6] and resp["rtt_ms"] == 2.0, resp
    assert "addr 32" in resp["summary"] and "in 2.0 ms" in resp["summary"], resp
    # Modbus/TCP: at most MAX_PENDING requests wait, the oldest go first
    dec = M.ModbusDecoder()
    pdu = bytes([3, 0, 1, 0, 1])
    n = M.ModbusDecoder.MAX_PENDING + 6
    for tid in range(n):
        dec.feed(ev(tid + 1, 10**9 + tid, True, tcp(tid, 1, pdu), sid=5))
    assert len(dec._pending_tcp) == M.ModbusDecoder.MAX_PENDING
    early = dec.feed(ev(n + 1, 2 * 10**9, False, tcp(0, 1, bytes([3, 2, 0, 1])), sid=5))
    assert "request_no" not in early[0][1], early   # (dropped: too many waited)
    # a reply recorded as nobody's (sid 0: a raw TCP mapping) is paired by its tid alone
    late = dec.feed(ev(n + 2, 2 * 10**9, False, tcp(n - 1, 1, bytes([3, 2, 0, 1])), sid=0))
    assert late[0][1]["request_no"] == n and late[0][1]["values"] == [1], late
    # ... and requests older than PAIR_WINDOW_NS are dropped as the next one comes
    dec = M.ModbusDecoder()
    dec.feed(ev(1, 0, True, tcp(1, 1, pdu), sid=2))
    dec.feed(ev(2, M.ModbusDecoder.PAIR_WINDOW_NS + 1, True, tcp(2, 1, pdu), sid=2))
    assert list(dec._pending_tcp) == [(2, 2)], dec._pending_tcp
    print("Modbus decoder: a frame followed by the next one's start, pieces, FC23's address, "
          "TCP requests bounded, a reply to everybody paired by its tid  OK")


def _random_pdu(rng: random.Random) -> bytes:
    fc = rng.choice([1, 2, 3, 4, 5, 6, 7, 8, 11, 12, 15, 16, 17, 20, 21, 22, 23, 24, 43,
                     rng.randrange(1, 128)])
    if rng.random() < 0.15:
        fc |= 0x80
    return bytes([fc]) + rng.randbytes(rng.choice([0, 1, 2, 3, 4, 5, 6, 9, 12, 20, 40]))


def test_modbus_fuzz():
    seed = 20261218
    rng = random.Random(seed)
    kinds = {"request", "response", "exception"}
    i = 0
    try:
        for i in range(2500):
            pdu = _random_pdu(rng)
            request = rng.random() < 0.5
            d = M.decode_pdu(pdu, request)
            assert d["kind"] in kinds and d["fc"] == pdu[0] & 0x7F, d
            unit = rng.randrange(256)
            frame = rtu_wrap(unit, pdu)
            r = M.decode_rtu(frame, request)
            assert r["crc"] == "ok" and r["unit"] == unit and r["summary"].startswith("RTU"), r
            # damaged: a byte flipped, cut short
            hurt = bytearray(frame)
            hurt[rng.randrange(len(hurt))] ^= 1 << rng.randrange(8)
            r = M.decode_rtu(bytes(hurt), request)
            assert r["crc"] == "bad" and isinstance(r["summary"], str), r
            cut = frame[:rng.randrange(len(frame) + 1)]
            r = M.decode_rtu(cut, request)
            assert r["kind"] in kinds and r["summary"].startswith("RTU"), r
            adu = tcp(rng.randrange(65536), unit, pdu,
                      length=rng.choice([None, None, rng.randrange(0, 300)]))
            t = M.decode_tcp(adu[:rng.randrange(len(adu) + 1)] if rng.random() < 0.3 else adu,
                             request)
            assert t["kind"] in kinds and t["summary"].startswith("TCP"), t
        # a stream of pieces, frames and noise through one decoder
        dec = M.ModbusDecoder()
        ts = 0
        for i in range(3000):
            ts += rng.choice([10**3, 10**6, 2 * 10**8])
            choice = rng.random()
            if choice < 0.3:
                data = rtu_wrap(rng.randrange(1, 4), _random_pdu(rng))
            elif choice < 0.5:
                data = tcp(rng.randrange(8), 1, _random_pdu(rng))
            elif choice < 0.8:
                whole = rtu_wrap(1, _random_pdu(rng))
                cut = rng.randrange(len(whole) + 1)
                data = whole[:cut] if rng.random() < 0.5 else whole[cut:]
            else:
                data = rng.randbytes(rng.choice([0, 1, 3, 7, 50, 300, 1100]))
            to = rng.random() < 0.5
            for no, f in dec.feed(ev(i + 1, ts, to, data, sid=rng.randrange(3))):
                assert no == i + 1 and f["kind"] in kinds and f["proto"] in ("rtu", "tcp"), f
                assert isinstance(f["summary"], str) and f["summary"], f
            assert all(len(p[0]) < MAX_ADU for p in dec._pieces.values()), dec._pieces
            assert len(dec._pending_tcp) <= M.ModbusDecoder.MAX_PENDING
        assert dec.decoded, "the stream held frames"
    except Exception:
        print(f"modbus fuzz failed: seed {seed}, iteration {i}")
        raise
    print("Modbus fuzz: random, damaged and cut frames decode without an error; the decoder "
          "stays bounded  OK")


def main() -> None:
    t0 = time.monotonic()
    test_recorder_order_and_store_switch()
    test_later_into_the_store_it_had()
    test_mapping_lines_ready_when_the_store_cant_open()
    test_refusal_summary_that_fails()
    test_content_recorder_minutes()
    test_modbus_fields()
    test_modbus_decoder_pieces_and_pairs()
    test_modbus_fuzz()
    print(f"all capture / Modbus edge tests passed in {time.monotonic() - t0:.1f} s")


if __name__ == "__main__":
    main()
