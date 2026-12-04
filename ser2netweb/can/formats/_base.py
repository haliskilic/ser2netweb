"""What the file formats share: the record a reader yields, the streaming writer, the
encoder a writer (or a live service) turns frames into bytes with, channel numbers, and
exact time stamps as text.

Every writer is fed batches (``write(frames, bus)``) and finished with ``close()``; each
file it makes stands on its own (header and trailer), so a recorder that rotates closes
one writer and opens the next. Every reader iterates ``Record``s and counts what it could
not read (``skipped``, the first few reasons in ``problems``): a broken line never stops
a file, and is never dropped without a trace."""
from __future__ import annotations

import os
import time
from typing import IO, Any, BinaryIO, ClassVar, Iterable, Iterator, NamedTuple, Sequence, Union

from ..frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, F_BRS,
                     F_ESI, F_FD, F_RAW_DLC_SHIFT, F_TX, FD_LENGTHS, ORIGIN_BUS, ORIGIN_LOCAL, Frame,
                     raw_dlc)

Source = Union[str, "os.PathLike[str]", BinaryIO, IO[bytes]]

# linux/can/error.h: the class an error frame has when a file says no more than "error"
CAN_ERR_BUSERROR = 0x00000080
CAN_ERR_DLC = 8                  # an error frame always has 8 data bytes
MAX_LINE = 8192                  # longest text line read (a CAN FD line of ASC is ~ 300)
MAX_PROBLEMS = 20                # reasons kept per reader (all of them are counted)
# a time in a file is at most this many ns from the epoch (int64: the years 1678..2262);
# anything further is no time of a CAN log, and would make every frame carry a huge int
TIME_MAX = 1 << 63
_SECOND = 1_000_000_000


class FormatError(ValueError):
    """A file that is not of the format at all (a single bad line or block is skipped and
    counted instead)."""


class FormatUnavailable(RuntimeError):
    """A format that needs an optional package that is not installed (str: what to do)."""


class Record(NamedTuple):
    frame: Frame
    bus: str      # the bus (interface, channel) the file names for it; "" when it names none


# --------------------------------------------------------------------------- time as text
def ns_text(ns: int, digits: int = 6) -> str:
    """Seconds as text with `digits` decimals, cut (not rounded) and exact:
    ns_text(1700000000123456789) == "1700000000.123456"."""
    sign = "-" if ns < 0 else ""
    ns = abs(ns)
    whole, frac = divmod(ns, _SECOND)
    if digits <= 0:
        return f"{sign}{whole}"
    return f"{sign}{whole}.{frac // 10 ** (9 - digits):0{digits}d}"


def parse_decimal(text: str, unit: int = _SECOND) -> int:
    """A decimal number of some unit as an exact count of ns: parse_decimal("1.5") ==
    1500000000, parse_decimal("2.25", 1_000_000) == 2250000 (ms). Digits finer than a ns
    are cut. Raises ValueError for anything that is not [-]digits[.digits], and for a time
    TIME_MAX ns or more away from 0."""
    t = text.strip()
    negative = t.startswith("-")
    if t[:1] in "+-":
        t = t[1:]
    whole, dot, frac = t.partition(".")
    if not (whole or frac) or not (whole.isdigit() or not whole) or not (frac.isdigit() or not frac):
        raise ValueError(f"not a decimal number: {text!r}")
    if not whole.isascii() or not frac.isascii():
        raise ValueError(f"not a decimal number: {text!r}")
    if len(whole.lstrip("0")) > 19:          # (10**19 of any unit is past TIME_MAX ns)
        raise ValueError(f"time out of range: {text!r}")
    value = int(whole or "0") * unit
    if frac:
        digits = len(str(unit)) - 1          # unit is a power of ten
        frac = frac[:digits].ljust(digits, "0")
        value += int(frac)
    if value >= TIME_MAX:
        raise ValueError(f"time out of range: {text!r}")
    return -value if negative else value


# --------------------------------------------------------------------------- frames
def dlc_code(frame: Frame) -> int:
    """The DLC a frame went with: its raw DLC 9..15 (classic), the code of its length (FD),
    else its length."""
    raw = raw_dlc(frame.flags)
    if raw:
        return raw
    if frame.flags & F_FD:
        return FD_LENGTHS.index(frame.length) if frame.length in FD_LENGTHS else 15
    return frame.length


def dlc_length(code: int, fd: bool) -> int:
    """The payload length of a DLC (0..15)."""
    if code <= 8:
        return code
    return FD_LENGTHS[min(code, 15)] if fd else 8


def make_frame(seq: int, ts: int, can_id: int, *, fd: bool = False, brs: bool = False,
               esi: bool = False, tx: bool = False, data: bytes = b"", length: int | None = None,
               dlc: int = 0, origin: int | None = None, hw: int = 0) -> Frame:
    """A Frame from what a file says about it, made consistent: a remote request has no
    data (its length is the one it asks for), an error frame 8 bytes, an FD payload is
    padded to a length CAN FD has, a classic one cut at 8; `dlc` 9..15 of a classic frame
    with 8 bytes is kept in the flags."""
    flags = 0
    if can_id & CAN_ERR_FLAG:
        can_id = CAN_ERR_FLAG | (can_id & CAN_EFF_MASK)
        data = bytes(data[:CAN_ERR_DLC]).ljust(CAN_ERR_DLC, b"\x00")
        n = CAN_ERR_DLC
    elif can_id & CAN_RTR_FLAG:
        fd = brs = esi = False
        n = min(8, length if length is not None else len(data))
        data = b""
    elif fd:
        n = len(data) if length is None else length
        n = next((x for x in FD_LENGTHS if x >= n), 64)
        data = bytes(data[:n]).ljust(n, b"\x00")
    else:
        brs = esi = False
        n = min(8, len(data) if length is None else length)
        data = bytes(data[:n]).ljust(n, b"\x00")
    if fd and not can_id & CAN_ERR_FLAG:
        flags |= F_FD | (F_BRS if brs else 0) | (F_ESI if esi else 0)
    if not flags & F_FD and n == 8 and 8 < dlc <= 15:
        flags |= dlc << F_RAW_DLC_SHIFT
    if tx:
        flags |= F_TX
    if origin is None:
        origin = ORIGIN_LOCAL if tx else ORIGIN_BUS
    return Frame(seq, ts, hw, can_id, flags, n, data, origin)


def id_text(can_id: int, digits_std: int = 3, digits_ext: int = 8) -> str:
    """The identifier in hex without its flags, zero-padded as the format wants."""
    if can_id & CAN_EFF_FLAG:
        return f"{can_id & CAN_EFF_MASK:0{digits_ext}X}"
    return f"{can_id & CAN_SFF_MASK:0{digits_std}X}"


# --------------------------------------------------------------------------- channels
class Channels:
    """Channel numbers for bus names, for formats that number their channels (ASC, TRC,
    BLF: from 1). A name that is a number keeps it while it is free; any other name gets
    the next free number in the order the names come."""

    def __init__(self, names: Iterable[str] = (), first: int = 1, last: int = 0xFFFF) -> None:
        self.first, self.last = first, last
        self.by_name: dict[str, int] = {}
        for name in names:
            self.number(name)

    def number(self, name: str) -> int:
        n = self.by_name.get(name)
        if n is not None:
            return n
        used = set(self.by_name.values())
        if name.isdigit() and name.isascii() and self.first <= int(name) <= self.last \
                and int(name) not in used:
            n = int(name)
        else:
            n = self.first
            while n in used and n < self.last:
                n += 1
        self.by_name[name] = n
        return n

    def items(self) -> list[tuple[int, str]]:
        return sorted((n, name) for name, n in self.by_name.items())


# --------------------------------------------------------------------------- encoding
class Encoder:
    """Frames into the bytes of one file, piece by piece: what a Writer puts into a file
    and a live service sends to its clients as it goes.

    ``head()`` gives the start of the file (once; ``encode`` calls it when nobody did,
    with the first frame's time as the start), ``encode(frames, bus)`` the frames,
    ``tail()`` the end. `start_ns`: the time the file's relative times count from (None:
    the first frame's; a head() before any frame takes the time of the call); `buses`:
    buses to announce in the header, in this order."""

    name: ClassVar[str] = ""
    extension: ClassVar[str] = ""
    media_type: ClassVar[str] = "application/octet-stream"

    def __init__(self, *, start_ns: int | None = None, buses: Sequence[str] = ()) -> None:
        self.start_ns = start_ns
        self.buses = list(buses)
        self.count = 0           # frames encoded
        self._headed = False
        self._tailed = False
        self._early: list[str] = []   # notes before the start time is known (note())

    @property
    def t0(self) -> int:
        """The time the file's relative times count from (once the header is out)."""
        return self.start_ns if self.start_ns is not None else 0

    def head(self) -> bytes:
        if self._headed:
            return b""
        self._headed = True
        if self.start_ns is None:
            self.start_ns = time.time_ns()
        early, self._early = self._early, []
        return self._head() + b"".join(self._note(text) for text in early)

    def encode(self, frames: Iterable[Frame], bus: str = "") -> bytes:
        out: list[bytes] = []
        for f in frames:
            if not self._headed:
                if self.start_ns is None:
                    self.start_ns = self._start_for(f.ts)
                out.append(self.head())
            out.append(self._frame(f, bus))
            self.count += 1
        return b"".join(out)

    def tail(self) -> bytes:
        if self._tailed:
            return b""
        self._tailed = True
        return self.head() + self._tail()

    def note(self, text: str) -> bytes:
        """A comment with `text` (on one line), in turn with the frames, in a format that
        has comments (``notes``: candump "#", ASC "//", TRC ";"; pcapng puts it on the next
        packet), else b"". Readers of this package skip them; a recorder says with one
        how many frames are missing.

        A note before the first frame (and with no start_ns) waits for that frame: its
        time is the file's start, so the header can't be written yet. It comes right after
        the header (at close() when no frame comes)."""
        if not self.notes or self._tailed:
            return b""
        line = " ".join(str(text).split())
        if not line:
            return b""
        if not self._headed and self.start_ns is None:
            self._early.append(line)
            return b""
        return self.head() + self._note(line)

    # for the formats
    notes: ClassVar[bool] = False   # the format has comment lines (note())

    def _note(self, text: str) -> bytes:
        return b""

    def _start_for(self, ts: int) -> int:
        return ts

    def _head(self) -> bytes:
        return b""

    def _frame(self, frame: Frame, bus: str) -> bytes:
        raise NotImplementedError

    def _tail(self) -> bytes:
        return b""


class Writer:
    """A file of one format, written as the frames come: ``write(frames, bus)`` as often
    as wanted, ``close()`` at the end (also on leaving a ``with`` block). `out` is a path
    (created, or replaced) or a binary file object (left open by close()).

    ``size`` (bytes written) and ``count`` (frames) are what a rotating recorder looks at."""

    size: int = 0
    closed: bool = False

    @property
    def count(self) -> int:
        raise NotImplementedError

    def head(self) -> None:
        """Write the header now (else it comes with the first frames)."""

    def write(self, frames: Iterable[Frame], bus: str = "") -> None:
        raise NotImplementedError

    def flush(self) -> None:
        pass

    def note(self, text: str) -> bool:
        """Put a comment into the file, in turn with the frames (Encoder.note); False when
        the format has none."""
        return False

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> Writer:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class EncodedWriter(Writer):
    """A Writer that puts what an Encoder makes into the file."""

    def __init__(self, out: Source, encoder: Encoder) -> None:
        self.encoder = encoder
        self._file: Any
        if isinstance(out, (str, os.PathLike)):
            self._file, self._owns_file = open(out, "wb"), True
        else:
            self._file, self._owns_file = out, False
        self.size = 0
        self.closed = False

    @property
    def count(self) -> int:
        return self.encoder.count

    def _put(self, data: bytes) -> None:
        if data:
            self._file.write(data)
            self.size += len(data)

    def head(self) -> None:
        self._put(self.encoder.head())

    def write(self, frames: Iterable[Frame], bus: str = "") -> None:
        if self.closed:
            raise ValueError("write to a closed CAN log writer")
        self._put(self.encoder.encode(frames, bus))

    def flush(self) -> None:
        self._file.flush()

    def note(self, text: str) -> bool:
        if self.closed or not self.encoder.notes:
            return False
        self._put(self.encoder.note(text))
        return True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self._put(self.encoder.tail())
            self._file.flush()
        finally:
            if self._owns_file:
                self._file.close()


# --------------------------------------------------------------------------- reading
def open_binary(source: Source) -> tuple[Any, bool]:
    """(binary file object, whether the caller must close it)."""
    if isinstance(source, (str, os.PathLike)):
        return open(source, "rb"), True
    return source, False


class Reader:
    """The frames of a file, in file order, as ``Record``s; iterate it once. Frames get
    sequence numbers 1, 2, ... unless the file keeps its own."""

    name: ClassVar[str] = ""

    def __init__(self, source: Source) -> None:
        self._file, self._owns_file = open_binary(source)
        self.skipped = 0
        self.problems: list[str] = []
        self._seq = 0

    def _skip(self, where: str, why: str) -> None:
        self.skipped += 1
        if len(self.problems) < MAX_PROBLEMS:
            self.problems.append(f"{where}: {why}" if where else why)

    def _next_seq(self, given: int = 0) -> int:
        self._seq = given if given > 0 else self._seq + 1
        return self._seq

    def __iter__(self) -> Iterator[Record]:
        try:
            yield from self._records()
        finally:
            self.close()

    def _records(self) -> Iterator[Record]:
        raise NotImplementedError

    def close(self) -> None:
        if self._owns_file:
            self._owns_file = False
            self._file.close()

    def __enter__(self) -> Reader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _lines(self) -> Iterator[tuple[int, str]]:
        """(line number, text without its line end) of a text file; an over-long line is
        skipped and counted."""
        n = 0
        while True:
            raw = self._file.readline(MAX_LINE)
            if not raw:
                return
            n += 1
            if len(raw) >= MAX_LINE and not raw.endswith(b"\n"):
                while True:               # the rest of the line
                    more = self._file.readline(MAX_LINE)
                    if not more or more.endswith(b"\n"):
                        break
                self._skip(f"line {n}", f"longer than {MAX_LINE} characters")
                continue
            text = raw.decode("utf-8", "replace")
            if n == 1 and text.startswith("﻿"):
                text = text[1:]
            yield n, text.rstrip("\r\n")
