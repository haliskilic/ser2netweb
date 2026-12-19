"""The CAN bit-timing calculator (ser2netweb/can/bittiming.py) on seeded random input, and
its refusals.

Properties, for every controller of the table at random clocks and bit rates (seeded, the
seed printed on a failure):
  * every row timings() lists is a setting the controller can run: brp in range and in
    its steps, tseg1 / tseg2 in range, SJW <= its limit (SJW max, phase segment 1 and 2),
    the propagation / phase segment 1 split in the register fields' ranges; the bit rate
    within max_error, the sample point within the bounds; best first (error, then the
    distance to the wanted sample point);
  * encode() -> decode() gives the same setting back (every register set, the CAN FD data
    registers too); so do the BusSettings fields (tq rounded up, as Linux reads it back);
  * best() honours a wanted SJW or says None; linux_calc() stays within Linux's 5 % and
    never above the wanted sample point; calculate() is JSON and agrees with timings().

Refusals and edges: a controller without a data phase, adapter limits that don't parse,
register fields that can't hold tseg1, brp steps, missing registers, a controller with no
register layout, BTLMODE 0 of the MCP2515, segments that are not positive; the notes of
calculate() for a rate that is not exact, a data rate nothing gives, TDC with a data
prescaler above 2; CiA's sample points per bit rate.

Pure Python. Run: python3 tests/can/test_can_bittiming_fuzz.py
"""
import json
import os
import random
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import bittiming as bt

SEED = int(os.environ.get("SER2NETWEB_FUZZ_SEED", "20261218"))
CLOCKS = (8_000_000, 16_000_000, 20_000_000, 24_000_000, 36_000_000, 40_000_000,
          48_000_000, 60_000_000, 80_000_000)
RATES = (20_000, 33_333, 50_000, 83_333, 100_000, 125_000, 250_000, 500_000, 800_000,
         1_000_000)
DATA_RATES = (1_000_000, 2_000_000, 4_000_000, 5_000_000, 8_000_000)


def _seeded(name):
    seed = SEED + sum(map(ord, name))
    print(f"  {name}: seed {seed} (SER2NETWEB_FUZZ_SEED={SEED})")
    return random.Random(seed), seed


def _assert_runnable(lim, t, ctx):
    assert lim.brp_min <= t.brp <= lim.brp_max, ctx
    assert (t.brp - lim.brp_min) % max(1, lim.brp_inc) == 0, ctx
    assert lim.tseg1_min <= t.tseg1 <= lim.tseg1_max, ctx
    assert lim.tseg2_min <= t.tseg2 <= lim.tseg2_max, ctx
    assert t.prop_seg + t.phase_seg1 == t.tseg1, ctx
    assert 1 <= t.sjw <= t.sjw_max <= min(lim.sjw_max, t.phase_seg1, t.tseg2) or \
        t.sjw_max == 1, ctx
    if lim.prop_max:
        assert lim.prop_min <= t.prop_seg <= lim.prop_max, ctx
        assert t.phase_seg1 >= lim.phase1_min, ctx
        assert not lim.phase1_max or t.phase_seg1 <= lim.phase1_max, ctx
    assert t.quanta == 1 + t.tseg1 + t.tseg2
    assert abs(t.bitrate - t.clock / (t.brp * t.quanta)) < 1e-6


def test_rows_are_runnable_and_sorted():
    rng, seed = _seeded("rows")
    checked = 0
    for _i in range(120):
        name = rng.choice(sorted(bt.CONTROLLERS))
        c = bt.controller(name)
        data = c.data is not None and rng.random() < 0.3
        clock = rng.choice(CLOCKS)
        rate = rng.choice(DATA_RATES if data else RATES)
        if rng.random() < 0.3:
            rate = rng.randint(10_000, 1_000_000)
        max_error = rng.choice((0.0, 0.001, 0.005, 0.02))
        sp = rng.choice((None, 0.7, 0.75, 0.8, 0.875))
        ctx = f"seed {seed}: {name} clock {clock} rate {rate} data {data} sp {sp}"
        rows = bt.timings(c, rate, clock=clock, data=data, sample_point=sp, max_error=max_error)
        lim = c.limits(data)
        want = sp or bt.default_sample_point(rate)
        keys = []
        for t in rows:
            _assert_runnable(lim, t, ctx)
            assert t.clock == c.can_clock(clock), ctx
            assert t.error <= max_error + 1e-9 and t.wanted == rate, ctx
            assert bt.SP_MIN - 1e-9 <= t.sample_point <= bt.SP_MAX + 1e-9, ctx
            keys.append((round(t.error, 9), round(abs(t.sample_point - want), 9)))
            checked += 1
        assert keys == sorted(keys), ctx
        top = bt.best(c, rate, sp, clock=clock, data=data, max_error=max_error)
        if rows:
            assert top is not None and round(top.error, 9) == keys[0][0], ctx
        sjw = rng.randint(1, 20)
        t = bt.best(c, rate, sp, clock=clock, data=data, sjw=sjw, max_error=max_error)
        if t is not None:
            assert t.sjw == sjw <= t.sjw_max, ctx
        else:
            assert all(sjw > r.sjw_max for r in bt.timings(
                c, rate, clock=clock, data=data, sample_point=sp, max_error=max_error,
                sp_min=0.0, sp_max=1.0)), ctx
    assert checked > 1000, checked
    print(f"timings(): {checked} rows at random clocks and rates, each runnable, within "
          "the error and sample point bounds, best first; best() and a wanted SJW  OK")


def test_register_round_trips():
    rng, seed = _seeded("registers")
    trips = 0
    for name, c in sorted(bt.CONTROLLERS.items()):
        for data in ((False, True) if c.data is not None else (False,)):
            for _i in range(12):
                clock = rng.choice(CLOCKS)
                rate = rng.choice(DATA_RATES if data else RATES)
                rows = bt.timings(c, rate, clock=clock, data=data, max_error=0.02)
                if not rows:
                    continue
                t = rng.choice(rows)
                ctx = f"seed {seed}: {name} clock {clock} rate {rate} data {data} {t}"
                regs = bt.encode(c, t, data)
                if c.registers:
                    assert regs, ctx
                    back = bt.decode(c, regs, clock=clock, data=data)
                    assert (back.brp, back.tseg1, back.tseg2, back.sjw) == \
                        (t.brp, t.tseg1, t.tseg2, t.sjw), (ctx, regs, back)
                    if c.registers in ("flexcan", "flexcan-fd", "mcp2515"):
                        assert (back.prop_seg, back.phase_seg1) == \
                            (t.prop_seg, t.phase_seg1), (ctx, regs, back)
                    r = bt.from_registers(c, regs, clock=clock, data=data)
                    assert r["bitrate"] == round(t.bitrate, 3) and r["controller"] == name
                    json.dumps(r)
                    if data:
                        assert r["tdco"] == t.brp * (1 + t.tseg1), r
                else:
                    assert regs == {}, ctx
                if not data:
                    # the BusSettings fields: Linux's tq / prop_seg / phase_seg1 / phase_seg2
                    s = t.settings()
                    back = bt.decode(c, s, clock=clock)
                    assert (back.brp, back.prop_seg, back.phase_seg1, back.tseg2, back.sjw) == \
                        (t.brp, t.prop_seg, t.phase_seg1, t.tseg2, t.sjw), (ctx, s, back)
                    assert s["bitrate"] == round(back.bitrate), (ctx, s)
                trips += 1
    assert trips > 100, trips
    print(f"encode() -> decode(): {trips} random settings of every controller (CAN FD data "
          "registers too) and their BusSettings fields come back the same  OK")


def test_linux_calc_bounds():
    rng, seed = _seeded("linux")
    found = 0
    for _i in range(300):
        c = bt.controller(rng.choice(sorted(bt.CONTROLLERS)))
        clock = rng.choice(CLOCKS)
        rate = rng.choice(RATES) if rng.random() < 0.6 else rng.randint(10_000, 1_000_000)
        sp = rng.choice((0.0, 0.0, 0.6, 0.75, 0.8, 0.875, 0.9))
        lim = c.nominal
        t = bt.linux_calc(lim, c.can_clock(clock), rate, sp)
        ctx = f"seed {seed}: {c.name} clock {clock} rate {rate} sp {sp}: {t}"
        if t is None:
            continue
        found += 1
        assert lim.brp_min <= t.brp <= lim.brp_max and t.brp % lim.brp_inc == 0, ctx
        assert lim.tseg2_min <= t.tseg2 <= lim.tseg2_max and t.tseg1 <= lim.tseg1_max, ctx
        assert t.error < 0.051, ctx
        nominal = round((sp or bt.default_sample_point(rate)) * 1000)
        assert t.sample_point * 1000 < nominal + 1, ctx
        assert 1 <= t.sjw <= lim.sjw_max and t.sjw <= t.tseg2, ctx
    assert found > 150, found
    print(f"linux_calc(): {found} random settings within Linux's 5 %, in range, never above "
          "the wanted sample point  OK")


def test_calculate_is_json_and_agrees():
    rng, seed = _seeded("calculate")
    for _i in range(25):
        c = bt.controller(rng.choice(sorted(bt.CONTROLLERS)))
        clock = rng.choice(CLOCKS)
        rate = rng.choice(RATES)
        data_rate = rng.choice((0, *DATA_RATES))
        r = bt.calculate(c, rate, clock=clock, data_bitrate=data_rate, limit=5)
        ctx = f"seed {seed}: {c.name} {clock} {rate} {data_rate}"
        json.dumps(r)
        assert r["count"] == len(bt.timings(c, rate, clock=clock)), ctx
        assert len(r["timings"]) <= 5 and r["can_clock"] == c.can_clock(clock), ctx
        assert r["count"] == 0 or r["best"] is not None, ctx
        if data_rate and c.data is None:
            assert "data" not in r and any("no CAN FD" in n for n in r["notes"]), ctx
        elif data_rate:
            assert r["data"]["bitrate"] == data_rate, ctx
    print("calculate(): JSON, its count and rows those of timings(), the data phase  OK")


def test_refusals_and_edges():
    assert bt.default_sample_point(1_000_000) == 0.75
    assert bt.default_sample_point(800_000) == 0.8 and bt.default_sample_point(500_001) == 0.8
    assert bt.default_sample_point(500_000) == 0.875
    assert bt.controller(bt.controller("bxcan")) is bt.CONTROLLERS["bxcan"]
    try:
        bt.controller("nonesuch")
        raise AssertionError("an unknown controller")
    except ValueError as e:
        assert "nonesuch" in str(e) and "bxcan" in str(e), e
    try:
        bt.controller("bxcan").limits(True)
        raise AssertionError("bxcan has no data phase")
    except ValueError as e:
        assert "no CAN FD data phase" in str(e), e
    try:
        bt.timings("sja1000", 500_000, data=True)
        raise AssertionError("sja1000 has no data phase")
    except ValueError:
        pass
    # adapter limits that don't parse: no controller
    for bad in ({"tseg1_min": "x"}, {"tseg1_min": 1}, "text", None):
        assert bt.controller_from_link({"bittiming_const": bad}, 80_000_000) is None, bad
    c = bt.controller_from_link({"bittiming_const": bt.KVASER_RT.to_dict(),
                                 "data_bittiming_const": {"brp_min": "?"}}, 80_000_000)
    assert c is not None and c.data is None and c.tdc is None, c
    # no rows for a bit rate of 0 or below, nor for a controller without a clock
    assert bt.timings("bxcan", 0) == [] and bt.timings("bxcan", -5) == []
    clockless = bt.Controller("x", "x", bt.KVASER_RT)
    assert bt.timings(clockless, 500_000) == [] and bt.timings(clockless, 500_000, clock=8e7)
    # register fields that can't hold tseg1 (propagation 1..8, phase segment 1 to 8)
    lim = bt.Limits("tight", 1, 40, 1, 8, 4, 1, 64, prop_min=2, prop_max=8, phase1_max=8)
    assert bt._split(lim, 16) == (8, 8)
    assert bt._split(lim, 20) is None                 # 10 + 10: phase segment 1 would be 12
    assert bt._split(lim, 3) == (2, 1)                 # propagation raised to its minimum
    assert bt._split(lim, 2) is None                   # ... leaving phase segment 1 at 0
    assert bt.make_timing(lim, 40e6, 1, 20, 4) is None
    assert bt.check(lim, 1, 20, 4, 1) == [
        "tseg1 20 does not fit the propagation and phase segment fields"]
    assert bt.check(lim, 1, 8, 4, 1) == ["the setting is out of range"]
    probs = bt.check(lim, 0, 50, 9, 6)
    assert probs == ["brp 0 is not one of 1..64", "tseg1 50 is not in 1..40",
                     "tseg2 9 is not in 1..8", "sjw 6 is not in 1..4"], probs
    twai = bt.controller("twai")
    assert bt.check(twai.nominal, 3, 10, 4, 1) == ["brp 3 is not one of 2..128 in steps of 2"]
    try:
        bt.decode("twai", {"brp": 3, "tseg_1": 10, "tseg_2": 4}, clock=80_000_000)
        raise AssertionError("an odd brp on a TWAI")
    except ValueError as e:
        assert "in steps of 2" in str(e) and "can't run" in str(e), e
    try:
        bt.decode("mcp2515", {"CNF1": 1, "CNF2": 0xB5})
        raise AssertionError("CNF3 missing")
    except ValueError as e:
        assert str(e) == "register CNF3 is missing", e
    try:
        bt.decode("kvaser-kcan", {"BTR": 1})
        raise AssertionError("a controller with no register layout")
    except ValueError as e:
        assert "give brp, tseg1, tseg2" in str(e), e
    t = bt.decode("kvaser-kcan", {"brp": 1, "tseg1": 139, "tseg2": 20, "sjw": 10})
    assert t.bitrate == 500_000 and t.sample_point == 0.875, t
    # lower-case keys and numbers as text
    t = bt.decode("bxcan", {"btr": "0x001E0003"}, clock=36_000_000)
    assert t.bitrate == 500_000, t
    # MCP2515 with BTLMODE 0: phase segment 2 is the larger of phase segment 1 and 2
    t = bt.decode("mcp2515", {"CNF1": 0x01, "CNF2": 0x35, "CNF3": 0x07}, clock=8_000_000)
    assert (t.prop_seg, t.phase_seg1, t.tseg2) == (6, 7, 7), t
    t = bt.decode("mcp2515", {"CNF1": 0x00, "CNF2": 0x08, "CNF3": 0x00}, clock=8_000_000)
    assert (t.prop_seg, t.phase_seg1, t.tseg2) == (1, 2, 2) and t.bitrate == 4e6 / 6, t
    # Linux's tq fields without prop_seg: all of tseg1 in phase segment 1
    t = bt.decode("fdcan", {"tq": 25, "phase_seg1": 34, "phase_seg2": 5})
    assert (t.brp, t.tseg1, t.tseg2, t.sjw) == (2, 34, 5, 1) and t.bitrate == 1e6, t
    for args in ((1e6, 0, 1, 1), (1e6, 1, 0, 1), (1e6, 1, 1, 0), (0, 1, 1, 1)):
        try:
            bt.from_segments(*args)
            raise AssertionError(f"from_segments{args}")
        except ValueError as e:
            assert "must be positive" in str(e), e
    t = bt.from_segments(80e6, 1, 13, 2, sjw=0)
    assert (t.sjw, t.prop_seg, t.phase_seg1, t.sjw_max) == (1, 6, 7, 2), t
    assert bt.encode("kvaser-kcan", t) == {} and "registers" not in t.to_dict(
        bt.controller("kvaser-kcan"))
    # best(): an SJW no row allows
    assert bt.best("bxcan", 500_000, clock=36_000_000, sjw=99) is None
    print("refusals: data phase, adapter limits, register fields, brp steps, missing and "
          "unknown registers, BTLMODE 0, tq fields, segments; CiA sample points  OK")


def test_calculate_notes():
    r = bt.calculate("bxcan", 83_333, clock=36_000_000)
    assert r["best"]["error_percent"] > 0, r["best"]
    assert any("closest one is" in n and "% off" in n for n in r["notes"]), r["notes"]
    # a data bit rate nothing gives at 80 MHz (11.4 quanta)
    r = bt.calculate("fdcan", 500_000, data_bitrate=7_000_000)
    assert r["data"]["best"] is None and r["data"]["count"] == 0, r["data"]
    assert any("data bit rate" in n for n in r["notes"]) and "tdc" not in r["data"], r["notes"]
    # an adapter whose data phase can't have a prescaler below 4: TDC is not possible
    lim = bt.KVASER_RTD.to_dict()
    lim.update(brp_min=4)
    adapter = bt.controller_from_link({"bittiming_const": bt.KVASER_RT.to_dict(),
                                       "data_bittiming_const": lim}, 80_000_000)
    r = bt.calculate(adapter, 500_000, data_bitrate=2_000_000)
    assert r["data"]["best"]["brp"] >= 4 and r["data"]["tdc"]["possible"] is False, r["data"]
    assert r["data"]["tdc"]["tdco_max"] is None, r["data"]["tdc"]
    assert any("brp 1 or 2" in n for n in r["notes"]), r["notes"]
    assert any("another prescaler" in n for n in r["notes"]), r["notes"]
    json.dumps(r)
    print("calculate() notes: not exact, no data setting, TDC impossible with brp > 2, "
          "another prescaler in the data phase  OK")


def test_scan_params_refused():
    from ser2netweb.can.jobs import JobError, read_params
    good = {"bitrates": [500_000]}
    for bad, text in (({"bitrates": []}, "1 to 32"),
                      ({"bitrates": [500_000] * 33}, "1 to 32"),
                      ({"bitrates": [4_999]}, "between 5000"),
                      ({"bitrates": [1_000_001]}, "between 5000"),
                      ({"fd": True, "data_bitrates": [2_000_000] * 17}, "at most 16"),
                      ({"data_bitrates": [99_999]}, "between 100000"),
                      ({"sample_point": 0.4}, "0.5 to 0.95"),
                      ({"sample_point": 0.96}, "0.5 to 0.95"),
                      ({"dwell_ms": 49}, "dwell_ms"), ({"settle_ms": 10_001}, "settle_ms"),
                      ({"min_frames": 0}, "min_frames"), ({"min_frames": 10_001}, "min_frames")):
        try:
            read_params(bt.ScanParams, {**good, **bad})
            raise AssertionError(f"accepted {bad}")
        except JobError as e:
            assert e.code == "bad-request" and text in e.detail, (bad, e.detail)
    p = read_params(bt.ScanParams, {"bitrates": [5_000, 1_000_000], "sample_point": 0})
    assert p.bitrates == [5_000, 1_000_000] and p.dwell_ms == 600
    print("scan parameters: every bound refused with its reason  OK")


def main():
    test_rows_are_runnable_and_sorted()
    test_register_round_trips()
    test_linux_calc_bounds()
    test_calculate_is_json_and_agrees()
    test_refusals_and_edges()
    test_calculate_notes()
    test_scan_params_refused()
    print("\nPASS: CAN bit timing, properties and refusals")


if __name__ == "__main__":
    main()
