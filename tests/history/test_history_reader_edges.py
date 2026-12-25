"""Edge cases of the traffic history's reader and its exports (ser2netweb/history/reader.py,
export.py): on histories a HistoryStore writes (tests/_history_data.py's clock) and on
segments made byte by byte, then damaged on purpose. Fast: no server, no socket.

Checked:
  * the reader's bounds: the shared block cache (a key kept once, large blocks not kept,
    the oldest dropped first), a closed segment's block index read only when a block of it
    is needed and kept within a budget, usage() without it (and kept while the files stay
    the same), a folder entry that is no file (a directory named like a segment: a GAP in
    its place; a dangling link) never stops a read, a raw archive's members (other files
    left out, too many or too large refused) and one without manifest.json;
  * damage is told, never a crash: a block whose header names the wrong number of records
    (a GAP "damaged" in its place; an export stops with ExportError), a segment too large
    to be one, a source that fails to open its files (sessions, a search, verify), a
    segment's first block unreadable (no SNAPSHOT: its sessions unknown);
  * what can't be read is said: a segment that can't be opened once, one that lost its end,
    a damaged block in a segment without footer (the blocks after it are read), a block
    index that can't be read, a folder that can't be listed; a damaged segment header hides
    no record; the archive neither takes the line for a new one nor passes over records;
  * sessions from SNAPSHOT records: a session id that is no number left out, a session
    another segment's SNAPSHOT no longer lists ended "not-recorded", a close without its
    open; the index of the segment being written taken from its store (live_index) or,
    when that fails or answers for another segment, from the records;
  * verify(): a missing anchor segment, chain heads that are none, a segment that is no
    segment (the newest one only begun: a tail, older: broken), another line's key, a
    footer's block index / SHA-256 / chain value changed, an older segment cut in a
    block, a segment that grew past the cap while it was read;
  * events(): the order argument, record types by number, a cancelled page keeps its
    cursor; time_ordered() puts late records in place; write_archive() cancelled, and one
    of its segments unreadable (left out; strict: OSError);
  * exports: unknown text encodings, times the system can't show in local time, RFC 3339
    without a zone and outside the years 1..9999, a session not recorded ("#N ?"), a
    serial bridge's directions, a clock step, SNAPSHOT records by name, Modbus metadata in
    CSV and pcapng comments, a CAN file of an empty range / from a start, the session list
    (other attributes, the open segment, cancelled), write_export() to a path and a file,
    a raw archive whose reader goes away or that is cancelled, a BLF file that runs out
    of disk space (python-can).

Run: python3 tests/history/test_history_reader_edges.py
"""
from __future__ import annotations

import builtins
import datetime
import errno
import hashlib
import io
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests import _history_data as data
from tests._history_data import START, Clock

from ser2netweb import storage
from ser2netweb.can.frame import Frame
from ser2netweb.history import export as X
from ser2netweb.history.archive import manager as AM
from ser2netweb.history import reader as RD
from ser2netweb.history import records as R
from ser2netweb.history import segment as S
from ser2netweb.history import store as ST
from ser2netweb.history.reader import HistoryReader, write_archive
from ser2netweb.history.store import HistoryStore

KEY = "m-a00000000001"
LIMIT = 50 * 1024 * 1024
MS = 1_000_000


class Tmp:
    """A temporary folder, removed afterwards."""

    def __enter__(self) -> str:
        self.path = tempfile.mkdtemp(prefix="s2n-hist-edges-")
        return self.path

    def __exit__(self, *exc) -> None:
        shutil.rmtree(self.path, ignore_errors=True)


def new_store(folder: str, clock: Clock, key: str = KEY, kind: str = "mapping",
              segment_bytes: int | None = None) -> HistoryStore:
    return HistoryStore(os.path.join(folder, key), key, limit=LIMIT, label="edge", kind=kind,
                        wall_ns=clock.wall, ref_ns=clock.ref, segment_bytes=segment_bytes)


def four_segments(folder: str) -> str:
    """A closed line of 4 segments (each a SNAPSHOT block, then one block of data that
    doesn't compress); its folder."""
    rng = random.Random(1)
    st = new_store(folder, Clock(), segment_bytes=16 * 1024)
    sid = st.open_session("raw", "10.0.0.1:1000", "ali", "operator")
    for i in range(3):
        st.to_device(sid, b"q%d" % i)
        st.from_device(rng.randbytes(20000))
        st.flush().result()
    st.close_session(sid, "done")
    st.close()
    return os.path.join(folder, KEY)


def many_blocks(folder: str, blocks: int = 6) -> str:
    """A closed line of one segment with `blocks` data blocks and one session; its folder."""
    st = new_store(folder, Clock())
    sid = st.open_session("raw", "10.0.0.2:2000", "veli", "operator")
    for i in range(blocks):
        st.to_device(sid, b"req %d" % i)
        st.from_device(b"ans %d" % i)
        st.flush().result()
    st.close_session(sid, "done")
    st.close()
    return os.path.join(folder, KEY)


def cut_footer(folder: str, seq: int | None = None) -> int:
    """Cut a segment back to its last whole block (as a crash leaves the one written):
    the newest one, or `seq`. Its new size."""
    with HistoryReader(folder) as r:
        infos = r.segments()
    info = infos[-1] if seq is None else next(i for i in infos if i.seq == seq)
    with open(os.path.join(folder, info.name), "r+b") as fh:
        fh.truncate(info.body_end)
    return info.body_end


def craft(folder: str, segs: list[dict], key: str = KEY) -> list[list[S.BlockRef]]:
    """A line's folder made byte by byte. segs: [{"blocks": [[(rtype, ts, sid, payload),
    ...], ...], "nrec": {block number: the record count its header names}}]; no footers
    (as segments a crash left). The BlockRefs of each segment."""
    os.makedirs(folder)
    S.write_manifest(folder, {"key": key, "label": "crafted", "kind": "mapping",
                              "anchor": S.ZERO_CHAIN.hex(), "anchor_seq": 1})
    chain, no, out = S.ZERO_CHAIN, 1, []
    for i, seg in enumerate(segs):
        body = bytearray(S.build_header(key, i + 1, START, chain))
        refs = []
        for k, recs in enumerate(seg["blocks"]):
            lo, hi = min(r[1] for r in recs), max(r[1] for r in recs)
            raw = R.block_start(lo)
            for rtype, ts, sid, payload in recs:
                R.put_record(raw, rtype, ts - lo, sid, payload)
            nrec = seg.get("nrec", {}).get(k, len(recs))
            blk = S.build_block(raw, lo, hi, lo, no, nrec)
            ref, why = S.check_block(blk, 0, len(body))
            assert ref is not None, why
            refs.append(ref)
            body += blk
            no += nrec
        chain = S.chain_next(chain, hashlib.sha256(body).digest())
        with open(os.path.join(folder, S.segment_name(i + 1)), "wb") as fh:
            fh.write(body)
        out.append(refs)
    return out


def js(**attrs) -> bytes:
    return R.json_payload(attrs)


def replace_bytes(path: str, offset: int, new: bytes) -> None:
    with open(path, "r+b") as fh:
        fh.seek(offset)
        fh.write(new)


def text_lines(reader: HistoryReader, **opts) -> list[str]:
    body = b"".join(X.iter_export(reader, "text", utc=True, now_ns=START, **opts))
    return body.decode("utf-8").splitlines()


def unread(events: list) -> list[tuple]:
    """(why, kind, segment) of the events that stand for records the reader could not read."""
    return [(e.attrs["why"], e.attrs.get("kind"), e.attrs["seq"]) for e in events
            if X.damage_of(e) is not None]


class Failing(RD._FolderSource):
    """A folder whose files named in `fail` can't be opened (that many times)."""

    def __init__(self, folder: str, **fail: int) -> None:
        super().__init__(folder)
        self.fail = {S.segment_name(int(k[1:])): n for k, n in fail.items()}
        self.opened = 0

    def open(self, name):
        if self.fail.get(name, 0) > 0:
            self.fail[name] -= 1
            raise OSError(errno.EIO, "Input/output error (test)")
        self.opened += 1
        return super().open(name)


def refused_export(reader: HistoryReader, fmt: str = "text", **opts) -> str:
    try:
        b"".join(X.iter_export(reader, fmt, **opts))
    except X.ExportError as e:
        return str(e)
    raise AssertionError(f"a {fmt} export of a history that can't be read was made whole")


# ---------------------------------------------------------------------------- the reader
def test_segment_not_opened_once():
    """A segment that can't be opened for a moment is a GAP in its place, and read the next
    time; the newest one's records are numbered as its store says."""
    with Tmp() as tmp:
        folder = four_segments(tmp)
        with HistoryReader(folder) as r:
            whole = [e.no for e in r.iter_events()]
            spans = [(i.blocks[0].first_no, i.blocks[-1].last_no) for i in r.segments()]
        for seq in (1, 2, 4):
            with HistoryReader(Failing(folder, **{f"s{seq}": 1})) as r:
                got = list(r.iter_events())
                assert unread(got) == [("damaged", "io", seq)], (seq, unread(got))
                gap = next(e for e in got if X.damage_of(e))
                assert gap.no == spans[seq - 1][0], (seq, gap.no, spans)
                if seq < 4:   # (up to the segment after it)
                    assert gap.attrs["records"] == spans[seq - 1][1] - gap.no + 1, gap.attrs
                assert [e.no for e in r.iter_events()] == whole, "read again"
            for fmt in ("text", "sessions-json"):
                with HistoryReader(Failing(folder, **{f"s{seq}": 1})) as r:
                    assert "Input/output error" in refused_export(r, fmt), (seq, fmt)
        # a range that begins within the segment's time, a page after a cursor within it
        with HistoryReader(folder) as r:
            info, info4 = r.segments()[1], r.segments()[3]
            info4.blocks = list(info4.blocks)
        with HistoryReader(Failing(folder, s2=99)) as r:
            evs = list(r.iter_events(info.max_ts, None))
            assert unread(evs)[0] == ("damaged", "io", 2), unread(evs)
            page = r.events(cursor=str(spans[1][0] + 1), limit=1)
            assert unread(page["events"]) == [("damaged", "io", 2)], page
            page = r.events(cursor=page["next"], limit=1)   # (said once, then on)
            assert unread(page["events"]) == [] and page["events"][0].no > spans[1][1], page
        # one read before and then written on, that fails: _read says so each time (the
        # archive's index asks it), a listing keeps what was read of it
        with open(os.path.join(folder, S.segment_name(4)), "rb") as fh:
            data = fh.read()
        ends = [b.offset for b in info4.blocks]
        cut = os.path.join(tmp, "cut")
        shutil.copytree(folder, cut)
        newest = os.path.join(cut, S.segment_name(4))
        with open(newest, "wb") as fh:
            fh.write(data[:ends[-1]])
        with HistoryReader(Failing(cut)) as r:
            before = [tuple(b) for b in r.segments()[3].blocks]
            assert len(before) == len(ends) - 1 > 0, (len(before), len(ends))
            with open(newest, "wb") as fh:
                fh.write(data)
            r._src.fail[S.segment_name(4)] = 3
            seg = r.segments()[3]
            assert [tuple(b) for b in seg.blocks] == before and not seg.problem, seg.problem
            for _ in range(2):
                seg.problem = ""
                r._read(seg)
                assert seg.problem and seg.io and len(seg.blocks) == len(before), seg.problem
            assert [len(i.blocks) for i in r.segments()][3] == len(ends), "read again"
        # the archive: the watermark is not above the newest record, nothing is passed over
        mark = {"no": spans[3][1], "gen": 1}
        with HistoryReader(Failing(folder, s4=1)) as r:
            r.live_index = lambda seq: (seq, spans[3][1], None)
            assert not AM.restarted(mark, 1, r.segments()), "taken for a new history"
        with HistoryReader(Failing(folder, s2=3)) as r:
            p = AM.plan(r.segments(), None, False)
            assert (p.after, p.upto, p.missed) == (0, spans[3][1], None), p
            try:
                list(AM._Range(r, p.after, p.upto).iter_events())
            except X.ExportError as e:
                assert "tried again later" in str(e), e
            else:
                raise AssertionError("an archive file went on over a segment not read")


def test_dropped_while_it_is_listed():
    """A segment the limit drops between the listing and its reading is left out (not
    damage); a folder that can't be listed is an error, not an empty history."""
    with Tmp() as tmp:
        folder = four_segments(tmp)

        class Dropping(RD._FolderSource):
            def open(self, name):
                if name == S.segment_name(1):
                    with builtins.open(os.path.join(folder, S.segment_name(2)), "rb") as fh:
                        anchor = S.parse_header(fh.read(4096)).prev_chain
                    S.write_manifest(folder, {**S.read_manifest(folder), "anchor_seq": 2,
                                              "anchor": anchor.hex()})
                    raise FileNotFoundError(errno.ENOENT, "gone", name)
                return super().open(name)

        with HistoryReader(Dropping(folder)) as r:
            assert [i.seq for i in r.segments()] == [2, 3, 4]
            assert unread(list(r.iter_events())) == []
        with HistoryReader(folder) as r, mock.patch.object(
                RD.os, "listdir", side_effect=OSError(errno.EMFILE, "Too many open files")):
            try:
                r.events()
            except OSError as e:
                assert e.errno == errno.EMFILE, e
            else:
                raise AssertionError("a folder that can't be listed read as empty")
        with HistoryReader(os.path.join(tmp, "none"), folder=True) as r:
            assert r.events()["events"] == []


def test_damaged_header_hides_nothing():
    with Tmp() as tmp:
        folder = four_segments(tmp)
        with HistoryReader(folder) as r:
            whole = [(e.no, e.payload) for e in r.iter_events()]
        for seq in (2, 4):
            with builtins.open(os.path.join(folder, S.segment_name(seq)), "rb") as fh:
                kept = fh.read()
            for footer in (True, False):
                if not footer:
                    cut_footer(folder, seq)
                replace_bytes(os.path.join(folder, S.segment_name(seq)), 10, b"\xff\xff")
                with HistoryReader(folder) as r:
                    got = [(e.no, e.payload) for e in r.iter_events()]
                    assert got == whole, (seq, footer, len(got), len(whole))
                    v = r.verify()
                assert v["broken_at"] == seq and "checksum" in v["problem"], v
            with builtins.open(os.path.join(folder, S.segment_name(seq)), "wb") as fh:
                fh.write(kept)
        # a whole header of a format to come: not read, said
        path = os.path.join(folder, S.segment_name(2))
        with builtins.open(path, "rb") as fh:
            head = S.parse_header(fh.read(4096))
        replace_bytes(path, 0, S.build_header(KEY, 2, head.created_ns, head.prev_chain, fmt=9))
        with HistoryReader(folder) as r:
            assert unread(list(r.iter_events())) == [("damaged", "format", 2)]
            first = r.segments()[1].blocks[0].first_no
            assert AM.still_damaged(r, first), "an archive would try it for ever"


def test_segment_that_lost_its_end():
    """An older segment cut in the middle: a GAP for the records missing, an export stops."""
    with Tmp() as tmp:
        folder = four_segments(tmp)
        with HistoryReader(folder) as r:
            info = r.segments()[1]
            last = info.blocks[-1]
            total = len(list(r.iter_events()))
        with open(os.path.join(folder, info.name), "r+b") as fh:
            fh.truncate(last.offset + 50)
        with HistoryReader(folder) as r:
            for _again in range(2):
                evs = list(r.iter_events())
                assert unread(evs) == [("damaged", "format", 2)], unread(evs)
            gap = next(e for e in evs if X.damage_of(e))
            assert (gap.no, gap.attrs["records"]) == (last.first_no, last.nrec), gap.attrs
            assert len(evs) == total - last.nrec + 1
            assert "segment 2" in refused_export(r)


def test_numbers_skipped_after_a_lost_end():
    """An unclean stop with no footer in the segment before the one begun then: the record
    numbers the store skipped (its MARK) are no missing records, exports go on; records
    really missing there are still said, and only those."""
    real = open
    for how in ("begun", "in use"):   # (the newest segment: nothing written, not opened)
        with Tmp() as tmp:
            folder = many_blocks(tmp)
            cut_footer(folder)
            path = os.path.join(folder, S.segment_name(1))
            if how == "begun":
                real(os.path.join(folder, S.segment_name(2)), "wb").close()

            def fails(name, *args, _path=path, _how=how, **kw):
                if _how == "in use" and str(name) == _path:
                    raise PermissionError(13, "in use", _path)
                return real(name, *args, **kw)

            with mock.patch.object(ST, "open", fails, create=True), \
                    mock.patch.object(HistoryStore, "OPEN_WAIT_S", 0):
                st = new_store(tmp, Clock())
                st.from_device(b"after")
                st.close()
            with HistoryReader(folder) as r:
                infos = r.segments()
                assert [i.closed for i in infos] == [False, True], how
                last, after = infos[0].blocks[-1], infos[1].blocks[0]
                assert after.first_no - last.last_no > 900_000, (how, last, after)
                for _again in range(2):
                    assert unread(list(r.iter_events())) == [], how
                assert any(e.payload == b"after" for e in r.iter_events()), how
                assert text_lines(r), how   # (an export is made to its end)
            if how == "in use":   # (the MARK's numbers begin at 1 there: nothing to tell)
                continue
            with real(path, "r+b") as fh:
                fh.truncate(last.offset + 5)
            with HistoryReader(folder) as r:
                for _again in range(2):
                    evs = list(r.iter_events())
                    assert unread(evs) == [("damaged", "format", last.nrec)], unread(evs)
                gap = next(e for e in evs if X.damage_of(e))
                assert gap.no == last.first_no, (gap.no, last)
                assert "segment 1" in refused_export(r)


def test_damage_in_a_segment_without_footer():
    """The blocks after a damaged one are read, the damaged place is a GAP, and a raw
    archive holds all of it (its check finds the damage)."""
    with Tmp() as tmp:
        folder = many_blocks(tmp, blocks=8)
        with HistoryReader(folder) as r:
            blocks = list(r.segments()[0].blocks)
        cut_footer(folder)
        path = os.path.join(folder, S.segment_name(1))
        for at, bad in ((4, blocks[4]), (0, blocks[0])):
            with builtins.open(path, "rb") as fh:
                kept = fh.read()
            replace_bytes(path, bad.offset + S.BLOCK_HEAD_LEN + 2, b"\x55\x55\x55")
            with HistoryReader(folder) as r:
                evs = r.events(limit=1000)["events"]
                assert unread(evs) == [("damaged", "format", 1)], (at, unread(evs))
                gap = next(e for e in evs if X.damage_of(e))
                assert (gap.no, gap.attrs["records"]) == (bad.first_no, bad.nrec), gap.attrs
                assert len(r.segments()[0].blocks) == len(blocks)
                assert evs[-1].no == blocks[-1].last_no, evs[-1]
                refused_export(r)
            out = os.path.join(tmp, f"line{at}.zip")
            write_archive(folder, out, strict=True)
            with HistoryReader(out) as r:
                v = r.verify()
                assert v["status"] == "broken", v
                assert len(r.segments()[0].blocks) == len(blocks)
            with builtins.open(path, "wb") as fh:
                fh.write(kept)


def test_block_index_on_demand():
    """A closed segment's block index is read when a block of it is needed, not to list the
    segments, for their sessions, for a page after the end or for usage(); those kept stay
    within a budget; one that can't be read is a GAP for the segment."""
    with Tmp() as tmp:
        folder = many_blocks(tmp, blocks=40)
        for _again in range(2):   # (each start of so small a line writes its segment on)
            with mock.patch.object(HistoryStore, "REOPEN_MAX", 0):
                st = new_store(tmp, Clock(start=START + (_again + 1) * 10**12))
                for i in range(40):
                    st.from_device(b"more %d" % i)
                    st.flush().result()
                st.close()
        real, reads = RD.read_index, []

        def counted(*a):
            reads.append(1)
            return real(*a)

        with mock.patch.object(RD, "read_index", counted), HistoryReader(folder) as r, \
                mock.patch.object(RD, "tick", side_effect=RD.tick) as ticks:
            infos = r.segments()
            assert len(infos) == 3 and all(i.closed for i in infos), len(infos)
            assert ticks.call_count >= 3, "the event loop waits for no segment list"
            last = infos[-1].blocks[-1].last_no
            assert sum(len(i.blocks) for i in infos) > 120
            assert r.events(cursor=str(last))["events"] == [] and r.usage()["records"] == last
            assert len(r.sessions()["sessions"]) == 1 or reads   # (its records: one index)
            reads.clear()
            page = r.events(cursor=str(infos[2].blocks[0].first_no), limit=5)["events"]
            assert len(page) == 5 and len(reads) <= 1, len(reads)
            want = [e.no for e in r.iter_events()]
            assert [e.no for e in r.iter_events(order="desc")] == want[::-1]
            for i, info in enumerate(infos):
                with builtins.open(os.path.join(folder, info.name), "rb") as fh:
                    foot = S.read_footer(S.file_reader(fh), info.size, 0)
                refs = S.footer_blocks(foot.meta)
                assert info.blocks[0] == refs[0] and info.blocks[-1] == refs[-1], i
                assert list(info.blocks) == refs and len(info.blocks) == len(refs), i
                assert list(reversed(info.blocks)) == refs[::-1], i
                assert (info.min_ts, info.max_ts) == (min(b.min_ts for b in refs),
                                                      max(b.max_ts for b in refs)), i
            one = 45 * S.BlockIndex.COST
            with mock.patch.object(RD, "_INDEXES", RD._BlockCache(one, part=1)):
                assert [e.no for e in r.iter_events()] == want
                assert 0 < RD._INDEXES.used <= one, RD._INDEXES.used
        src = Failing(folder)
        with HistoryReader(src) as r:
            infos = r.segments()
            src.fail[infos[1].name] = 10**6
            evs = list(r.iter_events())
            assert unread(evs) == [("damaged", "io", 2)], unread(evs)
            gap = next(e for e in evs if X.damage_of(e))
            assert gap.no + gap.attrs["records"] == infos[2].blocks[0].first_no, gap.attrs
            src.fail.clear()
            assert [e.no for e in r.iter_events()] == want


def test_usage_is_kept():
    """usage() of a folder whose files stay the same opens none of them again."""
    with Tmp() as tmp:
        folder = four_segments(tmp)
        with HistoryReader(folder) as r:
            refs = [b for i in r.segments() for b in i.blocks]
            oldest = r.segments()[0].min_ts
        want = {"segments": 4, "oldest": oldest, "newest": refs[-1].max_ts,
                "first_seq": 1, "last_seq": 4, "records": refs[-1].last_no}
        for n in range(3):
            src = Failing(folder)
            with HistoryReader(src) as r:
                got = r.usage()
            assert {k: got[k] for k in want} == want, got
            assert got["used"] == storage.folder_bytes(folder)
            assert (src.opened == 0) == (n > 0), (n, src.opened)
        os.remove(os.path.join(folder, S.segment_name(1)))
        with HistoryReader(folder) as r:
            assert (r.usage()["segments"], r.usage()["first_seq"]) == (3, 2), r.usage()


def test_session_index_of_a_growing_segment():
    """The open segment grows while its store is asked for its sessions: those in the newer
    blocks are not missed; a block not read once is read again."""
    with Tmp() as tmp:
        st = new_store(tmp, Clock())
        folder = os.path.join(tmp, KEY)
        a = st.open_session("raw", "10.0.0.1:1", "ali", "operator")
        for i in range(6):
            st.to_device(a, b"x%d" % i)
            st.flush().result()
        with HistoryReader(folder) as r:
            b = []

            def live(seq):
                got = st.open_index().result(60)
                st.close_session(a, "done")   # (meanwhile, and another request lists it)
                b.append(st.open_session("raw", "10.0.0.2:2", "veli", "operator"))
                st.flush().result(60)
                r.segments()
                return got

            r.live_index = live
            r.sessions()
            got = {s["sid"]: (s.get("user"), s["open"]) for s in r.sessions()["sessions"]}
            assert got == {a: ("ali", False), b[0]: ("veli", True)}, got
        st.close()
        cut_footer(folder)
        with HistoryReader(folder) as r, mock.patch.object(RD, "INDEX_RETRY_S", 0.0):
            real = r._raw
            r._raw = lambda info, ref: (_ for _ in ()).throw(OSError(errno.EIO, "once"))
            assert r._index(r.segments()[0]).find(a) is None
            r._raw = real
            assert r._index(r.segments()[0]).find(a) is not None, "read again"


def test_block_cache_bounds():
    c = RD._BlockCache(4000)
    c.put("a", [1], 100)
    c.put("a", [2], 100)                 # (kept once: the first stays)
    assert c.get("a") == [1] and c.used == 100, (c.get("a"), c.used)
    c.put("huge", [3], 1001)             # (over a quarter of the budget: never kept)
    assert c.get("huge") is None and "huge" not in c and c.used == 100
    for k in range(40):                  # (the oldest go first)
        c.put(("t", k), [k], 1000)
    assert c.used <= 4000 and "a" not in c and ("t", 39) in c, c.used
    c.drop("t")
    assert c.used == 0 and c.get(("t", 39)) is None


def test_entries_that_are_no_segment():
    """A directory named like a segment (and a dangling link) next to real segments: the
    reader goes on (a GAP in its place), verify names it, a raw archive leaves it out (strict: OSError)."""
    with Tmp() as tmp:
        folder = four_segments(tmp)
        before = HistoryReader(folder).events(limit=1000)["events"]
        os.mkdir(os.path.join(folder, S.segment_name(5)))
        with HistoryReader(folder) as r:
            infos = r.segments()
            assert [i.seq for i in infos] == [1, 2, 3, 4, 5]
            assert infos[-1].problem and infos[-1].io, infos[-1].problem
            got = r.events(limit=1000)["events"]
            assert [e.no for e in got[:-1]] == [e.no for e in before]
            assert unread(got) == [("damaged", "io", 5)] and got[-1].no == before[-1].no + 1
            v = r.verify()
        assert v["status"] == "broken" and v["broken_at"] == 5, v
        assert "segment 5 can't be read" in v["problem"], v["problem"]
        out = os.path.join(tmp, "line.zip")
        summary = write_archive(folder, out)
        with zipfile.ZipFile(out) as zf:
            names = sorted(zf.namelist())
        assert names == [S.segment_name(n) for n in range(1, 5)] + [S.MANIFEST], names
        assert summary["last_seq"] == 5, summary   # (listed, not written: not readable)
        try:
            write_archive(folder, os.path.join(tmp, "strict.zip"), strict=True)
        except OSError:
            pass
        else:
            raise AssertionError("a strict archive with an unreadable segment was made")
        os.rmdir(os.path.join(folder, S.segment_name(5)))
        if not hasattr(os, "symlink"):
            print("SKIP: dangling link: no os.symlink here")
            return
        try:
            os.symlink(os.path.join(tmp, "nowhere"), os.path.join(folder, S.segment_name(5)))
        except (OSError, NotImplementedError) as e:   # (Windows without the privilege)
            print(f"SKIP: dangling link: {e}")
            return
        with HistoryReader(folder) as r:
            assert [i.seq for i in r.segments()] == [1, 2, 3, 4]
            assert r.verify()["status"] == "verified"


def test_zip_source_bounds():
    with Tmp() as tmp:
        folder = four_segments(tmp)
        out = os.path.join(tmp, "line.zip")
        write_archive(folder, out)
        with zipfile.ZipFile(out, "a") as zf:   # (another file in it: not the history's)
            zf.writestr("README.txt", "not a segment")
        with HistoryReader(out) as r:
            assert [i.seq for i in r.segments()] == [1, 2, 3, 4]
            assert r.verify()["status"] == "verified"
            sizes = sum(i.size for i in r.segments())
            assert r.usage()["used"] == sizes, (r.usage(), sizes)
        with mock.patch.object(RD, "ARCHIVE_MEMBERS_MAX", 3):
            try:
                HistoryReader(out)
            except R.FormatError as e:
                assert "6 members" in str(e), e
            else:
                raise AssertionError("an archive of too many members was read")
        with mock.patch.object(RD, "ARCHIVE_TOTAL_MAX", 30000):
            try:
                HistoryReader(out)
            except R.FormatError as e:
                assert "too large" in str(e), e
            else:
                raise AssertionError("an archive too large was read")
        bare = os.path.join(tmp, "bare.zip")   # (segments only: no manifest.json)
        with zipfile.ZipFile(out) as src, zipfile.ZipFile(bare, "w") as dst:
            for n in src.namelist():
                if n.endswith(S.SUFFIX):
                    dst.writestr(n, src.read(n))
        src_obj = RD.open_source(bare)
        with HistoryReader(src_obj) as r:        # (a source given as it is)
            assert r.manifest() is None
            assert [i.seq for i in r.segments()] == [1, 2, 3, 4]
            v = r.verify()
            assert v["status"] == "broken" and "manifest.json" in v["problem"], v


def test_segment_too_large():
    with Tmp() as tmp:
        folder = many_blocks(tmp)
        size = cut_footer(folder)
        with HistoryReader(folder) as r:
            head = r.segments()[0].header.length
        with mock.patch.object(RD, "SEGMENT_FILE_MAX", size - head - 1):
            with HistoryReader(folder) as r:
                info = r.segments()[0]
                assert info.problem == "the segment is too large to be one", info.problem
                assert unread(r.events()["events"]) == [("damaged", "format", 1)]
                v = r.verify()
            assert v["status"] == "broken" and v["broken_at"] == 1, v
            assert f"too large to be a segment ({size} bytes)" in v["problem"], v["problem"]

        class Shrinking(RD._FolderSource):
            """Lists the segment smaller than it is (it grew after the listing)."""

            def segments(self):
                return [(seq, name, 100, mtime) for seq, name, _s, mtime in super().segments()]

        with mock.patch.object(RD, "SEGMENT_FILE_MAX", 1000):
            with HistoryReader(Shrinking(folder)) as r:
                v = r.verify()
        assert v["status"] == "broken" and v["problem"] == \
            "segment 1 is too large to be a segment", v
        # a segment that is only a header: nothing in it, nothing wrong
        with open(os.path.join(folder, S.segment_name(1)), "r+b") as fh:
            fh.truncate(head)
        with HistoryReader(folder) as r:
            info = r.segments()[0]
            assert info.blocks == [] and info.problem == "", info.problem
            assert r.events()["events"] == [] and r.usage()["oldest"] is None


def test_block_with_wrong_record_count():
    """A block whose header names 5 records but holds 2 (its checksum right): a GAP
    "damaged" in its place, the session known from its index but its close unreadable,
    an export stops."""
    t = START
    with Tmp() as tmp:
        folder = os.path.join(tmp, KEY)
        craft(folder, [{"blocks": [
            [(R.SNAPSHOT, t, 0, js(sessions={})), (R.SESSION_OPEN, t + MS, 4,
                                                   js(kind="raw", peer="p4"))],
            [(R.FROM_DEVICE, t + 2 * MS, 0, b"data"), (R.SESSION_CLOSE, t + 3 * MS, 4,
                                                      js(reason="gone"))],
            [(R.FROM_DEVICE, t + 4 * MS, 0, b"later")]],
            "nrec": {1: 5}}])
        with HistoryReader(folder) as r:
            evs = r.events()["events"]
            assert [(e.no, e.name) for e in evs] == [(2, "session_open"), (3, "gap"),
                                                     (8, "from_device")], evs
            gap = evs[1].attrs
            assert gap["why"] == "damaged" and gap["kind"] == "format" and \
                gap["records"] == 5 and "wrong number of records" in gap["error"], gap
            rows = list(r.iter_sessions())
            assert len(rows) == 1 and rows[0]["sid"] == 4 and rows[0]["peer"] == "p4", rows
            assert rows[0]["open"] is False and rows[0]["closed"] is None and \
                rows[0]["close_no"] == 4, rows   # (closed there: when, unreadable)
            try:
                text_lines(r)
            except X.ExportError as e:
                assert "can't be read on" in str(e) and "wrong number" in str(e), e
            else:
                raise AssertionError("an export went past a damaged block")


def test_sessions_from_snapshots():
    t = START
    with Tmp() as tmp:
        folder = os.path.join(tmp, KEY)
        craft(folder, [
            {"blocks": [[(R.SNAPSHOT, t, 0, js(sessions={
                "x": {"kind": "bad"}, "2": {"kind": "raw", "peer": "p2", "ts": t - 5 * MS}})),
                (R.SESSION_OPEN, t + MS, 3, js(kind="telnet", peer="p3", user="ali")),
                (R.FROM_DEVICE, t + 2 * MS, 0, b"x")],
                [(R.SESSION_CLOSE, t + 3 * MS, 7, js(reason="orphan"))]]},
            {"blocks": [[(R.SNAPSHOT, t + 10 * MS, 0, js(sessions={})),
                         (R.FROM_DEVICE, t + 11 * MS, 0, b"y")]]}])
        with HistoryReader(folder) as r:
            table = r.session_table()
            assert sorted(table) == [2, 3, 7], table   # ("x": no session id)
            s2, s3, s7 = table[2], table[3], table[7]
            assert s2["kind"] == "raw" and s2["opened"] == t - 5 * MS and s2["open_no"] is None
            assert s2["open"] is False and s2["reason"] == "not-recorded" and \
                s2["closed"] == t + 10 * MS, s2
            assert s3["user"] == "ali" and s3["opened"] == t + MS and s3["open_no"] == 2
            assert s3["open"] is False and s3["reason"] == "not-recorded" and \
                s3["closed"] == t + 10 * MS, s3
            assert s7["opened"] is None and s7["open_no"] is None and \
                s7["closed"] == t + 3 * MS and s7["reason"] == "orphan", s7
            rows = list(r.iter_sessions())
            assert [s["sid"] for s in rows] == [7, 2, 3], rows
            assert rows[0]["opened"] is None and rows[0]["reason"] == "orphan"
            assert all(s["reason"] == "not-recorded" and s["closed"] == t + 10 * MS
                       for s in rows[1:]), rows
            assert [s["sid"] for s in r.iter_sessions(from_ns=t + 4 * MS)] == [2, 3]
            # (a session whose start is not known is kept for any range it may be in)
            assert [s["sid"] for s in r.iter_sessions(to_ns=t - 6 * MS)] == [7]
            page = r.sessions(limit=2)
            assert [s["sid"] for s in page["sessions"]] == [7, 3] and page["next"] == "3"
            page = r.sessions(cursor=page["next"])
            assert [s["sid"] for s in page["sessions"]] == [2] and page["complete"], page
            assert r.session(99) is None
        rows = X.session_rows(HistoryReader(folder))
        assert [row["sid"] for row in rows] == [7, 2, 3], rows


def test_first_block_unreadable():
    """A segment's SNAPSHOT block can't be read: the sessions it listed are not known."""
    t = START
    with Tmp() as tmp:
        folder = os.path.join(tmp, KEY)
        craft(folder, [{"blocks": [
            [(R.SNAPSHOT, t, 0, js(sessions={"5": {"kind": "raw", "ts": t - MS}}))],
            [(R.SESSION_OPEN, t + MS, 6, js(kind="raw", peer="p6")),
             (R.FROM_DEVICE, t + 2 * MS, 0, b"z")]], "nrec": {0: 2}}])
        with HistoryReader(folder) as r:
            assert r.session(5) is None
            assert sorted(r.session_table()) == [6]
            evs = r.events()["events"]
            assert evs[0].name == "gap" and evs[0].attrs["why"] == "damaged", evs


def test_live_index_of_the_open_segment():
    """The segment being written (no footer) of more than 4 blocks: its session index
    from the store when it answers for that segment, else from its records."""
    with Tmp() as tmp:
        folder = many_blocks(tmp)
        cut_footer(folder)
        with HistoryReader(folder) as r:
            infos = r.segments()
            assert len(infos) == 1 and not infos[0].closed and len(infos[0].blocks) > 4
            whole = r.session(1)
        assert whole["open"] is False and whole["reason"] == "done", whole

        def boom(seq):
            raise RuntimeError("the store is gone")

        for fn in (boom, lambda seq: None, lambda seq: (seq + 1, 0, None)):
            with HistoryReader(folder) as r:
                r.live_index = fn
                s = r.session(1)
            assert s == whole, (fn, s)
        with HistoryReader(folder) as r:   # (the store's own: what it says is used)
            last = r.segments()[0].blocks[-1].last_no
            r.live_index = lambda seq: (seq, last, S.session_index({1: [whole["open_no"], -1],
                                                                    9: [last + 5, -1]}))
            s = r.session(1)
            assert s["open"] is True and s["closed"] is None and s["kind"] == "raw", s
            assert r.session(9) is None   # (past the blocks read here: left out)


def test_source_that_fails_to_open():
    with Tmp() as tmp:
        folder = many_blocks(tmp)
        cut_footer(folder)

        class Failing(RD._FolderSource):
            broken = False

            def open(self, name):
                if self.broken:
                    raise PermissionError(13, "denied", name)
                return super().open(name)

        src = Failing(folder)
        with HistoryReader(src) as r:
            assert len(r.segments()[0].blocks) > 4
            src.broken = True
            assert r.session_table() == {}   # (neither its records nor its SNAPSHOT)
            # (a search: a block whose bytes can't be looked at is read, and its GAP is no
            # match of the text)
            page = r.events(text="ans")
            assert page["events"] == [] and page["complete"], page
            gaps = r.events()["events"]
            assert len(gaps) == len(r.segments()[0].blocks) and all(
                g.name == "gap" and g.attrs["why"] == "damaged" and g.attrs["kind"] == "io"
                and "denied" in g.attrs["error"] for g in gaps), gaps
            v = r.verify()
        assert v["status"] == "broken" and "segment 1 can't be read" in v["problem"], v


def test_event_arguments():
    with Tmp() as tmp:
        folder = many_blocks(tmp)
        with HistoryReader(folder) as r:
            try:
                list(r.iter_events(order="sideways"))
            except ValueError as e:
                assert "asc or desc" in str(e), e
            else:
                raise AssertionError("an order that is none was taken")
            got = r.events(types=[R.FROM_DEVICE, "to_device"])["events"]
            assert {e.name for e in got} == {"from_device", "to_device"} and len(got) == 12
            try:
                r.events(types=[99])
            except ValueError as e:
                assert "no record type 99" in str(e), e
            else:
                raise AssertionError("record type 99 was taken")
            cancel = threading.Event()
            cancel.set()
            page = r.events(cursor="5", cancel=cancel)
            assert page["events"] == [] and page["next"] == "5" and not page["complete"], page
            page = r.events(cancel=cancel)
            assert page["next"] is None and not page["complete"], page


def test_verify_damage():
    with Tmp() as tmp:
        base = four_segments(os.path.join(tmp, "base"))
        n = [0]

        def copy() -> str:
            n[0] += 1
            dst = os.path.join(tmp, f"c{n[0]}", KEY)
            shutil.copytree(base, dst)
            return dst

        def broken(folder, at, text, anchor=None):
            v = HistoryReader(folder).verify(anchor)
            assert v["status"] == "broken" and v["broken_at"] == at and text in v["problem"], \
                (text, v)
            return v

        assert HistoryReader(base).verify()["status"] == "verified"
        seg = lambda folder, seq: os.path.join(folder, S.segment_name(seq))

        # the manifest's anchor names a segment past the ones there
        f = copy()
        S.write_manifest(f, {**S.read_manifest(f), "anchor_seq": 9,
                             "anchor": hashlib.sha256(b"x").hexdigest()})
        broken(f, 9, "segment 9 is missing")
        # chain heads that are none
        for bad in ({"seq": 1}, {"seq": 1, "size": 10, "chain": "ab"},
                    {"seq": -1, "size": 1, "chain": "00" * 32}, {"seq": "x", "size": 1,
                                                                  "chain": "00" * 32}):
            try:
                HistoryReader(base).verify(bad)
            except ValueError as e:
                assert "not a chain head" in str(e), e
            else:
                raise AssertionError(f"{bad} was taken as a chain head")
        # a newest segment only begun (no whole header yet): a tail, not damage
        f = copy()
        with open(seg(f, 5), "wb") as fh:
            fh.write(b"S2N")
        v = HistoryReader(f).verify()
        assert v["ok"] and v["open"] and v["tail"]["seq"] == 5 and \
            v["tail"]["bytes"] == 3, v
        # ... an older one that is no segment
        f = copy()
        with open(seg(f, 2), "wb") as fh:
            fh.write(b"PK\x03\x04" + bytes(200))
        broken(f, 2, "not a history segment")
        # another line's segments
        f = copy()
        S.write_manifest(f, {**S.read_manifest(f), "key": "m-ffffffffffff"})
        broken(f, 1, f"it belongs to the history of {KEY!r}")
        # a closed segment's footer: its block index, its SHA-256, its chain value
        with HistoryReader(base) as r:
            info = r.segments()[1]
        size = info.size
        with open(seg(base, 2), "rb") as fh:
            whole = fh.read()
        foot = S.read_footer(lambda o, k: whole[o:o + k], size, info.header.length)
        meta = dict(foot.meta, blocks=foot.meta["blocks"][:-1])
        f = copy()
        with open(seg(f, 2), "wb") as fh:
            fh.write(whole[:foot.body_end] + S.build_footer(meta, foot.body_sha256, foot.chain))
        broken(f, 2, "its block index does not match its blocks")
        f = copy()
        replace_bytes(seg(f, 2), size - S.TRAILER.size, bytes(32))
        broken(f, 2, "its content was changed after it was closed (SHA-256)")
        f = copy()
        replace_bytes(seg(f, 2), size - S.TRAILER.size + 32, bytes(32))
        broken(f, 2, "its chain value is wrong")
        # an older segment cut in the middle of a block (no footer)
        f = copy()
        with open(seg(f, 2), "r+b") as fh:
            fh.truncate(info.blocks[-1].offset + 100)
        broken(f, 2, "it has no footer and ends in the middle of a block")


def test_time_ordered_and_archive_cancel():
    evs = [R.Event(n, ts, R.FROM_DEVICE, 0, b"") for n, ts in
           enumerate([0, 5 * 10**9, 1 * 10**9, 10 * 10**9, 2 * 10**9, 11 * 10**9])]
    got = [e.ts // 10**9 for e in RD.time_ordered(evs)]
    # (1 s late: back in place; 8 s late, after 10 s: out at once, before what is still
    # held, never dropped)
    assert got == [0, 1, 5, 2, 10, 11], got
    with Tmp() as tmp:
        folder = four_segments(tmp)
        cancel = threading.Event()
        cancel.set()
        try:
            write_archive(folder, io.BytesIO(), cancel=cancel)
        except RD.Cancelled:
            pass
        else:
            raise AssertionError("a cancelled archive was made")


def test_anchor_helpers():
    with Tmp() as tmp:
        assert RD.read_anchors(os.path.join(tmp, "missing.log")) == {}
    for head in ({}, None, {"ts": "x"}, {"ts": 10**30}):
        assert RD.anchor_time(head) == "?", head
    assert RD.anchor_time({"ts": START}) == "2027-01-15 08:00:00 UTC"


# ---------------------------------------------------------------------------- exports
def test_text_and_time_helpers():
    assert X.text_of(b"\xc3\xbc\r\n\t\x00", "no-such-codec") == "ü␍␊␉·"
    assert X.text_of(b"\xfc", "latin-1") == "ü"
    try:
        X.parse_time("0001-01-01T00:00:00+01:00")
    except ValueError as e:
        assert "years 1 to 9999" in str(e), e
    else:
        raise AssertionError("a time before the year 1 was taken")
    tz = os.environ.get("TZ")
    tzset = getattr(time, "tzset", None)
    if tzset is not None:   # (a zone west of UTC: the year 1 has no local time there)
        os.environ["TZ"] = "UTC+05:00"
        tzset()
    try:
        assert X.parse_time("2026-12-12T10:00") == \
            int(datetime.datetime(2026, 12, 12, 10, 0).timestamp()) * 10**9
        assert X.parse_time("2026-12-12 10:00:30.5Z") == \
            int(datetime.datetime(2026, 12, 12, 10, 0, 30, tzinfo=datetime.timezone.utc)
                .timestamp()) * 10**9 + 500_000_000
        if tzset is not None:
            assert X.time_text(START) == "2027-01-15 03:00:00.000-05:00", X.time_text(START)
        # (Windows: no local time before 1970 at all)
        assert X.time_text(X.TIME_MIN_NS) == "0001-01-01 00:00:00.000Z", \
            X.time_text(X.TIME_MIN_NS)
    finally:
        if tzset is not None:
            if tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = tz
            tzset()


class StepClock(Clock):
    """Clock whose wall time can step away from the steady one."""
    extra = 0

    def wall(self) -> int:
        return super().wall() + self.extra


def test_text_export_lines():
    with Tmp() as tmp:
        clock = StepClock()
        st = new_store(tmp, clock)
        st.pair("A>B", b"ab")
        st.pair("B>A", b"ba")
        st.flush().result()
        clock.extra = 5 * 10**9
        st.from_device(b"after the step")
        st.flush().result()
        st.to_device(9, b"who")          # (no session 9 was recorded)
        st.close_session(7, "gone")      # (... nor session 7's start)
        st.close()
        with HistoryReader(os.path.join(tmp, KEY)) as r:
            lines = text_lines(r)
            assert lines[:3] == [f"# ser2netweb traffic history: edge ({KEY})",
                                 "# range: … – …; exported 2027-01-15 08:00:00.000Z",
                                 "# times: UTC"], lines
            body = lines[3:]
            assert body[0] == "2027-01-15 08:00:00.003Z #0 - A>B [2] 61 62", body
            assert body[1] == "2027-01-15 08:00:00.004Z #0 - B>A [2] 62 61", body
            assert body[2].startswith("2027-01-15 08:00:05.005Z #0 - clock step +5.000 s "
                                      "wall_ns=1800000005005000000 "), body[2]
            assert body[3] == "2027-01-15 08:00:05.005Z #0 - ser>net [14] " \
                + b"after the step".hex(" "), body[3]
            assert body[4] == f"2027-01-15 08:00:05.006Z #{R.SID_UNATTRIBUTED} ? net>ser " \
                "[3] 77 68 6f", body[4]
            assert body[5] == "2027-01-15 08:00:05.007Z #7 - close reason=gone", body[5]
            assert len(body) == 6, body
            snaps = text_lines(r, filters={"types": ["snapshot"]})[3:]
            assert len(snaps) == 1 and " #0 - snapshot " in snaps[0] and \
                f"line={KEY}" in snaps[0], snaps
            assert r.clock_steps()[0]["step_ns"] == 5 * 10**9


def test_modbus_metadata_in_csv_and_pcapng():
    with Tmp() as tmp:
        keys = data.build_all(tmp)
        with HistoryReader(os.path.join(tmp, keys["gateway"])) as g:
            rows = b"".join(X.iter_export(g, "csv")).decode("utf-8").splitlines()
            reply = [row for row in rows if ",from_device," in row]
            assert reply[0].endswith(",from,9,,,010304000700098bf4,······␉��,unit=1 tid=5"), \
                reply
            pcap = b"".join(X.iter_export(g, "pcapng"))
            assert pcap.count(b"#1 10.0.0.7:5020 ser>net {unit=1 tid=5}") == 1, pcap
            assert pcap.count(b"{unit=2 tid=6}") == 1


def test_can_file_of_an_empty_range_and_from_a_start():
    with Tmp() as tmp:
        keys = data.build_all(tmp)
        with HistoryReader(os.path.join(tmp, keys["can"])) as r:
            evs = list(r.iter_events())
            first = min(e.ts for e in evs)
            empty = b"".join(X.iter_export(r, "candump", None, first - 1, utc=True,
                                           now_ns=START)).decode("utf-8")
            assert empty == ("# ser2netweb traffic history: bench (c-b00000000001)\n"
                             "# range: … – 2027-01-15 08:33:20.002Z; exported "
                             "2027-01-15 08:00:00.000Z\n# times: UTC\n"), empty
            fd = next(e for e in evs if e.name == "can_rx" and e.can_len == 12)
            got = b"".join(X.iter_export(r, "candump", fd.ts, None, utc=True,
                                         now_ns=START)).decode("utf-8").splitlines()
            frames = [ln for ln in got if not ln.startswith("#")]
            assert frames[0] == "(1800002000.007000) bench 1F0##1000102030405060708090A0B R", \
                frames
            assert len(frames) == 5 and frames[-1].endswith("7E1#021003 T"), frames
            assert "# #1 10.0.0.8:4000 veli tx refused" in got, got


def test_session_list_of_the_open_segment():
    with Tmp() as tmp:
        st = new_store(tmp, Clock())
        sid = st.open_session("raw", "10.0.0.3:3000", "ayse", "operator", tls_subject="CN=x",
                              colour="blue")
        st.from_device(b"hello")
        st.flush().result()
        try:
            r = HistoryReader(os.path.join(tmp, KEY))
            rows = X.session_rows(r)
            assert len(rows) == 1 and rows[0]["sid"] == sid and rows[0]["open"] is True, rows
            assert rows[0]["other"] == {"colour": "blue"} and rows[0]["tls_subject"] == "CN=x"
            assert rows[0]["closed"] == "" and rows[0]["duration_s"] is None, rows
            cancel = threading.Event()
            cancel.set()
            try:
                list(X.iter_sessions(r, cancel=cancel))
            except X.ExportError as e:
                assert "cancelled" in str(e), e
            else:
                raise AssertionError("a cancelled session list went on")
            r.close()
        finally:
            st.close()


def test_write_export_to_a_path_and_a_file():
    with Tmp() as tmp:
        keys = data.build_all(tmp)
        with HistoryReader(os.path.join(tmp, keys["mapping"])) as r:
            want = b"".join(X.iter_export(r, "jsonl", now_ns=START))
            path = os.path.join(tmp, "out.jsonl")
            assert X.write_export(r, "jsonl", path, now_ns=START) == len(want)
            with open(path, "rb") as fh:
                assert fh.read() == want
            buf = io.BytesIO()
            assert X.write_export(r, "jsonl", buf, gzip=True, now_ns=START) == \
                len(buf.getvalue())
            import gzip
            assert gzip.decompress(buf.getvalue()) == want
            first = json.loads(want.splitlines()[0])
            assert first["type"] == "line_event" and first["time"].endswith("Z"), first


def _wait(cond, what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.01)


def test_raw_archive_whose_reader_goes_away():
    """A raw archive's thread writes into a queue of 16 pieces: the reader stops taking
    them (the queue full), then goes; the thread ends, nothing hangs."""
    with Tmp() as tmp:
        r = HistoryReader(four_segments(tmp))   # (an archive of 37 pieces)
        assert len(r.segments()) == 4
        cancel = threading.Event()
        gen = X.iter_export(r, "raw", cancel=cancel)
        first = next(gen)
        assert first.startswith(b"PK\x03\x04"), first[:4]
        out, worker = gen.gi_frame.f_locals["out"], gen.gi_frame.f_locals["t"]
        _wait(out.q.full, "the queue to fill")
        out.cancelled.set()   # (its writes fail now: the thread ends without a last piece)
        _wait(lambda: not worker.is_alive(), "the archive's thread to end")
        pieces = []
        cancel.set()          # (the reader of the queue: nothing more comes, it was cancelled)
        try:
            for piece in gen:
                pieces.append(piece)
        except X.ExportError as e:
            assert "cancelled" in str(e), e
        else:
            raise AssertionError("a cancelled archive ended as if whole")
        assert len(pieces) == 16, len(pieces)
        assert out.writable()
        try:
            out.write(b"more")
        except OSError as e:
            assert "cancelled" in str(e), e
        else:
            raise AssertionError("a cancelled queue took more")
        # the reader goes away while the thread waits on the full queue
        gen = X.iter_export(r, "raw")
        next(gen)
        out, worker = gen.gi_frame.f_locals["out"], gen.gi_frame.f_locals["t"]
        _wait(out.q.full, "the queue to fill")
        gen.close()
        assert not worker.is_alive() and out.cancelled.is_set()
        r.close()


def test_blf_that_runs_out_of_disk_space():
    from tests._optional import need
    if not need("can", what="BLF export (python-can)"):
        return
    with Tmp() as tmp:
        clock = Clock()
        st = new_store(tmp, clock, key="c-b00000000001", kind="can")
        t = START + 10 * MS
        for k in range(3):
            st.can_rx([Frame(i, t + (k * 500 + i) * 1000, 0, 0x100 + i % 7, 0, 2,
                             bytes((i & 0xFF, k)), 0) for i in range(500)])
            st.flush().result()
        st.close()
        with HistoryReader(os.path.join(tmp, "c-b00000000001")) as r:
            whole = b"".join(X.iter_export(r, "blf", tmp_dir=tmp))
            assert whole[:4] == b"LOGG", whole[:4]
            gen = X.iter_export(r, "blf", tmp_dir=tmp)   # (the space was there at the start)
            with mock.patch.object(X, "BLF_SPACE_CHECK", 1024), \
                    mock.patch.object(storage, "space", lambda path: (0, 10**12)):
                try:
                    b"".join(gen)
                except X.ExportError as e:
                    assert "was not made whole" in str(e) and "almost full" in str(e), e
                else:
                    raise AssertionError("a BLF file was made with the disk full")


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        started = time.monotonic()
        t()
        print(f"ok {t.__name__} ({time.monotonic() - started:.2f}s)")
    print(f"PASS: {len(tests)} tests")
    return 0


if __name__ == "__main__":
    sys.exit(main())
