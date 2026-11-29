"""Vector ASC (CANalyzer / CANoe ASCII logging), as CANoe and python-can write it:

    date Sun Nov 29 10:00:00.123 am 2026
    base hex  timestamps absolute
    internal events logged
    // version 13.0.0
    Begin Triggerblock Sun Nov 29 10:00:00.123 am 2026
       0.000000 Start of measurement
       0.001000 1  123             Rx   d 8 DE AD BE EF 00 00 00 00
       0.002000 1  18DAF110x       Tx   d 2 01 02
       0.003000 1  123             Rx   r 4
       0.004000 1  ErrorFrame
       0.005000 CANFD   1 Rx      123                                  1 0 d 32 00 ... 0    0     3000 0 0 0 0 0
    End TriggerBlock

The times are seconds since the start of the measurement ("timestamps absolute"; with
"relative" each one counts from the line before). The date is local time to the ms, so
the writer also notes the exact start (and the bus name of each channel number) in "//"
comment lines that this reader prefers; other readers skip them."""
from __future__ import annotations

import datetime as dt
import re
from typing import Iterable, Iterator

from ..frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_TX, Frame
from ._base import (CAN_ERR_BUSERROR, Channels, Encoder, Reader, Record, Source, dlc_code,
                    dlc_length, id_text, make_frame, ns_text, parse_decimal)

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# what German CANoe installations write
_MONTH_ALIASES = {"Mär": 3, "Mrz": 3, "Mai": 5, "Okt": 10, "Dez": 12}
# CANFD lines: the flags column (BLF's CAN_FD_MESSAGE_64 flags)
ASC_FD_EDL, ASC_FD_BRS, ASC_FD_ESI, ASC_FD_RTR = 0x1000, 0x2000, 0x4000, 0x0010
_START_NOTE = "// ser2netweb start "       # + seconds since the epoch, 9 decimals
_BUS_NOTE = "// ser2netweb channel "      # + number = bus name
_MS = 1_000_000


def asc_date(ns: int, tz: dt.tzinfo | None = None) -> str:
    """CANoe's date: "Sun Nov 29 10:00:00.123 am 2026" (English whatever the locale; local
    time unless `tz`)."""
    t = dt.datetime.fromtimestamp(ns // 1_000_000_000, tz) if tz else \
        dt.datetime.fromtimestamp(ns // 1_000_000_000)
    ms = ns // _MS % 1000
    hour = t.hour % 12 or 12
    return (f"{_DAYS[t.weekday()]} {_MONTHS[t.month - 1]} {t.day:02d} {hour:02d}:{t.minute:02d}:"
            f"{t.second:02d}.{ms:03d} {'pm' if t.hour >= 12 else 'am'} {t.year}")


_DATE = re.compile(r"^\s*(?:\w+\s+)?(?P<mon>\w+)\s+(?P<day>\d{1,2})\s+(?P<h>\d{1,2}):(?P<m>\d{2}):"
                   r"(?P<s>\d{2})(?:\.(?P<frac>\d{1,9}))?(?:\s+(?P<ampm>[aApP][mM]))?\s+(?P<year>\d{4})\s*$")


def parse_asc_date(text: str, tz: dt.tzinfo | None = None) -> int:
    """ns since the epoch of a CANoe date (local time unless `tz`); ValueError if none."""
    m = _DATE.match(text)
    if not m:
        raise ValueError(f"not a date: {text!r}")
    mon = m["mon"]
    if mon.isdigit():
        month = int(mon)
    else:
        month = _MONTH_ALIASES.get(mon[:3].capitalize(), 0) or \
            (_MONTHS.index(mon[:3].capitalize()) + 1 if mon[:3].capitalize() in _MONTHS else 0)
    if not 1 <= month <= 12:
        raise ValueError(f"not a month: {mon!r}")
    hour = int(m["h"])
    if m["ampm"]:
        hour = hour % 12 + (12 if m["ampm"].lower() == "pm" else 0)
    t = dt.datetime(int(m["year"]), month, int(m["day"]), hour, int(m["m"]), int(m["s"]), tzinfo=tz)
    frac = (m["frac"] or "").ljust(9, "0")[:9]
    return int(t.timestamp()) * 1_000_000_000 + int(frac)


class AscEncoder(Encoder):
    """`tz`: the time zone of the date lines (None: this computer's)."""

    name = "asc"
    extension = ".asc"
    media_type = "text/plain; charset=utf-8"

    def __init__(self, *, start_ns: int | None = None, buses: Iterable[str] = (),
                 tz: dt.tzinfo | None = None) -> None:
        super().__init__(start_ns=start_ns, buses=list(buses))
        self.tz = tz
        self.channels = Channels(self.buses)
        self._noted: set[int] = set()

    def _start_for(self, ts: int) -> int:
        return ts - ts % _MS            # the date line has ms

    def _head(self) -> bytes:
        date = asc_date(self.t0, self.tz)
        lines = [f"date {date}", "base hex  timestamps absolute", "internal events logged",
                 "// version 13.0.0", f"{_START_NOTE}{ns_text(self.t0, 9)}"]
        for n, name in self.channels.items():
            lines.append(f"{_BUS_NOTE}{n} = {name}")
            self._noted.add(n)
        lines += [f"Begin Triggerblock {date}", f"{self._time(self.t0)} Start of measurement"]
        return ("\n".join(lines) + "\n").encode()

    def _time(self, ts: int) -> str:
        return f"{ns_text(max(0, ts - self.t0), 6):>11}"

    notes = True

    def _note(self, text: str) -> bytes:
        return f"// {text}\n".encode()

    def _frame(self, frame: Frame, bus: str) -> bytes:
        ch = self.channels.number(bus or "1")
        note = ""
        if ch not in self._noted:          # a bus that came after the header
            self._noted.add(ch)
            note = f"{_BUS_NOTE}{ch} = {bus or '1'}\n"
        t = self._time(frame.ts)
        direction = "Tx" if frame.flags & F_TX else "Rx"
        if frame.can_id & CAN_ERR_FLAG:
            return f"{note}{t} {ch}  ErrorFrame\n".encode()
        ident = id_text(frame.can_id, 1, 1) + ("x" if frame.can_id & CAN_EFF_FLAG else "")
        data = frame.data.hex(" ").upper()
        if frame.flags & F_FD:
            flags = ASC_FD_EDL | (ASC_FD_BRS if frame.flags & F_BRS else 0) | \
                (ASC_FD_ESI if frame.flags & F_ESI else 0)
            # ... data, message duration, bit count, flags, CRC, the four bit timings
            line = " ".join([f"{t} CANFD {ch:>3} {direction:<4} {ident:>8}  {'':>32}",
                             "1" if frame.flags & F_BRS else "0", "1" if frame.flags & F_ESI else "0",
                             f"{dlc_code(frame):x}", f"{frame.length:>2}"] + ([data] if data else []) +
                            [f"{0:>8}", f"{0:>4}", f"{flags:>8X}"] + [f"{0:>8}"] * 5)
        elif frame.can_id & CAN_RTR_FLAG:
            line = f"{t} {ch}  {ident:<15} {direction:<4} r {dlc_code(frame):x}"
        else:
            line = f"{t} {ch}  {ident:<15} {direction:<4} d {dlc_code(frame):x} {data}".rstrip()
        return f"{note}{line}\n".encode()

    def _tail(self) -> bytes:
        return b"End TriggerBlock\n"


class AscReader(Reader):
    """`tz`: the time zone the date lines are in (None: this computer's); only used when
    the file does not note its exact start."""

    name = "asc"

    def __init__(self, source: Source, tz: dt.tzinfo | None = None) -> None:
        super().__init__(source)
        self.tz = tz
        self.hex = True
        self.relative = False
        self.start_ns = 0
        self.bus_names: dict[str, str] = {}

    def _records(self) -> Iterator[Record]:
        exact = False
        last = 0                       # the previous event's time (relative time stamps)
        for n, line in self._lines():
            text = line.strip()
            if not text:
                continue
            low = text.lower()
            if text.startswith("//"):
                if text.startswith(_START_NOTE):
                    try:
                        self.start_ns = parse_decimal(text[len(_START_NOTE):])
                        exact = True
                    except ValueError:
                        pass
                elif text.startswith(_BUS_NOTE):
                    num, _, name = text[len(_BUS_NOTE):].partition("=")
                    if num.strip().isdigit() and name.strip():
                        self.bus_names[num.strip()] = name.strip()
                continue
            if low.startswith("date "):
                if not exact:
                    self.start_ns = self._date(text[5:], self.start_ns)
                continue
            if low.startswith("base "):
                words = low.split()
                self.hex = len(words) < 2 or words[1] != "dec"
                self.relative = "relative" in words
                continue
            if low.startswith("begin triggerblock"):
                if not exact:
                    self.start_ns = self._date(text[18:], self.start_ns)
                last = 0
                continue
            if low.startswith(("end triggerblock", "internal events", "no internal events")):
                continue
            first, _, rest = text.partition(" ")
            try:
                offset = parse_decimal(first)
            except ValueError:
                continue                    # not an event line
            if self.relative:
                offset += last
            last = offset
            rec = self._event(rest.split(), self.start_ns + offset, n)
            if rec is not None:
                yield rec

    def _date(self, text: str, fallback: int) -> int:
        try:
            return parse_asc_date(text, self.tz)
        except (ValueError, OverflowError, OSError):
            return fallback

    def _bus(self, ch: str) -> str:
        return self.bus_names.get(ch, ch)

    def _int(self, text: str) -> int:
        return int(text, 16 if self.hex else 10)

    def _id(self, text: str) -> int:
        ext = text[-1:] in ("x", "X")
        value = self._int(text[:-1] if ext else text)
        if value < 0 or value > (0x1FFFFFFF if ext else 0x7FF):
            raise ValueError(f"identifier out of range: {text}")
        return value | (CAN_EFF_FLAG if ext else 0)

    def _event(self, words: list[str], ts: int, n: int) -> Record | None:
        if len(words) < 2:
            return None
        where = f"line {n}"
        try:
            if words[0] == "CANFD":
                return self._fd(words[1:], ts, where)
            if not words[0].isdigit():
                return None                # statistics, J1939 TP, system variables, ...
            ch = words[0]
            if words[1].lower() == "errorframe":
                return Record(make_frame(self._next_seq(), ts, CAN_ERR_FLAG | CAN_ERR_BUSERROR),
                              self._bus(ch))
            if len(words) < 4 or words[2] not in ("Rx", "Tx", "TxRq"):
                return None                # chip state, bus statistics, ...
            if words[2] == "TxRq":
                return None                # a transmit request, not a frame on the bus
            can_id = self._id(words[1])
            tx = words[2] == "Tx"
            kind = words[3].lower()
            if kind == "r":
                dlc = int(words[4], 16) if len(words) > 4 and _is_hex(words[4]) else 0
                frame = make_frame(self._next_seq(), ts, can_id | CAN_RTR_FLAG, tx=tx,
                                   length=dlc_length(dlc, False), dlc=dlc)
                return Record(frame, self._bus(ch))
            if kind != "d" or len(words) < 5:
                return None
            dlc = self._int(words[4])
            if not 0 <= dlc <= 15:
                raise ValueError(f"bad DLC {words[4]}")
            length = dlc_length(dlc, False)
            data = bytes(self._int(b) for b in words[5:5 + length])
            if len(data) < length:
                raise ValueError(f"{len(data)} data bytes for DLC {dlc}")
            frame = make_frame(self._next_seq(), ts, can_id, tx=tx, data=data, dlc=dlc)
            return Record(frame, self._bus(ch))
        except (ValueError, IndexError) as e:
            self._skip(where, str(e) or "unreadable frame")
            return None

    def _fd(self, words: list[str], ts: int, where: str) -> Record | None:
        # channel dir id [name] brs esi dlc length data... [duration bits flags crc ...]
        ch, direction = words[0], words[1]
        if direction not in ("Rx", "Tx"):
            return None
        if words[2].lower() == "errorframe":
            return Record(make_frame(self._next_seq(), ts, CAN_ERR_FLAG | CAN_ERR_BUSERROR),
                          self._bus(ch))
        can_id = self._id(words[2])
        i = 3
        if not words[i].isdigit():          # the message's symbolic name
            i += 1
        brs, esi = words[i] == "1", words[i + 1] == "1"
        dlc = int(words[i + 2], 16)
        length = int(words[i + 3])
        if not 0 <= dlc <= 15 or not 0 <= length <= 64:
            raise ValueError(f"bad DLC {words[i + 2]} / length {words[i + 3]}")
        data = bytes(self._int(b) for b in words[i + 4:i + 4 + length])
        if len(data) < length:
            raise ValueError(f"{len(data)} data bytes for length {length}")
        rest = words[i + 4 + length:]
        fd = True
        flags = 0
        if len(rest) >= 3 and _is_hex(rest[2]):
            flags = int(rest[2], 16)
            fd = bool(flags & ASC_FD_EDL)
        tx = direction == "Tx"
        if not fd and flags & ASC_FD_RTR:
            frame = make_frame(self._next_seq(), ts, can_id | CAN_RTR_FLAG, tx=tx,
                               length=dlc_length(dlc, False), dlc=dlc)
        else:
            frame = make_frame(self._next_seq(), ts, can_id, fd=fd, brs=brs, esi=esi, tx=tx,
                               data=data, dlc=dlc)
        return Record(frame, self._bus(ch))


def _is_hex(text: str) -> bool:
    return bool(text) and text.isascii() and all(c in "0123456789abcdefABCDEF" for c in text)
