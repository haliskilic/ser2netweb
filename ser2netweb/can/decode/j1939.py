"""SAE J1939 (J1939-21 data link, J1939-81 address claim, J1939-73 DM1).

A 29-bit identifier holds priority (3 bits), the extended data page and data page, the PDU
format PF and PDU specific PS, and the source address SA. PF < 240 (PDU1): PS is the
destination address and the PGN has PS = 0; PF >= 240 (PDU2): broadcast, PS belongs to the
PGN. ``J1939Decoder`` reassembles the transport protocol (TP.CM RTS / CTS / EoMA / BAM /
Abort with TP.DT, up to 1785 bytes) and passes single frames through; time-outs (T1..T4)
are judged by the frames' own time stamps."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, Frame

PGN_ACK = 0xE800
PGN_REQUEST = 0xEA00
PGN_TP_DT = 0xEB00
PGN_TP_CM = 0xEC00
PGN_ADDRESS_CLAIMED = 0xEE00
PGN_COMMANDED_ADDRESS = 0xFED8
PGN_DM1 = 0xFECA
PGN_DM2 = 0xFECB
GLOBAL = 0xFF
NULL_ADDRESS = 0xFE
TP_MAX = 1785

PGN_NAMES = {
    0xE800: "Acknowledgment", 0xEA00: "Request", 0xEB00: "TP.DT (transport data)",
    0xEC00: "TP.CM (transport connection management)", 0xEE00: "Address Claimed",
    0xFED8: "Commanded Address", 0xFECA: "DM1 Active Diagnostic Trouble Codes",
    0xFECB: "DM2 Previously Active Diagnostic Trouble Codes", 0xFECC: "DM3 Diagnostic Data Clear",
    0xFED3: "DM11 Diagnostic Data Clear/Reset for Active DTCs",
    0xF004: "EEC1 Electronic Engine Controller 1", 0xF003: "EEC2 Electronic Engine Controller 2",
    0xF002: "ETC1 Electronic Transmission Controller 1", 0xF001: "EBC1 Electronic Brake Controller 1",
    0xFEEE: "ET1 Engine Temperature 1", 0xFEEF: "EFL/P1 Engine Fluid Level/Pressure 1",
    0xFEF1: "CCVS1 Cruise Control/Vehicle Speed 1", 0xFEF2: "LFE1 Fuel Economy (Liquid)",
    0xFEF5: "AMB Ambient Conditions", 0xFEF6: "IC1 Inlet/Exhaust Conditions 1",
    0xFEF7: "VEP1 Vehicle Electrical Power 1", 0xFEE5: "HOURS Engine Hours, Revolutions",
    0xFEE0: "VD Vehicle Distance", 0xFEE9: "LFC1 Fuel Consumption (Liquid) 1",
    0xFEEB: "CI Component Identification", 0xFEEC: "VI Vehicle Identification",
    0xFEDA: "SOFT Software Identification", 0xFE6C: "TCO1 Tachograph",
    0xFEFC: "DD1 Dash Display 1", 0xFEC1: "VDHR High Resolution Vehicle Distance",
    0x00000: "TSC1 Torque/Speed Control 1",
}
TP_RTS, TP_CTS, TP_EOMA, TP_BAM, TP_ABORT = 16, 17, 19, 32, 255
ABORT_REASONS = {
    1: "already in one or more connection managed sessions and cannot support another",
    2: "system resources were needed for another task",
    3: "a timeout occurred",
    4: "CTS messages received when data transfer is in progress",
    5: "maximum retransmit request limit reached",
    6: "unexpected data transfer packet",
    7: "bad sequence number",
    8: "duplicate sequence number",
    9: "total message size is greater than 1785 bytes",
}
INDUSTRY_GROUPS = {0: "global", 1: "on-highway", 2: "agricultural and forestry",
                   3: "construction", 4: "marine", 5: "industrial, process control, stationary"}
LAMP = {0: "off", 1: "on", 2: "error", 3: "not available"}
_MS = 1_000_000


@dataclass(frozen=True)
class J1939Id:
    priority: int
    pgn: int
    sa: int        # source address
    da: int        # destination address (GLOBAL for PDU2)
    pf: int
    ps: int
    edp: int
    dp: int

    @property
    def pdu1(self) -> bool:
        return self.pf < 240


def split(can_id: int) -> J1939Id:
    """The parts of a 29-bit identifier (with or without CAN_EFF_FLAG)."""
    raw = can_id & CAN_EFF_MASK
    priority = (raw >> 26) & 0x7
    edp, dp = (raw >> 25) & 1, (raw >> 24) & 1
    pf, ps, sa = (raw >> 16) & 0xFF, (raw >> 8) & 0xFF, raw & 0xFF
    page = (edp << 17) | (dp << 16)
    if pf < 240:
        return J1939Id(priority, page | (pf << 8), sa, ps, pf, ps, edp, dp)
    return J1939Id(priority, page | (pf << 8) | ps, sa, GLOBAL, pf, ps, edp, dp)


def make_id(pgn: int, sa: int, da: int = GLOBAL, priority: int = 6) -> int:
    """The identifier (with CAN_EFF_FLAG) of a PGN from `sa` (to `da` for a PDU1 PGN)."""
    pf = (pgn >> 8) & 0xFF
    ps = da if pf < 240 else pgn & 0xFF
    raw = ((priority & 7) << 26) | ((pgn >> 16) & 3) << 24 | pf << 16 | (ps & 0xFF) << 8 | (sa & 0xFF)
    return raw | CAN_EFF_FLAG


def pgn_name(pgn: int) -> str:
    if pgn in PGN_NAMES:
        return PGN_NAMES[pgn]
    if 0xFF00 <= pgn <= 0xFFFF:
        return "Proprietary B"
    if pgn == 0xEF00:
        return "Proprietary A"
    if pgn == 0x1EF00:
        return "Proprietary A2"
    return f"PGN {pgn}"


@dataclass(frozen=True)
class Name:
    """The 64-bit NAME of an address claim (J1939-81)."""
    raw: int
    identity: int
    manufacturer: int
    ecu_instance: int
    function_instance: int
    function: int
    vehicle_system: int
    vehicle_system_instance: int
    industry_group: int
    arbitrary_address_capable: bool

    @property
    def industry_group_name(self) -> str:
        return INDUSTRY_GROUPS.get(self.industry_group, "reserved")


def parse_name(data: bytes) -> Name:
    """The NAME in the 8 data bytes of an address claim; ValueError when shorter."""
    if len(data) < 8:
        raise ValueError("a NAME has 8 bytes")
    v = int.from_bytes(data[:8], "little")
    return Name(v, v & 0x1FFFFF, (v >> 21) & 0x7FF, (v >> 32) & 0x7, (v >> 35) & 0x1F,
                (v >> 40) & 0xFF, (v >> 49) & 0x7F, (v >> 56) & 0xF, (v >> 60) & 0x7, bool(v >> 63))


def parse_request(data: bytes) -> int:
    """The PGN a Request (PGN 59904) asks for."""
    if len(data) < 3:
        raise ValueError("a request has 3 bytes")
    return int.from_bytes(data[:3], "little")


@dataclass(frozen=True)
class TpControl:
    """A TP.CM message."""
    kind: str               # "RTS" | "CTS" | "EoMA" | "BAM" | "Abort" | "control 0x.."
    control: int
    pgn: int                # the PGN being transported
    size: int = 0           # RTS, EoMA, BAM: bytes
    packets: int = 0        # RTS, EoMA, BAM: packets; CTS: packets that may be sent
    max_packets: int = 0    # RTS: per CTS (255: no limit)
    next_packet: int = 0    # CTS
    reason: int = 0         # Abort
    reason_text: str = ""


def parse_tp_cm(data: bytes) -> TpControl:
    if len(data) < 8:
        raise ValueError("a TP.CM message has 8 bytes")
    c = data[0]
    pgn = int.from_bytes(data[5:8], "little")
    size = int.from_bytes(data[1:3], "little")
    if c == TP_RTS:
        return TpControl("RTS", c, pgn, size, data[3], data[4])
    if c == TP_CTS:
        return TpControl("CTS", c, pgn, packets=data[1], next_packet=data[2])
    if c == TP_EOMA:
        return TpControl("EoMA", c, pgn, size, data[3])
    if c == TP_BAM:
        return TpControl("BAM", c, pgn, size, data[3])
    if c == TP_ABORT:
        return TpControl("Abort", c, pgn, reason=data[1],
                         reason_text=ABORT_REASONS.get(data[1], f"reason {data[1]}"))
    return TpControl(f"control 0x{c:02X}", c, pgn)


@dataclass(frozen=True)
class Dtc:
    spn: int       # suspect parameter number (19 bits)
    fmi: int       # failure mode identifier (5 bits)
    oc: int        # occurrence count (7 bits; 127: not available)
    cm: int        # SPN conversion method bit (1: an old layout, read as version 4)


@dataclass(frozen=True)
class Dm1:
    mil: int       # malfunction indicator lamp: 0 off, 1 on, 2 error, 3 not available
    red_stop: int
    amber_warning: int
    protect: int
    flash: int     # the flash bits (byte 2) as they are
    dtcs: tuple[Dtc, ...]


def parse_dtc(b: bytes) -> Dtc:
    spn = b[0] | (b[1] << 8) | ((b[2] >> 5) << 16)
    return Dtc(spn, b[2] & 0x1F, b[3] & 0x7F, b[3] >> 7)


def parse_dm1(data: bytes) -> Dm1:
    """DM1 (also DM2: the same layout). A DM1 without active codes has one code of all
    zeros (or all ones), which is left out."""
    if len(data) < 2:
        raise ValueError("a DM1 has at least 2 bytes")
    lamps = data[0]
    dtcs = []
    for i in range(2, len(data) - 3, 4):
        d = parse_dtc(data[i:i + 4])
        if (d.spn, d.fmi) in ((0, 0), (0x7FFFF, 0x1F)):
            continue
        dtcs.append(d)
    return Dm1((lamps >> 6) & 3, (lamps >> 4) & 3, (lamps >> 2) & 3, lamps & 3, data[1], tuple(dtcs))


@dataclass
class J1939Message:
    pgn: int
    sa: int
    da: int
    priority: int
    data: bytes
    start_ns: int
    end_ns: int
    transport: str = ""        # "" (one frame) | "BAM" | "RTS/CTS"
    packets: int = 1
    complete: bool = True
    error: str = ""            # "" | "timeout" | "aborted: ..." | "sequence" | "too-long"

    @property
    def name(self) -> str:
        return pgn_name(self.pgn)


def describe(frame: Frame) -> dict[str, Any]:
    """What one frame says on its own (JSON-ready): the identifier's parts, the PGN's name
    and, for the PGNs this module knows, their content."""
    if not frame.can_id & CAN_EFF_FLAG or frame.can_id & (CAN_ERR_FLAG | CAN_RTR_FLAG):
        return {}
    j = split(frame.can_id)
    out: dict[str, Any] = {"priority": j.priority, "pgn": j.pgn, "name": pgn_name(j.pgn),
                           "sa": j.sa, "da": j.da}
    data = frame.data
    try:
        if j.pgn == PGN_ADDRESS_CLAIMED:
            n = parse_name(data)
            out["claim"] = {"name": f"{n.raw:016X}", "identity": n.identity,
                            "manufacturer": n.manufacturer, "function": n.function,
                            "function_instance": n.function_instance, "ecu_instance": n.ecu_instance,
                            "vehicle_system": n.vehicle_system,
                            "vehicle_system_instance": n.vehicle_system_instance,
                            "industry_group": n.industry_group,
                            "arbitrary_address_capable": n.arbitrary_address_capable,
                            "cannot_claim": j.sa == NULL_ADDRESS}
        elif j.pgn == PGN_REQUEST:
            pgn = parse_request(data)
            out["request"] = {"pgn": pgn, "name": pgn_name(pgn)}
        elif j.pgn == PGN_TP_CM:
            cm = parse_tp_cm(data)
            out["tp_cm"] = {"kind": cm.kind, "pgn": cm.pgn, "name": pgn_name(cm.pgn), "size": cm.size,
                            "packets": cm.packets, "max_packets": cm.max_packets,
                            "next_packet": cm.next_packet, "reason": cm.reason,
                            "reason_text": cm.reason_text}
        elif j.pgn == PGN_TP_DT and data:
            out["tp_dt"] = {"sequence": data[0], "data": data[1:8].hex()}
        elif j.pgn == PGN_ACK and len(data) >= 8:
            out["ack"] = {"control": data[0], "group_function": data[1], "address": data[4],
                          "pgn": int.from_bytes(data[5:8], "little")}
        elif j.pgn in (PGN_DM1, PGN_DM2):
            dm = parse_dm1(data)
            out["dm1"] = _dm1_dict(dm)
    except ValueError as e:
        out["error"] = str(e)
    return out


def _dm1_dict(dm: Dm1) -> dict[str, Any]:
    return {"mil": LAMP[dm.mil], "red_stop": LAMP[dm.red_stop],
            "amber_warning": LAMP[dm.amber_warning], "protect": LAMP[dm.protect],
            "dtcs": [{"spn": d.spn, "fmi": d.fmi, "oc": d.oc, "cm": d.cm} for d in dm.dtcs]}


@dataclass
class _Session:
    msg: J1939Message
    size: int
    packets: int
    buf: bytearray = field(default_factory=bytearray)
    next_seq: int = 1
    cts_left: int = 0             # packets the last CTS allowed that have not come
    waiting: str = ""             # "cts" | "dt" | "hold"
    since: int = 0


class J1939Decoder:
    """Messages of a J1939 bus: every frame that is not TP.CM / TP.DT as it is, and the
    messages the transport protocol carries once complete (or broken). Time-outs
    (J1939-21): T1 750 ms between data packets, T2 1250 ms after a CTS, T3 1250 ms for the
    CTS / EoMA, T4 1050 ms after a CTS that holds the connection open."""

    def __init__(self, *, t1_ms: int = 750, t2_ms: int = 1250, t3_ms: int = 1250,
                 t4_ms: int = 1050, max_sessions: int = 256) -> None:
        self.t1, self.t2, self.t3, self.t4 = t1_ms * _MS, t2_ms * _MS, t3_ms * _MS, t4_ms * _MS
        self.max_sessions = max_sessions
        self._sessions: dict[tuple[int, int], _Session] = {}   # (originator, destination)
        self.ignored = 0

    def feed(self, frame: Frame) -> list[J1939Message]:
        out = self.expire(frame.ts)
        if not frame.can_id & CAN_EFF_FLAG or frame.can_id & (CAN_ERR_FLAG | CAN_RTR_FLAG):
            return out
        j = split(frame.can_id)
        if j.pgn == PGN_TP_CM:
            out += self._control(j, frame)
        elif j.pgn == PGN_TP_DT:
            out += self._data(j, frame)
        else:
            out.append(J1939Message(j.pgn, j.sa, j.da, j.priority, frame.data, frame.ts, frame.ts))
        return out

    def expire(self, now_ns: int) -> list[J1939Message]:
        out = []
        limits = {"cts": self.t3, "dt": self.t2, "hold": self.t4}
        for key, s in list(self._sessions.items()):
            limit = self.t1 if s.waiting == "dt" and s.next_seq > 1 else limits.get(s.waiting, self.t1)
            if now_ns - s.since > limit:
                out.append(self._end(key, "timeout"))
        return out

    def _end(self, key: tuple[int, int], error: str = "") -> J1939Message:
        s = self._sessions.pop(key)
        s.msg.data = bytes(s.buf[:s.size])
        s.msg.complete = not error
        s.msg.error = error
        return s.msg

    def _control(self, j: J1939Id, frame: Frame) -> list[J1939Message]:
        out: list[J1939Message] = []
        try:
            cm = parse_tp_cm(frame.data)
        except ValueError:
            self.ignored += 1
            return out
        ts = frame.ts
        if cm.kind in ("RTS", "BAM"):
            key = (j.sa, GLOBAL if cm.kind == "BAM" else j.da)
            if key in self._sessions:
                out.append(self._end(key, "interrupted"))
            if len(self._sessions) >= self.max_sessions:
                self.ignored += 1
                return out
            da = GLOBAL if cm.kind == "BAM" else j.da
            msg = J1939Message(cm.pgn, j.sa, da, j.priority, b"", ts, ts,
                               transport=cm.kind if cm.kind == "BAM" else "RTS/CTS",
                               packets=cm.packets)
            if cm.size > TP_MAX or cm.packets * 7 < cm.size:
                msg.complete, msg.error = False, "too-long" if cm.size > TP_MAX else "bad size"
                out.append(msg)
                return out
            self._sessions[key] = _Session(msg, cm.size, cm.packets,
                                           waiting="dt" if cm.kind == "BAM" else "cts", since=ts)
        elif cm.kind == "CTS":
            key = (j.da, j.sa)            # sent by the receiver to the originator
            s = self._sessions.get(key)
            if s is None:
                self.ignored += 1
                return out
            if cm.packets == 0:
                s.waiting, s.since = "hold", ts
            else:
                s.cts_left = cm.packets
                if 0 < cm.next_packet < s.next_seq:    # (packets asked for again)
                    del s.buf[(cm.next_packet - 1) * 7:]
                s.next_seq = cm.next_packet or s.next_seq
                s.waiting, s.since = "dt", ts
        elif cm.kind == "EoMA":
            key = (j.da, j.sa)
            s = self._sessions.get(key)
            if s is None:
                self.ignored += 1
                return out
            s.msg.end_ns = ts
            out.append(self._end(key, "" if len(s.buf) >= s.size else "acknowledged short"))
        elif cm.kind == "Abort":
            for key in ((j.sa, j.da), (j.da, j.sa)):
                if key in self._sessions:
                    s = self._sessions[key]
                    s.msg.end_ns = ts
                    out.append(self._end(key, f"aborted: {cm.reason_text}"))
        return out

    def _data(self, j: J1939Id, frame: Frame) -> list[J1939Message]:
        key = (j.sa, j.da)
        s = self._sessions.get(key)
        data = frame.data
        if s is None or not data or s.waiting != "dt":
            self.ignored += 1
            return []
        seq = data[0]
        if seq != s.next_seq:
            s.msg.end_ns = frame.ts
            return [self._end(key, "sequence")]
        s.buf += data[1:8]
        s.next_seq += 1
        s.msg.end_ns = frame.ts
        s.since = frame.ts
        if s.msg.transport == "RTS/CTS":
            s.cts_left -= 1
            if len(s.buf) >= s.size:      # every byte came: the EoMA that follows adds nothing
                return [self._end(key)]
            if s.cts_left <= 0:
                s.waiting = "cts"
            return []
        if len(s.buf) >= s.size or s.next_seq > s.packets:
            return [self._end(key, "" if len(s.buf) >= s.size else "short")]
        return []
