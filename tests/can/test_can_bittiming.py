"""The CAN bit-timing calculator and the bit-rate scan (ser2netweb/can/bittiming.py).

  * Linux's can_calc_bittiming (what `ip link set canX type can bitrate B` and can-utils'
    can-calc-bit-timing pick), ported: Kvaser hydra (KCAN and rt tables, 80 MHz) at
    500 kbit/s and 1 Mbit/s, MCP2515 with an 8 MHz crystal at 125 and 500 kbit/s;
  * vendor register sets decoded to their bit rate and sample point: PEAK / SJA1000
    BTR0/BTR1 at 16 MHz (10 k .. 1 M), STM32 bxCAN BTR at 36 MHz, ESP-IDF's TWAI timing
    configs at 80 MHz, the MCP2515 CNF1..3 of the Arduino libraries, FDCAN NBTP/DBTP and
    FlexCAN CTRL1/CBT/FDCBT round trips;
  * the listing: every row exact and in range, the vendor setting among them, the best
    one for a wanted sample point, CAN FD data phase with its TDC offset and, above
    1 Mbit/s, the TDC hint (auto, tdco at the data sample point within the controller's or
    the adapter's tdco limit, brp 1 or 2), a bit rate no setting gives; tq rounded the way
    Linux reads it back;
  * an adapter's own limits (LinkInfo.detail) as a controller;
  * the tq in whole ns that Linux reports for its settings (rounded down) and that the
    calculator gives (rounded up), read back as the same prescaler;
  * the bit-rate scan on the simulated bus: finds the rate the nodes use, in listen-only
    mode, puts the settings and the settings lock back (or keeps the one found), and
    refuses without the right to configure or while somebody else holds the lock; a step
    whose settings the adapter did not take counts nothing (it still runs its old bit
    rate) and is said, and a scan none of whose steps was taken ends with the reason; CAN
    FD without data bit rates scans at the bus's own.

Pure Python. Run: python3 tests/can/test_can_bittiming.py
"""
import json
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import bittiming as bt
from ser2netweb.can import jobs
from ser2netweb.can.backend import BackendError, NotPermitted
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.hub import CanHub
from ser2netweb.can.sim import SimBackend, SimBus, SimNode

LOG = logging.getLogger("test_can_bittiming")


def _segments(t):
    return (t.brp, t.prop_seg, t.phase_seg1, t.tseg2, t.sjw)


def test_linux_calc():
    t = bt.linux_calc(bt.KVASER_KCAN, 80_000_000, 500_000)
    assert _segments(t) == (1, 69, 70, 20, 10) and t.sample_point == 0.875, t
    assert t.settings()["tq"] == 13 and int(80_000_000 * 13 // 1e9) == 1   # Linux reads brp 1
    t = bt.linux_calc(bt.KVASER_KCAN, 80_000_000, 1_000_000)
    assert _segments(t) == (1, 29, 30, 20, 10) and t.sample_point == 0.75, t
    t = bt.linux_calc(bt.KVASER_RT, 80_000_000, 500_000)
    assert _segments(t) == (2, 34, 35, 10, 5) and round(t.tq_ns) == 25, t
    t = bt.linux_calc(bt.KVASER_RT, 80_000_000, 250_000, 0.8)
    assert t.bitrate == 250_000 and t.sample_point == 0.8, t
    mcp = bt.controller("mcp2515")
    t = bt.linux_calc(mcp.nominal, mcp.can_clock(8_000_000), 125_000)
    assert _segments(t) == (2, 6, 7, 2, 1) and t.tq_ns == 500, t
    assert bt.encode(mcp, t) == {"CNF1": "0x01", "CNF2": "0xB5", "CNF3": "0x01"}
    t = bt.linux_calc(mcp.nominal, mcp.can_clock(8_000_000), 500_000)
    assert _segments(t) == (1, 2, 3, 2, 1) and t.sample_point == 0.75, t
    # the 5 % limit: 1 Mbit/s from a 4 MHz CAN clock in 3 quanta is out of range
    assert bt.linux_calc(mcp.nominal, mcp.can_clock(8_000_000), 1_000_000) is None
    print("Linux's calculation: Kvaser KCAN/rt at 80 MHz, MCP2515 at 8 MHz, as "
          "can-calc-bit-timing; tq rounded up so Linux reads brp back  OK")


def test_vendor_registers():
    peak = {0x0014: (1_000_000, 0.75), 0x001C: (500_000, 0.875), 0x011C: (250_000, 0.875),
            0x031C: (125_000, 0.875), 0x432F: (100_000, 0.85), 0x472F: (50_000, 0.85),
            0x532F: (20_000, 0.85), 0x672F: (10_000, 0.85)}
    for value, (rate, sp) in peak.items():
        r = bt.from_registers("sja1000", {"BTR0": value >> 8, "BTR1": value & 0xFF},
                              clock=16_000_000)
        assert (r["bitrate"], r["sample_point"]) == (rate, sp), (hex(value), r)
    r = bt.from_registers("bxcan", {"BTR": "0x001E0003"}, clock=36_000_000)
    assert (r["bitrate"], r["sample_point"], r["brp"]) == (500_000, 0.8889, 4), r
    r = bt.from_registers("bxcan", {"BTR": 0x001E0001}, clock=36_000_000)
    assert r["bitrate"] == 1_000_000, r
    for fields, rate, sp in (({"brp": 8, "tseg_1": 15, "tseg_2": 4, "sjw": 3}, 500_000, 0.8),
                             ({"brp": 4, "tseg_1": 15, "tseg_2": 4, "sjw": 3}, 1_000_000, 0.8),
                             ({"brp": 128, "tseg_1": 16, "tseg_2": 8, "sjw": 3}, 25_000, 0.68)):
        r = bt.from_registers("twai", fields)
        assert (r["bitrate"], r["sample_point"]) == (rate, sp), (fields, r)
    r = bt.from_registers("twai", {"BTR0": 0x83, "BTR1": 0x3E})   # brp 8, sjw 3, 15 + 4
    assert r["bitrate"] == 500_000 and r["sjw"] == 3, r
    for regs, rate in (({"CNF1": 0x00, "CNF2": 0x90, "CNF3": 0x82}, 500_000),
                       ({"CNF1": 0x01, "CNF2": 0xB1, "CNF3": 0x85}, 125_000)):
        r = bt.from_registers("mcp2515", regs, clock=8_000_000)
        assert (r["bitrate"], r["sample_point"]) == (rate, 0.625), (regs, r)
    r = bt.from_registers("mcp2515", {"CNF1": 0x00, "CNF2": 0x90, "CNF3": 0x82},
                          clock=8_000_000)
    assert (r["prop_seg"], r["phase_seg1"], r["tseg2"]) == (1, 3, 3), r   # the registers' split
    r = bt.from_registers("fdcan", {"NBTP": 0x12008A13}, clock=80_000_000)
    assert (r["brp"], r["tseg1"], r["tseg2"], r["sjw"], r["bitrate"]) == (1, 139, 20, 10, 500_000)
    # register round trips
    for name, rate, data in (("fdcan", 500_000, False), ("fdcan", 2_000_000, True),
                             ("flexcan", 500_000, False), ("flexcan-fd", 1_000_000, False),
                             ("flexcan-fd", 4_000_000, True), ("bxcan", 250_000, False),
                             ("mcp2515", 250_000, False), ("sja1000", 125_000, False),
                             ("twai-v2", 50_000, False)):
        t = bt.best(name, rate, data=data)
        assert t is not None and t.error == 0, (name, rate)
        regs = bt.encode(name, t, data)
        back = bt.decode(name, regs, data=data)
        assert (back.brp, back.tseg1, back.tseg2, back.sjw) == (t.brp, t.tseg1, t.tseg2, t.sjw), (
            name, regs, back, t)
        assert back.bitrate == rate
    for bad, controller in (({"BTR": 0x03050003}, "bxcan"), ({"CNF1": 0, "CNF2": 0x80,
                                                              "CNF3": 0}, "mcp2515")):
        try:
            bt.decode(controller, bad, clock=36_000_000)
            raise AssertionError(bad)
        except ValueError as e:
            assert "can't run" in str(e), e
    try:
        bt.controller("no-such")
        raise AssertionError("unknown controller")
    except ValueError:
        pass
    print("registers: PEAK/SJA1000 10k..1M, bxCAN, ESP-IDF TWAI, MCP2515 (Arduino), FDCAN "
          "decoded; every controller's encode/decode round trip  OK")


def test_listing_and_best():
    rows = bt.timings("bxcan", 500_000, clock=36_000_000)
    assert rows and all(r.error == 0 and 0.5 <= r.sample_point <= 0.95 for r in rows)
    regs = [bt.encode("bxcan", r)["BTR"] for r in rows]
    assert "0x001E0003" in regs, regs
    top = bt.best("bxcan", 500_000, 0.889, clock=36_000_000)
    assert bt.encode("bxcan", top)["BTR"] == "0x001E0003", top
    # nearest the wanted sample point first, then the most quanta
    rows = bt.timings("kvaser-kcan", 500_000, sample_point=0.8)
    assert rows[0].sample_point == 0.8 and rows[0].quanta == 160, rows[0]
    assert [r.sample_point for r in rows[:3]] == sorted(
        [r.sample_point for r in rows[:3]], key=lambda sp: abs(sp - 0.8))
    # SJW: a wanted one is honoured when the row allows it
    t = bt.best("fdcan", 500_000, 0.875, sjw=20)
    assert t.sjw == 20 and t.sjw_max >= 20
    # 83.333 kbit/s is not exact from 36 MHz: within 0.5 %, with its error
    t = bt.best("bxcan", 83_333, clock=36_000_000)
    assert t is not None and 0 < t.error < 0.005, t
    assert bt.best("mcp2515", 1_000_000, clock=8_000_000) is None
    r = bt.calculate("fdcan", 500_000, data_bitrate=2_000_000)
    json.dumps(r)
    assert r["best"]["registers"]["NBTP"] == "0x12008A13", r["best"]
    assert r["data"]["best"]["tdco"] == 30 and r["data"]["best"]["sample_point"] == 0.75
    assert r["linux"]["brp"] == 1 and any("TDC" in n for n in r["notes"]), r["notes"]
    # the TDC hint of a data phase above 1 Mbit/s: on (auto), tdco at the data sample point
    # in CAN clock periods, within the controller's tdco limit
    tdc = r["data"]["tdc"]
    assert (tdc["mode"], tdc["tdco"], tdc["tdco_tq"], tdc["possible"]) == ("auto", 30, 30,
                                                                           True), tdc
    assert tdc["settings"] == {"tdc_mode": "auto", "tdco": 30} and tdc["tdco_max"] == 127
    assert any("tdco 30" in n for n in r["notes"]), r["notes"]
    assert "tdc" not in bt.calculate("fdcan", 500_000, data_bitrate=1_000_000)["data"]
    detail = {"bittiming_const": {**bt.KVASER_KCAN.to_dict()},
              "data_bittiming_const": {**bt.KVASER_KCAN.to_dict()},
              "tdc_const": {"tdcv_min": 0, "tdcv_max": 63, "tdco_min": 0, "tdco_max": 20,
                            "tdcf_min": 0, "tdcf_max": 0}}
    adapter = bt.controller_from_link(detail, 80_000_000)
    assert adapter.tdc["tdco_max"] == 20 and adapter.to_dict()["tdc"]["tdco_max"] == 20
    r = bt.calculate(adapter, 500_000, data_bitrate=2_000_000)
    assert r["data"]["tdc"]["tdco"] == 20 < r["data"]["best"]["tdco"], r["data"]["tdc"]
    slow = bt.tdc_hint(bt.controller("fdcan"), bt.from_segments(80e6, 4, 7, 2))
    assert not slow["possible"] and slow["tdco"] == 32, slow
    r = bt.calculate("mcp2515", 1_000_000, clock=8_000_000)
    assert r["best"] is None and r["notes"], r
    r = bt.calculate("bxcan", 500_000, clock=36_000_000, data_bitrate=2_000_000)
    assert any("no CAN FD" in n for n in r["notes"]), r["notes"]
    print("listing: exact rows in range with the vendor setting among them, the best for "
          "a sample point and an SJW, a near rate's error, CAN FD with TDC, JSON  OK")


def test_adapter_limits():
    detail = {"bittiming_const": {"name": "kvaser_usb_rt", "tseg1_min": 2, "tseg1_max": 96,
                                  "tseg2_min": 2, "tseg2_max": 32, "sjw_max": 32,
                                  "brp_min": 1, "brp_max": 1024, "brp_inc": 1},
              "data_bittiming_const": {"name": "kvaser_usb_rt", "tseg1_min": 2,
                                       "tseg1_max": 39, "tseg2_min": 2, "tseg2_max": 8,
                                       "sjw_max": 8, "brp_min": 1, "brp_max": 1024,
                                       "brp_inc": 1}}
    c = bt.controller_from_link(detail, 80_000_000)
    assert c is not None and c.nominal == bt.KVASER_RT and c.data == bt.KVASER_RTD, c
    t = bt.linux_calc(c.nominal, c.can_clock(), 500_000)
    assert _segments(t) == (2, 34, 35, 10, 5)
    assert bt.best(c, 8_000_000, data=True).quanta == 10
    assert bt.controller_from_link({}, 80_000_000) is None
    assert bt.controller_from_link(detail, None) is None
    print("an adapter's reported limits (bittiming_const) make a controller  OK")


def test_linux_tq_read_back():
    """tq is told in whole ns: `ip -details link show` rounds it down (2 clock periods at 24
    MHz: 83), Timing.settings() rounds it up; either is read as the prescaler it came from."""
    r = bt.from_registers("kvaser-flexc", {"tq": "83", "prop_seg": 4, "phase_seg1": 4,
                                           "phase_seg2": 3}, clock=24_000_000)
    assert (r["brp"], r["bitrate"]) == (2, 1_000_000), r
    wrong, seen = [], 0
    for name, clocks in (("kvaser-flexc", (24_000_000,)), ("kvaser-kcan", (80_000_000,)),
                         ("bxcan", (36_000_000, 42_000_000, 45_000_000)),
                         ("flexcan", (30_000_000, 40_000_000, 60_000_000)),
                         ("mcp2515", (8_000_000, 20_000_000)), ("sja1000", (24_000_000,))):
        c = bt.controller(name)
        for clock in clocks:
            for rate in (1_000_000, 800_000, 500_000, 125_000, 83_333, 50_000):
                t = bt.linux_calc(c.nominal, c.can_clock(clock), rate)
                if t is None:
                    continue
                for tq in (int(t.tq_ns + 1e-9), t.settings()["tq"]):
                    seen += 1
                    back = bt.decode(name, {"tq": tq, "prop_seg": t.prop_seg, "phase_seg1":
                                            t.phase_seg1, "phase_seg2": t.tseg2}, clock=clock)
                    if back.brp != t.brp:
                        wrong.append((name, clock, rate, tq, t.brp, back.brp))
    assert seen > 100 and not wrong, (len(wrong), seen, wrong[:5])
    print("tq in whole ns, as Linux reports it and as the calculator gives it: read back as "
          "the same prescaler  OK")


def _hub(name, rate, tx=None, backend=None, **bus):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": rate, "listen_only": False, "berr_reporting": False, **bus},
         "tx": {"enabled": True, **(tx or {})}}
    factory = None if backend is None else (lambda b: backend(b, lambda text: None))
    hub = CanHub(CanBusConfig.from_dict(d), log=LOG, backend_factory=factory)
    hub.reopen_s = 0.1
    hub.start()
    deadline = time.monotonic() + 5
    while hub.state != "running":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return hub


def test_bitrate_scan():
    name = "bt-scan"
    hub = _hub(name, 500_000)
    acker = SimNode(name, "acker", 250_000)
    talker = SimNode(name, "talker", 250_000)
    stop = threading.Event()

    def talk():
        while not stop.is_set():
            try:
                talker.send(0x100, b"\x01\x02")
            except Exception:
                pass
            time.sleep(0.02)

    threading.Thread(target=talk, daemon=True).start()
    params = {"bitrates": [500_000, 250_000, 125_000], "dwell_ms": 300}
    try:
        jobs.make_job("bitrate-scan", hub, params, user="op", role="operator").start()
        raise AssertionError("an operator may not configure this bus")
    except jobs.JobError as e:
        assert e.code == "not-allowed", e.code
    hub.lock_take("bob", ("config",), 60, role="operator")
    try:
        jobs.make_job("bitrate-scan", hub, params, user="adm", role="admin").start()
        raise AssertionError("bob holds the settings lock")
    except jobs.JobError as e:
        assert e.code == "locked", e.code
    hub.lock_release("bob")
    job = jobs.make_job("bitrate-scan", hub, params, user="adm", role="admin")
    job.start()
    assert hub.lock_holder("config") == "adm"
    assert job.wait(30)
    st = job.status()
    json.dumps(st)
    r = st["result"]
    assert st["state"] == "done", st
    assert [(s["bitrate"], s["frames"] > 0) for s in r["steps"]] == [
        (500_000, False), (250_000, True), (125_000, False)], r["steps"]
    assert r["best"]["bitrate"] == 250_000 and "250000" in st["summary"], r
    link = hub.link()
    assert link.settings.bitrate == 500_000 and not link.settings.listen_only
    assert hub.lock_holder("config") is None
    # an operator may when the bus lets operators configure; keep the rate found
    hub.stop()
    hub = _hub(name, 500_000, tx={"operators_may_configure": True})
    job = jobs.make_job("bitrate-scan", hub, {**params, "keep_found": True,
                                              "stop_at_first": True}, user="op",
                        role="operator")
    job.start()
    assert job.wait(30)
    r = job.status()["result"]
    assert len(r["steps"]) == 2 and r["kept"]["bitrate"] == 250_000, r
    assert hub.link().settings.bitrate == 250_000 and not hub.link().settings.listen_only
    stop.set()
    hub.stop()
    acker.close()
    talker.close()
    SimBus.discard(name)
    print("bit-rate scan: listen-only steps find 250 kbit/s, settings and the settings lock "
          "put back (or the rate found kept); refused without the right or with the lock "
          "held  OK")


class _Talking:
    """Two nodes on a simulated bus at `rate`, one sending all the time."""

    def __init__(self, name, rate):
        self.name = name
        self.nodes = [SimNode(name, "acker", rate), SimNode(name, "talker", rate)]
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._talk, daemon=True)
        self.thread.start()

    def _talk(self):
        while not self.stop.wait(0.005):
            try:
                self.nodes[1].send(0x100, b"\x01\x02")
            except BackendError:
                pass

    def close(self):
        self.stop.set()
        self.thread.join(5)
        for node in self.nodes:
            node.close()
        SimBus.discard(self.name)


class _NoHelper(SimBackend):
    """SocketCAN without CAP_NET_ADMIN and without the helper: the adapter keeps the bit
    rate it was set up with."""

    def apply(self, settings):
        raise NotPermitted("Changing the settings of can0 needs the ser2netweb helper.")


class _Mcp2515(SimBackend):
    """A controller with an 8 MHz crystal: above 500 kbit/s it has no timing, and the
    interface comes up again with the one before."""

    def apply(self, settings):
        if settings.bitrate > 500_000:
            raise BackendError("Changing the settings of can0 failed: Invalid argument.")
        super().apply(settings)


def test_scan_steps_not_applied():
    name = "bt-scan-refused"
    params = {"bitrates": [1_000_000, 800_000, 500_000, 250_000], "dwell_ms": 150,
              "settle_ms": 10}
    # nothing can be set: no rate is found by what the adapter goes on hearing at its own
    hub = _hub(name, 500_000, backend=_NoHelper)
    bus = _Talking(name, 500_000)
    job = jobs.make_job("bitrate-scan", hub, params, user="adm", role="admin")
    job.start()
    assert job.wait(30)
    st = job.status()
    r = st["result"]
    assert (r["found"], r["best"]) == ([], None), r["found"]
    assert [(s["applied"], s["frames"]) for s in r["steps"]] == [(False, 0)] * 4, r["steps"]
    assert st["state"] == "error" and st["error"]["code"] == "not-applied", st["error"]
    assert "needs the ser2netweb helper" in st["error"]["detail"], st["error"]
    assert st["summary"] == "4 bit rates could not be set on the adapter.", st["summary"]
    assert hub.snapshot()["settings"]["wanted"]["bitrate"] == 500_000, "put back"
    hub.stop()
    bus.close()
    # the rates the controller has no timing for are passed over: the right one is found, kept
    name = "bt-scan-mcp2515"
    hub = _hub(name, 125_000, backend=_Mcp2515)
    bus = _Talking(name, 500_000)
    job = jobs.make_job("bitrate-scan", hub, {**params, "stop_at_first": True,
                                              "keep_found": True}, user="adm", role="admin")
    job.start()
    assert job.wait(30)
    st = job.status()
    r = st["result"]
    assert [(s["bitrate"], s["applied"], s["frames"] > 0) for s in r["steps"]] == [
        (1_000_000, False, False), (800_000, False, False), (500_000, True, True)], r["steps"]
    assert r["kept"]["bitrate"] == 500_000 and hub.link().settings.bitrate == 500_000, r
    assert st["summary"] == ("Valid frames at 500000 bit/s. 2 bit rates could not be set on "
                             "the adapter."), st["summary"]
    hub.stop()
    bus.close()
    print("bit-rate scan on an adapter that refuses settings: such a step counts nothing and "
          "is said, the right rate kept; every step refused: the job ends with the reason  OK")


def test_scan_fd_without_data_bitrates():
    """CAN FD ticked, its data bit rates left blank (the form's default): scanned at the
    bus's own data bit rate."""
    name = "bt-scan-fd"
    hub = _hub(name, 250_000, fd=True, data_bitrate=4_000_000)
    bus = _Talking(name, 500_000)
    job = jobs.make_job("bitrate-scan", hub, {
        "bitrates": [250_000, 500_000], "fd": True, "data_bitrates": [], "dwell_ms": 200,
        "settle_ms": 10, "keep_found": True}, user="adm", role="admin")
    job.start()
    assert job.wait(30)
    st = job.status()
    r = st["result"]
    assert st["state"] == "done" and st["error"] is None, st["error"]
    assert (r["best"]["bitrate"], r["best"]["data_bitrate"]) == (500_000, 4_000_000), r["best"]
    assert "500000 bit/s (data phase 4000000 bit/s)" in st["summary"], st["summary"]
    s = hub.link().settings
    assert (s.bitrate, s.fd, s.data_bitrate) == (500_000, True, 4_000_000), s
    hub.stop()
    bus.close()
    print("bit-rate scan with CAN FD and no data bit rates: at the bus's own, kept  OK")


def main():
    logging.basicConfig(level=logging.ERROR)
    test_linux_calc()
    test_vendor_registers()
    test_listing_and_best()
    test_adapter_limits()
    test_linux_tq_read_back()
    test_bitrate_scan()
    test_scan_steps_not_applied()
    test_scan_fd_without_data_bitrates()
    print("\nPASS: CAN bit timing")


if __name__ == "__main__":
    main()
