"""The python-can backend (ser2netweb/can/pythoncan.py) on interfaces other than Kvaser and
the virtual bus: a python-can interface written here (ScriptBus, registered under the
names of real interfaces in python-can's table for the test) stands in for the adapter,
so what the backend hands python-can, and what it makes of python-can's answers and
failures, are seen exactly.

Checked: the arguments a bus is opened with (a numeric channel as int where the interface
takes one, the bit rate, the timing with the adapter argument f_clock and the warning
without it, an f_clock that is no number, CAN FD with manage off, the listen-only switch,
other adapter arguments passed on); warnings of stored settings python-can can't run
(one-shot, modes for driver tests); python-can's failures while opening (interface
missing, a module that does not import, refused settings, no device, anything else) as
the backend's errors; the status of such an interface (caps by what its class has, the
hardware text, a status that fails is reported, not raised); a reader whose interface
fails (the frames read before it are delivered, then the adapter is missing until it is
opened again); error frames without the Linux layout; send() refusing error frames,
lengths and a closed adapter, and python-can's send failures (queue full, adapter gone,
refused); flush (an interface without it, one that fails), restart (opened again),
close (a shutdown that fails is logged). Run: python3 tests/can/test_can_pythoncan_generic.py
"""
import contextlib
import logging
import os
import sys
import threading
import time
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need

from ser2netweb.can import errframe
from ser2netweb.can import pythoncan as pc
from ser2netweb.can.backend import (AdapterMissing, BackendError, BusSettings, NotSupported,
                                    TxQueueFull, make_backend)
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD,
                                  F_RAW_DLC_SHIFT)

logging.getLogger("can").setLevel(logging.ERROR)
LOG = []
ScriptBus = NoFlushBus = BrokenInfoBus = None     # (made by _define_interfaces)


def _define_interfaces():
    """ScriptBus and its variants as attributes of this module: python-can imports an
    interface's module by its name and takes the class from it."""
    import can

    class ScriptBus(can.BusABC):
        made = []
        init_error = None

        def __init__(self, channel=None, **kw):
            if ScriptBus.init_error is not None:
                raise ScriptBus.init_error
            self.kw = kw
            self.cond = threading.Condition()
            self.rx = deque()
            self.sent = []
            self.send_error = None
            self.flush_error = None
            self.flushed = 0
            self.shutdown_error = None
            self.closed = False
            super().__init__(channel)
            self.channel = channel
            self._can_protocol = (can.CanProtocol.CAN_FD if kw.get("fd")
                                  else can.CanProtocol.CAN_20)
            ScriptBus.made.append(self)

        @property
        def channel_info(self):
            return f"script bus on {self.channel!r}"

        def push(self, *items):
            with self.cond:
                self.rx.extend(items)
                self.cond.notify_all()

        def _recv_internal(self, timeout):
            with self.cond:
                if not self.rx and timeout:
                    self.cond.wait(timeout)
                if not self.rx:
                    return None, False
                item = self.rx.popleft()
            if isinstance(item, BaseException):
                raise item
            return item, False

        def send(self, msg, timeout=None):
            if self.send_error is not None:
                raise self.send_error
            self.sent.append(msg)

        def flush_tx_buffer(self):
            if self.flush_error is not None:
                raise self.flush_error
            self.flushed += 1

        def shutdown(self):
            super().shutdown()
            self.closed = True
            if self.shutdown_error is not None:
                raise self.shutdown_error

    class NoFlushBus(ScriptBus):
        flush_tx_buffer = can.BusABC.flush_tx_buffer

    class BrokenInfoBus(ScriptBus):
        @property
        def channel_info(self):
            raise RuntimeError("the driver hung")

    g = globals()
    g.update(ScriptBus=ScriptBus, NoFlushBus=NoFlushBus, BrokenInfoBus=BrokenInfoBus)
    return ScriptBus


@contextlib.contextmanager
def interfaces(**names):
    """python-can's interface table with these names (interface -> class of this module)."""
    import can
    backends = can.interfaces.BACKENDS
    saved = {n: backends.get(n) for n in names}
    for n, cls in names.items():
        backends[n] = cls if isinstance(cls, tuple) else (__name__, cls)
    try:
        yield
    finally:
        for n, v in saved.items():
            if v is None:
                backends.pop(n, None)
            else:
                backends[n] = v


def bus_config(interface, channel, args=None, **bus):
    cfg = CanBusConfig(name="test")
    cfg.adapter.backend = "pythoncan"
    cfg.adapter.pythoncan.interface = interface
    cfg.adapter.pythoncan.channel = channel
    if args is not None:
        cfg.adapter.pythoncan.args = args
    bus.setdefault("listen_only", False)
    for k, v in bus.items():
        setattr(cfg.bus, k, v)
    return cfg


def backend(*a, **kw):
    b = make_backend(bus_config(*a, **kw), LOG.append)
    assert isinstance(b, pc.PythonCanBackend), b
    return b


def raises(exc_type, fn, *args, **kw):
    try:
        fn(*args, **kw)
    except exc_type as e:
        return e
    raise AssertionError(f"{getattr(fn, '__name__', fn)}{args} did not raise {exc_type.__name__}")


def recv_all(b, count, timeout=5.0):
    out = []
    end = time.monotonic() + timeout
    while len(out) < count and time.monotonic() < end:
        out.extend(b.recv(0.2))
    return out


# ---------------------------------------------------------------------------- opening
def test_open_arguments():
    import can
    sb = ScriptBus
    with interfaces(gs_usb="ScriptBus", pcan="ScriptBus"):
        # a channel of digits is a number for gs_usb; the timing needs the adapter's clock
        LOG.clear()
        b = backend("gs_usb", "3", bitrate=250_000, sample_point=0.8)
        assert b.confirms_tx is False
        b.open()
        try:
            bus = sb.made[-1]
            assert bus.channel == 3 and isinstance(bus.channel, int), bus.channel
            assert bus.kw == {"bitrate": 250_000}, bus.kw
            assert any("f_clock" in line for line in LOG), LOG
            info = b.link_info()
            assert info.state == "unknown" and info.up and info.settings is None, info
            assert info.caps == frozenset({"berr-reporting", "tx-flush"}), info.caps
            assert info.hardware == "script bus on 3" and info.name == "gs_usb 3", info
            assert info.detail["interface"] == "gs_usb", info.detail
            assert info.detail["python_can"] == can.__version__, info.detail
            assert any("f_clock" in w for w in info.detail["warnings"]), info.detail
        finally:
            b.close()
        assert bus.closed and b.link_info().state == "stopped"
        # with f_clock: python-can gets the timing; other adapter arguments go on as given
        b = backend("gs_usb", "can0", args={"f_clock": "40000000", "app_name": "lab"},
                    bitrate=250_000, sample_point=0.8, sjw=2)
        b.open()
        try:
            bus = sb.made[-1]
            assert bus.channel == "can0", bus.channel        # (not digits: as given)
            t = bus.kw["timing"]
            assert isinstance(t, can.BitTiming) and t.f_clock == 40_000_000, t
            assert t.bitrate == 250_000 and t.sjw == 2 and abs(t.sample_point - 80) < 3, t
            assert bus.kw["app_name"] == "lab" and "f_clock" not in bus.kw, bus.kw
            assert not b.link_info().detail["warnings"]
        finally:
            b.close()
        # an f_clock that is no number
        b = backend("gs_usb", "0", args={"f_clock": "fast"}, sample_point=0.8)
        e = raises(NotSupported, b.open)
        assert "f_clock is a clock frequency in Hz" in str(e), e
        e = raises(AdapterMissing, b.recv, 0.05)          # (failed: the watcher tries again)
        assert "f_clock" in str(e), e
        # manage off: no bit rate, CAN FD as stored; listen-only through the interface's switch
        b = backend("pcan", "PCAN_USBBUS1", manage=False, fd=True, data_bitrate=2_000_000,
                    listen_only=True)
        b.open()
        try:
            bus = sb.made[-1]
            assert bus.kw == {"fd": True, "state": can.BusState.PASSIVE}, bus.kw
            assert bus.channel == "PCAN_USBBUS1"
            caps = b.link_info().caps
            assert {"fd", "listen-only", "tx-flush"} <= caps, caps
            e = raises(NotSupported, b.send, 0x1, 0, 1, b"\x01")
            assert "listen only" in str(e), e
        finally:
            b.close()
        # CAN FD managed: both bit rates
        b = backend("pcan", "PCAN_USBBUS1", fd=True, bitrate=500_000, data_bitrate=4_000_000)
        b.open()
        try:
            kw = dict(sb.made[-1].kw)
            t = kw.pop("timing")                # (PcanBus needs the segments for CAN FD)
            assert kw == {"bitrate": 500_000, "fd": True, "data_bitrate": 4_000_000,
                          "state": can.BusState.ACTIVE}, kw
            assert (t.nom_bitrate, t.data_bitrate) == (500_000, 4_000_000), t
        finally:
            b.close()
        # stored settings python-can can't run: opened, and said
        LOG.clear()
        b = backend("pcan", "PCAN_USBBUS1", one_shot=True, triple_sampling=True)
        b.open()
        try:
            warnings = b.link_info().detail["warnings"]
            assert any("One-shot mode is not available" in w for w in warnings), warnings
            assert any("through python-can" in w and "triple" in w.lower()
                       for w in warnings), warnings
            assert all(w in LOG for w in warnings), (warnings, LOG)
        finally:
            b.close()
    print("open: numeric channels, bit rate, f_clock timing and its warning, manage off, "
          "listen-only switch, stored modes said  OK")


def test_open_failures():
    import can
    from can.exceptions import CanInitializationError, CanInterfaceNotImplementedError
    sb = ScriptBus
    with interfaces(pcan="ScriptBus", ixxat=("s2n_no_such_module_here", "Bus")):
        for error, cls, words in (
                (CanInitializationError("no PCAN device"), AdapterMissing,
                 "The pcan adapter did not open: CanInitializationError: no PCAN device"),
                (OSError(2, "No such file"), AdapterMissing, "The pcan adapter did not open"),
                (ValueError("bitrate 7 is invalid"), NotSupported,
                 "python-can refused the settings for pcan: ValueError: bitrate 7"),
                (CanInterfaceNotImplementedError("PCANBasic missing"), NotSupported,
                 "python-can can't use the pcan interface here"),
                (RuntimeError("odd"), BackendError, "did not open: RuntimeError: odd")):
            sb.init_error = error
            b = backend("pcan", "PCAN_USBBUS1")
            try:
                e = raises(BackendError, b.open)
            finally:
                sb.init_error = None
            assert type(e) is cls and words in str(e), (error, e)
            info = b.link_info()
            assert info.state == "stopped" and not info.up and words in info.detail["error"]
            e2 = raises(AdapterMissing, b.recv, 0.05)
            assert words in str(e2), e2
            e2 = raises(AdapterMissing, b.send, 0x1, 0, 1, b"\x01")
            assert words in str(e2), e2
            raises(AdapterMissing, b.flush_tx)
            raises(AdapterMissing, b.restart)
            b.open()                                     # it opens once the cause is gone
            assert b.link_info().up
            b.close()
        # an interface whose module does not import
        e = raises(NotSupported, backend("ixxat", "0").open)
        assert "python-can can't use the ixxat interface here" in str(e), e
        assert "s2n_no_such_module_here" in str(e), e
        # (an interface python-can has no entry for: said with the ones it has)
        e = raises(NotSupported, backend("s2n-none", "0").open)
        assert "python-can has no interface 's2n-none'" in str(e) and "pcan" in str(e), e
    assert can.interfaces.BACKENDS["pcan"][0] != __name__
    print("open failures: no device, refused settings, interface not usable, module missing, "
          "anything else; the adapter opens once the cause is gone  OK")


# ---------------------------------------------------------------------------- traffic
def test_receive():
    import can
    sb = ScriptBus
    with interfaces(pcan="ScriptBus"):
        LOG.clear()
        b = backend("pcan", "PCAN_USBBUS1", fd=True, data_bitrate=2_000_000)
        b.open()
        try:
            bus = sb.made[-1]
            now = time.time()
            bus.push(can.Message(arbitration_id=0x123, data=b"\x01\x02", is_extended_id=False,
                                 timestamp=now),
                     can.Message(arbitration_id=0x1ABCDE, data=bytes(12), is_fd=True,
                                 bitrate_switch=True, is_extended_id=True, timestamp=55.5),
                     can.Message(is_error_frame=True, arbitration_id=0x40, timestamp=now))
            got = recv_all(b, 3)
            assert [(f.can_id, f.flags, f.length) for f in got] == [
                (0x123, 0, 2), (0x1ABCDE | CAN_EFF_FLAG, F_FD | F_BRS, 12),
                (CAN_ERR_FLAG | errframe.CAN_ERR_BUSERROR | errframe.CAN_ERR_PROT, 0, 8)], got
            assert abs(got[0].ts - now * 1e9) < 10**6 and got[0].hw == 0, got[0]
            assert got[1].hw == 55_500_000_000 and abs(got[1].ts - time.time_ns()) < 5e9, got[1]
            assert not any(f.own for f in got)
            # the interface fails after a frame: that frame comes, then the bus is closed
            bus.push(can.Message(arbitration_id=0x7, data=b"\x07", is_extended_id=False),
                     can.CanOperationError("the USB transfer failed"))
            got = b.recv(2.0)
            assert [f.can_id for f in got] == [0x7], got
            assert bus.closed and any("stopped answering: CanOperationError: the USB transfer "
                                      "failed" in line for line in LOG), LOG
            e = raises(AdapterMissing, b.recv, 0.05)
            assert "USB transfer failed" in str(e), e
            assert b.link_info().state == "stopped"
            # opened again (the hub's watcher does it): it reads again; a failure with
            # nothing read is raised at once
            b.open()
            bus = sb.made[-1]
            bus.push(OSError(19, "No such device"))
            e = raises(AdapterMissing, b.recv, 2.0)
            assert "stopped answering: OSError" in str(e) and bus.closed, e
        finally:
            b.close()
        # bus error frames with berr reporting off: left out
        b = backend("pcan", "PCAN_USBBUS1", berr_reporting=False)
        b.open()
        try:
            bus = sb.made[-1]
            bus.push(can.Message(is_error_frame=True, arbitration_id=0x40),
                     can.Message(arbitration_id=0x9, data=b"", is_extended_id=False))
            got = recv_all(b, 1)
            assert [f.can_id for f in got] == [0x9], got
        finally:
            b.close()
    print("receive: frames and stamps, foreign error frames, a failing interface closed "
          "after what it read, opened again  OK")


def test_send():
    from can.exceptions import CanOperationError
    sb = ScriptBus
    with interfaces(pcan="ScriptBus"):
        b = backend("pcan", "PCAN_USBBUS1")
        e = raises(AdapterMissing, b.send, 0x1, 0, 1, b"\x01")      # (not open yet)
        assert "not open" in str(e), e
        b.open()
        try:
            bus = sb.made[-1]
            b.send(0x123, 0, 3, b"\x01\x02\x03\x04")
            b.send(0x18DA00F1 | CAN_EFF_FLAG, 0, 8, bytes(range(8)))
            b.send(0x321 | CAN_RTR_FLAG, 0, 4, b"ignored")
            b.send(0x42, 0, 4, b"\x01")                              # padded with zeros
            sent = [(m.arbitration_id, m.is_extended_id, m.is_remote_frame, m.dlc,
                     bytes(m.data)) for m in bus.sent]
            assert sent == [(0x123, False, False, 3, b"\x01\x02\x03"),
                            (0x18DA00F1, True, False, 8, bytes(range(8))),
                            (0x321, False, True, 4, b""),
                            (0x42, False, False, 4, b"\x01\x00\x00\x00")], sent
            e = raises(NotSupported, b.send, CAN_ERR_FLAG | 0x4, 0, 8, bytes(8))
            assert "Error frames can't be sent" in str(e), e
            e = raises(BackendError, b.send, 0x1, 0, 9, bytes(9))
            assert "can't carry 9 bytes" in str(e), e
            e = raises(NotSupported, b.send, 0x1, F_FD, 12, bytes(12))
            assert "classic CAN bus" in str(e), e
            e = raises(NotSupported, b.send, 0x1, 12 << F_RAW_DLC_SHIFT, 8, bytes(8))
            assert "can't send a DLC of 9 to 15" in str(e), e
            for error, cls, words in (
                    (CanOperationError("Transmit buffer full"), TxQueueFull, "queue is full"),
                    (CanOperationError("failed", error_code=105), TxQueueFull, "queue is full"),
                    (OSError(19, "No such device"), AdapterMissing, "stopped taking frames"),
                    (CanOperationError("bus off"), BackendError,
                     "refused the frame: CanOperationError: bus off")):
                bus.send_error = error
                e = raises(BackendError, b.send, 0x5, 0, 1, b"\x05")
                assert type(e) is cls and words in str(e), (error, e)
            bus.send_error = None
            assert len(bus.sent) == 4
        finally:
            b.close()
        e = raises(AdapterMissing, b.send, 0x1, 0, 1, b"\x01")
        assert "not open" in str(e), e
    print("send: frames as python-can messages, refusals, python-can's send failures  OK")


# ---------------------------------------------------------------------------- control
def test_flush_restart_close():
    sb = ScriptBus
    with interfaces(pcan="ScriptBus", cantact="NoFlushBus",
                    systec="BrokenInfoBus"):
        LOG.clear()
        b = backend("pcan", "PCAN_USBBUS1")
        b.open()
        try:
            bus = sb.made[-1]
            b.flush_tx()
            assert bus.flushed == 1
            bus.flush_error = OSError("the driver refused")
            e = raises(BackendError, b.flush_tx)
            assert "did not drop its queued frames: the driver refused" in str(e), e
            # restart: python-can has no restart of its own, the bus is opened again
            b.restart()
            assert bus.closed and sb.made[-1] is not bus and b.restarts == 1
            assert "The adapter was restarted." in LOG, LOG
            assert b.link_info().restarts == 1 and b.link_info().up
            # closing: a shutdown that fails is logged, the backend is closed anyway
            sb.made[-1].shutdown_error = OSError("handle already gone")
        finally:
            b.close()
        assert any("Closing the adapter failed: OSError: handle already gone" in line
                   for line in LOG), LOG
        assert b.link_info().state == "stopped"
        e = raises(BackendError, b.recv, 0.05)
        assert "closed" in str(e), e
        # an interface that can't drop its queue
        b = backend("cantact", "0")
        b.open()
        try:
            assert "tx-flush" not in b.link_info().caps
            e = raises(NotSupported, b.flush_tx)
            assert "cantact can't drop the frames it has not sent yet" in str(e), e
        finally:
            b.close()
        # a status that fails is reported, not raised
        b = backend("systec", "0")
        b.open()
        try:
            info = b.link_info()
            assert info.state == "unknown" and info.up and info.name == "systec 0", info
            assert info.detail == {"interface": "systec",
                                   "error": "RuntimeError: the driver hung"}, info.detail
        finally:
            b.close()
        # apply opens it again with the new settings
        b = backend("pcan", "PCAN_USBBUS1", bitrate=125_000)
        b.open()
        try:
            b.apply(BusSettings(bitrate=500_000, listen_only=False))
            assert sb.made[-1].kw["bitrate"] == 500_000 and b.settings.bitrate == 500_000
            e = raises(NotSupported, b.apply, BusSettings(bitrate=500_000, one_shot=True))
            assert "one-shot" in str(e), e
        finally:
            b.close()
    print("control: flush, a flush that fails, an interface without one, restart by "
          "opening again, a failing shutdown, a failing status, apply  OK")


def main():
    if not need("can", what="the python-can backend on scripted python-can interfaces"):
        print("\nPASS: python-can backend, other interfaces (skipped)")
        return
    _define_interfaces()
    test_open_arguments()
    test_open_failures()
    test_receive()
    test_send()
    test_flush_restart_close()
    print("\nPASS: python-can backend, other interfaces")


if __name__ == "__main__":
    main()
