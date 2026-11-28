"""Vector BLF (binary logging format), read and written through python-can when it is
installed (imported only when a BLF file is asked for).

Kept: identifiers, remote requests, CAN FD with BRS / ESI, direction, the raw DLC 9..15 of a
classic frame, error frames (the linux/can/error.h class in the id, the 8 data bytes), and
time stamps to the µs. The bus of a frame becomes its channel number (1, 2, ...); BLF has no
channel names. python-can writes the file header (counts, start and stop time) when it
closes, which needs a seekable file."""
from __future__ import annotations

import os
from typing import Any, Iterable, Iterator

from ..frame import Frame
from . import _pycan
from ._base import Channels, FormatError, Reader, Record, Source, Writer


class _Borrowed:
    """A file object handed in by the caller: python-can closes the files it is given,
    this leaves the caller's open (flushed)."""

    def __init__(self, f: Any) -> None:
        self._f = f
        self.closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._f, name)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._f.flush()


class BlfWriter(Writer):
    """`compression_level`: zlib level 0..9 (-1: zlib's default)."""

    def __init__(self, out: Source, *, buses: Iterable[str] = (), compression_level: int = -1,
                 start_ns: int | None = None) -> None:
        can = _pycan.load("A BLF file")
        self._can = can
        self.channels = Channels(buses)
        # a path: python-can opens (and closes) it; a file object: it stays the caller's
        f: Any = os.fspath(out) if isinstance(out, (str, os.PathLike)) else _Borrowed(out)
        self._blf = can.BLFWriter(f, compression_level=compression_level)
        self._count = 0
        self.size = 0
        self.closed = False
        del start_ns    # BLF starts at its first frame

    @property
    def count(self) -> int:
        return self._count

    def head(self) -> None:
        pass

    def write(self, frames: Iterable[Frame], bus: str = "") -> None:
        if self.closed:
            raise ValueError("write to a closed CAN log writer")
        ch = self.channels.number(bus or "1") - 1        # python-can adds 1
        for f in frames:
            self._blf.on_message_received(_pycan.to_message(self._can, f, ch))
            self._count += 1
        try:
            self.size = int(self._blf.file_size())
        except (OSError, ValueError):
            pass

    def flush(self) -> None:
        pass             # python-can writes whole compressed containers

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.size = int(self._blf.file_size())
        except (OSError, ValueError):
            pass
        self._blf.stop()


class BlfReader(Reader):
    name = "blf"

    def __init__(self, source: Source) -> None:
        self._can = _pycan.load("A BLF file")
        super().__init__(source)

    def _records(self) -> Iterator[Record]:
        try:
            blf = self._can.BLFReader(_Borrowed(self._file))
        except Exception as e:   # python-can's BLFParseError, struct.error, ...
            raise FormatError(f"not a BLF file: {e}") from e
        it = iter(blf)
        while True:
            try:
                msg = next(it)
            except StopIteration:
                return
            except Exception as e:        # a broken object: python-can cannot go on after it
                self._skip("", f"BLF read stopped: {type(e).__name__}: {e}")
                return
            channel = msg.channel
            bus = str(channel + 1) if isinstance(channel, int) else str(channel or "")
            yield Record(_pycan.from_message(msg, self._next_seq()), bus)
