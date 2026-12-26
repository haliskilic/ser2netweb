"""The parts without a network: frames, cansend/candump syntax, pcapng, fingerprints, the
config file, server URLs, and that every module still parses as Python 3.9."""
from __future__ import annotations

import ast
import glob
import io
import os
import shutil
import struct
import subprocess
import tempfile
import unittest

from support import PACKAGE_ROOT, skip

from ser2netweb_can import candump, pcapng, stream
from ser2netweb_can.config import config_file, load_settings, read_file
from ser2netweb_can.frames import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                                   F_RAW_DLC_SHIFT, F_TX, Frame, Outgoing, outgoing, parse_id)
from ser2netweb_can.rest import parse_url, stream_url
from ser2netweb_can.tls import (TlsOptions, check_peer, fingerprint_of, format_fingerprint,
                                parse_fingerprint)

SERVER_STREAM = os.path.join(PACKAGE_ROOT, "..", "..", "ser2netweb", "can", "stream.py")


class Syntax(unittest.TestCase):
    def test_python_39(self) -> None:
        files = glob.glob(os.path.join(PACKAGE_ROOT, "ser2netweb_can", "*.py"))
        self.assertGreater(len(files), 10)
        for path in files:
            with open(path, encoding="utf-8") as fh:
                ast.parse(fh.read(), path, feature_version=(3, 9))

    def test_stream_is_the_servers(self) -> None:
        if not os.path.exists(SERVER_STREAM):
            skip(self, "not inside the ser2netweb repository: no server copy of stream.py")
        with open(SERVER_STREAM, "rb") as a, open(os.path.join(
                PACKAGE_ROOT, "ser2netweb_can", "stream.py"), "rb") as b:
            self.assertEqual(a.read(), b.read(), "ser2netweb_can/stream.py must be a copy of "
                             "ser2netweb/can/stream.py")


class Frames(unittest.TestCase):
    def test_cansend_syntax(self) -> None:
        f = candump.parse_frame("123#DEADBEEF")
        self.assertEqual((f.can_id, f.data, f.flags, f.length), (0x123, bytes.fromhex("DEADBEEF"),
                                                                  0, 4))
        f = candump.parse_frame("1F334455#11.22.33")
        self.assertEqual(f.can_id, 0x1F334455 | CAN_EFF_FLAG)
        self.assertEqual(f.data, b"\x11\x22\x33")
        self.assertEqual(candump.parse_frame("00000123#").can_id, 0x123 | CAN_EFF_FLAG)
        self.assertEqual(candump.parse_frame("7FF#").length, 0)
        r = candump.parse_frame("123#R")
        self.assertEqual((r.can_id, r.length, r.data), (0x123 | CAN_RTR_FLAG, 0, b""))
        r = candump.parse_frame("123#R4")
        self.assertEqual((r.length, r.data), (4, b""))
        fd = candump.parse_frame("123##1" + "AA" * 12)
        self.assertEqual((fd.flags, fd.length), (F_FD | F_BRS, 12))
        fd = candump.parse_frame("123##0" + "AA" * 9)          # padded to 12, as Linux does
        self.assertEqual((fd.flags, fd.length, fd.data[9:]), (F_FD, 12, b"\0\0\0"))
        # can-utils' raw DLC: 8 data bytes, "_" and the DLC 9..F (sent with the flag bits)
        raw = candump.parse_frame("123#1122334455667788_C")
        self.assertEqual((raw.flags, raw.length, raw.data), (0xC << F_RAW_DLC_SHIFT, 8,
                                                             bytes.fromhex("1122334455667788")))
        self.assertEqual(raw.to_json()["dlc"], 12)
        self.assertNotIn("dlc", candump.parse_frame("123#11").to_json())
        self.assertEqual(candump.parse_frame("18DAF110#00.11.22.33.44.55.66.77_f").flags, 0xF0)
        for bad in ("123", "#11", "800#00", "123#1", "123#ZZ", "123#R9", "123#" + "00" * 9,
                    "20000000#00", "123##", "123##1" + "00" * 65, "123#11223344556677_E",
                    "123#1122334455667788_8", "123#1122334455667788_", "123#1122334455667788_EE",
                    "123##01122334455667788_E"):
            with self.assertRaises(ValueError, msg=bad):
                candump.parse_frame(bad)

    def test_formatting(self) -> None:
        for text in ("123#DEADBEEF", "12345678#00", "123#R", "123#R4", "123##1AABB",
                     "123#", "7FF##0", "123#1122334455667788_C"):
            self.assertEqual(candump.format_frame(candump.parse_frame(text)),
                             text.replace("##1AABB", "##1AABB"), text)
        err = Frame(1, 0, 0, CAN_ERR_FLAG | 0x004, 0, 8, bytes([0, 4, 0, 0, 0, 0, 0, 0]), 0)
        self.assertEqual(candump.format_frame(err), "20000004#0004000000000000")
        esi = Frame(1, 0, 0, 0x123, F_FD | F_ESI, 1, b"\x01", 0)
        self.assertEqual(candump.format_frame(esi), "123##201")
        raw = Frame(1, 0, 0, 0x123, 0xE << 4, 8, bytes(8), 0)
        self.assertEqual(candump.format_frame(raw), "123#0000000000000000_E")
        # a remote request with a raw DLC too, as candump writes it (and the server)
        rtr = Frame(1, 0, 0, 0x123 | CAN_RTR_FLAG, 0xC << 4, 8, b"", 0)
        self.assertEqual(candump.format_frame(rtr), "123#R8_C")
        rtr = Frame(1, 0, 0, 0x7DF | CAN_RTR_FLAG, 0, 8, b"", 0)
        self.assertEqual(candump.format_frame(rtr), "7DF#R8")
        line = candump.format_line(Frame(5, 1_700_000_000_123_456_789, 0, 0x123, F_TX, 1,
                                         b"\x01", 7), "lab can", 1_700_000_000.123456789)
        self.assertEqual(line, "(1700000000.123457) lab_can 123#01 T")
        # an interface name canplayer takes: ASCII, at most 15 characters
        for name, want in (("gearbox-test-bench-3", "gearbox-test-be"),
                           ("\u015fasi-can", "_asi-can"), ("", "can")):
            line = candump.format_line(raw, name, 0.0)
            self.assertEqual(line.split()[1], want)

    def test_python_can_reads_the_log(self) -> None:
        try:
            from can.io.canutils import CanutilsLogReader
        except ImportError:
            skip(self, "python-can is not installed", "SER2NETWEB_OPTIONAL_TESTS")
        frames = [Frame(1, 1_700_000_000_000_000_000, 0, 0x123, 0, 2, b"\x01\x02", 0),
                  Frame(2, 1_700_000_000_500_000_000, 0, 0x18DAF110 | CAN_EFF_FLAG, F_TX, 1,
                        b"\x09", 3),
                  Frame(3, 1_700_000_001_000_000_000, 0, 0x7DF | CAN_RTR_FLAG, 0, 0, b"", 0)]
        text = "".join(candump.format_line(f, "lab", f.ts / 1e9) + "\n" for f in frames)
        with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as fh:
            fh.write(text)
        try:
            msgs = list(CanutilsLogReader(fh.name))
        finally:
            os.remove(fh.name)
        self.assertEqual([m.arbitration_id for m in msgs], [0x123, 0x18DAF110, 0x7DF])
        self.assertEqual([m.is_rx for m in msgs], [True, False, True])
        self.assertTrue(msgs[1].is_extended_id and msgs[2].is_remote_frame)
        self.assertAlmostEqual(msgs[1].timestamp, 1_700_000_000.5, places=5)

    def test_filters(self) -> None:
        self.assertEqual(candump.parse_filter("123:7FF"), (0x123, 0x7FF))
        self.assertEqual(candump.parse_filter("18DAF110:1FFFFFFF"),
                         (0x18DAF110 | CAN_EFF_FLAG, 0x1FFFFFFF))
        self.assertEqual(candump.parse_filter("123x:1FFFFFFF"), (0x123 | CAN_EFF_FLAG, 0x1FFFFFFF))
        self.assertEqual(candump.parse_filter("0:0"), (0, 0))
        for bad in ("123", "xyz:7FF", "123:", "123456789:7FF"):
            with self.assertRaises(ValueError, msg=bad):
                candump.parse_filter(bad)

    def test_outgoing(self) -> None:
        self.assertEqual(outgoing(0x123, b"\x01").can_id, 0x123)
        self.assertEqual(outgoing(0x800).can_id, 0x800 | CAN_EFF_FLAG)
        self.assertEqual(outgoing("18DAF110x").can_id, 0x18DAF110 | CAN_EFF_FLAG)
        self.assertEqual(outgoing(0x10, extended=True).can_id, 0x10 | CAN_EFF_FLAG)
        o = outgoing(0x123, bytes(13), fd=True)
        self.assertEqual((o.length, len(o.data)), (16, 16))
        self.assertEqual(outgoing(0x123, brs=True).flags, F_FD | F_BRS)
        r = outgoing(0x123, remote=True, length=8)
        self.assertEqual((r.can_id, r.length, r.data), (0x123 | CAN_RTR_FLAG, 8, b""))
        raw = outgoing(0x123, bytes(8), dlc=15)
        self.assertEqual((raw.flags, raw.length), (0xF << F_RAW_DLC_SHIFT, 8))
        self.assertEqual(outgoing(0x123, bytes(8), dlc=8).flags, 0)
        for bad in (lambda: outgoing(0x123, bytes(9)), lambda: outgoing(0x123, bytes(65), fd=True),
                    lambda: Outgoing(0x123, bytes(8), 0x5 << F_RAW_DLC_SHIFT).checked(),
                    lambda: Outgoing(0x123, bytes(8), 0x100).checked(),
                    lambda: Outgoing(0x123, b"", F_BRS).checked(),
                    lambda: Outgoing(CAN_ERR_FLAG | 4, bytes(8)).checked(),
                    lambda: Outgoing(0x800, b"").checked(),
                    lambda: outgoing(0x123, remote=True, fd=True),
                    lambda: Outgoing(0x123, b"\x01\x02", 0, 1).checked()):
            with self.assertRaises(ValueError):
                bad()

    def test_json(self) -> None:
        for f in (Frame(9, 1_700_000_000_000_000_001, 5, 0x18DAF110 | CAN_EFF_FLAG, F_FD | F_BRS,
                        12, bytes(range(12)), 3),
                  Frame(10, 2, 0, 0x7DF | CAN_RTR_FLAG, 0, 4, b"", 0),
                  Frame(11, 3, 0, CAN_ERR_FLAG | 0x20, 0, 8, bytes(8), 0),
                  Frame(12, 4, 0, 0x123, 0xD << F_RAW_DLC_SHIFT, 8, bytes(8), 0)):
            j = f.to_json()
            self.assertIsInstance(j["ts"], str)
            self.assertEqual(Frame.from_json(j), f)
        self.assertEqual([Frame.from_json(x).to_json()["dlc"] for x in (
            {"id": "123", "len": 8, "dlc": 13, "data": "00" * 8},
            {"id": "123", "len": 12, "fd": True, "dlc": 9, "data": "00" * 12},
            {"id": "123", "len": 3, "data": "000000"})], [13, 9, 3])
        self.assertEqual(parse_id("0x7df"), 0x7DF)

    def test_remote_request_through_the_stream(self) -> None:
        wire = stream.WireFrame(1, 2, 3, 0x123 | CAN_RTR_FLAG, 0, 5, 0, b"")
        back = stream.decode_frames(stream.encode_frames([wire])[0])
        self.assertEqual(back[0].data, bytes(5))
        self.assertEqual(Frame.from_wire(back[0]).data, b"")
        req = stream.WireRequest(1, 0x123 | CAN_RTR_FLAG, 0, 3, 0, 0, b"")
        self.assertEqual(stream.decode_send(stream.encode_send([req]))[0].length, 3)

    def test_origin_past_16_bits(self) -> None:
        # a long-running bus opens a session for every REST call: its ids pass 32767, and an
        # echo must still name the session that sent it (-1: another program of the
        # server's computer)
        origins = [0, -1, 32767, 32768, 40000, 2**31 - 1]
        wires = [stream.WireFrame(i + 1, 2, 3, 0x123, F_TX, 1, origin, b"\x01")
                 for i, origin in enumerate(origins)]
        back = stream.decode_frames(stream.encode_frames(wires)[0])
        self.assertEqual([w.origin for w in back], origins)
        self.assertEqual([Frame.from_wire(w).origin for w in back], origins)


class Pcapng(unittest.TestCase):
    FRAMES = [Frame(1, 1_700_000_000_123_456_789, 0, 0x123, 0, 2, b"\x01\x02", 0),
              Frame(2, 1_700_000_000_223_456_789, 0, 0x18DAF110 | CAN_EFF_FLAG, F_FD | F_BRS, 12,
                    bytes(range(12)), 0),
              Frame(4, 1_700_000_000_323_456_789, 0, CAN_ERR_FLAG | 0x004, 0, 8,
                    bytes([0, 0x10, 0, 0, 0, 0, 0, 0x80]), 0),
              Frame(5, 1_700_000_000_423_456_789, 0, 0x7DF | CAN_RTR_FLAG, F_TX, 3, b"", 2)]

    def write(self) -> bytes:
        out = io.BytesIO()
        w = pcapng.PcapngWriter(out, "lab-can", "a test")
        w.header()
        for i, f in enumerate(self.FRAMES):
            w.frame(f, dropped_before=1 if i == 2 else 0)
        w.end()
        return out.getvalue()

    def test_blocks(self) -> None:
        blocks = pcapng.read_blocks(self.write())
        kinds = [k for k, _b in blocks]
        self.assertEqual(kinds, [pcapng.SHB, pcapng.IDB] + [pcapng.EPB] * 4 + [pcapng.ISB])
        magic, major, minor = struct.unpack_from("<IHH", blocks[0][1])
        self.assertEqual((magic, major, minor), (0x1A2B3C4D, 1, 0))
        link, _r, snap = struct.unpack_from("<HHI", blocks[1][1])
        self.assertEqual(link, 227)
        opts = pcapng.read_options(blocks[1][1][8:])
        self.assertEqual(opts[pcapng.IF_TSRESOL], [b"\x09"])
        self.assertEqual(opts[pcapng.IF_NAME], [b"lab-can"])
        packets = []
        for _k, body in blocks[2:6]:
            iface, hi, lo, cap, orig = struct.unpack_from("<IIIII", body)
            packets.append(((hi << 32) | lo, body[20:20 + cap], pcapng.read_options(
                body[20 + cap + (-cap) % 4:])))
        self.assertEqual([p[0] for p in packets], [f.ts for f in self.FRAMES])
        classic = packets[0][1]
        self.assertEqual(len(classic), 16)
        self.assertEqual(classic[:8], bytes.fromhex("00000123") + bytes([2, 0, 0, 0]))
        fd = packets[1][1]
        self.assertEqual(len(fd), 72)
        self.assertEqual(struct.unpack(">I", fd[:4])[0], 0x18DAF110 | CAN_EFF_FLAG)
        self.assertEqual(fd[4:6], bytes([12, pcapng.CANFD_FDF | pcapng.CANFD_BRS]))
        self.assertEqual(fd[8:20], bytes(range(12)))
        self.assertEqual(struct.unpack(">I", packets[2][1][:4])[0], CAN_ERR_FLAG | 4)
        self.assertEqual(packets[2][2][pcapng.EPB_DROPCOUNT], [struct.pack("<Q", 1)])
        self.assertEqual(packets[3][2][pcapng.EPB_FLAGS], [struct.pack("<I", 2)])  # outbound
        isb = pcapng.read_options(blocks[6][1][12:])
        self.assertEqual(isb[pcapng.ISB_IFDROP], [struct.pack("<Q", 1)])
        self.assertEqual(isb[pcapng.ISB_IFRECV], [struct.pack("<Q", 5)])

    def test_tshark_reads_it(self) -> None:
        tshark = shutil.which("tshark")
        if not tshark:
            skip(self, "tshark is not installed (the pcapng layout is checked by hand above)")
        with tempfile.NamedTemporaryFile(suffix=".pcapng", delete=False) as fh:
            fh.write(self.write())
        try:
            out = subprocess.run([tshark, "-r", fh.name, "-T", "fields", "-e", "can.id",
                                  "-e", "can.flags.xtd", "-e", "can.flags.rtr"],
                                 capture_output=True, text=True, timeout=60, check=False)
        finally:
            os.remove(fh.name)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("0x123", out.stdout.replace("0x00000123", "0x123"))


class Tls(unittest.TestCase):
    def test_fingerprints(self) -> None:
        digest = fingerprint_of(b"certificate")
        text = format_fingerprint(digest)
        for form in (text, text.replace(":", ""), "sha256:" + text.lower(),
                     "SHA256 Fingerprint=" + text):
            self.assertEqual(parse_fingerprint(form), digest)
        for bad in ("", "AB:CD", "zz" * 32):
            with self.assertRaises(ValueError):
                parse_fingerprint(bad)
        check_peer(b"certificate", digest)
        from ser2netweb_can.errors import TlsError
        with self.assertRaises(TlsError) as e:
            check_peer(b"another", digest)
        self.assertIn(format_fingerprint(fingerprint_of(b"another")), str(e.exception))
        with self.assertRaises(TlsError):
            check_peer(None, digest)


class Config(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.mkdtemp(prefix="s2ncan_cfg_")
        self.path = os.path.join(self.dir, "ser2netweb-can.ini")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("[default]\nurl = https://file:8000\ntoken = file-token\nbus = lab\n"
                     "[rig2]\nurl = https://rig2:8000\ntoken = rig2-token\n")
        os.chmod(self.path, 0o600)

    def tearDown(self) -> None:
        shutil.rmtree(self.dir)

    def test_order(self) -> None:
        env = {"SER2NETWEB_URL": "http://env:1", "SER2NETWEB_TOKEN": "env-token"}
        s = load_settings(path=self.path, env=env)
        self.assertEqual((s.url, s.token, s.bus, s.source),
                         ("http://env:1", "env-token", "lab", "SER2NETWEB_URL"))
        s = load_settings(url="http://arg:2", path=self.path, env=env)
        self.assertEqual((s.url, s.token, s.source), ("http://arg:2", "env-token",
                                                      "the arguments"))
        s = load_settings(path=self.path, env={})
        self.assertEqual((s.url, s.token, s.source), ("https://file:8000", "file-token",
                                                      self.path))
        s = load_settings(profile="rig2", path=self.path, env=env)   # a named profile wins
        self.assertEqual((s.url, s.token, s.bus), ("https://rig2:8000", "rig2-token", None))
        with self.assertRaises(ValueError):
            load_settings(profile="nope", path=self.path, env={})
        self.assertEqual(read_file(os.path.join(self.dir, "missing.ini")), {})
        s = load_settings(path=os.path.join(self.dir, "missing.ini"),
                          env={"SER2NETWEB_FINGERPRINT": "AB" * 32})
        self.assertEqual((s.url, s.fingerprint), ("", "AB" * 32))
        self.assertEqual(s.tls().fingerprint, "AB" * 32)

    def test_values_are_stripped_wherever_they_come_from(self) -> None:
        s = load_settings(path=os.path.join(self.dir, "missing.ini"), url=" http://arg:2\n",
                          env={"SER2NETWEB_TOKEN": "s2n_x\r\n"})
        self.assertEqual((s.url, s.token), ("http://arg:2", "s2n_x"))
        s = load_settings(path=self.path, env={"SER2NETWEB_TOKEN": " \n"})
        self.assertEqual(s.token, "file-token")

    def test_file_with_a_byte_order_mark(self) -> None:
        with open(self.path, encoding="utf-8") as fh:
            text = fh.read()
        with open(self.path, "w", encoding="utf-8-sig") as fh:
            fh.write(text)
        self.assertEqual(load_settings(path=self.path, env={}).token, "file-token")

    def test_ca_file_that_is_none(self) -> None:
        missing = os.path.join(self.dir, "none.pem")
        for path in (missing, self.path):
            with self.assertRaises(ValueError) as e:
                TlsOptions(ca_file=path).context()
            self.assertIn(path, str(e.exception))

    def test_paths(self) -> None:
        self.assertEqual(config_file({"APPDATA": r"C:\Users\x\AppData\Roaming"}, "win32"),
                         os.path.join(r"C:\Users\x\AppData\Roaming", "ser2netweb-can.ini"))
        self.assertEqual(config_file({"XDG_CONFIG_HOME": "/cfg"}, "linux"),
                         os.path.join("/cfg", "ser2netweb-can.ini"))

    def test_broken_file(self) -> None:
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("url = no section\n")
        with self.assertRaises(ValueError):
            load_settings(path=self.path, env={})


class Urls(unittest.TestCase):
    def test_forms(self) -> None:
        self.assertEqual(parse_url("http://lab:8000").base, "http://lab:8000")
        self.assertEqual(parse_url("https://lab").base, "https://lab:443")
        self.assertEqual(parse_url("https://h/s2n/").prefix, "/s2n")
        self.assertEqual(parse_url("http://h:1/s2n/api/v1/can").prefix, "/s2n")
        self.assertEqual(parse_url("wss://h:9").secure, True)
        self.assertEqual(parse_url("http://[::1]:8000").base, "http://[::1]:8000")
        self.assertEqual(stream_url("https://h:9/p", "b 1"),
                         "wss://h:9/p/api/v1/can/buses/b%201/stream")
        for bad in ("", "lab:8000", "ftp://x", "http://h:99999"):
            with self.assertRaises(ValueError, msg=bad):
                parse_url(bad)


if __name__ == "__main__":
    unittest.main()
