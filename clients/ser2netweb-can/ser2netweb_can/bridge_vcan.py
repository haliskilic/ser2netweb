"""The local side of `ser2netweb-can attach BUS --vcan vcan0` (Linux): a SocketCAN interface,
usually a virtual one, so that can-utils, Wireshark, the kernel's ISO-TP and J1939 sockets
and every SocketCAN program work with the remote bus as with an adapter plugged in here.

    sudo modprobe vcan
    sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up   # mtu 72: CAN FD

Standard library only (a raw CAN socket). The bridge's socket does not receive its own
writes (CAN_RAW_RECV_OWN_MSGS is off), so a frame that came from the server is never sent
back; the other programs on vcan0 see it (loopback stays on). Error frames from the server
are written as error frames (a program sees them with CAN_RAW_ERR_FILTER, candump -e)."""
from __future__ import annotations

import errno
import logging
import os
import select
import socket
import struct
import sys
import time
from typing import Any, Dict, List, Optional

from .bridge import BridgeError, LocalFrame
from .frames import CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, Frame

log = logging.getLogger("ser2netweb_can")

SOL_CAN_RAW = 101
CAN_RAW_FILTER, CAN_RAW_ERR_FILTER, CAN_RAW_LOOPBACK, CAN_RAW_RECV_OWN_MSGS = 1, 2, 3, 4
CAN_RAW_FD_FRAMES = 5
SO_TIMESTAMPNS = 35
CAN_MTU, CANFD_MTU = 16, 72
CANFD_BRS, CANFD_ESI, CANFD_FDF = 0x01, 0x02, 0x04
_CLASSIC = struct.Struct("=IBBBB8s")    # can_id, len, __pad, __res0, len8_dlc, data
_FD = struct.Struct("=IBBBB64s")        # can_id, len, flags, __res0, __res1, data
_TIMESPEC = struct.Struct("@ll")


def pack(frame: Frame) -> bytes:
    """Linux's struct can_frame / canfd_frame of a frame."""
    data = bytes(frame.data[:frame.length])
    if frame.flags & F_FD:
        flags = (CANFD_FDF | (CANFD_BRS if frame.flags & F_BRS else 0)
                 | (CANFD_ESI if frame.flags & F_ESI else 0))
        return _FD.pack(frame.can_id, frame.length, flags, 0, 0, data)
    raw = (frame.flags >> F_RAW_DLC_SHIFT) & 0x0F
    return _CLASSIC.pack(frame.can_id, frame.length, 0, 0,
                         raw if frame.length == 8 and raw > 8 else 0, data)


def unpack(raw: bytes, ts_ns: int) -> Optional[LocalFrame]:
    """A frame read from the socket, None for anything else."""
    if len(raw) == CANFD_MTU:
        can_id, length, flags, _r0, _r1, data = _FD.unpack(raw)
        return LocalFrame(can_id, F_FD | (F_BRS if flags & CANFD_BRS else 0), min(length, 64),
                          data[:min(length, 64)], ts_ns)
    if len(raw) == CAN_MTU:
        can_id, length, _pad, _r0, dlc, data = _CLASSIC.unpack(raw)
        length = min(length, 8)
        # (a data frame of 8 bytes with a DLC of 9..15, as cansend's 123#..._C writes it)
        flags = (dlc << F_RAW_DLC_SHIFT if length == 8 and 8 < dlc <= 15
                 and not can_id & CAN_RTR_FLAG else 0)
        return LocalFrame(can_id, flags, length,
                          b"" if can_id & CAN_RTR_FLAG else data[:length], ts_ns)
    return None


def interface_mtu(name: str) -> Optional[int]:
    try:
        with open(f"/sys/class/net/{name}/mtu", encoding="ascii") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


class VcanPort:
    """A SocketCAN interface as the local side of a bridge."""

    def __init__(self, interface: str) -> None:
        # an empty name would bind the socket to every CAN interface of the host
        if not interface or not interface.strip() or "/" in interface:
            raise BridgeError(f"not a network interface name: {interface!r} (e.g. vcan0)")
        self.name = interface
        self.fd_ok = False
        self._sock: Any = None
        self._space = 0
        self._warned_fd = False

    def open(self, settings: Dict[str, Any]) -> None:
        if not sys.platform.startswith("linux"):
            raise BridgeError("--vcan needs Linux (SocketCAN); on Windows use "
                              "--kvaser-virtual")
        if not os.path.isdir(f"/sys/class/net/{self.name}"):
            raise BridgeError(f"there is no network interface {self.name}: sudo modprobe vcan; "
                              f"sudo ip link add {self.name} type vcan; sudo ip link set "
                              f"{self.name} mtu 72 up")
        sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        try:
            mtu = interface_mtu(self.name) or CAN_MTU
            if mtu >= CANFD_MTU:
                sock.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
                self.fd_ok = True
            sock.setsockopt(SOL_CAN_RAW, CAN_RAW_ERR_FILTER, struct.pack("=I", 0))
            sock.setsockopt(SOL_CAN_RAW, CAN_RAW_RECV_OWN_MSGS, 0)
            sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
            sock.bind((self.name,))
        except OSError as e:
            sock.close()
            raise BridgeError(f"{self.name}: {e.strerror or e} (is it a CAN interface, and "
                              "up?)") from None
        sock.setblocking(False)
        self._space = socket.CMSG_SPACE(_TIMESPEC.size)
        self._sock = sock
        if settings.get("fd") and not self.fd_ok:
            self._warn_fd()

    def _warn_fd(self) -> None:
        if not self._warned_fd:
            self._warned_fd = True
            log.warning(
                "%s has the MTU of classic CAN: CAN FD frames of the bus cannot be written to "
                "it (sudo ip link set %s down; sudo ip link set %s mtu 72 up)", self.name,
                self.name, self.name)

    def read(self, timeout: float) -> List[LocalFrame]:
        if self._sock is None:
            time.sleep(timeout)
            return []
        ready, _w, _x = select.select([self._sock], [], [], timeout)
        out: List[LocalFrame] = []
        if not ready:
            return out
        while len(out) < 256:
            try:
                raw, ancillary, _flags, _addr = self._sock.recvmsg(CANFD_MTU, self._space)
            except (BlockingIOError, InterruptedError):
                break
            ts = 0
            for level, kind, value in ancillary:
                if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS \
                        and len(value) >= _TIMESPEC.size:
                    sec, nsec = _TIMESPEC.unpack_from(value)
                    ts = sec * 1_000_000_000 + nsec
            frame = unpack(raw, ts or time.time_ns())
            if frame is not None:
                out.append(frame)
        return out

    def write(self, frame: Frame) -> bool:
        if self._sock is None:
            return False
        if frame.flags & F_FD and not self.fd_ok:
            self._warn_fd()
            return False
        try:
            self._sock.send(pack(frame))
            return True
        except (BlockingIOError, InterruptedError):
            return False
        except OSError as e:
            if e.errno in (errno.ENOBUFS, errno.EAGAIN, errno.EINVAL, errno.ENETDOWN):
                return False
            raise

    def reconfigure(self, settings: Dict[str, Any]) -> None:
        if settings.get("fd") and not self.fd_ok:
            self._warn_fd()

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()
