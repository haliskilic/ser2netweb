"""The Kvaser virtual channel bridge, with python-can's "virtual" interface standing in for
CANlib (the Kvaser calls sit behind KvaserApi): the remote bus reaches the tool on the other
channel (CanKing's place here) and back, without an echo, error frames included; a
physical channel is refused; the channel is opened again when the bus's bit rate changes,
by the thread that reads it (never closed under a read: CANlib would fail that read and the
bridge stop). What only real CANlib can show is listed in ser2netweb_can/bridge_kvaser.py. Needs
python-can (skips without it, unless SER2NETWEB_OPTIONAL_TESTS=1)."""
from __future__ import annotations

import itertools
import threading
import unittest
from typing import Any, Dict, List, Optional

from fakeserver import OPERATOR, FakeServer
from support import python_can, until

from ser2netweb_can import SyncCanClient
from ser2netweb_can.bridge import Bridge, BridgeError
from ser2netweb_can.frames import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD

_names = itertools.count()


class Channel:
    """python-can's virtual bus as an open CANlib channel: closed while a read waits on it
    (from another thread), that read fails, as canReadWait on a closed handle does."""

    def __init__(self, bus: Any) -> None:
        self.bus = bus
        self.lock = threading.Lock()
        self.reading = 0
        self.closed = False
        self.closed_under_a_read = False

    def recv(self, timeout: Optional[float] = None) -> Any:
        import can
        with self.lock:
            if self.closed:
                raise can.CanOperationError("the channel is closed")
            self.reading += 1
        try:
            msg = self.bus.recv(timeout)
        finally:
            with self.lock:
                self.reading -= 1
        if self.closed:
            raise can.CanOperationError("the channel was closed under the read")
        return msg

    def send(self, msg: Any, timeout: Optional[float] = None) -> None:
        import can
        if self.closed:
            raise can.CanOperationError("the channel is closed")
        self.bus.send(msg, timeout)

    def shutdown(self) -> None:
        with self.lock:
            self.closed_under_a_read = self.closed_under_a_read or self.reading > 0
            self.closed = True
        self.bus.shutdown()


class VirtualApi:
    """KvaserApi with python-can's virtual bus behind it."""

    def __init__(self, channel_name: str, virtual: Optional[bool] = True) -> None:
        self.channel_name = channel_name
        self.virtual = virtual
        self.opened: List[Dict[str, Any]] = []
        self.channels: List[Channel] = []

    def channel_info(self, channel: int) -> Dict[str, Any]:
        return {"name": f"Kvaser Virtual CAN Driver, channel {channel + 1}",
                "virtual": self.virtual, "on_card": channel}

    def open(self, channel: int, settings: Dict[str, Any]) -> Any:
        import can

        from ser2netweb_can.bridge_kvaser import kvaser_bus_kwargs
        kwargs = kvaser_bus_kwargs(channel, settings)
        opened = Channel(can.Bus(
            interface="virtual", channel=self.channel_name,
            receive_own_messages=kwargs["receive_own_messages"],
            protocol=can.CanProtocol.CAN_FD if kwargs.get("fd") else can.CanProtocol.CAN_20))
        # counted once it is on the bus: a test that waits for the count then sends from
        # the tool must find the channel there to take the frame
        self.channels.append(opened)
        self.opened.append(kwargs)
        return opened


class KvaserBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.can = python_can(self)
        from ser2netweb_can.bridge_kvaser import KvaserVirtualPort
        self.name = f"kvaser-virtual-{next(_names)}"
        self.srv = FakeServer(fd=True)
        self.srv.start()
        self.client = SyncCanClient(self.srv.url, "lab-can", OPERATOR, own=False)
        self.api = VirtualApi(self.name)
        self.port = KvaserVirtualPort(0, self.api)
        self.bridge = Bridge(self.client, self.port)
        self.bridge.start()
        # the tool on the device's other channel
        self.canking = self.can.Bus(interface="virtual", channel=self.name,
                                    protocol=self.can.CanProtocol.CAN_FD)

    def tearDown(self) -> None:
        self.bridge.stop()
        self.client.close()
        self.canking.shutdown()
        self.srv.stop()

    def recv(self, timeout: float = 5.0) -> Any:
        msg = self.canking.recv(timeout)
        self.assertIsNotNone(msg, "the tool got nothing")
        return msg

    def test_opened_like_canlib_wants(self) -> None:
        self.assertEqual(self.api.opened[0], {
            "interface": "kvaser", "channel": 0, "accept_virtual": True,
            "receive_own_messages": False, "single_handle": False, "bitrate": 500000,
            "fd": True, "data_bitrate": 2000000})
        self.assertEqual(self.port.name, "Kvaser Virtual CAN Driver, channel 1")

    def test_server_to_tool(self) -> None:
        self.srv.inject(0x123, b"\x01\x02")
        self.srv.inject(0x18DAF110 | CAN_EFF_FLAG, bytes(range(12)), F_FD | F_BRS)
        self.srv.inject(0x7DF | CAN_RTR_FLAG, b"", 0, 0, 4)
        self.srv.inject(CAN_ERR_FLAG | 0x004, bytes([0, 0x10, 0, 0, 0, 0, 0, 0]))
        a, b, c, d = (self.recv() for _ in range(4))
        self.assertEqual((a.arbitration_id, bytes(a.data), a.is_extended_id), (0x123, b"\x01\x02",
                                                                               False))
        self.assertTrue(b.is_fd and b.bitrate_switch and b.is_extended_id)
        self.assertEqual((b.arbitration_id, bytes(b.data)), (0x18DAF110, bytes(range(12))))
        self.assertEqual((c.is_remote_frame, c.dlc), (True, 4))
        self.assertTrue(d.is_error_frame)

    def test_tool_to_server_without_echo(self) -> None:
        can = self.can
        self.canking.send(can.Message(arbitration_id=0x100, data=b"\x10", is_extended_id=False))
        self.canking.send(can.Message(arbitration_id=0x1ABCDE, data=bytes(16), is_fd=True))
        self.canking.send(can.Message(arbitration_id=0x7DF, is_remote_frame=True, dlc=8,
                                      is_extended_id=False))
        self.canking.send(can.Message(is_error_frame=True, arbitration_id=0x4))  # not passed on
        until(lambda: len(self.srv.sent) == 3, what="three frames at the server")
        a, b, c = (r for _s, _u, r in self.srv.sent)
        self.assertEqual((a.can_id, a.data), (0x100, b"\x10"))
        self.assertEqual((b.can_id, b.flags, b.length), (0x1ABCDE | CAN_EFF_FLAG, F_FD, 16))
        self.assertEqual((c.can_id, c.length), (0x7DF | CAN_RTR_FLAG, 8))
        self.assertEqual({u for _s, u, _r in self.srv.sent}, {"alice"})
        until(lambda: self.bridge.stats["to_server"] == 3, what="the results")
        self.assertIsNone(self.canking.recv(0.5), "a frame came back to the tool")
        self.assertEqual(self.bridge.stats["to_local"], 0)

    def test_settings_change_reopens(self) -> None:
        self.srv.call(self._set_bitrate())
        until(lambda: len(self.api.opened) == 2, what="the channel opened again")
        self.assertEqual(self.api.opened[1]["bitrate"], 250000)
        self.srv.inject(0x55, b"\x05")
        self.assertEqual(self.recv().arbitration_id, 0x55)

    def test_a_restarted_bus_with_other_settings(self) -> None:
        # the web form's Save restarts the bus: no `settings` event, a new connection
        self.srv.settings.update(bitrate=125000, data_bitrate=1000000)
        self.srv.restart()
        until(lambda: len(self.api.opened) == 2, what="the channel opened again")
        self.assertEqual((self.api.opened[1]["bitrate"], self.api.opened[1]["data_bitrate"]),
                         (125000, 1000000))

    def test_a_long_burst_is_read_whole(self) -> None:
        from ser2netweb_can.bridge_kvaser import KvaserVirtualPort
        can = self.can
        port = KvaserVirtualPort(0, self.api)
        port.open({"bitrate": 500000})
        try:
            for i in range(1000):
                self.canking.send(can.Message(arbitration_id=0x100, data=i.to_bytes(2, "big"),
                                              is_extended_id=False))
            got = [f for _ in range(5) for f in port.read(0.1)]
        finally:
            port.close()
        self.assertEqual([int.from_bytes(f.data, "big") for f in got], list(range(1000)))

    def test_one_bridge_per_device(self) -> None:
        from ser2netweb_can.bridge_kvaser import KvaserVirtualPort
        with SyncCanClient(self.srv.url, "lab-can", OPERATOR) as other:
            # (channel 1 of the same device: one virtual bus with channel 0)
            second = Bridge(other, KvaserVirtualPort(1, self.api))
            with self.assertRaises(BridgeError):
                second.start()

    async def _set_bitrate(self, bitrate: int = 250000) -> None:
        self.srv._apply_settings({"bitrate": bitrate})

    def test_settings_changes_never_close_the_channel_under_a_read(self) -> None:
        # the reading thread waits in the channel nearly all the time: the channel is opened
        # again there, between two reads, and the bridge goes on both ways
        can = self.can
        for n, bitrate in enumerate((250000, 125000, 500000), 2):
            self.srv.call(self._set_bitrate(bitrate))
            until(lambda n=n: len(self.api.opened) == n, what="the channel opened again")
            self.assertEqual(self.api.opened[-1]["bitrate"], bitrate)
            self.canking.send(can.Message(arbitration_id=0x100 + n, data=b"\x01",
                                          is_extended_id=False))
            until(lambda n=n: any(r.can_id == 0x100 + n for _s, _u, r in self.srv.sent),
                  what="the tool's frame at the server")
        self.assertIsNone(self.bridge.error)
        self.assertTrue(self.bridge.running)
        self.assertFalse([c for c in self.api.channels if c.closed_under_a_read])
        self.assertEqual([c.closed for c in self.api.channels], [True, True, True, False])
        self.srv.inject(0x56, b"\x06")
        self.assertEqual(self.recv().arbitration_id, 0x56)


class KvaserRefusals(unittest.TestCase):
    def test_physical_channel_is_refused(self) -> None:
        python_can(self)
        from ser2netweb_can.bridge_kvaser import KvaserVirtualPort
        port = KvaserVirtualPort(3, VirtualApi("x", virtual=False))
        with self.assertRaises(BridgeError) as e:
            port.open({"bitrate": 500000})
        self.assertIn("not a virtual channel", str(e.exception))

    def test_without_canlib(self) -> None:
        python_can(self)
        from ser2netweb_can.bridge_kvaser import KvaserApi
        try:
            from can.interfaces.kvaser import canlib
            if getattr(canlib, "canGetChannelData", None) is not None:
                info = KvaserApi().channel_info(0)    # a computer with the Kvaser driver
                self.assertIn("virtual", info)
                return
        except ImportError:
            pass
        with self.assertRaises(BridgeError) as e:
            KvaserApi().channel_info(0)
        self.assertIn("Kvaser driver", str(e.exception))

    def test_message_mapping(self) -> None:
        python_can(self)
        from ser2netweb_can.bridge_kvaser import KvaserVirtualPort
        from ser2netweb_can.frames import Frame
        port = KvaserVirtualPort(0, VirtualApi("y"))
        err = port.message(Frame(1, 0, 0, CAN_ERR_FLAG | 0x20, 0, 8, bytes(8), 0))
        self.assertTrue(err.is_error_frame)
        self.assertEqual(err.arbitration_id, 0x20)
        rtr = port.message(Frame(2, 0, 0, 0x7DF | CAN_RTR_FLAG, 0, 3, b"", 0))
        self.assertEqual((rtr.is_remote_frame, rtr.dlc), (True, 3))


if __name__ == "__main__":
    unittest.main()
