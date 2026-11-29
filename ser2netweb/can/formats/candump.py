"""The log format of can-utils (``candump -L``, read by canplayer, log2asc, python-can):

    (1700000000.123456) can0 123#DEADBEEF R
    (1700000000.123500) can0 18DAF110#0102 T       29-bit identifier: 8 digits
    (1700000000.124000) can0 123##1112233          CAN FD: "##", flags (1 BRS, 2 ESI), data
    (1700000000.125000) can0 123#R                 remote request; 123#R4: asking for 4 bytes
    (1700000000.126000) can0 123#1122334455667788_C   classic frame with the raw DLC 12
    (1700000000.127000) can0 20000004#0004000000000000  error frame (linux/can/error.h)

The R / T at the end (received / sent by this adapter) is what python-can writes and
log2asc reads; candump itself writes none (read as received). python-can's reader does not
know the "_<dlc>" of a raw DLC (it stops at such a line): ``raw_dlc=False`` leaves it out."""
from __future__ import annotations

from typing import Iterable, Iterator

from ..frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_TX, Frame, raw_dlc
from ._base import Encoder, Reader, Record, id_text, make_frame, ns_text, parse_decimal

FD_BRS, FD_ESI = 0x01, 0x02     # the flags digit after "##"


def frame_text(frame: Frame, raw: bool = True) -> str:
    """The `<id>#<data>` part of a line (`raw`: with a raw DLC 9..15 as "_<dlc>")."""
    can_id = frame.can_id
    if can_id & CAN_ERR_FLAG:
        return f"{CAN_ERR_FLAG | (can_id & CAN_EFF_MASK):08X}#{frame.data.hex().upper()}"
    text = id_text(can_id) + "#"
    if can_id & CAN_RTR_FLAG:
        text += "R"
        if 0 < frame.length <= 8:
            text += f"{frame.length:X}"
            if raw and frame.length == 8 and raw_dlc(frame.flags):
                text += f"_{raw_dlc(frame.flags):X}"
        return text
    if frame.flags & F_FD:
        fd = (FD_BRS if frame.flags & F_BRS else 0) | (FD_ESI if frame.flags & F_ESI else 0)
        return f"{text}#{fd:X}{frame.data.hex().upper()}"
    text += frame.data.hex().upper()
    if raw and frame.length == 8 and raw_dlc(frame.flags):
        text += f"_{raw_dlc(frame.flags):X}"
    return text


class CandumpEncoder(Encoder):
    """`direction`: end every line with R or T (python-can, log2asc); `raw_dlc`: write the
    raw DLC 9..15 of classic frames (can-utils reads it, python-can does not); `default_bus`:
    the interface name of frames written without one."""

    name = "candump"
    extension = ".log"
    media_type = "text/plain; charset=utf-8"

    def __init__(self, *, start_ns: int | None = None, buses: Iterable[str] = (),
                 direction: bool = True, raw_dlc: bool = True, default_bus: str = "can0") -> None:
        super().__init__(start_ns=start_ns, buses=list(buses))
        self.direction = direction
        self.raw_dlc = raw_dlc
        self.default_bus = default_bus

    notes = True

    def _note(self, text: str) -> bytes:
        return f"# {text}\n".encode()

    def _frame(self, frame: Frame, bus: str) -> bytes:
        name = "".join(c for c in (bus or self.default_bus) if not c.isspace()) or self.default_bus
        line = f"({ns_text(frame.ts, 6)}) {name} {frame_text(frame, self.raw_dlc)}"
        if self.direction:
            line += " T" if frame.flags & F_TX else " R"
        return (line + "\n").encode()


def parse_frame(text: str) -> tuple[int, bool, bool, bool, bytes, int, int]:
    """(can_id with flags, fd, brs, esi, data, length, raw dlc) of an `<id>#<data>` part;
    ValueError when it is none."""
    ident, sep, rest = text.partition("#")
    if not sep or not 1 <= len(ident) <= 8 or not _hex(ident):
        raise ValueError("no <id>#<data>")
    value = int(ident, 16)
    if len(ident) > 3:
        if len(ident) == 8 and value & CAN_ERR_FLAG:
            can_id = CAN_ERR_FLAG | (value & CAN_EFF_MASK)
        elif value > CAN_EFF_MASK:
            raise ValueError(f"identifier {ident} too large")
        else:
            can_id = value | CAN_EFF_FLAG
    else:
        if value > 0x7FF:
            raise ValueError(f"identifier {ident} too large")
        can_id = value
    fd = brs = esi = False
    dlc = 0
    if rest.startswith("#"):                       # CAN FD
        if len(rest) < 2 or not _hex(rest[1]):
            raise ValueError("CAN FD frame without its flags digit")
        flags = int(rest[1], 16)
        fd, brs, esi = True, bool(flags & FD_BRS), bool(flags & FD_ESI)
        data = _data(rest[2:], 64)
        if can_id & CAN_ERR_FLAG:
            fd = brs = esi = False
        return can_id, fd, brs, esi, data, len(data), 0
    if rest[:1] in ("R", "r") and not can_id & CAN_ERR_FLAG:
        length = 0
        tail = rest[1:]
        if tail:
            n, _, raw = tail.partition("_")
            if len(n) != 1 or not n.isdigit() or int(n) > 8:
                raise ValueError(f"bad length of a remote request: {tail}")
            length = int(n)
            dlc = _raw_dlc(raw, length)
        return can_id | CAN_RTR_FLAG, False, False, False, b"", length, dlc
    body, _, raw = rest.partition("_")
    data = _data(body, 8)
    dlc = _raw_dlc(raw, len(data))
    return can_id, False, False, False, data, len(data), dlc


def _hex(text: str) -> bool:
    return bool(text) and text.isascii() and all(c in "0123456789abcdefABCDEF" for c in text)


def _data(text: str, most: int) -> bytes:
    text = text.replace(".", "")
    if len(text) % 2 or (text and not _hex(text)):
        raise ValueError(f"bad data: {text[:40]}")
    data = bytes.fromhex(text)
    if len(data) > most:
        raise ValueError(f"{len(data)} data bytes, at most {most}")
    return data


def _raw_dlc(text: str, length: int) -> int:
    if not text:
        return 0
    if len(text) != 1 or not _hex(text) or length != 8 or int(text, 16) < 9:
        raise ValueError(f"bad raw DLC: _{text}")
    return int(text, 16)


class CandumpReader(Reader):
    name = "candump"

    def _records(self) -> Iterator[Record]:
        for n, line in self._lines():
            parts = line.split()
            if not parts or parts[0].startswith("#"):
                continue
            where = f"line {n}"
            if len(parts) not in (3, 4) or not (parts[0].startswith("(") and parts[0].endswith(")")):
                self._skip(where, "not (time) interface <id>#<data>")
                continue
            try:
                ts = parse_decimal(parts[0][1:-1])
                can_id, fd, brs, esi, data, length, dlc = parse_frame(parts[2])
            except ValueError as e:
                self._skip(where, str(e))
                continue
            tx = len(parts) == 4 and parts[3] in ("T", "t")
            frame = make_frame(self._next_seq(), ts, can_id, fd=fd, brs=brs, esi=esi, tx=tx,
                               data=data, length=length, dlc=dlc)
            yield Record(frame, parts[1])
