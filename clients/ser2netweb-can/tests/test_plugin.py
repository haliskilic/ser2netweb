"""The python-can interface "ser2netweb" against the fake server: the entry point and
python-can's config contexts (in a child process, as an installed package would be found),
sending and receiving (CAN FD, remote requests, error frames, own messages), filters done
by the server, send_periodic as a server job, the read-only state, settings applied only
when asked and allowed, time stamps on this computer's clock. Needs python-can (skips
without it, unless SER2NETWEB_OPTIONAL_TESTS=1)."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any
from unittest import mock

from fakeserver import ADMIN, OPERATOR, VIEWER, FakeServer
from support import PACKAGE_ROOT, python_can, until

from ser2netweb_can.frames import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD

CHILD = r"""
import sys, time
import can, can.util
assert "ser2netweb" in can.interfaces.BACKENDS, sorted(can.interfaces.BACKENDS)
url, token, conf = sys.argv[1:4]
bus = can.Bus(interface="ser2netweb", channel="lab-can", url=url, token=token)
bus.send(can.Message(arbitration_id=0x123, data=b"\x01\x02", is_extended_id=False))
msg = bus.recv(10)
print("RECV", hex(msg.arbitration_id), msg.data.hex(), flush=True)
bus.shutdown()
can.util.CONFIG_FILES = [conf]
with can.Bus(config_context="lab") as bus2:
    print("CONTEXT", type(bus2).__name__, bus2.channel_info, bus2.receive_own_messages, flush=True)
print("DETECT", [c["channel"] for c in can.detect_available_configs("ser2netweb")], flush=True)
"""


FORGOTTEN = r"""
import sys, time
start = time.monotonic()
import can
from ser2netweb_can.plugin import Ser2netwebBus
bus = Ser2netwebBus("lab-can", url=sys.argv[1], token=sys.argv[2])
bus.send_periodic(can.Message(arbitration_id=0x123, is_extended_id=False), 0.05)
print(time.monotonic() - start, flush=True)
"""


class Plugin(unittest.TestCase):
    def setUp(self) -> None:
        self.can = python_can(self)
        self.srv = FakeServer(fd=True)
        self.srv.start()
        self.buses: list = []

    def tearDown(self) -> None:
        for b in self.buses:
            b.shutdown()
        self.srv.stop()

    def bus(self, **kw: Any) -> Any:
        from ser2netweb_can.plugin import Ser2netwebBus
        kw.setdefault("url", self.srv.url)
        kw.setdefault("token", OPERATOR)
        b = Ser2netwebBus(kw.pop("channel", "lab-can"), **kw)
        self.buses.append(b)
        return b

    def recv(self, bus: Any, timeout: float = 10.0) -> Any:
        msg = bus.recv(timeout)
        self.assertIsNotNone(msg, "nothing received")
        return msg

    def test_entry_point_and_config_context(self) -> None:
        d = tempfile.mkdtemp(prefix="s2ncan_ep_")
        try:
            info = os.path.join(d, "ser2netweb_can-0.1.0.dist-info")
            os.mkdir(info)
            with open(os.path.join(PACKAGE_ROOT, "pyproject.toml"), encoding="utf-8") as fh:
                text = fh.read()
            m = re.search(r'\[project\.entry-points\."can\.interface"\]\n(ser2netweb = "[^"]+")',
                          text)
            self.assertIsNotNone(m, "pyproject.toml registers the python-can interface")
            with open(os.path.join(info, "METADATA"), "w", encoding="utf-8") as fh:
                fh.write("Metadata-Version: 2.1\nName: ser2netweb-can\nVersion: 0.1.0\n")
            with open(os.path.join(info, "entry_points.txt"), "w", encoding="utf-8") as fh:
                fh.write(f"[can.interface]\n{m.group(1).replace(chr(34), '')}\n")
            conf = os.path.join(d, "can.conf")
            with open(conf, "w", encoding="utf-8") as fh:
                fh.write(f"[lab]\ninterface = ser2netweb\nchannel = lab-can\nurl = {self.srv.url}\n"
                         f"token = {ADMIN}\nreceive_own_messages = True\n")
            env = dict(os.environ, PYTHONPATH=os.pathsep.join([d, PACKAGE_ROOT]),
                       SER2NETWEB_URL=self.srv.url, SER2NETWEB_TOKEN=OPERATOR,
                       XDG_CONFIG_HOME=d, APPDATA=d)
            env.pop("CAN_INTERFACE", None)

            def answer() -> None:
                until(lambda: self.srv.sent, what="the child's frame")
                self.srv.inject(0x321, b"\xAB")

            import threading
            t = threading.Thread(target=answer, daemon=True)
            t.start()
            out = subprocess.run([sys.executable, "-c", CHILD, self.srv.url, OPERATOR, conf],
                                 capture_output=True, text=True, timeout=120, env=env)
            t.join(5)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
            self.assertIn("RECV 0x321 ab", out.stdout)
            self.assertIn("CONTEXT Ser2netwebBus ser2netweb", out.stdout)
            self.assertIn(" True", out.stdout.split("CONTEXT", 1)[1].splitlines()[0])
            self.assertIn("DETECT ['lab-can']", out.stdout)
            self.assertEqual(self.srv.sent[0][2].can_id, 0x123)
        finally:
            shutil.rmtree(d)

    def test_send_and_receive(self) -> None:
        can = self.can
        bus = self.bus()
        self.assertEqual(bus.protocol, can.CanProtocol.CAN_FD)
        self.srv.inject(0x123, b"\x01\x02")
        self.srv.inject(0x18DAF110 | CAN_EFF_FLAG, bytes(range(16)), F_FD | F_BRS)
        self.srv.inject(0x7DF | CAN_RTR_FLAG, b"", 0, 0, 3)
        self.srv.inject(CAN_ERR_FLAG | 0x004, bytes([0, 0x10, 0, 0, 0, 0, 0, 0x80]))
        m1, m2, m3, m4 = (self.recv(bus) for _ in range(4))
        self.assertEqual((m1.arbitration_id, bytes(m1.data), m1.is_extended_id, m1.is_rx),
                         (0x123, b"\x01\x02", False, True))
        self.assertEqual(m1.channel, "lab-can")
        self.assertTrue(m2.is_fd and m2.bitrate_switch and m2.is_extended_id)
        self.assertEqual((m2.arbitration_id, m2.dlc), (0x18DAF110, 16))
        self.assertTrue(m3.is_remote_frame)
        self.assertEqual(m3.dlc, 3)
        self.assertTrue(m4.is_error_frame)
        self.assertEqual(m4.arbitration_id, 0x004)
        bus.send(can.Message(arbitration_id=0x321, data=b"\xAA", is_extended_id=False))
        bus.send(can.Message(arbitration_id=0x1ABCDE, data=bytes(13), is_fd=True,
                             bitrate_switch=True))
        bus.send(can.Message(arbitration_id=0x7DF, is_remote_frame=True, dlc=8,
                             is_extended_id=False))
        until(lambda: len(self.srv.sent) == 3, what="three frames")
        r1, r2, r3 = (r for _s, _u, r in self.srv.sent)
        self.assertEqual((r1.can_id, r1.data), (0x321, b"\xAA"))
        self.assertEqual((r2.can_id, r2.flags, r2.length), (0x1ABCDE | CAN_EFF_FLAG, 3, 16))
        self.assertEqual((r3.can_id, r3.length), (0x7DF | CAN_RTR_FLAG, 8))
        with self.assertRaises(can.CanOperationError):
            bus.send(can.Message(is_error_frame=True))
        self.assertIsNone(bus.recv(0.3), "own frames are not received by default")

    def test_raw_dlc(self) -> None:
        """A classic Message of 8 bytes with a dlc of 9..15 is a frame that carries that DLC
        (cc-len8-dlc), both ways; non-ISO CAN FD shows as the protocol."""
        can = self.can
        self.srv.settings.update(cc_len8_dlc=True, fd_non_iso=True)
        bus = self.bus(receive_own_messages=True, tx_confirm=True)
        self.assertEqual(bus.protocol, can.CanProtocol.CAN_FD_NON_ISO)
        self.srv.inject(0x7E8, bytes(range(8)), 0xB << 4)
        m = self.recv(bus)
        self.assertEqual((m.arbitration_id, m.dlc, bytes(m.data), m.is_fd), (0x7E8, 11,
                                                                            bytes(range(8)), False))
        bus.send(can.Message(arbitration_id=0x123, data=bytes(8), dlc=13, is_extended_id=False))
        r = self.srv.sent[-1][2]
        self.assertEqual((r.flags, r.length), (0xD << 4, 8))
        echo = self.recv(bus)
        self.assertEqual((echo.dlc, echo.is_rx), (13, False))
        bus.send(can.Message(arbitration_id=0x124, data=bytes(8), is_extended_id=False))
        self.assertEqual(self.srv.sent[-1][2].flags, 0)        # dlc 8: no raw DLC
        self.srv.settings["cc_len8_dlc"] = False
        with self.assertRaises(can.CanOperationError) as e:
            bus.send(can.Message(arbitration_id=0x123, data=bytes(8), dlc=13,
                                 is_extended_id=False))
        self.assertIn("raw-dlc-off", str(e.exception))

    def test_own_messages_and_error_frames_off(self) -> None:
        can = self.can
        bus = self.bus(receive_own_messages=True, receive_error_frames="false")
        bus.send(can.Message(arbitration_id=0x111, data=b"\x01", is_extended_id=False))
        echo = self.recv(bus)
        self.assertEqual((echo.arbitration_id, echo.is_rx), (0x111, False))
        self.srv.inject(CAN_ERR_FLAG | 0x004, bytes(8))
        self.srv.inject(0x5, b"")
        self.assertEqual(self.recv(bus).arbitration_id, 0x5)

    def test_filters_go_to_the_server(self) -> None:
        bus = self.bus(can_filters=[{"can_id": 0x100, "can_mask": 0x700},
                                    {"can_id": 0x18DA00F1, "can_mask": 0x1FFF00FF,
                                     "extended": True}])
        sub = [d for _s, op, d in self.srv.controls if op == "subscribe"][0]
        self.assertEqual(sub["filters"], [[0x100, 0x700],
                                          [0x18DA00F1 | CAN_EFF_FLAG, 0x1FFF00FF | CAN_EFF_FLAG]])
        self.srv.inject(0x123, b"")
        self.srv.inject(0x223, b"")
        self.srv.inject(0x18DA33F1 | CAN_EFF_FLAG, b"")
        self.srv.inject(0x5A33F1 & 0x7FF, b"")       # 11-bit: the extended filter does not take it
        got = [self.recv(bus).arbitration_id for _ in range(2)]
        self.assertEqual(got, [0x123, 0x18DA33F1])
        self.assertIsNone(bus.recv(0.3))
        bus.set_filters([{"can_id": 0x223, "can_mask": 0x7FF}])
        subs = [d for _s, op, d in self.srv.controls if op == "subscribe"]
        self.assertEqual(subs[-1]["filters"], [[0x223, 0x7FF]])
        self.srv.inject(0x223, b"\x02")
        self.assertEqual(self.recv(bus).arbitration_id, 0x223)

    def test_send_periodic(self) -> None:
        can = self.can
        bus = self.bus()
        watcher = self.bus(token=ADMIN, can_filters=[{"can_id": 0x555, "can_mask": 0x7FF}])
        task = bus.send_periodic(can.Message(arbitration_id=0x555, data=b"\x55",
                                             is_extended_id=False), 0.05)
        add = [d for _s, op, d in self.srv.controls if op == "periodic_add"][0]
        self.assertEqual((add["period_ms"], add["count"], add["frame"]["id"]), (50.0, 0, "555"))
        self.assertEqual([self.recv(watcher).arbitration_id for _ in range(3)], [0x555] * 3)
        task.modify_data(can.Message(arbitration_id=0x555, data=b"\x66", is_extended_id=False))
        until(lambda: bytes(self.recv(watcher).data) == b"\x66", what="the new data")
        task.stop()
        self.assertIn("periodic_remove", [op for _s, op, _d in self.srv.controls])
        bus.send_periodic(can.Message(arbitration_id=0x556, is_extended_id=False), 0.01,
                          duration=0.1)
        self.assertEqual([d for _s, op, d in self.srv.controls if op == "periodic_add"][-1]
                         ["count"], 10)
        # with a modifier python-can's own thread sends: no server job
        jobs = len([op for _s, op, _d in self.srv.controls if op == "periodic_add"])
        counter = [0]

        def bump(msg: Any) -> None:
            counter[0] += 1
            msg.data[0] = counter[0] & 0xFF

        thread_task = bus.send_periodic(can.Message(arbitration_id=0x557, data=b"\x00",
                                                    is_extended_id=False), 0.02,
                                        modifier_callback=bump)
        until(lambda: sum(1 for _s, _u, r in self.srv.sent if r.can_id == 0x557) >= 3,
              what="frames of the thread task")
        thread_task.stop()
        self.assertEqual(len([op for _s, op, _d in self.srv.controls if op == "periodic_add"]),
                         jobs)

    def test_modify_data_keeps_the_task(self) -> None:
        # new data goes to the running job (its timing and count go on), and the task stays
        # the bus's: stop_all_periodic_tasks() still ends it (a heartbeat-timeout test)
        can = self.can
        bus = self.bus()
        watcher = self.bus(token=ADMIN, can_filters=[{"can_id": 0x555, "can_mask": 0x7FF}])
        task = bus.send_periodic(can.Message(arbitration_id=0x555, data=b"\x55",
                                             is_extended_id=False), 0.05)
        self.recv(watcher)
        task.modify_data(can.Message(arbitration_id=0x555, data=b"\x66", is_extended_id=False))
        until(lambda: bytes(self.recv(watcher).data) == b"\x66", what="the new data")
        self.assertIn(task, bus._periodic_tasks)
        ops = [op for _s, op, _d in self.srv.controls]
        self.assertEqual((ops.count("periodic_add"), ops.count("periodic_update")), (1, 1))
        bus.stop_all_periodic_tasks()
        until(lambda: not any(s.jobs for s in self.srv.sessions.values()),
              what="the job removed")
        while watcher.recv(0.2) is not None:      # (beats already on the way)
            pass
        self.assertIsNone(watcher.recv(0.3), "the frame is still sent")
        # a task for a time: its count goes on as it was
        task = bus.send_periodic(can.Message(arbitration_id=0x556, data=b"\x01",
                                             is_extended_id=False), 0.2, duration=2.0)

        def beats_now() -> list:
            return [f for f in list(self.srv.ring) if f.can_id == 0x556]

        until(beats_now, what="its first beat")
        task.modify_data(can.Message(arbitration_id=0x556, data=b"\x02", is_extended_id=False))
        until(lambda: not any(s.jobs for s in self.srv.sessions.values()), what="its end")
        beats = beats_now()
        self.assertEqual(len(beats), 10)
        self.assertEqual(beats[-1].data, b"\x02")
        # its time is over: new data changes nothing, as with python-can's own tasks
        task.modify_data(can.Message(arbitration_id=0x556, data=b"\x03", is_extended_id=False))
        time.sleep(0.1)
        self.assertEqual(len([f for f in self.srv.ring if f.can_id == 0x556]), 10)

    def test_state_is_read_only(self) -> None:
        can = self.can
        bus = self.bus()
        self.assertEqual((bus.state, bus.link_state), (can.BusState.ACTIVE, "error-active"))
        self.srv.event("state", link={"state": "error-passive", "up": True, "tec": 130})
        until(lambda: bus.link_state == "error-passive", what="the state event")
        self.assertEqual(bus.state, can.BusState.ACTIVE, "error passive is not PASSIVE")
        self.srv.event("state", link={"state": "bus-off", "up": True})
        until(lambda: bus.link_state == "bus-off", what="bus-off")
        self.assertEqual(bus.state, can.BusState.ERROR)
        with self.assertRaises(can.CanOperationError):
            bus.state = can.BusState.PASSIVE
        self.srv.settings["listen_only"] = True
        listen = self.bus(token=VIEWER)
        self.assertEqual(listen.state, can.BusState.PASSIVE)
        with self.assertRaises(can.CanOperationError):
            listen.send(can.Message(arbitration_id=1, is_extended_id=False))

    def test_settings_only_when_asked_and_allowed(self) -> None:
        can = self.can
        self.bus(bitrate=500000, fd=True)                # what the bus runs: no change
        self.assertFalse([op for _s, op, _d in self.srv.controls if op == "settings"])
        self.bus(bitrate=250000, data_bitrate=4000000)
        sent = [d for _s, op, d in self.srv.controls if op == "settings"][-1]["settings"]
        self.assertEqual((sent["bitrate"], sent["data_bitrate"], sent["fd"]),
                         (250000, 4000000, True))
        timing = can.BitTiming.from_sample_point(f_clock=8_000_000, bitrate=125000,
                                                 sample_point=87.5)
        self.bus(timing=timing)
        sent = [d for _s, op, d in self.srv.controls if op == "settings"][-1]["settings"]
        self.assertEqual(sent["bitrate"], 125000)
        self.assertAlmostEqual(sent["sample_point"], 0.875, places=3)
        self.srv.operators_may_configure = False
        with self.assertRaises(can.CanInitializationError) as e:
            self.bus(bitrate=1000000)
        self.assertIn("refused: forbidden", str(e.exception))
        with self.assertLogs("ser2netweb_can", logging.WARNING):
            self.bus(bitrate=1000000, apply_settings=False)
        before = len([op for _s, op, _d in self.srv.controls if op == "settings"])
        self.bus(state=can.BusState.ACTIVE)              # already taking part: no change
        self.assertEqual(len([op for _s, op, _d in self.srv.controls if op == "settings"]),
                         before)

    def test_timestamps_on_this_clock(self) -> None:
        srv = FakeServer(clock_skew_ns=30_000_000_000)
        srv.start()
        try:
            bus = self.bus(url=srv.url)
            until(lambda: bus._client.clock and bus._client.clock.samples, what="the clock")
            srv.inject(0x1, b"")
            msg = self.recv(bus)
            self.assertLess(abs(msg.timestamp - time.time()), 1.0)
        finally:
            for b in self.buses:
                b.shutdown()
            self.buses.clear()
            srv.stop()

    def test_refusals(self) -> None:
        can = self.can
        bus = self.bus()
        self.srv.tx_result = "locked"
        bus.send(can.Message(arbitration_id=0x1, is_extended_id=False))   # (does not wait)
        until(lambda: bus._tx_error is not None, what="the result")
        with self.assertRaises(can.CanOperationError) as e:
            bus.send(can.Message(arbitration_id=0x2, is_extended_id=False))
        self.assertIn("locked", str(e.exception))
        confirming = self.bus(tx_confirm=True)
        with self.assertRaises(can.CanOperationError):
            confirming.send(can.Message(arbitration_id=0x3, is_extended_id=False))
        self.srv.tx_result = ""
        bus.send(can.Message(arbitration_id=0x4, is_extended_id=False), timeout=2)
        self.srv.tx_enabled = False
        off = self.bus()
        with self.assertRaises(can.CanOperationError) as e:
            off.send(can.Message(arbitration_id=0x5, is_extended_id=False))
        self.assertIn("transmission is off", str(e.exception))

    def test_transmission_switched_on_later(self) -> None:
        can = self.can
        self.srv.tx_enabled = False
        bus = self.bus()
        msg = can.Message(arbitration_id=0x5, is_extended_id=False)
        with self.assertRaises(can.CanOperationError):
            bus.send(msg)
        self.srv.tx_enabled = True          # (no event says so)
        bus.send(msg)
        until(lambda: self.srv.sent, what="the frame")

    def test_a_detected_bus_opens(self) -> None:
        can = self.can
        from ser2netweb_can.plugin import Ser2netwebBus
        with mock.patch.dict(os.environ, SER2NETWEB_URL=self.srv.url, SER2NETWEB_TOKEN=OPERATOR):
            found = Ser2netwebBus._detect_available_configs()
            self.assertEqual([c["channel"] for c in found], ["lab-can"])
            kwargs = {k: v for k, v in found[0].items() if k != "interface"}
            bus = self.bus(**kwargs)
        self.assertEqual(bus.channel, "lab-can")
        with self.assertRaises(can.CanInitializationError):
            self.bus(state="running")

    def test_more_filters_than_the_server_takes(self) -> None:
        many = [{"can_id": i, "can_mask": 0x7FF} for i in range(0x100, 0x100 + 65)]
        bus = self.bus(can_filters=many)
        self.srv.inject(0x99, b"")
        self.srv.inject(0x140, b"")
        self.assertEqual(self.recv(bus).arbitration_id, 0x140)
        bus.set_filters([{"can_id": 0x99, "can_mask": 0x7FF}])
        bus.set_filters(many)
        self.srv.inject(0x99, b"")
        self.srv.inject(0x120, b"")
        self.assertEqual(self.recv(bus).arbitration_id, 0x120)

    def test_a_gap_behind_more_filters_than_the_server_takes(self) -> None:
        srv = FakeServer(ring_max=10)
        srv.start()
        self.addCleanup(srv.stop)
        many = [{"can_id": i, "can_mask": 0x7FF} for i in range(0x100, 0x100 + 65)]
        bus = self.bus(url=srv.url, can_filters=many)
        srv.inject(0x100, b"")
        self.recv(bus)
        srv.inject_quietly(30)                    # (none of them passes the filters)
        with self.assertLogs("ser2netweb_can", logging.WARNING) as logs:
            srv.kick(abort=True)
            until(lambda: bus.recv(0.1) or bus._client.stats["gaps"], what="the gap")
            bus.recv(0.3)
        self.assertIn("up to 20", " ".join(logs.output))
        self.assertEqual(bus.lost, 0)
        bus.shutdown()

    def test_an_adapter_that_does_not_run_what_was_asked(self) -> None:
        can = self.can
        snapshot = self.srv.snapshot

        def stuck() -> dict:
            snap = snapshot()
            snap["settings"]["actual"]["bitrate"] = 500000
            snap["settings"]["differs"] = snap["settings"]["wanted"]["bitrate"] != 500000
            return snap

        self.srv.snapshot = stuck
        with self.assertRaises(can.CanInitializationError) as e:
            self.bus(bitrate=250000)
        self.assertIn("bitrate 500000 instead of 250000", str(e.exception))

    def test_a_gap_behind_a_filter_is_not_counted_as_lost(self) -> None:
        srv = FakeServer(ring_max=10)
        srv.start()
        self.addCleanup(srv.stop)
        bus = self.bus(url=srv.url, can_filters=[{"can_id": 0x10, "can_mask": 0x7FF}])
        srv.inject(0x10, b"")
        self.recv(bus)
        srv.inject_quietly(30)
        with self.assertLogs("ser2netweb_can", logging.WARNING) as logs:
            srv.kick(abort=True)
            until(lambda: bus.recv(0.1) or bus._client.stats["gaps"], what="the gap")
            bus.recv(0.3)
        self.assertIn("up to 20", " ".join(logs.output))
        self.assertEqual(bus.lost, 0)
        bus.shutdown()

    def test_send_periodic_as_older_python_can_calls_it(self) -> None:
        # (before it had `autostart`: the modifier_callback in its place)
        bus = self.bus()
        msg = self.can.Message(arbitration_id=0x555, is_extended_id=False)
        task = bus._send_periodic_internal([msg], 0.05, None, None)
        until(lambda: any(s.jobs for s in self.srv.sessions.values()), what="the job")
        task.stop()

    def test_a_forgotten_shutdown_does_not_hold_the_exit(self) -> None:
        env = dict(os.environ, PYTHONPATH=PACKAGE_ROOT)
        started = time.monotonic()
        proc = subprocess.run([sys.executable, "-c", FORGOTTEN, self.srv.url, OPERATOR], env=env,
                              capture_output=True, text=True, timeout=60)
        took = time.monotonic() - started - float(proc.stdout.split()[-1])
        self.assertLess(took, 12, proc.stderr[-800:])
        self.assertNotIn("Error", proc.stderr)

    def test_errors_when_opening(self) -> None:
        can = self.can
        with self.assertRaises(can.CanInitializationError):
            self.bus(channel="nope")
        with self.assertRaises(can.CanInitializationError):
            self.bus(token="bad")
        with self.assertRaises(can.CanInitializationError):
            self.bus(url="lab-pc:8000")

    def test_shutdown_closes_the_session(self) -> None:
        bus = self.bus()
        until(lambda: self.srv.sessions, what="a session")
        bus.flush_tx_buffer()
        bus.shutdown()
        bus.shutdown()
        until(lambda: not self.srv.sessions, what="the session closed")
        self.buses.remove(bus)


if __name__ == "__main__":
    unittest.main()
