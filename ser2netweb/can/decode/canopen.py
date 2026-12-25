"""CANopen (CiA 301) by the predefined connection set: what an 11-bit COB-ID is (function
code in bits 7..10, node id in 0..6), NMT commands, heartbeat / boot-up / node guarding,
EMCY, SYNC, TIME, PDOs by their default COB-IDs, and SDO: ``describe(frame)`` reads one
frame on its own; ``SdoTracker`` follows expedited, segmented and block transfers (both
directions of a node) and gives the transfers with their data or abort code."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any

from ..frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, Frame

FUNCTIONS = {0: "NMT", 1: "EMCY", 2: "TIME", 3: "TPDO1", 4: "RPDO1", 5: "TPDO2", 6: "RPDO2",
             7: "TPDO3", 8: "RPDO3", 9: "TPDO4", 10: "RPDO4", 11: "SDO tx", 12: "SDO rx",
             14: "NMT error control"}
NMT_COMMANDS = {0x01: "start remote node", 0x02: "stop remote node",
                0x80: "enter pre-operational", 0x81: "reset node", 0x82: "reset communication"}
NMT_STATES = {0x00: "boot-up", 0x04: "stopped", 0x05: "operational", 0x7F: "pre-operational"}
ERROR_REGISTER = ("generic", "current", "voltage", "temperature", "communication",
                  "device profile specific", "reserved", "manufacturer specific")
EMCY_CODES = {
    0x0000: "error reset or no error", 0x1000: "generic error", 0x2000: "current",
    0x2100: "current, device input side", 0x2200: "current inside the device",
    0x2300: "current, device output side", 0x3000: "voltage", 0x3100: "mains voltage",
    0x3200: "voltage inside the device", 0x3300: "output voltage", 0x4000: "temperature",
    0x4100: "ambient temperature", 0x4200: "device temperature", 0x5000: "device hardware",
    0x6000: "device software", 0x6100: "internal software", 0x6200: "user software",
    0x6300: "data set", 0x7000: "additional modules", 0x8000: "monitoring",
    0x8100: "communication", 0x8110: "CAN overrun (objects lost)",
    0x8120: "CAN in error passive mode", 0x8130: "life guard error or heartbeat error",
    0x8140: "recovered from bus off", 0x8150: "CAN-ID collision", 0x8200: "protocol error",
    0x8210: "PDO not processed due to length error", 0x8220: "PDO length exceeded",
    0x8230: "DAM MPDO not processed, destination object not available",
    0x8240: "unexpected SYNC data length", 0x8250: "RPDO timeout", 0x9000: "external error",
    0xF000: "additional functions", 0xFF00: "device specific",
}
SDO_ABORTS = {
    0x05030000: "Toggle bit not alternated",
    0x05040000: "SDO protocol timed out",
    0x05040001: "Client/server command specifier not valid or unknown",
    0x05040002: "Invalid block size (block mode only)",
    0x05040003: "Invalid sequence number (block mode only)",
    0x05040004: "CRC error (block mode only)",
    0x05040005: "Out of memory",
    0x06010000: "Unsupported access to an object",
    0x06010001: "Attempt to read a write only object",
    0x06010002: "Attempt to write a read only object",
    0x06020000: "Object does not exist in the object dictionary",
    0x06040041: "Object cannot be mapped to the PDO",
    0x06040042: "The number and length of the objects to be mapped would exceed PDO length",
    0x06040043: "General parameter incompatibility reason",
    0x06040047: "General internal incompatibility in the device",
    0x06060000: "Access failed due to a hardware error",
    0x06070010: "Data type does not match, length of service parameter does not match",
    0x06070012: "Data type does not match, length of service parameter too high",
    0x06070013: "Data type does not match, length of service parameter too low",
    0x06090011: "Sub-index does not exist",
    0x06090030: "Invalid value for parameter (download only)",
    0x06090031: "Value of parameter written too high (download only)",
    0x06090032: "Value of parameter written too low (download only)",
    0x06090036: "Maximum value is less than minimum value",
    0x060A0023: "Resource not available: SDO connection",
    0x08000000: "General error",
    0x08000020: "Data cannot be transferred or stored to the application",
    0x08000021: "Data cannot be transferred or stored to the application because of local control",
    0x08000022: "Data cannot be transferred or stored to the application because of the present device state",
    0x08000023: "Object dictionary dynamic generation fails or no object dictionary is present",
    0x08000024: "No data available",
}
_EPOCH_1984 = dt.datetime(1984, 1, 1, tzinfo=dt.timezone.utc)
_MS = 1_000_000


def split(cob_id: int) -> tuple[int, int]:
    """(function code, node id) of an 11-bit COB-ID."""
    return (cob_id >> 7) & 0xF, cob_id & 0x7F


def object_name(cob_id: int) -> str:
    """The object a COB-ID is by the predefined connection set: "TPDO1 node 5", "SYNC" ..."""
    cob_id &= 0x7FF
    if cob_id == 0x000:
        return "NMT"
    if cob_id == 0x080:
        return "SYNC"
    if cob_id == 0x100:
        return "TIME"
    if cob_id == 0x7E4:
        return "LSS slave response"
    if cob_id == 0x7E5:
        return "LSS master request"
    fn, node = split(cob_id)
    if node == 0 or fn not in FUNCTIONS or fn == 0 or fn == 2:
        return f"COB-ID 0x{cob_id:03X}"
    name = "heartbeat" if fn == 14 else FUNCTIONS[fn]
    return f"{name} node {node}"


def emcy_text(code: int) -> str:
    """The CiA 301 meaning of an emergency error code (by its class when not listed)."""
    for mask in (0xFFFF, 0xFFF0, 0xFF00, 0xF000):
        if code & mask in EMCY_CODES:
            return EMCY_CODES[code & mask]
    return f"error code 0x{code:04X}"


def abort_text(code: int) -> str:
    return SDO_ABORTS.get(code, f"abort code 0x{code:08X}")


def register_bits(register: int) -> list[str]:
    return [name for bit, name in enumerate(ERROR_REGISTER) if register & (1 << bit)]


def parse_time(data: bytes) -> dt.datetime:
    """The TIME object: ms after midnight (28 bits) and days since 1984-01-01, as UTC."""
    if len(data) < 6:
        raise ValueError("a TIME object has 6 bytes")
    ms = int.from_bytes(data[0:4], "little") & 0x0FFFFFFF
    days = int.from_bytes(data[4:6], "little")
    return _EPOCH_1984 + dt.timedelta(days=days, milliseconds=ms)


def sdo_frame(data: bytes, client: bool) -> dict[str, Any]:
    """One SDO frame on its own (client: COB-ID 0x600+node, else 0x580+node). Segments of
    a block transfer cannot be told from one frame: ``SdoTracker`` knows them."""
    if not data:
        return {"error": "empty SDO frame"}
    b0 = data[0]
    cs = b0 >> 5
    out: dict[str, Any] = {}
    idx = int.from_bytes(data[1:3], "little") if len(data) >= 3 else None
    sub = data[3] if len(data) >= 4 else None
    if cs == 4:
        code = int.from_bytes(data[4:8], "little") if len(data) >= 8 else 0
        return {"command": "abort", "index": idx, "subindex": sub, "abort_code": code,
                "abort_text": abort_text(code)}
    if client:
        names = {0: "download segment", 1: "initiate download", 2: "initiate upload",
                 3: "upload segment", 5: "block upload", 6: "block download"}
    else:
        names = {0: "upload segment", 1: "download segment response",
                 2: "initiate upload response", 3: "initiate download response",
                 5: "block download response", 6: "block upload response"}
    out["command"] = names.get(cs, f"command specifier {cs}")
    if (client and cs in (1, 2)) or (not client and cs in (2, 3)):
        out["index"], out["subindex"] = idx, sub
        if (client and cs == 1) or (not client and cs == 2):
            e, s, n = bool(b0 & 2), bool(b0 & 1), (b0 >> 2) & 3
            out["expedited"] = e
            if e:
                out["data"] = data[4:8 - n if s else 8].hex()
            elif s and len(data) >= 8:
                out["size"] = int.from_bytes(data[4:8], "little")
    elif (client and cs in (0,)) or (not client and cs == 0):
        n = (b0 >> 1) & 7
        out["toggle"] = (b0 >> 4) & 1
        out["last"] = bool(b0 & 1)
        out["data"] = data[1:8 - n].hex()
    elif (client and cs == 3) or (not client and cs == 1):
        out["toggle"] = (b0 >> 4) & 1
    elif cs in (5, 6):
        # (the object is named by the initiate frames only; an acknowledgement of a
        # sub-block has its last segment and the size of the next one there)
        if (b0 & 3 if cs == 5 else b0 & 1) == 0:
            out["index"], out["subindex"] = idx, sub
        elif cs == 5 and b0 & 3 == 2 and len(data) >= 3:
            out["ackseq"], out["blksize"] = data[1], data[2]
        out["subcommand"] = b0 & 3
    return out


def describe(frame: Frame) -> dict[str, Any]:
    """What one frame is under the predefined connection set (JSON-ready); {} for a
    29-bit, remote or error frame."""
    if frame.can_id & (CAN_EFF_FLAG | CAN_ERR_FLAG):
        return {}
    cob = frame.can_id & 0x7FF
    fn, node = split(cob)
    data = frame.data
    out: dict[str, Any] = {"cob_id": cob, "object": object_name(cob), "node": node}
    if frame.can_id & CAN_RTR_FLAG:
        out["remote"] = True
        if fn == 14:
            out["kind"] = "node guarding request"
        return out
    if cob == 0x000:
        out["kind"] = "nmt"
        if len(data) >= 2:
            out["command"] = NMT_COMMANDS.get(data[0], f"command 0x{data[0]:02X}")
            out["target"] = data[1]      # 0: every node
    elif cob == 0x080:
        out["kind"] = "sync"
        if data:
            out["counter"] = data[0]
    elif cob == 0x100:
        out["kind"] = "time"
        try:
            out["time"] = parse_time(data).isoformat()
        except ValueError as e:
            out["error"] = str(e)
    elif fn == 1 and node:
        out["kind"] = "emcy"
        if len(data) >= 3:
            code = int.from_bytes(data[0:2], "little")
            out.update(error_code=code, text=emcy_text(code), register=data[2],
                       register_bits=register_bits(data[2]), vendor=data[3:8].hex())
    elif fn == 14 and node:
        out["kind"] = "heartbeat"
        if data:
            state = data[0] & 0x7F
            out["state"] = NMT_STATES.get(state, f"state 0x{state:02X}")
            out["toggle"] = data[0] >> 7      # node guarding answers toggle bit 7
            out["boot_up"] = data[0] == 0
    elif fn in (11, 12) and node:
        out["kind"] = "sdo"
        out["sdo"] = sdo_frame(data, client=fn == 12)
    elif 3 <= fn <= 10 and node:
        out["kind"] = "pdo"
        out["pdo"] = FUNCTIONS[fn]
    elif cob in (0x7E4, 0x7E5):
        out["kind"] = "lss"
    return out


@dataclass
class SdoTransfer:
    node: int
    index: int
    subindex: int
    direction: str            # "download" (client to server) | "upload"
    mode: str                 # "expedited" | "segmented" | "block"
    start_ns: int
    end_ns: int
    data: bytes = b""
    size: int | None = None   # the size the initiate frame indicated
    complete: bool = False
    abort_code: int | None = None
    abort_text: str = ""
    aborted_by: str = ""      # "client" | "server"
    error: str = ""           # "" | "abort" | "toggle" | "sequence" | "timeout" | "crc" | "interrupted" | "protocol"
    crc: int | None = None    # block transfers with CRC: the CRC the end frame gave
    crc_ok: bool | None = None


def crc16_ccitt(data: bytes) -> int:
    """CRC-16-CCITT (polynomial 0x1021, start 0), as SDO block transfers use."""
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
        crc &= 0xFFFF
    return crc


@dataclass
class _Sdo:
    t: SdoTransfer
    buf: bytearray = field(default_factory=bytearray)
    toggle: int = 0
    state: str = ""          # "init" | "seg" | "block-init" | "block" | "block-end" | "block-start"
    seq: int = 0             # the last block segment number
    blksize: int = 127       # segments per sub-block, as the receiver last asked
    last_seen: bool = False  # the block segment with "no more segments" came
    crc_used: bool = False
    last_n: int = 0          # unused bytes in the last block segment (from the end frame)


class SdoTracker:
    """Follows the SDO transfers of every node (client COB-ID 0x600+node, server
    0x580+node). ``feed(frame)`` returns the transfers that ended; one that gets no
    answer within `timeout_ms` (frame time) ends as "timeout"."""

    def __init__(self, *, timeout_ms: int = 1000, max_size: int = 1 << 20) -> None:
        self.timeout = timeout_ms * _MS
        self.max_size = max_size
        self._open: dict[int, _Sdo] = {}
        self._last: dict[int, int] = {}

    def expire(self, now_ns: int) -> list[SdoTransfer]:
        out = []
        for node in list(self._open):
            if now_ns - self._last.get(node, now_ns) > self.timeout:
                out.append(self._end(node, "timeout"))
        return out

    def _end(self, node: int, error: str = "") -> SdoTransfer:
        s = self._open.pop(node)
        t = s.t
        t.complete = not error
        t.error = error
        if t.mode != "expedited":
            data = bytes(s.buf)
            if t.complete and t.size is not None:
                data = data[:t.size]
            t.data = data
        return t

    def feed(self, frame: Frame) -> list[SdoTransfer]:
        out = self.expire(frame.ts)
        if frame.can_id & (CAN_EFF_FLAG | CAN_ERR_FLAG | CAN_RTR_FLAG):
            return out
        cob = frame.can_id & 0x7FF
        fn, node = split(cob)
        if fn not in (11, 12) or not node or not frame.data:
            return out
        client = fn == 12
        self._last[node] = frame.ts
        d = frame.data.ljust(8, b"\x00")
        s = self._open.get(node)
        ts = frame.ts
        # segments of a block transfer have no command specifier; they are numbered from 1,
        # so 0x80 is the sender's abort
        if s is not None and s.state == "block" and d[0] != 0x80 \
                and (client == (s.t.direction == "download")):
            return out + self._block_segment(node, s, d, ts)
        cs = d[0] >> 5
        idx, sub = int.from_bytes(d[1:3], "little"), d[3]
        if cs == 4:
            if s is None:
                t = SdoTransfer(node, idx, sub, "", "", ts, ts)
                self._open[node] = s = _Sdo(t)
            s.t.end_ns = ts
            code = int.from_bytes(d[4:8], "little")
            s.t.abort_code, s.t.abort_text = code, abort_text(code)
            s.t.aborted_by = "client" if client else "server"
            out.append(self._end(node, "abort"))
            return out
        if client:
            out += self._client(node, s, cs, d, idx, sub, ts)
        elif s is not None:
            out += self._server(node, s, cs, d, ts)
        return out

    def _start(self, node: int, s: _Sdo | None, t: SdoTransfer, state: str) -> tuple[list[SdoTransfer], _Sdo]:
        out = []
        if s is not None:
            out.append(self._end(node, "interrupted"))
        ns = _Sdo(t, state=state)
        self._open[node] = ns
        return out, ns

    def _client(self, node: int, s: _Sdo | None, cs: int, d: bytes, idx: int, sub: int,
                ts: int) -> list[SdoTransfer]:
        b0 = d[0]
        if cs == 1:                                   # initiate download
            e, sz, n = bool(b0 & 2), bool(b0 & 1), (b0 >> 2) & 3
            t = SdoTransfer(node, idx, sub, "download", "expedited" if e else "segmented", ts, ts)
            out, ns = self._start(node, s, t, "init")
            if e:
                t.data = bytes(d[4:8 - n if sz else 8])
                t.size = len(t.data) if sz else None
            elif sz:
                t.size = int.from_bytes(d[4:8], "little")
            return out
        if cs == 2:                                   # initiate upload
            t = SdoTransfer(node, idx, sub, "upload", "segmented", ts, ts)
            out, _ns = self._start(node, s, t, "init")
            return out
        if cs == 6 and not b0 & 1:                    # block download initiate
            t = SdoTransfer(node, idx, sub, "download", "block", ts, ts)
            out, ns = self._start(node, s, t, "block-init")
            ns.crc_used = bool(b0 & 4)
            if b0 & 2:
                t.size = int.from_bytes(d[4:8], "little")
            return out
        if cs == 5 and b0 & 3 == 0:                   # block upload initiate
            t = SdoTransfer(node, idx, sub, "upload", "block", ts, ts)
            out, ns = self._start(node, s, t, "block-init")
            ns.crc_used = bool(b0 & 4)
            ns.blksize = d[4] or 127
            return out
        if s is None:
            return []
        t = s.t
        t.end_ns = ts
        if cs == 0 and t.direction == "download" and s.state == "seg":   # download segment
            if (b0 >> 4) & 1 != s.toggle:
                return [self._end(node, "toggle")]
            n = (b0 >> 1) & 7
            s.buf += d[1:8 - n]
            if len(s.buf) > self.max_size:
                return [self._end(node, "too-long")]
            s.state = "seg-last" if b0 & 1 else "seg-wait"
            return []
        if cs == 3 and t.direction == "upload" and s.state == "seg":     # upload segment request
            if (b0 >> 4) & 1 != s.toggle:
                return [self._end(node, "toggle")]
            s.state = "seg-wait"
            return []
        if cs == 6 and b0 & 1 and t.direction == "download" and s.state == "block-end":
            s.last_n = (b0 >> 2) & 7
            if s.crc_used:
                t.crc = int.from_bytes(d[1:3], "little")
            s.state = "block-end-wait"
            return []
        if cs == 5 and t.direction == "upload":
            sub_cmd = b0 & 3
            if sub_cmd == 3 and s.state == "block-start":                # start upload
                s.state, s.seq = "block", 0
            elif sub_cmd == 2 and s.state in ("block", "block-ack"):      # ack of a sub-block
                return self._ack(node, s, d[1], d[2])
            elif sub_cmd == 1 and s.state == "block-end-wait":            # end response
                return [self._finish_block(node, s)]
        return []

    def _server(self, node: int, s: _Sdo, cs: int, d: bytes, ts: int) -> list[SdoTransfer]:
        t = s.t
        t.end_ns = ts
        b0 = d[0]
        if cs == 3 and t.direction == "download" and s.state == "init":   # initiate download response
            if t.mode == "expedited":
                return [self._end(node)]
            s.state, s.toggle = "seg", 0
            return []
        if cs == 2 and t.direction == "upload" and s.state in ("init", "block-init"):  # initiate upload response
            e, sz, n = bool(b0 & 2), bool(b0 & 1), (b0 >> 2) & 3
            t.mode = "expedited" if e else "segmented"
            if e:
                t.data = bytes(d[4:8 - n if sz else 8])
                t.size = len(t.data) if sz else None
                return [self._end(node)]
            if sz:
                t.size = int.from_bytes(d[4:8], "little")
            s.state, s.toggle = "seg", 0
            return []
        if cs == 1 and t.direction == "download" and s.state in ("seg-wait", "seg-last"):  # segment response
            if (b0 >> 4) & 1 != s.toggle:
                return [self._end(node, "toggle")]
            if s.state == "seg-last":
                return [self._end(node)]
            s.state, s.toggle = "seg", s.toggle ^ 1
            return []
        if cs == 0 and t.direction == "upload" and s.state == "seg-wait":   # upload segment
            if (b0 >> 4) & 1 != s.toggle:
                return [self._end(node, "toggle")]
            n = (b0 >> 1) & 7
            s.buf += d[1:8 - n]
            if len(s.buf) > self.max_size:
                return [self._end(node, "too-long")]
            if b0 & 1:
                return [self._end(node)]
            s.state, s.toggle = "seg", s.toggle ^ 1
            return []
        if cs == 5 and t.direction == "download":                        # block download response
            sub_cmd = b0 & 3
            if sub_cmd == 0 and s.state == "block-init":
                s.state, s.seq = "block", 0
                s.blksize = d[4] or 127
            elif sub_cmd == 2 and s.state in ("block", "block-ack"):
                return self._ack(node, s, d[1], d[2])
            elif sub_cmd == 1 and s.state == "block-end-wait":
                return [self._finish_block(node, s)]
            return []
        if cs == 6 and t.direction == "upload":                           # block upload response
            if b0 & 1 == 0 and s.state == "block-init":
                s.crc_used = s.crc_used and bool(b0 & 4)
                if b0 & 2:
                    t.size = int.from_bytes(d[4:8], "little")
                s.state = "block-start"
            elif b0 & 1 and s.state == "block-end":
                s.last_n = (b0 >> 2) & 7
                if s.crc_used:
                    t.crc = int.from_bytes(d[1:3], "little")
                s.state = "block-end-wait"
            return []
        return []

    def _block_segment(self, node: int, s: _Sdo, d: bytes, ts: int) -> list[SdoTransfer]:
        s.t.end_ns = ts
        seq = d[0] & 0x7F
        if seq != s.seq + 1:
            return [self._end(node, "sequence")]
        s.seq = seq
        s.buf += d[1:8]
        if len(s.buf) > self.max_size + 7:
            return [self._end(node, "too-long")]
        if d[0] & 0x80:
            s.last_seen = True
        if s.last_seen or seq >= s.blksize:
            s.state = "block-ack"
        return []

    def _ack(self, node: int, s: _Sdo, ackseq: int, blksize: int) -> list[SdoTransfer]:
        """The receiver confirmed a sub-block up to `ackseq`: what came after it is sent
        again, so it is dropped here."""
        if ackseq > s.seq:
            return [self._end(node, "sequence")]
        if ackseq < s.seq:
            del s.buf[len(s.buf) - (s.seq - ackseq) * 7:]
            s.last_seen = False
        s.blksize = blksize or 127
        s.state, s.seq = ("block-end" if s.last_seen else "block"), 0
        return []

    def _finish_block(self, node: int, s: _Sdo) -> SdoTransfer:
        if s.last_n:
            del s.buf[-s.last_n:]
        if s.crc_used and s.t.crc is not None:
            s.t.crc_ok = crc16_ccitt(bytes(s.buf)) == s.t.crc
        t = self._end(node, "crc" if s.t.crc_ok is False else "")
        return t
