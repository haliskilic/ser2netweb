"""The vcan bridge (Linux): a remote bus of the fake server mirrored onto vcan0 both ways,
CAN FD, remote requests, error frames injected into vcan0, no echo loop, the gaps between
locally written frames carried to the server, and `ser2netweb-can attach --vcan` as a
command. Needs vcan0 and vcan1 with the CAN FD MTU (the test network namespace has them);
skips without, unless SER2NETWEB_VCAN_TESTS=1."""
from __future__ import annotations

import os
import signal
import socket
import struct
import subprocess
import sys
import time
import unittest
from typing import Any, List, Optional

from fakeserver import ADMIN, OPERATOR, FakeServer
from support import PACKAGE_ROOT, skip, until

from ser2netweb_can import SyncCanClient, outgoing
from ser2netweb_can.bridge import Bridge, BridgeError
from ser2netweb_can.bridge_vcan import CAN_RAW_ERR_FILTER, CAN_RAW_FD_FRAMES, SOL_CAN_RAW, VcanPort
from ser2netweb_can.frames import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_ERR_MASK, CAN_RTR_FLAG, F_BRS,
                                   F_FD, F_TX)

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
        self.bridge.max_gap_us = 30_000_000
        for i in range(3):
            write_classic(self.sock, 0x100 + i, b"")
            time.sleep(0.03)
        until(lambda: len(self.srv.sent) == 3, what="three frames")
        gaps = [r.gap_us for _s, _u, r in self.srv.sent]
        self.assertEqual(gaps[0], 0)
        for g in gaps[1:]:
            self.assertTrue(25_000 <= g < 30_000_000, gaps)
        self.bridge.max_gap_us = 1                    # gaps above the limit are not carried
        write_classic(self.sock, 0x200, b"")
        until(lambda: len(self.srv.sent) == 4, what="the fourth frame")
        self.assertEqual(self.srv.sent[3][2].gap_us, 0)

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
