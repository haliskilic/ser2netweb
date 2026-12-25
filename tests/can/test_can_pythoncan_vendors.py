"""python-can's own interface classes under the python-can backend (can/pythoncan.py), each on
a stand-in for its vendor's driver: what the adapter is really told.

  * PCAN (PcanBus on a stand-in PCANBasic): bit rates python-can has no preset for (it would
    open the adapter at 500 kbit/s) go as register values of the right rate; CAN FD opens,
    with the segments given as adapter arguments left alone;
  * SLCAN (slcanBus on a loop:// port): the CAN FD bit rates (those the segments give, where
    there are any) reach the adapter and the bus takes CAN FD
    frames; a data bit rate it has no command for runs classic CAN, said;
  * Vector (VectorBus on a stand-in XL driver) and IXXAT: an adapter picked from the list
    opens that device, a serial number no interface can use is said;
  * socketcan on vcan0: another local program's frames are shown, this bus's own once;
  * gs_usb (GsUsbBus on a stand-in gs_usb package): a sent frame is shown once; an unplugged
    adapter is noticed, by a failed send or by reads that end at once, and comes back when
    it is plugged in again.

Run: python3 tests/can/test_can_pythoncan_vendors.py
"""
import collections
import logging
import os
import sys
import threading
import time
import types
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need

from ser2netweb import envvars
from ser2netweb.can import pythoncan as pc
from ser2netweb.can.backend import AdapterMissing, NotSupported, make_backend
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import F_BRS, F_FD, F_TX, ORIGIN_LOCAL, TxRequest
from ser2netweb.can.hub import CanHub, CollectSink

LOG = []


def _config(interface, channel, args=None, serial="", tx=None, **bus):
    return CanBusConfig.from_dict({
        "name": "vendor", "adapter": {"backend": "pythoncan", "match": {"serial": serial},
                                      "pythoncan": {"interface": interface, "channel": channel,
                                                    "args": args or {}}},
        "bus": {"listen_only": False, **bus}, "tx": {"enabled": True, **(tx or {})}})


def _backend(*a, **kw):
    LOG.clear()
    return make_backend(_config(*a, **kw), LOG.append)


def _wait(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


# ---------------------------------------------------------------------------- PCAN
def _pcan_fake(basic, calls):
    class Fake:
        def GetValue(self, _handle, what):
            return basic.PCAN_ERROR_OK, b"4.6.0" if what == basic.PCAN_API_VERSION else 0

        def SetValue(self, *_a):
            return basic.PCAN_ERROR_OK

        def Initialize(self, _handle, rate, *_a):
            calls.append(rate.value)
            return basic.PCAN_ERROR_OK

        def InitializeFD(self, _handle, text):
            calls.append(text.decode())
            return basic.PCAN_ERROR_OK if text else basic.PCAN_ERROR_ILLPARAMVAL

        def Uninitialize(self, *_a):
            return basic.PCAN_ERROR_OK

        def GetErrorText(self, *_a):
            return basic.PCAN_ERROR_OK, b"A parameter value is invalid"

        def Read(self, _handle):
            return basic.PCAN_ERROR_QRCVEMPTY, None, None

        ReadFD = Read

    return Fake


def _btr_rate(btr):
    """The bit rate of SJA1000 register values (PCAN's, 8 MHz)."""
    btr0, btr1 = btr >> 8, btr & 0xFF
    return 8_000_000 / (((btr0 & 0x3F) + 1) * (3 + (btr1 & 0x0F) + (btr1 >> 4 & 7)))


def test_pcan():
    import can.interfaces.pcan.basic as basic
    import can.interfaces.pcan.pcan as pcan
    assert set(basic.PCAN_BITRATES) == pc.PCAN_RATES, "python-can's presets changed"
    calls = []

    def opened(*a, **kw):
        calls.clear()
        b = _backend("pcan", "PCAN_USBBUS1", *a, **kw)
        b.open()
        warnings = b.link_info().detail["warnings"]
        b.close()
        assert len(calls) == 1, calls
        return calls[0], warnings

    with mock.patch.object(pcan, "PCANBasic", _pcan_fake(basic, calls)), \
            mock.patch.object(pcan, "HAS_EVENTS", False):
        for rate in (83_333, 33_333, 62_500, 400_000, 95_238):
            btr, warnings = opened(bitrate=rate)
            assert abs(_btr_rate(btr) - rate) < rate / 1000, (rate, hex(btr), _btr_rate(btr))
            assert not warnings, warnings
        assert opened(bitrate=500_000)[0] == basic.PCAN_BAUD_500K.value
        assert opened(bitrate=83_000)[0] == basic.PCAN_BAUD_83K.value
        # a sample point that no timing at this rate has: the rate is still right, and said
        btr, warnings = opened(bitrate=83_333, sample_point=0.8, sjw=4)
        assert abs(_btr_rate(btr) - 83_333) < 100, hex(btr)
        # no timing at all: refused, not another rate
        b = _backend("pcan", "PCAN_USBBUS1", bitrate=777_777)
        try:
            b.open()
            raise AssertionError(f"opened at {calls[-1]}")
        except NotSupported as e:
            assert "777777" in str(e) or "clock" in str(e), e
        # CAN FD: the segments PCANBasic asks for, also with the sample points
        for bus in ({}, {"sample_point": 0.8, "data_sample_point": 0.8}):
            text, warnings = opened(fd=True, bitrate=500_000, data_bitrate=2_000_000, **bus)
            v = dict(part.split("=") for part in text.replace(" ", "").split(","))
            v = {k: int(n) for k, n in v.items()}
            for phase, rate in (("nom", 500_000), ("data", 2_000_000)):
                bit = v[f"{phase}_brp"] * (1 + v[f"{phase}_tseg1"] + v[f"{phase}_tseg2"])
                assert v["f_clock"] == rate * bit, (phase, v)
            assert not warnings, warnings
        given = {"f_clock_mhz": 80, "nom_brp": 2, "nom_tseg1": 63, "nom_tseg2": 16, "nom_sjw": 16,
                 "data_brp": 2, "data_tseg1": 15, "data_tseg2": 4, "data_sjw": 4}
        text, _w = opened(given, fd=True, bitrate=500_000, data_bitrate=2_000_000)
        assert "nom_brp=2, nom_tseg1=63" in text and "data_tseg1=15" in text, text
    print("PCAN: bit rates without a preset as register values, CAN FD with its segments  OK")


# ---------------------------------------------------------------------------- SLCAN
def test_slcan_fd():
    import can.interfaces.slcan as slcan
    written = []
    with mock.patch.object(slcan.slcanBus, "_write", lambda self, text: written.append(text)):
        def opened(args=None, **bus):
            written.clear()
            b = _backend("slcan", "loop://", {"sleep_after_open": 0, **(args or {})},
                         **{"bitrate": 500_000, **bus})
            b.open()
            return b, b.link_info()

        b, info = opened(fd=True, data_bitrate=2_000_000)
        assert "Y2" in written and "S6" in written, written
        assert "fd" in info.caps and not info.detail["warnings"], (info.caps, info.detail)
        b.send(0x123, F_FD | F_BRS, 12, bytes(12))
        assert written[-1] == "b1239" + "00" * 12, written[-1]
        b.close()
        # every bit rate python-can has a command for, as asked, whatever the clock makes of it
        for rate, command in slcan.slcanBus._BITRATES.items():
            for data in (2_000_000, 5_000_000):
                for args in ({}, {"f_clock": 80_000_000}):
                    b, info = opened(args, bitrate=rate, fd=True, data_bitrate=data)
                    assert command in written and f"Y{data // 10**6}" in written, (rate, written)
                    assert "fd" in info.caps and not info.detail["warnings"], (rate, info.detail)
                    b.close()
        b, info = opened(fd=True, data_bitrate=2_000_000, sample_point=0.8, data_sample_point=0.75)
        assert "S6" in written and "fd" in info.caps, (info.caps, written)
        assert ["sample point" in w for w in info.detail["warnings"]] == [True], info.detail
        b.close()
        # a time quantum and segments: the bit rate is what they give, not the field's
        nom250 = {"tq": 100, "prop_seg": 17, "phase_seg1": 14, "phase_seg2": 8}
        nom500 = {"tq": 13, "prop_seg": 79, "phase_seg1": 48, "phase_seg2": 32}   # (12.5 ns)
        data2 = {"data_tq": 25, "data_prop_seg": 7, "data_phase_seg1": 7, "data_phase_seg2": 5}
        data5 = {"data_tq": 13, "data_prop_seg": 5, "data_phase_seg1": 6, "data_phase_seg2": 4}
        for segments, field, data_field, want in (
                ({**nom250, **data2}, 500_000, 2_000_000, ("S5", "Y2")),
                ({**nom250, **data5}, 500_000, 2_000_000, ("S5", "Y5")),
                ({**nom500, **data2}, 250_000, 4_000_000, ("S6", "Y2")),
                ({**nom250, **data2}, 0, 0, ("S5", "Y2")),
                (nom250, 500_000, 5_000_000, ("S5", "Y5")),
                (data5, 500_000, 2_000_000, ("S6", "Y5"))):
            for args in ({}, {"f_clock": 80_000_000}):
                b, info = opened(args, fd=True, bitrate=field, data_bitrate=data_field, **segments)
                rates = tuple(w for w in written if w[0] in "SY")
                assert rates == want, (rates, want, segments, args)
                assert "fd" in info.caps and len(info.detail["warnings"]) == 1, info.detail
                b.close()
        # ... also where the data bit rate they give has no command (4 Mbit/s: classic CAN)
        data4 = {"data_tq": 25, "data_prop_seg": 3, "data_phase_seg1": 3, "data_phase_seg2": 3}
        for args in ({}, {"f_clock": 80_000_000}):
            b, info = opened(args, fd=True, **nom250, **data4)
            assert "S5" in written and "fd" not in info.caps, (info.caps, written)
            assert any("classic CAN" in w and "4000000" in w for w in info.detail["warnings"]), \
                info.detail
            b.close()
        b, info = opened(fd=True, data_bitrate=4_000_000)
        assert "fd" not in info.caps and "S6" in written, (info.caps, written)
        assert any("classic CAN" in w and "4000000" in w for w in info.detail["warnings"]), \
            info.detail
        b.close()
        b, info = opened()
        assert "fd" not in info.caps and not info.detail["warnings"], info.detail
        b.close()
        # classic CAN: the rate of the segments too, with and without the clock
        for segments, field, want in ((nom250, 500_000, "S5"), (nom500, 250_000, "S6"),
                                      (nom250, 0, "S5"), ({**nom250, **data5}, 500_000, "S5")):
            b, info = opened(bitrate=field, **segments)
            assert [w for w in written if w[:1] in ("S", "Y")] == [want], (written, segments)
            assert len(info.detail["warnings"]) == 1 and "segments give" in \
                info.detail["warnings"][0], info.detail
            b.close()
    print("SLCAN: the CAN FD data bit rate reaches the adapter, one it can't set is said  OK")


def test_send_does_not_wait():
    """neoVI (until somebody acknowledges) and NI-XNET (until there is room) wait without a
    limit when python-can is given none."""
    for interface, want in (("neovi", 0), ("nixnet", 0), ("virtual", None)):
        b = _backend("virtual", f"wait-{interface}", bitrate=500_000)
        b.open()
        got = []
        with mock.patch.object(b._bus, "send", lambda msg, timeout: got.append(timeout)):
            b.interface = interface
            b.send(0x100, 0, 1, b"\x01")
        b.interface = "virtual"
        b.close()
        assert got == [want], (interface, got)
    print("neoVI and NI-XNET: a frame is handed over without waiting  OK")


# ---------------------------------------------------------------------------- Vector, IXXAT
def test_picked_device():
    import can
    import can.interfaces.vector.canlib as vec

    devices = [types.SimpleNamespace(channel_index=i, serial_number=serial, hw_channel=hw,
                                     bus_params=None)
               for i, (serial, hw) in enumerate(((11111, 0), (11111, 1), (22222, 0), (22222, 1)))]
    found = [{"interface": "vector", "channel": d.hw_channel, "serial": d.serial_number,
              "channel_index": d.channel_index} for d in devices]
    found += [{"interface": "ixxat", "channel": 0, "unique_hardware_id": hw}
              for hw in ("HW111111", "HW222222")]
    found += [{"interface": "neovi", "serial": "V20001"}, {"interface": "pcan", "channel": "P1"}]
    with mock.patch.object(can, "detect_available_configs", lambda interfaces=None, timeout=5:
                           found):
        listed = pc.list_adapters(max_age=0)
    pc._list_cache.clear()
    listed = [a for a in listed if a["interface"] != "kvaser"]
    assert [a["adapter"]["match"]["serial"] for a in listed] == [
        "11111", "11111", "22222", "22222", "HW111111", "HW222222", "V20001", ""], listed
    driver = mock.MagicMock()
    with mock.patch.object(vec, "xldriver", driver), mock.patch.object(vec, "HAS_EVENTS", False), \
            mock.patch.object(vec, "get_channel_configs", lambda: devices):
        pick = listed[3]["adapter"]
        b = _backend("vector", pick["pythoncan"]["channel"], {"_testing": True},
                     serial=pick["match"]["serial"])
        b.open()
        mask, b._bus.shutdown = b._bus.mask, lambda: None
        b.close()
        assert mask == 0b1000, bin(mask)
    # what the other interfaces are asked for
    opened = []

    class Bus(can.BusABC):
        def __init__(self, channel=None, **kw):
            opened.append({"channel": channel, **kw})
            super().__init__(channel)

        def _recv_internal(self, timeout):
            return None, False

        def send(self, msg, timeout=None):
            pass

    def kwargs(interface, args=None, serial="HW222222"):
        b = _backend(interface, "0", args, serial=serial)
        with mock.patch.object(can, "Bus", lambda interface, ignore_config, **kw: Bus(**kw)):
            b.open()
        warnings = b.link_info().detail["warnings"]
        b.close()
        return opened[-1], warnings

    assert kwargs("ixxat")[0]["unique_hardware_id"] == "HW222222"
    assert kwargs("neovi")[0]["serial"] == "HW222222"
    assert kwargs("ixxat", {"unique_hardware_id": "HW9"})[0]["unique_hardware_id"] == "HW9"
    kw, warnings = kwargs("canalystii")
    assert "serial" not in kw and any("HW222222 is not used" in w for w in warnings), warnings
    assert not kwargs("canalystii", serial="")[1]
    # Vector: one that is no number is said and the channel opened, as 3.12.0 did
    kw, warnings = kwargs("vector", serial="VN1630")
    assert "serial" not in kw and kw["channel"] == 0, kw
    assert any("VN1630 is not used" in w for w in warnings), warnings
    assert kwargs("vector", serial="22222")[0]["serial"] == 22222
    print("an adapter picked from the list: Vector, IXXAT and neoVI open that device, a serial "
          "number of no use is said  OK")


def test_socketcan_local_frames():
    """python-can's socketcan says is_rx=False for the frames of other programs of this
    computer: shown as local ones; what the bus sends itself is shown once."""
    if not os.path.exists("/sys/class/net/vcan0"):
        assert envvars.get("SER2NETWEB_VCAN_TESTS") != "1", "no vcan0"
        print("SKIP python-can's socketcan: no vcan0")
        return
    import socket
    import struct
    for args in ({}, {"receive_own_messages": True}):
        hub = CanHub(_config("socketcan", "vcan0", args, manage=False),
                     log=logging.getLogger("vendor-local"))
        sink = CollectSink()
        hub.start()
        other = socket.socket(socket.PF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
        try:
            session = hub.open_session("api", "u", "operator", "", True, sink, want_own=True)
            assert _wait(lambda: hub.state == "running"), hub.snapshot()
            other.bind(("vcan0",))
            other.send(struct.pack("=IB3x8s", 0x321, 2, b"\1\2"))
            hub.submit(session, [TxRequest(1, 0x322, 0, 1, b"\3", 0, 0)])
            assert _wait(lambda: {0x321, 0x322} <= {f.can_id for f in sink.all_frames()}), \
                sink.all_frames()
            time.sleep(0.3)     # (an echo too many would come now)
            got = sorted((f.can_id, f.data) for f in sink.all_frames())
            assert got == [(0x321, b"\1\2"), (0x322, b"\3")], (args, got)
            f = next(f for f in sink.all_frames() if f.can_id == 0x321)
            assert f.origin == ORIGIN_LOCAL and f.flags & F_TX, f
        finally:
            other.close()
            hub.stop()
    print("socketcan: another local program's frame is shown, one of its own once  OK")


def test_search_that_fails():
    """One interface whose search raises hides no other adapter."""
    import can
    asked = []

    def search(interfaces=None, timeout=5.0):
        asked.append(tuple(interfaces))
        if "ixxat" in interfaces:
            raise RuntimeError("a device that can't be opened")
        return [{"interface": "pcan", "channel": "P1"}] if "pcan" in interfaces else []

    with mock.patch.object(can, "detect_available_configs", search):
        found = pc.list_adapters(max_age=0)
        pc._list_cache.clear()
        assert [a["interface"] for a in found if a["interface"] != "kvaser"] == ["pcan"], found
        assert asked[1:] == [(i,) for i in pc.DETECT_INTERFACES], asked
        asked.clear()
        pc.list_adapters(timeout=0, max_age=0)      # (no time left for them one by one)
        pc._list_cache.clear()
        assert len(asked) == 1, asked
    print("adapter list: an interface whose search fails is left out alone  OK")


# ---------------------------------------------------------------------------- gs_usb
class _UsbDevice:
    """The gs_usb package's GsUsb: a sent frame comes back with its echo_id; reads never
    raise, and end at once once the device is gone."""
    queue = collections.deque()
    cv = threading.Condition()
    gone = False
    address = 5
    reads = 0
    started = 0
    device_capability = types.SimpleNamespace(fclk_can=48_000_000)

    def __init__(self):
        self.bus, self.address = 1, _UsbDevice.address

    @staticmethod
    def scan():
        return [] if _UsbDevice.gone else [_UsbDevice()]

    def missing(self):
        return _UsbDevice.gone or self.address != _UsbDevice.address

    def set_timing(self, **_kw):
        pass

    def set_bitrate(self, _rate):
        pass

    def start(self):
        _UsbDevice.started += 1

    def stop(self):
        pass

    def read(self, frame=None, timeout_ms=1):
        _UsbDevice.reads += 1
        if self.missing():
            return False
        with self.cv:
            self.cv.wait_for(lambda: self.queue or self.missing(), timeout_ms / 1000)
            if not self.queue or self.missing():
                return False
            sent = self.queue.popleft()
        frame.__dict__.update(sent.__dict__)
        return True

    def send(self, frame):
        if self.missing():
            raise sys.modules["usb"].core.USBError(19, "No such device")
        with self.cv:
            self.queue.append(frame)
            self.cv.notify_all()

    @classmethod
    def unplug(cls):
        with cls.cv:
            cls.gone = True
            cls.address += 1
            cls.cv.notify_all()


def _gs_usb_package():
    class USBError(OSError):
        pass

    class GsUsbFrame:
        def __init__(self):
            self.echo_id = self.can_id = self.can_dlc = self.timestamp_us = 0
            self.data = b""

        arbitration_id = property(lambda s: s.can_id & 0x1FFFFFFF)
        is_extended_id = property(lambda s: bool(s.can_id >> 31))
        is_remote_frame = property(lambda s: bool(s.can_id >> 30 & 1))
        is_error_frame = property(lambda s: bool(s.can_id >> 29 & 1))
        timestamp = property(lambda s: s.timestamp_us / 1e6)

    core = types.ModuleType("usb.core")
    core.USBError = USBError
    usb = types.ModuleType("usb")
    usb.core = core
    modules = {"usb": usb, "usb.core": core}
    for name, attrs in (
            ("gs_usb", {}), ("gs_usb.gs_usb", {"GsUsb": _UsbDevice}),
            ("gs_usb.constants", {"CAN_EFF_FLAG": 1 << 31, "CAN_ERR_FLAG": 1 << 29,
                                  "CAN_MAX_DLC": 8, "CAN_RTR_FLAG": 1 << 30}),
            ("gs_usb.gs_usb_frame", {"GS_USB_NONE_ECHO_ID": 0xFFFFFFFF,
                                     "GsUsbFrame": GsUsbFrame})):
        modules[name] = types.ModuleType(name)
        modules[name].__dict__.update(attrs)
    return modules


def test_gs_usb():
    log = logging.getLogger("test_can_pythoncan_vendors")
    log.setLevel(logging.CRITICAL)
    with mock.patch.dict(sys.modules, _gs_usb_package()):
        sys.modules.pop("can.interfaces.gs_usb", None)
        hub = CanHub(_config("gs_usb", "0", bitrate=500_000), log=log)
        hub.reopen_s = 0.1
        hub.start()
        try:
            assert _wait(lambda: hub.state == "running"), hub.snapshot()["error"]
            sink = CollectSink()
            s = hub.open_session("web", "u", "operator", "", True, sink, want_own=True)
            for i in range(20):
                hub.submit(s, [TxRequest(i + 1, 0x123, 0, 2, bytes([i, 0]), 0, 0)])
            assert _wait(lambda: len(sink.of_kind("tx")) == 20), sink.of_kind("tx")
            assert _wait(lambda: not _UsbDevice.queue)
            # (a frame that comes in after the echoes: they have been read by then)
            other = sys.modules["gs_usb.gs_usb_frame"].GsUsbFrame()
            other.echo_id, other.can_id, other.can_dlc, other.data = 0xFFFFFFFF, 0x77, 1, b"\x01"
            _UsbDevice().send(other)
            assert _wait(lambda: any(f.can_id == 0x77 for f in sink.all_frames()))
            frames = [f for f in sink.all_frames() if f.can_id == 0x123]
            assert len(frames) == 20, f"{len(frames)} frames shown of 20 sent"
            assert hub.snapshot()["totals"]["tx"] == 20, hub.snapshot()["totals"]
            # unplugged on a quiet bus: noticed by the reads, without asking all the time
            started = _UsbDevice.started
            _UsbDevice.unplug()
            assert _wait(lambda: hub.state != "running"), "an unplugged adapter not noticed"
            assert "no longer plugged in" in hub.snapshot()["error"] or \
                "Cannot find device" in hub.snapshot()["error"], hub.snapshot()["error"]
            assert _UsbDevice.started == started, "opened a device that is gone"
            _UsbDevice.gone = False
            assert _wait(lambda: hub.state == "running" and hub.link().up), hub.snapshot()["error"]
        finally:
            hub.stop()
        # unplugged and noticed by a send first
        b = _backend("gs_usb", "0", bitrate=500_000)
        b.open()
        _UsbDevice.unplug()
        try:
            b.send(0x1, 0, 1, b"\x01")
            raise AssertionError("sent to a device that is gone")
        except AdapterMissing:
            pass
        try:
            b.recv(0.2)
            raise AssertionError("the reader was not told")
        except AdapterMissing as e:
            assert "stopped taking frames" in str(e), e
        b.close()
        # reads that end early while the device is there: a pause after each, no error
        _UsbDevice.gone = False
        b = _backend("gs_usb", "0", bitrate=500_000)
        b.open()
        b._bus.gs_usb.read = lambda frame=None, timeout_ms=1: calls.append(timeout_ms) and False
        calls = []
        for _i in range(5):
            assert b.recv(0.1) == []
        waits = [t for t in calls if t > 20]
        assert len(waits) < 100, f"{len(waits)} reads in 0.5 s"
        b.close()
    print("gs_usb: a sent frame shown once; an unplugged adapter noticed by the reader and by "
          "a send, back when plugged in again  OK")


def main():
    logging.getLogger("can").setLevel(logging.CRITICAL)
    if not need("can", what="python-can's interfaces on stand-in drivers"):
        return
    test_pcan()
    test_slcan_fd()
    test_send_does_not_wait()
    test_picked_device()
    test_socketcan_local_frames()
    test_search_that_fails()
    test_gs_usb()
    print("\nPASS: python-can's own interfaces on stand-in drivers")


if __name__ == "__main__":
    main()
