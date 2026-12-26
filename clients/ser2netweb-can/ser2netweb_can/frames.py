"""CAN frames as this package hands them out (Frame) and takes them to send (Outgoing).

Identifiers carry the flag bits of linux/can.h: CAN_EFF_FLAG for a 29-bit identifier,
CAN_RTR_FLAG for a remote request, CAN_ERR_FLAG for an error frame (whose 8 data bytes
follow linux/can/error.h). Times are integer nanoseconds since the epoch on the server's
clock, as the server stamped the frame at the adapter."""
from __future__ import annotations

from typing import Any, Iterable, NamedTuple, Optional, Sequence, Tuple, Union

CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_ERR_FLAG = 0x20000000
CAN_SFF_MASK = 0x000007FF
CAN_EFF_MASK = 0x1FFFFFFF
CAN_ERR_MASK = 0x1FFFFFFF

# Frame.flags
F_FD = 0x01    # a CAN FD frame
F_BRS = 0x02   # CAN FD: the data phase ran at the data bit rate
F_ESI = 0x04   # CAN FD: its sender was error passive
F_TX = 0x08    # the server's adapter sent it: the echo of a completed transmission
F_RAW_DLC_SHIFT = 4  # bits 4..7: the DLC 9..15 a classic frame of 8 bytes carried
F_RAW_DLC = 0x0F << F_RAW_DLC_SHIFT

FD_LENGTHS = (0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64)

ORIGIN_BUS = 0     # Frame.origin: received from another node
ORIGIN_LOCAL = -1  # sent through the adapter by another program of the server's computer

Filter = Tuple[int, int]  # (can_id, mask): matches when frame.can_id & mask == can_id & mask


class Frame(NamedTuple):
    """A frame of the bus, as the server delivered it."""
    seq: int      # per bus, from 1: one more for every frame the server hands out
    ts: int       # ns since the epoch (server clock): received, or its transmission completed
    hw: int       # ns on the adapter's own clock, 0 when the adapter gives none
    can_id: int   # the identifier with CAN_EFF_FLAG / CAN_RTR_FLAG / CAN_ERR_FLAG
    flags: int    # F_*
    length: int   # payload bytes 0..8 (classic, the DLC of a remote request), 0..64 (FD)
    data: bytes   # the payload; empty for a remote request
    origin: int   # ORIGIN_BUS, ORIGIN_LOCAL, or the server session whose request this is

    @property
    def id(self) -> int:
        """The identifier without its flag bits (an error frame: its error class bits)."""
        if self.can_id & CAN_ERR_FLAG:
            return self.can_id & CAN_ERR_MASK
        return self.can_id & (CAN_EFF_MASK if self.can_id & CAN_EFF_FLAG else CAN_SFF_MASK)

    @property
    def extended(self) -> bool:
        return bool(self.can_id & CAN_EFF_FLAG)

    @property
    def remote(self) -> bool:
        return bool(self.can_id & CAN_RTR_FLAG)

    @property
    def error(self) -> bool:
        return bool(self.can_id & CAN_ERR_FLAG)

    @property
    def fd(self) -> bool:
        return bool(self.flags & F_FD)

    @property
    def brs(self) -> bool:
        return bool(self.flags & F_BRS)

    @property
    def esi(self) -> bool:
        return bool(self.flags & F_ESI)

    @property
    def echo(self) -> bool:
        """The server's adapter sent this frame (a client of the server asked for it)."""
        return bool(self.flags & F_TX)

    @property
    def raw_dlc(self) -> int:
        """The DLC above 8 a classic frame carried (9..15), 0 when none."""
        return (self.flags >> F_RAW_DLC_SHIFT) & 0x0F

    @property
    def dlc(self) -> int:
        """The data length code the frame carried: a classic frame's DLC of 9..15 where it
        had one, else its length (a remote request's too); a CAN FD frame's code 0..15."""
        return dlc_of(self.flags, self.length)

    @property
    def time(self) -> float:
        """ts in seconds (server clock)."""
        return self.ts / 1e9

    @classmethod
    def from_wire(cls, w: Any) -> Frame:
        """From a stream.WireFrame (a remote request's zero padding taken off)."""
        data = b"" if w.can_id & CAN_RTR_FLAG else w.data
        return cls(w.seq, w.ts, w.hw, w.can_id, w.flags, w.length, data, w.origin)

    def to_json(self) -> dict[str, Any]:
        """The JSON form of the server's REST API."""
        return {"seq": self.seq, "ts": str(self.ts), "hw": str(self.hw), "id": fmt_id(self.can_id),
                "rtr": self.remote, "fd": self.fd, "brs": self.brs, "esi": self.esi,
                "err": self.error, "tx": self.echo, "origin": self.origin, "len": self.length,
                "dlc": self.dlc, "data": self.data.hex().upper()}

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> Frame:
        can_id = parse_id(str(d.get("id", "0")))
        if d.get("rtr"):
            can_id |= CAN_RTR_FLAG
        if d.get("err"):
            can_id = (can_id & CAN_ERR_MASK) | CAN_ERR_FLAG
        flags = ((F_FD if d.get("fd") else 0) | (F_BRS if d.get("brs") else 0)
                 | (F_ESI if d.get("esi") else 0) | (F_TX if d.get("tx") else 0))
        data = bytes.fromhex(str(d.get("data") or ""))
        length = int(d.get("len", len(data)))
        dlc = int(d.get("dlc") or 0)
        if not flags & F_FD and length == 8 and 8 < dlc <= 15:
            flags |= dlc << F_RAW_DLC_SHIFT
        return cls(int(d.get("seq", 0)), int(d.get("ts", 0)), int(d.get("hw", 0)), can_id, flags,
                   length, b"" if can_id & CAN_RTR_FLAG else data, int(d.get("origin", 0)))


class Outgoing(NamedTuple):
    """A frame to send. Build one with outgoing() or parse one with candump.parse_frame()."""
    can_id: int           # with CAN_EFF_FLAG for 29 bits, CAN_RTR_FLAG for a remote request
    data: bytes = b""
    flags: int = 0        # F_FD, F_BRS; a classic data frame of 8 bytes: a DLC of 9..15 in
    #                       bits 4..7 (F_RAW_DLC; the bus must run cc-len8-dlc)
    length: int = -1      # -1: len(data); a remote request: its DLC
    gap_us: int = 0       # not before this long after this session's previous frame went out
    max_age_ms: int = 0   # given up when not sent within this long (0: the bus's setting)

    def checked(self) -> Outgoing:
        """This frame with its length worked out; ValueError when it cannot be sent."""
        if self.can_id & CAN_ERR_FLAG:
            raise ValueError("error frames cannot be sent")
        if self.flags & ~(F_FD | F_BRS | F_RAW_DLC):
            raise ValueError("only the CAN FD, bit rate switch and raw DLC flags can be sent")
        if self.flags & F_BRS and not self.flags & F_FD:
            raise ValueError("bit rate switch is a CAN FD setting")
        plain = self.can_id & ~(CAN_EFF_FLAG | CAN_RTR_FLAG)
        if plain > (CAN_EFF_MASK if self.can_id & CAN_EFF_FLAG else CAN_SFF_MASK):
            raise ValueError(f"identifier {plain:X} is too large for its format")
        fd = bool(self.flags & F_FD)
        data = bytes(self.data)
        if self.can_id & CAN_RTR_FLAG:
            if fd:
                raise ValueError("CAN FD has no remote requests")
            length = len(data) if self.length < 0 else self.length
            if not 0 <= length <= 8:
                raise ValueError("a remote request has a DLC of 0 to 8")
            data = b""
        else:
            length = len(data) if self.length < 0 else self.length
            if length < len(data):
                raise ValueError("more data than the length says")
            if fd and length not in FD_LENGTHS and length < 64:
                length = fd_length(length)
            if not len_ok(length, fd):
                raise ValueError("a classic frame carries 0 to 8 bytes, CAN FD 0 to 64"
                                 if not fd else "a CAN FD frame carries at most 64 bytes")
            data = data.ljust(length, b"\0")
        raw = (self.flags >> F_RAW_DLC_SHIFT) & 0x0F
        if raw and (fd or self.can_id & CAN_RTR_FLAG or length != 8 or raw < 9):
            raise ValueError("a DLC of 9 to 15 is for a classic data frame of 8 bytes")
        if not 0 <= self.gap_us <= 0xFFFFFFFF or not 0 <= self.max_age_ms <= 0xFFFFFFFF:
            raise ValueError("gap_us and max_age_ms must fit 32 bits")
        return self._replace(data=data, length=length)

    def to_json(self) -> dict[str, Any]:
        """The JSON form of the server's REST API ("dlc" for a DLC of 9..15)."""
        f = self.checked()
        out = {"id": fmt_id(f.can_id), "rtr": bool(f.can_id & CAN_RTR_FLAG),
               "fd": bool(f.flags & F_FD), "brs": bool(f.flags & F_BRS), "len": f.length,
               "data": f.data.hex().upper()}
        if f.flags & F_RAW_DLC:
            out["dlc"] = (f.flags >> F_RAW_DLC_SHIFT) & 0x0F
        return out


class TxResult(NamedTuple):
    """What became of an Outgoing frame: result "sent" (with the echo's seq and stamps),
    a refusal code of the server ("tx-disabled", "locked", "queue-full", ...), "expired",
    "flushed", "failed", or, from this client, "timeout" (no answer in time) and
    "disconnected" (the connection ended first: it may or may not have been sent)."""
    ref: int
    result: str
    seq: int = 0
    ts: int = 0
    hw: int = 0
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.result == "sent"


class Event(NamedTuple):
    """Something the stream says besides frames. kind: "lost" {count, where: "server" |
    "client"}, "gap" {after_seq, first_seq, missed} (frames that could not be fetched again
    after a reconnect; reset: the bus started anew; filtered: `missed` counts frames the
    filter would have left out too, so it is "at most"), "periodic" {can_id, state, error} (a
    periodic frame after a reconnect: "waiting" to be taken again, "running" again,
    "dropped"), "disconnected" {reason}, "reconnected" {after_seq}, "state",
    "settings", "lock" (as the server sends them), "closed" {reason} (no more frames)."""
    kind: str
    data: dict


Item = Union[Frame, Event]


def outgoing(can_id: Union[int, str], data: Union[bytes, Iterable[int]] = b"", *,
             extended: Optional[bool] = None, fd: bool = False, brs: bool = False,
             remote: bool = False, length: Optional[int] = None, gap_us: int = 0,
             max_age_ms: int = 0, dlc: Optional[int] = None) -> Outgoing:
    """A frame to send. can_id: a number (29-bit when above 7FF or extended=True) or the
    text form "123" / "18DAF110x". dlc: 9..15 for a classic frame of 8 bytes that carries
    that DLC (the bus must run cc-len8-dlc; else refused with raw-dlc-off)."""
    if isinstance(can_id, str):
        cid = parse_id(can_id)
        if extended:
            cid |= CAN_EFF_FLAG
    else:
        cid = int(can_id)
        if extended or (extended is None and (cid & ~(CAN_EFF_FLAG | CAN_RTR_FLAG)) > CAN_SFF_MASK):
            cid |= CAN_EFF_FLAG
    if remote:
        cid |= CAN_RTR_FLAG
    flags = (F_FD if fd or brs else 0) | (F_BRS if brs else 0)
    if dlc is not None and dlc > 8:
        if dlc > 15:
            raise ValueError("a DLC is at most 15")
        flags |= dlc << F_RAW_DLC_SHIFT
    return Outgoing(cid, bytes(data), flags, -1 if length is None else length, gap_us,
                    max_age_ms).checked()


def len_ok(length: int, fd: bool) -> bool:
    return length in FD_LENGTHS if fd else 0 <= length <= 8


def dlc_of(flags: int, length: int) -> int:
    """The data length code of a frame: a classic frame's DLC of 9..15 where it carried
    one, else its length (at most 8); a CAN FD frame's code (0..15)."""
    if flags & F_FD:
        return FD_LENGTHS.index(length) if length in FD_LENGTHS else 15
    raw = (flags >> F_RAW_DLC_SHIFT) & 0x0F
    return raw if raw > 8 and length == 8 else min(length, 8)


def fd_length(length: int) -> int:
    """The shortest CAN FD payload length that holds `length` bytes (64 at most)."""
    for n in FD_LENGTHS:
        if n >= length:
            return n
    return 64


def fmt_id(can_id: int) -> str:
    """"123" (11-bit), "18DAF110x" (29-bit); an error frame: its class bits as 11-bit."""
    if can_id & CAN_EFF_FLAG and not can_id & CAN_ERR_FLAG:
        return f"{can_id & CAN_EFF_MASK:08X}x"
    if can_id & CAN_ERR_FLAG:
        return f"{can_id & CAN_ERR_MASK:03X}"
    return f"{can_id & CAN_SFF_MASK:03X}"


def parse_id(text: str) -> int:
    """The identifier fmt_id writes ("0x" in front allowed); CAN_EFF_FLAG for "…x"."""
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


def matches(filters: Sequence[Filter], can_id: int) -> bool:
    """Whether an identifier (with its flag bits) passes (id, mask) filters, OR-ed; no
    filters pass everything."""
    if not filters:
        return True
    return any((can_id & mask) == (fid & mask) for fid, mask in filters)
