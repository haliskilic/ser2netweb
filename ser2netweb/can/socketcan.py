"""The Linux backend: a SocketCAN adapter (can0, vcan0, ...) through a raw CAN socket, with
the standard library only.

The socket takes CAN FD frames, every class of error frame, and its own frames back
(CAN_RAW_RECV_OWN_MSGS: the echo, marked MSG_CONFIRM, comes when the transmission
completed; that is the transmit confirmation the hub counts on). Every frame is stamped by
the kernel (SO_TIMESTAMPING: the software time, and the adapter's own clock where the
driver gives it), SO_RXQ_OVFL counts what the socket had to drop (the kernel tells it with
the next frame that gets through), and the receive buffer is made as large as this process
may (the helper raises it further where installed).

The link (state, error counters, bit timing, modes, statistics) is read over rtnetlink,
which needs no privilege. Changing it (bit timing, modes, restart, flushing the transmit
queue by taking the interface down and up) needs CAP_NET_ADMIN: done here when the process
has it, else by the ser2netweb helper (helperclient), else refused with NotPermitted.

The module imports on every platform (the parsers are plain functions); what touches the
kernel raises NotSupported elsewhere."""
from __future__ import annotations

import contextlib
import dataclasses
import errno
import importlib
import os
import select
import socket
import struct
import sys
import threading
import time
from typing import Any, Callable, NamedTuple, Optional

from .backend import (AdapterMissing, BackendError, BusSettings, LinkInfo, NotPermitted,
                      NotSupported, RawRx, TxQueueFull, fd_consistent, unsupported)
from .errors import CAN_ERR_MASK
from .frame import CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, F_TX

# --------------------------------------------------------------------------- the kernel's numbers
AF_CAN = 29
CAN_RAW = 1
SOL_CAN_RAW = 101
CAN_RAW_FILTER, CAN_RAW_ERR_FILTER, CAN_RAW_LOOPBACK, CAN_RAW_RECV_OWN_MSGS = 1, 2, 3, 4
CAN_RAW_FD_FRAMES = 5
CAN_MTU, CANFD_MTU = 16, 72
CANFD_BRS, CANFD_ESI, CANFD_FDF = 0x01, 0x02, 0x04
ARPHRD_CAN = 280

SOL_SOCKET = 1
SO_RCVBUF, SO_RCVBUFFORCE = 8, 33
SO_TIMESTAMPNS = 35
SO_TIMESTAMPING = 37        # SO_TIMESTAMPING_OLD: the same layout on 64-bit systems
SO_TIMESTAMPING_NEW = 65
SO_RXQ_OVFL = 40
SOF_TIMESTAMPING_RX_HARDWARE = 1 << 2
SOF_TIMESTAMPING_RX_SOFTWARE = 1 << 3
SOF_TIMESTAMPING_SOFTWARE = 1 << 4
SOF_TIMESTAMPING_RAW_HARDWARE = 1 << 6
TS_FLAGS = (SOF_TIMESTAMPING_RX_HARDWARE | SOF_TIMESTAMPING_RX_SOFTWARE
            | SOF_TIMESTAMPING_SOFTWARE | SOF_TIMESTAMPING_RAW_HARDWARE)
MSG_DONTROUTE, MSG_DONTWAIT, MSG_CONFIRM = 0x4, 0x40, 0x800

AF_NETLINK, NETLINK_ROUTE = 16, 0
NLMSG_ERROR, NLMSG_DONE = 2, 3
NLM_F_REQUEST, NLM_F_ACK = 0x1, 0x4
RTM_NEWLINK, RTM_GETLINK = 16, 18
IFF_UP, IFF_RUNNING, IFF_LOWER_UP = 0x1, 0x40, 0x10000
IFLA_IFNAME, IFLA_MTU, IFLA_TXQLEN, IFLA_OPERSTATE, IFLA_LINKINFO, IFLA_STATS64 = \
    3, 4, 13, 16, 18, 23
IFLA_INFO_KIND, IFLA_INFO_DATA, IFLA_INFO_XSTATS = 1, 2, 3
(IFLA_CAN_BITTIMING, IFLA_CAN_BITTIMING_CONST, IFLA_CAN_CLOCK, IFLA_CAN_STATE,
 IFLA_CAN_CTRLMODE, IFLA_CAN_RESTART_MS, IFLA_CAN_RESTART, IFLA_CAN_BERR_COUNTER,
 IFLA_CAN_DATA_BITTIMING, IFLA_CAN_DATA_BITTIMING_CONST) = range(1, 11)
IFLA_CAN_BITRATE_MAX, IFLA_CAN_TDC, IFLA_CAN_CTRLMODE_EXT = 15, 16, 17
IFLA_CAN_CTRLMODE_SUPPORTED = 1
# inside IFLA_CAN_TDC (Linux 5.16): the driver's limits, then the values while TDC is on
(IFLA_CAN_TDC_TDCV_MIN, IFLA_CAN_TDC_TDCV_MAX, IFLA_CAN_TDC_TDCO_MIN, IFLA_CAN_TDC_TDCO_MAX,
 IFLA_CAN_TDC_TDCF_MIN, IFLA_CAN_TDC_TDCF_MAX, IFLA_CAN_TDC_TDCV, IFLA_CAN_TDC_TDCO,
 IFLA_CAN_TDC_TDCF) = range(1, 10)
TDC_LIMITS = {IFLA_CAN_TDC_TDCV_MIN: "tdcv_min", IFLA_CAN_TDC_TDCV_MAX: "tdcv_max",
              IFLA_CAN_TDC_TDCO_MIN: "tdco_min", IFLA_CAN_TDC_TDCO_MAX: "tdco_max",
              IFLA_CAN_TDC_TDCF_MIN: "tdcf_min", IFLA_CAN_TDC_TDCF_MAX: "tdcf_max"}
TDC_VALUES = {IFLA_CAN_TDC_TDCV: "tdcv", IFLA_CAN_TDC_TDCO: "tdco", IFLA_CAN_TDC_TDCF: "tdcf"}
NLA_F_NESTED = 0x8000
NLA_TYPE_MASK = 0x3FFF
CAN_CTRLMODE_LOOPBACK, CAN_CTRLMODE_LISTENONLY, CAN_CTRLMODE_3_SAMPLES = 0x01, 0x02, 0x04
CAN_CTRLMODE_ONE_SHOT, CAN_CTRLMODE_BERR_REPORTING, CAN_CTRLMODE_FD = 0x08, 0x10, 0x20
CAN_CTRLMODE_PRESUME_ACK, CAN_CTRLMODE_FD_NON_ISO, CAN_CTRLMODE_CC_LEN8_DLC = 0x40, 0x80, 0x100
CAN_CTRLMODE_TDC_AUTO, CAN_CTRLMODE_TDC_MANUAL = 0x200, 0x400
CAN_CTRLMODE_TDC_MASK = CAN_CTRLMODE_TDC_AUTO | CAN_CTRLMODE_TDC_MANUAL
CTRLMODE_NAMES = {CAN_CTRLMODE_LOOPBACK: "loopback", CAN_CTRLMODE_LISTENONLY: "listen-only",
                  CAN_CTRLMODE_3_SAMPLES: "triple-sampling", CAN_CTRLMODE_ONE_SHOT: "one-shot",
                  CAN_CTRLMODE_BERR_REPORTING: "berr-reporting", CAN_CTRLMODE_FD: "fd",
                  CAN_CTRLMODE_PRESUME_ACK: "presume-ack", CAN_CTRLMODE_FD_NON_ISO: "fd-non-iso",
                  CAN_CTRLMODE_CC_LEN8_DLC: "cc-len8-dlc", CAN_CTRLMODE_TDC_AUTO: "tdc-auto",
                  CAN_CTRLMODE_TDC_MANUAL: "tdc-manual"}
# the driver-test modes (backend.TEST_MODES) by their BusSettings field
TEST_MODE_BITS = {"fd_non_iso": CAN_CTRLMODE_FD_NON_ISO, "cc_len8_dlc": CAN_CTRLMODE_CC_LEN8_DLC,
                  "loopback": CAN_CTRLMODE_LOOPBACK, "presume_ack": CAN_CTRLMODE_PRESUME_ACK,
                  "triple_sampling": CAN_CTRLMODE_3_SAMPLES}
# what LinkInfo.caps names of the modes the driver has
CAPS_OF_MODES = (CAN_CTRLMODE_FD, CAN_CTRLMODE_LISTENONLY, CAN_CTRLMODE_ONE_SHOT,
                 CAN_CTRLMODE_BERR_REPORTING, *TEST_MODE_BITS.values(), CAN_CTRLMODE_TDC_AUTO,
                 CAN_CTRLMODE_TDC_MANUAL)
CAN_STATES = ("error-active", "error-warning", "error-passive", "bus-off", "stopped",
              "stopped")   # (the last: sleeping)
OPERSTATES = ("unknown", "notpresent", "down", "lowerlayerdown", "testing", "dormant", "up")
SIOCETHTOOL, ETHTOOL_GDRVINFO, ETHTOOL_GET_TS_INFO = 0x8946, 0x03, 0x41

RCVBUF_WANTED = 8 << 20     # bytes; the kernel grants net.core.rmem_max (212992 up to 6.17)
RECV_BATCH = 256
HELPER_WAIT_S = 5.0    # the longest a down and up through the helper takes (its TIMEOUT)
OWN_CYCLE_S = 2.0      # an ENETDOWN this soon after our own down and up is ours
IDENTIFY_DRIVERS = ("kvaser_usb",)   # ethtool --identify (LED blink), Linux 6.17
ANC_SPACE = 512

_NLMSG = struct.Struct("=IHHII")        # len, type, flags, seq, pid
_IFINFO = struct.Struct("=BxHiII")      # family, type, index, flags, change
_RTATTR = struct.Struct("=HH")          # len, type
_BITTIMING = struct.Struct("=8I")       # bitrate, sample_point (0.1 %), tq, prop_seg,
#                                         phase_seg1, phase_seg2, sjw, brp
_BITTIMING_CONST = struct.Struct("=8I")  # after the name[16]: tseg1_min .. brp_inc
_CAN_FRAME = struct.Struct("=IBBBB8s")  # can_id, len, (flags), res0, len8_dlc, data
_CANFD_FRAME = struct.Struct("=IBBBB64s")


def _helper() -> Any:
    """The helper client (ser2netweb.can.helperclient.get()), None when there is none."""
    try:
        module = importlib.import_module(__name__.rpartition(".")[0] + ".helperclient")
    except ImportError:
        return None
    try:
        return module.get()
    except Exception:
        return None


# --------------------------------------------------------------------------- frames
def pack_frame(can_id: int, flags: int, length: int, data: bytes) -> bytes:
    """A struct can_frame / canfd_frame for write()."""
    if flags & F_FD:
        fd_flags = CANFD_FDF | (CANFD_BRS if flags & F_BRS else 0) | (
            CANFD_ESI if flags & F_ESI else 0)
        return _CANFD_FRAME.pack(can_id, length, fd_flags, 0, 0, bytes(data[:length]))
    dlc = (flags >> F_RAW_DLC_SHIFT) & 0x0F
    return _CAN_FRAME.pack(can_id, length, 0, 0, dlc if length == 8 and dlc > 8 else 0,
                           bytes(data[:length]))


def unpack_frame(buf: bytes) -> tuple[int, int, int, bytes]:
    """(can_id, flags, length, data) of a frame read from a raw CAN socket."""
    if len(buf) >= CANFD_MTU:
        can_id, length, fd_flags, _r0, _r1 = struct.unpack_from("=IBBBB", buf)
        length = min(length, 64)
        flags = F_FD | (F_BRS if fd_flags & CANFD_BRS else 0) | (
            F_ESI if fd_flags & CANFD_ESI else 0)
        return can_id, flags, length, bytes(buf[8:8 + length])
    can_id, length, _pad, _res, len8_dlc = struct.unpack_from("=IBBBB", buf)
    length = min(length, 8)
    flags = len8_dlc << F_RAW_DLC_SHIFT if length == 8 and 8 < len8_dlc <= 15 else 0
    data = b"" if can_id & CAN_RTR_FLAG and not can_id & CAN_ERR_FLAG else bytes(buf[8:8 + length])
    return can_id, flags, length, data


def parse_ancillary(ancdata: list[tuple[int, int, bytes]]) -> tuple[int, int, Optional[int]]:
    """(software stamp ns, hardware stamp ns, the socket's drop counter or None) from a
    recvmsg()'s ancillary data."""
    sw = hw = 0
    drops: Optional[int] = None
    for level, kind, data in ancdata:
        if level != SOL_SOCKET:
            continue
        if kind in (SO_TIMESTAMPING, SO_TIMESTAMPING_NEW):
            if len(data) >= 48:     # three struct timespec of 64-bit fields
                t = struct.unpack_from("=qqqqqq", data)
            elif len(data) >= 24:   # 32-bit time_t
                t = struct.unpack_from("=iiiiii", data)
            else:
                continue
            sw = t[0] * 1_000_000_000 + t[1]
            hw = t[4] * 1_000_000_000 + t[5]
        elif kind == SO_TIMESTAMPNS and len(data) >= 16:
            sec, nsec = struct.unpack_from("=qq", data)
            sw = sec * 1_000_000_000 + nsec
        elif kind == SO_RXQ_OVFL and len(data) >= 4:
            drops = struct.unpack_from("=I", data)[0]
    return sw, hw, drops


# --------------------------------------------------------------------------- rtnetlink
class LinkData(NamedTuple):
    """What RTM_GETLINK says about an interface."""
    ifindex: int
    name: str
    flags: int
    mtu: int
    txqlen: int
    operstate: str
    kind: str                       # "can", "vcan", "vxcan", ...
    can: dict[str, Any]             # the IFLA_CAN_* values (empty for vcan)
    xstats: dict[str, int]          # struct can_device_stats
    stats: dict[str, int]           # the first fields of rtnl_link_stats64


def _attrs(buf: bytes, offset: int = 0, end: Optional[int] = None) -> dict[int, bytes]:
    """The attributes in buf[offset:end] (rtattr / nlattr), by type."""
    out: dict[int, bytes] = {}
    end = len(buf) if end is None else end
    while offset + 4 <= end:
        length, kind = _RTATTR.unpack_from(buf, offset)
        if length < 4 or offset + length > end:
            break
        out[kind & NLA_TYPE_MASK] = bytes(buf[offset + 4:offset + length])
        offset += (length + 3) & ~3
    return out


def _u32(data: Optional[bytes]) -> Optional[int]:
    return struct.unpack_from("=I", data)[0] if data is not None and len(data) >= 4 else None


def _bittiming(data: Optional[bytes]) -> Optional[dict[str, int]]:
    if data is None or len(data) < _BITTIMING.size:
        return None
    names = ("bitrate", "sample_point", "tq", "prop_seg", "phase_seg1", "phase_seg2", "sjw",
             "brp")
    return dict(zip(names, _BITTIMING.unpack_from(data), strict=True))


def _bittiming_const(data: Optional[bytes]) -> Optional[dict[str, Any]]:
    """struct can_bittiming_const: the ranges the controller's bit timing registers have
    (what the bit-timing calculator needs to list the valid settings)."""
    if data is None or len(data) < 16 + _BITTIMING_CONST.size:
        return None
    names = ("tseg1_min", "tseg1_max", "tseg2_min", "tseg2_max", "sjw_max", "brp_min",
             "brp_max", "brp_inc")
    out: dict[str, Any] = {"name": data[:16].split(b"\0", 1)[0].decode("ascii", "replace")}
    out.update(zip(names, _BITTIMING_CONST.unpack_from(data, 16), strict=True))
    return out


def parse_link(msg: bytes) -> LinkData:
    """An RTM_NEWLINK message (header included) as LinkData. Raises ValueError."""
    if len(msg) < _NLMSG.size + _IFINFO.size:
        raise ValueError("short RTM_NEWLINK message")
    length, kind, _flags, _seq, _pid = _NLMSG.unpack_from(msg)
    if kind != RTM_NEWLINK:
        raise ValueError(f"not RTM_NEWLINK: {kind}")
    _family, _type, index, flags, _change = _IFINFO.unpack_from(msg, _NLMSG.size)
    attrs = _attrs(msg, _NLMSG.size + _IFINFO.size, min(length, len(msg)))
    name = attrs.get(IFLA_IFNAME, b"").split(b"\0", 1)[0].decode("utf-8", "replace")
    mtu = _u32(attrs.get(IFLA_MTU)) or 0
    txqlen = _u32(attrs.get(IFLA_TXQLEN)) or 0
    op = attrs.get(IFLA_OPERSTATE, b"\0")[0]
    operstate = OPERSTATES[op] if op < len(OPERSTATES) else str(op)
    link_kind = ""
    can: dict[str, Any] = {}
    xstats: dict[str, int] = {}
    info = attrs.get(IFLA_LINKINFO)
    if info is not None:
        li = _attrs(info)
        link_kind = li.get(IFLA_INFO_KIND, b"").split(b"\0", 1)[0].decode("ascii", "replace")
        data = li.get(IFLA_INFO_DATA)
        if data is not None and link_kind == "can":
            can = _can_attrs(_attrs(data))
        xs = li.get(IFLA_INFO_XSTATS)
        if xs is not None and len(xs) >= 24:
            xstats = dict(zip(("bus_error", "error_warning", "error_passive", "bus_off",
                               "arbitration_lost", "restarts"),
                              struct.unpack_from("=6I", xs), strict=True))
    stats: dict[str, int] = {}
    raw = attrs.get(IFLA_STATS64)
    if raw is not None and len(raw) >= 16 * 8:
        stats = dict(zip(("rx_packets", "tx_packets", "rx_bytes", "tx_bytes", "rx_errors",
                          "tx_errors", "rx_dropped", "tx_dropped", "multicast", "collisions",
                          "rx_length_errors", "rx_over_errors", "rx_crc_errors",
                          "rx_frame_errors", "rx_fifo_errors", "rx_missed_errors"),
                         struct.unpack_from("=16Q", raw), strict=True))
    return LinkData(index, name, flags, mtu, txqlen, operstate, link_kind, can, xstats, stats)


def _can_attrs(a: dict[int, bytes]) -> dict[str, Any]:
    can: dict[str, Any] = {}
    state = _u32(a.get(IFLA_CAN_STATE))
    if state is not None:
        can["state"] = CAN_STATES[state] if state < len(CAN_STATES) else "unknown"
    for key, attr in (("bittiming", IFLA_CAN_BITTIMING),
                      ("data_bittiming", IFLA_CAN_DATA_BITTIMING)):
        bt = _bittiming(a.get(attr))
        if bt is not None:
            can[key] = bt
    const = a.get(IFLA_CAN_BITTIMING_CONST)
    if const is not None and len(const) >= 16:
        can["driver_name"] = const[:16].split(b"\0", 1)[0].decode("ascii", "replace")
    for key, attr in (("bittiming_const", IFLA_CAN_BITTIMING_CONST),
                      ("data_bittiming_const", IFLA_CAN_DATA_BITTIMING_CONST)):
        limits = _bittiming_const(a.get(attr))
        if limits is not None:
            can[key] = limits
    clock = _u32(a.get(IFLA_CAN_CLOCK))
    if clock is not None:
        can["clock"] = clock
    cm = a.get(IFLA_CAN_CTRLMODE)
    if cm is not None and len(cm) >= 8:
        _mask, flags = struct.unpack_from("=II", cm)
        can["ctrlmode"] = flags
    restart = _u32(a.get(IFLA_CAN_RESTART_MS))
    if restart is not None:
        can["restart_ms"] = restart
    berr = a.get(IFLA_CAN_BERR_COUNTER)
    if berr is not None and len(berr) >= 4:
        can["tec"], can["rec"] = struct.unpack_from("=HH", berr)
    ext = a.get(IFLA_CAN_CTRLMODE_EXT)
    if ext is not None:
        supported = _u32(_attrs(ext).get(IFLA_CAN_CTRLMODE_SUPPORTED))
        if supported is not None:
            can["ctrlmode_supported"] = supported
    bmax = _u32(a.get(IFLA_CAN_BITRATE_MAX))
    if bmax is not None:
        can["bitrate_max"] = bmax
    tdc = a.get(IFLA_CAN_TDC)
    if tdc is not None:
        # the driver's limits (always, for a driver with TDC); the values while it is on
        nested = _attrs(tdc)
        can["tdc_const"] = {name: value for kind, name in TDC_LIMITS.items()
                            if (value := _u32(nested.get(kind))) is not None}
        values = {name: value for kind, name in TDC_VALUES.items()
                  if (value := _u32(nested.get(kind))) is not None}
        if values:
            can["tdc"] = values
    return can


def _rtattr(kind: int, payload: bytes) -> bytes:
    msg = _RTATTR.pack(4 + len(payload), kind) + payload
    return msg + b"\0" * (-len(msg) % 4)


def newlink_settings(index: int, settings: BusSettings, supported: Optional[int] = None,
                     current: Optional[int] = None, has_tdc: bool = False) -> bytes:
    """The body (ifinfomsg and attributes) of an RTM_NEWLINK that sets a CAN interface's
    bit timing and modes (the interface must be down). `supported`: the modes the driver
    has (IFLA_CAN_CTRLMODE_SUPPORTED), None when the kernel does not say; `current`: the
    modes that are on now; `has_tdc`: the driver reports TDC limits (IFLA_CAN_TDC)."""
    settings = fd_consistent(settings)
    data = b""
    if settings.tq and settings.phase_seg2:
        bt = (0, 0, settings.tq, settings.prop_seg, settings.phase_seg1, settings.phase_seg2,
              settings.sjw, 0)
    else:
        bt = (settings.bitrate, round(settings.sample_point * 1000), 0, 0, 0, 0, settings.sjw, 0)
    data += _rtattr(IFLA_CAN_BITTIMING, _BITTIMING.pack(*bt))
    if settings.fd:
        if settings.data_tq and settings.data_phase_seg2:
            dbt = (0, 0, settings.data_tq, settings.data_prop_seg, settings.data_phase_seg1,
                   settings.data_phase_seg2, settings.data_sjw, 0)
        else:
            dbt = (settings.data_bitrate, round(settings.data_sample_point * 1000), 0, 0, 0, 0,
                   settings.data_sjw, 0)
        data += _rtattr(IFLA_CAN_DATA_BITTIMING, _BITTIMING.pack(*dbt))
    wanted = ((CAN_CTRLMODE_LISTENONLY if settings.listen_only else 0)
              | (CAN_CTRLMODE_ONE_SHOT if settings.one_shot else 0)
              | (CAN_CTRLMODE_BERR_REPORTING if settings.berr_reporting else 0)
              | (CAN_CTRLMODE_FD if settings.fd else 0))
    mask = (CAN_CTRLMODE_LISTENONLY | CAN_CTRLMODE_ONE_SHOT | CAN_CTRLMODE_BERR_REPORTING
            | CAN_CTRLMODE_FD)
    # the driver-test modes: off is not asked for, so one is named to switch it on, or off
    # where it is on now
    for attr, bit in TEST_MODE_BITS.items():
        if getattr(settings, attr):
            wanted |= bit
            mask |= bit
        elif (current or 0) & bit:
            mask |= bit
    # TDC: the mode asked for on and the other off, or both off; with neither flag named
    # ("" in tdc_mode) the kernel sets TDC up itself: auto, with tdco at the data sample
    # point, where the data phase allows it (can_calc_tdco). Auto without tdco is that: the
    # kernel takes a TDC flag only with IFLA_CAN_TDC, and that only with a tdco
    tdc_mode = "" if settings.tdc_mode == "auto" and not settings.tdco else settings.tdc_mode
    tdc_on = tdc_mode in ("auto", "manual")
    if tdc_on:
        wanted |= CAN_CTRLMODE_TDC_AUTO if tdc_mode == "auto" else CAN_CTRLMODE_TDC_MANUAL
    if tdc_mode and (tdc_on or has_tdc or supported is not None
                     or (current or 0) & CAN_CTRLMODE_TDC_MASK):
        mask |= CAN_CTRLMODE_TDC_MASK
    if supported is not None:
        # a mode the driver does not have can't be named at all (EOPNOTSUPP), even as off
        mask &= supported | wanted
    data += _rtattr(IFLA_CAN_CTRLMODE, struct.pack("=II", mask, wanted & mask))
    if tdc_on:
        tdc = b""
        if tdc_mode == "manual":
            tdc += _rtattr(IFLA_CAN_TDC_TDCV, struct.pack("=I", settings.tdcv))
        tdc += _rtattr(IFLA_CAN_TDC_TDCO, struct.pack("=I", settings.tdco))
        if settings.tdcf:
            tdc += _rtattr(IFLA_CAN_TDC_TDCF, struct.pack("=I", settings.tdcf))
        data += _rtattr(IFLA_CAN_TDC | NLA_F_NESTED, tdc)
    data += _rtattr(IFLA_CAN_RESTART_MS, struct.pack("=I", max(0, settings.restart_ms)))
    info = _rtattr(IFLA_INFO_KIND, b"can\0") + _rtattr(IFLA_INFO_DATA, data)
    return _IFINFO.pack(0, 0, index, 0, 0) + _rtattr(IFLA_LINKINFO, info)


def newlink_restart(index: int) -> bytes:
    info = _rtattr(IFLA_INFO_KIND, b"can\0") + _rtattr(
        IFLA_INFO_DATA, _rtattr(IFLA_CAN_RESTART, struct.pack("=I", 1)))
    return _IFINFO.pack(0, 0, index, 0, 0) + _rtattr(IFLA_LINKINFO, info)


def newlink_updown(index: int, up: bool) -> bytes:
    return _IFINFO.pack(0, 0, index, IFF_UP if up else 0, IFF_UP)


class Netlink:
    """A rtnetlink socket for one request at a time (a lock keeps it so)."""

    _sock: socket.socket
    _seq: int
    _lock: threading.Lock

    def __init__(self) -> None:
        if sys.platform == "win32":
            raise NotSupported("rtnetlink is a Linux interface.")
        self._sock = socket.socket(AF_NETLINK, socket.SOCK_RAW, NETLINK_ROUTE)
        self._sock.settimeout(2.0)
        self._sock.bind((0, 0))
        self._seq = int(time.time()) & 0xFFFFFF
        self._lock = threading.Lock()

    def close(self) -> None:
        self._sock.close()

    def request(self, kind: int, body: bytes, flags: int = NLM_F_REQUEST) -> list[bytes]:
        """Sends one message; the messages answering it (an error raises OSError with the
        kernel's errno)."""
        with self._lock:
            self._seq = (self._seq + 1) & 0xFFFFFFFF
            seq = self._seq
            self._sock.send(_NLMSG.pack(_NLMSG.size + len(body), kind, flags, seq, 0) + body)
            out: list[bytes] = []
            while True:
                buf = self._sock.recv(65536)
                offset = 0
                while offset + _NLMSG.size <= len(buf):
                    length, mtype, _f, mseq, _pid = _NLMSG.unpack_from(buf, offset)
                    if length < _NLMSG.size:
                        break
                    msg = buf[offset:offset + length]
                    offset += (length + 3) & ~3
                    if mseq != seq:
                        continue
                    if mtype == NLMSG_ERROR:
                        code = struct.unpack_from("=i", msg, _NLMSG.size)[0]
                        if code:
                            raise OSError(-code, os.strerror(-code))
                        return out       # the ACK
                    if mtype == NLMSG_DONE:
                        return out
                    out.append(msg)
                    if not flags & NLM_F_ACK:
                        return out

    def link(self, index: int) -> LinkData:
        msgs = self.request(RTM_GETLINK, _IFINFO.pack(0, 0, index, 0, 0))
        if not msgs:
            raise OSError(errno.ENODEV, "no such interface")
        return parse_link(msgs[0])

    def set(self, body: bytes) -> None:
        self.request(RTM_NEWLINK, body, NLM_F_REQUEST | NLM_F_ACK)


# --------------------------------------------------------------------------- discovery
def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _sys_info(name: str) -> dict[str, Any]:
    """What /sys tells about a network interface: driver, USB device, port."""
    base = os.path.join("/sys/class/net", name)
    info: dict[str, Any] = {"name": name, "driver": "", "usb": None, "via_usbip": False,
                            "dev_port": 0, "dev_id": 0}
    try:
        info["dev_port"] = int(_read(base + "/dev_port") or 0)
        info["dev_id"] = int(_read(base + "/dev_id") or "0", 0)
    except ValueError:
        pass
    device = os.path.join(base, "device")
    if not os.path.exists(device):
        return info
    real = os.path.realpath(device)
    driver = os.path.join(device, "driver")
    if os.path.exists(driver):
        info["driver"] = os.path.basename(os.path.realpath(driver))
    info["via_usbip"] = "vhci_hcd" in real
    p = real
    while p and p != "/":
        if os.path.exists(os.path.join(p, "idVendor")):
            info["usb"] = {"path": os.path.basename(p), "vendor": _read(p + "/idVendor"),
                           "product_id": _read(p + "/idProduct"),
                           "serial": _read(p + "/serial"), "product": _read(p + "/product"),
                           "manufacturer": _read(p + "/manufacturer")}
            break
        p = os.path.dirname(p)
    return info


def _hardware(sysinfo: dict[str, Any], kind: str) -> str:
    if kind in ("vcan", "vxcan"):
        return f"virtual CAN ({kind})"
    usb = sysinfo.get("usb")
    parts = []
    if usb:
        parts.append(" ".join(x for x in (usb["manufacturer"], usb["product"]) if x)
                     or f"USB {usb['vendor']}:{usb['product_id']}")
    driver = sysinfo.get("driver") or kind
    head = (parts[0] + f" ({driver})") if parts else (driver or "CAN interface")
    tail = []
    if usb and usb["serial"]:
        tail.append(f"serial {usb['serial']}")
    if usb:
        tail.append(f"usb {usb['path']}" + (" via USB/IP" if sysinfo.get("via_usbip") else ""))
    return ", ".join([head, *tail])


def can_interfaces() -> list[str]:
    """The CAN network interfaces of this computer (type ARPHRD_CAN), by name."""
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return []
    return [n for n in names if _read(f"/sys/class/net/{n}/type") == str(ARPHRD_CAN)]


def adapters() -> list[dict[str, Any]]:
    """What the bus form can offer: every CAN interface with its kind, driver, USB vendor,
    product, serial number and port path, state, whether it takes CAN FD, and the modes
    its driver has (modes) and lacks (lacks)."""
    if sys.platform == "win32":
        return []
    out = []
    nl: Optional[Netlink] = None
    try:
        nl = Netlink()
    except OSError:
        nl = None
    try:
        for name in can_interfaces():
            info = _sys_info(name)
            kind, up, operstate, mtu, state = "", False, "", 0, ""
            caps: frozenset[str] = frozenset()
            modes: Optional[set[str]] = None
            lacks: list[str] = []
            if nl is not None:
                try:
                    link = nl.link(socket.if_nametoindex(name))
                    li = link_info_from(link, info)
                    kind, up, operstate, mtu = link.kind, li.up, link.operstate, link.mtu
                    state, caps, modes = li.state, li.caps, modes_of(link.can)
                    if "tdc_const" not in link.can:
                        lacks = ["tdc-auto", "tdc-manual"]
                except OSError:
                    pass
            # modes: those the driver has (None: it does not say), for the bus form; lacks:
            # those it has not, also where it does not say (no TDC limits: no TDC)
            info.update(kind=kind, up=up, operstate=operstate, mtu=mtu, state=state,
                        fd="fd" in caps or mtu == CANFD_MTU, caps=sorted(caps),
                        modes=sorted(modes) if modes is not None else None, lacks=lacks,
                        hardware=_hardware(info, kind))
            out.append(info)
    finally:
        if nl is not None:
            nl.close()
    return out


def list_adapters() -> list[dict[str, Any]]:
    """adapters() as the bus form's adapter list has them: backend, channel, name,
    hardware, driver, serial, usb_path, caps (a list), available, and the rest of
    adapters()' keys."""
    out = []
    for a in adapters():
        usb = a.get("usb") or {}
        out.append({**a, "backend": "socketcan", "channel": a["name"],
                    "serial": usb.get("serial", ""), "usb_path": usb.get("path", ""),
                    "available": True})
    return out


KVASER_VENDOR = "0bfd"


def _by_usb(found: list[dict[str, Any]], key: str, wanted: str
            ) -> tuple[list[dict[str, Any]], Optional[int]]:
    """The interfaces among `found` whose USB device's `key` (serial, path) is `wanted`, and
    None; else, "wanted" as "...:N", all interfaces of such devices and N (see _channel)."""
    def device(text: str) -> list[dict[str, Any]]:
        out = [a for a in found if a["usb"][key] == text]
        if not out and key == "serial" and text.isdigit():
            # a Kvaser by the serial number alone, as CANlib tells it (Linux: 014244-27449)
            out = [a for a in found if a["usb"].get("vendor") == KVASER_VENDOR
                   and a["usb"]["serial"].rpartition("-")[2].isdigit()
                   and int(a["usb"]["serial"].rpartition("-")[2]) == int(text)]
            if len({a["usb"]["path"] for a in out}) > 1:
                return []
        return out

    out = device(wanted)
    base, sep, n = wanted.rpartition(":")
    if out or not sep or not n.isdigit():
        return out, None
    return device(base), int(n)


def _channel(found: list[dict[str, Any]], n: int) -> list[dict[str, Any]]:
    """Channel `n` of each USB device among `found` (all interfaces of each): its dev_port,
    counted from 0 as CANlib does (its place in that order where the driver gives them all
    the same)."""
    out = []
    for path in sorted({a["usb"]["path"] for a in found}):
        device = sorted((a for a in found if a["usb"]["path"] == path), key=_channel_order)
        ports = [a["dev_port"] for a in device]
        if len(set(ports)) < len(ports):
            ports = list(range(len(device)))
        out += [a for a, port in zip(device, ports, strict=True) if port == n]
    return out


def _channel_order(a: dict[str, Any]) -> tuple[int, int, str]:
    return a["dev_port"], a["dev_id"], a["name"]


def resolve(channel: str, serial: str = "", usb_path: str = "",
            log: Optional[Callable[[str], None]] = None) -> str:
    """The interface a bus's adapter is now: by USB serial number or port path when given
    (Linux numbers can0, can1 ... in the order the adapters appear), either with ":N" for
    channel N of an adapter with several, else by name. `log` is told when several channels
    fit (of one adapter, or of several with the same serial number) and none has the name
    any more. Raises AdapterMissing."""
    if serial or usb_path:
        found = [a for a in adapters() if a["usb"]]
        # the adapter first (its port tells apart two with one serial number), then its channel
        numbers = []
        for key, wanted in (("path", usb_path), ("serial", serial)):
            if wanted:
                found, n = _by_usb(found, key, wanted)
                numbers.append(n)
        whole = found
        for n in numbers:
            if n is not None:
                found = [a for a in found if a in _channel(whole, n)]
        if not found:
            what = " and ".join(x for x in (serial and f"serial number {serial}",
                                            usb_path and f"USB port {usb_path}") if x)
            raise AdapterMissing(f"No CAN adapter with {what} is plugged in.")
        names = [a["name"] for a in found]
        if channel in names:
            return channel
        # an adapter with several channels: the first one (dev_port order)
        found.sort(key=_channel_order)
        name = str(found[0]["name"])
        paths = sorted({a["usb"]["path"] for a in found})
        if len(paths) > 1 and log is not None:
            log(f"The adapters at the USB ports {', '.join(paths)} all have the serial number "
                f"{found[0]['usb']['serial']}: {name}, at {found[0]['usb']['path']}, is used. "
                "Give the USB port too to choose the adapter.")
        elif channel and len(found) > 1 and log is not None:
            log(f"{channel} is no longer a channel of the adapter with {len(names)} channels "
                f"({', '.join(sorted(names))}): {name}, its first one, is used. Write "
                f"{serial or usb_path}:0, :1 ... as its {'serial number' if serial else 'USB port'} "
                "to choose the channel whatever its name is.")
        return name
    if not channel:
        raise AdapterMissing("No CAN interface is named in the bus's adapter settings.")
    if not os.path.exists(os.path.join("/sys/class/net", channel)):
        raise AdapterMissing(f"There is no network interface {channel} (the adapter is "
                             "unplugged, or its driver is not loaded).")
    return channel


# what the log was told while opening an interface, and when: an interface that is down is
# opened every 2 s to look at it, which says the same every time
_told: dict[str, float] = {}
TELL_AGAIN_S = 3600.0


def _tell_once(log: Callable[[str], None], text: str) -> None:
    now = time.monotonic()
    if now - _told.get(text, -TELL_AGAIN_S) >= TELL_AGAIN_S:
        if len(_told) > 200:
            _told.clear()
        _told[text] = now
        log(text)


def _hw_timestamps(sock: socket.socket, name: str) -> Optional[bool]:
    """Whether the driver stamps frames with the adapter's clock (ETHTOOL_GET_TS_INFO,
    no privilege needed); None when it can't be asked."""
    if sys.platform == "win32":
        return None
    import array
    import fcntl
    buf = array.array("B", struct.pack("=I", ETHTOOL_GET_TS_INFO) + bytes(40))
    address = buf.buffer_info()[0]
    ifreq = struct.pack("@16sP", name.encode()[:15], address).ljust(40, b"\0")
    try:
        fcntl.ioctl(sock.fileno(), SIOCETHTOOL, ifreq)
    except OSError:
        return None
    so_timestamping = struct.unpack_from("=I", buf, 4)[0]
    return bool(so_timestamping & SOF_TIMESTAMPING_RAW_HARDWARE)


def _firmware(sock: socket.socket, name: str) -> str:
    """The adapter's firmware version as its driver reports it (ETHTOOL_GDRVINFO, as
    `ethtool -i` shows it; no privilege needed); "" when it can't be asked."""
    if sys.platform == "win32":
        return ""
    import array
    import fcntl
    buf = array.array("B", struct.pack("=I", ETHTOOL_GDRVINFO) + bytes(192))   # ethtool_drvinfo
    address = buf.buffer_info()[0]
    ifreq = struct.pack("@16sP", name.encode()[:15], address).ljust(40, b"\0")
    try:
        fcntl.ioctl(sock.fileno(), SIOCETHTOOL, ifreq)
    except OSError:
        return ""
    fw = bytes(buf[68:100]).split(b"\0", 1)[0]    # after cmd, driver[32], version[32]
    return fw.decode("ascii", "replace").strip()


def settings_from(can: dict[str, Any]) -> Optional[BusSettings]:
    """The BusSettings a CAN interface runs (from parse_link's `can`), None for a link
    without bit timing (vcan)."""
    bt = can.get("bittiming")
    if not bt:
        return None
    mode = int(can.get("ctrlmode", 0))
    dbt = can.get("data_bittiming") or {}
    fd = bool(mode & CAN_CTRLMODE_FD)
    tdc_mode, tdc = "", can.get("tdc") or {}
    if fd and mode & CAN_CTRLMODE_TDC_AUTO:
        tdc_mode = "auto"
    elif fd and mode & CAN_CTRLMODE_TDC_MANUAL:
        tdc_mode = "manual"
    elif fd and "tdc_const" in can:
        tdc_mode = "off"
    tdc_on = tdc_mode in ("auto", "manual")
    tests = {attr: bool(mode & bit) for attr, bit in TEST_MODE_BITS.items()}
    tests["fd_non_iso"] = fd and tests["fd_non_iso"]
    return BusSettings(
        **tests, tdc_mode=tdc_mode,
        # (in auto mode tdcv is what the controller measured: in LinkInfo.detail["tdc"])
        tdcv=int(tdc.get("tdcv", 0)) if tdc_mode == "manual" else 0,
        tdco=int(tdc.get("tdco", 0)) if tdc_on else 0,
        tdcf=int(tdc.get("tdcf", 0)) if tdc_on else 0,
        bitrate=bt["bitrate"], sample_point=bt["sample_point"] / 1000, sjw=bt["sjw"], fd=fd,
        data_bitrate=dbt.get("bitrate", 0) if fd else 0,
        data_sample_point=dbt.get("sample_point", 0) / 1000 if fd else 0.0,
        data_sjw=dbt.get("sjw", 0) if fd else 0,
        listen_only=bool(mode & CAN_CTRLMODE_LISTENONLY),
        one_shot=bool(mode & CAN_CTRLMODE_ONE_SHOT),
        restart_ms=int(can.get("restart_ms", 0)),
        berr_reporting=bool(mode & CAN_CTRLMODE_BERR_REPORTING),
        tq=bt["tq"], prop_seg=bt["prop_seg"], phase_seg1=bt["phase_seg1"],
        phase_seg2=bt["phase_seg2"],
        data_tq=dbt.get("tq", 0) if fd else 0, data_prop_seg=dbt.get("prop_seg", 0) if fd else 0,
        data_phase_seg1=dbt.get("phase_seg1", 0) if fd else 0,
        data_phase_seg2=dbt.get("phase_seg2", 0) if fd else 0)


def modes_of(can: dict[str, Any]) -> Optional[set[str]]:
    """The names of the modes a CAN interface's driver has (LinkInfo.caps' names), None
    when the kernel does not say (before Linux 6.0: IFLA_CAN_CTRLMODE_SUPPORTED)."""
    supported = can.get("ctrlmode_supported")
    if supported is None:
        return None
    return {CTRLMODE_NAMES[bit] for bit in CAPS_OF_MODES if supported & bit}


def data_phase(s: BusSettings, can: dict[str, Any]) -> Optional[tuple[int, int]]:
    """(the prescaler, the sample point in CAN clock periods) of the CAN FD data phase
    Linux sets up for `s` on an interface (parse_link's `can`): its segments as given, or
    what can_calc_bittiming() picks for the data bit rate. None when that can't be told
    (no clock or limits reported, a tq that two roundings make two prescalers of)."""
    clock = can.get("clock")
    if not clock:
        return None
    if s.data_tq and s.data_phase_seg2:
        ns = int(clock) * s.data_tq
        brps = {ns // 1_000_000_000, (ns + 499_999_999) // 1_000_000_000}
        if len(brps) != 1 or not min(brps):
            return None
        brp = brps.pop()
        return brp, brp * (1 + s.data_prop_seg + s.data_phase_seg1)
    from .bittiming import _limits_of, linux_calc
    limits = _limits_of(can.get("data_bittiming_const"), "data")
    t = linux_calc(limits, clock, s.data_bitrate, s.data_sample_point) if limits else None
    return (t.brp, t.brp * (1 + t.tseg1)) if t is not None else None


def tdc_problem(s: BusSettings, can: dict[str, Any]) -> str:
    """Why Linux won't run the transmitter delay compensation `s` asks for on an interface
    (parse_link's `can`) where unsupported() lets it pass ("" when it will), an English
    sentence. A driver with TDC reports its limits (IFLA_CAN_TDC, Linux 5.16 and later),
    also where the kernel does not say which modes it has (before 6.0): without them the
    kernel refuses TDC auto and manual (EOPNOTSUPP) once the interface is down. Auto
    without tdco is TDC left to the kernel, which turns it on only where the data phase's
    prescaler is 1 or 2 (ISO 11898-1) and its sample point is within the driver's tdco
    range (can_calc_tdco)."""
    if not s.fd or s.tdc_mode not in ("auto", "manual"):
        return ""
    if "tdc_const" not in can:
        return ("The adapter reports no transmitter delay compensation (Linux 5.16 or later "
                "reports it for a driver that has it): it can't do TDC in "
                f"{s.tdc_mode} mode.")
    if s.tdc_mode != "auto" or s.tdco:
        return ""
    phase = data_phase(s, can)
    if phase is None:
        return ""   # (the kernel's call)
    brp, point = phase
    if brp > 2:
        return ("Linux computes tdco for automatic transmitter delay compensation only "
                "where the data phase's prescaler is 1 or 2 (ISO 11898-1); this data bit "
                f"timing has {brp}: give tdco, or leave the TDC mode to the driver.")
    low = int((can.get("tdc_const") or {}).get("tdco_min", 0))
    if point < low:
        return (f"Linux puts tdco at the data sample point, {point} CAN clock periods, "
                f"below the adapter's smallest tdco {low}: give tdco, or leave the TDC mode "
                "to the driver.")
    return ""


def kernel_settings(s: BusSettings, can: dict[str, Any]) -> BusSettings:
    """`s` as an interface (parse_link's `can`) is asked for it: TDC off becomes "" (not
    named) where there is nothing to switch off, no TDC limits reported and no TDC mode on
    now. The helper's ip can't tell that before Linux 6.0 and would name `tdc-mode off`,
    which an iproute2 before 5.16 does not know and a kernel before 5.16 refuses."""
    if s.fd and s.tdc_mode == "off" and "tdc_const" not in can and \
            not int(can.get("ctrlmode", 0)) & CAN_CTRLMODE_TDC_MASK:
        return dataclasses.replace(s, tdc_mode="")
    return s


def link_info_from(link: LinkData, sysinfo: dict[str, Any],
                   hw_stamps: Optional[bool] = None) -> LinkInfo:
    """LinkInfo from what rtnetlink and /sys said."""
    can = link.can
    up = bool(link.flags & IFF_UP)
    if link.kind == "can":
        state = can.get("state", "unknown") if up else "stopped"
    else:   # vcan, vxcan: a bus without faults
        state = "error-active" if up else "stopped"
    supported = can.get("ctrlmode_supported")
    caps = modes_of(can) or set()
    if supported is None and link.mtu == CANFD_MTU:
        caps.add("fd")
    if link.kind == "can":
        caps.add("tx-flush")
        if sysinfo.get("driver") in IDENTIFY_DRIVERS:
            caps.add("identify")
    if hw_stamps:
        caps.add("hw-timestamps")
    detail: dict[str, Any] = {"kind": link.kind, "driver": sysinfo.get("driver", ""),
                              "operstate": link.operstate, "mtu": link.mtu,
                              "txqueuelen": link.txqlen, "running": bool(link.flags & IFF_RUNNING)}
    if "ctrlmode" in can:
        detail["ctrlmode"] = [n for b, n in CTRLMODE_NAMES.items() if can["ctrlmode"] & b]
    if supported is not None:
        detail["ctrlmode_supported"] = [n for b, n in CTRLMODE_NAMES.items() if supported & b]
    for key in ("driver_name", "bitrate_max", "bittiming_const", "data_bittiming_const",
                "tdc_const", "tdc"):
        if key in can:
            detail[key] = can[key]
    for key in ("error_warning", "error_passive", "bus_off"):
        if key in link.xstats:
            detail[key] = link.xstats[key]
    for key in ("rx_dropped", "tx_dropped", "rx_errors", "tx_errors", "rx_over_errors",
                "rx_fifo_errors"):
        if key in link.stats:
            detail[key] = link.stats[key]
    usb = sysinfo.get("usb")
    if usb:
        detail["usb"] = dict(usb)
    return LinkInfo(state=state, up=up, tec=can.get("tec"), rec=can.get("rec"),
                    settings=settings_from(can), clock=can.get("clock"),
                    restarts=link.xstats.get("restarts"), bus_errors=link.xstats.get("bus_error"),
                    arbitration_lost=link.xstats.get("arbitration_lost"), caps=frozenset(caps),
                    name=link.name, hardware=_hardware(sysinfo, link.kind), detail=detail)


# --------------------------------------------------------------------------- the backend
class SocketCanBackend:
    """A SocketCAN interface as a CanBackend."""

    confirms_tx = True

    def __init__(self, bus: Any, log: Optional[Callable[[str], None]] = None) -> None:
        self._adapter = bus.adapter
        self._log = log or (lambda text: None)
        self.iface = ""
        self.index = 0
        self.rcvbuf = 0
        # (3.12.0) for the scheduler's bursts: the frames the interface's queue holds
        # (txqueuelen; the driver takes at least one more, so a burst alone never meets a
        # full queue); None: txqueuelen 0, an interface without a queue, the scheduler's
        # own limit
        self.tx_capacity: Optional[int] = None
        self._sock: Optional[socket.socket] = None
        self._poll: Any = None
        self._ovfl: Optional[int] = None
        self._pending_error: Optional[OSError] = None
        self._nl: Optional[Netlink] = None
        self._nl_lock = threading.Lock()
        self._sysinfo: dict[str, Any] = {}
        self._hw_stamps: Optional[bool] = None
        self._firmware = ""
        self._seen_hw = False
        # until when (monotonic) an ENETDOWN is our own down and up (apply, flush_tx): the
        # socket reports it once; it is no reason to open the adapter again
        self._own_cycle_until = 0.0
        self._own_cycle_pending = False

    # ------------------------------------------------------------------ CanBackend
    def open(self) -> None:
        if sys.platform == "win32":
            raise NotSupported("SocketCAN adapters are a Linux feature.")
        a = self._adapter
        name = resolve(a.channel, a.match.serial, a.match.usb_path,
                       lambda text: _tell_once(self._log, text))
        if _read(f"/sys/class/net/{name}/type") != str(ARPHRD_CAN):
            raise NotSupported(f"{name} is not a CAN interface.")
        try:
            index = socket.if_nametoindex(name)
        except OSError:
            raise AdapterMissing(f"The network interface {name} is gone.") from None
        sock = socket.socket(AF_CAN, socket.SOCK_RAW, CAN_RAW)
        try:
            try:
                sock.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
            except OSError:
                pass   # a kernel without CAN FD: classic frames only
            sock.setsockopt(SOL_CAN_RAW, CAN_RAW_ERR_FILTER, CAN_ERR_MASK)
            sock.setsockopt(SOL_CAN_RAW, CAN_RAW_RECV_OWN_MSGS, 1)
            try:
                sock.setsockopt(SOL_SOCKET, SO_TIMESTAMPING, TS_FLAGS)
            except OSError:
                sock.setsockopt(SOL_SOCKET, SO_TIMESTAMPNS, 1)
            sock.setsockopt(SOL_SOCKET, SO_RXQ_OVFL, 1)
            self.rcvbuf = self._raise_rcvbuf(sock, name)
            sock.bind((name,))
            sock.setblocking(False)
        except OSError as e:
            sock.close()
            if e.errno in (errno.ENODEV, errno.ENXIO):
                raise AdapterMissing(f"The network interface {name} is gone.") from None
            raise BackendError(f"Opening {name} failed: {e.strerror or e}.") from None
        poll = select.poll()
        poll.register(sock.fileno(), select.POLLIN | select.POLLERR)
        self.iface, self.index = name, index
        self._sock, self._poll = sock, poll
        self._ovfl = None
        self._pending_error = None
        self._sysinfo = _sys_info(name)
        try:
            txqueuelen = int(_read(f"/sys/class/net/{name}/tx_queue_len") or 0)
        except ValueError:
            txqueuelen = 0
        self.tx_capacity = txqueuelen if txqueuelen > 0 else None
        self._hw_stamps = _hw_timestamps(sock, name)
        self._firmware = _firmware(sock, name)
        self._seen_hw = False

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        with self._nl_lock:
            nl, self._nl = self._nl, None
        if nl is not None:
            nl.close()

    def recv(self, timeout: float) -> list[RawRx]:
        if sys.platform == "win32":
            raise NotSupported("SocketCAN adapters are a Linux feature.")
        sock = self._sock
        if sock is None:
            raise AdapterMissing("The CAN interface is closed.")
        if self._pending_error is not None:
            e, self._pending_error = self._pending_error, None
            if not self._own_cycle(e):
                raise self._error(e)
        try:
            ready = self._poll.poll(max(0, int(timeout * 1000)))
        except OSError as e:
            if self._own_cycle(e):
                return []
            raise self._error(e) from None
        if not ready:
            return []
        out: list[RawRx] = []
        while len(out) < RECV_BATCH:
            try:
                buf, anc, msg_flags, _addr = sock.recvmsg(CANFD_MTU, ANC_SPACE)
            except (BlockingIOError, InterruptedError):
                break
            except OSError as e:
                if out:
                    self._pending_error = e
                    break
                if self._own_cycle(e):
                    return []
                raise self._error(e) from None
            if len(buf) < CAN_MTU:
                continue
            can_id, flags, length, data = unpack_frame(buf)
            sw, hw, drops = parse_ancillary(anc)
            dropped = 0
            if drops is not None:
                if self._ovfl is not None and drops >= self._ovfl:
                    dropped = drops - self._ovfl
                elif self._ovfl is None:
                    dropped = drops
                self._ovfl = drops
            if hw:
                self._seen_hw = True
            own = bool(msg_flags & MSG_CONFIRM)
            if not own and msg_flags & MSG_DONTROUTE and not can_id & CAN_ERR_FLAG:
                flags |= F_TX   # sent through this adapter by another program of this computer
            out.append(RawRx(sw or time.time_ns(), hw, can_id, flags, length, data, own,
                             dropped))
        return out

    def send(self, can_id: int, flags: int, length: int, data: bytes) -> None:
        if sys.platform == "win32":
            raise NotSupported("SocketCAN adapters are a Linux feature.")
        sock = self._sock
        if sock is None:
            raise AdapterMissing("The CAN interface is closed.")
        frame = pack_frame(can_id, flags, length, data)
        try:
            sock.send(frame, MSG_DONTWAIT)
        except (BlockingIOError, InterruptedError):
            raise TxQueueFull(f"The transmit queue of {self.iface} is full.") from None
        except OSError as e:
            if e.errno in (errno.ENOBUFS, errno.EAGAIN):
                raise TxQueueFull(f"The transmit queue of {self.iface} is full.") from None
            if e.errno == errno.EINVAL:
                raise BackendError(f"{self.iface} refused the frame (a CAN FD frame while "
                                   "CAN FD is off?).") from None
            raise self._error(e) from None

    def link_info(self) -> LinkInfo:
        if sys.platform == "win32":
            raise NotSupported("SocketCAN adapters are a Linux feature.")
        if not self.index:
            raise AdapterMissing("The CAN interface is not open.")
        try:
            link = self._netlink(lambda nl: nl.link(self.index))
        except OSError as e:
            if e.errno in (errno.ENODEV, errno.ENXIO):
                raise AdapterMissing(f"The network interface {self.iface} is gone.") from None
            raise BackendError(f"Reading the state of {self.iface} failed: "
                               f"{e.strerror or e}.") from None
        info = link_info_from(link, self._sysinfo, self._hw_stamps or self._seen_hw)
        info.detail["rcvbuf"] = self.rcvbuf
        if self._firmware:
            info.detail["firmware"] = self._firmware
        return info

    def apply(self, settings: BusSettings) -> None:
        link = self._link_data()
        if link.kind != "can":
            raise NotSupported(f"{self.iface} is a virtual CAN interface ({link.kind or '?'}): "
                               "it has no bit timing or modes to set.")
        # what the driver lacks is refused before the interface goes down, with the reason
        if problem := (unsupported(settings, modes_of(link.can), link.can.get("tdc_const"))
                       or tdc_problem(settings, link.can)):
            raise NotSupported(f"{self.iface}: {problem}")
        settings = kernel_settings(settings, link.can)
        body = newlink_settings(self.index, settings, link.can.get("ctrlmode_supported"),
                                link.can.get("ctrlmode"), "tdc_const" in link.can)

        def own() -> None:
            self._netlink(lambda nl: nl.set(newlink_updown(self.index, False)))
            try:
                self._netlink(lambda nl: nl.set(body))
            except OSError:
                # (up with what it had; one that never had bit timing refuses that too: the
                # reason to tell is why the settings were refused)
                with contextlib.suppress(OSError):
                    self._netlink(lambda nl: nl.set(newlink_updown(self.index, True)))
                raise
            self._netlink(lambda nl: nl.set(newlink_updown(self.index, True)))

        self._cycling(lambda: self._privileged("Changing the settings of", own,
                                               lambda h: h.configure(self.iface, settings)))

    def flush_tx(self) -> None:
        link = self._link_data()
        if link.kind != "can":
            return   # vcan: a frame is on the "bus" as soon as it is written

        def own() -> None:
            self._netlink(lambda nl: nl.set(newlink_updown(self.index, False)))
            self._netlink(lambda nl: nl.set(newlink_updown(self.index, True)))

        self._cycling(lambda: self._privileged("Flushing the transmit queue of", own,
                                               lambda h: h.flush(self.iface)))

    def restart(self) -> None:
        link = self._link_data()
        if link.kind != "can":
            raise NotSupported(f"{self.iface} is a virtual CAN interface: it has no bus-off.")
        if link.can.get("state") != "bus-off":
            raise BackendError(f"{self.iface} is not in bus-off: there is nothing to restart.")

        def own() -> None:
            try:
                self._netlink(lambda nl: nl.set(newlink_restart(self.index)))
            except OSError as e:
                if e.errno in (errno.EPERM, errno.EACCES):
                    raise
            # some drivers (Kvaser's hydra with restart-ms 0) stop the chip at bus-off and
            # ignore the restart request: down and up starts it again
            time.sleep(0.2)
            if self._link_data().can.get("state") == "bus-off":
                self._netlink(lambda nl: nl.set(newlink_updown(self.index, False)))
                self._netlink(lambda nl: nl.set(newlink_updown(self.index, True)))

        self._cycling(lambda: self._privileged("Restarting", own,
                                               lambda h: h.restart(self.iface)))

    def identify(self, seconds: int) -> None:
        """Blinks the adapter's LED for `seconds` (1..60) through the helper's
        can.identify (ethtool --identify; drivers that have it: caps "identify")."""
        link = self._link_data()
        if link.kind != "can":
            raise NotSupported(f"{self.iface} is a virtual CAN interface: it has no LED.")
        helper = _helper()
        if helper is None:
            raise NotPermitted(f"Blinking the LED of {self.iface} needs the ser2netweb helper "
                               "(ethtool --identify needs CAP_NET_ADMIN); the helper is not "
                               "installed or not running.")
        helper.identify(self.iface, seconds)

    # ------------------------------------------------------------------ inside
    def _cycling(self, call: Callable[[], None]) -> None:
        """Runs a down and up of our own (directly or through the helper): the reader's
        ENETDOWN meanwhile, or within OWN_CYCLE_S after it, is not taken for a lost
        interface. When the call fails and the interface is down after it, it is: the hub
        then looks at it again and again, and sets it up once it can."""
        self._own_cycle_until = time.monotonic() + HELPER_WAIT_S + OWN_CYCLE_S
        self._own_cycle_pending = True
        try:
            call()
        except Exception:
            try:
                up = bool(self._link_data().flags & IFF_UP)
            except Exception:
                up = False
            if not up:
                taken, self._own_cycle_pending = not self._own_cycle_pending, False
                if taken:       # (the reader passed over its ENETDOWN: told again)
                    self._pending_error = OSError(errno.ENETDOWN, os.strerror(errno.ENETDOWN))
            raise
        finally:
            self._own_cycle_until = time.monotonic() + OWN_CYCLE_S

    def _own_cycle(self, e: OSError) -> bool:
        """Whether `e` is the ENETDOWN of our own down and up (taken once)."""
        if e.errno != errno.ENETDOWN or not self._own_cycle_pending or \
                time.monotonic() >= self._own_cycle_until:
            return False
        self._own_cycle_pending = False
        return True

    def _error(self, e: OSError) -> BackendError:
        if e.errno == errno.ENETDOWN:
            return AdapterMissing(f"The network interface {self.iface} went down.")
        if e.errno in (errno.ENODEV, errno.ENXIO, errno.EBADF):
            return AdapterMissing(f"The network interface {self.iface} is gone.")
        return BackendError(f"{self.iface}: {e.strerror or e}.")

    def _netlink(self, call: Callable[[Netlink], Any]) -> Any:
        with self._nl_lock:
            if self._nl is None:
                self._nl = Netlink()
            nl = self._nl
        return call(nl)

    def _link_data(self) -> LinkData:
        if not self.index:
            raise AdapterMissing("The CAN interface is not open.")
        try:
            return self._netlink(lambda nl: nl.link(self.index))
        except OSError as e:
            raise AdapterMissing(f"The network interface {self.iface} is gone: "
                                 f"{e.strerror or e}.") from None

    def _privileged(self, what: str, own: Callable[[], None],
                    helped: Callable[[Any], None]) -> None:
        """Does it with this process's rights, else through the helper, else NotPermitted."""
        try:
            own()
            return
        except OSError as e:
            if e.errno not in (errno.EPERM, errno.EACCES):
                raise BackendError(f"{what} {self.iface} failed: {e.strerror or e}.") from None
        helper = _helper()
        if helper is None:
            raise NotPermitted(f"{what} {self.iface} needs the ser2netweb helper (or "
                               "ser2netweb running with CAP_NET_ADMIN); the helper is not "
                               "installed or not running.")
        try:
            helped(helper)
        except BackendError:
            raise
        except OSError as e:
            raise BackendError(f"{what} {self.iface} through the helper failed: {e}.") from None

    def _raise_rcvbuf(self, sock: socket.socket, name: str) -> int:
        """Makes the receive buffer as large as allowed; the size the kernel granted."""
        try:
            sock.setsockopt(SOL_SOCKET, SO_RCVBUF, RCVBUF_WANTED)
        except OSError:
            pass
        size = sock.getsockopt(SOL_SOCKET, SO_RCVBUF)
        if size >= RCVBUF_WANTED:
            return size
        try:
            sock.setsockopt(SOL_SOCKET, SO_RCVBUFFORCE, RCVBUF_WANTED)
            return sock.getsockopt(SOL_SOCKET, SO_RCVBUF)
        except OSError:
            pass
        helper = _helper()
        if helper is not None:
            try:
                return int(helper.raise_rcvbuf(sock, RCVBUF_WANTED))
            except Exception as e:
                _tell_once(self._log, "the helper could not raise the receive buffer of "
                                      f"{name}: {e}")
        frames = size // 1000
        _tell_once(self._log, f"the receive buffer of {name} is {size} bytes "
                   f"(net.core.rmem_max), about {frames} frames; at 20000 frames/s a pause of "
                   f"the reader longer than {max(1, frames // 20)} ms loses frames (the "
                   "helper, or a larger net.core.rmem_max, raises it)")
        return size
