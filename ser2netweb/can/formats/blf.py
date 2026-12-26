"""Vector BLF (binary logging format): written through python-can when it is installed
(imported only when a BLF file is written), read here without it.

Kept: identifiers, remote requests, CAN FD with BRS / ESI, direction, the raw DLC 9..15 of a
classic frame, error frames (the linux/can/error.h class in the id, the 8 data bytes), and
time stamps to the µs. The bus of a frame becomes its channel number (1, 2, ...); BLF has no
channel names. python-can writes the file header (counts, start and stop time) when it
closes, which needs a seekable file.

A BLF file is a header and LOG_CONTAINER objects. Each container holds a piece of one stream
of objects, zlib-compressed or not (python-can and Vector's tools write pieces of 128 KiB);
an object may begin in one piece and end in the next. The reader takes the frames
(CAN_MESSAGE, CAN_MESSAGE2, CAN_FD_MESSAGE, CAN_FD_MESSAGE_64, CAN_ERROR_EXT) and passes
over the other objects. A file may come from anybody, so its sizes are not trusted: a
container is inflated to at most CONTAINER_MAX bytes (one that inflates to more is a
decompression bomb, and reading stops there with the reason), no object larger than that
is kept in memory, and the reader holds at most two pieces at a time."""
from __future__ import annotations

import datetime as dt
import os
import struct
import time
import zlib
from typing import Any, Iterable, Iterator

from ..frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, Frame
from . import _pycan
from ._base import (CAN_ERR_BUSERROR, CAN_ERR_DLC, Channels, FormatError, Reader, Record, Source,
                    Writer, make_frame)

# the layout (as python-can's can/io/blf.py has it, after Toby Lorenz' vector_blf)
_FILE_HEADER = struct.Struct("<4sLBBBBBBBBQQLL8H8H")   # "LOGG", header size, versions,
#                    sizes, object counts, start and stop time (SYSTEMTIME)
_OBJ = struct.Struct("<4sHHLL")          # "LOBJ", header size, header version, size, type
_OBJ_V1 = struct.Struct("<LHHQ")         # flags, client index, object version, time stamp
_OBJ_V2 = struct.Struct("<LBxHQ8x")      # flags, time stamp status, object version, time
#                                          stamp, original time stamp
_CONTAINER = struct.Struct("<H6xL4x")    # compression method, size uncompressed
_CAN_MSG = struct.Struct("<HBBL8s")      # channel, flags, DLC, id, data
_CAN_FD_MSG = struct.Struct("<HBBLLBBB5x64s")   # channel, flags, DLC, id, frame length, bit
#                                                 count, FD flags, valid bytes, data
_CAN_FD_MSG_64 = struct.Struct("<BBBBLLLLLLLHBBL")   # channel, DLC, valid bytes, tx count,
#   id, frame length, flags, bit rates (2), offsets of BRS and CRC delimiter, bit count,
#   direction, offset of extended data, CRC; the data follow
_CAN_ERROR_EXT = struct.Struct("<HHLBBBxLLH2x8s")   # channel, length, flags, ECC, position,
#                                                     DLC, frame length, id, flags, data

CAN_MESSAGE, LOG_CONTAINER, CAN_ERROR_EXT, CAN_MESSAGE2 = 1, 10, 73, 86
CAN_FD_MESSAGE, CAN_FD_MESSAGE_64 = 100, 101
_FRAME_TYPES = (CAN_MESSAGE, CAN_MESSAGE2, CAN_ERROR_EXT, CAN_FD_MESSAGE, CAN_FD_MESSAGE_64)
NO_COMPRESSION, ZLIB_DEFLATE = 0, 2
_ID_EXT = 0x80000000                     # an extended identifier
_REMOTE, _DIR_TX = 0x80, 0x01            # CAN_MESSAGE, CAN_FD_MESSAGE flags
_EDL, _BRS, _ESI = 0x1, 0x2, 0x4         # CAN_FD_MESSAGE FD flags
_FD64_RTR, _FD64_EDL, _FD64_BRS, _FD64_ESI = 0x0010, 0x1000, 0x2000, 0x4000
_TIME_TEN_MICS = 0x00000001              # object flags: time stamps in 10 µs (else ns)
# the error classes of linux/can/error.h (TX_TIMEOUT .. CNT): an error object whose id
# holds no other bits and that has 8 bytes is taken for a linux error frame
_ERR_CLASSES = 0x000003FF

CONTAINER_MAX = 4 << 20                  # bytes a container inflates to, at most
OBJECT_MAX = CONTAINER_MAX + (64 << 10)  # bytes of a container as stored, at most
HEADER_MAX = 1 << 20                     # bytes of the file header, at most
_CHUNK = 64 << 10
FLUSH_EVERY_S = 5.0                      # a file being written can be read up to then
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)


class _Borrowed:
    """A file object handed in by the caller: python-can closes the files it is given,
    this leaves the caller's open (flushed)."""

    def __init__(self, f: Any) -> None:
        self._f = f
        self.closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._f, name)

    def seekable(self) -> bool:
        """(python-can asks; a tempfile.SpooledTemporaryFile has no such method before
        Python 3.11)"""
        ask = getattr(self._f, "seekable", None)
        return bool(ask()) if ask is not None else hasattr(self._f, "seek")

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
        self._flushed = -FLUSH_EVERY_S    # when flush() last wrote (monotonic) ...
        self._flushed_count = 0           # ... and the frames written by then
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
        """Every FLUSH_EVERY_S: ends the container under way and writes the header, which
        has the start time, so that what is in the file by then can be read (a file still
        being written, a power loss). python-can alone does both only at a full container
        (128 KiB) and at the end."""
        now = time.monotonic()
        blf = self._blf
        if self.closed or self._count == self._flushed_count or \
                now - self._flushed < FLUSH_EVERY_S:
            return
        self._flushed, self._flushed_count = now, self._count
        end_container = getattr(blf, "_flush", None)
        write_header = getattr(blf, "_write_header", None)
        if end_container is None or write_header is None or not blf.file.seekable():
            return       # (another python-can, a pipe: as it does it)
        end_container()
        end = blf.file.tell()
        blf.file.seek(0)
        try:
            write_header(end)
        finally:
            blf.file.seek(end)
        blf.file.flush()

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.size = int(self._blf.file_size())
        except (OSError, ValueError):
            pass
        try:
            self._blf.stop()
        except BaseException:
            # (its last container or the header could not be written: the file is let go
            # all the same, not left open until the garbage collector gets to it)
            f = getattr(self._blf, "file", None)
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
            raise


class _Stop(Exception):
    """What ends the reading of a BLF file before its end (str: why)."""


def systemtime_ns(st: tuple[int, ...]) -> int:
    """ns since the epoch of a SYSTEMTIME (year, month, weekday, day, hour, minute,
    second, ms; UTC); 0 for a time that is none (python-can writes zeros before 1990)."""
    year, month, _weekday, day, hour, minute, second, ms = st
    try:
        t = dt.datetime(year, month, day, hour, minute, second, ms * 1000, tzinfo=dt.timezone.utc)
    except ValueError:
        return 0
    return (t - _EPOCH) // dt.timedelta(microseconds=1) * 1000


def _read(f: Any, n: int) -> bytes:
    """n bytes of the file, fewer at its end."""
    parts: list[bytes] = []
    while n > 0:
        data = f.read(min(n, _CHUNK))
        if not data:
            break
        parts.append(data)
        n -= len(data)
    return b"".join(parts)


def _discard(f: Any, n: int) -> int:
    """Passes over n bytes of the file (fewer at its end); the count passed over."""
    done = 0
    while done < n:
        data = f.read(min(n - done, _CHUNK))
        if not data:
            break
        done += len(data)
    return done


def _can_id(ident: int) -> int:
    if ident & _ID_EXT:
        return (ident & CAN_EFF_MASK) | CAN_EFF_FLAG
    return ident & CAN_SFF_MASK


class BlfReader(Reader):
    name = "blf"

    def __init__(self, source: Source) -> None:
        super().__init__(source)
        self.start_ns = 0          # the header's start time (ms), what time stamps count from
        self._pending = bytearray()   # the start of an object that goes on in the next container
        self._need = 0             # that object's size (0: its header is not whole yet)
        self._drop = 0             # bytes still to pass over of an object too large to keep

    def _records(self) -> Iterator[Record]:
        f = self._file
        try:
            head = _read(f, _FILE_HEADER.size)
        except (OSError, EOFError, zlib.error) as e:
            raise FormatError(f"not a BLF file: {e}") from e
        if len(head) < _FILE_HEADER.size or head[:4] != b"LOGG":
            raise FormatError("not a BLF file (no LOGG header)")
        fields = _FILE_HEADER.unpack(head)
        if fields[1] > HEADER_MAX:
            raise FormatError(f"not a BLF file (a header of {fields[1]} bytes)")
        self.start_ns = systemtime_ns(fields[14:22])
        try:
            _discard(f, fields[1] - _FILE_HEADER.size)
            yield from self._containers(f)
        except _Stop as e:
            self._skip("", f"BLF read stopped: {e}")
        except (OSError, EOFError, zlib.error) as e:   # (a broken .gz around it)
            self._skip("", f"BLF read stopped: {type(e).__name__}: {e}")

    def _containers(self, f: Any) -> Iterator[Record]:
        while True:
            base = _read(f, _OBJ.size)
            if not base:
                break
            if len(base) < _OBJ.size:
                raise _Stop("the file ends inside an object")
            signature, _hsize, _version, size, kind = _OBJ.unpack(base)
            if signature != b"LOBJ":
                raise _Stop("no object where the next one should begin")
            if not _OBJ.size <= size <= OBJECT_MAX:
                raise _Stop(f"an object of {size} bytes")
            if kind != LOG_CONTAINER:
                _discard(f, size - _OBJ.size + size % 4)
                continue
            body = _read(f, size - _OBJ.size)
            cut = len(body) < size - _OBJ.size    # (the frames it has are read still)
            if cut and len(body) < _CONTAINER.size:
                raise _Stop("the file ends inside a container")
            _discard(f, size % 4)                 # (padding)
            yield from self._objects(self._inflate(body))
            if cut:
                raise _Stop("the file ends inside a container")
        if b"LOBJ" in self._pending or self._drop:
            raise _Stop("the file ends inside an object")

    def _inflate(self, body: bytes) -> bytes:
        """The objects a container holds: at most CONTAINER_MAX bytes of them."""
        if len(body) < _CONTAINER.size:
            raise _Stop("a container without its header")
        method, _size = _CONTAINER.unpack_from(body)
        if method == NO_COMPRESSION:
            data = body[_CONTAINER.size:]
        elif method == ZLIB_DEFLATE:
            try:
                data = zlib.decompressobj().decompress(memoryview(body)[_CONTAINER.size:],
                                                       CONTAINER_MAX + 1)
            except zlib.error as e:
                raise _Stop(f"a container that does not inflate: {e}") from None
        else:
            raise _Stop(f"a container compressed with method {method}")
        if len(data) > CONTAINER_MAX:
            raise _Stop(f"a container that holds more than {CONTAINER_MAX >> 20} MiB")
        return data

    def _objects(self, data: bytes) -> Iterator[Record]:
        """The frames of the objects that end in this piece of the stream; the start of the
        last one, when it goes on in the next piece, is kept for it (and looked at again
        once the object is whole, however many pieces it comes in)."""
        if self._drop:
            n = min(self._drop, len(data))
            self._drop -= n
            data = data[n:]
        buf = data
        if self._pending:
            self._pending += data
            if len(self._pending) < self._need:
                return
            buf = bytes(self._pending)
            self._pending = bytearray()
        self._need = 0
        view = memoryview(buf)
        end, pos = len(buf), 0
        while pos < end:
            at = buf.find(b"LOBJ", pos, pos + 8)         # (after 0..3 bytes of padding)
            if at < 0:
                if end - pos < 8:
                    break
                raise _Stop("no object where the next one should begin")
            pos = at
            if end - at < _OBJ.size:
                break
            _signature, hsize, version, size, kind = _OBJ.unpack_from(buf, at)
            if size < _OBJ.size:
                raise _Stop(f"an object of {size} bytes")
            if at + size > end:                       # it goes on in the next piece
                if size > CONTAINER_MAX:
                    self._drop = size - (end - at)
                    self._skip("", f"a BLF object of {size} bytes passed over")
                    pos = end
                else:
                    self._need = size
                break
            if kind in _FRAME_TYPES:
                try:
                    rec = self._frame(view[at:at + size], hsize, version, kind)
                except (struct.error, ValueError) as e:
                    self._skip("", f"a BLF frame object (type {kind}) unreadable: {e}")
                else:
                    yield rec
            pos = at + size
        self._pending = bytearray(view[pos:])

    def _frame(self, obj: memoryview, hsize: int, version: int, kind: int) -> Record:
        p = _OBJ.size
        if version == 1:
            flags, _client, _objver, stamp = _OBJ_V1.unpack_from(obj, p)
            p += _OBJ_V1.size
        elif version == 2:
            flags, _status, _objver, stamp = _OBJ_V2.unpack_from(obj, p)
            p += _OBJ_V2.size
        else:
            raise ValueError(f"object header version {version}")
        ns = self.start_ns + (stamp * 10_000 if flags == _TIME_TEN_MICS else stamp)
        ts = (ns + 500) // 1000 * 1000           # to the µs
        if kind in (CAN_MESSAGE, CAN_MESSAGE2):
            channel, mflags, dlc, ident, data = _CAN_MSG.unpack_from(obj, p)
            frame = self._data_frame(ts, ident, dlc, fd=False, rtr=bool(mflags & _REMOTE),
                                     brs=False, esi=False, tx=bool(mflags & _DIR_TX),
                                     data=data[:dlc])
        elif kind == CAN_ERROR_EXT:
            channel, _len, _eflags, _ecc, _pos, dlc, _flen, ident, _ext, data = \
                _CAN_ERROR_EXT.unpack_from(obj, p)
            data, cls = data[:dlc], ident & CAN_EFF_MASK
            if cls and not cls & ~_ERR_CLASSES and len(data) == CAN_ERR_DLC:
                frame = make_frame(self._next_seq(), ts, CAN_ERR_FLAG | cls, data=data)
            else:
                frame = make_frame(self._next_seq(), ts, CAN_ERR_FLAG | CAN_ERR_BUSERROR)
        elif kind == CAN_FD_MESSAGE:
            channel, mflags, dlc, ident, _flen, _bits, fd_flags, valid, data = \
                _CAN_FD_MSG.unpack_from(obj, p)
            frame = self._data_frame(ts, ident, dlc, fd=bool(fd_flags & _EDL),
                                     rtr=bool(mflags & _REMOTE), brs=bool(fd_flags & _BRS),
                                     esi=bool(fd_flags & _ESI), tx=bool(mflags & _DIR_TX),
                                     data=data[:valid])
        else:                                    # CAN_FD_MESSAGE_64
            (channel, dlc, valid, _txc, ident, _flen, fd_flags, _abr, _dbr, _brs_at, _crc_at,
             _bits, direction, ext_at, _crc) = _CAN_FD_MSG_64.unpack_from(obj, p)
            p += _CAN_FD_MSG_64.size
            # (the data run up to the extended data, which python-can also leaves out)
            n = min(valid, (ext_at or len(obj)) - hsize - _CAN_FD_MSG_64.size)
            data = bytes(obj[p:p + max(0, n)]).ljust(valid, b"\x00")
            frame = self._data_frame(ts, ident, dlc, fd=bool(fd_flags & _FD64_EDL),
                                     rtr=bool(fd_flags & _FD64_RTR),
                                     brs=bool(fd_flags & _FD64_BRS),
                                     esi=bool(fd_flags & _FD64_ESI), tx=bool(direction),
                                     data=data)
        return Record(frame, str(channel))

    def _data_frame(self, ts: int, ident: int, dlc: int, *, fd: bool, rtr: bool, brs: bool,
                    esi: bool, tx: bool, data: bytes) -> Frame:
        """A frame (not an error frame); `dlc` is the DLC code (a classic frame's 9..15 is
        kept)."""
        can_id = _can_id(ident)
        if rtr:
            return make_frame(self._next_seq(), ts, can_id | CAN_RTR_FLAG, tx=tx,
                              length=min(dlc, 8), dlc=dlc)
        if fd:
            return make_frame(self._next_seq(), ts, can_id, fd=True, brs=brs, esi=esi, tx=tx,
                              data=data)
        return make_frame(self._next_seq(), ts, can_id, tx=tx, data=data, dlc=dlc)
