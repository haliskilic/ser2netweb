"""The python-can CAN backend (ser2netweb/can/pythoncan.py, kvaser.py, errframe.py).

Without python-can: the backend says how to install it (always checked). With it:
  * python-can's virtual bus end to end: classic, extended, remote and CAN FD frames (BRS,
    ESI, 64 bytes), own echoes in order (own=True, F_TX) and nobody else's, recv batches
    of at most 256, listen-only refusing to send, error frames passed through in the
    linux/can/error.h layout and bus errors left out with berr_reporting off, apply()
    reopening the bus, flush, restart, close;
  * python-can's own KvaserBus on a stand-in for CANlib (_fake_canlib.py) with the
    behaviour the backend relies on: handles opened with canOPEN_ACCEPT_LARGE_DLC (DLC
    9..15 kept), own echoes told from another program's frames, overruns counted, error
    frames translated, status / counters / bus load from a status handle of the thread
    that asks (never used from another thread), the settings read back: another program
    holding init access (bit rate and silent mode ignored without an error) is reported,
    and a channel that does not take listen-only while nobody else uses it is closed
    again; when that program lets go while a hub sends, the bus is opened again inside
    the hub's reset_guard and transmission goes on; silent mode set on the handle that
    has init access; bus-off restarted after restart_ms, or held until a restart by hand
    with restart_ms 0 (also while another program keeps the channel on bus); python-can's
    handles closed after a failed open or close (none keeps init access), and no status
    handle opened into a closed link; the 32-bit time stamp wrap; flush, a full queue,
    serial number matching, the adapter list; the modes for driver tests CANlib has
    (non-ISO CAN FD, a DLC of 9..15 sent in cc-len8-dlc mode, triple sampling read back,
    TDC the adapter's own) and the reasons for the rest (also for python-can's other
    interfaces, TDC off among them); triple sampling at 10 kbit/s and the presets 62/83,
    and put down to the device only for its own refusal (not a timing it refuses, a
    channel another program holds in CAN FD mode or has on bus), per device; a bus stored
    with loopback opens and sends nothing;
  * the adapter list's search keeps python-can's notes about its optional interfaces
    (WARNINGs at their import and while they look) out of the ser2netweb log: they go on
    as DEBUG, while errors, the search's own timeout warning and other threads' records
    stay as they are (a fresh interpreter's real search, and a scripted one);
  * the pure parts: bit timing arguments, error frames of state changes, EAN and version
    decoding, time stamps; and the undocumented parts of python-can's kvaser interface the
    backend relies on, read from its source.
The real CANlib is not on the test machines: what only the hardware can show is listed in
the report of this backend. Run: python3 tests/can/test_can_pythoncan.py
"""
import concurrent.futures
import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need

from ser2netweb.can import errframe
from ser2netweb.can import kvaser as kv
from ser2netweb.can import pythoncan as pc
from ser2netweb.can.backend import (AdapterMissing, BackendError, BusSettings, NotPermitted,
                                    NotSupported, TxQueueFull, make_backend)
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                                  F_RAW_DLC_SHIFT, F_TX, raw_dlc)

# python-can's kvaser module warns on import that CANlib is not there (it is not, here)
logging.getLogger("can").setLevel(logging.ERROR)
LOG = []
_names = iter(range(1, 10**6))


def bus_config(interface="virtual", channel=None, **bus):
    cfg = CanBusConfig(name="test")
    cfg.adapter.backend = "pythoncan"
    cfg.adapter.pythoncan.interface = interface
    cfg.adapter.pythoncan.channel = channel if channel is not None else f"s2n-test-{next(_names)}"
    for k, v in bus.items():
        if k == "serial":
            cfg.adapter.match.serial = v
        elif k == "args":
            cfg.adapter.pythoncan.args = v
        else:
            setattr(cfg.bus, k, v)
    return cfg


def backend(cfg):
    b = make_backend(cfg, LOG.append)
    assert isinstance(b, pc.PythonCanBackend), b
    return b


def recv_all(b, count, timeout=5.0):
    out = []
    end = time.monotonic() + timeout
    while len(out) < count and time.monotonic() < end:
        out.extend(b.recv(0.2))
    return out


def eventually(check, timeout=5.0):
    end = time.monotonic() + timeout
    while True:
        result = check()
        if result or time.monotonic() > end:
            return result
        time.sleep(0.02)


# ---------------------------------------------------------------------------- pure parts
def test_without_python_can():
    saved = sys.modules.get("can")
    sys.modules["can"] = None     # import can -> ModuleNotFoundError, as when it is missing
    try:
        try:
            pc.load_can()
        except NotSupported as e:
            text = str(e)
        else:
            raise AssertionError("load_can() without python-can did not raise")
        assert "pip install python-can" in text and "not installed" in text, text
        assert pc.problem() == text
        assert pc.list_adapters(max_age=0) == []
        b = backend(bus_config(listen_only=False))
        try:
            b.open()
        except NotSupported as e:
            assert "pip install python-can" in str(e), e
        else:
            raise AssertionError("open() without python-can did not raise")
    finally:
        if saved is None:
            sys.modules.pop("can", None)
        else:
            sys.modules["can"] = saved
    print("without python-can: NotSupported with 'pip install python-can'; no adapters  OK")


def test_error_frames():
    can_id, data = errframe.state_frame("error-active", "error-warning", 100, 3)
    assert can_id == CAN_ERR_FLAG | errframe.CAN_ERR_CRTL | errframe.CAN_ERR_CNT, hex(can_id)
    assert data == bytes([0, errframe.CAN_ERR_CRTL_TX_WARNING, 0, 0, 0, 0, 100, 3]), data
    can_id, data = errframe.state_frame("error-warning", "error-passive", 5, 130)
    assert data[1] == errframe.CAN_ERR_CRTL_RX_PASSIVE and data[6:] == bytes([5, 130]), data
    can_id, data = errframe.state_frame("error-passive", "bus-off", 255, 0)
    assert can_id & errframe.CAN_ERR_BUSOFF and data[6] == 255, (hex(can_id), data)
    can_id, data = errframe.state_frame("bus-off", "error-active", 0, 0)
    assert can_id & errframe.CAN_ERR_RESTARTED and data[1] == errframe.CAN_ERR_CRTL_ACTIVE
    can_id, data = errframe.state_frame("error-active", "error-passive")    # counters unknown
    assert data[1] == errframe.CAN_ERR_CRTL_TX_PASSIVE | errframe.CAN_ERR_CRTL_RX_PASSIVE
    assert not can_id & errframe.CAN_ERR_CNT
    assert errframe.state_frame("error-active", "error-active") is None
    assert errframe.state_frame("error-active", "unknown") is None
    # CANlib error frames and single-shot outcomes
    can_id, data = pc.kvaser_error_frame(kv.canMSG_ERROR_FRAME | kv.canMSGERR_STUFF
                                         | kv.canMSGERR_CRC | kv.canMSGERR_BIT1)
    assert can_id == CAN_ERR_FLAG | errframe.CAN_ERR_BUSERROR | errframe.CAN_ERR_PROT
    assert data[2] == errframe.CAN_ERR_PROT_STUFF | errframe.CAN_ERR_PROT_BIT1, data
    assert data[3] == errframe.CAN_ERR_PROT_LOC_CRC_SEQ, data
    can_id, data = pc.kvaser_error_frame(kv.canMSG_TXNACK)
    assert can_id & errframe.CAN_ERR_ACK and data[3] == errframe.CAN_ERR_PROT_LOC_ACK
    assert errframe.is_bus_error(pc.kvaser_error_frame(kv.canMSG_ERROR_FRAME)[0])
    assert not errframe.is_bus_error(CAN_ERR_FLAG | errframe.CAN_ERR_CRTL)
    assert not errframe.is_bus_error(errframe.restarted_frame()[0])
    print("error frames: state changes as Linux, CANlib error frames, bus error test  OK")


def test_decoding():
    assert kv.decode_ean(int("7330130014244", 16).to_bytes(8, "little")) == "73-30130-01424-4"
    assert kv.decode_ean(bytes(8)) == ""
    assert kv.decode_ean(b"\xff" * 8) == "ff" * 8
    assert kv.version4((3 << 48) | (25 << 32) | 753) == "3.25.0.753"
    assert kv.state_of(kv.canSTAT_ERROR_ACTIVE) == "error-active"
    assert kv.state_of(kv.canSTAT_ERROR_WARNING | kv.canSTAT_ERROR_ACTIVE) == "error-warning"
    assert kv.state_of(kv.canSTAT_ERROR_PASSIVE) == "error-passive"
    assert kv.state_of(kv.canSTAT_BUS_OFF | kv.canSTAT_ERROR_PASSIVE) == "bus-off"
    assert kv.state_of(0) == "unknown"
    assert kv.BusParams(500_000, 13, 2, 1).sample_point == 0.875
    # time stamps: epoch seconds near now are kept, anything else is the interface's own
    now = time.time_ns()
    assert pc.stamp(now / 1e9, now)[1] == 0 and abs(pc.stamp(now / 1e9, now)[0] - now) < 10**4
    assert pc.stamp(1234.5, now) == (now, 1_234_500_000_000)
    assert pc.stamp(0.0, now) == (now, 0)
    # device clock: 32-bit ticks of 10 us wrap every 11.9 h; quiet gaps of any length
    tick, mod = 10_000, 1 << 32
    clock = pc.DeviceClock(tick, 0, mod - 100, 0)
    assert clock.ticks(mod - 50, 32, 500 * tick) == mod - 50
    assert clock.ticks(30, 32, 1000 * tick) == mod + 30            # wrapped once
    assert clock.ticks(10, 32, 1000 * tick + 3 * mod * tick) == 4 * mod + 10   # 3 more, quiet
    assert clock.ticks(mod - 5, 32, 1000 * tick + 3 * mod * tick) == 3 * mod + mod - 5  # older
    clock.correct(5 * 10**6)                 # 5 ms off: moves by 1 ms at most
    assert clock.offset_ns == 10**6 and clock.drift_ns == 5 * 10**6
    clock.correct(20 * 10**9)                # the computer's clock stepped: at once
    assert clock.offset_ns == 20 * 10**9
    print("decoding: EAN, versions, status, sample point, time stamps, 32-bit wrap  OK")


def test_timing_kwargs():
    import can
    s = BusSettings(bitrate=500_000)
    assert pc.kvaser_timing_kwargs(s, can) == {"bitrate": 500_000}
    s = BusSettings(bitrate=500_000, sample_point=0.75, sjw=2)
    kw = pc.kvaser_timing_kwargs(s, can)
    assert kw["bitrate"] == 500_000 and kw["sjw"] == 2, kw
    assert round((1 + kw["tseg1"]) / (1 + kw["tseg1"] + kw["tseg2"]), 3) == 0.75, kw
    assert (8_000_000 // 500_000) % (1 + kw["tseg1"] + kw["tseg2"]) == 0, kw
    kw = pc.kvaser_timing_kwargs(BusSettings(bitrate=20_000), can)   # no CANlib preset
    assert kw["bitrate"] == 20_000 and "tseg1" in kw, kw
    s = BusSettings(tq=125, prop_seg=5, phase_seg1=6, phase_seg2=4)   # 16 quanta of 125 ns
    kw = pc.kvaser_timing_kwargs(s, can)
    assert kw == {"bitrate": 500_000, "tseg1": 11, "tseg2": 4, "sjw": 2, "no_samp": 1}, kw
    # triple sampling: noSamp 3, always with the quanta (a preset is CANlib's own timing)
    kw = pc.kvaser_timing_kwargs(BusSettings(bitrate=500_000, triple_sampling=True), can)
    assert kw["bitrate"] == 500_000 and kw["no_samp"] == 3 and "tseg1" in kw, kw
    s = BusSettings(tq=125, prop_seg=5, phase_seg1=6, phase_seg2=4, triple_sampling=True)
    assert pc.kvaser_timing_kwargs(s, can)["no_samp"] == 3
    # ... at every CANlib preset, the low ones too: 10 kbit/s needs a prescaler of 50 at 8
    # MHz (python-can's search stops at 32), and canBITRATE_62K / _83K run at 62.5 and
    # 83.333 kbit/s (python-can's 62000 and 83000 fit no quanta)
    for asked, rate in ((10_000, 10_000), (62_000, 62_500), (83_000, 83_333), (50_000, 50_000),
                        (1_000_000, 1_000_000)):
        kw = pc.kvaser_timing_kwargs(BusSettings(bitrate=asked, triple_sampling=True), can)
        quanta = 1 + kw["tseg1"] + kw["tseg2"]
        assert kw["bitrate"] == rate and kw["no_samp"] == 3 and 8 <= quanta <= 25, (asked, kw)
        brp = round(8_000_000 / (rate * quanta))      # (CANlib's to find, on its clock)
        assert abs(8_000_000 / (brp * quanta) - rate) <= rate / 256, (asked, kw)
        assert 1 <= kw["sjw"] <= min(kw["tseg2"], 4) and kw["tseg1"] <= 16, (asked, kw)
    kw = pc.kvaser_timing_kwargs(BusSettings(bitrate=10_000, sample_point=0.75), can)
    assert kw["bitrate"] == 10_000 and (1 + kw["tseg1"]) / (1 + kw["tseg1"] + kw["tseg2"]) == 0.75
    kw = pc.kvaser_timing_kwargs(BusSettings(bitrate=83_000, sjw=1), can)
    assert kw["bitrate"] == 83_333 and kw["sjw"] == 1, kw
    assert pc.kvaser_classic_quanta(500_000, 0.875, 0, 8_000_000) == (13, 2, 2)
    try:
        pc.kvaser_classic_quanta(500_000, 0.875, 0, 1_000_000)     # 2 periods per bit
        raise AssertionError("quanta of a clock too slow for the bit rate")
    except NotSupported as e:
        assert "1000000 Hz" in str(e), e
    # CAN FD left to the adapter: what Linux's kvaser_usb runs the same Leaf at (the bit
    # rate switches at the nominal sample point, so it must be the same on every node;
    # CANlib's presets 500K_80P and 8M_60P are not), not CANlib's presets
    for (n, d), want in (((500_000, 2_000_000), ((2, 69, 10, 5), (2, 14, 5, 2), 75)),
                         ((1_000_000, 8_000_000), ((1, 59, 20, 10), (1, 6, 3, 1), 70))):
        kw = pc.kvaser_timing_kwargs(BusSettings(fd=True, bitrate=n, data_bitrate=d), can)
        t = kw["timing"]
        assert isinstance(t, can.BitTimingFd) and t.f_clock == 80_000_000, kw
        assert (t.nom_brp, t.nom_tseg1, t.nom_tseg2, t.nom_sjw) == want[0], t
        assert (t.data_brp, t.data_tseg1, t.data_tseg2, t.data_sjw) == want[1], t
        assert t.nom_bitrate == n and t.data_bitrate == d, t
        assert round(t.data_sample_point) == want[2], t
    assert pc.default_data_sample_point(8_000_000) == 0.7
    assert pc.default_data_sample_point(2_000_000) == 0.75
    s = BusSettings(fd=True, bitrate=500_000, data_bitrate=5_000_000, data_sample_point=0.75)
    kw = pc.kvaser_timing_kwargs(s, can)
    t = kw["timing"]
    assert isinstance(t, can.BitTimingFd) and t.f_clock == 80_000_000, kw
    assert t.nom_bitrate == 500_000 and t.data_bitrate == 5_000_000, t
    assert abs(t.data_sample_point - 75) < 3 and abs(t.nom_sample_point - 87.5) < 3, t
    try:
        pc.kvaser_timing_kwargs(BusSettings(fd=True, tq=25, prop_seg=1, phase_seg1=60,
                                            phase_seg2=18), can)
    except NotSupported as e:
        assert "both phases" in str(e), e
    else:
        raise AssertionError("FD segments of one phase only were taken")
    # any other interface: the timing only with its clock (adapter argument f_clock)
    kw, warnings = pc.generic_timing_kwargs(BusSettings(bitrate=250_000, sample_point=0.8), can)
    assert kw == {"bitrate": 250_000} and "f_clock" in warnings[0], (kw, warnings)
    kw, warnings = pc.generic_timing_kwargs(BusSettings(bitrate=250_000, sample_point=0.8), can,
                                            f_clock=40_000_000)
    assert isinstance(kw["timing"], can.BitTiming) and not warnings, kw
    assert kw["timing"].bitrate == 250_000 and abs(kw["timing"].sample_point - 80) < 3
    # listen-only switches
    assert pc._listen_kwargs(can, "kvaser", True) == {"driver_mode": False}
    assert pc._listen_kwargs(can, "pcan", True) == {"state": can.BusState.PASSIVE}
    assert pc._listen_kwargs(can, "vector", True) == {"listen_only": True}
    assert pc._listen_kwargs(can, "slcan", False) == {"listen_only": False}
    assert pc._listen_kwargs(can, "gs_usb", True) is None
    # what python-can passes on for the other interfaces: no mode for driver tests, no TDC
    # setting (TDC off included: the adapter would keep its own, said)
    fd = {"fd": True, "data_bitrate": 2_000_000}
    assert "TDC setting" in pc._test_modes_problem(BusSettings(**fd, tdc_mode="off"))
    assert pc._test_modes_problem(BusSettings(**fd)) == ""
    assert pc._test_modes_problem(BusSettings(tdc_mode="off")) == ""      # (classic: no TDC)
    print("bit timing: CANlib presets, quanta for 8 MHz (low and preset rates with triple "
          "sampling), segments, FD at 80 MHz, f_clock  OK")


def test_unsupported_choices():
    b = backend(bus_config("gs_usb", "0", listen_only=True))
    assert b.confirms_tx is False
    try:
        b.open()
    except NotSupported as e:
        assert "listen-only" in str(e), e
    else:
        raise AssertionError("gs_usb opened in listen-only")
    b = backend(bus_config("no-such-interface", "0", listen_only=False))
    try:
        b.open()
    except NotSupported as e:
        assert "no interface" in str(e), e
    else:
        raise AssertionError("an unknown interface opened")
    assert backend(bus_config("kvaser", "0")).confirms_tx is True
    assert backend(bus_config("pcan", "PCAN_USBBUS1")).confirms_tx is False
    b = backend(bus_config(listen_only=False, manage=False))
    try:
        b.apply(BusSettings(listen_only=False))
    except NotPermitted as e:
        assert "manage" in str(e), e
    else:
        raise AssertionError("apply() with manage off changed the adapter")
    print("refused: listen-only without a switch, unknown interface, apply with manage off  OK")


def test_python_can_internals():
    """What the backend relies on in python-can's kvaser interface that python-can does not
    document, read from its source (nothing of it run): a release that moves any of it
    fails here. KvaserBus.__init__ looks canOpenChannel and canSetBusOutputControl up as
    module globals (the backend wraps them while it opens a bus), opens the read handle
    first, sets the driver mode on the write handle before either goes on bus, sets the
    10 us timer scale and local echoes on the read handle, keeps _read_handle,
    _write_handle and _timestamp_offset; the library object is the module global
    __canlib; send() writes the write handle; flush_tx_buffer() flushes it."""
    import ast
    import inspect

    import can
    import can.interfaces.kvaser.canlib as kvmod
    tree = ast.parse(inspect.getsource(kvmod))
    assert any(isinstance(n, ast.Name) and n.id == "__canlib" and isinstance(n.ctx, ast.Store)
               for n in ast.walk(tree)), "__canlib is no module global of python-can's kvaser"
    assert kvmod.TIMESTAMP_RESOLUTION == kv.PYTHONCAN_TICK_US, kvmod.TIMESTAMP_RESOLUTION
    bus = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "KvaserBus")
    methods = {f.name: f for f in bus.body if isinstance(f, ast.FunctionDef)}

    def calls(func, name):
        return sorted(c.lineno for c in ast.walk(func) if isinstance(c, ast.Call)
                      and isinstance(c.func, ast.Name) and c.func.id == name)

    def stores(func):
        return {t.attr: t.lineno for n in ast.walk(func) if isinstance(n, ast.Assign)
                for t in n.targets if isinstance(t, ast.Attribute)
                and isinstance(t.value, ast.Name) and t.value.id == "self"}
    init = methods["__init__"]
    stored = stores(init)
    assert {"_read_handle", "_write_handle", "_timestamp_offset"} <= set(stored), stored
    opens = calls(init, "canOpenChannel")
    assert len(opens) == 2 and opens[0] == stored["_read_handle"] < stored["_write_handle"], \
        (opens, stored)
    mode = calls(init, "canSetBusOutputControl")
    assert mode and mode[0] < calls(init, "canBusOn")[0], mode
    text = ast.get_source_segment(inspect.getsource(kvmod), init) or ""
    for needed in ("canIOCTL_SET_TIMER_SCALE", "canIOCTL_SET_LOCAL_TXECHO",
                   "canIOCTL_SET_LOCAL_TXACK", "receive_own_messages", "single_handle",
                   "no_init_access", "accept_virtual", "driver_mode", "fd_non_iso",
                   "canOPEN_CAN_FD_NONISO", "no_samp"):
        assert needed in text, f"KvaserBus.__init__ no longer mentions {needed}"
    send = ast.get_source_segment(inspect.getsource(kvmod), methods["send"]) or ""
    assert "self._write_handle" in send and "canWrite" in send, send
    # a classic frame's DLC of 9..15 reaches canWrite as msg.dlc (with its 8 data bytes)
    assert "msg.dlc, flags" in " ".join(send.split()), send
    flush = ast.get_source_segment(inspect.getsource(kvmod), methods["flush_tx_buffer"]) or ""
    assert "self._write_handle" in flush and "canIOCTL_FLUSH_TX_BUFFER" in flush, flush
    # the backend closes the handles itself (release_kvaser): shutdown() does no more than
    # that, and BusABC.shutdown() marks a bus so that its __del__ closes nothing
    named = {c.func.id for c in ast.walk(methods["shutdown"])
             if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)}
    assert named == {"super", "canWriteSync", "canBusOff", "canClose"}, named
    assert "_is_shutdown" in inspect.getsource(can.BusABC.__del__)
    assert "self._is_shutdown = True" in inspect.getsource(can.BusABC.shutdown)
    assert kvmod.DRIVER_MODE_SILENT is False and kvmod.DRIVER_MODE_NORMAL is True
    assert callable(getattr(can, "detect_available_configs", None))
    print(f"python-can {can.__version__}: the kvaser interface's internals the backend uses  OK")


# ---------------------------------------------------------------------------- virtual bus
def test_virtual_bus():
    import can
    a_cfg = bus_config(listen_only=False, fd=True, data_bitrate=2_000_000)
    channel = a_cfg.adapter.pythoncan.channel
    a = backend(a_cfg)
    b = backend(bus_config(channel=channel, listen_only=True, fd=True))
    quiet = backend(bus_config(channel=channel, listen_only=True, berr_reporting=False))
    assert a.confirms_tx is True
    for x in (a, b, quiet):
        x.open()
    peer = can.Bus(interface="virtual", channel=channel, ignore_config=True)
    try:
        frames = [(0x123, 0, 2, b"\x01\x02"), (0x18DAF110 | CAN_EFF_FLAG, 0, 8, bytes(range(8))),
                  (0x321 | CAN_RTR_FLAG, 0, 4, b""), (0x456, F_FD | F_BRS, 64, bytes(range(64))),
                  (0x7FF, F_FD, 12, bytes(range(12)))]
        for can_id, flags, length, data in frames:
            a.send(can_id, flags, length, data)
        echoes = recv_all(a, 5)
        assert [(f.can_id, f.flags & ~F_TX, f.length, f.data, f.own) for f in echoes] == [
            (c, fl, n, d, True) for c, fl, n, d in frames], echoes
        assert all(f.flags & F_TX for f in echoes)
        seen = recv_all(b, 5)
        assert [(f.can_id, f.flags, f.length, f.data, f.own) for f in seen] == [
            (c, fl, n, d, False) for c, fl, n, d in frames], seen
        now = time.time_ns()
        assert all(abs(f.ts - now) < 5 * 10**9 and f.hw == 0 for f in seen), seen
        got = [peer.recv(2.0) for _ in frames]
        assert [m.arbitration_id for m in got] == [0x123, 0x18DAF110, 0x321, 0x456, 0x7FF]
        assert got[2].is_remote_frame and got[2].dlc == 4 and got[3].bitrate_switch
        # a peer's frames: ESI; nothing comes back to the peer as an echo of ours
        peer.send(can.Message(arbitration_id=0x55, data=b"\xAA" * 16, is_fd=True,
                              error_state_indicator=True, is_extended_id=False))
        f = recv_all(b, 1)[0]
        assert f.can_id == 0x55 and f.flags == F_FD | F_ESI and not f.own, f
        assert recv_all(a, 1)[0].can_id == 0x55
        # listen-only: nothing is sent; classic bus: no CAN FD frame
        try:
            b.send(0x100, 0, 1, b"\x00")
        except NotSupported as e:
            assert "listen only" in str(e), e
        else:
            raise AssertionError("a listen-only backend sent a frame")
        # batches of at most 256, the rest in the next calls
        recv_all(quiet, 6, timeout=1.0)
        for i in range(600):
            peer.send(can.Message(arbitration_id=0x200, data=i.to_bytes(2, "little"),
                                  is_extended_id=False))
        sizes = []
        while sum(sizes) < 600:
            batch = b.recv(2.0)
            assert batch, sizes
            sizes.append(len(batch))
        assert max(sizes) == 256 and sizes[0] == 256, sizes
        assert recv_all(a, 600)[-1].data == (599).to_bytes(2, "little")
        recv_all(quiet, 600)
        # error frames: the linux/can/error.h layout passes through; berr off drops bus errors
        state = can.Message(is_error_frame=True, arbitration_id=errframe.CAN_ERR_CRTL
                            | errframe.CAN_ERR_CNT, data=[0, 8, 0, 0, 0, 0, 100, 3])
        buserr = can.Message(is_error_frame=True, arbitration_id=errframe.CAN_ERR_BUSERROR
                             | errframe.CAN_ERR_PROT, data=[0, 0, 4, 0, 0, 0, 0, 0])
        peer.send(state)
        peer.send(buserr)
        got = recv_all(b, 2)
        assert [f.can_id for f in got] == [CAN_ERR_FLAG | errframe.CAN_ERR_CRTL
                                           | errframe.CAN_ERR_CNT,
                                           CAN_ERR_FLAG | errframe.CAN_ERR_BUSERROR
                                           | errframe.CAN_ERR_PROT], got
        assert got[0].data == bytes([0, 8, 0, 0, 0, 0, 100, 3]) and got[0].length == 8
        got = recv_all(quiet, 2, timeout=1.0)
        assert [f.can_id & errframe.CAN_ERR_CRTL for f in got] == [errframe.CAN_ERR_CRTL], got
        # status
        info = a.link_info()
        assert info.state == "error-active" and info.up and info.settings.fd, info
        assert {"fd", "listen-only", "tx-flush", "berr-reporting"} <= info.caps, info.caps
        assert "fd" not in quiet.link_info().caps
        # apply: the bus opens again with the new settings and goes on receiving
        a.apply(BusSettings(bitrate=250_000, listen_only=False, fd=False))
        assert a.link_info().settings.bitrate == 250_000
        try:
            a.send(0x1, F_FD, 8, bytes(8))
        except NotSupported as e:
            assert "classic" in str(e), e
        else:
            raise AssertionError("a CAN FD frame went on a classic bus")
        # the modes for driver tests: python-can passes none on for this interface, TDC off
        # neither (the adapter keeps its own), and a DLC of 9..15 is refused, never sent as
        # DLC 8
        for asked in ({"cc_len8_dlc": True}, {"triple_sampling": True},
                      {"fd": True, "fd_non_iso": True}, {"fd": True, "tdc_mode": "auto",
                                                          "tdco": 9},
                      {"fd": True, "tdc_mode": "off"}):
            try:
                a.apply(BusSettings(bitrate=250_000, listen_only=False, **asked))
                raise AssertionError(f"{asked} taken by the virtual interface")
            except NotSupported as e:
                assert "through python-can" in str(e), e
        try:
            a.send(0x1, 0xC << F_RAW_DLC_SHIFT, 8, bytes(8))
            raise AssertionError("a DLC of 12 through the virtual interface")
        except NotSupported as e:
            assert "can't send a DLC of 9 to 15" in str(e), e
        peer.send(can.Message(arbitration_id=0x66, data=b"\x01", is_extended_id=False))
        assert recv_all(a, 1)[0].can_id == 0x66
        a.flush_tx()
        a.restart()
        assert a.link_info().restarts == 1
    finally:
        peer.shutdown()
        for x in (a, b, quiet):
            x.close()
    try:
        a.recv(0.1)
    except BackendError as e:
        assert "closed" in str(e), e
    else:
        raise AssertionError("recv() on a closed backend did not raise")
    assert a.link_info().state == "stopped"
    print("virtual bus: frames, own echoes in order, batches of 256, error frames, apply  OK")


def test_reopen_while_reading():
    """apply() from one thread while another reads and a third sends: nothing is lost
    from the new bus, nothing raises in the reader."""
    import can
    cfg = bus_config(listen_only=False)
    channel = cfg.adapter.pythoncan.channel
    a = backend(cfg)
    a.open()
    peer = can.Bus(interface="virtual", channel=channel, ignore_config=True)
    errors, got = [], []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                got.extend(a.recv(0.1))
            except BackendError as e:
                errors.append(e)
    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        for rate in (125_000, 250_000, 500_000):
            a.apply(BusSettings(bitrate=rate, listen_only=False))
        peer.send(can.Message(arbitration_id=0x77, data=b"\x07", is_extended_id=False))
        assert eventually(lambda: any(f.can_id == 0x77 for f in got)), got
        assert not errors, errors
    finally:
        stop.set()
        t.join(5)
        peer.shutdown()
        a.close()
    print("apply() while another thread reads: no error, the new bus delivers  OK")


# ---------------------------------------------------------------------------- Kvaser
@contextlib.contextmanager
def kvaser_fake(**kw):
    import can.interfaces.kvaser.canlib as kvmod

    from tests._fake_canlib import FakeCanlib
    fake = FakeCanlib(**kw)
    fake.install(kvmod)
    saved_bits = kv.ULONG_BITS
    kv.ULONG_BITS = fake.ulong_bits
    try:
        yield fake, kvmod
    finally:
        kv.ULONG_BITS = saved_bits
        fake.uninstall()


def kvaser_backend(**bus):
    bus.setdefault("listen_only", False)
    channel = str(bus.pop("channel", "0"))
    return backend(bus_config("kvaser", channel, **bus))


def our_status_handles(fake, index=0):
    return [h for h in fake.handles_of(index, external=False)
            if h.flags & kv.canOPEN_NO_INIT_ACCESS]


def set_ups(fake):
    """How often a channel was opened to be set up (python-can's handles; not the status
    handles, which every thread that asks opens)."""
    return sum(1 for _channel, flags in fake.opens if not flags & kv.canOPEN_NO_INIT_ACCESS)


def test_kvaser_frames():
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.add_virtual()
        b = kvaser_backend(fd=True, data_bitrate=2_000_000)
        b.open()
        try:
            mine = fake.handles_of(0, external=False)
            read_h, write_h = [h for h in mine if not h.flags & kv.canOPEN_NO_INIT_ACCESS]
            assert all(h.flags & kv.canOPEN_ACCEPT_LARGE_DLC for h in (read_h, write_h))
            assert read_h.scale_us == 10 and read_h.local_txecho and read_h.local_txack
            assert read_h.flags & kv.canOPEN_CAN_FD and leaf.mode == kv.canDRIVER_NORMAL
            assert leaf.params[0] == 500_000 and leaf.fd_params[0] == 2_000_000
            status = our_status_handles(fake)
            assert len(status) == 1 and status[0].flags & kv.canOPEN_ACCEPT_VIRTUAL, status
            assert not status[0].on_bus
            # own frames: echoed (canMSG_LOCAL_TXACK on the read handle), own=True, in order
            b.send(0x123, 0, 3, b"\x01\x02\x03")
            b.send(0x18FF0001 | CAN_EFF_FLAG, F_FD | F_BRS, 16, bytes(range(16)))
            b.send(0x321 | CAN_RTR_FLAG, 0, 2, b"")
            # another program on this computer sends through the same channel
            other = fake.external_open(0, init=False, fd=True)
            fake.external_send(other, 0x124, b"\x09")
            got = recv_all(b, 4)
            assert [(f.can_id, f.own) for f in got] == [
                (0x123, True), (0x18FF0001 | CAN_EFF_FLAG, True), (0x321 | CAN_RTR_FLAG, True),
                (0x124, False)], got
            assert all(f.flags & F_TX for f in got) and got[1].flags & F_BRS
            assert got[1].data == bytes(range(16)) and got[2].length == 2 and not got[2].data
            assert [w[0] for w in fake.wire[:3]] == [0x123, 0x18FF0001, 0x321]
            # frames of the bus: DLC 12 of a classic frame, CAN FD with ESI, time stamps
            fake.inject(0, 0x7E8, bytes(range(15)), dlc=12)
            fake.inject(0, 0x10, bytes(64), flags=kv.canMSG_STD | kv.canFDMSG_FDF
                        | kv.canFDMSG_BRS | kv.canFDMSG_ESI)
            got = recv_all(b, 2)
            assert got[0].length == 8 and raw_dlc(got[0].flags) == 12, got[0]
            assert got[0].data == bytes(range(8)) and not got[0].own
            assert got[1].flags == F_FD | F_BRS | F_ESI and got[1].length == 64, got[1]
            now = time.time_ns()
            assert all(abs(f.ts - now) < 2 * 10**9 for f in got), got
            assert 0 <= got[0].hw <= got[1].hw < 60 * 10**9, got
            # error frames; a hardware overrun: a controller error frame and a lost frame
            fake.inject(0, 0, b"", flags=kv.canMSG_ERROR_FRAME | kv.canMSGERR_FORM)
            fake.inject(0, 0x11, b"\x01", flags=kv.canMSG_STD | kv.canMSGERR_HW_OVERRUN)
            got = recv_all(b, 3)
            assert got[0].can_id == CAN_ERR_FLAG | errframe.CAN_ERR_BUSERROR | errframe.CAN_ERR_PROT
            assert got[0].data[2] == errframe.CAN_ERR_PROT_FORM, got[0]
            assert got[1].can_id == CAN_ERR_FLAG | errframe.CAN_ERR_CRTL, got[1]
            assert got[1].data[1] == errframe.CAN_ERR_CRTL_RX_OVERFLOW
            assert got[2].can_id == 0x11 and sum(f.dropped for f in got) == 1, got
            # the driver's queue overflows: the next frame says so (one lost, at least)
            fake.rx_capacity = 3
            for i in range(6):
                fake.inject(0, 0x300 + i, b"")
            got = recv_all(b, 3)
            fake.inject(0, 0x400, b"")
            got += recv_all(b, 1)
            assert [f.can_id for f in got] == [0x300, 0x301, 0x302, 0x400], got
            assert sum(f.dropped for f in got) >= 1, got
            fake.rx_capacity = 4000
            # 200 frames after overruns: 400 to deliver, never more than 256 at a time
            for i in range(200):
                fake.inject(0, 0x500, b"", flags=kv.canMSG_STD | kv.canMSGERR_HW_OVERRUN)
            sizes, lost = [], 0
            while sum(sizes) < 400:
                batch = b.recv(2.0)
                assert batch, sizes
                sizes.append(len(batch))
                lost += sum(f.dropped for f in batch)
            assert max(sizes) == 256 and sum(sizes) == 400 and lost == 200, (sizes, lost)
        finally:
            b.close()
        assert not fake.handles_of(0, external=False), fake.handles_of(0)
    print("Kvaser frames: large DLC, own echoes vs another program's, FD, errors, overruns  OK")


def test_kvaser_status():
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        leaf.stats = [10, 0, 2, 0, 4, 1234, 0]
        b = kvaser_backend(restart_ms=100)
        b.open()
        try:
            info = b.link_info()
            assert info.state == "error-active" and info.up and (info.tec, info.rec) == (0, 0)
            assert info.hardware == ("Kvaser Leaf v3, serial 12345, EAN 73-30130-01424-4, "
                                     "firmware 3.25.0.753"), info.hardware
            assert info.name == "Kvaser Leaf v3 (channel 0)"
            assert {"fd", "listen-only", "hw-timestamps", "tx-flush", "identify"} <= info.caps
            d = info.detail
            assert d["init_access"] is True and d["driver_mode"] == "normal", d
            assert d["bus_load_percent"] == 12.34 and info.bus_errors == 4, d
            assert d["serial"] == 12345 and d["ean"] == "73-30130-01424-4" and not d["warnings"]
            assert info.settings.bitrate == 500_000 and info.settings.listen_only is False
            # a status handle per thread, each used only by the thread that opened it
            other = []
            t = threading.Thread(target=lambda: other.append(b.link_info()))
            t.start()
            t.join(10)
            assert other and other[0].state == "error-active"
            handles = our_status_handles(fake)
            assert len(handles) == 2, handles      # this thread (it opened the bus), the other
            ids = {h.id: h.thread for h in handles}
            wrong = [(fn, hid, tid) for fn, hid, tid in fake.calls
                     if hid in ids and tid != ids[hid] and fn != "canClose"]
            assert not wrong, wrong
            # state changes come as error frames, as on Linux
            fake.set_state(0, status=kv.canSTAT_ERROR_WARNING | kv.canSTAT_ERROR_ACTIVE,
                           tec=100, rec=2)
            assert b.link_info().state == "error-warning"
            f = recv_all(b, 1)[0]
            assert f.can_id == CAN_ERR_FLAG | errframe.CAN_ERR_CRTL | errframe.CAN_ERR_CNT, f
            assert f.data == bytes([0, errframe.CAN_ERR_CRTL_TX_WARNING, 0, 0, 0, 0, 100, 2])
            # as on Linux: no restart outside bus-off, no one-shot (refused, not ignored)
            try:
                b.restart()
                raise AssertionError("restarted outside bus-off")
            except BackendError as e:
                assert "not in bus-off" in str(e), e
            try:
                b.apply(BusSettings(bitrate=500_000, one_shot=True))
                raise AssertionError("one-shot taken without a word")
            except NotSupported as e:
                assert "one-shot" in str(e), e
            # the modes for driver tests CANlib has no setting for: refused so (the rest:
            # test_kvaser_test_modes), and what the channel runs says they are off
            for asked, why in (({"loopback": True}, "loopback mode through CANlib"),
                               ({"presume_ack": True}, "presume-ack mode through CANlib")):
                try:
                    b.apply(BusSettings(bitrate=500_000, **asked))
                    raise AssertionError(f"{asked} taken without a word")
                except NotSupported as e:
                    assert why in str(e), e
            actual = b.link_info().settings
            assert not actual.loopback and not actual.presume_ack and actual.tdc_mode == ""
            # bus-off: restarted after restart_ms (python-can's handles off and on bus)
            fake.set_state(0, status=kv.canSTAT_BUS_OFF, tec=255)
            assert b.link_info().state == "bus-off"
            time.sleep(0.25)
            b.link_info()
            assert b.restarts == 1 and leaf.status == kv.canSTAT_ERROR_ACTIVE, leaf.status
            got = recv_all(b, 2)
            assert got[0].can_id & errframe.CAN_ERR_BUSOFF, got
            assert got[1].can_id & errframe.CAN_ERR_RESTARTED, got
            assert b.link_info().state == "error-active"
            before = set(fake.handles)
            b.identify(1)
            # it blinks: all on and all off in turn, from a handle of its own (a Leaf v3 on
            # bus shows no change for one long "all on"), closed when it is done
            on, off = (kv.kvLED_ACTION_ALL_LEDS_ON, pc.BLINK_MS), (kv.kvLED_ACTION_ALL_LEDS_OFF,
                                                                  pc.BLINK_MS)
            assert eventually(lambda: len(leaf.leds) >= 3), leaf.leds
            assert leaf.leds[:3] == [on, off, on], leaf.leds
            assert eventually(lambda: set(fake.handles) == before), "its handle is closed"
        finally:
            b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
    print("Kvaser status: counters, bus load, hardware, per-thread handles, bus-off restart  OK")


def test_kvaser_bus_off_held():
    """A Leaf leaves bus-off by itself; with restart_ms 0 the bus stays bus-off until it is
    restarted by hand, as on Linux: python-can's handles are taken off the bus."""
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        fake.handle_level_status = True        # (CANlib tells an off-bus handle bus-off)
        b = kvaser_backend(restart_ms=0)
        b.open()
        try:
            assert b.link_info().state == "error-active"
            fake.set_state(0, status=kv.canSTAT_BUS_OFF, tec=255)
            info = b.link_info()
            assert info.state == "bus-off" and info.up, info     # (a state, not "down")
            ours = [h for h in fake.handles_of(0, external=False)
                    if not h.flags & kv.canOPEN_NO_INIT_ACCESS]
            assert ours and not any(h.on_bus for h in ours), "taken off the bus"
            fake.set_state(0, status=kv.canSTAT_ERROR_ACTIVE, tec=0)   # it recovers ...
            time.sleep(0.25)
            info = b.link_info()
            assert info.state == "bus-off" and b.restarts == 0, "... not for us"
            # the status comes through the write handle, off the bus now: it tells its own
            # settings (0 bit/s), not the channel's; those read before the bus-off stand
            assert info.detail["status_from"] == "write-handle", info.detail
            assert info.settings.bitrate == 500_000, info.settings
            assert info.detail["init_access"] is True and not info.detail["warnings"], info.detail
            b.restart()
            assert all(h.on_bus for h in ours) and b.restarts == 1
            assert b.link_info().state == "error-active"
        finally:
            b.close()
    print("Kvaser bus-off with restart_ms 0: kept off the bus until restarted by hand  OK")


def test_kvaser_write_handle_receive_flags():
    """Status read through python-can's write handle: its receive flags are of its own
    queue, which nothing reads (on a Leaf it overruns within minutes while the reading
    handle loses nothing), so they are not shown; the others are."""
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        fake.handle_level_status = True        # (a status handle off the bus says bus-off)
        b = kvaser_backend()
        b.open()
        try:
            fake.set_state(0, status=kv.canSTAT_ERROR_ACTIVE | kv.canSTAT_RX_PENDING
                           | kv.canSTAT_SW_OVERRUN | kv.canSTAT_TX_PENDING)
            info = b.link_info()
            assert info.detail["status_from"] == "write-handle", info.detail
            assert info.detail["status_flags"] == ["tx-pending"], info.detail
            assert info.state == "error-active", info
        finally:
            b.close()
    print("Kvaser status through the write handle: its unread queue's flags are not shown  OK")


def test_kvaser_bus_off_held_shared():
    """restart_ms 0 while another program keeps the channel on bus: the Leaf leaves bus-off
    and the channel's status says error active again, but python-can's handles are off the
    bus, so the bus stays bus-off (the hub keeps its transmission paused) and a restart by
    hand is taken."""
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.external_open(0, init=False)      # CanKing on the channel, on bus
        b = kvaser_backend(restart_ms=0)
        b.open()
        try:
            info = b.link_info()
            assert info.state == "error-active" and info.detail["shared"], info
            assert info.detail["status_from"] == "status-handle", info.detail
            fake.set_state(0, status=kv.canSTAT_BUS_OFF, tec=255)
            assert b.link_info().state == "bus-off"
            ours = [h for h in fake.handles_of(0, external=False)
                    if not h.flags & kv.canOPEN_NO_INIT_ACCESS]
            assert ours and not any(h.on_bus for h in ours), "taken off the bus"
            assert recv_all(b, 1)[0].can_id & errframe.CAN_ERR_BUSOFF
            fake.set_state(0, status=kv.canSTAT_ERROR_ACTIVE, tec=0)   # the channel recovers
            info = b.link_info()
            assert info.state == "bus-off" and b.restarts == 0, info
            assert info.detail["held_off"] is True, info.detail
            assert info.detail["channel_state"] == "error-active", info.detail
            assert not recv_all(b, 1, timeout=0.3), "no 'restarted' while held"
            b.restart()                        # by hand: taken, not "not in bus-off"
            assert all(h.on_bus for h in ours) and b.restarts == 1
            info = b.link_info()
            assert info.state == "error-active" and info.detail["held_off"] is False, info
            b.send(0x123, 0, 1, b"\x01")
            got = [f for f in recv_all(b, 2) if not f.can_id & CAN_ERR_FLAG]
            assert got and got[0].can_id == 0x123 and got[0].own, got
            assert leaf.params[0] == 500_000
        finally:
            b.close()
    print("Kvaser bus-off with restart_ms 0 on a shared channel: bus-off until restarted by "
          "hand, though the channel recovers  OK")


def test_kvaser_failed_open_closes_handles():
    """python-can's KvaserBus.__init__ closes nothing when it fails part way, and its
    shutdown() stops at the first error. The backend closes those handles: one left open
    keeps the channel's init access, and every later open's settings would be ignored."""
    import gc
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.refuse_bitrates = {800_000}       # the device can't run that timing
        b = kvaser_backend()
        b.open()
        try:
            try:
                b.apply(BusSettings(bitrate=800_000, listen_only=False))
            except NotSupported as e:
                assert "canSetBusParams" in str(e), e
            else:
                raise AssertionError("a bit rate the device refused was taken")
            mine = fake.handles_of(0, external=False)
            on_bus = [h for h in mine if not h.flags & kv.canOPEN_NO_INIT_ACCESS]
            assert len(on_bus) == 2 and all(h.on_bus for h in on_bus), mine
            assert fake._has_init(on_bus[0]), "the old settings again, with init access"
            b.apply(BusSettings(bitrate=250_000, listen_only=False))   # not NotPermitted
            info = b.link_info()
            assert leaf.params[0] == 250_000 and info.detail["init_access"] is True, info.detail
            assert not info.detail["warnings"], info.detail["warnings"]
        finally:
            b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
    # canBusOn fails after python-can's base class ran (its __del__ would close the
    # handles by number later); CANlib hands closed numbers out again
    with kvaser_fake(reuse_handles=True) as (fake, kvmod):
        leaf = fake.add_leaf()
        b = kvaser_backend()
        b.open()
        try:
            fake.failing["canBusOn"] = kv.canERR_HARDWARE
            try:
                b.apply(BusSettings(bitrate=250_000, listen_only=False))
            except BackendError as e:
                kept = e      # (its traceback keeps python-can's half-made bus alive)
            else:
                raise AssertionError("canBusOn failing did not fail")
            assert not fake.handles_of(0), fake.handles_of(0)
            del fake.failing["canBusOn"]
            b.open()
            mine = fake.handles_of(0, external=False)
            assert len(mine) == 3 and all(h.id < 3 for h in mine), mine   # numbers reused
            del kept
            gc.collect()      # python-can's half-made buses go: they close nothing now
            assert fake.handles_of(0, external=False) == mine, fake.handles_of(0)
            assert fake._has_init(mine[0]) and leaf.params[0] == 500_000   # (the change failed)
            b.send(0x42, 0, 1, b"\x42")
            assert recv_all(b, 1)[0].own
        finally:
            b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
    # closing: canBusOff fails (python-can's shutdown() would stop there, both handles open)
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        b = kvaser_backend()
        b.open()
        fake.failing["canBusOff"] = kv.canERR_HARDWARE
        b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
    print("Kvaser handles: closed after a failed open (refused timing, canBusOn) and a failed "
          "close; python-can's half-made bus closes no reused number  OK")


def test_kvaser_status_handle_after_close():
    """The status thread polls without the backend's lock: a settings change can close the
    link between two of its calls. A status handle is not opened (and kept by the dropped
    link for good) after that."""
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        b = kvaser_backend()
        b.open()
        poller, once, infos = [], threading.Event(), []
        at = ["canGetBusStatistics"]

        def apply_now(name, args):
            if (name == at[0] and poller and threading.get_ident() == poller[-1]
                    and not once.is_set()):
                once.set()
                t = threading.Thread(target=b.apply, args=(BusSettings(
                    bitrate=at[1], listen_only=False),))
                t.start()
                t.join(10)

        def poll():
            poller.append(threading.get_ident())
            infos.append(b.link_info())
        try:
            # the reopen comes at the poll's first call (before it has a status handle):
            # the status is the new bus's, not an error
            at[:] = ["canGetNumberOfChannels", 125_000]
            fake.before_call = apply_now
            t = threading.Thread(target=poll)
            t.start()
            t.join(10)
            assert once.is_set() and infos, infos
            info = infos.pop()
            assert info.state == "error-active" and "error" not in info.detail, info
            assert info.settings.bitrate == 125_000, info.settings
            # the reopen comes at the poll's last call before it reads the settings back
            # (through a status handle again)
            at[:] = ["canGetBusStatistics", 250_000]
            once.clear()
            old = b._kv
            t = threading.Thread(target=poll)
            t.start()
            t.join(10)
            fake.before_call = None
            assert once.is_set() and infos and b._kv is not old, infos
            mine = fake.handles_of(0, external=False)
            assert len(mine) == 3, mine          # the new bus's two and its status handle
            assert not old._status and old.closed, old._status
            assert fake.channels[0].params[0] == 250_000
            try:
                old.status_handle()
            except kv.CanlibError as e:
                assert "closed" in str(e), e
            else:
                raise AssertionError("a closed link opened a status handle")
            assert fake.handles_of(0, external=False) == mine
        finally:
            fake.before_call = None
            b.close()
        assert not fake.handles_of(0), fake.handles_of(0)
    print("Kvaser status handles: none opened into a link a reopen closed meanwhile  OK")


def test_kvaser_status_handle_fallback():
    """A CANlib that tells an off-bus handle its own state: the status is read through
    python-can's write handle instead."""
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        fake.handle_level_status = True
        b = kvaser_backend(restart_ms=100)
        b.open()
        try:
            info = b.link_info()
            assert info.state == "error-active", info
            assert info.detail["status_from"] == "write-handle", info.detail
            assert info.settings.bitrate == 500_000, info.settings
            time.sleep(0.2)
            assert b.link_info().state == "error-active" and b.restarts == 0
            # bus-off told while frames still come in: not believed, not restarted
            fake.handle_level_status = False
            fake.set_state(0, status=kv.canSTAT_BUS_OFF)
            assert b.link_info().state == "bus-off"
            fake.inject(0, 0x5, b"\x05")
            got = recv_all(b, 2)
            assert got[0].can_id & errframe.CAN_ERR_BUSOFF and got[1].can_id == 0x5, got
            time.sleep(0.2)
            info = b.link_info()
            assert info.state == "unknown" and b.restarts == 0, info
            assert any("still come in" in w for w in info.detail["warnings"]), info.detail
        finally:
            b.close()
    print("Kvaser status handle that reports its own state: the write handle is used; "
          "bus-off with frames coming in is not believed  OK")


def test_kvaser_plugged_later():
    """A Leaf plugged in (or attached over USB/IP) after the start: CANlib (5.53) shows it
    only after canEnumHardwareEx (it has no canEnumHardware), and numbers its channels anew;
    a bus on a channel that moved keeps its device, and its new handles open that device,
    not what took its old number."""
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf(serial=111)
        fake.add_virtual()
        fake.add_virtual()
        b = kvaser_backend(serial="0:1")          # the second virtual channel: CANlib 2
        b.open()
        try:
            assert b.link_info().detail["canlib_channel"] == 2
            fake.plug_later(1, serial=222)        # attached later, it comes first
            found = pc.kvaser_adapters(pc.canlib_of(kvmod))
            assert [a["serial"] for a in found] == ["111", "222", "", ""], found
            assert [a["adapter"]["match"]["serial"] for a in found] == ["111", "222", "0:0",
                                                                        "0:1"], found
            other = []
            t = threading.Thread(target=lambda: other.append(b.link_info()))
            t.start()
            t.join(10)
            assert other and other[0].detail["canlib_channel"] == 3, other
            assert not fake.handles_of(1) and not fake.handles_of(2), \
                "no handle of ours on the Leaf or on the other virtual channel"
            assert len(fake.handles_of(3)) >= 2, fake.handles_of(3)
        finally:
            b.close()
        b = kvaser_backend(serial="222")          # and a bus can open the new Leaf
        b.open()
        try:
            assert b.link_info().detail["canlib_channel"] == 1
        finally:
            b.close()
    print("Kvaser adapters plugged in later: found after canEnumHardwareEx, a moved channel "
          "keeps its device  OK")


def test_kvaser_init_access():
    # another program (CanKing) holds init access: 250 kbit/s, normal mode
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.external_open(0, bitrate=250_000)
        b = kvaser_backend(bitrate=500_000, listen_only=True)
        b.open()
        try:
            info = b.link_info()
            s = info.settings
            assert s.bitrate == 250_000 and s.listen_only is False, s
            assert info.detail["init_access"] is False and info.detail["shared"] is True
            text = " ".join(info.detail["warnings"])
            assert "250000 bit/s, not 500000" in text and "init access" in text, text
            assert "acknowledges every frame" in text, text
            assert leaf.params[0] == 250_000 and leaf.mode == kv.canDRIVER_NORMAL
            # a settings change is not taken either: said, not answered as done
            try:
                b.apply(BusSettings(bitrate=500_000, listen_only=False))
                raise AssertionError("settings CANlib ignored were taken for applied")
            except NotPermitted as e:
                assert "250000 bit/s, not 500000" in str(e), e
            assert leaf.params[0] == 250_000
            # the other program lets go: the bus notices by itself and sets the channel up
            # with its settings (no restart by hand)
            with fake.lock:
                other = [h for h in fake.handles_of(0) if h.external]
                for h in other:
                    fake._close(h)
            b._kv._next_init_probe = 0.0
            b.link_info()
            info = b.link_info()
            assert leaf.params[0] == 500_000 and info.detail["init_access"] is True, (
                leaf.params, info.detail)
            assert not info.detail["warnings"], info.detail["warnings"]
            fake.external_open(0, bitrate=250_000)   # (as before, for the count below)
        finally:
            b.close()
        assert len(fake.handles_of(0)) == 1      # the other program's
    # the channel does not take silent mode and nobody else uses it: closed again
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        leaf.ignore_silent = True
        b = kvaser_backend(listen_only=True)
        try:
            b.open()
        except BackendError as e:
            assert "did not take listen-only" in str(e), e
        else:
            raise AssertionError("a channel that acknowledges stayed open for listen-only")
        assert not fake.handles_of(0), fake.handles_of(0)
        assert b.link_info().state == "stopped"
    # silent mode goes to the handle with init access (python-can sets it on its second
    # handle, which in "handle" mode has none: alone it would stay in normal mode)
    for mode in ("handle", "thread"):
        with kvaser_fake(init_access_mode=mode) as (fake, kvmod):
            import can
            leaf = fake.add_leaf()
            plain = can.Bus(interface="kvaser", channel=0, driver_mode=False, ignore_config=True)
            expected = kv.canDRIVER_NORMAL if mode == "handle" else kv.canDRIVER_SILENT
            assert leaf.mode == expected, (mode, leaf.mode)
            plain.shutdown()
            leaf.mode = kv.canDRIVER_NORMAL
            b = kvaser_backend(listen_only=True)
            b.open()
            try:
                assert leaf.mode == kv.canDRIVER_SILENT, (mode, leaf.mode)
                info = b.link_info()
                assert info.settings.listen_only and info.detail["driver_mode"] == "silent"
                assert not info.detail["warnings"], info.detail
            finally:
                b.close()
    print("Kvaser init access: settings ignored by CANlib reported, silent mode checked  OK")


def test_kvaser_tx_paths():
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        leaf.ack = False                      # nobody acknowledges: frames stay queued
        b = kvaser_backend()
        b.open()
        try:
            b.send(0x100, 0, 1, b"\x01")
            b.send(0x101, 0, 1, b"\x02")
            assert not recv_all(b, 1, timeout=0.5)
            assert len(leaf.tx) == 2 and b.link_info().detail["pending_echoes"] == 2
            b.flush_tx()
            assert not leaf.tx and b.link_info().detail["lost_echoes"] == 2
            for i in range(138):
                b.send(0x200, 0, 1, bytes([i & 0xFF]))
            try:
                b.send(0x200, 0, 1, b"\xFF")
            except TxQueueFull:
                pass
            else:
                raise AssertionError("the 139th queued frame was taken")
            b.flush_tx()
            leaf.ack = True
            b.send(0x102, 0, 1, b"\x03")
            got = recv_all(b, 1)
            assert got[0].can_id == 0x102 and got[0].own, got
            # an echo of a frame that was flushed (or someone else's): never own
            fake.external_send(fake.external_open(0, init=False), 0x102, b"\x03")
            assert recv_all(b, 1)[0].own is False
        finally:
            b.close()
    print("Kvaser transmission: stuck frames flushed, full queue, echo matching  OK")


def test_kvaser_test_modes_under_the_hub():
    """A Kvaser bus whose stored settings ask for non-ISO CAN FD, cc-len8-dlc and TDC auto:
    the hub sees the channel run them (no difference, nothing applied again), a frame with
    a DLC of 12 goes out as such; a change to loopback is refused with CANlib's reason and
    stays out of the wanted settings."""
    from ser2netweb.can.frame import TxRequest
    from ser2netweb.can.hub import CanHub, CollectSink
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        cfg = bus_config("kvaser", "0", bitrate=500_000, listen_only=False, fd=True,
                         data_bitrate=2_000_000, fd_non_iso=True, cc_len8_dlc=True,
                         tdc_mode="auto", tdco=12)
        cfg.tx.enabled = True
        hub = CanHub(cfg, log=logging.getLogger("test_can_pythoncan.hub"))
        hub.reopen_s = 0.1
        hub.start()
        try:
            assert eventually(lambda: hub.state == "running"), hub.snapshot()
            st = hub.snapshot()["settings"]
            assert not st["differs"] and not st["warning"], st
            assert st["actual"]["fd_non_iso"] and st["actual"]["cc_len8_dlc"], st
            assert leaf.non_iso
            opens = set_ups(fake)
            sink = CollectSink()
            s = hub.open_session("api", "ann", "admin", "", True, sink)
            assert hub.submit(s, [TxRequest(1, 0x123, 0xC << F_RAW_DLC_SHIFT, 8,
                                            bytes(range(8)), 0, 0)]) == ["queued"]
            assert sink.wait(lambda k: k.of_kind("tx")), sink.events
            assert sink.of_kind("tx")[0]["result"] == "sent", sink.of_kind("tx")
            assert fake.wire[-1][:3] == (0x123, bytes(range(8)), 12), fake.wire[-1]
            result = hub.settings_set(s, BusSettings(bitrate=500_000, listen_only=False,
                                                     loopback=True))
            assert not result["ok"] and "loopback mode through CANlib" in result["warning"]
            assert not result["wanted"]["loopback"] and result["wanted"]["fd_non_iso"], result
            assert set_ups(fake) == opens, "the channel was not opened again"
        finally:
            hub.stop()
    print("Kvaser modes under the hub: stored non-ISO, cc-len8-dlc, TDC auto run as asked, a "
          "DLC of 12 sent; loopback refused with CANlib's reason  OK")


CLASSIC = {"listen_only": False}


def test_kvaser_triple_sampling_presets():
    """Triple sampling at CANlib's low and odd presets (10 kbit/s, 62000 and 83000, which
    run at 62.5 and 83.333 kbit/s) opens with noSamp 3 and the rate the preset runs, from
    the stored settings and through apply(); with no timing of quanta at all, the bus
    opens with one sample and says so (the device is not blamed)."""
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        b = kvaser_backend(bitrate=10_000, triple_sampling=True)
        b.open()
        try:
            info = b.link_info()
            assert leaf.nosamp == 3 and leaf.params[0] == 10_000, (leaf.nosamp, leaf.params)
            assert info.settings.triple_sampling and not info.detail["warnings"], info.detail
            for asked, rate in ((62_000, 62_500), (83_000, 83_333)):
                b.apply(BusSettings(bitrate=asked, triple_sampling=True, **CLASSIC))
                info = b.link_info()
                assert leaf.nosamp == 3 and leaf.params[0] == rate, (asked, leaf.params)
                assert info.settings.triple_sampling and not info.detail["warnings"], info.detail
        finally:
            b.close()
        # with no timing of quanta (a clock, f_clock, too slow for them), the preset opens
        # with one sample, said; the device is not blamed
        b = kvaser_backend(bitrate=500_000, triple_sampling=True, args={"f_clock": 1_000_000})
        b.open()
        try:
            info = b.link_info()
            assert leaf.nosamp == 1 and leaf.params[0] == 500_000, (leaf.nosamp, leaf.params)
            assert any("Triple sampling is left off" in w for w in info.detail["warnings"])
            assert "triple-sampling" in info.caps, info.caps
            try:
                b.apply(BusSettings(bitrate=500_000, triple_sampling=True, **CLASSIC))
                raise AssertionError("triple sampling without a timing")
            except NotSupported as e:
                assert "Triple sampling is left off" in str(e), e
        finally:
            b.close()
    print("Kvaser triple sampling at 10 kbit/s and the presets 62/83 (62.5, 83.333): noSamp 3; "
          "no timing of quanta: opened with one sample, said  OK")


def test_kvaser_triple_sampling_refused():
    """Triple sampling is said to be the device's to refuse only when canSetBusParams
    refuses noSamp 3 with a timing the device takes with one sample: not for a timing the
    device refuses (the bus before, triple sampling and all, comes back), nor for a
    channel another program holds in CAN FD mode (canOpenChannel). A device that does
    refuse it, stored: the hub's bus opens without it, said (every fresh backend of the
    hub alike). A verdict is the device's, forgotten when another device takes its
    channel number."""
    from ser2netweb.can.hub import CanHub
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        b = kvaser_backend(bitrate=125_000, triple_sampling=True)
        b.open()
        try:
            assert leaf.nosamp == 3
            fake.refuse_bitrates = {250_000}
            try:
                b.apply(BusSettings(bitrate=250_000, triple_sampling=True, **CLASSIC))
                raise AssertionError("a bit rate the device refused was taken")
            except NotSupported as e:
                assert "canSetBusParams" in str(e) and "triple" not in str(e), e
            assert leaf.params[0] == 125_000 and leaf.nosamp == 3, (leaf.params, leaf.nosamp)
            assert "triple-sampling" in b.link_info().caps
            b.apply(BusSettings(bitrate=125_000, triple_sampling=True, **CLASSIC))
            assert leaf.nosamp == 3 and b.link_info().settings.triple_sampling
            fake.refuse_bitrates = set()
        finally:
            b.close()
        # another program holds the channel in CAN FD mode: CANlib refuses the classic
        # handles (canOpenChannel), which is no word on triple sampling
        other = fake.external_open(0, fd=True)
        b = kvaser_backend(bitrate=125_000, triple_sampling=True)
        try:
            b.open()
            raise AssertionError("a classic bus opened on a channel in CAN FD mode")
        except NotSupported as e:
            assert "canOpenChannel" in str(e) and "triple" not in str(e), e
        with fake.lock:
            fake._close(other)
        b.open()
        try:
            info = b.link_info()
            assert leaf.nosamp == 3 and info.settings.triple_sampling, leaf.nosamp
            assert "triple-sampling" in info.caps and not info.detail["warnings"], info.detail
        finally:
            b.close()
    # a device that refuses noSamp 3, stored: the hub's bus opens (without it, said), as
    # every fresh backend of the hub does
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        leaf.triple = "refuse"
        cfg = bus_config("kvaser", "0", bitrate=125_000, triple_sampling=True, **CLASSIC)
        hub = CanHub(cfg, log=logging.getLogger("test_can_pythoncan.hub"))
        hub.reopen_s = 0.1
        hub.start()
        try:
            assert eventually(lambda: hub.state == "running"), hub.snapshot()
            st = hub.snapshot()["settings"]
            assert "triple-sampling mode through CANlib" in st["warning"], st
            assert leaf.nosamp == 1 and leaf.params[0] == 125_000
        finally:
            hub.stop()
    # a verdict is the device's: another Leaf at the channel number takes triple sampling
    with kvaser_fake() as (fake, kvmod):
        first = fake.add_leaf(serial=111)
        first.triple = "ignore"
        b = kvaser_backend(bitrate=250_000)            # by channel number (0), not serial
        b.open()
        try:
            try:
                b.apply(BusSettings(bitrate=250_000, triple_sampling=True, **CLASSIC))
                raise AssertionError("triple sampling the device ignored")
            except NotSupported as e:
                assert "did not take triple sampling" in str(e), e
            assert "triple-sampling" not in b.link_info().caps
            second = fake.plug_later(0, serial=222)    # it comes first: CANlib channel 0
            b.apply(BusSettings(bitrate=250_000, **CLASSIC))
            info = b.link_info()
            assert info.detail["serial"] == 222 and "triple-sampling" in info.caps, info.detail
            b.apply(BusSettings(bitrate=250_000, triple_sampling=True, **CLASSIC))
            assert second.nosamp == 3 and b.link_info().settings.triple_sampling
        finally:
            b.close()
    print("Kvaser triple sampling: the device blamed only for its own refusal (not a refused "
          "timing or a channel in CAN FD mode), per device; a refusing device's stored bus "
          "opens  OK")


def test_kvaser_triple_sampling_shared():
    """One sample read back on a channel another program has on bus (and may hold the
    settings of: CANlib's init access) is not the device's verdict: said as that
    program's, apply() answers NotPermitted (the hub keeps the wish), the mode stays
    offered, and once the program lets go, triple sampling is taken."""
    from ser2netweb.can.hub import CanHub, CollectSink
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.external_open(0, bitrate=500_000)
        b = kvaser_backend(bitrate=500_000, triple_sampling=True)
        b.open()
        try:
            info = b.link_info()
            text = " ".join(info.detail["warnings"])
            assert "another program has it on bus" in text, text
            assert "did not take" not in text and "triple-sampling" in info.caps, text
            try:
                b.apply(BusSettings(bitrate=500_000, triple_sampling=True, **CLASSIC))
                raise AssertionError("triple sampling CANlib ignored was taken for applied")
            except NotPermitted as e:
                assert "another program" in str(e), e
            assert "triple-sampling" in b.link_info().caps
            with fake.lock:
                for h in fake.handles_of(0, external=True):
                    fake._close(h)
            b.apply(BusSettings(bitrate=500_000, triple_sampling=True, **CLASSIC))
            assert leaf.nosamp == 3 and b.link_info().settings.triple_sampling
        finally:
            b.close()
    # the same under the hub: the settings at attach are not taken (another program), the
    # wish stays, and a change once the program let go is taken
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.external_open(0, bitrate=500_000)
        cfg = bus_config("kvaser", "0", bitrate=500_000, triple_sampling=True, **CLASSIC)
        hub = CanHub(cfg, log=logging.getLogger("test_can_pythoncan.hub"))
        hub.reopen_s = 0.1
        hub.start()
        try:
            assert eventually(lambda: hub.state == "running"), hub.snapshot()
            st = hub.snapshot()["settings"]
            assert "another program has it on bus" in st["warning"], st
            assert st["wanted"]["triple_sampling"] and st["differs"], st
            with fake.lock:
                for h in fake.handles_of(0, external=True):
                    fake._close(h)
            s = hub.open_session("api", "ann", "admin", "", True, CollectSink())
            result = hub.settings_set(s, BusSettings(bitrate=500_000, triple_sampling=True,
                                                     **CLASSIC))
            assert result["ok"] and result["actual"]["triple_sampling"], result
            assert leaf.nosamp == 3
        finally:
            hub.stop()
    print("Kvaser triple sampling on a channel another program has on bus: not the "
          "device's verdict, NotPermitted, taken once the program let go  OK")


def test_kvaser_stored_loopback():
    """A bus whose stored settings ask for loopback, which neither CANlib nor python-can's
    other interfaces have: it opens (receiving, with the reason as a warning) and sends
    nothing, since what it sent would go onto the bus; with loopback off it sends again."""
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        b = kvaser_backend(loopback=True)
        b.open()
        try:
            info = b.link_info()
            assert any("sends nothing" in w for w in info.detail["warnings"]), info.detail
            try:
                b.send(0x7DF, 0, 8, bytes(8))
                raise AssertionError("a loopback bus sent onto the bus")
            except NotSupported as e:
                assert "loopback" in str(e) and "through CANlib" in str(e), e
            assert not fake.wire, fake.wire
            fake.inject(0, 0x7E8, b"\x01")
            assert recv_all(b, 1)[0].can_id == 0x7E8            # (it still receives)
            b.apply(BusSettings(bitrate=500_000, listen_only=False))
            b.send(0x7DF, 0, 8, bytes(8))
            assert fake.wire and fake.wire[-1][0] == 0x7DF, fake.wire
        finally:
            b.close()
    b = backend(bus_config(listen_only=False, loopback=True))    # python-can's virtual bus
    b.open()
    try:
        assert any("through python-can" in w and "sends nothing" in w
                   for w in b.link_info().detail["warnings"])
        try:
            b.send(0x123, 0, 1, b"\x01")
            raise AssertionError("a loopback bus sent")
        except NotSupported as e:
            assert "through python-can" in str(e), e
        assert not recv_all(b, 1, timeout=0.3), "no echo: nothing was sent"
    finally:
        b.close()
    print("stored loopback through CANlib or python-can: opened, said, nothing sent  OK")


def test_fake_canlib_modes():
    """The CANlib stand-in models what the modes for driver tests rely on: the flags of
    every canOpenChannel recorded; one protocol per channel (classic, CAN FD, non-ISO CAN FD
    only where the channel has it); canSetBusParams' noSamp kept and told back (a preset:
    1; a device that ignores or refuses 3); a DLC of 9..15 sent only from a handle opened
    with canOPEN_ACCEPT_LARGE_DLC (else DLC 8), with 8 data bytes."""
    import ctypes

    from tests._fake_canlib import FakeCanlib
    fake = FakeCanlib()
    leaf = fake.add_leaf()
    fake.add_virtual()
    cl = kv.Canlib(fake.dll)
    large = kv.canOPEN_ACCEPT_LARGE_DLC
    h = cl.open_channel(0, kv.canOPEN_CAN_FD_NONISO | large)
    assert fake.opens[-1] == (0, kv.canOPEN_CAN_FD_NONISO | large), fake.opens
    assert leaf.fd and leaf.non_iso
    for channel, flags in ((0, kv.canOPEN_CAN_FD), (0, 0),
                           (1, kv.canOPEN_CAN_FD_NONISO | kv.canOPEN_ACCEPT_VIRTUAL)):
        try:
            cl.open_channel(channel, flags)
            raise AssertionError(f"channel {channel} opened with {flags:#x}")
        except kv.CanlibError as e:
            assert e.code == kv.canERR_NOT_SUPPORTED, e
    cl.close(h)
    assert leaf.fd is None and not leaf.non_iso
    # noSamp
    h = cl.open_channel(0, 0)
    assert fake.call("canSetBusParams", (h, 500_000, 13, 2, 1, 3, 0)) == kv.canOK
    assert cl.bus_params(h).nosamp == 3 and leaf.params[0] == 500_000
    assert fake.call("canSetBusParams", (h, -2, 0, 0, 0, 3, 0)) == kv.canOK   # a preset
    assert cl.bus_params(h).nosamp == 1
    assert fake.call("canSetBusParams", (h, 500_000, 13, 2, 1, 2, 0)) == kv.canERR_PARAM
    leaf.triple = "ignore"
    assert fake.call("canSetBusParams", (h, 250_000, 13, 2, 1, 3, 0)) == kv.canOK
    assert cl.bus_params(h).nosamp == 1 and leaf.params[0] == 250_000
    leaf.triple = "refuse"
    assert fake.call("canSetBusParams", (h, 500_000, 13, 2, 1, 3, 0)) == kv.canERR_PARAM
    assert leaf.params[0] == 250_000
    # a DLC of 12: sent as such only through a handle that takes large DLCs
    wide = cl.open_channel(0, large)
    for handle in (h, wide):
        cl.bus_on(handle)
    buf = (ctypes.c_ubyte * 12)(*range(1, 13))
    for handle, dlc in ((wide, 12), (h, 8)):
        assert fake.call("canWrite", (handle, 0x123, ctypes.byref(buf), 12,
                                      kv.canMSG_STD)) == kv.canOK
        assert fake.wire[-1][:3] == (0x123, bytes(range(1, 9)), dlc), fake.wire[-1]
    assert fake.call("canWrite", (wide, 0x123, ctypes.byref(buf), 16,
                                  kv.canMSG_STD)) == kv.canERR_PARAM
    print("CANlib stand-in: open flags recorded, one protocol per channel, noSamp, large DLC "
          "sent  OK")


def test_kvaser_test_modes():
    """The modes for driver tests through CANlib: non-ISO CAN FD (python-can's handles and
    the status handle opened with canOPEN_CAN_FD_NONISO, read back; caps fd-non-iso where
    CANlib says the channel has it), cc-len8-dlc (a DLC of 9..15 sent through handles with
    canOPEN_ACCEPT_LARGE_DLC; without the mode refused, never DLC 8), triple sampling
    (noSamp 3 with the quanta, read back; a device that ignores it or refuses it), TDC left
    to the adapter or auto (its own: tdco not used, said); loopback, presume-ack, manual
    TDC, TDC off and triple sampling on CAN FD refused before anything changes, with what
    CANlib does. A bus whose stored settings ask for what the channel can't do opens
    without it, with the reason as a warning."""
    from ser2netweb.can.hub import settings_differ
    nonsio = kv.canOPEN_CAN_FD_NONISO
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.add_virtual()
        b = kvaser_backend(fd=True, data_bitrate=2_000_000)
        b.open()
        try:
            info = b.link_info()
            assert {"fd-non-iso", "cc-len8-dlc", "triple-sampling", "tdc-auto"} <= info.caps
            assert not {"loopback", "presume-ack", "tdc-manual", "one-shot"} & info.caps
            s = info.settings
            assert s.tdc_mode == "auto" and not s.fd_non_iso and not s.cc_len8_dlc, s
            assert not settings_differ(BusSettings(fd=True, data_bitrate=2_000_000,
                                                   listen_only=False), s)
            # non-ISO CAN FD: every handle in that mode (CANlib refuses a mixed channel)
            fd = {"fd": True, "bitrate": 500_000, "data_bitrate": 2_000_000,
                  "listen_only": False}
            b.apply(BusSettings(**fd, fd_non_iso=True))
            mine = fake.handles_of(0, external=False)
            assert mine and all(h.flags & nonsio and not h.flags & kv.canOPEN_CAN_FD
                                for h in mine), [hex(h.flags) for h in mine]
            assert leaf.non_iso and leaf.fd_params[0] == 2_000_000
            info = b.link_info()
            assert info.settings.fd_non_iso and not info.detail["warnings"], info.detail
            assert any(h.flags & kv.canOPEN_NO_INIT_ACCESS for h in mine), "a status handle"
            with fake.lock:
                assert fake._open(0, kv.canOPEN_CAN_FD, thread=-1) == kv.canERR_NOT_SUPPORTED
            b.send(0x10, F_FD | F_BRS, 12, bytes(range(12)))
            assert recv_all(b, 1)[0].own
            # TDC: the adapter's own; auto taken, its tdco not used (said)
            wanted = BusSettings(**fd, tdc_mode="auto", tdco=12)
            b.apply(wanted)
            info = b.link_info()
            assert info.settings.tdc_mode == "auto" and not info.settings.fd_non_iso
            assert any("tdco 12 is not used" in w for w in info.detail["warnings"]), info.detail
            assert not settings_differ(wanted, info.settings)
            # what CANlib has no setting for: refused before anything changes
            for asked, why in (({"loopback": True}, "canDRIVER_SELFRECEPTION"),
                               ({"presume_ack": True}, "presume-ack mode through CANlib"),
                               ({**fd, "tdc_mode": "manual", "tdcv": 5, "tdco": 9},
                                "compensates the transceiver's delay itself"),
                               ({**fd, "tdc_mode": "off"}, "to off"),
                               ({**fd, "triple_sampling": True}, "classic CAN mode")):
                opens = set_ups(fake)
                try:
                    b.apply(BusSettings(**{"bitrate": 500_000, "listen_only": False, **asked}))
                    raise AssertionError(f"{asked} taken")
                except NotSupported as e:
                    assert why in str(e), (asked, e)
                assert set_ups(fake) == opens, f"{asked}: the channel was opened again"
            # cc-len8-dlc: a classic frame of 8 bytes goes out with its DLC of 12
            b.apply(BusSettings(bitrate=500_000, listen_only=False, cc_len8_dlc=True))
            assert b.link_info().settings.cc_len8_dlc and not leaf.fd
            b.send(0x123, 0xC << F_RAW_DLC_SHIFT, 8, bytes(range(8)))
            echo = recv_all(b, 1)[0]
            assert echo.own and raw_dlc(echo.flags) == 12 and echo.data == bytes(range(8)), echo
            assert fake.wire[-1][:3] == (0x123, bytes(range(8)), 12), fake.wire[-1]
            # ... and without the mode it is refused, not sent as DLC 8
            b.apply(BusSettings(bitrate=500_000, listen_only=False))
            assert not b.link_info().settings.cc_len8_dlc
            sent = len(fake.wire)
            try:
                b.send(0x123, 0xC << F_RAW_DLC_SHIFT, 8, bytes(8))
                raise AssertionError("a DLC of 12 without cc-len8-dlc")
            except NotSupported as e:
                assert "cc-len8-dlc" in str(e), e
            assert len(fake.wire) == sent
            fake.inject(0, 0x7E8, bytes(8), dlc=15)      # received: always kept
            assert raw_dlc(recv_all(b, 1)[0].flags) == 15
            # triple sampling: noSamp 3 with the quanta, read back
            b.apply(BusSettings(bitrate=500_000, listen_only=False, triple_sampling=True))
            assert leaf.nosamp == 3 and leaf.params[0] == 500_000, (leaf.nosamp, leaf.params)
            info = b.link_info()
            assert info.settings.triple_sampling and not info.detail["warnings"], info.detail
            b.apply(BusSettings(bitrate=500_000, listen_only=False))
            assert leaf.nosamp == 1 and not b.link_info().settings.triple_sampling
        finally:
            b.close()
        # a device that keeps one sample per bit: refused (back to the settings before),
        # then no longer offered
        leaf.triple = "ignore"
        b = kvaser_backend(bitrate=250_000)
        b.open()
        try:
            try:
                b.apply(BusSettings(bitrate=500_000, listen_only=False, triple_sampling=True))
                raise AssertionError("triple sampling the device ignored")
            except NotSupported as e:
                assert "did not take triple sampling" in str(e), e
            info = b.link_info()
            assert "triple-sampling" not in info.caps and info.settings.bitrate == 250_000
            opens = set_ups(fake)
            try:
                b.apply(BusSettings(bitrate=500_000, listen_only=False, triple_sampling=True))
                raise AssertionError("triple sampling asked again")
            except NotSupported as e:
                assert "triple-sampling mode through CANlib" in str(e), e
            assert set_ups(fake) == opens
        finally:
            b.close()
        # one that refuses it (canSetBusParams: canERR_PARAM, while it takes the same timing
        # with one sample), asked for by the stored settings: it opens without it, with the
        # reason as a warning, and no longer offers it (test_kvaser_triple_sampling_refused)
        leaf.triple = "refuse"
        b = kvaser_backend(triple_sampling=True)
        b.open()
        try:
            info = b.link_info()
            assert not info.settings.triple_sampling and leaf.nosamp == 1
            assert "triple-sampling" not in info.caps, info.caps
            assert any("did not take triple sampling: canSetBusParams refused noSamp 3" in w
                       for w in info.detail["warnings"]), info.detail
        finally:
            b.close()
        # a channel without non-ISO CAN FD (the virtual one here), asked for by the stored
        # settings: opened in ISO mode, said; apply refuses it. Loopback (CANlib has none):
        # said, and the bus sends nothing (test_kvaser_stored_loopback)
        b = kvaser_backend(channel="1", fd=True, data_bitrate=2_000_000, fd_non_iso=True,
                           loopback=True)
        b.open()
        try:
            info = b.link_info()
            assert "fd-non-iso" not in info.caps and not info.settings.fd_non_iso, info
            text = " ".join(info.detail["warnings"])
            assert "loopback mode, which the adapter can't do through CANlib" in text, text
            assert "fd-non-iso mode through CANlib" in text, text
            assert all(h.flags & kv.canOPEN_CAN_FD and not h.flags & nonsio
                       for h in fake.handles_of(1, external=False))
            try:
                b.apply(BusSettings(fd=True, data_bitrate=2_000_000, listen_only=False,
                                    fd_non_iso=True))
                raise AssertionError("non-ISO on a channel without it")
            except NotSupported as e:
                assert "fd-non-iso mode through CANlib" in str(e), e
        finally:
            b.close()
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        fake.no_large_dlc = True        # a CANlib that refuses canOPEN_ACCEPT_LARGE_DLC
        b = kvaser_backend()
        b.open()
        try:
            assert "cc-len8-dlc" not in b.link_info().caps
            try:
                b.apply(BusSettings(listen_only=False, cc_len8_dlc=True))
                raise AssertionError("cc-len8-dlc without large DLCs")
            except NotSupported as e:
                assert "canOPEN_ACCEPT_LARGE_DLC" in str(e), e
        finally:
            b.close()
    print("Kvaser modes for driver tests: non-ISO, cc-len8-dlc sent, triple sampling read "
          "back (ignored, refused), TDC the adapter's own; the rest refused with the reason  OK")


def test_kvaser_open_choices():
    with kvaser_fake() as (fake, kvmod):
        fake.add_virtual()
        fake.add_leaf(serial=111)
        fake.add_leaf(serial=222)
        b = kvaser_backend(serial="222")
        b.open()
        try:
            assert b.link_info().detail["canlib_channel"] == 2
        finally:
            b.close()
        # a virtual channel by its number on the virtual device: CANlib channel 0 here
        b = kvaser_backend(serial="0:0")
        b.open()
        try:
            assert b.link_info().detail["canlib_channel"] == 0
        finally:
            b.close()
        # the USB form of a serial (Linux, Device Manager): the end of the EAN, then the serial
        b = kvaser_backend(serial="014244-222")
        b.open()
        try:
            assert b.link_info().detail["canlib_channel"] == 2
        finally:
            b.close()
        b = kvaser_backend(serial="999")
        try:
            b.open()
        except AdapterMissing as e:
            assert "999" in str(e), e
        else:
            raise AssertionError("a serial number nobody has matched")
        b = kvaser_backend(channel="7")
        try:
            b.open()
        except AdapterMissing as e:
            assert "no Kvaser channel 7" in str(e), e
        else:
            raise AssertionError("channel 7 of 3 opened")
        # manage off: only on a channel another program set up, never changing it
        b = kvaser_backend(channel="1", manage=False)
        try:
            b.open()
        except AdapterMissing as e:
            assert "manage is off" in str(e), e
        else:
            raise AssertionError("manage off opened a channel nobody set up")
        fake.external_open(1, bitrate=250_000)
        b.open()
        try:
            info = b.link_info()
            assert info.settings.bitrate == 250_000 and not info.detail["warnings"], info
            assert fake.channels[1].params[0] == 250_000
        finally:
            b.close()
        # apply: the bus is opened again with the new settings
        b = kvaser_backend(channel="2")
        b.open()
        try:
            b.apply(BusSettings(bitrate=250_000, listen_only=False))
            assert fake.channels[2].params[0] == 250_000
            assert b.link_info().settings.bitrate == 250_000
            b.apply(BusSettings(fd=True, bitrate=500_000, data_bitrate=4_000_000,
                                data_sample_point=0.7, listen_only=False))
            info = b.link_info()
            assert info.settings.fd and info.settings.data_bitrate == 4_000_000, info.settings
            assert abs(info.settings.data_sample_point - 0.7) < 0.01, info.settings
            assert not info.detail["warnings"], info.detail
            # 75 % does not fit 10 quanta (python-can's choice at 80 MHz): said, not hidden
            b.apply(BusSettings(fd=True, bitrate=500_000, data_bitrate=4_000_000,
                                data_sample_point=0.75, listen_only=False))
            text = " ".join(b.link_info().detail["warnings"])
            assert "data phase at 80.0%, not 75.0%" in text, text
        finally:
            b.close()
        # a virtual channel: no LEDs, no hardware time stamps
        b = kvaser_backend(channel="0")
        b.open()
        try:
            info = b.link_info()
            assert info.detail["virtual"] and "identify" not in info.caps, info.caps
            try:
                b.identify()
            except NotSupported:
                pass
            else:
                raise AssertionError("a virtual channel lit its LEDs")
        finally:
            b.close()
        # a virtual channel without silent mode listens only by not sending
        fake.channels[0].caps &= ~kv.canCHANNEL_CAP_SILENT_MODE
        b = kvaser_backend(channel="0", listen_only=True)
        b.open()
        try:
            info = b.link_info()
            assert info.settings.listen_only and info.detail["listen_only_emulated"], info.detail
            assert info.detail["driver_mode"] == "normal" and not info.detail["warnings"]
            try:
                b.send(0x1, 0, 1, b"\x01")
            except NotSupported:
                pass
            else:
                raise AssertionError("a listen-only virtual channel sent")
        finally:
            b.close()
        fake.channels[1].caps &= ~kv.canCHANNEL_CAP_SILENT_MODE     # a Leaf without it: refused
        try:
            kvaser_backend(channel="1", listen_only=True).open()
        except NotSupported as e:
            assert "no silent mode" in str(e), e
        else:
            raise AssertionError("listen-only on a channel without silent mode")
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf()
        fake.no_large_dlc = True
        b = kvaser_backend()
        b.open()
        try:
            info = b.link_info()
            assert info.detail["large_dlc"] is False
            assert any("DLC" in w for w in info.detail["warnings"]), info.detail
        finally:
            b.close()
    # CANlib missing
    import can.interfaces.kvaser.canlib as kvmod
    if getattr(kvmod, "__canlib", None) is None:
        try:
            kvaser_backend().open()
        except NotSupported as e:
            assert "CANlib" in str(e), e
        else:
            raise AssertionError("opened without CANlib")
    print("Kvaser open: serial match, channel range, manage off, apply, virtual, no CANlib  OK")


def test_kvaser_clock_wrap():
    tick_us = kv.PYTHONCAN_TICK_US
    with kvaser_fake(ulong_bits=32, clock_start_us=((1 << 32) - 30_000) * tick_us) as (fake, _m):
        fake.add_leaf()
        b = kvaser_backend()
        b.open()
        try:
            fake.inject(0, 0x1, b"\x01")
            first = recv_all(b, 1)[0]
            time.sleep(0.5)                  # the 32-bit tick count wraps 0.3 s after opening
            fake.inject(0, 0x2, b"\x02")
            second = recv_all(b, 1)[0]
            assert 0.4e9 < second.hw - first.hw < 3e9, (first.hw, second.hw)
            assert second.hw > (1 << 32) * tick_us * 1000, second.hw
            assert abs(second.ts - time.time_ns()) < 2 * 10**9, second.ts
            assert second.ts > first.ts
        finally:
            b.close()
    print("Kvaser clock: the 32-bit tick count wraps, time stamps go on  OK")


def test_adapter_list():
    with kvaser_fake() as (fake, kvmod):
        fake.add_leaf(serial=111)
        fake.add_virtual()
        fake.add_virtual()
        found = pc.kvaser_adapters(pc.canlib_of(pc.kvaser_module(__import__("can"))))
        assert [a["channel"] for a in found] == ["0", "1", "2"], found
        leaf = found[0]
        assert leaf["serial"] == "111" and leaf["ean"] == "73-30130-01424-4", leaf
        assert not leaf["virtual"] and found[1]["virtual"], found
        assert {"fd", "listen-only", "identify"} <= set(leaf["caps"]), leaf
        assert leaf["adapter"] == {"backend": "pythoncan", "match": {"serial": "111"},
                                   "pythoncan": {"interface": "kvaser", "channel": "0"}}, leaf
        assert "silent-mode" in leaf["detail"]["canlib_caps"], leaf
        # virtual channels (serial 0) by their channel on the virtual device: CANlib's
        # numbers move when a Leaf comes or goes (a Leaf borrowed over USB/IP, for one)
        assert [a["adapter"]["match"]["serial"] for a in found[1:]] == ["0:0", "0:1"], found
        fake.external_open(0)
        assert pc.kvaser_adapters(pc.canlib_of(kvmod))[0]["in_use"] is True
    adapters = pc.list_adapters(timeout=2.0, max_age=0)
    assert isinstance(adapters, list) and all(a["backend"] == "pythoncan" for a in adapters)
    print("adapter list: CANlib channels (serial, EAN, virtual, caps), python-can detect  OK")


class Records(logging.Handler):
    def __init__(self, level):
        super().__init__(level)
        self.got = []

    def emit(self, record):
        if record.name.startswith("can"):
            self.got.append((record.levelname, record.name, record.getMessage()))


def test_quiet_detection():
    can = __import__("can")
    lg = logging.getLogger("can")
    level, real = lg.level, can.detect_available_configs
    warn, debug = Records(logging.WARNING), Records(logging.DEBUG)
    root = logging.getLogger()
    root_level = root.level
    other = threading.Event()

    def elsewhere():   # (a running bus's thread logs meanwhile)
        logging.getLogger("can.kvaser").warning("a running bus's own warning")
        other.set()

    def fake(interfaces=None, timeout=5.0):
        logging.getLogger("can.pcan").warning("uptime library not available")
        with concurrent.futures.ThreadPoolExecutor() as pool:
            pool.submit(lambda: (
                logging.getLogger("can.systec").warning("not initialized"),
                logging.getLogger("can.interfaces.vector.canlib").error("a real error"))
            ).result()
        t = threading.Thread(target=elsewhere, name="can-reader-lab")
        t.start()
        t.join()
        logging.getLogger(pc.DETECT_LOGGER).warning("Timeout (2.00s) reached for interfaces: x")
        return [{"interface": "pcan", "channel": "PCAN_USBBUS1"}]

    lg.setLevel(logging.NOTSET)
    root.setLevel(logging.DEBUG)
    root.addHandler(warn)
    root.addHandler(debug)
    can.detect_available_configs = fake
    try:
        found = pc.list_adapters(timeout=2.0, max_age=0)
    finally:
        can.detect_available_configs = real
        root.removeHandler(warn)
        root.removeHandler(debug)
        root.setLevel(root_level)
        lg.setLevel(level)
    assert other.is_set()
    assert [a["channel"] for a in found if a["interface"] == "pcan"] == ["PCAN_USBBUS1"], found
    assert sorted(warn.got) == [
        ("ERROR", "can.interfaces.vector.canlib", "a real error"),
        ("WARNING", "can.interface.detect_available_configs",
         "Timeout (2.00s) reached for interfaces: x"),
        ("WARNING", "can.kvaser", "a running bus's own warning")], warn.got
    assert ("DEBUG", "can.pcan", "uptime library not available") in debug.got and \
        ("DEBUG", "can.systec", "not initialized") in debug.got, debug.got
    assert lg.propagate and not [h for h in lg.handlers if isinstance(h, pc._QuietDetection)]
    # the real search, in an interpreter that has imported none of python-can's interfaces
    code = ("import json, logging, sys\n"
            "got = []\n"
            "class H(logging.Handler):\n"
            "    def emit(self, r):\n"
            "        got.append([r.levelname, r.name, r.getMessage()])\n"
            "logging.getLogger().addHandler(H(logging.WARNING))\n"
            "from ser2netweb.can import pythoncan\n"
            "pythoncan.list_adapters(timeout=10.0, max_age=0)\n"
            "print(json.dumps(got))\n")
    root_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
    out = subprocess.run([sys.executable, "-c", code], cwd=root_dir, capture_output=True,
                         text=True, timeout=120, check=True)
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert not [g for g in got if g[0] == "WARNING" and g[1] != pc.DETECT_LOGGER], got
    print("adapter list: python-can's notes about optional interfaces as DEBUG; errors, "
          "its timeout and other threads' warnings kept  OK")


def test_kvaser_set_up_anew_under_the_hub():
    """Another program lets go of the Kvaser channel's settings while the hub sends a 1 ms
    periodic frame (window 1): the backend opens the bus again with the bus's settings
    inside the hub's reset_guard (python-can's shutdown waits up to 100 ms meanwhile), and
    afterwards the hub's scheduler still has the adapter and the frames go on."""
    from ser2netweb.can.frame import TxRequest
    from ser2netweb.can.hub import CanHub, CollectSink
    with kvaser_fake() as (fake, kvmod):
        leaf = fake.add_leaf()
        fake.external_open(0, bitrate=250_000)
        cfg = bus_config("kvaser", "0", bitrate=500_000, listen_only=False)
        cfg.tx.enabled = True
        cfg.tx.window = 1
        sync = fake.f_canWriteSync

        def slow_sync(hnd, timeout):   # (as a Leaf: python-can's shutdown waits for its queue)
            time.sleep(0.1)
            return sync(hnd, timeout)
        fake.f_canWriteSync = slow_sync
        hub = CanHub(cfg, log=logging.getLogger("test_can_pythoncan.hub"))
        hub.reopen_s = 0.1
        hub.start()
        try:
            assert eventually(lambda: hub.state == "running"), hub.snapshot()
            assert "init access" in hub.snapshot()["settings"]["warning"]
            s = hub.open_session("api", "ann", "operator", "", True, CollectSink())
            hub.periodic_add(s, TxRequest(0, 0x123, 0, 1, b"\x01", 0, 0), 1_000_000)
            assert eventually(lambda: len(fake.wire) > 50), len(fake.wire)
            backend = hub._backend
            with fake.lock:    # the other program lets go
                for h in [h for h in fake.handles_of(0) if h.external]:
                    fake._close(h)
            backend._kv._next_init_probe = 0.0
            # (the status thread asks whether the channel is free at most every
            # INIT_PROBE_S: a look that misses the moment, or whose answer that poll doesn't
            # act on, is followed by the next one INIT_PROBE_S later, which a wait as long
            # as INIT_PROBE_S itself didn't reach - Windows CI)
            assert eventually(lambda: leaf.params[0] == 500_000, 2 * pc.INIT_PROBE_S + 2), \
                leaf.params
            n = len(fake.wire)
            assert eventually(lambda: len(fake.wire) > n + 200, 3), (
                n, len(fake.wire), hub.snapshot()["tx"])
            assert hub.sched._backend is backend is hub._backend and hub.state == "running"
            assert eventually(lambda: not hub.snapshot()["settings"]["warning"], 3)
        finally:
            hub.stop()
    print("Kvaser set up anew under the hub (another program let go): transmission waits "
          "meanwhile, then goes on with the same adapter  OK")


def main():
    test_error_frames()
    test_decoding()
    test_without_python_can()
    if need("can", what="the python-can backend (virtual bus, Kvaser on a CANlib stand-in)"):
        test_python_can_internals()
        test_timing_kwargs()
        test_unsupported_choices()
        test_virtual_bus()
        test_reopen_while_reading()
        test_kvaser_frames()
        test_kvaser_status()
        test_kvaser_bus_off_held()
        test_kvaser_write_handle_receive_flags()
        test_kvaser_bus_off_held_shared()
        test_kvaser_failed_open_closes_handles()
        test_kvaser_status_handle_after_close()
        test_kvaser_status_handle_fallback()
        test_kvaser_init_access()
        test_kvaser_set_up_anew_under_the_hub()
        test_kvaser_tx_paths()
        test_fake_canlib_modes()
        test_kvaser_test_modes()
        test_kvaser_test_modes_under_the_hub()
        test_kvaser_triple_sampling_presets()
        test_kvaser_triple_sampling_refused()
        test_kvaser_triple_sampling_shared()
        test_kvaser_stored_loopback()
        test_kvaser_open_choices()
        test_kvaser_plugged_later()
        test_kvaser_clock_wrap()
        test_adapter_list()
        test_quiet_detection()
    print("\nPASS: python-can CAN backend")


if __name__ == "__main__":
    main()
