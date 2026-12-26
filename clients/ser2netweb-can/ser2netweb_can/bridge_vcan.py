"""The local side of `ser2netweb-can attach BUS --vcan vcan0` (Linux): a SocketCAN interface,
usually a virtual one, so that can-utils, Wireshark, the kernel's ISO-TP and J1939 sockets
and every SocketCAN program work with the remote bus as with an adapter plugged in here.

    sudo modprobe vcan
    sudo ip link add vcan0 type vcan && sudo ip link set vcan0 mtu 72 up   # mtu 72: CAN FD

Standard library only (a raw CAN socket). The bridge's socket does not receive its own
writes (CAN_RAW_RECV_OWN_MSGS is off), so a frame that came from the server is never sent
back; the other programs on vcan0 see it (loopback stays on). Error frames from the server
are written as error frames (a program sees them with CAN_RAW_ERR_FILTER, candump -e).

A vcan takes frames at the speed of memory, and the kernel drops what does not fit into the
socket's buffer (some hundred frames): a thread of its own does nothing but empty it, and
what is lost all the same is counted (the socket's drop counter, SO_MEMINFO)."""
from __future__ import annotations

import collections
import errno
import logging
import os
import select
import socket
import struct
import sys
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple

from .bridge import BridgeError, LocalFrame
from .frames import CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, Frame

log = logging.getLogger("ser2netweb_can")

SOL_CAN_RAW = 101
CAN_RAW_FILTER, CAN_RAW_ERR_FILTER, CAN_RAW_LOOPBACK, CAN_RAW_RECV_OWN_MSGS = 1, 2, 3, 4
CAN_RAW_FD_FRAMES = 5
SO_TIMESTAMPNS, SO_RCVBUFFORCE, SO_MEMINFO = 35, 33, 55
_MEMINFO = struct.Struct("=9I")     # (the last one: frames the socket dropped)
RCVBUF = 4 << 20            # asked for (the kernel gives at most net.core.rmem_max)
QUEUE_MAX = 200_000         # frames read and not taken yet
BURST = 32                  # more frames than this at once are a burst: ...
BURST_PAUSE_S = 0.002       # ... handed on when nothing came for this long ...
BURST_MAX_S = 0.05          # ... or after this long
IFF_UP = 0x1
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


def _stamp(ancillary: Any) -> int:
    """The kernel's time stamp of a frame (now without one)."""
    for level, kind, value in ancillary:
        if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS \
                and len(value) >= _TIMESPEC.size:
            sec, nsec = _TIMESPEC.unpack_from(value)
            return int(sec * 1_000_000_000 + nsec)
    return time.time_ns()


def interface_mtu(name: str) -> Optional[int]:
    try:
        with open(f"/sys/class/net/{name}/mtu", encoding="ascii") as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


def interface_up(name: str) -> Optional[bool]:
    """Whether the interface is up; None when that can't be told (or there is none)."""
    try:
        with open(f"/sys/class/net/{name}/flags", encoding="ascii") as fh:
            return bool(int(fh.read().strip(), 16) & IFF_UP)
    except (OSError, ValueError):
        return None


class VcanPort:
    """A SocketCAN interface as the local side of a bridge."""

    kernel_stamps = True

    def __init__(self, interface: str) -> None:
        # an empty name would bind the socket to every CAN interface of the host
        if not interface or not interface.strip() or "/" in interface:
            raise BridgeError(f"not a network interface name: {interface!r} (e.g. vcan0)")
        self.name = interface
        self.fd_ok = False
        self.lost = 0             # frames the kernel (or a full queue) dropped
        self._dropped = 0         # the socket's own count of them
        self._sock: Any = None
        self._space = 0
        self._warned_fd = False
        self._queue: Deque[Tuple[bytes, int]] = collections.deque()   # raw frame, time stamp
        self._cond = threading.Condition()
        self._closing = threading.Event()
        self._down = threading.Event()   # a read or a write found it down
        self._drainer: Optional[threading.Thread] = None
        self._error: Optional[Exception] = None   # why the drainer ended

    def device(self) -> str:
        return f"can-{self.name}"

    def open(self, settings: Dict[str, Any]) -> None:
        if not sys.platform.startswith("linux"):
            raise BridgeError("--vcan needs Linux (SocketCAN); on Windows use "
                              "--kvaser-virtual")
        if not os.path.isdir(f"/sys/class/net/{self.name}"):
            raise BridgeError(f"there is no network interface {self.name}: sudo modprobe vcan; "
                              f"sudo ip link add {self.name} type vcan; sudo ip link set "
                              f"{self.name} mtu 72 up")
        if interface_up(self.name) is False:
            raise BridgeError(f"{self.name} is down: sudo ip link set {self.name} up")
        sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        try:
            self._use_fd(sock)
            sock.setsockopt(SOL_CAN_RAW, CAN_RAW_ERR_FILTER, struct.pack("=I", 0))
            sock.setsockopt(SOL_CAN_RAW, CAN_RAW_RECV_OWN_MSGS, 0)
            sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, SO_RCVBUFFORCE, RCVBUF)   # (root)
            except OSError:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RCVBUF)
            sock.bind((self.name,))
        except OSError as e:
            sock.close()
            raise BridgeError(f"{self.name}: {e.strerror or e} (is it a CAN interface, and "
                              "up?)") from None
        sock.setblocking(False)
        self._space = socket.CMSG_SPACE(_TIMESPEC.size)
        self._dropped = 0
        self._sock = sock
        self._drainer = threading.Thread(target=self._drain, args=(sock,), daemon=True,
                                         name="ser2netweb-can-vcan")
        self._drainer.start()
        if settings.get("fd") and not self.fd_ok:
            self._warn_fd()

    def _use_fd(self, sock: Any) -> None:
        """CAN FD frames too, when the interface has their MTU."""
        self.fd_ok = (interface_mtu(self.name) or CAN_MTU) >= CANFD_MTU
        sock.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1 if self.fd_ok else 0)

    def _warn_fd(self) -> None:
        if not self._warned_fd:
            self._warned_fd = True
            log.warning(
                "%s has the MTU of classic CAN: CAN FD frames of the bus cannot be written to "
                "it (sudo ip link set %s down; sudo ip link set %s mtu 72 up)", self.name,
                self.name, self.name)

    # ------------------------------------------------------------------ reading
    def _drain(self, sock: Any) -> None:
        """The thread that empties the socket into the queue."""
        try:
            while not self._closing.is_set():
                ready, _w, _x = select.select([sock], [], [], 0.2)
                if ready:
                    self._drain_burst(sock)
                if self._down.is_set():
                    self._wait_up(sock)
        except Exception as e:
            with self._cond:
                self._error = e
                self._cond.notify_all()

    def _drain_burst(self, sock: Any) -> None:
        """What the socket has; the rest of a burst too before it is handed on (the thread
        that takes it then keeps this one waiting for the interpreter)."""
        got: List[Tuple[bytes, int]] = []
        end = time.monotonic() + BURST_MAX_S
        while True:
            try:
                raw, ancillary, _flags, _addr = sock.recvmsg(CANFD_MTU, self._space)
            except (BlockingIOError, InterruptedError):
                if len(got) > BURST and time.monotonic() < end and select.select(
                        [sock], [], [], BURST_PAUSE_S)[0]:
                    continue
                break
            except OSError as e:
                if e.errno != errno.ENETDOWN:
                    raise
                self._down.set()     # (reported once; the socket stays bound)
                break
            got.append((raw, _stamp(ancillary)))
            if not len(got) & 0xFF and time.monotonic() >= end:
                break
        self._count_dropped(sock)
        if got:
            with self._cond:
                room = max(0, QUEUE_MAX - len(self._queue))
                self.lost += max(0, len(got) - room)
                self._queue.extend(got[:room])
                self._cond.notify_all()

    def _count_dropped(self, sock: Any) -> None:
        try:
            info = sock.getsockopt(socket.SOL_SOCKET, SO_MEMINFO, _MEMINFO.size)
        except OSError:       # (a kernel before 4.12)
            return
        if len(info) == _MEMINFO.size:
            total = _MEMINFO.unpack(info)[-1]
            self.lost += (total - self._dropped) & 0xFFFFFFFF
            self._dropped = total

    def _wait_up(self, sock: Any) -> None:
        """The interface was set down (to give it another MTU, for one): goes on once it is
        up again."""
        log.warning("%s is down: waiting for it (sudo ip link set %s up)", self.name, self.name)
        while interface_up(self.name) is False:
            if self._closing.wait(0.2):
                return
        self._down.clear()
        self._use_fd(sock)
        log.warning("%s is up again%s", self.name, ", with CAN FD" if self.fd_ok else "")

    def read(self, timeout: float) -> List[LocalFrame]:
        with self._cond:
            if not self._queue and self._error is None:
                self._cond.wait(timeout)
            if not self._queue and self._error is not None:
                raise self._error
            raws = [self._queue.popleft() for _ in range(min(256, len(self._queue)))]
        return [frame for raw, ts in raws for frame in (unpack(raw, ts),) if frame is not None]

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
            if e.errno == errno.ENETDOWN:
                self._down.set()     # (told once, here or to the thread that reads)
                return False
            if e.errno in (errno.ENOBUFS, errno.EAGAIN, errno.EINVAL):
                return False
            raise

    def reconfigure(self, settings: Dict[str, Any]) -> None:
        if settings.get("fd") and not self.fd_ok:
            self._warn_fd()

    def close(self) -> None:
        sock, self._sock = self._sock, None
        self._closing.set()
        if self._drainer is not None:
            self._drainer.join(5)
        if sock is not None:
            sock.close()
