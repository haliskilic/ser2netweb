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
  * a segment that can't be opened, has a damaged header or is gone, and a session whose
    record is damaged, fail the download, a session list also where the segment is outside
    its range but a session began or ended in it; a kept reader that saw a segment before it
    could be read; a session list of one session; CSV cells where a
    spreadsheet splits at ";"; a CAN remote request's length; a CAN pcapng's gaps and what
    comes after its last frame;
  * file names, media types, the formats a viewer may take (the session lists only),
    times as the REST API takes them.

Run: python3 tests/history/test_history_export.py [--regen]  (--regen writes the golden files)
"""
import csv
import datetime
import gzip
import importlib.util
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import time
import types
import zipfile
from unittest import mock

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
                # (the frame that was refused was never on the bus: not in it)
                assert len(frames) == 6 and 0x7E1 not in [x.frame.can_id for x in frames], frames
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


TRAFFIC_FORMATS = ("text", "csv", "jsonl", "pcapng")
SESSION_FORMATS = ("sessions-csv", "sessions-json")


def _whole_or_error(folder: str, fmt: str, whole: bytes, **kw) -> str:
    """The ExportError of an export ("": it is the same as `whole`); one that lacks
    something without a word fails."""
    with HistoryReader(folder) as r:
        try:
            got = export(r, fmt, **kw)
        except hx.ExportError as e:
            return str(e)
    assert got == whole, f"{fmt}: {len(got)} of {len(whole)} bytes and no error"
    return ""


def test_segment_that_cant_be_read():
    """A segment in the middle that can't be opened, with a damaged header, or gone: no
    download ends as if it were whole; one of a time without it is not held up."""
    tmp = tempfile.mkdtemp(prefix="s2n_hx_seg_")
    try:
        key = data.build_many(tmp, n=4000)
        folder = os.path.join(tmp, key)
        with HistoryReader(folder) as r:
            infos = r.segments()
            assert len(infos) >= 3, [i.name for i in infos]
            second, name = infos[1].seq, infos[1].name
            before, after = infos[0].min_ts, infos[2].blocks[-1].max_ts
            whole = {f: export(r, f) for f in TRAFFIC_FORMATS + SESSION_FORMATS}
            tail = export(r, "jsonl", after)
            early = export(r, "jsonl", None, before)
        path = os.path.join(folder, name)
        with open(path, "rb") as fh:
            blob = fh.read()

        def damaged_header() -> None:
            with open(path, "r+b") as fh:
                fh.write(b"\x00" * 8)

        for case, do in (("header", damaged_header), ("missing", lambda: os.remove(path))):
            do()
            for fmt, want in whole.items():
                why = _whole_or_error(folder, fmt, want)
                if case == "missing":
                    assert f"segment {second}: it is missing" in why, (fmt, why)
            # (a range that ends before it, or begins after it)
            assert _whole_or_error(folder, "jsonl", tail, start=after) == "", case
            assert _whole_or_error(folder, "jsonl", early, end=before) == "", case
            with open(path, "wb") as fh:
                fh.write(blob)
        out = os.path.join(tmp, "out.log")
        os.remove(path)
        assert history_cli.main(["export", folder, "-f", "text", "-o", out]) == 2
        assert not os.path.exists(out)
        with open(path, "wb") as fh:
            fh.write(blob)
        # opening it fails once (too many open files): the same
        source = type(HistoryReader(folder)._src)
        real = source.open
        for n in (name, infos[-1].name):
            def refuse(self, wanted, n=n):
                if wanted == n:
                    raise OSError(24, "Too many open files")
                return real(self, wanted)
            source.open = refuse
            try:
                for fmt, want in whole.items():
                    why = _whole_or_error(folder, fmt, want)
                    assert "Too many open files" in why, (fmt, n, why)
            finally:
                source.open = real
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("a segment that can't be opened, has a damaged header or is gone: every format "
          "fails (or has its records), also the session lists; other times are given  OK")


def test_session_lists():
    """A session list says when the record a session began with can't be read, and takes
    the filter `session`."""
    tmp = tempfile.mkdtemp(prefix="s2n_hx_sess_")
    try:
        key = data.build_mapping(tmp)
        folder = os.path.join(tmp, key)
        with HistoryReader(folder) as r:
            rows = json.loads(export(r, "sessions-json"))["sessions"]
            assert [x["sid"] for x in rows] == [1, 2, 3], rows
            one = json.loads(export(r, "sessions-json", filters={"session": 2}))["sessions"]
            assert one == rows[1:2], one
            text = export(r, "sessions-csv", filters={"session": 2}).decode("utf-8-sig")
            assert [ln.split(",")[0] for ln in text.splitlines()] == ["sid", "2"], text
            # (the filters of the traffic say nothing of a session: as before)
            all3 = export(r, "sessions-json", filters={"direction": "to"})
            assert len(json.loads(all3)["sessions"]) == 3, all3
        key = data.build_many(tmp, n=1200)
        folder = os.path.join(tmp, key)
        with HistoryReader(folder) as r:
            info = r.segments()[0]
            s = r.session(1)
            assert info.closed and s and s["user"] == "op", s
            at = next(b for b in info.blocks if b.first_no <= s["open_no"] <= b.last_no)
        with open(os.path.join(folder, info.name), "r+b") as fh:
            fh.seek(at.offset + 60)
            byte = fh.read(1)
            fh.seek(-1, os.SEEK_CUR)
            fh.write(bytes([byte[0] ^ 0xFF]))
        for fmt in SESSION_FORMATS:
            with HistoryReader(folder) as r:
                try:
                    got = export(r, fmt)
                except hx.ExportError as e:
                    assert "can't be read on" in str(e), e
                else:
                    raise AssertionError(f"{fmt}: a session without its user: {got[-300:]!r}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("session lists: one session's (session=), an error when its record is damaged  OK")


def test_session_lists_around_a_segment():
    """A session list of another time than a segment that can't be read: an error when one
    of its sessions began or may have ended there, whole when none did."""
    import random
    tmp = tempfile.mkdtemp(prefix="s2n_hx_around_")
    rng = random.Random(3)
    key = "m-a00000000031"
    st = data._store(tmp, key, "around", "mapping", data.Clock(), segment_bytes=16 * 1024)
    folder = os.path.join(tmp, key)

    def put(sid: int, n: int) -> None:
        for i in range(n):
            st.to_device(sid, rng.randbytes(60))
            if i % 100 == 99:   # (the writer keeps up, as in data.build_many)
                st.flush().result(30)

    def rows(start=None, end=None):
        with HistoryReader(folder) as r:
            try:
                return [(s["sid"], s.get("user"), s["opened"], s["closed"], s["open"])
                        for s in json.loads(export(r, "sessions-json", start, end))["sessions"]]
            except hx.ExportError as e:
                return str(e)

    try:
        first = st.open_session("raw", "10.0.0.1:1", "first", "operator")
        put(first, 1200)
        second = st.open_session("raw", "10.0.0.2:2", "second", "operator")
        third = st.open_session("raw", "10.0.0.3:3", "third", "operator")
        put(second, 1500)
        st.close_session(third, "client-closed")
        put(second, 2500)
        st.close()   # (first and second end here)
        with HistoryReader(folder) as r:
            infos = r.segments()

            def holds(no: int) -> int:
                return next(n for n, i in enumerate(infos)
                            if i.blocks[0].first_no <= no <= i.blocks[-1].last_no)

            opened = holds(r.session(second)["open_no"])
            closed = holds(r.session(third)["close_no"])
        last = len(infos) - 1
        assert 0 < opened and opened + 1 < closed < last - 1, (opened, closed, last)
        late = infos[last].min_ts - 1
        early = infos[0].min_ts
        between = infos[opened + 1].max_ts   # (all three are open then)
        source = type(HistoryReader(folder)._src)
        real = source.open
        want = {a: rows(*a) for a in ((late, None), (None, early), (between, between))}
        assert [len(w) for w in want.values()] == [2, 1, 3], want

        def check(n: int, args: tuple, whole: bool) -> None:
            """Segment n gone, then one that can't be opened, for the list of `args`."""
            path = os.path.join(folder, infos[n].name)
            with open(path, "rb") as fh:
                blob = fh.read()

            def refuse(self, name):
                if name == infos[n].name:
                    raise OSError(24, "Too many open files")
                return real(self, name)

            for case in ("missing", "open"):
                if case == "missing":
                    os.remove(path)
                else:
                    source.open = refuse
                try:
                    got = rows(*args)
                finally:
                    source.open = real
                    with open(path, "wb") as fh:
                        fh.write(blob)
                if whole:
                    assert got == want[args], (case, n, args, got)
                else:
                    assert isinstance(got, str) and f"segment {infos[n].seq}" in got, \
                        (case, n, args, got)

        check(opened, (late, None), False)      # second began there, and has not ended
        check(closed, (between, between), False)   # third ended there, after the range
        check(opened + 1, (late, None), True)   # nothing began or ended there
        check(closed, (late, None), True)       # third is not in the range
        check(opened, (None, early), True)      # the others began after the range
    finally:
        st.close()
        shutil.rmtree(tmp, ignore_errors=True)
    print("session lists of another time than a segment not read: an error when a session "
          "began or ended in it, else whole  OK")


def test_reader_kept_over_a_new_segment():
    """A reader kept by the manager that saw a segment before its header was written, or
    failed to open it once, gives whole files once it can read it."""
    tmp = tempfile.mkdtemp(prefix="s2n_hx_kept_")
    try:
        key = data.build_many(tmp, n=1500)
        folder = os.path.join(tmp, key)
        with HistoryReader(folder) as r:
            name = r.segments()[-1].name
            whole = {f: export(r, f) for f in TRAFFIC_FORMATS + SESSION_FORMATS}
        path = os.path.join(folder, name)
        with open(path, "rb") as fh:
            blob = fh.read()
        for case in ("begun", "open"):
            with HistoryReader(folder) as r:
                source, real = type(r._src), r._src.open
                if case == "begun":
                    with open(path, "wb"):
                        pass
                    r.segments()
                else:   # (part of it read before)
                    with open(path, "wb") as fh:
                        fh.write(blob[:len(blob) // 2])
                    r.segments()

                    def refuse(self, wanted):
                        if wanted == name:
                            raise OSError(24, "Too many open files")
                        return real(wanted)
                    kept, source.open = source.open, refuse
                    try:
                        with open(path, "wb") as fh:
                            fh.write(blob)
                        r.segments()
                    finally:
                        source.open = kept
                with open(path, "wb") as fh:
                    fh.write(blob)
                for fmt, want in whole.items():
                    assert export(r, fmt) == want, (case, fmt)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("a kept reader: a segment listed before its header, or not opened once, is no "
          "error later, and its records are in the file  OK")


def test_csv_split_at_semicolons():
    """No cell begins a formula where a spreadsheet splits the line at ";" either."""
    for text, want in (("x;=1+1", "x;'=1+1"), ("a; -12;+7;b", "a;' -12;'+7;b"),
                       ('x;"=1+1;', "x;'\"=1+1;"), ("x;\u200b@y", "x;'\u200b@y"),
                       ("=1;=2", "'=1;'=2"), ("a;b;1", "a;b;1"), ("a-b=c", "a-b=c")):
        assert hx.csv_cell(text) == want, (text, hx.csv_cell(text))
    tmp = tempfile.mkdtemp(prefix="s2n_hx_csv_")
    try:
        st = data._store(tmp, "m-a00000000007", "csv", "mapping", data.Clock())
        sid = st.open_session("raw", "10.0.0.5:1", "u;=1+1", "operator")
        st.to_device(sid, b"x;=cmd|' /C calc'!A0;")
        st.from_device(b'y;"=1+1;z')
        st.close()
        with HistoryReader(os.path.join(tmp, "m-a00000000007")) as r:
            for fmt in ("csv", "sessions-csv"):
                rows = list(csv.reader(io.StringIO(export(r, fmt).decode("utf-8-sig")),
                                       delimiter=";"))
                cells = [c for row in rows for c in row]
                bad = [c for c in cells if c.lstrip(' "').startswith(("=", "+", "-", "@"))]
                assert len(cells) > len(rows) and not bad, (fmt, bad)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("CSV: no formula after a ; in a cell either  OK")


def test_can_details():
    """A remote request keeps the length it asks for; a pcapng file has every gap, and what
    came after the last frame."""
    from ser2netweb.can.formats import read_frames
    from ser2netweb.can.frame import CAN_RTR_FLAG, Frame
    tmp = tempfile.mkdtemp(prefix="s2n_hx_can_")

    def can_line(name: str):
        clock = data.Clock()
        return data._store(tmp, f"c-{name}", name, "can", clock), clock

    def comments(name: str, **kw) -> list:
        with HistoryReader(os.path.join(tmp, f"c-{name}")) as r:
            blob = export(r, "pcapng", **kw)
        out = []
        for kind, p in _pcapng_blocks(blob):
            if kind == 6:
                cap = struct.unpack_from("<I", p, 12)[0]
                out.append([c.decode() for c in
                            _options(p, 20 + cap + (-cap % 4)).get(1, [])])
        return out

    try:
        st, clock = can_line("rtr")
        st.can_rx([Frame(1, clock.wall(), 0, 0x7DF | CAN_RTR_FLAG, 0, 8, b"", 0)])
        st.close()
        with HistoryReader(os.path.join(tmp, "c-rtr")) as r:
            assert "rx 7DF [8] RTR" in export(r, "text").decode()
            row = next(x for x in csv.DictReader(io.StringIO(
                export(r, "csv").decode("utf-8-sig"))) if x["type"] == "can_rx")
            assert (row["length"], row["hex"], row["can_flags"]) == ("8", "", "RTR"), row
            assert "7DF#R8" in export(r, "candump").decode()
            blf = ("blf",) if importlib.util.find_spec("can") else ()   # (python-can)
            for fmt in ("candump", "asc", "trc", "pcapng", *blf):
                got = [x.frame for x in read_frames(io.BytesIO(export(r, fmt)), fmt)]
                assert [(f.length, f.data) for f in got] == [(8, b"")], (fmt, got)

        st, clock = can_line("gaps")
        for i in range(30):
            st.event("bus-state", state=f"s{i}")
        st.lost(7, "frames", "queue-full")
        st.can_rx([Frame(1, clock.wall(), 0, 0x123, 0, 1, b"\x01", 0)])
        st.event("stop")
        st.lost(100, "frames", "queue-full")
        st.close()
        first, last = comments("gaps")
        assert any("not recorded: 7 frames" in c for c in first), first
        assert len(first) <= 16 and any("more events (see a text export)" in c
                                        for c in first), first
        assert any("event stop" in c for c in last) and \
            any("not recorded: 100 frames" in c for c in last), last
        # a range without a frame: its events all the same; without anything: no packet
        only = comments("gaps", filters={"types": ["gap"]})
        assert len(only) == 1 and sum("not recorded" in c for c in only[0]) == 2, only
        assert comments("gaps", end=data.START - 10**9) == []
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("CAN: a remote request's length in every format; pcapng: gaps before events, the "
          "events after the last frame, a range without frames  OK")


def test_utc_headers():
    """ASC and TRC files with times in UTC say that their own date is local time."""
    tmp = tempfile.mkdtemp(prefix="s2n_hx_utc_")
    try:
        keys = data.build_all(tmp)
        with HistoryReader(os.path.join(tmp, keys["can"])) as r:
            for fmt in ("asc", "trc", "candump"):
                text = export(r, fmt, utc=True).decode("latin-1")
                assert ("start time: this computer's local time" in text) == (fmt != "candump")
                assert "times: UTC\n" not in text or fmt == "candump", (fmt, text[:400])
                assert "local time" not in export(r, "candump", utc=True).decode()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("ASC and TRC: what is UTC and what is not  OK")


def test_segment_cut_after_its_header():
    tmp = tempfile.mkdtemp(prefix="s2n_hx_cut_")
    try:
        key = data.build_many(tmp, n=9000)
        with HistoryReader(os.path.join(tmp, key)) as r:
            info = [i for i in r.segments() if i.closed][1]
            path, length = os.path.join(tmp, key, info.name), info.header.length
        with open(path, "r+b") as fh:
            fh.truncate(length)
        with HistoryReader(os.path.join(tmp, key)) as r:
            for fmt in ("text", "csv"):
                try:
                    export(r, fmt)
                except hx.ExportError as e:
                    assert f"segment {info.seq}: it is cut short" in str(e), e
                else:
                    raise AssertionError(f"{fmt}: as if whole")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("a segment cut right after its header: the download fails  OK")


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

    class NoLocalTime(datetime.datetime):   # (Windows: its C library can't convert it)
        def astimezone(self, tz=None):
            raise OSError(22, "Invalid argument")
    with mock.patch.object(hx, "datetime", types.SimpleNamespace(
            datetime=NoLocalTime, timezone=datetime.timezone, timedelta=datetime.timedelta)):
        try:
            hx.parse_time("1969-07-20T20:17:00")
        except ValueError as e:
            assert str(e).startswith("not a time: '1969-07-20T20:17:00'"), e
        else:
            raise AssertionError("1969")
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
            test_utc_headers()
            test_segment_cut_after_its_header()
            test_names_and_times()
            test_failures_raise()
            test_segment_that_cant_be_read()
            test_session_lists()
            test_session_lists_around_a_segment()
            test_reader_kept_over_a_new_segment()
            test_csv_split_at_semicolons()
            test_can_details()
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    print("\nPASS: the traffic history's downloads")
