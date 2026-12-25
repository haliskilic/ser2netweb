"""The traffic history's downloads (ser2netweb/history/export.py) and `ser2netweb history
export`.

Checked:
  * every text format against its golden file (tests/fixtures/history/): text (the trace
    format with ms, the UTC offset, the session and its address, sessions, line events and
    gaps on lines of their own, Modbus decoded), CSV, JSON Lines, candump, ASC, TRC and the
    session lists (CSV, JSON) of a mapping, a Modbus gateway and a CAN bus; the files are
    made from histories with known content (tests/_history_data.py);
  * pcapng parsed back: one interface for the line (LINKTYPE_USER0 for a mapping's bytes,
    LINKTYPE_CAN_SOCKETCAN for a CAN bus), a packet per data record with its direction
    flag and ns time stamp, the session and its address and the line's events in comments;
    a CAN bus's file read back by can/formats gives its frames;
  * the raw archive verifies offline (`history verify`), reads like the folder, and
    `history export` converts it (also with filters and gzip); BLF through python-can when
    it is installed, else refused with what to install;
  * filters (session, direction, types, text, hex, CAN id) and a time range; gzip; a filter
    that is no filter refused before the first byte; formats for the wrong kind of line;
  * file names, media types, the formats a viewer may take (the session lists only),
    times as the REST API takes them.

Run: python3 tests/history/test_history_export.py [--regen]  (--regen writes the golden files)
"""
import gzip
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _history_data as data

from ser2netweb.history import cli as history_cli
from ser2netweb.history import export as hx
from ser2netweb.history.reader import HistoryReader, verify_path

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOLDEN = os.path.join(HERE, "fixtures", "history")
REGEN = "--regen" in sys.argv
NOW = data.START + 9 * 10**12   # the export's time in the headers
# the formats whose bytes are compared with a golden file, per line
GOLDEN_FORMATS = {"mapping": ("text", "csv", "jsonl", "sessions-csv", "sessions-json"),
                  "gateway": ("text", "jsonl"),
                  "can": ("text", "csv", "candump", "asc", "trc", "sessions-json")}
# (ASC and TRC write the local time of their start in their header: compared in UTC only)
LOCAL_TIME_FORMATS = ("asc", "trc")


def _utc() -> bool:
    """Run in UTC, so the formats that write local time are the same everywhere (False
    where the time zone can't be set: Windows)."""
    os.environ["TZ"] = "UTC"
    if hasattr(time, "tzset"):
        time.tzset()
        return True
    return False


def export(reader, fmt, *args, **opts) -> bytes:
    opts.setdefault("now_ns", NOW)
    opts.setdefault("utc", True)
    return b"".join(hx.iter_export(reader, fmt, *args, **opts))


def _golden(name: str, got: bytes) -> None:
    path = os.path.join(GOLDEN, name)
    if REGEN:
        os.makedirs(GOLDEN, exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(got)
        return
    with open(path, "rb") as fh:
        want = fh.read()
    if got != want:
        g, w = got.decode("utf-8", "replace").splitlines(), want.decode("utf-8", "replace").splitlines()
        diff = next((i for i, (a, b) in enumerate(zip(g, w)) if a != b), min(len(g), len(w)))
        raise AssertionError(f"{name} differs from its golden file at line {diff + 1}:\n"
                             f"  got:  {g[diff] if diff < len(g) else '(end)'}\n"
                             f"  want: {w[diff] if diff < len(w) else '(end)'}")


def test_golden_files(folder, keys, utc_ok):
    for which, formats in GOLDEN_FORMATS.items():
        with HistoryReader(os.path.join(folder, keys[which])) as r:
            for fmt in formats:
                if fmt in LOCAL_TIME_FORMATS and not utc_ok:
                    continue
                got = export(r, fmt, modbus=which != "can")
                _golden(f"{which}-{fmt}{hx.FORMATS[fmt].extension}", got)
    if REGEN:
        print(f"golden files written to {GOLDEN}")
        return
    print("text, CSV, JSON Lines, candump, ASC, TRC and the session lists: the same as "
          "their golden files  OK")


def test_text_content(folder, keys):
    with HistoryReader(os.path.join(folder, keys["mapping"])) as r:
        text = export(r, "text", modbus=True).decode()
        assert "#1 10.0.0.5:51234 open kind=raw user=ali role=operator may_write=yes" in text
        assert "#1 10.0.0.5:51234 net>ser [13] 73 33 63" in text, text
        assert "#0 - !! not recorded: 12 bytes (queue-full)" in text, text
        assert "event baud-change user=veli baudrate=19200" in text, text
        assert "| RTU unit 1 FC03 Read Holding Registers addr 16 count 2" in text, text
        assert "response addr 16 values 7 9 in " in text, text
        assert "close reason=shutdown" in text, text
        both = export(r, "text", content="both").decode()
        assert "| s3cret-pass␍␊" in both and "·[32mOK·[0m ü␍␊" in both, both
        local = export(r, "text", utc=False).decode()
        assert local.count("+") or local.count("-"), local   # (a UTC offset on each line)
        # a filter: one session, a direction, a text search
        one = export(r, "text", filters={"session": 1}).decode()
        assert "10.0.0.6" not in one and "#1 10.0.0.5:51234 close" in one, one
        to = export(r, "csv", filters={"direction": "to"}).decode().splitlines()
        assert all(",from," not in ln for ln in to) and any(",to," in ln for ln in to), to
        hit = export(r, "jsonl", filters={"text": "PASSWORD"}).decode().splitlines()
        assert len(hit) == 1 and json.loads(hit[0])["text"] == "Password: ", hit
        hexhit = export(r, "jsonl", filters={"hex": "01 03 04"}).decode().splitlines()
        assert len(hexhit) == 1 and json.loads(hexhit[0])["hex"].startswith("010304"), hexhit
        only = export(r, "jsonl", filters={"types": ["session_open"]}).decode().splitlines()
        assert [json.loads(x)["sid"] for x in only] == [1, 2, 3], only
        # a time range
        rows = [json.loads(x) for x in export(r, "jsonl").decode().splitlines()]
        mid = rows[len(rows) // 2]["ts"]
        later = [json.loads(x) for x in export(r, "jsonl", mid).decode().splitlines()]
        assert later and all(x["ts"] >= mid for x in later) and len(later) < len(rows)
        # gzip
        assert gzip.decompress(export(r, "csv", gzip=True)) == export(r, "csv")
        for bad in ({"direction": "sideways"}, {"types": ["nothing"]}, {"color": "red"}):
            try:
                hx.iter_export(r, "text", filters=bad)
            except ValueError:
                pass
            else:
                raise AssertionError(f"filter {bad} was taken")
        for fmt in ("candump", "asc", "trc", "blf"):
            try:
                hx.iter_export(r, fmt)
            except (ValueError, hx.FormatUnavailable):
                pass
            else:
                raise AssertionError(f"{fmt} for a mapping")
        try:
            hx.iter_export(r, "raw", filters={"session": 1})
        except ValueError:
            pass
        else:
            raise AssertionError("a raw archive with a filter")
    with HistoryReader(os.path.join(folder, keys["gateway"])) as r:
        text = export(r, "text", modbus=True).decode()
        assert "{tid=5 unit=1}" in text or "{unit=1 tid=5}" in text, text
        assert "exception 02 Illegal Data Address" in text, text
        assert "CRC bad" in text, text
    with HistoryReader(os.path.join(folder, keys["can"])) as r:
        text = export(r, "text").decode()
        assert "rx 18FF50E5x [8] 00 01 02" in text and "1F0 [12]" in text and "FD BRS" in text
        assert "tx[refused] 7E1 [3] 02 10 03" in text, text
        hit = export(r, "candump", filters={"can_id": 0x123}).decode()
        assert "123#0102" in hit and "18FF50E5" not in hit, hit
    print("text export: sessions, typed bytes, gaps, line events, Modbus; filters (session, "
          "direction, text, hex, types, CAN id), a time range, gzip; what is no filter or "
          "not for this kind of line refused  OK")


def _pcapng_blocks(blob: bytes):
    i = 0
    while i < len(blob):
        kind, size = struct.unpack_from("<II", blob, i)
        yield kind, blob[i + 8:i + size - 4]
        i += size


def _options(body: bytes, at: int) -> dict:
    out: dict = {}
    while at + 4 <= len(body):
        code, n = struct.unpack_from("<HH", body, at)
        if code == 0:
            break
        out.setdefault(code, []).append(body[at + 4:at + 4 + n])
        at += 4 + n + (-n % 4)
    return out


def test_pcapng(folder, keys):
    from ser2netweb.can.formats import read_frames
    with HistoryReader(os.path.join(folder, keys["mapping"])) as r:
        blob = export(r, "pcapng", modbus=True)
        events = [e for e in r.iter_events() if e.is_data]
    blocks = list(_pcapng_blocks(blob))
    assert blocks[0][0] == 0x0A0D0D0A and [k for k, _b in blocks].count(1) == 1, blocks[:3]
    idb = next(b for k, b in blocks if k == 1)
    assert struct.unpack_from("<H", idb)[0] == hx.LINKTYPE_USER0
    assert _options(idb, 8)[2] == [b"PLC-1"], _options(idb, 8)
    packets = [b for k, b in blocks if k == 6]
    data_packets = [p for p in packets if struct.unpack_from("<I", p, 12)[0]]
    assert len(data_packets) == len(events), (len(data_packets), len(events))
    for p, ev in zip(data_packets, events):
        _iface, hi, lo, cap, _orig = struct.unpack_from("<IIIII", p)
        assert (hi << 32 | lo) == ev.ts and p[20:20 + cap] == ev.data
        opts = _options(p, 20 + cap + (-cap % 4))
        flag = struct.unpack("<I", opts[2][0])[0]
        assert flag == (2 if ev.direction == "to" else 1), (flag, ev.direction)
        comments = [c.decode() for c in opts.get(1, [])]
        if ev.sid == 1:
            assert any("#1 10.0.0.5:51234 ali net>ser" in c for c in comments), comments
    notes = [c.decode() for p in packets for c in _options(
        p, 20 + struct.unpack_from("<I", p, 12)[0] + (-struct.unpack_from("<I", p, 12)[0] % 4)).get(1, [])]
    assert any("open kind=raw user=ali" in n for n in notes), notes
    assert any("RTU unit 1 FC03" in n for n in notes), notes
    assert any("close reason=shutdown" in n for n in notes), notes   # (after the last packet)
    with HistoryReader(os.path.join(folder, keys["can"])) as r:
        blob = export(r, "pcapng")
        can_events = [e for e in r.iter_events() if e.type in (7, 8)]
    recs = read_frames(io.BytesIO(blob), "pcapng")
    assert [(x.frame.can_id, x.frame.data, x.frame.ts) for x in recs] == \
        [(e.can_id, e.data, e.ts) for e in can_events], recs
    assert [bool(x.frame.flags & 0x08) for x in recs] == [e.type == 8 for e in can_events]
    print("pcapng: one interface per line (raw payload / SocketCAN), a packet per data "
          "record with direction and ns time, sessions and events in comments; read back  OK")


def test_raw_archive_and_cli(folder, keys):
    tmp = tempfile.mkdtemp(prefix="s2n_hx_")
    try:
        with HistoryReader(os.path.join(folder, keys["mapping"])) as r:
            blob = export(r, "raw")
            want_text = export(r, "text", modbus=True)
            want_csv = export(r, "csv", filters={"session": 2})
        zpath = os.path.join(tmp, "plc.zip")
        with open(zpath, "wb") as fh:
            fh.write(blob)
        assert zipfile.is_zipfile(zpath)
        result = verify_path(zpath)
        assert result["ok"] and result["status"] == "verified", result
        with HistoryReader(zpath) as z:
            assert export(z, "text", modbus=True) == want_text
            try:
                hx.iter_export(z, "raw")
                list(hx.iter_export(z, "raw"))
            except ValueError:
                pass
            else:
                raise AssertionError("a raw archive of a raw archive")
        assert history_cli.main(["verify", zpath]) == 0
        out = os.path.join(tmp, "plc.log")
        assert history_cli.main(["export", zpath, "--format", "text", "--utc", "--modbus",
                                 "-o", out]) == 0
        with open(out, "rb") as fh:
            got = fh.read()
        # (the header names the export's time)
        assert got.split(b"\n", 3)[3] == want_text.split(b"\n", 3)[3], got[:300]
        out2 = os.path.join(tmp, "s2.csv.gz")
        assert history_cli.main(["export", os.path.join(folder, keys["mapping"]), "-f", "csv",
                                 "--session", "2", "--gzip", "-o", out2]) == 0
        with gzip.open(out2, "rb") as fh:
            assert fh.read() == want_csv
        assert history_cli.main(["export", zpath, "-f", "text", "--dir", "to", "--type",
                                 "nothing", "-o", out]) == 2
        assert history_cli.main(["export", os.path.join(tmp, "none.zip"), "-f", "text"]) == 2
        assert history_cli.main(["export", zpath, "-f", "text", "--from", "yesterday"]) == 2
        # BLF: through python-can when it is there
        with HistoryReader(os.path.join(folder, keys["can"])) as r:
            try:
                hx.check("blf", "can")
            except hx.FormatUnavailable as e:
                assert "python-can" in str(e)
                print("  (python-can is not installed: BLF refused with what to install)")
            else:
                from ser2netweb.can.formats import read_frames
                blf = export(r, "blf")
                frames = read_frames(io.BytesIO(blf), "blf")
                assert len(frames) == 7, frames
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("raw archive: verifies offline, reads like the folder; `history export` converts "
          "it (filters, gzip), refuses what it can't read; BLF  OK")


def test_failures_raise():
    """A history that can't be read on fails the export, never ends it as if whole: a
    damaged block (also where the filters leave its place out), a raw archive's segment that
    can't be read; the command line then deletes what it had written."""
    tmp = tempfile.mkdtemp(prefix="s2n_hx_bad_")
    try:
        key = data.build_many(tmp, n=3000)
        folder = os.path.join(tmp, key)
        segs = sorted(n for n in os.listdir(folder) if n.endswith(".s2h"))
        assert len(segs) >= 2, segs
        path = os.path.join(folder, segs[0])
        with open(path, "r+b") as fh:   # (a byte in the middle of its block's data)
            fh.seek(os.path.getsize(path) // 2)
            byte = fh.read(1)
            fh.seek(-1, os.SEEK_CUR)
            fh.write(bytes([byte[0] ^ 0xFF]))
        for fmt, flt in (("text", None), ("csv", {"types": ["to_device"]}),
                         ("jsonl", {"text": "cmd"}), ("pcapng", {"session": 1})):
            with HistoryReader(folder) as r:
                try:
                    b"".join(hx.iter_export(r, fmt, filters=flt))
                except hx.ExportError as e:
                    assert f"segment {int(segs[0][:8])}" in str(e) and key in str(e), e
                else:
                    raise AssertionError(f"{fmt} {flt}: a damaged block went unnoticed")
        out = os.path.join(tmp, "out.log")
        assert history_cli.main(["export", folder, "-f", "text", "-o", out]) == 2
        assert not os.path.exists(out), "a file that looks whole and is not"
        # the events view shows the damage as a gap (the History tab), the export fails
        with HistoryReader(folder) as r:
            assert any(hx.damage_of(e) for e in r.iter_events(types=["gap"]))
        if os.name == "posix" and os.geteuid() != 0:   # (root reads whatever its mode)
            last = os.path.join(folder, segs[-1])
            os.chmod(last, 0)
            try:
                with HistoryReader(folder) as r:
                    try:
                        b"".join(hx.iter_export(r, "raw"))
                    except hx.ExportError as e:
                        assert "could not be made whole" in str(e), e
                    else:
                        raise AssertionError("a raw archive without a segment went unnoticed")
            finally:
                os.chmod(last, 0o600)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("failures raise: a damaged block fails every format (filters or not), the command "
          "line leaves no file; a raw archive's unreadable segment fails it  OK")


def test_names_and_times():
    assert hx.filename("PLC 1/ä", "text", data.START, data.START + 10**9) == \
        "PLC_1_history_20270115-080000_20270115-080001.log"
    assert hx.filename("bench", "sessions-csv", gzip=True) == "bench_sessions.csv.gz"
    assert hx.media_type("pcapng") == "application/x-pcapng"
    assert hx.media_type("text", gzip=True) == "application/gzip"
    assert [f.name for f in hx.formats_for("mapping", content=False)] == \
        ["sessions-csv", "sessions-json"]
    assert "candump" in [f.name for f in hx.formats_for("can")]
    assert "candump" not in [f.name for f in hx.formats_for("mapping")]
    assert hx.parse_time("2027-01-15T08:00:00Z") == data.START
    assert hx.parse_time("2027-01-15T11:00:00.5+03:00") == data.START + 500_000_000
    assert hx.parse_time("2027-01-15 08:00:00.000000001z") == data.START + 1
    assert hx.parse_time(str(data.START)) == data.START
    assert hx.parse_time("") is None and hx.parse_time(None) is None
    for bad in ("tomorrow", "2027-13-01T00:00:00Z", "2027-01-15T08:00:00+3"):
        try:
            hx.parse_time(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(bad)
    assert hx.time_text(data.START, utc=True) == "2027-01-15 08:00:00.000Z"
    assert hx.iso_utc(data.START + 5) == "2027-01-15T08:00:00.000000005Z"
    assert hx.text_of(b"a\r\n\x00\xff", "utf-8") == "a␍␊·�"
    assert hx.text_of(b"\xfd", "iso-8859-9") == "ı"
    print("file names, media types, the viewer's formats, times as text and from text  OK")


if __name__ == "__main__":
    utc_ok = _utc()
    folder = tempfile.mkdtemp(prefix="s2n_hx_data_")
    try:
        keys = data.build_all(folder)
        test_golden_files(folder, keys, utc_ok)
        if not REGEN:
            test_text_content(folder, keys)
            test_pcapng(folder, keys)
            test_raw_archive_and_cli(folder, keys)
            test_names_and_times()
            test_failures_raise()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("\nPASS: the traffic history's downloads")
