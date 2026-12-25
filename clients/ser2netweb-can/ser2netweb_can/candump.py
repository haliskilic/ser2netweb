"""The text forms of can-utils: cansend's frame syntax, candump's filters and its log
format (candump -L, which canplayer and python-can's log reader read).

    123#DEADBEEF        11-bit identifier (3 hex digits), 4 data bytes ("." between bytes allowed)
    12345678#00         29-bit identifier (8 hex digits)
    123#R  123#R4       remote request (with its DLC; dump writes a raw DLC as 123#R8_C)
    123##1AABBCC        CAN FD; the digit after ## is the flags nibble: 1 bit rate switch, 2 ESI
    123#1122334455667788_E   a classic 8-byte frame with the raw DLC E (9..F; sent only on a
                             bus that runs cc-len8-dlc)
"""
from __future__ import annotations

from typing import Tuple, Union

from .frames import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_ERR_MASK, CAN_RTR_FLAG,
                     CAN_SFF_MASK, F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, F_TX, Filter, Frame,
                     Outgoing)

_HEX = set("0123456789abcdefABCDEF")
# the flags nibble of the FD form, as in linux/can.h
CANFD_BRS, CANFD_ESI = 0x01, 0x02


def parse_frame(text: str) -> Outgoing:
    """An Outgoing frame from cansend's syntax. ValueError says what is wrong."""
    t = text.strip()
    ident, sep, rest = t.partition("#")
    if not sep:
        raise ValueError(f"{text!r}: write <id>#<data> (for example 123#DEADBEEF)")
    if not ident or len(ident) > 8 or not set(ident) <= _HEX:
        raise ValueError(f"{text!r}: the identifier is 3 hex digits (11-bit) or 8 (29-bit)")
    value = int(ident, 16)
    if len(ident) <= 3:
        if value > CAN_SFF_MASK:
            raise ValueError(f"{text!r}: an 11-bit identifier is at most 7FF")
        can_id = value
    else:
        if value > CAN_EFF_MASK:
            raise ValueError(f"{text!r}: a 29-bit identifier is at most 1FFFFFFF")
        can_id = value | CAN_EFF_FLAG
    flags = 0
    if rest.startswith("#"):          # CAN FD
        nibble = rest[1:2]
        if not nibble or nibble not in _HEX:
            raise ValueError(f"{text!r}: CAN FD is <id>##<flags><data>, the flags one hex digit")
        fd_flags = int(nibble, 16)
        flags = F_FD | (F_BRS if fd_flags & CANFD_BRS else 0)
        rest = rest[2:]
    elif rest[:1] in ("R", "r"):      # remote request
        dlc = rest[1:]
        if dlc and (len(dlc) > 1 or dlc not in "012345678"):
            raise ValueError(f"{text!r}: a remote request's DLC is one digit 0..8")
        return Outgoing(can_id | CAN_RTR_FLAG, b"", 0, int(dlc) if dlc else 0).checked()
    raw_dlc = 0
    if not flags and "_" in rest:
        rest, _u, dlc_text = rest.partition("_")
        if len(dlc_text) != 1 or dlc_text not in _HEX or int(dlc_text, 16) < 9:
            raise ValueError(f"{text!r}: the raw DLC after _ is one hex digit 9..F")
        raw_dlc = int(dlc_text, 16)
    hexdigits = rest.replace(".", "")
    if len(hexdigits) % 2 or not set(hexdigits) <= _HEX:
        raise ValueError(f"{text!r}: the data are pairs of hex digits")
    data = bytes.fromhex(hexdigits)
    if raw_dlc and len(data) != 8:
        raise ValueError(f"{text!r}: a raw DLC goes with 8 data bytes")
    if flags and len(data) > 64 or not flags and len(data) > 8:
        raise ValueError(f"{text!r}: too many data bytes (classic 8, CAN FD 64)")
    return Outgoing(can_id, data, flags | raw_dlc << F_RAW_DLC_SHIFT).checked()


def format_frame(frame: Union[Frame, Outgoing]) -> str:
    """cansend's syntax for a frame (candump's, for an error frame)."""
    can_id = frame.can_id
    if can_id & CAN_ERR_FLAG:
        head = f"{can_id & (CAN_ERR_MASK | CAN_ERR_FLAG):08X}#"
    elif can_id & CAN_EFF_FLAG:
        head = f"{can_id & CAN_EFF_MASK:08X}#"
    else:
        head = f"{can_id & CAN_SFF_MASK:03X}#"
    length = frame.length if frame.length >= 0 else len(frame.data)
    flags = frame.flags
    raw = (flags >> F_RAW_DLC_SHIFT) & 0x0F
    # (a classic frame of 8 bytes with a raw DLC 9..15, a remote request too: "_<dlc>")
    raw_text = f"_{raw:X}" if length == 8 and raw > 8 and not flags & F_FD else ""
    if can_id & CAN_RTR_FLAG and not flags & F_FD:
        return head + "R" + (f"{length:X}{raw_text}" if length else "")
    data = bytes(frame.data[:length]).hex().upper()
    if flags & F_FD:
        nibble = (CANFD_BRS if flags & F_BRS else 0) | (CANFD_ESI if flags & F_ESI else 0)
        return f"{head}#{nibble:X}{data}"
    return head + data + raw_text


NAME_MAX = 15       # an interface name of can-utils (IFNAMSIZ - 1)


def format_line(frame: Frame, interface: str, seconds: float) -> str:
    """One line of candump's log format: "(1700000000.123456) lab 123#DEADBEEF R" (R a
    received frame, T one the server's adapter sent). The name as canplayer takes one: at
    most 15 ASCII characters."""
    name = "".join(c if c.isascii() and c.isalnum() or c in "-_." else "_"
                   for c in interface)[:NAME_MAX] or "can"
    return f"({seconds:.6f}) {name} {format_frame(frame)} {'T' if frame.flags & F_TX else 'R'}"


def parse_filter(text: str) -> Filter:
    """candump's <id>:<mask> filter in hex; an identifier of 8 digits (or ending in x)
    gets CAN_EFF_FLAG, as candump gives it. Matches when id & mask == filter & mask."""
    ident, sep, mask_text = text.strip().partition(":")
    if not sep:
        raise ValueError(f"{text!r}: write <id>:<mask> in hex (for example 123:7FF)")
    extended = ident[-1:] in ("x", "X")
    if extended:
        ident = ident[:-1]
    if not ident or len(ident) > 8 or not set(ident) <= _HEX:
        raise ValueError(f"{text!r}: the identifier is up to 8 hex digits")
    if not mask_text or len(mask_text) > 8 or not set(mask_text) <= _HEX:
        raise ValueError(f"{text!r}: the mask is up to 8 hex digits")
    fid, mask = int(ident, 16), int(mask_text, 16)
    if extended or len(ident) == 8:
        fid |= CAN_EFF_FLAG
    return fid, mask & ~CAN_ERR_FLAG


def filters_text(filters: Tuple[Filter, ...]) -> str:
    return ", ".join(f"{fid:X}:{mask:X}" for fid, mask in filters) or "none"
