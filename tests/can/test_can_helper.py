"""The privileged helper (ser2netweb/helper/) and its client (ser2netweb/can/helperclient.py).

The helper runs as this account on a socket in a temporary folder, with a stand-in for
ip / ethtool (nothing on this machine's network changes):
  * the socket is 0660; a peer whose uid is not allowed is told so and disconnected; every
    request is logged with the peer's pid and uid;
  * the allow-list: missing, malformed or writable by others -> nothing allowed; an entry by
    interface name, by USB serial number (read through a stand-in /sys), or both; an entry
    with an unknown key or only blank values is left out (never "any interface");
    interface names that are options or paths are refused;
  * can.configure: the arguments for every combination of bit timing (bit rate, sample
    point, jump width, segments; the same for the data phase), CAN FD and the control modes
    (a mode is switched off only when the interface says it is on), restart-ms; the
    driver-test modes (named to switch one on, or off where it is on) and TDC (tdc-mode
    with tdcv / tdco / tdcf as numbers; what the adapter lacks refused); the order down,
    set, up (up also after a refused set); vcan and non-CAN interfaces refused; the
    settings checked field by field (the TDC mode one of four, its values 0 to 127);
  * can.restart (nothing to do unless bus-off; `type can restart`, else down + up),
    can.flush (down + up), can.identify (ethtool --identify left running; one at a time;
    its failure reported);
  * can.rcvbuf: the socket passed along (SCM_RIGHTS) is the client's own, the size comes
    back, the helper keeps no descriptor; a socket of another family, no socket, a size
    above max_rcvbuf refused; without CAP_NET_ADMIN SO_RCVBUFFORCE is "not permitted";
  * malformed requests (not JSON, no object, too long, too many descriptors, unknown and
    reserved ops, a usb.* op without its arguments) get an error and leave the helper
    running (the usb.* ops themselves: test_can_helper_usb.py);
  * the client: get() (None without a helper, cached, forget()), the errors it raises
    (HelperNotPermitted is also NotPermitted, ...), a helper that does not answer in time;
  * `python -m ser2netweb.helper` / `ser2netweb helper`: starts, answers, leaves on SIGTERM
    and removes its socket; a second one on the same socket refuses to start; a socket
    path longer than a Unix socket's can be is named as such, by the helper and the client;
  * stopping is signal-safe: stop() writes nothing and takes no lock; SIGTERMs that come
    while the helper's line about the first one waits for room in a full pipe leave it
    stopping once, with exit status 0 (no "reentrant call").

Run: python3 tests/can/test_can_helper.py   (Linux; binds only Unix sockets)
"""
import contextlib
import io
import itertools
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

if not sys.platform.startswith("linux"):
    print("SKIP the ser2netweb helper: a Linux service")
    print("\nPASS: helper (skipped)")
    raise SystemExit(0)

import grp  # (POSIX only)
import pwd

from ser2netweb import helper as helper_pkg
from ser2netweb.can import helperclient as hc
from ser2netweb.can.backend import (AdapterMissing, BackendError, BusSettings, NotPermitted,
                                    NotSupported)
from ser2netweb.can.config import CanBusSection
from ser2netweb.helper import daemon

UID = os.getuid()
TMP = tempfile.mkdtemp(prefix="s2n_helper_")
IP, ETHTOOL = "/fake/ip", "/fake/ethtool"


# --------------------------------------------------------------------------------------
# stand-ins
# --------------------------------------------------------------------------------------
class FakeProc:
    def __init__(self, rc=None, err=""):
        self.rc, self.stderr = rc, io.StringIO(err)

    def wait(self, timeout=None):
        if self.rc is None:
            raise subprocess.TimeoutExpired("ethtool", timeout)
        return self.rc

    def poll(self):
        return self.rc


class FakeRunner:
    """ip and ethtool as far as the helper uses them: `links` is what `ip -details -json
    link show` says per interface; `fail` makes a command (by its first arguments) fail."""

    def __init__(self):
        self.calls, self.links, self.fail, self.procs = [], {}, {}, []
        self.state_after_restart = None

    def run(self, argv, timeout=20):
        assert argv[0] == IP, argv
        args = argv[1:]
        self.calls.append(args)
        for prefix, result in self.fail.items():
            if tuple(args[:len(prefix)]) == prefix:
                return result
        if args[:5] == ["-details", "-json", "link", "show", "dev"]:
            info = self.links.get(args[5])
            if info is None:
                return 1, "", f'Device "{args[5]}" does not exist.\n'
            return 0, json.dumps([{"ifname": args[5], "linkinfo": info}]), ""
        if args[4:] == ["type", "can", "restart"] and self.state_after_restart:
            self.links[args[3]]["info_data"]["state"] = self.state_after_restart
        return 0, "", ""

    def spawn(self, argv):
        assert argv[0] == ETHTOOL, argv
        self.calls.append(argv[1:])
        return self.procs.pop(0)

    def take(self):
        calls, self.calls = self.calls, []
        return calls


def can_link(state="ERROR-ACTIVE", modes=(), restart_ms=100, supported=None):
    data = {"state": state, "restart_ms": restart_ms,
            "bittiming": {"bitrate": 500000, "sample_point": "0.875"}}
    if modes:
        data["ctrlmode"] = [m.upper() for m in modes]
    if supported is not None:
        data["ctrlmode_supported"] = [m.upper() for m in supported]
    return {"info_kind": "can", "info_data": data}


def write_allow(data, mode=0o644, name="helper.json"):
    path = os.path.join(TMP, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(data if isinstance(data, str) else json.dumps(data))
    os.chmod(path, mode)
    return path


def make_sysfs():
    """/sys as far as usb_serial() reads it: can7 on a USB adapter with serial ABC123,
    can8 on a PCI card (no serial)."""
    sysfs = os.path.join(TMP, "sys")
    usb = os.path.join(sysfs, "devices", "pci0000:00", "0000:00:14.0", "usb1", "1-2")
    pci = os.path.join(sysfs, "devices", "pci0000:00", "0000:00:1c.0")
    for d in (os.path.join(usb, "1-2:1.0", "net", "can7"), os.path.join(pci, "net", "can8"),
              os.path.join(sysfs, "class", "net", "can7"),
              os.path.join(sysfs, "class", "net", "can8")):
        os.makedirs(d, exist_ok=True)
    for name, text in (("idVendor", "0bfd\n"), ("serial", "ABC123\n")):
        with open(os.path.join(usb, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    os.symlink(os.path.join(usb, "1-2:1.0"), os.path.join(sysfs, "class", "net", "can7",
                                                           "device"))
    os.symlink(pci, os.path.join(sysfs, "class", "net", "can8", "device"))
    return sysfs


class Running:
    """A Helper serving in a thread, with a client of it."""

    def __init__(self, allow=None, allowed_uids=(UID,), **kw):
        self.runner = FakeRunner()
        self.logs = []
        self.path = os.path.join(TMP, f"h{len(os.listdir(TMP))}.sock")
        self.allow = allow or write_allow({"can": [{"interface": "can0"}]})
        kw.setdefault("ethtool", ETHTOOL)
        self.helper = daemon.Helper(self.path, self.allow, allowed_uids=allowed_uids, owner=UID,
                                    runner=self.runner, log=self.logs.append, ip=IP, **kw)
        self.helper.bind()
        self.thread = threading.Thread(target=self.helper.serve_forever, daemon=True)
        self.thread.start()
        self.client = hc.HelperClient(self.path, timeout=10)

    def stop(self):
        self.helper.stop()
        self.thread.join(10)
        assert not self.thread.is_alive()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()


def raises(cls, fn, *args, contains="", **kw):
    try:
        fn(*args, **kw)
    except cls as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{fn} did not raise {cls.__name__}")


def brief(calls):
    """ip's calls as "show dev X" / what follows "link set dev X"."""
    return [c[3:] if c[0] == "-details" else c[4:] for c in calls]


def open_fds():
    return len(os.listdir("/proc/self/fd"))


def ping_started(proc, path, why=lambda: ""):
    """The ping of a helper started as `proc`, once it listens: its socket file is there
    from bind(), a moment before listen() (a connect then is refused)."""
    deadline = time.monotonic() + 30
    while True:
        assert proc.poll() is None and time.monotonic() < deadline, why() or "the helper starts"
        if os.path.exists(path):
            try:
                return hc.HelperClient(path).ping()
            except hc.HelperError as e:
                if "not reachable" not in str(e):
                    raise
        time.sleep(0.05)


# --------------------------------------------------------------------------------------
# tests
# --------------------------------------------------------------------------------------
def test_ping_socket_and_log():
    with Running() as r:
        mode = os.stat(r.path).st_mode & 0o777
        assert mode == 0o660, oct(mode)
        got = r.client.ping()
        assert got["ok"] is True and got["version"] and got["protocol"] == helper_pkg.PROTOCOL
        assert got["ops"] == ["can.configure", "can.flush", "can.identify", "can.rcvbuf",
                              "can.restart", "ping", "usb.export", "usb.release", "usb.renew",
                              "usb.status"], got["ops"]
        assert not set(helper_pkg.RESERVED_OPS) & set(daemon.OPS)
        assert f"ping: ok (pid {os.getpid()}, uid {UID})" in r.logs, r.logs
    assert not os.path.exists(r.path), "the socket is removed when it stops"
    print("ping: version, protocol, ops; socket 0660, removed at the end; logged with pid/uid  OK")


def test_peer_check():
    with Running(allowed_uids=(UID + 4242,)) as r:
        raises(hc.HelperNotPermitted, r.client.ping, contains=f"uid {UID} may not use")
        assert any(f"refused a connection from pid {os.getpid()}, uid {UID}" in ln
                   for ln in r.logs), r.logs
        assert not r.runner.calls
    print("a peer whose uid is not allowed (SO_PEERCRED) is refused and logged  OK")


def test_allow_list():
    sysfs = make_sysfs()
    runner_links = {n: can_link() for n in ("can0", "can1", "can7", "can8")}

    def flush_ok(r, iface):
        r.runner.links.update(runner_links)
        r.client.flush(iface)

    cases = [
        ({"can": [{"interface": "can0"}]}, {"can0"}),
        ({"can": [{"usb_serial": "ABC123"}]}, {"can7"}),
        ({"can": [{"interface": "can7", "usb_serial": "ABC123"}]}, {"can7"}),
        ({"can": [{"interface": "can8", "usb_serial": "ABC123"}]}, set()),  # both must match
        ({"can": [{"usb_serial": " ABC123\n"}]}, {"can7"}),
        ({"can": [{"usb_serial": " "}]}, set()),        # blank: left out, not "any"
        ({"can": [{"interface": "", "usb_serial": "\t"}]}, set()),
        ({"can": [{"interface": "can1", "serial": "x"}, {"interface": "can0"}]}, {"can0"}),
        ({"can": [{}, {"interface": 5}, "can1", {"interface": "../x"}]}, set()),
        ({"can": "can0"}, set()),
        ({}, set()),
    ]
    for data, allowed in cases:
        with Running(allow=write_allow(data), sysfs=sysfs) as r:
            for iface in ("can0", "can1", "can7", "can8"):
                if iface in allowed:
                    flush_ok(r, iface)
                else:
                    raises(hc.HelperNotPermitted, flush_ok, r, iface,
                           contains=f"{iface} is not on the helper's allow-list")
            if any(isinstance(e, dict) and (set(e) - {"interface", "usb_serial"}
                                            or not "".join(e.values()).strip())
                   for e in data.get("can", [])):
                assert any("can[0] is left out" in ln for ln in r.logs), r.logs
    assert daemon.usb_serial("can7", sysfs) == "ABC123" and daemon.usb_serial("can8", sysfs) == ""
    assert daemon.usb_serial("can9", sysfs) == ""
    # nothing allowed: missing, writable by others, not JSON, not an object
    for allow, why in ((os.path.join(TMP, "missing.json"), "does not exist"),
                       (write_allow({"can": [{"interface": "can0"}]}, 0o666, "w.json"),
                        "writable by no one else"),
                       (write_allow("{not json", name="bad.json"), "not valid JSON"),
                       (write_allow("[]", name="list.json"), "not a JSON object")):
        with Running(allow=allow) as r:
            raises(hc.HelperNotPermitted, flush_ok, r, "can0", contains="allow-list")
            assert any(why in ln for ln in r.logs), (why, r.logs)
    allow = daemon.load_allow_list(write_allow({"can": [], "max_rcvbuf": 1 << 20}), UID)
    assert allow.max_rcvbuf == 1 << 20 and not allow.problem
    assert daemon.load_allow_list(write_allow({"max_rcvbuf": True}), UID).max_rcvbuf == \
        helper_pkg.DEFAULT_RCVBUF_MAX
    assert "owned by uid" in daemon.load_allow_list(write_allow({}), UID + 1).problem
    allow = daemon.load_allow_list(write_allow({"can": [{"usb_serial": " "},
                                                        {"usb_serial": " ABC123 "}]}), UID)
    assert allow.can == [("", "ABC123")] and "can[0] is left out" in allow.problem, allow
    # names that are options to ip or paths in /sys
    with Running() as r:
        for bad in ("-x", "..", "../etc", "a" * 16, "", "can 0", "can0\n"):
            raises(hc.HelperError, r.client.flush, bad, contains="iface must be")
        raises(hc.HelperError, r.client.call, "can.flush", contains="iface must be")
        assert not r.runner.calls
    print(f"allow-list: by name, by USB serial, both; {len(cases)} files; missing / "
          "writable / malformed allow nothing; bad interface names refused  OK")


def expected_args(s, modes):
    """What can_args must give, written out the long way."""
    a = (["tq", str(s.tq), "prop-seg", str(s.prop_seg), "phase-seg1", str(s.phase_seg1),
          "phase-seg2", str(s.phase_seg2)] if s.tq else
         ["bitrate", str(s.bitrate)] + (["sample-point", "0.875"] if s.sample_point else []))
    a += ["sjw", str(s.sjw)] if s.sjw else []
    if s.fd:
        a += (["dtq", str(s.data_tq), "dprop-seg", str(s.data_prop_seg), "dphase-seg1",
               str(s.data_phase_seg1), "dphase-seg2", str(s.data_phase_seg2)] if s.data_tq else
              ["dbitrate", str(s.data_bitrate)]
              + (["dsample-point", "0.75"] if s.data_sample_point else []))
        a += ["dsjw", str(s.data_sjw)] if s.data_sjw else []
    for attr, mode in daemon.MODES:
        on = getattr(s, attr)
        if on or modes is None or mode in modes:
            a += [mode, "on" if on else "off"]
    return a + ["restart-ms", str(s.restart_ms)]


def test_configure_arguments():
    timings = [{}, {"sample_point": 0.875}, {"sjw": 2}, {"sample_point": 0.875, "sjw": 4},
               {"tq": 125, "prop_seg": 6, "phase_seg1": 7, "phase_seg2": 2, "sjw": 1}]
    data = [{}, {"data_sample_point": 0.75}, {"data_sjw": 3},
            {"data_tq": 25, "data_prop_seg": 3, "data_phase_seg1": 4, "data_phase_seg2": 2}]
    currents = [None, set(), {"listen-only"}, {"fd", "one-shot", "berr-reporting",
                                               "listen-only"}]
    n = 0
    for timing, dtiming, flags, current, restart in itertools.product(
            timings, data, itertools.product((False, True), repeat=4), currents, (0, 100)):
        fd, lo, one, berr = flags
        s = BusSettings(bitrate=250000, data_bitrate=4000000, fd=fd, listen_only=lo,
                        one_shot=one, berr_reporting=berr, restart_ms=restart,
                        **timing, **dtiming)
        got = daemon.can_args(s, daemon.Link(kind="can", modes=current))
        assert got == expected_args(s, current), (s, current, got)
        assert got.count("bitrate") + got.count("tq") == 1, got
        assert ("dbitrate" in got or "dtq" in got) == fd, got
        n += 1
    # a mode the adapter can't do: refused before anything changes
    s = BusSettings(one_shot=True)
    link = daemon.Link(kind="can", modes=set(), supported={"listen-only", "berr-reporting"})
    raises(daemon.Refusal, daemon.can_args, s, link, contains="can't do one-shot mode")
    assert daemon.can_args(BusSettings(), link)[-4:] == ["berr-reporting", "on",
                                                          "restart-ms", "100"]
    print(f"ip link arguments: {n} combinations of timing, data timing, FD, modes (off only "
          "when on), restart-ms; an unsupported mode refused  OK")


def test_test_modes_and_tdc_arguments():
    """The driver-test modes: named to switch one on, or off where the interface says it
    is on (off means not asked for); TDC: tdc-mode with its values as whole numbers, off
    only where the adapter has TDC; what the adapter lacks refused before anything."""
    fd = dict(fd=True, data_bitrate=2000000)
    every = {"fd", "listen-only", "one-shot", "berr-reporting", "loopback", "triple-sampling",
             "presume-ack", "fd-non-iso", "cc-len8-dlc", "tdc-auto", "tdc-manual"}
    link = daemon.Link(kind="can", modes=set(), supported=every)
    s = BusSettings(**fd, fd_non_iso=True, cc_len8_dlc=True, loopback=True, presume_ack=True,
                    triple_sampling=True, tdc_mode="auto", tdco=30, tdcf=40)
    a = daemon.can_args(s, link)
    for mode in ("fd-non-iso", "cc-len8-dlc", "loopback", "presume-ack", "triple-sampling"):
        assert a[a.index(mode) + 1] == "on", (mode, a)
    assert a[-8:] == ["tdc-mode", "auto", "tdco", "30", "tdcf", "40", "restart-ms", "100"], a
    s = BusSettings(**fd, tdc_mode="manual", tdcv=12, tdco=30)
    assert daemon.can_args(s, link)[-8:] == ["tdc-mode", "manual", "tdcv", "12", "tdco", "30",
                                             "restart-ms", "100"]
    # auto without tdco: nothing named, the kernel turns auto on with its own tdco (it takes
    # `tdc-mode auto` only with a tdco); an adapter without tdc-auto refuses it all the same
    for where in (link, daemon.Link(kind="can")):
        a = daemon.can_args(BusSettings(**fd, tdc_mode="auto"), where)
        assert "tdc-mode" not in a and "tdco" not in a, a
    # not asked for: not named, unless on now (then off); an ip that says nothing: not named
    a = daemon.can_args(BusSettings(**fd), link)
    assert not set(a) & {"loopback", "cc-len8-dlc", "tdc-mode"}, a
    a = daemon.can_args(BusSettings(**fd), daemon.Link(kind="can", modes={"loopback", "fd"},
                                                       supported=every))
    assert a[a.index("loopback") + 1] == "off" and "cc-len8-dlc" not in a, a
    a = daemon.can_args(BusSettings(**fd, loopback=True), daemon.Link(kind="can"))
    assert a[a.index("loopback") + 1] == "on" and "presume-ack" not in a, a
    # tdc off: said where the adapter has TDC (or does not tell), not where it has none
    off = BusSettings(**fd, tdc_mode="off")
    assert daemon.can_args(off, link)[-4:-2] == ["tdc-mode", "off"]
    assert daemon.can_args(off, daemon.Link(kind="can"))[-4:-2] == ["tdc-mode", "off"]
    assert "tdc-mode" not in daemon.can_args(off, daemon.Link(
        kind="can", modes=set(), supported={"fd", "listen-only", "berr-reporting"}))
    # classic CAN: nothing of CAN FD
    a = daemon.can_args(BusSettings(fd_non_iso=True, tdc_mode="auto", tdco=3), link)
    assert "fd-non-iso" not in a and "tdc-mode" not in a, a
    # what the adapter lacks
    plain = daemon.Link(kind="can", modes=set(), supported={"fd", "listen-only",
                                                            "berr-reporting", "cc-len8-dlc"})
    raises(daemon.Refusal, daemon.can_args, BusSettings(loopback=True), plain,
           contains="can't do loopback mode")
    raises(daemon.Refusal, daemon.can_args, BusSettings(**fd, tdc_mode="auto", tdco=3), plain,
           contains="tdc-auto")
    raises(daemon.Refusal, daemon.can_args, BusSettings(**fd, tdc_mode="auto"), plain,
           contains="tdc-auto")
    assert "cc-len8-dlc" in daemon.can_args(BusSettings(cc_len8_dlc=True), plain)
    print("ip link arguments: the test modes on (off only where on now), TDC auto / manual "
          "/ off with its numbers, nothing of CAN FD on a classic bus, what the adapter "
          "lacks refused  OK")


def test_settings_checked():
    good = hc.settings_dict(BusSettings())
    assert set(good) == {f for f in daemon._SETTINGS}
    section = CanBusSection(manage=False)
    assert "manage" not in hc.settings_dict(section) and hc.settings_dict(section) == good
    bad = [({**good, "extra": 1}, "unknown: extra"), ({k: v for k, v in good.items()
                                                      if k != "fd"}, "missing: fd"),
           ({**good, "bitrate": True}, "bitrate must be a whole number"),
           ({**good, "bitrate": "500000"}, "bitrate must be a whole number"),
           ({**good, "fd": 1}, "fd must be true or false"),
           ({**good, "sample_point": "0.8"}, "sample_point must be a number"),
           ({**good, "sample_point": 1}, "sample_point is 0 or between"),
           ({**good, "sample_point": 1.2}, "sample_point is 0 or between"),
           ({**good, "bitrate": 0}, "bitrate is 1 to"),
           ({**good, "bitrate": 2_000_000}, "bitrate is 1 to"),
           ({**good, "fd": True, "data_bitrate": 20_000_000}, "data_bitrate is 1 to"),
           ({**good, "tq": 100}, "tq needs phase_seg1"),
           ({**good, "sjw": -1}, "sjw is 0 to 256"),
           ({**good, "restart_ms": 10_000_000}, "restart_ms is 0 to"),
           ({**good, "loopback": 1}, "loopback must be true or false"),
           ({**good, "tdc_mode": 0}, "tdc_mode must be text"),
           ({**good, "fd": True, "tdc_mode": "on"}, "tdc_mode is"),
           ({**good, "fd": True, "tdc_mode": "auto; reboot"}, "tdc_mode is"),
           ({**good, "fd": True, "tdc_mode": "auto", "tdco": 128}, "tdco is 0 to 127"),
           ({**good, "fd": True, "tdc_mode": "auto", "tdco": "5"}, "tdco must be a whole"),
           ({**good, "fd": True, "tdc_mode": "manual", "tdcv": -1, "tdco": 5},
            "tdcv is 0 to 127"),
           ({**good, "fd_non_iso": True}, "need fd"),
           ({**good, "tdc_mode": "off"}, "need fd"),
           ({**good, "fd": True, "tdcf": 4}, "need tdc_mode auto or manual"),
           ({**good, "fd": True, "tdc_mode": "manual", "tdco": 5}, "manual needs tdcv"),
           ({**good, "fd": True, "tdc_mode": "auto", "tdcv": 5, "tdco": 5}, "no tdcv"),
           ({**good, "fd": True, "tdc_mode": "auto", "tdcf": 5}, "tdcf needs tdco"),
           ([], "settings must be a JSON object")]
    for raw, why in bad:
        raises(daemon.Refusal, daemon.parse_settings, raw, contains=why)
    assert daemon.parse_settings({**good, "sample_point": 0}).sample_point == 0.0
    assert daemon.parse_settings({**good, "fd": False, "data_bitrate": 0}).data_bitrate == 0
    s = daemon.parse_settings({**good, "fd": True, "fd_non_iso": True, "tdc_mode": "manual",
                               "tdcv": 12, "tdco": 30, "tdcf": 40, "loopback": True})
    assert (s.tdc_mode, s.tdcv, s.tdco, s.tdcf, s.fd_non_iso, s.loopback) == (
        "manual", 12, 30, 40, True, True), s
    s = daemon.parse_settings({**good, "fd": True, "tdc_mode": "auto"})
    assert (s.tdc_mode, s.tdco) == ("auto", 0), s   # (tdco: the kernel's)
    print(f"settings: exactly BusSettings' fields, typed, in range ({len(bad)} refusals)  OK")


def test_configure_runs():
    with Running() as r:
        r.runner.links["can0"] = can_link(modes=["listen-only"])
        s = CanBusSection(bitrate=500000, sample_point=0.875, listen_only=False, fd=True,
                          data_bitrate=2000000, berr_reporting=True, restart_ms=100)
        r.client.configure("can0", s)
        calls = r.runner.take()
        assert calls == [
            ["-details", "-json", "link", "show", "dev", "can0"],
            ["link", "set", "dev", "can0", "down"],
            ["link", "set", "dev", "can0", "type", "can", "bitrate", "500000", "sample-point",
             "0.875", "dbitrate", "2000000", "fd", "on", "listen-only", "off",
             "berr-reporting", "on", "restart-ms", "100"],
            ["link", "set", "dev", "can0", "up"]], calls
        assert any(ln.startswith("can.configure can0: bitrate 500000") and ln.endswith(
            f": ok (pid {os.getpid()}, uid {UID})") for ln in r.logs), r.logs
        # the driver-test modes and TDC through the client, the numbers as numbers
        r.client.configure("can0", CanBusSection(
            bitrate=500000, fd=True, data_bitrate=5000000, listen_only=False,
            cc_len8_dlc=True, presume_ack=True, tdc_mode="manual", tdcv=12, tdco=30))
        assert r.runner.take()[2][4:] == [
            "type", "can", "bitrate", "500000", "dbitrate", "5000000", "fd", "on",
            "listen-only", "off", "berr-reporting", "on", "cc-len8-dlc", "on", "presume-ack",
            "on", "tdc-mode", "manual", "tdcv", "12", "tdco", "30", "restart-ms", "100"]
        # the adapter refuses: the error says why, and the link comes up again
        r.runner.fail[("link", "set", "dev", "can0", "type")] = (
            2, "", "RTNETLINK answers: Invalid argument\n")
        e = raises(hc.HelperError, r.client.configure, "can0", s,
                   contains="can0: the adapter refused the settings: RTNETLINK answers: "
                            "Invalid argument")
        assert not isinstance(e, NotPermitted)
        assert r.runner.take()[-1] == ["link", "set", "dev", "can0", "up"]
        r.runner.fail.clear()
        r.runner.fail[("link", "set", "dev", "can0", "type")] = (
            2, "", "RTNETLINK answers: Operation not supported\n")
        raises(hc.HelperNotSupported, r.client.configure, "can0", s)
        r.runner.fail.clear()
        # an ip older than the option (iproute2 before 5.16 has no tdc-mode): not supported,
        # named so, not the last line of its usage text
        r.runner.fail[("link", "set", "dev", "can0", "type")] = (
            1, "", 'can: unknown option "tdc-mode"\nUsage: ip link set DEVICE type can\n'
                   '\t[ bitrate BITRATE [ sample-point SAMPLE-POINT] ] |\n'
                   '\t\tRESTART-MS := { 0 | NUMBER }\n')
        e = raises(hc.HelperNotSupported, r.client.configure, "can0", s,
                   contains="does not know the option tdc-mode")
        assert "RESTART-MS" not in str(e) and "iproute2" in str(e), e
        assert r.runner.take()[-1] == ["link", "set", "dev", "can0", "up"]
        r.runner.fail.clear()
        r.runner.fail[("link", "set", "dev", "can0", "up")] = (2, "", "RTNETLINK answers: "
                                                                     "No buffer space\n")
        raises(hc.HelperError, r.client.configure, "can0", s, contains="did not come up again")
        r.runner.fail.clear()
        # what is no CAN adapter
        del r.runner.links["can0"]
        raises(hc.HelperAdapterMissing, r.client.configure, "can0", BusSettings(),
               contains='Device "can0" does not exist')
        assert isinstance(hc.HelperAdapterMissing("x"), AdapterMissing)
        r.runner.links["can0"] = {"info_kind": "vcan"}
        raises(hc.HelperNotSupported, r.client.configure, "can0", s, contains="vcan")
        r.runner.links["can0"] = {"info_kind": "dummy"}
        raises(hc.HelperNotSupported, r.client.configure, "can0", s,
               contains="not a CAN interface")
        r.runner.links["can0"] = {}
        raises(hc.HelperNotSupported, r.client.flush, "can0", contains="not a CAN interface")
        # an ip without -json: the modes are unknown, so every one is said
        r.runner.links.pop("can0")
        r.runner.fail[("-details",)] = (0, "1: can0: <NOARP> mtu 16 qdisc noop\n", "")
        r.runner.take()
        r.client.configure("can0", BusSettings())
        assert r.runner.take()[2][-10:] == ["fd", "off", "listen-only", "on", "one-shot",
                                            "off", "berr-reporting", "on", "restart-ms", "100"]
        raises(hc.HelperError, r.client.call, "can.configure", iface="can0",
               settings={"bitrate": 1}, contains="missing:")
    print("can.configure: show, down, type can ..., up (also after a refusal); refusals "
          "mapped; vcan / non-CAN / missing interfaces; an old ip  OK")


def test_restart_flush_identify():
    with Running() as r:
        r.runner.links["can0"] = can_link(state="ERROR-ACTIVE")
        r.client.restart("can0")
        assert r.runner.take() == [["-details", "-json", "link", "show", "dev", "can0"]]
        assert r.client.call("can.restart", iface="can0")["restarted"] is False
        r.runner.take()
        # bus-off, no automatic restart: `type can restart`, which works
        r.runner.links["can0"] = can_link(state="BUS-OFF", restart_ms=0)
        r.runner.state_after_restart = "ERROR-ACTIVE"
        r.client.restart("can0")
        assert brief(r.runner.take()) == [["show", "dev", "can0"],
                                                     ["type", "can", "restart"],
                                                     ["show", "dev", "can0"]]
        # ... which does nothing on some adapters: down + up
        r.runner.links["can0"] = can_link(state="BUS-OFF", restart_ms=0)
        r.runner.state_after_restart = "BUS-OFF"
        r.client.restart("can0")
        assert brief(r.runner.take())[-2:] == [["down"], ["up"]]
        # bus-off with restart-ms set (the kernel refuses `restart` then): down + up
        r.runner.links["can0"] = can_link(state="BUS-OFF", restart_ms=100)
        r.client.restart("can0")
        assert brief(r.runner.take()) == [["show", "dev", "can0"], ["down"], ["up"]]
        r.runner.links["can0"] = {"info_kind": "vcan"}
        raises(hc.HelperNotSupported, r.client.restart, "can0")
        # flush: down + up, also of a vcan
        r.runner.take()
        r.client.flush("can0")
        assert brief(r.runner.take()) == [["show", "dev", "can0"], ["down"], ["up"]]
        r.runner.fail[("link", "set", "dev", "can0", "down")] = (1, "", "RTNETLINK answers: "
                                                                       "Operation not permitted\n")
        raises(hc.HelperNotPermitted, r.client.flush, "can0", contains="ip link set down")
        r.runner.fail.clear()
        # identify: ethtool left blinking, one at a time
        r.runner.links["can0"] = can_link()
        r.runner.procs = [FakeProc(), FakeProc(rc=94, err="Cannot identify NIC: Operation "
                                                          "not supported\n")]
        r.client.identify("can0", 5)
        assert r.runner.take()[-1] == ["--identify", "can0", "5"]
        raises(hc.HelperError, r.client.identify, "can0", 5, contains="blinking already")
        r.helper.identifying["can0"].rc = 0  # it ended
        raises(hc.HelperNotSupported, r.client.identify, "can0", 3,
               contains="ethtool --identify: Cannot identify NIC")
        for seconds in (0, 61, True, "5"):
            raises(hc.HelperError, r.client.call, "can.identify", iface="can0",
                   seconds=seconds, contains="seconds must be 1 to 60")
    with Running(ethtool="") as r:
        r.runner.links["can0"] = can_link()
        raises(hc.HelperNotSupported, r.client.identify, "can0", 5,
               contains="ethtool is not installed")
    print("can.restart (nothing / restart / down+up), can.flush (down+up), can.identify "
          "(ethtool left running, one at a time, failures and missing ethtool)  OK")


def test_rcvbuf():
    def plain_rcvbuf(sock, size):  # what SO_RCVBUFFORCE does, as far as an account may
        seen.append(os.fstat(sock.fileno()).st_ino)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, size)

    seen = []
    try:
        mine = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        kind = "an AF_CAN socket"
    except (OSError, AttributeError):
        mine = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        kind = "an AF_UNIX socket (no AF_CAN here)"
    families = {socket.AF_UNIX, getattr(socket, "AF_CAN", 29)}
    with Running(rcvbuf_families=families, force_rcvbuf=plain_rcvbuf) as r, mine:
        before = steady_fds()
        for size in (65536, 131072):
            got = r.client.raise_rcvbuf(mine, size)
            assert got == mine.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF), got
            assert got >= size, (got, size)  # (the kernel doubles it)
        assert seen == [os.fstat(mine.fileno()).st_ino] * 2, "the client's own socket"
        assert settle(before) == before, "the helper keeps no copy of the descriptor"
        assert any(ln.startswith("can.rcvbuf size 131072: ok") for ln in r.logs), r.logs
        raises(hc.HelperError, r.client.call, "can.rcvbuf", size=65536,
               contains="needs the socket passed along")
        raises(hc.HelperError, r.client.raise_rcvbuf, mine, helper_pkg.DEFAULT_RCVBUF_MAX + 1,
               contains="size must be 1 to")
        rd, wr = os.pipe()
        try:
            raises(hc.HelperError, r.client.call, "can.rcvbuf", (rd,), size=1,
                   contains="needs a socket")
        finally:
            os.close(rd)
            os.close(wr)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as inet:
            raises(hc.HelperNotPermitted, r.client.raise_rcvbuf, inet, 65536,
                   contains="Only a CAN socket")
        assert settle(before) == before
    # the real SO_RCVBUFFORCE: refused without CAP_NET_ADMIN
    with Running(rcvbuf_families=families) as r, socket.socket(socket.AF_UNIX,
                                                               socket.SOCK_DGRAM) as s:
        if os.geteuid() == 0:
            assert r.client.raise_rcvbuf(s, 1 << 20) >= 1 << 20
        else:
            raises(hc.HelperNotPermitted, r.client.raise_rcvbuf, s, 1 << 20,
                   contains="needs CAP_NET_ADMIN")
    print(f"can.rcvbuf: {kind} passed by SCM_RIGHTS, its size back, no descriptor kept; "
          "other families / no socket / too big refused; SO_RCVBUFFORCE needs the right  OK")


def raw_exchange(path, payload, fds=(), expect=1):
    """The replies to what is sent in one go (`expect` of them, or until it closes)."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(path)
        sent = socket.send_fds(s, [payload], list(fds)) if fds else 0
        if sent < len(payload):  # (an empty send after the helper's answer and close: EPIPE)
            s.sendall(payload[sent:])
        buf = b""
        while buf.count(b"\n") < expect:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return [json.loads(ln) for ln in buf.splitlines() if ln]


def steady_fds(quiet: float = 0.3) -> int:
    """The open descriptors once their number has not changed for `quiet` seconds (at most
    5 s): an earlier test's helper threads may still be closing their side of a connection
    (slowly on a busy machine), which a count to come back to must not hold."""
    deadline = time.monotonic() + 5
    count, since = open_fds(), time.monotonic()
    while time.monotonic() - since < quiet and time.monotonic() < deadline:
        time.sleep(0.02)
        if (now := open_fds()) != count:
            count, since = now, time.monotonic()
    return count


def settle(want):
    """The open descriptors once the helper's thread has closed its side (it does that
    right after its reply)."""
    deadline = time.monotonic() + 5
    while open_fds() != want and time.monotonic() < deadline:
        time.sleep(0.02)
    return open_fds()


def test_malformed_requests():
    with Running() as r:
        # the descriptors before any connection: the helper closes its side of each one just
        # after its reply, so a count taken between two exchanges can still hold the last;
        # and the start's own may still be closing too: a steady number
        before = steady_fds()
        replies = raw_exchange(r.path, b'not json\n[1, 2]\n{"op": 5}\n{"id": "a", "op": "x.y"}\n'
                                       b'{"id": 7, "op": "usb.export"}\n\xff\xfe\n'
                                       b'{"id": true, "op": "ping"}\n{"id": 9, "op": "ping"}\n',
                               expect=8)
        codes = [(x["id"], x["ok"], x.get("error")) for x in replies]
        assert codes == [(None, False, "invalid"), (None, False, "invalid"),
                         (None, False, "unknown_op"), ("a", False, "unknown_op"),
                         (7, False, "invalid"), (None, False, "invalid"),
                         (None, True, None), (9, True, None)], codes
        assert "busid must be a USB bus id" in replies[4]["detail"], replies[4]
        # what a peer made up is logged quoted, on the request's own line
        (reply,) = raw_exchange(r.path, b'{"op": "evil\\nline", "iface": "x"}\n')
        assert reply["error"] == "unknown_op", reply
        logged = [ln for ln in r.logs if "evil" in ln]
        assert logged == [f"'evil\\nline': unknown_op: There is no op 'evil\\nline'. "
                          f"(pid {os.getpid()}, uid {UID})"], logged
        # longer than a line may be: an error, and the connection is closed
        (reply,) = raw_exchange(r.path, b"{" + b" " * helper_pkg.MAX_LINE)  # (all of it read)
        assert reply["error"] == "invalid" and "at most" in reply["detail"], reply
        # descriptors with a request that takes none are closed; too many: refused
        rd, wr = os.pipe()
        try:
            (reply,) = raw_exchange(r.path, b'{"op": "ping"}\n', [rd, wr])
            assert reply["ok"] is True
            replies = raw_exchange(r.path, b'{"op": "ping"}\n', [rd] * (daemon.MAX_FDS + 2),
                                   expect=2)
            assert replies[0]["error"] == "invalid" and "file descriptors" in \
                replies[0]["detail"], replies
        finally:
            os.close(rd)
            os.close(wr)
        assert settle(before) == before, (open_fds(), before)
        assert r.client.ping()["ok"], "still serving"
        assert r.thread.is_alive()
    print("malformed requests: not JSON, not an object, unknown / reserved op, bad UTF-8, too "
          "long, too many descriptors; answered, nothing leaked, still serving  OK")


def test_client():
    missing = os.path.join(TMP, "no-helper.sock")
    os.environ[hc.SOCKET_ENV] = missing
    try:
        hc.forget()
        assert hc.get() is None
        e = raises(hc.HelperError, hc.HelperClient().ping, contains="not reachable at " + missing)
        assert isinstance(e, BackendError)
        with Running() as r:
            assert hc.get() is None, "cached for a few seconds"
            hc.forget()
            os.environ[hc.SOCKET_ENV] = r.path
            client = hc.get()
            assert isinstance(client, hc.HelperClient) and client.path == r.path
            assert hc.get() is client, "the same client while cached"
        assert hc.get() is client, "(still cached after the helper stopped)"
        hc.forget()
        assert hc.get() is None
    finally:
        os.environ.pop(hc.SOCKET_ENV, None)
        hc.forget()
    assert hc.socket_path() == helper_pkg.SOCKET == "/run/ser2netweb/helper.sock"
    for cls, base in ((hc.HelperNotPermitted, NotPermitted), (hc.HelperAdapterMissing,
                                                              AdapterMissing),
                      (hc.HelperNotSupported, NotSupported)):
        assert issubclass(cls, hc.HelperError) and issubclass(cls, base), cls
    # a helper that doesn't answer in time, closes without answering, answers nonsense
    for behaviour, why in (("silent", "did not answer ping within"),
                           ("close", "closed the connection without an answer"),
                           ("junk", "answer is not JSON")):
        path = os.path.join(TMP, f"{behaviour}.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(1)

        def serve(srv=srv, behaviour=behaviour):
            conn, _ = srv.accept()
            conn.recv(1000)
            if behaviour == "silent":
                time.sleep(1.5)
            elif behaviour == "junk":
                conn.sendall(b"<html>\n")
            conn.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        raises(hc.HelperError, hc.HelperClient(path, timeout=0.5).ping, contains=why)
        t.join(5)
        srv.close()
    print("client: get() None without a helper, cached, forget(); the errors are the "
          "backend's too; no answer / closed / not JSON  OK")


def test_command_line():
    me = pwd.getpwuid(UID).pw_name
    group = grp.getgrgid(os.getgid()).gr_name
    path = os.path.join(TMP, "cli.sock")
    allow = write_allow({"can": []}, name="cli.json")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop(hc.SOCKET_ENV, None)
    for argv in ([sys.executable, "-E", "-s", "-m", "ser2netweb.helper"],
                 [sys.executable, os.path.join(ROOT, "ser2netweb.py"), "helper"]):
        proc = subprocess.Popen(argv + ["--socket", path, "--allow", allow, "--user", me,
                                        "--group", group], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            assert ping_started(proc, path, proc.stdout.read)["ok"]
            assert os.stat(path).st_mode & 0o777 == 0o660
            second = subprocess.run(argv + ["--socket", path, "--allow", allow], cwd=ROOT,
                                    env=env, capture_output=True, text=True, timeout=60)
            assert second.returncode != 0 and "another helper listens" in second.stderr, second
            proc.send_signal(signal.SIGTERM)
            out, _ = proc.communicate(timeout=30)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
        assert proc.returncode == 0, out
        assert "listening on " + path in out and f"ping: ok (pid {os.getpid()}, uid {UID})" \
            in out and "stopping (SIGTERM)" in out, out
        assert not os.path.exists(path), "the socket is removed"
    # a stale socket file of a helper that died is replaced
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(path)
    stale.close()
    h = daemon.Helper(path, allow, allowed_uids=(UID,), owner=UID, log=lambda _l: None, ip=IP)
    h.bind()
    h.close()
    # a socket path longer than AF_UNIX takes (bind() and connect() say only "AF_UNIX path
    # too long", with no errno): both sides say what is wrong
    long_path = os.path.join(TMP, "d" * (helper_pkg.UNIX_PATH_MAX - len(TMP)), "helper.sock")
    assert helper_pkg.socket_path_problem(long_path), long_path
    fits = os.path.join(TMP, "f" * (helper_pkg.UNIX_PATH_MAX - len(TMP) - 1))
    assert len(os.fsencode(fits)) == helper_pkg.UNIX_PATH_MAX and \
        not helper_pkg.socket_path_problem(fits)
    refused = subprocess.run([sys.executable, "-E", "-s", "-m", "ser2netweb.helper", "--socket",
                              long_path, "--allow", allow, "--user", me, "--group", group],
                             cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    want = f"can't listen on {long_path}: the path is {len(long_path)} bytes long, and a " \
           f"Unix (AF_UNIX) socket's path has at most {helper_pkg.UNIX_PATH_MAX}"
    assert refused.returncode != 0 and want in refused.stderr and "None" not in \
        refused.stdout + refused.stderr, refused
    e = raises(hc.HelperError, hc.HelperClient(long_path).ping,
               contains=f"can't be reached at {long_path}: the path is {len(long_path)} bytes")
    assert hc.SOCKET_ENV in str(e), e
    help_text = subprocess.run([sys.executable, os.path.join(ROOT, "ser2netweb.py"), "helper",
                                "--help"], cwd=ROOT, env=env, capture_output=True, text=True,
                               timeout=60)
    assert help_text.returncode == 0 and "usage: ser2netweb helper" in help_text.stdout, \
        help_text
    print("python -E -s -m ser2netweb.helper and ser2netweb.py helper: start, answer, stop on "
          "SIGTERM, remove the socket; a second one refuses; a stale socket is replaced; a "
          "socket path too long for AF_UNIX is named so by the helper and the client  OK")


def test_stop_is_signal_safe():
    # stop(), what the SIGTERM / SIGINT handler calls, only sets flags and wakes accept():
    # it writes nothing (a second signal arriving while the handler printed raised
    # "RuntimeError: reentrant call"); serve_forever says why it stops, once
    with Running() as r:
        assert r.client.ping()["ok"]  # (serving: its first lines are out)
        logged = []
        r.helper.log = lambda line: logged.append((threading.current_thread() is r.thread,
                                                   line))
        r.helper.stop(signal.SIGTERM)
        r.helper.stop(signal.SIGTERM)  # (more: nothing more)
        r.helper.stop(signal.SIGINT)
        r.thread.join(10)
        assert not r.thread.is_alive() and logged == [(True, "stopping (SIGTERM)")], logged
        assert not os.path.exists(r.path), "the socket is removed"
    # the real thing: the helper's output is a full pipe (a busy journal), so the line it
    # writes on SIGTERM waits; more SIGTERMs come meanwhile
    me = pwd.getpwuid(UID).pw_name
    group = grp.getgrgid(os.getgid()).gr_name
    path = os.path.join(TMP, "sig.sock")
    allow = write_allow({"can": []}, name="sig.json")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop(hc.SOCKET_ENV, None)
    rfd, wfd = os.pipe()
    proc = subprocess.Popen([sys.executable, "-E", "-s", "-m", "ser2netweb.helper", "--socket",
                             path, "--allow", allow, "--user", me, "--group", group],
                            cwd=ROOT, env=env, stdout=wfd, stderr=wfd)
    os.close(wfd)
    chunks = []
    try:
        assert ping_started(proc, path)["ok"]
        # fill the pipe through a non-blocking descriptor of its own (the helper's stays
        # blocking): 4096-byte writes (atomic) until one doesn't fit, then single bytes
        filler = os.open(f"/proc/self/fd/{rfd}", os.O_WRONLY | os.O_NONBLOCK)
        try:
            for chunk in (b"\0" * 4096, b"\0"):
                with contextlib.suppress(BlockingIOError):
                    while True:
                        os.write(filler, chunk)
            proc.send_signal(signal.SIGTERM)
            time.sleep(0.5)  # (its line waits for room in the pipe)
            for _ in range(20):
                proc.send_signal(signal.SIGTERM)
                time.sleep(0.02)
            assert proc.poll() is None, "still writing its line"
        finally:
            os.close(filler)
        while chunk := os.read(rfd, 65536):
            chunks.append(chunk)
        proc.wait(30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        os.close(rfd)
    out = b"".join(chunks).replace(b"\0", b"").decode()
    assert proc.returncode == 0, (proc.returncode, out)
    assert out.count("stopping (SIGTERM)") == 1 and "Traceback" not in out and \
        "reentrant" not in out, out
    assert not os.path.exists(path), "the socket is removed"
    print("stop(): writes nothing (safe in a signal handler); SIGTERMs while the helper's "
          "output is blocked: one 'stopping' line, exit 0  OK")


if __name__ == "__main__":
    try:
        test_ping_socket_and_log()
        test_peer_check()
        test_allow_list()
        test_configure_arguments()
        test_test_modes_and_tdc_arguments()
        test_settings_checked()
        test_configure_runs()
        test_restart_flush_identify()
        test_rcvbuf()
        test_malformed_requests()
        test_client()
        test_command_line()
        test_stop_is_signal_safe()
    finally:
        import shutil
        shutil.rmtree(TMP, ignore_errors=True)
    print("\nPASS: ser2netweb helper")
