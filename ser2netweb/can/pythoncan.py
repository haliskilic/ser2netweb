"""CAN adapters through python-can, an optional package: on Windows a Kvaser Leaf (any
Kvaser channel) through Kvaser CANlib, and on any computer what python-can drives (PCAN,
Vector, IXXAT, gs_usb/candleLight, SLCAN serial adapters, its in-process virtual bus).

python-can opens and closes the bus, sends, and (except for Kvaser) receives. For Kvaser
this backend reads with CANlib itself, on the handle python-can opened, to keep what
python-can's Message drops: the overrun flags (frames the device or the driver lost), the
DLC 9..15 of a classic frame, and whether an echo is a frame of this bus or of another
program. Status, error counters, bus load and the settings the channel really runs come
from CANlib too (kvaser.py), on a handle of the thread that asks.

The modes for driver tests (backend.TEST_MODES) and TDC: for Kvaser what CANlib has
(kvaser_modes_problem): non-ISO CAN FD (the handles opened with canOPEN_CAN_FD_NONISO),
cc-len8-dlc (a classic frame sent with its DLC of 9..15: the handles take one with
canOPEN_ACCEPT_LARGE_DLC; one received is always kept), triple sampling on classic CAN
(canSetBusParams' noSamp 3, read back: the device is said not to take it only when it
refuses noSamp 3 with a timing it takes with one sample, or keeps one sample while this
bus has the channel's settings), and transmitter delay compensation left to the adapter or
"auto" (it compensates itself; CANlib takes no TDC values). Loopback, presume-ack and
manual TDC or TDC off are refused with what CANlib does instead. The other interfaces get
none of them through python-can (TDC off neither: the adapter keeps its own). A bus whose
stored settings ask for loopback anyway opens without it and sends nothing: what it sent
would go onto the bus.

Threads: recv() runs in the hub's reader thread, send() in its scheduler thread, the rest in
its status thread. For Kvaser the reader alone reads python-can's read handle and the sender
alone writes its write handle (flush and restart take both locks first); status queries go
through a CANlib handle of the asking thread, opened without init access (a CANlib that
tells such a handle its own state rather than the channel's is noticed when the bus opens:
the status is then read through python-can's write handle, between two sends).

Echoes: own=True only for a frame this backend sent. python-can's virtual bus echoes
exactly those. CANlib echoes, on python-can's read handle, every frame that another handle
of the channel sent: the write handle of this bus and every other program's; those are
told apart by matching the frames this backend handed over, in order (a frame that matches
none is another program's: F_TX with own=False). python-can's socketcan marks the frames
other programs of this computer sent: F_TX with own=False too. confirms_tx is true for the
first two
interfaces only; the hub times the transmit slots of every other one.

Time stamps (Frame.ts, ns since the epoch): python-can gives float seconds. For Kvaser,
python-can maps the device's clock (10 µs ticks since the handle went on bus) to the epoch
with an offset it measures once, when it opens the bus, and the tick count it reads is a C
unsigned long, 32 bits on Windows: it wraps every 2**32 ticks (11.93 hours), and the
device's clock drifts from the computer's. This backend reads the same ticks, unwraps them
(Frame.hw: ns on the device's clock) and corrects python-can's offset every 10 s, by at
most 1 ms each time (a step of the computer's clock above 10 s is taken at once). For the
other interfaces ts is python-can's stamp when it is near the computer's time, else the
time of reception, with the interface's own stamp as hw."""
from __future__ import annotations

import contextlib
import ctypes
import dataclasses
import errno
import importlib
import logging
import math
import queue
import sys
import threading
import time
import traceback
from collections import deque
from typing import TYPE_CHECKING, Any, Callable, Collection, Iterator

from .. import optional
from . import errframe
from . import kvaser as kv
from .backend import (NOT_ASKED, AdapterMissing, BackendError, BusSettings, LinkInfo,
                      NotPermitted, NotSupported, RawRx, TxQueueFull, unsupported)
from .frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, F_BRS,
                    F_ESI, F_FD, F_RAW_DLC_SHIFT, F_TX, FD_LENGTHS, fd_length, len_ok, raw_dlc)

if TYPE_CHECKING:
    from .config import CanBusConfig

LOG = logging.getLogger("ser2net.can.pythoncan")

MAX_BATCH = 256        # frames one recv() returns at most
WAIT_SLICE = 0.1       # recv() waits in slices this long: apply() and close() never wait longer
RESYNC_S = 10.0        # how often the Kvaser clock offset is measured again
BLINK_MS = 300         # identify: the LEDs on, then off, this long each
INIT_PROBE_S = 5.0     # how often a channel another program set up is asked whether it let go
MAX_PENDING = 1024     # Kvaser: own frames waiting for their echo, at most
# Kvaser: how deep an echo is looked for among them: past a full burst and a window of frames
# whose echoes never come (scheduler.BURST_MAX + WINDOW_MAX)
MATCH_DEPTH = 64

# interfaces that echo the frames this backend sends, in the order they went out
ECHO_INTERFACES = frozenset({"kvaser", "virtual"})
# interfaces that mark the frames of the computer's other programs as sent (is_rx False: the
# kernel's MSG_DONTROUTE); this backend's own never come back (see _open_generic)
LOCAL_INTERFACES = frozenset({"socketcan"})
# interfaces whose send() without a time limit waits as long as nobody acknowledges (neoVI)
# or its queue has no room (NI-XNET)
WAITING_INTERFACES = frozenset({"neovi", "nixnet"})
# interfaces whose error frames are in the linux/can/error.h layout already
LINUX_ERROR_LAYOUT = frozenset({"socketcan", "virtual"})
# interfaces whose channel is a number (a text of digits is passed as int)
INT_CHANNEL = frozenset({"kvaser", "ixxat", "gs_usb", "canalystii", "systec", "vector", "cantact",
                         "neousys"})
# the argument that names one device of several to an interface: adapter.match.serial
DEVICE_ARGS = {"vector": "serial", "neovi": "serial", "ixxat": "unique_hardware_id"}
# interfaces python-can's detect_available_configs is asked about for the adapter list:
# not kvaser (listed from CANlib), virtual, socketcan (the Linux backend's), socketcand
# (it listens for beacons), serial / slcan (every serial port of the computer would show)
DETECT_INTERFACES = ("pcan", "vector", "ixxat", "neovi", "gs_usb", "cantact", "usb2can",
                     "nixnet", "etas", "systec", "canalystii", "neousys")
# the keyword arguments python-can is given by this backend itself, never from args
RESERVED_ARGS = frozenset({"interface", "channel", "ignore_config", "config_context",
                           "can_filters", "bustype", "context"})

# Kvaser CANlib's predefined bit rates (python-can maps them to canBITRATE_* constants)
KVASER_CLASSIC_RATES = frozenset({1_000_000, 500_000, 250_000, 125_000, 100_000, 83_000, 62_000,
                                  50_000, 10_000})
KVASER_FD_RATES = frozenset({500_000, 1_000_000, 2_000_000, 4_000_000, 8_000_000})
KVASER_FD_CLOCK = 80_000_000   # python-can takes CAN FD timing for Kvaser at 80 MHz only
# The quanta of a classic bit for Kvaser are worked out for an 8 MHz clock: a count that
# divides 8 MHz / bit rate divides the 16, 24, 32, 40 and 80 MHz clocks of Kvaser devices
# too, and canSetBusParams takes the bit rate and the quanta (CANlib finds the prescaler).
KVASER_CLASSIC_CLOCK = 8_000_000
# the presets whose bit rate is not their name: python-can maps 62000 and 83000 to
# canBITRATE_62K and _83K, which run at 62.5 and 83.333 kbit/s (CANlib's canTranslateBaud
# gives canSetBusParams 62500 and 83333); with quanta of our own, the rate they really run
KVASER_PRESET_RATE = {62_000: 62_500, 83_000: 83_333}

# PCAN: the bit rates python-can has a preset for (any other one it opens at 500 kbit/s
# without a word), and the clocks its timings are for
PCAN_RATES = frozenset({1_000_000, 800_000, 500_000, 250_000, 125_000, 100_000, 95_000, 83_000,
                        50_000, 47_000, 33_000, 20_000, 10_000, 5_000})
PCAN_CLOCK, PCAN_FD_CLOCK = 8_000_000, 80_000_000
SLCAN_DATA_RATES = (2_000_000, 5_000_000)     # python-can's slcan has a command for

# interfaces with a listen-only (silent) switch of their own (see _listen_kwargs)
LISTEN_ONLY_INTERFACES = frozenset({"kvaser", "pcan", "systec", "vector", "slcan", "nixnet",
                                    "cantact", "seeedstudio", "virtual"})


def _listen_kwargs(can: Any, interface: str, on: bool) -> dict[str, Any] | None:
    """python-can's keyword arguments for an interface's own listen-only (silent) mode;
    None when the interface has none. The virtual bus has nobody to acknowledge a frame:
    listen-only there means only that send() refuses."""
    if interface == "kvaser":
        return {"driver_mode": not on}          # canlib.DRIVER_MODE_SILENT is False
    if interface in ("pcan", "systec"):
        return {"state": can.BusState.PASSIVE if on else can.BusState.ACTIVE}
    if interface in ("vector", "slcan", "nixnet"):
        return {"listen_only": on}
    if interface == "cantact":
        return {"monitor": on}
    if interface == "seeedstudio":
        return {"operation_mode": "silent" if on else "normal"}
    if interface == "virtual":
        return {}
    return None


def load_can() -> Any:
    """The python-can module, or NotSupported saying how to install it."""
    module, problem = optional.load("can", "python-can", "can")
    if module is not None or problem is None:
        return module
    if problem.missing and not problem.frozen:
        raise NotSupported("This CAN adapter needs python-can, which is not installed: "
                           f"pip install python-can (or: {problem.hint}).")
    raise NotSupported(f"This CAN adapter needs python-can: {problem}.")


def problem() -> str:
    """Why the python-can backend can't be used here ("" when it can)."""
    try:
        load_can()
    except NotSupported as e:
        return str(e)
    return ""


def _version(can: Any) -> str:
    return str(getattr(can, "__version__", ""))


def _settings_of(s: BusSettings) -> BusSettings:
    """A BusSettings copy of `s` (which may be a CanBusSection)."""
    return BusSettings(**{f.name: getattr(s, f.name) for f in dataclasses.fields(BusSettings)})


def _test_modes_problem(s: BusSettings) -> str:
    """Why this backend can't run the driver-test modes or the transmitter delay
    compensation `s` asks for ("" when it asks for none) on an interface other than
    Kvaser: python-can passes none of them on, TDC off neither (the adapter keeps its
    own, often automatic, compensation)."""
    problem = unsupported(s, frozenset())
    if problem:
        return f"{problem[:-1]} through python-can."
    if s.fd and s.tdc_mode == "off":
        return ("The adapter can't turn transmitter delay compensation off through "
                "python-can: python-can passes no TDC setting on, so the adapter keeps its "
                "own.")
    return ""


def loopback_refusal(through: str) -> str:
    """Why a bus whose settings ask for loopback, which this backend can't run, sends
    nothing (`through`: "CANlib", "python-can")."""
    return (f"This bus's settings ask for loopback mode, which the adapter can't do through "
            f"{through}: it sends nothing, as what it sent would go onto the bus. Turn "
            "loopback off to send.")


# the modes for driver tests and TDC a Kvaser channel may have through CANlib (LinkInfo.caps'
# names; which ones a channel has: kvaser_caps)
KVASER_MODES = frozenset({"fd-non-iso", "cc-len8-dlc", "triple-sampling", "tdc-auto"})


def kvaser_modes_problem(s: BusSettings, caps: Collection[str]) -> str:
    """Why a Kvaser channel through CANlib can't run the modes for driver tests and the
    transmitter delay compensation `s` asks for ("" when it can), an English sentence.
    `caps`: the channel's (kvaser_caps). CANlib has no loopback or presume-ack setting for
    these adapters, and no TDC values: the adapter compensates the delay itself."""
    if s.loopback:
        return ("The Kvaser adapter can't do loopback mode through CANlib: CANlib has no such "
                "setting for it (its driver mode canDRIVER_SELFRECEPTION is not implemented); "
                "what it sends goes onto the bus, and the echo of each frame comes back.")
    if s.presume_ack:
        return ("The Kvaser adapter can't do presume-ack mode through CANlib: CANlib has no "
                "such setting; a frame nobody acknowledges is sent again until a node does.")
    if s.triple_sampling and s.fd:
        return ("Triple sampling is a classic CAN mode: on a CAN FD bus python-can gives "
                "CANlib one sample per bit (canSetBusParams' noSamp 1).")
    if s.fd and s.tdc_mode in ("manual", "off"):
        return (f"CANlib can't set transmitter delay compensation to {s.tdc_mode}: the Kvaser "
                "adapter compensates the transceiver's delay itself (as in auto mode, with an "
                "offset of its own), and CANlib takes no TDC values. Leave the TDC mode to the "
                "driver, or set it to auto.")
    if s.cc_len8_dlc and "cc-len8-dlc" not in caps:
        return ("This CANlib does not open a channel with canOPEN_ACCEPT_LARGE_DLC, so a "
                "classic frame can't be sent with a DLC of 9 to 15 (cc-len8-dlc).")
    problem = unsupported(s, caps)
    return f"{problem[:-1]} through CANlib." if problem else ""


def kvaser_tdc_note(s: BusSettings) -> str:
    """What becomes of the TDC values asked for with TDC auto on a Kvaser channel ("" when
    none): CANlib takes none, the adapter uses its own."""
    if not s.fd or s.tdc_mode != "auto" or not (s.tdco or s.tdcf):
        return ""
    given = ", ".join(f"{name} {getattr(s, name)}" for name in ("tdco", "tdcf")
                      if getattr(s, name))
    return (f"Transmitter delay compensation is the Kvaser adapter's own (auto): CANlib takes "
            f"no TDC values, so {given} is not used.")


def _clean_args(args: Any) -> dict[str, Any]:
    """The extra keyword arguments of the bus's adapter (config), without the ones this
    backend sets itself."""
    if not isinstance(args, dict):
        return {}
    return {k: v for k, v in args.items()
            if isinstance(k, str) and k.isidentifier() and k not in RESERVED_ARGS}


# ---------------------------------------------------------------------------- bit timing
def default_sample_point(bitrate: int) -> float:
    """The sample point Linux (CiA 301) picks for a bit rate."""
    return 0.75 if bitrate > 800_000 else 0.8 if bitrate > 500_000 else 0.875


def default_data_sample_point(bitrate: int) -> float:
    """The CAN FD data phase sample point Linux picks for a Kvaser (kvaser_usb's limits at
    80 MHz): 75 %, or the closest below it that the quanta allow (70 % at 8 Mbit/s)."""
    t = linux_kvaser_timing(bitrate, data=True)
    return round(t.sample_point, 4) if t is not None else default_sample_point(bitrate)


def linux_kvaser_timing(bitrate: int, data: bool = False) -> Any:
    """What Linux's kvaser_usb driver runs a Kvaser Leaf v3 at for a bit rate left to it
    (can_calc_bittiming with the rt core's limits, 80 MHz; None when nothing fits)."""
    from . import bittiming
    return bittiming.linux_calc(bittiming.KVASER_RTD if data else bittiming.KVASER_RT,
                                KVASER_FD_CLOCK, bitrate)


def _default_sjw(phase_seg1: int, phase_seg2: int) -> int:
    """The jump width Linux picks when none is given."""
    return max(1, min(phase_seg1, phase_seg2 // 2))


def custom_timing(s: BusSettings) -> bool:
    """Whether the settings ask for more than the bit rates (a sample point, a jump width,
    or the segments themselves)."""
    return bool(s.sample_point or s.sjw or s.tq
                or (s.fd and (s.data_sample_point or s.data_sjw or s.data_tq)))


def _brp(tq: int, f_clock: int) -> int:
    """The clock periods of a time quantum: `tq` comes in whole ns, so one of 12.5 ns (80 MHz)
    is told as 13 (Timing.settings(), Linux: 12)."""
    brp = round(tq * f_clock / 1e9)
    if brp < 1 or abs(brp * 1e9 / f_clock - tq) >= 1:
        raise NotSupported(f"A time quantum of {tq} ns is not a whole number of clock periods "
                           f"of {f_clock} Hz.")
    return brp


def bit_timing(s: BusSettings, can: Any, f_clock: int) -> Any:
    """python-can's BitTiming (classic) or BitTimingFd for the settings and a clock: from
    the segments when they are given, else for the sample points (the adapter's usual
    ones when they are 0). Raises NotSupported when none fits."""
    try:
        if not s.fd:
            if s.tq:
                tseg1, tseg2 = s.prop_seg + s.phase_seg1, s.phase_seg2
                return can.BitTiming(f_clock=f_clock, brp=_brp(s.tq, f_clock), tseg1=tseg1,
                                     tseg2=tseg2, sjw=s.sjw or _default_sjw(s.phase_seg1, tseg2))
            bt = can.BitTiming.from_sample_point(
                f_clock=f_clock, bitrate=s.bitrate,
                sample_point=100 * (s.sample_point or default_sample_point(s.bitrate)))
            if s.sjw:
                bt = can.BitTiming(f_clock=f_clock, brp=bt.brp, tseg1=bt.tseg1, tseg2=bt.tseg2,
                                   sjw=s.sjw)
            return bt
        if s.tq or s.data_tq:
            if not (s.tq and s.data_tq):
                raise NotSupported("For CAN FD give the segments of both phases (nominal and "
                                   "data), or of neither.")
            return can.BitTimingFd(
                f_clock=f_clock, nom_brp=_brp(s.tq, f_clock),
                nom_tseg1=s.prop_seg + s.phase_seg1, nom_tseg2=s.phase_seg2,
                nom_sjw=s.sjw or _default_sjw(s.phase_seg1, s.phase_seg2),
                data_brp=_brp(s.data_tq, f_clock),
                data_tseg1=s.data_prop_seg + s.data_phase_seg1, data_tseg2=s.data_phase_seg2,
                data_sjw=s.data_sjw or _default_sjw(s.data_phase_seg1, s.data_phase_seg2))
        bt = can.BitTimingFd.from_sample_point(
            f_clock=f_clock, nom_bitrate=s.bitrate,
            nom_sample_point=100 * (s.sample_point or default_sample_point(s.bitrate)),
            data_bitrate=s.data_bitrate,
            data_sample_point=100 * (s.data_sample_point
                                     or default_data_sample_point(s.data_bitrate)))
        if s.sjw or s.data_sjw:
            bt = can.BitTimingFd(
                f_clock=f_clock, nom_brp=bt.nom_brp, nom_tseg1=bt.nom_tseg1,
                nom_tseg2=bt.nom_tseg2, nom_sjw=s.sjw or bt.nom_sjw, data_brp=bt.data_brp,
                data_tseg1=bt.data_tseg1, data_tseg2=bt.data_tseg2,
                data_sjw=s.data_sjw or bt.data_sjw)
        return bt
    except ValueError as e:
        raise NotSupported(f"No bit timing for these settings fits a {f_clock} Hz clock: {e}") \
            from None


def kvaser_classic_quanta(bitrate: int, sample_point: float, sjw: int,
                          f_clock: int) -> tuple[int, int, int]:
    """(tseg1, tseg2, sjw) of a classic bit for CANlib's canSetBusParams: 8 to 25 quanta
    of which a whole number of clock periods (`f_clock`) makes the bit rate (within 1/256,
    as python-can allows), tseg1 1..16, tseg2 1..8 and sjw 1..4 (the ranges every Kvaser
    device takes); the sample point nearest to `sample_point`, then the most quanta. No
    limit on the prescaler, unlike python-can's BitTiming.from_sample_point (an SJA1000's
    32 at most): CANlib works it out for the device's own clock, so a low bit rate has
    quanta too (10 kbit/s: 16 quanta, 50 periods of 8 MHz each). `sjw` 0: the usual one.
    Raises NotSupported when none fits."""
    best: tuple[tuple[float, int], tuple[int, int, int]] | None = None
    for quanta in range(25, 7, -1):
        brp = round(f_clock / (bitrate * quanta))
        if brp < 1 or abs(f_clock / (brp * quanta) - bitrate) > bitrate / 256:
            continue
        tseg1 = min(round(sample_point * quanta) - 1, quanta - 2)
        tseg2 = quanta - 1 - tseg1
        jump = sjw or min(tseg2, 4)
        if not (1 <= tseg1 <= 16 and 1 <= tseg2 <= 8 and 1 <= jump <= min(tseg2, 4)
                and (1 + tseg1) / quanta >= 0.5):
            continue
        key = (abs((1 + tseg1) / quanta - sample_point), brp)
        if best is None or key < best[0]:
            best = (key, (tseg1, tseg2, jump))
    if best is None:
        raise NotSupported(f"No bit timing for {bitrate} bit/s with its sample point at "
                           f"{sample_point:.1%}" + (f" and a jump width of {sjw}" if sjw else "")
                           + f" fits a {f_clock} Hz clock.")
    return best[1]


def quanta_bitrate(tq: int, quanta: int, f_clock: int = 0) -> int:
    """The bit rate of a bit of `quanta` time quanta: with tq as given, or, where that is a
    quantum rounded to whole ns, with the exact one of the adapter's clock (80 MHz when not
    given). Raises NotSupported when it is no whole number."""
    if (10**9) % (tq * quanta) == 0:
        return 10**9 // (tq * quanta)
    clock = f_clock or KVASER_FD_CLOCK
    if (tq * clock) % 10**9:
        with contextlib.suppress(NotSupported):
            rate, rest = divmod(clock, _brp(tq, clock) * quanta)
            if not rest:
                return rate
    raise NotSupported(f"A bit of {quanta} quanta of {tq} ns is not a whole bit rate.")


def kvaser_segments_bitrate(s: BusSettings, f_clock: int = 0) -> int:
    """The bit rate the segments of the nominal phase make (quanta_bitrate)."""
    return quanta_bitrate(s.tq, 1 + s.prop_seg + s.phase_seg1 + s.phase_seg2, f_clock)


def kvaser_timing_kwargs(s: BusSettings, can: Any, f_clock: int = 0) -> dict[str, Any]:
    """python-can's KvaserBus arguments for the bit timing of the settings: classic, the
    predefined CANlib bit rates where they fit, else the bit rate with the quanta of each
    segment (kvaser_classic_quanta; python-can then calls canSetBusParams with them); CAN
    FD, a BitTimingFd at 80 MHz (canSetBusParams + canSetBusParamsFd), with the timing
    Linux gives the same adapter when the settings leave it to the adapter. Triple sampling
    (classic) goes as canSetBusParams' noSamp 3, always with the quanta (not with a preset
    bit rate, whose timing CANlib chooses itself, with one sample). The quanta of the
    presets 62000 and 83000 are those of the rate they run (KVASER_PRESET_RATE)."""
    if not s.fd:
        samples = 3 if s.triple_sampling else 1
        if not custom_timing(s) and s.bitrate in KVASER_CLASSIC_RATES and samples == 1:
            return {"bitrate": s.bitrate}
        if s.tq:
            tseg1, tseg2 = s.prop_seg + s.phase_seg1, s.phase_seg2
            return {"bitrate": kvaser_segments_bitrate(s, f_clock), "tseg1": tseg1, "tseg2": tseg2,
                    "sjw": s.sjw or _default_sjw(s.phase_seg1, tseg2), "no_samp": samples}
        rate = KVASER_PRESET_RATE.get(s.bitrate, s.bitrate)
        tseg1, tseg2, sjw = kvaser_classic_quanta(
            rate, s.sample_point or default_sample_point(rate), s.sjw,
            f_clock or KVASER_CLASSIC_CLOCK)
        return {"bitrate": rate, "tseg1": tseg1, "tseg2": tseg2, "sjw": sjw,
                "no_samp": samples}
    if not custom_timing(s) and not f_clock:
        # CAN FD left to the adapter: Linux's timing for the same Kvaser, not CANlib's
        # presets (500K_80P, 8M_60P …). The bit rate switches at the nominal sample point,
        # so CAN FD nodes must sample there alike: a Leaf through CANlib at 80 % and one on
        # Linux at 87.5 % lose 500k/2M frames (found on the two-Leaf bench)
        nom, data = linux_kvaser_timing(s.bitrate), linux_kvaser_timing(s.data_bitrate, True)
        if nom is not None and data is not None:
            return {"fd": True, "timing": can.BitTimingFd(
                f_clock=KVASER_FD_CLOCK, nom_brp=nom.brp, nom_tseg1=nom.tseg1,
                nom_tseg2=nom.tseg2, nom_sjw=nom.sjw, data_brp=data.brp,
                data_tseg1=data.tseg1, data_tseg2=data.tseg2, data_sjw=data.sjw)}
    return {"fd": True, "timing": bit_timing(s, can, f_clock or KVASER_FD_CLOCK)}


def wanted_rates(s: BusSettings, f_clock: int = 0) -> tuple[int, int]:
    """The nominal and the data bit rate the settings ask an adapter for: what the segments
    give for a phase that has them (CanBusConfig.validate checks that rate), else the bit
    rate itself. Raises NotSupported when segments give no whole bit rate."""
    nominal, data = s.bitrate, s.data_bitrate
    if s.tq:
        nominal = quanta_bitrate(s.tq, 1 + s.prop_seg + s.phase_seg1 + s.phase_seg2, f_clock)
    if s.fd and s.data_tq:
        data = quanta_bitrate(s.data_tq, 1 + s.data_prop_seg + s.data_phase_seg1
                              + s.data_phase_seg2, f_clock)
    return nominal, data


def slcan_fd_timing(bitrate: int, data_bitrate: int, can: Any) -> Any:
    """A BitTimingFd that makes both bit rates exactly: python-can's slcan looks them up in
    its table of commands and takes nothing else from it, so the clock and the segments are
    only the ones that give whole numbers."""
    clock = 8 * math.lcm(bitrate, data_bitrate)
    return can.BitTimingFd(f_clock=clock, nom_brp=1, nom_tseg1=clock // bitrate - 2,
                           nom_tseg2=1, nom_sjw=1, data_brp=1,
                           data_tseg1=clock // data_bitrate - 2, data_tseg2=1, data_sjw=1)


def generic_timing_kwargs(s: BusSettings, can: Any, f_clock: int = 0,
                          interface: str = "") -> tuple[dict[str, Any], list[str]]:
    """The bit timing arguments for any other python-can interface, and what could not be
    passed on. Interfaces take their own clock, so a sample point, jump width or segments
    go to them (as `timing`) only with the clock given as the adapter argument f_clock.
    PCAN gets a `timing` for its known clock where python-can would set up something else
    from the bit rates alone (a bit rate without a preset, CAN FD), and SLCAN with CAN FD
    one for the bit rates (slcan_fd_timing), none for a data bit rate it has no command for:
    that opens as classic CAN. Segments that can't be passed on still decide the bit rates
    (wanted_rates)."""
    nominal, data = wanted_rates(s, f_clock)
    kw: dict[str, Any] = {"bitrate": nominal}
    if s.fd:
        kw.update(fd=True, data_bitrate=data)
    custom = custom_timing(s)
    if interface == "slcan" and s.fd:
        rates = f"the bit rate, {nominal} bit/s"
        if data in SLCAN_DATA_RATES:
            kw["timing"] = slcan_fd_timing(nominal, data, can)
            rates += f", and the data bit rate, {data} bit/s"
        return kw, [f"The adapter is told only {rates}: its sample point, jump width and "
                    "segments can't be set through python-can's slcan with CAN FD."
                    ] if custom else []
    clock = 0
    if interface == "pcan" and (s.fd or nominal not in PCAN_RATES):
        clock = PCAN_FD_CLOCK if s.fd else PCAN_CLOCK
    if f_clock and (custom or clock):
        kw["timing"] = bit_timing(s, can, f_clock)
        return kw, []
    if clock:
        with contextlib.suppress(NotSupported):
            kw["timing"] = bit_timing(s, can, clock)
            return kw, []
        # the bit rates at least, or the reason why not
        kw["timing"] = bit_timing(BusSettings(bitrate=nominal, fd=s.fd, data_bitrate=data),
                                  can, clock)
    if not custom:
        return kw, []
    text = ("The sample point, jump width and segments were not passed to the "
            "python-can interface: give its clock (in Hz) as the adapter "
            "argument f_clock to have them used.")
    if s.tq or s.fd and s.data_tq:
        text += (f" The bit rate is the one the segments give, {nominal} bit/s"
                 + (f" (data: {data} bit/s)." if s.fd else "."))
    return kw, [text]


# ---------------------------------------------------------------------------- frames
def message_to_raw(msg: Any, interface: str, berr: bool, now_ns: int) -> RawRx | None:
    """A python-can Message as the hub takes it; None for a bus error frame while bus error
    reporting is off."""
    ts, hw = stamp(float(msg.timestamp or 0.0), now_ns)
    data = bytes(msg.data or b"")
    if msg.is_error_frame:
        if interface in LINUX_ERROR_LAYOUT:
            can_id, payload = errframe.error_frame(int(msg.arbitration_id), data)
        else:
            can_id, payload = errframe.error_frame(errframe.CAN_ERR_BUSERROR
                                                   | errframe.CAN_ERR_PROT)
        if not berr and errframe.is_bus_error(can_id):
            return None
        return RawRx(ts, hw, can_id, 0, errframe.CAN_ERR_DLC, payload, False, 0)
    ext = bool(msg.is_extended_id)
    can_id = int(msg.arbitration_id) & (CAN_EFF_MASK if ext else CAN_SFF_MASK)
    can_id |= (CAN_EFF_FLAG if ext else 0) | (CAN_RTR_FLAG if msg.is_remote_frame else 0)
    flags = 0
    dlc = int(msg.dlc if msg.dlc is not None else len(data))
    if msg.is_fd:
        flags |= F_FD | (F_BRS if msg.bitrate_switch else 0)
        flags |= F_ESI if msg.error_state_indicator else 0
        length = fd_length(min(len(data), 64))
        data = data[:length].ljust(length, b"\0")
    elif msg.is_remote_frame:
        length, data = min(dlc, 8), b""
        flags |= (dlc if dlc > 8 else 0) << F_RAW_DLC_SHIFT
    else:
        length = min(len(data), 8)
        data = data[:length]
        flags |= (min(dlc, 15) if dlc > 8 and length == 8 else 0) << F_RAW_DLC_SHIFT
    sent = msg.is_rx is False
    if sent:
        flags |= F_TX
    own = sent and interface not in LOCAL_INTERFACES
    return RawRx(ts, hw, can_id, flags, length, data, own, 0)


def stamp(seconds: float, now_ns: int) -> tuple[int, int]:
    """(ts, hw) from python-can's time stamp: epoch seconds near the computer's time give
    ts; anything else (an interface's own clock) is kept as hw, with ts the time now."""
    ns = int(round(seconds * 1e9))
    if ns > 0 and abs(ns - now_ns) < 86_400 * 10**9:
        return ns, 0
    return now_ns, max(ns, 0)


def kvaser_message_to_raw(m: kv.RawMessage, ts: int, hw: int, berr: bool) -> list[RawRx]:
    """A frame CANlib read, as the hub takes it (an error frame in the linux/can/error.h
    layout; a hardware overrun gives a controller error frame first). Echoes get F_TX with
    own=False; whether one is this bus's own is for the caller to decide."""
    out = []
    if m.flags & kv.canMSGERR_HW_OVERRUN:
        can_id, payload = errframe.error_frame(errframe.CAN_ERR_CRTL,
                                               bytes((0, errframe.CAN_ERR_CRTL_RX_OVERFLOW)))
        out.append(RawRx(ts, hw, can_id, 0, errframe.CAN_ERR_DLC, payload, False, 0))
    if m.flags & (kv.canMSG_ERROR_FRAME | kv.canMSG_TXNACK | kv.canMSG_ABL):
        can_id, payload = kvaser_error_frame(m.flags)
        if berr or not errframe.is_bus_error(can_id):
            out.append(RawRx(ts, hw, can_id, 0, errframe.CAN_ERR_DLC, payload, False, 0))
        return out
    ext = bool(m.flags & kv.canMSG_EXT)
    remote = bool(m.flags & kv.canMSG_RTR)
    can_id = (m.ident & (CAN_EFF_MASK if ext else CAN_SFF_MASK)) | (CAN_EFF_FLAG if ext else 0)
    can_id |= CAN_RTR_FLAG if remote else 0
    flags = 0
    if m.flags & kv.canFDMSG_FDF:
        flags |= F_FD | (F_BRS if m.flags & kv.canFDMSG_BRS else 0)
        flags |= F_ESI if m.flags & kv.canFDMSG_ESI else 0
        length = m.dlc if m.dlc in FD_LENGTHS else fd_length(min(m.dlc, 64))
        data = m.data[:length].ljust(length, b"\0")
    else:
        length = min(m.dlc, 8)
        flags |= (min(m.dlc, 15) if m.dlc > 8 else 0) << F_RAW_DLC_SHIFT
        data = b"" if remote else m.data[:length].ljust(length, b"\0")
    if m.flags & (kv.canMSG_LOCAL_TXACK | kv.canMSG_TXACK):
        flags |= F_TX
    out.append(RawRx(ts, hw, can_id, flags, length, data, False, 0))
    return out


def kvaser_error_frame(flags: int) -> tuple[int, bytes]:
    """The linux/can/error.h frame of a CANlib error frame (canMSG_ERROR_FRAME, with the
    canMSGERR_* detail bits some devices set) or of a single-shot outcome (canMSG_TXNACK:
    nobody acknowledged; canMSG_ABL: arbitration lost)."""
    classes, data = 0, bytearray(errframe.CAN_ERR_DLC)
    if flags & kv.canMSG_ERROR_FRAME:
        classes |= errframe.CAN_ERR_BUSERROR | errframe.CAN_ERR_PROT
        for bit, prot in ((kv.canMSGERR_STUFF, errframe.CAN_ERR_PROT_STUFF),
                          (kv.canMSGERR_FORM, errframe.CAN_ERR_PROT_FORM),
                          (kv.canMSGERR_BIT0, errframe.CAN_ERR_PROT_BIT0),
                          (kv.canMSGERR_BIT1, errframe.CAN_ERR_PROT_BIT1)):
            if flags & bit:
                data[2] |= prot
        if flags & kv.canMSGERR_CRC:
            data[3] = errframe.CAN_ERR_PROT_LOC_CRC_SEQ
    if flags & kv.canMSG_TXNACK:
        classes |= errframe.CAN_ERR_ACK | errframe.CAN_ERR_PROT
        data[2] |= errframe.CAN_ERR_PROT_TX
        data[3] = errframe.CAN_ERR_PROT_LOC_ACK
    if flags & kv.canMSG_ABL:
        classes |= errframe.CAN_ERR_LOSTARB
    return errframe.error_frame(classes, data)


def _echo_key(can_id: int, flags: int, length: int, data: bytes) -> tuple[int, int, int, bytes]:
    """What an echo has to match of the frame that was sent (ESI may differ: it is the
    sender's state at the time of transmission)."""
    kind = (F_FD | (flags & F_BRS)) if flags & F_FD else 0
    return can_id, kind, length, b"" if can_id & CAN_RTR_FLAG else data


class DeviceClock:
    """A device's tick counter as ns on its clock (unwrapped) and since the epoch.

    A tick count wraps at 2**bits (32 bits on Windows); which wrap a reading belongs to is
    told from the time passed since the reading before (monotonic clock), so a quiet bus
    of any length is no problem. `offset_ns` is the epoch time of tick 0."""

    def __init__(self, tick_ns: int, offset_ns: int, ticks_now: int, mono_ns: int) -> None:
        self.tick_ns = tick_ns
        self.offset_ns = offset_ns
        self._ticks = ticks_now        # the latest unwrapped reading and when it was taken
        self._mono = mono_ns
        self.drift_ns = 0              # python-can's offset minus the measured one, lately

    def ticks(self, raw: int, bits: int, mono_ns: int) -> int:
        modulus = 1 << bits
        expected = self._ticks + (mono_ns - self._mono) // self.tick_ns
        value = raw + ((expected - raw + modulus // 2) // modulus) * modulus
        if value < 0:
            value = raw
        if value > self._ticks:
            self._ticks, self._mono = value, mono_ns
        return value

    def device_ns(self, raw: int, bits: int, mono_ns: int) -> int:
        return self.ticks(raw, bits, mono_ns) * self.tick_ns

    def epoch_ns(self, device_ns: int) -> int:
        return self.offset_ns + device_ns

    def correct(self, measured_offset_ns: int) -> None:
        """Moves the offset towards one measured now: at once when the computer's clock
        stepped (more than 10 s), else by at most 1 ms."""
        drift = measured_offset_ns - self.offset_ns
        self.drift_ns = drift
        if abs(drift) > 10 * 10**9:
            self.offset_ns = measured_offset_ns
        elif abs(drift) > 10**6:
            self.offset_ns += max(-10**6, min(10**6, drift))

    def restart(self, offset_ns: int, ticks_now: int, mono_ns: int) -> None:
        self.offset_ns, self._ticks, self._mono = offset_ns, ticks_now, mono_ns


# ---------------------------------------------------------------------------- Kvaser
_OPEN_LOCK = threading.Lock()
_canlib_cache: list[Any] = []   # [dll, Canlib] of the library python-can loaded

# a channel another program has on bus samples each bit once though this bus asked for three
TRIPLE_SHARED = ("The channel samples each bit once, not three times: another program has it "
                 "on bus and may hold its settings (CANlib's init access), and CANlib then "
                 "ignores the noSamp 3 of this bus.")


def kvaser_module(can: Any) -> Any:
    """python-can's kvaser interface module, or NotSupported when CANlib is missing."""
    try:
        module = importlib.import_module("can.interfaces.kvaser.canlib")
    except Exception as e:
        raise NotSupported(f"python-can {_version(can)} has no usable Kvaser interface: "
                           f"{type(e).__name__}: {e}") from None
    if getattr(module, "__canlib", None) is None:
        if sys.platform == "win32":
            raise NotSupported("Kvaser CANlib (canlib32.dll) is not installed: install the "
                               "Kvaser drivers for Windows (https://www.kvaser.com/download/), "
                               "which bring it.")
        raise NotSupported("Kvaser CANlib for this system (libcanlib.so of Kvaser linuxcan) is "
                           "not installed. On Linux the socketcan backend drives Kvaser "
                           "adapters through the kernel's kvaser_usb driver.")
    return module


def canlib_of(module: Any) -> kv.Canlib:
    """The Canlib calls on the library object python-can loaded."""
    dll = getattr(module, "__canlib")
    if _canlib_cache and _canlib_cache[0] is dll:
        return _canlib_cache[1]
    cl = kv.Canlib(dll)
    _canlib_cache[:] = [dll, cl]
    return cl


@contextlib.contextmanager
def kvaser_open_hooks(module: Any, state: dict[str, Any]) -> Iterator[None]:
    """While python-can's KvaserBus opens a channel (one at a time):
      * every handle it opens gets canOPEN_ACCEPT_LARGE_DLC, so a classic frame keeps its
        DLC 9..15 (opened without it when this CANlib refuses the flag: state large_dlc);
      * the driver mode (silent or normal) it sets on its write handle is set on its read
        handle too, before the bus goes on: only one handle of a channel has init access,
        and the call through a handle without it does nothing and returns canOK. The read
        handle is opened first, so it is the one that has it, if this process does.
    state["handles"] gets the handles it opened, state["flags"] the flags CANlib opened each
    one with (its mode among them: classic, canOPEN_CAN_FD or canOPEN_CAN_FD_NONISO)."""
    orig_open = getattr(module, "canOpenChannel", None)
    orig_mode = getattr(module, "canSetBusOutputControl", None)
    state.setdefault("handles", [])
    state.setdefault("flags", [])
    state.setdefault("large_dlc", True)
    if orig_open is None or orig_mode is None:
        with _OPEN_LOCK:
            yield
        return

    def open_channel(channel: Any, flags: int) -> Any:
        try:
            handle = orig_open(channel, flags | kv.canOPEN_ACCEPT_LARGE_DLC)
            flags |= kv.canOPEN_ACCEPT_LARGE_DLC
        except Exception as e:
            if getattr(e, "error_code", None) not in (kv.canERR_PARAM, kv.canERR_NOT_SUPPORTED):
                raise
            handle = orig_open(channel, flags)
            state["large_dlc"] = False
        state["handles"].append(handle)
        state["flags"].append(int(flags))
        return handle

    def set_mode(handle: Any, mode: int) -> Any:
        result = orig_mode(handle, mode)
        for other in state["handles"]:
            if kv.handle_value(other) != kv.handle_value(handle):
                try:
                    orig_mode(other, mode)
                except Exception:
                    pass   # a handle without init access may say so (it changes nothing)
        return result

    with _OPEN_LOCK:
        module.canOpenChannel = open_channel
        module.canSetBusOutputControl = set_mode
        try:
            yield
        finally:
            module.canOpenChannel = orig_open
            module.canSetBusOutputControl = orig_mode


def failed_bus(error: BaseException, can: Any) -> Any:
    """The python-can bus whose __init__ raised `error` (from its traceback); None when
    there is none."""
    for frame, _line in traceback.walk_tb(error.__traceback__):
        obj = frame.f_locals.get("self")
        if isinstance(obj, can.BusABC):
            return obj
    return None


def release_kvaser(can: Any, cl: kv.Canlib, bus: Any, handles: list[Any]) -> None:
    """Closes the CANlib handles python-can opened for a KvaserBus: each one is taken off
    the bus and closed, also when a call on another one fails. python-can closes nothing
    when its __init__ fails part way, and its shutdown() stops at the first error; a
    handle left open keeps the channel's init access, so every later open of the channel
    gets none and its settings are ignored. `bus` (None: no object) is marked shut down
    first, through python-can's base class: python-can's own shutdown(), which its __del__
    runs when the object goes, would close the same numbers again, and CANlib may have
    given them to new handles by then."""
    if bus is not None:
        with contextlib.suppress(Exception):
            can.BusABC.shutdown(bus)
    done: set[int] = set()
    for handle in handles:
        if kv.handle_value(handle) in done:
            continue
        done.add(kv.handle_value(handle))
        with contextlib.suppress(kv.CanlibError, OSError):
            cl.bus_off(handle)
        with contextlib.suppress(kv.CanlibError, OSError):
            cl.close(handle)


def device_key(info: kv.ChannelInfo) -> tuple[int, int, bool, int]:
    """Which device's channel a CANlib channel is, whatever number CANlib gives it now:
    serial number and channel on the card (a virtual one: also its card's number)."""
    return (info.serial, info.chan_on_card, info.virtual,
            info.card_number if info.virtual else 0)


def _bus_params_refused(e: BaseException) -> bool:
    """Whether python-can's open failed at canSetBusParams with canERR_PARAM: the device
    refused the timing (python-can's CANLIBError names the CANlib function)."""
    function = getattr(getattr(e, "function", None), "__name__", "")
    return function == "canSetBusParams" and getattr(e, "error_code", None) == kv.canERR_PARAM


def kvaser_caps(info: kv.ChannelInfo, large_dlc: bool = True) -> frozenset[str]:
    """What a CANlib channel can do (LinkInfo.caps' names). Of the modes for driver tests
    (KVASER_MODES): triple sampling (canSetBusParams' noSamp; whether a device takes it is
    read back), cc-len8-dlc where the handles take canOPEN_ACCEPT_LARGE_DLC (`large_dlc`),
    and for CAN FD the adapter's own transmitter delay compensation (tdc-auto) and non-ISO
    CAN FD where CANlib says the channel has it (canCHANNEL_CAP_CAN_FD_NONISO)."""
    caps = {"berr-reporting", "tx-flush", "triple-sampling"}
    if large_dlc:
        caps.add("cc-len8-dlc")
    if info.caps & kv.canCHANNEL_CAP_CAN_FD:
        caps.update(("fd", "tdc-auto"))
        if info.caps & kv.canCHANNEL_CAP_CAN_FD_NONISO:
            caps.add("fd-non-iso")
    if info.caps & kv.canCHANNEL_CAP_SILENT_MODE:
        caps.add("listen-only")
    if not info.virtual:
        caps.update(("hw-timestamps", "identify"))
    return frozenset(caps)


class KvaserLink:
    """The Kvaser side of an open python-can `kvaser` bus: python-can's two handles (read:
    the reader thread reads it; write: send() writes it), this backend's status handles
    (one per thread that asks, without init access), the device clock and the echo
    matching."""

    def __init__(self, cl: kv.Canlib, info: kv.ChannelInfo, bus: Any, shared: bool,
                 large_dlc: bool, fd: bool, exclusive: bool, non_iso: bool = False) -> None:
        self.cl = cl
        self.info = info
        self.channel = info.channel
        self._channels_seen = -1        # CANlib's channel count at the last poll
        self._next_init_probe = 0.0     # when to look again whether init access is free
        self.read_handle = bus._read_handle
        self.write_handle = bus._write_handle
        self.shared = shared            # another program had the channel on bus before us
        self.large_dlc = large_dlc
        # python-can's handles opened in non-ISO CAN FD mode: the channel runs it (CANlib
        # opens no handle in another mode than the channel's other handles)
        self.non_iso = fd and non_iso
        # (every handle of a channel in the channel's mode: classic, CAN FD or non-ISO)
        mode = (kv.canOPEN_CAN_FD_NONISO if self.non_iso else kv.canOPEN_CAN_FD) if fd else 0
        self.status_flags = (kv.canOPEN_NO_INIT_ACCESS | kv.canOPEN_ACCEPT_VIRTUAL | mode
                             | (kv.canOPEN_OVERRIDE_EXCLUSIVE if exclusive else 0))
        self._status: dict[int, int] = {}
        self._status_lock = threading.Lock()
        self.closed = False             # close_status_handles() ran: no new status handle
        self.status_target = "status-handle"   # or "write-handle", see probe()
        self.status_error = ""
        # the reader thread's buffers
        self._ident = ctypes.c_long(0)
        self._buf = (ctypes.c_ubyte * 64)()
        self._dlc = ctypes.c_uint(0)
        self._kflags = ctypes.c_uint(0)
        self._time = ctypes.c_ulong(0)
        tick_ns = kv.PYTHONCAN_TICK_US * 1000
        offset = int(round(float(getattr(bus, "_timestamp_offset", time.time())) * 1e9))
        now, mono = time.time_ns(), time.monotonic_ns()
        self.clock = DeviceClock(tick_ns, offset, max(0, (now - offset) // tick_ns), mono)
        self._next_sync = time.monotonic() + RESYNC_S
        self.pending: deque[tuple[object, tuple[int, int, int, bytes]]] = deque()
        self.pending_lock = threading.Lock()
        self.skipped = 0                 # own frames whose echo never came (lost, flushed)
        self.last_traffic = 0.0          # when the last frame came (monotonic)
        self.traffic = 0                 # frames that came (not error frames)
        self.bus_off_traffic = 0         # ... when bus-off was first told
        self.state = ""                  # the last state the status handle told
        self.saw_state = False           # it told one that is not bus-off
        self.bus_off_since = 0.0
        self.reported = "unknown"        # the state the last poll() told
        self.held = False                # kept off the bus after a bus-off (restart_ms 0)
        self.actual: BusSettings | None = None
        self.driver_mode = -1
        self.init_access: bool | None = None
        self.warnings: list[str] = []
        self.unavailable: set[str] = set()   # status calls this channel does not answer
        self.listen_emulated = False     # listen-only on a virtual channel: send() refuses
        self.triple = False              # opened with canSetBusParams' noSamp 3

    # ------------------------------------------------------------ status handles
    def current_channel(self) -> int:
        """The channel's CANlib number now. CANlib numbers its channels anew when it finds
        an adapter plugged in (or attached over USB/IP) later, and a later one may come
        before ours: a new handle must not open what took our old number. Open handles
        stay with their device."""
        mine = device_key(self.info)
        try:
            for n in range(self.cl.channel_count()):
                if device_key(self.cl.channel_info(n)) == mine:
                    self.channel = n
                    break
        except kv.CanlibError:
            pass
        return self.channel

    def status_handle(self) -> Any:
        """The handle the calling thread queries the channel with. Raises CanlibError once
        the link is closed: the status thread polls without the backend's lock, so a
        reopen can close the link between two of its calls, and a handle opened then would
        stay open for good (nothing closes the handles of a link that was dropped)."""
        tid = threading.get_ident()
        with self._status_lock:
            if self.closed:
                raise kv.CanlibError("canOpenChannel", kv.canERR_INVHANDLE,
                                     "the bus was closed")
            handle = self._status.get(tid)
        if self.status_target == "write-handle":
            return self.write_handle
        if handle is None:
            try:
                handle = self.cl.open_channel(self.current_channel(), self.status_flags)
            except kv.CanlibError as e:
                # no handle of its own for this thread: ask through python-can's
                self.status_target, self.status_error = "write-handle", str(e)
                return self.write_handle
            with self._status_lock:
                closed = self.closed
                if not closed:
                    self._status[tid] = handle
            if closed:     # (closed while it opened: close_status_handles() missed it)
                with contextlib.suppress(kv.CanlibError, OSError):
                    self.cl.close(handle)
                raise kv.CanlibError("canOpenChannel", kv.canERR_INVHANDLE,
                                     "the bus was closed")
        return handle

    def close_status_handles(self) -> None:
        """Closes the status handles; status_handle() opens none after this."""
        with self._status_lock:
            self.closed = True
            handles = list(self._status.values())
            self._status.clear()
        for handle in handles:
            try:
                self.cl.close(handle)
            except (kv.CanlibError, OSError):
                pass

    def close(self, can: Any, bus: Any) -> None:
        """Closes the status handles and python-can's two (release_kvaser), after giving
        the queued frames up to 100 ms to go out, as python-can's shutdown() does. The
        caller has taken the bus away from the reader and the sender."""
        self.close_status_handles()
        with contextlib.suppress(kv.CanlibError, OSError):
            self.cl.write_sync(self.write_handle, 100)
        release_kvaser(can, self.cl, bus, [self.read_handle, self.write_handle])

    def probe(self) -> None:
        """Right after python-can put the channel on bus: if a status handle (not on bus
        itself) reports bus-off or no bit rate, CANlib tells it its own state, not the
        channel's; the status is then read through python-can's write handle."""
        try:
            handle = self.status_handle()
            status = self.cl.read_status(handle)
            freq = self.cl.bus_params(handle).freq
        except kv.CanlibError as e:
            self.status_target, self.status_error = "write-handle", str(e)
            return
        if status & kv.canSTAT_BUS_OFF or freq <= 0:
            self.status_target = "write-handle"

    # ------------------------------------------------------------ settings read back
    def read_settings(self, wanted: BusSettings) -> BusSettings:
        """What the channel runs (canGetBusParams, canGetBusParamsFd,
        canGetBusOutputControl), for the parts CANlib tells; the rest as wanted. The modes
        for driver tests: triple sampling from canGetBusParams' noSamp (classic), non-ISO
        CAN FD as python-can's handles were opened, cc-len8-dlc where asked for and the
        handles take a DLC above 8, TDC "auto" on CAN FD (the adapter's own: CANlib tells
        no values); loopback and presume-ack off."""
        handle = self.status_handle()
        nominal = self.cl.bus_params(handle)
        self.driver_mode = self.cl.driver_mode(handle)
        # CAN FD as asked: CANlib opens no handle of a channel open in the other mode
        actual = dataclasses.replace(
            wanted, bitrate=nominal.freq, sample_point=nominal.sample_point, sjw=nominal.sjw,
            listen_only=self.driver_mode == kv.canDRIVER_SILENT or self.listen_emulated,
            one_shot=False, **NOT_ASKED)
        actual.triple_sampling = not wanted.fd and nominal.nosamp == 3
        actual.cc_len8_dlc = wanted.cc_len8_dlc and self.large_dlc
        if wanted.fd:
            actual.fd_non_iso, actual.tdc_mode = self.non_iso, "auto"
        if wanted.tq:
            quanta = 1 + nominal.tseg1 + nominal.tseg2
            actual.tq = round(1e9 / (nominal.freq * quanta)) if nominal.freq > 0 else 0
            actual.prop_seg, actual.phase_seg1, actual.phase_seg2 = 0, nominal.tseg1, nominal.tseg2
        if wanted.fd:
            data = self.cl.bus_params_fd(handle)
            actual.data_bitrate, actual.data_sample_point = data.freq, data.sample_point
            actual.data_sjw = data.sjw
            if wanted.data_tq:
                quanta = 1 + data.tseg1 + data.tseg2
                actual.data_tq = round(1e9 / (data.freq * quanta)) if data.freq > 0 else 0
                actual.data_prop_seg, actual.data_phase_seg1 = 0, data.tseg1
                actual.data_phase_seg2 = data.tseg2
        return actual

    def check(self, wanted: BusSettings, manage: bool, want_bitrate: int,
              at_open: bool = False) -> list[str]:
        """Compares what the channel runs with what was asked for, and says why they differ:
        the two ways CANlib fails silently (bit rate or driver mode set through a handle
        without init access). Raises BackendError when the channel acknowledges frames
        though listen-only was asked for and no other program has it on bus (nothing
        else would make it do that, so it can't be trusted)."""
        actual = self.read_settings(wanted)
        self.actual = actual
        out = []
        differs = False
        if manage:
            # 1 %: CANlib's presets canBITRATE_62K and _83K run at 62500 and 83333 bit/s
            if want_bitrate and abs(actual.bitrate - want_bitrate) > want_bitrate / 100:
                differs = True
                out.append(f"The channel runs at {actual.bitrate} bit/s, not {want_bitrate}: "
                           "another program holds its settings (CANlib's init access), so "
                           "the ones of this bus were ignored.")
            if wanted.fd and not wanted.data_tq and abs(
                    actual.data_bitrate - wanted.data_bitrate) > wanted.data_bitrate / 100:
                differs = True
                out.append(f"The channel's CAN FD data phase runs at {actual.data_bitrate} "
                           f"bit/s, not {wanted.data_bitrate}: another program holds its "
                           "settings (init access).")
            if wanted.sample_point and abs(actual.sample_point - wanted.sample_point) > 0.02:
                out.append(f"The channel samples at {actual.sample_point:.1%}, not "
                           f"{wanted.sample_point:.1%}.")
            if (wanted.fd and wanted.data_sample_point
                    and abs(actual.data_sample_point - wanted.data_sample_point) > 0.02):
                out.append(f"The channel samples the CAN FD data phase at "
                           f"{actual.data_sample_point:.1%}, not {wanted.data_sample_point:.1%}.")
            if (not differs and self.triple and wanted.triple_sampling and not wanted.fd
                    and not actual.triple_sampling):
                # (a channel another program has on bus: that program may hold its settings,
                # and CANlib then ignores the noSamp of this bus without a word)
                out.append(TRIPLE_SHARED if self.shared else
                           "The channel samples each bit once: it did not take triple "
                           "sampling (canGetBusParams' noSamp is not 3).")
            self.init_access = False if differs else (None if self.shared else True)
        if self.driver_mode == kv.canDRIVER_OFF:
            out.append("The channel's driver (transceiver) is off: it neither sends nor "
                       "acknowledges.")
        elif wanted.listen_only and not actual.listen_only:
            if at_open and not self.shared:
                raise BackendError(
                    "The Kvaser channel did not take listen-only (silent) mode though it was "
                    "asked to, so it was closed again: it would acknowledge every frame.")
            out.append("Listen-only was asked for, but the channel is in normal mode and "
                       "acknowledges every frame: another program holds its settings (init "
                       "access).")
        elif not wanted.listen_only and actual.listen_only:
            out.append("The channel is in silent mode: frames sent through it never reach the "
                       "bus (another program holds its settings).")
        self.warnings = out
        return out

    # ------------------------------------------------------------ reception (reader thread)
    def read(self, timeout: float) -> kv.RawMessage | None:
        if not self.cl.read(self.read_handle, int(timeout * 1000), self._ident, self._buf,
                            self._dlc, self._kflags, self._time):
            return None
        dlc = int(self._dlc.value)
        return kv.RawMessage(int(self._ident.value), bytes(self._buf)[:min(dlc, 64)], dlc,
                             int(self._kflags.value), int(self._time.value))

    def convert(self, m: kv.RawMessage, berr: bool) -> tuple[list[RawRx], int]:
        hw = self.clock.device_ns(m.time, kv.ULONG_BITS, time.monotonic_ns())
        frames = kvaser_message_to_raw(m, self.clock.epoch_ns(hw), hw, berr)
        for i, f in enumerate(frames):
            if f.flags & F_TX and self.match(_echo_key(f.can_id, f.flags, f.length, f.data)):
                frames[i] = f._replace(own=True)
        if not m.flags & kv.canMSG_ERROR_FRAME:
            self.last_traffic = time.monotonic()
            self.traffic += 1
        return frames, 1 if m.flags & kv.canMSGERR_OVERRUN else 0

    def resync(self, force: bool = False) -> None:
        """Measures the clock offset again (reader thread, python-can's read handle: the
        time base of the frames), every RESYNC_S."""
        now = time.monotonic()
        if not force and now < self._next_sync:
            return
        self._next_sync = now + RESYNC_S
        try:
            t0 = time.time_ns()
            raw = self.cl.read_timer(self.read_handle)
            t1 = time.time_ns()
        except kv.CanlibError:
            return
        device = self.clock.device_ns(raw, 32, time.monotonic_ns())
        self.clock.correct((t0 + t1) // 2 - device)

    # ------------------------------------------------------------ echoes
    def expect(self, key: tuple[int, int, int, bytes]) -> object:
        token = object()
        with self.pending_lock:
            self.pending.append((token, key))
            while len(self.pending) > MAX_PENDING:
                self.pending.popleft()
                self.skipped += 1
        return token

    def unexpect(self, token: object) -> None:
        with self.pending_lock:
            for i, (t, _key) in enumerate(self.pending):
                if t is token:
                    del self.pending[i]
                    return

    def match(self, key: tuple[int, int, int, bytes]) -> bool:
        """Whether an echo is of a frame this bus sent: it is one of the oldest frames
        waiting for theirs (the ones before it got none: lost or flushed)."""
        with self.pending_lock:
            for i, (_t, k) in enumerate(self.pending):
                if i >= MATCH_DEPTH:
                    break
                if k == key:
                    for _ in range(i):
                        self.pending.popleft()
                    self.skipped += i
                    self.pending.popleft()
                    return True
        return False

    def forget_pending(self) -> None:
        with self.pending_lock:
            self.skipped += len(self.pending)
            self.pending.clear()

    # ------------------------------------------------------------ control
    def restart(self) -> None:
        """Takes python-can's handles off bus and on again (the channel leaves bus-off,
        unless another program keeps it on bus); the caller holds the reader's and the
        sender's locks."""
        for handle in (self.write_handle, self.read_handle):
            try:
                self.cl.bus_off(handle)
            except kv.CanlibError:
                pass
        for handle in (self.read_handle, self.write_handle):
            self.cl.bus_on(handle)
        self.forget_pending()
        tick_ns = self.clock.tick_ns
        try:
            raw = self.cl.read_timer(self.read_handle)
        except kv.CanlibError:
            raw = 0
        now = time.time_ns()
        self.clock.restart(now - raw * tick_ns, raw, time.monotonic_ns())
        self.state, self.bus_off_since, self.held = "", 0.0, False

    def hold_off(self) -> None:
        """Takes python-can's handles off the bus after a bus-off. A Leaf leaves bus-off
        by itself (after 128 x 11 recessive bits); with restart_ms 0 it stays there until
        restart(), as on Linux. The caller holds the reader's and the sender's locks."""
        for handle in (self.write_handle, self.read_handle):
            with contextlib.suppress(kv.CanlibError):
                self.cl.bus_off(handle)
        self.held = True

    def flush(self, bus: Any) -> None:
        bus.flush_tx_buffer()
        self.forget_pending()

    def identify(self, seconds: int) -> None:
        """Blinks the LEDs for `seconds`: all on and all off in turn (kvFlashLeds). A Leaf
        v3 on bus shows no change for one long "all on"; on and off in turn it blinks. A
        thread of its own with a handle of its own (a CANlib handle stays with the thread
        that opened it); the first call's error is raised here."""
        first: queue.Queue[BaseException | None] = queue.Queue()

        def blink() -> None:
            try:
                handle = self.cl.open_channel(self.current_channel(), self.status_flags)
            except kv.CanlibError as e:
                first.put(e)
                return
            try:
                end = time.monotonic() + max(1, seconds)
                on = True
                while True:
                    self.cl.flash_leds(handle, BLINK_MS, kv.kvLED_ACTION_ALL_LEDS_ON if on
                                       else kv.kvLED_ACTION_ALL_LEDS_OFF)
                    if on and first.empty():
                        first.put(None)
                    on = not on
                    if time.monotonic() >= end:
                        break
                    time.sleep(BLINK_MS / 1000)
            except kv.CanlibError as e:
                if first.empty():
                    first.put(e)
            finally:
                with contextlib.suppress(kv.CanlibError, OSError):
                    self.cl.close(handle)

        threading.Thread(target=blink, name="kvaser-identify", daemon=True).start()
        try:
            error = first.get(timeout=5)
        except queue.Empty:
            return
        if error is not None:
            raise error

    def poll(self, wanted: BusSettings, manage: bool,
             want_bitrate: int) -> tuple[LinkInfo, list[tuple[int, bytes]]]:
        """The channel's status now, and the error frames of its state changes."""
        info = self.info
        try:   # (an adapter came or went: CANlib may have given our channel a new number)
            count = self.cl.channel_count()
        except kv.CanlibError:
            count = self._channels_seen
        if count != self._channels_seen:
            self._channels_seen = count
            self.current_channel()
        detail: dict[str, Any] = {
            "interface": "kvaser", "canlib_channel": self.channel, "channel_name": info.name,
            "device": info.device, "serial": info.serial, "ean": info.ean,
            "firmware": info.firmware, "driver": info.driver,
            "driver_version": info.driver_version, "virtual": info.virtual,
            "canlib_caps": info.cap_names, "shared": self.shared, "large_dlc": self.large_dlc,
            "status_from": self.status_target, "pending_echoes": len(self.pending),
            "listen_only_emulated": self.listen_emulated,
            "lost_echoes": self.skipped, "clock_drift_us": self.clock.drift_ns // 1000,
        }
        link = LinkInfo(state="unknown", up=True, caps=kvaser_caps(info, self.large_dlc),
                        name=info.name or f"Kvaser channel {self.channel}",
                        hardware=info.describe(), detail=detail)
        frames: list[tuple[int, bytes]] = []
        handle = self.status_handle()
        # (after it: a thread that can't open a handle of its own falls back to the write
        # handle there, and this poll already reads through it)
        detail["status_from"] = self.status_target
        if self.status_error:
            detail["status_handle_error"] = self.status_error
        status = self._ask("status", self.cl.read_status, handle)
        with contextlib.suppress(kv.CanlibError):
            self.cl.request_chip_status(handle)
        counters = self._ask("error-counters", self.cl.error_counters, handle)
        stats = self._ask("bus-statistics", self.cl.bus_statistics, handle)
        if not (self.held and self.status_target == "write-handle"):
            # (held, the write handle is off the bus and tells its own settings, not the
            # channel's: the ones read before the bus-off stand)
            try:
                self.check(wanted, manage, want_bitrate)
                self.unavailable.discard("settings")
            except kv.CanlibError:
                self.unavailable.add("settings")
        warnings = list(self.warnings)
        link.settings = self.actual
        detail["init_access"] = self.init_access
        detail["driver_mode"] = kv.DRIVER_NAMES.get(self.driver_mode, str(self.driver_mode))
        if counters is not None:
            link.tec, link.rec = counters[0], counters[1]
            detail["overrun_errors"] = counters[2]
        if stats is not None:
            detail["bus_load_percent"] = round(stats.bus_load / 100.0, 2)
            detail["overruns"] = int(stats.overruns)
            link.bus_errors = int(stats.err_frame)
        if status is not None:
            state = kv.state_of(status)
            # (read through python-can's write handle, the receive flags are of that
            # handle's own queue, which nothing reads: it fills and overruns while the
            # reading handle loses nothing, so they are left out)
            receive = ((kv.canSTAT_RX_PENDING, "rx-pending"),
                       (kv.canSTAT_SW_OVERRUN, "sw-overrun"))
            detail["status_flags"] = [name for bit, name in (
                (kv.canSTAT_TX_PENDING, "tx-pending"), *(
                    () if self.status_target == "write-handle" else receive),
                (kv.canSTAT_TXERR, "tx-error"), (kv.canSTAT_RXERR, "rx-error"),
                (kv.canSTAT_HW_OVERRUN, "hw-overrun"))
                if status & bit]
            if self.held:
                # python-can's handles are off the bus since the bus-off (restart_ms 0): the
                # bus is bus-off until restart(), whatever the channel says now (the Leaf
                # leaves bus-off by itself, and another program may keep it on bus)
                detail["channel_state"] = state
                state = "bus-off"
            elif state == "bus-off":
                if not self.bus_off_since:
                    self.bus_off_since = time.monotonic()
                    self.bus_off_traffic = self.traffic
                elif self.traffic != self.bus_off_traffic:
                    # frames still come in: that is not the channel's state (counted, not
                    # timed: a coarse clock gives a frame right after it the same time)
                    warnings.append("CANlib reports bus-off, but frames still come in.")
                    state = "unknown"
            else:
                self.bus_off_since = 0.0
            if self.state and state != self.state and state != "unknown":
                change = errframe.state_frame(self.state, state, link.tec, link.rec)
                if change is not None:
                    frames.append(change)
            if state == "bus-off" != self.state:
                # (the hub gives up what is in flight then: the controller drops its queue,
                # and those echoes would hide the ones of the frames sent after it)
                self.forget_pending()
            if state != "unknown":
                self.state = state
                self.saw_state = self.saw_state or state != "bus-off"
            link.state = state
            link.up = True       # (bus-off is a state of the bus, not a channel that is down)
        elif self.held:
            link.state = "bus-off"
        detail["held_off"] = self.held
        self.reported = link.state
        detail["warnings"] = warnings
        if self.unavailable:
            detail["unavailable"] = sorted(self.unavailable)
        if manage and self.init_access is False and self._init_free():
            detail["init_access_free"] = True   # (the backend sets the channel up anew)
        return link, frames

    def _init_free(self) -> bool:
        """Whether the program that held the channel's settings has let go (every
        INIT_PROBE_S at most): a handle that requires init access opens now."""
        now = time.monotonic()
        if now < self._next_init_probe:
            return False
        self._next_init_probe = now + INIT_PROBE_S
        flags = (self.status_flags & ~kv.canOPEN_NO_INIT_ACCESS) | kv.canOPEN_REQUIRE_INIT_ACCESS
        try:
            handle = self.cl.open_channel(self.current_channel(), flags)
        except kv.CanlibError:
            return False
        with contextlib.suppress(kv.CanlibError, OSError):
            self.cl.close(handle)
        return True

    def wants_restart(self, restart_ms: int) -> bool:
        """Bus-off for restart_ms (and no frame since): time to restart, as Linux does with
        restart-ms. Only when the status was seen to be something else before, so a
        status handle that always says bus-off never restarts the bus."""
        if (not restart_ms or self.reported != "bus-off" or not self.bus_off_since
                or not self.saw_state):
            return False
        now = time.monotonic()
        return (now - self.bus_off_since >= restart_ms / 1000
                and now - self.last_traffic >= restart_ms / 1000)

    def _ask(self, what: str, fn: Callable[[Any], Any], handle: Any) -> Any:
        try:
            result = fn(handle)
        except kv.CanlibError:
            self.unavailable.add(what)
            return None
        self.unavailable.discard(what)
        return result


# ---------------------------------------------------------------------------- the backend
class _ReaderLock:
    """The lock recv() holds while it reads, which steps aside for everybody else: before
    Python 3.13 a thread that takes a lock again right after it let go of it gets it nearly
    every time, whoever waits. `with lock:` for the others, `with lock.reader():` in recv()."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._count = threading.Lock()     # guards _waiting
        self._waiting = 0
        self._nobody = threading.Event()   # nobody waits
        self._nobody.set()

    def __enter__(self) -> None:
        with self._count:
            self._waiting += 1
            self._nobody.clear()
        try:
            self._lock.acquire()
        finally:
            with self._count:
                self._waiting -= 1
                if not self._waiting:
                    self._nobody.set()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()

    @contextlib.contextmanager
    def reader(self) -> Iterator[None]:
        self._nobody.wait(WAIT_SLICE)
        with self._lock:
            yield


class PythonCanBackend:
    """A CAN adapter through python-can (backend.CanBackend)."""

    def __init__(self, bus: CanBusConfig, log: Callable[[str], None]) -> None:
        pc = bus.adapter.pythoncan
        self.interface = str(pc.interface or "").strip().lower() or "kvaser"
        self.channel = str(pc.channel if pc.channel is not None else "").strip()
        self.serial_match = str(bus.adapter.match.serial or "").strip()
        self.args = _clean_args(pc.args)
        self.manage = bool(bus.bus.manage)
        self.settings = _settings_of(bus.bus)
        self.confirms_tx = self.interface in ECHO_INTERFACES
        self.restarts = 0
        self._log = log
        self._can: Any = None
        self._bus: Any = None
        self._kv: KvaserLink | None = None
        self._gen = 0                     # one more for every bus opened
        self._state = "closed"            # closed | open | reopening | failed
        self._error = ""
        self._warnings: list[str] = []    # what the open bus could not take of the settings
        self._lock = threading.RLock()    # open, close, apply, restart, flush
        self._rx_lock = _ReaderLock()     # held by recv() while it reads
        self._tx_lock = threading.Lock()  # held by send() while it hands over a frame
        self._ready = threading.Event()   # set when the bus is open (or closed for good)
        self._injected: deque[RawRx] = deque()   # error frames of state changes, to deliver
        # (the bus's number, what a failed send said) of an adapter that is gone: recv() tells
        self._gone: tuple[int, BaseException] | None = None
        self._slcan_fd = False            # the open slcan bus was given a CAN FD data bit rate
        self._dropped = 0                 # lost frames not yet told (no frame to tell them with)
        # Kvaser: modes the device was seen not to take (caps' names): no longer offered;
        # whose verdict that is (device_key: forgotten when the channel is another device)
        self._not_taken: set[str] = set()
        self._not_taken_of: tuple[int, int, bool, int] | None = None
        # Kvaser: why the bus opened last runs without the triple sampling its settings ask
        # for ("" when it runs it, or the channel was asked and read back)
        self._triple_off = ""
        # set by the hub: every bus opened again (apply, restart, another program letting go)
        # is opened inside reset_guard(error), so nothing is sent meanwhile and what was in
        # flight fails with `error` (its echo will not come)
        self.reset_guard: Callable[[str], contextlib.AbstractContextManager[Any]] | None = None

    # ------------------------------------------------------------ lifecycle
    def open(self) -> None:
        with self._lock:
            self._ready.clear()
            if self._bus is not None:
                self._shutdown()
            self._open_locked()

    def close(self) -> None:
        with self._lock:
            self._state = "closed"
            self._shutdown()
            self._ready.set()

    def apply(self, settings: BusSettings) -> None:
        if not self.manage:
            raise NotPermitted("This CAN bus only reports the adapter's settings (manage is "
                               "off), so it does not change them.")
        new = _settings_of(settings)
        self._check_supported(new)
        if new.one_shot:   # (python-can retries until acknowledged; say so, as Linux does)
            raise NotSupported("The adapter can't do one-shot mode through python-can: its "
                               "frames are retried until they are acknowledged.")
        if problem := self._modes_problem(new):
            raise NotSupported(problem)
        with self._lock:
            old, self.settings = self.settings, new
            try:
                self._reopen()
                self._check_taken(new)
            except BackendError:
                self.settings = old
                try:
                    self._reopen()
                except BackendError as e:
                    self._log(f"The adapter did not open again with its previous settings: {e}")
                raise
        kvl = self._kv   # (CANlib ignores the settings without init access: say so)
        if kvl is not None and kvl.init_access is False:
            raise NotPermitted(kvl.warnings[0] if kvl.warnings else
                               "Another program holds the Kvaser channel's settings (CANlib's "
                               "init access), so the ones of this bus were ignored.")

    def _hold_bus_off(self, link: KvaserLink) -> None:
        with self._lock:
            if self._kv is not link or self._bus is None:
                return
            with self._rx_lock, self._tx_lock:
                link.hold_off()
        self._log("Bus-off: the channel is kept off the bus until it is restarted by hand "
                  "(restart_ms 0).")

    def restart(self) -> None:
        kvl = self._kv   # (as on Linux: a restart takes a channel out of bus-off)
        if kvl is not None and not kvl.held and kvl.reported not in ("bus-off", "unknown"):
            raise BackendError(f"{self._name()} is not in bus-off: there is nothing to "
                               "restart.")
        with self._lock:
            if self._bus is None:
                raise AdapterMissing(self._error or "The adapter is not open.")
            link = self._kv
            if link is not None:
                with self._rx_lock, self._tx_lock:
                    try:
                        link.restart()
                    except kv.CanlibError as e:
                        raise BackendError(f"The Kvaser channel did not restart: {e}") from None
                can_id, data = errframe.restarted_frame()
                self._injected.append(RawRx(time.time_ns(), 0, can_id, 0, errframe.CAN_ERR_DLC,
                                            data, False, 0))
            elif self.interface != "virtual":
                self._reopen("restarted")
            self.restarts += 1
            self._log("The adapter was restarted.")

    def flush_tx(self) -> None:
        with self._lock:
            bus = self._bus
            if bus is None:
                raise AdapterMissing(self._error or "The adapter is not open.")
            if self.interface == "virtual":
                return       # it hands every frame over at once: nothing waits
            can = self._can
            if self._kv is None and type(bus).flush_tx_buffer is can.BusABC.flush_tx_buffer:
                raise NotSupported(f"The python-can interface {self.interface} can't drop the "
                                   "frames it has not sent yet.")
            with self._tx_lock:
                try:
                    if self._kv is not None:
                        self._kv.flush(bus)
                    else:
                        bus.flush_tx_buffer()
                except Exception as e:
                    raise BackendError(f"The adapter did not drop its queued frames: {e}") \
                        from None

    def identify(self, seconds: int = 5) -> None:
        """Lights the adapter's LEDs for a while (Kvaser), to find it among others."""
        link = self._kv
        if link is None or link.info.virtual:
            raise NotSupported("This adapter can't be told to light up.")
        try:
            link.identify(seconds)
        except kv.CanlibError as e:
            raise BackendError(f"The adapter's LEDs did not light up: {e}") from None

    # ------------------------------------------------------------ reception
    def recv(self, timeout: float) -> list[RawRx]:
        end = time.monotonic() + max(0.0, timeout)
        out: list[RawRx] = []
        while True:
            failure: BaseException | None = None
            with self._rx_lock.reader():
                while self._injected and len(out) < MAX_BATCH:
                    out.append(self._injected.popleft())
                bus, gen = self._bus, self._gen
                if self._gone is not None and self._gone[0] == gen and bus is not None:
                    failure = self._gone[1]
                elif bus is not None:
                    wait = 0.0 if out else max(0.0, min(end - time.monotonic(), WAIT_SLICE))
                    try:
                        self._read(bus, wait, out)
                    except Exception as e:
                        failure = e
            if failure is not None:
                error = self._fail(gen, failure)
                if not out:
                    raise error
            if out or time.monotonic() >= end:
                break
            if bus is None:
                if self._state == "closed":
                    raise BackendError("The adapter is closed.")
                if self._state == "failed":
                    raise AdapterMissing(self._error)
                self._ready.wait(max(0.0, min(WAIT_SLICE, end - time.monotonic())))
        if len(out) > MAX_BATCH:      # one CANlib frame can give two: the rest comes next
            self._injected.extendleft(reversed(out[MAX_BATCH:]))
            del out[MAX_BATCH:]
        if out and self._dropped:
            out[0] = out[0]._replace(dropped=out[0].dropped + self._dropped)
            self._dropped = 0
        return out

    def _read(self, bus: Any, wait: float, out: list[RawRx]) -> None:
        berr = self.settings.berr_reporting
        link = self._kv
        if link is not None:
            m = link.read(wait)
            while m is not None:
                frames, dropped = link.convert(m, berr)
                self._dropped += dropped
                out.extend(frames)
                if len(out) >= MAX_BATCH:
                    break
                m = link.read(0)
            link.resync()
            return
        msg = bus.recv(wait)
        while msg is not None:
            raw = message_to_raw(msg, self.interface, berr, time.time_ns())
            # (the echo of a frame sent here, from an interface not known to give them all, as
            # gs_usb's: the hub has shown the frame already)
            if raw is not None and not (raw.own and not self.confirms_tx):
                out.append(raw)
            if len(out) >= MAX_BATCH:
                break
            msg = bus.recv(0)

    # ------------------------------------------------------------ transmission
    def send(self, can_id: int, flags: int, length: int, data: bytes) -> None:
        s = self.settings
        if s.listen_only:
            raise NotSupported("The adapter is set to listen only: it sends nothing.")
        if s.loopback:   # (stored settings: apply() refuses it; no interface here runs it)
            raise NotSupported(loopback_refusal("CANlib" if self.interface == "kvaser"
                                                else "python-can"))
        fd = bool(flags & F_FD)
        if fd and not s.fd:
            raise NotSupported("A CAN FD frame can't go on a classic CAN bus.")
        if can_id & CAN_ERR_FLAG:
            raise NotSupported("Error frames can't be sent.")
        if not len_ok(length, fd):
            raise BackendError(f"A frame can't carry {length} bytes.")
        can = self._can
        bus = self._bus
        if bus is None or can is None:
            raise AdapterMissing(self._error or "The adapter is not open.")
        remote = bool(can_id & CAN_RTR_FLAG)
        ext = bool(can_id & CAN_EFF_FLAG)
        payload = b"" if remote else bytes(data[:length]).ljust(length, b"\0")
        # a classic frame of 8 bytes with a DLC of 9..15 (cc-len8-dlc): CANlib's canWrite
        # takes it as the frame's dlc (python-can passes msg.dlc)
        raw = raw_dlc(flags) if not fd and length == 8 and raw_dlc(flags) > 8 else 0
        msg = can.Message(arbitration_id=can_id & (CAN_EFF_MASK if ext else CAN_SFF_MASK),
                          is_extended_id=ext, is_remote_frame=remote, is_fd=fd,
                          bitrate_switch=fd and bool(flags & F_BRS), dlc=raw or length,
                          data=payload)
        with self._tx_lock:
            bus, link = self._bus, self._kv
            if bus is None:
                raise AdapterMissing(self._error or "The adapter is not open.")
            if raw:
                self._check_raw_dlc(link)
            token = None
            if link is not None:
                token = link.expect(_echo_key(can_id, flags, length, payload))
            try:
                bus.send(msg, timeout=0 if self.interface in WAITING_INTERFACES else None)
            except Exception as e:
                if link is not None and token is not None:
                    link.unexpect(token)
                error = _tx_error(e)
                if self.interface == "gs_usb" and isinstance(error, AdapterMissing):
                    self._gone = self._gen, error    # (its reads never raise)
                raise error from None

    def _check_raw_dlc(self, link: KvaserLink | None) -> None:
        """Raises NotSupported unless a classic frame can go out with a DLC of 9..15: a
        Kvaser channel in cc-len8-dlc mode whose handles take one (never DLC 8 instead)."""
        if link is None:
            raise NotSupported(f"The python-can interface {self.interface} can't send a DLC "
                               "of 9 to 15 (cc-len8-dlc).")
        if not self.settings.cc_len8_dlc:
            raise NotSupported("A DLC of 9 to 15 needs the bus in cc-len8-dlc mode.")
        if not link.large_dlc:
            raise NotSupported("This CANlib does not open a channel with "
                               "canOPEN_ACCEPT_LARGE_DLC: a DLC of 9 to 15 can't be sent.")

    # ------------------------------------------------------------ status
    def link_info(self) -> LinkInfo:
        try:
            return self._link_info()
        except Exception as e:
            return LinkInfo(state="unknown", up=self._bus is not None, name=self._name(),
                            detail={"interface": self.interface,
                                    "error": f"{type(e).__name__}: {e}"})

    def _link_info(self) -> LinkInfo:
        bus, link = self._bus, self._kv
        if bus is None:
            return LinkInfo(state="stopped", up=False, name=self._name(),
                            detail={"interface": self.interface, "error": self._error})
        if link is not None:
            try:
                # status through python-can's write handle: not while send() writes to it
                with (self._tx_lock if link.status_target == "write-handle"
                      else contextlib.nullcontext()):
                    info, frames = link.poll(self.settings, self.manage, self._want_bitrate())
            except kv.CanlibError:
                if not link.closed:
                    raise
                return self._link_info()   # (a reopen closed it meanwhile: the new bus's)
            info.restarts = self.restarts
            info.caps = frozenset(info.caps - self._not_taken)
            info.detail["python_can"] = _version(self._can)
            info.detail["warnings"] = [*info.detail.get("warnings", []), *self._warnings]
            now = time.time_ns()
            for can_id, data in frames:
                self._injected.append(RawRx(now, 0, can_id, 0, errframe.CAN_ERR_DLC, data,
                                            False, 0))
            if info.state == "bus-off" and not self.settings.restart_ms and not link.held:
                self._hold_bus_off(link)
            elif link.wants_restart(self.settings.restart_ms):
                try:
                    self.restart()
                except BackendError as e:
                    self._log(f"Restart after bus-off failed: {e}")
            elif info.detail.get("init_access_free"):
                self._log("The other program let go of the Kvaser channel: it is set up with "
                          "this bus's settings now.")
                try:
                    with self._lock:
                        self._reopen()
                except BackendError as e:
                    self._log(f"Setting the channel up again failed: {e}")
            return info
        virtual = self.interface == "virtual"
        caps = {"berr-reporting"}
        if virtual or type(bus).flush_tx_buffer is not self._can.BusABC.flush_tx_buffer:
            caps.add("tx-flush")
        if self.interface in LISTEN_ONLY_INTERFACES:
            caps.add("listen-only")
        if getattr(bus, "protocol", None) in (self._can.CanProtocol.CAN_FD,
                                              self._can.CanProtocol.CAN_FD_NON_ISO) \
                or self._slcan_fd:      # (python-can's slcan calls itself a classic bus)
            caps.add("fd")
        return LinkInfo(state="error-active" if virtual else "unknown", up=True,
                        settings=dataclasses.replace(_settings_of(self.settings), **NOT_ASKED)
                        if virtual else None,
                        restarts=self.restarts, caps=frozenset(caps), name=self._name(),
                        hardware=str(getattr(bus, "channel_info", "") or ""),
                        detail={"interface": self.interface, "python_can": _version(self._can),
                                "warnings": list(self._warnings)})

    def _name(self) -> str:
        return f"{self.interface} {self.serial_match or self.channel}".strip()

    def _want_bitrate(self) -> int:
        s = self.settings
        if s.tq:
            try:
                return kvaser_segments_bitrate(s, self._f_clock())
            except NotSupported:
                return 10**9 // (s.tq * (1 + s.prop_seg + s.phase_seg1 + s.phase_seg2))
        return s.bitrate

    # ------------------------------------------------------------ opening and closing
    def _check_supported(self, s: BusSettings) -> None:
        if s.listen_only and self.interface not in LISTEN_ONLY_INTERFACES:
            raise NotSupported(f"The python-can interface {self.interface} has no listen-only "
                               "mode, so this adapter would acknowledge every frame on the "
                               "bus: let it take part in the bus, or use an adapter that can "
                               "listen only.")

    def _kvaser_caps(self, link: KvaserLink | None) -> frozenset[str]:
        """The open Kvaser channel's caps without the modes it was seen not to take; with
        no channel open, every mode CANlib may have (the channel decides when it opens)."""
        caps = kvaser_caps(link.info, link.large_dlc) if link is not None else KVASER_MODES
        return frozenset(caps - self._not_taken)

    def _modes_problem(self, s: BusSettings) -> str:
        """Why the modes for driver tests and the TDC of `s` can't be run ("" when they
        can): Kvaser as its channel can through CANlib, any other interface not at all."""
        if self.interface != "kvaser":
            return _test_modes_problem(s)
        return kvaser_modes_problem(s, self._kvaser_caps(self._kv))

    def _check_taken(self, s: BusSettings) -> None:
        """After the Kvaser channel was opened anew with `s`: raises NotSupported for a mode
        it can't run (known only once it is open) or did not take: triple sampling the
        open left off (_triple_off: the device refused noSamp 3, or no timing has it), or
        read back as one sample per bit while this bus has the channel's settings (init
        access: the device keeps one). Nothing when another program holds its settings
        (that is NotPermitted, apply()'s to say); NotPermitted when another program has
        the channel on bus and may hold them (init access unknown): the device is not
        blamed for what CANlib ignored."""
        link = self._kv
        if link is None or link.init_access is False:
            return
        actual = link.actual
        if s.triple_sampling and not s.fd and actual is not None and not actual.triple_sampling:
            if self._triple_off:
                raise NotSupported(self._triple_off)
            if link.init_access is not True:
                raise NotPermitted(TRIPLE_SHARED)
            self._not_taken.add("triple-sampling")
            raise NotSupported(f"{link.info.describe()} did not take triple sampling: it samples "
                               "each bit once (canGetBusParams' noSamp is not 3).")
        if problem := kvaser_modes_problem(s, self._kvaser_caps(link)):
            raise NotSupported(problem)

    def _open_locked(self) -> None:
        self._ready.clear()
        try:
            self._check_supported(self.settings)
            can = load_can()
            interfaces = getattr(getattr(can, "interfaces", None), "BACKENDS", None)
            if isinstance(interfaces, dict) and self.interface not in interfaces:
                raise NotSupported(f"python-can has no interface {self.interface!r} (it has "
                                   f"{', '.join(sorted(interfaces))}).")
            self._warnings = []
            if self.interface == "kvaser":
                bus, link = self._open_kvaser(can)
            else:
                bus, link = self._open_generic(can), None
        except Exception as e:
            error = e if isinstance(e, BackendError) else BackendError(
                f"The adapter did not open: {type(e).__name__}: {e}")
            self._state, self._error = "failed", str(error)
            self._ready.set()
            if error is e:
                raise
            raise error from e
        with self._rx_lock, self._tx_lock:
            self._can, self._bus, self._kv = can, bus, link
            self._gen += 1
            self._state, self._error = "open", ""
            self._dropped = 0
        self._ready.set()
        for warning in self._warnings + (link.warnings if link else []):
            self._log(warning)

    def _reopen(self, error: str = "settings") -> None:
        guard = self.reset_guard
        with guard(error) if guard is not None else contextlib.nullcontext():
            self._state = "reopening"
            self._ready.clear()
            self._shutdown()
            self._open_locked()

    def _shutdown(self) -> None:
        with self._rx_lock, self._tx_lock:
            bus, self._bus = self._bus, None
            link, self._kv = self._kv, None
            self._injected.clear()
        if link is not None:   # (not python-can's shutdown(): see release_kvaser)
            link.close(self._can, bus)
        elif bus is not None:
            try:
                bus.shutdown()
            except Exception as e:
                self._log(f"Closing the adapter failed: {type(e).__name__}: {e}")

    def _fail(self, gen: int, e: BaseException) -> BackendError:
        """The bus opened as number `gen` stopped working: close it (the hub's watcher opens
        it again); the error to tell recv()'s caller."""
        error = _rx_error(e)
        with self._lock:
            if self._gen == gen and self._bus is not None:
                self._shutdown()
                self._state, self._error = "failed", str(error)
                self._ready.set()
        self._log(str(error))
        return error

    def _channel_arg(self) -> Any:
        if self.interface in INT_CHANNEL and self.channel.isdigit():
            return int(self.channel)
        return self.channel or None

    def _f_clock(self) -> int:
        try:
            return int(self.args.get("f_clock") or 0)
        except (TypeError, ValueError):
            raise NotSupported("The adapter argument f_clock is a clock frequency in Hz.") \
                from None

    def _open_generic(self, can: Any) -> Any:
        s = self.settings
        kw = {k: v for k, v in self.args.items() if k != "f_clock"}
        if self.manage:
            timing, self._warnings = generic_timing_kwargs(s, can, self._f_clock(),
                                                           self.interface)
            if self.interface == "pcan" and any(k.startswith("nom_") for k in kw):
                timing.pop("timing", None)       # (the segments given as adapter arguments)
            kw.update(timing)
        elif s.fd:
            kw["fd"] = True
        self._slcan_fd = self.interface == "slcan" and "timing" in kw and s.fd
        if self.serial_match:
            device = DEVICE_ARGS.get(self.interface)
            if device is None:
                self._warnings.append(f"The serial number {self.serial_match} is not used: "
                                      f"python-can's interface {self.interface} takes none, it "
                                      "opens the channel.")
            elif self.interface != "vector":
                kw.setdefault(device, self.serial_match)
            elif self.serial_match.isdigit():
                kw.setdefault(device, int(self.serial_match))
            else:     # (stored settings: 3.12.0 took no notice of it)
                self._warnings.append(f"The serial number {self.serial_match} is not used: a "
                                      "Vector serial number is digits only. The channel is "
                                      "opened.")
        listen = _listen_kwargs(can, self.interface, s.listen_only)
        kw.update(listen or {})
        if self.interface in ECHO_INTERFACES:
            kw["receive_own_messages"] = True
        elif self.interface in LOCAL_INTERFACES:   # (they would look like another program's)
            kw["receive_own_messages"] = False
        if self.interface == "virtual":
            kw["protocol"] = can.CanProtocol.CAN_FD if s.fd else can.CanProtocol.CAN_20
        if s.one_shot:
            self._warnings.append("One-shot mode is not available through python-can: "
                                  "frames are retried until acknowledged.")
        if s.loopback:   # (send() refuses: what it sent would go onto the bus)
            self._warnings.append(loopback_refusal("python-can"))
        if problem := _test_modes_problem(dataclasses.replace(s, loopback=False)):
            self._warnings.append(problem)
        try:
            bus = can.Bus(interface=self.interface, channel=self._channel_arg(),
                          ignore_config=True, **kw)
        except Exception as e:
            raise _open_error(e, self.interface) from None
        if s.fd and not self._slcan_fd and \
                getattr(bus, "protocol", None) == can.CanProtocol.CAN_20:
            why = (f"has no command for a data bit rate of {kw['data_bitrate']} bit/s (only "
                   f"{' and '.join(str(n) for n in SLCAN_DATA_RATES)})"
                   if self.interface == "slcan" and self.manage else "opened it without CAN FD")
            self._warnings.append(f"The bus runs classic CAN, no CAN FD frame can be sent: "
                                  f"python-can's interface {self.interface} {why}.")
        if self.interface == "gs_usb" and hasattr(bus, "gs_usb"):
            _watch_gs_usb(bus)
        return bus

    def _kvaser_bus(self, can: Any, module: Any, cl: kv.Canlib, channel: int,
                    kw: dict[str, Any]) -> tuple[Any, dict[str, Any], BaseException | None]:
        """python-can's KvaserBus on the channel (kvaser_open_hooks' state with it), or
        what it raised (its handles closed: python-can leaves the ones it opened open when
        canSetBusParams refuses the timing, canBusOn fails, ...)."""
        state: dict[str, Any] = {}
        with kvaser_open_hooks(module, state):
            try:
                bus = can.Bus(interface="kvaser", channel=channel, ignore_config=True, **kw)
            except Exception as e:
                release_kvaser(can, cl, failed_bus(e, can), state["handles"])
                return None, state, e
        return bus, state, None

    def _open_kvaser(self, can: Any) -> tuple[Any, KvaserLink]:
        module = kvaser_module(can)
        cl = canlib_of(module)
        cl.enum_hardware()
        try:
            channel = self._kvaser_channel(cl)
            info = cl.channel_info(channel)
        except kv.CanlibError as e:
            raise _canlib_error(e) from None
        if device_key(info) != self._not_taken_of:
            # (another device at this channel number: what the one before did not take
            # says nothing about it)
            self._not_taken, self._not_taken_of = set(), device_key(info)
        self._triple_off = ""
        s = self.settings
        # a virtual channel without silent mode listens only by not sending: on a virtual
        # bus nobody waits for an acknowledge
        emulated = (s.listen_only and info.virtual
                    and not info.caps & kv.canCHANNEL_CAP_SILENT_MODE)
        if info.caps:
            if s.fd and not info.caps & kv.canCHANNEL_CAP_CAN_FD:
                raise NotSupported(f"{info.describe()} has no CAN FD.")
            if s.listen_only and not info.caps & kv.canCHANNEL_CAP_SILENT_MODE and not emulated:
                raise NotSupported(f"{info.describe()} has no silent mode, so it can't listen "
                                   "only.")
        if info.flags & kv.canCHANNEL_IS_EXCLUSIVE:
            raise AdapterMissing(f"Another program has {info.name or info.device} open for "
                                 "itself (exclusive access).")
        shared = bool(info.flags & kv.canCHANNEL_IS_OPEN)
        if not self.manage and not shared:
            raise AdapterMissing("No other program has the Kvaser channel on bus, and this bus "
                                 "does not set the adapter up itself (manage is off): waiting "
                                 "for one.")
        # the modes for driver tests: what the channel has goes to CANlib, the rest is said
        caps = frozenset(kvaser_caps(info) - self._not_taken)
        run = dataclasses.replace(
            s, triple_sampling=s.triple_sampling and "triple-sampling" in caps,
            fd_non_iso=s.fd and s.fd_non_iso and "fd-non-iso" in caps)
        kw = {k: v for k, v in self.args.items() if k != "f_clock"}
        if self.manage:
            try:
                kw.update(kvaser_timing_kwargs(run, can, self._f_clock()))
            except NotSupported as e:
                if not run.triple_sampling:
                    raise
                # (no quanta for three samples per bit where the bit rate itself has a
                # timing, CANlib's preset: opened without them, said; not the device's)
                kw.update(kvaser_timing_kwargs(dataclasses.replace(run, triple_sampling=False),
                                               can, self._f_clock()))
                self._triple_off = ("Triple sampling is left off, as it needs the quanta of "
                                    f"each segment: {e}")
                self._warnings.append(self._triple_off)
        else:
            kw["no_init_access"] = True
            if s.fd:
                kw["fd"] = True
        if run.fd_non_iso:
            kw["fd_non_iso"] = True    # (the handles' mode: also without init access)
        kw.update(receive_own_messages=True, single_handle=False,
                  driver_mode=not s.listen_only or emulated)
        kw.setdefault("accept_virtual", True)
        if s.one_shot:
            self._warnings.append("One-shot mode is not available through python-can: "
                                  "frames are retried until acknowledged.")
        if s.loopback:   # (send() refuses: what it sent would go onto the bus)
            self._warnings.append(loopback_refusal("CANlib"))
        for problem in (kvaser_modes_problem(dataclasses.replace(s, loopback=False), caps),
                        kvaser_tdc_note(s)):
            if problem:
                self._warnings.append(problem)
        bus, state, failure = self._kvaser_bus(can, module, cl, channel, kw)
        if failure is not None and kw.get("no_samp") == 3 and _bus_params_refused(failure):
            # canSetBusParams refused the timing with three samples per bit: the device's
            # refusal of them if it takes the same timing with one (else the timing itself
            # is what it refused, or CANlib something else: nobody blames triple sampling)
            once = {**kw, "no_samp": 1}
            bus, state, retry = self._kvaser_bus(can, module, cl, channel, once)
            if retry is None:
                self._not_taken.add("triple-sampling")
                why = str(_open_error(failure, "kvaser")).rstrip(".")
                self._triple_off = (f"{info.describe()} did not take triple sampling: "
                                    f"canSetBusParams refused noSamp 3 ({why}), so it "
                                    "samples each bit once.")
                self._warnings.append(self._triple_off)
                kw, failure = once, None
        if failure is not None:
            raise _open_error(failure, "kvaser") from None
        link: KvaserLink | None = None
        try:
            if not hasattr(bus, "_read_handle") or not hasattr(bus, "_write_handle"):
                raise NotSupported(f"python-can {_version(can)} keeps its Kvaser handles where "
                                   "this backend does not look for them (_read_handle, "
                                   "_write_handle).")
            opened = state["flags"][0] if state["flags"] else 0
            link = KvaserLink(cl, info, bus, shared, state["large_dlc"], s.fd,
                              bool(kw.get("exclusive")),
                              non_iso=bool(opened & kv.canOPEN_CAN_FD_NONISO))
            link.listen_emulated = emulated
            link.triple = kw.get("no_samp") == 3
            link.probe()
            link.check(s, self.manage, self._want_bitrate(), at_open=True)
        except Exception as e:
            if link is not None:
                link.close(can, bus)
            else:
                release_kvaser(can, cl, bus, state["handles"])
            if isinstance(e, kv.CanlibError):
                raise _canlib_error(e) from None
            raise
        if not state["large_dlc"]:
            self._warnings.append("This CANlib does not keep a DLC above 8 of classic frames "
                                  "(canOPEN_ACCEPT_LARGE_DLC): they show as DLC 8.")
        return bus, link

    def _kvaser_channel(self, cl: kv.Canlib) -> int:
        """The CANlib channel number: the one with the serial number of adapter.match
        ("12345", or "12345:1" for the second channel of that card; also the USB form
        "014244-12345", the end of the EAN and the serial, as Linux and Device Manager show
        it), else the channel."""
        count = cl.channel_count()
        if self.serial_match:
            text, _sep, sub = self.serial_match.partition(":")
            text = text.strip().rpartition("-")[2]
            if not text.strip().isdigit() or (sub and not sub.strip().isdigit()):
                raise NotSupported(f"Not a Kvaser serial number: {self.serial_match!r} (digits, "
                                   "and :N for channel N of the card).")
            serial = int(text)
            found = [i for i in (cl.channel_info(n) for n in range(count)) if i.serial == serial]
            if sub:
                found = [i for i in found if i.chan_on_card == int(sub)]
            if not found:
                raise AdapterMissing(f"No Kvaser adapter with serial number {self.serial_match} "
                                     "is plugged in.")
            return min(found, key=lambda i: i.chan_on_card).channel
        if not (self.channel or "0").isdigit():
            raise NotSupported(f"A Kvaser channel is a number (0, 1, ...), not "
                               f"{self.channel!r}.")
        n = int(self.channel or "0")
        if n >= count:
            raise AdapterMissing(f"There is no Kvaser channel {n} (CANlib has {count}): is the "
                                 "adapter plugged in?")
        return n


# ---------------------------------------------------------------------------- errors
def _canlib_error(e: kv.CanlibError) -> BackendError:
    if e.code in kv.GONE:
        return AdapterMissing(str(e))
    if e.code in (kv.canERR_NOT_SUPPORTED, kv.canERR_PARAM, kv.canERR_NOT_IMPLEMENTED):
        return NotSupported(str(e))
    if e.code == kv.canERR_NO_ACCESS:
        return NotPermitted(str(e))
    return BackendError(str(e))


def _open_error(e: BaseException, interface: str) -> BackendError:
    """What python-can raised while opening a bus, as a backend error."""
    if isinstance(e, BackendError):
        return e
    text = f"{type(e).__name__}: {e}"
    code = getattr(e, "error_code", None)
    if interface == "kvaser" and isinstance(code, int) and code < 0:
        return _canlib_error(kv.CanlibError("opening the channel", code, str(e)))
    names = {c.__name__ for c in type(e).__mro__}
    if "CanInterfaceNotImplementedError" in names or isinstance(e, NotImplementedError):
        return NotSupported(f"python-can can't use the {interface} interface here: {text}")
    if isinstance(e, (ValueError, TypeError)):
        return NotSupported(f"python-can refused the settings for {interface}: {text}")
    if "CanInitializationError" in names or isinstance(e, OSError):
        return AdapterMissing(f"The {interface} adapter did not open: {text}")
    return BackendError(f"The {interface} adapter did not open: {text}")


# (matched against the text in lower case, "_" read as a space: Vector's
# XL_ERR_QUEUE_IS_FULL is "queue is full")
_QUEUE_FULL_WORDS = ("buffer full", "queue full", "queue is full", "qxmtfull", "no buffer space",
                     "txbufofl", "transmit buffer")
_VECTOR_QUEUE_FULL = 11   # XL_ERR_QUEUE_IS_FULL, a VectorOperationError's error_code


def _tx_error(e: BaseException) -> BackendError:
    if isinstance(e, BackendError):
        return e
    code = getattr(e, "error_code", None)
    text = str(e)
    words = text.lower().replace("_", " ")
    if code == kv.canERR_TXBUFOFL or code == 105 or any(w in words for w in _QUEUE_FULL_WORDS) \
            or (code == _VECTOR_QUEUE_FULL and type(e).__name__.startswith("Vector")):
        return TxQueueFull("The adapter's transmit queue is full.")
    if (isinstance(code, int) and code in kv.GONE or isinstance(e, OSError)
            or getattr(e.__cause__, "errno", None) == errno.ENODEV):    # (gs_usb: a USBError)
        return AdapterMissing(f"The adapter stopped taking frames: {text}")
    return BackendError(f"The adapter refused the frame: {type(e).__name__}: {text}")


def _rx_error(e: BaseException) -> BackendError:
    if isinstance(e, AdapterMissing):
        return e
    if isinstance(e, kv.CanlibError):
        return AdapterMissing(f"The Kvaser channel stopped answering: {e}")
    return AdapterMissing(f"The adapter stopped answering: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------- gs_usb
GS_USB_EMPTY = 20         # reads of a gs_usb device that end too soon, in a row, before ...
GS_USB_PAUSE_S = 0.01     # ... it is looked for; and the pause after each of them


def _gs_usb_there(bus: Any) -> bool:
    """Whether the device of a python-can `gs_usb` bus is still plugged in: found again, at
    the same place when the gs_usb package tells it (a new address is another plugging)."""
    def place(device: Any) -> tuple[Any, Any]:
        return getattr(device, "bus", None), getattr(device, "address", None)

    try:
        found = importlib.import_module(type(bus).__module__).GsUsb.scan()
    except Exception:
        return False
    return any(place(d) == place(bus.gs_usb) for d in found)


def _watch_gs_usb(bus: Any) -> None:
    """Makes a python-can `gs_usb` bus raise when its device is gone. Its reads never raise:
    one of a device that isn't there ends at once with nothing, and python-can asks again
    without a pause."""
    read = bus._recv_internal
    empty = 0

    def recv_internal(timeout: float | None) -> Any:
        nonlocal empty
        started = time.monotonic()
        result = read(timeout)
        if result[0] is not None:
            empty = 0
        elif timeout and timeout > 2 * GS_USB_PAUSE_S:
            if time.monotonic() - started > timeout / 2:
                empty = 0
                return result
            empty += 1
            if empty >= GS_USB_EMPTY:
                empty = 0
                if not _gs_usb_there(bus):
                    raise AdapterMissing("The gs_usb adapter is no longer plugged in.")
            time.sleep(GS_USB_PAUSE_S)
        return result

    bus._recv_internal = recv_internal


# ---------------------------------------------------------------------------- adapter list
_list_cache: list[Any] = []     # [monotonic time, adapters]
_list_lock = threading.Lock()
# python-can's logger that reports on the search itself (an interface that timed out):
# its warnings stay warnings
DETECT_LOGGER = "can.interface.detect_available_configs"


class _QuietDetection(logging.Handler):
    """On python-can's "can" logger while list_adapters() looks for adapters: python-can's
    interfaces say at their import, and while they look, what optional part of theirs is
    not installed (the vendor's library, a module, a platform), as WARNINGs, which the
    ser2netweb log would show (logsetup.LibraryLogHandler) for every interface nobody
    uses. Those records of the searching threads (this one and python-can's
    ThreadPoolExecutor workers) go on as DEBUG; errors, the search's own warnings and every
    other thread's records go on unchanged, to the handlers they would have reached."""

    def __init__(self, thread: int) -> None:
        super().__init__(logging.NOTSET)
        self.thread = thread

    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno < logging.ERROR and record.name != DETECT_LOGGER and (
                record.thread == self.thread
                or (record.threadName or "").startswith("ThreadPoolExecutor-")):
            record.levelno, record.levelname = logging.DEBUG, "DEBUG"
        logging.getLogger().callHandlers(record)


@contextlib.contextmanager
def quiet_detection() -> Iterator[None]:
    """While python-can imports its interfaces and they look for adapters (one search at a
    time: _list_lock): their notes about missing optional parts as DEBUG (_QuietDetection)."""
    lg = logging.getLogger("can")
    handler = _QuietDetection(threading.get_ident())
    propagate = lg.propagate
    lg.addHandler(handler)
    lg.propagate = False
    try:
        yield
    finally:
        lg.propagate = propagate
        lg.removeHandler(handler)


def kvaser_adapters(cl: kv.Canlib) -> list[dict[str, Any]]:
    """Every CANlib channel, physical and virtual, for the adapter list."""
    cl.enum_hardware()
    out = []
    infos = [cl.channel_info(n) for n in range(cl.channel_count())]
    per_card: dict[int, int] = {}
    for i in infos:
        if i.serial:
            per_card[i.serial] = per_card.get(i.serial, 0) + 1
    for i in infos:
        match = ""
        if i.serial:
            match = f"{i.serial}:{i.chan_on_card}" if per_card[i.serial] > 1 else str(i.serial)
        elif i.virtual:   # (serial 0: by its channel on the virtual device, a number that
            match = f"0:{i.chan_on_card}"   # stays when a Leaf comes or goes, unlike CANlib's)
        out.append({
            "backend": "pythoncan", "interface": "kvaser", "channel": str(i.channel),
            "label": f"{i.name or 'Kvaser'} · CANlib channel {i.channel}",
            "hardware": i.describe(),
            "serial": str(i.serial) if i.serial else "", "ean": i.ean, "virtual": i.virtual,
            "in_use": bool(i.flags & kv.canCHANNEL_IS_OPEN), "caps": sorted(kvaser_caps(i)),
            # (the modes for driver tests the bus form offers for it, as Linux's "modes")
            "modes": sorted(kvaser_caps(i)),
            "detail": {"canlib_caps": i.cap_names, "firmware": i.firmware, "driver": i.driver,
                       "driver_version": i.driver_version, "card_number": i.card_number,
                       "channel_on_card": i.chan_on_card},
            "adapter": {"backend": "pythoncan", "match": {"serial": match},
                        "pythoncan": {"interface": "kvaser", "channel": str(i.channel)}},
        })
    return out


def _json_value(v: Any) -> bool:
    return isinstance(v, (str, int, float, bool)) or v is None


def _detect(can: Any, timeout: float) -> list[Any]:
    """What python-can's detect_available_configs finds. It passes on what one interface's
    search raises, and nothing of the others: they are then asked one by one, those that
    fail left out."""
    def search(interfaces: tuple[str, ...], seconds: float) -> list[Any]:
        try:
            return list(can.detect_available_configs(interfaces=interfaces, timeout=seconds))
        except TypeError:    # python-can before 4.6 has no timeout
            return list(can.detect_available_configs(interfaces=interfaces))

    end = time.monotonic() + timeout
    try:
        return search(DETECT_INTERFACES, timeout)
    except Exception as e:
        LOG.debug("python-can's search for adapters failed (%s: %s): asking each interface",
                  type(e).__name__, e)
    found: list[Any] = []
    for interface in DETECT_INTERFACES:
        left = end - time.monotonic()
        if left <= 0:
            LOG.debug("no time left to look for %s adapters", interface)
            break
        try:
            found.extend(search((interface,), left))
        except Exception as e:
            LOG.debug("python-can's search for %s adapters failed: %s: %s", interface,
                      type(e).__name__, e)
    return found


def list_adapters(*, timeout: float = 3.0, max_age: float = 5.0) -> list[dict[str, Any]]:
    """The adapters python-can can open on this computer, for the bus form: the Kvaser
    CANlib channels (name, serial number, EAN, virtual or not, capabilities), then what
    python-can's detect_available_configs finds for the other interfaces it can look for.
    [] when python-can is not installed (problem() says why). Kept for max_age seconds."""
    with _list_lock:
        if _list_cache and time.monotonic() - _list_cache[0] < max_age:
            return list(_list_cache[1])
        try:
            can = load_can()
        except NotSupported:
            return []
        out: list[dict[str, Any]] = []
        with quiet_detection():
            if sys.platform == "win32" or _has_linux_canlib():
                try:
                    out.extend(kvaser_adapters(canlib_of(kvaser_module(can))))
                except (BackendError, OSError):
                    pass
            found = _detect(can, timeout)
        for cfg in found:
            iface = str(cfg.get("interface", ""))
            channel = str(cfg.get("channel", ""))
            # (what tells one device of several: the bus opens the one picked by it)
            match = str(cfg.get(DEVICE_ARGS.get(iface, ""), "") or "")
            serial = str(cfg.get("serial", "") or "") or match
            out.append({
                "backend": "pythoncan", "interface": iface, "channel": channel,
                "label": f"{iface} {channel}".strip(), "hardware": "", "serial": serial,
                "ean": "", "virtual": False, "in_use": False,
                "caps": ["berr-reporting"] + (["listen-only"] if iface in LISTEN_ONLY_INTERFACES
                                              else []),
                "detail": {k: v for k, v in cfg.items()
                           if k not in ("interface", "channel") and _json_value(v)},
                "adapter": {"backend": "pythoncan", "match": {"serial": match},
                            "pythoncan": {"interface": iface, "channel": channel}},
            })
        _list_cache[:] = [time.monotonic(), out]
        return list(out)


def _has_linux_canlib() -> bool:
    import ctypes.util
    return bool(ctypes.util.find_library("canlib"))
