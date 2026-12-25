"""The network services of a CAN bus (ser2netweb/can/services/) with real sockets, on the
simulated bus (a scripted peer node acknowledges and answers):

  * socketcand: python-can's socketcand interface (classic frames, 11- and 29-bit ids,
    error frames, sending); a raw client as SavvyCAN talks (the greeting and each ok read
    alone, 29-bit ids with bit 31 set, 11-bit ids not padded, a frame without data with
    the double space), BCM mode (cyclic add / update / delete, send, subscribe with a
    throttle, a content filter, unsubscribe), control mode statistics, ISO-TP mode (a
    multi-frame PDU each way with flow control; a client that sends PDUs faster than
    they go out held back, not queued without end), CAN FD frames, the bus configuration
    commands refused, the beacon;
  * SLCAN: python-can's slcan interface over socket:// (classic and CAN FD), the per
    connection O / L / C, S and Y checks, F, V, N, Z time stamps, M / m acceptance filter;
  * cannelloni: golden byte vectors both ways over UDP (with the peer's source checked) and
    TCP (the handshake), error frames never forwarded;
  * pcap: the live pcapng stream on TCP and pcapng_stream(), read by our own pcapng reader;
  * who may connect: the allow-list, max_clients; tx off: sends refused with the protocol's
    error reply; a live change (allowed clients, tx) and a service switched on and off
    through CanManager.apply (no restart of the bus), and a bus started afresh keeps its
    services.

Binds sockets on 127.0.0.1 (the beacon part: on a network with a broadcast address, as the
dummy NIC (.github/workflows/ci.yml adds it); else SKIP). The python-can parts need python-can (else SKIP;
SER2NETWEB_OPTIONAL_TESTS=1 makes that a failure).

Run (in a network namespace of its own, see ci.yml): python3 tests/can/test_can_services.py
"""
from __future__ import annotations

import asyncio
import copy
import io
import logging
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need
from tests._server import free_port, free_udp_port

from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.formats import read_frames
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_TX)
from ser2netweb.can.hub import CanHub
from ser2netweb.can.services import ServiceSet, services_snapshot
from ser2netweb.can.services import cannelloni as cnl
from ser2netweb.can.services import pcap as pcp
from ser2netweb.can.services import slcan as slc
from ser2netweb.can.services import socketcand as scd
from ser2netweb.can.sim import SimBus, SimNode

RATE = 125000
DATA_RATE = 2000000
LOG = logging.getLogger("test_can_services")
TIMEOUT = 10.0


def _wait(predicate, timeout=TIMEOUT):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.01)
    return True


class Loop:
    """An event loop in a thread of its own (the services' side), so the test's blocking
    clients can run in the main thread."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()

    def run(self, coro, timeout=TIMEOUT):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def call(self, fn, *args):
        async def call():
            return fn(*args)
        return self.run(call())

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


def service(port, **kw):
    return {"enabled": True, "bind_ip": "127.0.0.1", "port": port, **kw}


def bus_dict(name, services, *, fd=False, tx=True, **bus):
    return {"id": name.replace("-", "")[:12], "name": name,
            "adapter": {"backend": "sim", "channel": name},
            "bus": {"bitrate": RATE, "listen_only": False, "berr_reporting": False, "fd": fd,
                    "data_bitrate": DATA_RATE, **bus},
            "tx": {"enabled": tx}, "services": services}


class Bench:
    """A bus on the simulated adapter with its hub, a peer node and the bus's services."""

    def __init__(self, name, services, *, fd=False, tx=True, on_frame=None, **bus) -> None:
        SimBus.discard(name)
        self.name = name
        self.dict = bus_dict(name, services, fd=fd, tx=tx, **bus)
        self.cfg = CanBusConfig.from_dict(copy.deepcopy(self.dict))
        self.peer = SimNode(name, "peer", RATE, fd=fd, data_bitrate=DATA_RATE,
                            berr_reporting=bool(bus.get("berr_reporting")), on_frame=on_frame)
        self.hub = CanHub(copy.deepcopy(self.cfg), log=LOG)
        self.hub.reopen_s = 0.1
        self.hub.start()
        assert _wait(lambda: self.hub.state == "running", 5), self.hub.snapshot()
        self.loop = Loop()
        self.set = ServiceSet(self.cfg.id, LOG)
        self.loop.run(self.set.apply(copy.deepcopy(self.cfg), self.hub))

    def port(self, name):
        return self.set.services[name].port

    def svc(self, name):
        return self.set.services[name]

    def reconfigure(self, **services) -> None:
        d = copy.deepcopy(self.dict)
        for name, over in services.items():
            d["services"][name] = over
        self.dict = d
        self.cfg = CanBusConfig.from_dict(copy.deepcopy(d))
        assert self.hub.update(copy.deepcopy(self.cfg))
        self.loop.run(self.set.apply(copy.deepcopy(self.cfg), self.hub))

    def snapshot(self):
        return self.loop.call(lambda: services_snapshot(self.cfg, self.set))

    def close(self) -> None:
        self.loop.run(self.set.stop())
        self.loop.close()
        self.hub.stop()
        self.peer.close()
        SimBus.discard(self.name)


def connect(port, timeout=TIMEOUT):
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return s


def read_until(sock, done, timeout=TIMEOUT, size=65536):
    """Reads until done(buffer) is true; the buffer."""
    buf = b""
    deadline = time.monotonic() + timeout
    while not done(buf):
        left = deadline - time.monotonic()
        if left <= 0:
            raise AssertionError(f"timed out; read so far: {buf[-400:]!r}")
        sock.settimeout(left)
        try:
            chunk = sock.recv(size)
        except socket.timeout:
            continue
        if not chunk:
            raise AssertionError(f"connection closed; read so far: {buf[-400:]!r}")
        buf += chunk
    return buf


def closed_soon(sock, timeout=TIMEOUT) -> bool:
    """Whether the server closes the connection (reads to EOF)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sock.settimeout(max(0.01, deadline - time.monotonic()))
        try:
            if not sock.recv(4096):
                return True
        except socket.timeout:
            return False
        except OSError:
            return True
    return False


def quiet_read(sock, quiet=0.5, timeout=TIMEOUT):
    """What comes until nothing more has for `quiet` seconds (at most `timeout`)."""
    buf = b""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sock.settimeout(quiet)
        try:
            chunk = sock.recv(65536)
        except socket.timeout:
            break
        if not chunk:
            break
        buf += chunk
    return buf


def peer_frames(bench, n, timeout=TIMEOUT):
    assert _wait(lambda: len(bench.peer.frames()) >= n, timeout), bench.peer.frames()
    return bench.peer.frames()


# ---------------------------------------------------------------------------- socketcand
def test_socketcand_python_can():
    if not need("can", what="python-can's socketcand interface against the socketcand service"):
        return
    import can
    bench = Bench("svc-scd-pc", {"socketcand": service(free_port(), tx=True)},
                  berr_reporting=True)
    try:
        bus = can.Bus(interface="socketcand", channel=bench.name, host="127.0.0.1",
                      port=bench.port("socketcand"))
        try:
            # the bus to python-can: 11-bit, 29-bit, no data
            bench.peer.send(0x123, b"\x11\x22\x33")
            bench.peer.send(0x18DAF110 | CAN_EFF_FLAG, bytes(range(8)))
            bench.peer.send(0x7FF, b"")
            got = []
            deadline = time.monotonic() + TIMEOUT
            while len(got) < 3 and time.monotonic() < deadline:
                m = bus.recv(0.5)
                if m is not None:
                    got.append(m)
            assert [(m.arbitration_id, m.is_extended_id, bytes(m.data)) for m in got] == [
                (0x123, False, b"\x11\x22\x33"), (0x18DAF110, True, bytes(range(8))),
                (0x7FF, False, b"")], got
            assert all(abs(m.timestamp - time.time()) < 30 for m in got), got
            # python-can to the bus
            bus.send(can.Message(arbitration_id=0x456, data=b"\xAA\xBB", is_extended_id=False))
            bus.send(can.Message(arbitration_id=0x1ABCDE, data=b"\x01", is_extended_id=True))
            frames = peer_frames(bench, 2)
            assert [(f.can_id, f.data) for f in frames[:2]] == [
                (0x456, b"\xAA\xBB"), (0x1ABCDE | CAN_EFF_FLAG, b"\x01")], frames
            # an error frame: a fault on the wires destroys the peer's next attempt
            SimBus.get(bench.name).inject_error(1)
            bench.peer.send(0x321, b"\x05")
            error = data = None
            deadline = time.monotonic() + TIMEOUT
            while (error is None or data is None) and time.monotonic() < deadline:
                m = bus.recv(0.5)
                if m is not None and m.is_error_frame:
                    error = m
                elif m is not None:
                    data = m
            assert error is not None and error.is_error_frame, "no error frame"
            assert data is not None and data.arbitration_id == 0x321, data
        finally:
            bus.shutdown()
        snap = bench.snapshot()["socketcand"]
        assert snap["state"] == "listening" and snap["frames_in"] == 2, snap
        assert snap["frames_out"] >= 5 and snap["connections"] == 1, snap
        assert _wait(lambda: not [s for s in bench.hub.snapshot()["sessions"]
                                  if s["kind"] == "socketcand"]), "the session ended with the client"
    finally:
        bench.close()
    print("socketcand: python-can's socketcand interface receives 11/29-bit frames, frames "
          "without data and error frames, and sends  OK")


def test_socketcand_savvycan_quirks():
    bench = Bench("svc-scd-raw", {"socketcand": service(free_port(), tx=True)})
    try:
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-scd-raw >")
        assert s.recv(256) == b"< ok >", "the open ok alone in its read"
        s.sendall(b"< rawmode >")
        # frames right away (they must wait for the ok), and on until one comes: one that
        # passes the hub before the switch to raw mode is not sent (a single one could be
        # lost that way on a busy machine)
        stop = threading.Event()

        def keep_sending() -> None:
            while not stop.is_set():
                bench.peer.send(0x100, b"\x01")
                stop.wait(0.02)
        sender = threading.Thread(target=keep_sending, daemon=True)
        sender.start()
        try:
            assert s.recv(256) == b"< ok >", "the rawmode ok alone in its read"
            buf = read_until(s, lambda b: b.count(b">") >= 1)
        finally:
            stop.set()
            sender.join(5)
        buf += quiet_read(s)   # (the rest of them, still under way)
        frames = [x + b">" for x in buf.split(b">") if x]
        assert frames and all(f.startswith(b"< frame 100 ") and f.endswith(b" 01 >")
                              for f in frames), buf
        # SavvyCAN: a 29-bit id with bit 31 set, an 11-bit id not padded, bytes unpadded
        s.sendall(b"< send 98daf110 3 1 2 ff >< send 7 1 a >< send 7df 0 >")
        frames = peer_frames(bench, 3)
        assert [(f.can_id, f.data) for f in frames[:3]] == [
            (0x18DAF110 | CAN_EFF_FLAG, b"\x01\x02\xff"), (0x007, b"\x0a"), (0x7DF, b"")], frames
        # a frame without data: the reference's double space before ">"; 29-bit as %08X
        bench.peer.send(0x123, b"")
        bench.peer.send(0x1F | CAN_EFF_FLAG, b"\xde\xad")
        buf = read_until(s, lambda b: b.count(b">") >= 2)
        lines = [x + b">" for x in buf.split(b">") if x]
        assert lines[0].startswith(b"< frame 123 ") and lines[0].endswith(b"  >"), lines
        sec, _, usec = lines[0].split()[3].partition(b".")
        assert len(usec) == 6 and abs(int(sec) - time.time()) < 30, lines
        assert lines[1].startswith(b"< frame 0000001F ") and lines[1].endswith(b" DEAD >"), lines
        # echo; bus settings refused (the bus is shared); syntax errors; unknown commands
        s.sendall(b"< echo >")
        assert read_until(s, lambda b: b.endswith(b">")) == b"< echo >"
        for cmd in (b"< svc-scd-raw B 500000 >", b"< can0 C 1 0 0 >", b"< send 123 9 >",
                    b"< send xyz 0 >", b"< frobnicate >"):
            s.sendall(cmd)
            reply = read_until(s, lambda b: b.endswith(b">"))
            assert reply.startswith(b"< error 000 "), (cmd, reply)
        assert bench.snapshot()["socketcand"]["errors"] >= 5
        # back to BCM mode: no frames without a subscription
        s.sendall(b"< bcmmode >")
        assert read_until(s, lambda b: b.endswith(b">")) == b"< ok >"
        s.close()
        # an unknown bus name; the adapter channel and the id are accepted too
        for name, ok in ((b"nope", False), (bench.name.encode(), True),
                         (bench.cfg.id.encode(), True)):
            c = connect(bench.port("socketcand"))
            assert c.recv(256) == b"< hi >"
            c.sendall(b"< open " + name + b" >")
            reply = c.recv(256)
            assert (reply == b"< ok >") == ok, (name, reply)
            c.close()
    finally:
        bench.close()
    print("socketcand: greeting and oks alone, SavvyCAN ids (bit 31, unpadded), the double "
          "space of a frame without data, echo, bus settings and bad commands refused  OK")


def test_socketcand_bcm():
    bench = Bench("svc-scd-bcm", {"socketcand": service(free_port(), tx=True)})
    try:
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-scd-bcm >")
        assert s.recv(256) == b"< ok >"
        # a cyclic frame every 20 ms; update its data; delete it
        s.sendall(b"< add 0 20000 321 2 aa bb >")
        assert _wait(lambda: len([f for f in bench.peer.frames() if f.can_id == 0x321]) >= 3)
        s.sendall(b"< update 321 2 cc dd >")
        assert _wait(lambda: bench.peer.frames()[-1].data == b"\xcc\xdd")
        jobs = bench.hub.periodic_list()
        assert len(jobs) == 1 and jobs[0]["period_ms"] == 20.0 and jobs[0]["data"] == "ccdd", jobs
        s.sendall(b"< delete 321 >")
        assert _wait(lambda: not bench.hub.periodic_list())
        time.sleep(0.1)                     # (a frame of it may have been on its way)
        count = len(bench.peer.frames())
        time.sleep(0.1)
        assert len(bench.peer.frames()) == count, "the cyclic frame stopped"
        s.sendall(b"< send 1ABCDEF0 1 42 >")
        assert _wait(lambda: bench.peer.frames()[-1].can_id == 0x1ABCDEF0 | CAN_EFF_FLAG)
        # nothing without a subscription; subscribe without throttle: every frame, the
        # data bytes each with a space after it
        rx = bench.hub.snapshot()["totals"]["rx"]
        bench.peer.send(0x200, b"\x01")
        assert _wait(lambda: bench.hub.snapshot()["totals"]["rx"] > rx)
        time.sleep(0.1)
        s.sendall(b"< subscribe 0 0 200 >")
        time.sleep(0.2)
        bench.peer.send(0x201, b"\x09")
        bench.peer.send(0x200, b"\x02\x03")
        buf = read_until(s, lambda b: b.endswith(b">"))
        assert buf.startswith(b"< frame 200 ") and buf.endswith(b" 02 03 >"), buf
        # a throttle of 300 ms: of a burst only the first, then the newest at its end
        s.sendall(b"< subscribe 0 300000 200 >")
        time.sleep(0.1)
        for i in range(5):
            bench.peer.send(0x200, bytes([0x10 + i]))
        buf = read_until(s, lambda b: b.count(b">") >= 2, timeout=3)
        lines = [x for x in buf.split(b">") if x]
        assert lines[0].endswith(b" 10 ") and lines[1].endswith(b" 14 "), lines
        time.sleep(0.5)
        s.setblocking(False)
        try:
            extra = s.recv(4096)
        except BlockingIOError:
            extra = b""
        s.setblocking(True)
        assert not extra, extra
        # a content filter on byte 0, mask F0: only changes of its high nibble
        s.sendall(b"< unsubscribe 200 >< filter 0 0 300 1 f0 >")
        time.sleep(0.2)
        for b in (0x11, 0x12, 0x21, 0x2F, 0x31):
            bench.peer.send(0x300, bytes([b, 0x99]))
        buf = read_until(s, lambda b: b.count(b">") >= 3, timeout=3)
        got = [x.split()[4] for x in buf.split(b">") if x]
        assert got == [b"11", b"21", b"31"], buf
        assert bench.snapshot()["socketcand"]["clients"][0]["subscriptions"] == 1
        # leaving BCM mode ends its jobs and filters
        s.sendall(b"< add 1 0 321 0 >")
        assert _wait(lambda: len(bench.hub.periodic_list()) == 1)
        s.sendall(b"< rawmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        assert _wait(lambda: not bench.hub.periodic_list())
        s.close()
    finally:
        bench.close()
    print("socketcand BCM: cyclic add / update / delete in the hub's scheduler, send, "
          "subscribe (with throttle), content filter, unsubscribe; jobs end with the mode  OK")


def test_socketcand_control_and_fd():
    bench = Bench("svc-scd-ctl", {"socketcand": service(free_port(), tx=True)}, fd=True)
    try:
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-scd-ctl >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< controlmode >")
        assert s.recv(256) == b"< ok >"
        bench.peer.send(0x10, b"\x01\x02\x03")
        bench.peer.send(0x11, b"\x01")
        assert _wait(lambda: bench.hub.snapshot()["totals"]["rx"] == 2)
        s.sendall(b"< statistics 100 >")
        buf = read_until(s, lambda b: b.count(b">") >= 2, timeout=3)
        first = buf.split(b">")[0].split()
        assert first[:2] == [b"<", b"stat"] and [int(x) for x in first[2:6]] == [4, 2, 0, 0], buf
        s.sendall(b"< statistics 0 >")
        time.sleep(0.3)
        s.setblocking(False)
        try:
            while s.recv(4096):
                pass
        except BlockingIOError:
            pass
        s.setblocking(True)
        time.sleep(0.35)
        s.setblocking(False)
        try:
            assert not s.recv(4096)
        except BlockingIOError:
            pass
        s.setblocking(True)
        # raw mode on a CAN FD bus: fdframe and fdsend
        s.sendall(b"< rawmode >")
        assert read_until(s, lambda b: b.endswith(b"< ok >"))
        bench.peer.send(0x7E0, bytes(range(12)), flags=F_FD | F_BRS)
        buf = read_until(s, lambda b: b.endswith(b">"))
        parts = buf.split()
        assert parts[:4] == [b"<", b"fdframe", b"7E0", b"5"] and \
            parts[5] == bytes(range(12)).hex().upper().encode(), buf
        s.sendall(b"< fdsend 7E8 1 12 " + b" ".join(b"%x" % i for i in range(12)) + b" >")
        frames = peer_frames(bench, 1)
        assert frames[-1].can_id == 0x7E8 and frames[-1].flags & F_FD and \
            frames[-1].flags & F_BRS and frames[-1].data == bytes(range(12)), frames
        s.sendall(b"< fdsend 7E8 0 13 " + b"00 " * 13 + b">")
        assert read_until(s, lambda b: b.endswith(b">")).startswith(b"< error 000 ")
        s.close()
    finally:
        bench.close()
    bench = Bench("svc-scd-cls", {"socketcand": service(free_port(), tx=True)})
    try:
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-scd-cls >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< rawmode >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< fdsend 123 0 8 " + b"00 " * 8 + b">")
        reply = read_until(s, lambda b: b.endswith(b">"))
        assert reply.startswith(b"< error 000 ") and b"fd-on-classic-bus" in reply, reply
        s.close()
    finally:
        bench.close()
    print("socketcand: control mode statistics (rbytes rpackets tbytes tpackets, off with 0), "
          "fdframe / fdsend on a CAN FD bus, fdsend refused on a classic one  OK")


class IsoTpPeer:
    """The other end of an ISO-TP connection on the simulated bus: receives on 0x7E0 with
    flow control on 0x7E8 (block size 2, STmin 1 ms), sends a long PDU on 0x7E8."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.length = 0
        self.got: list[bytes] = []
        self.cfs = 0
        self.fcs: list[bytes] = []

    def on_frame(self, node, raw) -> None:
        if raw.can_id == 0x7E0:
            pci = raw.data[0] >> 4
            if pci == 0:
                self.got.append(bytes(raw.data[1:1 + (raw.data[0] & 0x0F)]))
            elif pci == 1:
                self.length = ((raw.data[0] & 0x0F) << 8) | raw.data[1]
                self.buf = bytearray(raw.data[2:])
                self.cfs = 0
                node.send(0x7E8, b"\x30\x02\x01")
            elif pci == 2:
                self.buf += raw.data[1:]
                self.cfs += 1
                if len(self.buf) >= self.length:
                    self.got.append(bytes(self.buf[:self.length]))
                elif self.cfs % 2 == 0:
                    node.send(0x7E8, b"\x30\x02\x01")
            elif pci == 3:
                self.fcs.append(bytes(raw.data))
                if len(self.fcs) == 1:
                    for i, chunk in enumerate((PDU_IN[6:13], PDU_IN[13:20])):
                        node.send(0x7E8, bytes([0x21 + i]) + chunk)
                elif len(self.fcs) == 2:
                    node.send(0x7E8, b"\x23" + PDU_IN[20:])


PDU_OUT = bytes(range(1, 31))                  # 30 bytes: FF + 4 CF, two blocks
PDU_IN = bytes(range(0x40, 0x40 + 25))         # 25 bytes the peer sends


def test_socketcand_isotp():
    peer = IsoTpPeer()
    bench = Bench("svc-scd-iso", {"socketcand": service(free_port(), tx=True)},
                  on_frame=peer.on_frame)
    try:
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-scd-iso >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< isotpmode >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< isotpconf 7E0 7E8 0 2 1 >")
        s.sendall(b"< sendpdu 0102 >")
        assert _wait(lambda: peer.got == [b"\x01\x02"]), peer.got
        s.sendall(b"< sendpdu " + PDU_OUT.hex().upper().encode() + b" >")
        assert _wait(lambda: len(peer.got) == 2), peer.got
        assert peer.got[1] == PDU_OUT, peer.got
        # the peer's long PDU: our flow control after its first frame and after each block
        bench.peer.send(0x7E8, bytes([0x10, len(PDU_IN)]) + PDU_IN[:6])
        buf = read_until(s, lambda b: b.endswith(b">"))
        words = buf.split()
        assert words[:2] == [b"<", b"pdu"] and words[3] == PDU_IN.hex().upper().encode(), buf
        assert peer.fcs[0] == b"\x30\x02\x01", peer.fcs
        tx = [f for f in bench.peer.frames() if f.can_id == 0x7E0]
        assert [f.data[0] for f in tx] == [0x02, 0x10, 0x21, 0x22, 0x23, 0x24, 0x30, 0x30], tx
        assert [f.data for f in tx[-2:]] == [b"\x30\x02\x01"] * 2, tx
        # a bad sendpdu; ISO-TP refusals are answered
        s.sendall(b"< sendpdu 123 >")
        assert read_until(s, lambda b: b.endswith(b">")).startswith(b"< error ")
        s.close()
    finally:
        bench.close()
    print("socketcand ISO-TP: single and multi-frame PDUs out (block size, flow control), a "
          "multi-frame PDU in (our flow controls), errors answered  OK")


def test_socketcand_isotp_backpressure():
    """A client that sends PDUs faster than they go out (here: nobody answers the first
    frames) is held back by TCP; the server keeps at most ISOTP_QUEUE of them, and every
    one is still answered once the flow control times out."""
    bench = Bench("svc-scd-isoq", {"socketcand": service(free_port(), tx=True)})
    n = 3 * scd.ISOTP_QUEUE
    pdu = b"< sendpdu " + (bytes(range(256)) * 16)[:scd.ISOTP_MAX].hex().upper().encode() + b" >"
    sent = threading.Event()
    try:
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-scd-isoq >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< isotpmode >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< isotpconf 7E1 7E9 0 0 0 >")

        def flood():
            try:
                for _ in range(n):
                    s.sendall(pdu)
            finally:
                sent.set()
        threading.Thread(target=flood, daemon=True).start()

        def waiting():
            clients = bench.svc("socketcand").clients
            iso = clients[0]._isotp if clients else None
            return len(iso.queue) if iso is not None else 0
        most = 0
        deadline = time.monotonic() + 0.6    # (the first PDU waits N_BS_S for a flow control)
        while time.monotonic() < deadline:
            most = max(most, bench.loop.call(waiting))
            time.sleep(0.01)
        assert 0 < most <= scd.ISOTP_QUEUE + 1, most
        # the flow control waits end sooner: every PDU is taken and answered
        scd.N_BS_S = 0.01
        buf = read_until(s, lambda b: b.count(b"< error ") >= n, timeout=30)
        assert sent.wait(TIMEOUT)
        assert buf.count(b"< error isotp: no flow control >") == n, buf[-400:]
        s.close()
    finally:
        scd.N_BS_S = 1.0
        bench.close()
    print(f"socketcand ISO-TP: a client that sends faster than its PDUs go out waits (at most "
          f"{scd.ISOTP_QUEUE} queued), none lost  OK")


def test_socketcand_beacon():
    if not sys.platform.startswith("linux"):
        print("SKIP the socketcand beacon: the test listens on a broadcast address (Linux)")
        return
    targets = []
    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET and a.broadcast and not a.address.startswith("127."):
                    targets.append((a.address, a.broadcast))
    except ImportError:
        pass
    if not targets:
        print("SKIP the socketcand beacon: no IPv4 network with a broadcast address "
              "(.github/workflows/ci.yml adds one)")
        return
    ip, broadcast = targets[0]
    port = free_port()
    old = scd.SocketcandService.beacon_port, scd.SocketcandService.beacon_s
    scd.SocketcandService.beacon_port, scd.SocketcandService.beacon_s = port, 0.2
    listen = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        listen.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listen.bind((broadcast, port))
        listen.settimeout(TIMEOUT)
        bench = Bench("svc-scd-beacon", {"socketcand": service(free_port(), bind_ip=ip,
                                                                  beacon=True)})
        try:
            data = listen.recv(2048)
            import xml.etree.ElementTree as ET
            root = ET.fromstring(data.decode())
            assert root.tag == "CANBeacon" and root.attrib["type"] == "SocketCAN", data
            assert root.find("URL").text == f"can://{ip}:{bench.port('socketcand')}", data
            assert root.find("Bus").attrib["name"] == "svc-scd-beacon", data
            assert bench.snapshot()["socketcand"]["beacon"] is True
            bench.reconfigure(socketcand=service(bench.port("socketcand"), bind_ip=ip))
            assert bench.snapshot()["socketcand"]["beacon"] is False
        finally:
            bench.close()
    finally:
        listen.close()
        scd.SocketcandService.beacon_port, scd.SocketcandService.beacon_s = old
    print(f"socketcand: the beacon (<CANBeacon>, can://{ip}:port, the bus) on {broadcast}, "
          "switched off live  OK")


# ---------------------------------------------------------------------------- SLCAN
def test_slcan_python_can():
    if not need("can", "serial", what="python-can's slcan interface over socket://"):
        return
    import can
    bench = Bench("svc-slcan-pc", {"slcan": service(free_port(), tx=True)})
    try:
        url = f"socket://127.0.0.1:{bench.port('slcan')}"
        bus = can.Bus(interface="slcan", channel=url, bitrate=RATE, sleep_after_open=0)
        try:
            assert _wait(lambda: bench.snapshot()["slcan"]["clients"]
                         and bench.snapshot()["slcan"]["clients"][0]["open"] == "open")
            bench.peer.send(0x123, b"\x01\x02")
            bench.peer.send(0x18DAF110 | CAN_EFF_FLAG, b"\x03")
            bench.peer.send(0x456 | CAN_RTR_FLAG, b"", length=4)
            got = []
            deadline = time.monotonic() + TIMEOUT
            while len(got) < 3 and time.monotonic() < deadline:
                m = bus.recv(0.5)
                if m is not None:
                    got.append(m)
            assert [(m.arbitration_id, m.is_extended_id, m.is_remote_frame, bytes(m.data))
                    for m in got] == [(0x123, False, False, b"\x01\x02"),
                                      (0x18DAF110, True, False, b"\x03"),
                                      (0x456, False, True, b"")], got
            bus.send(can.Message(arbitration_id=0x321, data=b"\xAA", is_extended_id=False))
            bus.send(can.Message(arbitration_id=0x1234567, data=b"\xBB\xCC",
                                 is_extended_id=True))
            frames = peer_frames(bench, 2)
            assert [(f.can_id, f.data) for f in frames[:2]] == [
                (0x321, b"\xAA"), (0x1234567 | CAN_EFF_FLAG, b"\xBB\xCC")], frames
            assert bus.get_version(2) == (10, 10)
            assert bus.get_serial_number(2) == bench.cfg.id[:4].upper()
        finally:
            bus.shutdown()
    finally:
        bench.close()
    bench = Bench("svc-slcan-fd", {"slcan": service(free_port(), tx=True)}, fd=True)
    try:
        url = f"socket://127.0.0.1:{bench.port('slcan')}"
        timing = can.BitTimingFd.from_sample_point(
            f_clock=80_000_000, nom_bitrate=RATE, nom_sample_point=87.5,
            data_bitrate=DATA_RATE, data_sample_point=75.0)
        bus = can.Bus(interface="slcan", channel=url, timing=timing, sleep_after_open=0)
        try:
            assert _wait(lambda: bench.snapshot()["slcan"]["clients"]
                         and bench.snapshot()["slcan"]["clients"][0]["open"] == "open")
            bench.peer.send(0x7E0, bytes(range(16)), flags=F_FD | F_BRS)
            bench.peer.send(0x7E1, bytes(range(12)), flags=F_FD)
            got = []
            deadline = time.monotonic() + TIMEOUT
            while len(got) < 2 and time.monotonic() < deadline:
                m = bus.recv(0.5)
                if m is not None:
                    got.append(m)
            assert [(m.arbitration_id, m.is_fd, m.bitrate_switch, bytes(m.data)) for m in got] \
                == [(0x7E0, True, True, bytes(range(16))),
                    (0x7E1, True, False, bytes(range(12)))], got
            bus.send(can.Message(arbitration_id=0x7E8, data=bytes(range(64)), is_fd=True,
                                 bitrate_switch=True, is_extended_id=False))
            frames = peer_frames(bench, 1)
            assert frames[0].can_id == 0x7E8 and frames[0].flags & F_BRS and \
                frames[0].data == bytes(range(64)), frames
        finally:
            bus.shutdown()
    finally:
        bench.close()
    print("SLCAN: python-can's slcan interface over socket:// receives and sends classic "
          "frames (11/29-bit, remote) and CAN FD frames (bit rate switch), V and N  OK")


def slcan_cmd(s, cmd, want=None):
    s.sendall(cmd + b"\r")
    reply = read_until(s, lambda b: b.endswith((b"\r", b"\x07")))
    if want is not None:
        assert reply == want, (cmd, reply)
    return reply


def test_slcan_commands():
    bench = Bench("svc-slcan-cmd", {"slcan": service(free_port(), tx=True)}, fd=True)
    try:
        s = connect(bench.port("slcan"))
        s.sendall(b"\r\r\r")
        slcan_cmd(s, b"C", b"\r")
        slcan_cmd(s, b"S6", b"\x07")          # the bus runs 125 kbit/s
        slcan_cmd(s, b"S4", b"\r")
        slcan_cmd(s, b"s031C", b"\x07")       # no BTR registers on a shared bus
        slcan_cmd(s, b"Y5", b"\x07")
        slcan_cmd(s, b"Y2", b"\r")
        slcan_cmd(s, b"t1230", b"\x07")       # not open yet
        slcan_cmd(s, b"V", b"V1010\r")
        slcan_cmd(s, b"F", b"F00\r")
        slcan_cmd(s, b"Q1", b"\x07")
        # listen only for this client: frames come, sends are refused
        slcan_cmd(s, b"L", b"\r")
        slcan_cmd(s, b"L", b"\x07")           # open already
        slcan_cmd(s, b"t1230", b"\x07")
        bench.peer.send(0x123, b"\x01")
        assert read_until(s, lambda b: b.endswith(b"\r")) == b"t123101\r"
        slcan_cmd(s, b"C", b"\r")
        bench.peer.send(0x124, b"\x01")
        time.sleep(0.2)
        # time stamps; an acceptance filter (dual filter mode) for 0x300-0x30F only
        slcan_cmd(s, b"Z1", b"\r")
        slcan_cmd(s, b"M60006000", b"\r")
        slcan_cmd(s, b"m01FF01FF", b"\r")
        slcan_cmd(s, b"O", b"\r")
        for can_id in (0x123, 0x300, 0x30F, 0x310, 0x18000000 | CAN_EFF_FLAG):
            bench.peer.send(can_id, b"\xab")
        lines = read_until(s, lambda b: b.count(b"\r") >= 2).split(b"\r")
        assert [x[:4] for x in lines if x] == [b"t300", b"t30F"], lines
        assert all(len(x) == 1 + 3 + 1 + 2 + 4 for x in lines if x), lines
        stamp = int(lines[0][-4:], 16)
        assert stamp < 60000 and abs(stamp - time.time() * 1000 % 60000) < 5000, lines
        slcan_cmd(s, b"m FFFFFFF", b"\x07")
        slcan_cmd(s, b"Z0", b"\r")
        # sending: z / Z acknowledgements, FD frames, malformed ones
        slcan_cmd(s, b"t12121122", b"z\r")
        slcan_cmd(s, b"T1ABCDEF03010203", b"Z\r")
        slcan_cmd(s, b"r7DF8", b"z\r")
        slcan_cmd(s, b"b7E09" + b"00" * 12, b"z\r")
        slcan_cmd(s, b"D18DAF110A" + b"11" * 16, b"Z\r")
        frames = peer_frames(bench, 5)
        assert [(f.can_id, f.flags & (F_FD | F_BRS), f.length) for f in frames[:5]] == [
            (0x121, 0, 2), (0x1ABCDEF0 | CAN_EFF_FLAG, 0, 3), (0x7DF | CAN_RTR_FLAG, 0, 8),
            (0x7E0, F_FD | F_BRS, 12), (0x18DAF110 | CAN_EFF_FLAG, F_FD, 16)], frames
        for bad in (b"t12", b"t1232AA", b"t8001AA", b"T200000001AA", b"d1239" + b"00" * 11):
            slcan_cmd(s, bad, b"\x07")
        s.sendall(b"t" + b"0" * 300)           # a line too long: BEL, the rest is skipped
        assert read_until(s, lambda b: b.endswith(b"\x07")) == b"\x07"
        s.sendall(b"0" * 50 + b"\r")
        slcan_cmd(s, b"V", b"V1010\r")
        snap = bench.snapshot()["slcan"]
        assert snap["frames_in"] == 5 and snap["errors"] >= 5, snap
        s.close()
    finally:
        bench.close()
    print("SLCAN: S / Y checked against the bus, s refused, O / L / C per connection, F, V, "
          "Z time stamps, M / m acceptance filter, z / Z acks, CAN FD d / D / b, bad lines BEL  OK")


def test_slcan_filter_modes():
    from ser2netweb.can.frame import Frame
    def frame(can_id, data=b""):
        return Frame(1, 0, 0, can_id, 0, len(data), data, 0)
    # dual mode, 11-bit: filter 2 (AC2 / AC3 high bits) takes 0x7E8, filter 1 0x100 with data 0x5x
    code, mask = 0x2005FD00, 0x0000000F
    assert slc.accepts(code, mask, False, frame(0x100, b"\x5A"))
    assert not slc.accepts(code, mask, False, frame(0x100, b"\x6A"))
    assert slc.accepts(code, mask, False, frame(0x7E8, b"\x00"))
    assert not slc.accepts(code, mask, False, frame(0x7E9))
    # single mode, 29-bit: the whole identifier
    eid = 0x18DAF110
    code, mask = (eid << 3), 0x00000007
    assert slc.accepts(code, mask, True, frame(eid | CAN_EFF_FLAG))
    assert not slc.accepts(code, mask, True, frame((eid + 1) | CAN_EFF_FLAG))
    assert slc.accepts(0, 0xFFFFFFFF, False, frame(0x123))
    print("SLCAN: SJA1000 acceptance filter, dual and single mode, 11- and 29-bit  OK")


# ---------------------------------------------------------------------------- cannelloni
def golden_frames():
    """(what the peer node sends, the bytes cannelloni has for it)."""
    return [
        ((0x123, b"\x11\x22", 0, None), bytes.fromhex("00000123021122")),
        ((0x18DAF110 | CAN_EFF_FLAG, bytes(range(1, 9)), 0, None),
         bytes.fromhex("98DAF110080102030405060708")),
        ((0x456 | CAN_RTR_FLAG, b"", 0, 4), bytes.fromhex("4000045604")),
        ((0x7E0, bytes(range(12)), F_FD | F_BRS, None),
         bytes.fromhex("000007E08C05") + bytes(range(12))),
        ((0x7E1, b"", 0, None), bytes.fromhex("000007E100")),
    ]


def test_cannelloni_codec():
    from ser2netweb.can.frame import Frame
    frames = [Frame(i + 1, 0, 0, can_id, flags, length if length is not None else len(data),
                    data, 0) for i, ((can_id, data, flags, length), _b) in enumerate(golden_frames())]
    packets, seq = cnl.encode_packets(frames, 255)
    assert seq == 0 and len(packets) == 1
    assert packets[0] == b"\x02\x00\xff\x00\x05" + b"".join(b for _f, b in golden_frames()), \
        packets[0].hex()
    s, reqs, errors = cnl.decode_packet(packets[0])
    assert s == 255 and errors == 0 and [(r.can_id, r.flags, r.length, r.data) for r in reqs] == [
        (f.can_id, f.flags & (F_FD | F_BRS), f.length, f.data) for f in frames], reqs
    # split at MAX_DATAGRAM; sequence numbers wrap
    many = [Frame(1, 0, 0, 0x7E0, F_FD, 64, bytes(64), 0)] * 40     # 70 bytes each
    packets, seq = cnl.encode_packets(many, 254)
    assert all(len(p) <= cnl.MAX_DATAGRAM for p in packets) and len(packets) == 3, \
        [len(p) for p in packets]
    assert [p[2] for p in packets] == [254, 255, 0] and seq == 1
    assert sum(struct.unpack(">H", p[3:5])[0] for p in packets) == 40
    # error frames are left out; broken packets refused
    err = Frame(1, 0, 0, CAN_ERR_FLAG | 4, 0, 8, bytes(8), 0)
    assert cnl.encode_frame(err) == b""
    _s, reqs, errors = cnl.decode_packet(bytes.fromhex("0200000002") + bytes.fromhex(
        "200000040800000000000000000000012301AA"))
    assert errors == 1 and [(r.can_id, r.data) for r in reqs] == [(0x123, b"\xAA")]
    for bad in (b"\x02\x00", bytes.fromhex("0300000000"), bytes.fromhex("0201000000"),
                bytes.fromhex("0200000001000001230311"), bytes.fromhex("020000000100000123"),
                bytes.fromhex("02000000010000012309") + bytes(9)):
        try:
            cnl.decode_packet(bad)
        except cnl.PacketError:
            pass
        else:
            raise AssertionError(f"accepted {bad.hex()}")
    buf = bytearray(b"".join(b for _f, b in golden_frames()) + b"\x00\x00")
    reqs, errors = cnl.decode_stream(buf)
    assert len(reqs) == 5 and buf == b"\x00\x00", (reqs, buf)
    print("cannelloni: golden frames and datagrams (11/29-bit, remote, CAN FD with BRS), "
          "splitting, sequence numbers, error frames left out, broken data refused  OK")


def _send_golden(bench):
    for (can_id, data, flags, length), _b in golden_frames():
        bench.peer.send(can_id, data, flags=flags, length=length)


def test_cannelloni_udp():
    me = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    me.bind(("127.0.0.1", 0))
    me.settimeout(TIMEOUT)
    peer = f"127.0.0.1:{me.getsockname()[1]}"
    port = free_udp_port()   # (the service listens on UDP: a free TCP port may not be)
    bench = Bench("svc-cnl-udp", {"cannelloni": service(port, peer=peer, tx=True)}, fd=True,
                  berr_reporting=True)
    try:
        # bus -> network: the golden bytes, in datagrams with consecutive numbers
        _send_golden(bench)
        body, seqs = b"", []
        want = b"".join(b for _f, b in golden_frames())
        deadline = time.monotonic() + TIMEOUT
        while len(body) < len(want) and time.monotonic() < deadline:
            data, addr = me.recvfrom(2048)
            assert addr == ("127.0.0.1", port), addr
            assert data[:2] == b"\x02\x00", data
            seqs.append(data[2])
            body += data[5:]
        assert body == want, body.hex()
        assert seqs == list(range(len(seqs))), seqs
        # network -> bus: the golden datagram from the peer's address
        me.sendto(b"\x02\x00\x07\x00\x05" + want, ("127.0.0.1", port))
        frames = peer_frames(bench, 5)
        assert [(f.can_id, f.flags & (F_FD | F_BRS), f.length, f.data) for f in frames[:5]] == [
            (c, fl, ln if ln is not None else len(d), d)
            for (c, d, fl, ln), _b in golden_frames()], frames
        # from another address: dropped and counted
        other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        other.bind(("127.0.0.1", 0))
        other.sendto(b"\x02\x00\x00\x00\x01" + golden_frames()[0][1], ("127.0.0.1", port))
        other.close()
        assert _wait(lambda: bench.snapshot()["cannelloni"]["foreign"] == 1)
        time.sleep(0.2)
        assert len(bench.peer.frames()) == 5
        # an error frame on the bus is not forwarded; one from the network is not sent
        SimBus.get(bench.name).inject_error(1)
        bench.peer.send(0x55, b"\x01")
        data = me.recv(2048)
        _s, reqs, errors = cnl.decode_packet(data)
        assert errors == 0 and [r.can_id for r in reqs] == [0x55], data.hex()
        assert any(f.can_id & CAN_ERR_FLAG for f in bench.hub.recent(0, 100))
        me.sendto(bytes.fromhex("0200000001") + bytes.fromhex("200000040800000000000000"
                                                             "00"), ("127.0.0.1", port))
        assert _wait(lambda: bench.snapshot()["cannelloni"]["errors"] >= 1)
        snap = bench.snapshot()["cannelloni"]
        assert snap["frames_in"] == 5 and snap["frames_out"] >= 6, snap
        assert snap["peer"] == peer and snap["clients"][0]["udp"] is True, snap
    finally:
        bench.close()
        me.close()
    print("cannelloni UDP: golden bytes both ways, consecutive datagram numbers, datagrams "
          "of others dropped and counted, error frames never forwarded  OK")


def test_cannelloni_tcp():
    port = free_port()
    bench = Bench("svc-cnl-tcp", {"cannelloni": service(port, udp=False, tcp=True, tx=True)},
                  fd=True)
    try:
        s = connect(port)
        assert read_until(s, lambda b: len(b) >= 12) == b"CANNELLONIv1"
        s.sendall(b"CANNELLONIv1")
        time.sleep(0.1)
        _send_golden(bench)
        want = b"".join(b for _f, b in golden_frames())
        assert read_until(s, lambda b: len(b) >= len(want)) == want
        # network -> bus, split at odd places
        for i in range(0, len(want), 7):
            s.sendall(want[i:i + 7])
            time.sleep(0.01)
        frames = peer_frames(bench, 5)
        assert [f.data for f in frames[:5]] == [d for (_c, d, _f, _l), _b in golden_frames()]
        # one client only
        second = connect(port)
        assert closed_soon(second), "a second client was taken"
        second.close()
        assert bench.snapshot()["cannelloni"]["refused"] == 1
        # garbage after the handshake ends the connection
        s.sendall(bytes.fromhex("000001231F") + bytes(31))
        assert closed_soon(s)
        s.close()
        # a wrong handshake
        bad = connect(port)
        read_until(bad, lambda b: len(b) >= 12)
        bad.sendall(b"HELLO_THERE!")
        assert closed_soon(bad)
        bad.close()
    finally:
        bench.close()
    print("cannelloni TCP: the CANNELLONIv1 handshake, golden bytes both ways, one client, "
          "bad data and handshakes end the connection  OK")


# ---------------------------------------------------------------------------- pcap
def _read_pcap(data):
    return read_frames(io.BytesIO(data), "pcapng")


def test_pcap_stream():
    bench = Bench("svc-pcap", {"pcap": service(free_port())})
    try:
        s = connect(bench.port("pcap"))
        buf = read_until(s, lambda b: len(b) >= 28)
        assert buf[:4] == b"\x0a\x0d\x0d\x0a", buf[:16]
        time.sleep(0.2)
        bench.peer.send(0x123, b"\x01\x02")
        bench.peer.send(0x18DAF110 | CAN_EFF_FLAG, b"\x03")
        sess = bench.hub.open_session("api", "t", "operator", "", True, None)
        bench.hub.submit(sess, [cnl.TxRequest(1, 0x456, 0, 1, b"\x09", 0, 0)])
        assert _wait(lambda: bench.svc("pcap").frames_out >= 3)
        s.sendall(b"ignored: the stream is read only")
        deadline = time.monotonic() + TIMEOUT
        recs = []
        while len(recs) < 3 and time.monotonic() < deadline:
            s.settimeout(0.5)
            try:
                buf += s.recv(65536)
            except socket.timeout:
                pass
            recs = _read_pcap(buf)
        s.close()
        got = [(r.frame.can_id, r.frame.data, bool(r.frame.flags & F_TX), r.bus) for r in recs]
        assert sorted(got) == [(0x123, b"\x01\x02", False, "svc-pcap"),
                               (0x456, b"\x09", True, "svc-pcap"),
                               (0x18DAF110 | CAN_EFF_FLAG, b"\x03", False, "svc-pcap")], got
        assert [r.frame.seq for r in recs] == sorted(r.frame.seq for r in recs)
        # the generator for the web API: the same stream, ended by the hub's stop
        async def collect(out):
            agen = pcp.pcapng_stream(bench.hub, user="alice", peer="10.0.0.1:5000")
            async for chunk in agen:
                out.append(chunk)
                if len(_read_pcap(b"".join(out))) >= 2:
                    await agen.aclose()
                    break
        chunks = []
        fut = asyncio.run_coroutine_threadsafe(collect(chunks), bench.loop.loop)
        assert _wait(lambda: any(s["kind"] == "pcap" and s["user"] == "alice"
                                 for s in bench.hub.snapshot()["sessions"]))
        bench.peer.send(0x101, b"\xaa")
        bench.peer.send(0x102, b"\xbb")
        fut.result(TIMEOUT)
        recs = _read_pcap(b"".join(chunks))
        assert [(r.frame.can_id, r.frame.data) for r in recs] == [(0x101, b"\xaa"),
                                                                  (0x102, b"\xbb")], recs
        assert not any(s["user"] == "alice" for s in bench.hub.snapshot()["sessions"]), \
            "the generator's session ended with it"
        bench.hub.close_session(sess)
    finally:
        bench.close()
    print("pcap: the live pcapng stream on TCP (section header, interface, packets of both "
          "directions; read only) and pcapng_stream() for the web API, read back by our "
          "pcapng reader  OK")


# ---------------------------------------------------------------------------- access
def test_access_and_tx_off():
    bench = Bench("svc-access", {
        "socketcand": service(free_port(), allowed_client_ips=["10.1.2.3"]),
        "slcan": service(free_port(), max_clients=1)})
    try:
        # not in the allowed list: closed at once
        s = connect(bench.port("socketcand"))
        assert closed_soon(s), "a client from outside the allowed list was taken"
        s.close()
        assert bench.snapshot()["socketcand"]["refused"] == 1
        # the allowed list changed live: now 127.0.0.1 may connect
        bench.reconfigure(socketcand=service(bench.port("socketcand"),
                                             allowed_client_ips=["127.0.0.0/8"]))
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-access >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< rawmode >")
        assert s.recv(256) == b"< ok >"
        # tx off: sends refused with the protocol's error reply
        s.sendall(b"< send 123 1 01 >")
        reply = read_until(s, lambda b: b.endswith(b">"))
        assert reply.startswith(b"< error 000 ") and b"not-allowed" in reply, reply
        session = [x for x in bench.hub.snapshot()["sessions"] if x["kind"] == "socketcand"][0]
        assert session["role"] == "viewer" and not session["may_tx"], session
        sock = bench.svc("socketcand").clients[0].writer.get_extra_info("socket")
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE), "keepalive on"
        assert session["user"] == "127.0.0.1" and session["peer"].startswith("127.0.0.1:")
        if need("can", what="python-can reading a refusal of raw mode"):
            import can
            pc = can.Bus(interface="socketcand", channel="svc-access", host="127.0.0.1",
                         port=bench.port("socketcand"))
            try:
                pc.send(can.Message(arbitration_id=0x123, data=b"\x01", is_extended_id=False))
                m = pc.recv(TIMEOUT)
                assert m is not None and m.is_error_frame and m.arbitration_id == 0, m
            finally:
                pc.shutdown()
        # tx switched on live: the same client may send now
        bench.reconfigure(socketcand=service(bench.port("socketcand"), tx=True,
                                             allowed_client_ips=["127.0.0.0/8"]))
        s.sendall(b"< send 123 1 01 >")
        assert peer_frames(bench, 1)[0].can_id == 0x123
        # out of the allowed list live: the client is dropped
        bench.reconfigure(socketcand=service(bench.port("socketcand"), tx=True,
                                             allowed_client_ips=["10.0.0.0/8"]))
        assert closed_soon(s)
        s.close()
        # SLCAN: one client at a time; tx off answers BEL
        a = connect(bench.port("slcan"))
        slcan_cmd(a, b"O", b"\r")
        b = connect(bench.port("slcan"))
        assert closed_soon(b), "a second client past max_clients"
        b.close()
        assert bench.snapshot()["slcan"]["refused"] == 1
        slcan_cmd(a, b"t1231AA", b"\x07")
        a.close()
        assert _wait(lambda: not bench.snapshot()["slcan"]["clients"])
        c = connect(bench.port("slcan"))
        slcan_cmd(c, b"V", b"V1010\r")
        c.close()
        # the bus's own transmission off: refused for everybody, with its reason
        d = dict(bench.dict, tx={"enabled": False})
        bench.dict = d
        bench.reconfigure(socketcand=service(bench.port("socketcand"), tx=True))
        s = connect(bench.port("socketcand"))
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-access >")
        assert s.recv(256) == b"< ok >"
        s.sendall(b"< send 123 1 01 >")
        reply = read_until(s, lambda b: b.endswith(b">"))
        assert reply == b"< error tx-disabled >", reply
        s.close()
    finally:
        bench.close()
    print("access: the allowed list (refused, changed live, a client dropped), max_clients, "
          "tx off answered < error > / BEL, tx switched on live  OK")


# ---------------------------------------------------------------------------- the manager
def test_manager_live_and_restart():
    from ser2netweb.config import AppConfig, ConfigStore
    from ser2netweb.state import AppState
    data = tempfile.mkdtemp(prefix="s2n_can_svc_")
    loop = Loop()
    name = "svc-mgr"
    SimBus.discard(name)
    peer = SimNode(name, "peer", RATE)
    port_scd, port_slc = free_port(), free_port()
    try:
        d = bus_dict(name, {})
        state = AppState(ConfigStore(os.path.join(data, "config.json")),
                         AppConfig.from_dict({"can_buses": [d]}))
        can = state.can

        def apply(services, **bus):
            d["services"] = services
            d["bus"].update(bus)
            state.config.can_buses = [CanBusConfig.from_dict(copy.deepcopy(d))]
            return loop.run(can.apply(state.config.can_buses), 20)

        done = loop.run(can.apply(state.config.can_buses), 20)
        assert done.started == [name], done
        assert not can._services, "no services: nothing runs for them"
        snap = can.snapshot()[0]["services"]
        assert snap["socketcand"]["state"] == "stopped" and not snap["slcan"]["enabled"], snap
        hub = can.hub(d["id"])
        # switched on live: the hub stays
        done = apply({"socketcand": service(port_scd, tx=True), "slcan": service(port_slc)})
        assert done.updated == [name] and can.hub(d["id"]) is hub, done
        snap = can.snapshot()[0]["services"]
        assert snap["socketcand"]["state"] == "listening" and \
            snap["socketcand"]["listen"] == f"127.0.0.1:{port_scd}", snap
        assert snap["slcan"]["state"] == "listening", snap
        s = connect(port_scd)
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-mgr >")
        assert s.recv(256) == b"< ok >"
        # a restart of the bus (another bit rate): the listener stays, the client goes,
        # a new client joins the new hub
        peer.close()
        peer = SimNode(name, "peer", RATE * 2)
        done = apply({"socketcand": service(port_scd, tx=True), "slcan": service(port_slc)},
                     bitrate=RATE * 2)
        assert done.restarted == [name] and can.hub(d["id"]) is not hub, done
        assert closed_soon(s), "the client of the old hub stays"
        s.close()
        s = connect(port_scd)
        assert s.recv(256) == b"< hi >"
        s.sendall(b"< open svc-mgr >< rawmode >")
        assert read_until(s, lambda b: b.count(b"< ok >") == 2)
        s.sendall(b"< send 77 1 07 >")
        assert _wait(lambda: any(f.can_id == 0x77 for f in peer.frames())), peer.frames()
        s.close()
        # the audit record of what a client sent names it, also when it left at once
        assert _wait(lambda: any(r["action"] == "can_send" for r in state.read_audit()))
        record = [r for r in state.read_audit() if r["action"] == "can_send"][0]
        assert record["user"] == "127.0.0.1" and record["ip"].startswith("127.0.0.1:") \
            and record["detail"] == f"{name}: 1 frame(s), ids 077", record
        # two services swap their ports in one change: both listen at once
        apply({"socketcand": service(port_slc, tx=True), "slcan": service(port_scd)},
              bitrate=RATE * 2)
        snap = can.snapshot()[0]["services"]
        assert snap["socketcand"]["state"] == snap["slcan"]["state"] == "listening", snap
        assert snap["slcan"]["listen"] == f"127.0.0.1:{port_scd}", snap
        apply({"socketcand": service(port_scd, tx=True), "slcan": service(port_slc)},
              bitrate=RATE * 2)
        # switched off live: the port is free again, the other service runs on
        done = apply({"socketcand": {"enabled": False, "port": port_scd},
                      "slcan": service(port_slc)})
        assert done.updated == [name], done
        try:
            connect(port_scd, timeout=2).close()
        except OSError:
            pass
        else:
            raise AssertionError("the socketcand service still listens")
        c = connect(port_slc)
        slcan_cmd(c, b"V", b"V1010\r")
        c.close()
        snap = can.snapshot()[0]["services"]
        assert snap["socketcand"]["state"] == "stopped" and \
            snap["slcan"]["state"] == "listening", snap
        # a port another program holds: the service says so and tries again
        holder = socket.socket()
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        busy = holder.getsockname()[1]
        apply({"slcan": service(port_slc), "socketcand": service(busy)})
        snap = can.snapshot()[0]["services"]["socketcand"]
        assert snap["state"] == "error" and snap["error"], snap
        holder.close()
        # the bus switched off: its services stop
        d["enabled"] = False
        done = apply({"slcan": service(port_slc)})
        assert done.stopped == [name] and not can._services, done
        try:
            connect(port_slc, timeout=2).close()
        except OSError:
            pass
        else:
            raise AssertionError("the slcan service of a stopped bus still listens")
        loop.run(can.stop_all())
    finally:
        loop.close()
        peer.close()
        SimBus.discard(name)
        for lg in list(logging.root.manager.loggerDict):
            if lg.startswith("ser2net"):
                for h in list(logging.getLogger(lg).handlers):
                    h.close()
                    logging.getLogger(lg).removeHandler(h)
        shutil.rmtree(data, ignore_errors=True)
    print("manager: services switched on and off live (the hub stays), a bus started afresh "
          "keeps its listeners (old clients go, new ones join), a busy port reported, a bus "
          "switched off stops its services  OK")


def main():
    logging.basicConfig(level=logging.WARNING)
    test_socketcand_python_can()
    test_socketcand_savvycan_quirks()
    test_socketcand_bcm()
    test_socketcand_control_and_fd()
    test_socketcand_isotp()
    test_socketcand_isotp_backpressure()
    test_socketcand_beacon()
    test_slcan_python_can()
    test_slcan_commands()
    test_slcan_filter_modes()
    test_cannelloni_codec()
    test_cannelloni_udp()
    test_cannelloni_tcp()
    test_pcap_stream()
    test_access_and_tx_off()
    test_manager_live_and_restart()
    print("\nPASS: the network services of a CAN bus")


if __name__ == "__main__":
    main()
