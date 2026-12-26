"""CAN log files (ser2netweb/can/formats): candump, Vector ASC, CSV, PEAK TRC, pcapng / pcap
and BLF.

  * every format reads back what it wrote, as far as the format can hold it (directions,
    the raw DLC 9..15 of classic frames, CAN FD flags, remote requests, error frames, bus
    names, exact time stamps); writers stream (several batches, explicit header, size and
    count for rotation) and encoders give the same bytes a writer writes;
  * golden files under tests/fixtures/can: written byte for byte the same, read back to
    the same frames; foreign files as CANoe, PCAN-View and candump write them are read;
  * python-can 4.6 reads the files written here with the same frames, and these readers
    read what python-can writes (SKIP without python-can);
  * pcapng: LINKTYPE_CAN_SOCKETCAN with a big-endian identifier, the FD flags byte, an
    interface per bus, ns time stamps, direction, sequence numbers and drop counts; pcap
    files in both byte orders and resolutions; other link types skipped and counted;
  * BLF is read here, without python-can: every kind of frame object, objects cut across
    containers, zlib or stored; a file is not trusted (a container that inflates past 4 MiB,
    a decompression bomb, stops the reading with its reason and holds no more than that;
    an object too large to keep is passed over);
  * broken input is skipped and counted, never a crash or a silent drop; a time past
    2**63 ns (a TRC $STARTTIME of 1e999000) is refused before it becomes a huge int.

Pure: binds nothing. Run: python3 tests/can/test_can_formats.py
"""
from __future__ import annotations

import datetime as dt
import io
import os
import struct
import sys
import tempfile
import tracemalloc
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from tests._optional import need

from ser2netweb.can import formats as F
from ser2netweb.can.formats import _base, pcapng
from ser2netweb.can.frame import (CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD,
                                  F_RAW_DLC_SHIFT, F_TX, ORIGIN_BUS, ORIGIN_LOCAL, Frame)

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "fixtures", "can")
T0 = 1764410400_000000000          # 2025-11-29 10:00:00 UTC
US = 1000
CAN_ERR_CRTL, CAN_ERR_CNT = 0x04, 0x200
UTC = dt.timezone.utc


def golden_batches() -> list[tuple[str, list[Frame]]]:
    """The frames of the golden files: (bus, batch) in write order."""
    can0 = [
        Frame(1, T0 + 1_000 * US + 123, 0, 0x123, 0, 4, bytes.fromhex("DEADBEEF"), ORIGIN_BUS),
        Frame(2, T0 + 1_500 * US, 0, 0x18DAF110 | CAN_EFF_FLAG, F_TX, 2, b"\x01\x02", 3),
        Frame(3, T0 + 2_000 * US, 0, 0x123, F_FD | F_BRS, 12, bytes(range(12)), ORIGIN_BUS),
        Frame(4, T0 + 2_250 * US, 0, 0x123 | CAN_RTR_FLAG, 0, 4, b"", ORIGIN_BUS),
        Frame(5, T0 + 3_000 * US, 0, 0x7FF, 12 << F_RAW_DLC_SHIFT, 8, bytes(range(8)), ORIGIN_BUS),
        Frame(6, T0 + 3_500 * US, 0, 0x000, 0, 0, b"", ORIGIN_BUS),
    ]
    can1 = [
        Frame(1, T0 + 4_000 * US, 0, CAN_ERR_FLAG | CAN_ERR_CRTL | CAN_ERR_CNT, 0, 8,
              bytes([0, 0x10, 0, 0, 0, 0, 0x80, 0x7F]), ORIGIN_BUS),
        Frame(2, T0 + 5_000 * US, 0, 0x100, F_FD | F_ESI, 64, bytes(range(64)), ORIGIN_BUS),
        Frame(3, T0 + 6_000 * US, 0, 0x1ABCDEF | CAN_EFF_FLAG, F_FD | F_BRS | F_TX, 8,
              bytes(range(8, 16)), 7),
        Frame(4, T0 + 7_000 * US, 0, 0x1FFFFFFF | CAN_EFF_FLAG | CAN_RTR_FLAG, F_TX, 0, b"", 7),
    ]
    return [("can0", can0[:3]), ("can0", can0[3:]), ("can1", can1)]


def golden_records() -> list[tuple[str, Frame]]:
    return [(bus, f) for bus, batch in golden_batches() for f in batch]


# ------------------------------------------------------------------ what a format keeps
def expected(fmt: str, bus: str, f: Frame, seq: int) -> tuple[str, Frame]:
    """The record a reader of `fmt` gives for a frame written as frame number `seq`."""
    ts = f.ts if fmt in ("csv", "pcapng") else f.ts // US * US
    origin = f.origin if fmt == "csv" else (ORIGIN_LOCAL if f.flags & F_TX else ORIGIN_BUS)
    can_id, data, length, flags = f.can_id, f.data, f.length, f.flags
    if can_id & CAN_ERR_FLAG:
        if fmt == "asc":
            can_id, data = CAN_ERR_FLAG | 0x80, bytes(8)
        elif fmt == "trc":
            d = f.data
            can_id = CAN_ERR_FLAG | 0x08 | CAN_ERR_CNT
            data = bytes([0, 0, 0x80 if d[2] & 0x80 else 0, d[3], 0, 0, d[6], d[7]])
            flags = (flags & ~F_TX) | (F_TX if d[2] & 0x80 else 0)
    if fmt == "blf":
        bus = {"can0": "1", "can1": "2"}[bus]
    keep_seq = fmt in ("csv", "pcapng")
    return bus, Frame(f.seq if keep_seq else seq, ts, f.hw if fmt == "csv" else 0, can_id, flags,
                      length, data, origin)


def roundtrip(fmt: str, **opts: object) -> tuple[bytes, list[tuple[str, Frame]], F.Reader]:
    buf = io.BytesIO()
    with F.open_writer(fmt, buf, buses=["can0"], **opts) as w:
        for bus, batch in golden_batches():
            w.write(batch, bus)
    data = buf.getvalue()
    reader = F.open_reader(io.BytesIO(data))
    return data, [(r.bus, r.frame) for r in reader], reader


def check_roundtrip(fmt: str, **opts: object) -> None:
    data, got, reader = roundtrip(fmt, **opts)
    want = [expected(fmt, bus, f, i + 1) for i, (bus, f) in enumerate(golden_records())]
    assert reader.skipped == 0, (fmt, reader.problems)
    assert len(got) == len(want), (fmt, len(got), len(want))
    for g, w in zip(got, want):
        assert g == w, f"{fmt}:\n  got  {g}\n  want {w}"
    assert F.detect(data[:4096]) == fmt, (fmt, F.detect(data[:4096]))


def test_roundtrip_text_formats():
    for fmt in ("candump", "asc", "csv", "trc"):
        check_roundtrip(fmt)
    check_roundtrip("asc", tz=UTC)
    check_roundtrip("trc", tz=UTC)
    print("candump / ASC / CSV / TRC read back what they wrote: ids, RTR, FD + BRS/ESI, raw DLC, "
          "directions, error frames (as far as each holds them), bus names, µs (CSV: ns)  OK")


def test_roundtrip_pcapng():
    check_roundtrip("pcapng")
    print("pcapng reads back every frame with ns time stamps, sequence numbers, buses  OK")


def test_blf_being_written():
    """A copy of a BLF file still open reads back, with its times; a file object without
    seekable() (SpooledTemporaryFile before Python 3.11) can be written too."""
    if not need("can", what="BLF files (python-can)"):
        return
    frames = [expected("blf", bus, f, i + 1)[1] for i, (bus, f) in enumerate(golden_records())]
    out = io.BytesIO()
    with F.open_writer("blf", out) as w:
        w.write(frames[:3])
        w.flush()
        got = [r.frame.ts for r in F.open_reader(io.BytesIO(out.getvalue()), "blf")]
        assert len(got) == 3 and got[0] // 10**9 == frames[0].ts // 10**9, got
        size = len(out.getvalue())
        w.write(frames[3:])
        w.flush()
        assert len(out.getvalue()) == size, "again only after FLUSH_EVERY_S"
        w._flushed -= 60
        w.flush()
        assert len(list(F.open_reader(io.BytesIO(out.getvalue()), "blf"))) == len(frames)
    assert len(list(F.open_reader(io.BytesIO(out.getvalue()), "blf"))) == len(frames)

    class Spooled:
        def __init__(self):
            self.f = io.BytesIO()
            self.write, self.seek, self.tell = self.f.write, self.f.seek, self.f.tell
            self.flush, self.read = self.f.flush, self.f.read
    spool = Spooled()
    with F.open_writer("blf", spool) as w:
        w.write(frames)
    got = [r.frame.ts for r in F.open_reader(io.BytesIO(spool.f.getvalue()), "blf")]
    assert len(got) == len(frames) and got[0] // 10**9 == frames[0].ts // 10**9
    print("BLF: readable while it is written, also into a file without seekable()  OK")


def test_roundtrip_blf():
    if not need("can", what="BLF files (python-can)"):
        try:
            F.open_writer("blf", io.BytesIO())
        except F.FormatUnavailable as e:
            assert "python-can" in str(e), e
        else:
            raise AssertionError("BLF without python-can should say what is missing")
        return
    check_roundtrip("blf")
    print("BLF (through python-can) reads back every frame, error frames with their class  OK")


def test_streaming_writer_and_rotation():
    tmp = tempfile.mkdtemp(prefix="can-formats-")
    try:
        for fmt in ("candump", "asc", "csv", "trc", "pcapng"):
            enc = F.encoder(fmt, buses=["can0"], start_ns=T0)
            pieces = [enc.head()]
            for bus, batch in golden_batches():
                pieces.append(enc.encode(batch, bus))
            pieces.append(enc.tail())
            assert enc.tail() == b"" and enc.head() == b"", fmt     # once each
            paths = []
            for part in range(2):           # a recorder that rotates: two files, each whole
                path = os.path.join(tmp, f"part{part}{F.FORMATS[fmt].extension}")
                w = F.open_writer(fmt, path, buses=["can0"], start_ns=T0)
                w.head()
                for bus, batch in golden_batches():
                    w.write(batch, bus)
                assert w.count == len(golden_records()), (fmt, w.count)
                w.close()
                w.close()                    # twice is harmless
                assert w.size == os.path.getsize(path), (fmt, w.size, os.path.getsize(path))
                paths.append(path)
                try:
                    w.write(golden_batches()[0][1])
                except ValueError:
                    pass
                else:
                    raise AssertionError("write after close")
            with open(paths[0], "rb") as f:
                assert f.read() == b"".join(pieces), fmt
            for path in paths:
                assert len(F.read_frames(path)) == len(golden_records()), (fmt, path)
        # an empty file is still a file of its format
        for fmt in ("candump", "asc", "csv", "trc", "pcapng"):
            buf = io.BytesIO()
            F.open_writer(fmt, buf).close()
            assert list(F.open_reader(io.BytesIO(buf.getvalue()), fmt)) == [], fmt
    finally:
        for name in os.listdir(tmp):
            os.remove(os.path.join(tmp, name))
        os.rmdir(tmp)
    print("writers stream batches, write the header on head(), close twice, count frames and "
          "bytes; encoders give the writer's bytes; rotated files read on their own  OK")


def test_exact_time_stamps():
    assert _base.ns_text(1700000000_123456789, 6) == "1700000000.123456"
    assert _base.ns_text(1700000000_123456789, 9) == "1700000000.123456789"
    assert _base.ns_text(-1_500_000_000, 3) == "-1.500"
    assert _base.parse_decimal("1700000000.123456") == 1700000000_123456000
    assert _base.parse_decimal("1700000000.1234567891") == 1700000000_123456789
    assert _base.parse_decimal("2.25", 1_000_000) == 2_250_000
    assert _base.parse_decimal(".5") == 500_000_000 and _base.parse_decimal("-3") == -3_000_000_000
    # within int64 ns of the epoch, else refused (before a long digit string becomes an int)
    assert _base.parse_decimal("9223372036.854775807") == (1 << 63) - 1
    assert _base.parse_decimal("-9223372036.854775807") == 1 - (1 << 63)
    assert _base.parse_decimal("0" * 30 + "1.5") == 1_500_000_000
    for bad in ("", ".", "1e3", "1.2.3", "abc", "１２", "9223372036.854775808",
                "9223372036854.775808", "9" * 20, "9" * 4000 + ".5"):
        try:
            _base.parse_decimal(bad)
        except ValueError:
            continue
        raise AssertionError(f"parse_decimal({bad!r}) should fail")
    print("time stamps as text are exact (no float on the way), within int64 ns  OK")


# ------------------------------------------------------------------ golden files
GOLDEN = {"sample.log": ("candump", {}), "sample.asc": ("asc", {"tz": UTC}), "sample.csv": ("csv", {}),
          "sample.trc": ("trc", {"tz": UTC}), "sample.pcapng": ("pcapng", {})}


def test_golden_files():
    for name, (fmt, opts) in GOLDEN.items():
        path = os.path.join(FIXTURES, name)
        buf = io.BytesIO()
        with F.open_writer(fmt, buf, buses=["can0"], **opts) as w:
            for bus, batch in golden_batches():
                w.write(batch, bus)
        with open(path, "rb") as f:
            stored = f.read()
        assert buf.getvalue() == stored, f"{name} is no longer written byte for byte the same"
        reader = F.open_reader(path)
        got = [(r.bus, r.frame) for r in reader]
        want = [expected(fmt, bus, f, i + 1) for i, (bus, f) in enumerate(golden_records())]
        assert got == want and reader.skipped == 0, (name, reader.problems)
    if need("can", what="the golden BLF file (python-can)"):
        got = [(r.bus, r.frame) for r in F.open_reader(os.path.join(FIXTURES, "sample.blf"))]
        want = [expected("blf", bus, f, i + 1) for i, (bus, f) in enumerate(golden_records())]
        assert got == want, got
    print("golden files: written byte for byte the same, read back to the same frames  OK")


def test_foreign_files():
    # candump -L itself: no direction, an FD frame with the FDF bit in its flags digit
    recs = F.read_frames(os.path.join(FIXTURES, "candump-L.log"))
    frames = [r.frame for r in recs]
    assert [r.bus for r in recs] == ["can0", "can0", "vcan1", "can0", "can0", "can0"]
    assert frames[0].can_id == 0x123 and frames[0].data == bytes.fromhex("1122334455667788")
    assert frames[1].flags == F_FD | F_BRS and frames[1].length == 12      # "##5": FDF | BRS
    assert frames[2].can_id == 0x12345678 | CAN_EFF_FLAG and frames[2].data == b""
    assert frames[3].can_id == 0x7FF | CAN_RTR_FLAG and frames[3].length == 8
    assert frames[4].can_id == CAN_ERR_FLAG | 0x004 and frames[4].data[1] == 0x04
    assert frames[5].flags >> F_RAW_DLC_SHIFT == 0xF                         # 123#..._F
    assert all(not f.flags & F_TX for f in frames)
    assert frames[0].ts == 1700000000_000001000

    # CANoe: am/pm date, extra columns, statistics and transmit-request lines
    reader = F.open_reader(os.path.join(FIXTURES, "canoe.asc"), tz=UTC)
    recs = list(reader)
    start = int(dt.datetime(2018, 1, 25, 14, 22, 6, tzinfo=UTC).timestamp()) * 10**9
    got = [(r.bus, r.frame.ts - start, r.frame.can_id, r.frame.flags, r.frame.data) for r in recs]
    assert got == [
        ("1", 5_000_000_000, 0x123, 0, bytes.fromhex("0102030405060708")),
        ("1", 6_000_000_000, 0x18FEF100 | CAN_EFF_FLAG, F_TX, bytes.fromhex("AABB")),
        ("2", 7_500_000_000, CAN_ERR_FLAG | 0x80, 0, bytes(8)),
        ("1", 8_000_000_000, 0x3C1, F_FD | F_BRS, bytes(range(16))),
        ("1", 9_000_000_000, 0x100 | CAN_RTR_FLAG, 0, b""),
        ("1", 9_500_000_000, 0x200, 0, bytes.fromhex("1122")),      # a classic frame in a CANFD line
    ], got
    assert reader.skipped == 0, reader.problems
    rel = F.read_frames(os.path.join(FIXTURES, "canoe-relative.asc"), tz=UTC)
    ts = [r.frame.ts for r in rel]
    assert [t - ts[0] for t in ts] == [0, 250_000_000, 1_250_000_000], ts

    # PCAN-View: TRC 2.0 (no bus column, data length column), and TRC 1.1
    recs = F.read_frames(os.path.join(FIXTURES, "pcan-2.0.trc"))
    start = int(dt.datetime(2019, 3, 12, 16, 51, 9, tzinfo=UTC).timestamp()) * 10**9
    got = [(r.bus, (r.frame.ts - start) // US, r.frame.can_id, r.frame.flags, r.frame.length) for r in recs]
    assert got == [("1", 1059900, 0x300, 0, 8), ("1", 1283231, 0x18EFFF00 | CAN_EFF_FLAG, F_TX, 3),
                   ("1", 1300000, 0x400, F_FD | F_BRS, 24), ("1", 1400500, 0x101 | CAN_RTR_FLAG, 0, 2)], got
    recs = F.read_frames(os.path.join(FIXTURES, "pcan-1.1.trc"))
    assert [(r.frame.can_id, r.frame.length, bool(r.frame.flags & F_TX)) for r in recs] == \
        [(0x1, 8, False), (0x7FF | CAN_RTR_FLAG, 4, False), (0x1FFFFFFF | CAN_EFF_FLAG, 2, True)]
    print("read: candump -L, CANoe ASC (absolute and relative), PCAN-View TRC 2.0 and 1.1  OK")


# ------------------------------------------------------------------ python-can
def _pc_key(msg) -> tuple:
    data = bytes(msg.data or b"")
    return (round(msg.timestamp * 1e6), msg.arbitration_id, msg.is_extended_id, msg.is_remote_frame,
            msg.is_error_frame, msg.is_fd, msg.bitrate_switch, msg.error_state_indicator, msg.is_rx, data)


def _frame_key(f: Frame) -> tuple:
    err = bool(f.can_id & CAN_ERR_FLAG)
    rtr = bool(f.can_id & CAN_RTR_FLAG)
    return (f.ts // US, f.can_id & 0x1FFFFFFF, bool(f.can_id & CAN_EFF_FLAG) and not err, rtr, err,
            bool(f.flags & F_FD), bool(f.flags & F_BRS), bool(f.flags & F_ESI),
            not f.flags & F_TX, b"" if rtr else f.data)


def test_python_can_reads_our_files():
    if not need("can", what="the python-can cross-check of the formats"):
        return
    import can
    tmp = tempfile.mkdtemp(prefix="can-formats-")
    readers = {"candump": can.CanutilsLogReader, "asc": can.ASCReader, "trc": can.TRCReader,
               "blf": can.BLFReader, "csv": can.CSVReader}
    try:
        for fmt, reader in readers.items():
            path = os.path.join(tmp, "x" + F.FORMATS[fmt].extension)
            # python-can's own CSV columns; its candump reader stops at a raw DLC ("_C")
            opts = {"dialect": "python-can"} if fmt == "csv" else {"raw_dlc": False} \
                if fmt == "candump" else {}
            with F.open_writer(fmt, path, buses=["can0"], **opts) as w:
                for bus, batch in golden_batches():
                    w.write(batch, bus)
            kw = {"relative_timestamp": False} if fmt == "asc" else {}
            got = [_pc_key(m) for m in reader(path, **kw)]
            want = []
            for _bus, f in golden_records():
                k = list(_frame_key(f))
                if k[4]:                              # error frames
                    if fmt == "trc":
                        continue                      # python-can's TRC reader skips them
                    if fmt in ("candump", "asc"):     # python-can keeps no error details there
                        if fmt == "candump" and not f.can_id & 0x80:
                            # python-can takes an error frame without the bus-error class for a
                            # 29-bit data frame: its reader's limit, the line is can-utils'
                            k = [k[0], f.can_id & 0x1FFFFFFF, True, False, False, False, False,
                                 False, True, f.data]
                        else:
                            k[1], k[2], k[9] = 0, fmt != "asc" and k[2], b""
                    if fmt == "blf":
                        k[2] = False
                if fmt == "trc" and k[5] and k[7] and not k[6]:
                    k[6] = True     # python-can reads PEAK's "FE" (ESI only) as BRS + ESI
                if fmt == "csv":                       # python-can's CSV: no FD, no direction
                    k[5] = k[6] = k[7] = False
                    k[8] = True
                if fmt == "asc" and k[4]:
                    k[2] = False
                want.append(tuple(k))
            if fmt == "asc":                          # python-can: an ASC error frame is "extended"
                got = [g[:2] + (False,) + g[3:] if g[4] else g for g in got]
            assert len(got) == len(want), (fmt, len(got), len(want))
            for g, w_ in zip(got, want):
                assert g == w_, f"{fmt}:\n  python-can {g}\n  expected   {w_}"
    finally:
        for name in os.listdir(tmp):
            os.remove(os.path.join(tmp, name))
        os.rmdir(tmp)
    print("python-can 4.6 reads candump / ASC / TRC / BLF / CSV (its dialect) written here with "
          "the same frames (its readers' known limits aside)  OK")


def test_we_read_python_can_files():
    if not need("can", what="reading python-can's files"):
        return
    import can
    t0 = T0 / 1e9 + 1.0                       # a whole ms: ASC / BLF headers keep ms
    msgs = [
        can.Message(timestamp=t0, arbitration_id=0x123, data=b"\x01\x02\x03", is_extended_id=False),
        can.Message(timestamp=t0 + 0.000250, arbitration_id=0x1ABCDE, data=b"\xAA" * 8,
                    is_extended_id=True, is_rx=False),
        can.Message(timestamp=t0 + 0.0015, arbitration_id=0x456, is_remote_frame=True, dlc=6,
                    is_extended_id=False),
        can.Message(timestamp=t0 + 0.002, arbitration_id=0x789, is_fd=True, bitrate_switch=True,
                    data=bytes(range(20)) + bytes(4), is_extended_id=False),
        can.Message(timestamp=t0 + 0.003, is_error_frame=True),
        can.Message(timestamp=t0 + 0.004, arbitration_id=0x7FF, is_fd=True, error_state_indicator=True,
                    data=bytes(64), is_extended_id=False, is_rx=False),
    ]
    tmp = tempfile.mkdtemp(prefix="can-formats-")
    writers = {"candump": can.CanutilsLogWriter, "asc": can.ASCWriter, "trc": can.TRCWriter,
               "blf": can.BLFWriter, "csv": can.CSVWriter}
    try:
        for fmt, writer in writers.items():
            path = os.path.join(tmp, "y" + F.FORMATS[fmt].extension)
            w = writer(path)
            kept = []
            for m in msgs:
                if fmt == "trc" and (m.is_fd or m.is_remote_frame or m.is_error_frame):
                    continue                              # python-can writes no such TRC rows
                if fmt == "csv" and m.is_fd:
                    continue                              # nor CAN FD into CSV
                w.on_message_received(m)
                kept.append(m)
            w.stop()
            reader = F.open_reader(path)
            got = [r.frame for r in reader]
            assert reader.skipped == 0, (fmt, reader.problems)
            assert len(got) == len(kept), (fmt, len(got), len(kept))
            for f, m in zip(got, kept):
                want = list(_pc_key(m))
                have = list(_frame_key(f))
                if m.is_error_frame:
                    assert f.can_id & CAN_ERR_FLAG and f.length == 8, (fmt, f)
                    continue
                if m.is_remote_frame:
                    rtr_len = f.length
                    assert rtr_len == (0 if fmt == "candump" else 6), (fmt, f)   # candump: "R" only
                want[0] = round(m.timestamp * 1e6)
                have[0] = f.ts // US
                if fmt == "csv":
                    want[8] = True                        # python-can's CSV has no direction
                assert have == want, f"{fmt}:\n  read     {have}\n  python-can {want}"
    finally:
        for name in os.listdir(tmp):
            os.remove(os.path.join(tmp, name))
        os.rmdir(tmp)
    print("files python-can writes (candump, ASC, TRC, BLF, CSV) read here with the same frames  OK")


# ------------------------------------------------------------------ BLF, read here
_LOGG = struct.Struct("<4sLBBBBBBBBQQLL8H8H")
_LOBJ = struct.Struct("<4sHHLL")
_T0_SYSTEMTIME = (2025, 11, 6, 29, 10, 0, 0, 0)       # T0: Saturday 2025-11-29 10:00 UTC
EXT = 0x80000000                                      # BLF's extended-id bit


def _blf_object(kind: int, payload: bytes, stamp: int = 0, *, version: int = 1,
                flags: int = 2) -> bytes:
    """An object of a BLF stream: its header (version 1 or 2; flags 1: the time stamp in
    10 µs, 2: in ns) and payload, padded."""
    head = struct.pack("<LHHQ", flags, 0, 0, stamp) if version == 1 else \
        struct.pack("<LBxHQ8x", flags, 0, 0, stamp)
    size = _LOBJ.size + len(head) + len(payload)
    return _LOBJ.pack(b"LOBJ", _LOBJ.size + len(head), version, size, kind) + head + payload \
        + bytes(size % 4)


def _blf_container(stored: bytes, method: int, size: int) -> bytes:
    """A LOG_CONTAINER (method 2: zlib, 0: stored) that says it holds `size` bytes."""
    body = struct.pack("<H6xL4x", method, size) + stored
    n = _LOBJ.size + len(body)
    return _LOBJ.pack(b"LOBJ", _LOBJ.size, 1, n, 10) + body + bytes(n % 4)


def _blf_file(stream: bytes, piece: int = 128 << 10, method: int = 2) -> bytes:
    """A BLF file of a stream of objects, cut into containers of `piece` bytes."""
    out = [_LOGG.pack(b"LOGG", 144, 5, 0, 0, 0, 2, 6, 8, 1, 0, 0, 0, 0, *_T0_SYSTEMTIME,
                      *([0] * 8)).ljust(144, b"\0")]
    for i in range(0, len(stream), piece):
        chunk = stream[i:i + piece]
        out.append(_blf_container(zlib.compress(chunk) if method == 2 else chunk, method,
                                  len(chunk)))
    return b"".join(out)


def _blf_stream() -> tuple[bytes, list[tuple[str, Frame]]]:
    """An object of each kind the reader takes (and one it passes over), and the records
    they are."""
    err = bytes([0, 0x10, 0, 0, 0, 0, 0x80, 0x7F])
    stream = b"".join([
        _blf_object(1, struct.pack("<HBBL8s", 1, 0, 3, 0x123, b"\x01\x02\x03"), 100, flags=1),
        _blf_object(65, b"an application's text" + bytes(15)),
        _blf_object(86, struct.pack("<HBBL8s", 1, 0x01, 12, 0x18DAF110 | EXT, bytes(range(8)))
                    + bytes(8), 2_000_000, version=2),
        _blf_object(101, struct.pack("<BBBBLLLLLLLHBBL", 2, 13, 32, 0, 0x7FF, 0, 0x1000 | 0x2000,
                                     0, 0, 0, 0, 0, 1, 0, 0) + bytes(range(32)), 3_000_000),
        _blf_object(73, struct.pack("<HHLBBBxLLH2x8s", 1, 0, 0, 0, 0, 8, 0,
                                    CAN_ERR_CRTL | CAN_ERR_CNT, 0, err), 4_000_000),
        _blf_object(100, struct.pack("<HBBLLBBB5x64s", 2, 0, 15, 0x100, 0, 0, 0x1 | 0x4, 64,
                                     bytes(range(64))), 5_000_000),
        _blf_object(1, struct.pack("<HBBL8s", 1, 0x80, 4, 0x456, bytes(8)), 6_000_000),
        _blf_object(100, struct.pack("<HBBLLBBB5x64s", 1, 0, 10, 0x200, 0, 0, 0, 8,
                                     bytes(range(8)).ljust(64, b"\0")), 7_000_000),
    ])
    want = [
        ("1", Frame(1, T0 + 1_000 * US, 0, 0x123, 0, 3, b"\x01\x02\x03", ORIGIN_BUS)),
        ("1", Frame(2, T0 + 2_000 * US, 0, 0x18DAF110 | CAN_EFF_FLAG, F_TX | 12 << F_RAW_DLC_SHIFT,
                    8, bytes(range(8)), ORIGIN_LOCAL)),
        ("2", Frame(3, T0 + 3_000 * US, 0, 0x7FF, F_FD | F_BRS | F_TX, 32, bytes(range(32)),
                    ORIGIN_LOCAL)),
        ("1", Frame(4, T0 + 4_000 * US, 0, CAN_ERR_FLAG | CAN_ERR_CRTL | CAN_ERR_CNT, 0, 8, err,
                    ORIGIN_BUS)),
        ("2", Frame(5, T0 + 5_000 * US, 0, 0x100, F_FD | F_ESI, 64, bytes(range(64)), ORIGIN_BUS)),
        ("1", Frame(6, T0 + 6_000 * US, 0, 0x456 | CAN_RTR_FLAG, 0, 4, b"", ORIGIN_BUS)),
        # (a classic frame in a CAN_FD_MESSAGE keeps its DLC 10)
        ("1", Frame(7, T0 + 7_000 * US, 0, 0x200, 10 << F_RAW_DLC_SHIFT, 8, bytes(range(8)),
                    ORIGIN_BUS)),
    ]
    return stream, want


def _read_blf(data: bytes) -> tuple[list[tuple[str, Frame]], F.Reader, int]:
    """(records, the reader, the most memory Python held while reading)."""
    tracemalloc.start()
    try:
        reader = F.open_reader(io.BytesIO(data))
        got = [(r.bus, r.frame) for r in reader]
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return got, reader, peak


def test_blf_read_here():
    stream, want = _blf_stream()
    for piece in (len(stream), 37, 5):        # one container; objects cut across containers
        for method in (2, 0):
            reader = F.open_reader(io.BytesIO(_blf_file(stream, piece, method)))
            got = [(r.bus, r.frame) for r in reader]
            assert reader.skipped == 0, (piece, method, reader.problems)
            assert got == want, (piece, method, got)
    # without python-can: read (the golden file too), not written
    saved = sys.modules.get("can")
    sys.modules["can"] = None              # (import can raises ImportError)
    try:
        got = [(r.bus, r.frame) for r in F.open_reader(os.path.join(FIXTURES, "sample.blf"))]
        assert got == [expected("blf", bus, f, i + 1) for i, (bus, f) in enumerate(golden_records())]
        try:
            F.open_writer("blf", io.BytesIO())
        except F.FormatUnavailable as e:
            assert "python-can" in str(e), e
        else:
            raise AssertionError("writing BLF needs python-can")
    finally:
        if saved is None:
            sys.modules.pop("can", None)
        else:
            sys.modules["can"] = saved
    print("BLF read here without python-can: classic, extended, raw DLC, CAN FD (64-byte "
          "objects too), error frames, remote requests, 10 µs and ns times, objects cut across "
          "containers, zlib or stored  OK")


def test_blf_limits():
    stream, want = _blf_stream()
    header = _blf_file(b"")
    # a decompression bomb: 64 MiB of zeros in a container of 64 KB, after a good one
    bomb = _blf_container(zlib.compress(bytes(64 << 20), 9), 2, 128 << 10)
    assert len(bomb) < 100_000
    got, reader, peak = _read_blf(_blf_file(stream) + bomb)
    assert got == want and reader.skipped == 1, (got, reader.problems)
    assert "holds more than 4 MiB" in reader.problems[0], reader.problems
    assert peak < 16 << 20, f"{peak >> 20} MiB held to read a {len(bomb)} byte container"
    # an object larger than a container may be: passed over, never held
    big = _LOBJ.pack(b"LOBJ", 32, 1, 6 << 20, 65) + bytes((6 << 20) - _LOBJ.size)
    first, last = _blf_object(1, struct.pack("<HBBL8s", 1, 0, 1, 0x10, b"\x01" + bytes(7))), \
        _blf_object(1, struct.pack("<HBBL8s", 1, 0, 1, 0x20, b"\x02" + bytes(7)))
    got, reader, peak = _read_blf(_blf_file(first + big + last))
    assert [(r[1].can_id, r[1].data) for r in got] == [(0x10, b"\x01"), (0x20, b"\x02")], got
    assert reader.skipped == 1 and "passed over" in reader.problems[0], reader.problems
    assert peak < 4 << 20, f"{peak >> 20} MiB held for an object passed over"
    # what ends the reading, with the frames before it
    cases = [
        (header + _blf_container(stream, 7, len(stream)), "compressed with method 7"),
        (header + _LOBJ.pack(b"LOBJ", 16, 1, 64 << 20, 10), f"an object of {64 << 20} bytes"),
        (header + _blf_container(b"no zlib here", 2, 12), "does not inflate"),
        (_blf_file(stream, 64)[:-20], "the file ends inside"),
        (_blf_file(stream) + b"LOBX" + bytes(12), "no object where the next one should begin"),
    ]
    for data, why in cases:
        reader = F.open_reader(io.BytesIO(data))
        got = [(r.bus, r.frame) for r in reader]
        assert got == want[:len(got)], (why, got)
        assert reader.skipped >= 1 and why in reader.problems[-1], (why, reader.problems)
    # an object header of a version nobody knows: that frame is skipped and counted
    odd = _LOBJ.pack(b"LOBJ", 32, 3, 48, 1) + bytes(32)
    reader = F.open_reader(io.BytesIO(_blf_file(stream[:48] + odd + stream[48:])))
    assert [(r.bus, r.frame) for r in reader] == want and reader.skipped == 1, reader.problems
    try:
        list(F.open_reader(io.BytesIO(b"LOGX" + bytes(200)), "blf"))
    except F.FormatError:
        pass
    else:
        raise AssertionError("a file without LOGG is no BLF")
    print("BLF is not trusted: a container is inflated to 4 MiB at most (a decompression bomb "
          "stops the reading, with the frames before it), an object too large is passed over, "
          "other damage ends the file with its reason  OK")


# ------------------------------------------------------------------ pcapng / pcap details
def _blocks(data: bytes) -> list[tuple[int, bytes]]:
    out, pos = [], 0
    while pos < len(data):
        kind, size = struct.unpack_from("<II", data, pos)
        out.append((kind, data[pos + 8:pos + size - 4]))
        pos += size
    return out


def test_pcapng_layout():
    enc = pcapng.PcapngEncoder(buses=["can0"], descriptions={"can0": "lab bus"})
    out = enc.head()
    f1 = Frame(10, T0 + 123456789, 0, 0x18DAF110 | CAN_EFF_FLAG, F_TX, 3, b"\x01\x02\x03", 1)
    f2 = Frame(11, T0 + 2, 0, 0x7FF, F_FD | F_BRS | F_ESI, 12, bytes(range(12)), 0)
    f3 = Frame(12, T0 + 3, 0, 0x123, 9 << F_RAW_DLC_SHIFT, 8, bytes(8), 0)
    out += enc.encode([f1, f2], "can0")
    enc.note_dropped(5)
    out += enc.encode([f3], "can1")          # a bus that comes later: its own interface block
    blocks = _blocks(out)
    kinds = [k for k, _ in blocks]
    assert kinds == [pcapng.SHB, pcapng.IDB, pcapng.EPB, pcapng.EPB, pcapng.IDB, pcapng.EPB], kinds
    shb = blocks[0][1]
    assert struct.unpack_from("<IHHq", shb) == (0x1A2B3C4D, 1, 0, -1)
    idb = blocks[1][1]
    assert struct.unpack_from("<HHI", idb)[0] == pcapng.LINKTYPE_CAN_SOCKETCAN
    assert b"can0" in idb and b"lab bus" in idb and struct.pack("<HHB", 9, 1, 9) in idb
    epb = blocks[2][1]
    iface, hi, lo, cap, orig = struct.unpack_from("<IIIII", epb)
    assert iface == 0 and (hi << 32 | lo) == T0 + 123456789 and cap == orig == 16
    pkt = epb[20:20 + cap]
    assert pkt[:4] == struct.pack(">I", 0x18DAF110 | CAN_EFF_FLAG)        # big-endian, with EFF
    assert pkt[4] == 3 and pkt[5] == 0 and pkt[8:11] == b"\x01\x02\x03"
    assert struct.pack("<HHI", pcapng.EPB_FLAGS, 4, pcapng.FLAG_OUTBOUND) in epb
    assert struct.pack("<HHQ", pcapng.EPB_PACKETID, 8, 10) in epb
    fd = blocks[3][1]
    pkt = fd[20:20 + struct.unpack_from("<I", fd, 12)[0]]
    assert len(pkt) == 72 and pkt[4] == 12 and pkt[5] == pcapng.CANFD_FDF | pcapng.CANFD_BRS | pcapng.CANFD_ESI
    assert struct.pack("<HHI", pcapng.EPB_FLAGS, 4, pcapng.FLAG_INBOUND) in fd
    raw = blocks[5][1]
    assert struct.unpack_from("<I", raw)[0] == 1                            # interface of can1
    assert raw[20 + 7] == 9                                                 # len8_dlc
    assert struct.pack("<HHQ", pcapng.EPB_DROPCOUNT, 8, 5) in raw
    reader = pcapng.PcapReader(io.BytesIO(out))
    recs = list(reader)
    assert [r.bus for r in recs] == ["can0", "can0", "can1"] and [r.frame for r in recs] == [
        f1._replace(origin=ORIGIN_LOCAL), f2, f3]
    assert reader.dropped == 5
    print("pcapng: section + interface block per bus (name, description, ns), big-endian id "
          "with flags, FD flags byte, len8_dlc, direction, packet id, drop count  OK")


def _pcap(order: str, nano: bool, linktype: int, packets: list[tuple[int, bytes]]) -> bytes:
    magic = 0xA1B23C4D if nano else 0xA1B2C3D4
    out = struct.pack(order + "IHHiIII", magic, 2, 4, 0, 0, 262144, linktype)
    for ts, data in packets:
        frac = ts % 10**9 if nano else ts % 10**9 // 1000
        out += struct.pack(order + "IIII", ts // 10**9, frac, len(data), len(data)) + data
    return out


def test_pcap_files():
    classic = struct.pack(">IBBBB", 0x123, 2, 0, 0, 0) + b"\x0A\x0B" + bytes(6)
    fd_flagged = struct.pack(">IBBBB", 0x456 | CAN_EFF_FLAG, 16, pcapng.CANFD_FDF | pcapng.CANFD_BRS,
                             0, 0) + bytes(range(16)) + bytes(48)
    fd_legacy = struct.pack(">IBBBB", 0x10, 8, 0, 0, 0) + bytes(64)      # 72 bytes, no FDF: CAN FD
    err = struct.pack(">IBBBB", CAN_ERR_FLAG | 0x20, 8, 0, 0, 0) + bytes(8)
    rtr = struct.pack(">IBBBB", 0x55 | CAN_RTR_FLAG, 3, 0, 0, 0) + bytes(8)
    cut = struct.pack(">IBBBB", 0x66, 8, 0, 0, 0) + b"\x01\x02"
    pkts = [(T0 + 1_000, classic), (T0 + 2_000, fd_flagged), (T0 + 3_000, fd_legacy),
            (T0 + 4_000, err), (T0 + 5_000, rtr), (T0 + 6_000, cut)]
    for order in ("<", ">"):
        for nano in (False, True):
            reader = F.open_reader(io.BytesIO(_pcap(order, nano, 227, pkts)))
            frames = [r.frame for r in reader]
            assert [f.ts for f in frames] == [T0 + 1_000, T0 + 2_000, T0 + 3_000, T0 + 4_000, T0 + 5_000]
            assert frames[0].data == b"\x0A\x0B" and frames[1].flags == F_FD | F_BRS
            assert frames[1].can_id == 0x456 | CAN_EFF_FLAG and frames[2].flags == F_FD
            assert frames[3].can_id == CAN_ERR_FLAG | 0x20 and frames[4].length == 3
            assert reader.skipped == 1 and "cut packet" in reader.problems[0], reader.problems
    reader = F.open_reader(io.BytesIO(_pcap("<", False, 1, pkts)))      # Ethernet
    assert list(reader) == [] and reader.skipped == len(pkts), reader.skipped
    assert "link type 1" in reader.problems[0], reader.problems
    try:
        list(F.open_reader(io.BytesIO(b"\xa1\xb2\xc3\xd4" + b"\x00" * 3), "pcap"))
    except F.FormatError:
        pass
    else:
        raise AssertionError("a cut pcap header")
    print("pcap: both byte orders, µs and ns, FD by its flag or its 72-byte length, error and "
          "remote frames; cut packets and other link types skipped and counted  OK")


def test_pcapng_foreign_and_broken():
    # a big-endian section with a µs interface (no if_tsresol) and an Ethernet interface
    def opt(code, value):
        return struct.pack(">HH", code, len(value)) + value + b"\x00" * (-len(value) % 4)

    def block(kind, body):
        return struct.pack(">II", kind, 12 + len(body)) + body + struct.pack(">I", 12 + len(body))

    pkt = struct.pack(">IBBBB", 0x321, 1, 0, 0, 0) + b"\x99" + bytes(7)
    data = block(pcapng.SHB, struct.pack(">IHHq", 0x1A2B3C4D, 1, 0, -1)) + \
        block(pcapng.IDB, struct.pack(">HHI", 227, 0, 0) + opt(2, b"slcan0") + opt(0, b"")) + \
        block(pcapng.IDB, struct.pack(">HHI", 1, 0, 0)) + \
        block(pcapng.EPB, struct.pack(">IIIII", 0, 0, 1_000_000, len(pkt), len(pkt)) + pkt +
              opt(2, struct.pack(">I", 2)) + opt(0, b"")) + \
        block(pcapng.EPB, struct.pack(">IIIII", 1, 0, 5, 4, 4) + b"\x00" * 4) + \
        block(pcapng.EPB, struct.pack(">IIIII", 7, 0, 5, 4, 4) + b"\x00" * 4) + \
        block(0x0BAD, b"\x00" * 8)
    reader = F.open_reader(io.BytesIO(data))
    recs = list(reader)
    assert [(r.bus, r.frame.ts, r.frame.data, bool(r.frame.flags & F_TX)) for r in recs] == \
        [("slcan0", 1_000_000_000, b"\x99", True)], recs
    assert reader.skipped == 2, (reader.skipped, reader.problems)    # Ethernet, undescribed interface
    # a block that claims to be huge: the file is broken there, the frames before it count
    good = F.encoder("pcapng").encode([golden_records()[0][1]], "can0")
    huge = good + struct.pack("<II", pcapng.EPB, 0x7FFFFFF0)
    reader = F.open_reader(io.BytesIO(huge))
    assert len(list(reader)) == 1 and reader.skipped == 1, reader.problems
    print("pcapng: big-endian sections, µs interfaces, other link types and unknown blocks; "
          "an impossible block length ends the file with what came before  OK")


# ------------------------------------------------------------------ broken input
def test_broken_lines_are_counted():
    text = (b"(1700000000.000001) can0 123#11\n"
            b"hello\n"
            b"(abc) can0 123#00\n"
            b"(1.0) can0 123#0\n"
            b"(1.0) can0 1234567890#00\n"
            b"(1.0) can0 800#00\n"
            b"(1.0) can0 123#R9\n"
            b"(1.0) can0 123#00112233445566778899\n"
            b"(1.0) can0 123#0011_C\n"
            b"(1.0) can0 " + b"1" * 9000 + b"\n"
            b"(1700000000.000002) can0 124#22 T\n")
    reader = F.open_reader(io.BytesIO(text), "candump")
    frames = [r.frame for r in reader]
    assert [f.can_id for f in frames] == [0x123, 0x124] and frames[1].flags & F_TX
    assert reader.skipped == 9, (reader.skipped, reader.problems)
    assert any("longer than" in p for p in reader.problems), reader.problems

    asc = (b"date Sun Nov 29 10:00:00.000 am 2026\nbase hex  timestamps absolute\n"
           b"   0.001 1  123 Rx d 8 01 02\n"          # too few bytes for DLC 8
           b"   0.002 1  FFFF Rx d 1 01\n"            # 11-bit id out of range
           b"   0.003 1  123 Rx d 1 01\n")
    reader = F.open_reader(io.BytesIO(asc), "asc")
    assert [r.frame.can_id for r in reader] == [0x123] and reader.skipped == 2, reader.problems

    # TRC: an ER row without its direction, a column $COLUMNS does not name (skipped and
    # counted, not a RuntimeError or KeyError out of the reader)
    trc = (b";$FILEVERSION=2.1\r\n;$STARTTIME=46355.5\r\n1 0.000 ER 1 x\r\n"
           b"2 1.000 DT 1 0123 Rx - 1 05\r\n")
    reader = F.open_reader(io.BytesIO(trc))
    assert [r.frame.can_id for r in reader] == [0x123] and reader.skipped == 1, reader.problems
    assert "ER row without Rx or Tx" in reader.problems[0], reader.problems
    trc = b";$FILEVERSION=2.1\r\n;$COLUMNS=N,O\r\n1 0.000 DT 1 0123 Rx - 1 05\r\n"
    reader = F.open_reader(io.BytesIO(trc))
    assert list(reader) == [] and reader.problems == ["line 3: no column T in $COLUMNS"], \
        reader.problems

    csv = b"time,id,data\n1.5,123,0102\n2.5,zz,00\n3.5,7FF,0\n"
    reader = F.open_reader(io.BytesIO(csv), "csv")
    assert [r.frame.can_id for r in reader] == [0x123] and reader.skipped == 2, reader.problems
    try:
        list(F.open_reader(io.BytesIO(b"a,b,c\n1,2,3\n"), "csv"))
    except F.FormatError:
        pass
    else:
        raise AssertionError("CSV without time and id columns")
    try:
        F.open_reader(io.BytesIO(b"\x00\x01garbage"))
    except F.FormatError:
        pass
    else:
        raise AssertionError("garbage of no format")
    print("broken lines and fields are skipped and counted with their reasons; files of no "
          "format are refused  OK")


def test_times_out_of_range():
    # a $STARTTIME of 1e999000 days is a Decimal still; as an int it would have 3.3 million
    # bits, added to every frame: refused before that, the frames count from 0
    rows = "".join(f"{i} {i}.000 DT 1 0123 Rx - 1 0{i % 10}\r\n" for i in range(1, 6))
    for start in ("1e999000", "-1e999000", "Infinity", "NaN", "sNaN", "1e30"):
        trc = (f";$FILEVERSION=2.1\r\n;$STARTTIME={start}\r\n;$COLUMNS=N,O,T,B,I,d,R,L,D\r\n"
               + rows).encode()
        reader = F.open_reader(io.BytesIO(trc))
        frames = [r.frame for r in reader]
        assert [f.ts for f in frames] == [i * 1_000_000 for i in range(1, 6)], \
            (start, [f.ts.bit_length() for f in frames])
        assert reader.problems == ["line 2: unreadable $STARTTIME"], (start, reader.problems)
    # a time past int64 ns in a row: that row is skipped and counted
    text = (b"(1700000000.000001) can0 123#11\n(99999999999999999999.5) can0 124#22\n"
            b"(" + b"9" * 4000 + b") can0 125#33\n")
    reader = F.open_reader(io.BytesIO(text), "candump")
    assert [r.frame.can_id for r in reader] == [0x123] and reader.skipped == 2, reader.problems
    print("times past 2**63 ns ($STARTTIME, a row's time) are refused before they become "
          "huge ints  OK")


def test_detect():
    for name, (fmt, _opts) in GOLDEN.items():
        with open(os.path.join(FIXTURES, name), "rb") as f:
            assert F.detect(f.read(4096)) == fmt, name
    assert F.detect(b"LOGG" + bytes(10)) == "blf"
    assert F.detect(b"", "x.TRC") == "trc" and F.detect(b"", "x.pcap") == "pcap"
    assert F.detect(b"timestamp,arbitration_id,extended,remote,error,dlc,data\n") == "csv"
    assert F.detect(b"nothing here") is None
    print("formats are told from their content (and the name when it is empty)  OK")


def main():
    test_roundtrip_text_formats()
    test_roundtrip_pcapng()
    test_roundtrip_blf()
    test_blf_being_written()
    test_streaming_writer_and_rotation()
    test_exact_time_stamps()
    test_golden_files()
    test_foreign_files()
    test_python_can_reads_our_files()
    test_we_read_python_can_files()
    test_pcapng_layout()
    test_pcap_files()
    test_pcapng_foreign_and_broken()
    test_blf_read_here()
    test_blf_limits()
    test_broken_lines_are_counted()
    test_times_out_of_range()
    test_detect()
    print("\nPASS: CAN log file formats")


if __name__ == "__main__":
    main()
