"""The traffic history's storage engine (ser2netweb/history/: records, store, reader, CLI).

Checked, on files in a temporary folder (no sockets, no event loop):
  * every record type goes in through the store's API and comes back from the reader with
    its fields (META merged into its record, CAN ids with their flags, CAN_TX results);
    the block encoding (format 2: base time, zigzag deltas; CAN frames in columns) round
    trips at the varint edges and refuses a cut-off block; a remote request keeps the
    length it asks for (in columns, alone, sent), one written without it reads as 0;
    format 1 segments are still read, verified and closed;
  * the writer is not woken for every record (COALESCE_S), only for jobs at once;
    data_batch() takes a capture point's records in one item (META, PAIR, across blocks;
    what the budget has no room for is a GAP); the pool starts one writer, adds writers
    while they fall behind (a backlog in memory) and none is free, and lets the extra ones
    go when idle;
  * time ranges and every filter (session with its device-side records, direction, types,
    text, hex, CAN id/mask) across many segments give what a plain filter of all events
    gives; cursors page through the events both ways without loss or repetition and stay
    the same while new records come in; a search that finds little stops at its time
    budget with a cursor to go on from;
  * sessions: the list with a time window and paging; a session still open after the
    segments with its opening were dropped comes from the next SNAPSHOT;
  * the limit: the oldest segments go first (the segments always fit), a MARK says so,
    manifest.json's anchor moves, verify still says verified; clear() deletes everything
    and goes on (MARK and LINE_EVENT by the user, session ids and the chain go on);
  * tampering: a byte changed in a middle segment, a middle or the oldest segment removed,
    a segment renamed, one from another line put in, the anchor edited: verify (and the
    CLI's exit status) says broken at that segment;
  * a crash: the newest segment without a footer and a torn block at its end is cut back
    at the next start, a GAP record says how many bytes went, the sessions it left open
    are closed "unclean-stop", and verify is fine; restarts go on with the session ids,
    the record numbers and the chain (a small newest segment is written on, a larger one
    is followed by a new one);
  * a step of the wall clock writes a CLOCK record; one back in time, inside a block and
    across segments, hides no record from a time range (blocks keep their smallest and
    largest time);
  * the writer pool: a few threads for any number of lines; one memory budget for all
    lines with a share per line: what does not fit is counted per line and a GAP record
    of that line says how much (session records and line events are never dropped);
  * the free-space floor: the oldest segments of all lines are deleted (each live line
    keeps one, a MARK "disk-low"; a deleted line's folder may go empty, its manifest notes
    the drops) and recording goes on; only when nothing is left to delete the store pauses
    (traffic counted, who-did-what held) and goes on with a new segment and a GAP record;
  * chain heads: verify() against one finds the newest segments removed or cut (which the
    chain alone can't), says "gone" for one the limit dropped since; the CLI's --anchor;
  * Windows: a segment a reader holds open is not deleted under it (its delete is tried
    again later; the manifest leaves it out at once), and readers keep no segment open
    between reads;
  * the raw archive (.zip) of all or a time range verifies on its own and reads like the
    folder; `ser2netweb history verify` on a folder, data/history and a zip.

Run: python3 tests/history/test_history_store.py
"""
import contextlib
import hashlib
import io
import itertools
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import time
import zipfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from ser2netweb import clockwatch, storage
from ser2netweb.can.frame import CAN_EFF_FLAG, CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, Frame
from ser2netweb.history import cli as history_cli
from ser2netweb.history import pool as pool_module
from ser2netweb.history import reader as reader_module
from ser2netweb.history import records as R
from ser2netweb.history.pool import WriterPool
from ser2netweb.history.reader import (HistoryReader, anchor_text, parse_anchor, time_ordered,
                                       verify_path, write_archive)
from ser2netweb.history.segment import (ZERO_CHAIN, build_block, build_footer, build_header,
                                        chain_next, list_segments, read_manifest,
                                        segment_name, write_manifest)
from ser2netweb.history.store import HistoryStore

KEY = "m-a00000000001"


class Clock:
    """A wall clock that moves 1 ms at each reading, and the steady clock with it (a jump
    moves the wall clock only)."""

    def __init__(self, start: int = 1_800_000_000 * 10**9, tick: int = 1_000_000) -> None:
        self.start, self.tick, self.jump = start, tick, 0
        self._n = itertools.count()
        self.last = 0

    def wall(self) -> int:
        n = next(self._n)
        self.last = n
        return self.start + n * self.tick + self.jump

    def ref(self) -> int:
        return self.start + self.last * self.tick


class Small(HistoryStore):
    """Small blocks and segments, so a test makes many."""
    BLOCK_RAW_MAX = 2048
    SEGMENT_MIN = 4096
    RETRY_S = 0.1


def wait_for(pred, timeout: float = 10.0, what: str = "") -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what or pred}")
        time.sleep(0.01)


def tmpdir() -> str:
    return tempfile.mkdtemp(prefix="s2n_hist_")


def store(folder: str, cls=Small, clock: Clock | None = None, key: str = KEY,
          **kw) -> HistoryStore:
    kw.setdefault("limit", 50 * 1024 * 1024)
    kw.setdefault("segment_bytes", 8192)
    if clock is not None:
        kw.update(wall_ns=clock.wall, ref_ns=clock.ref)
    return cls(folder, key, label="PLC-1", kind="mapping", **kw)


def all_events(folder: str, **kw) -> list:
    with HistoryReader(folder) as r:
        return list(r.iter_events(types=list(R.NAMES.values()), **kw))


def plain(attrs: dict) -> dict:
    """A record's attrs without the steady-clock stamp of control records."""
    return {k: v for k, v in attrs.items() if k != "mono_ns"}


def noise(rng: random.Random, n: int) -> bytes:
    return bytes(rng.getrandbits(8) for _ in range(n))


# ---------------------------------------------------------------------------- records
def test_encoding():
    recs = [(R.TO_DEVICE, 10, 0, b""), (R.FROM_DEVICE, 10 + 127, 127, b"x" * 127),
            (R.PAIR, 10 + 128, 128, b"y" * 128), (R.GAP, 10 + 2**40, 2**33, b"z" * 300),
            (R.CAN_RX, 10 + 2**62, 5, b"\x00" * 3)]
    raw = R.encode_records(recs, 10)
    assert R.decode_records(raw, 10) == recs
    for cut in (1, 2, 5, len(raw) - 1):
        try:
            R.decode_records(raw[:cut], 10)
        except R.FormatError:
            continue
        raise AssertionError(f"a block cut at {cut} decoded")
    for n in (0, 1, 127, 128, 16383, 16384, 2**35, 2**63):
        out = bytearray()
        R.put_uvarint(out, n)
        assert R.get_uvarint(bytes(out), 0) == (n, len(out)), n
    print("records: the block encoding round trips at the varint edges, a cut block is "
          "refused  OK")


def test_format_2_blocks_and_can_columns():
    base = 1_800_000_000 * 10**9
    raw = R.block_start(base)
    recs = [(R.FROM_DEVICE, base, 0, b"x"), (R.TO_DEVICE, base - 5 * 10**9, 3, b"y" * 200),
            (R.GAP, base + 2**40, 2**32 - 1, b"{}"), (R.LINE_EVENT, base + 1, 127, b"z" * 127),
            (R.CLOCK, base - 2**50, 128, b"")]
    for rtype, ts, sid, payload in recs:
        R.put_record(raw, rtype, ts - base, sid, payload)
    assert R.decode_block(bytes(raw), 0) == recs
    assert R.first_record(bytes(raw), 0) == recs[0]
    for cut in (3, 9, len(raw) - 1):
        try:
            R.decode_block(bytes(raw[:cut]), 0)
        except R.FormatError:
            continue
        raise AssertionError(f"a format 2 block cut at {cut} decoded")
    # CAN frames in columns: classic, extended, FD, a remote request asking for 8 bytes,
    # an error frame; one far apart in time (8-byte deltas)
    frames = [Frame(1, base, 0, 0x123, 0, 2, b"\x01\x02", 0),
              Frame(2, base + 10, 0, 0x18DAF110 | CAN_EFF_FLAG, F_FD | F_BRS, 12, bytes(12), 0),
              Frame(3, base - 7, 0, 0x7DF | CAN_RTR_FLAG, 0, 8, b"", 0),
              Frame(4, base + 20, 0, CAN_ERR_FLAG | 4, 0, 8, b"\xff" * 8, 0)]
    for extra in ([], [Frame(5, base + 10**12, 0, 0x1, 0, 1, b"\x05", 0)]):
        group = frames + extra
        payload, lo, hi = R.can_batch_payload(group, base)
        assert (lo, hi) == (min(f.ts for f in group), max(f.ts for f in group))
        raw = R.block_start(base)
        R.put_record(raw, R.CAN_RX_BATCH, 0, 0, payload)
        got = [R.Event(i, ts, t, sid, p) for i, (t, ts, sid, p) in
               enumerate(R.decode_block(bytes(raw), 0))]
        assert [(e.type, e.ts, e.can_id, e.can_flags, e.data, e.can_len) for e in got] == [
            (R.CAN_RX, f.ts, f.can_id, f.flags, f.data, f.length) for f in group], got
    # what the columns can't hold: no batch (the writer writes those one by one)
    assert R.can_batch_payload([Frame(1, base, 0, 1, 0x1FF, 0, b"", 0)], base) is None
    assert R.can_batch_payload([Frame(1, base, 0, 1, 0, 3, b"\x01", 0)], base) is None
    assert R.can_batch_payload([Frame(1, base, 0, 1 | CAN_RTR_FLAG, 0, 1, b"\x01", 0)],
                               base) is None
    # a remote request on its own, sent, and one written before its length was kept
    single = R.Event(0, base, R.CAN_RX, 0, R.can_payload(0x10 | CAN_RTR_FLAG, 0, b"", 6))
    assert (single.data, single.can_len, single.to_dict()["can_len"]) == (b"", 6, 6)
    sent = R.Event(0, base, R.CAN_TX, 2, R.can_tx_payload("ok", 0x10 | CAN_RTR_FLAG, 0, b"", 4))
    assert (sent.data, sent.can_len, sent.can_result) == (b"", 4, "ok")
    old = R.Event(0, base, R.CAN_RX, 0, R.can_payload(0x10 | CAN_RTR_FLAG, 0, b"\x00")[:5])
    assert (old.data, old.can_len) == (b"", 0)
    print("format 2: base time and zigzag deltas, CAN frames in columns (a remote request "
          "keeps its length; one written without it reads as 0)  OK")


def test_format_1_still_read():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        os.makedirs(f)
        t = 1_800_000_000 * 10**9
        chain = ZERO_CHAIN
        for seq in (1, 2):   # two segments as format 1 wrote them, the newest without footer
            header = build_header(KEY, seq, t, chain, fmt=1)
            recs = [(R.SNAPSHOT, t, 0, R.json_payload({"seq": seq, "sessions": {}})),
                    (R.FROM_DEVICE, t + seq, 0, b"old %d" % seq),
                    (R.CAN_RX, t + 2 * seq, 0, R.can_payload(0x10 | CAN_RTR_FLAG, 0, b"\x00")[:5])]
            raw = R.encode_records(recs, t)
            block = build_block(raw, t, t + 2 * seq, 0, 1 + 3 * (seq - 1), 3)
            body = header + block
            with open(os.path.join(f, segment_name(seq)), "wb") as fh:
                fh.write(body)
                if seq == 1:
                    digest = hashlib.sha256(body).digest()
                    fh.write(build_footer({"blocks": [[len(header), len(block) - 52, len(raw), t,
                                                       t + 2, 0, 1, 3]], "next_no": 4,
                                           "next_sid": 1, "sessions": []}, digest,
                                          chain_next(chain, digest)))
                    chain = chain_next(chain, digest)
        write_manifest(f, {"key": KEY, "anchor": ZERO_CHAIN.hex(), "anchor_seq": 1})
        assert verify_path(f)["ok"], verify_path(f)
        evs = [e for e in all_events(f) if e.is_data]
        assert [(e.data, e.can_len) for e in evs] == [(b"old 1", 0), (b"", 0), (b"old 2", 0),
                                                      (b"", 0)], evs
        st = store(f)   # the format 1 segment is closed, the store writes format 2 after it
        st.from_device(b"new")
        st.close()
        assert verify_path(f)["ok"], verify_path(f)
        assert [e.data for e in all_events(f) if e.type == R.FROM_DEVICE] == [
            b"old 1", b"old 2", b"new"]
        assert len(list_segments(f)) == 3
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("format 1 segments are still read and verified; a store closes the newest one and "
          "goes on in format 2  OK")


def test_writer_wakes_for_traffic_now_and_then():
    class Counting(WriterPool):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.scheduled = 0

        def schedule(self, st):
            self.scheduled += 1
            super().schedule(st)

    d = tmpdir()
    pool = Counting(threads=1)
    try:
        st = store(os.path.join(d, KEY), pool=pool)
        st.flush().result(60)
        before = pool.scheduled
        for i in range(2000):
            st.from_device(b"chunk %d" % i)
        wait_for(lambda: not st._q, what="the queue taken")
        assert pool.scheduled - before <= 10, pool.scheduled - before
        st.flush().result(60)
        assert len([e for e in all_events(st.folder) if e.type == R.FROM_DEVICE]) == 2000
        st.close()
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("the writer is woken now and then for traffic (not 2000 times), at once for a "
          "job  OK")


def test_data_batch():
    d = tmpdir()
    pool = WriterPool(threads=1, budget=96 * 1024, line_max=64 * 1024)
    try:
        f = os.path.join(d, KEY)
        st = store(f, pool=pool)
        sid = st.open_session("raw")
        t = time.time_ns()
        batch = [(R.TO_DEVICE, t + i, sid, b"req %04d" % i + bytes(200), None) for i in range(40)]
        batch[3] = (R.FROM_DEVICE, t + 3, sid, b"\x01\x03\x02\x00\x07", {"unit": 1, "tid": 9})
        batch[5] = (R.PAIR, t + 5, 0, R.pair_payload("B>A", b"pong"), None)
        st.data_batch(batch)
        st.data_batch([])
        st.flush().result(60)
        evs = [e for e in all_events(f) if e.is_data]
        assert len(evs) == 40 and evs[3].meta == {"unit": 1, "tid": 9}, evs[:5]
        assert (evs[5].type, evs[5].direction, evs[5].data) == (R.PAIR, "B>A", b"pong")
        assert [e.ts for e in evs] == [t + i for i in range(40)]
        assert len({e.no for e in evs}) == 40
        # no room in the budget: the whole batch is counted, a GAP says so
        entered, gate = threading.Event(), threading.Event()
        st._job(lambda: (entered.set(), gate.wait(10)))
        assert entered.wait(10)
        big = [(R.FROM_DEVICE, t, 0, bytes(1000), None)] * 100
        st.data_batch(big)
        assert st._lost["bytes"] == 100 * 1000
        gate.set()
        st.flush().result(60)
        gaps = [plain(e.attrs) for e in all_events(f) if e.type == R.GAP]
        assert gaps == [{"why": "queue-full", "bytes": 100 * 1000}], gaps
        assert st._queued == 0 and pool.queued == 0
        st.close()
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("data_batch: a capture point's records in one item (META, PAIR, in order); no room: "
          "the batch counted for a GAP  OK")


def test_pool_grows_and_shrinks():
    d = tmpdir()
    real = pool_module.IDLE_EXIT_S, pool_module.GROW_EVERY_S
    pool_module.IDLE_EXIT_S, pool_module.GROW_EVERY_S = 0.3, 0.0
    pool = WriterPool(threads=3, min_threads=1, budget=1024 * 1024, line_max=1024 * 1024)
    stores = []
    try:
        stores = [store(os.path.join(d, f"m-p{i}"), key=f"m-p{i}", pool=pool) for i in range(4)]
        for st in stores:
            st.flush().result(60)
        wait_for(lambda: pool.running == 1, what="one writer once idle")  # (the first turns may add some)
        gate = threading.Event()
        entered = threading.Event()
        stores[0]._job(lambda: (entered.set(), gate.wait(10)))   # (the one writer is busy)
        assert entered.wait(10)
        for st in stores[1:]:   # a backlog (an eighth of the budget) while no writer is free
            for _ in range(40):
                st.from_device(bytes(2000))
            st.flush()
        wait_for(lambda: pool.running == 3, what="more writers")
        for st in stores[1:]:
            st.flush().result(60)   # (done by the new writers while the first one waits)
        gate.set()
        wait_for(lambda: pool.running == 1, timeout=10, what="the extra writers going")
        # the writer that stays waits once it has been idle for IDLE_EXIT_S, it doesn't spin
        cpu = time.process_time()
        time.sleep(1.0)
        assert time.process_time() - cpu < 0.3, time.process_time() - cpu
        stores[2].from_device(b"still written")
        stores[2].flush().result(60)
        assert [e.data for e in all_events(stores[2].folder) if e.is_data][-1] == b"still written"
    finally:
        pool_module.IDLE_EXIT_S, pool_module.GROW_EVERY_S = real
        for st in stores:
            st.close()
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("the writer pool: one writer, more while they fall behind and none is free (up to "
          "its most), back to one when idle, which waits for work without spinning  OK")


def test_every_record_type():
    d = tmpdir()
    clock = Clock()
    try:
        f = os.path.join(d, KEY)
        st = store(f, clock=clock, settings={"baud": 9600})
        a = st.open_session("raw", "10.0.0.5:51234", "bob", "operator", may_write=True)
        b = st.open_session("modbus-tcp", "10.0.0.6:502", "api:collector", "viewer")
        assert (a, b) == (1, 2)
        st.to_device(a, b"\x01\x03\x00\x00\x00\x02")
        st.to_device(b, b"\x01\x04", unit=1, tid=77)
        st.from_device(b"\x01\x03\x04\x00\x01\x00\x02")
        st.from_device(b"\x01\x04\x00", sid=b, unit=1, tid=77)
        st.pair("A>B", b"ping")
        st.pair("B>A", b"pong")
        frames = [Frame(1, clock.wall(), 0, 0x123, 0, 2, b"\x11\x22", 0),
                  Frame(2, clock.wall(), 0, 0x18DAF110 | CAN_EFF_FLAG, F_FD | F_BRS, 12,
                        bytes(range(12)), 0),
                  Frame(3, clock.wall(), 0, 0x7FF | CAN_RTR_FLAG, 0, 8, b"", 0),
                  Frame(4, clock.wall(), 0, CAN_ERR_FLAG | 0x4, 0, 8, b"\x00" * 8, 0)]
        st.can_rx(frames)
        for result in R.CAN_RESULTS:
            st.can_tx(a, Frame(0, clock.wall(), 0, 0x321, 0, 1, b"\x05", a), result)
        st.event("baud", user="bob", sid=a, baud=19200, was=9600)
        st.lost(42, "bytes", "the client's queue overflowed", sid=a)
        st.close_session(a, "client closed", bytes_in=7, bytes_out=6)
        st.flush().result(60)
        evs = all_events(f)
        names = [e.name for e in evs]
        assert names[0] == "snapshot" and evs[0].attrs["settings"] == {"baud": 9600}
        assert evs[0].attrs["line"] == KEY and evs[0].attrs["label"] == "PLC-1"
        assert "meta" not in names, names   # (merged into the record after it)
        by = {}
        for e in evs:
            by.setdefault(e.name, []).append(e)
        o = by["session_open"][0]
        assert (o.sid, plain(o.attrs)) == (a, {"kind": "raw", "peer": "10.0.0.5:51234", "user": "bob",
                                         "role": "operator", "may_write": True}), o.attrs
        td = by["to_device"]
        assert [(e.sid, e.data, e.meta, e.direction) for e in td] == [
            (a, b"\x01\x03\x00\x00\x00\x02", None, "to"), (b, b"\x01\x04", {"unit": 1, "tid": 77},
                                                            "to")]
        fd = by["from_device"]
        assert [(e.sid, e.data, e.meta) for e in fd] == [
            (0, b"\x01\x03\x04\x00\x01\x00\x02", None), (b, b"\x01\x04\x00", {"unit": 1, "tid": 77})]
        assert [(e.direction, e.data) for e in by["pair"]] == [("A>B", b"ping"), ("B>A", b"pong")]
        rx = by["can_rx"]
        assert [(e.ts, e.can_id, e.can_flags, e.data, e.can_len) for e in rx] == [
            (f.ts, f.can_id, f.flags, f.data, f.length) for f in frames]
        assert [(e.sid, e.can_result, e.can_id, e.data) for e in by["can_tx"]] == [
            (a, r, 0x321, b"\x05") for r in R.CAN_RESULTS]
        ev = by["line_event"][0]
        assert (ev.sid, plain(ev.attrs)) == (a, {"what": "baud", "user": "bob", "baud": 19200,
                                          "was": 9600})
        gap = by["gap"][0]
        assert plain(gap.attrs) == {"why": "the client's queue overflowed", "bytes": 42} and gap.sid == a
        c = by["session_close"][0]
        assert plain(c.attrs) == {"reason": "client closed", "bytes_in": 7, "bytes_out": 6}
        # the REST form: a viewer gets no traffic bytes (nor CAN ids)
        assert by["to_device"][1].to_dict(content=False) == {
            "no": td[1].no, "ts": td[1].ts, "type": "to_device", "sid": b, "dir": "to",
            "len": 2, "meta": {"unit": 1, "tid": 77}}
        assert by["can_rx"][1].to_dict()["can_id"] == 0x18DAF110 | CAN_EFF_FLAG
        assert "can_id" not in by["can_rx"][1].to_dict(content=False)
        assert by["can_tx"][2].to_dict(content=False)["result"] == "expired"
        # numbers: one per record (the META records have theirs too)
        nos = [e.no for e in evs]
        assert nos == sorted(nos) and len(set(nos)) == len(nos)
        st.close()
        # close: the session still open is closed "shutdown", then the footer
        tail = all_events(f)[-1]
        assert (tail.name, tail.sid, plain(tail.attrs)) == ("session_close", b, {"reason": "shutdown"})
        assert verify_path(f)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("every record type goes in and comes back (META merged, CAN flags and results, "
          "the viewer's form without bytes)  OK")


# ---------------------------------------------------------------------------- queries
def _filled(f: str, clock: Clock) -> tuple[HistoryStore, list[int]]:
    """A store with three sessions, traffic of every kind and CAN frames over many
    segments."""
    st = store(f, clock=clock, segment_bytes=4096)
    rng = random.Random(7)
    sids = []
    for round_ in range(30):
        sid = st.open_session("raw", f"10.0.0.{round_}:1", f"user{round_ % 3}", "operator")
        sids.append(sid)
        for i in range(8):
            st.to_device(sid, b"REQ %d " % i + noise(rng, 40))
            st.from_device(b"ANS %d " % i + noise(rng, 60))
            if i == 3:
                st.from_device(b"\x01\x03\xbe\xef" + noise(rng, 8), sid=sid, unit=1, tid=i)
        st.can_rx([Frame(i, clock.wall(), 0, (0x100 + i) | (CAN_EFF_FLAG if i % 2 else 0), 0, 4,
                         noise(rng, 4), 0) for i in range(20)])
        st.event("modem", user=f"user{round_ % 3}", sid=sid, dtr=bool(round_ % 2))
        if round_ % 5 != 4:
            st.close_session(sid, "done", bytes_in=100, bytes_out=80)
    st.flush().result(60)
    return st, sids


def test_queries_across_segments():
    d = tmpdir()
    clock = Clock()
    try:
        f = os.path.join(d, KEY)
        st, sids = _filled(f, clock)
        assert len(list_segments(f)) > 5, list_segments(f)
        every = all_events(f)
        plain = [e for e in every if e.type != R.SNAPSHOT]
        r = HistoryReader(f)
        lo, hi = every[len(every) // 3].ts, every[2 * len(every) // 3].ts

        def same(got, want, what):
            assert [e.no for e in got] == [e.no for e in want], \
                (what, len(got), len(want))

        same(list(r.iter_events()), plain, "no filter")
        same(list(r.iter_events(lo, hi)), [e for e in plain if lo <= e.ts <= hi], "range")
        same(list(r.iter_events(lo, hi, order="desc")),
             list(reversed([e for e in plain if lo <= e.ts <= hi])), "range desc")
        s = sids[7]
        rows = r.session_table()[s]
        want = [e for e in plain if e.sid == s or (
            e.sid == 0 and e.type in (R.FROM_DEVICE, R.CAN_RX, R.LINE_EVENT, R.GAP, R.CLOCK,
                                      R.MARK) and rows["open_no"] <= e.no <= rows["close_no"])]
        same(list(r.iter_events(session=s)), want, "session")
        assert any(e.sid == 0 for e in want) and any(e.sid == s for e in want)
        same(list(r.iter_events(direction="to")),
             [e for e in plain if not e.is_data or e.direction == "to"], "direction")
        same(list(r.iter_events(types=["line_event", "session_open"])),
             [e for e in plain if e.type in (R.LINE_EVENT, R.SESSION_OPEN)], "types")
        same(list(r.iter_events(text="req 3")),
             [e for e in plain if b"req 3" in (e.data if e.is_data else e.payload).lower()],
             "text")
        same(list(r.iter_events(text="user2")),
             [e for e in plain if b"user2" in (e.data if e.is_data else e.payload).lower()],
             "text in a JSON record")
        same(list(r.iter_events(hex="01 03 be ef")),
             [e for e in plain if e.is_data and b"\x01\x03\xbe\xef" in e.data], "hex")
        assert len(list(r.iter_events(hex="01 03 be ef"))) == 30
        same(list(r.iter_events(can_id=0x103 | CAN_EFF_FLAG)),
             [e for e in plain if e.can_id == 0x103 | CAN_EFF_FLAG], "can id")
        same(list(r.iter_events(can_id=0x100, can_mask=0x7F0)),
             [e for e in plain if e.can_id is not None and e.can_id & 0x7F0 == 0x100], "mask")
        same(list(r.iter_events(lo, hi, session=s, direction="from", text="ans")),
             [e for e in want if lo <= e.ts <= hi and e.is_data and e.direction == "from"
              and b"ans" in e.data.lower()], "together")
        for bad in ({"direction": "up"}, {"types": ["nope"]}, {"hex": "zz"}):
            try:
                list(r.iter_events(**bad))
            except ValueError:
                continue
            raise AssertionError(f"{bad} accepted")
        st.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("time ranges and every filter across segments: what a plain filter of all events "
          "gives  OK")


def test_cursor_paging():
    d = tmpdir()
    clock = Clock()
    try:
        f = os.path.join(d, KEY)
        st, _sids = _filled(f, clock)
        r = HistoryReader(f)
        plain = [e.no for e in r.iter_events()]
        for order in ("asc", "desc"):
            got, cursor = [], None
            while True:
                page = r.events(cursor=cursor, limit=97, order=order)
                got += [e.no for e in page["events"]]
                cursor = page["next"]
                if cursor is None:
                    assert page["complete"]
                    break
            assert got == (plain if order == "asc" else plain[::-1]), order
        first = r.events(limit=50)
        nxt = r.events(cursor=first["next"], limit=50)
        # new records come in: the same cursor gives the same page
        for i in range(200):
            st.to_device(1, b"later %d" % i)
        st.flush().result(60)
        again = r.events(cursor=first["next"], limit=50)
        assert [e.no for e in again["events"]] == [e.no for e in nxt["events"]]
        older = r.events(cursor=str(plain[100]), limit=10, order="desc")
        assert [e.no for e in older["events"]] == plain[90:100][::-1]
        # a tail: asc after the last record seen gives the new ones only
        tail = r.events(cursor=str(plain[-1]), limit=1000)
        assert [e.data for e in tail["events"]] == [b"later %d" % i for i in range(200)]
        assert tail["last"] == tail["events"][-1].no
        # a search that finds little stops at its budget, with a cursor to go on from
        # (a budget already spent: the first block is still read, then it stops; no clock
        # resolution matters, Windows reads time.monotonic() in 16 ms steps)
        cut = r.events(hex="ffeeddccbbaa", budget_s=-1.0)
        assert not cut["complete"] and cut["events"] == [] and cut["next"] is not None
        rest = r.events(hex="ffeeddccbbaa", cursor=cut["next"])
        assert rest["complete"] and rest["next"] is None
        st.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("cursors: pages both ways without loss or repetition, the same while new records "
          "come in; a tail; a search stops at its time budget with a cursor  OK")


def test_sessions():
    d = tmpdir()
    clock = Clock()
    try:
        f = os.path.join(d, KEY)
        st = store(f, clock=clock, limit=60 * 1024)
        keep = st.open_session("telnet", "10.1.1.1:23", "alice", "admin", tls_subject="CN=x")
        opened_at = clock.ref()
        times = []
        for i in range(25):
            s = st.open_session("raw", f"10.0.0.{i}:9", "", "")
            times.append(clock.ref())
            st.to_device(s, b"%d" % i)
            st.close_session(s, "done", bytes_in=1, bytes_out=i)
        st.flush().result(60)
        r = HistoryReader(f)
        pages, cursor = [], None
        while True:
            page = r.sessions(cursor=cursor, limit=10)
            pages.append([s["sid"] for s in page["sessions"]])
            cursor = page["next"]
            if cursor is None:
                break
        assert pages == [list(range(26, 16, -1)), list(range(16, 6, -1)), list(range(6, 0, -1))]
        one = r.session_table()[5]
        assert (one["kind"], one["peer"], one["reason"], one["bytes_out"], one["open"]) == \
            ("raw", "10.0.0.3:9", "done", 3, False) and one["closed"] >= one["opened"]
        mid = r.sessions(from_ns=times[10] + 1, to_ns=times[12] - 1)
        assert [s["sid"] for s in mid["sessions"]] == [13, 12, 1], mid
        # the same as a stream (an export): each once it ended, the open ones last
        streamed = list(r.iter_sessions())
        assert [s["sid"] for s in streamed] == list(range(2, 27)) + [1], streamed
        assert {s["sid"]: s for s in streamed} == r.session_table()
        assert [s["sid"] for s in r.iter_sessions(times[10] + 1, times[12] - 1)] == [12, 13, 1]
        stop = threading.Event()
        stop.set()
        try:
            list(r.iter_sessions(cancel=stop))
        except reader_module.Cancelled:
            pass
        else:
            raise AssertionError("a cancelled session list went on")
        # the opening of session 1 is dropped by the limit; it is still open: from SNAPSHOT
        rng = random.Random(1)
        for _ in range(60):
            st.from_device(noise(rng, 1500))
        st.flush().result(60)
        wait_for(lambda: read_manifest(f)["anchor_seq"] > 1, what="a drop")
        t = r.session_table()
        assert 2 not in t, sorted(t)
        assert {s["sid"]: s for s in r.iter_sessions()} == t
        assert t[keep]["open"] and t[keep]["open_no"] is None and t[keep]["user"] == "alice" \
            and t[keep]["opened"] is not None and t[keep]["tls_subject"] == "CN=x", t[keep]
        assert opened_at - 10**9 < t[keep]["opened"] <= opened_at + 10**9
        st.close()
        t = HistoryReader(f).session_table()
        assert not t[keep]["open"] and t[keep]["reason"] == "shutdown"
        assert {s["sid"]: s for s in HistoryReader(f).iter_sessions()} == t
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("sessions: newest first in pages, a time window, as a stream (cancelled too); one "
          "whose opening was dropped comes from the next SNAPSHOT  OK")


# ---------------------------------------------------------------------------- limit
def _segment_bytes(f: str) -> int:
    return sum(os.path.getsize(p) for _s, p in list_segments(f))


def test_limit_and_clear():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        limit = 64 * 1024
        st = store(f, limit=limit)
        rng = random.Random(3)
        sid = st.open_session("raw", "1.2.3.4:5", "", "")
        for i in range(120):
            st.to_device(sid, noise(rng, 1000))
            if i % 10 == 0:
                st.flush().result(60)
                assert _segment_bytes(f) <= limit, (i, _segment_bytes(f))
        st.flush().result(60)
        man = read_manifest(f)
        segs = list_segments(f)
        assert man["anchor_seq"] > 1 and segs[0][0] == man["anchor_seq"], (man, segs)
        assert _segment_bytes(f) <= limit
        marks = [e for e in all_events(f) if e.type == R.MARK]
        assert marks and all(m.attrs["why"] == "limit" for m in marks)
        assert marks[-1].attrs["anchor_seq"] == man["anchor_seq"]
        dropped = [s for m in marks for s in m.attrs["dropped"]]
        assert dropped == list(range(dropped[0], man["anchor_seq"])), dropped  # (the MARKs kept)
        v = verify_path(f)
        assert v["ok"] and v["first_seq"] == man["anchor_seq"], v
        u = st.usage()
        assert u["used"] <= limit + 1024 and u["limit"] == limit and u["oldest"] is not None
        assert u["used"] == _segment_bytes(f), (u["used"], _segment_bytes(f))
        # lowered: down to what fits now, a LINE_EVENT by the user, verified
        st.set_limit(20 * 1024, user="admin").result(60)
        st.flush().result(60)
        assert _segment_bytes(f) <= 20 * 1024
        evs = all_events(f)
        assert any(e.type == R.LINE_EVENT and plain(e.attrs) == {
            "what": "history-limit", "user": "admin", "limit": 20 * 1024, "was": limit}
            for e in evs)
        assert any(e.type == R.MARK and e.attrs["user"] == "admin" for e in evs)
        assert verify_path(f)["ok"]
        last_no = evs[-1].no
        # clear: everything recorded goes, the ids, numbers and chain go on
        st.clear(user="admin").result(60)
        evs = all_events(f)
        assert [e.name for e in evs[:3]] == ["snapshot", "mark", "line_event"], \
            [e.name for e in evs]
        assert evs[1].attrs["why"] == "cleared" and evs[1].attrs["user"] == "admin"
        assert plain(evs[2].attrs) == {"what": "history-cleared", "user": "admin"}
        assert evs[0].no > last_no and evs[0].attrs["sessions"] == {
            str(sid): {"ts": evs[0].attrs["sessions"][str(sid)]["ts"], "kind": "raw",
                       "peer": "1.2.3.4:5", "user": "", "role": ""}}
        assert len(list_segments(f)) == 1 and verify_path(f)["ok"]
        assert st.open_session("raw") == sid + 1
        st.close()
        assert verify_path(f)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the limit: the oldest segments go (always within it), MARK, the anchor moves, "
          "verified; lowered by a user; clear() goes on with the ids and the chain  OK")


# ---------------------------------------------------------------------------- tampering
def _closed_history(d: str) -> str:
    f = os.path.join(d, KEY)
    st = store(f)
    rng = random.Random(5)
    for _ in range(80):
        st.from_device(noise(rng, 600))
    st.close()
    assert len(list_segments(f)) >= 6
    return f


def _cli(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = history_cli.main(list(args))
    return rc, out.getvalue()


def test_tampering():
    d = tmpdir()
    try:
        f = _closed_history(d)
        assert verify_path(f)["ok"]
        rc, text = _cli("verify", f)
        assert rc == 0 and "verified, segments 1 to" in text, text
        segs = list_segments(f)
        seq, path = segs[3]

        def broken(what):
            v = verify_path(f)
            assert not v["ok"] and v["status"] == "broken", (what, v)
            return v

        # one byte of a middle segment's data
        with open(path, "rb") as fh:
            original = fh.read()
        changed = bytearray(original)
        changed[len(changed) // 2] ^= 0x01
        with open(path, "wb") as fh:
            fh.write(changed)
        v = broken("a byte changed")
        assert v["broken_at"] == seq, v
        rc, text = _cli("verify", f)
        assert rc == 1 and f"BROKEN at segment {seq}" in text, text
        with open(path, "wb") as fh:
            fh.write(original)
        assert verify_path(f)["ok"]
        # a middle segment removed
        os.rename(path, path + ".away")
        v = broken("removed")
        assert v["broken_at"] == seq and "missing" in v["problem"], v
        # ... and the next ones renumbered to hide it
        renamed = os.path.join(f, os.path.basename(path))
        os.rename(segs[4][1], renamed)
        v = broken("renamed")
        assert v["broken_at"] == seq and "renamed" in v["problem"], v
        os.rename(renamed, segs[4][1])
        os.rename(path + ".away", path)
        assert verify_path(f)["ok"]
        # the oldest segment removed
        first = segs[0][1]
        os.rename(first, first + ".away")
        v = broken("the oldest removed")
        assert v["broken_at"] == segs[0][0], v
        os.rename(first + ".away", first)
        # a segment of another line put in its place
        other = _closed_history(os.path.join(d, "other"))
        shutil.copy(list_segments(other)[3][1], path)
        v = broken("from elsewhere")
        assert v["broken_at"] == seq, v
        with open(path, "wb") as fh:
            fh.write(original)
        # the anchor edited
        man_path = os.path.join(f, "manifest.json")
        with open(man_path, encoding="utf-8") as fh:
            man = json.load(fh)
        with open(man_path, "w", encoding="utf-8") as fh:
            json.dump({**man, "anchor": "11" * 32}, fh)
        v = broken("anchor")
        assert v["broken_at"] == segs[0][0] and "anchor" in v["problem"], v
        os.remove(man_path)
        v = broken("no manifest")
        assert "manifest.json" in v["problem"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("tampering: a changed byte, a removed or renamed segment, the oldest removed, one "
          "from another line, the anchor edited: broken at that segment (CLI exit 1)  OK")


# ---------------------------------------------------------------------------- crash, restart
def test_torn_tail_after_a_crash():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f)
        a = st.open_session("raw", "10.0.0.1:1", "bob", "operator")
        b = st.open_session("rfc2217", "10.0.0.2:2", "", "")
        st.to_device(a, b"before the crash")
        st.close_session(b, "done")
        st.flush().result(60)
        # what a crash leaves: the segment as it is now, no footer, half a block at its end
        crashed = os.path.join(d, "crashed")
        shutil.copytree(f, crashed)
        st.close()
        newest = list_segments(crashed)[-1][1]
        with open(newest, "ab") as fh:
            fh.write(b"S2NB" + bytes(30))
        st2 = store(crashed)
        st2.flush().result(60)
        evs = all_events(crashed)
        names = [e.name for e in evs]
        gap = next(e for e in evs if e.type == R.GAP)
        assert gap.attrs["why"] == "torn-tail" and gap.attrs["bytes_on_disk"] == 34, gap.attrs
        closes = [(e.sid, e.attrs["reason"]) for e in evs if e.type == R.SESSION_CLOSE]
        assert closes == [(b, "done"), (a, "unclean-stop")], closes
        assert names.index("gap") < len(names) and b"before the crash" in [e.data for e in evs]
        # the ids and numbers go on a margin further (a reader may have seen ones that
        # never reached the disk), a MARK says which were skipped
        mark = next(e for e in evs if e.type == R.MARK)
        before = max(e.no for e in evs if e.no < gap.no)
        assert mark.attrs["why"] == "unclean-stop", mark.attrs
        assert mark.attrs["skipped_sid"] == [b + 1, b + HistoryStore.SID_MARGIN], mark.attrs
        assert mark.attrs["skipped_no"] == [before + 1, before + HistoryStore.NO_MARGIN], \
            (mark.attrs, before)
        assert gap.no == before + HistoryStore.NO_MARGIN + 1 and mark.no > gap.no
        assert st2.open_session("raw") == b + 1 + HistoryStore.SID_MARGIN, "the ids go on"
        st2.close()
        assert verify_path(crashed)["ok"], verify_path(crashed)
        # a whole block whose checksum is wrong at the end: cut too
        st3 = store(crashed)
        st3.from_device(b"x" * 100)
        st3.flush().result(60)
        again = os.path.join(d, "again")
        shutil.copytree(crashed, again)
        st3.close()
        newest = list_segments(again)[-1][1]
        with open(newest, "rb") as fh:
            data = bytearray(fh.read())
        data[-3] ^= 0xFF  # (inside its last block)
        with open(newest, "wb") as fh:
            fh.write(data)
        st4 = store(again)
        st4.close()
        gaps = [e.attrs for e in all_events(again) if e.type == R.GAP]
        assert gaps[-1]["why"] == "torn-tail" and "checksum" in gaps[-1]["error"], gaps
        assert verify_path(again)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a crash: the torn tail is cut at the next start (GAP), the sessions left open "
          "are closed unclean-stop, the ids go on, verified  OK")


def test_restart_continuity():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        sids, nos = [], []
        for _ in range(3):  # small: the newest segment is written on
            st = store(f)
            sids.append(st.open_session("raw"))
            st.to_device(sids[-1], b"hello")
            st.close()
            nos.append(all_events(f)[-1].no)
        assert sids == [1, 2, 3] and nos == sorted(nos)
        assert len(list_segments(f)) == 1, list_segments(f)

        class Fresh(Small):
            REOPEN_MAX = 0

        for _ in range(3):  # a new segment at every start
            st = store(f, cls=Fresh)
            sids.append(st.open_session("raw"))
            st.close()
        assert sids == [1, 2, 3, 4, 5, 6] and len(list_segments(f)) == 4
        evs = all_events(f)
        nos = [e.no for e in evs]
        assert nos == sorted(nos) and len(set(nos)) == len(nos)
        assert [e.attrs["seq"] for e in evs if e.type == R.SNAPSHOT] == [1, 2, 3, 4]
        v = verify_path(f)
        assert v["ok"] and v["segments"] == 4 and not v["open"], v
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("restarts: session ids, record numbers and the chain go on (a small newest "
          "segment is written on, else a new one)  OK")


# ---------------------------------------------------------------------------- clock, queue, disk
def test_clock_step():
    d = tmpdir()
    clock = Clock()
    try:
        f = os.path.join(d, KEY)
        st = store(f, clock=clock)
        st.from_device(b"before")
        st.flush().result(60)
        clock.jump = 3600 * 10**9
        st.from_device(b"after")
        st.flush().result(60)
        evs = all_events(f)
        steps = [e for e in evs if e.type == R.CLOCK]
        assert len(steps) == 1 and steps[0].attrs["step_ns"] == 3600 * 10**9, steps
        after = next(e for e in evs if e.data == b"after")
        assert after.ts > steps[0].ts - 10**9 and after.ts > evs[0].ts + 3600 * 10**9
        with HistoryReader(f) as r:
            hits = [e.data for e in r.iter_events(after.ts - 1, after.ts + 1)]
        assert hits == [b"after"], hits
        st.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a wall-clock step: a CLOCK record with the step  OK")


def test_clock_step_across_restart():
    """The wall clock set right while ser2netweb was stopped (the same boot): the start
    after it writes a CLOCK record; another boot is not compared (its steady clock begins
    again). The line's "newest" is its last record by the steady clock, not the largest
    time (the records from before the step are later)."""
    d = tmpdir()
    clock = Clock()
    day = 86400 * 10**9
    saved = clockwatch.boot_id
    clockwatch.boot_id = lambda: "boot-1"
    try:
        f = os.path.join(d, KEY)
        clock.jump = 2 * day
        st = store(f, clock=clock)
        st.from_device(b"ahead")
        st.flush().result(60)
        st.close()
        clock.jump = 0
        st = store(f, clock=clock)
        st.from_device(b"right")
        st.flush().result(60)
        evs = all_events(f)
        steps = [e for e in evs if e.type == R.CLOCK]
        assert len(steps) == 1 and steps[0].attrs["restart"] is True, steps
        assert abs(steps[0].attrs["step_ns"] + 2 * day) < 10**9, steps
        ahead = next(e for e in evs if e.data == b"ahead")
        right = next(e for e in evs if e.data == b"right")
        assert right.ts <= st.usage()["newest"] < ahead.ts, (st.usage(), right.ts)
        st.close()
        with HistoryReader(f) as r:
            assert right.ts <= r.usage()["newest"] < ahead.ts, r.usage()
        clockwatch.boot_id = lambda: "boot-2"
        clock.jump = day
        st = store(f, clock=clock)
        st.from_device(b"next boot")
        st.flush().result(60)
        st.close()
        assert len([e for e in all_events(f) if e.type == R.CLOCK]) == 1
    finally:
        clockwatch.boot_id = saved
        shutil.rmtree(d, ignore_errors=True)
    print("the wall clock set while stopped: a CLOCK record at the start (same boot only); "
          "newest is the last record written  OK")


def test_clock_back_in_time():
    d = tmpdir()
    clock = Clock()
    hour = 3600 * 10**9
    try:
        f = os.path.join(d, KEY)
        st = store(f, clock=clock, segment_bytes=4096)
        t = clock.start
        half = hour // 2
        # inside one block: a frame stamped half an hour earlier than the ones around it
        st.can_rx([Frame(1, t, 0, 0x100, 0, 1, b"\x01", 0),
                   Frame(2, t + 10**6, 0, 0x100, 0, 1, b"\x02", 0),
                   Frame(3, t - half, 0, 0x100, 0, 1, b"\x03", 0),
                   Frame(4, t + 2 * 10**6, 0, 0x100, 0, 1, b"\x04", 0)])
        st.flush().result(60)
        with HistoryReader(f) as r:
            assert [e.data for e in r.iter_events(t - half - 1, t - half + 1)] == [b"\x03"]
            assert [e.data for e in r.iter_events(t - half - 1, t - half + 1, order="desc")] \
                == [b"\x03"]
            assert [e.data for e in r.iter_events(t, t + 3 * 10**6)] == [b"\x01", b"\x02", b"\x04"]
            block = [b for i in r.segments() for b in i.blocks if b.min_ts == t - half]
            assert block and block[0].max_ts == t + 2 * 10**6, block
            # in time order for an export: the late-stamped frame first
            ordered = [e.data for e in time_ordered(r.iter_events(t - hour, t + 10**9,
                                                                  types=["can_rx"]),
                                                    slack_ns=hour)]
            assert ordered == [b"\x03", b"\x01", b"\x02", b"\x04"], ordered
        # across segments: the wall clock set back two hours; what follows sits in later
        # segments with earlier times
        rng = random.Random(11)
        for i in range(20):
            st.from_device(b"early %02d " % i + noise(rng, 600))
        st.flush().result(60)
        before = len(list_segments(f))
        clock.jump = -2 * hour
        for i in range(20):
            st.from_device(b"later %02d " % i + noise(rng, 600))
        st.flush().result(60)
        assert len(list_segments(f)) > before + 1, list_segments(f)
        evs = all_events(f)
        steps = [e.attrs["step_ns"] for e in evs if e.type == R.CLOCK]
        assert steps == [-2 * hour], steps
        early = [e for e in evs if e.data.startswith(b"early")]
        later = [e for e in evs if e.data.startswith(b"later")]
        assert max(e.ts for e in later) < min(e.ts for e in early)
        lo, hi = min(e.ts for e in later), max(e.ts for e in later)
        with HistoryReader(f) as r:
            got = [e.data[:8] for e in r.iter_events(lo, hi, types=["from_device"])]
            assert got == [b"later %02d" % i for i in range(20)], got
            page = r.events(lo, hi, types=["from_device"], order="desc", limit=5)
            assert [e.data[:8] for e in page["events"]] == [b"later %02d" % i
                                                            for i in range(19, 14, -1)]
            both = [e.data[:8] for e in r.iter_events(lo, max(e.ts for e in early),
                                                     types=["from_device"])]
            assert len([x for x in both if x[:5] in (b"early", b"later")]) == 40
        st.close()
        assert verify_path(f)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the wall clock set back, inside a block and across segments: every record found "
          "by its time (blocks keep their smallest and largest)  OK")


def test_given_times():
    d = tmpdir()
    clock = Clock()
    hour = 3600 * 10**9
    try:
        f = os.path.join(d, KEY)
        st = store(f, clock=clock)
        st.from_device(b"first")   # (the store's clock moves on)
        now = clock.start + clock.tick * (clock.last + 1)
        # a control record handed over later keeps the time it happened
        sid = st.open_session("raw", ts=now - 5 * 10**9)
        st.event("baud", user="bob", sid=sid, ts=now - 4 * 10**9, baud=9600)
        st.lost(3, "frames", "dropped by the hub", ts=now - 3 * 10**9)
        st.close_session(sid, "done", ts=now - 2 * 10**9)
        # a bogus one is kept within an hour back / ten minutes ahead, the given value noted
        st.event("bogus-old", ts=1)
        st.event("bogus-new", ts=now + 10 * hour)
        st.event("not-a-time", ts="soon")
        # CAN stamps out of the window: kept within it, counted
        st.can_rx([Frame(1, 5, 0, 0x100, 0, 1, b"\x01", 0),
                   Frame(2, now, 0, 0x100, 0, 1, b"\x02", 0)])
        st.flush().result(60)
        evs = {e.attrs.get("what") or e.name: e for e in all_events(f)}
        assert evs["session_open"].ts == now - 5 * 10**9 and evs["baud"].ts == now - 4 * 10**9
        assert evs["gap"].ts == now - 3 * 10**9 and evs["session_close"].ts == now - 2 * 10**9
        old, new, junk = evs["bogus-old"], evs["bogus-new"], evs["not-a-time"]
        assert old.attrs["ts_given"] == 1 and old.ts >= now - hour - 10**9, old
        assert new.attrs["ts_given"] == now + 10 * hour and new.ts <= now + 600 * 10**9 + 10**9
        assert junk.attrs["ts_given"] == "soon" and abs(junk.ts - now) < 10**9
        with HistoryReader(f) as r:
            rx = list(r.iter_events(types=["can_rx"]))
            assert [e.data for e in rx] == [b"\x01", b"\x02"] and rx[0].ts >= now - hour - 10**9
            table = r.session_table()
        assert st.usage()["totals"]["clamped"] == 1   # (the one frame out of the window)
        # every control record carries the steady clock; sessions don't show it
        assert all(isinstance(e.mono_ns, int) for e in all_events(f) if e.type in R.JSON_TYPES and e.type != R.SNAPSHOT)
        assert "mono_ns" not in table[sid] and table[sid]["opened"] == now - 5 * 10**9
        snap = all_events(f)[0]
        assert snap.type == R.SNAPSHOT and isinstance(snap.attrs["ref_ns"], int)
        st.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("given times: control records keep the time they happened, bogus ones are kept "
          "within the window (noted), CAN stamps too; every control record has mono_ns  OK")


def test_clock_steps_by_time():
    d = tmpdir()
    clock = Clock()
    try:
        f = os.path.join(d, KEY)
        st = store(f, clock=clock)
        st.event("before")
        st.flush().result(60)
        clock.jump = -3600 * 10**9
        st.event("after")
        st.flush().result(60)
        with HistoryReader(f) as r:
            steps = r.clock_steps()
            evs = {e.attrs.get("what"): e for e in r.iter_events(types=["line_event"])}
        assert len(steps) == 1 and steps[0]["step_ns"] == -3600 * 10**9, steps
        step = steps[0]
        assert step["offset_after_ns"] - step["offset_before_ns"] == step["step_ns"]
        # the side of the step each record is on, by its own stamps (the CLOCK record lands
        # where the writer noticed the step, not where it happened)
        before, after = evs["before"], evs["after"]
        assert before.ts - before.mono_ns == step["offset_before_ns"]
        assert after.ts - after.mono_ns == step["offset_after_ns"]
        assert before.no < step["no"]   # ("after" may come before or after it)
        st.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("clock steps: clock_steps() and Event.mono_ns place each control record on its side "
          "of a step (by ts - mono_ns), wherever the CLOCK record lands  OK")


def test_can_tx_batches():
    d = tmpdir()
    pool = WriterPool(threads=1, budget=64 * 1024, line_max=64 * 1024)
    try:
        f = os.path.join(d, "c-bus")
        st = store(f, key="c-bus", pool=pool)
        t = time.time_ns()
        a, b = st.open_session("api"), st.open_session("api")
        sent = [(a, Frame(i, t + i, 0, 0x200 + i, 0, 1, bytes((i,)), 3), "ok") for i in range(10)]
        assert st.offer_can_tx_many(sent) is True and st.offer_can_tx_many([]) is True
        assert st.offer_can_tx(b, Frame(0, t, 0, 0x300, 0, 0, b"", 4), "refused") is True
        # a session id this store did not hand out (the store before it): not attributed
        assert st.offer_can_tx(b + 7, Frame(0, t, 0, 0x301, 0, 0, b"", 4), "ok") is True
        st.flush().result(60)
        tx = [e for e in all_events(f) if e.type == R.CAN_TX]
        assert [(e.sid, e.can_id, e.data, e.can_result) for e in tx[:10]] == [
            (a, 0x200 + i, bytes((i,)), "ok") for i in range(10)]
        assert (tx[10].sid, tx[10].can_result) == (b, "refused")
        assert tx[11].sid == R.SID_UNATTRIBUTED
        # no room: False, nothing queued, nothing counted
        entered, gate = threading.Event(), threading.Event()
        st._job(lambda: (entered.set(), gate.wait(10)))
        assert entered.wait(10)
        many = [(3, Frame(0, t, 0, 1, 0, 1, b"\x01", 3), "ok")] * 1000
        assert st.offer_can_tx_many(many) is False
        assert st._lost["frames"] == 0
        gate.set()
        st.flush().result(60)
        assert st._queued == 0 and pool.queued == 0
        st.close()
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("CAN results in batches: offer_can_tx_many / offer_can_tx in order; no room: False, "
          "nothing counted  OK")


def test_writer_pool_and_shared_budget():
    d = tmpdir()
    pool = WriterPool(threads=1, budget=96 * 1024, line_max=64 * 1024)
    stores: list = []
    try:
        a = store(os.path.join(d, KEY), pool=pool)
        b = store(os.path.join(d, "c-bus"), key="c-bus", pool=pool)
        stores += [a, b]
        entered, gate = threading.Event(), threading.Event()
        a._job(lambda: (entered.set(), gate.wait(10)))   # (the one writer thread waits)
        assert entered.wait(10)
        sa, sb = a.open_session("raw"), b.open_session("raw")
        sent_a = sent_b = 0
        for _ in range(100):
            a.to_device(sa, b"a" * 1000)
            sent_a += 1000
        for _ in range(100):
            b.to_device(sb, b"b" * 1000)
            sent_b += 1000
        a.event("kick", user="admin", sid=sa)      # (never dropped)
        b.can_rx([Frame(1, time.time_ns(), 0, 1, 0, 1, b"\x01", 0)] * 10)
        lost_a, lost_b = dict(a._lost), dict(b._lost)
        assert a._queued <= pool.line_max and pool.queued <= pool.budget, (a._queued, pool.queued)
        assert lost_a["bytes"] >= sent_a - pool.line_max, lost_a   # (a line's share)
        assert lost_b["bytes"] > 0 and lost_b["frames"] == 10, lost_b   # (the budget)
        gate.set()
        a.close_session(sa, "done")
        a.flush().result(60)
        b.flush().result(60)
        evs = all_events(os.path.join(d, KEY))
        gap = next(e for e in evs if e.type == R.GAP)
        assert plain(gap.attrs) == {"why": "queue-full", "bytes": lost_a["bytes"]}, gap.attrs
        assert sum(len(e.data) for e in evs if e.type == R.TO_DEVICE) + lost_a["bytes"] == sent_a
        assert [e.name for e in evs if e.type in (R.SESSION_OPEN, R.LINE_EVENT,
                                                  R.SESSION_CLOSE)] == [
            "session_open", "line_event", "session_close"]
        evs = all_events(os.path.join(d, "c-bus"))
        gap = next(e for e in evs if e.type == R.GAP)
        assert plain(gap.attrs) == {"why": "queue-full", "bytes": lost_b["bytes"], "frames": 10}, gap.attrs
        assert pool.queued == 0 and a._queued == 0 and b._queued == 0
        # many lines: still the pool's one thread, no thread per line
        more = [store(os.path.join(d, f"m-x{i}"), key=f"m-x{i}", pool=pool) for i in range(20)]
        stores += more
        for st in more:
            st.from_device(b"hello")
        for st in more:
            st.flush().result(60)
        assert len(pool._workers) == 1
        assert not [t for t in threading.enumerate() if t.name.startswith("history:")]
        for st in more:
            assert [e.data for e in all_events(st.folder) if e.is_data] == [b"hello"]
    finally:
        for st in stores:
            st.close()
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("the writer pool: one thread for 22 lines; one memory budget with a share per "
          "line, what does not fit is a GAP of that line; who-did-what never dropped  OK")


def test_disk_floor_makes_room():
    class Checked(Small):
        SPACE_CHECK_BYTES = 1

    d = tmpdir()
    pool = WriterPool(threads=2)
    fa, fb = os.path.join(d, KEY), os.path.join(d, "c-bus")
    cap = [10 ** 15]
    real = storage.check_history_space

    def used() -> int:
        return sum(os.path.getsize(p) for f in (fa, fb) for _s, p in list_segments(f))

    def check(path, resuming=False, credit=0):   # (a disk as big as cap, its floor at 0)
        if used() > cap[0] * (0.95 if resuming else 1.0):
            raise storage.LowSpace(28, "the disk is almost full (test)")

    storage.check_history_space = check
    a = b = None
    try:
        clock_a = Clock()
        clock_b = Clock(start=clock_a.start + 10 ** 12)
        rng = random.Random(4)
        a = store(fa, cls=Checked, clock=clock_a, pool=pool)
        for _ in range(40):
            a.from_device(noise(rng, 1500))
        a.flush().result(60)
        segs_a = len(list_segments(fa))
        assert segs_a >= 5, segs_a
        cap[0] = used() + 60 * 1024
        b = store(fb, cls=Checked, clock=clock_b, key="c-bus", pool=pool)
        for _ in range(60):
            b.from_device(noise(rng, 1500))
        b.flush().result(60)
        a.flush().result(60)
        assert used() <= cap[0] + 8 * 1024, (used(), cap[0])
        assert a.usage()["paused"] == "" and b.usage()["paused"] == ""
        evs_a, evs_b = all_events(fa), all_events(fb)
        marks = [e.attrs for e in evs_a if e.type == R.MARK]
        assert marks and all(m["why"] == "disk-low" for m in marks), marks
        assert 1 <= len(list_segments(fa)) < segs_a
        assert len([e for e in evs_b if e.type == R.FROM_DEVICE]) == 60, "B lost nothing"
        assert not [e for e in evs_b if e.type == R.GAP]
        assert verify_path(fa)["ok"] and verify_path(fb)["ok"]
        # nothing left to delete: then it pauses, and goes on once there is room
        cap[0] = 0
        b.from_device(noise(rng, 1500))
        with contextlib.suppress(storage.LowSpace):
            b.flush().result(60)
        wait_for(lambda: b.usage()["paused"] == "disk-low", what="the pause")
        assert len(list_segments(fa)) <= 2 and len(list_segments(fb)) <= 2
        cap[0] = 10 ** 15
        wait_for(lambda: b.usage()["paused"] == "" and a.usage()["paused"] == "",
                 what="going on")
        b.from_device(b"after")
        b.flush().result(60)
        gaps = [e.attrs for e in all_events(fb) if e.type == R.GAP]
        assert gaps and gaps[-1]["why"] == "disk-low", gaps
        a.close()
        b.close()
        assert verify_path(fa)["ok"] and verify_path(fb)["ok"]
    finally:
        storage.check_history_space = real
        for st in (a, b):
            if st is not None:
                st.close()
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("the free-space floor: the oldest segments of all lines go (each keeps one, MARK "
          "disk-low) and recording goes on; nothing left to delete: a pause, then a GAP  OK")


def test_disk_floor_takes_deleted_lines_too():
    class Checked(Small):
        SPACE_CHECK_BYTES = 1

    d = tmpdir()
    pool = WriterPool(threads=2)
    fc, fe, fb = (os.path.join(d, k) for k in ("m-gone1", "m-off1", "c-bus"))
    cap = [10 ** 15]
    real = storage.check_history_space

    def used() -> int:
        return sum(os.path.getsize(p) for f in (fc, fe, fb) for _s, p in list_segments(f))

    def check(path, resuming=False, credit=0):
        if used() > cap[0] * (0.95 if resuming else 1.0):
            raise storage.LowSpace(28, "the disk is almost full (test)")

    b = None
    try:
        rng = random.Random(6)
        old = Clock()
        # a deleted line (the oldest records of all) and a live line whose history is off:
        # folders without a store
        c = store(fc, key="m-gone1", clock=old)
        for _ in range(30):
            c.from_device(noise(rng, 1500))
        c.set_deleted(True).result(60)
        c.close()
        e = store(fe, key="m-off1", clock=Clock(start=old.start + 10 ** 10))
        for _ in range(30):
            e.from_device(noise(rng, 1500))
        e.close()
        pool.dormant = lambda: [(fc, False), (fe, True)]
        storage.check_history_space = check
        cap[0] = used() + 20 * 1024
        b = store(fb, cls=Checked, key="c-bus", clock=Clock(start=old.start + 10 ** 12),
                  pool=pool)
        for _ in range(60):
            b.from_device(noise(rng, 1500))
        b.flush().result(60)
        assert b.usage()["paused"] == ""
        assert len([x for x in all_events(fb) if x.type == R.FROM_DEVICE]) == 60
        assert list_segments(fc) == [], "the deleted line keeps nothing for room"
        man = read_manifest(fc)
        assert man["deleted"] is True and man["dropped"], man
        assert all(n["why"] == "disk-low" and n["bytes"] > 0 for n in man["dropped"])
        assert man["dropped"][-1]["seq"] == man["anchor_seq"] - 1
        v = verify_path(fc)
        assert v["ok"] and v["status"] == "empty", v
        assert len(list_segments(fe)) >= 1, "a live line keeps one"
        assert read_manifest(fe)["dropped"], "the older deleted line went first, then this one"
        assert verify_path(fe)["ok"] and verify_path(fb)["ok"]
    finally:
        storage.check_history_space = real
        if b is not None:
            b.close()
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("the free-space floor: a deleted line's folder goes oldest first too (empty is "
          "fine, its manifest notes the drops); a live line without a store keeps one  OK")


def test_chain_head_anchor():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f)
        rng = random.Random(8)
        for _ in range(30):
            st.from_device(noise(rng, 800))
        first = st.chain_head().result(60)
        assert first["key"] == KEY and len(first["chain"]) == 64 and first["records"] > 30
        assert parse_anchor(anchor_text(first)) == first
        assert verify_path(f, first)["anchor"] == "matched"
        for _ in range(30):   # more since: what it covered is a prefix of what is there
            st.from_device(noise(rng, 800))
        st.flush().result(60)
        assert verify_path(f, first)["anchor"] == "matched"
        st.close()
        final = st.final_head
        v = verify_path(f, final)
        assert v["ok"] and v["anchor"] == "matched" and final["seq"] == v["last_seq"], v
        # the newest segments removed: the chain alone still checks out, the head does not
        gone = os.path.join(d, "gone")
        shutil.copytree(f, gone)
        for _s, path in list_segments(gone)[-2:]:
            os.remove(path)
        assert verify_path(gone)["ok"]
        v = verify_path(gone, final)
        assert not v["ok"] and v["broken_at"] == final["seq"] and "removed" in v["problem"], v
        rc, text = _cli("verify", gone, "--anchor", anchor_text(final))
        assert rc == 1 and "removed" in text, text
        rc, text = _cli("verify", f, "--anchor", anchor_text(final))
        assert rc == 0 and "holds what the chain head covered" in text, text
        assert _cli("verify", f, "--anchor", "nonsense")[0] == 2
        # the newest one cut short
        cut = os.path.join(d, "cut")
        shutil.copytree(f, cut)
        newest = list_segments(cut)[-1][1]
        with open(newest, "r+b") as fh:
            fh.truncate(final["size"] - 10)
        v = verify_path(cut, final)
        assert not v["ok"] and "no longer holds" in v["problem"], v
        # dropped by the limit since: not checked
        st = store(f, limit=24 * 1024)
        for _ in range(60):
            st.from_device(noise(rng, 800))
        st.close()
        v = verify_path(f, first)
        assert v["ok"] and v["anchor"] == "gone", v
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("chain heads: verify against one finds the newest segments removed or cut, 'gone' "
          "once the limit dropped its segment; the CLI's --anchor  OK")


def test_readers_hold_no_files():
    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f)
        rng = random.Random(2)
        for _ in range(40):
            st.from_device(noise(rng, 700))
        st.close()
        assert len(list_segments(f)) >= 3

        def open_segments() -> int:
            fds = "/proc/self/fd"
            if not os.path.isdir(fds):
                return 0
            n = 0
            for fd in os.listdir(fds):
                with contextlib.suppress(OSError):
                    n += os.readlink(os.path.join(fds, fd)).endswith(".s2h")
            return n

        with HistoryReader(f) as r:
            it = r.iter_events()
            next(it)   # (a generator part way through: an export streaming out)
            assert open_segments() == 0
            for _s, path in list_segments(f):  # (Windows refuses this for an open file)
                os.rename(path, path + ".moved")
                os.rename(path + ".moved", path)
            assert len(list(it)) > 10
            r.sessions()
            r.usage()
            assert r.verify()["ok"]
            assert open_segments() == 0
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("readers keep no segment open between reads (a segment can be renamed or "
          "deleted under a running export)  OK")


def test_disk_floor_pause():
    class Checked(Small):
        SPACE_CHECK_BYTES = 1

    d = tmpdir()
    real = storage.check_history_space
    full = threading.Event()

    def check(path, resuming=False, credit=0):
        if full.is_set():
            raise storage.LowSpace(28, "the disk is almost full (test)")
        return real(path, resuming)

    storage.check_history_space = check
    try:
        f = os.path.join(d, KEY)
        st = store(f, cls=Checked)
        sid = st.open_session("raw", "1.1.1.1:1", "bob", "operator")
        st.to_device(sid, b"a" * 100)
        st.flush().result(60)
        segs_before = len(list_segments(f))
        full.set()
        st.to_device(sid, b"b" * 300)
        try:
            st.flush().result(60)
        except storage.LowSpace:
            pass
        wait_for(lambda: st.usage()["paused"] == "disk-low", what="the pause")
        assert "almost full" in st.usage()["error"]
        st.to_device(sid, b"c" * 500)                 # counted
        st.event("baud", user="bob", sid=sid, baud=9600)   # held
        other = st.open_session("telnet", "2.2.2.2:2", "carol", "admin")   # held
        st.close_session(other, "done")
        st.flush().result(60)
        time.sleep(0.3)
        full.clear()
        wait_for(lambda: st.usage()["paused"] == "", what="going on")
        st.to_device(sid, b"d" * 10)
        st.flush().result(60)
        evs = all_events(f)
        gap = next(e for e in evs if e.type == R.GAP)
        assert gap.attrs["why"] == "disk-low" and gap.attrs["bytes"] == 800, gap.attrs
        after = [e.name for e in evs[evs.index(gap):]]
        assert after[:5] == ["gap", "line_event", "session_open", "session_close", "to_device"], after
        assert [e.data for e in evs if e.type == R.TO_DEVICE] == [b"a" * 100, b"d" * 10]
        assert len(list_segments(f)) == segs_before + 1, "a new segment after the pause"
        st.close()
        assert verify_path(f)["ok"], verify_path(f)
    finally:
        storage.check_history_space = real
        shutil.rmtree(d, ignore_errors=True)
    print("the free-space floor with nothing to delete: the store pauses (traffic counted, "
          "who-did-what held) and "
          "goes on with a new segment and a GAP  OK")


def test_low_space_at_the_start_after_a_crash():
    d = tmpdir()
    real = storage.check_history_space
    full = threading.Event()

    def check(path, resuming=False, credit=0):
        if full.is_set():
            raise storage.LowSpace(28, "the disk is almost full (test)")
        return real(path, resuming)

    try:
        f = os.path.join(d, KEY)
        st = store(f)
        a = st.open_session("raw", "10.0.0.1:1", "bob", "operator")
        st.to_device(a, b"before the crash")
        st.flush().result(60)
        crashed = os.path.join(d, "crashed")
        shutil.copytree(f, crashed)   # (no footer: what a crash leaves)
        st.close()
        full.set()
        storage.check_history_space = check
        st2 = store(crashed)
        wait_for(lambda: st2.usage()["paused"] == "disk-low", what="the pause at the start")
        st2.event("while-low", user="carol")
        full.clear()
        wait_for(lambda: st2.usage()["paused"] == "", what="going on")
        st2.to_device(a, b"after")
        st2.close()
        v = verify_path(crashed)
        assert v["ok"] and v["segments"] == 2, v
        evs = all_events(crashed)
        names = [e.name for e in evs]
        assert names.count("snapshot") == 2 and "gap" in names, names
        assert [(e.sid, e.attrs["reason"]) for e in evs if e.type == R.SESSION_CLOSE] == [
            (a, "unclean-stop")]
        assert any(e.type == R.LINE_EVENT and e.attrs["what"] == "while-low" for e in evs)
        assert [e.data for e in evs if e.type == R.TO_DEVICE] == [b"before the crash", b"after"]
    finally:
        storage.check_history_space = real
        shutil.rmtree(d, ignore_errors=True)
    print("a crash, then too little free space at the next start: the recovered segment is "
          "closed once there is room, nothing said is lost, verified  OK")


def test_open_segment_not_deleted_under_a_reader():
    class Retry(Small):
        RETRY_S = 0.05

    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = store(f, cls=Retry, limit=48 * 1024)
        rng = random.Random(9)
        st.from_device(noise(rng, 3000))
        st.flush().result(60)
        oldest = list_segments(f)[0][1]
        holder = open(oldest, "rb")
        try:
            for _ in range(40):
                st.from_device(noise(rng, 1500))
            st.flush().result(60)
            man = read_manifest(f)
            assert man["anchor_seq"] > 1
            v = verify_path(f)
            assert v["ok"] and v["first_seq"] == man["anchor_seq"], v
            assert holder.read(4) == b"S2NH"
            if sys.platform == "win32":  # (open: its delete waits)
                assert os.path.exists(oldest)
        finally:
            holder.close()
        wait_for(lambda: not os.path.exists(oldest), what="the delete tried again")
        st.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a segment a reader holds open is deleted once it is closed (Windows), the "
          "manifest leaves it out at once  OK")


# ---------------------------------------------------------------------------- archive, CLI
def test_archive_and_cli():
    d = tmpdir()
    clock = Clock()
    try:
        f = os.path.join(d, "history", KEY)
        st, _sids = _filled(f, clock)
        whole = os.path.join(d, "whole.zip")
        info = write_archive(f, whole)
        assert info["segments"] == len(list_segments(f))
        assert verify_path(whole)["ok"]
        with zipfile.ZipFile(whole) as zf:
            names = zf.namelist()
            assert names[0] == "manifest.json" and all(
                i.compress_type == zipfile.ZIP_STORED for i in zf.infolist())
        with HistoryReader(f) as live, HistoryReader(whole) as packed:
            want = [e.no for e in live.iter_events()]
            assert [e.no for e in packed.iter_events()] == want
            assert packed.session_table() == live.session_table()
            evs = list(live.iter_events())
        lo, hi = evs[len(evs) // 2].ts, evs[len(evs) // 2 + 20].ts
        part = os.path.join(d, "part.zip")
        info = write_archive(f, part, lo, hi)
        assert 1 <= info["segments"] < len(list_segments(f)), info
        v = verify_path(part)
        assert v["ok"] and v["first_seq"] == info["first_seq"], v
        with HistoryReader(part) as packed:
            assert [e.no for e in packed.iter_events(lo, hi)] == [
                e.no for e in evs if lo <= e.ts <= hi]
        rc, text = _cli("verify", part)
        assert rc == 0 and "verified" in text, text
        st.close()
        # data/history: every line
        other = os.path.join(d, "history", "c-lab")
        st2 = store(other, key="c-lab")
        st2.close()
        rc, text = _cli("verify", os.path.join(d, "history"))
        assert rc == 0 and f"{KEY}: verified" in text and "c-lab" in text, text
        rc, text = _cli("verify", "--json", f)
        assert rc == 0 and json.loads(text)["ok"] is True
        # a zip changed inside
        bad = os.path.join(d, "bad.zip")
        with zipfile.ZipFile(whole) as src, zipfile.ZipFile(bad, "w") as dst:
            for item in src.infolist():
                data = src.read(item)
                if item.filename.endswith("00000003.s2h"):
                    data = data[:200] + bytes([data[200] ^ 1]) + data[201:]
                dst.writestr(item, data)
        rc, text = _cli("verify", bad)
        assert rc == 1 and "BROKEN at segment 3" in text, text
        assert _cli("verify", os.path.join(d, "nothing.zip"))[0] == 2
        assert _cli()[0] == 2
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the raw archive (all, a time range) verifies alone and reads like the folder; "
          "`history verify` on a folder, data/history, a zip (0 / 1 / 2)  OK")


if __name__ == "__main__":
    test_encoding()
    test_format_2_blocks_and_can_columns()
    test_format_1_still_read()
    test_writer_wakes_for_traffic_now_and_then()
    test_data_batch()
    test_pool_grows_and_shrinks()
    test_every_record_type()
    test_queries_across_segments()
    test_cursor_paging()
    test_sessions()
    test_limit_and_clear()
    test_tampering()
    test_torn_tail_after_a_crash()
    test_restart_continuity()
    test_clock_step()
    test_clock_step_across_restart()
    test_clock_back_in_time()
    test_given_times()
    test_clock_steps_by_time()
    test_can_tx_batches()
    test_writer_pool_and_shared_budget()
    test_disk_floor_makes_room()
    test_disk_floor_takes_deleted_lines_too()
    test_chain_head_anchor()
    test_readers_hold_no_files()
    test_disk_floor_pause()
    test_low_space_at_the_start_after_a_crash()
    test_open_segment_not_deleted_under_a_reader()
    test_archive_and_cli()
    print("\nPASS: the traffic history's storage engine")
