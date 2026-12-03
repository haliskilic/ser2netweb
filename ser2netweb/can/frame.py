"""CAN frames as this package passes them around, and what can be told from one alone.

A frame keeps what the adapter side stamped on it for its whole life: one sequence number
per bus (so a reader can tell that frames are missing) and the time it was received, or
for a frame this adapter sent, the time its transmission completed."""
from __future__ import annotations

from typing import NamedTuple

# the flag bits of an identifier, as in linux/can.h
CAN_EFF_FLAG = 0x80000000  # extended (29-bit) identifier
CAN_RTR_FLAG = 0x40000000  # remote request
CAN_ERR_FLAG = 0x20000000  # an error frame (linux/can/error.h says what the rest means)
CAN_SFF_MASK = 0x000007FF
CAN_EFF_MASK = 0x1FFFFFFF

# Frame.flags
F_FD = 0x01   # a CAN FD frame
F_BRS = 0x02  # sent with the data bit rate (bit rate switch)
F_ESI = 0x04  # its sender was error passive (error state indicator)
F_TX = 0x08   # this adapter sent it: the frame is the echo of a completed transmission
F_RAW_DLC_SHIFT = 4  # bits 4-7: the DLC 9..15 a classic frame of 8 bytes carried, else 0

# the payload lengths a CAN FD frame can have
FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)

# Frame.origin
ORIGIN_BUS = 0     # received from another node
ORIGIN_LOCAL = -1  # sent through this adapter by another program of this computer


class Frame(NamedTuple):
    seq: int      # per bus, from 1: one more for every frame the hub hands out
    ts: int       # ns since the epoch: when it was received, or its transmission completed
    hw: int       # ns on the adapter's own clock, 0 when the adapter gives none
    can_id: int   # the identifier and CAN_EFF_FLAG / CAN_RTR_FLAG / CAN_ERR_FLAG
    flags: int    # F_*
    length: int   # payload bytes: 0..8 (classic, a remote request too), 0..64 (FD)
    data: bytes   # `length` bytes, none for a remote request
    origin: int   # ORIGIN_BUS, ORIGIN_LOCAL, or the id of the session that sent it


class TxRequest(NamedTuple):
    """A frame a client asks to have sent."""
    ref: int         # the client's own number for it, given back with the result (0: none)
    can_id: int
    flags: int       # F_FD, F_BRS
    length: int
    data: bytes
    gap_ns: int      # not before this long after the session's previous frame went out
    max_age_ns: int  # given up when it could not be sent within this time (0: the bus's)


def is_extended(can_id: int) -> bool:
    return bool(can_id & CAN_EFF_FLAG)


def is_remote(can_id: int) -> bool:
    return bool(can_id & CAN_RTR_FLAG)


def is_error(can_id: int) -> bool:
    return bool(can_id & CAN_ERR_FLAG)


def plain_id(can_id: int) -> int:
    """The identifier without its flag bits."""
    return can_id & (CAN_EFF_MASK if can_id & CAN_EFF_FLAG else CAN_SFF_MASK)


def raw_dlc(flags: int) -> int:
    """The DLC above 8 a classic frame carried (9..15), 0 when it carried none."""
    return (flags >> F_RAW_DLC_SHIFT) & 0x0F


def dlc_of(flags: int, length: int) -> int:
    """The data length code a frame carried: a classic frame's DLC of 9..15 where it
    carried one, else its length (a remote request's too); a CAN FD frame's code (0..15)."""
    if flags & F_FD:
        return FD_LENGTHS.index(length) if length in FD_LENGTHS else 15
    return raw_dlc(flags) or min(length, 8)


def len_ok(length: int, fd: bool) -> bool:
    """True for a payload length a frame can have."""
    return length in FD_LENGTHS if fd else 0 <= length <= 8


def fd_length(length: int) -> int:
    """The shortest CAN FD payload length that holds `length` bytes (64 at most)."""
    for n in FD_LENGTHS:
        if n >= length:
            return n
    return 64


def fmt_id(can_id: int) -> str:
    """An identifier as text: "123" (11-bit), "18DAF110x" (29-bit)."""
    if can_id & CAN_EFF_FLAG:
        return f"{can_id & CAN_EFF_MASK:08X}x"
    return f"{can_id & CAN_SFF_MASK:03X}"


def parse_id(text: str) -> int:
    """The identifier `text` names (fmt_id's form; "0x" in front is allowed), with
    CAN_EFF_FLAG for a 29-bit one. Raises ValueError for anything else."""
    t = text.strip()
    extended = t[-1:] in ("x", "X")
    if extended:
        t = t[:-1]
    if t[:2] in ("0x", "0X"):
        t = t[2:]
    if not t or len(t) > 8 or any(c not in "0123456789abcdefABCDEF" for c in t):
        raise ValueError(f"not a CAN identifier: {text!r}")
    value = int(t, 16)
    if extended:
        if value > CAN_EFF_MASK:
            raise ValueError(f"a 29-bit identifier is at most 1FFFFFFF: {text!r}")
        return value | CAN_EFF_FLAG
    if value > CAN_SFF_MASK:
        raise ValueError(f"an 11-bit identifier is at most 7FF (29-bit ones end in x): {text!r}")
    return value


def frame_bits(can_id: int, flags: int, length: int) -> tuple[int, int]:
    """How long a frame keeps the bus busy, as (bits at the nominal bit rate, bits at the
    data bit rate), with the most stuff bits it can have and the 3 bits of intermission.
    An estimate for the bus load, not an exact count."""
    extended = bool(can_id & CAN_EFF_FLAG)
    data_bits = 0 if can_id & CAN_RTR_FLAG else 8 * length
    if not flags & F_FD:
        # start of frame .. CRC are stuffed (one stuff bit per 4 at worst); the CRC
        # delimiter, ACK, end of frame and intermission (13 bits) are not
        stuffed = (54 if extended else 34) + data_bits
        return stuffed + (stuffed - 1) // 4 + 13, 0
    # CAN FD: arbitration field and control bits up to BRS at the nominal rate
    head = 35 if extended else 17
    head += (head - 1) // 4
    # ESI, DLC, data, the stuff count (4) and a CRC of 17 or 21 bits with its fixed stuff bits
    crc = 21 + 6 if length > 16 else 17 + 5
    body = 1 + 4 + data_bits
    body += (body - 1) // 4 + 4 + crc
    tail = 13  # CRC delimiter, ACK, end of frame, intermission
    if flags & F_BRS:
        return head + tail, body
    return head + body + tail, 0
