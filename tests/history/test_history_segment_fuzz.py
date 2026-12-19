"""The traffic history's file format where it is damaged (ser2netweb/history/segment.py,
records.py), and a store started on a damaged newest segment.

Checked, on bytes in memory and files in a temporary folder:
  * a segment header: every way it is refused (magic, format, cut off, key length, its
    checksum) with its message; any single byte changed or any cut is refused (seeded);
  * a block: an impossible length or record number, a wrong checksum, a cut-off one (and
    with a stop: "cut off"), one that does not inflate or has the wrong number of records;
    resync() looks at RESYNC_TRIES places at most;
  * seeded fuzz of a segment's blocks (bit flips, cuts, bytes put in or taken out): the
    scan never raises, hands out only whole blocks, every block before the damage and
    every block after it (also after a length that points past the end), and a block it
    hands out decodes to the records written into it;
  * records: a CAN batch record cut off or too long, a record running past its block,
    first_record() of both formats and of bytes that are none, payloads as memoryviews,
    varints of three bytes in format 1, an Event's repr and its JSON that is no object;
  * footers: a length before the header, a wrong checksum, bytes that are no zlib, JSON that
    is no object or no UTF-8, a block index or session index that is none (every way),
    sessions as an earlier build wrote them;
  * the manifest: no object, an anchor that is no hex, values of the wrong type left out;
    written whole or not at all (no temporary file left when the rename fails);
    while_busy() tries again on Windows only;
  * seeded single-bit flips in a closed history: verify says broken at that segment (the
    newest one's footer: a tail, as a footer being written), no reader ever hands out a
    record that was not written;
  * seeded damage of the newest segment a crash left: a store starts on it, goes on with
    new record numbers and the new traffic, and what it reads back was written.

Run: python3 tests/history/test_history_segment_fuzz.py
"""
import hashlib
import json
import os
import random
import shutil
import struct
import sys
import tempfile
import time
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb.history import records as R
from ser2netweb.history import segment as S
from ser2netweb.history.reader import HistoryReader, verify_path
from ser2netweb.history.records import FormatError
from ser2netweb.history.store import HistoryStore

KEY = "m-a00000000071"
BASE = 1_800_000_000 * 10**9


class _Frame:
    def __init__(self, ts: int, can_id: int, flags: int, data: bytes, length: int = -1) -> None:
        self.ts, self.can_id, self.flags, self.data = ts, can_id, flags, data
        self.length = len(data) if length < 0 else length


class Small(HistoryStore):
    BLOCK_RAW_MAX = 512
    SEGMENT_MIN = 2048


def tmpdir() -> str:
    return tempfile.mkdtemp(prefix="s2n_segfuzz_")


def refused(fn, *args, has: str = "") -> str:
    try:
        fn(*args)
    except FormatError as e:
        assert has in str(e), (has, str(e))
        return str(e)
    raise AssertionError(f"{fn.__name__} took {args!r:.80}")


def all_events(folder: str) -> list:
    with HistoryReader(folder) as r:
        return list(r.iter_events(types=list(R.NAMES.values())))


def as_rows(events) -> list:
    return [(e.no, e.ts, e.type, e.sid, bytes(e.payload)) for e in events]


# ---------------------------------------------------------------------------- headers
def test_header_refusals():
    head = S.build_header(KEY, 7, BASE, b"\x11" * 32)
    got = S.parse_header(head + b"rest")
    assert (got.seq, got.created_ns, got.prev_chain, got.key, got.length, got.fmt) == (
        7, BASE, b"\x11" * 32, KEY, len(head), S.FORMAT)
    refused(S.parse_header, head[:10], has="shorter than its header")
    refused(S.parse_header, b"XXXX" + head[4:], has="not a history segment")
    unknown = S.SEG_HEAD.pack(S.SEG_MAGIC, 3, 0, 1, BASE, bytes(32), 0)
    refused(S.parse_header, unknown + struct.pack("<I", zlib.crc32(unknown)),
            has="format 3 is not known")
    long_key = S.SEG_HEAD.pack(S.SEG_MAGIC, 2, 0, 1, BASE, bytes(32), S.KEY_MAX + 1)
    refused(S.parse_header, long_key + b"k" * 400, has="cut off")
    refused(S.parse_header, head[:-1], has="cut off")
    refused(S.parse_header, head[:-4] + bytes(4), has="checksum is wrong")
    # every byte is the magic, under the checksum or the checksum: any change is refused
    rng = random.Random(11)
    for i in range(len(head)):
        bad = bytearray(head)
        bad[i] ^= 1 << rng.randrange(8)
        refused(S.parse_header, bytes(bad))
    for cut in range(len(head)):
        refused(S.parse_header, head[:cut])
    print("segment header: every refusal with its message; any byte changed or cut is "
          "refused  OK")


# ---------------------------------------------------------------------------- blocks
def _records(rng: random.Random, n: int, t: int) -> list:
    out = []
    for i in range(n):
        kind = rng.randrange(5)
        if kind == 0:
            out.append((R.FROM_DEVICE, t + i * 1000, 0, rng.randbytes(rng.randrange(1, 60))))
        elif kind == 1:
            out.append((R.TO_DEVICE, t - i * 7, rng.randrange(1, 9), rng.randbytes(9)))
        elif kind == 2:
            out.append((R.LINE_EVENT, t + i, 0, R.json_payload({"what": "x", "i": i})))
        elif kind == 3:
            out.append((R.PAIR, t + i, 0, R.pair_payload("B>A", rng.randbytes(5))))
        else:
            frames = [_Frame(t + i + k, 0x100 + k, 0, rng.randbytes(k % 9)) for k in range(4)]
            payload, _lo, _hi = R.can_batch_payload(frames, t + i)
            out.append((R.CAN_RX_BATCH, t + i, 0, payload))
    return out


def _segment(rng: random.Random, nblocks: int) -> tuple[bytes, list, list]:
    """A segment's header and blocks: (bytes, [(offset, block bytes)], [records per block])."""
    buf = bytearray(S.build_header(KEY, 1, BASE, S.ZERO_CHAIN))
    blocks, recs = [], []
    no = 1
    for b in range(nblocks):
        rs = _records(rng, rng.randrange(1, 12), BASE + b * 10**9)
        raw = R.block_start(rs[0][1])
        for rtype, ts, sid, payload in rs:
            R.put_record(raw, rtype, ts - rs[0][1], sid, payload)
        decoded = R.decode_block(bytes(raw), 0)
        lo, hi = min(r[1] for r in decoded), max(r[1] for r in decoded)
        block = S.build_block(raw, lo, hi, b, no, len(decoded))
        blocks.append((len(buf), block))
        recs.append(decoded)
        buf += block
        no += len(decoded)
    return bytes(buf), blocks, recs


def test_block_refusals():
    raw = R.block_start(BASE)
    R.put_record(raw, R.FROM_DEVICE, 0, 0, b"hello")
    R.put_record(raw, R.FROM_DEVICE, 5, 0, b"world")
    block = S.build_block(raw, BASE, BASE + 5, 1, 10, 2)
    ref, why = S.check_block(block, 0, 100)
    assert why == "" and ref.offset == 100 and ref.end == 100 + len(block)
    assert (ref.first_no, ref.last_no, ref.nrec) == (10, 11, 2)
    assert [r[3] for r in S.block_records(block, 0, ref)] == [b"hello", b"world"]

    def head(**kw) -> bytes:
        f = {"magic": S.BLOCK_MAGIC, "raw": 10, "comp": 10, "lo": 0, "hi": 0, "mono": 0,
             "no": 1, "n": 1, **kw}
        return S.BLOCK_HEAD.pack(f["magic"], f["raw"], f["comp"], f["lo"], f["hi"], f["mono"],
                                 f["no"], f["n"]) + bytes(4 + 64)

    assert S.check_block(head(raw=S.RAW_MAX + 1), 0, 7) == (
        None, "the block at offset 7 has an impossible length")
    assert S.check_block(head(comp=S.RAW_MAX + 1), 0, 7)[1].endswith("impossible length")
    assert S.check_block(head(no=S.NO_MAX), 0, 7) == (
        None, "the block at offset 7 has an impossible record number")
    assert S.check_block(head(comp=1000), 0, 7) == (None, "")   # (still being written)
    assert S.check_block(block[:20], 0, 0) == (None, "")
    bad = bytearray(block)
    bad[-1] ^= 0xFF
    assert S.check_block(bytes(bad), 0, 3) == (None, "the block at offset 3 has a wrong checksum")
    # a walk with a stop names a block cut off before it; without one that is a tail
    two = block + block
    assert S.scan_blocks(two[:-3], 0, 0) == ([S.check_block(block, 0, 0)[0]], len(block), "")
    refs, end, why = S.scan_blocks(two[:-3], 0, 0, len(two) - 3)
    assert len(refs) == 1 and end == len(block), (refs, end)
    assert why == f"the block at offset {len(block)} is cut off", why
    # the records it holds against its header
    wrong = S.build_block(raw, BASE, BASE + 5, 1, 10, 3)
    refused(S.block_records, wrong, 0, S.check_block(wrong, 0, 0)[0],
            has="has the wrong number of records")
    refused(S.inflate, b"not zlib", 10, 5, has="does not decompress")
    refused(S.inflate, zlib.compress(b"x" * 20), 10, 5, has="the wrong length")
    refused(S.inflate, zlib.compress(b"x" * 20) + b"tail", 20, 5, has="the wrong length")
    # resync looks at RESYNC_TRIES places at most
    after = S.BLOCK_MAGIC * (S.RESYNC_TRIES + 5) + block
    assert S.resync(after, 0, -1) is None
    near = S.BLOCK_MAGIC * 10 + block
    assert S.resync(near, 0, -1).offset == 40
    print("blocks: impossible lengths and numbers, a wrong checksum, cut off (with a stop: "
          "named), the wrong number of records, a bounded resync  OK")


def test_block_fuzz():
    rng = random.Random(2026)
    seg, blocks, recs = _segment(rng, 24)
    head = S.parse_header(seg)
    found, end, damaged, why = S.scan_resync(seg, head.length)
    assert len(found) == 24 and end == len(seg) and not damaged and why == ""
    originals = {bytes(b): r for (_o, b), r in zip(blocks, recs, strict=True)}
    for it in range(400):
        seed = 9000 + it
        r = random.Random(seed)
        data = bytearray(seg)
        kind = r.randrange(4)
        k = r.randrange(len(blocks))
        at = blocks[k][0] + r.randrange(len(blocks[k][1]))
        if kind == 0:     # one bit flipped
            data[at] ^= 1 << r.randrange(8)
        elif kind == 1:   # cut off
            del data[at:]
        elif kind == 2:   # bytes put in
            data[at:at] = r.randbytes(r.randrange(1, 40))
        else:             # bytes taken out
            del data[at:at + r.randrange(1, 40)]
        data = bytes(data)
        try:
            got, end, damaged, why = S.scan_resync(data, head.length)
            last = head.length
            for ref in got:
                assert ref.offset >= last, f"seed {seed}: blocks overlap"
                last = ref.end
                assert S.check_block(data, ref.offset, ref.offset)[0] == ref
                body = data[ref.offset:ref.end]
                try:
                    out = S.block_records(data, ref.offset, ref)
                except FormatError:
                    assert body not in originals, f"seed {seed}: a whole block refused"
                    continue
                assert len(out) == ref.nrec
                assert out == originals[body], f"seed {seed}: records not as written"
            offsets = {ref.offset for ref in got}
            # every block before the damage is found
            before = [o for o, _b in blocks[:k]]
            assert set(before) <= offsets, f"seed {seed}: a block before the damage lost"
            assert end <= len(data)
            if kind == 0:
                # (also a length that now points past the end: whole blocks after it make it
                # damage, not a block cut off)
                o = blocks[k][0]
                after = {o2 for o2, _b in blocks[k + 1:]}
                assert after <= offsets, f"seed {seed}: a block after the damage lost"
                assert o not in offsets
                assert damaged or k == len(blocks) - 1 or why, f"seed {seed}"
        except AssertionError:
            print(f"seed {seed}: kind {kind}, block {k}, at {at}")
            raise
    print("fuzz (400 seeded cases): the scan of a damaged segment hands out whole blocks only, "
          "with the records written; the blocks before and after a flipped bit are kept  OK")


# ---------------------------------------------------------------------------- records
def test_record_refusals():
    frames = [_Frame(BASE + i, 0x10 + i, 0, bytes([i]) * (i % 4)) for i in range(5)]
    payload, _lo, _hi = R.can_batch_payload(frames, BASE)
    assert [p for _t, _ts, _s, p in R.expand_batch(payload, BASE)] == [
        R.can_payload(f.can_id, f.flags, f.data) for f in frames]
    refused(R.expand_batch, payload[:3], BASE, has="cut off")
    refused(R.expand_batch, payload[:5 + 5 * 4 + 5 * 4 + 2], BASE, has="cut off")
    refused(R.expand_batch, payload + b"x", BASE, has="wrong length")
    refused(R.expand_batch, payload[:-1], BASE, has="wrong length")
    rng = random.Random(3)
    for _ in range(300):   # (any cut or a byte put in: refused or read, never a crash)
        cut = bytearray(payload)
        if rng.random() < 0.5:
            del cut[rng.randrange(len(cut)):]
        else:
            cut.insert(rng.randrange(len(cut)), rng.randrange(256))
        try:
            got = R.expand_batch(bytes(cut), BASE)
            assert all(t == R.CAN_RX for t, *_r in got)
        except FormatError:
            pass
    # a record that runs past the end of its block
    raw = R.block_start(BASE)
    raw += struct.pack("<BqII", R.FROM_DEVICE, 0, 0, 50) + b"short"
    refused(R.decode_block, bytes(raw), 0, has="runs past the end")
    refused(R.decode_block, b"abc", 0, has="shorter than its base time")
    # payloads given as a buffer of single bytes; none of wider items
    out = bytearray()
    R.put_record(out, R.TO_DEVICE, 3, 1, memoryview(b"abc"))
    assert R.decode_block(bytes(R.block_start(BASE) + out), 0) == [(R.TO_DEVICE, BASE + 3, 1,
                                                                     b"abc")]
    import array
    before = bytes(out)
    try:
        R.put_record(out, R.TO_DEVICE, 0, 1, memoryview(array.array("H", [1, 2])))
        raise AssertionError("a payload of 2-byte items was taken")
    except TypeError as e:
        assert "2 bytes" in str(e)
    assert bytes(out) == before, "nothing appended for a refused payload"
    # first_record: format 1 and 2, and bytes that are none
    f1 = [(R.SNAPSHOT, BASE + 5, 0, b"{}"), (R.FROM_DEVICE, BASE + 300, 2, b"x" * 20000)]
    enc = R.encode_records(f1, BASE)
    assert R.decode_records(enc, BASE) == f1   # (a length of three varint bytes)
    assert R.first_record(enc, BASE, fmt=1) == f1[0]
    assert R.first_record(enc[:2], BASE, fmt=1) is None
    assert R.first_record(b"\x01\x80", BASE, fmt=1) is None
    assert R.first_record(b"", BASE, fmt=1) is None
    assert R.first_record(b"\x00" * 5, BASE) is None
    two = R.block_start(BASE)
    R.put_record(two, R.SNAPSHOT, 0, 0, b"{}")
    assert R.first_record(bytes(two), 0) == (R.SNAPSHOT, BASE, 0, b"{}")
    assert R.first_record(bytes(two[:-1]), 0) is None
    assert R.record_size(100) == 109
    for cut in range(1, len(enc), 997):
        try:
            R.decode_records(enc[:cut], BASE)
            raise AssertionError(f"a format 1 block cut at {cut} decoded")
        except FormatError:
            pass
    # events: repr, flags of a record that is no CAN record, JSON that is none or no object
    e = R.Event(4, BASE, R.FROM_DEVICE, 2, b"x" * 40)
    assert repr(e) == f"Event(no=4, ts={BASE}, type=from_device, sid=2, payload={b'x' * 32!r})"
    assert (e.can_flags, e.can_id, e.can_result, e.can_len) == (0, None, "", 0)
    assert R.Event(1, BASE, R.LINE_EVENT, 0, b"\xff{").attrs == {}
    assert R.Event(1, BASE, R.LINE_EVENT, 0, b"{not json").attrs == {}
    assert R.Event(1, BASE, R.LINE_EVENT, 0, b"[1, 2]").attrs == {"value": [1, 2]}
    assert R.Event(1, BASE, R.GAP, 0, b"{\"mono_ns\": true}").mono_ns is None
    print("records: CAN batches cut off or too long, a record past its block, buffers as "
          "payloads, first_record of both formats, events' text and JSON  OK")


# ---------------------------------------------------------------------------- footers
def test_footer_refusals():
    meta = {"blocks": [[60, 10, 20, BASE, BASE, 0, 1, 2]], "first_no": 1, "next_no": 3,
            "sx": S.encode_session_index(S.session_index({1: [1, 2]}), 1)}
    body = b"B" * 100
    foot = S.build_footer(meta, hashlib.sha256(body).digest(), b"\x22" * 32)
    seg = body + foot

    def read(buf: bytes, header_len: int = 60):
        return S.read_footer(lambda o, n: buf[o:o + n], len(buf), header_len)

    got = read(seg)
    assert got.body_end == 100 and got.meta == meta and got.chain == b"\x22" * 32
    assert read(seg, 150) is None                     # (the footer would begin in the header)
    assert read(seg[:-2]) is None
    bad = bytearray(seg)
    bad[105] ^= 1
    assert read(bytes(bad)) is None                   # (its checksum)

    def wrapped(payload: bytes) -> bytes:
        return body + payload + S.TRAILER.pack(bytes(32), bytes(32), len(payload),
                                               zlib.crc32(payload), S.FOOT_MAGIC)

    assert read(wrapped(b"not zlib at all")) is None
    assert read(wrapped(zlib.compress(b"[1, 2, 3]"))) is None        # (no object)
    assert read(wrapped(zlib.compress(b"\xff\xfe{}"))) is None         # (no UTF-8)
    assert read(wrapped(zlib.compress(b"{\"a\": "))) is None           # (no JSON)
    assert read(wrapped(zlib.compress(b"{}"))).meta == {}
    # the block index
    assert S.footer_blocks(meta) == [S.BlockRef(60, 10, 20, BASE, BASE, 0, 1, 2)]
    assert S.footer_blocks({}) == []
    for blocks in ({"a": 1}, [[1, 2]], [[60, 10, 20, BASE, BASE, 0, 1, True]],
                   [[-1, 10, 20, 0, 0, 0, 1, 2]], [[60, S.RAW_MAX + 1, 20, 0, 0, 0, 1, 2]],
                   [[60, 10, -20, 0, 0, 0, 1, 2]], [[60, 10, 20, 0, 0, 0, S.NO_MAX, 2]],
                   [[60, 10, 20, 0, 0, 0, 1, -2]], [["60", 10, 20, 0, 0, 0, 1, 2]]):
        refused(S.footer_blocks, {"blocks": blocks}, has="block index is damaged")
    # the session index: every way it is none
    good = S.encode_session_index(S.session_index({3: [5, 9], 7: [-1, 6], 9: [8, -1]}), 5)
    ix = S.decode_session_index(good, 5, 10)
    assert (list(ix.sids), list(ix.opens), list(ix.closes)) == ([3, 7, 9], [5, -1, 8],
                                                                 [9, 6, -1])
    assert ix.find(7) == (-1, 6) and ix.find(8) is None
    empty = S.decode_session_index({"sid": [], "o": [], "c": []}, 1, 1)
    assert len(empty.sids) == 0
    for sx in ([], {"sid": [1], "o": [0]}, {"sid": [1, 2], "o": [0], "c": [0]},
               {"sid": [0], "o": [0], "c": [None]},              # (a step that is no step)
               {"sid": ["1"], "o": [0], "c": [None]},            # (text)
               {"sid": [1.5], "o": [0], "c": [None]},
               {"sid": [1 << 64], "o": [0], "c": [None]},        # (past 64 bits)
               {"sid": [1 << 32], "o": [0], "c": [None]},        # (no u32)
               {"sid": [1], "o": [-1], "c": [None]},             # (before the segment)
               {"sid": [1], "o": [0], "c": [50]},                # (after it)
               {"sid": [1], "o": [None], "c": [None]}):          # (neither open nor close)
        refused(S.decode_session_index, sx, 5, 10, has="session index is damaged")
    # a footer's sessions: "sx" (none without its record numbers), or "sessions" as an
    # earlier build wrote them
    assert S.footer_sessions({"sx": good}) is None
    assert S.footer_sessions({"sx": {"sid": "x"}, "first_no": 5, "next_no": 10}) is None
    assert list(S.footer_sessions({"sx": good, "first_no": 5, "next_no": 10}).sids) == [3, 7, 9]
    assert S.footer_sessions({"sessions": {"1": {}}}) is None
    assert S.footer_sessions({"sessions": [{"sid": 0}]}) is None
    assert S.footer_sessions({"sessions": [{"sid": "2"}]}) is None
    old = S.footer_sessions({"sessions": [{"sid": 2, "open": {"no": 4}},
                                          {"sid": 5, "close": {"no": 9}}]})
    assert (list(old.sids), list(old.opens), list(old.closes)) == ([2, 5], [4, -1], [-1, 9])
    assert len(S.footer_sessions({}).sids) == 0
    print("footers: a length into the header, checksums, no zlib / no object / no UTF-8, "
          "every damaged block or session index, an earlier build's sessions  OK")


# ---------------------------------------------------------------------------- manifest
def test_manifest():
    good = {"anchor": "00" * 32, "anchor_seq": 3, "key": KEY, "label": "x", "kind": "mapping"}
    assert S.parse_manifest(json.dumps(good).encode())["anchor_seq"] == 3
    assert S.parse_manifest(b"[1]") is None
    assert S.parse_manifest(b"\xff") is None
    assert S.parse_manifest(b"{") is None
    assert S.parse_manifest(json.dumps({**good, "anchor": "zz" * 32}).encode()) is None
    assert S.parse_manifest(json.dumps({**good, "anchor": "00" * 31}).encode()) is None
    assert S.parse_manifest(json.dumps({**good, "anchor_seq": 0}).encode()) is None
    assert S.parse_manifest(json.dumps({**good, "anchor_seq": "3"}).encode()) is None
    doc = S.parse_manifest(json.dumps({**good, "key": 5, "label": [], "kind": None,
                                       "deleted": "yes", "created_ns": "now",
                                       "dropped": [{"seq": 1}, 7, "x"]}).encode())
    assert "key" not in doc and "label" not in doc and "kind" not in doc
    assert doc["deleted"] is False and "created_ns" not in doc
    assert doc["dropped"] == [{"seq": 1}]
    assert S.parse_manifest(json.dumps({**good, "dropped": "x"}).encode())["dropped"] == []
    assert S.parse_manifest(json.dumps({**good, "created_ns": 5}).encode())["created_ns"] == 5
    d = tmpdir()
    try:
        S.write_manifest(d, good)
        assert S.read_manifest(d)["key"] == KEY
        # a rename that fails: the manifest stays as it was, no temporary file is left
        os.replace(os.path.join(d, S.MANIFEST), os.path.join(d, "kept.json"))
        os.makedirs(os.path.join(d, S.MANIFEST, "in-use"))
        try:
            S.write_manifest(d, {**good, "anchor_seq": 9})
            raise AssertionError("a manifest written over a folder")
        except OSError:
            pass
        assert sorted(os.listdir(d)) == ["kept.json", S.MANIFEST], os.listdir(d)
        assert S.read_manifest(d) is None
        assert S.read_manifest(os.path.join(d, "nowhere")) is None
        assert S.list_segments(os.path.join(d, "nowhere")) == []
    finally:
        shutil.rmtree(d, ignore_errors=True)
    # while_busy: a sharing violation is tried again on Windows only
    calls = []

    def busy_once():
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError(13, "in use")
        return "done"

    if sys.platform == "win32":
        assert S.while_busy(busy_once) == "done" and len(calls) == 2
    else:
        try:
            S.while_busy(busy_once)
            raise AssertionError("a PermissionError was tried again off Windows")
        except PermissionError:
            assert len(calls) == 1
    print("manifest: refused when no object / no hex anchor / no number, wrong types left out; "
          "a failed rename leaves no temporary file; while_busy only on Windows  OK")


# ---------------------------------------------------------------------------- whole files
def _history(folder: str, rng: random.Random, n: int = 150) -> None:
    st = Small(folder, KEY, limit=10**8, segment_bytes=4096)
    try:
        sid = st.open_session("raw", "10.0.0.1:1", "ali", "operator")
        for i in range(n):
            st.from_device(b"line %03d " % i + rng.randbytes(40))
            if i % 10 == 0:
                st.to_device(sid, b"cmd %d" % i)
    finally:
        assert st.close(30)


def test_flips_in_a_closed_history():
    d = tmpdir()
    try:
        f = os.path.join(d, "orig")
        _history(f, random.Random(5))
        segs = S.list_segments(f)
        assert len(segs) >= 3, segs
        assert verify_path(f)["ok"]
        rows = set(as_rows(all_events(f)))
        files = {}
        for seq, p in segs:
            with open(p, "rb") as fh:
                files[seq] = fh.read()
        body_end = {}
        for seq, data in files.items():
            head = S.parse_header(data)
            body_end[seq] = S.read_footer(lambda o, n, data=data: data[o:o + n], len(data),
                                          head.length).body_end
        w = os.path.join(d, "work")
        shutil.copytree(f, w)
        newest = segs[-1][0]
        for it in range(100):
            seed = 500 + it
            rng = random.Random(seed)
            seq = rng.choice(list(files))
            data = bytearray(files[seq])
            at = rng.randrange(len(data))
            data[at] ^= 1 << rng.randrange(8)
            path = os.path.join(w, S.segment_name(seq))
            with open(path, "wb") as fh:
                fh.write(data)
            try:
                v = verify_path(w)
                if seq == newest and at >= body_end[seq]:
                    # (the newest segment's footer: read as one being written, a tail)
                    assert v["ok"] or v["broken_at"] == seq, v
                    if v["ok"]:
                        assert v["tail"]["seq"] == seq and v["warning"], v
                else:
                    assert not v["ok"] and v["broken_at"] == seq, v
                evs = all_events(w)
                got = as_rows(evs)
                # (a block that can't be read is one GAP "damaged" event in its place)
                for e, row in zip(evs, got, strict=True):
                    if row not in rows:
                        assert e.type == R.GAP and e.attrs["why"] == "damaged" and \
                            e.attrs["seq"] == seq and e.attrs["records"] > 0, e
                nos = [r[0] for r in got]
                assert nos == sorted(set(nos)), "record numbers repeat or go back"
            except AssertionError:
                print(f"seed {seed}: segment {seq}, byte {at} of {len(data)}")
                raise
            with open(path, "wb") as fh:
                fh.write(files[seq])
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("fuzz (100 seeded bit flips in a closed history): verify says broken at that "
          "segment (the newest one's footer: a tail), no reader hands out a record that was "
          "not written  OK")


def test_store_starts_on_damage():
    d = tmpdir()
    try:
        f = os.path.join(d, "orig")
        rng = random.Random(8)
        st = Small(f, KEY, limit=10**8, segment_bytes=64 * 1024)
        sid = st.open_session("raw", "10.0.0.1:1", "ali", "operator")
        for i in range(60):
            st.from_device(b"line %03d " % i + rng.randbytes(30))
        st.flush().result(60)
        crashed = os.path.join(d, "crashed")
        shutil.copytree(f, crashed)   # (no footer: what a crash leaves)
        assert st.close(30)
        before = set(as_rows(all_events(crashed)))
        (seq, path), = S.list_segments(crashed)
        with open(path, "rb") as fh:
            orig = fh.read()
        hlen = S.parse_header(orig).length
        for it in range(25):
            seed = 700 + it
            r = random.Random(seed)
            w = os.path.join(d, f"w{it}")
            shutil.copytree(crashed, w)
            data = bytearray(orig)
            kind = r.randrange(3)
            at = r.randrange(hlen, len(data))
            if kind == 0:
                for _ in range(r.randrange(1, 4)):
                    data[r.randrange(hlen, len(data))] ^= 1 << r.randrange(8)
            elif kind == 1:
                del data[at:]
            else:
                data[at:at] = r.randbytes(r.randrange(1, 50))
            with open(os.path.join(w, S.segment_name(seq)), "wb") as fh:
                fh.write(data)
            try:
                logs: list = []
                st2 = Small(w, KEY, limit=10**8, segment_bytes=64 * 1024, log=logs.append)
                st2.from_device(b"after the restart")
                assert st2.close(30)
                evs = all_events(w)
                rows = as_rows(evs)
                nos = [x[0] for x in rows]
                assert nos == sorted(set(nos)), f"seed {seed}: record numbers repeat"
                old = [x for x in rows if x[2] in (R.FROM_DEVICE, R.TO_DEVICE)
                       and x[4] != b"after the restart"]
                assert set(old) <= before, f"seed {seed}: a record that was never written"
                assert [e.data for e in evs if e.type == R.FROM_DEVICE][-1] == \
                    b"after the restart", f"seed {seed}"
                closes = [e for e in evs if e.type == R.SESSION_CLOSE and e.sid == sid]
                if any(e.type == R.SESSION_OPEN and e.sid == sid for e in evs):
                    # (unless the damage took the block with its opening)
                    assert [e.attrs["reason"] for e in closes] == ["unclean-stop"], seed
                assert any(e.type == R.MARK and e.attrs.get("why") == "unclean-stop"
                           for e in evs), f"seed {seed}"
                v = verify_path(w)
                assert v["ok"] or v["broken_at"] == seq, (seed, v)
            finally:
                shutil.rmtree(w, ignore_errors=True)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("fuzz (25 seeded damages of the segment a crash left): the store starts, numbers go "
          "on, sessions are closed unclean-stop, nothing read back was never written  OK")


def test_damaged_length_in_the_open_segment():
    """A block of the segment a crash left whose length field now points past the end of
    the file, with whole blocks after it: damage, not a torn tail - verify says broken, and
    the next start keeps every whole block after it (closing that segment as it is)."""
    d = tmpdir()
    try:
        f = os.path.join(d, "orig")
        st = Small(f, KEY, limit=10**8)
        for i in range(20):
            st.from_device(b"line %03d " % i + b"x" * 600)
        st.flush().result(60)
        crashed = os.path.join(d, "crashed")
        shutil.copytree(f, crashed)   # (no footer: what a crash leaves)
        assert st.close(30)
        (seq, path), = S.list_segments(crashed)
        with open(path, "rb") as fh:
            data = bytearray(fh.read())
        found, _end, _why = S.scan_blocks(bytes(data), 0, S.parse_header(bytes(data)).length)
        assert len(found) >= 6, found
        bad = found[3]
        lost = {payload for rtype, _ts, _sid, payload in S.block_records(bytes(data), bad.offset,
                                                                         bad)
                if rtype == R.FROM_DEVICE}
        struct.pack_into("<I", data, bad.offset + 8, len(data))   # (comp_len: past the end)
        with open(path, "wb") as fh:
            fh.write(data)
        blocks, end, damaged, why = S.scan_resync(bytes(data), S.parse_header(bytes(data)).length)
        assert [b.offset for b in blocks] == [b.offset for b in found if b is not bad], blocks
        assert damaged == [(bad.offset, found[4].offset - bad.offset)] and end == len(data) \
            and why == "", (damaged, end, why)
        v = verify_path(crashed)
        assert not v["ok"] and v["broken_at"] == seq and "wrong length" in v["problem"], v
        logs: list = []
        Small(crashed, KEY, limit=10**8, log=logs.append).close(30)
        evs = all_events(crashed)
        kept = [e.data for e in evs if e.type == R.FROM_DEVICE]
        assert lost and len(kept) == 20 - len(lost) and not set(kept) & lost, \
            (len(kept), len(lost))
        assert kept[-1] == b"line 019 " + b"x" * 600, kept[-1][:10]
        gap = [e.attrs for e in evs if e.type == R.GAP and e.attrs.get("why") == "damaged"]
        assert gap and gap[0]["seq"] == seq and gap[0]["at"] == [bad.offset], gap
        assert not any(e.type == R.GAP and e.attrs.get("why") == "torn-tail" for e in evs)
        assert any("damaged place" in m for m in logs), logs
        assert verify_path(crashed)["broken_at"] == seq   # (the damage stays for verify)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a damaged block length in the segment a crash left: damage (verify broken), the "
          "whole blocks after it kept at the next start  OK")


def _forged(first_no: int, text: bytes = b"FORGED RECORD") -> bytes:
    """A whole block (checksum right) of one FROM_DEVICE record, as a device or a network
    client can send it through a line: stored as it came where the traffic around it does
    not compress."""
    raw = R.block_start(1_000_000_000)
    R.put_record(raw, R.FROM_DEVICE, 0, 0, text)
    return S.build_block(bytes(raw), 1_000_000_000, 1_000_000_000, 1, first_no, 1)


class _StoredZlib:
    """zlib, with compress() keeping the bytes as they came (deflate's stored blocks, level
    0): what zlib's level 1 does with bytes that don't compress, and zlib-ng's does not
    (Python 3.15's Windows build: it codes them all the same, so no device's bytes stand
    in a segment as they came there)."""

    def __getattr__(self, name: str):
        return getattr(zlib, name)

    @staticmethod
    def compress(data, level: int = -1) -> bytes:
        return zlib.compress(data, 0)


def _zlib_keeps_as_it_came() -> bool:
    probe = _forged(1)
    return probe in zlib.compress(os.urandom(8000) + probe + os.urandom(8000), 1)


def _crash_with(f: str, crashed: str, middle, after: int = 0) -> tuple[bytes, str]:
    """A history whose second block holds random bytes, a forged block (middle(next_no):
    its bytes) and random bytes, then `after` blocks of one record each; copied while it
    is written (no footer: what a crash leaves). (the forged bytes, the copy's segment)
    With a zlib that codes bytes which don't compress (zlib-ng), its blocks are written
    as zlib writes them (_StoredZlib)."""
    keeps = _zlib_keeps_as_it_came()
    if not keeps:
        S.zlib = _StoredZlib()  # type: ignore[assignment]
    try:
        st = HistoryStore(f, KEY, limit=10**8)
        # (no clock watch: a step of the machine's wall clock - a time sync - would end the
        # block and write a CLOCK record in one of its own, and the blocks would not be the
        # ones these tests make)
        st._look_at_clock = lambda: None  # type: ignore[method-assign]
        st.from_device(b"before")
        st.flush().result(60)
        (_seq, path), = S.list_segments(f)
        with open(path, "rb") as fh:
            data = fh.read()
        done, _end, _why = S.scan_blocks(data, 0, S.parse_header(data).length)
        forged = middle(done[-1].first_no + done[-1].nrec)
        st.from_device(os.urandom(8000) + forged + os.urandom(8000))
        st.flush().result(60)
        for i in range(after):
            st.from_device(b"after %d" % i)
            st.flush().result(60)
        shutil.copytree(f, crashed)
        assert st.close(30)
    finally:
        S.zlib = zlib
    (_seq, path), = S.list_segments(crashed)
    return forged, path


def test_forged_block_in_a_torn_tail():
    """A crash that cuts the block being written right after bytes that make a whole block
    (sent by a device or a client): a torn tail, cut off - never a block of the line (its
    record, its numbers), whatever numbers it has, also the very ones that go on from the
    block it is in."""
    d = tmpdir()
    try:
        for name, numbers in (("next", lambda nxt: nxt + 1), ("last", lambda nxt: S.NO_MAX - 1)):
            f, crashed = os.path.join(d, name), os.path.join(d, name + "-crashed")
            forged, path = _crash_with(f, crashed, lambda nxt: _forged(numbers(nxt)))
            with open(path, "rb") as fh:
                data = fh.read()
            head = S.parse_header(data)
            blocks, _end, _why = S.scan_blocks(data, 0, head.length)
            last = blocks[-1]
            at = data.find(forged, last.offset)
            assert at > last.offset, ("the forged bytes are stored as they came, in the last "
                                      "block", name, data.find(forged), len(data),
                                      [(b.offset, b.end, b.first_no, b.nrec) for b in blocks])
            if name == "next":   # (its numbers go on from the block it is in)
                assert S.check_block(forged, 0, 0)[0].first_no == last.first_no + last.nrec
            cut = at + len(forged) + 100   # (a power cut as the block was written)
            assert cut < last.offset + S.BLOCK_HEAD_LEN + last.comp_len
            with open(path, "wb") as fh:
                fh.write(data[:cut])
            got, end, damaged, why = S.scan_resync(data[:cut], head.length)
            assert got == blocks[:-1] and end == last.offset and damaged == [] and why == "", \
                (name, got, end, damaged, why)
            v = verify_path(crashed)
            assert v["ok"] and v["problem"] == "", (name, v)
            st = HistoryStore(crashed, KEY, limit=10**8)
            st.from_device(b"after the restart")
            assert st.close(30)
            evs = all_events(crashed)
            data_read = [bytes(e.payload) for e in evs if e.type == R.FROM_DEVICE]
            assert not any(b"FORGED" in x for x in data_read), name
            assert data_read == [b"before", b"after the restart"], (name, data_read)
            gaps = [e.attrs.get("why") for e in evs if e.type == R.GAP]
            assert gaps == ["torn-tail"], (name, gaps)
            assert verify_path(crashed)["ok"], name
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a forged block in the bytes of a torn tail: cut off with the tail (its record never "
          "the line's, its numbers never taken), whatever numbers it has  OK")


def test_forged_block_after_damage():
    """Damage in a block whose bytes hold a forged whole block: the blocks after it go on
    from the first whole block whose record numbers go on from the ones before the damage -
    a forged one with numbers no damaged bytes could hold is passed over (its record never
    the line's, its numbers never the next ones: the store writes on after the restart)."""
    d = tmpdir()
    try:
        f, crashed = os.path.join(d, "orig"), os.path.join(d, "crashed")
        forged, path = _crash_with(f, crashed, lambda nxt: _forged(S.NO_MAX - 1), after=2)
        with open(path, "rb") as fh:
            data = bytearray(fh.read())
        head = S.parse_header(bytes(data))
        blocks, _end, _why = S.scan_blocks(bytes(data), 0, head.length)
        holder = next(b for b in blocks if b.offset < data.find(forged) < b.end)
        data[holder.offset + S.BLOCK_HEAD_LEN + 10] ^= 0x40   # (in the random bytes before it)
        with open(path, "wb") as fh:
            fh.write(data)
        got, end, damaged, why = S.scan_resync(bytes(data), head.length)
        assert got == [b for b in blocks if b is not holder] and end == len(data) and \
            damaged == [(holder.offset, holder.end - holder.offset)] and why == "", \
            (got, damaged, why)
        st = HistoryStore(crashed, KEY, limit=10**8)
        st.from_device(b"after the restart")
        assert st.close(30)
        evs = all_events(crashed)
        data_read = [bytes(e.payload) for e in evs if e.type == R.FROM_DEVICE]
        assert data_read == [b"before", b"after 0", b"after 1", b"after the restart"], data_read
        # (an unclean stop skips NO_MARGIN numbers: no more)
        assert max(e.no for e in evs) < 1000 + HistoryStore.NO_MARGIN, \
            "a forged record number was taken"
        assert [e.attrs.get("why") for e in evs if e.type == R.GAP] == ["damaged"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("damage in a block holding a forged block: the forged one passed over, the blocks "
          "after the damage kept, the numbers go on as they were  OK")


def main() -> None:
    started = time.monotonic()
    test_header_refusals()
    test_block_refusals()
    test_block_fuzz()
    test_record_refusals()
    test_footer_refusals()
    test_manifest()
    test_flips_in_a_closed_history()
    test_store_starts_on_damage()
    test_damaged_length_in_the_open_segment()
    test_forged_block_in_a_torn_tail()
    test_forged_block_after_damage()
    print(f"\nPASS: the traffic history's file format where it is damaged "
          f"({time.monotonic() - started:.1f} s)")


if __name__ == "__main__":
    main()
