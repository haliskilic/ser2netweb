"""The records of a line's traffic history and how a block of them is encoded.

A record is (type, ts, sid, payload): its type (the constants below), its wall-clock time
in ns since the epoch (time.time_ns() when it was handed over; a CAN frame's own receive
time), the session it belongs to and its payload. Session ids: SID_DEVICE (0) is the
device side and ser2netweb itself (the serial port, the CAN bus, a poll, what went to
every client); 1 .. SID_LAST are the parties' sessions; SID_UNATTRIBUTED is a party whose
session was not recorded (its line had no store when it began: see HistoryStore.
open_session), never ser2netweb's own. A block (segment format 2) is

    base_ts i64 LE | records

with base_ts the time of its first record, and each record (little-endian, 17 bytes and
the payload)

    type u8 | ts - base_ts i64 | sid u32 | len u32 | payload

(the delta is below 0 for a wall clock stepped back or a CAN frame stamped earlier). One
struct.pack per record: the writer encodes each record as it comes, in C, and writing a
block is only compressing it (zlib takes the fixed fields' zeros away). Segment format 1
blocks (encode_records / decode_records) have no base_ts and varints (unsigned LEB128):
type u8 | ts - block.min_ts | sid | len | payload, and no CAN_RX_BATCH.

Payloads:
  TO_DEVICE, FROM_DEVICE   the bytes as they went to / came from the device
  PAIR                     tag u8 (0: A>B, 1: B>A) | the bytes (a serial<->serial bridge)
  CAN_RX                   can_id u32 LE | flags u8 | data
  CAN_TX                   result u8 (CAN_RESULTS) | can_id u32 LE | flags u8 | data
  CAN_RX_BATCH             the frames of one can_rx() hand-over in columns (can_batch_
                           payload); readers see one CAN_RX event per frame, numbered one
                           after the other, never this record
  everything else          compact JSON (an object), UTF-8

can_id carries the SocketCAN flag bits (CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG); flags is
the low byte of can.frame.Frame.flags (F_FD 0x01, F_BRS 0x02, F_ESI 0x04, F_TX 0x08, the
raw DLC of a classic frame in bits 4-7). A remote request (CAN_RTR_FLAG) carries no data:
its data is one byte, the length it asks for (Event.can_len; none, as format 1 wrote it,
reads as 0).

A META record (JSON) belongs to the data record right after it in the same block (the
writer never splits the two): the Modbus gateway's unit id and transaction id of a reply
that went to one requester, for example. Readers merge it into that record (Event.meta)
and do not list it on its own. An OFFSET record (i64, the wall clock minus the steady clock
when the CAN frames after it in the block were taken; empty: not given) gives those
records their Event.mono_ns; it is not listed on its own either.
"""
from __future__ import annotations

import json
import operator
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
CAN_RX_BATCH = 14   # (inside blocks only: decode_block turns it into CAN_RX records)
OFFSET = 15         # (inside blocks only: the wall - steady offset of the CAN records after
#                     it in the block, i64; empty: none; readers give each Event.mono_ns)

# session ids (u32)
SID_DEVICE = 0                  # the device side, ser2netweb itself
SID_LAST = 0xFFFFFFFE           # the highest one a store hands out (then it goes on at 1)
SID_UNATTRIBUTED = 0xFFFFFFFF   # a party whose session was not recorded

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
_BASE = struct.Struct("<q")
_HEAD = struct.Struct("<BqII")    # a format 2 record: type, ts - base_ts, sid, len
_BATCH = struct.Struct("<IB")     # frames, width of the ts deltas (4 | 8)
CAN_RTR_FLAG = 0x40000000         # (as can/frame.py; this package needs nothing of can/)
_TS = operator.attrgetter("ts")
_ID = operator.attrgetter("can_id")
_FLAGS = operator.attrgetter("flags")
_LEN = operator.attrgetter("length")
_DATA = operator.attrgetter("data")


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
    # (half a surrogate pair in a name is written as "?": the record is kept all the same)
    return json.dumps(attrs, separators=(",", ":"), ensure_ascii=False,
                      default=str).encode("utf-8", "replace")


def can_payload(can_id: int, flags: int, data: bytes, length: int = 0) -> bytes:
    """A CAN_RX payload; a remote request's `length` (what it asks for) as its one byte."""
    if can_id & CAN_RTR_FLAG and not data:
        data = bytes((length & 0xFF,))
    return _CAN.pack(can_id & 0xFFFFFFFF, flags & 0xFF) + bytes(data)


def can_tx_payload(result: str, can_id: int, flags: int, data: bytes,
                   length: int = 0) -> bytes:
    code = CAN_RESULTS.index(result) if result in CAN_RESULTS else CAN_RESULTS.index("failed")
    if can_id & CAN_RTR_FLAG and not data:
        data = bytes((length & 0xFF,))
    return _CAN_TX.pack(code, can_id & 0xFFFFFFFF, flags & 0xFF) + bytes(data)


def can_batch_payload(frames: Any, t0: int) -> Optional[tuple[bytes, int, int]]:
    """The frames of one hand-over (can.frame.Frame: ts, can_id, flags, length, data) in
    columns, with C-level packing instead of a record each:

        count u32 | width u8 | ts - t0 (count x i32, or i64 when they don't fit) |
        can_id (count x u32) | flags (count x u8) | length (count x u8) |
        the data of the frames that are no remote request, one after the other

    and their smallest and largest ts; None when a frame doesn't fit the columns (flags or
    length past 255, data not `length` bytes, a remote request with data): the caller
    writes those frames one record each."""
    n = len(frames)
    try:
        deltas = [t - t0 for t in map(_TS, frames)]
        lo, hi = min(deltas), max(deltas)
        width = 4 if -0x80000000 <= lo and hi < 0x80000000 else 8
        ids = list(map(_ID, frames))
        lens = bytes(map(_LEN, frames))
        head = _BATCH.pack(n, width)
        cols = (struct.pack(f"<{n}{'i' if width == 4 else 'q'}", *deltas)
                + struct.pack(f"<{n}I", *ids) + bytes(map(_FLAGS, frames)) + lens)
        data = b"".join(map(_DATA, frames))
    except (struct.error, ValueError, TypeError, OverflowError):
        return None
    want = sum(lens)
    if any(i & CAN_RTR_FLAG for i in ids):
        want -= sum(n_ for i, n_ in zip(ids, lens, strict=True) if i & CAN_RTR_FLAG)
    if len(data) != want:
        return None
    return head + cols + data, t0 + lo, t0 + hi


def expand_batch(payload: bytes, t0: int) -> list[tuple[int, int, int, bytes]]:
    """can_batch_payload's frames as CAN_RX records (type, ts, sid 0, payload). Raises
    FormatError."""
    try:
        n, width = _BATCH.unpack_from(payload)
        off = _BATCH.size
        deltas = struct.unpack_from(f"<{n}{'i' if width == 4 else 'q'}", payload, off)
        off += n * width
        ids = struct.unpack_from(f"<{n}I", payload, off)
        off += 4 * n
    except struct.error:
        raise FormatError("a CAN batch record is cut off") from None
    flags = payload[off:off + n]
    lens = payload[off + n:off + 2 * n]
    pos = off + 2 * n
    if len(flags) != n or len(lens) != n:
        raise FormatError("a CAN batch record is cut off")
    pack = _CAN.pack
    out = []
    for d, cid, fl, ln in zip(deltas, ids, flags, lens, strict=True):
        if cid & CAN_RTR_FLAG:
            p = pack(cid, fl) + bytes((ln,))
        else:
            p = pack(cid, fl) + payload[pos:pos + ln]
            pos += ln
        out.append((CAN_RX, t0 + d, 0, p))
    if pos != len(payload):
        raise FormatError("a CAN batch record has the wrong length")
    return out


def pair_payload(tag: str, data: bytes) -> bytes:
    return bytes((PAIR_TAGS.index(tag),)) + bytes(data)


# ---------------------------------------------------------------------------- blocks
Record = tuple  # (type, ts, sid, payload)


def block_start(base: int) -> bytearray:
    """A format 2 block's raw bytes before its first record."""
    return bytearray(_BASE.pack(base))


def put_record(out: bytearray, rtype: int, d: int, sid: int, payload: bytes,
               _pack: Any = _HEAD.pack) -> None:
    """One record into a format 2 block: d is ts - base_ts (any sign). Raises (TypeError,
    struct.error) with nothing appended for a payload that is no bytes."""
    if payload.__class__ is bytes:
        out += _pack(rtype, d, sid, len(payload))
        out += payload
        return
    mv = memoryview(payload)
    if mv.itemsize != 1:
        raise TypeError(f"a payload is bytes, not items of {mv.itemsize} bytes")
    out += _pack(rtype, d, sid, mv.nbytes) + mv


def decode_block(raw: bytes, min_ts: int, fmt: int = 2) -> list[tuple[int, int, int, bytes]]:
    """The records of a block of segment format `fmt` (CAN_RX_BATCH expanded). Raises
    FormatError."""
    if fmt == 1:
        return decode_records(raw, min_ts)
    if len(raw) < _BASE.size:
        raise FormatError("a block is shorter than its base time")
    raw = bytes(raw)
    base = _BASE.unpack_from(raw)[0]
    recs: list[tuple[int, int, int, bytes]] = []
    append = recs.append
    unpack = _HEAD.unpack_from
    i, end, head = _BASE.size, len(raw), _HEAD.size
    try:
        while i < end:
            rtype, d, sid, n = unpack(raw, i)
            i += head
            if i + n > end:
                raise FormatError("a record runs past the end of its block")
            append((rtype, base + d, sid, raw[i:i + n]))
            i += n
    except struct.error:
        raise FormatError("a record is cut off at the end of its block") from None
    if not any(r[0] == CAN_RX_BATCH for r in recs):
        return recs
    out: list[tuple[int, int, int, bytes]] = []
    for r in recs:
        if r[0] == CAN_RX_BATCH:
            out += expand_batch(r[3], r[1])
        else:
            out.append(r)
    return out


def first_record(raw: bytes, min_ts: int, fmt: int = 2) -> Optional[tuple[int, int, int, bytes]]:
    """The first record of a block (a segment's SNAPSHOT), without decoding the rest."""
    try:
        if fmt == 1:
            base = min_ts
            rtype = raw[0]
            d, i = get_uvarint(raw, 1)
            sid, i = get_uvarint(raw, i)
            n, i = get_uvarint(raw, i)
        else:
            base = _BASE.unpack_from(raw)[0]
            rtype, d, sid, n = _HEAD.unpack_from(raw, _BASE.size)
            i = _BASE.size + _HEAD.size
    except (IndexError, struct.error):
        return None
    return (rtype, base + d, sid, bytes(raw[i:i + n])) if i + n <= len(raw) else None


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
    """The records encode_records() made (format 1), as (type, ts, sid, payload). Raises
    FormatError for bytes that don't decode."""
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

    __slots__ = ("no", "ts", "type", "sid", "payload", "meta", "_attrs", "steady")

    def __init__(self, no: int, ts: int, rtype: int, sid: int, payload: bytes,
                 meta: Optional[dict[str, Any]] = None) -> None:
        self.no = no
        self.ts = ts
        self.type = rtype
        self.sid = sid
        self.payload = payload
        self.meta = meta
        self._attrs: Optional[dict[str, Any]] = None
        self.steady: Optional[int] = None   # (a CAN record's, from an OFFSET record)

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
    def is_echo(self) -> bool:
        """The adapter's copy of what was sent (serial.advanced.local_echo; 3.13.0): in a
        FROM_DEVICE record, but not the device's output."""
        return bool(self.meta and self.meta.get("echo"))

    @property
    def data(self) -> bytes:
        """The traffic bytes of a data record (a CAN frame's data: none for a remote
        request), b"" for the others."""
        t = self.type
        if t == TO_DEVICE or t == FROM_DEVICE:
            return self.payload
        if t == PAIR:
            return self.payload[1:]
        if t == CAN_RX or t == CAN_TX:
            cid = self.can_id
            if cid is not None and cid & CAN_RTR_FLAG:
                return b""
            return self.payload[5:] if t == CAN_RX else self.payload[6:]
        return b""

    @property
    def can_len(self) -> int:
        """A CAN frame's length: of its data, or for a remote request the length it asks
        for (0 when that was not recorded); 0 for the other records."""
        t = self.type
        if t != CAN_RX and t != CAN_TX:
            return 0
        cid = self.can_id
        off = 5 if t == CAN_RX else 6
        if cid is not None and cid & CAN_RTR_FLAG:
            return self.payload[off] if len(self.payload) > off else 0
        return max(0, len(self.payload) - off)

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
    def mono_ns(self) -> Optional[int]:
        """The steady clock (clockwatch.steady, ns) when a control record happened (given,
        else handed over), or when a CAN frame was taken (when its hand-over gave the
        clock's offset: ts - offset_ns); None for the others: compare it with a CLOCK
        record's ref_ns to tell by time, not record order, on which side of a wall-clock
        step it happened."""
        if self.steady is not None:
            return self.steady
        v = self.attrs.get("mono_ns") if self.type in JSON_TYPES else None
        return v if isinstance(v, int) and not isinstance(v, bool) else None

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
        `content` (a viewer) nothing of the traffic itself. A CAN record's can_len: its
        length, for a remote request the length it asks for."""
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
                    d["can_len"] = self.can_len
                d["hex"] = data.hex()
        else:
            d["attrs"] = self.attrs
        if self.meta:
            d["meta"] = self.meta
        return d
