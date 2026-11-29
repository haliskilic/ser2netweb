"""The Linux CAN backend (ser2netweb/can/socketcan.py).

Everywhere (pure functions): frames packed and unpacked as struct can_frame / canfd_frame
(CAN FD flags, remote requests, a raw DLC above 8, error frames), the time stamps and the
drop counter from recvmsg()'s ancillary data, an RTM_NEWLINK message read into the link's
state, counters, bit timing, modes (and the modes the driver has), restart time and
statistics, LinkInfo with its caps, and the RTM_NEWLINK messages that set a link up; the
LED blink (identify) through the helper, NotPermitted without one.

With vcan0 and vcan1 (Linux; tools/in_netns.sh and CI create them with the CAN FD MTU):
CAN FD frames, error frames, the own echo (MSG_CONFIRM) and frames of other programs, the
kernel's time stamps, SO_RXQ_OVFL drops counted exactly, link info over rtnetlink without
privilege, adapter discovery and resolving by name, the refusals for a virtual interface,
and a burst of 20 000 frames/s through the hub to 6 LoopSinks without loss (4 000/s under
coverage's tracer). Without vcan
that part prints a SKIP line; SER2NETWEB_VCAN_TESTS=1 (set in CI where it could create them)
makes it fail instead.

Run: tools/in_netns.sh python3 tests/test_can_socketcan.py  (or python3 tests/... on a host
that has vcan0 and vcan1)
"""
import asyncio
import logging
import os
import socket
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from ser2netweb import envvars
from ser2netweb.can import socketcan as sc
from ser2netweb.can.backend import AdapterMissing, BusSettings, NotPermitted, NotSupported
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.errors import CAN_ERR_CNT, CAN_ERR_CRTL, error_frame
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                                  F_RAW_DLC_SHIFT, F_TX)

OPT_IN = envvars.get("SER2NETWEB_VCAN_TESTS") == "1"
# frames and frames/s of the burst through the hub; coverage's tracer (tests/coverage_run.py)
# slows the hub's reader several times over, so a traced run checks the same path at a rate
# the traced code keeps up with (the test legs check the full rate)
TRACED = "coverage" in sys.modules
BURST = (20000, 4000 if TRACED else 20000)
LOG = logging.getLogger("test_can_socketcan")


# ------------------------------------------------------------------------- everywhere
def test_frames_pack_and_unpack():
    for can_id, flags, data in ((0x123, 0, b"\x01\x02\x03"),
                                (0x18DAF110 | CAN_EFF_FLAG, 0, bytes(8)),
                                (0x100, F_FD | F_BRS, bytes(range(64))),
                                (0x101, F_FD | F_ESI, bytes(12))):
        buf = sc.pack_frame(can_id, flags, len(data), data)
        assert len(buf) == (sc.CANFD_MTU if flags & F_FD else sc.CAN_MTU)
        assert sc.unpack_frame(buf) == (can_id, flags, len(data), data)
    buf = sc.pack_frame(0x7FF | CAN_RTR_FLAG, 0, 4, b"")
    assert sc.unpack_frame(buf) == (0x7FF | CAN_RTR_FLAG, 0, 4, b""), "remote: a DLC, no data"
    raw = 12 << F_RAW_DLC_SHIFT
    buf = sc.pack_frame(0x10, raw, 8, bytes(8))
    assert buf[7] == 12 and sc.unpack_frame(buf) == (0x10, raw, 8, bytes(8))
    can_id, data = error_frame(CAN_ERR_CRTL, ctrl=0x20, tec=130, rec=5)
    assert sc.unpack_frame(sc.pack_frame(can_id, 0, 8, data)) == (
        CAN_ERR_FLAG | CAN_ERR_CRTL | CAN_ERR_CNT, 0, 8, bytes((0, 0x20, 0, 0, 0, 0, 130, 5)))
    print("frames: struct can_frame / canfd_frame both ways (FD flags, remote, raw DLC, "
          "error frames)  OK")


def test_ancillary_data():
    stamps = struct.pack("=qqqqqq", 1700000000, 123456789, 0, 0, 55, 66)
    sw, hw, drops = sc.parse_ancillary([(sc.SOL_SOCKET, sc.SO_TIMESTAMPING, stamps),
                                        (sc.SOL_SOCKET, sc.SO_RXQ_OVFL, struct.pack("=I", 7))])
    assert sw == 1700000000123456789 and hw == 55_000_000_066 and drops == 7
    assert sc.parse_ancillary([]) == (0, 0, None)
    sw, _hw, _d = sc.parse_ancillary([(sc.SOL_SOCKET, sc.SO_TIMESTAMPNS,
                                       struct.pack("=qq", 5, 6))])
    assert sw == 5_000_000_006
    print("ancillary data: software and raw hardware stamps, the drop counter  OK")


def _link_message(*, state=2, ctrlmode=0x10 | 0x20, supported=0x3F, driver=b"kvaser_usb"):
    a = sc._rtattr
    bt = sc._BITTIMING.pack(500000, 875, 25, 34, 35, 10, 1, 2)
    dbt = sc._BITTIMING.pack(2000000, 750, 25, 7, 7, 5, 1, 2)
    const = driver.ljust(16, b"\0") + struct.pack("=8I", 2, 128, 1, 32, 32, 1, 8192, 1)
    data = (a(sc.IFLA_CAN_BITTIMING, bt) + a(sc.IFLA_CAN_BITTIMING_CONST, const)
            + a(sc.IFLA_CAN_CLOCK, struct.pack("=I", 80000000))
            + a(sc.IFLA_CAN_STATE, struct.pack("=I", state))
            + a(sc.IFLA_CAN_CTRLMODE, struct.pack("=II", 0, ctrlmode))
            + a(sc.IFLA_CAN_RESTART_MS, struct.pack("=I", 100))
            + a(sc.IFLA_CAN_BERR_COUNTER, struct.pack("=HH", 136, 3))
            + a(sc.IFLA_CAN_DATA_BITTIMING, dbt)
            + a(sc.IFLA_CAN_CTRLMODE_EXT, a(sc.IFLA_CAN_CTRLMODE_SUPPORTED,
                                            struct.pack("=I", supported))))
    xstats = struct.pack("=6I", 11, 2, 1, 0, 4, 3)
    info = (a(sc.IFLA_INFO_KIND, b"can\0") + a(sc.IFLA_INFO_DATA, data)
            + a(sc.IFLA_INFO_XSTATS, xstats))
    stats = struct.pack("=16Q", 10, 20, 80, 160, 0, 0, 0, 2, 0, 0, 0, 5, 0, 0, 1, 0)
    body = (sc._IFINFO.pack(0, 280, 7, sc.IFF_UP | sc.IFF_RUNNING, 0)
            + a(sc.IFLA_IFNAME, b"can0\0") + a(sc.IFLA_MTU, struct.pack("=I", 72))
            + a(sc.IFLA_TXQLEN, struct.pack("=I", 10)) + a(sc.IFLA_OPERSTATE, b"\x06")
            + a(sc.IFLA_LINKINFO, info) + a(sc.IFLA_STATS64, stats))
    return sc._NLMSG.pack(sc._NLMSG.size + len(body), sc.RTM_NEWLINK, 0, 1, 0) + body


def test_rtnetlink_link():
    link = sc.parse_link(_link_message())
    assert (link.ifindex, link.name, link.mtu, link.txqlen, link.operstate, link.kind) == (
        7, "can0", 72, 10, "up", "can"), link
    can = link.can
    assert can["state"] == "error-passive" and (can["tec"], can["rec"]) == (136, 3)
    assert can["bittiming"]["bitrate"] == 500000 and can["clock"] == 80000000
    assert can["driver_name"] == "kvaser_usb" and can["restart_ms"] == 100
    assert can["bittiming_const"] == {"name": "kvaser_usb", "tseg1_min": 2, "tseg1_max": 128,
                                      "tseg2_min": 1, "tseg2_max": 32, "sjw_max": 32,
                                      "brp_min": 1, "brp_max": 8192, "brp_inc": 1}, can
    assert "data_bittiming_const" not in can
    assert link.xstats == {"bus_error": 11, "error_warning": 2, "error_passive": 1,
                           "bus_off": 0, "arbitration_lost": 4, "restarts": 3}
    assert link.stats["tx_dropped"] == 2 and link.stats["rx_over_errors"] == 5
    info = sc.link_info_from(link, {"driver": "kvaser_usb",
                                    "usb": {"path": "1-2", "vendor": "0bfd",
                                            "product_id": "0117", "serial": "12345",
                                            "product": "Leaf v3", "manufacturer": "Kvaser AB"}},
                             hw_stamps=True)
    assert info.state == "error-passive" and info.up and (info.tec, info.rec) == (136, 3)
    s = info.settings
    assert (s.bitrate, s.sample_point, s.fd, s.data_bitrate, s.data_sample_point) == (
        500000, 0.875, True, 2000000, 0.75), s
    assert s.berr_reporting and not s.listen_only and not s.one_shot and s.restart_ms == 100
    assert (s.tq, s.prop_seg, s.phase_seg1, s.phase_seg2) == (25, 34, 35, 10)
    assert info.caps == {"fd", "listen-only", "one-shot", "berr-reporting", "tx-flush",
                         "identify", "hw-timestamps"}, info.caps
    assert (info.restarts, info.bus_errors, info.arbitration_lost, info.clock) == (
        3, 11, 4, 80000000)
    assert info.hardware == "Kvaser AB Leaf v3 (kvaser_usb), serial 12345, usb 1-2", info.hardware
    assert info.detail["ctrlmode"] == ["berr-reporting", "fd"] and info.detail["tx_dropped"] == 2
    assert info.detail["bittiming_const"]["tseg1_max"] == 128, info.detail
    # down: stopped; a driver without one-shot; classic
    down = sc.parse_link(_link_message(ctrlmode=0x02, supported=0x12))._replace(flags=0)
    info = sc.link_info_from(down, {})
    assert info.state == "stopped" and not info.up and info.settings.listen_only
    assert not info.settings.fd and info.settings.data_bitrate == 0
    assert info.caps == {"listen-only", "berr-reporting", "tx-flush"}, info.caps
    # vcan: no CAN attributes
    a = sc._rtattr
    body = (sc._IFINFO.pack(0, 280, 3, sc.IFF_UP, 0) + a(sc.IFLA_IFNAME, b"vcan0\0")
            + a(sc.IFLA_MTU, struct.pack("=I", 72))
            + a(sc.IFLA_LINKINFO, a(sc.IFLA_INFO_KIND, b"vcan\0")))
    vcan = sc.parse_link(sc._NLMSG.pack(16 + len(body), sc.RTM_NEWLINK, 0, 1, 0) + body)
    info = sc.link_info_from(vcan, {})
    assert info.state == "error-active" and info.settings is None and info.caps == {"fd"}
    assert info.hardware == "virtual CAN (vcan)"
    print("rtnetlink: RTM_NEWLINK read into state, counters, bit timing, modes, supported "
          "modes, statistics; LinkInfo and caps  OK")


def test_rtnetlink_requests():
    settings = BusSettings(bitrate=250000, sample_point=0.8, fd=True, data_bitrate=4000000,
                           listen_only=False, one_shot=True, restart_ms=100)
    body = sc.newlink_settings(9, settings, supported=0x3F)
    _fam, _type, index, flags, change = sc._IFINFO.unpack_from(body)
    assert (index, flags, change) == (9, 0, 0)
    attrs = sc._attrs(body, sc._IFINFO.size)
    li = sc._attrs(attrs[sc.IFLA_LINKINFO])
    assert li[sc.IFLA_INFO_KIND] == b"can\0"
    data = sc._attrs(li[sc.IFLA_INFO_DATA])
    assert sc._bittiming(data[sc.IFLA_CAN_BITTIMING])["bitrate"] == 250000
    assert sc._bittiming(data[sc.IFLA_CAN_BITTIMING])["sample_point"] == 800
    assert sc._bittiming(data[sc.IFLA_CAN_DATA_BITTIMING])["bitrate"] == 4000000
    mask, mode = struct.unpack("=II", data[sc.IFLA_CAN_CTRLMODE])
    assert mask == 0x3A and mode == 0x08 | 0x10 | 0x20, (hex(mask), hex(mode))
    assert struct.unpack("=I", data[sc.IFLA_CAN_RESTART_MS]) == (100,)
    # a driver without one-shot: the mode is not named at all; classic: no data bit timing
    body = sc.newlink_settings(9, BusSettings(bitrate=500000, listen_only=True,
                                              berr_reporting=False), supported=0x12)
    data = sc._attrs(sc._attrs(sc._attrs(body, sc._IFINFO.size)[sc.IFLA_LINKINFO])[
        sc.IFLA_INFO_DATA])
    mask, mode = struct.unpack("=II", data[sc.IFLA_CAN_CTRLMODE])
    assert (mask, mode) == (0x12, 0x02), (hex(mask), hex(mode))
    assert sc.IFLA_CAN_DATA_BITTIMING not in data
    # explicit segments instead of a bit rate
    body = sc.newlink_settings(9, BusSettings(tq=125, prop_seg=6, phase_seg1=7, phase_seg2=2,
                                              sjw=1))
    data = sc._attrs(sc._attrs(sc._attrs(body, sc._IFINFO.size)[sc.IFLA_LINKINFO])[
        sc.IFLA_INFO_DATA])
    bt = sc._bittiming(data[sc.IFLA_CAN_BITTIMING])
    assert (bt["bitrate"], bt["tq"], bt["prop_seg"], bt["phase_seg2"]) == (0, 125, 6, 2), bt
    assert sc._IFINFO.unpack_from(sc.newlink_updown(4, True))[3:] == (sc.IFF_UP, sc.IFF_UP)
    assert sc._IFINFO.unpack_from(sc.newlink_updown(4, False))[3:] == (0, sc.IFF_UP)
    restart = sc._attrs(sc._attrs(sc._attrs(sc.newlink_restart(4), sc._IFINFO.size)[
        sc.IFLA_LINKINFO])[sc.IFLA_INFO_DATA])
    assert struct.unpack("=I", restart[sc.IFLA_CAN_RESTART]) == (1,)
    print("rtnetlink requests: bit timing, data bit timing, modes within what the driver "
          "has, restart time, up/down, restart  OK")


# ------------------------------------------------------------------------- with vcan
def test_identify_through_the_helper():
    class Helper:
        calls = []

        def identify(self, iface, seconds):
            self.calls.append((iface, seconds))

    b = sc.SocketCanBackend(_cfg("can0"))
    b.iface, b.index = "can0", 7
    b._link_data = lambda: sc.LinkData(*[None] * len(sc.LinkData._fields))._replace(kind="can")
    saved, helper = sc._helper, Helper()
    try:
        sc._helper = lambda: helper
        b.identify(9)
        assert helper.calls == [("can0", 9)], helper.calls
        sc._helper = lambda: None
        try:
            b.identify(5)
            raise AssertionError("blinked without the helper")
        except NotPermitted as e:
            assert "needs the ser2netweb helper" in str(e), e
    finally:
        sc._helper = saved
    print("identify: the helper blinks the adapter's LED (ethtool --identify); without it "
          "NotPermitted  OK")


def _cfg(channel="vcan0", fd=True, **tx):
    return CanBusConfig.from_dict({"name": channel, "adapter": {"backend": "socketcan",
                                                                "channel": channel},
                                   "bus": {"fd": fd, "listen_only": False},
                                   "tx": {"enabled": True, **tx}})


def _raw(channel="vcan0", fd=True, errors=False):
    s = socket.socket(sc.AF_CAN, socket.SOCK_RAW, sc.CAN_RAW)
    if fd:
        s.setsockopt(sc.SOL_CAN_RAW, sc.CAN_RAW_FD_FRAMES, 1)
    if errors:
        s.setsockopt(sc.SOL_CAN_RAW, sc.CAN_RAW_ERR_FILTER, 0x1FFFFFFF)
    s.bind((channel,))
    return s


def _drain(backend, want, timeout=3.0):
    got = []
    deadline = time.monotonic() + timeout
    while len(got) < want and time.monotonic() < deadline:
        got += backend.recv(0.1)
    return got


def vcan_frames_echo_and_stamps():
    b = sc.SocketCanBackend(_cfg())
    b.open()
    peer = _raw()
    before = time.time_ns()
    peer.send(sc.pack_frame(0x123, 0, 3, b"abc"))
    peer.send(sc.pack_frame(0x18DAF110 | CAN_EFF_FLAG, F_FD | F_BRS, 64, bytes(range(64))))
    peer.send(sc.pack_frame(0x7FF | CAN_RTR_FLAG, 0, 2, b""))
    can_id, data = error_frame(CAN_ERR_CRTL, ctrl=0x08, tec=96, rec=0)
    peer.send(sc.pack_frame(can_id, 0, 8, data))
    b.send(0x321, 0, 2, b"zz")
    b.send(0x322, F_FD, 12, bytes(12))
    got = _drain(b, 6)
    after = time.time_ns()
    assert len(got) == 6, got
    by_id = {r.can_id: r for r in got}
    fd = by_id[0x18DAF110 | CAN_EFF_FLAG]
    assert fd.flags & (F_FD | F_BRS) == F_FD | F_BRS and fd.data == bytes(range(64))
    assert by_id[0x7FF | CAN_RTR_FLAG].length == 2 and by_id[0x7FF | CAN_RTR_FLAG].data == b""
    err = by_id[can_id]
    assert err.data == data and not err.flags & F_TX, "error frames are nobody's"
    assert by_id[0x123].flags & F_TX and not by_id[0x123].own, "another program sent it"
    own = [r for r in got if r.own]
    assert [r.can_id for r in own] == [0x321, 0x322] and own[1].flags & F_FD
    assert all(before <= r.ts <= after for r in got), "the kernel's stamp, ns since the epoch"
    assert all(r.hw == 0 for r in got), "vcan has no adapter clock"
    assert all(r.dropped == 0 for r in got)
    peer.close()
    b.close()
    print("vcan: CAN FD, remote and error frames, the own echo (MSG_CONFIRM), frames of other "
          "programs (F_TX), kernel stamps  OK")


def vcan_overflow_counted():
    b = sc.SocketCanBackend(_cfg(fd=False))
    b.open()
    peer = _raw(fd=False)
    n = max(20000, b.rcvbuf // 200)
    for i in range(n):
        while True:
            try:
                peer.send(sc.pack_frame(0x100, 0, 4, i.to_bytes(4, "little")))
                break
            except OSError:   # ENOBUFS: the sender's own queue
                time.sleep(0.001)
    got = []
    while True:
        batch = b.recv(0.2)
        if not batch:
            break
        got += batch
    # the kernel tells the count with the next frame that gets into the buffer
    peer.send(sc.pack_frame(0x100, 0, 4, n.to_bytes(4, "little")))
    got += _drain(b, 1)
    dropped = sum(r.dropped for r in got)
    assert dropped > 0, (len(got), b.rcvbuf)
    assert dropped + len(got) == n + 1, (dropped, len(got), n)
    assert got[-1].dropped == dropped, "reported with the first frame after the loss"
    seq = [int.from_bytes(r.data, "little") for r in got]
    assert seq == sorted(seq)
    peer.close()
    b.close()
    print(f"vcan: {dropped} of {n} frames dropped by a full socket buffer, counted exactly "
          f"(SO_RXQ_OVFL; rcvbuf {b.rcvbuf} bytes)  OK")


def vcan_link_and_discovery():
    b = sc.SocketCanBackend(_cfg())
    b.open()
    info = b.link_info()
    assert info.name == "vcan0" and info.up and info.state == "error-active", info
    assert "fd" in info.caps and info.detail["kind"] == "vcan" and info.detail["mtu"] == 72
    assert info.detail["rcvbuf"] >= 200000, info.detail
    names = {a["name"]: a for a in sc.adapters()}
    assert {"vcan0", "vcan1"} <= set(names), names
    assert names["vcan1"]["kind"] == "vcan" and names["vcan1"]["fd"] and names["vcan1"]["up"]
    assert "vcan0" in sc.can_interfaces()
    listed = {a["channel"]: a for a in sc.list_adapters()}
    assert listed["vcan0"]["backend"] == "socketcan" and listed["vcan0"]["available"]
    assert listed["vcan0"]["caps"] == ["fd"] and listed["vcan0"]["serial"] == ""
    assert {"name", "hardware", "driver", "usb_path"} <= set(listed["vcan0"])
    assert sc.resolve("vcan1") == "vcan1"
    for call, what in ((lambda: sc.resolve("nocan7"), "no network interface nocan7"),
                       (lambda: sc.resolve("vcan0", serial="NOPE"), "serial number NOPE"),
                       (lambda: sc.resolve(""), "No CAN interface")):
        try:
            call()
            raise AssertionError(what)
        except AdapterMissing as e:
            assert what in str(e), e
    for call in (lambda: b.apply(BusSettings()), b.restart, lambda: b.identify(5)):
        try:
            call()
            raise AssertionError("vcan has no bit timing (nor an LED)")
        except NotSupported as e:
            assert "virtual CAN interface" in str(e), e
    b.flush_tx()   # nothing waits on vcan: a no-op
    b.close()
    lo = sc.SocketCanBackend(_cfg("lo"))
    try:
        lo.open()
        raise AssertionError("lo opened as a CAN interface")
    except NotSupported as e:
        assert "not a CAN interface" in str(e)
    try:
        b.recv(0.01)
        raise AssertionError("recv() after close()")
    except AdapterMissing:
        pass
    print("vcan: link info over rtnetlink (no privilege), adapters(), resolve(), the "
          "refusals for a virtual interface  OK")


SENDER = r"""
import socket, struct, sys, time
n, rate = int(sys.argv[1]), int(sys.argv[2])
s = socket.socket(29, socket.SOCK_RAW, 1)
s.bind(("vcan0",))
chunk = max(1, rate // 1000)
t0 = time.monotonic()
i = 0
while i < n:
    for _ in range(min(chunk, n - i)):
        s.send(struct.pack("=IBBBB8s", 0x100, 4, 0, 0, 0, i.to_bytes(4, "little")))
        i += 1
    delay = t0 + i / rate - time.monotonic()
    if delay > 0:
        time.sleep(delay)
print(f"{time.monotonic() - t0:.3f}")
"""


def vcan_burst_through_hub():
    from ser2netweb.can.hub import CanHub, LoopSink
    (n, rate), readers = BURST, 6
    hub = CanHub(_cfg(fd=False), log=LOG)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    hub.start()
    thread.start()

    async def consume(sink):
        got, last = 0, -1
        while got < n:
            item = await asyncio.wait_for(sink.get(), 20)
            if item[0] == "frames":
                for f in item[1]:
                    k = int.from_bytes(f.data, "little")
                    if k != last + 1:
                        raise AssertionError(f"frame {last + 1} missing (got {k})")
                    last = k
                    got += 1
            elif item[1] == "lost":
                raise AssertionError(f"a LoopSink dropped {item[2]['count']} frames")
        return got

    try:
        deadline = time.monotonic() + 5
        while hub.state != "running" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert hub.state == "running", hub.snapshot()
        sinks = [LoopSink(loop) for _ in range(readers)]
        for i, sink in enumerate(sinks):
            hub.open_session("native", f"reader{i}", "viewer", "", False, sink,
                             filters=((0x100, 0x7FF | CAN_EFF_FLAG | CAN_RTR_FLAG),))
        futures = [asyncio.run_coroutine_threadsafe(consume(s), loop) for s in sinks]
        sender = subprocess.run([sys.executable, "-c", SENDER, str(n), str(rate)],
                                capture_output=True, text=True, timeout=60)
        assert sender.returncode == 0, sender.stderr
        try:
            results = [f.result(30) for f in futures]
        finally:
            totals = hub.snapshot()["totals"]
            rcvbuf = hub.link().detail.get("rcvbuf")
            print(f"  (totals {totals}, rcvbuf {rcvbuf} bytes)")
    finally:
        hub.stop()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
    assert results == [n] * readers, results
    # (another program of this computer sent them through the adapter: transmitted frames)
    assert totals["dropped"] == 0 and totals["tx"] == n, (totals, rcvbuf)
    print(f"vcan: {n} frames at {rate}/s{' (under coverage)' if TRACED else ''} (sent in "
          f"{sender.stdout.strip()} s) through the hub to {readers} LoopSinks, none lost "
          f"(rcvbuf {rcvbuf} bytes)  OK")


def test_own_down_and_up():
    """The ENETDOWN of our own down and up (apply, flush_tx: kvaser_usb on Linux takes the
    interface down for either) is taken once and is no lost interface; any other is."""
    import errno as _errno
    if sys.platform == "win32":
        print("SKIP our own down and up: SocketCAN is Linux only")
        return

    class Sock:
        def __init__(self):
            self.errors = []

        def recvmsg(self, *_a):
            if self.errors:
                raise self.errors.pop(0)
            raise BlockingIOError()

    class Poll:
        def poll(self, _ms):
            return [(0, 1)]

    bus = CanBusConfig.from_dict({"name": "own", "adapter": {"backend": "socketcan",
                                                             "channel": "can9"}})
    b = sc.SocketCanBackend(bus)
    b._sock, b._poll, b.iface = Sock(), Poll(), "can9"
    down = OSError(_errno.ENETDOWN, "Network is down")
    b._sock.errors = [down]
    try:
        b.recv(0.01)
        raise AssertionError("a down that is not ours is a lost interface")
    except AdapterMissing:
        pass
    b._cycling(lambda: None)                 # our own down and up
    b._sock.errors = [down, down]
    assert b.recv(0.01) == [], "ours: taken once"
    try:
        b.recv(0.01)
        raise AssertionError("only once")
    except AdapterMissing:
        pass
    b._cycling(lambda: None)
    b._own_cycle_until = 0.0                 # too late: not ours any more
    b._sock.errors = [down]
    try:
        b.recv(0.01)
        raise AssertionError("an old cycle")
    except AdapterMissing:
        pass
    print("own down and up: its ENETDOWN is taken once, any other one is a lost interface  OK")


def main():
    test_own_down_and_up()
    logging.basicConfig(level=logging.WARNING)
    test_frames_pack_and_unpack()
    test_ancillary_data()
    test_rtnetlink_link()
    test_rtnetlink_requests()
    test_identify_through_the_helper()
    have = sys.platform.startswith("linux") and os.path.exists("/sys/class/net/vcan0") \
        and os.path.exists("/sys/class/net/vcan1")
    if not have:
        why = ("not Linux" if not sys.platform.startswith("linux")
               else "no vcan0/vcan1 (tools/in_netns.sh creates them)")
        if OPT_IN:
            print(f"FAIL SocketCAN tests on vcan requested (SER2NETWEB_VCAN_TESTS=1) but {why}")
            return 1
        print(f"SKIP SocketCAN tests on vcan0/vcan1: {why}; set SER2NETWEB_VCAN_TESTS=1 to "
              "fail instead")
    else:
        vcan_frames_echo_and_stamps()
        vcan_overflow_counted()
        vcan_link_and_discovery()
        vcan_burst_through_hub()
    print("\nPASS: the SocketCAN backend")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
