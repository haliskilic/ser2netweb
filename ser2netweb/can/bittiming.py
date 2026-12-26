"""CAN bit timing: the calculator and the bit-rate scan.

A bit is `quanta` time quanta long: the sync segment (1), tseg1 (propagation + phase
segment 1) and tseg2 (phase segment 2); a quantum is `brp` periods of the controller's CAN
clock. So bit rate = clock / (brp * quanta) and the sample point is at (1 + tseg1) / quanta.
Which brp, tseg1, tseg2 and SJW a controller can take is in its limits (Linux's struct
can_bittiming_const); a few controllers' CAN clock is half their oscillator (MCP2515,
SJA1000).

    timings("fdcan", 500000, clock=80_000_000)   # every valid setting, best first
    best("mcp2515", 125000, 0.75, clock=8_000_000)
    linux_calc(KVASER_KCAN, 80_000_000, 500000)  # what `ip link set ... bitrate` picks
    decode("bxcan", {"BTR": 0x001E0003}, clock=36_000_000)   # registers -> bit rate

The tables of the controllers here are Linux's (drivers/net/can); an adapter on Linux
reports its own limits (LinkInfo.detail["bittiming_const"]), and controller_from_link()
makes a Controller of them. BitrateScan is the job that tries common bit rates in
listen-only mode on a hub and reports where valid frames appear."""
from __future__ import annotations

import heapq
import dataclasses
import math
import time
from dataclasses import dataclass
from typing import Any, Optional

from ..i18n import _, ngettext
from .backend import BusSettings, fd_consistent
from .frame import CAN_ERR_FLAG, F_TX, ORIGIN_BUS, fmt_id
from .jobs import Job, JobError, bad

SYNC_SEG = 1
SP_MIN, SP_MAX = 0.5, 0.95        # the sample points the bus settings accept
MAX_ROWS = 2000


@dataclass(frozen=True)
class Limits:
    """The ranges of a controller's bit timing (struct can_bittiming_const), and how its
    registers split tseg1 into the propagation and the phase segment 1 (0: one field)."""
    name: str
    tseg1_min: int
    tseg1_max: int
    tseg2_min: int
    tseg2_max: int
    sjw_max: int
    brp_min: int
    brp_max: int
    brp_inc: int = 1
    prop_min: int = 0     # with prop_max: the register's propagation segment field
    prop_max: int = 0
    phase1_min: int = 1
    phase1_max: int = 0   # the register's phase segment 1 field (0: no limit of its own)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclass(frozen=True)
class Controller:
    name: str
    title: str
    nominal: Limits
    data: Optional[Limits] = None
    clock: int = 0              # a typical clock (Hz): what the calculator uses when none is given
    divider: int = 1            # the CAN clock is the given clock / divider (MCP2515, SJA1000)
    registers: str = ""         # how to show a setting as register values (encode / decode)
    note: str = ""
    # the ranges of its transmitter delay compensation values (Linux's IFLA_CAN_TDC:
    # tdcv_min ... tdcf_max, in CAN clock periods); None when not known
    tdc: Optional[dict[str, int]] = dataclasses.field(default=None, hash=False)

    def can_clock(self, clock: Optional[int] = None) -> float:
        return (clock or self.clock) / self.divider

    def limits(self, data: bool = False) -> Limits:
        if not data:
            return self.nominal
        if self.data is None:
            raise ValueError(f"{self.title} has no CAN FD data phase")
        return self.data

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "title": self.title, "nominal": self.nominal.to_dict(),
                "data": self.data.to_dict() if self.data else None, "clock": self.clock,
                "divider": self.divider, "registers": self.registers, "note": self.note,
                "tdc": dict(self.tdc) if self.tdc else None}


# Kvaser's hydra adapters (kvaser_usb_hydra.c): the driver picks one of these from what the
# firmware reports; an adapter reports which (LinkInfo.detail["bittiming_const"])
KVASER_KCAN = Limits("kvaser_usb_kcan", 1, 255, 1, 32, 16, 1, 8192)
KVASER_RT = Limits("kvaser_usb_rt", 2, 96, 2, 32, 32, 1, 1024)
KVASER_RTD = Limits("kvaser_usb_rt", 2, 39, 2, 8, 8, 1, 1024)
KVASER_FLEXC = Limits("kvaser_usb_flex", 4, 16, 2, 8, 4, 1, 256)

CONTROLLERS: dict[str, Controller] = {c.name: c for c in (
    Controller("kvaser-kcan", "Kvaser hydra, KCAN core (80 MHz)", KVASER_KCAN, KVASER_KCAN,
               80_000_000, note="Kvaser hydra adapters with the KCAN core."),
    Controller("kvaser-rt", "Kvaser hydra, rt core (80 MHz)", KVASER_RT, KVASER_RTD,
               80_000_000, note="Kvaser hydra adapters with the rt core."),
    Controller("kvaser-flexc", "Kvaser hydra, FlexCAN core (24 MHz)", KVASER_FLEXC, None,
               24_000_000),
    Controller("bxcan", "STM32 bxCAN", Limits("bxcan", 1, 16, 1, 8, 4, 1, 1024), None,
               36_000_000, registers="bxcan",
               note="The clock is the APB1 clock (PCLK1)."),
    Controller("fdcan", "STM32 FDCAN / Bosch M_CAN 3.1+",
               Limits("m_can", 2, 256, 2, 128, 128, 1, 512),
               Limits("m_can-data", 1, 32, 1, 16, 16, 1, 32), 80_000_000, registers="mcan",
               note="The clock is the FDCAN kernel clock (fdcan_ker_ck).",
               tdc={"tdcv_min": 1, "tdcv_max": 127, "tdco_min": 0, "tdco_max": 127,
                    "tdcf_min": 0, "tdcf_max": 127}),
    Controller("flexcan", "NXP FlexCAN (classic)",
               Limits("flexcan", 4, 16, 2, 8, 4, 1, 256, prop_min=1, prop_max=8,
                      phase1_max=8), None, 40_000_000, registers="flexcan"),
    Controller("flexcan-fd", "NXP FlexCAN with CAN FD",
               Limits("flexcan-fd", 2, 96, 2, 32, 16, 1, 1024, prop_min=1, prop_max=64,
                      phase1_max=32),
               Limits("flexcan-fd-data", 2, 39, 2, 8, 4, 1, 1024, prop_min=0, prop_max=31,
                      phase1_max=8), 80_000_000, registers="flexcan-fd"),
    Controller("mcp2515", "Microchip MCP2515",
               Limits("mcp251x", 3, 16, 2, 8, 4, 1, 64, prop_min=1, prop_max=8,
                      phase1_max=8), None, 8_000_000, divider=2, registers="mcp2515",
               note="The clock is the oscillator (crystal); the CAN clock is half of it."),
    Controller("sja1000", "NXP SJA1000", Limits("sja1000", 1, 16, 1, 8, 4, 1, 64), None,
               16_000_000, divider=2, registers="sja1000",
               note="The clock is the oscillator; the CAN clock is half of it."),
    Controller("twai", "Espressif TWAI (ESP32)", Limits("twai", 1, 16, 1, 8, 4, 2, 128, 2),
               None, 80_000_000, registers="twai",
               note="The clock is the APB clock; brp is ESP-IDF's (even, 2 to 128)."),
    Controller("twai-v2", "Espressif TWAI (ESP32-S2/S3/C3 and later)",
               Limits("twai-v2", 1, 16, 1, 8, 4, 2, 16384, 2), None, 80_000_000,
               registers="twai"),
)}


def controller(name_or: Any) -> Controller:
    """A Controller by name (or the Controller itself). ValueError for an unknown name."""
    if isinstance(name_or, Controller):
        return name_or
    c = CONTROLLERS.get(str(name_or))
    if c is None:
        raise ValueError(f"unknown CAN controller {name_or!r} (known: {', '.join(CONTROLLERS)})")
    return c


def _limits_of(d: Any, name: str) -> Optional[Limits]:
    if not isinstance(d, dict):
        return None
    try:
        return Limits(str(d.get("name") or name), *(int(d[k]) for k in (
            "tseg1_min", "tseg1_max", "tseg2_min", "tseg2_max", "sjw_max", "brp_min",
            "brp_max", "brp_inc")))
    except (KeyError, TypeError, ValueError):
        return None


def controller_from_link(detail: dict[str, Any], clock: Optional[int]) -> Optional[Controller]:
    """The Controller an adapter reports (Linux: LinkInfo.detail's bittiming_const and
    data_bittiming_const, LinkInfo.clock); None when it reports no limits."""
    nominal = _limits_of(detail.get("bittiming_const"), "adapter")
    if nominal is None or not clock:
        return None
    data = _limits_of(detail.get("data_bittiming_const"), "adapter-data")
    tdc = detail.get("tdc_const")
    return Controller("adapter", f"{nominal.name} (reported by the adapter)", nominal, data,
                      int(clock), tdc=dict(tdc) if isinstance(tdc, dict) and tdc else None)


# ---------------------------------------------------------------------------- one setting
@dataclass
class Timing:
    """One bit timing setting and what it gives."""
    brp: int
    tseg1: int            # propagation + phase segment 1, in quanta
    tseg2: int            # phase segment 2
    sjw: int
    clock: float          # the CAN clock (Hz)
    prop_seg: int = 0     # tseg1 split as the registers (or Linux) have it
    phase_seg1: int = 0
    sjw_max: int = 0      # the largest SJW this setting allows
    wanted: float = 0.0   # the bit rate asked for (0: none)

    @property
    def quanta(self) -> int:
        return SYNC_SEG + self.tseg1 + self.tseg2

    @property
    def bitrate(self) -> float:
        return self.clock / (self.brp * self.quanta)

    @property
    def sample_point(self) -> float:
        return (SYNC_SEG + self.tseg1) / self.quanta

    @property
    def tq_ns(self) -> float:
        return self.brp * 1e9 / self.clock

    @property
    def error(self) -> float:
        """The bit rate's error as a fraction of the wanted one (0 when none wanted)."""
        return abs(self.bitrate - self.wanted) / self.wanted if self.wanted else 0.0

    def settings(self, data: bool = False) -> dict[str, Any]:
        """The BusSettings fields for this setting (a hub's settings_set()): the bit rate,
        sample point and SJW; and the segments with tq rounded up to whole ns, as Linux
        takes them (it rounds brp = clock * tq / 1e9 down)."""
        tq = math.ceil(self.brp * 1e9 / self.clock - 1e-9)
        p = "data_" if data else ""
        return {f"{p}bitrate": round(self.bitrate), f"{p}sample_point": round(self.sample_point, 4),
                f"{p}sjw": self.sjw, f"{p}tq": tq, f"{p}prop_seg": self.prop_seg,
                f"{p}phase_seg1": self.phase_seg1, f"{p}phase_seg2": self.tseg2}

    def to_dict(self, ctrl: Optional[Controller] = None, data: bool = False) -> dict[str, Any]:
        d: dict[str, Any] = {
            "brp": self.brp, "tseg1": self.tseg1, "prop_seg": self.prop_seg,
            "phase_seg1": self.phase_seg1, "tseg2": self.tseg2, "phase_seg2": self.tseg2,
            "sjw": self.sjw, "sjw_max": self.sjw_max, "quanta": self.quanta,
            "tq_ns": round(self.tq_ns, 3), "bitrate": round(self.bitrate, 3),
            "error_percent": round(100 * self.error, 4),
            "sample_point": round(self.sample_point, 4),
            "settings": self.settings(data)}
        if data:
            # transmitter delay compensation: the secondary sample point at the sample
            # point, in CAN clock periods (what M_CAN's TDCO and Linux's tdco count)
            d["tdco"] = self.brp * (SYNC_SEG + self.tseg1)
        if ctrl is not None and ctrl.registers:
            regs = encode(ctrl, self, data)
            if regs:
                d["registers"] = regs
        return d


def _split(lim: Limits, tseg1: int) -> Optional[tuple[int, int]]:
    """(prop_seg, phase_seg1) of tseg1 as Linux splits it (half and half), moved into
    the register fields' ranges; None when they can't hold it."""
    prop = tseg1 // 2
    phase1 = tseg1 - prop
    if lim.phase1_max and phase1 > lim.phase1_max:
        prop += phase1 - lim.phase1_max
        phase1 = lim.phase1_max
    if lim.prop_max:
        if prop > lim.prop_max:
            phase1 += prop - lim.prop_max
            prop = lim.prop_max
        if prop < lim.prop_min:
            phase1 -= lim.prop_min - prop
            prop = lim.prop_min
        if phase1 < lim.phase1_min or (lim.phase1_max and phase1 > lim.phase1_max):
            return None
    return prop, phase1


def _sjw_limit(lim: Limits, phase1: int, tseg2: int) -> int:
    # ISO 11898-1 and Linux: SJW <= phase segment 1 and <= phase segment 2
    return max(1, min(lim.sjw_max, phase1, tseg2))


def default_sjw(phase1: int, tseg2: int) -> int:
    """Linux's choice when none is given (6.3 on): half the phase segment 2."""
    return max(1, min(phase1, tseg2 // 2))


def make_timing(lim: Limits, clock: float, brp: int, tseg1: int, tseg2: int,
                sjw: Optional[int] = None, wanted: float = 0.0,
                prop_seg: Optional[int] = None) -> Optional[Timing]:
    """A Timing when the controller can run it, else None. `prop_seg`: the split of tseg1
    the registers have (else Linux's)."""
    if not (lim.brp_min <= brp <= lim.brp_max and (brp - lim.brp_min) % max(1, lim.brp_inc) == 0
            and lim.tseg1_min <= tseg1 <= lim.tseg1_max
            and lim.tseg2_min <= tseg2 <= lim.tseg2_max):
        return None
    split = _split(lim, tseg1)
    if split is None:
        return None
    if prop_seg is not None and 0 <= prop_seg < tseg1:
        split = (prop_seg, tseg1 - prop_seg)
    prop, phase1 = split
    limit = _sjw_limit(lim, phase1, tseg2)
    if sjw is None or sjw <= 0:
        sjw = min(limit, default_sjw(phase1, tseg2))
    if sjw > limit:
        return None
    return Timing(brp, tseg1, tseg2, sjw, clock, prop, phase1, limit, wanted)


def default_sample_point(bitrate: float) -> float:
    """CiA's recommendation, as Linux applies it when no sample point is given."""
    if bitrate > 800_000:
        return 0.75
    if bitrate > 500_000:
        return 0.8
    return 0.875


def timings(ctrl: Any, bitrate: float, *, clock: Optional[int] = None, data: bool = False,
            sample_point: Optional[float] = None, max_error: float = 0.005,
            sp_min: float = SP_MIN, sp_max: float = SP_MAX,
            limit: int = MAX_ROWS) -> list[Timing]:
    """Every setting of the controller for this bit rate (within max_error, a fraction)
    with its sample point in sp_min..sp_max: the best first (smallest bit rate error,
    nearest the wanted sample point, the most quanta)."""
    c = controller(ctrl)
    lim = c.limits(data)
    can_clock = c.can_clock(clock)
    if bitrate <= 0 or can_clock <= 0:
        return []
    want = sample_point or default_sample_point(bitrate)
    rows: list[Timing] = []
    q_min = SYNC_SEG + lim.tseg1_min + lim.tseg2_min
    q_max = SYNC_SEG + lim.tseg1_max + lim.tseg2_max
    for brp in range(lim.brp_min, lim.brp_max + 1, max(1, lim.brp_inc)):
        exact = can_clock / (brp * bitrate)
        if exact < q_min - 1:
            break
        for quanta in sorted({math.floor(exact), math.ceil(exact)}):
            if not q_min <= quanta <= q_max:
                continue
            if abs(can_clock / (brp * quanta) - bitrate) / bitrate > max_error + 1e-12:
                continue
            for tseg2 in range(lim.tseg2_min, lim.tseg2_max + 1):
                tseg1 = quanta - SYNC_SEG - tseg2
                if tseg1 < lim.tseg1_min:
                    break
                t = make_timing(lim, can_clock, brp, tseg1, tseg2, wanted=bitrate)
                if t is not None and sp_min - 1e-9 <= t.sample_point <= sp_max + 1e-9:
                    rows.append(t)
    # (not one sort of them all: that is one call into C, which holds up every other thread
    # for as long as it takes with some 100 000 rows)
    return heapq.nsmallest(max(1, limit), rows, key=lambda t: (
        round(t.error, 9), round(abs(t.sample_point - want), 9),
        t.sample_point > want + 1e-9, -t.quanta))


def best(ctrl: Any, bitrate: float, sample_point: Optional[float] = None, *,
         clock: Optional[int] = None, data: bool = False, sjw: Optional[int] = None,
         max_error: float = 0.005) -> Optional[Timing]:
    """The setting nearest the wanted sample point (CiA's when none) at the smallest bit
    rate error; with `sjw`, one that allows it. None when the controller can't."""
    for t in timings(ctrl, bitrate, clock=clock, data=data, sample_point=sample_point,
                     max_error=max_error, sp_min=0.0, sp_max=1.0):
        if sjw:
            if sjw > t.sjw_max:
                continue
            t.sjw = sjw
        return t
    return None


def linux_calc(lim: Limits, clock: float, bitrate: int,
               sample_point: float = 0.0) -> Optional[Timing]:
    """What Linux's can_calc_bittiming() (drivers/net/can/dev/calc_bittiming.c, as
    can-calc-bit-timing) picks for `ip link set ... bitrate B [sample-point S]`; None when
    the error would exceed its 5 %."""
    nominal = round(sample_point * 1000) if sample_point else round(
        default_sample_point(bitrate) * 1000)
    best_err = best_sp_err = 1 << 32
    best_tseg = best_brp = 0
    clock_i = int(clock)
    for tseg in range((lim.tseg1_max + lim.tseg2_max) * 2 + 1,
                      (lim.tseg1_min + lim.tseg2_min) * 2 - 1, -1):
        tsegall = SYNC_SEG + tseg // 2
        brp = clock_i // (tsegall * bitrate) + tseg % 2
        brp = (brp // lim.brp_inc) * lim.brp_inc
        if brp < lim.brp_min or brp > lim.brp_max:
            continue
        rate = clock_i // (brp * tsegall)
        err = abs(bitrate - rate)
        if err > best_err:
            continue
        if err < best_err:
            best_sp_err = 1 << 32
        _sp, _t1, _t2, sp_err = _linux_sample_point(lim, nominal, tseg // 2)
        if sp_err >= best_sp_err:
            continue
        best_sp_err, best_err, best_tseg, best_brp = sp_err, err, tseg // 2, brp
        if err == 0 and sp_err == 0:
            break
    if not best_brp or best_err * 1000 // bitrate > 50:
        return None
    _sp, tseg1, tseg2, _err = _linux_sample_point(lim, nominal, best_tseg)
    prop = tseg1 // 2
    phase1 = tseg1 - prop
    sjw = min(lim.sjw_max, default_sjw(phase1, tseg2))
    return Timing(best_brp, tseg1, tseg2, sjw, clock, prop, phase1,
                  max(1, min(lim.sjw_max, phase1, tseg2)), bitrate)


def _linux_sample_point(lim: Limits, nominal: int, tseg: int) -> tuple[int, int, int, int]:
    best_sp = 0
    best_err = 1 << 32
    t1 = t2 = 0
    for i in (0, 1):
        tseg2 = tseg + SYNC_SEG - (nominal * (tseg + SYNC_SEG)) // 1000 - i
        tseg2 = min(max(tseg2, lim.tseg2_min), lim.tseg2_max)
        tseg1 = tseg - tseg2
        if tseg1 > lim.tseg1_max:
            tseg1 = lim.tseg1_max
            tseg2 = tseg - tseg1
        sp = 1000 * (tseg + SYNC_SEG - tseg2) // (tseg + SYNC_SEG)
        err = abs(nominal - sp)
        if sp <= nominal and err < best_err:
            best_sp, best_err, t1, t2 = sp, err, tseg1, tseg2
    return best_sp, t1, t2, best_err


def from_segments(clock: float, brp: int, tseg1: int, tseg2: int, sjw: int = 1) -> Timing:
    """A Timing from its numbers (any controller): bit rate and sample point."""
    if brp <= 0 or tseg1 <= 0 or tseg2 <= 0 or clock <= 0:
        raise ValueError("brp, tseg1, tseg2 and the clock must be positive")
    prop = tseg1 // 2
    return Timing(brp, tseg1, tseg2, max(1, sjw), clock, prop, tseg1 - prop,
                  max(1, min(tseg1 - prop, tseg2)))


# ---------------------------------------------------------------------------- registers
def _field(value: int, shift: int, bits: int) -> int:
    return (value >> shift) & ((1 << bits) - 1)


def encode(ctrl: Any, t: Timing, data: bool = False) -> dict[str, Any]:
    """The controller's register values for a setting ({} when it has none here)."""
    c = controller(ctrl)
    kind = c.registers
    if kind == "bxcan":
        btr = ((t.sjw - 1) << 24) | ((t.tseg2 - 1) << 20) | ((t.tseg1 - 1) << 16) | (t.brp - 1)
        return {"BTR": f"0x{btr:08X}"}
    if kind == "mcan":
        if data:
            dbtp = ((t.brp - 1) << 16) | ((t.tseg1 - 1) << 8) | ((t.tseg2 - 1) << 4) | (t.sjw - 1)
            return {"DBTP": f"0x{dbtp:08X}"}
        nbtp = ((t.sjw - 1) << 25) | ((t.brp - 1) << 16) | ((t.tseg1 - 1) << 8) | (t.tseg2 - 1)
        return {"NBTP": f"0x{nbtp:08X}"}
    if kind == "flexcan":
        ctrl1 = ((t.brp - 1) << 24) | ((t.sjw - 1) << 22) | ((t.phase_seg1 - 1) << 19) | \
            ((t.tseg2 - 1) << 16) | (t.prop_seg - 1)
        return {"CTRL1": f"0x{ctrl1:08X}"}
    if kind == "flexcan-fd":
        if data:
            fdcbt = ((t.brp - 1) << 20) | ((t.sjw - 1) << 16) | (t.prop_seg << 10) | \
                ((t.phase_seg1 - 1) << 5) | (t.tseg2 - 1)
            return {"FDCBT": f"0x{fdcbt:08X}"}
        cbt = (1 << 31) | ((t.brp - 1) << 21) | ((t.sjw - 1) << 16) | ((t.prop_seg - 1) << 10) | \
            ((t.phase_seg1 - 1) << 5) | (t.tseg2 - 1)
        return {"CBT": f"0x{cbt:08X}"}
    if kind == "mcp2515":
        cnf1 = ((t.sjw - 1) << 6) | (t.brp - 1)
        cnf2 = 0x80 | ((t.phase_seg1 - 1) << 3) | (t.prop_seg - 1)   # BTLMODE: PHSEG2 in CNF3
        cnf3 = t.tseg2 - 1
        return {"CNF1": f"0x{cnf1:02X}", "CNF2": f"0x{cnf2:02X}", "CNF3": f"0x{cnf3:02X}"}
    if kind == "sja1000":
        return {"BTR0": f"0x{((t.sjw - 1) << 6) | (t.brp - 1):02X}",
                "BTR1": f"0x{((t.tseg2 - 1) << 4) | (t.tseg1 - 1):02X}"}
    if kind == "twai":
        out: dict[str, Any] = {"brp": t.brp, "tseg_1": t.tseg1, "tseg_2": t.tseg2, "sjw": t.sjw}
        if t.brp <= 128:
            out["BTR0"] = f"0x{((t.sjw - 1) << 6) | (t.brp // 2 - 1):02X}"
            out["BTR1"] = f"0x{((t.tseg2 - 1) << 4) | (t.tseg1 - 1):02X}"
        return out
    return {}


def _int(regs: dict[str, Any], key: str) -> int:
    value = regs.get(key, regs.get(key.lower()))
    if value is None:
        raise ValueError(f"register {key} is missing")
    if isinstance(value, str):
        return int(value, 0)
    return int(value)


def decode(ctrl: Any, regs: dict[str, Any], *, clock: Optional[int] = None,
           data: bool = False) -> Timing:
    """The setting register values (or the numbers brp/tseg1/tseg2/sjw, or Linux's tq,
    prop_seg, phase_seg1, phase_seg2) stand for: bit rate, sample point. ValueError for
    values the controller can't hold."""
    c = controller(ctrl)
    can_clock = c.can_clock(clock)
    kind = c.registers
    keys = {k.lower() for k in regs}
    prop: Optional[int] = None     # the registers' own split of tseg1, when they have one
    if {"tq", "phase_seg2"} <= keys:
        tq = float(_int(regs, "tq"))
        # (tq comes in whole ns: Linux reports it rounded down, Timing.settings() gives it
        # rounded up; the clock periods nearest to it are the ones meant)
        brp = max(1, round(can_clock * tq / 1e9))
        prop = _int(regs, "prop_seg") if "prop_seg" in keys else 0
        tseg1 = prop + _int(regs, "phase_seg1")
        prop = prop or None
        brp_, t1, t2, sjw = brp, tseg1, _int(regs, "phase_seg2"), \
            (_int(regs, "sjw") if "sjw" in keys else 1)
    elif {"brp", "tseg1", "tseg2"} <= keys or {"brp", "tseg_1", "tseg_2"} <= keys:
        brp_ = _int(regs, "brp")
        t1 = _int(regs, "tseg1") if "tseg1" in keys else _int(regs, "tseg_1")
        t2 = _int(regs, "tseg2") if "tseg2" in keys else _int(regs, "tseg_2")
        sjw = _int(regs, "sjw") if "sjw" in keys else 1
    elif kind == "bxcan":
        btr = _int(regs, "BTR")
        brp_, t1, t2, sjw = (_field(btr, 0, 10) + 1, _field(btr, 16, 4) + 1,
                             _field(btr, 20, 3) + 1, _field(btr, 24, 2) + 1)
    elif kind == "mcan" and data:
        dbtp = _int(regs, "DBTP")
        brp_, t1, t2, sjw = (_field(dbtp, 16, 5) + 1, _field(dbtp, 8, 5) + 1,
                             _field(dbtp, 4, 4) + 1, _field(dbtp, 0, 4) + 1)
    elif kind == "mcan":
        nbtp = _int(regs, "NBTP")
        brp_, t1, t2, sjw = (_field(nbtp, 16, 9) + 1, _field(nbtp, 8, 8) + 1,
                             _field(nbtp, 0, 7) + 1, _field(nbtp, 25, 7) + 1)
    elif kind == "flexcan":
        r = _int(regs, "CTRL1")
        brp_, sjw = _field(r, 24, 8) + 1, _field(r, 22, 2) + 1
        prop = _field(r, 0, 3) + 1
        t1 = prop + (_field(r, 19, 3) + 1)
        t2 = _field(r, 16, 3) + 1
    elif kind == "flexcan-fd" and data:
        r = _int(regs, "FDCBT")
        brp_, sjw = _field(r, 20, 10) + 1, _field(r, 16, 3) + 1
        prop = _field(r, 10, 5)
        t1 = prop + (_field(r, 5, 3) + 1)
        t2 = _field(r, 0, 3) + 1
    elif kind == "flexcan-fd":
        r = _int(regs, "CBT")
        brp_, sjw = _field(r, 21, 10) + 1, _field(r, 16, 5) + 1
        prop = _field(r, 10, 6) + 1
        t1 = prop + (_field(r, 5, 5) + 1)
        t2 = _field(r, 0, 5) + 1
    elif kind == "mcp2515":
        cnf1, cnf2, cnf3 = _int(regs, "CNF1"), _int(regs, "CNF2"), _int(regs, "CNF3")
        brp_, sjw = _field(cnf1, 0, 6) + 1, _field(cnf1, 6, 2) + 1
        prop = _field(cnf2, 0, 3) + 1
        t1 = prop + (_field(cnf2, 3, 3) + 1)
        if cnf2 & 0x80:
            t2 = _field(cnf3, 0, 3) + 1
        else:   # BTLMODE 0: PHSEG2 = max(PHSEG1, IPT of 2)
            t2 = max(_field(cnf2, 3, 3) + 1, 2)
    elif kind in ("sja1000", "twai"):
        b0, b1 = _int(regs, "BTR0"), _int(regs, "BTR1")
        brp_ = _field(b0, 0, 6) + 1
        if kind == "twai":
            brp_ *= 2
        sjw = _field(b0, 6, 2) + 1
        t1, t2 = _field(b1, 0, 4) + 1, _field(b1, 4, 3) + 1
    else:
        raise ValueError("give brp, tseg1, tseg2 (and sjw) for this controller")
    lim = c.limits(data)
    t = make_timing(lim, can_clock, brp_, t1, t2, sjw, prop_seg=prop)
    if t is None:
        problems = check(lim, brp_, t1, t2, sjw)
        raise ValueError("this controller can't run that setting: " + "; ".join(problems))
    return t


def check(lim: Limits, brp: int, tseg1: int, tseg2: int, sjw: int) -> list[str]:
    """What is out of the controller's ranges (English, for the REST API)."""
    out = []
    if not lim.brp_min <= brp <= lim.brp_max or (brp - lim.brp_min) % max(1, lim.brp_inc):
        out.append(f"brp {brp} is not one of {lim.brp_min}..{lim.brp_max}"
                   + (f" in steps of {lim.brp_inc}" if lim.brp_inc > 1 else ""))
    if not lim.tseg1_min <= tseg1 <= lim.tseg1_max:
        out.append(f"tseg1 {tseg1} is not in {lim.tseg1_min}..{lim.tseg1_max}")
    if not lim.tseg2_min <= tseg2 <= lim.tseg2_max:
        out.append(f"tseg2 {tseg2} is not in {lim.tseg2_min}..{lim.tseg2_max}")
    if sjw < 1 or sjw > lim.sjw_max or sjw > tseg2:
        out.append(f"sjw {sjw} is not in 1..{min(lim.sjw_max, tseg2)}")
    if not out and _split(lim, tseg1) is None:
        out.append(f"tseg1 {tseg1} does not fit the propagation and phase segment fields")
    return out or ["the setting is out of range"]


def calculate(ctrl: Any, bitrate: float, *, clock: Optional[int] = None,
              sample_point: Optional[float] = None, sjw: Optional[int] = None,
              data_bitrate: float = 0, data_sample_point: Optional[float] = None,
              max_error: float = 0.005, limit: int = 200) -> dict[str, Any]:
    """The calculator as JSON (for the REST API and the page): the controller, the best
    setting, every setting (at most `limit`), the same for a CAN FD data phase, notes."""
    c = controller(ctrl)
    out: dict[str, Any] = {"controller": c.to_dict(), "clock": clock or c.clock,
                           "can_clock": c.can_clock(clock), "bitrate": bitrate,
                           "sample_point": sample_point or default_sample_point(bitrate)}
    rows = timings(c, bitrate, clock=clock, sample_point=sample_point, max_error=max_error)
    top = best(c, bitrate, sample_point, clock=clock, sjw=sjw, max_error=max_error)
    out["best"] = top.to_dict(c) if top else None
    out["timings"] = [t.to_dict(c) for t in rows[:max(1, limit)]]
    out["count"] = len(rows)
    lin = linux_calc(c.nominal, c.can_clock(clock), int(bitrate), sample_point or 0.0)
    out["linux"] = lin.to_dict(c) if lin else None
    notes = []
    if top is None:
        notes.append(_("No setting of this controller gives this bit rate at this clock."))
    elif top.error:
        notes.append(_("No exact setting: the closest one is {0:.2f} % off.").format(
            100 * top.error))
    if data_bitrate:
        if c.data is None:
            notes.append(_("This controller has no CAN FD data phase."))
        else:
            drows = timings(c, data_bitrate, clock=clock, data=True,
                            sample_point=data_sample_point, max_error=max_error)
            dtop = best(c, data_bitrate, data_sample_point, clock=clock, data=True,
                        max_error=max_error)
            out["data"] = {"bitrate": data_bitrate,
                           "best": dtop.to_dict(c, True) if dtop else None,
                           "timings": [t.to_dict(c, True) for t in drows[:max(1, limit)]],
                           "count": len(drows)}
            if dtop is None:
                notes.append(_("No setting of this controller gives this data bit rate at "
                               "this clock."))
            elif top is not None and dtop.brp != top.brp:
                notes.append(_("The data phase uses another prescaler than the arbitration "
                               "phase; CiA 601-3 recommends the same one."))
            if data_bitrate > 1_000_000 and dtop is not None:
                hint = tdc_hint(c, dtop)
                out["data"]["tdc"] = hint
                notes.append(_("Above 1 Mbit/s the data phase needs transmitter delay "
                               "compensation (TDC) on, with tdco {0}: the data sample point, "
                               "{1} time quanta of the data phase of {2} CAN clock periods "
                               "each (tdco counts clock periods). Linux turns TDC on by "
                               "itself (auto) where the TDC mode is left to it.").format(
                    hint["tdco"], hint["tdco_tq"], dtop.brp))
                if not hint["possible"]:
                    notes.append(_("Transmitter delay compensation needs a data prescaler "
                                   "(brp) of 1 or 2 (ISO 11898-1): pick a data setting with "
                                   "brp 1 or 2."))
    out["notes"] = notes
    return out


def tdc_hint(c: Controller, t: Timing) -> dict[str, Any]:
    """Transmitter delay compensation for a CAN FD data phase setting `t`: on, in auto
    mode, with tdco at the data sample point in CAN clock periods (as Linux computes it,
    within the controller's tdco limit where known); `possible`: its prescaler is 1 or 2.
    `settings`: the BusSettings fields for it."""
    tdco = t.brp * (SYNC_SEG + t.tseg1)
    top = (c.tdc or {}).get("tdco_max")
    if top:
        tdco = min(tdco, int(top))
    return {"needed": True, "mode": "auto", "tdco": tdco, "tdco_tq": SYNC_SEG + t.tseg1,
            "tdco_max": int(top) if top else None, "possible": t.brp <= 2,
            "settings": {"tdc_mode": "auto", "tdco": tdco}}


def from_registers(ctrl: Any, regs: dict[str, Any], *, clock: Optional[int] = None,
                   data: bool = False) -> dict[str, Any]:
    """decode() as JSON."""
    c = controller(ctrl)
    t = decode(c, regs, clock=clock, data=data)
    return {"controller": c.name, "clock": clock or c.clock, **t.to_dict(c, data)}


# ---------------------------------------------------------------------------- the scan
COMMON_BITRATES = (1_000_000, 800_000, 500_000, 250_000, 125_000, 100_000, 83_333, 50_000,
                   33_333, 20_000)
# an adapter that says it runs further off a step's bit rate than this did not take it (its
# clock gives the nearest rate; CANlib's 62 and 83 kbit/s run at 62.5 and 83.333)
RATE_TOLERANCE = 0.01


@dataclass
class ScanParams:
    bitrates: list[int] = dataclasses.field(default_factory=lambda: list(COMMON_BITRATES))
    sample_point: float = 0.0        # 0: the adapter's choice
    fd: bool = False
    data_bitrates: list[int] = dataclasses.field(default_factory=list)
    dwell_ms: int = 600              # listening time per bit rate
    settle_ms: int = 100             # after the adapter was set up, before listening
    stop_at_first: bool = False      # end at the first bit rate with valid frames
    min_frames: int = 1              # valid frames that count as "found"
    keep_found: bool = False         # leave the bus at the bit rate found (one found only)

    def check(self) -> None:
        if not self.bitrates or len(self.bitrates) > 32:
            raise bad("bitrates: 1 to 32 bit rates.")
        if any(not 5_000 <= b <= 1_000_000 for b in self.bitrates):
            raise bad("bitrates: each between 5000 and 1000000 bit/s.")
        if self.fd and len(self.data_bitrates) > 16:
            raise bad("data_bitrates: at most 16.")
        if any(not 100_000 <= b <= 15_000_000 for b in self.data_bitrates):
            raise bad("data_bitrates: each between 100000 and 15000000 bit/s.")
        if self.sample_point and not SP_MIN <= self.sample_point <= SP_MAX:
            raise bad("sample_point: 0.5 to 0.95, or 0.")
        if not 50 <= self.dwell_ms <= 60_000 or not 0 <= self.settle_ms <= 10_000:
            raise bad("dwell_ms: 50 to 60000; settle_ms: 0 to 10000.")
        if not 1 <= self.min_frames <= 10_000:
            raise bad("min_frames: 1 to 10000.")


class BitrateScan(Job):
    """Tries bit rates in listen-only mode (the adapter never acknowledges and never
    sends an error flag, so the bus is not disturbed) and counts the valid frames and
    the error frames at each; then puts the bus settings back (or keeps the one found).
    A step whose settings the adapter did not take counts nothing: it goes on at its old
    bit rate, and what it hears there says nothing about the step's. Needs the right to
    change the bus settings and holds the settings lock meanwhile."""

    kind = "bitrate-scan"
    Params = ScanParams
    transmits = False
    configures = True

    def prepare(self) -> None:
        p: ScanParams = self.params
        steps = len(p.bitrates) * max(1, len(p.data_bitrates) if p.fd else 1)
        self.progress(0, steps)
        self.hold_config(steps * (p.dwell_ms + p.settle_ms + 1500) / 1000 + 30)
        self.rx = self.port(may_tx=False, want_own=False)

    def run(self) -> None:
        p: ScanParams = self.params
        base = self._restore or BusSettings()
        combos = [(b, d) for b in p.bitrates for d in (p.data_bitrates if p.fd and
                                                       p.data_bitrates else [0])]
        steps: list[dict[str, Any]] = []
        self.result_data = {"steps": steps, "found": [], "best": None}
        for i, (rate, data_rate) in enumerate(combos):
            if self.stopping():
                break
            # (listening to the bus: not in loopback mode, which takes the adapter off it;
            # TDC, a matter of sending, left to the driver at each data bit rate)
            settings = fd_consistent(dataclasses.replace(
                base, bitrate=rate, sample_point=p.sample_point, sjw=0, listen_only=True,
                fd=p.fd, data_bitrate=data_rate or base.data_bitrate, data_sample_point=0.0,
                data_sjw=0, tq=0, prop_seg=0, phase_seg1=0, phase_seg2=0, data_tq=0,
                data_prop_seg=0, data_phase_seg1=0, data_phase_seg2=0, loopback=False,
                tdc_mode="", tdcv=0, tdco=0, tdcf=0))
            step = self._step(settings, p)
            steps.append(step)
            self.progress(i + 1)
            if step["applied"] and step["frames"] >= p.min_frames:
                self.result_data["found"].append({
                    "bitrate": rate, "data_bitrate": step["data_bitrate"],
                    "frames": step["frames"]})
                if p.stop_at_first:
                    break
        if steps and not any(s["applied"] for s in steps) and not self.stopping():
            raise JobError("not-applied", "The adapter took none of the bit rates tried: "
                           + steps[0]["warning"])
        found = self.result_data["found"]
        if found:
            errors = {(s["bitrate"], s["data_bitrate"]): s["errors"] for s in steps
                      if s["applied"]}
            pick = min(found, key=lambda f: (errors[(f["bitrate"], f["data_bitrate"])],
                                             -f["frames"]))
            self.result_data["best"] = dict(pick)
            if p.keep_found and len(found) == 1 and self._restore is not None:
                self._restore = self._kept(self._restore, pick)
                self.result_data["kept"] = dict(pick)

    def _kept(self, s: BusSettings, pick: dict[str, Any]) -> BusSettings:
        """The bus's settings `s` with the bit rate found, timed as the scan ran it: a jump
        width or segments set for the rate before need not exist at this one. With a data
        bit rate the same for the data phase, and TDC, whose values belong to one data bit
        timing, left to the driver when that rate is another one than the bus's."""
        s = dataclasses.replace(s, bitrate=pick["bitrate"], sjw=0, tq=0, prop_seg=0,
                                sample_point=self.params.sample_point, phase_seg1=0,
                                phase_seg2=0)
        if not pick["data_bitrate"]:
            return s
        if pick["data_bitrate"] != s.data_bitrate:
            s = dataclasses.replace(s, tdc_mode="", tdcv=0, tdco=0, tdcf=0)
        return dataclasses.replace(s, fd=True, data_bitrate=pick["data_bitrate"], data_sjw=0,
                                   data_sample_point=0.0, data_tq=0, data_prop_seg=0,
                                   data_phase_seg1=0, data_phase_seg2=0)

    @staticmethod
    def _not_taken(res: dict[str, Any], settings: BusSettings) -> str:
        """Why the adapter does not run a step's bit rate(s) after settings_set() answered
        `res` ("" when it does, as far as it says)."""
        if not res.get("ok", True):
            return str(res.get("warning") or "the settings were refused")
        actual = res.get("actual") or {}
        for key in ("bitrate", "data_bitrate") if settings.fd else ("bitrate",):
            want, runs = getattr(settings, key), actual.get(key)
            if runs and abs(runs - want) > want * RATE_TOLERANCE:
                return f"the adapter runs {runs} bit/s, not {want}"
        return ""

    def _step(self, settings: BusSettings, p: ScanParams) -> dict[str, Any]:
        res = self.apply_settings(settings)
        problem = self._not_taken(res, settings)
        frames = errors = 0
        ids: dict[int, int] = {}
        if not problem:
            self.sleep(p.settle_ms / 1000)
            self.rx.take(0)
        deadline = time.monotonic() + p.dwell_ms / 1000
        while not problem and not self.stopping():
            left = deadline - time.monotonic()
            if left <= 0:
                break
            for item in self.rx.take(min(left, 0.1), self._stop):
                if item[0] != "frames":
                    continue
                for f in item[1]:
                    if f.can_id & CAN_ERR_FLAG:
                        errors += 1
                    elif f.origin == ORIGIN_BUS and not f.flags & F_TX:
                        frames += 1
                        ids[f.can_id] = ids.get(f.can_id, 0) + 1
            if p.stop_at_first and frames >= p.min_frames:
                break
        link = self.hub.link()
        return {"bitrate": settings.bitrate,
                "data_bitrate": settings.data_bitrate if settings.fd else 0,
                "frames": frames, "errors": errors,
                "ids": [fmt_id(i) for i in sorted(ids)[:16]], "id_count": len(ids),
                "state": link.state, "tec": link.tec, "rec": link.rec,
                "applied": not problem, "warning": res.get("warning", "") or problem,
                "differs": bool(res.get("differs", False))}

    def summary(self) -> str:
        r = self.result_data
        steps = r.get("steps", [])
        if not steps:
            return ""
        top = r.get("best")
        refused = sum(1 for s in steps if not s["applied"])
        tried = len(steps) - refused
        parts = []
        if top and top.get("data_bitrate"):
            parts.append(_("Valid frames at {0} bit/s (data phase {1} bit/s).").format(
                top["bitrate"], top["data_bitrate"]))
        elif top:
            parts.append(_("Valid frames at {0} bit/s.").format(top["bitrate"]))
        elif tried:
            parts.append(ngettext("No valid frames at the {0} bit rate tried.",
                                  "No valid frames at any of the {0} bit rates tried.",
                                  tried).format(tried))
        if refused:
            parts.append(ngettext("{0} bit rate could not be set on the adapter.",
                                  "{0} bit rates could not be set on the adapter.",
                                  refused).format(refused))
        return " ".join(parts)
