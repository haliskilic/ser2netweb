"""The USB/IP handshake ser2netweb speaks (ser2netweb/can/usbip.py), against a stand-in for
the lease registry, over real TCP connections on 127.0.0.1:

  * the bytes: op_common (version 0x0111, code, status; big-endian), the 312-byte device
    record field by field (path[256], busid[32], busnum, devnum, speed, idVendor,
    idProduct, bcdDevice, six u8), 4 bytes per interface, a device list (count, records,
    interfaces), an import reply (status, and the record only on success), strings cut
    to leave their NUL, wrong values written as 0;
  * a device list for the client, an import that the registry accepts (the reply carries
    the bus id the client asked for, as Linux's usbip and usbip-win2 compare them) or
    refuses (8 bytes, no record), a client that sends its request a byte at a time;
  * nothing is read past the request: what the client sends after it stays in the socket
    for the kernel (the registry reads it there);
  * a wrong version, an unknown request, a client the registry does not admit, a client
    that says nothing: the connection is closed without a reply; at most so many
    handshakes at once;
  * peer addresses as leases name them (IPv4-mapped IPv6 as IPv4, a scope dropped); a
    fault of the registry logged and the connection closed unanswered; the accept loop
    goes on after an aborted connection and ends on a stop.

Run: python3 tests/can/test_can_usbip.py   (binds 127.0.0.1: use the netns runner)
"""
from __future__ import annotations

import os
import socket
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(HERE))

from ser2netweb.can import usbip

RECORD = {"path": "/sys/devices/pci0000:00/0000:00:14.0/usb1/1-2", "busid": "1-2",
          "busnum": 1, "devnum": 5, "speed": 3, "idVendor": 0x0BFD, "idProduct": 0x0117,
          "bcdDevice": 0x0100, "bDeviceClass": 0, "bDeviceSubClass": 0, "bDeviceProtocol": 0,
          "bConfigurationValue": 1, "bNumConfigurations": 1, "bNumInterfaces": 1,
          "interfaces": [[255, 255, 255]]}


def be(value: int, size: int) -> bytes:
    return value.to_bytes(size, "big")


def expected_record(busid: str, rec: dict = RECORD) -> bytes:
    """The record written out by hand, field by field (not with the module's struct)."""
    out = rec["path"].encode().ljust(256, b"\0") + busid.encode().ljust(32, b"\0")
    out += be(rec["busnum"], 4) + be(rec["devnum"], 4) + be(rec["speed"], 4)
    out += be(rec["idVendor"], 2) + be(rec["idProduct"], 2) + be(rec["bcdDevice"], 2)
    out += bytes([rec["bDeviceClass"], rec["bDeviceSubClass"], rec["bDeviceProtocol"],
                  rec["bConfigurationValue"], rec["bNumConfigurations"],
                  rec["bNumInterfaces"]])
    return out


def test_bytes():
    assert usbip.pack_op_common(usbip.OP_REP_DEVLIST) == b"\x01\x11\x00\x05\x00\x00\x00\x00"
    assert usbip.pack_op_common(usbip.OP_REP_IMPORT, usbip.ST_NODEV) == \
        b"\x01\x11\x00\x03\x00\x00\x00\x04"
    rec = usbip.pack_device(RECORD, "1-2.abcdefghijkm")
    assert len(rec) == 312 and rec == expected_record("1-2.abcdefghijkm"), rec.hex()
    assert rec[288:300] == b"\0\0\0\x01\0\0\0\x05\0\0\0\x03" and rec[300:306] == \
        b"\x0b\xfd\x01\x17\x01\x00", rec[288:306].hex()
    assert usbip.pack_interfaces(RECORD) == b"\xff\xff\xff\x00"
    two = dict(RECORD, bNumInterfaces=2, interfaces=[[2, 2, 1]])   # one missing: zeros
    assert usbip.pack_interfaces(two) == b"\x02\x02\x01\x00" + b"\0\0\0\0"
    reply = usbip.devlist_reply([("1-2.abcdefghijkm", RECORD), ("3-1", two)])
    assert reply == (b"\x01\x11\x00\x05\0\0\0\0" + be(2, 4)
                     + expected_record("1-2.abcdefghijkm") + b"\xff\xff\xff\x00"
                     + expected_record("3-1", two) + b"\x02\x02\x01\x00\0\0\0\0"), reply.hex()
    assert usbip.devlist_reply([]) == b"\x01\x11\x00\x05\0\0\0\0\0\0\0\0"
    ok = usbip.import_reply(usbip.ST_OK, RECORD, "1-2.x")
    assert ok == b"\x01\x11\x00\x03\0\0\0\0" + expected_record("1-2.x") and len(ok) == 320
    assert usbip.import_reply(usbip.ST_NA, RECORD, "1-2.x") == b"\x01\x11\x00\x03\0\0\0\x01"
    # strings keep their NUL; values out of range are 0
    long = usbip.pack_device(dict(RECORD, path="/" + "p" * 300), "b" * 40)
    assert long[255] == 0 and long[:255] == b"/" + b"p" * 254 and long[256:287] == b"b" * 31 \
        and long[287] == 0
    bad = usbip.unpack_device(usbip.pack_device(dict(RECORD, idVendor=0x10000, devnum=-1,
                                                     speed="3", bNumInterfaces=True), "x"))
    assert (bad["idVendor"], bad["devnum"], bad["speed"], bad["bNumInterfaces"]) == (0,) * 4
    back = usbip.unpack_device(rec)
    assert back["busid"] == "1-2.abcdefghijkm" and back["path"] == RECORD["path"] and \
        back["idProduct"] == 0x0117 and back["bNumInterfaces"] == 1, back
    print("bytes: op_common 0x0111 big-endian, the 312-byte record field by field, 4-byte "
          "interfaces, device list, import reply (record on success only), NUL kept, bad "
          "values 0  OK")


class FakeRegistry:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.status = usbip.ST_OK
        self.admit = True
        self.after = b""        # what attach() finds in the socket after the request

    def admits(self, ip: str) -> bool:
        self.calls.append(("admits", ip))
        return self.admit

    def devlist(self, ip: str):
        self.calls.append(("devlist", ip))
        return [("1-2.abcdefghijkm", RECORD)]

    def attach(self, ip, port, busid, conn):
        self.calls.append(("attach", ip, busid))
        if self.after:
            conn.settimeout(5)
            got = b""
            while len(got) < len(self.after):
                got += conn.recv(len(self.after) - len(got))
            self.calls.append(("after", got))
        if self.status != usbip.ST_OK:
            return self.status, None
        return usbip.ST_OK, RECORD


def recv_all(sock: socket.socket) -> bytes:
    """Everything until the server closes (a close with our request unread is a reset; on
    Windows also an abort, WinError 10053)."""
    sock.settimeout(10)
    out = b""
    while True:
        try:
            chunk = sock.recv(65536)
        except (ConnectionResetError, ConnectionAbortedError):
            return out
        if not chunk:
            return out
        out += chunk


def exchange(port: int, data: bytes, slow: bool = False, source: str = "127.0.0.1") -> bytes:
    with socket.socket() as c:
        c.bind((source, 0))
        c.connect(("127.0.0.1", port))
        if slow:
            for b in data:
                c.sendall(bytes([b]))
                time.sleep(0.01)
        else:
            c.sendall(data)
        return recv_all(c)


def import_request(busid: bytes) -> bytes:
    return struct.pack(">HHI", 0x0111, 0x8003, 0) + busid.ljust(32, b"\0")


def test_server():
    reg = FakeRegistry()
    lines: list[str] = []
    srv = usbip.UsbipServer("127.0.0.1", 0, reg, lines.append, handshake_s=1.0,
                            max_handshakes=2)
    srv.start()
    try:
        port = srv.port

        def slots(free: int) -> None:
            """Wait until so many handshake slots are free."""
            end = time.monotonic() + 10
            while srv._slots._value != free and time.monotonic() < end:  # type: ignore[attr-defined]
                time.sleep(0.005)

        def ask(data: bytes, **kw) -> bytes:
            # (the server frees a connection's handshake slot just after closing it: a client
            # that saw the close can come back before that, and on a busy machine two such
            # slots made the next one "too many")
            slots(2)
            return exchange(port, data, **kw)

        got = ask(struct.pack(">HHI", 0x0111, 0x8005, 0))
        assert got == usbip.devlist_reply([("1-2.abcdefghijkm", RECORD)]), got.hex()
        assert reg.calls == [("admits", "127.0.0.1"), ("devlist", "127.0.0.1")], reg.calls
        # an import, a byte at a time, from another address of the loopback
        reg.calls.clear()
        got = ask(import_request(b"1-2.abcdefghijkm"), slow=True, source="127.0.0.5")
        assert got == usbip.import_reply(usbip.ST_OK, RECORD, "1-2.abcdefghijkm"), got.hex()
        assert got[8 + 256:8 + 256 + 16] == b"1-2.abcdefghijkm", "the bus id asked for"
        assert reg.calls == [("admits", "127.0.0.5"),
                             ("attach", "127.0.0.5", "1-2.abcdefghijkm")], reg.calls
        # what follows the request in the same write is left for the kernel
        reg.calls.clear()
        reg.after = b"\x00\x00\x00\x01URB-of-the-client"
        got = ask(import_request(b"1-2.k") + reg.after)
        assert ("after", reg.after) in reg.calls, reg.calls
        reg.after = b""
        # refused: 8 bytes, no record
        for status in (usbip.ST_NODEV, usbip.ST_DEV_BUSY, usbip.ST_NA):
            reg.status = status
            assert ask(import_request(b"1-2")) == usbip.import_reply(status)
        reg.status = usbip.ST_OK
        # closed without a reply
        assert ask(struct.pack(">HHI", 0x0106, 0x8005, 0)) == b""
        assert ask(struct.pack(">HHI", 0x0111, 0x8004, 0)) == b""   # devinfo
        assert ask(b"\x01\x11") == b"", "a client that stops talking is dropped"
        reg.admit = False
        assert ask(struct.pack(">HHI", 0x0111, 0x8005, 0)) == b""
        reg.admit = True
        text = "\n".join(lines)
        for want in ("version 0x0106", "request 0x8004 is not supported",
                     "the USB/IP handshake failed", "not an allowed client"):
            assert want in text, (want, lines)
        # at most max_handshakes at once: a third client is closed at once
        slots(2)
        idle = [socket.create_connection(("127.0.0.1", port)) for _ in range(2)]
        try:
            slots(0)
            assert exchange(port, struct.pack(">HHI", 0x0111, 0x8005, 0)) == b""
            assert "too many USB/IP handshakes" in "\n".join(lines)
        finally:
            for c in idle:
                c.close()
        time.sleep(1.5)  # (the idle ones time out and free their slots)
        assert exchange(port, struct.pack(">HHI", 0x0111, 0x8005, 0)) != b""
    finally:
        srv.stop()
    assert not [t for t in threading.enumerate() if t.name.startswith("usbip-")], \
        threading.enumerate()
    print("handshake: device list, import (the bus id asked for in the reply, a byte at a "
          "time, from any loopback address), nothing read past the request, refusals of 8 "
          "bytes; a wrong version, an unknown request, a silent or refused client closed; "
          "a cap on handshakes; the threads end  OK")


def test_addresses_and_faults():
    """Peer addresses as leases name them; a fault of the registry (not the client's) ends
    the handshake with a log line and no answer; the accept loop goes on after a
    connection that failed before it was accepted, and ends on a stop."""
    assert usbip.client_ip("::ffff:192.0.2.7") == "192.0.2.7", "IPv4-mapped IPv6 as IPv4"
    assert usbip.client_ip("fe80::1%eth0") == "fe80::1" and usbip.client_ip("::1") == "::1"
    assert usbip.client_ip("not an address") == "not an address"

    class Broken(FakeRegistry):
        def devlist(self, ip):
            raise KeyError("lease 7")

    lines: list[str] = []
    ours, theirs = socket.socketpair()
    try:
        theirs.sendall(struct.pack(">HHI", 0x0111, 0x8005, 0))
        assert usbip.serve_connection(ours, ("::ffff:127.0.0.1", 3240), Broken(),
                                      lines.append) == "failed"
        theirs.settimeout(5)
        assert theirs.recv(100) == b"", "closed without an answer"
    finally:
        theirs.close()
    assert lines == ["the USB/IP handshake with 127.0.0.1 failed: KeyError: 'lease 7'"], lines
    assert ours.fileno() == -1, "ser2netweb's copy of the connection is closed"

    srv = usbip.UsbipServer("127.0.0.1", 0, FakeRegistry(), lines.append)
    accepts = []

    class Listener:
        def accept(self):
            accepts.append(1)
            if len(accepts) == 1:
                raise ConnectionAbortedError(103, "Software caused connection abort")
            if len(accepts) == 2:
                raise TimeoutError()
            srv._stop.set()      # (stop() closes the socket under accept())
            raise OSError(9, "Bad file descriptor")

    srv._sock = Listener()
    srv._accept()
    assert len(accepts) == 3, accepts
    print("addresses: IPv4-mapped, scoped, not an address; a registry's fault logged, the "
          "connection closed unanswered; the accept loop past an aborted connection, ended "
          "by a stop  OK")


def test_limits():
    """The handshake's time limit is for the whole request, however slowly it comes; an
    accept() that keeps failing (no file descriptor left) is tried again after a pause."""
    ours, theirs = socket.socketpair()
    request = import_request(b"1-2")

    def trickle():
        try:
            for i in range(len(request)):
                time.sleep(0.1)
                theirs.sendall(request[i:i + 1])
        except OSError:
            pass                       # (closed: that is what the test waits for)

    lines: list[str] = []
    t = threading.Thread(target=trickle, daemon=True)
    t.start()
    started = time.monotonic()
    result = usbip.serve_connection(ours, ("127.0.0.1", 1), FakeRegistry(), lines.append,
                                    handshake_s=0.5)
    took = time.monotonic() - started
    t.join(10)
    theirs.close()
    assert result == "failed" and took < 2.5, f"{result} after {took:.1f} s"
    assert "timed out" in lines[0], lines

    srv = usbip.UsbipServer("127.0.0.1", 0, FakeRegistry(), lines.append)
    lines.clear()
    accepts = []

    class Full:
        def accept(self):
            accepts.append(1)
            raise OSError(24, "Too many open files")

    srv._sock = Full()
    t = threading.Thread(target=srv._accept, daemon=True)
    t.start()
    time.sleep(1.2)
    srv._stop.set()
    t.join(10)
    assert not t.is_alive() and 1 <= len(accepts) <= 5, f"{len(accepts)} tries in 1.2 s"
    assert len(lines) == 1 and "Too many open files" in lines[0], lines
    print("limits: the time of the whole handshake; a pause after an accept() that fails  OK")


if __name__ == "__main__":
    test_bytes()
    test_limits()
    test_server()
    test_addresses_and_faults()
    print("\nPASS: USB/IP handshake")
