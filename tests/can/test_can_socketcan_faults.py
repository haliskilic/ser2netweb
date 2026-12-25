"""The Linux CAN backend (ser2netweb/can/socketcan.py) when things go wrong, and the paths a
vcan interface can't show.

Everywhere (pure functions, stand-ins for the sockets): recvmsg()'s ancillary data of
other levels, a 32-bit time_t layout and short items; RTM_NEWLINK messages that are short,
of another type, with attributes cut off, unknown states and short statistics; the data
phase given as segments; the replies of rtnetlink (another request's message skipped, a
header too short, the ACK, an error with the kernel's errno, NLMSG_DONE, a link that is
not there); the reader: a failure after some frames kept for the next call, a poll that
fails, short reads, the drop counter (growing, starting again), the adapter's clock, frames
of other programs; send(): a full queue, a frame refused, a lost interface; link_info(),
apply(), flush_tx() and restart() against a stand-in kernel: the down / set / up order (up
also after a refused set), EPERM through the helper (its refusal as it is, its socket
failing), NotPermitted without one, a restart the driver ignores (down and up); the
receive buffer: granted, forced, through the helper, the log line (once); a failed set-up
that leaves the interface down; discovery without
rtnetlink, a link that can't be read, by USB serial number or port (the first channel of
an adapter with several, or ":N"), a Kvaser's short one; the sysfs walk (driver, USB device, USB/IP) over a copy of
sysfs; NotSupported on Windows.

Linux: rtnetlink and ethtool against the kernel (a missing interface, EPERM for a change
without CAP_NET_ADMIN). With vcan0 (CI creates it: .github/workflows/ci.yml): opening on a kernel without
CAN FD frames (a CAN FD frame refused) or SO_TIMESTAMPING (SO_TIMESTAMPNS stamps), a bind
that fails, an interface gone between the check and the socket, the adapter's firmware and
clock in the link info. Without vcan that part prints a SKIP line; SER2NETWEB_VCAN_TESTS=1
makes it fail instead.

Run (in a network namespace of its own, see ci.yml): python3 tests/can/test_can_socketcan_faults.py
"""
import contextlib
import errno
import os
import socket
import struct
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import envvars
from ser2netweb.can import helperclient
from ser2netweb.can import socketcan as sc
from ser2netweb.can.backend import (AdapterMissing, BackendError, BusSettings, NotPermitted,
                                    NotSupported, TxQueueFull)
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, F_FD, F_TX

OPT_IN = envvars.get("SER2NETWEB_VCAN_TESTS") == "1"
LINUX = sys.platform.startswith("linux")


class _Proxy:
    """A module with some attributes replaced (only the module under test sees it)."""

    def __init__(self, real, **over):
        self._real, self._over = real, over

    def __getattr__(self, name):
        return self._over[name] if name in self._over else getattr(self._real, name)


@contextlib.contextmanager
def _swap(obj, name, value):
    saved = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield value
    finally:
        setattr(obj, name, saved)


def _raises(cls, fn, *args, contains=""):
    try:
        fn(*args)
    except cls as e:
        assert contains in str(e), (contains, str(e))
        return e
    raise AssertionError(f"{fn} did not raise {cls.__name__}")


def _cfg(channel="can0", fd=True, **adapter):
    return CanBusConfig.from_dict({"name": channel, "adapter": {"backend": "socketcan",
                                                                "channel": channel, **adapter},
                                   "bus": {"fd": fd, "listen_only": False},
                                   "tx": {"enabled": True}})


def _link(kind="can", name="can0", flags=sc.IFF_UP, mtu=72, **can):
    return sc.LinkData(7, name, flags, mtu, 10, "up", kind, can, {}, {})


def _nlmsg(kind, seq, payload=b"", flags=0):
    return sc._NLMSG.pack(sc._NLMSG.size + len(payload), kind, flags, seq, 0) + payload


def _newlink(name=b"can0", seq=1, extra=b""):
    body = (sc._IFINFO.pack(0, 280, 7, sc.IFF_UP, 0) + sc._rtattr(sc.IFLA_IFNAME, name + b"\0")
            + extra)
    return _nlmsg(sc.RTM_NEWLINK, seq, body)


# ------------------------------------------------------------------------- everywhere
def test_ancillary_edges():
    sw32 = struct.pack("=iiiiii", 1700000000, 5, 0, 0, 12, 34)
    assert sc.parse_ancillary([(sc.SOL_SOCKET, sc.SO_TIMESTAMPING_NEW, sw32)]) == (
        1700000000_000000005, 12_000000034, None), "32-bit time_t: three 8-byte timespecs"
    # another level's item, a stamp too short to be one, a short drop counter: ignored
    noise = [(sc.SOL_CAN_RAW, sc.SO_RXQ_OVFL, struct.pack("=I", 9)),
             (sc.SOL_SOCKET, sc.SO_TIMESTAMPING, bytes(20)),
             (sc.SOL_SOCKET, sc.SO_TIMESTAMPNS, bytes(8)),
             (sc.SOL_SOCKET, sc.SO_RXQ_OVFL, b"\x01\x00")]
    assert sc.parse_ancillary(noise) == (0, 0, None)
    # the last stamp of a kind wins; the counter is the kernel's running total
    both = [(sc.SOL_SOCKET, sc.SO_TIMESTAMPNS, struct.pack("=qq", 1, 2)),
            (sc.SOL_SOCKET, sc.SO_RXQ_OVFL, struct.pack("=I", 0xFFFFFFFF))]
    assert sc.parse_ancillary(both) == (1_000000002, 0, 0xFFFFFFFF)
    # a classic frame whose len8_dlc is out of range carries no raw DLC
    buf = sc._CAN_FRAME.pack(0x55, 8, 0, 0, 16, bytes(8))
    assert sc.unpack_frame(buf) == (0x55, 0, 8, bytes(8))
    buf = sc._CANFD_FRAME.pack(0x56, 200, sc.CANFD_FDF, 0, 0, bytes(64))
    assert sc.unpack_frame(buf)[2] == 64, "a length beyond 64 is cut to the frame"
    print("ancillary data: other levels, short items, a 32-bit time_t; frames: a raw DLC "
          "out of range, a CAN FD length beyond 64  OK")


def test_rtnetlink_message_edges():
    _raises(ValueError, sc.parse_link, b"\0" * 20, contains="short RTM_NEWLINK")
    msg = _newlink()
    _raises(ValueError, sc.parse_link, _nlmsg(sc.RTM_GETLINK, 1, msg[sc._NLMSG.size:]),
            contains=f"not RTM_NEWLINK: {sc.RTM_GETLINK}")
    # an attribute that claims more than there is ends the list; what came before stays
    a = sc._rtattr
    attrs = a(1, b"abcd") + struct.pack("=HH", 40, 2) + b"xy"
    assert sc._attrs(attrs) == {1: b"abcd"}
    assert sc._attrs(a(1, b"ok") + struct.pack("=HH", 2, 3) + a(4, b"zz")) == {1: b"ok"}, \
        "a length below the header ends it too"
    assert sc._bittiming(bytes(31)) is None and sc._bittiming_const(bytes(40)) is None
    assert sc._u32(b"\x01") is None
    # the driver's bit rate limit, an unknown operstate and CAN state, short statistics;
    # a vcan's IFLA_INFO_DATA (none of the CAN attributes) is not read as CAN's
    data = (a(sc.IFLA_CAN_BITRATE_MAX, struct.pack("=I", 1000000))
            + a(sc.IFLA_CAN_STATE, struct.pack("=I", 9))
            + a(sc.IFLA_CAN_CTRLMODE_EXT, a(2, struct.pack("=I", 1)))
            + a(sc.IFLA_CAN_BERR_COUNTER, b"\x01\x00"))
    info = (a(sc.IFLA_INFO_KIND, b"can\0") + a(sc.IFLA_INFO_DATA, data)
            + a(sc.IFLA_INFO_XSTATS, bytes(20)))
    link = sc.parse_link(_newlink(extra=a(sc.IFLA_OPERSTATE, b"\x09") + a(sc.IFLA_LINKINFO, info)
                                  + a(sc.IFLA_STATS64, bytes(64))))
    assert link.can == {"state": "unknown", "bitrate_max": 1000000}, link.can
    assert link.operstate == "9" and link.xstats == {} and link.stats == {}, link
    assert link.mtu == 0 and link.txqlen == 0
    vinfo = a(sc.IFLA_INFO_KIND, b"vcan\0") + a(sc.IFLA_INFO_DATA, data)
    vlink = sc.parse_link(_newlink(b"vcan0", extra=a(sc.IFLA_LINKINFO, vinfo)))
    assert (vlink.kind, vlink.can) == ("vcan", {}), vlink
    info = sc.link_info_from(vlink._replace(flags=0), {})
    assert info.state == "stopped" and not info.up and info.settings is None, info
    assert info.hardware == "virtual CAN (vcan)" and "tx-flush" not in info.caps
    print("rtnetlink messages: short, another type, attributes cut off, unknown states, short "
          "counters, a vcan's data; the bit rate limit  OK")


def test_newlink_data_segments():
    s = BusSettings(fd=True, tq=50, prop_seg=10, phase_seg1=15, phase_seg2=14, sjw=4,
                    data_tq=25, data_prop_seg=3, data_phase_seg1=4, data_phase_seg2=2,
                    data_sjw=2, listen_only=False)
    data = sc._attrs(sc._attrs(sc._attrs(sc.newlink_settings(3, s), sc._IFINFO.size)[
        sc.IFLA_LINKINFO])[sc.IFLA_INFO_DATA])
    assert sc._bittiming(data[sc.IFLA_CAN_BITTIMING]) == {
        "bitrate": 0, "sample_point": 0, "tq": 50, "prop_seg": 10, "phase_seg1": 15,
        "phase_seg2": 14, "sjw": 4, "brp": 0}
    assert sc._bittiming(data[sc.IFLA_CAN_DATA_BITTIMING]) == {
        "bitrate": 0, "sample_point": 0, "tq": 25, "prop_seg": 3, "phase_seg1": 4,
        "phase_seg2": 2, "sjw": 2, "brp": 0}, "the data phase's segments, no bit rate"
    # auto TDC without tdco where the data phase can't be told (no clock): the kernel's call
    can = {"tdc_const": {"tdco_min": 0, "tdco_max": 127}}
    assert sc.tdc_problem(BusSettings(fd=True, data_bitrate=2000000, tdc_mode="auto"), can) == ""
    assert sc.data_phase(BusSettings(fd=True, data_tq=10, data_prop_seg=1, data_phase_seg1=1,
                                     data_phase_seg2=1), {"clock": 40_000_000}) is None, \
        "a tq below one clock period is no prescaler"
    print("rtnetlink requests: the data phase as segments; auto TDC where the data phase is "
          "unknown left to the kernel  OK")


class _NlSock:
    """recv() hands out the queued datagrams; send() keeps what was sent."""

    def __init__(self, *replies):
        self.replies, self.sent, self.closed = list(replies), [], False

    def send(self, data):
        self.sent.append(bytes(data))
        return len(data)

    def recv(self, _size):
        return self.replies.pop(0)

    def close(self):
        self.closed = True


def _netlink(*replies):
    nl = sc.Netlink.__new__(sc.Netlink)
    nl._sock, nl._seq, nl._lock = _NlSock(*replies), 100, threading.Lock()
    return nl


def test_netlink_replies():
    # a message of an earlier request is skipped; the answer is the first message of ours
    old = _newlink(b"old0", seq=99)
    nl = _netlink(old + _newlink(b"can0", seq=101))
    assert nl.link(7).name == "can0"
    length, kind, flags, seq, _pid = sc._NLMSG.unpack_from(nl._sock.sent[0])
    assert (length, kind, flags, seq) == (16 + 16, sc.RTM_GETLINK, sc.NLM_F_REQUEST, 101)
    assert sc._IFINFO.unpack_from(nl._sock.sent[0], 16)[2] == 7
    # a header shorter than a header ends that datagram; the next one has the answer
    bad = struct.pack("=IHHII", 8, sc.RTM_NEWLINK, 0, 101, 0)
    nl = _netlink(bad + _newlink(b"lost", seq=101), _newlink(b"can1", seq=101))
    assert nl.link(7).name == "can1"
    # with an ACK asked for: every message until the ACK (an error of 0); an error with the
    # kernel's errno; NLMSG_DONE ends a list
    ack = _nlmsg(sc.NLMSG_ERROR, 101, struct.pack("=i", 0) + bytes(16))
    nl = _netlink(_newlink(b"a", seq=101) + _newlink(b"b", seq=101), ack)
    got = nl.request(sc.RTM_GETLINK, b"", sc.NLM_F_REQUEST | sc.NLM_F_ACK)
    assert [sc.parse_link(m).name for m in got] == ["a", "b"]
    nl = _netlink(_nlmsg(sc.NLMSG_ERROR, 101, struct.pack("=i", -errno.EBUSY) + bytes(16)))
    e = _raises(OSError, nl.set, sc.newlink_updown(7, False))
    assert e.errno == errno.EBUSY and e.strerror == os.strerror(errno.EBUSY), e
    nl = _netlink(_nlmsg(sc.NLMSG_ERROR, 101, struct.pack("=i", 0) + bytes(16)))
    assert nl.set(sc.newlink_updown(7, True)) is None
    assert sc._NLMSG.unpack_from(nl._sock.sent[0])[2] == sc.NLM_F_REQUEST | sc.NLM_F_ACK
    nl = _netlink(_nlmsg(sc.NLMSG_DONE, 101, bytes(4)))
    e = _raises(OSError, nl.link, 7, contains="no such interface")
    assert e.errno == errno.ENODEV
    nl.close()
    assert nl._sock.closed
    # the sequence number wraps
    nl = _netlink(_newlink(seq=0))
    nl._seq = 0xFFFFFFFF
    assert nl.link(7).name == "can0" and sc._NLMSG.unpack_from(nl._sock.sent[0])[3] == 0
    print("rtnetlink replies: another request's messages skipped, a short header, the ACK, "
          "the kernel's errno, NLMSG_DONE, no such link, the sequence wrapping  OK")


def test_sysfs_walk():
    if os.name != "posix":
        print("SKIP the sysfs walk: symbolic links of a POSIX file system")
        return
    with tempfile.TemporaryDirectory() as root:
        def put(path, text):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text + "\n")

        usb = os.path.join(root, "devices/platform/vhci_hcd.0/usb3/3-1")
        for name, text in (("idVendor", "0bfd"), ("idProduct", "0117"), ("serial", "12345"),
                           ("product", "Leaf Pro HS v2"), ("manufacturer", "Kvaser AB")):
            put(os.path.join(usb, name), text)
        intf = os.path.join(usb, "3-1:1.0")
        drivers = os.path.join(root, "bus/usb/drivers/kvaser_usb")
        os.makedirs(intf)
        os.makedirs(drivers)
        os.symlink(drivers, os.path.join(intf, "driver"))
        net = os.path.join(root, "class/net")
        for name, port in (("can0", "0"), ("can1", "1")):
            put(os.path.join(net, name, "dev_port"), port)
            put(os.path.join(net, name, "dev_id"), "0x0")
            os.symlink(intf, os.path.join(net, name, "device"))
        # an interface of a platform device without a driver link; one with a bad dev_port
        plat = os.path.join(root, "devices/platform/soc/2090000.can")
        os.makedirs(plat)
        os.makedirs(os.path.join(net, "can2"))
        os.symlink(plat, os.path.join(net, "can2", "device"))
        put(os.path.join(net, "can3", "dev_port"), "first")
        # (a name that is an absolute path joins as that path: the walk runs over the copy)
        info = sc._sys_info(os.path.join(net, "can1"))
        assert info["driver"] == "kvaser_usb" and info["via_usbip"], info
        assert (info["dev_port"], info["dev_id"]) == (1, 0), info
        assert info["usb"] == {"path": "3-1", "vendor": "0bfd", "product_id": "0117",
                               "serial": "12345", "product": "Leaf Pro HS v2",
                               "manufacturer": "Kvaser AB"}, info["usb"]
        assert sc._hardware(info, "can") == ("Kvaser AB Leaf Pro HS v2 (kvaser_usb), serial "
                                             "12345, usb 3-1 via USB/IP")
        li = sc.link_info_from(_link(), info)
        assert "identify" in li.caps and li.detail["usb"]["serial"] == "12345", li
        plain = sc._sys_info(os.path.join(net, "can2"))
        assert (plain["driver"], plain["usb"], plain["via_usbip"]) == ("", None, False), plain
        assert sc._hardware(plain, "can") == "can"
        assert sc._hardware({**plain, "usb": {**info["usb"], "manufacturer": "", "product": "",
                                              "serial": ""}}, "can") == \
            "USB 0bfd:0117 (can), usb 3-1"
        bad = sc._sys_info(os.path.join(net, "can3"))
        assert (bad["dev_port"], bad["dev_id"], bad["usb"]) == (0, 0, None), bad
        assert sc._read(os.path.join(root, "nothing")) == ""
    print("sysfs: driver, USB device (vendor, product, serial, port), USB/IP, dev_port; a "
          "platform device, a dev_port that is no number, a file that is not there  OK")


class _Kernel:
    """A stand-in for rtnetlink: link() from `link`, set() kept as (what, body); `fail`
    maps what ("down", "settings", "up", "restart") to an errno."""

    def __init__(self, link):
        self.link_data, self.sets, self.fail, self.reads = link, [], {}, 0

    def link(self, index):
        self.reads += 1
        if "link" in self.fail:
            raise OSError(self.fail["link"], os.strerror(self.fail["link"]))
        return self.link_data

    def set(self, body):
        attrs = sc._attrs(body, sc._IFINFO.size)
        if sc.IFLA_LINKINFO in attrs:
            data = sc._attrs(sc._attrs(attrs[sc.IFLA_LINKINFO])[sc.IFLA_INFO_DATA])
            what = "restart" if sc.IFLA_CAN_RESTART in data else "settings"
        else:
            what = "up" if sc._IFINFO.unpack_from(body)[3] & sc.IFF_UP else "down"
        self.sets.append((what, body))
        if what in self.fail:
            code = self.fail[what]
            raise OSError(code, os.strerror(code))
        if what == "restart" and self.after_restart:
            self.link_data = self.after_restart
        if what == "up" and self.after_up:
            self.link_data = self.after_up

    after_restart = after_up = None

    def calls(self):
        return [w for w, _b in self.sets]


class _Helper:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def _do(self, *call):
        self.calls.append(call)
        if self.fail is not None:
            raise self.fail

    def configure(self, iface, settings):
        self._do("configure", iface, settings.bitrate)

    def flush(self, iface):
        self._do("flush", iface)

    def restart(self, iface):
        self._do("restart", iface)

    def raise_rcvbuf(self, sock, size):
        self._do("rcvbuf", size)
        return 2 * size


def _backend(kernel, iface="can0", index=7):
    b = sc.SocketCanBackend(_cfg(iface))
    b.iface, b.index = iface, index
    b._netlink = lambda call: call(kernel)
    return b


def test_apply_flush_restart():
    if sys.platform == "win32":
        print("SKIP apply / flush / restart: SocketCAN is Linux only")
        return
    full = dict(ctrlmode_supported=0x7FF, ctrlmode=sc.CAN_CTRLMODE_BERR_REPORTING,
                state="error-active")
    s = BusSettings(bitrate=250000, sample_point=0.8, listen_only=False)
    # with CAP_NET_ADMIN (the kernel takes it): down, the settings, up
    k = _Kernel(_link(**full))
    b = _backend(k)
    b.apply(s)
    assert k.calls() == ["down", "settings", "up"], k.calls()
    data = sc._attrs(sc._attrs(sc._attrs(k.sets[1][1], sc._IFINFO.size)[sc.IFLA_LINKINFO])[
        sc.IFLA_INFO_DATA])
    assert sc._bittiming(data[sc.IFLA_CAN_BITTIMING])["bitrate"] == 250000
    assert all(sc._IFINFO.unpack_from(body)[2] == 7 for _w, body in k.sets)
    # the reader's ENETDOWN of that down and up is taken once, as ours
    assert b._own_cycle(OSError(errno.ENETDOWN, "down")) and \
        not b._own_cycle(OSError(errno.ENETDOWN, "down"))
    # settings the driver refuses: up again all the same, and the kernel's reason
    k = _Kernel(_link(**full))
    k.fail["settings"] = errno.EINVAL
    _raises(BackendError, _backend(k).apply, s,
            contains="Changing the settings of can0 failed: Invalid argument.")
    assert k.calls() == ["down", "settings", "up"], k.calls()
    # without CAP_NET_ADMIN: the helper; its refusal as it is; its socket failing
    for fail, cls, text in (
            (None, None, ""),
            (helperclient.HelperNotPermitted("can0 is not on the helper's allow-list."),
             NotPermitted, "allow-list"),
            (ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"), BackendError,
             "Changing the settings of can0 through the helper failed: [Errno")):
        k = _Kernel(_link(**full))
        k.fail["down"] = errno.EPERM
        helper = _Helper(fail)
        with _swap(sc, "_helper", lambda: helper):
            if cls is None:
                _backend(k).apply(s)
            else:
                e = _raises(cls, _backend(k).apply, s, contains=text)
                assert e is not fail or cls is NotPermitted
        assert k.calls() == ["down"] and helper.calls == [("configure", "can0", 250000)], \
            (k.calls(), helper.calls)
    k = _Kernel(_link(**full))
    k.fail["down"] = errno.EACCES
    with _swap(sc, "_helper", lambda: None):
        _raises(NotPermitted, _backend(k).apply, s,
                contains="Changing the settings of can0 needs the ser2netweb helper (or "
                         "ser2netweb running with CAP_NET_ADMIN)")
    # flush_tx: down and up (directly, or the helper's flush)
    k = _Kernel(_link(**full))
    _backend(k).flush_tx()
    assert k.calls() == ["down", "up"], k.calls()
    k.sets.clear()
    k.fail["down"] = errno.EPERM
    helper = _Helper()
    with _swap(sc, "_helper", lambda: helper):
        _backend(k).flush_tx()
    assert k.calls() == ["down"] and helper.calls == [("flush", "can0")]
    k.fail["down"] = errno.EIO
    _raises(BackendError, _backend(k).flush_tx,
            contains="Flushing the transmit queue of can0 failed: Input/output error.")
    # restart: only from bus-off
    k = _Kernel(_link(**full))
    _raises(BackendError, _backend(k).restart,
            contains="can0 is not in bus-off: there is nothing to restart.")
    assert k.sets == []
    k = _Kernel(_link(**{**full, "state": "bus-off"}))
    k.after_restart = _link(**full)
    _backend(k).restart()
    assert k.calls() == ["restart"], "out of bus-off: no down and up"
    # a driver that ignores the request (or refuses it): down and up start the chip again
    for code in (None, errno.EOPNOTSUPP):
        k = _Kernel(_link(**{**full, "state": "bus-off"}))
        if code:
            k.fail["restart"] = code
        k.after_up = _link(**full)
        _backend(k).restart()
        assert k.calls() == ["restart", "down", "up"], (code, k.calls())
    k = _Kernel(_link(**{**full, "state": "bus-off"}))
    k.fail["restart"] = errno.EPERM
    helper = _Helper()
    with _swap(sc, "_helper", lambda: helper):
        _backend(k).restart()
    assert k.calls() == ["restart"] and helper.calls == [("restart", "can0")]
    # the link can't be read: the adapter is gone; not open: nothing to read
    k = _Kernel(_link(**full))
    k.fail["link"] = errno.ENODEV
    _raises(AdapterMissing, _backend(k).apply, s,
            contains="The network interface can0 is gone: No such device.")
    _raises(AdapterMissing, _backend(k, index=0).flush_tx, contains="not open")
    print("apply / flush_tx / restart: down, set, up (up also after a refused set); EPERM "
          "through the helper (its refusal kept, its socket failing), NotPermitted without "
          "one; a restart the driver ignores: down and up  OK")


class _Sock:
    """recvmsg() hands out the queued items (a tuple, or an exception); send() keeps the
    frames, or raises `send_error`."""

    def __init__(self, *items):
        self.items, self.sent, self.send_error, self.close_error = list(items), [], None, None

    def recvmsg(self, *_a):
        if not self.items:
            raise BlockingIOError()
        item = self.items.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def send(self, data, flags=0):
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((bytes(data), flags))
        return len(data)

    def close(self):
        if self.close_error is not None:
            raise self.close_error


class _Poll:
    def __init__(self):
        self.error = None

    def poll(self, _ms):
        if self.error is not None:
            raise self.error
        return [(3, 1)]


def _rx(can_id, data=b"\x01\x02", msg_flags=0, sw=(1700000000, 1), hw=(0, 0), drops=None):
    anc = [(sc.SOL_SOCKET, sc.SO_TIMESTAMPING,
            struct.pack("=qqqqqq", sw[0], sw[1], 0, 0, hw[0], hw[1]))]
    if drops is not None:
        anc.append((sc.SOL_SOCKET, sc.SO_RXQ_OVFL, struct.pack("=I", drops)))
    return sc.pack_frame(can_id, 0, len(data), data), anc, msg_flags, None


def test_reader_and_writer():
    if sys.platform == "win32":
        print("SKIP the reader and writer: SocketCAN is Linux only")
        return
    b = sc.SocketCanBackend(_cfg("can9"))
    b.iface, b.index = "can9", 9
    sock, poll = _Sock(), _Poll()
    b._sock, b._poll = sock, poll
    gone = OSError(errno.ENODEV, "No such device")
    sock.items = [_rx(0x100, drops=5), (b"\x00" * 8, [], 0, None),    # (a short read: skipped)
                  _rx(0x101, drops=5), _rx(0x102, drops=9, hw=(3, 4)),
                  _rx(0x103, drops=2, msg_flags=sc.MSG_DONTROUTE),
                  _rx(0x104 | CAN_ERR_FLAG, data=bytes(8), msg_flags=sc.MSG_DONTROUTE),
                  _rx(0x105, msg_flags=sc.MSG_CONFIRM | sc.MSG_DONTROUTE, sw=(0, 0)), gone]
    before = time.time_ns()
    got = b.recv(0.01)
    assert [r.can_id for r in got] == [0x100, 0x101, 0x102, 0x103, 0x104 | CAN_ERR_FLAG, 0x105]
    assert [r.dropped for r in got] == [5, 0, 4, 0, 0, 0], "growing; started again: none"
    assert got[2].hw == 3_000000004 and got[0].hw == 0 and got[0].ts == 1700000000_000000001
    assert got[3].flags & F_TX and not got[3].own, "another program sent it through can9"
    assert not got[4].flags & F_TX, "error frames are nobody's"
    assert got[5].own and not got[5].flags & F_TX and got[5].ts >= before, \
        "the own echo; no stamp: the time it was read"
    # the failure after those frames comes with the next call
    _raises(AdapterMissing, b.recv, 0.01, contains="The network interface can9 is gone.")
    assert b.recv(0.01) == [], "then the socket is read again"
    # ... unless it is the ENETDOWN of our own down and up
    down = OSError(errno.ENETDOWN, "Network is down")
    sock.items = [_rx(0x200), down, _rx(0x201)]
    b._cycling(lambda: None)
    assert [r.can_id for r in b.recv(0.01)] == [0x200]
    assert [r.can_id for r in b.recv(0.01)] == [0x201], "ours: read on"
    # the poll itself failing
    poll.error = OSError(errno.EBADF, "Bad file descriptor")
    _raises(AdapterMissing, b.recv, 0.01, contains="is gone")
    b._cycling(lambda: None)
    poll.error = down
    assert b.recv(0.01) == [], "our own down and up"
    _raises(AdapterMissing, b.recv, 0.01, contains="The network interface can9 went down.")
    poll.error = None
    assert b._seen_hw, "a frame stamped by the adapter's clock"
    # send(): the frame with MSG_DONTWAIT; a full queue; a refused frame; a lost interface
    b.send(0x123 | CAN_EFF_FLAG, F_FD, 12, bytes(range(12)))
    frame, flags = sock.sent[-1]
    assert flags == sc.MSG_DONTWAIT and sc.unpack_frame(frame) == (
        0x123 | CAN_EFF_FLAG, F_FD, 12, bytes(range(12)))
    for error, cls, text in (
            (BlockingIOError(), TxQueueFull, "The transmit queue of can9 is full."),
            (InterruptedError(), TxQueueFull, "is full"),
            (OSError(errno.ENOBUFS, "No buffer space"), TxQueueFull, "is full"),
            (OSError(errno.EINVAL, "Invalid argument"), BackendError,
             "can9 refused the frame (a CAN FD frame while CAN FD is off?)."),
            (OSError(errno.ENXIO, "No such device or address"), AdapterMissing, "is gone"),
            (OSError(errno.ENETDOWN, "Network is down"), AdapterMissing, "went down"),
            (OSError(errno.EIO, "Input/output error"), BackendError,
             "can9: Input/output error.")):
        sock.send_error = error
        e = _raises(cls, b.send, 0x1, 0, 1, b"x", contains=text)
        assert cls is not BackendError or type(e) is BackendError, e
    # close(): a socket that fails to close, then nothing left
    sock.close_error = OSError(errno.EBADF, "Bad file descriptor")
    k = _Kernel(_link())
    b._nl = k
    k.close = lambda: setattr(k, "closed", True)
    b.close()
    assert b._sock is None and b._nl is None and k.closed
    b.close()
    _raises(AdapterMissing, b.recv, 0.01, contains="The CAN interface is closed.")
    _raises(AdapterMissing, b.send, 0x1, 0, 0, b"", contains="The CAN interface is closed.")
    print("reader: a failure after some frames kept for the next call, the poll failing, short "
          "reads, the drop counter, the adapter's clock, frames of others, own echoes; send(): "
          "a full queue, a refused frame, a lost interface; close() twice  OK")


def test_failed_down_and_up():
    """A set-up that fails and leaves the interface down is not our own cycle: the reader
    reports the interface down, so the hub goes on looking at it. A restart is one."""
    if sys.platform == "win32":
        print("SKIP a failed down and up: SocketCAN is Linux only")
        return
    full = dict(ctrlmode_supported=0x7FF, ctrlmode=0, state="stopped")
    s = BusSettings(bitrate=250000, listen_only=False)

    def backend(kernel):
        b = _backend(kernel)
        b._sock, b._poll = _Sock(), _Poll()
        return b

    def enetdown():
        return OSError(errno.ENETDOWN, "Network is down")

    # refused before anything happened (no helper), on an interface that is down
    k = _Kernel(_link(flags=0, **full))
    k.fail["down"] = errno.EPERM
    b = backend(k)
    with _swap(sc, "_helper", lambda: None):
        _raises(NotPermitted, b.apply, s)
    b._sock.items.append(enetdown())        # (what a socket bound to it reports, once)
    _raises(AdapterMissing, b.recv, 0.01, contains="went down")
    # down, then it can't come up: the reader has passed over the down by then
    k = _Kernel(_link(flags=0, **full))
    k.fail["up"] = errno.EINVAL
    b = backend(k)
    k_set = k.set

    def read_meanwhile(body):
        k_set(body)
        if k.calls() == ["down"]:
            b._sock.items.append(enetdown())
            assert b.recv(0.01) == [], "ours so far"

    k.set = read_meanwhile
    _raises(BackendError, b.apply, s, contains="Invalid argument")
    _raises(AdapterMissing, b.recv, 0.01, contains="went down")
    # the settings refused, and an interface without bit timing refuses to come up too: the
    # refusal of the settings is what is told
    k = _Kernel(_link(flags=0, **full))
    k.fail.update(settings=errno.EOPNOTSUPP, up=errno.EINVAL)
    _raises(BackendError, backend(k).apply, s,
            contains=f"failed: {os.strerror(errno.EOPNOTSUPP)}.")
    assert k.calls() == ["down", "settings", "up"], k.calls()
    # refused, but up again with what it had: nothing to report
    k = _Kernel(_link(**full))
    k.fail["settings"] = errno.EINVAL
    b = backend(k)
    _raises(BackendError, b.apply, s)
    b._sock.items.append(enetdown())
    assert b.recv(0.01) == [], "our own down and up, though refused"
    # a restart that needs down and up
    k = _Kernel(_link(**{**full, "state": "bus-off"}))
    k.after_up = _link(**full)
    b = backend(k)
    b.restart()
    assert k.calls() == ["restart", "down", "up"], k.calls()
    b._sock.items.append(enetdown())
    assert b.recv(0.01) == [], "a restart's own down is no lost interface"
    print("a set-up that leaves the interface down is reported, with the settings' own "
          "refusal; a restart's down and up is ours  OK")


def test_link_info_paths():
    if sys.platform == "win32":
        print("SKIP link_info: SocketCAN is Linux only")
        return
    k = _Kernel(_link(ctrlmode_supported=sc.CAN_CTRLMODE_FD, ctrlmode=sc.CAN_CTRLMODE_FD,
                      state="error-warning"))
    b = _backend(k)
    b.rcvbuf, b._seen_hw = 425984, True
    info = b.link_info()
    assert info.state == "error-warning" and "hw-timestamps" in info.caps, info
    assert info.detail["rcvbuf"] == 425984 and "firmware" not in info.detail
    for code, cls, text in ((errno.ENODEV, AdapterMissing, "The network interface can0 is gone."),
                            (errno.ENXIO, AdapterMissing, "is gone"),
                            (errno.EIO, BackendError,
                             "Reading the state of can0 failed: Input/output error.")):
        k.fail["link"] = code
        e = _raises(cls, b.link_info, contains=text)
        assert cls is AdapterMissing or type(e) is BackendError
    _raises(AdapterMissing, _backend(k, index=0).link_info,
            contains="The CAN interface is not open.")
    print("link_info: the state, the adapter's clock seen, the receive buffer; a link that is "
          "gone, one that can't be read, an adapter not open  OK")


class _BufSock:
    """getsockopt / setsockopt of SO_RCVBUF and SO_RCVBUFFORCE as a kernel would answer."""

    def __init__(self, rmem_max, force=False, refuse_set=False):
        self.size, self.rmem_max, self.force, self.refuse_set = 0, rmem_max, force, refuse_set

    def setsockopt(self, level, opt, value):
        assert level == sc.SOL_SOCKET
        if opt == sc.SO_RCVBUF:
            if self.refuse_set:
                raise OSError(errno.EINVAL, "Invalid argument")
            self.size = 2 * min(value, self.rmem_max)
        elif opt == sc.SO_RCVBUFFORCE:
            if not self.force:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            self.size = 2 * value

    def getsockopt(self, level, opt):
        return self.size


def test_receive_buffer():
    log = []
    b = sc.SocketCanBackend(_cfg("can0"), log=log.append)
    assert b._raise_rcvbuf(_BufSock(16 << 20), "can0") == 16 << 20 and log == [], \
        "net.core.rmem_max large enough"
    assert b._raise_rcvbuf(_BufSock(106496, force=True), "can0") == 16 << 20 and log == [], \
        "CAP_NET_ADMIN: SO_RCVBUFFORCE"
    with _swap(sc, "_helper", lambda: _Helper()):
        assert b._raise_rcvbuf(_BufSock(106496), "can0") == 16 << 20 and log == [], \
            "the helper forces it"
    sock = _BufSock(106496, refuse_set=True)
    sock.size = 212992
    with _swap(sc, "_helper", lambda: _Helper(fail=helperclient.HelperError("no rights"))):
        assert b._raise_rcvbuf(sock, "can0") == 212992
    assert log[0] == "the helper could not raise the receive buffer of can0: no rights", log
    assert log[1] == ("the receive buffer of can0 is 212992 bytes (net.core.rmem_max), about "
                      "212 frames; at 20000 frames/s a pause of the reader longer than 10 ms "
                      "loses frames (the helper, or a larger net.core.rmem_max, raises it)"), log
    log.clear()
    with _swap(sc, "_helper", lambda: None):
        assert b._raise_rcvbuf(_BufSock(2000), "vcan0") == 4000
    assert len(log) == 1 and "about 4 frames" in log[0] and "longer than 1 ms" in log[0], log
    # an interface that is down is opened every 2 s: the same line is logged once
    with _swap(sc, "_helper", lambda: None):
        for _i in range(3):
            assert b._raise_rcvbuf(_BufSock(2000), "vcan0") == 4000
    assert len(log) == 1, log
    print("receive buffer: granted, forced, through the helper; the helper failing and the "
          "limit logged with what it means  OK")


def test_helper_lookup():
    sentinel = object()
    with _swap(helperclient, "get", lambda: sentinel):
        assert sc._helper() is sentinel

    def broken():
        raise RuntimeError("socket path problem")

    with _swap(helperclient, "get", broken):
        assert sc._helper() is None, "a helper client that fails is no helper"

    def no_module(name):
        raise ImportError(name)

    with _swap(sc, "importlib", _Proxy(sc.importlib, import_module=no_module)):
        assert sc._helper() is None, "no helper client in this build"
    print("the helper: its client's get(), None when it fails or is not there  OK")


class _NoNetlink:
    def __init__(self):
        raise PermissionError(errno.EACCES, "Permission denied")


class _GoneNetlink:
    closed = 0
    asked: list = []

    def link(self, index):
        _GoneNetlink.asked.append(index)
        raise OSError(errno.ENODEV, "No such device")

    def close(self):
        _GoneNetlink.closed += 1


def test_discovery_faults():
    linux = _Proxy(sys, platform="linux")

    def no_dir(path):
        raise PermissionError(errno.EACCES, "Permission denied", path)

    with _swap(sc, "os", _Proxy(os, listdir=no_dir)):
        assert sc.can_interfaces() == [], "no /sys/class/net to read"
    with _swap(sc, "sys", linux), _swap(sc, "can_interfaces", lambda: ["ghost0"]), \
            _swap(sc, "socket", _Proxy(socket, if_nametoindex=lambda name: 4242)):
        for nl in (_NoNetlink, _GoneNetlink):
            with _swap(sc, "Netlink", nl):
                (a,) = sc.adapters()
            assert (a["name"], a["kind"], a["up"], a["fd"], a["modes"], a["lacks"]) == (
                "ghost0", "", False, False, None, []), a
            assert a["hardware"] == "CAN interface" and a["usb"] is None, a
        assert _GoneNetlink.closed == 1 and _GoneNetlink.asked == [4242], \
            "the link asked for, and the rtnetlink socket closed again"
    # by USB serial number or port: the interface named if it is one of the adapter's,
    # else the adapter's first channel (dev_port order)
    usb_a = {"path": "1-2", "serial": "S1"}
    usb_b = {"path": "1-3", "serial": "S2"}
    found = [{"name": "can7", "usb": usb_a, "dev_port": 1, "dev_id": 0},
             {"name": "can6", "usb": usb_a, "dev_port": 0, "dev_id": 0},
             {"name": "can5", "usb": usb_b, "dev_port": 0, "dev_id": 0},
             {"name": "vcan0", "usb": None, "dev_port": 0, "dev_id": 0}]
    with _swap(sc, "adapters", lambda: found):
        assert sc.resolve("can7", serial="S1") == "can7"
        assert sc.resolve("can0", serial="S1") == "can6", "renumbered: its first channel"
        assert sc.resolve("", usb_path="1-3") == "can5"
        assert sc.resolve("can9", serial="S2", usb_path="1-3") == "can5"
        _raises(AdapterMissing, sc.resolve, "can6", "S1", "1-3",
                contains="No CAN adapter with serial number S1 and USB port 1-3 is plugged in.")
        _raises(AdapterMissing, sc.resolve, "can6", "", "2-1",
                contains="No CAN adapter with USB port 2-1 is plugged in.")
        # ":N": channel N, whatever the interfaces are called now
        for channel in ("can0", "can6", "can7", ""):
            assert sc.resolve(channel, serial="S1:0") == "can6", channel
            assert sc.resolve(channel, serial="S1:1") == "can7", channel
        assert sc.resolve("can0", usb_path="1-2:1") == "can7"
        assert sc.resolve("can0", serial="S1:1", usb_path="1-2") == "can7"
        _raises(AdapterMissing, sc.resolve, "can6", "S1:2", contains="serial number S1:2")
        # without it: said when the name is no longer one of the adapter's channels
        said = []
        assert sc.resolve("can6", "S1", "", said.append) == "can6" and not said
        assert sc.resolve("can5", "S2", "", said.append) == "can5" and not said
        assert sc.resolve("can1", "S1", "", said.append) == "can6"
        assert len(said) == 1 and "S1:0" in said[0] and "can6, can7" in said[0], said
    # a driver that numbers no ports: by their order; a serial number with a colon of its own
    found = [{"name": n, "usb": {"path": "1-4", "serial": "A:1"}, "dev_port": 0, "dev_id": 0}
             for n in ("can3", "can2")]
    with _swap(sc, "adapters", lambda: found):
        assert sc.resolve("", serial="A:1") == "can2" and sc.resolve("", "A:1:1") == "can3"
    # a Kvaser by the serial number alone, as CANlib and Kvaser's label tell it
    def leaf(name, serial, path, vendor="0bfd", port=0):
        return {"name": name, "usb": {"path": path, "serial": serial, "vendor": vendor},
                "dev_port": port, "dev_id": 0}

    found = [leaf("can0", "014244-27449", "1-1"), leaf("can1", "009999-00042", "1-2"),
             leaf("can2", "009999-00042", "1-2", port=1), leaf("can3", "X-77", "1-3", "1d50"),
             leaf("can4", "000001-55", "1-5"), leaf("can5", "000002-55", "1-6")]
    with _swap(sc, "adapters", lambda: found):
        assert sc.resolve("", "014244-27449") == sc.resolve("", "27449") == "can0"
        assert sc.resolve("", "42") == "can1" and sc.resolve("", "42:1") == "can2"
        for serial in ("77", "55", "2744"):       # (another vendor's, two adapters', part)
            _raises(AdapterMissing, sc.resolve, "", serial, contains=f"number {serial} ")
        assert sc.resolve("", "55", "1-6") == "can5", "the port tells the two apart"
    # two adapters with one serial number: the USB port says which, then ":N" its channel
    for ports in ((0, 1), (0, 0)):               # (a driver that numbers its ports, or not)
        found = [leaf(f"can{2 * i + n}", "S1", f"1-{i + 1}", "1d50", ports[n])
                 for i in (0, 1) for n in (0, 1)]
        with _swap(sc, "adapters", lambda found=found: found):
            for i, path in enumerate(("1-1", "1-2")):
                for n in (0, 1):
                    want = f"can{2 * i + n}"
                    for serial, port in ((f"S1:{n}", path), ("S1", f"{path}:{n}"),
                                         (f"S1:{n}", f"{path}:{n}"), ("", f"{path}:{n}")):
                        got = sc.resolve("x", serial, port)
                        assert got == want, (ports, serial, port, got, want)
            _raises(AdapterMissing, sc.resolve, "x", "S1:0", "1-1:1", contains="S1:0 and")
            # without the port: a channel N of either, and it is said
            for serial, want in (("S1:1", "can1"), ("S1", "can0")):
                said = []
                assert sc.resolve("x", serial, "", said.append) == want, serial
                assert len(said) == 1 and "1-1, 1-2" in said[0] and want in said[0], said
                assert "serial number S1: " in said[0], said
                assert sc.resolve("can3", serial, "", said.append) == "can3" and len(said) == 1
    print("discovery: no /sys/class/net, no rtnetlink, a link that can't be read; resolving "
          "by serial number and port (an adapter with several channels)  OK")


def test_windows_refusals():
    with contextlib.ExitStack() as stack:
        if sys.platform != "win32":
            stack.enter_context(_swap(sc, "sys", _Proxy(sys, platform="win32")))
        _raises(NotSupported, sc.Netlink, contains="rtnetlink is a Linux interface.")
        assert sc.adapters() == [] and sc.list_adapters() == []
        assert sc._hw_timestamps(None, "can0") is None and sc._firmware(None, "can0") == ""
        b = sc.SocketCanBackend(_cfg("can0"))
        for call in (b.open, lambda: b.recv(0.1), lambda: b.send(1, 0, 0, b""), b.link_info):
            _raises(NotSupported, call, contains="SocketCAN adapters are a Linux feature.")
    print("Windows: rtnetlink, discovery, ethtool and the backend's calls refused or empty  OK")


# ------------------------------------------------------------------------- Linux kernel
def kernel_rtnetlink_and_ethtool():
    nl = sc.Netlink()
    try:
        lo = nl.link(socket.if_nametoindex("lo"))
        assert lo.name == "lo" and lo.kind == "" and lo.can == {}, lo
        e = _raises(OSError, nl.link, 0x7FFFFFF0)
        assert e.errno == errno.ENODEV, e
        # a change that changes nothing: EPERM without CAP_NET_ADMIN, else just the ACK
        try:
            assert nl.set(sc._IFINFO.pack(0, 0, lo.ifindex, 0, 0)) is None
            print("  (this process has CAP_NET_ADMIN: the kernel acknowledged a no-op change)")
        except PermissionError as e:
            assert e.errno == errno.EPERM, e
    finally:
        nl.close()
    b = sc.SocketCanBackend(_cfg("ghost0"))
    b.iface, b.index = "ghost0", 0x7FFFFFF0
    _raises(AdapterMissing, b.link_info, contains="The network interface ghost0 is gone.")
    _raises(AdapterMissing, b.flush_tx, contains="The network interface ghost0 is gone: ")
    b.close()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        assert sc._hw_timestamps(udp, "ghost0") is None and sc._firmware(udp, "ghost0") == ""
        assert sc._hw_timestamps(udp, "lo") in (False, None)
    finally:
        udp.close()
    print("kernel: rtnetlink reads lo, says ENODEV for a missing link and EPERM for a change "
          "without CAP_NET_ADMIN; ethtool on a missing interface: nothing  OK")


# ------------------------------------------------------------------------- with vcan
class _FlakySock(socket.socket):
    """A raw CAN socket whose setsockopt() refuses `refuse` (option -> errno) and whose
    bind() fails with `bind_errno`."""
    refuse: dict = {}
    bind_errno = 0
    made: list = []

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        _FlakySock.made.append(self)

    def setsockopt(self, level, opt, value, *rest):
        code = self.refuse.get((level, opt))
        if code:
            raise OSError(code, os.strerror(code))
        return super().setsockopt(level, opt, value, *rest)

    def bind(self, address):
        if self.bind_errno:
            raise OSError(self.bind_errno, os.strerror(self.bind_errno))
        return super().bind(address)


@contextlib.contextmanager
def _flaky(refuse=None, bind_errno=0, **over):
    _FlakySock.refuse, _FlakySock.bind_errno, _FlakySock.made = refuse or {}, bind_errno, []
    with _swap(sc, "socket", _Proxy(socket, socket=_FlakySock, **over)):
        yield


def _drain(b, want, timeout=3.0):
    got, deadline = [], time.monotonic() + timeout
    while len(got) < want and time.monotonic() < deadline:
        got += b.recv(0.1)
    return got


def _peer(fd=True):
    s = socket.socket(sc.AF_CAN, socket.SOCK_RAW, sc.CAN_RAW)
    if fd:
        s.setsockopt(sc.SOL_CAN_RAW, sc.CAN_RAW_FD_FRAMES, 1)
    s.bind(("vcan0",))
    return s


def vcan_open_variants():
    # a kernel without CAN FD frames on raw sockets: classic frames only, a CAN FD one refused
    with _flaky({(sc.SOL_CAN_RAW, sc.CAN_RAW_FD_FRAMES): errno.ENOPROTOOPT}):
        b = sc.SocketCanBackend(_cfg("vcan0"))
        b.open()
    peer = _peer()
    try:
        peer.send(sc.pack_frame(0x10, F_FD, 16, bytes(16)))   # (not for a classic socket)
        peer.send(sc.pack_frame(0x11, 0, 2, b"ok"))
        got = _drain(b, 1)
        assert [(r.can_id, r.data) for r in got] == [(0x11, b"ok")], got
        _raises(BackendError, b.send, 0x12, F_FD, 12, bytes(12),
                contains="vcan0 refused the frame (a CAN FD frame while CAN FD is off?).")
        b.send(0x13, 0, 1, b"c")
        assert [r.own for r in _drain(b, 1)] == [True]
    finally:
        b.close()
    # no SO_TIMESTAMPING: SO_TIMESTAMPNS stamps the frames all the same
    with _flaky({(sc.SOL_SOCKET, sc.SO_TIMESTAMPING): errno.EINVAL}):
        b = sc.SocketCanBackend(_cfg("vcan0"))
        b.open()
    try:
        before = time.time_ns()
        peer.send(sc.pack_frame(0x20, 0, 1, b"t"))
        (r,) = _drain(b, 1)
        assert before <= r.ts <= time.time_ns() and r.hw == 0, r
    finally:
        b.close()
    # bind() failing: the interface gone, or another reason; the socket is closed either way
    for code, cls, text in ((errno.ENODEV, AdapterMissing, "The network interface vcan0 is gone."),
                            (errno.EADDRNOTAVAIL, BackendError,
                             f"Opening vcan0 failed: {os.strerror(errno.EADDRNOTAVAIL)}.")):
        with _flaky(bind_errno=code):
            e = _raises(cls, sc.SocketCanBackend(_cfg("vcan0")).open, contains=text)
            assert cls is AdapterMissing or type(e) is BackendError
            assert [s.fileno() for s in _FlakySock.made] == [-1], "closed again"

    # the interface gone between the check and the socket
    def gone(name):
        raise OSError(errno.ENODEV, "No such device")

    with _flaky(if_nametoindex=gone):
        _raises(AdapterMissing, sc.SocketCanBackend(_cfg("vcan0")).open,
                contains="The network interface vcan0 is gone.")
        assert _FlakySock.made == [], "no socket made for it"
    # the adapter's firmware and clock (what kvaser_usb reports; vcan has neither)
    with _swap(sc, "_firmware", lambda sock, name: "fw 5.41.0"), \
            _swap(sc, "_hw_timestamps", lambda sock, name: True):
        b = sc.SocketCanBackend(_cfg("vcan0"))
        b.open()
    try:
        info = b.link_info()
        assert info.detail["firmware"] == "fw 5.41.0" and "hw-timestamps" in info.caps, info
    finally:
        b.close()
        peer.close()
    print("vcan: no CAN FD frames on the socket (a CAN FD frame refused), no SO_TIMESTAMPING "
          "(SO_TIMESTAMPNS stamps), bind() failing, the interface gone before the socket; "
          "firmware and the adapter's clock in the link info  OK")


def main():
    test_ancillary_edges()
    test_rtnetlink_message_edges()
    test_newlink_data_segments()
    test_netlink_replies()
    test_sysfs_walk()
    test_apply_flush_restart()
    test_reader_and_writer()
    test_failed_down_and_up()
    test_link_info_paths()
    test_receive_buffer()
    test_helper_lookup()
    test_discovery_faults()
    test_windows_refusals()
    if not LINUX:
        print("SKIP rtnetlink, ethtool and vcan against the kernel: not Linux")
        print("\nPASS: the SocketCAN backend's faults")
        return 0
    kernel_rtnetlink_and_ethtool()
    have = os.path.exists("/sys/class/net/vcan0")
    if not have:
        if OPT_IN:
            print("FAIL SocketCAN tests on vcan requested (SER2NETWEB_VCAN_TESTS=1) but no "
                  "vcan0")
            return 1
        print("SKIP SocketCAN faults on vcan0: no vcan0 (the ip commands of .github/workflows/ci.yml create it); set "
              "SER2NETWEB_VCAN_TESTS=1 to fail instead")
    else:
        vcan_open_variants()
    print("\nPASS: the SocketCAN backend's faults")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
