"""CSV: one line per frame under a header line. ser2netweb's own columns:

    seq     the frame's sequence number on its bus (decimal)
    time    when it was received or sent: seconds since 1970-01-01 UTC, 9 decimals (ns)
    id      identifier in hex without flags: 3 digits (11-bit) or 8 (29-bit); for an error
            frame the error class bits of linux/can/error.h
    ext rtr fd brs esi err   1 or 0: 29-bit identifier, remote request, CAN FD frame, bit
            rate switch, error state indicator, error frame
    dir     rx (received) or tx (sent by this adapter)
    len     payload length (decimal; for a remote request the length it asks for)
    data    payload in hex, no separators (empty for a remote request)
    origin  0 the bus, -1 another program of the server, >0 the session that sent it
    bus     the bus's name
    dlc     the raw DLC 9..15 a classic frame of 8 bytes carried, else empty
    hw      ns on the adapter's own clock (empty: none)

The reader takes the columns by their names (any order; time and id at least), and also
reads python-can's CSV (timestamp,arbitration_id,extended,remote,error,dlc,data with
base64 data), which the writer writes with ``dialect="python-can"``."""
from __future__ import annotations

import base64
import binascii
import csv
import io
from typing import Iterable, Iterator

from ..frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                     F_TX, Frame, raw_dlc)
from ._base import Encoder, FormatError, Reader, Record, id_text, make_frame, ns_text, parse_decimal

COLUMNS = ("seq", "time", "id", "ext", "rtr", "fd", "brs", "esi", "err", "dir", "len", "data",
           "origin", "bus", "dlc", "hw")
PYTHON_CAN_COLUMNS = ("timestamp", "arbitration_id", "extended", "remote", "error", "dlc", "data")
# a spreadsheet would run a cell starting with one of these as a formula
_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _cell(text: str) -> str:
    return "'" + text if text.startswith(_FORMULA) else text


def _uncell(text: str) -> str:
    return text[1:] if text.startswith("'") and text[1:2] in _FORMULA and text[1:] else text


class CsvEncoder(Encoder):
    """`dialect`: "ser2netweb" (the columns above) or "python-can" (python-can's CSVWriter's:
    no CAN FD flags, no direction, time stamps as floats)."""

    name = "csv"
    extension = ".csv"
    media_type = "text/csv; charset=utf-8"

    def __init__(self, *, start_ns: int | None = None, buses: Iterable[str] = (),
                 dialect: str = "ser2netweb") -> None:
        super().__init__(start_ns=start_ns, buses=list(buses))
        if dialect not in ("ser2netweb", "python-can"):
            raise ValueError(f"unknown CSV dialect: {dialect}")
        self.dialect = dialect

    def _row(self, cells: list[str]) -> bytes:
        out = io.StringIO()
        csv.writer(out, lineterminator="\n").writerow(cells)
        return out.getvalue().encode()

    def _head(self) -> bytes:
        return self._row(list(PYTHON_CAN_COLUMNS if self.dialect == "python-can" else COLUMNS))

    def _frame(self, frame: Frame, bus: str) -> bytes:
        f, can_id = frame.flags, frame.can_id
        err = bool(can_id & CAN_ERR_FLAG)
        rtr = bool(can_id & CAN_RTR_FLAG) and not err
        if self.dialect == "python-can":
            return self._row([repr(frame.ts / 1e9), hex(can_id & CAN_EFF_MASK),
                              "1" if can_id & CAN_EFF_FLAG and not err else "0", "1" if rtr else "0",
                              "1" if err else "0", str(raw_dlc(f) or frame.length),
                              base64.b64encode(frame.data).decode()])
        ident = f"{can_id & CAN_EFF_MASK:08X}" if err else id_text(can_id)
        return self._row([
            str(frame.seq), ns_text(frame.ts, 9), ident,
            "1" if can_id & CAN_EFF_FLAG and not err else "0", "1" if rtr else "0",
            "1" if f & F_FD else "0", "1" if f & F_BRS else "0", "1" if f & F_ESI else "0",
            "1" if err else "0", "tx" if f & F_TX else "rx", str(frame.length),
            frame.data.hex().upper(), str(frame.origin), _cell(bus),
            str(raw_dlc(f)) if raw_dlc(f) else "", str(frame.hw) if frame.hw else ""])


def _flag(row: dict[str, str], key: str) -> bool:
    return row.get(key, "").strip().lower() in ("1", "true", "yes", "x")


class CsvReader(Reader):
    name = "csv"

    def _records(self) -> Iterator[Record]:
        header: list[str] | None = None
        python_can = False
        for n, line in self._lines():
            if not line.strip():
                continue
            try:
                cells = next(csv.reader([line]))
            except (csv.Error, StopIteration):
                self._skip(f"line {n}", "not a CSV line")
                continue
            if header is None:
                header = [c.strip().lower() for c in cells]
                python_can = tuple(header) == PYTHON_CAN_COLUMNS
                if not python_can and not {"time", "id"} <= set(header):
                    raise FormatError("a CSV file of CAN frames needs the columns time and id "
                                      "(or python-can's timestamp,arbitration_id,...)")
                continue
            row = dict(zip(header, cells, strict=False))
            try:
                frame, bus = self._python_can(row) if python_can else self._own(row)
            except (ValueError, OverflowError, binascii.Error) as e:
                self._skip(f"line {n}", str(e) or "unreadable frame")
                continue
            except KeyError as e:   # (a row that ends before its time or id cell)
                self._skip(f"line {n}", f"no {e.args[0]} cell")
                continue
            yield Record(frame, bus)

    def _own(self, row: dict[str, str]) -> tuple[Frame, str]:
        ts = parse_decimal(row["time"])
        text = row["id"].strip()
        if text[:2] in ("0x", "0X"):
            text = text[2:]
        value = int(text, 16)
        err, ext, rtr = _flag(row, "err"), _flag(row, "ext") or len(text) > 3, _flag(row, "rtr")
        if err:
            can_id = CAN_ERR_FLAG | (value & CAN_EFF_MASK)
        elif value > (CAN_EFF_MASK if ext else 0x7FF):
            raise ValueError(f"identifier out of range: {row['id']}")
        else:
            can_id = value | (CAN_EFF_FLAG if ext else 0) | (CAN_RTR_FLAG if rtr else 0)
        data = bytes.fromhex(row.get("data", "").replace(" ", ""))
        length = int(row["len"]) if row.get("len", "").strip() else None
        if length is not None and not 0 <= length <= 64:
            raise ValueError(f"bad length {length}")
        if length is not None and not rtr and length > len(data):
            raise ValueError(f"{len(data)} data bytes for length {length}")
        dlc = int(row["dlc"]) if row.get("dlc", "").strip() else 0
        origin = int(row["origin"]) if row.get("origin", "").strip() else None
        seq = int(row["seq"]) if row.get("seq", "").strip() else 0
        hw = int(row["hw"]) if row.get("hw", "").strip() else 0
        frame = make_frame(self._next_seq(seq), ts, can_id, fd=_flag(row, "fd"),
                           brs=_flag(row, "brs"), esi=_flag(row, "esi"),
                           tx=row.get("dir", "").strip().lower() == "tx", data=data,
                           length=length, dlc=dlc, origin=origin, hw=hw)
        return frame, _uncell(row.get("bus", ""))

    def _python_can(self, row: dict[str, str]) -> tuple[Frame, str]:
        try:
            ts = parse_decimal(row["timestamp"])
        except ValueError:          # repr() of a float: 1e-05
            ts = round(float(row["timestamp"]) * 1e9)
        value = int(row["arbitration_id"], 16)
        err, ext, rtr = _flag(row, "error"), _flag(row, "extended"), _flag(row, "remote")
        if err:
            can_id = CAN_ERR_FLAG | (value & CAN_EFF_MASK)
        elif value > (CAN_EFF_MASK if ext else 0x7FF):
            raise ValueError(f"identifier out of range: {row['arbitration_id']}")
        else:
            can_id = value | (CAN_EFF_FLAG if ext else 0) | (CAN_RTR_FLAG if rtr else 0)
        data = base64.b64decode(row.get("data", "").strip(), validate=True)
        dlc = int(row["dlc"]) if row.get("dlc", "").strip() else len(data)
        fd = len(data) > 8
        frame = make_frame(self._next_seq(), ts, can_id, fd=fd, data=data,
                           length=dlc if rtr else len(data), dlc=dlc)
        return frame, ""

