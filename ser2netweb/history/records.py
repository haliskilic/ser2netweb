"""The records of a line's traffic history and how a block of them is encoded.

A record is (type, ts, sid, payload): its type (the constants below), its wall-clock time
in ns since the epoch (time.time_ns() when it was handed over; a CAN frame's own receive
time), the session it belongs to (0: the device side, the serial port or the CAN bus
itself) and its payload. Inside a block each record is

    type u8 | ts - block.first_ts (varint) | sid (varint) | len (varint) | payload

where block.first_ts is the smallest ts in the block (the block header has it), so the
deltas are never negative even when the wall clock was stepped back within the block.
Varints are unsigned LEB128.

Payloads:
  TO_DEVICE, FROM_DEVICE   the bytes as they went to / came from the device
  PAIR                     tag u8 (0: A>B, 1: B>A) | the bytes (a serial<->serial bridge)
  CAN_RX                   can_id u32 LE | flags u8 | data
  CAN_TX                   result u8 (CAN_RESULTS) | can_id u32 LE | flags u8 | data
  everything else          compact JSON (an object), UTF-8

can_id carries the SocketCAN flag bits (CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG); flags is
the low byte of can.frame.Frame.flags (F_FD 0x01, F_BRS 0x02, F_ESI 0x04, F_TX 0x08, the
raw DLC of a classic frame in bits 4-7).

A META record (JSON) belongs to the data record right after it in the same block (the
writer never splits the two): the Modbus gateway's unit id and transaction id of a reply
that went to one requester, for example. Readers merge it into that record (Event.meta)
and do not list it on its own.
"""
from __future__ import annotations

import json
import struct
from typing import Any, Iterable, Optional

# record types (u8)
SESSION_OPEN = 1
SESSION_CLOSE = 2
TO_DEVICE = 3
FROM_DEVICE = 4
META = 5
PAIR = 6
CAN_RX = 7
CAN_TX = 8
LINE_EVENT = 9
GAP = 10
CLOCK = 11
SNAPSHOT = 12
MARK = 13

NAMES = {SESSION_OPEN: "session_open", SESSION_CLOSE: "session_close",
         TO_DEVICE: "to_device", FROM_DEVICE: "from_device", META: "meta", PAIR: "pair",
         CAN_RX: "can_rx", CAN_TX: "can_tx", LINE_EVENT: "line_event", GAP: "gap",
         CLOCK: "clock", SNAPSHOT: "snapshot", MARK: "mark"}
TYPES = {name: number for number, name in NAMES.items()}

DATA_TYPES = frozenset({TO_DEVICE, FROM_DEVICE, PAIR, CAN_RX, CAN_TX})
CAN_TYPES = frozenset({CAN_RX, CAN_TX})
JSON_TYPES = frozenset({SESSION_OPEN, SESSION_CLOSE, META, LINE_EVENT, GAP, CLOCK, SNAPSHOT,
                        MARK})

CAN_RESULTS = ("ok", "refused", "expired", "failed")
PAIR_TAGS = ("A>B", "B>A")
# Event.direction of each data record ("to": towards the device, "from": from it)
DIRECTIONS = ("to", "from", "A>B", "B>A")

_CAN = struct.Struct("<IB")
_CAN_TX = struct.Struct("<BIB")


class FormatError(ValueError):
    """Bytes that are not what the history format says (a damaged block)."""


# ---------------------------------------------------------------------------- varints
def put_uvarint(out: bytearray, n: int) -> None:
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)


def get_uvarint(buf: bytes, i: int) -> tuple[int, int]:
    """(value, index after it). Raises IndexError past the end."""
    b = buf[i]
    if b < 0x80:
        return b, i + 1
    n, shift = b & 0x7F, 7
    while True:
        i += 1
        b = buf[i]
        n |= (b & 0x7F) << shift
        if b < 0x80:
            return n, i + 1
        shift += 7


# ---------------------------------------------------------------------------- payloads
def json_payload(attrs: dict[str, Any]) -> bytes:
    return json.dumps(attrs, separators=(",", ":"), ensure_ascii=False,
                      default=str).encode("utf-8")


def can_payload(can_id: int, flags: int, data: bytes) -> bytes:
    return _CAN.pack(can_id & 0xFFFFFFFF, flags & 0xFF) + bytes(data)


def can_tx_payload(result: str, can_id: int, flags: int, data: bytes) -> bytes:
    code = CAN_RESULTS.index(result) if result in CAN_RESULTS else CAN_RESULTS.index("failed")
    return _CAN_TX.pack(code, can_id & 0xFFFFFFFF, flags & 0xFF) + bytes(data)


def pair_payload(tag: str, data: bytes) -> bytes:
    return bytes((PAIR_TAGS.index(tag),)) + bytes(data)


# ---------------------------------------------------------------------------- blocks
Record = tuple  # (type, ts, sid, payload)


def encode_records(records: Iterable[Record], base: int) -> bytes:
    """The records of a block, each ts a delta from `base` (the smallest ts among them)."""
    out = bytearray()
    put = put_uvarint
    for rtype, ts, sid, payload in records:
        d = ts - base
        n = len(payload)
        if d < 0x80 and sid < 0x80 and n < 0x80:
            out += bytes((rtype, d, sid, n))
        else:
            out.append(rtype)
            put(out, d)
            put(out, sid)
            put(out, n)
        out += payload
    return bytes(out)


def decode_records(raw: bytes, base: int) -> list[tuple[int, int, int, bytes]]:
    """The records encode_records() made, as (type, ts, sid, payload). Raises FormatError
    for bytes that don't decode."""
    out: list[tuple[int, int, int, bytes]] = []
    append = out.append
    i, end = 0, len(raw)
    try:
        while i < end:
            rtype = raw[i]
            # (the three varints, inline: this is the readers' inner loop)
            b = raw[i + 1]
            i += 2
            if b < 0x80:
                d = b
            else:
                d, shift = b & 0x7F, 7
                while True:
                    b = raw[i]
                    i += 1
                    d |= (b & 0x7F) << shift
                    if b < 0x80:
                        break
                    shift += 7
            b = raw[i]
            i += 1
            if b < 0x80:
                sid = b
            else:
                sid, shift = b & 0x7F, 7
                while True:
                    b = raw[i]
                    i += 1
                    sid |= (b & 0x7F) << shift
                    if b < 0x80:
                        break
                    shift += 7
            b = raw[i]
            i += 1
            if b < 0x80:
                n = b
            else:
                n, shift = b & 0x7F, 7
                while True:
                    b = raw[i]
                    i += 1
                    n |= (b & 0x7F) << shift
                    if b < 0x80:
                        break
                    shift += 7
            if i + n > end:
                raise FormatError("a record runs past the end of its block")
            append((rtype, base + d, sid, raw[i:i + n]))
            i += n
    except IndexError:
        raise FormatError("a record is cut off at the end of its block") from None
    return out


def record_size(payload_len: int) -> int:
    """About the bytes a record with this payload takes in a block (for the block size)."""
    return payload_len + 9


# ---------------------------------------------------------------------------- events
class Event:
    """One record as a reader hands it out: its record number on the line (`no`, the
    cursor), ts (ns), type, sid and payload, and the decoded fields below. A META record
    before it is in `meta` (a dict, else None)."""

    __slots__ = ("no", "ts", "type", "sid", "payload", "meta", "_attrs")

    def __init__(self, no: int, ts: int, rtype: int, sid: int, payload: bytes,
                 meta: Optional[dict[str, Any]] = None) -> None:
        self.no = no
        self.ts = ts
        self.type = rtype
        self.sid = sid
        self.payload = payload
        self.meta = meta
        self._attrs: Optional[dict[str, Any]] = None

    def __repr__(self) -> str:
        return f"Event(no={self.no}, ts={self.ts}, type={self.name}, sid={self.sid}, " \
               f"payload={self.payload[:32]!r})"

    @property
    def name(self) -> str:
        return NAMES.get(self.type, str(self.type))

    @property
    def is_data(self) -> bool:
        return self.type in DATA_TYPES

    @property
    def data(self) -> bytes:
        """The traffic bytes of a data record (a CAN frame's data), b"" for the others."""
        t = self.type
        if t == TO_DEVICE or t == FROM_DEVICE:
            return self.payload
        if t == PAIR:
            return self.payload[1:]
        if t == CAN_RX:
            return self.payload[5:]
        if t == CAN_TX:
            return self.payload[6:]
        return b""

    @property
    def direction(self) -> str:
        """"to" (to the device: TO_DEVICE, CAN_TX), "from" (FROM_DEVICE, CAN_RX), "A>B" /
        "B>A" (PAIR), "" for the records that carry no traffic."""
        t = self.type
        if t == TO_DEVICE or t == CAN_TX:
            return "to"
        if t == FROM_DEVICE or t == CAN_RX:
            return "from"
        if t == PAIR:
            return PAIR_TAGS[self.payload[0]] if self.payload and self.payload[0] < 2 else "?"
        return ""

    @property
    def can_id(self) -> Optional[int]:
        """A CAN record's identifier with its SocketCAN flag bits, else None."""
        if self.type == CAN_RX and len(self.payload) >= 5:
            return _CAN.unpack_from(self.payload)[0]
        if self.type == CAN_TX and len(self.payload) >= 6:
            return _CAN_TX.unpack_from(self.payload)[1]
        return None

    @property
    def can_flags(self) -> int:
        if self.type == CAN_RX and len(self.payload) >= 5:
            return self.payload[4]
        if self.type == CAN_TX and len(self.payload) >= 6:
            return self.payload[5]
        return 0

    @property
    def can_result(self) -> str:
        """A CAN_TX record's result (CAN_RESULTS), "" for the others."""
        if self.type == CAN_TX and self.payload:
            code = self.payload[0]
            return CAN_RESULTS[code] if code < len(CAN_RESULTS) else str(code)
        return ""

    @property
    def attrs(self) -> dict[str, Any]:
        """A JSON record's object ({} for a data record, or one that doesn't parse)."""
        if self._attrs is None:
            value: Any = {}
            if self.type in JSON_TYPES:
                try:
                    value = json.loads(self.payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    value = {}
            self._attrs = value if isinstance(value, dict) else {"value": value}
        return self._attrs

    def to_dict(self, content: bool = True) -> dict[str, Any]:
        """The event as JSON for the REST API: no, ts (ns), type, sid; for a data record
        dir and len (a CAN_TX record's result), and with `content` its bytes as hex (a CAN
        record's id and flags too); a JSON record's attrs; meta when there is one. Without
        `content` (a viewer) nothing of the traffic itself."""
        d: dict[str, Any] = {"no": self.no, "ts": self.ts, "type": self.name, "sid": self.sid}
        if self.type in DATA_TYPES:
            data = self.data
            d["dir"] = self.direction
            d["len"] = len(data)
            if self.type == CAN_TX:
                d["result"] = self.can_result
            if content:
                if self.type in CAN_TYPES:
                    d["can_id"] = self.can_id
                    d["can_flags"] = self.can_flags
                d["hex"] = data.hex()
        else:
            d["attrs"] = self.attrs
        if self.meta:
            d["meta"] = self.meta
        return d
