"""The command ser2netweb-can against the fake server: every command, where the URL and the
token come from, the exit status, and the pcapng it writes. Binds 127.0.0.1 only."""
from __future__ import annotations

import errno
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from typing import Any, List, Tuple
from unittest import mock

from fakeserver import OPERATOR, VIEWER, FakeServer
from support import until

from ser2netweb_can import cli, pcapng
from ser2netweb_can.frames import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_FD


class Out(io.TextIOWrapper):
    """A text stream with a binary buffer (sys.stdout's shape), never a terminal."""

    def __init__(self) -> None:
        self.raw_bytes = io.BytesIO()
        super().__init__(self.raw_bytes, encoding="utf-8", write_through=True)

    def text(self) -> str:
        """What was written, with "\n" for a line end (Windows writes os.linesep)."""
        self.flush()
        return self.raw_bytes.getvalue().decode("utf-8", "replace").replace("\r\n", "\n")

    def data(self) -> bytes:
        self.flush()
        return self.raw_bytes.getvalue()


class Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = FakeServer(fd=True)
        self.srv.start()
        self.dir = tempfile.mkdtemp(prefix="s2ncan_cli_")
        self.cfg = os.path.join(self.dir, "none.ini")
        self.saved = {k: os.environ.pop(k, None) for k in ("SER2NETWEB_URL", "SER2NETWEB_TOKEN")}

    def tearDown(self) -> None:
        self.srv.stop()
        shutil.rmtree(self.dir)
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def run_cli(self, *argv: str, token: str = OPERATOR, url: bool = True) -> Tuple[int, str, str]:
        out, err = Out(), io.StringIO()
        args = ["--config", self.cfg]
        if url:
            args += ["--url", self.srv.url]
        if token:
            args += ["--token", token]
        code = cli.main([*args, *argv], out, err)
        self.last_out = out
        return code, out.text(), err.getvalue()

    def in_thread(self, *argv: str) -> Tuple[threading.Thread, List[Any]]:
        box: List[Any] = []
        t = threading.Thread(target=lambda: box.append(self.run_cli(*argv)), daemon=True)
        t.start()
        return t, box

    def test_buses_and_status(self) -> None:
        code, out, _e = self.run_cli("buses")
        self.assertEqual(code, 0)
        lines = out.splitlines()
        self.assertTrue(lines[0].startswith("ID"))
        self.assertIn("lab-can", lines[1])
        self.assertIn("500k/2M FD", lines[1])
        code, out, _e = self.run_cli("buses", "--json")
        self.assertEqual(json.loads(out)[0]["id"], self.srv.bus_id)
        code, out, _e = self.run_cli("status", "lab-can")
        self.assertEqual(code, 0)
        self.assertIn("lab-can (b0c4a9e1f2d3): running", out)
        self.assertIn("error-active", out)
        self.assertIn("500000 bit/s, CAN FD 2000000 bit/s, takes part in the bus", out)
        code, out, _e = self.run_cli("status", "lab-can", "--json")
        self.assertEqual(json.loads(out)["link"]["state"], "error-active")
        # counters the adapter does not tell, a frame nobody acknowledges
        snap = self.srv.snapshot
        self.srv.snapshot = lambda: {**snap(), "link": {"state": "error-passive", "up": True,
                                                       "tec": None, "rec": None},
                                     "tx": {"enabled": True, "queued": 0, "in_flight": 1,
                                            "stuck": True, "window": 4,
                                            "stuck_since": time.time() - 3,
                                            "stuck_frame": {"id": "123", "data": "1122",
                                                            "fd": False}}}
        try:
            code, out, _e = self.run_cli("status", "lab-can")
        finally:
            self.srv.snapshot = snap
        self.assertIn("TEC -  REC -", out)
        self.assertIn("STUCK: 123#1122 has waited for an acknowledgement for 3.", out)

    def test_options_after_the_command_and_config_file(self) -> None:
        with open(self.cfg, "w", encoding="utf-8") as fh:
            fh.write(f"[default]\nurl = {self.srv.url}\ntoken = {OPERATOR}\nbus = lab-can\n")
        os.chmod(self.cfg, 0o600)
        out, err = Out(), io.StringIO()
        self.assertEqual(cli.main(["status", "--config", self.cfg], out, err), 0, err.getvalue())
        self.assertIn("running", out.text())
        os.environ["SER2NETWEB_TOKEN"] = "wrong"      # the environment beats [default]
        out, err = Out(), io.StringIO()
        self.assertEqual(cli.main(["status", "--config", self.cfg], out, err), 3)
        self.assertIn("401", err.getvalue())

    def test_usage_errors(self) -> None:
        code, _o, err = self.run_cli("status", "lab-can", url=False)
        self.assertEqual(code, 2)
        self.assertIn("SER2NETWEB_URL", err)
        self.assertEqual(self.run_cli("send", "lab-can", "123#XYZ")[0], 2)
        self.assertEqual(self.run_cli("dump", "lab-can", "--filter", "nope")[0], 2)
        self.assertEqual(self.run_cli("set", "lab-can")[0], 2)
        code, _o, err = self.run_cli("status", "nope")
        self.assertEqual(code, 3)
        self.assertIn("no CAN bus 'nope'", err)
        self.assertEqual(self.run_cli("status", "lab-can", token="")[0], 3)
        self.assertEqual(cli.main(["--version"], Out(), io.StringIO()), 0)

    def test_dump_candump_and_json(self) -> None:
        t, box = self.in_thread("dump", "lab-can", "--count", "5", "--filter", "100:700",
                                "--filter", "18DAF110:1FFFFFFF")
        until(lambda: any(op == "subscribe" for _s, op, _d in self.srv.controls),
              what="the subscription")
        self.srv.inject(0x123, b"\xDE\xAD")
        self.srv.inject(0x223, b"\x00")                      # filtered out
        self.srv.inject(0x18DAF110 | CAN_EFF_FLAG, bytes(12), F_FD | 0x02)
        self.srv.inject(0x1FF | CAN_RTR_FLAG, b"", 0, 0, 2)
        self.srv.lose(3)
        self.srv.inject(CAN_ERR_FLAG | 0x004, bytes([0, 4, 0, 0, 0, 0, 0, 0]))
        self.srv.inject(0x123, bytes(range(8)), 0xE << 4)     # a DLC of 14 (cc-len8-dlc)
        t.join(20)
        code, out, err = box[0]
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(len(lines), 5, out)
        self.assertRegex(lines[0], r"^\(\d+\.\d{6}\) lab-can 123#DEAD R$")
        self.assertTrue(lines[1].endswith(" lab-can 18DAF110##1" + "00" * 12 + " R"), lines[1])
        self.assertTrue(lines[2].endswith(" 1FF#R2 R"), lines[2])
        self.assertTrue(lines[3].endswith(" 20000004#0004000000000000 R"), lines[3])
        self.assertTrue(lines[4].endswith(" 123#0001020304050607_E R"), lines[4])
        self.assertIn("# lost 3 frame(s) (server)", err)
        sub = [d for _s, op, d in self.srv.controls if op == "subscribe"][0]
        self.assertEqual(sub["filters"], [[0x100, 0x700], [0x18DAF110 | CAN_EFF_FLAG, 0x1FFFFFFF]])

        self.srv.controls.clear()
        t, box = self.in_thread("dump", "lab-can", "--format", "json", "--count", "1",
                                "--no-errors", "--clock", "local")
        until(lambda: any(op == "subscribe" for _s, op, _d in self.srv.controls),
              what="the subscription")
        self.srv.inject(CAN_ERR_FLAG | 0x004, bytes(8))        # --no-errors
        self.srv.inject(0x321, bytes(8), 0x9 << 4)
        t.join(20)
        code, out, err = box[0]
        self.assertEqual(code, 0, err)
        frame = json.loads(out.splitlines()[-1])
        self.assertEqual((frame["id"], frame["data"], frame["err"], frame["len"], frame["dlc"]),
                         ("321", "00" * 8, False, 8, 9))

    def test_dump_after(self) -> None:
        for i in range(3):
            self.srv.inject(0x10 + i, b"")
        code, out, err = self.run_cli("dump", "lab-can", "--after", "1", "--count", "2")
        self.assertEqual(code, 0, err)
        self.assertEqual([ln.split()[2] for ln in out.splitlines()], ["011#", "012#"])

    def test_dump_after_says_what_the_server_no_longer_has(self) -> None:
        srv = FakeServer(replay_max=5)
        srv.start()
        try:
            for i in range(10):
                srv.inject(0x10 + i, b"")
            out, err = Out(), io.StringIO()
            code = cli.main(["--config", self.cfg, "--url", srv.url, "--token", OPERATOR,
                             "dump", "lab-can", "--after", "0", "--count", "5"], out, err)
            self.assertEqual(code, 0, err.getvalue())
            self.assertEqual([ln.split()[2] for ln in out.text().splitlines()],
                             ["015#", "016#", "017#", "018#", "019#"])
            self.assertIn("# the server no longer had 5 frame(s) after #0\n", err.getvalue())
        finally:
            srv.stop()

    def test_dump_and_pcap_cut_short_by_the_server(self) -> None:
        # the token revoked (4002), the bus deleted (4004, then 404): not done, and the
        # server can't be used: exit status 3, never 0
        path = os.path.join(self.dir, "y.pcapng")
        for argv in (("dump", "lab-can", "--count", "100"),
                     ("pcap", "lab-can", "--count", "100", "-o", path)):
            self.srv.controls.clear()
            t, box = self.in_thread(*argv)
            until(lambda: any(op == "subscribe" for _s, op, _d in self.srv.controls),
                  what="the subscription")
            self.srv.inject(0x123, b"\x01")
            self.srv.kick(code=4002)
            t.join(20)
            code, _out, err = box[0]
            self.assertEqual(code, 3, err)
            self.assertIn("the stream ended after 1 frame(s)", err)
        self.srv.controls.clear()
        t, box = self.in_thread("dump", "lab-can")
        until(lambda: any(op == "subscribe" for _s, op, _d in self.srv.controls),
              what="the subscription")
        self.srv.bus_id = "deleted00000"
        self.srv.kick(code=4004)
        t.join(20)
        code, _out, err = box[0]
        self.assertEqual(code, 3, err)
        self.assertIn("no CAN bus", err)

    def test_dump_interface_name(self) -> None:
        self.srv.name = "gearbox-test-bench-3"
        self.srv.inject(0x10, b"")
        for argv, want in (((), "gearbox-test-be"), (("--interface", "can0"), "can0")):
            code, out, err = self.run_cli("dump", self.srv.bus_id, "--after", "0", "--count",
                                          "1", *argv)
            self.assertEqual((code, out.split()[1]), (0, want), err)

    def test_names_the_terminals_code_page_lacks(self) -> None:
        self.srv.name = "\u015fasi-can"
        self.srv.inject(0x10, b"")
        raw = io.BytesIO()
        args = ["--config", self.cfg, "--url", self.srv.url, "--token", OPERATOR]
        with mock.patch.object(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252")):
            self.assertEqual(cli.main([*args, "buses"]), 0)
            self.assertEqual(cli.main([*args, "dump", "--after", "0", "--count", "1",
                                       self.srv.name]), 0)
            sys.stdout.flush()
            text = raw.getvalue().decode("cp1252")
        self.assertIn("\\u015fasi-can", text)
        self.assertIn(" _asi-can 010#", text)

    def test_control_characters_of_others_are_written_out(self) -> None:
        self.srv.locks = [{"kinds": ["tx"], "user": "op", "until": time.time() + 60,
                           "note": "x\x1b]0;title\x07\x1b[2J"}]
        code, out, _e = self.run_cli("status", "lab-can")
        self.assertEqual(code, 0)
        self.assertIn("x\\x1b]0;title\\x07\\x1b[2J", out)
        self.assertNotIn("\x1b", out)

    def test_unlock_says_what_stays_locked(self) -> None:
        code, out, _e = self.run_cli("unlock", "lab-can")
        self.assertEqual((code, out), (0, "lab-can: was not locked\n"))
        self.srv.locks = [{"kinds": ["tx", "config"], "user": "op", "until": time.time() + 60,
                           "note": ""}]
        code, out, _e = self.run_cli("unlock", "lab-can")
        self.assertEqual((code, out), (1, "lab-can: still locked (tx, config) by op\n"))

    def test_errors_of_files_are_one_line(self) -> None:
        missing = os.path.join(self.dir, "no", "x.pcapng")
        code, _o, err = self.run_cli("pcap", "lab-can", "-o", missing)
        self.assertEqual((code, len(err.splitlines())), (1, 1), err)
        code, _o, err = self.run_cli("--ca-file", missing, "--url", "https://127.0.0.1:1",
                                     "status", "lab-can", url=False)
        self.assertEqual((code, len(err.splitlines())), (2, 1), err)
        self.assertIn("the CA file", err)

    def test_a_reader_that_is_gone(self) -> None:
        # (Windows: writing to a closed pipe fails with EINVAL)
        class Gone(Out):
            def write(self, _text: str) -> int:
                raise OSError(errno.EINVAL, "Invalid argument")

        err = io.StringIO()
        with mock.patch.object(cli.os, "dup2"):
            code = cli.main(["--config", self.cfg, "--url", self.srv.url, "--token", OPERATOR,
                             "buses"], Gone(), err)
        self.assertEqual((code, err.getvalue()), (0, ""))

    def test_pcap_keeps_the_file_when_the_bus_cannot_be_read(self) -> None:
        path = os.path.join(self.dir, "kept.pcapng")
        with open(path, "wb") as fh:
            fh.write(b"an earlier capture")
        self.assertEqual(self.run_cli("pcap", "nope", "-o", path)[0], 3)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"an earlier capture")

    def test_send_more_frames_than_the_server_keeps_waiting(self) -> None:
        srv = FakeServer(pace=True, tx_ms=0.2)
        srv.session_queue = 40
        srv.start()
        try:
            out, err = Out(), io.StringIO()
            code = cli.main(["--config", self.cfg, "--url", srv.url, "--token", OPERATOR, "send",
                             "lab-can", "100#01", "--repeat", "300", "--gap", "1"], out, err)
            lines = out.text().splitlines()
            self.assertEqual((code, len(lines)), (0, 300), lines[-1:])
        finally:
            srv.stop()

    def test_send_gives_up_when_nothing_goes_out(self) -> None:
        self.srv.tx_silent = True
        code, out, _e = self.run_cli("send", "lab-can", "100#01", "--repeat", "502",
                                     "--timeout", "0.3")
        self.assertEqual(code, 1)
        self.assertEqual((out.count("NOT CONFIRMED"), out.count("NOT SENT: not-tried")),
                         (500, 2))

    def test_send_with_gaps_longer_than_the_max_age(self) -> None:
        # 12 frames 100 ms apart take 1.1 s; the bus gives a frame 500 ms: each one's max
        # age counts its gaps in, and the command waits for them past --timeout
        srv = FakeServer(pace=True)
        srv.max_age_ms = 500
        srv.start()
        try:
            out, err = Out(), io.StringIO()
            code = cli.main(["--config", self.cfg, "--url", srv.url, "--token", OPERATOR,
                             "send", "lab-can", "100#01", "--repeat", "12", "--gap", "100",
                             "--timeout", "0.5"], out, err)
            self.assertEqual(code, 0, out.text() + err.getvalue())
            lines = out.text().splitlines()
            self.assertEqual(len(lines), 12)
            self.assertTrue(all(" sent (#" in ln for ln in lines), lines)
            ages = [r.max_age_ms for _s, _u, r in srv.sent]
            self.assertEqual(ages[0], 0)              # (no gap before it: the bus's own)
            for i, age in enumerate(ages[1:], 1):
                self.assertGreaterEqual(age, 500 + i * 100, ages)
        finally:
            srv.stop()

    def test_send(self) -> None:
        code, out, err = self.run_cli("send", "lab-can", "123#DEADBEEF", "18DAF110#0102",
                                      "123##1AABB", "7DF#R8", "--repeat", "2", "--gap", "5")
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(len(lines), 8)
        self.assertRegex(lines[0], r"^123#DEADBEEF  sent \(#\d+\)$")
        sent = [r for _s, _u, r in self.srv.sent]
        self.assertEqual([r.gap_us for r in sent[:3]], [0, 5000, 5000])
        self.assertEqual(sent[2].flags, 3)
        self.assertEqual((sent[3].can_id, sent[3].length), (0x7DF | CAN_RTR_FLAG, 8))
        sub = [d for _s, op, d in self.srv.controls if op == "subscribe"][0]
        self.assertEqual(sub["errors"], False)                # (send wants no frames)
        code, out, _e = self.run_cli("send", "lab-can", "123#00", token=VIEWER)
        self.assertEqual(code, 1)
        self.assertIn("NOT SENT: not-allowed", out)
        # can-utils' raw DLC: refused unless the bus runs cc-len8-dlc, then sent as such
        code, out, _e = self.run_cli("send", "lab-can", "123#1122334455667788_C")
        self.assertEqual(code, 1)
        self.assertIn("123#1122334455667788_C  NOT SENT: raw-dlc-off", out)
        self.srv.settings["cc_len8_dlc"] = True
        code, out, err = self.run_cli("send", "lab-can", "123#1122334455667788_C")
        self.assertEqual(code, 0, err)
        self.assertRegex(out, r"^123#1122334455667788_C  sent \(#\d+\)\n$")
        r = self.srv.sent[-1][2]
        self.assertEqual((r.flags, r.length, r.data), (0xC << 4, 8,
                                                       bytes.fromhex("1122334455667788")))
        self.assertEqual(self.run_cli("send", "lab-can", "123#11_C")[0], 2)

    def test_pcap(self) -> None:
        path = os.path.join(self.dir, "x.pcapng")
        t, box = self.in_thread("pcap", "lab-can", "-o", path, "--count", "2")
        until(lambda: any(op == "subscribe" for _s, op, _d in self.srv.controls),
              what="the subscription")
        self.srv.inject(0x123, b"\x01\x02")
        self.srv.lose(2)
        self.srv.inject(0x18DAF110 | CAN_EFF_FLAG, bytes(range(12)), F_FD)
        t.join(20)
        self.assertEqual(box[0][0], 0, box[0][2])
        with open(path, "rb") as fh:
            blocks = pcapng.read_blocks(fh.read())
        self.assertEqual([k for k, _b in blocks],
                         [pcapng.SHB, pcapng.IDB, pcapng.EPB, pcapng.EPB, pcapng.ISB])
        second = blocks[3][1]
        cap = struct.unpack_from("<I", second, 12)[0]
        self.assertEqual(cap, 72)
        opts = pcapng.read_options(second[20 + cap:])
        self.assertEqual(opts[pcapng.EPB_DROPCOUNT], [struct.pack("<Q", 2)])
        # standard output: binary, through sys.stdout's buffer
        self.srv.controls.clear()
        t, box = self.in_thread("pcap", "lab-can", "--count", "1")
        until(lambda: any(op == "subscribe" for _s, op, _d in self.srv.controls),
              what="the subscription")
        self.srv.inject(0x7, b"\x07")
        t.join(20)
        code, _out, err = box[0]
        self.assertEqual(code, 0, err)
        blocks = pcapng.read_blocks(self.last_out.data())
        self.assertEqual([k for k, _b in blocks],
                         [pcapng.SHB, pcapng.IDB, pcapng.EPB, pcapng.ISB])

    def test_set_lock_unlock(self) -> None:
        code, out, err = self.run_cli("set", "lab-can", "--bitrate", "250000", "--no-fd",
                                      "--listen-only")
        self.assertEqual(code, 0, err)
        self.assertIn("250000 bit/s, listen only", out)
        put = [b for m, p, _h, b in self.srv.requests if m == "PUT"][0]
        self.assertEqual((put["bitrate"], put["fd"], put["listen_only"], put["restart_ms"]),
                         (250000, False, True, 100))
        self.srv.operators_may_configure = False
        code, _o, err = self.run_cli("set", "lab-can", "--normal")
        self.assertEqual(code, 3)
        self.assertIn("403", err)
        code, out, err = self.run_cli("lock", "lab-can", "--minutes", "30", "--note", "flash",
                                      "--kind", "tx")
        self.assertEqual(code, 0, err)
        until = time.strftime("%H:%M", time.localtime(self.srv.locks[0]["until"]))
        self.assertIn(f"locked (tx) until {until}\n", out)
        self.assertEqual(self.srv.locks[0]["note"], "flash")
        self.assertEqual(self.srv.locks[0]["kinds"], ["tx"])
        code, out, _e = self.run_cli("unlock", "lab-can")
        self.assertEqual(code, 0)
        self.assertEqual(self.srv.locks, [])
        self.assertEqual(self.run_cli("lock", "lab-can", "--minutes", "0")[0], 2)

    def test_set_modes_for_driver_tests(self) -> None:
        def put() -> Any:
            return [b for m, _p, _h, b in self.srv.requests if m == "PUT"][-1]
        code, out, err = self.run_cli("set", "lab-can", "--fd-non-iso", "--cc-len8-dlc",
                                      "--triple-sampling", "--loopback", "--presume-ack",
                                      "--tdc-mode", "manual", "--tdcv", "4", "--tdco", "10",
                                      "--tdcf", "2")
        self.assertEqual(code, 0, err)
        body = put()
        self.assertEqual({k: body[k] for k in ("fd_non_iso", "cc_len8_dlc", "triple_sampling",
                                               "loopback", "presume_ack", "tdc_mode", "tdcv",
                                               "tdco", "tdcf")},
                         {"fd_non_iso": True, "cc_len8_dlc": True, "triple_sampling": True,
                          "loopback": True, "presume_ack": True, "tdc_mode": "manual",
                          "tdcv": 4, "tdco": 10, "tdcf": 2})
        self.assertIn("CAN FD 2000000 bit/s non-ISO, takes part in the bus, cc-len8-dlc, "
                      "loopback, presume-ack, triple sampling, TDC manual (tdcv 4, tdco 10, "
                      "tdcf 2)", out)
        # auto: tdcv is the controller's (0); default: TDC left to the driver, no values
        code, _o, err = self.run_cli("set", "lab-can", "--tdc-mode", "auto", "--tdco", "12")
        self.assertEqual(code, 0, err)
        self.assertEqual((put()["tdc_mode"], put()["tdcv"], put()["tdco"], put()["tdcf"]),
                         ("auto", 0, 12, 2))
        code, _o, err = self.run_cli("set", "lab-can", "--tdc-mode", "default")
        self.assertEqual(code, 0, err)
        self.assertEqual((put()["tdc_mode"], put()["tdco"], put()["tdcf"]), ("", 0, 0))
        code, _o, err = self.run_cli("set", "lab-can", "--iso", "--no-cc-len8-dlc",
                                     "--no-triple-sampling", "--no-loopback",
                                     "--no-presume-ack", "--tdc-mode", "off")
        self.assertEqual(code, 0, err)
        body = put()
        self.assertFalse(any(body[k] for k in ("fd_non_iso", "cc_len8_dlc", "triple_sampling",
                                               "loopback", "presume_ack")), body)
        self.assertEqual(body["tdc_mode"], "off")
        # CAN FD off: non-ISO and TDC back to not asked for, the rest stays
        self.run_cli("set", "lab-can", "--fd-non-iso", "--cc-len8-dlc", "--tdc-mode", "auto",
                     "--tdco", "9")
        code, out, err = self.run_cli("set", "lab-can", "--no-fd")
        self.assertEqual(code, 0, err)
        body = put()
        self.assertEqual((body["fd"], body["fd_non_iso"], body["tdc_mode"], body["tdco"],
                          body["cc_len8_dlc"]), (False, False, "", 0, True))
        self.assertIn("500000 bit/s, takes part in the bus, cc-len8-dlc\n", out)
        for wrong in (("--tdc-mode", "on"), ("--tdco", "128"), ("--iso", "--fd-non-iso")):
            self.assertEqual(self.run_cli("set", "lab-can", *wrong)[0], 2, wrong)
        # a mode the adapter lacks: refused with its reason, the bus keeps its settings
        self.srv.unsupported["loopback"] = "The Kvaser adapter can't do loopback mode."
        code, out, _e = self.run_cli("set", "lab-can", "--loopback")
        self.assertEqual(code, 1)
        self.assertIn("  not applied: The Kvaser adapter can't do loopback mode.\n", out)
        self.assertFalse(self.srv.settings["loopback"])

    def test_attach_to_an_empty_name(self) -> None:
        for name in ("", "  "):
            code, _o, err = self.run_cli("attach", "lab-can", "--vcan", name)
            self.assertEqual(code, 1, err)
            self.assertIn("not a network interface name", err)

    def test_attach_needs_a_place(self) -> None:
        code, _o, err = self.run_cli("attach", "lab-can")
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
