"""The native CAN stream, version 1: binary WebSocket messages between a CAN bus of this
server and a client (the browser, the ser2netweb-can client package, the python-can
plugin). Pure encoding and decoding, no I/O; the client package carries a copy of this
file, so it imports nothing else of ser2netweb.

Every message starts with its type byte; numbers are little-endian.

Server to client:
  FRAMES 0x01: u16 count, then each frame: u64 seq, u64 ts (ns since the epoch),
               u64 hw (ns on the adapter's clock, 0: none), u32 can_id (with the linux/can.h
               flag bits), u8 flags, u8 length, i32 origin (0: from the bus, -1:
               another program of the server's computer, else the id of the session
               that sent it), data[length]
  EVENT  0x02: UTF-8 JSON {"event": kind, ...}; the first message is {"event": "hello",
               "protocol": 1, "bus": {...}, "server_time": ns}
  PONG   0x03: u64 the client's time from the PING, u64 the server's time (ns)
Client to server:
  SEND    0x10: u16 count, then each request: u32 ref, u32 can_id, u8 flags, u8 length,
                u32 gap_us, u32 max_age_ms, data[length]
  CONTROL 0x11: UTF-8 JSON {"op": ..., ...}; answered by EVENT {"event": "reply", "op": ...,
                "ok": true|false, "error": ..., ...}
  PING    0x12: u64 the client's time (ns)

data[length] is always `length` bytes: a remote request (CAN_RTR_FLAG) carries its DLC in
length and no payload, so it is sent as that many zero bytes (the encoders pad).

flags: 0x01 CAN FD, 0x02 bit rate switch, 0x04 error state indicator, 0x08 (FRAMES) sent
through this adapter; bits 4-7 the DLC of 9..15 a classic frame of 8 bytes carries, else 0
(a SEND with one is refused with raw-dlc-off unless the bus runs cc-len8-dlc).
"""
from __future__ import annotations

import json
import struct
from typing import Any, Iterable, NamedTuple

PROTOCOL = 1
SUBPROTOCOL = "ser2netweb.can.v1"

FRAMES, EVENT, PONG = 0x01, 0x02, 0x03
SEND, CONTROL, PING = 0x10, 0x11, 0x12

MAX_BATCH = 4096          # frames or requests in one message
MAX_MESSAGE = 1 << 20     # bytes

_FRAME = struct.Struct("<QQQIBBi")    # seq, ts, hw, can_id, flags, length, origin
_REQUEST = struct.Struct("<IIBBII")   # ref, can_id, flags, length, gap_us, max_age_ms
_COUNT = struct.Struct("<BH")
_PONG = struct.Struct("<BQQ")
_PING = struct.Struct("<BQ")


class ProtocolError(ValueError):
    """A message that does not follow the protocol."""


class WireFrame(NamedTuple):
    seq: int
    ts: int
    hw: int
    can_id: int
    flags: int
    length: int
    origin: int
    data: bytes


class WireRequest(NamedTuple):
    ref: int
    can_id: int
    flags: int
    length: int
    gap_us: int
    max_age_ms: int
    data: bytes


# ---------------------------------------------------------------- encoding
def encode_frames(frames: Iterable[Any]) -> list[bytes]:
    """FRAMES messages for frames with the fields of WireFrame (a ser2netweb.can.frame.Frame
    has them), at most MAX_BATCH per message."""
    out: list[bytes] = []
    parts: list[bytes] = []
    count = 0
    for f in frames:
        parts.append(_FRAME.pack(f.seq, f.ts, f.hw, f.can_id, f.flags, f.length, f.origin))
        parts.append(_payload(f.data, f.length))
        count += 1
        if count == MAX_BATCH:
            out.append(_COUNT.pack(FRAMES, count) + b"".join(parts))
            parts, count = [], 0
    if count:
        out.append(_COUNT.pack(FRAMES, count) + b"".join(parts))
    return out


def encode_event(kind: str, **data: Any) -> bytes:
    return bytes([EVENT]) + json.dumps({"event": kind, **data}, separators=(",", ":"),
                                       default=str).encode("utf-8")


def encode_pong(client_time: int, server_time: int) -> bytes:
    return _PONG.pack(PONG, client_time, server_time)


def encode_send(requests: Iterable[WireRequest]) -> bytes:
    reqs = list(requests)
    if len(reqs) > MAX_BATCH:
        raise ProtocolError(f"at most {MAX_BATCH} frames in one SEND")
    parts = [_COUNT.pack(SEND, len(reqs))]
    for r in reqs:
        parts.append(_REQUEST.pack(r.ref, r.can_id, r.flags, r.length, r.gap_us, r.max_age_ms))
        parts.append(_payload(r.data, r.length))
    return b"".join(parts)


def encode_control(op: str, **data: Any) -> bytes:
    return bytes([CONTROL]) + json.dumps({"op": op, **data}, separators=(",", ":")).encode()


def encode_ping(client_time: int) -> bytes:
    return _PING.pack(PING, client_time)


def _payload(data: bytes, length: int) -> bytes:
    """Exactly `length` bytes: the data, cut or padded with zeros (a remote request has
    a length but no data)."""
    return bytes(data[:length]).ljust(length, b"\0")


# ---------------------------------------------------------------- decoding
def message_type(message: bytes) -> int:
    if not message:
        raise ProtocolError("empty message")
    return message[0]


def decode_frames(message: bytes) -> list[WireFrame]:
    _check(message, FRAMES)
    count = _count(message)
    out = []
    pos = _COUNT.size
    for _ in range(count):
        if pos + _FRAME.size > len(message):
            raise ProtocolError("FRAMES message cut short")
        seq, ts, hw, can_id, flags, length, origin = _FRAME.unpack_from(message, pos)
        pos += _FRAME.size
        if length > 64 or pos + length > len(message):
            raise ProtocolError("FRAMES message cut short")
        out.append(WireFrame(seq, ts, hw, can_id, flags, length, origin,
                             bytes(message[pos:pos + length])))
        pos += length
    if pos != len(message):
        raise ProtocolError("FRAMES message too long")
    return out


def decode_send(message: bytes) -> list[WireRequest]:
    _check(message, SEND)
    count = _count(message)
    out = []
    pos = _COUNT.size
    for _ in range(count):
        if pos + _REQUEST.size > len(message):
            raise ProtocolError("SEND message cut short")
        ref, can_id, flags, length, gap_us, max_age_ms = _REQUEST.unpack_from(message, pos)
        pos += _REQUEST.size
        if length > 64 or pos + length > len(message):
            raise ProtocolError("SEND message cut short")
        out.append(WireRequest(ref, can_id, flags, length, gap_us, max_age_ms,
                               bytes(message[pos:pos + length])))
        pos += length
    if pos != len(message):
        raise ProtocolError("SEND message too long")
    return out


def decode_json(message: bytes, kind: int) -> dict[str, Any]:
    """The JSON object of an EVENT or CONTROL message."""
    _check(message, kind)
    try:
        value = json.loads(bytes(message[1:]).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError("not a JSON object") from None
    if not isinstance(value, dict):
        raise ProtocolError("not a JSON object")
    return value


def decode_pong(message: bytes) -> tuple[int, int]:
    _check(message, PONG)
    if len(message) != _PONG.size:
        raise ProtocolError("PONG has the wrong length")
    _t, client, server = _PONG.unpack(message)
    return client, server


def decode_ping(message: bytes) -> int:
    _check(message, PING)
    if len(message) != _PING.size:
        raise ProtocolError("PING has the wrong length")
    return _PING.unpack(message)[1]


def _check(message: bytes, kind: int) -> None:
    if not message or message[0] != kind:
        raise ProtocolError(f"not a message of type 0x{kind:02x}")
    if len(message) > MAX_MESSAGE:
        raise ProtocolError("message too long")


def _count(message: bytes) -> int:
    if len(message) < _COUNT.size:
        raise ProtocolError("message cut short")
    count = _COUNT.unpack_from(message)[1]
    if count > MAX_BATCH:
        raise ProtocolError(f"at most {MAX_BATCH} frames in one message")
    return count
