"""CAN log files (ser2netweb/can/formats), the edges test_can_formats.py leaves out:

  * the registry: unknown formats, formats without a streaming encoder or a writer, a
    stream that cannot be rewound told by its name;
  * the shared parts: whole seconds as text, channel numbers for names that are numbers,
    notes that write nothing (no comments in the format, empty text, after the end), a
    byte-order mark before the first line;
  * every reader, line by line or block by block: what it passes over without a word (other
    kinds of lines, status rows), what it skips and counts with its reason (identifiers out
    of range, bad DLCs, too few data bytes, cut records and blocks, impossible resolutions),
    and what refuses the file (no magic, a broken section header, a BLF header too large);
  * pcapng blocks this package does not write: simple packet blocks, obsolete packet blocks
    with their drop counts, power-of-two time resolutions, time offsets;
  * BLF read through a broken .gz, damage at each level of the file, and the writer's
    details (counts, closed writer, a target that cannot tell its size);
  * seeded fuzz: random frames written in every format read back the same (as far as the
    format holds them), and truncated, bit-flipped or garbled files give records that are
    frames, skipped lines that are counted, or FormatError: never another exception, and
    never a hang. The seed is fixed (FUZZ_SEED) and printed when a case fails.

Pure: binds nothing. Run: python3 tests/can/test_can_formats_edge.py
"""
from __future__ import annotations

import csv
import datetime as dt
import errno
import gzip
import io
import logging
import os
import random
import shutil
import struct
import sys
import tempfile
import time
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from tests._optional import need

from ser2netweb.can import formats as F
from ser2netweb.can.formats import _base, asc, pcapng, trc
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG,
                                  CAN_SFF_MASK, F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, F_TX,
                                  FD_LENGTHS, ORIGIN_BUS, ORIGIN_LOCAL, Frame, raw_dlc)

T0 = 1764410400_000000000          # 2025-11-29 10:00:00 UTC
US = 1000
MS = 1_000_000
UTC = dt.timezone.utc
TEXT_FORMATS = ("candump", "asc", "csv", "trc")
FUZZ_SEED = 20261218               # (fixed: the same cases on every run; change it to explore)


def _read(data: bytes, fmt: str | None = None, **opts) -> tuple[list[tuple[str, Frame]], F.Reader]:
    reader = F.open_reader(io.BytesIO(data), fmt, **opts)
    return [(r.bus, r.frame) for r in reader], reader


def _refused(data: bytes, fmt: str | None, why: str) -> None:
    try:
        list(F.open_reader(io.BytesIO(data), fmt))
    except F.FormatError as e:
        assert why in str(e), (why, str(e))
    else:
        raise AssertionError(f"{fmt}: {why!r} should refuse the file")


class _NoSeek(io.BytesIO):
    """A stream that cannot go back (a pipe, an upload read as it comes)."""

    def __init__(self, data: bytes, name: str = "") -> None:
        super().__init__(data)
        if name:
            self.name = name

    def seekable(self) -> bool:
        return False

    def tell(self) -> int:
        raise io.UnsupportedOperation("not seekable")


# ------------------------------------------------------------------ registry and shared parts
def test_registry():
    for call in (lambda: F.encoder("mf4"), lambda: F.open_writer("mf4", io.BytesIO()),
                 lambda: F.open_reader(io.BytesIO(b"x"), "mf4")):
        try:
            call()
        except ValueError as e:
            assert "unknown CAN log format 'mf4'" in str(e) and "candump" in str(e), e
        else:
            raise AssertionError("an unknown format")
    for fmt in ("blf", "pcap"):           # BLF is written by python-can as a whole file
        try:
            F.encoder(fmt)
        except ValueError as e:
            assert f"{fmt} has no streaming encoder" in str(e), e
        else:
            raise AssertionError(f"{fmt} has no encoder")
    try:
        F.open_writer("pcap", io.BytesIO())
    except ValueError as e:
        assert "pcap (read only) files are read, not written" in str(e), e
    else:
        raise AssertionError("pcap is not written")
    # a stream that cannot be rewound: nothing is read ahead of the reader, its name tells
    text = b"(1700000000.000001) can0 123#11\n(1700000000.000002) can1 456#2233 T\n"
    reader = F.open_reader(_NoSeek(text, "upload.LOG"))
    got = [(r.bus, r.frame.can_id, r.frame.data, r.frame.flags) for r in reader]
    assert got == [("can0", 0x123, b"\x11", 0), ("can1", 0x456, b"\x22\x33", F_TX)], got
    assert isinstance(reader, F.CandumpReader)
    try:
        F.open_reader(_NoSeek(text))
    except F.FormatError as e:
        assert "not a CAN log file" in str(e), e
    else:
        raise AssertionError("no content to look at and no name")
    assert F.detect(b"", "x.cap") == "pcap" and F.detect(b"", "x.bin") is None
    print("registry: unknown formats, no encoder for BLF / pcap, pcap read only; a stream that "
          "cannot be rewound is told by its name  OK")


def test_shared_parts():
    # whole seconds: cut, not rounded, the sign kept
    assert _base.ns_text(1_700_000_000_999_999_999, 0) == "1700000000"
    assert _base.ns_text(-1_500_000_000, 0) == "-1" and _base.ns_text(0, 0) == "0"
    # channel numbers: a name that is a number keeps it while it is free and in range
    ch = _base.Channels(["2", "can0", "1", "can1", "0", "70000"])
    assert ch.by_name == {"2": 2, "can0": 1, "1": 3, "can1": 4, "0": 5, "70000": 6}, ch.by_name
    assert ch.number("2") == 2 and ch.items()[0] == (1, "can0")
    full = _base.Channels([f"bus{i}" for i in range(18)], 1, 16)    # TRC: buses 1..16
    assert sorted(set(full.by_name.values())) == list(range(1, 17))
    assert full.by_name["bus16"] == full.by_name["bus17"] == 16      # past the last: the last
    # an ASC / TRC writer with bus names that are numbers writes those numbers
    for fmt in ("asc", "trc"):
        buf = io.BytesIO()
        with F.open_writer(fmt, buf, start_ns=T0, tz=UTC) as w:
            w.write([Frame(1, T0, 0, 0x10, 0, 1, b"\x01", 0)], "3")
            w.write([Frame(2, T0 + MS, 0, 0x11, 0, 1, b"\x02", 0)], "")
        got, reader = _read(buf.getvalue(), fmt)
        assert [b for b, _ in got] == ["3", "1"] and reader.skipped == 0, (fmt, got)
    # notes: nothing for a format without comments, for empty text, or after the end
    assert F.encoder("csv").note("a comment") == b""
    enc = F.encoder("asc", start_ns=T0, tz=UTC)
    assert enc.note("  \t ") == b"" and enc.note("") == b""
    assert enc.note("lost 3 frames").endswith(b"// lost 3 frames\n")   # (the header first)
    tail = enc.tail()
    assert tail == b"End TriggerBlock\n" and enc.note("too late") == b"" and enc.tail() == b""
    # a byte-order mark before the first line (Windows editors) is not part of it
    for fmt, line in (("candump", b"(1.000001) can0 123#11\n"), ("csv", b"time,id,data\n1.5,123,11\n"),
                      ("trc", b";$FILEVERSION=2.1\r\n1 0.000 DT 1 0123 Rx - 1 11\r\n")):
        got, reader = _read(b"\xef\xbb\xbf" + line, fmt)
        assert [f.data for _, f in got] == [b"\x11"] and reader.skipped == 0, (fmt, reader.problems)
    got, _ = _read(b"\xef\xbb\xbfdate Sun Nov 29 10:00:00.000 am 2025\n 0.001 1 123 Rx d 1 11\n",
                   None, tz=UTC)
    assert [f.ts for _, f in got] == [T0 + MS], got
    # a writer flushes on demand (a recording looked at while it goes on); a reader in a
    # with block closes the file it opened, read to the end or not
    tmp = tempfile.mkdtemp(prefix="can-formats-edge-")
    try:
        path = os.path.join(tmp, "live.log")
        w = F.open_writer("candump", path)
        w.write([Frame(1, T0, 0, 0x7, 0, 1, b"\x07", 0)], "can0")
        w.flush()
        with open(path, "rb") as f:
            assert f.read() == b"(1764410400.000000) can0 007#07 R\n"
        w.write([Frame(2, T0 + 1, 0, 0x8, 0, 0, b"", 0)], "can0")
        w.close()
        with F.open_reader(path) as reader:
            first = next(iter(reader))
        assert first.frame.can_id == 0x7 and reader._file.closed
        os.remove(path)
    finally:
        os.rmdir(tmp)
    print("shared parts: whole seconds, channel numbers for numbered buses (and past 16 for "
          "TRC), notes that write nothing, a byte-order mark, flush, readers as context  OK")


# ------------------------------------------------------------------ text readers, line by line
def test_asc_lines():
    head = b"date Sun Nov 29 10:00:00.000 am 2025\nbase hex  timestamps absolute\n"
    lines = [
        b"",                                                    # blank
        b"   Start of measurement",                             # no time: not an event line
        b"   0.001 1",                                          # too few words
        b"   0.002 1  123  Rx   x 1 11",                        # neither d nor r
        b"   0.003 1  123  Rx   d",                             # d without its DLC
        b"   0.004 1  123  Rx   d 1F 01",                       # DLC 31
        b"   0.005 CANFD   1 Xx  123  0 0 1 1 11",              # neither Rx nor Tx
        b"   0.006 CANFD   1 Rx  ErrorFrame",                   # CAN FD error frame
        b"   0.007 CANFD   1 Rx  123  0 0 1F 8 00",             # DLC 31
        b"   0.008 CANFD   1 Rx  123  0 0 f 65",                # 65 bytes
        b"   0.009 CANFD   1 Rx  123  0 0 8 8 01 02",           # 2 bytes for 8
        b"   0.010 CANFD   1 Tx  456x  0 0 4 0 0 0 10 0 0 0 0 0 0",   # flags: RTR, no EDL
        b"   0.011 1  124  Rx   d 1 22",                        # a good one at the end
    ]
    got, reader = _read(head + b"\n".join(lines) + b"\n", "asc", tz=UTC)
    want = [
        ("1", Frame(1, T0 + 6 * MS, 0, CAN_ERR_FLAG | _base.CAN_ERR_BUSERROR, 0, 8, bytes(8),
                    ORIGIN_BUS)),
        ("1", Frame(2, T0 + 10 * MS, 0, 0x456 | CAN_EFF_FLAG | CAN_RTR_FLAG, F_TX, 4, b"",
                    ORIGIN_LOCAL)),
        ("1", Frame(3, T0 + 11 * MS, 0, 0x124, 0, 1, b"\x22", ORIGIN_BUS)),
    ]
    assert got == want, got
    assert reader.problems == ["line 8: bad DLC 1F", "line 11: bad DLC 1F / length 8",
                               "line 12: bad DLC f / length 65",
                               "line 13: 2 data bytes for length 8"], reader.problems
    assert reader.skipped == 4
    # the date: a month as a number, German names, nonsense (the frames count from 0 then,
    # or from the date before), a start note that is no number (the date line counts)
    rows = b" 0.001 1 123 Rx d 1 11\n"
    for date, start in ((b"Sun 11 29 10:00:00.000 am 2025", T0), (b"So Mrz 01 01:02:03 pm 2026",
                                                                  int(dt.datetime(2026, 3, 1, 13, 2, 3, tzinfo=UTC).timestamp()) * 10**9),
                        (b"Sun Foo 29 10:00:00.000 am 2025", 0), (b"Sun 13 29 10:00:00.000 am 2025", 0),
                        (b"Sun Nov 29 10:00:00.000 am 99999", 0), (b"the day after", 0)):
        got, reader = _read(b"date " + date + b"\n" + rows, "asc", tz=UTC)
        assert [f.ts for _, f in got] == [start + MS] and reader.skipped == 0, (date, got)
    for bad in ("Sun Foo 29 10:00:00 2025", "Sun 0 29 10:00:00 2025", "nothing"):
        try:
            asc.parse_asc_date(bad, UTC)
        except ValueError as e:
            assert "not a" in str(e), e
        else:
            raise AssertionError(bad)
    text = (b"date Sun Nov 29 10:00:00.000 am 2025\n// ser2netweb start 12x.5\n"
            b"Begin Triggerblock Sun Nov 29 10:00:00.000 am 2025\n" + rows)
    got, _ = _read(text, "asc", tz=UTC)
    assert [f.ts for _, f in got] == [T0 + MS], got
    text = b"date Sun Nov 29 10:00:00.000 am 2025\nBegin Triggerblock what\n" + rows
    got, _ = _read(text, "asc", tz=UTC)
    assert [f.ts for _, f in got] == [T0 + MS], got      # (an unreadable date keeps the last)
    print("ASC: other lines passed over, bad DLCs / lengths / data counted, CAN FD error frames "
          "and remote requests, dates as numbers, German or nonsense  OK")


def test_trc_lines():
    # 2.1: an error row of each kind and direction reads back the same
    kinds = [(0x01, "01 01"), (0x08, "01 01"), (0x10, "01 01"), (0x02 | 0x80, "02 00"),
             (0x04, "04 01"), (0x40, "08 01")]
    frames = [Frame(i + 1, T0 + i * MS, 0, CAN_ERR_FLAG | 0x208, F_TX if k & 0x80 else 0, 8,
                    bytes([0, 0, k, 0x17, 0, 0, 0x60, 0x7F]), ORIGIN_LOCAL if k & 0x80 else ORIGIN_BUS)
              for i, (k, _row) in enumerate(kinds)]
    buf = io.BytesIO()
    with F.open_writer("trc", buf, start_ns=T0, tz=UTC) as w:
        w.write(frames, "can0")
    text = buf.getvalue().decode()
    for k, row in kinds:
        assert f"ER  1          {'Tx' if k & 0x80 else 'Rx'} -  5    {row} 17 7F 60" in text, (k, text)
    got, reader = _read(buf.getvalue(), "trc")
    back = {0x01: 0x01, 0x08: 0x01, 0x10: 0x01, 0x82: 0x82, 0x04: 0x04, 0x40: 0x00}
    assert [f for _, f in got] == [f._replace(data=bytes([0, 0, back[f.data[2]], 0x17, 0, 0, 0x60, 0x7F]))
                                   for f in frames], got
    assert reader.skipped == 0 and [b for b, _ in got] == ["can0"] * len(kinds)
    # 2.1 rows that are skipped and counted, rows passed over
    text = (b";$FILEVERSION=2.1\r\n;$STARTTIME=" + trc.ole_days(T0).encode() + b"\r\n"
            b";   ser2netweb start not-a-time\r\n"
            b"\r\n"
            b"1 1.000 DT 1 0800 Rx - 1 05\r\n"           # 11-bit id past 7FF
            b"2 2.000 DT 1 0123 Rx - 16 05\r\n"          # DLC 16
            b"3 3.000 DT 1 0123 Rx - 4 01 02\r\n"        # 2 bytes for 4
            b"4 4.000 ST 1 0123 Rx - 4 01 02\r\n"        # a status row
            b"5 5.000 DT 2 0124 Tx - 1 06\r\n")
    got, reader = _read(text, "trc")
    start = T0
    assert [(b, f.ts - start, f.can_id, f.flags) for b, f in got] == [("2", 5 * MS, 0x124, F_TX)], \
        [(b, f.ts - start) for b, f in got]
    assert reader.problems == ["line 5: identifier out of range: 0800", "line 6: bad DLC 16",
                               "line 7: 2 data bytes for length 4"], reader.problems
    # 1.x rows: 1.0 (no direction), 1.1, 1.3 (bus, "-"); bus information, warnings
    text = (b";$FILEVERSION=1.3\r\n"
            b"1) 0.5 2 Rx 0123 - 1 05\r\n"               # 1.3: bus 2, the reserved "-"
            b"2) 0.6 Tx 0456 2 0A 0B\r\n"                # 1.1
            b"3) 0.7 FFFFFFFF 4 00 00 00 08\r\n"         # bus information of 1.0
            b"4) 0.8 1 Warng FFFFFFFF 4 00 00 00 08\r\n"  # a warning row
            b"5 0.9 0123 1 05\r\n"                       # no ")": not a row
            b"6) 1.0 0800 1 05\r\n"                      # 11-bit id past 7FF
            b"7) 1.1 0123 16 00\r\n"                     # DLC 16
            b"8) 1.2 0123 4 01\r\n"                      # 1 byte for 4
            b"9) 1.3 1ABCDEF0 RTR\r\n"                   # no DLC
            b"10) 1.4 00001234 2 RTR\r\n"                # remote request, 29-bit
            b"11) 1.5 0789 8 1 2 3 4 5 6 7 8\r\n")
    got, reader = _read(text, "trc")
    assert [(b, f.ts, f.can_id, f.flags, f.data) for b, f in got] == [
        ("2", 500 * US, 0x123, 0, b"\x05"), ("1", 600 * US, 0x456, F_TX, b"\x0a\x0b"),
        ("1", 1400 * US, 0x1234 | CAN_EFF_FLAG | CAN_RTR_FLAG, 0, b""),
        ("1", 1500 * US, 0x789, 0, bytes(range(1, 9)))], got
    assert reader.problems == ["line 7: identifier out of range: 0800", "line 8: bad DLC 16",
                               "line 9: 1 data bytes for DLC 4",
                               "line 10: invalid literal for int() with base 10: 'RTR'"], \
        reader.problems
    print("TRC: error rows of every kind both ways, identifiers / DLCs / data counted, 1.0 .. "
          "1.3 rows with bus, direction and bus information  OK")


def test_candump_and_csv_lines():
    text = (b"(1.000001) can0 40000000#00\n"           # 8 digits past 29 bits, no error flag
            b"(1.000002) can0 123##\n"                 # CAN FD without its flags digit
            b"(1.000003) can0 123##G00\n"
            b"(1.000004) can0 20000004##0" + b"00" * 8 + b"\n"    # an error frame as FD
            b"(1.000005) can0 123##1" + b"AA" * 12 + b"\n")
    got, reader = _read(text, "candump")
    assert got == [("can0", Frame(1, 1_000_004_000, 0, CAN_ERR_FLAG | 4, 0, 8, bytes(8), ORIGIN_BUS)),
                   ("can0", Frame(2, 1_000_005_000, 0, 0x123, F_FD | F_BRS, 12, b"\xaa" * 12,
                                  ORIGIN_BUS))], got
    assert reader.problems == ["line 1: identifier 40000000 too large",
                               "line 2: CAN FD frame without its flags digit",
                               "line 3: CAN FD frame without its flags digit"], reader.problems
    try:
        F.encoder("csv", dialect="excel")
    except ValueError as e:
        assert "unknown CSV dialect: excel" in str(e), e
    else:
        raise AssertionError("an unknown CSV dialect")
    text = (b"time,id,len,data,dir\n"
            b"\n"
            b"1.5,0x123,2,0102,tx\n"                   # 0x prefix
            b"2.5,12\r3,1,00,rx\n"                     # a carriage return inside a field
            b"3.5,800,1,00,rx\n"                       # 11-bit id past 7FF
            b"4.5,123,65,00,rx\n"                      # length 65
            b"5.5,123,4,0102,rx\n"                     # 2 bytes for 4
            b"6.5,7FF,,,rx\n")
    got, reader = _read(text, "csv")
    assert [(f.ts, f.can_id, f.data, f.flags) for _, f in got] == [
        (1_500_000_000, 0x123, b"\x01\x02", F_TX), (6_500_000_000, 0x7FF, b"", 0)], got
    assert reader.problems == ["line 4: not a CSV line", "line 5: identifier out of range: 800",
                               "line 6: bad length 65", "line 7: 2 data bytes for length 4"], \
        reader.problems
    text = (b"timestamp,arbitration_id,extended,remote,error,dlc,data\n"
            b"1e-05,0x123,0,0,0,1,AQ==\n"              # repr() of a small float
            b"1.5,0x800,0,0,0,1,AQ==\n"                # 11-bit id past 7FF
            b"2.5,0x1fffffff,1,0,0,0,\n")
    got, reader = _read(text, "csv")
    assert [(f.ts, f.can_id, f.data) for _, f in got] == [
        (10_000, 0x123, b"\x01"), (2_500_000_000, 0x1FFFFFFF | CAN_EFF_FLAG, b"")], got
    assert reader.problems == ["line 3: identifier out of range: 0x800"], reader.problems
    # rows that end before their time or id cell: skipped and counted, the next ones read
    for text, why in ((b"time,id,data\n1.5,123,11\n1.5\n2.5,124,22\n", "line 3: no id cell"),
                      (b"data,time,id\n11\n22,2.5,124\n", "line 2: no time cell"),
                      (b"timestamp,arbitration_id,extended,remote,error,dlc,data\n1.5\n"
                       b"2.5,0x124,0,0,0,1,Ig==\n", "line 2: no arbitration_id cell")):
        got, reader = _read(text, "csv")
        assert [f.can_id for _, f in got][-1] == 0x124 and reader.skipped == 1, (got, why)
        assert reader.problems == [why], reader.problems
    print("candump: identifiers past 29 bits, FD without flags, FD error frames; CSV: 0x ids, "
          "broken lines, lengths, python-can's float times, rows cut short  OK")


# ------------------------------------------------------------------ pcap / pcapng
def _pkt(can_id: int, length: int, fdflags: int = 0, data: bytes = b"", pad: int = 8) -> bytes:
    return struct.pack(">IBBBB", can_id, length, fdflags, 0, 0) + data.ljust(pad, b"\x00")


def _pcap(packets: list[bytes], tail: bytes = b"") -> bytes:
    out = struct.pack("<IHHiIII", 0xA1B2C3D4, 2, 4, 0, 0, 262144, 227)
    for i, data in enumerate(packets):
        out += struct.pack("<IIII", 1 + i, 0, len(data), len(data)) + data
    return out + tail


def test_pcap_damage():
    good = _pkt(0x123, 1, data=b"\x11")
    pkts = [b"\x00\x00\x01\x23", _pkt(0x10, 0x88), _pkt(0x10, 9, pad=64), _pkt(0x10, 100, pad=64),
            _pkt(0x10, 0), good]
    # an 11-bit identifier past 7FF (no extended flag): no frame any bus has, skipped
    pkts += [_pkt(0x41A9, 1, data=b"\x01"), _pkt(0x800 | CAN_RTR_FLAG, 0),
             _pkt(0x41A9 | CAN_EFF_FLAG, 1, data=b"\x02")]
    got, reader = _read(_pcap(pkts), "pcap")
    assert [(f.ts, f.can_id) for _, f in got] == [(5 * 10**9, 0x10), (6 * 10**9, 0x123),
                                                  (9 * 10**9, 0x41A9 | CAN_EFF_FLAG)], got
    assert reader.problems == ["packet 1: a CAN packet of 4 bytes (at least 8)",
                               "packet 2: a CAN XL frame", "packet 3: payload length 9",
                               "packet 4: payload length 100",
                               "packet 7: identifier out of range: 41A9",
                               "packet 8: identifier out of range: 800"], reader.problems
    # the end of the file: a cut record header, a record too long to be one, a cut record
    for tail, why in ((bytes(8), "packet 2: cut record header"),
                      (struct.pack("<IIII", 0, 0, (16 << 20) + 1, 0), "broken file"),
                      (struct.pack("<IIII", 0, 0, 16, 16) + bytes(10), "packet 2: cut record")):
        got, reader = _read(_pcap([good], tail), "pcap")
        assert len(got) == 1 and reader.skipped == 1 and why in reader.problems[0], (why, reader.problems)
    _refused(b"", "pcapng", "empty file")
    _refused(b"ABCDEFGH", "pcapng", "neither a pcapng nor a pcap file")
    print("pcap: short, CAN XL and impossible packets (11-bit ids past 7FF too) counted; cut "
          "and oversized records end the file with what came before  OK")


def _opt(code: int, value: bytes) -> bytes:
    return struct.pack("<HH", code, len(value)) + value + b"\x00" * (-len(value) % 4)


def _block(kind: int, body: bytes) -> bytes:
    return struct.pack("<II", kind, 12 + len(body)) + body + struct.pack("<I", 12 + len(body))


SHB_BLOCK = _block(pcapng.SHB, struct.pack("<IHHq", pcapng.BYTE_ORDER_MAGIC, 1, 0, -1))


def _idb(name: bytes, *opts: bytes) -> bytes:
    return _block(pcapng.IDB, struct.pack("<HHI", 227, 0, 0) + _opt(2, name) + b"".join(opts)
                  + _opt(0, b""))


def test_pcapng_blocks():
    pkt = _pkt(0x321, 2, data=b"\x01\x02")
    spb = _block(pcapng.SPB, struct.pack("<I", len(pkt)) + pkt)
    stamp = 3 << 20                                     # 3 s in units of 2**-20 s
    epb = _block(pcapng.EPB, struct.pack("<IIIII", 0, stamp >> 32, stamp & 0xFFFFFFFF, len(pkt),
                                         len(pkt)) + pkt + _opt(0, b""))

    def opb(drops: int, flags: int = 2) -> bytes:
        return _block(pcapng.OPB, struct.pack("<HHIIII", 0, drops, 0, 7, len(pkt), len(pkt)) + pkt
                      + _opt(2, struct.pack("<I", flags)) + _opt(5, struct.pack("<Q", 99)) + _opt(0, b""))

    data = (SHB_BLOCK + spb                                         # a packet before any interface
            + _idb(b"bin0", _opt(9, b"\x94"))                       # 2**-20 s
            + spb + epb + opb(3) + opb(0xFFFF, 1)
            + _idb(b"bad0", _opt(9, bytes([31])))                   # 10**-31 s: no
            + _idb(b"bad1", _opt(9, bytes([0x80 | 121])))           # 2**-121 s: no
            + _idb(b"off0", _opt(9, b"\x06"), _opt(14, struct.pack("<q", 1000)))   # +1000 s
            + _block(pcapng.EPB, struct.pack("<IIIII", 1, 0, 2_000_000, len(pkt), len(pkt)) + pkt)
            + _block(pcapng.EPB, struct.pack("<IIIII", 1, 0, 5, 72, 72) + pkt))     # cut packet
    got, reader = _read(data)
    assert [(b, f.ts, f.seq, f.flags, f.data) for b, f in got] == [
        ("bin0", 0, 1, 0, b"\x01\x02"), ("bin0", 3 * 10**9, 2, 0, b"\x01\x02"),
        ("bin0", 7 * 10**9 // (1 << 20), 3, F_TX, b"\x01\x02"),      # OPB: no packet ids
        ("bin0", 7 * 10**9 // (1 << 20), 4, 0, b"\x01\x02"),
        ("off0", 1002 * 10**9, 5, 0, b"\x01\x02")], got
    assert reader.dropped == 3, reader.dropped                     # (0xFFFF: not known)
    assert reader.problems == ["block 2: a packet before any interface", "block 8: if_tsresol 31",
                               "block 9: if_tsresol 249", "block 12: cut packet"], reader.problems
    # a packet without data that only carries a comment is no frame that could not be read
    got, reader = _read(SHB_BLOCK + _idb(b"c0") + _block(pcapng.EPB, struct.pack(
        "<IIIII", 0, 0, 0, 0, 0) + _opt(1, b"note") + _opt(0, b"")))
    assert not got and not reader.problems and not reader.skipped, (got, reader.problems)
    # damage at the end: a cut block header, a cut block; the frames before it count
    good = F.encoder("pcapng").encode([Frame(1, T0, 0, 0x55, 0, 1, b"\x55", 0)], "can0")
    for tail, why in ((b"\x06\x00\x00\x00\x40", "block 4: cut block header"),
                      (struct.pack("<II", pcapng.EPB, 64) + bytes(10), "block 4: cut block")):
        got, reader = _read(good + tail, "pcapng")
        assert [f.data for _, f in got] == [b"\x55"] and reader.problems == [why], reader.problems
    # a section header without its byte-order magic, or of an impossible size
    _refused(struct.pack("<II", pcapng.SHB, 28) + b"\x01\x02\x03\x04" + bytes(16), "pcapng",
             "section header without its byte-order magic")
    for size in (20, 30, (16 << 20) + 4):
        _refused(struct.pack("<III", pcapng.SHB, size, pcapng.BYTE_ORDER_MAGIC) + bytes(16), "pcapng",
                 f"pcapng section header of {size} bytes")
    print("pcapng: simple and obsolete packet blocks (drop counts), power-of-two resolutions, "
          "time offsets; impossible resolutions, cut blocks and packets counted; broken section "
          "headers refuse the file  OK")


# ------------------------------------------------------------------ BLF
_LOGG = struct.Struct("<4sLBBBBBBBBQQLL8H8H")
_LOBJ = struct.Struct("<4sHHLL")
_SYSTEMTIME = (2025, 11, 6, 29, 10, 0, 0, 0)


def _blf_header(size: int = 144) -> bytes:
    return _LOGG.pack(b"LOGG", size, 5, 0, 0, 0, 2, 6, 8, 1, 0, 0, 0, 0, *_SYSTEMTIME,
                      *([0] * 8)).ljust(144, b"\0")


def _blf_msg(can_id: int, data: bytes, stamp: int) -> bytes:
    payload = struct.pack("<LHHQ", 2, 0, 0, stamp) + struct.pack("<HBBL8s", 1, 0, len(data), can_id, data)
    size = _LOBJ.size + len(payload)
    return _LOBJ.pack(b"LOBJ", 32, 1, size, 1) + payload + bytes(size % 4)


def _container(stream: bytes, method: int = 0, size: int | None = None, declared: int | None = None) -> bytes:
    body = struct.pack("<H6xL4x", method, len(stream)) + (zlib.compress(stream) if method == 2 else stream)
    n = _LOBJ.size + len(body) if declared is None else declared
    return _LOBJ.pack(b"LOBJ", 16, 1, n, 10) + body + bytes(n % 4)


def test_blf_damage():
    one, two = _blf_msg(0x10, b"\x01", 1000), _blf_msg(0x20, b"\x02", 2000)
    ids = [0x10, 0x20]
    cases = [
        # (file, ids read, the reason the reading stopped or None)
        (_blf_header() + _container(one) + _LOBJ.pack(b"LOBJ", 16, 1, 40, 65) + bytes(24)
         + _container(two), ids, None),                         # another object between containers
        (_blf_header() + _container(one + two) + _LOBJ.pack(b"LOBJ", 16, 1, 400, 65) + bytes(10),
         ids, None),                                            # ... cut at the end: passed over
        (_blf_header() + _container(one + two) + b"LOBJ\x10\x00", ids,
         "the file ends inside an object"),
        (_blf_header() + _container(one + two) + _LOBJ.pack(b"LOBJ", 16, 1, 200, 10) + b"\x02\x00",
         ids, "the file ends inside a container"),
        (_blf_header() + _container(one + two[:20]), ids[:1], "the file ends inside an object"),
        (_blf_header() + _container(one) + _container(b"", declared=_LOBJ.size + 8)[:_LOBJ.size + 8],
         ids[:1], "a container without its header"),
        (_blf_header() + _container(one + b"\x00" * 4 + b"junkjunkjunk"), ids[:1],
         "no object where the next one should begin"),
        (_blf_header() + _container(one + _LOBJ.pack(b"LOBJ", 16, 1, 8, 1)), ids[:1],
         "an object of 8 bytes"),
    ]
    for i, (data, want, why) in enumerate(cases):
        got, reader = _read(data, "blf")
        assert [f.can_id for _, f in got] == want, (i, got)
        if why is None:
            assert reader.skipped == 0, (i, reader.problems)
        else:
            assert reader.problems == [f"BLF read stopped: {why}"], (i, reader.problems)
    _refused(_blf_header((1 << 20) + 1), "blf", f"a header of {(1 << 20) + 1} bytes")
    _refused(b"LOGG" + bytes(10), "blf", "no LOGG header")
    # through gzip: not gzip at all refuses the file; a .gz cut short stops with the frames
    # before the cut
    broken_gz = gzip.GzipFile(fileobj=io.BytesIO(b"this is no gzip stream at all"))
    try:
        list(F.open_reader(broken_gz, "blf"))
    except F.FormatError as e:
        assert str(e).startswith("not a BLF file: "), e
    else:
        raise AssertionError("a broken .gz")
    stream = b"".join(_blf_msg(0x100 + i, bytes([i % 256]), i * 1000) for i in range(400))
    whole = _blf_header() + b"".join(_container(stream[i:i + 2000], 2) for i in range(0, len(stream), 2000))
    packed = gzip.compress(whole)
    reader = F.open_reader(gzip.GzipFile(fileobj=io.BytesIO(packed[:len(packed) * 3 // 4])), "blf")
    got = [r.frame.can_id for r in reader]
    assert got == [0x100 + i for i in range(len(got))] and len(got) < 400, len(got)
    assert reader.skipped == 1 and reader.problems[0].startswith("BLF read stopped: EOFError"), \
        reader.problems
    print("BLF: other objects passed over, each kind of damage ends the file with its reason "
          "and the frames before it, oversized headers and broken .gz refuse it  OK")


def test_blf_object_in_many_pieces():
    """An object cut into many small containers is joined once: the time grows with the
    file, not with its square."""
    def cost(n: int, times: int = 1) -> float:
        other = _LOBJ.pack(b"LOBJ", 16, 1, n, 65) + bytes(n - _LOBJ.size)
        stream = _blf_msg(0x10, b"\x01", 1000) + other + _blf_msg(0x20, b"\x02", 2000)
        data = _blf_header() + b"".join(_container(stream[i:i + 16]) for i in range(
            0, len(stream), 16))
        best = float("inf")
        for _ in range(3):
            t = time.process_time()
            read = [_read(data, "blf") for _ in range(times)]
            best = min(best, time.process_time() - t)
            for got, reader in read:
                assert [f.can_id for _, f in got] == [0x10, 0x20] and not reader.skipped, \
                    (len(got), reader.problems)
        return best

    # (the same amount of data: about as long; each piece joined anew made it 6 times and more.
    # The processor's time ticks every 16 ms on Windows)
    small, large = cost(64 << 10, 16), cost(1 << 20)
    assert large < 4 * max(small, 0.05), (round(small, 4), round(large, 3))
    print("BLF: an object in 65536 containers read in time that grows with the file  OK")


def test_blf_writer():
    if not need("can", what="writing BLF (python-can)"):
        return
    frames = [Frame(i + 1, T0 + i * MS, 0, 0x100 + i, 0, 1, bytes([i]), 0) for i in range(5)]
    buf = io.BytesIO()
    w = F.open_writer("blf", buf, buses=["can0"], start_ns=T0)
    w.head()                                   # (BLF starts at its first frame)
    assert w.count == 0 and w.note("no comments in BLF") is False
    w.write(frames[:3], "can0")
    w.flush()
    first = w.size                             # (python-can's estimate: header + what it holds)
    assert first >= 144, first
    w.write(frames[3:], "can1")
    assert w.count == 5 and w.size > first, (first, w.size)
    w.close()
    w.close()
    assert w.closed and not buf.closed and len(buf.getvalue()) > 144, len(buf.getvalue())
    try:
        w.write(frames)
    except ValueError as e:
        assert "closed" in str(e), e
    else:
        raise AssertionError("write after close")
    got, reader = _read(buf.getvalue(), "blf")
    assert [(b, f.can_id, f.ts) for b, f in got] == [("1" if i < 3 else "2", f.can_id, f.ts)
                                                     for i, f in enumerate(frames)], got
    # a target that cannot tell its size (a pipe): the size stays unknown, frames still go out
    out = _NoSeek(b"")
    log = logging.getLogger("can.io.blf")
    level, log.level = log.level, logging.CRITICAL      # (python-can: "header not written")
    try:
        w = F.open_writer("blf", out)
        w.write(frames, "can0")
        assert w.size == 0
        w.close()
        assert w.size == 0 and w.count == 5
    finally:
        log.level = level
    got, reader = _read(out.getvalue(), "blf")
    assert [f.can_id for _, f in got] == [f.can_id for f in frames] and reader.skipped == 0
    # its last container or header can't be written (a full disk): the error is raised and
    # the file python-can opened is closed all the same; a file object stays the caller's
    tmp = tempfile.mkdtemp(prefix="can-formats-edge-")
    try:
        def full(*_a, **_kw):
            raise OSError(errno.ENOSPC, "No space left on device")
        for target in (os.path.join(tmp, "full.blf"), io.BytesIO()):
            w = F.open_writer("blf", target)
            w.write(frames, "can0")
            w._blf._flush = full
            try:
                w.close()
                raise AssertionError("a failed close passed")
            except OSError as e:
                assert e.errno == errno.ENOSPC
            assert w.closed
            if isinstance(target, str):
                assert w._blf.file.closed, "the BLF file is closed after a failed close"
                os.remove(target)                 # (Windows: only a closed file goes)
            else:
                assert not target.closed, "the caller's file stays open"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("BLF writer: no header before the first frame, no comments, counts, size, closed "
          "twice, write after close; a target without a size still gets the frames; a "
          "failed close closes its file  OK")


# ------------------------------------------------------------------ fuzz: round trips
def _rand_frame(rng: random.Random, seq: int, ts: int, fmt: str) -> Frame:
    ext = rng.random() < 0.4
    can_id = (rng.randrange(1 << 29) | CAN_EFF_FLAG) if ext else rng.randrange(1 << 11)
    tx = rng.random() < 0.3
    flags = F_TX if tx else 0
    origin = rng.choice([ORIGIN_BUS, ORIGIN_LOCAL, 7]) if fmt == "csv" else \
        (ORIGIN_LOCAL if tx else ORIGIN_BUS)
    hw = rng.randrange(1 << 40) if fmt == "csv" and rng.random() < 0.5 else 0
    kind = rng.random()
    if kind < 0.08:                         # an error frame: its class, 8 bytes
        cid = CAN_ERR_FLAG | rng.randrange(1, 0x400)
        return Frame(seq, ts, hw, cid, 0, 8, rng.randbytes(8), origin if fmt == "csv" else ORIGIN_BUS)
    if kind < 0.18:                         # a remote request
        n = rng.randrange(9)
        if n == 8 and rng.random() < 0.5:
            flags |= rng.randrange(9, 16) << F_RAW_DLC_SHIFT
        return Frame(seq, ts, hw, can_id | CAN_RTR_FLAG, flags, n, b"", origin)
    if kind < 0.5:                          # CAN FD
        n = rng.choice(FD_LENGTHS)
        flags |= F_FD | (F_BRS if rng.random() < 0.5 else 0) | (F_ESI if rng.random() < 0.3 else 0)
        return Frame(seq, ts, hw, can_id, flags, n, rng.randbytes(n), origin)
    n = rng.randrange(9)
    if n == 8 and rng.random() < 0.3:
        flags |= rng.randrange(9, 16) << F_RAW_DLC_SHIFT
    return Frame(seq, ts, hw, can_id, flags, n, rng.randbytes(n), origin)


def _want(fmt: str, bus: str, f: Frame, seq: int, channels: _base.Channels) -> tuple[str, Frame]:
    """What a reader of `fmt` gives back for a frame written as the `seq`th."""
    ts = f.ts if fmt in ("csv", "pcapng") else f.ts // US * US
    origin = f.origin if fmt == "csv" else (ORIGIN_LOCAL if f.flags & F_TX else ORIGIN_BUS)
    can_id, data, flags = f.can_id, f.data, f.flags
    if can_id & CAN_ERR_FLAG and fmt == "asc":          # ASC: "ErrorFrame", nothing more
        can_id, data = CAN_ERR_FLAG | _base.CAN_ERR_BUSERROR, bytes(8)
    elif can_id & CAN_ERR_FLAG and fmt == "trc":        # TRC: the kind, direction, counters
        k = data[2]
        kind = trc.ERR_PROT_BIT if k & 0x19 else trc.ERR_PROT_FORM if k & 0x02 else \
            trc.ERR_PROT_STUFF if k & 0x04 else 0
        kind |= k & trc.ERR_PROT_TX
        can_id = CAN_ERR_FLAG | trc.CAN_ERR_PROT | trc.CAN_ERR_CNT
        data = bytes([0, 0, kind, data[3], 0, 0, data[6], data[7]])
        flags = F_TX if k & trc.ERR_PROT_TX else 0
        origin = ORIGIN_LOCAL if flags else ORIGIN_BUS
    if fmt == "blf":
        bus = str(channels.number(bus))
    return bus, Frame(f.seq if fmt in ("csv", "pcapng") else seq, ts,
                      f.hw if fmt == "csv" else 0, can_id, flags, f.length, data, origin)


def _random_file(rng: random.Random, fmt: str, n: int) -> tuple[bytes, list[tuple[str, Frame]]]:
    buses = ["can0", "can1", "vcan9"]
    ts = T0 + rng.randrange(10**12)
    batches: list[tuple[str, list[Frame]]] = []
    seq = 0
    while seq < n:
        bus = rng.choice(buses)
        batch = []
        for _ in range(rng.randrange(1, 6)):
            seq += 1
            ts += rng.randrange(0, 50 * MS)
            if fmt == "blf":
                ts -= ts % US            # (python-can's float seconds: µs survive, ns do not)
            batch.append(_rand_frame(rng, seq, ts, fmt))
        batches.append((bus, batch))
    buf = io.BytesIO()
    channels = _base.Channels(["can0"])
    want = []
    w = F.open_writer(fmt, buf, buses=["can0"])
    for bus, batch in batches:
        if rng.random() < 0.2:
            w.note(f"a note before {len(want)} frames")
        w.write(batch, bus)
        want += [_want(fmt, bus, f, len(want) + 1 + i, channels) for i, f in enumerate(batch)]
    w.close()
    return buf.getvalue(), want


def test_fuzz_roundtrip():
    seed = FUZZ_SEED
    formats = list(TEXT_FORMATS) + ["pcapng"]
    if need("can", what="BLF round trips (python-can writes BLF)"):
        formats.append("blf")
    for fmt in formats:
        rng = random.Random(f"{seed}-{fmt}")
        for case in range(12):
            try:
                data, want = _random_file(rng, fmt, rng.randrange(1, 80))
                got, reader = _read(data)                 # (the format told from the content)
                assert reader.name in (fmt, "pcapng"), reader.name
                assert reader.skipped == 0, reader.problems
                assert len(got) == len(want), (len(got), len(want))
                for g, w in zip(got, want):
                    assert g == w, f"\n  got  {g}\n  want {w}"
            except AssertionError:
                print(f"seed {seed}: {fmt} case {case} failed")
                raise
    # the same frames through a file on disk (paths, not file objects)
    tmp = tempfile.mkdtemp(prefix="can-formats-edge-")
    try:
        rng = random.Random(seed)
        for fmt in TEXT_FORMATS + ("pcapng",):
            data, want = _random_file(rng, fmt, 30)
            path = os.path.join(tmp, "trace" + F.FORMATS[fmt].extension)
            with open(path, "wb") as f:
                f.write(data)
            got = [(r.bus, r.frame) for r in F.open_reader(path)]
            assert got == want, (seed, fmt)
            os.remove(path)
    finally:
        os.rmdir(tmp)
    print(f"fuzz (seed {seed}): random frames of every kind (error, remote, FD with BRS / ESI, raw "
          f"DLC, 29-bit, both directions, several buses, notes between) read back the same in "
          f"{', '.join(formats)}  OK")


# ------------------------------------------------------------------ fuzz: broken input
def _check_record(rec: F.Record, fmt: str) -> None:
    """A record is a frame as this server has them, whatever the file said."""
    assert isinstance(rec, F.Record) and isinstance(rec.bus, str), rec
    f = rec.frame
    assert isinstance(f, Frame) and isinstance(f.ts, int) and isinstance(f.seq, int), f
    assert isinstance(f.data, bytes) and 0 <= f.length <= 64, f
    if f.can_id & CAN_ERR_FLAG:
        assert f.length == 8 and len(f.data) == 8 and not f.flags & (F_FD | F_BRS | F_ESI), f
        assert f.can_id & ~(CAN_ERR_FLAG | CAN_EFF_MASK) == 0, f
        return
    if f.can_id & CAN_EFF_FLAG:
        assert f.can_id & ~(CAN_EFF_FLAG | CAN_RTR_FLAG) <= CAN_EFF_MASK, f
    else:
        assert f.can_id & ~CAN_RTR_FLAG <= CAN_SFF_MASK, f
    if f.can_id & CAN_RTR_FLAG:
        assert f.data == b"" and f.length <= 8 and not f.flags & F_FD, f
    else:
        assert len(f.data) == f.length, f
    if f.flags & F_FD:
        assert f.length in FD_LENGTHS and not raw_dlc(f.flags), f
    else:
        assert f.length <= 8 and not f.flags & (F_BRS | F_ESI), f
    if raw_dlc(f.flags):
        assert 9 <= raw_dlc(f.flags) <= 15 and f.length == 8, f


def _mutate(rng: random.Random, data: bytes, text: bool) -> bytes:
    b = bytearray(data)
    for _ in range(rng.randrange(1, 4)):
        op = rng.randrange(6)
        pos = rng.randrange(len(b) + 1)
        if op == 0 and b:                         # cut short
            del b[pos:]
        elif op == 1 and b:                       # flip bits
            for _ in range(rng.randrange(1, 9)):
                i = rng.randrange(len(b))
                b[i] ^= 1 << rng.randrange(8)
        elif op == 2:                             # insert garbage
            junk = bytes(rng.choice(b"0123456789ABCDEFxR#(). ,;-\n\r\t") for _ in range(rng.randrange(1, 40))) \
                if text and rng.random() < 0.7 else rng.randbytes(rng.randrange(1, 40))
            b[pos:pos] = junk
        elif op == 3 and b:                       # repeat a piece
            end = min(len(b), pos + rng.randrange(1, 200))
            b[pos:pos] = b[pos:end]
        elif op == 4 and b:                       # drop a piece
            del b[pos:pos + rng.randrange(1, 60)]
        elif op == 5 and b:                       # overwrite with numbers that are too large
            word = rng.choice([b"FFFFFFFF", b"99999999999999999999", b"7FFFFFFF", b"-1", b"1e999",
                               b"\xff\xff\xff\xff", b"\x00\x00\x00\x00", b"\xff\xff\xff\x7f"])
            b[pos:pos + len(word)] = word
    return bytes(b)


def _text_lines(data: bytes) -> list[str]:
    lines = [raw.decode("utf-8", "replace") for raw in data.split(b"\n")]
    if lines and lines[0].startswith("\ufeff"):
        lines[0] = lines[0][1:]
    return [ln.rstrip("\r\n") for ln in lines]


def _csv_rows(data: bytes) -> tuple[list[str] | None, list[list[str] | None]]:
    """(the header, the cells of each line after it; None for a line that is no CSV)."""
    header, rows = None, []
    for ln in _text_lines(data):
        if not ln.strip():
            continue
        try:
            cells = next(csv.reader([ln]))
        except csv.Error:
            cells = None
        if header is None and cells is not None:
            header = [c.strip().lower() for c in cells]
        else:
            rows.append(cells)
    return header, rows


def _countable_lines(data: bytes, fmt: str) -> int | None:
    """How many lines a candump / CSV reader yields or counts as skipped (None: not exact
    for this format)."""
    if fmt == "candump":
        return sum(1 for ln in _text_lines(data) if ln.split() and not ln.split()[0].startswith("#"))
    if fmt == "csv":
        return len(_csv_rows(data)[1])
    return None


def test_fuzz_broken_input():
    seed = FUZZ_SEED
    formats = list(TEXT_FORMATS) + ["pcapng", "pcap", "blf"]
    started = time.monotonic()
    cases = 0
    for fmt in formats:
        rng = random.Random(f"{seed}-{fmt}")
        if fmt == "pcap":
            base = _pcap([_pkt(rng.randrange(0x800), 8, data=rng.randbytes(8)) for _ in range(30)]
                         + [_pkt(0x100 | CAN_EFF_FLAG, 64, 5, rng.randbytes(64), 64) for _ in range(10)])
        elif fmt == "blf":
            stream = b"".join(_blf_msg(rng.randrange(0x800), rng.randbytes(rng.randrange(9)), i * 1000)
                              for i in range(60))
            base = _blf_header() + _container(stream[:900], 2) + _container(stream[900:], 0)
        else:
            base, _ = _random_file(rng, fmt, 40)
        for case in range(150):
            data = _mutate(rng, base, fmt in TEXT_FORMATS)
            t = time.monotonic()
            try:
                try:
                    reader = F.open_reader(io.BytesIO(data), fmt)
                    recs = list(reader)
                except F.FormatError:
                    continue                    # (the documented refusal; header damaged)
                for rec in recs:
                    _check_record(rec, fmt)
                assert 0 <= len(reader.problems) <= min(reader.skipped, _base.MAX_PROBLEMS), \
                    (reader.skipped, reader.problems)
                want = _countable_lines(data, fmt)
                if want is not None:
                    assert len(recs) + reader.skipped == want, (len(recs), reader.skipped, want,
                                                                reader.problems)
                assert time.monotonic() - t < 10, "reading took too long"
                cases += 1
            except Exception:
                print(f"seed {seed}: {fmt} case {case} failed; input {data[:300]!r}")
                raise
    took = time.monotonic() - started
    print(f"fuzz (seed {seed}): {cases} broken files in {len(formats)} formats give frames, "
          f"counted skips or FormatError, never another exception ({took:.1f} s)  OK")


def main():
    test_registry()
    test_shared_parts()
    test_asc_lines()
    test_trc_lines()
    test_candump_and_csv_lines()
    test_pcap_damage()
    test_pcapng_blocks()
    test_blf_damage()
    test_blf_object_in_many_pieces()
    test_blf_writer()
    test_fuzz_roundtrip()
    test_fuzz_broken_input()
    print("\nPASS: CAN log file formats, the edges")


if __name__ == "__main__":
    main()
