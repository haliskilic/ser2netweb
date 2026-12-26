"""The vcan bridge (Linux): a remote bus of the fake server mirrored onto vcan0 both ways,
CAN FD, remote requests, error frames injected into vcan0, no echo loop, the gaps between
locally written frames carried to the server, and `ser2netweb-can attach --vcan` as a
command. Needs vcan0 and vcan1 with the CAN FD MTU (the test network namespace has them);
skips without, unless SER2NETWEB_VCAN_TESTS=1."""
from __future__ import annotations

import collections
import errno
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import types
import unittest
from typing import Any, Callable, List, Optional

from fakeserver import ADMIN, OPERATOR, FakeServer
from support import PACKAGE_ROOT, skip, until

from ser2netweb_can import SyncCanClient, outgoing
from ser2netweb_can import bridge_vcan, stream
from ser2netweb_can.attachlock import AttachLock
from ser2netweb_can.bridge import Bridge, BridgeError
from ser2netweb_can.bridge_vcan import CAN_RAW_ERR_FILTER, CAN_RAW_FD_FRAMES, SOL_CAN_RAW, VcanPort
from ser2netweb_can.frames import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_ERR_MASK, CAN_RTR_FLAG, F_BRS,
                                   F_FD, F_TX, Event, Frame)

CLASSIC = struct.Struct("=IBBBB8s")
FD = struct.Struct("=IBBBB64s")


def need_vcan(test: unittest.TestCase, *names: str) -> None:
    if not sys.platform.startswith("linux"):
        skip(test, "SocketCAN is Linux only")
    missing = [n for n in names if not os.path.isdir(f"/sys/class/net/{n}")]
    if missing:
        skip(test, f"no {', '.join(missing)} (sudo ip link add vcan0 type vcan; ... mtu 72 up)",
             "SER2NETWEB_VCAN_TESTS")


def raw_socket(name: str) -> Any:
    s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    s.setsockopt(SOL_CAN_RAW, CAN_RAW_FD_FRAMES, 1)
    s.setsockopt(SOL_CAN_RAW, CAN_RAW_ERR_FILTER, struct.pack("=I", CAN_ERR_MASK))
    s.bind((name,))
    return s


def read(sock: Any, timeout: float = 5.0) -> Optional[tuple]:
    sock.settimeout(timeout)
    try:
        raw = sock.recv(72)
    except socket.timeout:
        return None
    if len(raw) == 72:
        can_id, length, flags, _a, _b, data = FD.unpack(raw)
        return can_id, "fd", flags, length, data[:length]
    can_id, length, _p, _r, _d, data = CLASSIC.unpack(raw)
    return can_id, "classic", 0, length, data[:length]


def write_classic(sock: Any, can_id: int, data: bytes, length: Optional[int] = None) -> None:
    sock.send(CLASSIC.pack(can_id, len(data) if length is None else length, 0, 0, 0, data))


def write_fd(sock: Any, can_id: int, data: bytes, flags: int = 0) -> None:
    sock.send(FD.pack(can_id, len(data), flags | 0x04, 0, 0, data))


class VcanName(unittest.TestCase):
    """An empty name would bind the CAN socket to every CAN interface of the host: refused
    before any socket is made (no vcan needed)."""

    def test_empty_or_odd_names_are_refused(self) -> None:
        for name in ("", "  ", "vcan0/../x"):
            with self.assertRaises(BridgeError):
                VcanPort(name)

    def test_a_name_is_kept(self) -> None:
        self.assertEqual(VcanPort("vcan0").name, "vcan0")

    def test_an_interface_that_is_down_is_refused(self) -> None:
        need_vcan(self, "vcan0")
        saved, bridge_vcan.interface_up = bridge_vcan.interface_up, lambda name: False
        try:
            with self.assertRaises(BridgeError) as e:
                VcanPort("vcan0").open({})
        finally:
            bridge_vcan.interface_up = saved
        self.assertIn("ip link set vcan0 up", str(e.exception))


class NoLocalPort:
    """A LocalPort that keeps what it is given."""
    name, lost, kernel_stamps = "local", 0, True

    def __init__(self) -> None:
        self.written: List[int] = []

    def write(self, frame: Frame) -> bool:
        self.written.append(frame.seq)
        return True


class StandInClient:
    """What Bridge needs of a SyncCanClient: the items it gets."""
    bus_name, closed, snapshot = "lab", False, {}   # type: ignore[var-annotated]

    def __init__(self, items: List[Any]) -> None:
        self.items = items
        self.client = types.SimpleNamespace(clock=None, tx_option=lambda key, default: default)

    def recv(self, timeout: float) -> Any:
        if self.items:
            return self.items.pop(0)
        self.bridge._stop.set()
        return None

    def is_own(self, frame: Frame) -> bool:
        return False

    def to_local_ns(self, ns: int) -> int:
        return ns


class AfterABreak(unittest.TestCase):
    """What the server kept while the connection was down (no interface needed)."""

    def run_down(self, items: List[Any], **options: Any) -> Any:
        client, port = StandInClient(items), NoLocalPort()
        client.bridge = bridge = Bridge(client, port, **options)   # type: ignore[arg-type]
        bridge._down()
        return bridge, port

    def items(self) -> List[Any]:
        now = time.time_ns()

        def frame(seq: int, age: float) -> Frame:
            return Frame(seq, now - int(age * 1e9), 0, 0x100, 0, 1, b"\x01", 0)
        return [frame(1, 30), Event("reconnected", {}), frame(2, 20), frame(3, 5), frame(4, 0),
                frame(5, 9)]

    def test_old_frames_are_left_out(self) -> None:
        with self.assertLogs("ser2netweb_can", "WARNING") as logs:
            bridge, port = self.run_down(self.items())
        self.assertEqual(port.written, [1, 4, 5])       # (before the break, and from a new one on)
        self.assertEqual((bridge.stats["missed"], bridge.stats["to_local"]), (2, 3))
        self.assertIn("2 frame(s) of the bus", "\n".join(logs.output))

    def test_replay_writes_them(self) -> None:
        with self.assertLogs("ser2netweb_can", "WARNING"):
            bridge, port = self.run_down(self.items(), replay=True)
        self.assertEqual((port.written, bridge.stats["missed"]), ([1, 2, 3, 4, 5], 0))

    def test_a_slow_loop_ends_the_bridge(self) -> None:
        # the same frame, not only its time stamp: three of them, however far apart
        frames = [Frame(i, 1000 + i, 0, 0x100, 0, 1, bytes([i]), 0) for i in range(5)]
        client, port = StandInClient(list(frames)), NoLocalPort()
        client.bridge = bridge = Bridge(client, port)          # type: ignore[arg-type]
        bridge._local = {f.ts: (f.can_id, f.length, f.data) for f in frames}
        for f in frames[:3]:
            self.assertIsNone(bridge.error)
            self.assertTrue(bridge._from_here(f.ts, (f.can_id, f.length, f.data)))
            bridge._same.clear()                    # (as if each came minutes later)
        self.assertIn("the server uses local itself", bridge.error or "")


class OneBridge(unittest.TestCase):
    def test_the_lock(self) -> None:
        if not sys.platform.startswith(("linux", "win")):
            skip(self, "the attach lock is for Linux and Windows")
        name = f"test{os.getpid()}"
        first, second = AttachLock(name), AttachLock(name)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        second.release()                     # (it holds nothing)
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()


class SetDown:
    """A CAN socket whose interface was set down: reading
    (or writing) fails once with ENETDOWN."""

    def __init__(self, sock: Any) -> None:
        self.sock = sock
        self.fail = threading.Event()
        self.fail_write = False

    def send(self, raw: bytes) -> int:
        if self.fail_write:
            self.fail_write = False
            raise OSError(errno.ENETDOWN, "Network is down")
        return self.sock.send(raw)

    def recvmsg(self, *args: Any) -> Any:
        if self.fail.is_set():
            self.fail.clear()
            raise OSError(errno.ENETDOWN, "Network is down")
        return self.sock.recvmsg(*args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.sock, name)


class OnInterface:
    """Makes a SocketCAN interface the adapter of a fake server's bus: what the server sends
    is written there, and every frame seen there is one of the bus, with the kernel's time
    stamp; one the server wrote itself is the echo of a transmission."""

    def __init__(self, srv: FakeServer, name: str) -> None:
        self.srv = srv
        self.sock = raw_socket(name)
        self.sock.setsockopt(SOL_CAN_RAW, bridge_vcan.CAN_RAW_RECV_OWN_MSGS, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, bridge_vcan.SO_TIMESTAMPNS, 1)
        self.sock.settimeout(0.2)
        self.waiting: collections.deque = collections.deque()
        self.done = threading.Event()
        srv._on_send = self.on_send                 # type: ignore[method-assign]
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def on_send(self, s: Any, requests: list) -> None:
        for r in requests:
            self.srv.sent.append((s.id, s.user, r))
            self.waiting.append((s, r))
            write_classic(self.sock, r.can_id, r.data)

    def read(self) -> None:
        while not self.done.is_set():
            try:
                raw, ancillary, flags, _a = self.sock.recvmsg(72, 64)
            except socket.timeout:
                continue
            can_id, length, _p, _r, _d, data = CLASSIC.unpack(raw)
            self.srv.call(self.seen(can_id, data[:length], bridge_vcan._stamp(ancillary),
                                    bool(flags & socket.MSG_CONFIRM)))

    async def seen(self, can_id: int, data: bytes, ts: int, own: bool) -> None:
        s, r = self.waiting.popleft() if own else (None, None)
        f = self.srv._frame(can_id, data, F_TX, s.id if own else -1, None)._replace(ts=ts)
        self.srv._broadcast([f])
        if own:
            self.srv._send(s, stream.encode_event("tx", ref=r.ref, result="sent", seq=f.seq,
                                                  ts=str(ts), hw="0"))

    def close(self) -> None:
        self.done.set()
        self.thread.join(5)
        self.sock.close()


class VcanBridge(unittest.TestCase):
    def setUp(self) -> None:
        need_vcan(self, "vcan0")
        self.srv = FakeServer(fd=True)
        self.srv.start()
        self.client = SyncCanClient(self.srv.url, "lab-can", OPERATOR, own=False)
        self.bridge = Bridge(self.client, VcanPort("vcan0"))
        self.bridge.start()
        self.sock = raw_socket("vcan0")

    def tearDown(self) -> None:
        self.bridge.stop()
        self.client.close()
        self.srv.stop()
        self.sock.close()

    def drain(self) -> List[tuple]:
        got = []
        while True:
            f = read(self.sock, 0.5)
            if f is None:
                return got
            got.append(f)

    def test_server_to_vcan(self) -> None:
        self.srv.inject(0x123, b"\xDE\xAD")
        self.srv.inject(0x18DAF110 | CAN_EFF_FLAG, bytes(range(12)), F_FD | F_BRS)
        self.srv.inject(0x7DF | CAN_RTR_FLAG, b"", 0, 0, 3)
        self.srv.inject(CAN_ERR_FLAG | 0x004, bytes([0, 0x10, 0, 0, 0, 0, 0x80, 0]))
        self.srv.inject(0x321, b"\x01", F_TX, 9)          # another client's transmission
        got = [read(self.sock) for _ in range(5)]
        self.assertEqual(got[0], (0x123, "classic", 0, 2, b"\xDE\xAD"))
        self.assertEqual(got[1][:4], (0x18DAF110 | CAN_EFF_FLAG, "fd", 0x05, 12))
        self.assertEqual(got[1][4], bytes(range(12)))
        self.assertEqual(got[2][:4], (0x7DF | CAN_RTR_FLAG, "classic", 0, 3))
        self.assertEqual(got[3], (CAN_ERR_FLAG | 0x004, "classic", 0, 8,
                                  bytes([0, 0x10, 0, 0, 0, 0, 0x80, 0])))
        self.assertEqual(got[4][0], 0x321)
        until(lambda: self.bridge.stats["to_local"] == 5, what="the counter")

    def test_vcan_to_server_without_echo(self) -> None:
        write_classic(self.sock, 0x111, b"\x01\x02")
        write_fd(self.sock, 0x1ABCDE | CAN_EFF_FLAG, bytes(range(16)), 0x01)
        write_classic(self.sock, 0x7DF | CAN_RTR_FLAG, bytes(8), 8)
        write_classic(self.sock, CAN_ERR_FLAG | 0x004, bytes(8))    # never sent on
        until(lambda: len(self.srv.sent) == 3, what="three frames at the server")
        a, b, c = (r for _s, _u, r in self.srv.sent)
        self.assertEqual((a.can_id, a.data), (0x111, b"\x01\x02"))
        self.assertEqual((b.can_id, b.flags, b.length), (0x1ABCDE | CAN_EFF_FLAG, 3, 16))
        self.assertEqual((c.can_id, c.length), (0x7DF | CAN_RTR_FLAG, 8))
        self.assertEqual({u for _s, u, _r in self.srv.sent}, {"alice"})
        until(lambda: self.bridge.stats["to_server"] == 3, what="the results")
        self.assertEqual(self.bridge.stats["from_local"], 3, self.bridge.stats)
        self.assertIn("from vcan0: 3 (sent 3, not sent 0)", self.bridge.summary())
        self.assertEqual(self.drain(), [], "a frame came back to vcan0")
        # even a server that sends this session's echoes back does not make a loop
        for s in self.srv.sessions.values():
            s.own = True
        write_classic(self.sock, 0x222, b"\x02")
        until(lambda: len(self.srv.sent) == 4, what="the fourth frame")
        self.assertEqual(self.drain(), [])
        # a DLC of 9..15 (cansend vcan0 123#..._C writes len8_dlc): sent on with it
        self.sock.send(CLASSIC.pack(0x333, 8, 0, 0, 0xC, bytes(range(8))))
        until(lambda: len(self.srv.sent) == 5, what="the fifth frame")
        r = self.srv.sent[-1][2]
        self.assertEqual((r.can_id, r.flags, r.length, r.data), (0x333, 0xC << 4, 8,
                                                                 bytes(range(8))))

    def test_refusals_are_counted(self) -> None:
        self.srv.tx_result = "tx-disabled"
        write_classic(self.sock, 0x111, b"")
        until(lambda: self.bridge.refusals.get("tx-disabled") == 1, what="the refusal")
        self.assertIn("tx-disabled 1", self.bridge.summary())

    def test_gaps_go_along(self) -> None:
        # (a busy computer may sleep much longer than asked: no upper bound that tight)
        self.bridge.pacer.max_gap_us = 30_000_000
        for i in range(3):
            write_classic(self.sock, 0x100 + i, b"")
            time.sleep(0.03)
        until(lambda: len(self.srv.sent) == 3, what="three frames")
        gaps = [r.gap_us for _s, _u, r in self.srv.sent]
        self.assertEqual(gaps[0], 0)
        for g in gaps[1:]:
            self.assertTrue(25_000 <= g < 30_000_000, gaps)
        self.bridge.pacer.max_gap_us = 1              # gaps above the limit are not carried
        write_classic(self.sock, 0x200, b"")
        until(lambda: len(self.srv.sent) == 4, what="the fourth frame")
        self.assertEqual(self.srv.sent[3][2].gap_us, 0)

    def test_a_burst_is_read_whole(self) -> None:
        # far more frames at once than the socket's buffer holds (some hundred)
        write = [CLASSIC.pack(0x123, 2, 0, 0, 0, struct.pack(">H", i)) for i in range(1500)]
        for raw in write:
            self.sock.send(raw)
        until(lambda: self.bridge.stats["from_local"] + self.bridge.stats["local_lost"] >= 1500,
              30, "the burst")
        self.assertEqual(self.bridge.stats["local_lost"], 0)
        until(lambda: len(self.srv.sent) == 1500, 30, "the burst at the server")
        self.assertEqual([r.data for _s, _u, r in self.srv.sent],
                         [struct.pack(">H", i) for i in range(1500)])

    def test_what_the_kernel_drops_is_counted(self) -> None:
        port = VcanPort("vcan1")
        port._drain = lambda sock: None             # type: ignore[method-assign]
        port.open({})
        sock = raw_socket("vcan1")
        try:
            port._sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            for _ in range(200):
                write_classic(sock, 0x1, b"")
            port._drain_burst(port._sock)
            got = len(port.read(0)) + len(port.read(0))
            self.assertGreater(port.lost, 0)
            self.assertEqual(got + port.lost, 200)
        finally:
            sock.close()
            port.close()

    def test_an_interface_set_down_and_up_again(self) -> None:
        self.set_down_and_up(lambda port, stand_in: stand_in.fail.set())

    def test_a_write_that_finds_the_interface_down(self) -> None:
        # (the kernel tells a pending error once: to the write, not to the reading thread)
        def write(port: VcanPort, stand_in: SetDown) -> None:
            stand_in.fail_write = True
            self.assertFalse(port.write(Frame(1, 0, 0, 0x5, 0, 1, b"\x01", 0)))

        self.set_down_and_up(write)

    def set_down_and_up(self, notice: Callable[[VcanPort, SetDown], None]) -> None:
        port = VcanPort("vcan1")
        up = [True]
        saved = bridge_vcan.interface_up, bridge_vcan.interface_mtu
        bridge_vcan.interface_up = lambda name: up[0]
        bridge_vcan.interface_mtu = lambda name: 16     # (classic CAN at first)
        real, made = socket.socket, []

        def make(*args: Any) -> Any:
            made.append(SetDown(real(*args)))
            return made[-1]

        sock = raw_socket("vcan1")
        bridge_vcan.socket.socket = make                # type: ignore[assignment,misc]
        try:
            port.open({})
            bridge_vcan.socket.socket = real            # type: ignore[misc]
            self.assertFalse(port.fd_ok)
            with self.assertLogs("ser2netweb_can", "WARNING") as logs:
                up[0] = False
                notice(port, made[0])
                write_classic(sock, 0x1, b"")
                until(lambda: logs.output, what="the warning")
                bridge_vcan.interface_mtu = lambda name: 72
                up[0] = True
                until(lambda: port.fd_ok, what="CAN FD after the new MTU")
            write_fd(sock, 0x2, bytes(12))
            got: list = []
            until(lambda: got.extend(port.read(0.2)) or any(f.can_id == 2 for f in got),
                  what="a frame after it")
        finally:
            bridge_vcan.socket.socket = real            # type: ignore[misc]
            bridge_vcan.interface_up, bridge_vcan.interface_mtu = saved
            sock.close()
            port.close()

    def test_a_second_bridge_to_the_same_interface_is_refused(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", ADMIN) as other:
            second = Bridge(other, VcanPort("vcan0"))
            with self.assertRaises(BridgeError) as e:
                second.start()
            self.assertIn("already attaches bus lab-can to vcan0", str(e.exception))
            # another interface, or another bus on this one, is fine; so is vcan0 once free
            for bus, interface in (("b0c4a9e1f2d3", "vcan1"), ("other0000000", "vcan0")):
                other.client.bus_id = bus
                third = Bridge(other, VcanPort(interface))
                third.start()
                third.stop()
            other.client.bus_id = "b0c4a9e1f2d3"
            self.bridge.stop()
            second.start()
            second.stop()

    def test_the_servers_own_interface_is_refused(self) -> None:
        # the server's adapter is vcan0 itself. One frame is enough to go round: the server
        # does not send the bridge its own frames back, their results tell of the loop
        adapter = OnInterface(self.srv, "vcan0")
        self.addCleanup(adapter.close)
        write_classic(self.sock, 0x111, b"\x01")
        self.assertTrue(self.bridge.wait(15), "the bridge goes on")
        self.assertIn("the server uses vcan0 itself", self.bridge.error or "")
        self.assertEqual(self.bridge.stats["to_local"], 0)
        self.assertLess(len(self.srv.sent), 200)

    def stamped(self, can_id: int, data: bytes, sent: int) -> int:
        """Writes a frame to vcan0; its time stamp, once the bridge has handed it on."""
        self.sock.setsockopt(socket.SOL_SOCKET, bridge_vcan.SO_TIMESTAMPNS, 1)
        writer = raw_socket("vcan0")
        self.addCleanup(writer.close)
        write_classic(writer, can_id, data)
        self.sock.settimeout(5)
        _raw, ancillary, _f, _a = self.sock.recvmsg(72, 64)
        until(lambda: len(self.srv.sent) == sent, what="the frame at the server")
        return bridge_vcan._stamp(ancillary)

    def test_an_equal_time_stamp_alone_is_chance(self) -> None:
        def from_the_bus(ts: int, can_id: int, data: bytes) -> None:
            async def go() -> None:
                self.srv._broadcast([self.srv._frame(can_id, data, 0, 0, None)._replace(ts=ts)])
            self.srv.call(go())

        ts = self.stamped(0x111, b"\x01", 1)
        for _ in range(20):                       # another frame at the same nanosecond
            from_the_bus(ts, 0x112, b"\x01")
            from_the_bus(ts, 0x111, b"\x02")
        until(lambda: self.bridge.stats["to_local"] == 40, what="the frames on vcan0")
        from_the_bus(ts, 0x111, b"\x01")          # the same one, once
        self.srv.inject(0x113, b"")
        until(lambda: self.bridge.stats["to_local"] == 41, what="the frame after it")
        self.assertTrue(self.bridge.running, self.bridge.error)

    def test_other_client_reaches_vcan(self) -> None:
        with SyncCanClient(self.srv.url, "lab-can", ADMIN) as other:
            self.assertTrue(other.send([outgoing(0x333, b"\x03")])[0].ok)
        f = read(self.sock)
        self.assertEqual(f, (0x333, "classic", 0, 1, b"\x03"))


class AttachCommand(unittest.TestCase):
    def test_attach_until_interrupted(self) -> None:
        need_vcan(self, "vcan1")
        srv = FakeServer()
        srv.start()
        sock = raw_socket("vcan1")
        env = dict(os.environ, PYTHONPATH=PACKAGE_ROOT)
        env.pop("SER2NETWEB_URL", None)
        proc = subprocess.Popen([sys.executable, "-m", "ser2netweb_can", "attach", "lab-can",
                                 "--vcan", "vcan1", "--url", srv.url, "--token", OPERATOR,
                                 "--config", os.devnull + ".none"],
                                stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True,
                                env=env)
        try:
            line = proc.stderr.readline()
            self.assertIn("bus lab-can <-> vcan1", line)
            srv.inject(0x123, b"\x01")
            self.assertEqual(read(sock), (0x123, "classic", 0, 1, b"\x01"))
            write_classic(sock, 0x456, b"\x04")
            until(lambda: srv.sent, what="the frame from vcan1")
            proc.send_signal(signal.SIGINT)
            _out, err = proc.communicate(timeout=30)
            self.assertEqual(proc.returncode, 0, err)
            self.assertIn("to vcan1: 1, from vcan1: 1", err)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            sock.close()
            srv.stop()

    def test_missing_interface(self) -> None:
        if not sys.platform.startswith("linux"):
            skip(self, "SocketCAN is Linux only")
        srv = FakeServer()
        srv.start()
        try:
            from ser2netweb_can import cli
            import io
            err = io.StringIO()
            code = cli.main(["attach", "lab-can", "--vcan", "nosuchcan9", "--url", srv.url,
                             "--token", OPERATOR, "--config", os.devnull + ".none"],
                            io.StringIO(), err)
            self.assertEqual(code, 1)
            self.assertIn("ip link add nosuchcan9 type vcan", err.getvalue())
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
