"""The driver test tools (ser2netweb/can/drivertest.py) against DUTs scripted frame by
frame on a stand-in hub (tests/_fake_canhub.py): each fault comes in the exact order the
test gives, so each is reported exactly once.

  * canfdtest: an echo with other bytes, an answer before the echo, a duplicate answer,
    one nobody asked for, one from before the run (stale), answers out of order, frames
    that never come back (no echo), a refusal in the middle (the job ends with its code),
    the bus closing the session, a hub whose snapshot fails (no drops counted);
  * sequence: error and remote frames apart, frames too short for the counter, the end at
    max_problems, at duration_s with nothing received (fail), loss on this side in the
    summary;
  * id sweep: both formats of 29-bit filters, ranges cut at max_probes (said, and no
    pass), a fixed reply identifier (also from an adapter without transmit echoes, whose
    device answers before the frame shows as sent), probes the hub refuses (listed; not
    started only when it refuses them all) or refuses for good (the job ends), probes
    not sent, late replies and other frames, the bus closing the session;
  * generator: CAN FD lengths, bursts held above the bus-load ceiling and by a full
    outstanding limit, a catch-up after it fell behind, every transmit result (expired,
    flushed, failed with its error, refused), refusals that end it or are counted, a run
    whose last frames never come back;
  * timing matrix: bit rates x data bit rates, settings the adapter did not take, a refusal
    during the echo, listening with error frames, a cancel between steps, steps given as
    a dataclass that BusSettings does not know;
    also: a 29-bit range, no gap, a target load after a hold, results that never come;
  * latency (also on an adapter without transmit echoes): a refusal, a failed request, an early and a non-matching response, error
    frames, the bus closing the session, a cancel during the interval;
  * expectation: a stimulus refused, not sent, or never confirmed; events, the bus
    closing the session, a cancel (no verdict); thousands of frames;
  * responder: its replies refused, failed, unknown results, events, remote and short
    frames, every rule spent, duration_s, the bus closing the session.

Pure Python, no bus. Run: python3 tests/can/test_can_drivertest_scripted.py
"""
import json
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import drivertest as dt
from ser2netweb.can import jobs
from ser2netweb.can.backend import BusSettings
from ser2netweb.can.errors import CAN_ERR_BUSERROR
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_FD, F_TX,
                                  FD_LENGTHS)
from tests._fake_canhub import FakeHub

WAIT = 30.0
LOG = logging.getLogger("test_can_drivertest_scripted")


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.002)
    return True


def _start(hub, kind, params, role="admin"):
    job = jobs.make_job(kind, hub, params, user="tess", role=role)
    job.start()
    return job


def _run(hub, kind, params, role="admin"):
    job = _start(hub, kind, params, role)
    assert job.wait(WAIT), job.status()
    st = job.status()
    json.dumps(st)
    return job, st


def _pong(data):
    return bytes((b + 1) & 0xFF for b in data)


def _err_frame(hub, s):
    hub.reply(s, CAN_ERR_FLAG | CAN_ERR_BUSERROR, bytes(8))


# ---------------------------------------------------------------------------- canfdtest
def test_canfdtest_faults():
    calls = []

    def dut(hub, s, req):
        calls.append(req)
        n = len(calls)
        if n == 1:
            hub.reply(s, 0x78, b"\xEE" * 8)                  # before any answer: stale
            hub.echo(s, req, data=b"\x55" * 8)               # the echo with other bytes
            hub.reply(s, 0x78, _pong(req.data))
        elif n == 2:
            hub.reply(s, 0x78, _pong(req.data))              # before its echo
            hub.echo(s, req)
            hub.reply(s, 0x78, _pong(req.data))              # again: a duplicate
            hub.reply(s, 0x78, b"\xAB" * 8)                  # nobody asked for this
        else:
            hub.echo(s, req)
            hub.reply(s, 0x78, _pong(req.data))

    hub = FakeHub(dut=dut)
    hub.snapshot_error = RuntimeError("no snapshot")
    job, st = _run(hub, "canfdtest", {"count": 3, "in_flight": 1})
    r = st["result"]
    assert (r["ok"], r["echo_mismatch"], r["rx_before_echo"], r["duplicates"],
            r["unexpected"], r["stale"]) == (3, 1, 1, 1, 1, 1), r
    assert r["hub_dropped"] == 0 and st["verdict"] == "fail", st
    assert r["problems"]["counts"] == {"echo-mismatch": 1, "duplicate": 1,
                                       "unexpected-reply": 1}, r["problems"]
    print("canfdtest: echo with other bytes, answer before its echo, duplicate, unasked and "
          "stale answers, each counted once  OK")


def test_canfdtest_out_of_order_and_no_echo():
    held = []

    def dut(hub, s, req):
        held.append(req)
        if len(held) == 2:
            for r in held:
                hub.echo(s, r)
            hub.reply(s, 0x78, _pong(held[1].data))
            hub.reply(s, 0x78, _pong(held[0].data))

    job, st = _run(FakeHub(dut=dut), "canfdtest", {"count": 2, "in_flight": 2})
    r = st["result"]
    assert (r["ok"], r["out_of_order"]) == (2, 1) and st["verdict"] == "fail", r
    assert r["problems"]["items"][0]["code"] == "out-of-order", r["problems"]
    # nothing comes back: no echo, after max_age + the reply timeout
    hub = FakeHub(tx={"max_age_ms": 10})
    job, st = _run(hub, "canfdtest", {"count": 2, "in_flight": 1, "reply_timeout_ms": 10})
    r = st["result"]
    assert (r["no_echo"], r["ok"], r["completed"]) == (2, 0, 2), r
    assert "2 round trips: 0 good, 2 lost" in st["summary"], st["summary"]
    print("canfdtest: answers out of order; frames that never come back (no echo)  OK")


def test_canfdtest_refused_and_closed():
    def refuse_second(hub, s, req):
        if len(hub.sent) >= 2:
            return "rate-limit"
        hub.echo(s, req)
        hub.reply(s, 0x78, _pong(req.data))
        return None

    job, st = _run(FakeHub(dut=refuse_second), "canfdtest", {"count": 5, "in_flight": 1})
    assert st["state"] == "error" and st["error"]["code"] == "rate-limit", st
    assert "rate limit" in st["error"]["detail"]

    def closes(hub, s, req):
        hub.echo(s, req)
        hub.event(s, "closed", {"reason": "bus stopped"})

    job, st = _run(FakeHub(dut=closes), "canfdtest", {"count": 5, "in_flight": 1})
    assert st["state"] == "error" and st["error"]["code"] == "closed", st
    assert "bus stopped" in st["error"]["detail"]
    print("canfdtest: a refusal in the middle ends the job with its code; the bus closing "
          "the session  OK")


# ---------------------------------------------------------------------------- sequence
def test_sequence_paths():
    hub = FakeHub()
    job = _start(hub, "sequence", {"id": "2", "width": 2, "count": 6, "max_problems": 0})
    s = hub.sessions[0]
    assert _wait(lambda: hub.snapshots >= 1)          # the job noted the hub's drops so far
    hub.dropped = 4                                   # the hub dropped some meanwhile
    _err_frame(hub, s)
    hub.reply(s, 0x2 | CAN_RTR_FLAG)
    hub.reply(s, 0x2, b"\x00\x00")
    hub.reply(s, 0x2, b"\x01")                        # too short for a 2-byte counter
    hub.reply(s, 0x2, b"\x01\x00")
    hub.reply(s, 0x2, b"\x02\x00")
    hub.reply(s, 0x2, b"\x02\x00")                    # repeated
    hub.reply(s, 0x2, b"\x03\x00")
    assert job.wait(WAIT)
    st = job.status()
    r = st["result"]
    assert (r["received"], r["short"], r["error_frames"], r["repeated"], r["in_sequence"]) == (
        6, 1, 1, 1, 4), r
    assert r["host_lost"] == 4 and "4 frames were lost on this side" in st["summary"], st
    # max_problems: the end at the second problem
    hub = FakeHub()
    job = _start(hub, "sequence", {"id": "2", "count": 100, "max_problems": 2})
    s = hub.sessions[0]
    for b in (b"\x00", b"\x05", b"\x09", b"\x0a"):
        hub.reply(s, 0x2, b)
    assert job.wait(WAIT)
    r = job.status()["result"]
    assert r["gaps"] == 2 and r["problems"]["counts"] == {"gap": 2}, r
    # the device stops long before the count: no verdict, and what is missing is said
    hub = FakeHub()
    job = _start(hub, "sequence", {"id": "2", "count": 100, "duration_s": 0.3})
    for i in range(5):
        hub.reply(hub.sessions[0], 0x2, bytes([i]))
    assert job.wait(WAIT)
    st = job.status()
    assert st["verdict"] is None and st["result"]["short_of_count"] == 95, st
    assert "95 frames are missing to the count" in st["summary"], st["summary"]
    # duration_s with nothing received: a fail, no frames
    job, st = _run(FakeHub(), "sequence", {"id": "2", "duration_s": 0.2})
    assert st["verdict"] == "fail" and st["result"]["received"] == 0, st
    print("sequence: error and remote frames apart, short frames, a repeat, loss on this "
          "side, max_problems, duration with nothing received  OK")


# ---------------------------------------------------------------------------- id sweep
def test_id_sweep_paths():
    # 29-bit filters in both formats, a fixed reply identifier; the DUT takes 18DA00F1x only
    def dut(hub, s, req):
        hub.tx(s, req, "sent")
        hub.echo(s, req)
        if req.can_id == 0x18DA00F1 | CAN_EFF_FLAG:
            hub.reply(s, 0x7E8, b"\x01")

    hub = FakeHub(dut=dut)
    job, st = _run(hub, "id-sweep", {"filters": ["18DA00F1x/1FFFFFFF"], "neighbours": False,
                                     "both_formats": True, "reply_id": "7E8",
                                     "reply_timeout_ms": 5})
    r = st["result"]
    sent = [req.can_id for _s, req in hub.sent]
    assert sent == [0x18DA00F1 | CAN_EFF_FLAG, (0x18DA00F1 >> 18) & 0x7FF, 0x18DA00F1 & 0x7FF], \
        [hex(x) for x in sent]
    assert (r["reacted"], r["unexpected_accept_count"], r["unexpected_reject_count"]) == (
        1, 0, 0) and st["verdict"] == "pass", r
    assert "should have been filtered out" in st["summary"]
    # ranges cut at max_probes; the hub refuses some (listed), others not sent, a late reply
    late_for = []

    def dut2(hub, s, req):
        ident = req.can_id
        if ident == 0x101:
            return "id-not-allowed"
        if ident == 0x102:
            hub.tx(s, req, "expired")
            return None
        hub.echo(s, req)
        _err_frame(hub, s)
        hub.event(s, "state", {"state": "error-active"})
        hub.reply(s, 0x555, b"\x00")                   # nobody's
        if ident == 0x103:
            late_for.append(req)                        # answered with the next probe
        elif late_for:
            hub.reply(s, 0x104, b"\x01")                # 0x103's reply, late
            late_for.clear()
        return None

    hub = FakeHub(dut=dut2)
    job, st = _run(hub, "id-sweep", {"ids": "100-1FF, 200-2FF, 300-3FF, 400-4FF, 500-5FF, "
                                            "600-6FF", "max_probes": 5, "in_flight": 1,
                                     "reply_timeout_ms": 5})
    r = st["result"]
    assert r["probes"] == 5 and r["truncated"] is True, r
    rows = {row["id"]: row for row in r["rows"]}
    assert rows["101"]["refused"] == "id-not-allowed" and rows["102"]["refused"] == "expired"
    assert rows["103"]["late"] and not rows["103"]["reacted"], rows["103"]
    assert r["refused"] == 2 and r["other_frames"] >= 3, r
    # a refusal for good ends the job
    job, st = _run(FakeHub(dut=lambda h, s, req: "tx-disabled"), "id-sweep", {"ids": "100"})
    assert st["state"] == "error" and st["error"]["code"] == "tx-disabled", st
    # the bus closes the session
    job, st = _run(FakeHub(dut=lambda h, s, req: h.event(s, "closed", {"reason": "gone"})),
                   "id-sweep", {"ids": "100-10F", "reply_timeout_ms": 1000})
    assert st["state"] == "error" and st["error"]["code"] == "closed", st
    print("id sweep: 29-bit filters in both formats, fixed reply identifier, ranges cut, "
          "refused and unsent probes, late replies, other frames, closed  OK")


def test_id_sweep_cut():
    """A range longer than max_probes is cut: said in the result and the summary, and what was
    not tried is no pass."""
    params = {"filters": ["18DA0000x/1FFF0000"], "neighbours": False, "max_probes": 6,
              "in_flight": 4, "reply_timeout_ms": 2000}

    def answers(hub, s, req):
        hub.echo(s, req)
        hub.reply(s, req.can_id + 1, b"\x01")

    for ids, probes, cut in (("18DA0000x-18DAFFFFx", 6, True), ("18DA0010x-18DA0014x", 6, False),
                             ("18DA0010x-18DA0015x", 6, True),
                             # (many short ranges: the rest is not even looked at)
                             (", ".join(["18DA0010x-18DA0014x"] * 5 + ["18DA0020x"]), 6, True)):
        job, st = _run(FakeHub(dut=answers), "id-sweep", {**params, "ids": ids})
        r = st["result"]
        assert (r["probes"], r["truncated"]) == (probes, cut), (ids, r["probes"], r["truncated"])
        assert r["reacted"] == probes and r["unexpected_reject_count"] == 0, r["reacted"]
        assert st["verdict"] == (None if cut else "pass"), (ids, st["verdict"])
        assert ("the sweep was cut at 6 probes" in st["summary"]) is cut, st["summary"]
    print("id sweep: a range cut at max_probes is said, without a pass  OK")


def test_id_sweep_refused_identifiers():
    """An identifier the bus may not send is listed as refused, wherever it stands; the sweep
    is refused when none may be sent, or for any other reason."""
    def hub_allowing(*ids):
        hub = FakeHub(dut=lambda hub, s, req: hub.echo(s, req) and None
                      if req.can_id in ids else "id-not-allowed")
        hub.tx_refusal = lambda s, can_id, flags, raw: None if can_id in ids else "id-not-allowed"
        return hub

    job, st = _run(hub_allowing(0x110, 0x111), "id-sweep", {"ids": "10E-111",
                                                            "reply_timeout_ms": 5})
    r = st["result"]
    assert (r["tried"], r["refused"]) == (2, 2), r
    assert [row["id"] for row in r["rows"] if row["refused"]] == ["10E", "10F"], r["rows"]
    for hub, code in ((hub_allowing(), "id-not-allowed"), (FakeHub(refusal="listen-only"),
                                                           "listen-only")):
        try:
            _start(hub, "id-sweep", {"ids": "10E-111"})
            raise AssertionError(f"started though refused with {code}")
        except jobs.JobError as e:
            assert e.code == code, e.code
    print("id sweep: identifiers that may not be sent are listed as refused, the first one "
          "too; refused when none may be  OK")


def test_id_sweep_fixed_answer_without_echoes():
    """An adapter without transmit echoes: the hub shows a probe as sent when its estimated
    time is over, after a quick device's answer (which has a fixed identifier here)."""
    def quick(hub, s, req):
        time.sleep(0.002)                                 # its time on the wire and more
        if req.can_id & 0x7F0 == 0x120:
            hub.reply(s, 0x7E8, b"\x01")
        hub.echo(s, req)
        hub.tx(s, req, "sent")

    params = {"filters": ["120/7F0"], "ids": "11E-131", "neighbours": False, "reply_id": "7E8",
              "reply_timeout_ms": 20}
    job, st = _run(FakeHub(dut=quick, confirms=False), "id-sweep", params)
    r = st["result"]
    assert (r["accepted"], st["verdict"]) == (["120-12F"], "pass"), (r["accepted"], r["late"])
    # with echoes, an answer before the probe's own echo is not that probe's
    job, st = _run(FakeHub(dut=quick), "id-sweep", {**params, "ids": "120"})
    assert st["result"]["reacted"] == 0, st["result"]
    print("id sweep with a fixed answer on an adapter without echoes: an answer before the "
          "probe shows as sent counts  OK")


# ---------------------------------------------------------------------------- generator
def _confirming(results=("sent",)):
    """A DUT that confirms each frame with the next of `results` (cycling)."""
    n = [0]

    def dut(hub, s, req):
        result = results[n[0] % len(results)]
        n[0] += 1
        if result.startswith("!"):
            return result[1:]
        extra = {"error": "bus-off"} if result == "failed" else {}
        hub.tx(s, req, result, **extra)
        return None

    return dut


def test_generator_results_and_fd():
    hub = FakeHub(dut=_confirming(("sent", "expired", "flushed", "failed", "rate-limit")),
                  actual={"bitrate": 500_000, "data_bitrate": 2_000_000})
    job, st = _run(hub, "generator", {"fd": True, "brs": True, "count": 10, "gap_ms": 0,
                                      "burst": 5, "len_mode": "increment", "seed": 7})
    r = st["result"]
    assert (r["sent"], r["expired"], r["flushed"], r["failed"], r["refused"]) == (
        2, 2, 2, {"bus-off": 2}, {"rate-limit": 2}), r
    lengths = [req.length for _s, req in hub.sent]
    assert lengths == [FD_LENGTHS[i % 16] for i in range(10)], lengths
    assert all(req.flags & F_FD for _s, req in hub.sent)
    assert "2 frames sent" in st["summary"], st["summary"]
    hub = FakeHub(dut=_confirming())
    job, st = _run(hub, "generator", {"fd": True, "count": 20, "gap_ms": 0, "burst": 20,
                                      "len_mode": "random", "seed": 3})
    assert all(req.length in FD_LENGTHS for _s, req in hub.sent) and st["result"]["sent"] == 20
    # refusals the hub gives per frame are counted; one that is for good ends the job
    hub = FakeHub(dut=_confirming(("sent", "!queue-full")))
    job, st = _run(hub, "generator", {"count": 4, "gap_ms": 0, "burst": 4})
    assert st["result"]["refused"] == {"queue-full": 2} and st["result"]["sent"] == 2, st
    job, st = _run(FakeHub(dut=_confirming(("!tx-disabled",))), "generator",
                   {"count": 4, "gap_ms": 0})
    assert st["state"] == "error" and st["error"]["code"] == "tx-disabled", st
    print("generator: CAN FD lengths, every transmit result, refusals counted or ending "
          "the job  OK")


def test_generator_held_behind_and_closed():
    # above the bus-load ceiling: every burst held
    hub = FakeHub(dut=_confirming(), tx={"max_load_percent": 50.0}, load=80.0)
    job, st = _run(hub, "generator", {"duration_s": 0.3, "gap_ms": 10})
    assert st["result"]["held"] > 0 and st["result"]["requested"] == 0, st["result"]
    # a full outstanding limit (nothing is confirmed): smaller bursts held
    sleeper = {"first": True}

    def slow_then_silent(hub, s, req):
        if sleeper["first"]:
            sleeper["first"] = False
            time.sleep(1.2)                   # the job falls more than 1 s behind
        return None

    hub = FakeHub(dut=slow_then_silent, tx={"max_age_ms": 100})
    job = _start(hub, "generator", {"duration_s": 1.5, "gap_ms": 10, "burst": 3,
                                    "max_outstanding": 4})
    assert job.wait(WAIT)
    r = job.status()["result"]
    assert r["requested"] == 4 and r["outstanding"] == 4, r
    # after it fell behind it goes on at the gap's pace (about 30 bursts in the 0.3 s left),
    # not in a catching-up rush of the ~120 bursts it missed
    assert 1 <= r["held"] <= 60, r
    assert r["sent"] == 0
    # the bus closes the session; events that are not transmit results
    def closes(hub, s, req):
        hub.event(s, "state", {"state": "error-warning"})
        _err_frame(hub, s)
        if len(hub.sent) >= 3:
            hub.event(s, "closed", {"reason": "bye"})

    job, st = _run(FakeHub(dut=closes), "generator", {"count": 100, "gap_ms": 1})
    assert st["state"] == "error" and st["error"]["code"] == "closed", st
    assert st["result"]["error_frames"] >= 1, st["result"]
    print("generator: held above the load ceiling and by the outstanding limit, no "
          "catching-up burst after falling behind, frames never confirmed, closed  OK")


def test_generator_range_format():
    """An x on a limit of the range makes it one of 29-bit identifiers, whatever `extended`
    says; the first of them is what the bus is asked about."""
    asked = []
    for mode, low, high in (("random", "18DA0000x", "18DAFFFFx"), ("increment", "0", "3x"),
                            ("increment", "18DA0000x", "18DA0003x")):
        hub = FakeHub(dut=_confirming())
        hub.tx_refusal = lambda s, can_id, flags, raw: asked.append(can_id)
        _job, st = _run(hub, "generator", {"id_mode": mode, "id_min": low, "id_max": high,
                                           "count": 8, "gap_ms": 0, "burst": 8, "seed": 5})
        ids = [req.can_id for _s, req in hub.sent]
        first, last = dt._id(low, "") | CAN_EFF_FLAG, dt._id(high, "")
        assert len(ids) == 8 and all(first <= i <= last for i in ids), [hex(i) for i in ids]
        assert asked[-1] == first, hex(asked[-1])
        if mode == "increment":
            assert ids == [first + i % 4 for i in range(8)], [hex(i) for i in ids]
    hub = FakeHub(dut=_confirming())
    _run(hub, "generator", {"count": 8, "gap_ms": 0, "burst": 8, "seed": 5})
    assert all(req.can_id <= 0x7FF for _s, req in hub.sent), "11 bit without an x"
    print("generator: a range with an x sends 29-bit identifiers in it  OK")


def test_generator_without_a_gap():
    """gap_ms 0: with its frames all queued the job waits for a result; it doesn't loop."""
    hub = FakeHub()                                  # (nothing is ever confirmed)
    looks = []
    hub.load_percent = lambda: looks.append(1) or 0.0
    job = _start(hub, "generator", {"duration_s": 1, "gap_ms": 0, "max_outstanding": 64})
    assert _wait(lambda: len(hub.sent) == 64)
    before = len(looks)
    time.sleep(0.5)
    passes = len(looks) - before
    job.cancel()
    assert job.wait(WAIT)
    assert passes < 200, f"{passes} looks at the bus load in 0.5 s"
    # confirmed at once: as many as a full bus carries, not as many as the computer can
    hub = FakeHub(dut=_confirming())
    _job, st = _run(hub, "generator", {"duration_s": 0.5, "gap_ms": 0})
    r = st["result"]
    assert 500 < r["sent"] <= 40_000 * r["elapsed_s"], (r["sent"], r["elapsed_s"])
    print("generator without a gap: waits while its frames are queued, a full bus's rate  OK")


def test_generator_after_a_hold():
    """What a target load could not send while the load ceiling held it is not made up for."""
    hub = FakeHub(dut=_confirming(), tx={"max_load_percent": 50.0}, load=80.0)
    batches = []
    submit = hub.submit
    hub.submit = lambda s, reqs: (batches.append(len(reqs)), submit(s, reqs))[1]
    job = _start(hub, "generator", {"target_load_percent": 50, "duration_s": 60,
                                    "len_mode": "fixed", "length": 8, "max_outstanding": 5000})
    assert _wait(lambda: job.status()["result"].get("held", 0) >= 20)       # (1 s and more)
    hub.load = 0.0
    assert _wait(lambda: len(batches) >= 5)
    job.cancel()
    assert job.wait(WAIT)
    # (1 s at 50 % is 1850 frames of 135 bits; since the last look 0.05 s: about 95)
    assert max(batches) < 900, batches[:5]
    print("generator: a target load goes on at its pace after the ceiling held it  OK")


def test_generator_never_confirmed():
    hub = FakeHub(tx={"max_age_ms": 100})
    t0 = time.monotonic()
    job = _start(hub, "generator", {"count": 3, "duration_s": 0, "gap_ms": 0})
    assert job.wait(20), "still running without a result for its frames"
    st = job.status()
    assert (st["state"], st["result"]["outstanding"]) == ("done", 3), st
    assert time.monotonic() - t0 >= 3.0, "gave up at once"
    print("generator with a count and no time limit: ends when no result comes any more  OK")


# ---------------------------------------------------------------------------- timing matrix
def _echo_dut(refuse_after=None):
    def dut(hub, s, req):
        if refuse_after is not None and len(hub.sent) > refuse_after:
            return "locked"
        hub.tx(s, req, "sent")
        hub.echo(s, req)
        hub.reply(s, 0x78, _pong(req.data), flags=req.flags)
        return None
    return dut


def test_timing_matrix_paths():
    hub = FakeHub(dut=_echo_dut())
    job, st = _run(hub, "timing-matrix", {"bitrates": [500_000],
                                          "data_bitrates": [1_000_000, 2_000_000],
                                          "data_sample_points": [0.75], "rounds": 2,
                                          "settle_ms": 0})
    r = st["result"]
    assert [(row["step"]["data_bitrate"], row["pass"]) for row in r["steps"]] == [
        (1_000_000, True), (2_000_000, True)], r["steps"]
    assert all(s.fd and s.tdc_mode == "" for s in hub.settings_log[:2]), hub.settings_log
    assert "2 of 2 settings passed" in st["summary"]
    # the adapter did not take a step's settings
    hub = FakeHub(dut=_echo_dut(), settings_result=lambda s: {"ok": s.bitrate != 250_000})
    job, st = _run(hub, "timing-matrix", {"bitrates": [250_000, 500_000], "rounds": 1,
                                          "settle_ms": 0})
    rows = st["result"]["steps"]
    assert [row["result"] for row in rows] == ["not-applied", "pass"], rows
    # a refusal during the echo exchange
    hub = FakeHub(dut=_echo_dut(refuse_after=1))
    job, st = _run(hub, "timing-matrix", {"bitrates": [500_000], "rounds": 5, "settle_ms": 0})
    row = st["result"]["steps"][0]
    assert row["pass"] is False and row["problems"]["counts"] == {"refused": 1}, row
    # listening: frames and error frames apart (own frames are not the DUT's)
    hub = FakeHub()
    stop = threading.Event()

    def feed():
        while not stop.wait(0.005):
            ports = [s for s in hub.sessions if s.sink is not None and s not in hub.closed]
            for s in ports[-1:]:
                hub.reply(s, 0x123, b"\x01")
                _err_frame(hub, s)
                hub.deliver(s, hub.frame(0x124, b"\x02", flags=F_TX))

    t = threading.Thread(target=feed, daemon=True)
    t.start()
    try:
        job, st = _run(hub, "timing-matrix", {"bitrates": [500_000], "exchange": "listen",
                                              "listen_ms": 100, "settle_ms": 0,
                                              "min_frames": 2}, role="admin")
    finally:
        stop.set()
        t.join(5)
    row = st["result"]["steps"][0]
    assert row["pass"] and row["frames"] >= 2 and row["error_frames"] >= 1, row
    # cancelled between steps: the rest is not run
    hub = FakeHub()
    job = _start(hub, "timing-matrix", {"bitrates": [500_000, 250_000, 125_000],
                                        "exchange": "listen", "listen_ms": 5000,
                                        "settle_ms": 0})
    assert _wait(lambda: len(hub.settings_log) >= 1)
    job.cancel()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "cancelled" and len(st["result"]["steps"]) <= 1, st
    assert hub.settings_log[-1] == BusSettings(bitrate=500_000), "the settings put back"
    # steps as a dataclass (no check of their names): one BusSettings has no field for
    params = dt.MatrixParams(steps=[{"warp": 9}], settle_ms=0, exchange="listen")
    job = dt.TimingMatrix(FakeHub(), params, user="tess", role="admin")
    job.start()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "error" and st["error"]["code"] == "bad-request", st
    assert st["error"]["detail"].startswith("steps:"), st["error"]
    print("timing matrix: bit rates x data bit rates, settings not taken, a refusal in the "
          "echo, listening with error frames, cancel between steps, unknown step fields  OK")


# ---------------------------------------------------------------------------- latency
def test_latency_paths():
    n = [0]

    def dut(hub, s, req):
        n[0] += 1
        if n[0] == 1:
            hub.reply(s, 0x7E8, b"\x41")                 # before the echo: early
            hub.echo(s, req)
            _err_frame(hub, s)
            hub.reply(s, 0x7E8, b"\x7F")                 # does not start with 41
            hub.reply(s, 0x7E8, b"\x41\x01")
        elif n[0] == 2:
            hub.tx(s, req, "failed", error="bus-off")
        else:
            hub.echo(s, req, hw=1000)
            hub.reply(s, 0x7E8, b"\x41", hw=251_000)
        return None

    job, st = _run(FakeHub(dut=dut), "latency", {"count": 3, "interval_ms": 0,
                                                 "response_data": "41", "max_us": 1e6})
    r = st["result"]
    assert (r["sent"], r["ok"], r["early"], r["tx_failed"], r["timeouts"]) == (3, 2, 1, 1, 0), r
    assert r["clock"] == {"software": 1, "hardware": 1} and 250.0 in r["samples_us"], r
    assert st["verdict"] == "fail", "a failed request fails the run"
    job, st = _run(FakeHub(dut=lambda h, s, req: "tx-disabled"), "latency", {"count": 2})
    assert st["state"] == "error" and st["error"]["code"] == "tx-disabled", st

    def closes(hub, s, req):
        hub.echo(s, req)
        hub.reply(s, 0x7E8, b"\x00")
        hub.event(s, "closed", {"reason": "away"})

    job, st = _run(FakeHub(dut=closes), "latency", {"count": 5, "interval_ms": 0})
    assert st["state"] == "error" and st["result"]["sent"] == 1, st
    # cancelled while it waits between requests
    def answers(hub, s, req):
        hub.echo(s, req)
        hub.reply(s, 0x7E8, b"\x00")

    hub = FakeHub(dut=answers)
    job = _start(hub, "latency", {"count": 10, "interval_ms": 60_000})
    assert _wait(lambda: job.status()["result"].get("ok") == 1)
    job.cancel()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "cancelled" and st["result"]["sent"] == 1, st
    assert "1 of 1 request answered" in st["summary"], st["summary"]
    print("latency: early and non-matching responses, a failed request, error frames, a "
          "refusal, closed, a cancel during the interval  OK")


def test_latency_without_echoes():
    """An adapter without transmit echoes: a quick device answers before the request shows as
    sent. That answer counts, from the estimated end of the request; the echo that comes
    after it is not the next request's."""
    def quick(hub, s, req):
        time.sleep(0.005)                                 # (its 0.27 ms on the wire and more)
        hub.reply(s, 0x7E8, b"\x41")
        hub.echo(s, req)
        hub.tx(s, req, "sent")

    params = {"count": 5, "interval_ms": 0, "timeout_ms": 100, "max_us": 1e6}
    _job, st = _run(FakeHub(dut=quick, confirms=False), "latency", params)
    r = st["result"]
    assert (r["ok"], r["early"], r["timeouts"], st["verdict"]) == (5, 0, 0, "pass"), r
    assert r["clock"] == {"estimated": 5} and r["latency_us"]["min"] >= 4000, r
    # an answer sooner than the request can be on the wire is no answer to it
    def before(hub, s, req):
        hub.reply(s, 0x7E8, b"\x41")
        time.sleep(0.05)
        hub.echo(s, req)

    params["count"] = 1
    _job, st = _run(FakeHub(dut=before, confirms=False, actual={"bitrate": 100}), "latency",
                    {**params, "timeout_ms": 20})
    assert (st["result"]["early"], st["result"]["timeouts"]) == (1, 1), st["result"]
    # with echoes nothing changed: what comes before the echo is early
    _job, st = _run(FakeHub(dut=quick), "latency", params)
    assert (st["result"]["ok"], st["result"]["early"]) == (0, 1), st["result"]
    print("latency on an adapter without echoes: an answer before the request shows as sent "
          "counts  OK")


# ---------------------------------------------------------------------------- expectation
def test_expectation_is_bounded():
    """A long log file against a busy bus and a silent device: compared in no time, the first
    entries listed and all counted, the job's parameters short."""
    hub = FakeHub()
    frames = [{"id": "200", "data": f"{i:04X}"} for i in range(5000)]
    job = _start(hub, "expect", {"expected": frames, "all_ids": True, "window_ms": 3000})
    for i in range(0, 20_000, 500):
        hub.deliver(hub.sessions[0], *[hub.frame(0x300 + n % 7, b"\x01") for n in range(500)])
    t0 = time.monotonic()
    assert job.wait(60)
    took = time.monotonic() - t0
    st = job.status()
    r = st["result"]
    assert took < 15, f"{took:.1f} s"
    assert (r["missing_count"], r["extra_count"], r["received"]) == (5000, 20_000, 20_000), {
        k: v for k, v in r.items() if not isinstance(v, list)}
    assert (len(r["missing"]), len(r["extra"])) == (dt.EXPECT_KEPT, dt.EXPECT_KEPT)
    assert "0 of 5000 expected frames matched; 5000 missing, 0 different, 20000 extra" in \
        st["summary"], st["summary"]
    assert len(json.dumps(st)) < 150_000, len(json.dumps(st))
    assert st["verdict"] == "fail" and r["expected"] == 5000, r["expected"]
    # the timed frames out of tolerance are listed before the others
    expected = [dt.parse_frame({"id": "100", "data": "01", "t_ms": i}) for i in range(1000)]
    t0_ns = 1_000_000_000
    got = [dt.Frame(i, t0_ns + (i + (50 if i == 900 else 0)) * 1_000_000, 0, 0x100, 0, 1,
                    b"\x01", 0) for i in range(1000)]
    r = dt.compare(expected, got, t0_ns=t0_ns)
    assert (r["matched"], r["timing_count"], r["timing_failures"]) == (1000, 1000, 1), r["matched"]
    assert [t["index"] for t in r["timing"] if not t["ok"]] == [900], len(r["timing"])
    print("expectation: 5000 frames against 20000 others, the first entries listed and all "
          "counted  OK")


def test_expectation_paths():
    job, st = _run(FakeHub(dut=lambda h, s, req: "tx-disabled"), "expect",
                   {"expected": ["200#01"], "stimulus": ["100#01"], "window_ms": 50})
    assert st["state"] == "error" and st["error"]["code"] == "tx-disabled", st
    job, st = _run(FakeHub(dut=lambda h, s, req: h.tx(s, req, "expired")), "expect",
                   {"expected": ["200#01"], "stimulus": ["100#01"], "window_ms": 50})
    assert st["state"] == "error" and st["error"]["code"] == "tx-failed", st
    assert "expired" in st["error"]["detail"], st["error"]
    t0 = time.monotonic()
    job, st = _run(FakeHub(), "expect", {"expected": ["200#01"], "stimulus": ["100#01"],
                                         "window_ms": 20})
    assert st["state"] == "error" and "not sent within its time" in st["error"]["detail"], st
    assert time.monotonic() - t0 >= 2.0

    def answers(hub, s, req):
        hub.tx(s, req, "sent")
        hub.event(s, "state", {"state": "error-active"})
        hub.echo(s, req)
        _err_frame(hub, s)
        hub.reply(s, 0x200, b"\x01")
        return None

    job, st = _run(FakeHub(dut=answers), "expect", {"expected": ["200#01"],
                                                    "stimulus": ["100#01"], "window_ms": 50})
    assert st["verdict"] == "pass" and st["result"]["matched"] == 1, st
    assert "1 of 1 expected frame matched" in st["summary"], st["summary"]

    def closes(hub, s, req):
        hub.tx(s, req, "sent")
        hub.event(s, "closed", {"reason": "bus stopped"})

    job, st = _run(FakeHub(dut=closes), "expect", {"expected": ["200#01"],
                                                   "stimulus": ["100#01"],
                                                   "window_ms": 10_000})
    assert st["state"] == "error" and st["error"]["code"] == "closed", st
    # without a stimulus the times count from the first frame that matches, not from the start
    hub = FakeHub()
    timed = [{"id": "200", "data": f"{i:02X}", "t_ms": 20 * i} for i in range(4)]
    job = _start(hub, "expect", {"expected": timed, "tolerance_ms": 5})
    time.sleep(0.15)
    t0 = time.time_ns()
    hub.deliver(hub.sessions[0], *[dt.Frame(i + 1, t0 + (20 * i + (9 if i == 3 else 0)) * 10**6,
                                            0, 0x200, 0, 1, bytes([i]), 0) for i in range(4)])
    assert job.wait(WAIT)
    st = job.status()
    assert [t["ok"] for t in st["result"]["timing"]] == [True] * 3 + [False], st["result"]
    assert st["verdict"] == "fail" and "1 came outside its time tolerance" in st["summary"], st
    for bad in (float("nan"), float("inf"), 10**400):
        try:
            _start(FakeHub(), "expect", {"expected": [{"id": "1", "t_ms": bad}]})
            raise AssertionError(f"{bad} was taken")
        except jobs.JobError as e:
            assert e.code == "bad-request", e
    try:
        jobs.read_params(dt.SequenceParams, {"duration_s": 10**400})
        raise AssertionError("taken")
    except jobs.JobError as e:
        assert e.code == "bad-request", e
    hub = FakeHub()
    job = _start(hub, "expect", {"expected": ["200#01"], "window_ms": 60_000})
    assert job.summary() == ""
    job.cancel()
    assert job.wait(WAIT)
    st = job.status()
    assert st["state"] == "cancelled" and st["verdict"] is None, st
    assert st["result"]["missing"][0]["id"] == "200", st["result"]
    print("expectation: stimulus refused, failed, never confirmed; events; closed; "
          "cancelled without a verdict  OK")


# ---------------------------------------------------------------------------- responder
def test_responder_paths():
    replies = []

    def dut(hub, s, req):
        replies.append(req)
        n = len(replies)
        if n == 1:
            return "rate-limit"
        if n == 2:
            hub.tx(s, req, "failed", error="no-ack")
            hub.event(s, "tx", {"ref": 999, "result": "sent"})     # nobody's
        else:
            hub.tx(s, req, "sent")
        return None

    hub = FakeHub(dut=dut)
    job = _start(hub, "responder", {"rules": [
        {"id": "100", "rtr": False, "data": "0102", "reply_id": "180", "max_count": 3}]})
    s = hub.sessions[0]
    hub.event(s, "state", {"state": "error-active"})
    hub.reply(s, 0x100 | CAN_RTR_FLAG)                # remote: not this rule's
    hub.reply(s, 0x100, b"\x01")                      # too short for its data
    for _i in range(3):
        hub.reply(s, 0x100, b"\x01\x02\x03")
    assert job.wait(WAIT)
    st = job.status()
    rule = st["result"]["rules"][0]
    assert (rule["triggers"], rule["refused"], rule["failed"], rule["sent"]) == (3, 1, 1, 1), st
    assert st["result"]["replies"] == 2 and st["state"] == "done", st
    assert "2 replies sent" in st["summary"]
    # duration_s; the bus closing the session
    job, st = _run(FakeHub(), "responder", {"rules": [{"id": "100"}], "duration_s": 0.1})
    assert st["state"] == "done" and st["result"]["replies"] == 0, st
    hub = FakeHub()
    job = _start(hub, "responder", {"rules": [{"id": "100"}]})
    hub.event(hub.sessions[0], "closed", {"reason": "bus stopped"})
    assert job.wait(WAIT) and job.status()["error"]["code"] == "closed"
    print("responder: replies refused and failed, unknown results, events, remote and "
          "short frames, every rule spent, duration_s, closed  OK")


def test_responder_offset_is_checked():
    """A rule that answers with an identifier offset is checked for the identifier it sends."""
    def start(allowed, rule):
        hub = FakeHub()
        hub.tx_refusal = lambda s, can_id, flags, raw: None if can_id == allowed \
            else "id-not-allowed"
        try:
            job = _start(hub, "responder", {"rules": [rule]})
        except jobs.JobError as e:
            return e.code
        job.cancel()
        assert job.wait(WAIT)
        return ""

    assert start(0x7E8, {"id": "7E0", "reply_offset": 8}) == ""
    assert start(0x7E0, {"id": "7E0", "reply_offset": 8}) == "id-not-allowed"
    assert start(0x18DA0002 | CAN_EFF_FLAG, {"id": "18DA0001x", "reply_offset": 1}) == ""
    # (a wider mask: the reply's identifier varies; the hub refuses each one)
    assert start(0x7E9, {"id": "7E0", "mask": "7F0", "reply_offset": 8}) == ""
    assert start(0x7E8, {"id": "7E0", "reply_id": "7E9"}) == "id-not-allowed"
    print("responder: checked for the identifier its first rule answers with  OK")


def main():
    logging.basicConfig(level=logging.CRITICAL)
    for test in (test_canfdtest_faults, test_canfdtest_out_of_order_and_no_echo,
                 test_canfdtest_refused_and_closed, test_sequence_paths, test_id_sweep_paths,
                 test_id_sweep_cut, test_id_sweep_refused_identifiers,
                 test_id_sweep_fixed_answer_without_echoes,
                 test_generator_results_and_fd, test_generator_held_behind_and_closed,
                 test_generator_range_format, test_generator_without_a_gap,
                 test_generator_after_a_hold, test_generator_never_confirmed,
                 test_timing_matrix_paths, test_latency_paths, test_latency_without_echoes,
                 test_expectation_is_bounded, test_expectation_paths, test_responder_paths,
                 test_responder_offset_is_checked):
        t0 = time.monotonic()
        test()
        print(f"  ({test.__name__}: {time.monotonic() - t0:.1f} s)")
    print("\nPASS: CAN driver test tools against scripted DUTs")


if __name__ == "__main__":
    main()
