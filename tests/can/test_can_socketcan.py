"""The Linux CAN backend (ser2netweb/can/socketcan.py).

Everywhere (pure functions): frames packed and unpacked as struct can_frame / canfd_frame
(CAN FD flags, remote requests, a raw DLC above 8, error frames), the time stamps and the
drop counter from recvmsg()'s ancillary data, an RTM_NEWLINK message read into the link's
state, counters, bit timing, modes (and the modes the driver has), restart time and
statistics, LinkInfo with its caps, and the RTM_NEWLINK messages that set a link up; the
driver-test modes (fd-non-iso, cc-len8-dlc, loopback, presume-ack, triple sampling) and
transmitter delay compensation (the nested IFLA_CAN_TDC) both ways, and what the driver
lacks refused before the interface goes down; the LED blink (identify) through the helper,
NotPermitted without one.

With vcan0 and vcan1 (Linux; CI creates them, .github/workflows/ci.yml with the CAN FD MTU):
CAN FD frames, error frames, the own echo (MSG_CONFIRM) and frames of other programs, the
kernel's time stamps, SO_RXQ_OVFL drops counted exactly, link info over rtnetlink without
privilege, adapter discovery and resolving by name, the refusals for a virtual interface,
and a burst of 20 000 frames/s through the hub to 6 LoopSinks without loss (4 000/s under
coverage's tracer). Without vcan
that part prints a SKIP line; SER2NETWEB_VCAN_TESTS=1 (set in CI where it could create them)
makes it fail instead.

Run (in a network namespace of its own, see ci.yml): python3 tests/can/test_can_socketcan.py  (or python3 tests/... on a host
that has vcan0 and vcan1)
"""
import asyncio
import dataclasses
import logging
import os
import socket
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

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


def _tdc_attr(limits=(1, 127, 0, 127, 0, 127), values=()):
    """IFLA_CAN_TDC: the driver's limits (tdcv_min .. tdcf_max), then (kind, value) pairs."""
    a = sc._rtattr
    nested = b"".join(a(kind, struct.pack("=I", v)) for kind, v in enumerate(limits, 1))
    nested += b"".join(a(kind, struct.pack("=I", v)) for kind, v in values)
    return a(sc.IFLA_CAN_TDC | sc.NLA_F_NESTED, nested)


def _link_message(*, state=2, ctrlmode=0x10 | 0x20, supported=0x3F, driver=b"kvaser_usb",
                  extra=b""):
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
            + (a(sc.IFLA_CAN_CTRLMODE_EXT, a(sc.IFLA_CAN_CTRLMODE_SUPPORTED,
                                             struct.pack("=I", supported)))
               if supported is not None else b"") + extra)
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
    # (0x3F: loopback and triple sampling too)
    assert info.caps == {"fd", "listen-only", "one-shot", "berr-reporting", "tx-flush",
                         "identify", "hw-timestamps", "loopback", "triple-sampling"}, info.caps
    assert not (s.loopback or s.triple_sampling or s.cc_len8_dlc or s.fd_non_iso), s
    assert (s.tdc_mode, s.tdcv, s.tdco, s.tdcf) == ("", 0, 0, 0), s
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


ALL_MODES = 0x7FF   # every ctrlmode bit up to CAN_CTRLMODE_TDC_MANUAL


def test_rtnetlink_test_modes_and_tdc():
    """The driver-test modes and TDC read back: ctrlmode bits into BusSettings and caps,
    IFLA_CAN_TDC's limits and values (the measured tdcv of auto mode in the detail)."""
    on = (sc.CAN_CTRLMODE_FD | sc.CAN_CTRLMODE_BERR_REPORTING | sc.CAN_CTRLMODE_FD_NON_ISO
          | sc.CAN_CTRLMODE_CC_LEN8_DLC | sc.CAN_CTRLMODE_LOOPBACK | sc.CAN_CTRLMODE_PRESUME_ACK
          | sc.CAN_CTRLMODE_3_SAMPLES)
    auto = _link_message(ctrlmode=on | sc.CAN_CTRLMODE_TDC_AUTO, supported=ALL_MODES,
                         extra=_tdc_attr(values=((sc.IFLA_CAN_TDC_TDCV, 13),
                                                 (sc.IFLA_CAN_TDC_TDCO, 30))))
    link = sc.parse_link(auto)
    assert link.can["tdc_const"] == {"tdcv_min": 1, "tdcv_max": 127, "tdco_min": 0,
                                     "tdco_max": 127, "tdcf_min": 0, "tdcf_max": 127}, link.can
    assert link.can["tdc"] == {"tdcv": 13, "tdco": 30}, link.can
    info = sc.link_info_from(link, {})
    s = info.settings
    assert s.fd_non_iso and s.cc_len8_dlc and s.loopback and s.presume_ack and \
        s.triple_sampling, s
    assert (s.tdc_mode, s.tdcv, s.tdco, s.tdcf) == ("auto", 0, 30, 0), s
    assert {"fd-non-iso", "cc-len8-dlc", "loopback", "presume-ack", "triple-sampling",
            "tdc-auto", "tdc-manual"} <= info.caps, info.caps
    assert info.detail["tdc"]["tdcv"] == 13 and info.detail["tdc_const"]["tdco_max"] == 127
    assert "tdc-auto" in info.detail["ctrlmode"] and \
        "tdc-manual" in info.detail["ctrlmode_supported"], info.detail
    # manual: the values as set
    manual = _link_message(ctrlmode=sc.CAN_CTRLMODE_FD | sc.CAN_CTRLMODE_TDC_MANUAL,
                           supported=ALL_MODES,
                           extra=_tdc_attr(values=((sc.IFLA_CAN_TDC_TDCV, 20),
                                                   (sc.IFLA_CAN_TDC_TDCO, 30),
                                                   (sc.IFLA_CAN_TDC_TDCF, 40))))
    s = sc.link_info_from(sc.parse_link(manual), {}).settings
    assert (s.tdc_mode, s.tdcv, s.tdco, s.tdcf) == ("manual", 20, 30, 40), s
    assert not (s.loopback or s.cc_len8_dlc), s
    # a driver with TDC, switched off; CAN FD off: neither TDC nor non-ISO
    off = sc.parse_link(_link_message(ctrlmode=sc.CAN_CTRLMODE_FD, supported=ALL_MODES,
                                      extra=_tdc_attr()))
    assert "tdc" not in off.can and sc.settings_from(off.can).tdc_mode == "off"
    classic = sc.parse_link(_link_message(ctrlmode=sc.CAN_CTRLMODE_FD_NON_ISO,
                                          supported=ALL_MODES, extra=_tdc_attr()))
    s = sc.settings_from(classic.can)
    assert not s.fd and not s.fd_non_iso and s.tdc_mode == "", s
    # a driver without TDC; a kernel that does not say which modes the driver has
    plain = sc.parse_link(_link_message(ctrlmode=sc.CAN_CTRLMODE_FD))
    assert "tdc_const" not in plain.can and sc.settings_from(plain.can).tdc_mode == ""
    unknown = sc.parse_link(_link_message(supported=None))
    assert sc.modes_of(unknown.can) is None and sc.modes_of(plain.can) == {
        "fd", "listen-only", "one-shot", "berr-reporting", "loopback", "triple-sampling"}
    assert sc.link_info_from(unknown, {}).caps == {"fd", "tx-flush"}
    print("rtnetlink: fd-non-iso, cc-len8-dlc, loopback, presume-ack, triple sampling and "
          "TDC (auto, manual, off; IFLA_CAN_TDC's limits and values) read back into the "
          "settings, the caps and the detail  OK")


def _sent(body):
    """(ctrlmode mask, flags, the IFLA_CAN_TDC values or None) of a newlink_settings body."""
    data = sc._attrs(sc._attrs(sc._attrs(body, sc._IFINFO.size)[sc.IFLA_LINKINFO])[
        sc.IFLA_INFO_DATA])
    mask, flags = struct.unpack("=II", data[sc.IFLA_CAN_CTRLMODE])
    tdc = data.get(sc.IFLA_CAN_TDC)
    values = None if tdc is None else {
        sc.TDC_VALUES[k]: struct.unpack("=I", v)[0] for k, v in sc._attrs(tdc).items()}
    return mask, flags, values


def test_rtnetlink_requests_test_modes_and_tdc():
    tests = (sc.CAN_CTRLMODE_FD_NON_ISO | sc.CAN_CTRLMODE_CC_LEN8_DLC | sc.CAN_CTRLMODE_LOOPBACK
             | sc.CAN_CTRLMODE_PRESUME_ACK | sc.CAN_CTRLMODE_3_SAMPLES)
    base = dict(bitrate=500000, fd=True, data_bitrate=2000000, listen_only=False)
    s = BusSettings(**base, fd_non_iso=True, cc_len8_dlc=True, loopback=True, presume_ack=True,
                    triple_sampling=True, tdc_mode="auto", tdco=30)
    mask, flags, tdc = _sent(sc.newlink_settings(9, s, supported=ALL_MODES))
    assert flags & tests == tests and flags & sc.CAN_CTRLMODE_TDC_MASK == sc.CAN_CTRLMODE_TDC_AUTO
    assert mask & (tests | sc.CAN_CTRLMODE_TDC_MASK) == tests | sc.CAN_CTRLMODE_TDC_MASK
    assert tdc == {"tdco": 30}, tdc
    body = sc.newlink_settings(9, s, supported=ALL_MODES)
    data = sc._attrs(sc._attrs(sc._attrs(body, sc._IFINFO.size)[sc.IFLA_LINKINFO])[
        sc.IFLA_INFO_DATA])
    raw = sc._attrs(sc._attrs(body, sc._IFINFO.size)[sc.IFLA_LINKINFO])[sc.IFLA_INFO_DATA]
    assert sc.IFLA_CAN_TDC in data and struct.pack("=H", sc.IFLA_CAN_TDC | sc.NLA_F_NESTED) \
        in raw, "the TDC nest carries NLA_F_NESTED"
    # manual: tdcv, tdco, tdcf
    s = BusSettings(**base, tdc_mode="manual", tdcv=20, tdco=30, tdcf=40)
    mask, flags, tdc = _sent(sc.newlink_settings(9, s, supported=ALL_MODES))
    assert flags & sc.CAN_CTRLMODE_TDC_MASK == sc.CAN_CTRLMODE_TDC_MANUAL
    assert mask & sc.CAN_CTRLMODE_TDC_MASK == sc.CAN_CTRLMODE_TDC_MASK
    assert tdc == {"tdcv": 20, "tdco": 30, "tdcf": 40}, tdc
    assert not mask & tests, "test modes not asked for, a driver that has them: not named"
    # off: both flags off, no values; "": neither flag named (the kernel's choice)
    mask, flags, tdc = _sent(sc.newlink_settings(9, BusSettings(**base, tdc_mode="off"),
                                                 supported=ALL_MODES))
    assert mask & sc.CAN_CTRLMODE_TDC_MASK == sc.CAN_CTRLMODE_TDC_MASK and \
        not flags & sc.CAN_CTRLMODE_TDC_MASK and tdc is None
    mask, flags, tdc = _sent(sc.newlink_settings(9, BusSettings(**base), supported=ALL_MODES))
    assert not mask & sc.CAN_CTRLMODE_TDC_MASK and tdc is None
    # auto without tdco: as "", neither flag named, so the kernel turns auto on with its own
    # tdco (a TDC flag without IFLA_CAN_TDC, or IFLA_CAN_TDC without TDCO, is EOPNOTSUPP)
    for kw in ({"supported": ALL_MODES}, {"has_tdc": True},
               {"current": sc.CAN_CTRLMODE_TDC_MANUAL}):
        mask, flags, tdc = _sent(sc.newlink_settings(9, BusSettings(**base, tdc_mode="auto"),
                                                     **kw))
        assert not mask & sc.CAN_CTRLMODE_TDC_MASK and tdc is None, (kw, hex(mask), tdc)
    # a kernel that does not say what the driver has: only what is switched on is named,
    # and switched off where it is on now; "off" only where the driver has TDC
    s = BusSettings(**base, loopback=True, tdc_mode="off")
    mask, flags, tdc = _sent(sc.newlink_settings(9, s, current=sc.CAN_CTRLMODE_CC_LEN8_DLC))
    assert mask & tests == sc.CAN_CTRLMODE_LOOPBACK | sc.CAN_CTRLMODE_CC_LEN8_DLC, hex(mask)
    assert flags & tests == sc.CAN_CTRLMODE_LOOPBACK, hex(flags)
    assert not mask & sc.CAN_CTRLMODE_TDC_MASK, "off on a driver that may have no TDC"
    mask, _f, _t = _sent(sc.newlink_settings(9, s, has_tdc=True))
    assert mask & sc.CAN_CTRLMODE_TDC_MASK == sc.CAN_CTRLMODE_TDC_MASK
    # classic CAN: what only CAN FD has is left out
    s = BusSettings(bitrate=500000, fd_non_iso=True, tdc_mode="auto", tdco=30)
    mask, flags, tdc = _sent(sc.newlink_settings(9, s, supported=ALL_MODES))
    assert not flags & (sc.CAN_CTRLMODE_FD_NON_ISO | sc.CAN_CTRLMODE_TDC_MASK) and tdc is None
    print("rtnetlink requests: the test modes (on, or off where on now), TDC auto / manual "
          "/ off with its values in a nested IFLA_CAN_TDC, nothing of CAN FD on a classic "
          "bus  OK")


def test_apply_refuses_up_front():
    """What the driver lacks is refused (NotSupported, with the reason) before the
    interface goes down; a kernel that does not say lets the driver decide."""
    b = sc.SocketCanBackend(_cfg("can0"))
    b.iface, b.index = "can0", 7
    can = {"ctrlmode_supported": 0x3A, "ctrlmode": 0x10,
           "tdc_const": {"tdcv_min": 0, "tdcv_max": 63, "tdco_min": 0, "tdco_max": 63,
                         "tdcf_min": 0, "tdcf_max": 0}}
    link = sc.LinkData(*[None] * len(sc.LinkData._fields))._replace(kind="can", can=can)
    b._link_data = lambda: link
    cycled = []
    b._cycling = lambda call: cycled.append(call)
    fd = dict(fd=True, data_bitrate=2000000)
    for s, why in ((BusSettings(loopback=True), "can't do loopback mode"),
                   (BusSettings(cc_len8_dlc=True), "can't do cc-len8-dlc mode"),
                   (BusSettings(**fd, tdc_mode="auto", tdco=10), "tdc-auto"),):
        try:
            b.apply(s)
            raise AssertionError(f"applied {s}")
        except NotSupported as e:
            assert str(e).startswith("can0: ") and why in str(e), e
    assert not cycled, "refused before the interface went down"
    can["ctrlmode_supported"] = ALL_MODES
    for s, why in ((BusSettings(**fd, tdc_mode="manual", tdcv=64, tdco=10), "tdcv 0 to 63"),
                   (BusSettings(**fd, tdc_mode="auto", tdco=10, tdcf=5), "filter window")):
        try:
            b.apply(s)
            raise AssertionError(f"applied {s}")
        except NotSupported as e:
            assert why in str(e), e
    b.apply(BusSettings(**fd, tdc_mode="manual", tdcv=63, tdco=10, loopback=True))
    del can["ctrlmode_supported"]
    b.apply(BusSettings(loopback=True))
    assert len(cycled) == 2, cycled
    # auto without tdco: where Linux won't compute one (a data prescaler above 2), refused
    can.update(clock=80_000_000, data_bittiming_const=M_CAN_DATA, ctrlmode_supported=ALL_MODES)
    try:
        b.apply(BusSettings(fd=True, data_bitrate=500000, tdc_mode="auto"))
        raise AssertionError("auto TDC without tdco taken at a data prescaler of 5")
    except NotSupported as e:
        assert "prescaler is 1 or 2" in str(e) and "has 5" in str(e), e
    assert len(cycled) == 2, cycled
    b.apply(BusSettings(fd=True, data_bitrate=2000000, tdc_mode="auto"))
    assert len(cycled) == 3, cycled
    # no IFLA_CAN_TDC (a kernel before 5.16, or a driver without TDC), and a kernel that
    # does not say which modes (before 6.0): TDC auto and manual refused before the
    # interface goes down; off and the driver's choice taken
    can.clear()
    can.update(ctrlmode=sc.CAN_CTRLMODE_FD)
    for s in (BusSettings(**fd, tdc_mode="auto", tdco=30), BusSettings(**fd, tdc_mode="auto"),
              BusSettings(**fd, tdc_mode="manual", tdcv=5, tdco=30)):
        try:
            b.apply(s)
            raise AssertionError(f"applied {s}")
        except NotSupported as e:
            assert "reports no transmitter delay compensation" in str(e) and \
                f"in {s.tdc_mode} mode" in str(e), e
    assert len(cycled) == 3, cycled
    b.apply(BusSettings(**fd, tdc_mode="off"))
    b.apply(BusSettings(**fd))
    assert len(cycled) == 5, cycled
    print("apply: a mode or TDC the driver lacks, a TDC value out of its range refused "
          "before the interface goes down; a kernel that does not say: the driver's call  OK")


M_CAN_DATA = {"name": "m_can", "tseg1_min": 1, "tseg1_max": 32, "tseg2_min": 1,
              "tseg2_max": 16, "sjw_max": 16, "brp_min": 1, "brp_max": 32, "brp_inc": 1}


def test_tdc_left_to_the_kernel():
    """Auto TDC without tdco: Linux computes tdco (the data sample point, in CAN clock
    periods) only where the data phase's prescaler is 1 or 2 and the point is within the
    driver's tdco range; elsewhere that is refused up front. The data phase is the one
    can_calc_bittiming() picks for the bit rate, or the segments as given."""
    tdc = {"tdcv_min": 1, "tdcv_max": 127, "tdco_min": 0, "tdco_max": 127, "tdcf_min": 0,
           "tdcf_max": 127}
    can = {"clock": 80_000_000, "data_bittiming_const": M_CAN_DATA, "tdc_const": tdc}
    auto = dict(fd=True, tdc_mode="auto")
    for rate, phase in ((2_000_000, (1, 30)), (1_000_000, (2, 60)), (500_000, (5, 140))):
        assert sc.data_phase(BusSettings(**auto, data_bitrate=rate), can) == phase, rate
    segs = dict(data_prop_seg=7, data_phase_seg1=7, data_phase_seg2=5)
    assert sc.data_phase(BusSettings(**auto, data_tq=25, **segs), can) == (2, 30)
    assert sc.data_phase(BusSettings(**auto, data_tq=19, **segs), can) is None  # (1.52)
    assert sc.data_phase(BusSettings(**auto), {"clock": 80_000_000}) is None
    assert sc.data_phase(BusSettings(**auto), {"data_bittiming_const": M_CAN_DATA}) is None
    assert sc.tdc_problem(BusSettings(**auto, data_bitrate=2_000_000), can) == ""
    assert sc.tdc_problem(BusSettings(**auto, data_bitrate=1_000_000), can) == ""
    assert "has 5" in sc.tdc_problem(BusSettings(**auto, data_bitrate=500_000), can)
    assert "has 4" in sc.tdc_problem(BusSettings(**auto, data_tq=50, **segs), can)
    # with tdco given (or another mode, or classic CAN), the kernel takes it at any prescaler
    for s in (BusSettings(**auto, data_bitrate=500_000, tdco=40),
              BusSettings(fd=True, data_bitrate=500_000, tdc_mode=""),
              BusSettings(fd=True, data_bitrate=500_000, tdc_mode="manual", tdcv=5, tdco=9),
              BusSettings(data_bitrate=500_000, tdc_mode="auto")):
        assert sc.tdc_problem(s, can) == "", s
    # no TDC limits reported: no TDC at all
    assert "reports no transmitter delay" in sc.tdc_problem(
        BusSettings(**auto, data_bitrate=2_000_000, tdco=30), {"clock": 80_000_000})
    # the data sample point below the driver's smallest tdco
    low = {**can, "tdc_const": {**tdc, "tdco_min": 40}}
    assert "below the adapter's smallest tdco 40" in sc.tdc_problem(
        BusSettings(**auto, data_bitrate=2_000_000), low)
    print("auto TDC without tdco: the data phase Linux sets up (calculated or as given), "
          "refused up front where Linux would leave TDC off  OK")


def test_tdc_off_through_the_helper():
    """TDC off through the helper (ser2netweb without CAP_NET_ADMIN): its ip can't tell
    before Linux 6.0 whether the driver has TDC, so it is asked for off only where the
    kernel reports TDC limits or a TDC mode is on; elsewhere the adapter runs off already
    and nothing is named (an iproute2 before 5.16 has no tdc-mode, and a kernel before
    5.16 refuses the TDC bits)."""
    import errno

    class Helper:
        got = []

        def configure(self, iface, settings):
            self.got.append(settings)

    def denied(call):
        raise OSError(errno.EPERM, "Operation not permitted")

    b = sc.SocketCanBackend(_cfg("can0"))
    b.iface, b.index = "can0", 7
    can = {"ctrlmode": sc.CAN_CTRLMODE_FD}
    b._link_data = lambda: sc.LinkData(*[None] * len(sc.LinkData._fields))._replace(
        kind="can", can=can)
    b._netlink = denied
    b._cycling = lambda call: call()
    saved, helper = sc._helper, Helper()
    off = BusSettings(fd=True, data_bitrate=2000000, tdc_mode="off")
    try:
        sc._helper = lambda: helper
        b.apply(off)       # no TDC limits, no TDC mode on: nothing to switch off
        can["ctrlmode"] = sc.CAN_CTRLMODE_FD | sc.CAN_CTRLMODE_TDC_AUTO
        b.apply(off)       # a TDC mode on now: switched off
        can.update(ctrlmode=sc.CAN_CTRLMODE_FD, tdc_const={"tdco_min": 0, "tdco_max": 127})
        b.apply(off)       # a driver with TDC: switched off (else Linux turns auto on)
        b.apply(dataclasses.replace(off, fd=False))
    finally:
        sc._helper = saved
    assert [s.tdc_mode for s in helper.got] == ["", "off", "off", "off"], helper.got
    assert sc.kernel_settings(off, {}) == dataclasses.replace(off, tdc_mode="")
    assert sc.kernel_settings(BusSettings(fd=True, tdc_mode="auto"), {}).tdc_mode == "auto"
    print("TDC off through the helper: named only where the kernel reports TDC or it is on  OK")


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
    # a classic frame of 8 bytes with DLC 12: written as len8_dlc, read so by another socket
    peer.setblocking(False)
    while True:
        try:
            peer.recv(sc.CANFD_MTU)   # (what the peer has received so far)
        except BlockingIOError:
            break
    peer.settimeout(2.0)
    b.send(0x330, 12 << F_RAW_DLC_SHIFT, 8, bytes(range(8)))
    buf = peer.recv(sc.CANFD_MTU)
    assert len(buf) == sc.CAN_MTU and buf[7] == 12, buf
    assert sc.unpack_frame(buf) == (0x330, 12 << F_RAW_DLC_SHIFT, 8, bytes(range(8)))
    echo = _drain(b, 1)
    assert echo and echo[0].own and echo[0].flags == 12 << F_RAW_DLC_SHIFT, echo
    peer.close()
    b.close()
    print("vcan: CAN FD, remote and error frames, the own echo (MSG_CONFIRM), frames of other "
          "programs (F_TX), kernel stamps, a raw DLC written as len8_dlc  OK")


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
    # (3.12.0) what a burst may put in: the interface's queue (none: the scheduler's limit)
    assert b.tx_capacity == (info.detail["txqueuelen"] or None), (b.tx_capacity, info.detail)
    names = {a["name"]: a for a in sc.adapters()}
    assert {"vcan0", "vcan1"} <= set(names), names
    assert names["vcan1"]["kind"] == "vcan" and names["vcan1"]["fd"] and names["vcan1"]["up"]
    # (no TDC limits from the kernel: no TDC, whatever it says of the other modes)
    assert names["vcan1"]["lacks"] == ["tdc-auto", "tdc-manual"], names["vcan1"]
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
    test_rtnetlink_test_modes_and_tdc()
    test_rtnetlink_requests_test_modes_and_tdc()
    test_apply_refuses_up_front()
    test_tdc_left_to_the_kernel()
    test_tdc_off_through_the_helper()
    test_identify_through_the_helper()
    have = sys.platform.startswith("linux") and os.path.exists("/sys/class/net/vcan0") \
        and os.path.exists("/sys/class/net/vcan1")
    if not have:
        why = ("not Linux" if not sys.platform.startswith("linux")
               else "no vcan0/vcan1 (the ip commands of .github/workflows/ci.yml create them)")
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
