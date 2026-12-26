"""The driver test tools' parameters (ser2netweb/can/drivertest.py): every bound refused
with its reason, when the job is made (the parameters) or when it starts (identifiers,
masks, hex data, filters, responder rules, steps), on a stand-in hub; and the pure parts:
candump text and JSON frames, compare() unordered, a reply rule's matching.

Pure Python, no bus. Run: python3 tests/can/test_can_drivertest_params.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import drivertest as dt
from ser2netweb.can import jobs
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, Frame, raw_dlc
from ser2netweb.can.jobs import JobError
from tests._fake_canhub import FakeHub

# (kind, parameters, a piece of the refusal): refused when the job is made
MADE = [
    ("canfdtest", {"in_flight": 0}, "in_flight: 1 to 250"),
    ("canfdtest", {"in_flight": 251}, "in_flight: 1 to 250"),
    ("canfdtest", {"count": 0}, "count or duration_s"),
    ("canfdtest", {"length": 9}, "length: 1 to 8"),
    ("canfdtest", {"brs": True}, "brs needs fd"),
    ("canfdtest", {"reply_timeout_ms": 9}, "reply_timeout_ms: 10 to 60000"),
    ("canfdtest", {"clock": "sundial"}, "clock: auto, hardware or software"),
    ("sequence", {"width": 9}, "width: 1 to 8"),
    ("sequence", {"offset": 64}, "offset: 0 to 63"),
    ("sequence", {"byteorder": "middle"}, "byteorder: little or big"),
    ("sequence", {"step": 0}, "step: at least 1"),
    ("sequence", {"modulus": -1}, "modulus: 0 or more"),
    ("sequence", {"duration_s": 0}, "count or duration_s"),
    ("sequence", {"idle_timeout_s": -1}, "idle_timeout_s and max_problems"),
    ("sequence", {"max_problems": -1}, "idle_timeout_s and max_problems"),
    ("id-sweep", {}, "Give ids (ranges) or filters"),
    ("id-sweep", {"ids": "100", "reply_timeout_ms": 0}, "reply_timeout_ms: 1 to 10000"),
    ("id-sweep", {"ids": "100", "in_flight": 33}, "in_flight: 1 to 32"),
    ("id-sweep", {"ids": "100", "max_probes": 65_537}, "max_probes: 1 to 65536"),
    ("generator", {"id_mode": "spiral"}, "id_mode: fixed, increment or random"),
    ("generator", {"duration_s": 0}, "count or duration_s"),
    ("generator", {"rtr": True, "fd": True}, "CAN FD has no remote frames"),
    ("generator", {"raw_dlc": True, "fd": True}, "raw_dlc is for classic frames"),
    ("generator", {"brs": True}, "brs needs fd"),
    ("generator", {"length": 9}, "length: 0 to 8"),
    ("generator", {"length": 16, "raw_dlc": True}, "length: 0 to 8"),
    ("generator", {"burst": 0}, "burst: 1 to 10000"),
    ("generator", {"gap_ms": -1}, "gap_ms: 0 to 3600000"),
    ("generator", {"target_load_percent": 101}, "target_load_percent: 0 to 100"),
    ("generator", {"max_outstanding": 0}, "max_outstanding: 1 to 10000"),
    ("timing-matrix", {"bitrates": [500000], "exchange": "shout"}, "exchange: echo or listen"),
    ("timing-matrix", {}, "Give steps, or bitrates"),
    ("timing-matrix", {"steps": [{"warp": 9}]}, "steps[0]: an object with bitrate"),
    ("timing-matrix", {"steps": ["500k"]}, "steps[0]: expected an object"),
    ("timing-matrix", {"bitrates": [500000], "rounds": 0}, "rounds: 1 to 10000"),
    ("timing-matrix", {"bitrates": [500000], "in_flight": 51}, "in_flight: 1 to 50"),
    ("timing-matrix", {"bitrates": [500000], "settle_ms": 10_001}, "settle_ms: 0 to 10000"),
    ("timing-matrix", {"bitrates": [500000], "step_timeout_s": 0.1}, "step_timeout_s"),
    ("latency", {"count": 0}, "count: 1 to 100000"),
    ("latency", {"interval_ms": -1}, "interval_ms: 0 or more"),
    ("latency", {"timeout_ms": 0}, "timeout_ms: 1 to 60000"),
    ("latency", {"clock": "x"}, "clock: auto, hardware or software"),
    ("latency", {"brs": True}, "brs needs fd"),
    ("expect", {}, "expected: at least one frame"),
    ("expect", {"expected": ["1#"] * 10_001}, "At most 10000 expected"),
    ("expect", {"expected": ["1#"], "stimulus": ["2#"] * 1001}, "1000 stimulus"),
    ("expect", {"expected": ["1#"], "window_ms": 600_001}, "window_ms: 0 to 600000"),
    ("expect", {"expected": ["1#"], "tolerance_ms": -1}, "tolerance_ms: 0 or more"),
    ("responder", {}, "rules: 1 to 64"),
    ("responder", {"rules": ["1"]}, "rules[0]: expected an object"),
    ("responder", {"rules": [{"id": "1"}], "duration_s": -1}, "duration_s and max_total"),
    ("responder", {"rules": [{"id": "1"}], "max_total": -1}, "duration_s and max_total"),
    ("nonesuch", {}, "Unknown job kind"),
]

# refused when the job starts (prepare)
STARTED = [
    ("canfdtest", {"ping_id": "800"}, "ping_id: not a CAN identifier"),
    ("canfdtest", {"pong_id": "77"}, "pong_id must differ from ping_id"),
    ("canfdtest", {"ping_id": "100", "pong_id": "100x"}, None),     # pong 29-bit: fine
    ("canfdtest", {"extended": True, "fd": True, "brs": True, "length": 12}, None),
    ("sequence", {"mask": "xyz"}, "mask: not a hex mask"),
    ("sequence", {"id": "18DA00F1x", "mask": "1FFFFF00"}, None),
    ("id-sweep", {"ids": "100-0FF"}, "ids: Not an identifier or a range"),
    ("id-sweep", {"ids": "100", "data": "00" * 9}, "data: at most 8 bytes"),
    ("id-sweep", {"ids": "100", "data": "0g"}, "data: not hex bytes"),
    ("id-sweep", {"filters": [7]}, "filters[0]"),
    ("id-sweep", {"filters": ["12G/7FF"]}, "filters[0]: not a CAN identifier"),
    ("generator", {"id_min": "200", "id_max": "100"}, "id_max must not be below id_min"),
    ("generator", {"data": "abc"}, "data: not hex bytes"),
    ("latency", {"request_data": "00" * 9}, "request_data: a length a frame can have"),
    ("latency", {"response_mask": "zz"}, "response_mask: not a hex mask"),
    ("responder", {"rules": [{"id": "1", "colour": "red"}]}, "rules[0]: an object with"),
    ("responder", {"rules": [{"id": "1", "data": "0102", "data_mask": "ff"}]},
     "data_mask must be as long as data"),
    ("responder", {"rules": [{"id": "1", "reply_mode": "echo"}]}, "reply_mode: fixed, copy"),
    ("responder", {"rules": [{"id": "1", "delay_ms": -1}]}, "delay_ms: 0 to 3600000"),
    ("responder", {"rules": [{"id": "1", "delay_ms": True}]}, "delay_ms: 0 to 3600000"),
    ("responder", {"rules": [{"id": "1", "delay_ms": "5"}]}, "delay_ms: 0 to 3600000"),
    ("responder", {"rules": [{"id": "1", "reply_len": 9}]}, "reply_len a frame length"),
    ("responder", {"rules": [{"id": "1", "max_count": -2}]}, "max_count: 0 or more"),
    ("responder", {"rules": [{"id": "1", "fd": True, "reply_len": 12}]}, None),
    ("timing-matrix", {"bitrates": list(range(100_000, 165_000, 1000))}, "At most 64 steps"),
    ("timing-matrix", {"bitrates": [500_000, 250_000], "sample_points": [0.75, 0.875],
                       "data_bitrates": [1_000_000, 2_000_000, 4_000_000],
                       "data_sample_points": [0.7, 0.8, 0.75, 0.8, 0.85, 0.9]},
     "At most 64 steps"),
    ("expect", {"expected": ["123"]}, "candump form ID#DATA"),
    ("expect", {"expected": ["123##"]}, "CAN FD form ID##FDATA"),
    ("expect", {"expected": ["123#" + "00" * 9]}, "9 bytes is no length"),
    ("expect", {"expected": [{"id": "1", "t_ms": "soon"}]}, "t_ms must be a number"),
    ("expect", {"expected": [{"id": "1", "t_ms": True}]}, "t_ms must be a number"),
    ("expect", {"expected": [7]}, "a frame object or candump text"),
]


def test_refused_when_made():
    hub = FakeHub()
    for kind, params, text in MADE:
        try:
            jobs.make_job(kind, hub, params, user="t", role="operator")
            raise AssertionError(f"{kind} took {params}")
        except jobs.JobError as e:
            assert e.code == "bad-request" and text in e.detail, (kind, params, e.detail)
    print(f"parameters: {len(MADE)} out-of-range values refused with their reasons  OK")


def test_refused_when_started():
    for kind, params, text in STARTED:
        hub = FakeHub()
        job = jobs.make_job(kind, hub, {**_defaults(kind), **params}, user="t", role="admin")
        try:
            job.start()
        except jobs.JobError as e:
            assert text is not None, (kind, params, e.detail)
            assert e.code == "bad-request" and text in e.detail, (kind, params, e.detail)
            assert job.state == "starting" and all(s in hub.closed for s in hub.sessions), \
                (kind, params, "a port opened before the refusal is closed")
            continue
        assert text is None, f"{kind} started with {params}"
        job.cancel()
        assert job.wait(10), job.status()
    print(f"parameters: {len(STARTED)} identifiers, masks, data, filters, rules and steps "
          "checked at the start  OK")


def _defaults(kind):
    return {"canfdtest": {"count": 1}, "sequence": {"count": 1},
            "generator": {"count": 1}, "latency": {"count": 1},
            "id-sweep": {}, "responder": {}, "timing-matrix": {"settle_ms": 0},
            "expect": {"window_ms": 1}}[kind]


def test_frames_and_compare():
    e = dt.parse_frame("123#R")
    assert (e.can_id, e.length, e.data) == (0x123 | CAN_RTR_FLAG, 0, b"")
    e = dt.parse_frame("123#r8")
    assert (e.can_id, e.length) == (0x123 | CAN_RTR_FLAG, 8)
    e = dt.parse_frame("18DAF110x##3" + "11" * 12)
    assert e.can_id == 0x18DAF110 | CAN_EFF_FLAG and e.flags == F_FD | F_BRS and e.length == 12
    e = dt.parse_frame({"id": "7DF", "rtr": True, "len": 3, "t_ms": 5})
    assert (e.can_id & CAN_RTR_FLAG, e.length, e.t_ms) == (CAN_RTR_FLAG, 3, 5.0)
    assert dt.parse_frame({"id": "1", "data": "01", "fd": True, "brs": True}).flags == F_FD | F_BRS
    assert e.to_dict()["rtr"] is True and e.key() == (0x7DF | CAN_RTR_FLAG, 0)

    # candump's forms for a classic DLC of 9 to 15 (what its download writes)
    e = dt.parse_frame("123#0001020304050607_C")
    assert (e.length, e.data, raw_dlc(e.flags)) == (8, bytes(range(8)), 12), e.to_dict()
    e = dt.parse_frame("123#R8_f")
    assert (e.can_id, e.length, raw_dlc(e.flags)) == (0x123 | CAN_RTR_FLAG, 8, 15), e.to_dict()
    assert dt.parse_frame("123#01_02").data == b"\x01\x02"
    for item in ("123##G1", "123##", "123#RX", "123#R9", "123#R4_C", "123#01_C", "123#zz",
                 {"id": "1", "rtr": True, "len": "x"}, {"id": "1", "rtr": True, "len": 9},
                 {"id": "1", "rtr": True, "len": [1]}):
        try:
            dt.parse_frame(item, "expected[3]")
            raise AssertionError(f"taken: {item}")
        except JobError as e:
            assert e.code == "bad-request" and e.detail.startswith("expected[3]"), e.detail
    for key, value in (("reply_offset", "x"), ("reply_offset", 2**40), ("max_count", [1]),
                       ("max_count", -1), ("reply_len", "a"), ("reply_len", 9),
                       ("reply_offset", float("inf"))):
        try:
            dt._Rule(2, {"id": "100", key: value})
            raise AssertionError(f"taken: {key} {value}")
        except JobError as e:
            assert e.code == "bad-request" and e.detail.startswith("rules[2]"), e.detail

    def f(seq, can_id, data, ts=0):
        return Frame(seq, ts, 0, can_id, 0, len(data), data, 0)

    expected = [dt.parse_frame("100#0102"), dt.parse_frame("100#0304"),
                dt.parse_frame("200#05")]
    got = [f(1, 0x100, b"\x03\x04"), f(2, 0x100, b"\x01\xFF"), f(3, 0x300, b"\x09")]
    r = dt.compare(expected, got, ordered=False)
    assert r["matched"] == 1 and len(r["different"]) == 1, r
    assert r["different"][0]["index"] == 0 and r["different"][0]["bytes"] == [
        {"i": 1, "expected": "02", "got": "FF"}], r["different"]
    assert [m["index"] for m in r["missing"]] == [2] and r["extra"][0]["id"] == "300", r
    # ordered: the same frames, a different pairing
    r = dt.compare(expected, got, ordered=True)
    assert r["matched"] == 0 and len(r["different"]) == 2 and r["missing"][0]["index"] == 2, r
    assert dt._ranges([0x100, 0x101, 0x103, 0x100 | CAN_RTR_FLAG, 0x5 | CAN_EFF_FLAG]) == [
        "100-101", "103", "100 (remote)", "00000005x"]
    print("frames: candump text (remote, its length, CAN FD with BRS) and JSON; compare() "
          "unordered pairs the exact frame first; identifier ranges  OK")


def test_rule_matching():
    rule = dt._Rule(0, {"id": "100", "mask": "7F0", "rtr": False, "data": "10", "data_mask": "F0",
                        "reply_offset": 8, "reply_mode": "increment"})

    def f(can_id, data):
        return Frame(1, 0, 0, can_id, 0, len(data), data, 0)

    assert rule.matches(f(0x10F, b"\x1A"))
    assert not rule.matches(f(0x10F | CAN_RTR_FLAG, b""))      # a remote frame
    assert not rule.matches(f(0x10F, b""))                     # too short for its data
    assert not rule.matches(f(0x10F, b"\x2A"))                 # data under the mask differs
    assert not rule.matches(f(0x11F, b"\x1A"))                 # identifier under the mask
    assert rule.reply(f(0x10F, b"\x1A\xFF")) == (0x117, 0, 2, b"\x1B\x00")
    flt = dt._filter({"id": "120", "mask": "7F0", "rtr": True}, 0)
    assert flt.accepts(0x125 | CAN_RTR_FLAG) and not flt.accepts(0x125)
    assert not flt.accepts(0x125 | CAN_EFF_FLAG | CAN_RTR_FLAG)
    print("responder rules: identifier / mask, remote, data under its mask, increment reply; "
          "a filter for remote frames only  OK")


def main():
    test_refused_when_made()
    test_refused_when_started()
    test_frames_and_compare()
    test_rule_matching()
    print("\nPASS: CAN driver test tools, parameters")


if __name__ == "__main__":
    main()
