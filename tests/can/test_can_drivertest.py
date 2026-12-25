"""The driver test tools (ser2netweb/can/drivertest.py, jobs.py) against scripted DUTs on
the simulated bus, each with a planted fault the tool must find:

  * canfdtest host: a DUT that answers per canfdtest's rules passes (order, content, the
    adapter's own time stamps for the latency, CAN FD with BRS); one that drops every 50th
    frame is reported lost exactly there; one that corrupts byte 7 is reported corrupt
    at byte 7; a node that never answers: everything lost;
  * sequence: counters with every 50th one skipped give exactly those gaps; a clean run
    passes with its wrap counted;
  * id sweep: a DUT whose filter ignores one mask bit is caught by the one-bit-off
    neighbour (and the ranges show it); a correct filter passes; an IDE-blind filter is
    caught with both_formats; remote probes; the same by a fixed answer identifier;
  * generator: counts, bursts, raw DLC 9..15 frames as sent (on a bus in cc-len8-dlc mode;
    refused with the reason without it), a target bus load; and as a load source for a DUT
    that loses every 50th frame, found by the sequence check;
  * timing matrix: the DUT's bit rate passes, another fails (bus-off seen), the settings
    and the settings lock are put back; refused without the right or with the lock held;
    a CAN FD step leaves TDC to the driver (not the bus's tdco, made for its data rate);
  * latency: a DUT that ignores every 5th request (timeouts, verdict), hardware clock;
  * expectation: a stimulus, a byte that differs (byte 7), a missing frame; compare()
    unordered with timing; expected frames from a candump log, reading no more of it
    than the frames taken need (error frames count too), the reason of a file with none;
  * responder: canfdtest's DUT played by a responder on a second hub; remote-request
    auto-reply with the requested length; max_count;
  * jobs: refusals (listen-only, transmission off, viewer, bad parameters), the
    registry's limits, cancel, a hub stop ends the job, status() is JSON.

Pure Python on the simulated bus (no sockets). Run: python3 tests/can/test_can_drivertest.py
"""
import dataclasses
import io
import json
import logging
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import i18n
from ser2netweb.can import drivertest, jobs
from ser2netweb.can.backend import AdapterMissing, BusSettings, TxQueueFull
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, Frame, raw_dlc)
from ser2netweb.can.hub import CanHub
from ser2netweb.can.sim import SimBus, SimNode

RATE = 125000
LOG = logging.getLogger("test_can_drivertest")
WAIT = 60.0


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


def _hub(name, *, bus=None, tx=None, rate=RATE, start=True):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": rate, "listen_only": False, "berr_reporting": False, **(bus or {})},
         "tx": {"enabled": True, **(tx or {})}}
    hub = CanHub(CanBusConfig.from_dict(d), log=LOG)
    hub.reopen_s = 0.1
    if start:
        hub.start()
        assert _wait(lambda: hub.state == "running", 5), hub.snapshot()
    return hub


def _run(hub, kind, params, user="alice", role="operator"):
    job = jobs.make_job(kind, hub, params, user=user, role=role)
    job.start()
    assert job.wait(WAIT), job.status()
    st = job.status()
    json.dumps(st)   # JSON-ready
    return job, st


def _done(name, *things):
    for t in things:
        if isinstance(t, CanHub):
            t.stop()
        else:
            t.close()
    SimBus.discard(name)


def canfdtest_dut(bus, *, drop_every=0, corrupt_every=0, rate=RATE, fd=False, name="dut"):
    """A DUT running canfdtest without -g: 0x77 -> 0x78 with every byte + 1; drops every
    drop_every-th frame, flips bit 0 of byte 7 of every corrupt_every-th."""
    seen = [0]

    def on_frame(node, raw):
        if raw.can_id != 0x77:
            return
        seen[0] += 1
        if drop_every and seen[0] % drop_every == 0:
            return
        data = bytearray((b + 1) & 0xFF for b in raw.data)
        if corrupt_every and seen[0] % corrupt_every == 0:
            data[7] ^= 0x01
        node.send(0x78, bytes(data), flags=raw.flags & (F_FD | F_BRS))

    return SimNode(bus, name, rate, fd=fd, data_bitrate=1_000_000, on_frame=on_frame)


def filter_dut(bus, accepts):
    """A DUT that answers an accepted frame with its identifier + 1 (same format)."""
    def on_frame(node, raw):
        if raw.can_id & CAN_RTR_FLAG and not accepts(raw.can_id):
            return
        if accepts(raw.can_id):
            ext = raw.can_id & CAN_EFF_FLAG
            ident = raw.can_id & (0x1FFFFFFF if ext else 0x7FF)
            node.send(ext | ((ident + 1) & (0x1FFFFFFF if ext else 0x7FF)), b"\x01")

    return SimNode(bus, "dut", RATE, on_frame=on_frame)


def send_all(node, frames):
    """Sends (can_id, data) pairs through a SimNode, waiting when its queue is full."""
    for can_id, data in frames:
        while True:
            try:
                node.send(can_id, data)
                break
            except TxQueueFull:
                time.sleep(0.002)
            except AdapterMissing:
                return


# ---------------------------------------------------------------------------- canfdtest
def test_canfdtest_good_and_fd():
    name = "dt-cfd-good"
    hub = _hub(name)
    dut = canfdtest_dut(name)
    job, st = _run(hub, "canfdtest", {"count": 200, "in_flight": 20})
    r = st["result"]
    assert st["state"] == "done" and st["verdict"] == "pass", st
    assert r["ok"] == 200 and r["completed"] == 200 and not r["problems"]["counts"], r
    assert r["clock"] == {"hardware": 200}, r["clock"]   # the sim stamps like an adapter
    assert r["latency_us"]["count"] == 200 and 0 < r["latency_us"]["min"] < 1e6
    assert st["progress"]["percent"] == 100.0 and st["user"] == "alice"
    assert "200" in st["summary"]
    _done(name, hub, dut)
    # CAN FD with the bit rate switch, 64 bytes, and a varying length
    name = "dt-cfd-fd"
    hub = _hub(name, bus={"fd": True, "data_bitrate": 1_000_000})
    dut = canfdtest_dut(name, fd=True)
    _job, st = _run(hub, "canfdtest", {"count": 40, "fd": True, "brs": True, "in_flight": 4})
    assert st["verdict"] == "pass" and st["result"]["ok"] == 40, st
    _job, st = _run(hub, "canfdtest", {"count": 30, "fd": True, "vary_length": True})
    assert st["verdict"] == "pass" and st["result"]["ok"] == 30, st
    _done(name, hub, dut)
    print("canfdtest: a DUT that answers by the rules passes (classic, CAN FD + BRS, every "
          "length), latency on the adapter's clock  OK")


def test_canfdtest_finds_drops_and_corruption():
    name = "dt-cfd-drop"
    hub = _hub(name)
    dut = canfdtest_dut(name, drop_every=50)
    _job, st = _run(hub, "canfdtest", {"count": 200, "in_flight": 20, "reply_timeout_ms": 300})
    r = st["result"]
    assert st["verdict"] == "fail" and r["lost"] == 4 and r["ok"] == 196, r
    assert [p["n"] for p in r["problems"]["items"] if p["code"] == "lost"] == [50, 100, 150, 200]
    assert r["corrupt"] == r["out_of_order"] == r["tx_failed"] == 0, r
    _done(name, hub, dut)

    name = "dt-cfd-corrupt"
    hub = _hub(name)
    dut = canfdtest_dut(name, corrupt_every=25)
    _job, st = _run(hub, "canfdtest", {"count": 200, "in_flight": 20})
    r = st["result"]
    assert st["verdict"] == "fail" and r["corrupt"] == 8 and r["ok"] == 192 and r["lost"] == 0, r
    bad = [p for p in r["problems"]["items"] if p["code"] == "corrupt"]
    assert [p["n"] for p in bad] == [25, 50, 75, 100, 125, 150, 175, 200], bad
    assert all(p["bytes"] == [7] for p in bad), bad
    _done(name, hub, dut)

    name = "dt-cfd-silent"
    hub = _hub(name)
    peer = SimNode(name, "peer", RATE)      # acknowledges, never answers
    _job, st = _run(hub, "canfdtest", {"count": 5, "in_flight": 5, "reply_timeout_ms": 100})
    assert st["verdict"] == "fail" and st["result"]["lost"] == 5, st["result"]
    _done(name, hub, peer)
    print("canfdtest: every 50th frame dropped -> lost #50/100/150/200; byte 7 corrupted -> "
          "corrupt at byte 7; a silent DUT -> all lost  OK")


# ---------------------------------------------------------------------------- sequence
def test_sequence_check():
    name = "dt-seq"
    hub = _hub(name)
    node = SimNode(name, "dut", RATE)
    job = jobs.make_job("sequence", hub, {"id": "2", "count": 300, "duration_s": 30},
                        user="v", role="viewer")
    job.start()
    frames = []
    counter = 0
    for i in range(1, 307):
        if i % 50 == 0:             # the DUT loses this one
            counter = (counter + 1) & 0xFF
            continue
        frames.append((2, bytes([counter])))
        counter = (counter + 1) & 0xFF
    threading.Thread(target=send_all, args=(node, frames), daemon=True).start()
    assert job.wait(WAIT)
    st = job.status()
    r = st["result"]
    assert st["verdict"] == "fail" and r["received"] == 300, r
    assert r["gaps"] == 6 and r["missing"] == 6 and r["repeated"] == r["backwards"] == 0, r
    assert r["host_lost"] == 0 and r["ids"]["002"]["wraps"] == 1, r
    assert r["problems"]["items"][0]["expected"] == 49 and r["problems"]["items"][0]["got"] == 50
    assert r["interval_ms"]["count"] == 299
    # a clean run with a 16-bit big-endian counter at offset 1, ended by idling
    job = jobs.make_job("sequence", hub, {"id": "3", "offset": 1, "width": 2, "byteorder": "big",
                                          "duration_s": 30, "idle_timeout_s": 1.0},
                        user="v", role="viewer")
    job.start()
    send_all(node, [(3, b"\xaa" + n.to_bytes(2, "big")) for n in range(65530, 65536)]
             + [(3, b"\xaa" + n.to_bytes(2, "big")) for n in range(0, 20)])
    assert job.wait(WAIT)
    st = job.status()
    assert st["verdict"] == "pass" and st["result"]["received"] == 26, st["result"]
    assert st["result"]["idle"] and st["result"]["ids"]["003"]["wraps"] == 1, st["result"]
    _done(name, hub, node)
    print("sequence: every 50th counter missing -> 6 gaps at the right values; a clean "
          "16-bit counter passes across its wrap  OK")


def test_result_made_only_when_published():
    """A running job's result is made only when it is published, and less often the more
    it costs: on the Windows bench a counter check made the statistics of 100 000 intervals
    after every batch of frames and kept the transmit thread from running."""
    name = "dt-cost"
    hub = _hub(name)
    node = SimNode(name, "dut", RATE)
    made = []
    real = drivertest.summarise

    def costly(values):
        made.append(len(values))
        time.sleep(0.02)                     # (a big list: 20 ms to sort)
        return real(values)

    drivertest.summarise = costly
    try:
        job = jobs.make_job("sequence", hub, {"id": "4", "count": 400, "duration_s": 30},
                            user="v", role="viewer")
        job.start()
        t0 = time.monotonic()
        for n in range(400):
            node.send(4, bytes([n & 0xFF]))
            time.sleep(0.004)
        assert job.wait(WAIT)
        took = time.monotonic() - t0
    finally:
        drivertest.summarise = real
    r = job.status()["result"]
    assert r["received"] == 400 and r["gaps"] == 0, r
    # ~1.6 s of frames in hundreds of batches: made at most every 20 ms / 5 % = 0.4 s
    assert len(made) <= took / 0.4 + 3, (len(made), took)
    _done(name, hub, node)
    print(f"a running job's result: made {len(made)} times over {took:.1f} s of frames (only "
          "when published, paced by its cost)  OK")


# ---------------------------------------------------------------------------- id sweep
def test_id_sweep_finds_a_broken_filter():
    name = "dt-sweep"
    hub = _hub(name)
    params = {"filters": ["120/7F0"], "ids": "118-137", "reply_timeout_ms": 150,
              "in_flight": 8}
    good = filter_dut(name, lambda c: not c & CAN_EFF_FLAG and (c & 0x7F0) == 0x120)
    _job, st = _run(hub, "id-sweep", params)
    r = st["result"]
    assert st["verdict"] == "pass", r
    assert r["accepted"] == ["120-12F"] and not r["unexpected_accept"], r
    good.close()
    # the filter bug: mask bit 4 ignored -> 0x130..0x13F get through
    broken = filter_dut(name, lambda c: not c & CAN_EFF_FLAG and (c & 0x7E0) == 0x120)
    _job, st = _run(hub, "id-sweep", params)
    r = st["result"]
    assert st["verdict"] == "fail" and r["unexpected_accept"] == ["130-137"], r
    assert r["unexpected_reject"] == [] and r["accepted"] == ["120-137"], r
    # the one-bit-off neighbours alone find it too
    _job, st = _run(hub, "id-sweep", {"filters": [{"id": "120", "mask": "7F0"}],
                                      "reply_timeout_ms": 150, "in_flight": 8})
    assert st["result"]["unexpected_accept"] == ["130"], st["result"]
    assert st["result"]["probes"] == 12
    broken.close()
    # an IDE-blind filter: the 29-bit frames with the same base identifier pass
    blind = filter_dut(name, lambda c: (c & 0x7F0) == 0x120 or ((c >> 18) & 0x7F0) == 0x120)
    _job, st = _run(hub, "id-sweep", {"filters": ["120/7F0"], "neighbours": False,
                                      "both_formats": True, "rtr": True,
                                      "reply_timeout_ms": 150})
    r = st["result"]
    assert st["verdict"] == "fail", r
    assert "00000120x" in r["unexpected_accept"] and "04800000x" in r["unexpected_accept"], r
    assert any(row["rtr"] for row in r["rows"]) and r["probes"] == 6, r
    _done(name, hub, blind)
    print("id sweep: a filter that ignores one mask bit is caught (ranges and the "
          "one-bit-off neighbour), an IDE-blind one with both formats  OK")


def test_id_sweep_with_a_fixed_answer():
    """The device answers every frame it takes with 7E8 (reply_id), whatever its identifier."""
    name = "dt-sweep-fixed"
    hub = _hub(name)

    def answers(accepts):
        return lambda node, raw: node.send(0x7E8, b"\x01") if accepts(raw.can_id) else None

    params = {"filters": ["120/7F0"], "ids": "11E-131", "neighbours": False, "reply_id": "7E8",
              "reply_timeout_ms": 150}
    dut = SimNode(name, "dut", RATE, on_frame=answers(lambda c: (c & 0x7F0) == 0x120))
    _job, st = _run(hub, "id-sweep", params)
    r = st["result"]
    assert (r["reacted"], r["accepted"]) == (16, ["120-12F"]), (r["reacted"], r["accepted"])
    assert st["verdict"] == "pass" and r["probes"] == 20, st["verdict"]
    dut.on_frame = answers(lambda c: (c & 0x7E0) == 0x120)       # mask bit 4 ignored
    _job, st = _run(hub, "id-sweep", params)
    assert st["result"]["unexpected_accept"] == ["130-131"], st["result"]["unexpected_accept"]
    assert st["verdict"] == "fail", st["verdict"]
    _done(name, hub, dut)
    print("id sweep with a fixed answer identifier: a right filter passes, a broken one is "
          "caught  OK")


# ---------------------------------------------------------------------------- generator
def test_generator():
    # a DLC of 9..15 needs the bus and the DUT in cc-len8-dlc mode; without it the job
    # stops at once with the reason
    name = "dt-gen-nodlc"
    hub = _hub(name)
    _job, st = _run(hub, "generator", {"count": 30, "len_mode": "random", "raw_dlc": True,
                                       "length": 8, "seed": 7})
    assert st["state"] == "error" and st["error"]["code"] == "raw-dlc-off", st
    assert "cc-len8-dlc" in st["error"]["detail"], st
    _done(name, hub)
    name = "dt-gen"
    hub = _hub(name, bus={"cc_len8_dlc": True})
    node = SimNode(name, "dut", RATE, cc_len8_dlc=True)
    _job, st = _run(hub, "generator", {"count": 300, "burst": 30, "gap_ms": 5,
                                       "len_mode": "random", "raw_dlc": True, "seed": 7})
    r = st["result"]
    assert r["requested"] == r["sent"] == 300 and not r["refused"] and not r["failed"], r
    assert node.wait(lambda n: len(n.frames()) == 300, 5)
    dlcs = {raw_dlc(f.flags) for f in node.frames()}
    assert dlcs & set(range(9, 16)) and all(f.length == 8 for f in node.frames()
                                             if raw_dlc(f.flags)), dlcs
    node.received.clear()
    # fixed identifier, increment data, remote frames, a target load
    _job, st = _run(hub, "generator", {"count": 5, "id_mode": "fixed", "id": "18DAF110x",
                                       "rtr": True, "length": 3, "len_mode": "fixed",
                                       "gap_ms": 0})
    assert node.wait(lambda n: len(n.frames()) == 5, 5)
    assert all(f.can_id == 0x18DAF110 | CAN_EFF_FLAG | CAN_RTR_FLAG and f.length == 3
               for f in node.frames())
    _job, st = _run(hub, "generator", {"duration_s": 2.0, "target_load_percent": 30,
                                       "seed": 3})
    load = st["result"]["load_percent"]
    assert 10 <= load <= 40, st["result"]
    _done(name, hub, node)
    # as the load of a DUT that loses every 50th frame: the sequence check finds it
    name = "dt-gen-seq"
    hub = _hub(name)
    seen = [0]

    def echo(node, raw):
        if raw.can_id == 0x200:
            seen[0] += 1
            if seen[0] % 50:
                node.send(0x201, raw.data[:1])

    dut = SimNode(name, "dut", RATE, on_frame=echo)
    seq = jobs.make_job("sequence", hub, {"id": "201", "count": 196, "duration_s": 30},
                        user="v", role="viewer")
    seq.start()
    _job, st = _run(hub, "generator", {"count": 200, "id_mode": "fixed", "id": "200",
                                       "data_mode": "increment", "len_mode": "fixed",
                                       "length": 1, "burst": 10, "gap_ms": 20})
    assert st["result"]["sent"] == 200
    assert seq.wait(WAIT)
    r = seq.status()["result"]
    assert r["gaps"] == 3 and r["missing"] == 3 and r["received"] == 196, r
    _done(name, hub, dut)
    print("generator: random lengths with DLC 9..15 (cc-len8-dlc; without it: raw-dlc-off), "
          "remote frames, a target load; it loads a DUT that loses frames and the sequence "
          "check counts them  OK")


# ---------------------------------------------------------------------------- matrix
def test_timing_matrix():
    name = "dt-matrix"
    hub = _hub(name, tx={"operators_may_configure": False})
    dut = canfdtest_dut(name)
    params = {"bitrates": [RATE, 2 * RATE, RATE], "rounds": 10, "step_timeout_s": 3}
    try:
        jobs.make_job("timing-matrix", hub, params, user="op", role="operator").start()
        raise AssertionError("an operator may not change the settings here")
    except jobs.JobError as e:
        assert e.code == "not-allowed", e.code
    hub.lock_take("bob", ("config",), 60, role="operator")
    try:
        jobs.make_job("timing-matrix", hub, params, user="adm", role="admin").start()
        raise AssertionError("bob holds the settings lock")
    except jobs.JobError as e:
        assert e.code == "locked", e.code
    hub.lock_release("bob", ("config",))
    job, st = _run(hub, "timing-matrix", params, user="adm", role="admin")
    r = st["result"]
    assert st["state"] == "done" and r["passed"] == 2 and r["failed"] == 1, r
    ok, bad, again = r["steps"]
    assert ok["pass"] and ok["ok"] == 10 and again["pass"], ok
    assert not bad["pass"] and bad["ok"] == 0 and bad["error_frames"] > 0, bad
    assert bad["step"]["bitrate"] == 2 * RATE
    assert hub.snapshot()["settings"]["wanted"]["bitrate"] == RATE
    assert hub.link().settings.bitrate == RATE and not hub.locks()
    _done(name, hub, dut)
    print("timing matrix: the DUT's bit rate passes, twice it fails with error frames; "
          "settings and the settings lock put back; operator and a held lock refused  OK")


def test_matrix_steps_leave_tdc_to_the_driver():
    """A step's settings: the bus's, with the step's timing; TDC of a CAN FD step left to
    the driver (the bus's tdco is for its own data bit rate), whatever the bus has."""
    class Job:
        transmits = True

    base = BusSettings(bitrate=RATE, fd=True, data_bitrate=2_000_000, tdc_mode="auto",
                       tdco=30, tdcf=40, cc_len8_dlc=True)
    for rate in (2_000_000, 5_000_000, 8_000_000):
        s = drivertest.TimingMatrix._settings(Job(), base, {"bitrate": RATE, "fd": True,
                                                            "data_bitrate": rate})
        assert (s.tdc_mode, s.tdcv, s.tdco, s.tdcf) == ("", 0, 0, 0), (rate, s)
        assert s.fd and s.data_bitrate == rate and s.cc_len8_dlc and not s.listen_only, s
    manual = dataclasses.replace(base, tdc_mode="manual", tdcv=8, tdco=30, tdcf=0)
    s = drivertest.TimingMatrix._settings(Job(), manual, {"data_tq": 25, "data_prop_seg": 7,
                                                          "data_phase_seg1": 7,
                                                          "data_phase_seg2": 5})
    assert s.fd and (s.tdc_mode, s.tdcv, s.tdco) == ("", 0, 0), s
    s = drivertest.TimingMatrix._settings(Job(), base, {"bitrate": 250000})
    assert not s.fd and (s.tdc_mode, s.tdco) == ("", 0), s
    print("timing matrix: each CAN FD step leaves TDC to the driver, not the bus's tdco  OK")


# ---------------------------------------------------------------------------- latency
def test_latency():
    name = "dt-lat"
    hub = _hub(name)
    seen = [0]

    def on_frame(node, raw):
        if raw.can_id == 0x7E0:
            seen[0] += 1
            if seen[0] % 5:
                node.send(0x7E8, b"\x06\x41\x00\xbe\x3f\xa8\x13\x00")

    dut = SimNode(name, "dut", RATE, on_frame=on_frame)
    _job, st = _run(hub, "latency", {"count": 20, "interval_ms": 2, "timeout_ms": 150,
                                     "response_data": "0641", "max_us": 500_000})
    r = st["result"]
    assert r["sent"] == 20 and r["ok"] == 16 and r["timeouts"] == 4, r
    assert st["verdict"] == "fail" and r["clock"] == {"hardware": 16}, st
    lat = r["latency_us"]
    assert 500 < lat["median"] < 100_000 and lat["count"] == 16, lat
    assert sum(b["count"] for b in r["histogram_us"]) == 16
    dut.on_frame = lambda node, raw: raw.can_id == 0x7E0 and node.send(0x7E8, b"\x06\x41")
    _job, st = _run(hub, "latency", {"count": 10, "interval_ms": 0, "response_data": "0641",
                                     "max_us": 500_000, "clock": "software"})
    assert st["verdict"] == "pass" and st["result"]["clock"] == {"software": 10}, st
    _done(name, hub, dut)
    print("latency: answered / timed out counted, statistics and histogram on the adapter's "
          "clock (or the kernel's), verdict against max_us  OK")


# ---------------------------------------------------------------------------- expectation
def test_expectation():
    name = "dt-expect"
    hub = _hub(name)

    def on_frame(node, raw):
        if raw.can_id == 0x7E0:
            node.send(0x7E8, bytes([0x10, 0x14, 0x62, 0xF1, 0x90, 0x57, 0x30, 0x4C]))
            node.send(0x7E8, bytes([0x21, 1, 2, 3, 4, 5, 6, 8]))    # byte 7 differs
            # the third frame is never sent

    dut = SimNode(name, "dut", RATE, on_frame=on_frame)
    expected = ["7E8#101462F19057304C", "7E8#2101020304050607", "7E8#2208090A0B0C0D0E"]
    _job, st = _run(hub, "expect", {"stimulus": ["7E0#0322F190"], "expected": expected,
                                    "window_ms": 300})
    r = st["result"]
    assert st["verdict"] == "fail" and r["matched"] == 1, r
    assert [d["index"] for d in r["different"]] == [1], r
    assert r["different"][0]["bytes"] == [{"i": 7, "expected": "07", "got": "08"}], r
    assert [m["index"] for m in r["missing"]] == [2] and r["extra"] == [], r
    dut.on_frame = None
    good = SimNode(name, "dut2", RATE, on_frame=lambda node, raw: raw.can_id == 0x7E0 and (
        node.send(0x7E8, bytes.fromhex("101462F19057304C")), node.send(0x7E8, bytes(range(8)))))
    _job, st = _run(hub, "expect", {"stimulus": ["7E0#0322F190"], "window_ms": 300,
                                    "expected": [{"id": "7E8", "data": "101462F19057304C",
                                                  "t_ms": 1}, "7E8#0001020304050607"],
                                    "tolerance_ms": 500})
    assert st["verdict"] == "pass", st["result"]
    assert st["result"]["timing"][0]["ok"], st["result"]["timing"]
    _done(name, hub, dut, good)
    # the pure comparison: unordered, timing, extra frames
    e = [drivertest.parse_frame("123#01", "e"), drivertest.parse_frame(
        {"id": "124", "data": "02", "t_ms": 10.0}, "e"), drivertest.parse_frame("125#R2", "e")]
    t0 = 1_000_000_000
    rx = [Frame(1, t0 + 30_000_000, 0, 0x124, 0, 1, b"\x02", 0),
          Frame(2, t0 + 31_000_000, 0, 0x123, 0, 1, b"\x01", 0),
          Frame(3, t0 + 32_000_000, 0, 0x199, 0, 1, b"\x09", 0)]
    res = drivertest.compare(e, rx, t0_ns=t0, ordered=False, tolerance_ms=5)
    assert res["matched"] == 2 and [m["index"] for m in res["missing"]] == [2], res
    assert res["timing_failures"] == 1 and res["timing"][0]["deviation_ms"] == 20.0, res
    assert [x["id"] for x in res["extra"]] == ["199"], res
    ordered = drivertest.compare(e[:2], rx[:2], ordered=True)
    # (out of order: the later one is missing where it was expected, and extra where it came)
    assert ordered["matched"] == 1 and [m["index"] for m in ordered["missing"]] == [1], ordered
    assert [x["id"] for x in ordered["extra"]] == ["124"], ordered
    # expected frames from a log file
    from ser2netweb.can.formats import open_writer
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "expected.log")
        with open_writer("candump", path) as w:
            w.write([Frame(1, t0, 0, 0x7E8, 0, 2, b"\x01\x02", 0),
                     Frame(2, t0 + 5_000_000, 0, 0x7E9, 0, 1, b"\x03", 0)], "can0")
        items = drivertest.expected_from_file(path)
    assert [(i["id"], i["data"], i["t_ms"]) for i in items] == [
        ("7E8", "0102", 0.0), ("7E9", "03", 5.0)], items
    print("expectation: a byte that differs (byte 7), a missing frame, timing; compare() "
          "ordered and unordered; expected frames from a candump log  OK")


def test_expected_from_a_long_log():
    from ser2netweb.can.formats import FormatError
    # 50000 frames: the first 10 are taken, and the file is read no further than them
    text = b"".join(b"(1700000000.%06d) can0 123#%02X\n" % (i, i % 256) for i in range(50_000))
    f = io.BytesIO(text)
    items = drivertest.expected_from_file(f, limit=10)
    assert [i["data"] for i in items] == [f"{n:02x}" for n in range(10)], items
    assert f.tell() < len(text) // 100, f"read {f.tell()} of {len(text)} bytes for 10 frames"
    f = io.BytesIO(text)
    items, truncated = drivertest.read_expected(f, limit=10, timing=False)
    assert len(items) == 10 and truncated and items[0]["t_ms"] is None, items[0]
    items, truncated = drivertest.read_expected(io.BytesIO(text[:200]), fmt="candump")
    assert 0 < len(items) < 10 and not truncated, items
    # error frames are left out, and count: a log of them only is read SCAN_FACTOR x limit far
    errs = b"".join(b"(1700000000.%06d) can0 20000080#0000000000000000\n" % i
                    for i in range(50_000))
    f = io.BytesIO(errs)
    items, truncated = drivertest.read_expected(f, limit=10, fmt="candump")
    assert items == [] and truncated and f.tell() < len(errs) // 10, f.tell()
    # a file it got no frame from, for a reason: that reason
    try:
        drivertest.read_expected(io.BytesIO(b"(1.0) can0 1234567890#00\n"), fmt="candump")
    except FormatError as e:
        assert str(e).startswith("no CAN frame in it (line 1: "), e
    else:
        raise AssertionError("a file of unreadable lines gives no expected frames")
    print("expected frames from a long log: only as much of the file read as the frames "
          "taken need (error frames count too); a file with none says why  OK")


# ---------------------------------------------------------------------------- responder
def test_responder():
    name = "dt-resp"
    host_hub = _hub(name)
    dut_hub = _hub(name)       # a second adapter on the same bus plays the DUT
    resp = jobs.make_job("responder", dut_hub, {"rules": [
        {"id": "77", "reply_offset": 1, "reply_mode": "increment"},
        {"id": "400", "rtr": True, "reply_data": "11223344556677"},
        {"id": "300", "data": "AA", "reply_id": "301", "reply_data": "BB", "delay_ms": 5,
         "max_count": 3}]}, user="bob", role="operator")
    resp.start()
    _job, st = _run(host_hub, "canfdtest", {"count": 100, "in_flight": 8})
    assert st["verdict"] == "pass" and st["result"]["ok"] == 100, st["result"]
    tester = SimNode(name, "tester", RATE)
    tester.send(0x400 | CAN_RTR_FLAG, b"", length=4)
    assert tester.wait(lambda n: any(f.can_id == 0x400 for f in n.frames()), 3)
    reply = next(f for f in tester.frames() if f.can_id == 0x400)
    assert reply.data == bytes.fromhex("11223344") and reply.length == 4, reply
    for i in range(5):
        tester.send(0x300, b"\xaa" if i != 2 else b"\xab")
        time.sleep(0.03)
    assert tester.wait(lambda n: sum(f.can_id == 0x301 for f in n.frames()) >= 3, 5)
    assert _wait(lambda: resp.status()["result"]["rules"][2]["skipped"] == 1, 5)
    time.sleep(0.2)
    replies = [f for f in tester.frames() if f.can_id == 0x301]
    assert len(replies) == 3 and all(f.data == b"\xbb" for f in replies), replies
    resp.cancel()
    assert resp.wait(5)
    st = resp.status()
    rules = st["result"]["rules"]
    assert st["state"] == "cancelled" and rules[0]["sent"] == 100, rules
    assert rules[1]["sent"] == 1 and rules[2]["sent"] == 3 and rules[2]["skipped"] == 1, rules
    # (the latency is between two frames' time stamps; Windows' wall clock can be coarse,
    # so there only the slowest answer must show the 5 ms delay)
    lat = rules[2]["latency_us"]
    assert lat["max"] >= 5000 and (sys.platform == "win32" or lat["min"] >= 5000), rules[2]
    _done(name, host_hub, dut_hub, tester)
    print("responder: plays canfdtest's DUT for the host on another hub, auto-replies to a "
          "remote request with its length, data match + delay + max_count  OK")


# ---------------------------------------------------------------------------- jobs
def test_refusals_registry_cancel_and_stop():
    name = "dt-jobs"
    hub = _hub(name, bus={"listen_only": True})
    for kind, params, role, code in (
            ("canfdtest", {}, "operator", "listen-only"),
            ("canfdtest", {}, "viewer", "not-allowed"),
            ("canfdtest", {"bogus": 1}, "operator", "bad-request"),
            ("canfdtest", {"count": "ten"}, "operator", "bad-request"),
            ("generator", {"fd": True, "rtr": True}, "operator", "bad-request"),
            ("nonsense", {}, "operator", "bad-request")):
        try:
            jobs.make_job(kind, hub, params, user="a", role=role).start()
            raise AssertionError((kind, params))
        except jobs.JobError as e:
            assert e.code == code, (kind, params, e.code, e.detail)
    hub.stop()
    SimBus.discard(name)
    hub = _hub(name, tx={"enabled": False})
    try:
        jobs.make_job("canfdtest", hub, {}, user="a", role="operator").start()
        raise AssertionError("transmission is off")
    except jobs.JobError as e:
        assert e.code == "tx-disabled", e.code
    # a passive job runs for a viewer; the registry limits a bus; cancel; a stop ends it
    reg = jobs.JobRegistry(per_bus=2)
    a = reg.add(jobs.make_job("sequence", hub, {"duration_s": 30}, user="v", role="viewer"))
    b = reg.add(jobs.make_job("sequence", hub, {"duration_s": 30}, user="w", role="viewer"))
    try:
        reg.add(jobs.make_job("sequence", hub, {"duration_s": 30}, user="v", role="viewer"))
        raise AssertionError("two run on this bus already")
    except jobs.JobError as e:
        assert e.code == "busy", e.code
    try:
        reg.cancel(b.id, "v", "viewer")
        raise AssertionError("not v's job")
    except jobs.JobError as e:
        assert e.code == "not-allowed"
    assert reg.cancel(a.id, "v", "viewer") and a.wait(5) and a.state == "cancelled"
    assert [j["id"] for j in reg.status(hub.bus.id)] == [a.id, b.id]
    hub.stop()
    assert b.wait(5) and b.state == "error" and b.error["code"] == "closed", b.status()
    assert reg.get(a.id) is a and reg.get("t0") is None
    SimBus.discard(name)
    print("jobs: listen-only, transmission off, viewer and bad parameters refused; the "
          "registry's per-bus limit; cancel (own jobs, admin any); a hub stop ends a job  OK")


# ---------------------------------------------------------------------------- more paths
def test_more_paths():
    name = "dt-more"
    hub = _hub(name, tx={"allow_ids": "000-6FF"})
    dut = canfdtest_dut(name)
    other = SimNode(name, "other", RATE)
    # canfdtest without -x ends at the first foreign frame; a run for a time
    job = jobs.make_job("canfdtest", hub, {"count": 0, "duration_s": 10, "ignore_other": False,
                                           "stop_on_error": True, "in_flight": 1},
                        user="a", role="operator")
    job.start()
    time.sleep(0.2)
    other.send(0x555, b"\x01")
    assert job.wait(WAIT)
    st = job.status()
    assert st["verdict"] == "fail" and st["elapsed_s"] < 9, st
    assert st["result"]["problems"]["counts"] == {"unexpected-frame": 1}, st["result"]
    _job, st = _run(hub, "canfdtest", {"count": 0, "duration_s": 0.5, "in_flight": 2})
    assert st["verdict"] == "pass" and st["result"]["ok"] > 10, st["result"]
    assert st["progress"]["percent"] == 100.0
    # sequence: a repeat and a step back
    seq = jobs.make_job("sequence", hub, {"id": "5", "count": 6, "duration_s": 30},
                        user="v", role="viewer")
    seq.start()
    send_all(other, [(5, bytes([n])) for n in (0, 1, 1, 2, 0, 1)])
    assert seq.wait(WAIT)
    r = seq.status()["result"]
    assert (r["repeated"], r["backwards"], r["gaps"]) == (1, 1, 0), r
    # generator: increment across a range (two refused by allow_ids), lengths in turn
    _job, st = _run(hub, "generator", {"count": 6, "id_mode": "increment", "id_min": "6FE",
                                       "id_max": "700", "len_mode": "increment",
                                       "data_mode": "fixed", "data": "A5", "gap_ms": 0,
                                       "burst": 6})
    r = st["result"]
    assert r["refused"] == {"id-not-allowed": 2} and r["sent"] == 4, r
    _job, st = _run(hub, "generator", {"count": 4, "mix_formats": True, "id_max": "7F",
                                       "gap_ms": 1, "seed": 5})
    r = st["result"]      # (29-bit ones are not in allow_ids: refused)
    assert r["sent"] + r["refused"].get("id-not-allowed", 0) == 4, r
    # latency without any answer
    _job, st = _run(hub, "latency", {"request_id": "600", "response_id": "601", "count": 2,
                                     "timeout_ms": 50})
    assert st["result"]["timeouts"] == 2 and "no response" in st["summary"], st
    # an expectation on every identifier: an extra frame fails it
    job = jobs.make_job("expect", hub, {"expected": ["100#01"], "all_ids": True,
                                        "window_ms": 600}, user="v", role="viewer")
    job.start()
    time.sleep(0.1)
    other.send(0x100, b"\x01")
    other.send(0x101, b"\x02")
    assert job.wait(WAIT)
    st = job.status()
    assert st["verdict"] == "fail" and [x["id"] for x in st["result"]["extra"]] == ["101"], st
    job = jobs.make_job("expect", hub, {"expected": ["124#R2"], "window_ms": 400},
                        user="v", role="viewer")
    job.start()
    time.sleep(0.1)
    other.send(0x124, b"\x01\x02")                      # (not the remote frame expected)
    other.send(0x124 | CAN_RTR_FLAG, b"", length=2)
    assert job.wait(WAIT) and job.status()["verdict"] == "pass", job.status()["result"]
    # a responder that copies, ended by max_total
    resp = jobs.make_job("responder", hub, {"rules": [{"id": "310", "reply_offset": 1,
                                                       "reply_mode": "copy"}],
                                            "max_total": 2, "duration_s": 20},
                         user="a", role="operator")
    resp.start()
    for _i in range(3):
        other.send(0x310, b"\x07\x08")
        time.sleep(0.05)
    assert resp.wait(WAIT) and resp.state == "done", resp.status()
    assert [f.data for f in other.frames() if f.can_id == 0x311] == [b"\x07\x08"] * 2
    # the timing matrix listening to a talker, stopping at the first failure
    stop = threading.Event()

    def talk():
        while not stop.is_set():
            try:
                other.send(0x123, b"\x01")
            except Exception:
                pass
            time.sleep(0.02)

    threading.Thread(target=talk, daemon=True).start()
    _job, st = _run(hub, "timing-matrix", {"steps": [{"bitrate": RATE}, {"bitrate": 2 * RATE},
                                                     {"bitrate": RATE}],
                                           "exchange": "listen", "listen_ms": 300,
                                           "settle_ms": 100, "stop_on_fail": True},
                    user="adm", role="admin")
    stop.set()
    steps = st["result"]["steps"]
    assert [s["pass"] for s in steps] == [True, False], steps
    assert steps[0]["frames"] > 3 and "1 of 3" in st["summary"], st["summary"]
    # summaries in the language of the caller
    tok = i18n.set_language("tr")
    try:
        text = _job.status()["summary"]
    finally:
        i18n.reset(tok)
    assert text == "3 ayardan 1 tanesi geçti.", text
    _done(name, hub, dut, other)
    print("more: canfdtest without -x and for a time, a repeat and a step back, refused "
          "identifiers of a generator, no response, an extra frame, a copying responder, "
          "the matrix listening, summaries in Turkish  OK")


def test_parameters_and_helpers():
    pf = drivertest.parse_frame
    fd = pf("123##1AABB")
    assert fd.flags == F_FD | F_BRS and fd.data == b"\xaa\xbb" and fd.length == 2
    rtr = pf("123#R4")
    assert rtr.can_id == 0x123 | CAN_RTR_FLAG and rtr.length == 4 and rtr.data == b""
    ext = pf({"id": "1x", "rtr": True, "len": 2})
    assert ext.can_id == 1 | CAN_EFF_FLAG | CAN_RTR_FLAG and ext.length == 2
    for bad in ("123", "123##", {"id": "zz"}, 5, "123#0102030405060708FF", {"id": "1", "t_ms": "x"}):
        try:
            pf(bad)
            raise AssertionError(bad)
        except jobs.JobError as e:
            assert e.code == "bad-request", bad
    for kind, params in (("canfdtest", {"in_flight": True}), ("canfdtest", {"duration_s": "x"}),
                         ("canfdtest", {"ignore_other": 1}), ("canfdtest", {"ping_id": 5}),
                         ("canfdtest", {"count": 0}), ("canfdtest", {"ping_id": "800"}),
                         ("canfdtest", {"length": 12}), ("id-sweep", {"filters": "120/7F0"}),
                         ("id-sweep", {}), ("timing-matrix", {"steps": [5]}),
                         ("timing-matrix", {"steps": [{"bogus": 1}]}),
                         ("responder", {"rules": []}), ("expect", {"expected": []}),
                         ("latency", {"clock": "sundial"}), ("sequence", {"width": 9}),
                         ("generator", {"id_mode": "zigzag"})):
        hub = type("H", (), {"bus": type("B", (), {"id": "x"})(), "state": "running"})()
        try:
            job = jobs.make_job(kind, hub, params, user="a", role="admin")
            job.prepare() if kind in ("canfdtest",) and "ping_id" in params else None
            raise AssertionError((kind, params))
        except jobs.JobError as e:
            assert e.code == "bad-request", (kind, params, e.code)
    assert jobs.summarise([])["count"] == 0
    s = jobs.summarise([1.0, 2.0, 3.0, 4.0])
    assert (s["min"], s["max"], s["median"], s["p90"]) == (1.0, 4.0, 2.0, 4.0), s
    h = jobs.histogram([1.0, 2.5, 9.9], width=5.0)
    assert [(b["from"], b["count"]) for b in h] == [(0.0, 2), (5.0, 1)], h
    assert jobs.histogram([]) == [] and len(jobs.histogram([3.0, 3.0], 4)) == 4
    problems = jobs.Problems(keep=1)
    problems.add("lost", n=1)
    problems.add("lost", n=2)
    assert problems.describe() == {"counts": {"lost": 2}, "items": [{"code": "lost", "n": 1}],
                                   "more": 1}
    assert drivertest._ranges([0x120, 0x121, 0x122, 0x130, 0x120 | CAN_EFF_FLAG,
                               0x7 | CAN_RTR_FLAG]) == ["120-122", "130", "007 (remote)",
                                                        "00000120x"]
    assert set(jobs.job_kinds()) == {"canfdtest", "sequence", "id-sweep", "generator",
                                     "timing-matrix", "latency", "expect", "responder",
                                     "bitrate-scan"}
    print("parameters: candump and JSON frames, every kind's bad parameters refused; "
          "statistics, histogram, problem lists, identifier ranges, the job kinds  OK")


def main():
    logging.basicConfig(level=logging.ERROR)
    test_canfdtest_good_and_fd()
    test_canfdtest_finds_drops_and_corruption()
    test_sequence_check()
    test_result_made_only_when_published()
    test_id_sweep_finds_a_broken_filter()
    test_id_sweep_with_a_fixed_answer()
    test_generator()
    test_timing_matrix()
    test_matrix_steps_leave_tdc_to_the_driver()
    test_latency()
    test_expectation()
    test_expected_from_a_long_log()
    test_responder()
    test_refusals_registry_cancel_and_stop()
    test_more_paths()
    test_parameters_and_helpers()
    print("\nPASS: CAN driver test tools")


if __name__ == "__main__":
    main()
