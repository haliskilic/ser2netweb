"""The CAN diagnosis assistant and the health report (ser2netweb/can/diag.py).

  * the rules on plain data (analyse()): nobody acknowledges (stuck frame, error passive
    at TEC 128, no ACK errors needed), different bit rates (errors, no valid frame, REC
    climbing), listen-only with error frames only, bus-off loops and a bus-off that
    waits for a manual restart, a stuck transmit path, bus errors between valid frames,
    error passive from receive errors, a classic adapter on a CAN FD bus (only with a sign
    of CAN FD: wanted, CAN FD frames seen, error frames at the FDF bit; never for bus
    errors alone, as a node at another bit rate on a classic bench makes them) and CAN FD
    frames destroyed by a classic node, loss in the adapter / on the computer / for one client,
    expired frames, bus load, identifiers that stop (one node, the whole bus) or come and
    go, settings that differ (CANlib's init access, the missing helper), berr-reporting
    off, a test mode on (loopback, presume-ack), "works only with the analyzer attached",
    a missing adapter, a down interface (also one the adapter's errors tell of), an adapter
    lent out or that could not be opened; own acknowledged frames count as valid ones; a
    short cycle on a healthy bus is no repeated frame; state changes are no bus errors;
    losses and returns of long ago are not told; the settings that differ by name; the
    computer's findings at the end of a running bus's, for information;
    no duplicate findings for one cause, worst first, Turkish texts;
  * the same on the simulated bus: a lone transmitter, a node at another bit rate, this
    adapter at another bit rate than an active node (bus-off loop); on a classic bench a
    node at another bit rate among valid frames is no CAN FD bus, a CAN FD node is; the
    only sender on a marginal cable has bus errors, not another bit rate;
  * the health report on a made-up /sys, /lib/modules and /etc/modprobe.d: a Leaf v3 on
    a kernel older than 6.9, linuxcan's blacklist and drivers, a missing kvaser_usb, CAN
    sockets refused, no helper; Windows without python-can; the log lines.

Pure Python (the simulated bus; no sockets). Run: python3 tests/can/test_can_diag.py
"""
import copy
import json
import logging
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import i18n
from ser2netweb.can import diag
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.errors import (CAN_ERR_ACK, CAN_ERR_BUSERROR, CAN_ERR_BUSOFF,
                                   CAN_ERR_CRTL, CAN_ERR_CRTL_RX_OVERFLOW, CAN_ERR_PROT, CAN_ERR_PROT_BIT,
                                   CAN_ERR_PROT_FORM, CAN_ERR_PROT_LOC_RES0, CAN_ERR_RESTARTED,
                                   counters_fit, error_frame, reported_state,
                                   trusted_counters)
from ser2netweb.can.frame import CAN_ERR_FLAG, F_BRS, F_FD, Frame, TxRequest
from ser2netweb.can.hub import CanHub, CollectSink
from ser2netweb.can.sim import SimBus, SimNode

LOG = logging.getLogger("test_can_diag")
SETTINGS = {"bitrate": 500000, "sample_point": 0.875, "sjw": 1, "fd": False,
            "data_bitrate": 2000000, "data_sample_point": 0.0, "data_sjw": 0,
            "listen_only": False, "one_shot": False, "restart_ms": 100, "berr_reporting": True,
            "tq": 0, "prop_seg": 0, "phase_seg1": 0, "phase_seg2": 0, "data_tq": 0,
            "data_prop_seg": 0, "data_phase_seg1": 0, "data_phase_seg2": 0}


def _merge(base, over):
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def snap(**over):
    s = {"id": "b1", "name": "bench", "state": "running", "error": "",
         "adapter": {"name": "can0", "hardware": "", "caps": ["fd", "listen-only"]},
         "link": {"state": "error-active", "up": True, "tec": 0, "rec": 0, "restarts": 0,
                  "bus_errors": 0, "detail": {}},
         "settings": {"wanted": dict(SETTINGS), "actual": dict(SETTINGS), "differs": False,
                      "manage": True, "warning": ""},
         "rates": {"rx_fps": 10.0, "tx_fps": 0.0, "err_fps": 0.0, "load_percent": 5.0},
         "totals": {"rx": 100, "tx": 0, "errors": 0, "dropped": 0, "error_classes": {}},
         "tx": {"enabled": True, "queued": 0, "in_flight": 0, "stuck": False,
                "stuck_since": None, "stuck_frame": None, "window": 4, "expired": 0,
                "failed": 0},
         "sessions": [], "locks": [], "periodic": [],
         "ring": {"frames": 0, "first_seq": 0, "last_seq": 0}}
    return _merge(s, copy.deepcopy(over))


def ids_row(ident, count=100, period=10.0, timeout=False, age_ms=5.0, fd=False, tx=0):
    return {"id": ident, "can_id": int(ident.rstrip("x"), 16), "count": count, "tx": tx,
            "fd": fd, "period_avg_ms": period, "timeout": timeout, "age_ms": age_ms}


def run(s, ids=None, history=None, errors=None, returns=None, health=None, now=1000.0):
    hist = [diag.Sample.of(h, t) for t, h in history] if history else []
    return diag.analyse(diag.DiagInput(s, ids or [ids_row("100")], errors or [], hist,
                                       returns or {}, health, now))


def codes(findings):
    return [f["code"] for f in findings]


def test_ack_and_bit_rate():
    # nobody acknowledges: stuck, error passive at 128, nothing received
    s = snap(link={"state": "error-passive", "tec": 128},
             totals={"rx": 0, "errors": 40, "error_classes": {"no-ack": 40}},
             tx={"stuck": True, "stuck_since": 990.0, "stuck_frame": {"id": "123", "fd": False}},
             rates={"rx_fps": 0.0})
    f = run(s)
    assert codes(f) == ["no-ack"], codes(f)
    assert f[0]["severity"] == "error" and "128" in f[0]["explanation"]
    assert any("123" in e and "10.0" in e for e in f[0]["evidence"]), f[0]["evidence"]
    json.dumps(f)
    # (without ACK error frames: the stuck frame and error passive are enough)
    s2 = snap(link={"state": "error-passive", "tec": 128}, totals={"rx": 0},
              tx={"stuck": True, "stuck_since": 999.0, "stuck_frame": {"id": "1"}})
    assert codes(run(s2))[0] == "no-ack"
    # another bit rate: errors on every frame, none valid, REC climbing (history)
    h0 = snap(totals={"rx": 0, "errors": 0}, link={"rec": 0})
    h1 = snap(totals={"rx": 0, "errors": 60}, link={"rec": 128, "state": "error-passive"},
              rates={"err_fps": 30.0, "rx_fps": 0.0})
    f = run(h1, history=[(990.0, h0), (1000.0, h1)],
            errors=[Frame(1, 0, 0, *error_frame(CAN_ERR_PROT, prot=CAN_ERR_PROT_BIT)[:1], 0, 8,
                          error_frame(CAN_ERR_PROT, prot=CAN_ERR_PROT_BIT)[1], 0)])
    assert codes(f) == ["bitrate-mismatch"], codes(f)
    assert any("rising" in e for e in f[0]["evidence"]), f[0]["evidence"]
    assert any("bit, stuff or form" in e for e in f[0]["evidence"])
    assert "10 seconds" in f[0]["evidence"][0], f[0]["evidence"]
    # listening only, error frames and nothing valid: alone, or another bit rate
    ack_frame = Frame(1, 0, 0, *error_frame(CAN_ERR_ACK)[:1], 0, 8, error_frame(CAN_ERR_ACK)[1], 0)
    lo = snap(settings={"actual": {"listen_only": True}}, totals={"rx": 0, "errors": 12})
    f = run(lo, errors=[ack_frame])
    assert codes(f) == ["no-valid-frames"], codes(f)
    assert any("acknowledgements" in e for e in f[0]["evidence"])
    print("rules: no ACK (with and without ACK error frames), another bit rate (REC rising, "
          "bit errors), listen-only with error frames only  OK")


def test_bus_off_and_stuck():
    h0 = snap(link={"restarts": 0}, totals={"rx": 0})
    h1 = snap(link={"restarts": 3, "tec": 200}, totals={"rx": 0, "errors": 90,
                                                         "error_classes": {"bus-off": 3}})
    f = run(h1, history=[(970.0, h0), (1000.0, h1)])
    assert codes(f)[0] == "bus-off-loop" and f[0]["data"]["restarts"] == 3, f
    assert "bus-off" not in codes(f)
    # kvaser_usb counts every start of the interface as a restart: its bus-off count tells
    k0 = snap(link={"restarts": 0, "detail": {"bus_off": 0}}, totals={"rx": 0})
    k1 = snap(link={"restarts": 3, "detail": {"bus_off": 0}}, totals={"rx": 0})
    f = run(k1, history=[(970.0, k0), (1000.0, k1)])
    assert not {"bus-off-loop", "bus-off"} & set(codes(f)), codes(f)
    k2 = snap(link={"restarts": 5, "detail": {"bus_off": 2}}, totals={"rx": 0})
    f = run(k2, history=[(970.0, k0), (1000.0, k2)])
    assert codes(f)[0] == "bus-off-loop" and f[0]["data"]["restarts"] == 2, f
    # bus-off now, restart by hand
    s = snap(link={"state": "bus-off", "tec": 256},
             settings={"actual": {"restart_ms": 0}, "wanted": {"restart_ms": 0}})
    f = run(s)
    assert codes(f)[0] == "bus-off" and any("restart_ms is 0" in e for e in f[0]["evidence"])
    assert f[0]["suggestions"][0].startswith("Restart the bus by hand"), f[0]["suggestions"]
    # stuck, but frames come from others and no sign of ACK trouble: the transmit path
    s = snap(tx={"stuck": True, "stuck_since": 999.5, "stuck_frame": {"id": "7FF"}},
             settings={"actual": {"listen_only": True}})
    f = run(s)
    assert codes(f) == ["tx-stuck"] and f[0]["severity"] == "warning", codes(f)
    assert any("listen-only" in e for e in f[0]["evidence"])
    # expired frames
    h0 = snap(tx={"expired": 0})
    h1 = snap(tx={"expired": 7})
    assert "tx-expired" in codes(run(h1, history=[(990.0, h0), (1000.0, h1)]))
    print("rules: bus-off loop, bus-off waiting for a manual restart, a stuck transmit "
          "path, expired frames  OK")


def test_trusted_counters():
    """Counters an error frame carries but cannot be true are not taken (kvaser_usb with a
    Leaf v3 on Linux 7.0 sets CAN_ERR_CNT and sends 0 / 0, also with error passive)."""
    cnt, berr, crtl = 0x200, CAN_ERR_BUSERROR, CAN_ERR_CRTL
    kv_berr = (CAN_ERR_FLAG | cnt | berr, bytes(8))
    kv_passive = (CAN_ERR_FLAG | cnt | berr | crtl, bytes([0, 0x30, 0, 0, 0, 0, 0, 0]))
    assert trusted_counters(*kv_berr) is None and trusted_counters(*kv_passive) is None
    assert reported_state(*kv_passive) == "error-passive"
    assert trusted_counters(CAN_ERR_FLAG | cnt | crtl, bytes([0, 0x08, 0, 0, 0, 0, 90, 0])) \
        is None                                               # warning below 96
    assert trusted_counters(CAN_ERR_FLAG | cnt | CAN_ERR_BUSOFF, bytes(8)) is None
    assert trusted_counters(CAN_ERR_FLAG | cnt | berr, bytes([0] * 6 + [8, 0])) == (8, 0)
    assert trusted_counters(CAN_ERR_FLAG | cnt | crtl, bytes([0, 0x20, 0, 0, 0, 0, 128, 0])) \
        == (128, 0)
    assert trusted_counters(CAN_ERR_FLAG | cnt | CAN_ERR_RESTARTED | crtl,
                            bytes([0, 0x40, 0, 0, 0, 0, 0, 0])) == (0, 0)   # back to active
    assert trusted_counters(CAN_ERR_FLAG | cnt | CAN_ERR_BUSOFF, bytes([0] * 6 + [255, 3])) \
        == (255, 3)
    # the link's counters likewise (CANlib reads 0 / 0 for a Leaf v3 that is error passive)
    assert not counters_fit("error-passive", 0, 0) and counters_fit("error-passive", 128, 0)
    assert not counters_fit("error-warning", 10, 0) and counters_fit("error-active", 0, 0)
    assert counters_fit("error-passive", None, None) and not counters_fit("bus-off", 0, 0)
    from ser2netweb.can import errframe
    can_id, data = errframe.state_frame("error-active", "error-passive", 0, 0)
    assert not can_id & cnt and data[1] == 0x30, (hex(can_id), data)   # (no 0 / 0 counters)
    print("error counters: 0 / 0 with a bus error, error passive or bus-off are not taken "
          "(kvaser_usb on Linux 7.0); plausible ones are  OK")


def test_errors_passive_and_fd():
    s = snap(totals={"rx": 1000, "errors": 50})
    f = run(s)
    assert codes(f)[0] == "bus-errors" and abs(f[0]["data"]["ratio"] - 50 / 1050) < 1e-3, f
    s = snap(link={"state": "error-passive", "rec": 130})
    f = run(s)
    assert codes(f) == ["error-passive"] and "receive" in f[0]["title"].lower(), f
    s = snap(link={"state": "error-passive", "tec": 135})
    assert "never goes bus-off" in run(s)[0]["explanation"]
    # a higher counter does not come from missing acknowledgements (they stop at 135), nor
    # one while frames of its own are acknowledged
    s = snap(link={"state": "error-passive", "tec": 200})
    f = run(s)[0]
    assert f["code"] == "error-passive" and "are destroyed" in f["title"], f
    assert not any("acknowledges" in t for t in f["suggestions"]), f["suggestions"]
    acked = [(999.0 + i, snap(link={"tec": 130}, tx={"confirms": True}, totals={"tx": 500 * i}))
             for i in range(2)]
    s = snap(link={"state": "error-passive", "tec": 130}, tx={"confirms": True})
    assert "are destroyed" in run(s, history=acked)[0]["title"]
    # a Leaf v3 tells the state, not the counters: no "counters 0 / 0"
    s = snap(link={"state": "error-passive", "tec": None, "rec": None},
             tx={"stuck": True, "stuck_since": 999.0, "stuck_frame": {"id": "123"}})
    f = run(s, history=[(940.0, snap(totals={"rx": 0})), (1000.0, snap(totals={"rx": 7}))])
    ep = next(x for x in f if x["code"] == "error-passive")
    assert ep["title"] == "Error passive" and ep["evidence"] == [
        "The adapter reports its state but not its error counters.",
        "A frame of its own waits for an acknowledgement.",
        "7 valid frames came in the last 60 seconds."], ep
    assert not any("counter 0" in e for x in f for e in x["evidence"]), f
    # listening only, one node's frame back to back: nobody acknowledges it
    s = snap(settings={"actual": {"listen_only": True}},
             rates={"load_percent": 100.0})
    f = run(s, ids=[dict(ids_row("321", count=16000, period=0.51), data="aabbccddeeff0011")])
    ru = next(x for x in f if x["code"] == "repeats-unacked")
    assert ru["evidence"] == ["321: every 0.51 ms (1961 per second), data aabbccddeeff0011."], ru
    s = snap(settings={"actual": {"listen_only": False}})
    assert "repeats-unacked" not in codes(run(s, ids=[ids_row("321", count=16000,
                                                                period=0.51)]))
    # a CANlib channel in bus-off is no interface that is down (no ip link advice)
    f = run(snap(adapter={"name": "Kvaser Leaf v3 #0 (Channel 0)"},
                 link={"state": "bus-off", "up": False, "tec": None, "rec": None}))
    assert "interface-down" not in codes(f) and "bus-off" in codes(f), codes(f)
    # error frames only for a while (a bit rate that differed), valid frames before and after
    hist = [(940.0 + i, snap(totals={"rx": 300 + (0 if 10 <= i <= 50 else i),
                                     "errors": 64 * min(max(i - 10, 0), 40)}))
            for i in range(61)]
    f = run(snap(totals={"rx": 360, "errors": 2560}), history=hist)
    be = next(x for x in f if x["code"] == "bus-errors")
    assert "for 40 s only error frames came" in be["explanation"], be
    f = run(snap(totals={"rx": 1000, "errors": 50}))
    assert "something is marginal" in f[0]["explanation"], "errors spread out: marginal"
    # CANlib tells its error frames in bursts: seconds without a new one inside the stretch
    burst = [(940.0 + i, snap(totals={"rx": 900 + (min(i, 45)),
                                      "errors": 100 * ((i - 45) // 3) if i > 45 else 0}))
             for i in range(61)]
    assert diag._errors_only_s([diag.Sample.of(h, t) for t, h in burst]) == 13.0
    # a bus-off loop 90 to 60 s ago, a clean last minute: the fault leaves a trace
    earlier = [diag.Sample.of(snap(totals={"rx": 100 + (0 if i >= 10 else i), "errors": 300 * i,
                                           "error_classes": {"bus-off": 9 * i}}), 850.0 + i)
               for i in range(41)]
    clean = [diag.Sample.of(snap(totals={"rx": 100 + i, "errors": 12000,
                                         "error_classes": {"bus-off": 360}}), 890.0 + 2 * i)
             for i in range(56)]
    inp = diag.DiagInput(snap(totals={"rx": 210, "errors": 12000}), [ids_row("100")], [],
                         clean, {}, None, 1000.0, earlier=earlier)
    f = diag.analyse(inp)
    et = next(x for x in f if x["code"] == "earlier-trouble")
    assert et["severity"] == "info" and et["evidence"][:2] == ["360 bus-offs.",
                                                                "12000 error frames."], et
    assert "For 30 s only error frames came" in et["evidence"][2], et
    assert et["evidence"][-1] == "The last error came 110 s ago.", et
    inp.history = [diag.Sample.of(snap(totals={"rx": 100, "errors": 12000 + 50 * i}), 950.0 + i)
                   for i in range(51)]
    assert "earlier-trouble" not in codes(diag.analyse(inp)), "trouble now: no 'earlier'"
    # a classic adapter that takes part, error frames between valid classic frames: no
    # sign of CAN FD (a node at another bit rate on a classic bench makes the same)
    s = snap(totals={"rx": 1000, "errors": 30})
    f = run(s)
    assert codes(f) == ["bus-errors"], codes(f)
    # ... with one: CAN FD wanted, CAN FD frames seen, error frames at the FDF bit
    fdf = error_frame(CAN_ERR_PROT, prot=CAN_ERR_PROT_FORM, loc=CAN_ERR_PROT_LOC_RES0)
    for kw, sign in (({"s": snap(totals={"rx": 1000, "errors": 30},
                                 settings={"wanted": {"fd": True}})}, "CAN FD is wanted"),
                     ({"ids": [ids_row("100"), ids_row("18DA00F1x", fd=True)]},
                      "A CAN FD frame was seen on this bus: 18DA00F1x."),
                     ({"errors": [Frame(i, 0, 0, fdf[0], 0, 8, fdf[1], 0) for i in range(3)]},
                      "3 error frames report a form error at a reserved bit")):
        f = run(kw.pop("s", s), **kw)
        found = next((x for x in f if x["code"] == "classic-adapter-on-fd-bus"), None)
        assert found is not None and any(e.startswith(sign) for e in found["evidence"]), \
            (sign, f)
    s = snap(totals={"rx": 1000, "errors": 30}, settings={"wanted": {"fd": True},
                                                          "actual": {"listen_only": True}})
    assert "classic-adapter-on-fd-bus" not in codes(run(s)), "a listening adapter"
    # CAN FD on, the stuck frame is CAN FD, classic frames from others arrive
    s = snap(settings={"actual": {"fd": True}, "wanted": {"fd": True}},
             tx={"stuck": True, "stuck_since": 999.0, "stuck_frame": {"id": "123", "fd": True}})
    f = run(s, ids=[ids_row("100", count=50)])
    assert codes(f)[0] == "fd-frames-destroyed" and "tx-stuck" not in codes(f), codes(f)
    print("rules: bus errors, error passive (receive / lone transmitter), a classic adapter "
          "on a CAN FD bus, CAN FD frames destroyed  OK")


def test_loss_load_ids_settings():
    h0 = snap(totals={"dropped": 0}, link={"detail": {"rx_over_errors": 0}})
    h1 = snap(totals={"dropped": 50}, link={"detail": {"rx_over_errors": 3, "rcvbuf": 425984}},
              sessions=[{"id": 4, "kind": "web", "user": "ann", "peer": "10.0.0.2:5000",
                         "rx_lost": 120}])
    f = run(h1, history=[(990.0, h0), (1000.0, h1)])
    assert {"rx-loss-host", "rx-loss-adapter", "rx-loss-client"} <= set(codes(f)), codes(f)
    host = next(x for x in f if x["code"] == "rx-loss-host")
    assert host["data"]["dropped"] == 50 and any("425984" in e for e in host["evidence"])
    client = next(x for x in f if x["code"] == "rx-loss-client")
    assert "ann" in client["evidence"][0] and "120" in client["evidence"][0]
    # bus load
    ids = [ids_row("100", period=1.0), ids_row("200", period=10.0)]
    f = run(snap(rates={"load_percent": 75.0}), ids=ids)
    load = next(x for x in f if x["code"] == "bus-load-high")
    assert load["severity"] == "warning" and "100 (1000/s)" in load["evidence"][1], load
    assert next(x for x in run(snap(rates={"load_percent": 95.0}), ids=ids)
                if x["code"] == "bus-load-high")["severity"] == "error"
    # identifiers that stopped: one node (together), the whole bus
    ids = [ids_row("100", timeout=True, age_ms=2000), ids_row("101", timeout=True, age_ms=2010),
           ids_row("300")]
    f = run(snap(), ids=ids)
    silent = next(x for x in f if x["code"] == "ids-silent")
    assert silent["data"]["ids"] == ["100", "101"] and "same time" in silent["explanation"]
    ids = [ids_row("100", timeout=True, age_ms=2000), ids_row("300", timeout=True, age_ms=9000)]
    f = run(snap(rates={"rx_fps": 0.0}), ids=ids)
    assert "whole bus" in next(x for x in f if x["code"] == "ids-silent")["explanation"]
    # identifiers that come and go (an observer saw them)
    obs = diag.BusObserver()
    for i, flag in enumerate([False, True, False, True, False, True, False]):
        obs.sample(snap(), [ids_row("120", timeout=flag)], now=900.0 + i)
    assert obs.returns == {0x120: 3}
    assert "node-vanishes" in codes(run(snap(), returns=obs.returns))
    own = diag.BusObserver()          # this adapter's own frames pause with it (bus-off)
    for i, flag in enumerate([False, True, False, True, False]):
        own.sample(snap(), [ids_row("321", timeout=flag, tx=100)], now=900.0 + i)
    assert own.returns == {} and not own.silent_since, own.returns
    # settings that differ: CANlib's init access, the missing helper
    s = snap(settings={"differs": True, "actual": {"bitrate": 250000}},
             link={"detail": {"init_access": False, "warnings": ["The channel runs at 250000"]}})
    f = next(x for x in run(s) if x["code"] == "settings-differ")
    assert "init access" in f["explanation"] and "The channel runs at 250000" in f["evidence"]
    assert "Wanted: 500000 bit/s @ 87.5 %." in f["evidence"], f["evidence"]
    s = snap(settings={"differs": True, "warning": "wanted 500000 / adapter has 250000: needs "
                                                   "the ser2netweb helper"})
    f = next(x for x in run(s) if x["code"] == "settings-differ")
    assert "CAP_NET_ADMIN" in f["explanation"], f
    s["settings"]["manage"] = False
    assert "settings-differ" not in codes(run(s))
    # berr-reporting off with counters up
    s = snap(settings={"actual": {"berr_reporting": False}}, link={"tec": 40},
             totals={"errors": 0})
    assert "berr-reporting-off" in codes(run(s))
    # a test mode: loopback (off the bus), presume-ack; none: nothing to say
    f = next(x for x in run(snap(settings={"actual": {"loopback": True, "presume_ack": True}}))
             if x["code"] == "test-modes")
    assert f["data"]["modes"] == ["loopback", "presume-ack"] and "loopback mode" in \
        f["explanation"] and f["severity"] == "info", f
    f = next(x for x in run(snap(settings={"actual": {"presume_ack": True}}))
             if x["code"] == "test-modes")
    assert "presumes acknowledgement" in f["explanation"], f
    assert "test-modes" not in codes(run(snap()))
    print("rules: loss (computer, adapter, a client), bus load, identifiers that stop or "
          "come and go, settings that differ (init access, helper), berr-reporting, the "
          "test modes  OK")


def test_states_info_and_language():
    f = run(snap())
    assert codes(f) == ["acks-every-frame"] and f[0]["severity"] == "info", codes(f)
    lo = snap(settings={"actual": {"listen_only": True}})
    assert run(lo) == []
    many = [ids_row(f"{i:03X}") for i in range(40)]
    assert run(snap(), ids=many) == []        # not a bench: no "works only with" hint
    health = {"findings": [diag.finding("kernel-too-old", "error", "t", "e")]}
    f = run(snap(state="adapter-missing", error="There is no network interface can0."),
            health=health)
    assert codes(f) == ["adapter-missing", "kernel-too-old"], codes(f)
    assert f[0]["evidence"] == ["There is no network interface can0."]
    # an adapter that is there but could not be opened, one that is lent out on purpose
    f = run(snap(state="error", error="eth0 is no CAN interface."))
    assert f[0]["title"] == "The adapter could not be opened" and not any(
        "Plug the adapter in" in t for t in f[0]["suggestions"]), f
    f = run(snap(state="lent", lend={"lease": {"user": "ann", "client": "10.0.0.7",
                                              "until_text": "14:30"}}))
    assert codes(f) == ["adapter-lent"] and f[0]["severity"] == "info", f
    assert f[0]["evidence"] == ["Lent to ann (10.0.0.7) until 14:30."] and not f[0]["suggestions"]
    # a running bus: the computer's findings come last, for information (the header shows
    # the first error or warning)
    f = run(snap(rates={"load_percent": 75.0}), health=health)
    assert codes(f)[0] == "bus-load-high" and codes(f)[-1] == "kernel-too-old", codes(f)
    assert f[-1]["severity"] == "info" and health["findings"][0]["severity"] == "error", f[-1]
    f = run(snap(link={"up": False}))
    assert codes(f) == ["interface-down"] and "ip link set can0 up" in f[0]["suggestions"][-1]
    assert codes(run(snap(state="stopped"))) == ["not-running"]
    # worst first
    s = snap(rates={"load_percent": 75.0}, totals={"dropped": 5},
             link={"state": "bus-off", "tec": 256})
    sev = [x["severity"] for x in run(s)]
    assert sev == sorted(sev, key=lambda x: diag.SEVERITIES.index(x)), sev
    # Turkish, in the language of the request
    tok = i18n.set_language("tr")
    try:
        tr = run(snap(link={"state": "error-passive", "tec": 128}, totals={"rx": 0},
                      tx={"stuck": True, "stuck_since": 999.0, "stuck_frame": {"id": "1"}}))
    finally:
        i18n.reset(tok)
    en = run(snap(link={"state": "error-passive", "tec": 128}, totals={"rx": 0},
                  tx={"stuck": True, "stuck_since": 999.0, "stuck_frame": {"id": "1"}}))
    assert tr[0]["code"] == en[0]["code"] == "no-ack"
    catalog = json.load(open(os.path.join(os.path.dirname(__file__), "..", "..", "ser2netweb",
                                          "locale", "tr.json"), encoding="utf-8"))
    assert tr[0]["title"] == catalog[en[0]["title"]] != en[0]["title"], tr[0]["title"]
    assert all(s in catalog.values() for s in tr[0]["suggestions"][:2])
    print("rules: a healthy bench (the ACK hint only on a bench), adapter missing with the "
          "health findings, interface down, stopped; worst first; Turkish texts  OK")


def _confirming(sent, rx=0, errors=0, classes=None, **over):
    """A bus that takes part, whose adapter confirms its frames."""
    return snap(totals={"rx": rx, "tx": sent, "errors": errors, "error_classes": classes or {}},
                **_merge({"tx": {"confirms": True}, "rates": {"rx_fps": 0.0}}, over))


def test_own_frames_are_valid_frames():
    """Every frame of the only sender is acknowledged; an error frame now and then."""
    hist = [(940.0 + i, _confirming(100 * i, errors=i // 2)) for i in range(61)]
    now = _confirming(6000, errors=30, rates={"err_fps": 1.0})
    assert "bitrate-mismatch" not in codes(run(now, history=hist)), codes(run(now, history=hist))
    hist = [(940.0 + i, _confirming(10 * i, errors=i // 2)) for i in range(61)]
    f = run(_confirming(600, errors=30, rates={"err_fps": 1.0}), history=hist)
    assert codes(f)[0] == "bus-errors", codes(f)
    assert f[0]["evidence"] == ["30 error frames and 600 valid frames in the last 60 seconds."]
    assert "something is marginal" in f[0]["explanation"], f[0]
    # one that waits a moment meanwhile is no sign of a missing node
    waiting = {"stuck": True, "stuck_since": 1000.0, "stuck_frame": {"id": "100"}}
    f = run(_confirming(600, errors=30, tx=waiting), history=hist)
    assert "no-ack" not in codes(f), codes(f)
    # ... the node that acknowledged is gone for 5 s: it is
    hist = [(940.0 + i, _confirming(10 * min(i, 55))) for i in range(61)]
    f = run(_confirming(550, tx=waiting), history=hist)
    assert codes(f)[0] == "no-ack", codes(f)
    # frames that count as sent without an acknowledgement prove nothing
    for over in ({"tx": {"confirms": False}}, {"settings": {"actual": {"presume_ack": True}}}):
        hist = [(940.0 + i, _confirming(10 * i, errors=i // 2, **over)) for i in range(61)]
        f = run(_confirming(600, errors=30, **over), history=hist)
        assert "bitrate-mismatch" in codes(f), (over, codes(f))
    print("rules: own acknowledged frames are valid frames (bus errors, no other bit rate, "
          "no missing node)  OK")


def test_state_changes_are_no_bus_errors():
    lo = {"settings": {"actual": {"listen_only": True}}}
    start = {"controller": 1, "restarted": 1}
    f = run(snap(totals={"rx": 0, "errors": 1, "error_classes": start}, **lo))
    assert f == [], codes(f)
    f = run(snap(totals={"rx": 0, "errors": 12, "error_classes": {"controller": 12}}))
    assert "bitrate-mismatch" not in codes(f), codes(f)
    f = run(snap(totals={"rx": 0, "errors": 2, "error_classes": {**start, "bus-error": 1}}, **lo))
    assert codes(f) == ["no-valid-frames"] and f[0]["evidence"][0].startswith("1 error frame "), f
    # bus error reporting off: only the change to error passive is told, and counts
    f = run(snap(totals={"rx": 0, "errors": 2, "error_classes": {"controller": 2}},
                 link={"state": "error-passive", "rec": 128}))
    assert codes(f)[0] == "bitrate-mismatch", codes(f)
    print("rules: error frames that only tell a change of the state are no bus errors  OK")


def test_repeats_or_a_short_cycle():
    def look(*rows, bitrate=1_000_000):
        s = snap(settings={"wanted": {"bitrate": bitrate},
                           "actual": {"bitrate": bitrate, "listen_only": True}})
        return codes(run(s, ids=[dict(r, len=8) for r in rows]))

    cyclic = ids_row("181", count=5000, period=1.0)
    assert look(cyclic, ids_row("281")) == [], "a 1 ms cycle on a healthy bus"
    assert look(cyclic) == [], "a 1 ms cycle takes 13 % of 1 Mbit/s: not back to back"
    back = ids_row("181", count=5000, period=0.15)
    assert look(back) == ["repeats-unacked"]
    assert look(back, ids_row("281")) == [], "another node sends: it would acknowledge"
    assert look(back, ids_row("281", age_ms=5000.0)) == ["repeats-unacked"]
    assert look(ids_row("181", count=5000, period=4.3), bitrate=33_333) == [
        "repeats-unacked"], "a slow bus: one frame takes 4 ms"
    print("rules: a frame back to back by its own length on the bus, no short cycle  OK")


def test_old_trouble_goes():
    # an overrun of the driver from before the window; one within it
    def over(n):
        return snap(link={"detail": {"rx_over_errors": n}})

    f = run(over(3), history=[(940.0 + i, over(3)) for i in range(61)])
    assert "rx-loss-adapter" not in codes(f), codes(f)
    f = run(over(5), history=[(940.0 + i, over(3 if i < 30 else 5)) for i in range(61)])
    item = next(x for x in f if x["code"] == "rx-loss-adapter")
    assert item["evidence"] == ["The driver counted 2 receive overruns in the last 60 seconds."]
    # a client that lost frames once, and one that loses some now
    def lost(n):
        return snap(sessions=[{"id": 4, "kind": "web", "user": "ann", "peer": "", "rx_lost": n}])

    f = run(lost(120), history=[(940.0 + i, lost(120)) for i in range(61)])
    assert "rx-loss-client" not in codes(f), codes(f)
    f = run(lost(125), history=[(940.0 + i, lost(120 if i < 30 else 125)) for i in range(61)])
    assert next(x for x in f if x["code"] == "rx-loss-client")["evidence"] == [
        "web ann (-): 5 frames dropped."], f
    # identifiers that came back twice, an hour later
    obs = diag.BusObserver()
    for i, flag in enumerate([False, True, False, True, False]):
        obs.sample(snap(), [ids_row("120", timeout=flag)], now=900.0 + i)
    assert obs.returns == {0x120: 2}
    obs.sample(snap(), [ids_row("120")], now=4500.0)
    assert obs.returns == {}, obs.returns
    print("rules: overruns, a client's losses and returns of long ago are not told  OK")


class FakeHub:
    """A hub that answers with what it is given."""

    def __init__(self, s, frames=(), rows=()):
        self.s, self.frames, self.rows = s, list(frames), list(rows)

    def snapshot(self):
        return copy.deepcopy(self.s)

    def ids(self):
        return list(self.rows)

    def recent(self, after, limit):
        return self.frames


def test_old_error_frames():
    can_id, data = error_frame(CAN_ERR_CRTL, ctrl=CAN_ERR_CRTL_RX_OVERFLOW)
    s = snap(ring={"frames": 1, "last_seq": 1})
    for age, told in ((5 * 3600, False), (-3600, False), (10, True)):
        frame = Frame(1, int((time.time() - age) * 1e9), 0, can_id, 0, 8, data, 0)
        assert ("rx-loss-adapter" in codes(diag.diagnose(FakeHub(s, [frame])))) == told, age
    print("the error frames of the last minute only  OK")


def test_overlapping_diagnoses():
    """Many pages ask at once, each from its own thread: the history stays."""
    import threading
    full = {"error_classes": {"bus-off": 2}}         # two bus-offs long ago
    obs = diag.BusObserver()
    for i in range(300):
        obs.sample(snap(since=5.0, totals={"rx": 100 + 10 * i, **full}), now=700.0 + i)
    # the hub read first is stored last
    old, new = (snap(since=5.0, totals={"rx": n, **full}) for n in (3200, 3300))
    obs.sample(new, now=1000.0)
    obs.sample(old, now=1000.01)
    assert len(obs.samples) >= 300 and obs.samples[-1].rx == 3300, len(obs.samples)
    obs.look(new, 60, now=1001.0)
    history, _earlier, _returns = obs.look(old, 60, now=1001.01)
    obs.sample(old, now=1001.02)
    assert len(obs.samples) >= 299 and len(history) > 50, (len(obs.samples), len(history))
    found = codes(run(new, history=[(x.t, new) for x in history]))
    assert "bus-off-loop" not in found, found
    # polls between two samples are not kept: the history is as long as it was
    for i in range(1000):
        obs.look(new, 60, now=1001.02 + i / 2000)
    assert obs.samples[0].t < 710, obs.samples[0].t
    # a hub that started afresh is a new history
    obs.sample(snap(since=1002.0, totals={"rx": 1}), now=1003.0)
    assert len(obs.samples) == 1
    # from many threads at once
    hub, errors = FakeHub(snap(since=1002.0, totals={"rx": 1})), []

    def ask():
        try:
            for _ in range(300):
                diag.diagnose(hub, obs)
                obs.sample(hub.snapshot(), [ids_row("120")])
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=ask) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not errors, errors[0]
    print("overlapping diagnoses: no history lost, none taken for a hub started afresh  OK")


def test_clock_steps():
    """The history does not follow a step of the system clock."""
    obs = diag.BusObserver()
    real = time.time
    hub = FakeHub(snap(since=5.0, totals={"error_classes": {"bus-off": 3}}))
    obs.sample(snap(since=5.0))                            # a clean start, then a fault ...
    obs.samples[-1].t -= 180.0
    for ago in (170.0, 0.0):                               # ... 170 s ago
        obs.sample(hub.snapshot())
        obs.samples[-1].t -= ago
    try:
        for step in (0, -3600, 3600):
            time.time = lambda step=step: real() + step
            f = diag.diagnose(hub, obs)
            assert "bus-off-loop" not in codes(f), (step, codes(f))
            f = next(x for x in f if x["code"] == "earlier-trouble")
            assert 165 <= f["data"]["ago_s"] <= 180, (step, f["data"])
    finally:
        time.time = real
    print("the system clock set back or forward: the history's times stay  OK")


def test_interface_down():
    """SocketCAN's error for an interface that is down: it is there."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = os.path.join(tmp, "class", "net", "can7")
        _write(os.path.join(folder, "type"), "280\n")
        _write(os.path.join(folder, "flags"), "0x40080\n")
        hub = FakeHub(snap(state="adapter-missing", adapter={"name": "can7"},
                           error="The network interface can7 went down."))
        f = diag.diagnose(hub, sysfs=tmp)
        assert codes(f) == ["interface-down"], codes(f)
        assert "ip link set can7 up type can bitrate 500000" in f[0]["suggestions"][-1], f[0]
        _write(os.path.join(folder, "flags"), "0x40081\n")     # up again: opened in a moment
        assert codes(diag.diagnose(hub, sysfs=tmp)) == ["adapter-missing"]
        hub.s["error"] = "No CAN adapter with serial number 27449 is plugged in."
        _write(os.path.join(folder, "flags"), "0x40080\n")     # (another adapter's can7)
        assert codes(diag.diagnose(hub, sysfs=tmp)) == ["adapter-missing"]
    print("an interface that is there but down: how to set it up, not 'plug it in'  OK")


def test_settings_that_differ_by_name():
    s = snap(settings={"differs": True, "actual": {"berr_reporting": False, "restart_ms": 0,
                                                   "sample_point": 0.8}})
    f = next(x for x in run(s) if x["code"] == "settings-differ")
    assert [e for e in f["evidence"] if e.startswith("Differs")] == [
        "Differs: sample-point (wanted 87.5 %, the adapter has 80.0 %).",
        "Differs: restart-ms (wanted 100, the adapter has 0).",
        "Differs: berr-reporting (wanted on, the adapter has off)."], f["evidence"]
    print("settings that differ: named, with both values  OK")


# ---------------------------------------------------------------------------- on the sim
RATE = 125000


def _hub(name, rate=RATE, **bus):
    d = {"name": name, "adapter": {"backend": "sim", "channel": name},
         "bus": {"bitrate": rate, "listen_only": False, "berr_reporting": True,
                 "restart_ms": 50, **bus},
         "tx": {"enabled": True, "stuck_ms": 100}}
    hub = CanHub(CanBusConfig.from_dict(d), log=LOG)
    hub.reopen_s = 0.1
    hub.start()
    deadline = time.monotonic() + 5
    while hub.state != "running":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return hub


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def test_on_the_simulated_bus():
    # a lone transmitter: nobody acknowledges
    name = "diag-lone"
    hub = _hub(name)
    s = hub.open_session("api", "ann", "operator", "", True, CollectSink())
    hub.submit(s, [TxRequest(1, 0x123, 0, 1, b"\x01", 0, 0)])
    assert _wait(lambda: hub.snapshot()["tx"]["stuck"], 5)
    obs = diag.BusObserver()
    f = diag.diagnose(hub, obs)
    assert codes(f)[0] == "no-ack", f
    hub.stop()
    SimBus.discard(name)
    # a node at another bit rate sends: errors, REC at 128, nothing valid
    name = "diag-rate"
    hub = _hub(name)
    other = SimNode(name, "dut", 2 * RATE, restart_ms=20)
    obs = diag.BusObserver()
    diag.diagnose(hub, obs)
    for _i in range(30):
        try:
            other.send(0x100, b"\x01\x02")
        except Exception:
            pass
        time.sleep(0.01)
    assert _wait(lambda: (hub.link().rec or 0) >= 96, 5), hub.link()
    time.sleep(1.1)
    f = diag.diagnose(hub, obs)
    assert codes(f)[0] == "bitrate-mismatch", (codes(f), hub.snapshot()["totals"])
    hub.stop()
    other.close()
    SimBus.discard(name)
    # this adapter at another bit rate than an active node: bus-off again and again
    name = "diag-busoff"
    hub = _hub(name, rate=2 * RATE)
    acker = SimNode(name, "peer", RATE)
    s = hub.open_session("api", "ann", "operator", "", True, CollectSink())
    obs = diag.BusObserver()
    diag.diagnose(hub, obs)
    hub.submit(s, [TxRequest(i, 0x200, 0, 1, b"\x02", 0, 5_000_000_000) for i in range(50)])
    assert _wait(lambda: (hub.snapshot()["link"]["restarts"] or 0) >= 3, 5), hub.snapshot()["link"]
    f = diag.diagnose(hub, obs)
    assert codes(f)[0] == "bus-off-loop", codes(f)
    hub.stop()
    acker.close()
    SimBus.discard(name)
    # a classic bench: a node at another bit rate among valid frames is no CAN FD bus...
    for name, dut in (("diag-classic", {"bitrate": 2 * RATE}),
                      ("diag-fd", {"bitrate": RATE, "fd": True, "data_bitrate": 4 * RATE})):
        hub = _hub(name)
        peer = SimNode(name, "peer", RATE)
        # (its frame fails until it is bus-off, where it stays a while: the peer's frames
        # get through meanwhile, as on a bench whose odd node keeps going bus-off)
        other = SimNode(name, "dut", restart_ms=5000, **dut)
        obs = diag.BusObserver()
        diag.diagnose(hub, obs)
        if dut.get("fd"):
            other.send(0x200, b"\x02" * 12, flags=F_FD | F_BRS)
        else:
            other.send(0x200, b"\x02")
        assert _wait(lambda: hub.snapshot()["totals"]["errors"] >= 10, 10), \
            hub.snapshot()["totals"]
        assert _wait(lambda: other.state == "bus-off", 10), (name, other.state)
        for i in range(30):
            peer.send(0x100 + i % 4, b"\x01")
        assert _wait(lambda: hub.snapshot()["totals"]["rx"] >= 30, 10), hub.snapshot()["totals"]
        f = diag.diagnose(hub, obs)
        assert "bus-errors" in codes(f), (name, codes(f))
        # ...a node that sends CAN FD frames is: this classic adapter destroys them
        assert ("classic-adapter-on-fd-bus" in codes(f)) == bool(dut.get("fd")), (name, codes(f))
        hub.stop()
        peer.close()
        other.close()
        SimBus.discard(name)
    # this adapter is the only sender, every frame acknowledged, the cable is marginal
    name = "diag-marginal"
    hub = _hub(name)
    dut = SimNode(name, "dut", RATE)
    s = hub.open_session("api", "ann", "operator", "", True, CollectSink())
    obs = diag.BusObserver()
    diag.diagnose(hub, obs)
    for i in range(12):
        sent = hub.snapshot()["totals"]["tx"]
        assert set(hub.submit(s, [TxRequest(i, 0x200, 0, 1, b"\x02", 0, 0)] * 5)) == {"queued"}
        assert _wait(lambda n=sent: hub.snapshot()["totals"]["tx"] >= n + 5, 5)
        SimBus.get(name).inject_error(1)
    assert _wait(lambda: hub.snapshot()["totals"]["errors"] >= 8, 5), hub.snapshot()["totals"]
    f = diag.diagnose(hub, obs)
    assert "bus-errors" in codes(f) and "bitrate-mismatch" not in codes(f), codes(f)
    hub.stop()
    dut.close()
    SimBus.discard(name)
    print("on the simulated bus: a lone transmitter (no ACK), a node at another bit rate, "
          "this adapter bus-off over and over; a classic bench with a node at another bit "
          "rate is no CAN FD bus, one with a CAN FD node is; the only sender on a marginal "
          "cable has bus errors  OK")


# ---------------------------------------------------------------------------- health
def _write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def _leaf(sysfs, path="1-2", netdev="", driver="", device_driver=""):
    dev = os.path.join(sysfs, "bus", "usb", "devices", path)
    for name, value in (("idVendor", "0bfd"), ("idProduct", "0117"), ("product", "Leaf v3"),
                        ("serial", "12345"), ("bcdDevice", "0102")):
        _write(os.path.join(dev, name), value + "\n")
    intf = dev + ":1.0"
    os.makedirs(intf, exist_ok=True)
    if netdev:
        os.makedirs(os.path.join(intf, "net", netdev))
    if driver:
        target = os.path.join(sysfs, "bus", "usb", "drivers", driver)
        os.makedirs(target, exist_ok=True)
        os.symlink(target, os.path.join(intf, "driver"))
    if device_driver:
        target = os.path.join(sysfs, "bus", "usb", "drivers", device_driver)
        os.makedirs(target, exist_ok=True)
        os.symlink(target, os.path.join(dev, "driver"))


def _report(tmp, release, **kw):
    kw.setdefault("af_can", lambda: (True, ""))
    kw.setdefault("helper", lambda: True)
    kw.setdefault("net_admin", lambda: False)
    kw.setdefault("python_can", lambda: {"available": False, "problem": "not installed"})
    return diag.health_report(sysfs=os.path.join(tmp, "sys"),
                              modules_dir=os.path.join(tmp, "modules"),
                              modprobe_dirs=(os.path.join(tmp, "modprobe.d"),),
                              release=release, plat="linux", adapters=lambda: [], **kw)


def test_health_report():
    if os.name == "nt":
        # (a made-up /sys needs the names Linux gives USB interfaces, "1-2:1.0", and
        # symbolic links: Windows allows neither colons in names nor links by default)
        print("SKIP the health report on a made-up Linux /sys: not on Windows (checked on "
              "the Linux legs)")
    else:
        _linux_health_report()
    r = diag.health_report(plat="win32", python_can=lambda: {"available": False,
                                                             "problem": "No module named 'can'"})
    assert codes(r["findings"]) == ["python-can-missing"] and "kernel" not in r
    assert diag.health_lines(r)[0] == "CAN: win32, python-can missing", diag.health_lines(r)
    r = diag.health_report(plat="win32", python_can=lambda: {"available": True})
    assert diag.health_lines(r) == ["CAN: win32, python-can available"], "a line all the same"
    # this computer, as it is (no socket opened, no helper asked)
    r = diag.health_report(af_can=lambda: (True, ""), helper=lambda: False)
    json.dumps(r)
    assert diag.kernel_version("6.8.0-45-generic") == (6, 8, 0) and diag.kernel_version("x") == ()
    print("health report: Leaf v3 on Linux 6.8, kvaser_usb missing, linuxcan blacklist and "
          "drivers, CAN sockets refused, no helper, an old kernel, Windows without "
          "python-can, the log lines  OK")


def _linux_health_report():
    with tempfile.TemporaryDirectory() as tmp:
        sysfs = os.path.join(tmp, "sys")
        _write(os.path.join(tmp, "modules", "6.8.0-45-generic", "modules.dep"),
               "kernel/drivers/net/can/usb/kvaser_usb/kvaser_usb.ko.zst: kernel/drivers/net/can/dev/can-dev.ko.zst\n"
               "kernel/net/can/can-raw.ko.zst: kernel/net/can/can.ko.zst\n")
        _write(os.path.join(tmp, "modules", "7.0.0-38-generic", "modules.dep"),
               "kernel/net/can/can-raw.ko.zst: kernel/net/can/can.ko.zst\n")
        _leaf(sysfs)
        r = _report(tmp, "6.8.0-45-generic")
        json.dumps(r)
        assert r["kernel"]["version"] == [6, 8, 0] and r["usb"][0]["name"] == "Kvaser Leaf v3"
        assert r["modules"]["kvaser_usb"]["available"] and r["modules"]["can_dev"]["available"]
        assert codes(r["findings"]) == ["kernel-too-old"], codes(r["findings"])
        assert "6.9" in r["findings"][0]["explanation"]
        # a newer kernel without kvaser_usb: the module is missing
        r = _report(tmp, "7.0.0-38-generic")
        assert codes(r["findings"]) == ["module-missing"], codes(r["findings"])
        # lent out: usbip-host has the device (no interface, on purpose), no finding
        with tempfile.TemporaryDirectory() as lent:
            _write(os.path.join(lent, "modules", "7.0.0-38-generic", "modules.dep"),
                   "kernel/drivers/net/can/usb/kvaser_usb/kvaser_usb.ko.zst: x\n")
            _leaf(os.path.join(lent, "sys"), device_driver="usbip-host")
            rl = _report(lent, "7.0.0-38-generic")
            assert rl["usb"][0]["lent"] and codes(rl["findings"]) == [], codes(rl["findings"])
            assert any("1-2: lent out over USB/IP" in ln for ln in diag.health_lines(rl)), \
                diag.health_lines(rl)
        assert "linux-modules-extra-7.0.0-38-generic" in r["findings"][0]["suggestions"][0]
        # linuxcan: its blacklist line and its drivers
        _write(os.path.join(tmp, "modprobe.d", "kvaser.conf"),
               "# Kvaser\nblacklist kvaser_usb  # CANlib owns it\n")
        os.makedirs(os.path.join(sysfs, "module", "mhydra"))
        r = _report(tmp, "7.0.0-38-generic")
        assert codes(r["findings"]) == ["module-blacklisted", "linuxcan-driver"], codes(
            r["findings"])
        assert r["blacklist"][0]["line"] == 2 and r["linuxcan"]["loaded"] == ["mhydra"]
        assert "kvaser.conf, line 2" in r["findings"][0]["evidence"][0]
        # all well: the adapter has its interface; no helper, no privilege; sockets refused
        os.remove(os.path.join(tmp, "modprobe.d", "kvaser.conf"))
        os.rmdir(os.path.join(sysfs, "module", "mhydra"))
        _leaf(sysfs, "1-3", netdev="can0", driver="kvaser_usb")
        os.makedirs(os.path.join(sysfs, "module", "kvaser_usb"))
        r = _report(tmp, "7.0.0-38-generic", helper=lambda: False,
                    af_can=lambda: (False, "EAFNOSUPPORT"))
        dev = next(d for d in r["usb"] if d["path"] == "1-3")
        assert dev["interfaces"] == ["can0"] and dev["drivers"] == ["kvaser_usb"], dev
        assert r["modules"]["kvaser_usb"]["loaded"]
        assert set(codes(r["findings"])) == {"af-can-blocked", "module-missing", "no-helper"}, \
            codes(r["findings"])      # (module-missing: the other Leaf, 1-2, has no driver)
        lines = diag.health_lines(r)
        assert lines[0].startswith("CAN: Linux 7.0.0-38-generic, kvaser_usb loaded, helper no")
        assert any("1-3: can0" in ln for ln in lines), lines
        # an old kernel with no Leaf plugged in: a hint only
        r = diag.health_report(sysfs=os.path.join(tmp, "empty"), modules_dir=tmp,
                               modprobe_dirs=(), release="6.1.0", plat="linux",
                               adapters=lambda: [], af_can=lambda: (True, ""),
                               helper=lambda: True, python_can=lambda: {"available": True})
        assert codes(r["findings"]) == ["kernel-old-for-leaf-v3"], codes(r["findings"])
        # the service can't read /lib/modules: not known, not "missing"
        assert r["modules"]["kvaser_usb"]["available"] is None, r["modules"]["kvaser_usb"]
        assert "missing" not in diag.health_lines(r)[0], diag.health_lines(r)[0]


def main():
    logging.basicConfig(level=logging.ERROR)
    test_ack_and_bit_rate()
    test_bus_off_and_stuck()
    test_trusted_counters()
    test_errors_passive_and_fd()
    test_loss_load_ids_settings()
    test_states_info_and_language()
    test_own_frames_are_valid_frames()
    test_state_changes_are_no_bus_errors()
    test_repeats_or_a_short_cycle()
    test_old_trouble_goes()
    test_old_error_frames()
    test_overlapping_diagnoses()
    test_clock_steps()
    test_interface_down()
    test_settings_that_differ_by_name()
    test_on_the_simulated_bus()
    test_health_report()
    print("\nPASS: CAN diagnosis")


if __name__ == "__main__":
    main()
