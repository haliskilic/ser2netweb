"""The python-can backend's pure parts and CANlib's typed calls (ser2netweb/can/pythoncan.py,
kvaser.py), without a bus.

Checked: the bit timing python-can is given (from the segments of both phases, a jump width
of its own, a quantum that is no whole number of clock periods, segments python-can refuses:
NotSupported, never ValueError; seeded: any segments give exactly those segments or
NotSupported), Kvaser's classic quanta for a bit of no whole bit rate; the listen-only
switches of every interface that has one; how python-can's failures become backend errors
(opening, sending, receiving, CANlib's codes); python-can installed but broken; the
adapter arguments that are no keyword arguments; error frames of an interface without the
Linux layout; CANlib error frames with arbitration lost, a device clock reading before its
start; CANlib frames of any flags (seeded: lengths, data, flags stay consistent); the
open hooks without python-can's functions, a failure with no bus in its traceback,
release of a handle given twice; kv.Canlib on a stand-in library: a missing function, one
whose argument types can't be set, error texts that fail, the hardware search of an older
CANlib, channel data it does not have, ioctl, a failed read; the adapter list with CANlib
on Linux, an older python-can's search without a timeout, a search that fails, values
that are no JSON. Run: python3 tests/can/test_can_pythoncan_units.py
"""
import contextlib
import ctypes
import logging
import os
import random
import sys
import threading
import time
import types
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._optional import need

from ser2netweb.can import errframe
from ser2netweb.can import kvaser as kv
from ser2netweb.can import pythoncan as pc
from ser2netweb.can.backend import (AdapterMissing, BackendError, BusSettings, NotPermitted,
                                    NotSupported, TxQueueFull)
from ser2netweb.can.config import CanBusConfig
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG,
                                  CAN_SFF_MASK, F_BRS, F_ESI, F_FD, F_TX, FD_LENGTHS, raw_dlc)

# python-can's kvaser module warns on import that CANlib is not there (it is not, here)
logging.getLogger("can").setLevel(logging.ERROR)


def raises(exc_type, fn, *args, **kw):
    try:
        fn(*args, **kw)
    except exc_type as e:
        return e
    raise AssertionError(f"{getattr(fn, '__name__', fn)}{args} did not raise {exc_type.__name__}")


# ---------------------------------------------------------------------------- python-can
def test_load_can_broken():
    """python-can installed but failing to import (a dependency of its own missing): the
    problem says so, not "pip install python-can"."""
    from ser2netweb import optional
    real, before = optional.load, pc.problem()

    def broken(module, dist, root=""):
        return None, optional.Problem(dist, False, "ImportError: wrapt is broken")
    optional.load = broken
    try:
        e = raises(NotSupported, pc.load_can)
        assert "python-can is installed but failed to import: ImportError: wrapt is broken" \
            in str(e) and "pip install python-can" not in str(e), e
        assert pc.problem() == str(e)
    finally:
        optional.load = real
    assert pc.problem() == before            # ("" where python-can is installed)
    print("python-can installed but broken: said so, not 'install it'  OK")


def test_listen_switches_and_args():
    import can
    assert pc._listen_kwargs(can, "cantact", True) == {"monitor": True}
    assert pc._listen_kwargs(can, "cantact", False) == {"monitor": False}
    assert pc._listen_kwargs(can, "seeedstudio", True) == {"operation_mode": "silent"}
    assert pc._listen_kwargs(can, "seeedstudio", False) == {"operation_mode": "normal"}
    assert pc._listen_kwargs(can, "systec", False) == {"state": can.BusState.ACTIVE}
    assert pc._listen_kwargs(can, "nixnet", True) == {"listen_only": True}
    assert pc._listen_kwargs(can, "virtual", True) == {}
    # every interface said to have a switch has one
    assert all(pc._listen_kwargs(can, i, True) is not None for i in pc.LISTEN_ONLY_INTERFACES)
    # adapter arguments: only keyword arguments, never the ones the backend sets itself
    for args in ("bitrate=5", ["a", 1], None, 42):
        assert pc._clean_args(args) == {}, args
    assert pc._clean_args({"f_clock": 1, "channel": "x", "interface": "y", "bad key": 1,
                           3: 4, "can_filters": [], "app_name": "x"}) == \
        {"f_clock": 1, "app_name": "x"}
    cfg = CanBusConfig(name="args")
    cfg.adapter.backend = "pythoncan"
    cfg.adapter.pythoncan.interface = " PCAN "
    cfg.adapter.pythoncan.channel = " PCAN_USBBUS1 "
    cfg.adapter.pythoncan.args = "not a dict"
    b = pc.PythonCanBackend(cfg, print)
    assert (b.interface, b.channel, b.args) == ("pcan", "PCAN_USBBUS1", {}), vars(b)
    assert b._name() == "pcan PCAN_USBBUS1"
    cfg.adapter.pythoncan.interface = ""
    assert pc.PythonCanBackend(cfg, print).interface == "kvaser"     # (the default)
    print("listen-only switches (cantact, seeedstudio, systec, nixnet), adapter arguments  OK")


def test_bit_timing_segments():
    import can
    # classic, from the segments: 16 quanta of 125 ns at 40 MHz (5 periods each)
    s = BusSettings(tq=125, prop_seg=5, phase_seg1=6, phase_seg2=4)
    t = pc.bit_timing(s, can, 40_000_000)
    assert isinstance(t, can.BitTiming) and (t.brp, t.tseg1, t.tseg2, t.sjw) == (5, 11, 4, 2), t
    assert t.bitrate == 500_000, t
    t = pc.bit_timing(BusSettings(tq=125, prop_seg=5, phase_seg1=6, phase_seg2=4, sjw=3), can,
                      40_000_000)
    assert t.sjw == 3, t
    # a quantum that is no whole number of clock periods (125 ns at 12 MHz: 1.5 periods)
    e = raises(NotSupported, pc.bit_timing, s, can, 12_000_000)
    assert "125 ns is not a whole number of clock periods of 12000000 Hz" in str(e), e
    e = raises(NotSupported, pc.bit_timing, BusSettings(tq=10, prop_seg=5, phase_seg1=6,
                                                        phase_seg2=4), can, 40_000_000)
    assert "not a whole number" in str(e), e          # (less than one period)
    # a jump width of its own on a timing found for the sample point
    t = pc.bit_timing(BusSettings(bitrate=500_000, sample_point=0.8, sjw=1), can, 40_000_000)
    assert t.sjw == 1 and t.bitrate == 500_000 and abs(t.sample_point - 80) < 3, t
    # what python-can refuses comes back as NotSupported (a jump width above phase 2)
    e = raises(NotSupported, pc.bit_timing, BusSettings(bitrate=500_000, sjw=4, sample_point=0.95),
               can, 40_000_000)
    assert "fits a 40000000 Hz clock" in str(e), e
    e = raises(NotSupported, pc.bit_timing, BusSettings(tq=25, prop_seg=1, phase_seg1=1,
                                                        phase_seg2=8), can, 40_000_000)
    assert "fits a 40000000 Hz clock" in str(e), e    # (a sample point below 50 %)
    # CAN FD from the segments of both phases at 80 MHz: 500 kbit/s and 2 Mbit/s
    s = BusSettings(fd=True, tq=25, prop_seg=33, phase_seg1=30, phase_seg2=16,
                    data_tq=25, data_prop_seg=7, data_phase_seg1=7, data_phase_seg2=5)
    t = pc.bit_timing(s, can, 80_000_000)
    assert isinstance(t, can.BitTimingFd), t
    assert (t.nom_brp, t.nom_tseg1, t.nom_tseg2, t.nom_sjw) == (2, 63, 16, 8), t
    assert (t.data_brp, t.data_tseg1, t.data_tseg2, t.data_sjw) == (2, 14, 5, 2), t
    assert (t.nom_bitrate, t.data_bitrate) == (500_000, 2_000_000), t
    s.sjw, s.data_sjw = 4, 3
    t = pc.bit_timing(s, can, 80_000_000)
    assert (t.nom_sjw, t.data_sjw) == (4, 3), t
    e = raises(NotSupported, pc.bit_timing, BusSettings(fd=True, tq=25, prop_seg=33,
                                                        phase_seg1=30, phase_seg2=16, data_tq=30,
                                                        data_phase_seg1=7, data_phase_seg2=5),
               can, 80_000_000)
    assert "30 ns is not a whole number" in str(e), e
    # CAN FD for the sample points, with jump widths of its own (one phase or both)
    for sjw, data_sjw in ((2, 0), (0, 3), (5, 2)):
        s = BusSettings(fd=True, bitrate=500_000, data_bitrate=2_000_000, sjw=sjw,
                        data_sjw=data_sjw)
        t = pc.bit_timing(s, can, 80_000_000)
        assert (t.nom_bitrate, t.data_bitrate) == (500_000, 2_000_000), t
        assert (not sjw or t.nom_sjw == sjw) and (not data_sjw or t.data_sjw == data_sjw), t
    e = raises(NotSupported, pc.bit_timing, BusSettings(fd=True, bitrate=500_000,
                                                        data_bitrate=2_000_000, data_sjw=40),
               can, 80_000_000)
    assert "fits a 80000000 Hz clock" in str(e), e
    # Kvaser's classic quanta: segments that make no whole bit rate
    e = raises(NotSupported, pc.kvaser_timing_kwargs,
               BusSettings(tq=300, prop_seg=5, phase_seg1=6, phase_seg2=4), can)
    assert "16 quanta of 300 ns is not a whole bit rate" in str(e), e
    assert pc.kvaser_timing_kwargs(BusSettings(tq=125, prop_seg=5, phase_seg1=6, phase_seg2=4,
                                               sjw=1), can)["sjw"] == 1
    print("bit timing: segments of both phases, jump widths, quanta that don't fit  OK")


def test_calculated_segments_are_taken():
    """What the bit timing calculator offers for a Kvaser goes through CANlib with exactly its
    segments: its tq of 12.5 ns (one period at 80 MHz) is told as 13."""
    import can

    from ser2netweb.can import bittiming as bt
    for controller in ("kvaser-rt", "kvaser-kcan"):
        for rate, data_rate in ((1_000_000, 0), (800_000, 0), (500_000, 0), (1_000_000, 8_000_000),
                                (500_000, 5_000_000), (500_000, 2_000_000)):
            r = bt.calculate(controller, rate, data_bitrate=data_rate, limit=2000)
            best = dict(r["best"]["settings"])
            if data_rate:
                best.update(r["data"]["best"]["settings"], fd=True)
            s = BusSettings(**best)
            kw = pc.kvaser_timing_kwargs(s, can)
            t = kw.get("timing")
            got = (kw["bitrate"], 0) if t is None else (t.nom_bitrate, t.data_bitrate)
            assert got == (rate, data_rate), (controller, best, kw)
            assert pc.kvaser_segments_bitrate(s) == rate, best
    print("the calculator's best settings for a Kvaser are taken by the CANlib path  OK")


def test_reader_lock():
    """Who wants the lock gets it after the reader's current read, however fast that one takes
    it again; a frame queue emptied by another thread meanwhile is no error."""
    lock = pc._ReaderLock()
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            with lock.reader():
                time.sleep(0.05)

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    try:
        started = time.monotonic()
        for _ in range(20):
            with lock:
                pass
        took = time.monotonic() - started
    finally:
        stop.set()
        t.join(10)
    assert took < 5, f"{took:.1f} s for 20 turns of a 0.05 s read"
    assert lock._nobody.is_set() and not lock._waiting

    b = pc.PythonCanBackend(CanBusConfig.from_dict({
        "name": "x", "adapter": {"backend": "pythoncan", "pythoncan": {
            "interface": "virtual", "channel": "units-reader"}}}), lambda text: None)
    b.open()

    class Queue(deque):       # (looked at only while nobody else may empty it)
        def popleft(self):
            assert b._rx_lock._lock.locked(), "taken without the lock"
            return super().popleft()

    b._injected = Queue([pc.RawRx(1, 0, 0x20000004, 0, 8, bytes(8), False, 0)])
    assert len(b.recv(0.01)) == 1
    b.close()
    print("the reader's lock: others get their turn; waiting frames are taken under it  OK")


def test_bit_timing_fuzz():
    """Any classic segments: exactly those segments, or NotSupported (never another error);
    those inside the ranges every controller takes always fit."""
    import can
    seed = random.randrange(1 << 30)
    rng = random.Random(seed)
    outcomes = {"fit": 0, "refused": 0}
    try:
        for _ in range(400):
            f_clock = rng.choice((8_000_000, 16_000_000, 24_000_000, 40_000_000, 80_000_000))
            brp = rng.randint(1, 70)
            exact = rng.random() < 0.85
            tq = brp * 10**9 // f_clock + (0 if exact else rng.randint(1, 7))
            prop, ph1, ph2 = rng.randint(0, 9), rng.randint(1, 9), rng.randint(1, 9)
            sjw = rng.choice((0, 0, 1, 2, 3, 4, 5))
            s = BusSettings(tq=tq, prop_seg=prop, phase_seg1=ph1, phase_seg2=ph2, sjw=sjw)
            # (tq is told in whole ns: within 1 ns of a whole number of periods is that many)
            periods = round(tq * f_clock / 1e9)
            whole = periods >= 1 and abs(periods * 1e9 / f_clock - tq) < 1
            want_sjw = sjw or max(1, min(ph1, ph2 // 2))
            tseg1, nbt = prop + ph1, 1 + prop + ph1 + ph2
            safe = (whole and periods <= 32 and 1 <= tseg1 <= 16
                    and ph2 <= 8 and want_sjw <= min(4, ph2) and (1 + tseg1) / nbt >= 0.5)
            try:
                t = pc.bit_timing(s, can, f_clock)
            except NotSupported as e:
                assert not safe, (s, f_clock, e)
                assert "clock" in str(e), e
                outcomes["refused"] += 1
                continue
            assert whole, (s, f_clock, t)
            assert (t.brp, t.tseg1, t.tseg2, t.sjw) == (periods, tseg1, ph2, want_sjw), (
                s, f_clock, t)
            outcomes["fit"] += 1
        assert min(outcomes.values()) > 40, outcomes
    except AssertionError:
        print(f"seed {seed}")
        raise
    print(f"bit timing fuzz: {outcomes['fit']} fit as given, {outcomes['refused']} refused "
          "(NotSupported only)  OK")


# ---------------------------------------------------------------------------- errors
def test_error_mapping():
    import can
    from can.exceptions import (CanInitializationError, CanInterfaceNotImplementedError,
                                CanOperationError)
    # CANlib's codes
    for code, cls in ((kv.canERR_NOTFOUND, AdapterMissing), (kv.canERR_HARDWARE, AdapterMissing),
                      (kv.canERR_NOT_SUPPORTED, NotSupported), (kv.canERR_PARAM, NotSupported),
                      (kv.canERR_NOT_IMPLEMENTED, NotSupported),
                      (kv.canERR_NO_ACCESS, NotPermitted), (kv.canERR_TXBUFOFL, BackendError),
                      (kv.canERR_NOMEM, BackendError)):
        e = pc._canlib_error(kv.CanlibError("canBusOn", code))
        assert type(e) is cls and "CANlib canBusOn failed" in str(e), (code, e)
        assert kv.ERROR_NAMES[code] in str(e), e
    # opening: what python-can raised
    given = AdapterMissing("already one of ours")
    assert pc._open_error(given, "pcan") is given
    kverr = CanInitializationError("canOpenChannel failed", error_code=kv.canERR_NOCHANNELS)
    assert type(pc._open_error(kverr, "kvaser")) is AdapterMissing
    assert type(pc._open_error(kverr, "pcan")) is AdapterMissing     # (not CANlib's codes)
    for exc, cls, words in (
            (CanInterfaceNotImplementedError("no driver"), NotSupported, "can't use the pcan"),
            (NotImplementedError("later"), NotSupported, "can't use the pcan"),
            (ValueError("bitrate 7"), NotSupported, "refused the settings for pcan"),
            (TypeError("unexpected keyword"), NotSupported, "refused the settings for pcan"),
            (CanInitializationError("no device"), AdapterMissing, "pcan adapter did not open"),
            (OSError(19, "No such device"), AdapterMissing, "pcan adapter did not open"),
            (RuntimeError("odd"), BackendError, "pcan adapter did not open: RuntimeError: odd")):
        e = pc._open_error(exc, "pcan")
        assert type(e) is cls and words in str(e) and type(exc).__name__ in str(e), (exc, e)
    # sending
    full = TxQueueFull("x")
    assert pc._tx_error(full) is full
    for exc, cls in ((CanOperationError("Transmit buffer full"), TxQueueFull),
                     (CanOperationError("failed", error_code=kv.canERR_TXBUFOFL), TxQueueFull),
                     (CanOperationError("failed", error_code=105), TxQueueFull),
                     (OSError(105, "No buffer space available"), TxQueueFull),
                     (CanOperationError("gone", error_code=kv.canERR_HARDWARE), AdapterMissing),
                     (OSError(19, "No such device"), AdapterMissing),
                     (CanOperationError("bad frame", error_code=kv.canERR_PARAM), BackendError),
                     (ValueError("odd"), BackendError)):
        e = pc._tx_error(exc)
        assert type(e) is cls, (exc, e)
    # (3.12.0) Vector's way of saying it, by its text ("_" read as a space) or its code
    # (11 only from Vector's error: another interface's 11 is something else)

    class VectorOperationError(CanOperationError):
        pass
    for exc, cls in ((CanOperationError("xlCanTransmit failed (XL_ERR_QUEUE_IS_FULL) "
                                        "[Error Code 11]", error_code=11), TxQueueFull),
                     (VectorOperationError("xlCanTransmit failed", error_code=11), TxQueueFull),
                     (CanOperationError("failed", error_code=11), BackendError),
                     (CanOperationError("ERR_QUEUE_FULL"), TxQueueFull)):
        e = pc._tx_error(exc)
        assert type(e) is cls, (exc, e)
    assert "refused the frame: ValueError: odd" in str(pc._tx_error(ValueError("odd")))
    assert "stopped taking frames" in str(pc._tx_error(OSError(19, "No such device")))
    # receiving: always "missing" (the hub's watcher opens it again)
    gone = AdapterMissing("x")
    assert pc._rx_error(gone) is gone
    e = pc._rx_error(kv.CanlibError("canReadWait", kv.canERR_HARDWARE))
    assert type(e) is AdapterMissing and "Kvaser channel stopped answering" in str(e), e
    e = pc._rx_error(can.CanOperationError("read failed"))
    assert type(e) is AdapterMissing and "stopped answering: CanOperationError" in str(e), e
    print("errors: CANlib codes, python-can's open / send / receive failures as backend "
          "errors  OK")


# ---------------------------------------------------------------------------- frames
def test_frames():
    import can
    now = 1_700_000_000 * 10**9
    # an error frame of an interface without the linux/can/error.h layout: a bus error
    msg = can.Message(is_error_frame=True, arbitration_id=0x1234, data=b"\x01\x02",
                      timestamp=now / 1e9)
    raw = pc.message_to_raw(msg, "pcan", True, now)
    assert raw.can_id == CAN_ERR_FLAG | errframe.CAN_ERR_BUSERROR | errframe.CAN_ERR_PROT, raw
    assert raw.length == errframe.CAN_ERR_DLC and raw.data == bytes(8) and not raw.own, raw
    assert pc.message_to_raw(msg, "pcan", False, now) is None    # (berr reporting off)
    # remote frames: DLC above 8 kept as a raw DLC, no data
    raw = pc.message_to_raw(can.Message(arbitration_id=0x10, is_remote_frame=True, dlc=12,
                                        is_extended_id=False), "pcan", True, now)
    assert raw.can_id == 0x10 | CAN_RTR_FLAG and raw.length == 8 and raw.data == b"", raw
    assert raw_dlc(raw.flags) == 12, raw
    # CANlib: arbitration lost (single shot)
    can_id, data = pc.kvaser_error_frame(kv.canMSG_ABL)
    assert can_id == CAN_ERR_FLAG | errframe.CAN_ERR_LOSTARB and data == bytes(8), (can_id, data)
    can_id, data = pc.kvaser_error_frame(kv.canMSG_ABL | kv.canMSG_TXNACK)
    assert can_id & errframe.CAN_ERR_LOSTARB and can_id & errframe.CAN_ERR_ACK, hex(can_id)
    # a reading before the device clock's start (the computer's clock went back): kept raw
    tick, mod = 10_000, 1 << 32
    clock = pc.DeviceClock(tick, 0, 0, 10**12)
    assert clock.ticks(mod - 1, 32, 0) == mod - 1       # (not -1)
    assert clock.device_ns(4, 32, 0) == (mod + 4) * tick     # (it wraps from there on)
    print("frames: foreign error frames, remote DLC, arbitration lost, clock before start  OK")


def test_kvaser_frames_fuzz():
    """CANlib frames of any flags, DLC and data: every result is consistent (lengths, data,
    identifier masks, FD flags, echoes, error frames in the linux/can/error.h layout)."""
    seed = random.randrange(1 << 30)
    rng = random.Random(seed)
    bits = (kv.canMSG_RTR, kv.canMSG_STD, kv.canMSG_EXT, kv.canMSG_ERROR_FRAME, kv.canMSG_TXACK,
            kv.canMSG_LOCAL_TXACK, kv.canMSG_TXNACK, kv.canMSG_ABL, kv.canFDMSG_FDF,
            kv.canFDMSG_BRS, kv.canFDMSG_ESI, kv.canMSGERR_HW_OVERRUN, kv.canMSGERR_STUFF,
            kv.canMSGERR_FORM, kv.canMSGERR_CRC, kv.canMSGERR_BIT0, kv.canMSGERR_BIT1)
    seen = set()
    try:
        for _ in range(3000):
            flags = 0
            for b in bits:
                if rng.random() < 0.15:
                    flags |= b
            dlc = rng.randint(0, 70)
            ident = rng.getrandbits(32)
            data = bytes(rng.getrandbits(8) for _ in range(min(dlc, 64)))
            berr = rng.random() < 0.5
            out = pc.kvaser_message_to_raw(kv.RawMessage(ident, data, dlc, flags, 0), 5, 7, berr)
            assert all(f.ts == 5 and f.hw == 7 and not f.own for f in out), out
            if flags & kv.canMSGERR_HW_OVERRUN:
                assert out[0].can_id == CAN_ERR_FLAG | errframe.CAN_ERR_CRTL, out
                assert out[0].data[1] == errframe.CAN_ERR_CRTL_RX_OVERFLOW, out
                seen.add("overrun")
            errors = flags & (kv.canMSG_ERROR_FRAME | kv.canMSG_TXNACK | kv.canMSG_ABL)
            if errors:
                rest = out[1:] if flags & kv.canMSGERR_HW_OVERRUN else out
                assert len(rest) <= 1, out
                for f in rest:
                    assert f.can_id & CAN_ERR_FLAG and f.length == len(f.data) == 8, f
                    assert berr or not errframe.is_bus_error(f.can_id), f
                seen.add("error")
                continue
            f = out[-1]
            assert not f.can_id & CAN_ERR_FLAG, f
            ext = bool(flags & kv.canMSG_EXT)
            assert bool(f.can_id & CAN_EFF_FLAG) == ext, f
            assert f.can_id & (CAN_EFF_MASK if ext else CAN_SFF_MASK) == \
                ident & (CAN_EFF_MASK if ext else CAN_SFF_MASK), f
            assert bool(f.flags & F_TX) == bool(flags & (kv.canMSG_TXACK | kv.canMSG_LOCAL_TXACK))
            if flags & kv.canFDMSG_FDF:
                assert f.flags & F_FD and f.length in FD_LENGTHS and len(f.data) == f.length, f
                assert bool(f.flags & F_BRS) == bool(flags & kv.canFDMSG_BRS), f
                assert bool(f.flags & F_ESI) == bool(flags & kv.canFDMSG_ESI), f
                assert f.data[:min(dlc, f.length)] == data[:min(dlc, f.length)], (f, data)
                seen.add("fd")
            else:
                assert not f.flags & (F_FD | F_BRS | F_ESI) and f.length == min(dlc, 8), f
                assert raw_dlc(f.flags) == (min(dlc, 15) if dlc > 8 else 0), f
                if flags & kv.canMSG_RTR:
                    assert f.can_id & CAN_RTR_FLAG and f.data == b"", f
                    seen.add("remote")
                else:
                    assert f.data == data[:f.length].ljust(f.length, b"\0"), (f, data)
                    seen.add("classic")
        assert seen == {"overrun", "error", "fd", "remote", "classic"}, seen
    except AssertionError:
        print(f"seed {seed}")
        raise
    print("CANlib frames fuzz: lengths, data, masks, FD flags, echoes, error frames  OK")


# ---------------------------------------------------------------------------- Kvaser glue
def test_kvaser_glue():
    import can
    from tests._fake_canlib import FakeCanlib
    # the open hooks on a module without python-can's functions: only one open at a time
    state = {}
    with pc.kvaser_open_hooks(types.SimpleNamespace(), state):
        assert pc._OPEN_LOCK.locked()
        assert state == {"handles": [], "flags": [], "large_dlc": True}, state
    assert not pc._OPEN_LOCK.locked()
    # a failure with no python-can bus in its traceback: no bus to close
    try:
        int("x")
    except ValueError as e:
        assert pc.failed_bus(e, can) is None
    # a handle given twice is closed once (CANlib may have handed the number out again)
    fake = FakeCanlib()
    fake.add_leaf()
    cl = kv.Canlib(fake.dll)
    h = cl.open_channel(0, 0)
    cl.bus_on(h)
    pc.release_kvaser(can, cl, None, [h, ctypes.c_int(h)])
    closes = [c for c in fake.calls if c[0] == "canClose"]
    assert len(closes) == 1 and not fake.handles, (closes, fake.handles)
    # python-can without a usable kvaser interface
    saved = sys.modules.get("can.interfaces.kvaser.canlib")
    sys.modules["can.interfaces.kvaser.canlib"] = None
    try:
        e = raises(NotSupported, pc.kvaser_module, can)
        assert f"python-can {can.__version__} has no usable Kvaser interface" in str(e), e
    finally:
        if saved is None:
            sys.modules.pop("can.interfaces.kvaser.canlib", None)
        else:
            sys.modules["can.interfaces.kvaser.canlib"] = saved
    print("Kvaser glue: hooks without python-can's functions, no bus in a traceback, a "
          "handle closed once, no kvaser interface  OK")


class _SlotFn:
    """A library function whose attributes can't be set (argtypes, restype)."""
    __slots__ = ("fn",)

    def __init__(self, fn):
        self.fn = fn

    def __call__(self, *args):
        return self.fn(*args)


def test_canlib_calls():
    from tests._fake_canlib import FakeCanlib
    fake = FakeCanlib()
    leaf = fake.add_leaf(serial=4711)
    cl = kv.Canlib(fake.dll)
    # a function this library does not have
    e = raises(kv.CanlibError, cl.call, "canGetBusStatisticsEx", 0)
    assert e.code == kv.canERR_NOT_IMPLEMENTED and "no such function" in str(e), e
    # one whose argument types can't be set: called as it is
    real = fake.dll

    class Dll:
        def __getitem__(self, name):
            if name == "canGetNumberOfChannels":
                return _SlotFn(real[name])
            return real[name]
    assert kv.Canlib(Dll()).channel_count() == 1
    # error texts: the library's, or none when it can't give one
    assert cl.error_text(kv.canERR_PARAM) == "Error in parameter"
    fake.failing["canGetErrorText"] = kv.canERR_PARAM
    assert cl.error_text(kv.canERR_PARAM) == ""
    e = raises(kv.CanlibError, cl.bus_on, 99)
    assert str(e) == "CANlib canBusOn failed: canERR_INVHANDLE.", e
    del fake.failing["canGetErrorText"]

    def oserror(*args):
        raise OSError("access violation")

    class Broken:
        def __getitem__(self, name):
            return oserror if name == "canGetErrorText" else real[name]
    assert kv.Canlib(Broken()).error_text(kv.canERR_PARAM) == ""
    # the hardware search: canEnumHardwareEx, else canEnumHardware (older CANlib), else none
    assert cl.enum_hardware() is True
    calls = []

    class Older:
        def __getitem__(self, name):
            if name == "canEnumHardwareEx":
                raise AttributeError(name)
            if name == "canEnumHardware":
                return lambda: calls.append(name) or 0
            return real[name]
    assert kv.Canlib(Older()).enum_hardware() is True and calls == ["canEnumHardware"]
    assert kv.Canlib({}).enum_hardware() is False      # (neither: KeyError)
    # channel data CANlib does not have: left empty
    fake.failing["canGetChannelData"] = kv.canERR_NOT_IMPLEMENTED
    info = cl.channel_info(0)
    assert info == kv.ChannelInfo(0, "", "", 0, "", 0, 0, 0, 0, "", "", ""), info
    assert info.describe() == "Kvaser channel 0" and not info.virtual and info.cap_names == []
    del fake.failing["canGetChannelData"]
    info = cl.channel_info(0)
    assert info.serial == 4711 and info.firmware == "3.25.0.753", info
    assert info.describe().startswith("Kvaser Leaf v3, serial 4711, EAN 73-30130-01424-4")
    # EAN and version words
    assert kv.version4(0) == ""
    assert kv.decode_ean(int("123456", 16).to_bytes(8, "little")) == "123456"
    assert kv.decode_ean(b"") == ""
    # ioctl with a number, and one this library does not have
    h = cl.open_channel(0, 0)
    cl.ioctl_uint(h, kv.canIOCTL_SET_TXACK, 1)
    assert fake.handles[h].txack is True
    cl.ioctl_uint(h, kv.canIOCTL_SET_TXACK, 0)
    assert fake.handles[h].txack is False
    e = raises(kv.CanlibError, cl.ioctl_uint, h, 0x7777, 1)
    assert e.code == kv.canERR_NOT_IMPLEMENTED, e
    # reading: nothing within the time, a frame, a handle that is gone
    cl.bus_on(h)
    bufs = (ctypes.c_long(0), (ctypes.c_ubyte * 64)(), ctypes.c_uint(0), ctypes.c_uint(0),
            ctypes.c_ulong(0))
    assert cl.read(h, 0, *bufs) is False
    fake.inject(0, 0x123, b"\x01\x02")
    assert cl.read(h, 100, *bufs) is True and bufs[0].value == 0x123 and bufs[2].value == 2
    cl.close(h)
    e = raises(kv.CanlibError, cl.read, h, 0, *bufs)
    assert e.code == kv.canERR_INVHANDLE and "canReadWait" in str(e), e
    assert leaf.handles == []
    print("CANlib calls: missing functions, fixed argument types, error texts, older "
          "hardware search, missing channel data, ioctl, failed read  OK")


@contextlib.contextmanager
def _detect(fn):
    import can
    real = can.detect_available_configs
    can.detect_available_configs = fn
    try:
        yield
    finally:
        can.detect_available_configs = real


def test_adapter_list_paths():
    import can.interfaces.kvaser.canlib as kvmod

    from tests._fake_canlib import FakeCanlib
    asked = []

    def old_search(interfaces=None, **kw):     # python-can before 4.6: no timeout
        asked.append((tuple(interfaces), kw))
        if "timeout" in kw:
            raise TypeError("detect_available_configs() got an unexpected keyword 'timeout'")
        return [{"interface": "pcan", "channel": "PCAN_USBBUS1", "serial": 77,
                 "supports_fd": True, "device_id": None, "handle": object(), "list": [1]},
                {"interface": "gs_usb", "channel": "0", "serial": None}]

    def failing(interfaces=None, timeout=5.0):
        raise RuntimeError("the search itself failed")
    real_has = pc._has_linux_canlib
    fake = FakeCanlib()
    fake.add_leaf(serial=111)
    fake.add_virtual()
    try:
        pc._has_linux_canlib = lambda: True      # (as with Kvaser linuxcan installed)
        fake.install(kvmod)
        with _detect(old_search):
            found = pc.list_adapters(timeout=1.0, max_age=0)
        assert [(a["interface"], a["channel"]) for a in found] == [
            ("kvaser", "0"), ("kvaser", "1"), ("pcan", "PCAN_USBBUS1"), ("gs_usb", "0")], found
        assert asked == [(pc.DETECT_INTERFACES, {"timeout": 1.0}), (pc.DETECT_INTERFACES, {})]
        pcan, gs = found[2], found[3]
        assert pcan["serial"] == "77" and gs["serial"] == "", found
        assert pcan["detail"] == {"serial": 77, "supports_fd": True, "device_id": None}, pcan
        assert pcan["caps"] == ["berr-reporting", "listen-only"], pcan
        assert gs["caps"] == ["berr-reporting"], gs
        assert pcan["adapter"] == {"backend": "pythoncan", "match": {"serial": ""},
                                   "pythoncan": {"interface": "pcan",
                                                 "channel": "PCAN_USBBUS1"}}, pcan
        # kept for max_age: the same list without a search (a copy of it)
        cached = pc.list_adapters(max_age=60)
        assert cached == found and cached is not found and len(asked) == 2
        cached.clear()
        assert pc.list_adapters(max_age=60) == found
        # a search that fails: the CANlib channels only
        with _detect(failing):
            found = pc.list_adapters(max_age=0)
        assert [a["interface"] for a in found] == ["kvaser", "kvaser"], found
        # CANlib that is not there after all: the others only
        fake.uninstall()
        with _detect(old_search):
            found = pc.list_adapters(max_age=0)
        if getattr(kvmod, "__canlib", None) is None:
            assert [a["interface"] for a in found] == ["pcan", "gs_usb"], found
    finally:
        fake.uninstall()
        pc._has_linux_canlib = real_has
        pc._list_cache.clear()
    print("adapter list: CANlib on Linux, an older python-can's search, a failed search, "
          "no CANlib, values that are no JSON, the cache  OK")


def main():
    test_load_can_broken()
    if need("can", what="the python-can backend's parts that need python-can"):
        test_listen_switches_and_args()
        test_bit_timing_segments()
        test_calculated_segments_are_taken()
        test_reader_lock()
        test_bit_timing_fuzz()
        test_error_mapping()
        test_frames()
        test_kvaser_frames_fuzz()
        test_kvaser_glue()
        test_canlib_calls()
        test_adapter_list_paths()
    print("\nPASS: python-can backend, pure parts and CANlib calls")


if __name__ == "__main__":
    main()
