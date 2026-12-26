"""The USB/IP handshake of exclusive mode (lending a bus's USB adapter to one developer PC):
ser2netweb answers the two requests of the USB/IP protocol that come before any USB traffic
(https://docs.kernel.org/usb/usbip_protocol.html, v1.1.1, big-endian) and nothing else:

  OP_REQ_DEVLIST  -> OP_REP_DEVLIST: the devices this client may attach (lend.py decides:
                     a lease of its address), each a 312-byte device record and 4 bytes per
                     interface;
  OP_REQ_IMPORT   (a bus id string) -> the lease is checked, the root helper hands the
                     device to the kernel's usbip-host and the connection to its stub
                     (usb.export), and only then OP_REP_IMPORT (status, and on success the
                     device record with the bus id the client asked for), as the kernel's
                     usbipd does it (tools/usb/usbip/src/usbipd.c: recv_request_import
                     exports first, replies after). The URBs then flow between the client
                     and the kernel: ser2netweb closes its copy of the socket.

One request per connection, as usbipd. The request is read with plain recv() calls of the
exact sizes, in a thread of its own (no buffered stream that could read ahead into what
belongs to the kernel), with a time limit. Standard library only.
"""
from __future__ import annotations

import ipaddress
import socket
import struct
import threading
import time
from collections.abc import Callable
from typing import Any, Optional, Protocol

USBIP_VERSION = 0x0111
OP_REQ_DEVLIST, OP_REP_DEVLIST = 0x8005, 0x0005
OP_REQ_IMPORT, OP_REP_IMPORT = 0x8003, 0x0003
# status of a reply (usbip_common.h)
ST_OK, ST_NA, ST_DEV_BUSY, ST_DEV_ERR, ST_NODEV, ST_ERROR = 0, 1, 2, 3, 4, 5

OP_COMMON = struct.Struct(">HHI")                    # version, code, status
DEVICE = struct.Struct(">256s32sIIIHHHBBBBBB")       # struct usbip_usb_device: 312 bytes
INTERFACE = struct.Struct(">BBBx")                   # struct usbip_usb_interface: 4 bytes
DEVLIST_COUNT = struct.Struct(">I")
PATH_SIZE, BUSID_SIZE = 256, 32
if (DEVICE.size, INTERFACE.size, OP_COMMON.size) != (312, 4, 8):  # (the protocol's sizes)
    raise ImportError("the USB/IP record layouts are wrong")

HANDSHAKE_S = 10.0     # a client that hasn't sent its request by then is dropped
ACCEPT_PAUSE_S = 0.5   # after an accept() that failed
MAX_HANDSHAKES = 8     # connections in the handshake at a time (more are closed at once)
_FIELDS = (("busnum", 0xFFFFFFFF), ("devnum", 0xFFFFFFFF), ("speed", 0xFFFFFFFF),
           ("idVendor", 0xFFFF), ("idProduct", 0xFFFF), ("bcdDevice", 0xFFFF),
           ("bDeviceClass", 0xFF), ("bDeviceSubClass", 0xFF), ("bDeviceProtocol", 0xFF),
           ("bConfigurationValue", 0xFF), ("bNumConfigurations", 0xFF),
           ("bNumInterfaces", 0xFF))


def _cut(text: str, size: int) -> bytes:
    """A NUL-terminated string field of `size` bytes (at most size - 1 of text)."""
    return text.encode("utf-8", "replace")[:size - 1]


def _num(record: dict[str, Any], name: str, top: int) -> int:
    value = record.get(name, 0)
    return value if isinstance(value, int) and not isinstance(value, bool) and \
        0 <= value <= top else 0


def pack_op_common(code: int, status: int = ST_OK) -> bytes:
    return OP_COMMON.pack(USBIP_VERSION, code, status)


def pack_device(record: dict[str, Any], busid: str) -> bytes:
    """The 312-byte device record (usbip_net_pack_usb_device) of a device as the helper
    read it (usb.py: UsbSysfs.record), under the bus id `busid`."""
    nums = [_num(record, name, top) for name, top in _FIELDS]
    return DEVICE.pack(_cut(str(record.get("path", "")), PATH_SIZE), _cut(busid, BUSID_SIZE),
                       *nums)


def pack_interfaces(record: dict[str, Any]) -> bytes:
    """bNumInterfaces interface records (class, subclass, protocol, padding): what the
    client reads after the device record of a device list."""
    count = _num(record, "bNumInterfaces", 0xFF)
    given = record.get("interfaces")
    items = given if isinstance(given, list) else []
    out = []
    for i in range(count):
        entry = items[i] if i < len(items) and isinstance(items[i], (list, tuple)) else ()
        values = [v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 0xFF
                  else 0 for v in list(entry)[:3]]
        out.append(INTERFACE.pack(*(values + [0] * (3 - len(values)))))
    return b"".join(out)


def devlist_reply(devices: list[tuple[str, dict[str, Any]]]) -> bytes:
    """OP_REP_DEVLIST: (bus id string, device record) of each device the client may see."""
    parts = [pack_op_common(OP_REP_DEVLIST), DEVLIST_COUNT.pack(len(devices))]
    for busid, record in devices:
        parts += [pack_device(record, busid), pack_interfaces(record)]
    return b"".join(parts)


def import_reply(status: int, record: Optional[dict[str, Any]] = None, busid: str = "") -> bytes:
    """OP_REP_IMPORT: the status, and on success the device record with the bus id the
    client asked for (its client compares them). A refusal has no record (as usbipd)."""
    head = pack_op_common(OP_REP_IMPORT, status)
    if status != ST_OK or record is None:
        return head
    return head + pack_device(record, busid)


def unpack_device(data: bytes) -> dict[str, Any]:
    """A device record read back (the tests, and what a client sees)."""
    path, busid, *nums = DEVICE.unpack(data[:DEVICE.size])
    out: dict[str, Any] = {"path": path.split(b"\0", 1)[0].decode("utf-8", "replace"),
                           "busid": busid.split(b"\0", 1)[0].decode("utf-8", "replace")}
    out.update({name: value for (name, _top), value in zip(_FIELDS, nums, strict=True)})
    return out


def recv_exact(sock: socket.socket, size: int, deadline: Optional[float] = None) -> bytes:
    """Exactly `size` bytes, with recv() calls that never ask for more. EOFError when the
    peer closes first; TimeoutError when they are not there by `deadline` (monotonic)."""
    buf = bytearray()
    while len(buf) < size:
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("timed out")
            sock.settimeout(left)
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError(f"the client closed the connection after {len(buf)} of {size} "
                           "bytes")
        buf += chunk
    return bytes(buf)


def client_ip(text: str) -> str:
    """A peer address as leases name it: canonical, IPv4-mapped IPv6 as IPv4."""
    try:
        ip = ipaddress.ip_address(text.split("%", 1)[0])
    except ValueError:
        return text
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


class Registry(Protocol):
    """What a listener asks (lend.LendService, for the buses that lend on its address)."""

    def admits(self, ip: str) -> bool: ...   # may this address talk to the listener at all

    def devlist(self, ip: str) -> list[tuple[str, dict[str, Any]]]: ...

    # the import: the device exported (the connection now the kernel's) -> (ST_OK, record);
    # else (a status, None) and the connection is still ours
    def attach(self, ip: str, port: int, busid: str,
               conn: socket.socket) -> tuple[int, Optional[dict[str, Any]]]: ...


def serve_connection(conn: socket.socket, peer: tuple[Any, ...], registry: Registry,
                     log: Callable[[str], None], handshake_s: float = HANDSHAKE_S) -> str:
    """One client's request and its reply; what happened (for the tests and the log).
    Closes ser2netweb's copy of the connection in every case."""
    ip, port = client_ip(str(peer[0])), int(peer[1])
    try:
        if not registry.admits(ip):
            log(f"rejected {ip}: not an allowed client of USB/IP lending")
            return "refused"
        deadline = time.monotonic() + handshake_s     # (for the whole request)
        version, code, _status = OP_COMMON.unpack(recv_exact(conn, OP_COMMON.size, deadline))
        if version != USBIP_VERSION:
            log(f"rejected {ip}: USB/IP version {version:#06x}, not {USBIP_VERSION:#06x}")
            return "bad version"
        if code == OP_REQ_DEVLIST:  # (its request has no body)
            devices = registry.devlist(ip)
            conn.settimeout(handshake_s)
            conn.sendall(devlist_reply(devices))
            return f"devlist {len(devices)}"
        if code != OP_REQ_IMPORT:
            log(f"rejected {ip}: USB/IP request {code:#06x} is not supported")
            return "bad request"
        raw = recv_exact(conn, BUSID_SIZE, deadline)
        conn.settimeout(handshake_s)
        busid = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
        status, record = registry.attach(ip, port, busid, conn)
        conn.sendall(import_reply(status, record, busid))
        return "attached" if status == ST_OK and record is not None else f"import {status}"
    except (OSError, EOFError) as e:
        log(f"rejected {ip}: the USB/IP handshake failed: {e}")
        return "failed"
    except Exception as e:  # (a fault of ours: the client gets no answer, the log says why)
        log(f"the USB/IP handshake with {ip} failed: {type(e).__name__}: {e}")
        return "failed"
    finally:
        conn.close()  # (after a successful import the kernel holds a reference of its own)


class UsbipServer:
    """A USB/IP listener: an accept thread, a thread per connection in its handshake."""

    def __init__(self, host: str, port: int, registry: Registry, log: Callable[[str], None],
                 *, handshake_s: float = HANDSHAKE_S,
                 max_handshakes: int = MAX_HANDSHAKES) -> None:
        self.host, self.port = host, port
        self.registry = registry
        self.log = log
        self.handshake_s = handshake_s
        self._slots = threading.BoundedSemaphore(max_handshakes)
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    def start(self) -> None:
        """Bind and listen (OSError when it can't), then accept in a thread."""
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET
        sock = socket.create_server((self.host, self.port), family=family, backlog=16)
        sock.settimeout(0.5)  # (accept() wakes up to see a stop)
        self._sock = sock
        self.port = sock.getsockname()[1]
        self._stop.clear()
        self._thread = threading.Thread(target=self._accept, name=f"usbip-{self.port}",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None:
            t.join(timeout)
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def _accept(self) -> None:
        sock = self._sock
        said = ""
        while sock is not None and not self._stop.is_set():
            try:
                conn, peer = sock.accept()
            except (TimeoutError, ConnectionError):   # (nobody; one that left meanwhile)
                continue
            except OSError as e:
                # (no file descriptor left, ...: it fails at once until there is one)
                if self._stop.is_set():
                    break
                if str(e) != said:
                    said = str(e)
                    self.log(f"accepting USB/IP clients failed, trying on: {e}")
                self._stop.wait(ACCEPT_PAUSE_S)
                continue
            said = ""
            if not self._slots.acquire(blocking=False):
                self.log(f"rejected {client_ip(str(peer[0]))}: too many USB/IP handshakes "
                         "at once")
                conn.close()
                continue
            threading.Thread(target=self._one, args=(conn, peer), daemon=True,
                             name=f"usbip-{self.port}-client").start()

    def _one(self, conn: socket.socket, peer: tuple[Any, ...]) -> None:
        try:
            serve_connection(conn, peer, self.registry, self.log, self.handshake_s)
        finally:
            self._slots.release()
