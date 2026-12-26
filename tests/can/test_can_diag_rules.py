"""The CAN diagnosis rules (ser2netweb/can/diag.py) where they hold back or take their
rarer branches, and the probes of the health report.

Rules on plain data: the observer forgets a hub that started afresh and samples older
than keep_s; a controller receive overflow in the error frames (rx-loss-adapter, with
no driver overruns); settings that differ for no known reason, the wanted ones with CAN FD
and listen-only, the adapter's unknown ("?"); a missing adapter without a health report
(the tip to run one); no-ack held back behind bus-off; bit/form errors as evidence for a
listening adapter; few errors, no trend: no bit-rate mismatch; a stuck CAN FD frame
without classic traffic is a stuck transmit path, not destroyed CAN FD frames; a low error
ratio is no "bus errors"; one identifier that stopped among others that go on; earlier
trouble by the driver's own bus-off count, and none when the earlier minutes were clean.

Health probes: an unreadable modprobe .conf is skipped, a file is read once and hides those
of its name in later folders; CapEff missing or garbled means no
CAP_NET_ADMIN; a helper whose probe raises is "not available"; CAN sockets refused give the
errno's name (not Linux: "not Linux"); a python-can backend that can't be imported is
"not available" with the reason; a socketcan listing that raises is reported as
interfaces_error.

Pure Python, plain data. Run: python3 tests/can/test_can_diag_rules.py
"""
import copy
import errno
import json
import os
import socket
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb.can import diag, helperclient
from ser2netweb.can.errors import (CAN_ERR_CRTL, CAN_ERR_CRTL_RX_OVERFLOW, CAN_ERR_PROT,
                                   CAN_ERR_PROT_BIT, error_frame)
from ser2netweb.can.frame import Frame

SETTINGS = {"bitrate": 500000, "sample_point": 0.875, "sjw": 1, "fd": False,
            "data_bitrate": 2000000, "listen_only": False, "one_shot": False,
            "restart_ms": 100, "berr_reporting": True}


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


def _err(classes, **kw):
    can_id, data = error_frame(classes, **kw)
    return Frame(1, 0, 0, can_id, 0, len(data), data, 0)


def run(s, ids=None, errors=None, health=None, earlier=None, now=1000.0):
    return diag.analyse(diag.DiagInput(s, ids if ids is not None else [ids_row("100")],
                                       errors or [], [], {}, health, now,
                                       earlier=earlier or []))


def codes(findings):
    return [f["code"] for f in findings]


def by_code(findings, code):
    return next(f for f in findings if f["code"] == code)


def test_observer_restart_and_age():
    obs = diag.BusObserver(keep_s=10.0)
    obs.sample(snap(totals={"rx": 100, "errors": 5}), now=1.0)
    obs.sample(snap(totals={"rx": 150, "errors": 5}), now=2.0)
    assert [s.rx for s in obs.samples] == [100, 150]
    obs.sample(snap(totals={"rx": 3, "errors": 0}), now=3.0)     # the hub started afresh
    assert [s.rx for s in obs.samples] == [3], obs.samples
    obs.sample(snap(totals={"rx": 10}), now=8.0)
    obs.sample(snap(totals={"rx": 20}), now=14.0)                # 3.0 is older than 10 s
    assert [s.t for s in obs.samples] == [8.0, 14.0], obs.samples
    assert [s.t for s in obs.window(7.0, now=14.0)] == [8.0, 14.0]
    assert [s.t for s in obs.window(5.0, now=14.0)] == [14.0]
    print("observer: a hub that started afresh is a new history; old samples go  OK")


def test_rx_overflow_and_settings_differ():
    s = snap()
    f = run(s, errors=[_err(CAN_ERR_CRTL, ctrl=CAN_ERR_CRTL_RX_OVERFLOW)] * 2)
    item = by_code(f, "rx-loss-adapter")
    assert item["evidence"] == ["2 error frames report a controller receive overflow."], item
    assert item["data"]["overruns"] == 0
    # settings that differ for no known reason; the adapter's own unknown
    s = snap(settings={"differs": True, "wanted": {"fd": True, "listen_only": True}})
    s["settings"]["actual"] = {}
    item = by_code(run(s), "settings-differ")
    assert item["evidence"][:2] == [
        "Wanted: 500000 bit/s @ 87.5 %, CAN FD 2000000 bit/s, listen only.",
        "The adapter runs: ?."], item["evidence"]
    assert item["explanation"] == "The adapter runs other settings than this bus asks for."
    assert item["suggestions"] == [
        "Apply the settings again, or check what else changes the adapter."]
    json.dumps(item)
    print("rules: a controller receive overflow, settings that differ for no known reason "
          "(CAN FD and listen-only wanted, the adapter's unknown)  OK")


def test_rules_that_hold_back():
    # a missing adapter and no health report: the tip to run one
    f = run(snap(state="adapter-missing", error="no such device can0"))
    assert codes(f) == ["adapter-missing"] and f[0]["evidence"] == ["no such device can0"]
    assert any("Run the health report" in t for t in f[0]["suggestions"]), f[0]
    # bus-off first: no "nobody acknowledges" on top of it
    s = snap(link={"state": "bus-off", "tec": 256}, totals={"rx": 0},
             tx={"stuck": True, "stuck_since": 990.0, "stuck_frame": {"id": "1"}})
    c = codes(run(s))
    assert "bus-off" in c and "no-ack" not in c, c
    # listening only, bit errors among the error frames
    s = snap(settings={"actual": {"listen_only": True}}, totals={"rx": 0, "errors": 3})
    item = by_code(run(s, errors=[_err(CAN_ERR_PROT, prot=CAN_ERR_PROT_BIT)]), "no-valid-frames")
    assert "The error frames report bit, stuff or form errors." in item["evidence"], item
    # a few error frames, no valid ones, nothing rising: no bit-rate mismatch yet
    s = snap(totals={"rx": 0, "errors": 3}, rates={"rx_fps": 0.0})
    assert "bitrate-mismatch" not in codes(run(s)), codes(run(s))
    s = snap(totals={"rx": 0, "errors": 12}, rates={"rx_fps": 0.0})
    assert "bitrate-mismatch" in codes(run(s)), "with 10 or more it is one"
    # a stuck CAN FD frame and no classic traffic: the transmit path, not destroyed frames
    fd = dict(SETTINGS, fd=True)
    s = snap(settings={"actual": fd, "wanted": fd},
             tx={"stuck": True, "stuck_since": 995.0, "stuck_frame": {"id": "123", "fd": True}})
    c = codes(run(s, ids=[ids_row("200", fd=True)]))
    assert "tx-stuck" in c and "fd-frames-destroyed" not in c, c
    c = codes(run(s, ids=[ids_row("200")]))
    assert "fd-frames-destroyed" in c and "tx-stuck" not in c, c
    # errors among many valid frames, below the ratio: no "bus errors"
    s = snap(totals={"rx": 100_000, "errors": 50})
    assert "bus-errors" not in codes(run(s)), codes(run(s))
    s = snap(totals={"rx": 1000, "errors": 50})
    assert "bus-errors" in codes(run(s))
    print("rules held back: health report tip, no-ack behind bus-off, bit errors while "
          "listening, few errors, CAN FD without classic traffic, a low error ratio  OK")


def test_one_identifier_silent():
    ids = [ids_row("100", timeout=True, age_ms=4000.0), ids_row("200"), ids_row("300")]
    item = by_code(run(snap(), ids=ids), "ids-silent")
    assert item["explanation"] == "These identifiers came regularly and stopped.", item
    assert item["data"]["ids"] == ["100"] and "100: every 10 ms before" in item["evidence"][0]
    assert not any("120" in t for t in item["suggestions"]), "no wiring tip"
    print("rules: one identifier stopped while the others go on  OK")


def test_earlier_trouble():
    def sample(t, errors=0, bus_offs=None, rx=100):
        return diag.Sample(t, rx=rx, errors=errors, driver_bus_offs=bus_offs)

    earlier = [sample(800.0, bus_offs=2), sample(850.0, bus_offs=3, errors=1)]
    item = by_code(run(snap(), earlier=earlier), "earlier-trouble")
    assert item["data"]["bus_offs"] == 1 and item["data"]["errors"] == 1, item
    assert item["evidence"][:2] == ["1 bus-off.", "1 error frame."], item["evidence"]
    assert item["data"]["ago_s"] == 150.0, item
    clean = [sample(800.0, bus_offs=3), sample(850.0, bus_offs=3, errors=2, rx=900)]
    assert "earlier-trouble" not in codes(run(snap(), earlier=clean))
    print("rules: earlier trouble by the driver's bus-off count; none for clean minutes  OK")


def test_health_probes():
    with tempfile.TemporaryDirectory() as tmp:
        os.makedirs(os.path.join(tmp, "a-directory.conf"))
        with open(os.path.join(tmp, "can.conf"), "w", encoding="utf-8") as fh:
            fh.write("install can-raw /bin/false\nblacklist other\n")
        found = diag.blacklist_entries((tmp,))
        assert [(os.path.basename(e["file"]), e["line"], e["module"]) for e in found] == [
            ("can.conf", 1, "can_raw")], found
    # one file seen by two paths (/lib is a link to /usr/lib), one that a file of the same
    # name in an earlier folder replaces
    with tempfile.TemporaryDirectory() as tmp:
        etc, usr, lib = (os.path.join(tmp, x) for x in ("etc", "usr", "lib"))
        for folder in (etc, usr, lib):
            os.makedirs(folder)
        for folder in (usr, lib):
            with open(os.path.join(folder, "kvaser.conf"), "w", encoding="utf-8") as fh:
                fh.write("blacklist kvaser_usb\n")
        found = diag.blacklist_entries((etc, usr, lib))
        assert [os.path.dirname(e["file"]) for e in found] == [usr], found
        with open(os.path.join(etc, "kvaser.conf"), "w", encoding="utf-8"):
            pass
        assert diag.blacklist_entries((etc, usr, lib)) == []
    old_read = diag._read
    try:
        for status in ("Name:\tx\nCapEff:\tzz\n", "Name:\tx\nCapEff:\n", "Name:\tx\n"):
            diag._read = lambda path, s=status: s
            if os.name == "nt" or os.geteuid() != 0:
                assert diag._net_admin() is False, status
        diag._read = lambda path: "CapEff:\t0000000000001000\n"
        if os.name != "nt":
            assert diag._net_admin() is True
    finally:
        diag._read = old_read
    old_get = helperclient.get
    try:
        def broken():
            raise OSError("socket refused")
        helperclient.get = broken
        assert diag._helper_available() is False
        helperclient.get = lambda: None
        assert diag._helper_available() is False
    finally:
        helperclient.get = old_get

    # CAN sockets refused (the can_raw module missing, RestrictAddressFamilies): the reason
    if sys.platform == "linux":
        real_socket = socket.socket

        def refused(*args, **kwargs):
            raise OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol")

        socket.socket = refused
        try:
            assert diag._af_can() == (False, "EAFNOSUPPORT")
        finally:
            socket.socket = real_socket
    else:
        assert diag._af_can() == (False, "not Linux")
    # ser2netweb's python-can backend that can't be imported (a package without it)
    if "ser2netweb.can.pythoncan" not in sys.modules:
        sys.modules["ser2netweb.can.pythoncan"] = None
        try:
            pc = diag._python_can()
        finally:
            del sys.modules["ser2netweb.can.pythoncan"]
        assert pc["available"] is False and "pythoncan" in pc["problem"], pc

    def adapters():
        raise OSError("netlink refused")

    with tempfile.TemporaryDirectory() as tmp:
        r = diag.health_report(sysfs=tmp, modules_dir=tmp, modprobe_dirs=(), release="7.0.0",
                               plat="linux", adapters=adapters, af_can=lambda: (True, ""),
                               helper=lambda: True, net_admin=lambda: True,
                               python_can=lambda: {"available": True})
    assert r["interfaces"] == [] and r["interfaces_error"] == "netlink refused", r
    json.dumps(r)
    print("health probes: an unreadable .conf skipped, CapEff garbled or missing, a helper "
          "probe that raises, an interface listing that raises  OK")


def main():
    test_observer_restart_and_age()
    test_rx_overflow_and_settings_differ()
    test_rules_that_hold_back()
    test_one_identifier_silent()
    test_earlier_trouble()
    test_health_probes()
    print("\nPASS: CAN diagnosis, rarer rules and health probes")


if __name__ == "__main__":
    main()
