"""SLCAN (the Lawicel ASCII protocol of CANUSB / CAN232 and their clones) on TCP, default port
3333, with the CAN FD extension of the CANable 2 firmware: what python-can's slcan
interface speaks with channel="socket://host:port", and slcand through
`socat pty,link=/tmp/netcan0,raw tcp:host:port`.

Commands end with CR; the answer is CR (done) or BEL (refused), or a line of its own:

  Sn            the bit rate (S0 10k .. S8 1M, S9 83.3k): CR when the bus runs it, else BEL
  sxxyy         BTR registers: BEL (the bus is shared, its bit timing is not changed here)
  Yn            the CAN FD data bit rate in Mbit/s (Y2, Y5 ...): CR when the bus runs it
  O / L / C     open (receive, and send when the service lets clients send) / open listening
                only / close: for this connection, never for the adapter (shared)
  tiiildd..     an 11-bit frame (T: 29-bit, iiiiiiii; r / R: a remote request, l = length)
  diiiL.. Diii  a CAN FD frame (b / B: with bit rate switch), L = DLC 0..F
                answered z / Z (auto poll) when the hub took it, else BEL
  F             Fxx: status flags (error warning, error passive, bus-off, data overrun ...)
  V / N         Vhhss (versions) / Nxxxx (the bus's serial number: its id)
  Zn            Z1: frames carry a time stamp (ms 0..EA5F, as Lawicel adapters)
  Mxxxxxxxx     acceptance code / mask (m) of an SJA1000 for this connection, dual filter
                mode (W0, Lawicel's default) or single (W1); M0 / M1 of CANable: normal /
                listen only
  X1, U.., A1   accepted (X0, P, A: polling, BEL: frames are always sent as they come)

Frames to the client: t / T / r / R / d / D / b / B lines (with the time stamp after Z1),
CR at the end. Error frames are not sent (F tells the bus state)."""
from __future__ import annotations

import string
from typing import Any

from ..backend import BusSettings
from ..config import bus_settings
from ..frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_RTR_FLAG, CAN_SFF_MASK, F_BRS, F_FD,
                     FD_LENGTHS, Frame, TxRequest)
from .base import NOTHING, TcpClient, TcpService

CR, BEL = b"\r", b"\x07"
MAX_LINE = 256
BITRATES = {0: 10000, 1: 20000, 2: 50000, 3: 100000, 4: 125000, 5: 250000, 6: 500000,
            7: 750000, 8: 1000000, 9: 83333}
VERSION = "V1010"
_HEX = frozenset(string.hexdigits)
# F: the status flags of a Lawicel adapter
F_TX_FULL, F_WARNING, F_OVERRUN, F_PASSIVE, F_BUS_ERROR = 0x02, 0x04, 0x08, 0x20, 0x80


def frame_line(f: Frame, timestamps: bool = False) -> bytes:
    """A frame as an SLCAN line (CR included)."""
    ext = bool(f.can_id & CAN_EFF_FLAG)
    ident = f"{f.can_id & CAN_EFF_MASK:08X}" if ext else f"{f.can_id & CAN_SFF_MASK:03X}"
    if f.flags & F_FD:
        letter = ("B" if ext else "b") if f.flags & F_BRS else ("D" if ext else "d")
        dlc = FD_LENGTHS.index(f.length) if f.length in FD_LENGTHS else 15
        line = f"{letter}{ident}{dlc:X}{f.data.hex().upper()}"
    elif f.can_id & CAN_RTR_FLAG:
        line = f"{'R' if ext else 'r'}{ident}{min(f.length, 8)}"
    else:
        line = f"{'T' if ext else 't'}{ident}{min(f.length, 8)}{f.data[:8].hex().upper()}"
    if timestamps:
        line += f"{(f.ts // 1_000_000) % 60000:04X}"
    return line.encode("ascii") + CR


def parse_frame(line: str) -> TxRequest:
    """The frame of a t/T/r/R/d/D/b/B command. Raises ValueError."""
    kind = line[0]
    ext = kind in "TRDB"
    width = 8 if ext else 3
    ident, dlc_text, data_text = line[1:1 + width], line[1 + width:2 + width], line[2 + width:]
    if len(ident) != width or len(dlc_text) != 1 or not set(ident + dlc_text) <= _HEX:
        raise ValueError("malformed frame")
    can_id = int(ident, 16)
    if can_id > (CAN_EFF_MASK if ext else CAN_SFF_MASK):
        raise ValueError("identifier out of range")
    if ext:
        can_id |= CAN_EFF_FLAG
    dlc = int(dlc_text, 16)
    if kind in "rR":
        if dlc > 8 or data_text:
            raise ValueError("malformed remote frame")
        return TxRequest(0, can_id | CAN_RTR_FLAG, 0, dlc, b"", 0, 0)
    fd = kind in "dDbB"
    if not fd and dlc > 8:
        raise ValueError("DLC out of range")
    length = FD_LENGTHS[dlc] if fd else dlc
    if len(data_text) != 2 * length or not set(data_text) <= _HEX:
        raise ValueError("the data does not match the DLC")
    flags = (F_FD | (F_BRS if kind in "bB" else 0)) if fd else 0
    return TxRequest(0, can_id, flags, length, bytes.fromhex(data_text), 0, 0)


def accepts(code: int, mask: int, single: bool, f: Frame) -> bool:
    """Whether an SJA1000 acceptance filter (Mxxxxxxxx / mxxxxxxxx: AC0..AC3 / AM0..AM3,
    a mask bit 1 = don't care) passes a frame, in dual or single filter mode."""
    if mask == 0xFFFFFFFF:
        return True
    rtr = 1 if f.can_id & CAN_RTR_FLAG else 0
    data = b"" if rtr else f.data
    if f.can_id & CAN_EFF_FLAG:
        bits = ((f.can_id & CAN_EFF_MASK) << 3) | (rtr << 2)
        if single:
            return ((bits ^ code) & ~mask & 0xFFFFFFFC) == 0
        top = bits >> 16
        return (((top ^ (code >> 16)) & ~(mask >> 16) & 0xFFFF) == 0
                or ((top ^ code) & ~mask & 0xFFFF) == 0)
    ident = f.can_id & CAN_SFF_MASK
    b0, b1 = ident >> 3, ((ident & 7) << 5) | (rtr << 4)
    if single:
        word = (b0 << 24) | (b1 << 16)
        care = 0xFFF00000
        if data:
            word |= data[0] << 8
            care |= 0xFF00
        if len(data) > 1:
            word |= data[1]
            care |= 0xFF
        return ((word ^ code) & ~mask & care) == 0
    ac, am = code.to_bytes(4, "big"), mask.to_bytes(4, "big")
    one = ((b0 ^ ac[0]) & ~am[0] & 0xFF) == 0 and ((b1 ^ ac[1]) & ~am[1] & 0xF0) == 0
    if one and data:
        one = (((data[0] >> 4) ^ ac[1]) & ~am[1] & 0x0F) == 0 and \
            (((data[0] & 0x0F) ^ ac[3]) & ~am[3] & 0x0F) == 0
    two = ((b0 ^ ac[2]) & ~am[2] & 0xFF) == 0 and ((b1 ^ ac[3]) & ~am[3] & 0xF0) == 0
    return one or two


class SlcanClient(TcpClient):
    want_errors = False
    start_filters = NOTHING

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        self.opened = ""           # "" closed, "O" open, "L" listening only
        self.timestamps = False
        self.code, self.mask = 0, 0xFFFFFFFF
        self.single = False        # W1: single filter mode
        self.silent = False        # CANable M1: the next O listens only
        self.overrun = False
        self._buf = bytearray()
        self._skip = False         # the rest of an overlong line

    def details(self) -> dict[str, Any]:
        return {"open": {"": "closed", "O": "open", "L": "listen-only"}[self.opened],
                "timestamps": self.timestamps,
                "acceptance": f"{self.code:08X}/{self.mask:08X}"}

    # ------------------------------------------------------------------ input
    def received(self, data: bytes) -> None:
        buf = self._buf
        buf += data
        while not self.closing:
            ends = [i for i in (buf.find(b"\r"), buf.find(b"\n")) if i >= 0]
            if not ends:
                if len(buf) > MAX_LINE:
                    buf.clear()
                    self._skip = True
                    self.send(self.bad("a line too long"))
                break
            end = min(ends)
            line = bytes(buf[:end])
            del buf[:end + 1]
            if self._skip:          # (the rest of a line too long)
                self._skip = False
            elif line:              # (empty lines: clients send a few to clear the line)
                self.send(self.command(line.decode("ascii", "replace")))

    def bad(self, why: str) -> bytes:
        self.error_seen()
        self.service.log_often(f"client {self.peer}: {why}")
        return BEL

    def command(self, line: str) -> bytes:
        c, rest = line[0], line[1:]
        if c in "tTrRdDbB":
            return self._transmit(line)
        if c == "O" and not rest:
            return self._open("L" if self.silent else "O")
        if c == "L" and not rest:
            return self._open("L")
        if c == "C" and not rest:
            if self.opened:
                self.opened = ""
                self.subscribe(NOTHING, want_errors=False)
            return CR
        if c == "S" and len(rest) == 1 and rest.isdigit():
            return CR if not self.opened and self._rate_matches(int(rest)) else BEL
        if c == "Y" and len(rest) == 1 and rest.isdigit():
            return CR if not self.opened and self._data_rate_matches(int(rest)) else BEL
        if c == "s":
            return BEL
        if c == "F" and not rest:
            return f"F{self._status():02X}".encode("ascii") + CR
        if c == "V" and not rest:
            return VERSION.encode("ascii") + CR
        if c == "N" and not rest:
            return f"N{self._serial()}".encode("ascii") + CR
        if c == "Z" and rest in ("0", "1"):
            self.timestamps = rest == "1"
            return CR
        if c in "Mm" and len(rest) == 8 and set(rest) <= _HEX:
            if c == "M":
                self.code = int(rest, 16)
            else:
                self.mask = int(rest, 16)
            return CR
        if c == "M" and rest in ("0", "1"):
            self.silent = rest == "1"
            return CR
        if c == "W" and rest in ("0", "1"):
            self.single = rest == "1"
            return CR
        if (c == "X" and rest == "1") or (c == "U" and len(rest) == 1 and rest.isdigit()):
            return CR
        if c == "A" and rest in ("0", "1"):
            return CR if (rest == "0") == self._one_shot() else BEL
        return BEL

    def _open(self, how: str) -> bytes:
        if self.opened:
            return BEL
        self.opened = how
        self.subscribe((), want_errors=False)
        return CR

    def _transmit(self, line: str) -> bytes:
        if self.opened != "O":
            return self.bad("a frame while the channel is not open for sending")
        try:
            request = parse_frame(line)
        except ValueError as e:
            return self.bad(f"{e}: {line[:40]}")
        if self.submit([request])[0] != "queued":
            return BEL
        return b"Z\r" if request.can_id & CAN_EFF_FLAG else b"z\r"

    # ------------------------------------------------------------------ the bus
    def _settings(self) -> BusSettings:
        """What the adapter runs, else what the bus is set to."""
        hub = self.service.hub
        actual = hub.link().settings if hub is not None else None
        if actual is not None:
            return actual
        bus = hub.bus if hub is not None else self.service.owner.bus
        return bus_settings(bus.bus) if bus is not None else BusSettings()

    def _rate_matches(self, n: int) -> bool:
        rate = self._settings().bitrate
        return abs(rate - BITRATES[n]) <= BITRATES[n] // 200

    def _data_rate_matches(self, n: int) -> bool:
        s = self._settings()
        return bool(s.fd) and s.data_bitrate == n * 1_000_000

    def _one_shot(self) -> bool:
        return bool(self._settings().one_shot)

    def _status(self) -> int:
        hub = self.service.hub
        flags = 0
        if hub is not None:
            state = hub.link().state
            if state == "error-warning":
                flags |= F_WARNING
            elif state == "error-passive":
                flags |= F_WARNING | F_PASSIVE
            elif state == "bus-off":
                flags |= F_WARNING | F_PASSIVE | F_BUS_ERROR
            if hub.snapshot()["tx"].get("stuck"):
                flags |= F_TX_FULL
        if self.overrun:
            flags |= F_OVERRUN
            self.overrun = False
        return flags

    def _serial(self) -> str:
        hub = self.service.hub
        text = "".join(c for c in (hub.bus.id if hub is not None else "") if c.isalnum())
        return (text.upper() + "0000")[:4]

    # ------------------------------------------------------------------ output
    def frames(self, batch: list[Frame]) -> bytes:
        if not self.opened:
            return b""
        code, mask, single, stamps = self.code, self.mask, self.single, self.timestamps
        out = [frame_line(f, stamps) for f in batch if accepts(code, mask, single, f)]
        self.count_out(len(out))
        return b"".join(out)

    def event(self, kind: str, data: dict[str, Any]) -> bytes:
        if kind == "lost":
            self.overrun = True
        return b""


class SlcanService(TcpService):
    name = "slcan"
    client_class = SlcanClient
