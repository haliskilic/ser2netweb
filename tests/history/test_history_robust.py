"""The traffic history's storage engine where things go wrong (ser2netweb/history/):

Checked, on files in a temporary folder (no sockets, no event loop):
  * a line whose files are all gone (or whose manifest was set back to a fresh line) is
    broken against its chain head, not "empty"; the CLI's --anchor on such a folder, on
    data/history, and data/history against its anchors.log; a head of another line is
    refused;
  * a power cut right after a segment began (0 bytes, half a header): the next start
    begins it again in place and the chain goes on from the segment before it; verified;
  * damage in the middle of the newest segment: the whole blocks after it are kept (a GAP
    "damaged"), only a torn tail is cut; a small closed segment with a damaged block is
    never cut;
  * a live verify while the limit drops segments, a footer half written, a zero-filled
    tail: verified (a tail is a warning), damage with whole blocks after it is broken;
  * many short sessions: segments roll at SESSIONS_MAX, footers take a few bytes a
    session, the writer keeps two numbers a session, a page of sessions and one session
    are read without the others' records, in little memory; a footer of an earlier build
    is still read;
  * untrusted archives and segments: compressed, oversized, "../" or doubled members are
    refused (the CLI exits 2); a block or footer that would inflate past its length is
    damage, in bounded memory; crafted (CRC-valid) manifests and footers are damage, not
    crashes, and a store still opens on them;
  * the writer: a record that can't be encoded is left out with a GAP "bad-record" (no
    pause); control records have a budget of their own (a GAP "queue-full"); breathing
    sleeps 0 where a timer is coarse and not while the pool is behind; a record queued as
    the writer ended gives its memory back; a session id for parties not recorded
    (SID_UNATTRIBUTED), never 0;
  * times: what was taken before a clock step of years (a first NTP sync) and one back
    minutes later keeps its own time by its steady stamp, a bogus stamp is brought into
    the window, clock_steps() places every control record; received frames and sent
    results in one batch; no memory reservation is left behind;
  * readers: one decoded-block cache for all of them within its budget; a segment the limit
    drops during a download is a GAP "dropped", not "damaged"; a time-ranged archive keeps
    no chain head it does not hold.

Run: python3 tests/history/test_history_robust.py
"""
import array
import hashlib
import io
import json
import os
import shutil
import sys
import threading
import time
import tracemalloc
import zipfile
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests.history.test_history_store import KEY, Clock, _cli, all_events, plain, store, tmpdir, wait_for

from ser2netweb import clockwatch
from ser2netweb.can.frame import Frame
from ser2netweb.history import reader as reader_module
from ser2netweb.history import records as R
from ser2netweb.history import segment as segment_module
from ser2netweb.history.pool import WriterPool
from ser2netweb.history.reader import (HistoryReader, anchor_text, anchors_digest_text,
                                       chained_lines, read_anchors, reset_text, verify_path,
                                       write_archive)
from ser2netweb.history.segment import (BLOCK_HEAD, BLOCK_HEAD_LEN, ZERO_CHAIN, build_footer,
                                        chain_next, decode_session_index,
                                        encode_session_index, footer_sessions, list_segments,
                                        parse_header, parse_manifest, read_footer,
                                        read_manifest, session_index, write_manifest)
from ser2netweb.history.store import HistoryStore

MB = 1024 * 1024


def fill(st: HistoryStore, n: int = 300, size: int = 200) -> int:
    sid = st.open_session("raw", "10.0.0.1:1", "ali")
    for i in range(n):
        st.to_device(sid, bytes([i & 0xFF]) * size)
        st.from_device(bytes([(i + 1) & 0xFF]) * size)
    st.flush().result(60)
    return sid


def blocks_of(path: str) -> list:
    with open(path, "rb") as fh:
        data = fh.read()
    head = parse_header(data)
    from ser2netweb.history.segment import scan_blocks
    return scan_blocks(data, 0, head.length)[0]


# ---------------------------------------------------------------------------- verify (H1, H4)
def test_wiped_line_against_its_head():
    d = tmpdir()
    try:
        f = os.path.join(d, "history", KEY)
        st = store(f)
        fill(st)
        head = st.chain_head().result(60)
        st.close()
        assert verify_path(f, head)["anchor"] == "matched"
        # every file removed
        wiped = os.path.join(d, "wiped", KEY)
        shutil.copytree(f, wiped)
        for name in os.listdir(wiped):
            os.remove(os.path.join(wiped, name))
        v = verify_path(wiped, head)
        assert not v["ok"] and v["status"] == "broken" and "gone" in v["problem"], v
        assert verify_path(wiped)["status"] == "empty"   # (no head: nothing to say)
        assert _cli("verify", wiped, "--anchor", anchor_text(head))[0] == 1
        assert _cli("verify", wiped)[0] == 0
        # the folder itself removed: data/history with the head, data/history/<key> too
        shutil.rmtree(wiped)
        rc, text = _cli("verify", os.path.dirname(wiped), "--anchor", anchor_text(head))
        assert rc == 1 and "gone" in text, text
        assert _cli("verify", wiped, "--anchor", anchor_text(head))[0] == 1
        # the segments removed and the manifest set back to a fresh line
        reset = os.path.join(d, "reset", KEY)
        shutil.copytree(f, reset)
        man = read_manifest(reset)
        for _seq, path in list_segments(reset):
            os.remove(path)
        write_manifest(reset, {**man, "anchor": ZERO_CHAIN.hex(), "anchor_seq": 1})
        v = verify_path(reset, head)
        assert not v["ok"] and "removed" in v["problem"], v
        # a head of another line is no check of this one
        other = {**head, "key": "m-b00000000002"}
        try:
            verify_path(f, other)
        except ValueError:
            pass
        else:
            raise AssertionError("a chain head of another line was taken")
        assert _cli("verify", f, "--anchor", anchor_text(other))[0] == 2
        # data/history against its anchors.log: a line folder removed whole is found, a
        # line whose history was deleted (a reset after its head) is not looked for
        hist = os.path.join(d, "history")
        log = os.path.join(hist, "anchors.log")
        body, last = chained_lines([anchor_text(head), anchor_text({**head, "key": "m-c00000000003"}),
                                    reset_text("m-c00000000003", head["ts"] + 1)])
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(body)
        assert set(read_anchors(log)) == {KEY}
        rc, text = _cli("verify", hist)   # (no audit log next to it: the chain alone, said)
        assert rc == 0 and "holds what the chain head covered" in text, text
        assert "not confirmed" in text, text
        # with the audit log's record of it next to data/history: a line appended after the
        # record (a forged reset hiding the removal) is not used, an edit is broken
        with open(os.path.join(d, "audit.log"), "w", encoding="utf-8") as fh:
            fh.write(f"2026-12-13 10:00:00+03:00\tlocal\thistory_anchors\t"
                     f"3 chain head(s): {anchors_digest_text(3, last)}\t\n")
        rc, text = _cli("verify", hist)
        assert rc == 0 and "not confirmed" not in text and "holds what" in text, text
        forged, _ = chained_lines([reset_text(KEY, head["ts"] + 2)], last)
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(forged)
        assert KEY not in read_anchors(log)   # (the chain alone takes it ...)
        assert set(read_anchors(log, digest=(3, last))) == {KEY}   # (... the record does not)
        rc, text = _cli("verify", hist)
        assert rc == 0 and "holds what" in text and "not used" in text, text
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(body.replace("records=", "records=9", 1))
        rc, text = _cli("verify", hist)
        assert rc == 1 and "anchors.log: BROKEN" in text, text
        with open(log, "w", encoding="utf-8") as fh:
            fh.write(body)
        shutil.move(f, os.path.join(d, "elsewhere"))
        rc, text = _cli("verify", hist)
        assert rc == 1 and "gone" in text, text
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("verify: a line whose files are gone (or set back to a fresh line) is broken against "
          "its head; --anchor on the folder and on data/history; anchors.log; another line's "
          "head refused  OK")


def test_live_verify_and_tails():
    d = tmpdir()
    stop = threading.Event()
    try:
        f = os.path.join(d, KEY)
        st = store(f, limit=60 * 1024, segment_bytes=8192)

        def traffic():
            i = 0
            while not stop.is_set():
                st.from_device(bytes([i & 0xFF]) * 300)
                i += 1
                if i % 20 == 0:
                    time.sleep(0.002)

        t = threading.Thread(target=traffic, daemon=True)
        t.start()
        results = {}
        end = time.monotonic() + 3.0
        man = read_manifest(f)   # (once: on Windows a read may meet the store replacing it)
        drops_before = man["anchor_seq"] if man else 1
        while time.monotonic() < end:
            v = verify_path(f)
            results[v["status"]] = results.get(v["status"], 0) + 1
            assert v["ok"], v
        stop.set()
        t.join(10)
        st.close()   # (first: the manifest is not being written while it is read - Windows)
        assert read_manifest(f)["anchor_seq"] > drops_before + 2, "the limit dropped some"
        assert results.get("verified", 0) >= 5, results
        # a footer half written, as a reader may catch it: a tail, not damage
        segs = list_segments(f)
        with open(segs[-1][1], "rb") as fh:
            data = fh.read()
        foot = read_footer(lambda o, n: data[o:o + n], len(data), parse_header(data).length)
        with open(segs[-1][1], "r+b") as fh:
            fh.truncate(foot.body_end + 100)
        v = verify_path(f)
        assert v["ok"] and v["tail"]["bytes"] == 100 and v["warning"], v
        # a zero-filled end (a power cut): a tail
        with open(segs[-1][1], "ab") as fh:
            fh.write(bytes(4096))
        v = verify_path(f)
        assert v["ok"] and v["tail"]["bytes"] == 4196, v
        # damage with a whole block after it, in the newest segment (without its footer, as a
        # crash leaves it): broken. (A segment of its own with a block per flush, so the
        # blocks don't depend on how fast this machine is.)
        f2 = os.path.join(d, "blocks")
        st = store(f2, segment_bytes=1 << 20)
        for _ in range(5):
            st.from_device(os.urandom(200))
            st.flush().result(60)
        st.close()
        (seq2, path2), = list_segments(f2)
        with open(path2, "rb") as fh:
            data = fh.read()
        foot = read_footer(lambda o, n: data[o:o + n], len(data), parse_header(data).length)
        with open(path2, "r+b") as fh:
            fh.truncate(foot.body_end)
        refs = blocks_of(path2)
        assert len(refs) == 6, refs   # (the SNAPSHOT's and one per flush)
        with open(path2, "r+b") as fh:
            fh.seek(refs[2].offset + BLOCK_HEAD_LEN + 2)
            b = fh.read(1)
            fh.seek(refs[2].offset + BLOCK_HEAD_LEN + 2)
            fh.write(bytes([b[0] ^ 0xFF]))
        assert verify_path(f2)["ok"] is False and verify_path(f2)["broken_at"] == seq2
    finally:
        stop.set()
        shutil.rmtree(d, ignore_errors=True)
    print(f"verify of a live line while the limit drops segments: {results}; a footer half "
          "written and a zero-filled end are a tail; damage before whole blocks is broken  OK")


# ---------------------------------------------------------------------------- recovery (H2, M2)
def test_power_cut_after_a_roll():
    for left in (b"", b"S2NH\x02\x00\x00\x00" + bytes(22)):   # 0 bytes, half a header
        d = tmpdir()
        try:
            f = os.path.join(d, KEY)
            st = store(f)
            fill(st)
            st.close()
            segs = list_segments(f)
            nxt = segs[-1][0] + 1
            with open(os.path.join(f, f"{nxt:08d}.s2h"), "wb") as fh:
                fh.write(left)
            st = store(f)
            fill(st, n=20)
            st.close()
            v = verify_path(f)
            assert v["ok"] and v["last_seq"] >= nxt, v
            with HistoryReader(f) as r:
                infos = {i.seq: i for i in r.segments()}
            assert infos[nxt].header.prev_chain == infos[nxt - 1].footer.chain != ZERO_CHAIN
            assert infos[nxt].header.seq == nxt   # (begun again in place: no hole)
            evs = all_events(f)
            marks = [plain(e.attrs) for e in evs if e.type == R.MARK]
            assert marks and marks[-1]["why"] == "unclean-stop", marks
            gaps = [plain(e.attrs) for e in evs if e.type == R.GAP]
            assert bool(gaps) == bool(left), gaps
        finally:
            shutil.rmtree(d, ignore_errors=True)
    print("a power cut right after a segment began (0 bytes, half a header): begun again in "
          "place, the chain goes on from the segment before it, verified  OK")


def test_damage_in_the_middle_is_kept():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f, segment_bytes=1 << 20)
        sid = st.open_session("raw")
        for i in range(300):
            st.to_device(sid, b"record %04d " % i + bytes(100))
            if i % 10 == 9:
                st.flush().result(60)
        st.flush().result(60)
        crashed = os.path.join(d, "crashed")
        shutil.copytree(f, crashed)   # (no footer: a crash)
        st.close()
        newest = list_segments(crashed)[-1][1]
        refs = blocks_of(newest)
        assert len(refs) > 10, len(refs)
        bad = refs[3]
        with open(newest, "r+b") as fh:
            fh.seek(bad.offset + BLOCK_HEAD_LEN + 5)
            b = fh.read(1)
            fh.seek(bad.offset + BLOCK_HEAD_LEN + 5)
            fh.write(bytes([b[0] ^ 0x55]))
        size = os.path.getsize(newest)
        st2 = store(crashed)
        st2.close()
        assert os.path.getsize(newest) > size, "kept whole, closed with a footer"
        evs = all_events(crashed)
        got = [e for e in evs if e.type == R.TO_DEVICE]
        assert len(got) == 300 - bad.nrec + (1 if bad.first_no == refs[0].first_no else 0) or \
            len(got) >= 300 - bad.nrec, (len(got), bad.nrec)
        assert got[-1].data.startswith(b"record 0299"), got[-1]
        gaps = [plain(e.attrs) for e in evs if e.type == R.GAP]
        assert any(g["why"] == "damaged" and g["at"] == [bad.offset] for g in gaps), gaps
        v = verify_path(crashed)
        assert not v["ok"] and v["broken_at"] == list_segments(crashed)[0][0], v  # (rightly)
        # a small closed segment (written on at start) with a damaged block: never cut
        f2 = os.path.join(d, "small")
        st = store(f2, segment_bytes=1 << 20)
        fill(st, n=60)
        st.close()
        seg = list_segments(f2)[-1][1]
        refs = blocks_of(seg)
        with open(seg, "r+b") as fh:
            data = bytearray(fh.read())
        # (a block whose zlib stream is bad but whose checksum is right)
        r = refs[2]
        comp = bytes(data[r.offset + BLOCK_HEAD_LEN:r.offset + BLOCK_HEAD_LEN + r.comp_len])
        junk = bytes([comp[0], comp[1]]) + bytes(len(comp) - 2)
        head = BLOCK_HEAD.pack(b"S2NB", r.raw_len, len(junk), r.min_ts, r.max_ts, r.mono_ns,
                               r.first_no, r.nrec)
        crc = zlib.crc32(junk, zlib.crc32(head))
        data[r.offset:r.offset + BLOCK_HEAD_LEN + r.comp_len] = \
            head + crc.to_bytes(4, "little") + junk
        with open(seg, "wb") as fh:
            fh.write(data)
        size = len(data)
        st = store(f2, segment_bytes=1 << 20)
        st.close()
        assert os.path.getsize(seg) == size, "a closed segment is never cut"
        assert len(list_segments(f2)) == 2
        gaps = [plain(e.attrs) for e in all_events(f2) if e.type == R.GAP]
        assert any(g["why"] == "damaged" for g in gaps), gaps
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("damage in the middle of the newest segment: the blocks after it are kept (GAP "
          "damaged), verify says where; a closed segment with a damaged block is never cut  OK")


# ---------------------------------------------------------------------------- sessions (H3)
def test_many_short_sessions():
    class Few(HistoryStore):
        SESSIONS_MAX = 4000

    d = tmpdir()
    pool = WriterPool(threads=1)
    try:
        f = os.path.join(d, KEY)
        st = Few(f, KEY, limit=100 * MB, pool=pool)
        n = 20000
        for i in range(n):
            sid = st.open_session("modbus-tcp", f"10.1.{i >> 8 & 255}.{i & 255}:{40000 + i}",
                                  "", "", may_write=True)
            st.to_device(sid, bytes([0, i & 255, 0, 0, 0, 6, 1, 3, 0, 0, 0, 10]))
            st.from_device(bytes([0, i & 255, 0, 0, 0, 23, 1, 3, 20]) + bytes(20), sid=sid)
            st.close_session(sid, "closed", bytes_in=12, bytes_out=29)
            if i % 2000 == 1999:
                st.flush().result(60)
                assert len(st._seg_sx_keys) <= 2 * Few.SESSIONS_MAX
        st.close()
        segs = list_segments(f)
        assert len(segs) >= n // Few.SESSIONS_MAX, segs
        foot_bytes = 0
        for _seq, path in segs[:-1]:
            with open(path, "rb") as fh:
                data = fh.read()
            foot = read_footer(lambda o, k: data[o:o + k], len(data), parse_header(data).length)
            foot_bytes += len(data) - foot.body_end
        per = foot_bytes / (Few.SESSIONS_MAX * (len(segs) - 1))
        assert per < 8, f"{per:.1f} footer bytes a session"
        # what a page reads: the records of its sessions only (blocks decoded, counted), and
        # little memory; the times are printed (a slow runner's are no failure, within
        # generous bounds)
        r = HistoryReader(f)
        decoded = []
        real_records = r._records
        r._records = lambda info, ref: decoded.append(ref) or real_records(info, ref)
        t0 = time.perf_counter()
        page = r.sessions(limit=50)
        t_page = time.perf_counter() - t0
        assert [s["sid"] for s in page["sessions"]] == list(range(n, n - 50, -1))
        t0 = time.perf_counter()
        page2 = r.sessions(cursor=page["next"], limit=50)
        t_next = time.perf_counter() - t0
        assert page2["sessions"][0]["sid"] == n - 50
        one = r.session(5)
        assert (one["peer"], one["reason"], one["bytes_out"], one["may_write"]) == \
            ("10.1.0.4:40004", "closed", 29, True), one
        assert one["close_no"] - one["open_no"] == 3 and not one["open"]
        t0 = time.perf_counter()
        evs = r.events(session=5, limit=50)["events"]
        t_events = time.perf_counter() - t0
        assert [e.type for e in evs] == [R.SESSION_OPEN, R.TO_DEVICE, R.FROM_DEVICE,
                                         R.SESSION_CLOSE], evs
        blocks = sum(len(i.blocks) for i in r.segments())
        assert len(set(decoded)) < blocks // 4, (len(set(decoded)), blocks)
        assert t_page < 5 and t_next < 1 and t_events < 1, (t_page, t_next, t_events)
        r._records = real_records
        tracemalloc.start()
        r2 = HistoryReader(f)
        r2.sessions(cursor=r2.sessions(limit=50)["next"], limit=50)
        r2.events(session=5, limit=50)
        held = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        r2.close()
        assert held < 30 * MB, held
        # a time window that matches only the first sessions: within the time budget, with
        # a cursor to go on from
        first_close = r.session(1)["closed"]
        win = r.sessions(to_ns=first_close, limit=5, budget_s=-1.0)
        assert not win["complete"] and win["next"] is not None, win
        r.close()
        # an earlier build's footer: the sessions whole in "sessions"
        old = footer_sessions({"first_no": 1, "next_no": 9, "sessions": [
            {"sid": 3, "open": {"no": 2, "ts": 1}, "close": {"no": 5, "ts": 2}},
            {"sid": 4, "close": {"no": 7, "ts": 3}}]})
        assert old.find(3) == (2, 5) and old.find(4) == (-1, 7) and old.find(5) is None
        ix = session_index({1: [10, 13], 2: [11, -1], 7: [-1, 12]})
        assert decode_session_index(encode_session_index(ix, 10), 10, 14) == ix
        assert footer_sessions({"first_no": 1, "next_no": 9, "sx": {"sid": [1], "o": [50],
                                                                    "c": [None]}}) is None
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print(f"{n} short sessions: {len(segs)} segments (SESSIONS_MAX), {per:.1f} footer bytes a "
          f"session; a page {t_page * 1000:.0f} ms, the next {t_next * 1000:.0f} ms, one "
          f"session's events {t_events * 1000:.0f} ms, {held / MB:.1f} MB at most  OK")


# ---------------------------------------------------------------------------- untrusted (M1, L1, L3)
def _zip_with(path: str, members: list, compress=zipfile.ZIP_STORED) -> None:
    with zipfile.ZipFile(path, "w", compression=compress) as zf:
        for name, data in members:
            zf.writestr(name, data)


def test_untrusted_archives():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f)
        fill(st, n=50)
        st.close()
        good = os.path.join(d, "good.zip")
        write_archive(f, good)
        assert _cli("verify", good)[0] == 0
        with zipfile.ZipFile(good) as zf:
            members = [(i.filename, zf.read(i)) for i in zf.infolist()]
        cases = {
            "compressed": (members, zipfile.ZIP_DEFLATED),
            "slip": ([(("../" + n) if n.endswith(".s2h") else n, b) for n, b in members],
                     zipfile.ZIP_STORED),
            "twice": (members + [("again/" + members[-1][0], members[-1][1])],
                      zipfile.ZIP_STORED),
        }
        for what, (mem, how) in cases.items():
            path = os.path.join(d, f"{what}.zip")
            _zip_with(path, mem, how)
            rc, text = _cli("verify", path)
            assert rc == 2, (what, rc, text)
        real = reader_module.SEGMENT_FILE_MAX
        reader_module.SEGMENT_FILE_MAX = 1000   # (a member larger than a segment can be)
        try:
            assert _cli("verify", good)[0] == 2
        finally:
            reader_module.SEGMENT_FILE_MAX = real
        assert _cli("verify", os.path.join(d, "nothing.zip"))[0] == 2
        with open(os.path.join(d, "junk.zip"), "wb") as fh:
            fh.write(b"PK\x03\x04" + bytes(100))
        assert _cli("verify", os.path.join(d, "junk.zip"))[0] == 2
        # a block that would inflate far past its raw_len: damage, in bounded memory
        bomb = os.path.join(d, "bomb", KEY)
        os.makedirs(bomb)
        zeros = zlib.compress(bytes(16 * MB), 9)
        from ser2netweb.history.segment import build_header
        header = build_header(KEY, 1, 1, ZERO_CHAIN)
        head = BLOCK_HEAD.pack(b"S2NB", 100, len(zeros), 1, 2, 0, 1, 1)
        block = head + zlib.crc32(zeros, zlib.crc32(head)).to_bytes(4, "little") + zeros
        with open(os.path.join(bomb, "00000001.s2h"), "wb") as fh:
            fh.write(header + block)
        write_manifest(bomb, {"key": KEY, "anchor": ZERO_CHAIN.hex(), "anchor_seq": 1})
        tracemalloc.start()
        evs = all_events(bomb)
        st = store(bomb)
        st.close()
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert evs[0].type == R.GAP and evs[0].attrs["why"] == "damaged", evs
        assert evs[0].attrs["kind"] == "format", evs[0].attrs
        assert peak < 8 * MB, peak
        # a footer that would inflate past FOOTER_RAW_MAX is no footer
        real = segment_module.FOOTER_RAW_MAX
        segment_module.FOOTER_RAW_MAX = 1000
        try:
            payload = build_footer({"x": "y" * 5000}, bytes(32), bytes(32))
            body = header
            data = body + payload
            assert read_footer(lambda o, n: data[o:o + n], len(data), len(header)) is None
        finally:
            segment_module.FOOTER_RAW_MAX = real
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("untrusted archives: compressed, oversized, ../ and doubled members refused (exit "
          f"2); a block that inflates past its length is damage ({peak / MB:.1f} MB at most); "
          "a footer bomb is no footer  OK")


def test_crafted_metadata():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f)
        fill(st, n=100)
        st.close()
        man = read_manifest(f)
        # a crafted manifest: values of the wrong type are left out, none crashes
        for bad in ({"dropped": 5}, {"created_ns": "x"}, {"key": 7, "label": ["x"]},
                    {"deleted": "yes"}, {"dropped": [1, "x", {"seq": 3}]}):
            doc = parse_manifest(json.dumps({**man, **bad}).encode())
            assert doc is not None and isinstance(doc.get("dropped", []), list), doc
            assert all(isinstance(n, dict) for n in doc.get("dropped", []))
        assert parse_manifest(json.dumps({**man, "anchor_seq": 2 ** 70}).encode()) is None
        assert parse_manifest(json.dumps({**man, "anchor_seq": True}).encode()) is None
        with open(os.path.join(f, "manifest.json"), "w") as fh:
            json.dump({**man, "dropped": 5, "created_ns": "x"}, fh)
        assert verify_path(f)["ok"]
        st = store(f)   # (opens; the manifest is written again)
        st.close()
        assert isinstance(read_manifest(f)["created_ns"], int)
        # a crafted footer (CRC right): next_sid / min_ts text, sessions no list, a bad index
        segs = list_segments(f)
        path = segs[0][1]
        with open(path, "rb") as fh:
            data = fh.read()
        foot = read_footer(lambda o, n: data[o:o + n], len(data), parse_header(data).length)
        body = data[:foot.body_end]
        for meta in ({**foot.meta, "next_sid": "x", "min_ts": "text", "sessions": 5,
                      "sx": 7},
                     {**foot.meta, "blocks": [[1, 2]], "next_no": [1]}):
            with open(path, "wb") as fh:
                fh.write(body + build_footer(meta, foot.body_sha256, foot.chain))
            v = verify_path(f)
            assert v["status"] in ("verified", "broken"), v
            with HistoryReader(f) as r:
                r.session_table()
                r.sessions()
                r.events(session=1)
            st = store(f)
            st.from_device(b"after a crafted footer")
            st.close()
            assert not st.error and st.usage()["paused"] == "", st.usage()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("crafted (CRC-valid) manifests and footers: damage, not crashes; a store opens on "
          "them  OK")


# ---------------------------------------------------------------------------- the writer (L4-L7, M4)
def test_bad_records_and_control_budget():
    d = tmpdir()
    pool = WriterPool(threads=1)
    pool.control_line_max = 100
    try:
        f = os.path.join(d, KEY)
        st = store(f, pool=pool)
        sid = st.open_session("raw")
        loop: dict = {}
        loop["me"] = loop
        t = time.time_ns()
        st.data_batch([(R.TO_DEVICE, t, sid, b"one", None),
                       (R.TO_DEVICE, t, 2 ** 40, b"bad sid", {"unit": 1}),
                       (R.FROM_DEVICE, t, 0, b"circular meta", loop),
                       (R.TO_DEVICE, t, sid, b"two", None)])
        st.event("odd", details={("a", "b"): 1})   # (a key JSON can't hold)
        st.to_device(-5, b"no session")
        st.flush().result(60)
        evs = all_events(f)
        # (a sid that is no u32: kept, not attributed; circular meta and a key JSON can't
        # hold: left out, counted)
        assert [(e.data, e.sid) for e in evs if e.is_data] == [
            (b"one", sid), (b"bad sid", R.SID_UNATTRIBUTED), (b"two", sid),
            (b"no session", R.SID_UNATTRIBUTED)], evs
        gaps = [plain(e.attrs) for e in evs if e.type == R.GAP]
        assert gaps and gaps[0]["why"] == "bad-record" and gaps[0]["records"] == 2, gaps
        assert st.usage()["paused"] == "" and not st.error
        # control records while the writer is stalled: within their budget, the rest counted
        entered, gate = threading.Event(), threading.Event()
        st._job(lambda: (entered.set(), gate.wait(10)))
        assert entered.wait(10)
        for i in range(1000):
            st.event("refused", peer=f"10.0.{i >> 8}.{i & 255}")
        assert st._ctl_queued == 100 and pool.control == 100, (st._ctl_queued, pool.control)
        gate.set()
        st.flush().result(60)
        assert st._ctl_queued == 0 and pool.control == 0
        gaps = [plain(e.attrs) for e in all_events(f) if e.type == R.GAP]
        assert gaps[-1] == {"why": "queue-full", "records": 900}, gaps
        # no session: SID_UNATTRIBUTED, never 0; its traffic is in no session's records
        st.close()
        assert st.open_session("raw") == R.SID_UNATTRIBUTED
        st.close_session(R.SID_UNATTRIBUTED, "x")
        # a record queued as the writer ended gives its memory back
        assert pool.reserve(st, 100)
        st._put((0, R.TO_DEVICE, t, 0, bytes(36)))
        assert pool.queued == 0 and not st._q
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("a record that can't be encoded: left out, GAP bad-record, no pause; control records "
          "within their own budget (GAP queue-full); SID_UNATTRIBUTED for parties not recorded; "
          "a record queued as the writer ended frees its memory  OK")


def test_breathing():
    d = tmpdir()
    pool = WriterPool(threads=1)
    slept = []
    real_sleep = time.sleep
    try:
        st = store(os.path.join(d, KEY), pool=pool)
        st.flush().result(60)
        import ser2netweb.history.store as store_module
        store_module.time.sleep = lambda s: (slept.append(s), real_sleep(s))
        try:
            st.YIELD_COARSE_S = -1.0   # (every sleep counts as coarse)
            for _ in range(10):
                st._slice_end = 0.0
                st._breathe()
            assert slept[:8] == [st.YIELD_S] * 8 and st._yield_s == 0.0, slept
            slept.clear()
            pool.queued = pool.budget   # (the pool is behind: no sleep at all)
            st._slice_end = 0.0
            st._breathe()
            assert slept == []
            pool.queued = 0
        finally:
            store_module.time.sleep = real_sleep
        st.close()
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("breathing: sleep(0) where each sleep takes too long (a coarse timer); none while "
          "the pool is behind  OK")


def test_big_clock_steps_keep_times():
    """A board without a real-time clock: its first NTP sync steps the wall clock years
    forward, and minutes later a correction steps it back. What was taken before each step
    and handed over after it keeps its own time (by its steady stamp), a bogus stamp is
    brought into the window, and clock_steps() places every control record."""
    class Manual:
        """Clocks only the test moves (the writer's thread reads them too: no tick per
        reading, so a wall time and its steady time always belong together)."""

        def __init__(self) -> None:
            self.start, self.now, self.jump = 1_000_000_000 * 10**9, 0, 0   # (2001)

        def wall(self) -> int:
            return self.start + self.now + self.jump

        def ref(self) -> int:
            return self.start + self.now

    years = 5 * 365 * 86400 * 10**9
    d = tmpdir()
    pool = WriterPool(threads=1)
    try:
        clock = Manual()
        f = os.path.join(d, KEY)
        st = store(f, pool=pool, wall_ns=clock.wall, ref_ns=clock.ref)
        st.flush().result(60)

        def taken() -> tuple:
            clock.now += 10**6
            return clock.wall(), clock.ref()

        t1, m1 = taken()
        clock.now += 10**6
        clock.jump = years                 # the first NTP sync
        st.flush().result(60)              # (the writer sees the step)
        sid = st.open_session("raw", ts=t1, mono_ns=m1)
        st.event("before", ts=t1, mono_ns=m1)
        assert st.offer_can([Frame(1, t1, 0, 0x100, 0, 1, b"\x01", 0),
                             (sid, Frame(2, t1, 0, 0x101, 0, 1, b"\x02", 0), "ok"),
                             Frame(3, t1, 0, 0x102, 0, 1, b"\x03", 0)], mono_ns=m1)
        st.data_batch([(R.FROM_DEVICE, t1, 0, b"serial before", None)], mono_ns=m1)
        # the CAN feed's way: the clock's offset when the hub took them (a frame's steady
        # time = ts - offset_ns), given back as Event.mono_ns
        assert st.offer_can_rx([Frame(6, t1, 0, 0x105, 0, 1, b"\x06", 0)], offset_ns=t1 - m1)
        assert st.offer_can_tx_many([(sid, Frame(7, t1, 0, 0x106, 0, 1, b"\x07", 0), "ok")],
                                    offset_ns=t1 - m1)
        t2, m2 = taken()
        st.event("between", ts=t2, mono_ns=m2)
        st.flush().result(60)
        clock.now += 180 * 10**9           # three minutes on ...
        t3, m3 = taken()
        clock.now += 10**6
        clock.jump = years - 7200 * 10**9  # ... a correction: two hours back
        st.flush().result(60)
        st.event("before-second", ts=t3, mono_ns=m3)
        assert st.offer_can_rx([Frame(4, t3, 0, 0x103, 0, 1, b"\x04", 0)], mono_ns=m3)
        t4, m4 = taken()
        st.event("after", ts=t4, mono_ns=m4)
        st.event("no wall time", mono_ns=m1)   # (its time: the offset it had then)
        assert st.offer_can_rx([Frame(5, 5, 0, 0x104, 0, 1, b"\x05", 0)], mono_ns=m4)
        st.close_session(sid, "done")
        st.flush().result(60)
        evs = all_events(f)
        by_what = {e.attrs.get("what"): e for e in evs if e.type == R.LINE_EVENT}
        assert [by_what[w].ts for w in ("before", "between", "before-second", "after")] == \
            [t1, t2, t3, t4], by_what
        assert by_what["no wall time"].ts == t1 and "ts_given" not in by_what["before"].attrs
        can = {e.data: e for e in evs if e.type in R.CAN_TYPES}
        assert [can[b].ts for b in (b"\x01", b"\x02", b"\x03", b"\x04")] == [t1, t1, t1, t3]
        assert can[b"\x02"].type == R.CAN_TX and can[b"\x02"].sid == sid
        assert [e.ts for e in evs if e.data == b"serial before"] == [t1]
        assert [(can[b].ts, can[b].mono_ns) for b in (b"\x06", b"\x07")] == [(t1, m1)] * 2
        assert can[b"\x01"].mono_ns is None and can[b"\x07"].type == R.CAN_TX
        assert abs(can[b"\x05"].ts - (m4 + years - 7200 * 10**9)) <= 3600 * 10**9
        assert st.usage()["totals"]["clamped"] == 1, st.usage()["totals"]
        assert next(e for e in evs if e.type == R.SESSION_OPEN).ts == t1
        with HistoryReader(f) as r:
            steps = r.clock_steps()
        assert [s["step_ns"] for s in steps] == [years, -7200 * 10**9], steps
        place = {w: by_what[w].ts - by_what[w].mono_ns for w in by_what}
        assert place["before"] == steps[0]["offset_before_ns"]
        assert place["between"] == steps[0]["offset_after_ns"] == steps[1]["offset_before_ns"]
        assert place["before-second"] == steps[1]["offset_before_ns"]
        assert place["after"] == steps[1]["offset_after_ns"]
        st.close()
        # a batch queue item gives its reservation back on every way out (taken, paused,
        # left when the writer ended)
        assert pool.queued == 0 and pool.control == 0, (pool.queued, pool.control)
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("clock steps of years and back minutes later: what was taken before each keeps its "
          "time (steady stamps), a bogus stamp is brought into the window, clock_steps() "
          "places every control record; frames and sent results in one batch  OK")


# ---------------------------------------------------------------------------- re-review (N2-N15)
def test_footer_object_bomb():
    """N2: a footer of millions of tiny JSON objects (a few KB compressed) is no footer: the
    reader, verify and the CLI stay small."""
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        os.makedirs(f)
        from ser2netweb.history.segment import build_header
        header = build_header(KEY, 1, 1, ZERO_CHAIN)
        bomb = {"x": [{}] * 1_500_000}
        data = header + build_footer(bomb, hashlib.sha256(header).digest(),
                                     chain_next(ZERO_CHAIN, hashlib.sha256(header).digest()))
        assert len(data) < 64 * 1024, len(data)
        with open(os.path.join(f, "00000001.s2h"), "wb") as fh:
            fh.write(data)
        write_manifest(f, {"key": KEY, "anchor": ZERO_CHAIN.hex(), "anchor_seq": 1})
        assert read_footer(lambda o, n: data[o:o + n], len(data), len(header)) is None
        zpath = os.path.join(d, "bomb.zip")
        write_archive(f, zpath)
        tracemalloc.start()
        verify_path(f)
        all_events(f)
        rc, _text = _cli("verify", zpath)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert rc in (0, 1) and peak < 40 * MB, (rc, peak)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print(f"a footer of 1.5 M tiny objects in a {len(data) // 1024} KB segment: no footer, "
          f"{peak / MB:.1f} MB at most  OK")


def test_given_steady_times_and_payloads():
    """N3 N4 N5 N6 N8 N15: steady times out of range are not used (counted), an offset the
    clock never had is not used, frames an adapter stamped on its own clock are brought into
    the window also with offset_ns, the OFFSET record moves no time range; payloads that are
    no bytes, times that are no ints, record types that are no traffic are refused one by
    one before anything is queued (no block made unreadable, no pause, no reservation left);
    a mono-only record after a step the writer has not seen takes the clock's offset now."""
    d = tmpdir()
    pool = WriterPool(threads=1)
    try:
        f = os.path.join(d, "c-bus")
        st = store(f, key="c-bus", pool=pool, segment_bytes=1 << 20)
        sid = st.open_session("api")
        now_ns = time.time_ns()
        year = 365 * 86400 * 10**9
        # N3: a steady time far off or past 64 bits: not used, counted, never a pause
        st.event("far", mono_ns=2**62)
        st.event("past64", mono_ns=2**63, ts=now_ns)
        st.data_batch([(R.FROM_DEVICE, now_ns, 0, b"b%d" % i, None) for i in range(20)],
                      mono_ns=2**63)
        # ... frames stamped on an adapter's clock (1970) with the clock's real offset
        offset = time.time_ns() - int(clockwatch.steady() * 1e9)
        st.offer_can_rx([Frame(i, 10**9 + i, 0, 0x100, 0, 1, b"\x01", 0) for i in range(5)],
                        offset_ns=offset)
        # ... and an offset the clock never had: not used (no Event.mono_ns), times checked
        st.offer_can_rx([Frame(9, now_ns, 0, 0x101, 0, 1, b"\x02", 0)], offset_ns=17)
        # N5: the first frame of a piece 1970, the rest now: no 1970 time range
        st.offer_can_rx([Frame(10, 5, 0, 0x102, 0, 1, b"\x03", 0)] +
                        [Frame(11 + i, now_ns, 0, 0x102, 0, 1, b"\x04", 0) for i in range(5)],
                        offset_ns=offset)
        # N4 N15: payloads / times / types that are none, one by one
        st.data_batch([(R.TO_DEVICE, now_ns, sid, b"ok1", None),
                       (R.TO_DEVICE, now_ns, sid, "a str", None),
                       (R.TO_DEVICE, now_ns, sid, [1, 2], None),
                       (R.TO_DEVICE, now_ns, sid, array.array("H", [1, 2]), None),
                       (R.TO_DEVICE, float(now_ns), sid, b"float ts", None),
                       (99, now_ns, sid, b"no type", None),
                       (R.CAN_RX_BATCH, now_ns, sid, b"\x00" * 8, None),
                       (R.TO_DEVICE, now_ns, sid, b"x"),
                       (R.TO_DEVICE, now_ns, sid, memoryview(b"ok2"), None),
                       (R.TO_DEVICE, now_ns, sid, bytearray(b"ok3"), None)])
        assert st.offer_can([Frame(20, now_ns, 0, 0x103, 0, 1, b"\x05", 0), "not a frame",
                             Frame(21, now_ns, 0, 0x103, 0, 1, b"\x06", 0)])
        # N6: a str or wider items: refused before the reservation
        st.to_device(sid, "a str")
        st.to_device(sid, array.array("I", range(1000)))
        st.to_device(sid, memoryview(b"ok4"))
        st.flush().result(60)
        assert st.usage()["paused"] == "" and not st.error, st.usage()
        evs = all_events(f)
        lo, hi = now_ns - 2 * 3600 * 10**9, now_ns + 3600 * 10**9
        assert all(lo <= e.ts <= hi for e in evs if e.type != R.SNAPSHOT), \
            [(e.name, e.ts) for e in evs if not lo <= e.ts <= hi]
        assert [e.data for e in evs if e.type == R.TO_DEVICE] == [b"ok1", b"ok2", b"ok3", b"ok4"]
        assert len([e for e in evs if e.type == R.FROM_DEVICE]) == 20
        rx = {e.can_id & 0x7FF: [] for e in evs if e.type == R.CAN_RX}
        for e in evs:
            if e.type == R.CAN_RX:
                rx[e.can_id & 0x7FF].append(e)
        assert len(rx[0x100]) == 5 and all(e.mono_ns is not None for e in rx[0x100])
        assert rx[0x101][0].mono_ns is None and rx[0x101][0].ts == now_ns
        assert len(rx[0x102]) == 6 and len(rx[0x103]) == 2
        gaps = [plain(e.attrs) for e in evs if e.type == R.GAP]
        bad = sum(g.get("records", 0) for g in gaps if g["why"] == "bad-record")
        assert bad == 10, gaps   # (7 batch records, 1 non-frame, 2 to_device calls)
        assert st.usage()["totals"]["clamped"] >= 3 + 5 + 1, st.usage()["totals"]
        with HistoryReader(f) as r:
            assert r.usage()["oldest"] >= lo, r.usage()
            assert all(b.min_ts >= lo for i in r.segments() for b in i.blocks)
        assert verify_path(f)["ok"]
        st.close()
        assert pool.queued == 0 and pool.control == 0, (pool.queued, pool.control)
        _ = year
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("given steady times: out of range or an offset the clock never had: not used "
          "(counted); adapter-clock stamps clamped also with offset_ns, no 1970 range; bad "
          "payloads / times / types refused one by one, no pause, no reservation left  OK")


def test_mono_only_after_an_unseen_step():
    """N8: a record with a steady time and no wall time, handed over right after a step the
    writer has not seen yet, takes the clock's offset now."""
    class Manual:
        def __init__(self) -> None:
            self.start, self.now, self.jump = 1_000_000_000 * 10**9, 0, 0

        def wall(self) -> int:
            return self.start + self.now + self.jump

        def ref(self) -> int:
            return self.start + self.now

    d = tmpdir()
    pool = WriterPool(threads=1)
    try:
        clock = Manual()
        f = os.path.join(d, KEY)
        st = store(f, pool=pool, wall_ns=clock.wall, ref_ns=clock.ref)
        st.flush().result(60)
        clock.now += 10**9
        clock.jump = 5 * 365 * 86400 * 10**9   # (no writer turn since)
        clock.now += 10**6
        m = clock.ref()
        st.event("after", mono_ns=m)
        st.flush().result(60)
        ev = next(e for e in all_events(f) if e.attrs.get("what") == "after")
        assert ev.ts == clock.start + m - clock.start + clock.jump, (ev.ts, clock.wall())
        st.close()
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("a mono-only record after a step the writer has not seen: the clock's offset now  OK")


def test_writer_budgets_and_second_close():
    """N7 N11: make_room's MARK takes nothing from the control budget; a second close() with
    less time left brings the end forward (traffic counted, GAP shutdown, footer)."""
    d = tmpdir()
    pool = WriterPool(threads=1)
    try:
        f = os.path.join(d, KEY)
        st = store(f, pool=pool)
        for _ in range(100):
            st.from_device(os.urandom(300))
        st.flush().result(60)
        assert st._drop_for_room()
        st.flush().result(60)
        assert pool.control == 0 and st._ctl_queued == 0, (pool.control, st._ctl_queued)
        marks = [plain(e.attrs) for e in all_events(f) if e.type == R.MARK]
        assert marks and marks[-1]["why"] == "disk-low", marks
        entered, gate = threading.Event(), threading.Event()
        st._job(lambda: (entered.set(), gate.wait(10)))
        assert entered.wait(10)
        for i in range(50):
            st.from_device(b"late %d" % i + bytes(500))
        first = threading.Thread(target=st.close, args=(60.0,))
        first.start()
        threading.Timer(0.6, gate.set).start()
        t0 = time.monotonic()
        # (a second close waits for the first within its own 1.5 s; on a slow runner the
        # first may still be writing then — a second close that gave up is not an error,
        # one that waited past its time is: a third one sees the end)
        ended = st.close(1.5)
        took = time.monotonic() - t0
        assert took < 2.5, f"a second close waited {took:.2f} s"
        assert ended or st.close(30)
        first.join(10)
        gaps = [plain(e.attrs) for e in all_events(f) if e.type == R.GAP]
        assert gaps and gaps[-1]["why"] == "shutdown", gaps
        assert verify_path(f)["ok"] and not verify_path(f)["open"]
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("make_room's MARK takes nothing from the control budget; a second close with less "
          "time brings the end forward  OK")


def test_dropped_on_windows_terms():
    """N12: a segment dropped while it was read fails to open with PermissionError on
    Windows (a delete pending): still a GAP "dropped"."""
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f)
        for _ in range(200):
            st.from_device(os.urandom(300))
        st.flush().result(60)
        r = HistoryReader(f)
        infos = r.segments()
        st.set_limit(16 * 1024).result(60)
        wait_for(lambda: read_manifest(f)["anchor_seq"] > infos[0].seq, what="a drop")

        def denied(_info, _ref):
            raise PermissionError(13, "Access is denied")

        r._raw = denied
        r._records = lambda info, ref: denied(info, ref)
        gap = r._events_of(infos[0], infos[0].blocks[-1])
        assert gap[0].attrs["why"] == "dropped", gap[0].attrs
        gap = r._events_of(infos[-1], infos[-1].blocks[-1])   # (not dropped: io)
        assert (gap[0].attrs["why"], gap[0].attrs["kind"]) == ("damaged", "io"), gap[0].attrs
        r.close()
        st.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a dropped segment that can't be opened (Windows: PermissionError) is a GAP dropped; "
          "another read error is damaged/io  OK")



# ---------------------------------------------------------------------------- readers (M3, L8, L10)
def test_readers_share_one_cache():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f, segment_bytes=1 << 20)
        fill(st, n=2000, size=300)
        st.close()
        cache = reader_module._CACHE
        real = cache.budget
        cache.budget = 256 * 1024
        try:
            readers = [HistoryReader(f) for _ in range(4)]
            for r in readers:
                assert len(list(r.iter_events())) >= 4000
                assert cache.used <= cache.budget
            for r in readers:
                r.close()
            assert not [k for k in cache._d if k[0] in {r._token for r in readers}]
        finally:
            cache.budget = real
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("readers share one decoded-block cache within its budget; a closed reader's blocks "
          "go  OK")


def test_dropped_during_a_download_and_ranged_archive():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f)
        for _ in range(200):
            st.from_device(os.urandom(300))
        head = st.chain_head().result(60)
        r = HistoryReader(f)
        infos = r.segments()
        assert len(infos) >= 3
        st.set_limit(16 * 1024).result(60)   # (the limit drops the oldest)
        wait_for(lambda: not os.path.exists(os.path.join(f, infos[0].name)), what="a drop")
        gap = r._events_of(infos[0], infos[0].blocks[-1])
        assert gap[0].type == R.GAP and gap[0].attrs["why"] == "dropped", gap[0].attrs
        r.close()
        st.close()
        # a time range before the head's segment: the archive keeps no head it can't hold
        f = os.path.join(d, "ranged")
        # (the test clock: every reading 1 ms on, so the segments' time ranges follow each
        # other also where the wall clock is coarse: Windows before Python 3.13, ~16 ms)
        st = store(f, clock=Clock())
        st.flush().result(60)   # (the first SNAPSHOT before the traffic it precedes)
        for _ in range(200):
            st.from_device(os.urandom(300))
        head = st.chain_head().result(60)
        st.close()
        with HistoryReader(f) as r2:
            infos = r2.segments()
            assert len(infos) >= 4 and infos[-1].seq == head["seq"]
            first = infos[0]
        out = io.BytesIO()
        got = write_archive(f, out, None, first.max_ts, head=head)
        assert got["head"] is None and got["last_seq"] < head["seq"], got
        out = io.BytesIO()
        assert write_archive(f, out, head={**head, "seq": got["first_seq"]})["head"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a segment the limit drops during a download is a GAP dropped; a time-ranged archive "
          "keeps no chain head it does not hold  OK")


if __name__ == "__main__":
    test_wiped_line_against_its_head()
    test_live_verify_and_tails()
    test_power_cut_after_a_roll()
    test_damage_in_the_middle_is_kept()
    test_many_short_sessions()
    test_untrusted_archives()
    test_crafted_metadata()
    test_bad_records_and_control_budget()
    test_breathing()
    test_big_clock_steps_keep_times()
    test_footer_object_bomb()
    test_given_steady_times_and_payloads()
    test_mono_only_after_an_unseen_step()
    test_writer_budgets_and_second_close()
    test_dropped_on_windows_terms()
    test_readers_share_one_cache()
    test_dropped_during_a_download_and_ranged_archive()
    print("\nPASS: the traffic history's storage engine where things go wrong")
