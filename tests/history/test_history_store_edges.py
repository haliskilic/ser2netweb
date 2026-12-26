"""The traffic history's writer where its disk, its files or its callers misbehave
(ser2netweb/history/store.py, pool.py).

Checked, on files in a temporary folder (no sockets, no event loop); a stand-in for the
store's open() makes writes fail as a full or failing disk does (ENOSPC, EIO), or hang:
  * the API at its edges: nothing empty is queued, nothing after close (a job's future is
    None at once, aclose()), ids that are no session's are recorded unattributed, a time
    given by the steady clock from before the store began, a control record past JSON_MAX
    (its long values left out; all of them when even the short ones are too long), items
    that are no records (a payload past RECORD_MAX, things that are no CAN frames), the
    memory budget full for a frame sent, a sent frame given with an offset and no stamp of
    its own, a megabyte waiting wakes the writer at once;
  * a folder that can't be made: the store pauses (write-error), counts the traffic of
    every kind, holds who-did-what up to HELD_MAX (the rest counted), takes settings and a
    new limit in turn, refuses clear() (Paused); once the folder can be made it goes on
    with a GAP that says it all and writes what it held; close() of one never begun;
  * a write that fails in a data batch, in CAN frames, in sent frames, in a flush on time,
    in a new segment's header: what was not written is counted exactly (a GAP after the
    pause), no half-made segment is left, and the history verifies afterwards; the header
    refused as the disk really does it (a buffered file fails when it flushes and again when
    it is closed): the line goes on once there is room; a file with the next segment's name
    that holds no whole block is begun again in place, one that holds some is never touched;
  * a failure right after a pause: the next GAP says what the lost one said, the records held
    meanwhile are not lost with it;
  * a close whose writes fail: logged, the next start reads the segment through; the
    segment left open by a failure that someone deleted meanwhile: the chain goes on from
    what was written; a crash-left segment whose cut fails at the start;
  * manifest.json that can't be written: no segment is dropped (limit, clear), the store
    pauses and goes on once it can;
  * the start on odd files: a newest "segment" that can't be opened, one whose header names
    another number, one begun but never written whose file is gone before it is begun
    again, a middle segment without a footer or header, no manifest and a damaged oldest
    segment, files below the anchor (deleted later; one that can't be: tried again), a
    footer with a damaged block index and sessions;
  * the limit lowered below the one segment there is; a close while its time is up: the
    traffic counted (GAP shutdown), who-did-what written;
  * the folders of lines without a store (dormant_oldest / drop_dormant): leftovers below
    the anchor, damaged headers, a last segment without footer, one that can't be deleted;
  * a segment that can't be opened for a moment at a start (the chain stays whole), jobs
    whose caller gave up, sessions whose close record had no room;
  * the writer pool: what the archive's credit says, make_room where a delete shows late or
    never in the free space, also while the lines write the disk full again, the first deletion after a boot logged, make_room past lines that give
    nothing or fail, a store whose turn raises, stop() while a store is closing behind a
    disk that hangs (it is let finish once the disk answers).

Run: python3 tests/history/test_history_store_edges.py
"""
import contextlib
import asyncio
import bisect
import builtins
import errno
import hashlib
import heapq
import io
import os
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))

from ser2netweb import storage
from ser2netweb.can.frame import Frame
from ser2netweb.history import records as R
from ser2netweb.history import pool as pool_module
from ser2netweb.history import store as store_module
from ser2netweb.history.pool import MB, WriterPool
from ser2netweb.history.reader import HistoryReader, verify_path
from ser2netweb.history.segment import (ZERO_CHAIN, build_footer, build_header, chain_next,
                                        list_segments, parse_header, read_footer, read_manifest,
                                        scan_blocks, segment_name, write_manifest)
from ser2netweb.history.store import HistoryStore, Paused, dormant_oldest, drop_dormant

KEY = "m-a00000000072"
T0 = 1_800_000_000 * 10**9


class Small(HistoryStore):
    BLOCK_RAW_MAX = 512
    SEGMENT_MIN = 4096
    RETRY_S = 0.05
    FLUSH_S = 30.0
    COALESCE_S = 0.01


class Clock:
    """A wall clock that moves 1 ms at each reading, the steady clock with it (a jump moves
    the wall clock only)."""

    def __init__(self, start: int = T0) -> None:
        self.start, self.n, self.jump = start, 0, 0
        self._lock = threading.Lock()

    def wall(self) -> int:
        with self._lock:
            self.n += 1
            return self.start + self.n * 1_000_000 + self.jump

    def ref(self) -> int:
        return self.start + self.n * 1_000_000


class Disk:
    """A stand-in for the disk under the store's files (store.py's open()): while `fail` is
    an errno, writes and truncates raise OSError(fail) (with `new_only`: only those of a file
    made anew from then on; with `fail_close`: closes too); while `go` is clear, a write
    waits."""

    def __init__(self) -> None:
        self.fail = 0
        self.new_only = False
        self.fail_close = False
        self.refused = 0   # (writes and truncates refused so far)
        self.go = threading.Event()
        self.go.set()
        self.waiting = threading.Event()

    def open(self, path, mode="r", *args, **kwargs):
        fh = builtins.open(path, mode, *args, **kwargs)
        if "r" in mode and "+" not in mode:
            return fh
        return _File(self, fh, "x" in mode and self.new_only)

    def check(self, new: bool) -> None:
        if not self.go.is_set():
            self.waiting.set()
            self.go.wait(30)
        if self.fail and (new or not self.new_only):
            self.refused += 1
            raise OSError(self.fail, os.strerror(self.fail))

    def __enter__(self) -> "Disk":
        store_module.open = self.open
        return self

    def __exit__(self, *exc) -> None:
        self.go.set()
        del store_module.open


class _File:
    def __init__(self, disk: Disk, fh, new: bool) -> None:
        self._disk, self._fh, self._new = disk, fh, new

    def write(self, b):
        self._disk.check(self._new)
        return self._fh.write(b)

    def truncate(self, n=None):
        self._disk.check(self._new)
        return self._fh.truncate(n)

    def close(self):
        self._fh.close()
        if self._disk.fail_close:
            raise OSError(errno.EIO, "close failed (test)")

    def flush(self):
        return self._fh.flush()

    def seek(self, *a):
        return self._fh.seek(*a)

    def fileno(self):
        return self._fh.fileno()


def tmpdir() -> str:
    return tempfile.mkdtemp(prefix="s2n_edges_")


def wait_for(pred, timeout: float = 60.0, what: str = "") -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what or pred}")
        time.sleep(0.005)


def idle(st: HistoryStore) -> None:
    """Until the writer has ended its turn at the store (nothing in the pool's line)."""
    wait_for(lambda: not st._scheduled, what="the writer's turn to end")


def mk(folder: str, cls=Small, clock: Clock = None, **kw) -> HistoryStore:
    kw.setdefault("limit", 50 * 1024 * 1024)
    kw.setdefault("segment_bytes", 8192)
    if clock is not None:
        kw.update(wall_ns=clock.wall, ref_ns=clock.ref)
    return cls(folder, KEY, label="PLC-9", kind="mapping", **kw)


def events(folder: str, **kw) -> list:
    with HistoryReader(folder) as r:
        return list(r.iter_events(types=list(R.NAMES.values()), **kw))


def gaps(folder: str) -> list:
    return [{k: v for k, v in e.attrs.items() if k not in ("mono_ns", "since_ns")}
            for e in events(folder) if e.type == R.GAP]


def read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


# ---------------------------------------------------------------------------- the API
def test_api_edges():
    d = tmpdir()
    clock = Clock()
    clock.jump = 7 * 10**9   # (the wall clock 7 s ahead of the steady one, from the start)
    f = os.path.join(d, KEY)
    st = mk(f, clock=clock)
    try:
        start_ref = clock.ref()
        sid = st.open_session("raw", "10.0.0.1:1", "ali", "operator")
        st.to_device(sid, b"")                        # (nothing empty is queued)
        assert st.offer_can_rx([]) and st.offer_can([]) and st.offer_can_tx_many([])
        st.event("odd-sid", sid=-5)
        st.event("text-sid", sid="7")
        st.from_device(b"reply", 99, unit=1)            # (a session this store never had)
        st.data_batch([(R.TO_DEVICE, clock.wall(), 77, b"batch", None),
                       (R.FROM_DEVICE, clock.wall(), sid, b"own", None)])
        # a time given by the steady clock from before the store began: the wall clock's
        # offset then (the first one the store knows)
        st.event("early", mono_ns=start_ref - 5_000_000)
        st.flush().result(60)
        evs = events(f)
        by_what = {e.attrs.get("what"): e for e in evs if e.type == R.LINE_EVENT}
        assert by_what["odd-sid"].sid == R.SID_UNATTRIBUTED
        assert by_what["text-sid"].sid == R.SID_UNATTRIBUTED
        early = by_what["early"]
        assert early.attrs["mono_ns"] == start_ref - 5_000_000
        assert early.ts == start_ref - 5_000_000 + 7 * 10**9, early.ts
        reply = next(e for e in evs if e.type == R.FROM_DEVICE and e.data == b"reply")
        assert reply.sid == R.SID_UNATTRIBUTED and reply.meta == {"unit": 1}
        data = {e.data: e.sid for e in evs if e.type in (R.TO_DEVICE, R.FROM_DEVICE)}
        assert data[b"batch"] == R.SID_UNATTRIBUTED and data[b"own"] == sid, data
        assert b"" not in data
        # after close: nothing is taken, a job's future is None at once
        assert asyncio.run(st.aclose(10)) is True
        assert st.flush().result(0) is None and st.chain_head().result(0) is None
        assert st.open_session("raw") == R.SID_UNATTRIBUTED and not st.recording
        st.to_device(sid, b"late")
        st.data_batch([(R.TO_DEVICE, clock.wall(), sid, b"late", None)])
        frame = Frame(1, clock.wall(), 0, 0x10, 0, 1, b"\x01", 0)
        assert st.offer_can_rx([frame]) and st.offer_can([frame])
        st.can_rx([frame])
        st.set_settings({"baud": 1})
        assert not [e for e in events(f) if e.data == b"late"]
        assert verify_path(f)["ok"]
    finally:
        st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("API edges: nothing empty queued, unattributed ids, an early steady time, nothing "
          "after close (a job's future None at once, aclose)  OK")


def test_oversized_and_bad_items():
    class Tiny(Small):
        RECORD_MAX = 100
        CAN_PIECE = 4

    d = tmpdir()
    clock = Clock()
    f = os.path.join(d, KEY)
    st = mk(f, cls=Tiny, clock=clock)
    try:
        st.event("big", blob="a" * 70_000, n=5, ok=True, short="s")
        many = {f"k{i:03d}": "v" * 250 for i in range(400)}
        st.event("huge", **many)
        st.data_batch([(R.TO_DEVICE, clock.wall(), 0, b"x" * 200, None),
                       (R.FROM_DEVICE, clock.wall(), 0, b"kept", None)])
        st.can_rx([object(), "no frame"])
        t = clock.wall()
        assert st.offer_can([(0, object(), "ok"), Frame(1, t, 0, 0x22, 0, 1, b"\x09", 0)])
        st.flush().result(60)
        st.event("after")   # (the GAP of the bad items comes in the turn after them)
        st.flush().result(60)
        evs = events(f)
        big = next(e.attrs for e in evs if e.type == R.LINE_EVENT and e.attrs.get("what") == "big")
        assert "blob" not in big and big["truncated"] > 70_000, big
        assert {k: big[k] for k in ("what", "user", "n", "ok", "short")} == {
            "what": "big", "user": "", "n": 5, "ok": True, "short": "s"}
        huge = next(e.attrs for e in evs if e.type == R.LINE_EVENT and "truncated" in e.attrs
                    and "what" not in e.attrs)
        assert set(huge) == {"truncated", "mono_ns"} and huge["truncated"] > 64 * 1024, huge
        assert [e.data for e in evs if e.type == R.FROM_DEVICE] == [b"kept"]
        assert not [e for e in evs if e.type == R.TO_DEVICE]
        assert [e.can_id for e in evs if e.type == R.CAN_RX] == [0x22]
        bad = [g for g in gaps(f) if g["why"] == "bad-record"]
        assert sum(g["records"] for g in bad) == 4, bad
        assert verify_path(f)["ok"]
    finally:
        st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("a control record past JSON_MAX keeps its short values (or only its length), items "
          "that are no records are counted (a GAP bad-record), the rest is written  OK")


def test_budget_and_given_offsets():
    d = tmpdir()
    clock = Clock()
    pool = WriterPool(threads=1, budget=100)   # (no room for a single frame: 160 bytes)
    f = os.path.join(d, KEY)
    st = mk(f, clock=clock, pool=pool)
    try:
        sid = st.open_session("native", "10.0.0.2:1", "veli", "operator")
        frame = Frame(1, clock.wall(), 0, 0x7E0, 0, 2, b"\x02\x10", sid)
        assert st.offer_can_tx(sid, frame, "ok") is False
        st.can_tx(sid, frame, "ok")                     # (counted)
        st.flush().result(60)
        st.event("next")
        st.flush().result(60)
        assert [g for g in gaps(f) if g["why"] == "queue-full"] == [{"why": "queue-full",
                                                                   "frames": 1}]
        pool.budget = pool.line_max = 10**6
        # a frame sent with no stamp of its own (a TxRequest) and the clock's offset given:
        # it is now, its steady time that minus the offset
        req = type("TxRequest", (), {"can_id": 0x7E1, "flags": 0, "length": 1, "data": b"\x07"})()
        offset = clock.wall() - clock.ref()
        assert st.offer_can_tx(sid, req, "ok", offset_ns=offset)
        st.flush().result(60)
        tx = [e for e in events(f) if e.type == R.CAN_TX]
        assert [(e.can_id, e.data, e.can_result) for e in tx] == [(0x7E1, b"\x07", "ok")], tx
        assert T0 < tx[0].ts <= clock.wall() and tx[0].mono_ns == tx[0].ts - offset
        assert verify_path(f)["ok"]
    finally:
        st.close()
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("a frame sent with the budget full is counted (GAP queue-full frames 1); one given "
          "with an offset and no stamp is now, its steady time ts - offset  OK")


def test_a_megabyte_wakes_the_writer():
    class Lazy(Small):
        COALESCE_S = 60.0   # (traffic would wait a minute for the writer)
        BLOCK_RAW_MAX = 64 * 1024

    d = tmpdir()
    f = os.path.join(d, KEY)
    st = mk(f, cls=Lazy)
    try:
        st.flush().result(60)
        before = st.usage()["records"]
        idle(st)
        st.from_device(b"m" * (1 << 20))   # (EAGER_BYTES: the writer is woken at once)
        wait_for(lambda: st.usage()["records"] > before, what="the megabyte written", timeout=20)
        assert [len(e.data) for e in events(f) if e.type == R.FROM_DEVICE] == [1 << 20]
    finally:
        st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("a megabyte of traffic waiting wakes the writer at once, not after COALESCE_S  OK")


# ---------------------------------------------------------------------------- pausing
def test_folder_that_cannot_be_made():
    class Held(Small):
        HELD_MAX = 4

    d = tmpdir()
    blocker = os.path.join(d, "blocker")
    with open(blocker, "wb") as fh:
        fh.write(b"a file where the history's folder would be")
    f = os.path.join(blocker, KEY)
    logs: list = []
    clock = Clock()
    st = mk(f, cls=Held, clock=clock, log=logs.append)
    try:
        wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause")
        assert st.usage()["error"] and st.usage()["segments"] == 0
        assert st.open_index().result(60) is None
        head = st.chain_head().result(60)
        assert (head["seq"], head["size"], head["chain"]) == (0, 0, "00" * 32), head
        try:
            st.clear("admin").result(60)
            raise AssertionError("clear() of a paused store")
        except Paused as e:
            assert "can't be written now" in str(e)
        assert st.usage()["paused"] == "write-error"
        sid = st.open_session("raw", "10.0.0.3:1", "ali", "operator")   # held (1)
        st.to_device(sid, b"t" * 100)                                     # counted, bytes
        st.data_batch([(R.FROM_DEVICE, clock.wall(), 0, b"b" * 30, None)])   # bytes
        st.can_rx([Frame(1, clock.wall(), 0, 0x1, 0, 0, b"", 0)] * 3)    # frames
        assert st.offer_can([Frame(2, clock.wall(), 0, 0x2, 0, 0, b"", 0)])   # frames
        st.set_settings({"baudrate": 19200})
        st.set_limit(10 * 1024 * 1024, user="admin").result(60)            # held (2)
        for i in range(4):
            st.event(f"e{i}", user="ali")                                 # held (3, 4), counted
        wait_for(lambda: st.settings == {"baudrate": 19200}, what="the settings")
        st.flush().result(60)
        assert not os.path.isdir(f)
        os.remove(blocker)   # (the folder can be made now)
        wait_for(lambda: st.usage()["paused"] == "", what="going on")
        st.from_device(b"after")
        st.flush().result(60)
        evs = events(f)
        names = [e.name for e in evs]
        gap = next(e for e in evs if e.type == R.GAP)
        assert gap.attrs["why"] == "write-error", gap.attrs
        assert (gap.attrs["bytes"], gap.attrs["frames"], gap.attrs["records"]) == (130, 4, 2), \
            gap.attrs
        assert names[names.index("gap") + 1:] == [
            "session_open", "line_event", "line_event", "line_event", "from_device"], names
        held = [e.attrs.get("what") for e in evs if e.type == R.LINE_EVENT]
        assert held == ["history-limit", "e0", "e1"], held
        snap = next(e for e in evs if e.type == R.SNAPSHOT)
        assert snap.attrs["settings"] == {"baudrate": 19200}
        assert snap.attrs["limit"] == 10 * 1024 * 1024
        assert any("written again" in m for m in logs), logs
        assert st.close(10)
        assert verify_path(f)["ok"]
        # a store that never began: close() ends it, its head is the anchor's
        never = os.path.join(d, "never")
        with open(never, "wb"):
            pass
        st2 = mk(os.path.join(never, KEY))
        wait_for(lambda: st2.usage()["paused"] == "write-error", what="the second pause")
        assert st2.close(10) and st2.final_head["seq"] == 0
        assert st2.final_head["chain"] == ZERO_CHAIN.hex()
    finally:
        st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("a folder that can't be made: paused, traffic of every kind counted, who-did-what "
          "held up to HELD_MAX, settings and limit in turn, clear() refused; then one GAP "
          "says it all and the held records follow  OK")


def test_writes_that_fail():
    class Pieces(Small):
        CAN_PIECE = 10

    d = tmpdir()
    f = os.path.join(d, KEY)
    with Disk() as disk:
        clock = Clock()
        st = mk(f, cls=Pieces, clock=clock)
        try:
            sid = st.open_session("raw", "10.0.0.4:1", "ali", "operator")
            st.flush().result(60)
            # a data batch whose block can't be written: every byte of it counted
            disk.fail = errno.ENOSPC
            recs = [(R.FROM_DEVICE, clock.wall(), 0, bytes([i]) * 100, None) for i in range(20)]
            st.data_batch(recs)
            wait_for(lambda: st.usage()["paused"] == "disk-low", what="the pause (batch)")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (batch)")
            st.flush().result(60)
            assert gaps(f)[-1] == {"why": "disk-low", "bytes": 2000}, gaps(f)
            # CAN frames in pieces: the piece being written and the ones after it counted
            disk.fail = errno.EIO
            t = clock.wall()
            st.can_rx([Frame(i, t + i, 0, 0x100 + i, 0, 8, bytes(8), 0) for i in range(50)])
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (CAN)")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (CAN)")
            st.flush().result(60)
            assert gaps(f)[-1] == {"why": "write-error", "frames": 50}, gaps(f)
            # sent frames
            disk.fail = errno.EIO
            t = clock.wall()
            assert st.offer_can_tx_many([(sid, Frame(i, t + i, 0, 0x200, 0, 8, bytes(8), sid),
                                          "ok") for i in range(30)])
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (tx)")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (tx)")
            st.flush().result(60)
            assert gaps(f)[-1] == {"why": "write-error", "frames": 30}, gaps(f)
            # received frames and a sent one's result in one hand-over: also the ones after
            # the run whose piece failed
            disk.fail = errno.EIO
            t = clock.wall()
            rx = [Frame(i, t + i, 0, 0x100 + i, 0, 8, bytes(8), 0) for i in range(90)]
            assert st.offer_can(rx[:50] + [(sid, rx[0], "ok")] + rx[50:])
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (mixed)")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (mixed)")
            st.flush().result(60)
            assert gaps(f)[-1] == {"why": "write-error", "frames": 91}, gaps(f)
            # a block written on time (FLUSH_S) that fails, and the tries again while the
            # disk still fails (the segment left open can't be cut back either)
            st.FLUSH_S = 0.05
            disk.fail = errno.EIO
            st.from_device(b"on time")
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (flush)")
            refused = disk.refused
            wait_for(lambda: disk.refused >= refused + 2, what="two tries that fail")
            assert st.usage()["paused"] == "write-error"
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (flush)")
            st.flush().result(60)
            assert gaps(f)[-1] == {"why": "write-error", "bytes": 7}, gaps(f)
            st.FLUSH_S = 30.0
            # a clock step while a block waits and the disk fails: paused, the block counted
            # (its CLOCK record is lost: see the report)
            st.from_device(b"before the step")
            st.flush().result(60)
            st.from_device(b"in the block")
            wait_for(lambda: st._blk_n, what="the record taken into the block")
            disk.fail = errno.EIO
            clock.jump += 5 * 10**9
            st.event("after the step")
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (clock)")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (clock)")
            st.flush().result(60)
            assert gaps(f)[-1] == {"why": "write-error", "bytes": 12}, gaps(f)
            assert [e.attrs["what"] for e in events(f) if e.type == R.LINE_EVENT][-1] == \
                "after the step"
            data = [e.data for e in events(f) if e.type == R.FROM_DEVICE]
            assert b"before the step" in data and b"in the block" not in data
            # a new segment whose header can't be written: no half-made file is left
            n_segs = len(list_segments(f))
            disk.new_only, disk.fail = True, errno.ENOSPC
            for i in range(40):
                st.from_device(os.urandom(200))
            wait_for(lambda: st.usage()["paused"] == "disk-low", what="the pause (header)")
            assert len(list_segments(f)) == n_segs, "a half-made segment was left"
            disk.new_only, disk.fail = False, 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (header)")
            st.flush().result(60)
            assert len(list_segments(f)) == n_segs + 1
            assert gaps(f)[-1]["why"] == "disk-low"
            assert st.close(10)
            v = verify_path(f)
            assert v["ok"], v
            assert [g["why"] for g in gaps(f)] == ["disk-low"] + ["write-error"] * 5 + [
                "disk-low"], gaps(f)   # (one GAP after each pause)
        finally:
            st.close()
            shutil.rmtree(d, ignore_errors=True)
    print("writes that fail (a batch, CAN pieces, sent frames, a flush on time, a clock step, "
          "a new segment's header): what was not written is counted exactly, no half-made "
          "segment, verified  OK")

class _FullDisk:
    """The disk under the store's files, full while `full` is set: the files are Python's
    own buffered ones over a raw file that refuses, so a write succeeds (it only fills the
    buffer) and the flush fails, and so does the close after it (it flushes again). With
    `new_only`: only the files made from then on are refused."""

    def __init__(self) -> None:
        self.full = False
        self.new_only = False

    def open(self, path, mode="r", *args, **kwargs):
        if mode == "xb":
            return io.BufferedWriter(_RawFile(self, path, "xb", self.new_only))
        if mode == "r+b":
            return io.BufferedRandom(_RawFile(self, path, "r+b", False))
        return builtins.open(path, mode, *args, **kwargs)

    def __enter__(self) -> "_FullDisk":
        store_module.open = self.open
        return self

    def __exit__(self, *exc) -> None:
        self.full = False
        del store_module.open


class _RawFile(io.FileIO):
    def __init__(self, disk: _FullDisk, path, mode: str, new: bool) -> None:
        super().__init__(path, mode)
        self._disk, self._new = disk, new

    def write(self, b):
        if self._disk.full and (self._new or not self._disk.new_only):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return super().write(b)


def test_header_refused_once():
    """The disk is full just as the next segment begins: its header is refused (the flush
    fails, and the close after it). Once there is room the line records again."""
    d = tmpdir()
    f = os.path.join(d, KEY)
    st = None
    try:
        with _FullDisk() as disk:
            st = mk(f)
            st.from_device(b"before")
            st.flush().result(60)
            n_segs = len(list_segments(f))
            disk.new_only, disk.full = True, True
            for _ in range(40):
                st.from_device(os.urandom(200))
            wait_for(lambda: st.usage()["paused"] == "disk-low", what="the pause")
            assert st.usage()["error"] == os.strerror(errno.ENOSPC), st.usage()["error"]
            assert len(list_segments(f)) == n_segs, "a half-made segment was left"
            disk.full = False
            wait_for(lambda: st.usage()["paused"] == "", what="going on")
            st.from_device(b"afterwards")
            st.flush().result(60)
            assert b"afterwards" in [e.data for e in events(f)]
            # a file with the next segment's name that holds nothing whole (the header's
            # leftover where it could not be deleted: Windows, another program has it open)
            # is begun again in place
            for junk in (b"", b"S2NH" + bytes(16), build_header(KEY, 1, 1, ZERO_CHAIN)):
                seq = list_segments(f)[-1][0] + 1
                with open(os.path.join(f, segment_name(seq)), "wb") as fh:
                    fh.write(junk)
                for _ in range(40):
                    st.from_device(os.urandom(200))
                st.flush().result(60)
                assert st.usage()["paused"] == "", (len(junk), st.usage()["error"])
                assert parse_header(read(os.path.join(f, segment_name(seq)))).seq == seq
            assert st.close(10)
            assert verify_path(f)["ok"], verify_path(f)
            # ... one that holds a whole block is not
            st = mk(f)
            seq = list_segments(f)[-1][0] + 1
            path = os.path.join(f, segment_name(seq))
            theirs = read(list_segments(f)[0][1])
            with open(path, "wb") as fh:
                fh.write(theirs)
            for _ in range(40):
                st.from_device(os.urandom(200))
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (taken)")
            assert read(path) == theirs, "a segment with records in it was written over"
            os.remove(path)
            wait_for(lambda: st.usage()["paused"] == "", what="going on (taken)")
            assert st.close(10)
    finally:
        if st is not None:
            st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("a new segment's header refused by a full disk (at the flush, and at the close): "
          "no file left, the line goes on once there is room; a leftover without a whole "
          "block is begun again in place, a file with one never  OK")

class _Filling(Disk):
    """A disk that is full again after `left` more writes (None: it does not fill)."""

    left = None

    def check(self, new: bool) -> None:
        if self.left is not None:
            self.left -= 1
            if self.left < 0:
                self.fail, self.left = errno.ENOSPC, None
        super().check(new)


def test_a_failure_right_after_a_pause():
    """The disk fails again soon after a pause (another program keeps filling it): what the
    GAP record of the first pause said, and what was held meanwhile, is not lost with it."""
    d = tmpdir()
    f = os.path.join(d, KEY)
    st = None
    try:
        # the block with the GAP is not written: the next GAP says it all, since when too
        with Disk() as disk:
            st = mk(f)
            st.from_device(b"ok")
            st.flush().result(60)
            disk.fail = errno.ENOSPC
            st.from_device(b"x" * 1000)
            wait_for(lambda: st.usage()["paused"] == "disk-low", what="the first pause")
            before = time.time_ns()
            for _ in range(20):
                st.from_device(b"y" * 10000)
            wait_for(lambda: not st._q and not st._scheduled, what="the traffic counted")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on")
            disk.fail = errno.EIO
            st.from_device(b"z" * 600)
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the second pause")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on again")
            st.flush().result(60)
            assert gaps(f) == [{"why": "write-error", "bytes": 201600}], gaps(f)
            gap = next(e for e in events(f) if e.type == R.GAP)
            assert gap.attrs["since_ns"] <= before, "missing since the first pause"
            totals = st.usage()["totals"]
            assert (totals["gaps"], totals["bytes"], totals["records"]) == (1, 201600, 0), totals
            assert st.close(10)
        # the records held while paused: a failure as they are written back takes the block
        # being written only (counted), the others stay held and are written after it, in
        # their order; one that can't be encoded is a GAP "bad-record", no pause
        f = os.path.join(d, "held")
        with _Filling() as disk:
            st = mk(f)
            st.flush().result(60)
            disk.fail = errno.ENOSPC
            st.from_device(b"x" * 600)
            wait_for(lambda: st.usage()["paused"] == "disk-low", what="the pause (held)")
            for i in range(400):
                st.event("refused", peer="10.0.0.1:4000", n=i)
                if i == 200:
                    st.event("odd", details={("no", "JSON key"): 1})
            wait_for(lambda: len(st._held) == 401, what="the records held")
            for left in (6, 9, 7):       # (the disk takes a few writes and is full again)
                disk.left, disk.fail = left, 0
                wait_for(lambda: disk.left is None, what="the disk full again")
                wait_for(lambda: st.usage()["paused"] == "disk-low", what="the next pause")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (held)")
            st.flush().result(60)
            st.flush().result(60)   # (the GAP of the one that can't be encoded: next turn)
            got = [e.attrs["n"] for e in events(f) if e.type == R.LINE_EVENT]
            assert got == sorted(set(got)) and got[-1] == 399, got[-5:]
            said = sum(g.get("records", 0) for g in gaps(f) if g["why"] == "disk-low")
            assert len(got) + said == 400, (len(got), said)
            assert said < 60, f"{said} records lost: three blocks at most"
            bad = [g for g in gaps(f) if g["why"] == "bad-record"]
            assert len(bad) == 1 and bad[0]["records"] == 1, bad
            assert st.close(10)
            assert verify_path(f)["ok"]
        # a gap a capture point reports that finds no room itself: its amount is said
        class Few(Small):
            HELD_MAX = 2

        f = os.path.join(d, "noroom")
        pool = WriterPool(threads=1)
        pool.control_line_max = 3
        with Disk() as disk:
            st = mk(f, cls=Few, pool=pool)
            st.flush().result(60)
            disk.fail = errno.EIO
            st.from_device(b"x" * 600)
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (no room)")
            st.event("first")
            st.event("second")
            wait_for(lambda: len(st._held) == 2, what="two records held")
            st.lost(500, "bytes", "queue-full")
            st.lost(30, "frames", "ring-full")
            pool.line_max = 100
            st.from_device(b"q" * 40000)     # (no room in memory: a GAP of the store's own)
            pool.line_max = pool.budget
            st.from_device(b"counted")
            wait_for(lambda: not st._q and not st._scheduled, what="the gaps counted")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on (no room)")
            entered, gate = threading.Event(), threading.Event()
            st._job(lambda: (entered.set(), gate.wait(30)))   # (the writer is held up)
            assert entered.wait(10)
            for i in range(3):
                st.event("queued", n=i)
            st.lost(7000, "bytes", "queue-full")
            gate.set()
            st.flush().result(60)
            assert gaps(f) == [{"why": "write-error", "bytes": 41107, "frames": 30, "records": 2},
                               {"why": "queue-full", "bytes": 7000, "records": 1}], gaps(f)
            assert st.close(10)
        pool.stop()
    finally:
        if st is not None:
            st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("a failure right after a pause: the GAP lost with its block is said by the next one "
          "(since when, the totals once), the records held stay held but for that block, one "
          "that can't be encoded is left out alone; a reported gap without room: counted  OK")


def test_clock_step_while_a_write_fails():
    """The writer notices a step of the wall clock in the turn whose block can't be written:
    the store pauses, and the CLOCK record is written once it goes on (after the GAP)."""
    d = tmpdir()
    f = os.path.join(d, KEY)
    with Disk() as disk:
        clock = Clock()
        st = mk(f, clock=clock)
        try:
            st.from_device(b"before")
            st.flush().result(60)
            st.from_device(b"in the block")
            wait_for(lambda: st._blk_n, what="the record in the block")
            disk.fail = errno.EIO
            clock.jump += 5 * 10**9           # (the wall clock steps 5 s)
            st.event("after the step")
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on")
        finally:
            assert st.close(10)
    try:
        evs = events(f)
        kinds = [e.type for e in evs]
        clocks = [e for e in evs if e.type == R.CLOCK]
        assert len(clocks) == 1 and abs(clocks[0].attrs["step_ns"] - 5 * 10**9) < 10**8, \
            [e.attrs for e in clocks]
        assert kinds.index(R.GAP) < kinds.index(R.CLOCK), kinds
        assert gaps(f)[-1] == {"why": "write-error", "bytes": len(b"in the block")}, gaps(f)
        assert [e.attrs["what"] for e in evs if e.type == R.LINE_EVENT] == ["after the step"]
        with HistoryReader(f) as r:
            steps = r.clock_steps()
        assert len(steps) == 1, steps
        assert verify_path(f)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("a step of the wall clock noticed as the block's write fails: its CLOCK record "
          "written after the GAP once the store goes on  OK")


def test_close_and_restart_after_failures():
    d = tmpdir()
    f = os.path.join(d, KEY)
    with Disk() as disk:
        logs: list = []
        st = mk(f, log=logs.append)
        try:
            sid = st.open_session("raw", "10.0.0.5:1", "ali", "operator")
            st.to_device(sid, b"before the close")
            st.flush().result(60)
            disk.fail, disk.fail_close = errno.EIO, True
            assert st.close(10)
            assert any("could not be closed cleanly" in m for m in logs), logs
            disk.fail, disk.fail_close = 0, False
            st = mk(f)
            st.to_device(sid, b"after the restart")
            assert st.close(10)
            evs = events(f)
            assert [(e.sid, e.attrs["reason"]) for e in evs if e.type == R.SESSION_CLOSE] == [
                (sid, "unclean-stop")]
            # (the session ended with the run: what is sent with its id is no session's)
            assert [(e.data, e.sid) for e in evs if e.type == R.TO_DEVICE] == [
                (b"before the close", sid), (b"after the restart", R.SID_UNATTRIBUTED)]
            assert verify_path(f)["ok"]
            # the segment a failure left open is deleted while paused: the chain goes on
            # from what the writer had written into it
            st = mk(f)
            st.from_device(b"in the lost segment")
            st.flush().result(60)
            lost_seq, lost_path = list_segments(f)[-1]
            written = read(lost_path)
            disk.fail = errno.EIO
            st.from_device(os.urandom(600))
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause")
            os.remove(lost_path)
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on")
            st.from_device(b"in the next one")
            assert st.close(10)
            newest = list_segments(f)[-1]
            assert newest[0] == lost_seq + 1
            prev = parse_header(written).prev_chain
            assert parse_header(read(newest[1])).prev_chain == chain_next(
                prev, hashlib.sha256(written).digest())
            v = verify_path(f)
            assert not v["ok"] and v["broken_at"] in (lost_seq, lost_seq + 1), v
            assert b"in the next one" in [e.data for e in events(f)]
        finally:
            st.close()
            shutil.rmtree(d, ignore_errors=True)
    # a crash left the newest segment open and the disk fails as the store starts on it
    d = tmpdir()
    f = os.path.join(d, KEY)
    try:
        st = mk(f)
        st.from_device(b"before the crash")
        st.flush().result(60)
        crashed = os.path.join(d, "crashed")
        shutil.copytree(f, crashed)   # (no footer: what a crash leaves)
        st.close()
        with Disk() as disk:
            disk.fail = errno.EIO
            st = mk(crashed)
            wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause")
            disk.fail = 0
            wait_for(lambda: st.usage()["paused"] == "", what="going on")
            st.from_device(b"after")
            assert st.close(10)
        v = verify_path(crashed)
        assert v["ok"] and v["segments"] == 2, v
        assert [e.data for e in events(crashed) if e.type == R.FROM_DEVICE] == [
            b"before the crash", b"after"]
    finally:
        st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("a close whose writes fail is logged and read through at the next start; a segment "
          "left open and deleted meanwhile: the chain goes on from what was written; a "
          "crash-left segment whose cut fails at the start is closed once it can be  OK")


def test_manifest_that_cannot_be_written():
    d = tmpdir()
    f = os.path.join(d, KEY)
    man = os.path.join(f, "manifest.json")

    def block_manifest() -> None:   # (a rename onto a folder fails)
        if os.path.isfile(man):
            os.remove(man)
        os.makedirs(os.path.join(man, "in-the-way"))

    def unblock_manifest() -> None:
        shutil.rmtree(man)
        wait_for(lambda: st.usage()["paused"] == "", what="going on")

    st = mk(f, limit=16 * 1024, segment_bytes=4096)
    try:
        for _ in range(100):
            st.from_device(os.urandom(300))
        st.flush().result(60)
        assert read_manifest(f)["anchor_seq"] > 1, "the limit dropped segments"
        # a rename: the job fails, the store pauses until the manifest can be written
        block_manifest()
        try:
            st.set_label("renamed").result(60)
            raise AssertionError("a label written over a folder")
        except OSError:
            pass
        assert st.label == "renamed" and st.usage()["paused"] == "write-error"
        unblock_manifest()
        assert read_manifest(f)["label"] == "renamed"
        # the limit: no segment is dropped while its anchor can't be moved
        block_manifest()
        kept = list_segments(f)
        for _ in range(100):
            st.from_device(os.urandom(300))
        wait_for(lambda: st.usage()["paused"] == "write-error", what="the pause (limit)")
        assert set(kept) <= set(list_segments(f)), "dropped while the anchor could not move"
        anchor = read_manifest  # (no manifest to read meanwhile)
        unblock_manifest()
        st.from_device(os.urandom(300))
        st.flush().result(60)
        assert anchor(f)["anchor_seq"] > kept[0][0], "dropped once it could be"
        # clear(): refused with the error, nothing deleted; done once it can be
        block_manifest()
        kept = list_segments(f)
        try:
            st.clear("admin").result(60)
            raise AssertionError("clear() with no manifest to write")
        except OSError:
            pass
        assert set(kept) <= set(list_segments(f))
        assert st.usage()["paused"] == "write-error"
        unblock_manifest()
        st.clear("admin").result(60)
        evs = events(f)
        assert [e.attrs["what"] for e in evs if e.type == R.LINE_EVENT] == ["history-cleared"]
        assert [s for s, _p in list_segments(f)] == [kept[-1][0] + 2], list_segments(f)
        assert st.close(10)
        assert verify_path(f)["ok"], verify_path(f)
    finally:
        st.close()
        shutil.rmtree(d, ignore_errors=True)
    print("manifest.json that can't be written: a rename fails and pauses, no segment is "
          "dropped (limit, clear), the store goes on once it can  OK")


# ---------------------------------------------------------------------------- the start
def _closed_history(f: str, n: int = 3, **kw) -> list:
    st = mk(f, segment_bytes=4096, **kw)
    sid = st.open_session("raw", "10.0.0.6:1", "ali", "operator")
    while len(list_segments(f)) < n:
        st.to_device(sid, os.urandom(400))
        st.flush().result(60)
    assert st.close(10)
    return list_segments(f)


def test_start_on_odd_files():
    d = tmpdir()
    try:
        # a newest "segment" that can't be opened as a file
        f = os.path.join(d, "a")
        segs = _closed_history(f)
        odd = os.path.join(f, segment_name(segs[-1][0] + 1))
        os.makedirs(os.path.join(odd, "x"))
        logs: list = []
        st = mk(f, log=logs.append)
        st.from_device(b"after an odd file")
        assert st.close(10)
        assert any("can't be read" in m and "a new segment begins" in m for m in logs), logs
        assert list_segments(f)[-1][0] == segs[-1][0] + 2
        assert os.path.isdir(odd)
        # a newest segment whose header names another number: kept as it is
        f = os.path.join(d, "b")
        segs = _closed_history(f)
        last_seq, last_path = segs[-1]
        moved = os.path.join(f, segment_name(last_seq + 3))
        os.replace(last_path, moved)
        logs = []
        st = mk(f, log=logs.append)
        st.from_device(b"after a renamed one")
        assert st.close(10)
        assert any(f"its header says it is segment {last_seq}" in m and "kept as it is" in m
                   for m in logs), logs
        assert list_segments(f)[-1][0] == last_seq + 4 and os.path.exists(moved)
        assert b"after a renamed one" in [e.data for e in events(f)]
        # no manifest, the oldest segment's header damaged: the history begins at it
        f = os.path.join(d, "c")
        segs = _closed_history(f)
        os.remove(os.path.join(f, "manifest.json"))
        with open(segs[0][1], "r+b") as fh:
            fh.write(b"XXXX")
        logs = []
        st = mk(f, log=logs.append)
        st.from_device(b"after the manifest")
        assert st.close(10)
        assert any("manifest.json was missing or damaged" in m for m in logs), logs
        man = read_manifest(f)
        assert man["anchor_seq"] == 1 and man["anchor"] == ZERO_CHAIN.hex()
        # the only segment there is, its header damaged: kept as it is (its chain from the
        # manifest's anchor), a new one after it
        f = os.path.join(d, "c2")
        segs = _closed_history(f, n=1)
        with open(segs[0][1], "r+b") as fh:
            fh.write(b"XXXX")
        logs = []
        st = mk(f, log=logs.append)
        st.from_device(b"after the only one")
        assert st.close(10)
        assert any("segment 1 can't be read" in m and "kept as it is" in m for m in logs), logs
        assert [s for s, _p in list_segments(f)] == [1, 2]
        damaged = read(segs[0][1])
        assert parse_header(read(list_segments(f)[1][1])).prev_chain == chain_next(
            ZERO_CHAIN, hashlib.sha256(damaged).digest())
        # a middle segment without its footer, another with a damaged header: the numbers
        # go on after the ones they hold
        f = os.path.join(d, "d")
        segs = _closed_history(f, n=4)
        old_nos = [e.no for e in events(f)]
        data = read(segs[1][1])
        head = parse_header(data)
        foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
        with open(segs[1][1], "wb") as fh:
            fh.write(data[:foot.body_end])
        with open(segs[2][1], "r+b") as fh:
            fh.write(b"XXXX")
        st = mk(f)
        st.from_device(b"after the middle")
        assert st.close(10)
        new = [e for e in events(f) if e.data == b"after the middle"]
        assert new and new[0].no > max(old_nos), (new, max(old_nos))
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the start on odd files: a newest one that can't be opened or names another "
          "number is kept and followed by a new one; no manifest and a damaged oldest one; "
          "middle segments without footer or header: the numbers go on  OK")


def test_begun_again_and_crafted_footer():
    d = tmpdir()
    real = storage.check_history_space
    low = threading.Event()

    def check(path, resuming=False, credit=0):
        if low.is_set():
            raise storage.LowSpace(errno.ENOSPC, "the disk is almost full (test)")

    storage.check_history_space = check
    try:
        # the newest segment was begun but nothing of it is on disk; its file is gone before
        # it is begun again (the start waited for room): a new file with its number
        f = os.path.join(d, "a")
        segs = _closed_history(f, n=2)
        torn = os.path.join(f, segment_name(segs[-1][0] + 1))
        with open(torn, "wb") as fh:
            fh.write(b"\x00" * 10)
        low.set()
        logs: list = []
        st = mk(f, log=logs.append)
        wait_for(lambda: st.usage()["paused"] == "disk-low", what="the pause at the start")
        assert any("it is begun again" in m for m in logs), logs
        os.remove(torn)
        low.clear()
        wait_for(lambda: st.usage()["paused"] == "", what="going on")
        st.from_device(b"in the one begun again")
        assert st.close(10)
        assert list_segments(f)[-1][0] == segs[-1][0] + 1
        v = verify_path(f)
        assert v["ok"], v
        torn_gap = [g for g in gaps(f) if g["why"] == "torn-tail"]
        assert torn_gap and torn_gap[0]["bytes_on_disk"] == 10, gaps(f)
        # the newest segment's footer has a damaged block index and sessions open, one of
        # them by a key that is no number: the store closes the others "unclean-stop"
        f = os.path.join(d, "b")
        segs = _closed_history(f, n=2)
        path = segs[-1][1]
        data = read(path)
        head = parse_header(data)
        foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
        meta = {**foot.meta, "blocks": "damaged",
                "open_sessions": {"5": {"kind": "raw", "user": "x"}, "x": {}, "6": "no"}}
        body = data[:foot.body_end]
        digest = hashlib.sha256(body).digest()
        with open(path, "wb") as fh:
            fh.write(body + build_footer(meta, digest, chain_next(head.prev_chain, digest)))
        st = mk(f)
        st.from_device(b"after the crafted footer")
        assert st.close(10)
        closes = [(e.sid, e.attrs["reason"]) for e in events(f) if e.type == R.SESSION_CLOSE]
        assert (5, "unclean-stop") in closes and (6, "unclean-stop") in closes, closes
        assert list_segments(f)[-1][0] == segs[-1][0] + 1
    finally:
        storage.check_history_space = real
        shutil.rmtree(d, ignore_errors=True)
    print("a segment begun but not written whose file went meanwhile is begun again as a new "
          "file; a footer with a damaged block index: its sessions closed unclean-stop  OK")


def _ids_handed_out_up_to(f: str, next_sid: int) -> None:
    """A closed history of `f` whose footer says the session ids go on at `next_sid`."""
    st = mk(f)
    st.from_device(b"x")
    assert st.close(10)
    _seq, path = list_segments(f)[-1]
    data = read(path)
    head = parse_header(data)
    foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
    body = data[:foot.body_end]
    digest = hashlib.sha256(body).digest()
    with open(path, "wb") as fh:
        fh.write(body + build_footer({**foot.meta, "next_sid": next_sid}, digest,
                                     chain_next(head.prev_chain, digest)))


def test_session_ids_go_round():
    d = tmpdir()
    try:
        # the last id, written, then the next: 1 (never SID_UNATTRIBUTED, 0xFFFFFFFF)
        f = os.path.join(d, "a")
        _ids_handed_out_up_to(f, R.SID_LAST)
        st = mk(f)
        a = st.open_session("raw")
        st.flush().result(60)
        b = st.open_session("raw")
        st.flush().result(60)
        c = st.open_session("raw")
        assert (a, b, c) == (R.SID_LAST, 1, 2), (hex(a), hex(b), hex(c))
        for sid in (a, b, c):
            st.close_session(sid, "client-closed")
        assert st.close(10)
        # ids from before the round written after it: none given twice
        f = os.path.join(d, "b")
        _ids_handed_out_up_to(f, R.SID_LAST - 1)
        st = mk(f)
        first = [st.open_session("raw") for _ in range(3)]
        st.flush().result(60)
        more = [st.open_session("raw") for _ in range(2)]
        assert first + more == [R.SID_LAST - 1, R.SID_LAST, 1, 2, 3], [hex(x) for x in
                                                                        first + more]
        for sid in first + more:
            st.close_session(sid, "client-closed")
        assert st.close(10)
        with HistoryReader(f) as r:
            table = r.session_table()
        assert set(table) == {R.SID_LAST - 1, R.SID_LAST, 1, 2, 3}, sorted(table)
        assert all(not s["open"] and s["reason"] == "client-closed" for s in table.values()), \
            table
        assert verify_path(f)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("session ids go round after the last one: 1, 2, ... - never the id of unattributed "
          "parties, never one given already; each closes  OK")


def test_files_below_the_anchor():
    class Retry(Small):
        RETRY_S = 0.05

    d = tmpdir()
    try:
        f = os.path.join(d, KEY)
        st = mk(f, limit=16 * 1024, segment_bytes=4096)
        for _ in range(100):
            st.from_device(os.urandom(300))
        # (all of it is written within close(): some 30 fsyncs and files made and deleted,
        # more than 10 s on a busy Windows runner's disk)
        assert st.close(60)
        anchor = read_manifest(f)["anchor_seq"]
        assert anchor > 2
        left_file = os.path.join(f, segment_name(anchor - 1))
        with open(left_file, "wb") as fh:
            fh.write(b"a delete that failed before" * 10)
        stuck = os.path.join(f, segment_name(anchor - 2))
        os.makedirs(os.path.join(stuck, "x"))   # (one that can't be deleted)
        st = mk(f, cls=Retry, limit=16 * 1024, segment_bytes=4096)
        st.from_device(b"after")
        st.flush().result(60)
        wait_for(lambda: not os.path.exists(left_file), what="the leftover deleted")
        assert os.path.isdir(stuck)
        used = st.usage()["used"]
        assert used > sum(os.path.getsize(p) for s, p in list_segments(f) if s >= anchor)
        shutil.rmtree(stuck)   # (gone by itself: no longer counted once tried again)
        wait_for(lambda: not st._pending, what="the delete tried again")
        st.from_device(b"more")
        st.flush().result(60)
        assert st.usage()["used"] == sum(os.path.getsize(p) for _s, p in list_segments(f))
        assert st.close(10)
        assert verify_path(f)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("files below the anchor at the start: deleted; one that can't be is counted and "
          "tried again until it is gone  OK")


def test_limit_and_close_edges():
    d = tmpdir()
    try:
        # the limit lowered below the only segment there is: it is closed and dropped
        f = os.path.join(d, "a")
        st = mk(f, segment_bytes=1 << 20)
        for _ in range(10):   # (less than the segment size the new limit gives: 4 kB)
            st.from_device(os.urandom(300))
        st.flush().result(60)
        assert [s for s, _p in list_segments(f)] == [1]
        assert 2000 < st.usage()["used"] < Small.SEGMENT_MIN
        st.set_limit(2000, user="admin").result(60)
        assert [s for s, _p in list_segments(f)] == [2]
        st.flush().result(60)
        evs = events(f)
        mark = next(e.attrs for e in evs if e.type == R.MARK)
        assert (mark["why"], mark["dropped"], mark["user"]) == ("limit", [1], "admin"), mark
        assert st.close(10)
        assert verify_path(f)["ok"]

        # a close whose time is up: the traffic queued is counted (GAP shutdown), the
        # records of who did what are written
        class Lazy(Small):
            COALESCE_S = 60.0

        f = os.path.join(d, "b")
        st = mk(f, cls=Lazy)
        st.flush().result(60)
        idle(st)
        sid = st.open_session("raw", "10.0.0.7:1", "ali", "operator")
        st.to_device(sid, b"x" * 100)
        st.event("last words", user="ali")
        ended = st.close(0.5)   # (less than CLOSE_MARGIN_S: its time is up at once)
        # (its end takes a footer's fsync, which alone can take longer than 0.5 s on a busy
        # Windows runner: waited for, the end given first is kept by a second close)
        assert ended or st.close(30)
        names = [e.name for e in events(f)]
        assert names[-4:] == ["gap", "session_open", "line_event", "session_close"], names
        assert gaps(f) == [{"why": "shutdown", "bytes": 100}]
        assert [e.attrs["reason"] for e in events(f) if e.type == R.SESSION_CLOSE] == [
            "shutdown"]
        assert verify_path(f)["ok"]

        # ... and its time runs out within the writer's turn (a disk that is slow for a
        # moment): what comes after is counted
        class Margin(Lazy):
            CLOSE_MARGIN_S = 2.5

        f = os.path.join(d, "c")
        with Disk() as disk:
            st = mk(f, cls=Margin)
            st.flush().result(60)
            idle(st)
            first, second = os.urandom(600), b"s" * 50
            st.from_device(first)    # (fills a block: written at once, the disk waits)
            st.from_device(second)
            disk.go.clear()
            threading.Timer(1.0, disk.go.set).start()
            ended = st.close(3.0)   # (it stops writing traffic 0.5 s from now)
            assert ended or st.close(30)   # (its end's fsyncs: as above)
        written = [e.data for e in events(f) if e.type == R.FROM_DEVICE]
        counted = sum(g.get("bytes", 0) for g in gaps(f) if g["why"] == "shutdown")
        assert written + [b"?" * counted] in ([first, b"?" * 50], [b"?" * 650]), (
            [len(x) for x in written], counted)
        assert verify_path(f)["ok"]
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the limit lowered below the one segment: closed and dropped (MARK); a close with "
          "its time up: traffic counted (GAP shutdown), who-did-what written  OK")


# ---------------------------------------------------------------------------- dormant
def test_dormant_folders():
    d = tmpdir()
    try:
        f = os.path.join(d, "m-dormant")
        segs = _closed_history(f, n=4)
        ts = dormant_oldest(f, True)
        assert isinstance(ts, float) and ts > T0 / 10
        # a leftover below the anchor: the oldest of all, deleted first (no manifest change)
        man = read_manifest(f)
        write_manifest(f, {**man, "anchor_seq": 2,
                           "anchor": parse_header(read(segs[1][1])).prev_chain.hex()})
        assert dormant_oldest(f, True) == float("-inf")
        assert drop_dormant(f, True) is True and not os.path.exists(segs[0][1])
        assert read_manifest(f)["anchor_seq"] == 2
        # the oldest kept with a damaged header: it goes first; the next one's damaged too:
        # the anchor is zeros then
        with open(segs[1][1], "r+b") as fh:
            fh.write(b"XXXX")
        assert dormant_oldest(f, True) == float("-inf")
        with open(segs[2][1], "r+b") as fh:
            fh.write(b"XXXX")
        size = os.path.getsize(segs[1][1])
        assert drop_dormant(f, True, why="test", now_ns=123) is True
        man = read_manifest(f)
        assert (man["anchor_seq"], man["anchor"]) == (segs[2][0], ZERO_CHAIN.hex()), man
        assert man["dropped"][-1] == {"seq": segs[1][0], "at_ns": 123, "why": "test",
                                      "bytes": size}, man["dropped"]
        assert not os.path.exists(segs[1][1])
        # one that can't be deleted: the anchor moves past it all the same, and it is a
        # leftover then; a leftover that can't be deleted is passed over
        os.remove(segs[2][1])
        os.makedirs(os.path.join(segs[2][1], "x"))
        assert drop_dormant(f, False) is True
        assert os.path.isdir(segs[2][1]) and read_manifest(f)["anchor_seq"] == segs[3][0]
        assert dormant_oldest(f, True) == float("-inf")
        assert drop_dormant(f, True) is False   # (the leftover stays, one segment kept)
        assert dormant_oldest(f, True) == float("-inf")
        # the last segment, without its footer: the anchor is its chain from its blocks
        data = read(segs[3][1])
        head = parse_header(data)
        foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
        with open(segs[3][1], "wb") as fh:
            fh.write(data[:foot.body_end])
        _b, end, _w = scan_blocks(data[:foot.body_end], 0, head.length)
        assert drop_dormant(f, False) is True
        man = read_manifest(f)
        assert man["anchor"] == chain_next(head.prev_chain,
                                           hashlib.sha256(data[:end]).digest()).hex()
        assert man["anchor_seq"] == segs[3][0] + 1
        assert dormant_oldest(f, False) == float("-inf")   # (the stuck one, still)
        shutil.rmtree(segs[2][1])
        assert dormant_oldest(f, False) is None and drop_dormant(f, False) is False
        # a last segment whose header is damaged: the anchor is zeros
        g = os.path.join(d, "m-other")
        segs = _closed_history(g, n=1)
        with open(segs[0][1], "r+b") as fh:
            fh.write(b"XXXX")
        assert dormant_oldest(g, True) is None
        assert drop_dormant(g, False) is True
        assert read_manifest(g)["anchor"] == ZERO_CHAIN.hex()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    print("the folders of lines without a store: leftovers below the anchor first, damaged "
          "headers, one that can't be deleted, a last one without footer (its blocks' "
          "chain)  OK")


# ---------------------------------------------------------------------------- the pool
class _Fake:
    def __init__(self, folder: str, key: str, ts, give) -> None:
        self.folder, self.key, self.ts, self.give = folder, key, ts, give
        self.asked = 0

    def _oldest_size(self):
        return 1000

    def _droppable(self):
        return self.ts

    def _drop_for_room(self):
        self.asked += 1
        if isinstance(self.give, BaseException):
            raise self.give
        return self.give


def test_pool_edges():
    logs: list = []
    pool = WriterPool(threads=1, log=logs.append)
    assert pool.held() == 0
    pool.credit = lambda: "1234"
    assert pool.held() == 1234
    pool.credit = lambda: 1 // 0
    assert pool.held() == 0
    d = tmpdir()
    real = storage.check_history_space

    def full(path, resuming=False, credit=0):
        raise storage.LowSpace(errno.ENOSPC, "the disk is almost full (test)")

    stuck = os.path.join(d, "m-stuck")   # (a leftover that can't be deleted, one kept)
    _closed_history(stuck, n=1)
    os.makedirs(os.path.join(stuck, segment_name(0), "x"))
    unwritable = os.path.join(d, "m-unwritable")
    _closed_history(unwritable, n=3)
    os.remove(os.path.join(unwritable, "manifest.json"))
    os.makedirs(os.path.join(unwritable, "manifest.json", "x"))
    storage.check_history_space = full
    keep = []
    try:
        # lines that give nothing, or fail: passed over, then there is no room
        a = _Fake(d, "m-gives-nothing", 1.0, False)
        b = _Fake(d, "m-fails", 2.0, OSError(errno.EIO, "boom"))
        keep += [a, b]
        pool.register(a)
        pool.register(b)
        pool.dormant = lambda: [(stuck, True), (unwritable, True)]
        assert pool.make_room(d) is False
        assert (a.asked, b.asked) == (1, 1)
        assert any("no room made in m-fails: " in m and "boom" in m for m in logs), logs
        assert any("no room made in" in m and "m-unwritable" in m for m in logs), logs
        assert len(list_segments(unwritable)) == 3
        pool.unregister(a)
        pool.unregister(b)
        # a store whose turn raises: logged, the writer goes on with the next one
        ran = threading.Event()

        class Bad:
            key = "m-bad"

            def _work(self):
                raise RuntimeError("a turn that fails")

        class Good:
            key = "m-good"

            def _work(self):
                ran.set()

        keep += [Bad(), Good()]
        pool.schedule(keep[-2])
        pool.schedule(keep[-1])
        assert ran.wait(10)
        assert any("history m-bad: writer failed: RuntimeError" in m for m in logs), logs
    finally:
        storage.check_history_space = real
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("the pool: the archive's credit (text, a failing one: 0); make_room past lines that "
          "give nothing or fail and folders that can't; a store whose turn raises  OK")


class LateDisk:
    """storage.space() of a disk that needs `need` bytes, and shows what is deleted from
    `folder` only `late_s` after (None: never, as where a snapshot holds the files)."""
    TOTAL = 40 << 30

    def __init__(self, folder: str, need: int, late_s) -> None:
        self.folder, self.late_s = folder, late_s
        self.free0 = storage.history_resume(self.TOTAL) - need
        self.more = 0
        self.seen: list = [(time.monotonic(), self.used())]

    def used(self) -> int:
        size = 0
        for name in os.listdir(self.folder):
            for _s, p in list_segments(os.path.join(self.folder, name)):
                with contextlib.suppress(FileNotFoundError):   # (deleted meanwhile)
                    size += os.path.getsize(p)
        return size

    def __call__(self, _path):
        now = time.monotonic()
        self.seen.append((now, self.used()))
        shown = self.seen[0][1] if self.late_s is None else \
            next(u for t, u in reversed(self.seen) if t <= now - self.late_s or
                 t == self.seen[0][0])
        return self.free0 + self.more + self.seen[0][1] - shown, self.TOTAL


def test_room_that_shows_late():
    """make_room deletes what is needed, not on and on, where a delete shows late in the free
    space; where it never shows it stops and says so, and goes on once there is more."""
    d = tmpdir()
    logs: list = []
    folders = [os.path.join(d, f"m-l{i}") for i in range(4)]
    real = storage.space
    try:
        for f in folders:
            _closed_history(f, n=6)
        sizes = [os.path.getsize(p) for f in folders for _s, p in list_segments(f)]
        assert len(sizes) == 24, len(sizes)
        need = sum(sizes) // len(sizes) * 5

        def left() -> int:
            return sum(len(list_segments(f)) for f in folders)

        def new_pool() -> WriterPool:
            pool = WriterPool(threads=1, log=logs.append)
            pool.dormant = lambda: [(f, True) for f in folders]
            return pool

        # seconds late: about what is needed goes, also when asked again meanwhile
        pool = new_pool()
        storage.space = disk = LateDisk(d, need, 0.5)
        for _ in range(3):
            assert pool.make_room(d) is True
        assert 24 - 7 <= left() <= 24 - 4, left()
        now = left()
        wait_for(lambda: disk(d)[0] >= storage.history_resume(disk.TOTAL), what="it to show")
        assert pool.make_room(d) is True and left() == now
        # never: the needed bytes once, then no more
        pool, was = new_pool(), left()
        storage.space = disk = LateDisk(d, need, None)
        assert pool.make_room(d) is True
        gone = was - left()
        assert 4 <= gone <= 7, gone
        for entry in pool._unshown:   # (FREED_SHOWS_S is over)
            entry[0] = time.monotonic()
        for _ in range(5):
            assert pool.make_room(d) is False
        assert was - left() == gone, (was, left(), gone)
        assert sum("freed no space" in m for m in logs) == 1, logs
        # one more is tried after a time ...
        pool._stuck = (time.monotonic() - 1, pool._stuck[1])
        ok = pool.make_room(d)
        assert ok is False and was - left() == gone + 1, (ok, was, left(), gone, logs)
        # ... and all is as before once there is more free space
        disk.more = 2 * need
        assert pool.make_room(d) is True and was - left() == gone + 1
        pool.stop()
    finally:
        storage.space = real
        shutil.rmtree(d, ignore_errors=True)
    print("room for the disk's floor: what is needed goes where deletes show late, no more "
          "where they never do  OK")


class FullDisk:
    """storage.space() of a disk the history fills itself, and a clock: what is deleted
    shows `late_s` after (None: never). It is one line's store for the pool as well."""
    TOTAL = 40 << 30
    SEG = 4 * MB
    key, folder = "m-a1", "/none/m-a1"

    def __init__(self, late_s) -> None:
        self.now, self.late_s = 1000.0, late_s
        self.segs, self.gone, self.written = 400, [], 0

    def monotonic(self) -> float:
        return self.now

    def __call__(self, _path):
        shown = 0 if self.late_s is None else \
            bisect.bisect_right(self.gone, self.now - self.late_s)
        return storage.history_floor(self.TOTAL) + shown * self.SEG - self.written, self.TOTAL

    def _droppable(self):
        return 1.0 if self.segs > 1 else None

    def _oldest_size(self) -> int:
        return self.SEG

    def _drop_for_room(self) -> bool:
        self.segs -= 1
        self.gone.append(self.now)
        return True

    def run(self, pool, hours: float, rate: float, looks: bool = True) -> int:
        """Written `rate` bytes a second for so long, as the pool's writers would (`looks`:
        its timers too); the seconds that found no room."""
        paused = 0
        for _ in range(int(hours * 3600)):
            self.now += 1
            while looks and pool._timers and pool._timers[0][0] <= self.now:
                heapq.heappop(pool._timers)[2]._kick()
            try:
                storage.check_history_space(self.folder)
            except storage.LowSpace:
                if not pool.make_room(self.folder):
                    paused += 1
                    continue
            self.written += int(rate)
            self.segs = 400
        return paused


def test_room_written_full_again():
    """The lines write what was deleted full again: where that shows late (or in the middle of
    what they write) no line pauses; where it never shows, the pool still finds out."""
    real, real_time = storage.space, pool_module.time

    def run(late_s, rate: float, hours: float, looks: bool = True) -> tuple:
        logs: list = []
        pool = WriterPool(threads=1, log=logs.append)
        storage.space = pool_module.time = disk = FullDisk(late_s)
        pool.stores = lambda: [disk]
        paused = disk.run(pool, hours, rate * MB, looks)
        return paused, len(disk.gone), sum("freed no space" in m for m in logs), disk

    try:
        for late_s in (0, 5, 30):
            for rate in (0.1, 0.5, 2):
                paused, gone, said, disk = run(late_s, rate, 2)
                assert (paused, said) == (0, 0), (late_s, rate, paused, said)
                more = gone * disk.SEG - disk.written   # (deleted past what was written)
                assert more <= 2 * 110 * MB, (late_s, rate, more // MB)
        # no look in between (the writers were held up): nothing is concluded from that
        assert run(5, 0.5, 1, looks=False)[:3:2] == (0, 0)
        # never: one round of deletions, then one segment an hour
        paused, gone, said, disk = run(None, 0.5, 3.5)
        assert paused > 3 * 3600 and 2 <= said <= 4, (paused, said)
        assert gone * disk.SEG <= 2 * 110 * MB, gone
        # the folder of the first deletion is deleted itself (its line is gone): the looks go
        # on by another line's, and that deleting frees nothing is still found out
        logs = []
        disk = pool_module.time = FullDisk(None)
        storage.space = lambda path: None if path == "/A" and disk.now > 1003 else disk(path)
        pool = WriterPool(threads=1, log=logs.append)
        pool.stores = lambda: [disk]
        disk.written = 1
        pool.make_room("/A")
        for second in range(3600):
            disk.now += 1
            disk.segs = 400
            while pool._timers and pool._timers[0][0] <= disk.now:
                heapq.heappop(pool._timers)[2]._kick()
            if second % 10 == 0 and pool.make_room("/B"):
                disk.written += MB
        assert any("freed no space" in m for m in logs) and len(disk.gone) < 100, \
            (len(disk.gone), logs)
    finally:
        storage.space, pool_module.time = real, real_time
    # the pool's own threads look, without anyone asking for room
    d = tmpdir()
    pool, st = WriterPool(threads=1), None
    try:
        folder = os.path.join(d, "m-old")
        _closed_history(folder, n=6)
        size = os.path.getsize(list_segments(folder)[0][1])
        st = HistoryStore(os.path.join(d, "m-new"), "m-new", limit=10**8, pool=pool)
        st.flush().result(30)
        pool.dormant = lambda: [(folder, True)]
        storage.space = LateDisk(d, 2 * size, 0.3)
        assert pool.make_room(d) is True and pool._unshown
        wait_for(lambda: not pool._unshown, what="the pool to see the space")
    finally:
        storage.space = real
        if st is not None:
            st.close(10)
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("a full disk that shows deletes late and is written full again: no line pauses; one "
          "that never does is still found out  OK")


def test_first_drop_after_a_boot_is_logged():
    logs: list = []
    pool = WriterPool(threads=1, log=logs.append)
    real = pool_module.time
    try:
        class Booted:   # (time.monotonic() counts from the boot on Linux)
            monotonic = staticmethod(lambda: 20.0)

        pool_module.time = Booted
        pool.note_drop("m-a1", 1)
        pool.note_drop("m-a1", 2)
    finally:
        pool_module.time = real
    assert len(logs) == 1 and "segment 1 deleted" in logs[0], logs
    print("the first segment deleted for room is logged, also right after a boot  OK")


def test_given_up_jobs():
    """A caller that stops waiting for a job leaves no GAP; close() ends all the same."""
    d = tmpdir()
    pool = WriterPool(threads=1)
    try:
        f = os.path.join(d, KEY)
        st = mk(f, pool=pool)
        began, go = threading.Event(), threading.Event()
        running = st._job(lambda: (began.set(), go.wait(30)))
        assert began.wait(30)
        st.from_device(b"all fine")
        waiting = st.chain_head()
        assert waiting.cancel(), "the one that waits is given up"
        running.cancel()   # (as asyncio.wait_for on wrap_future does)
        go.set()
        st.flush().result(60)
        assert gaps(f) == [], gaps(f)
        assert running.result(0)[1] is True
        # one queued as the store ends
        job, other = store_module._Job(lambda: None), store_module._Job(lambda: None)
        job.future.cancel()
        drain = st._drain
        st._drain = lambda: (st._q.extend([job, other]), drain())
        assert st.close(30) is True, "close() waited for a job given up"
        assert other.future.result(0) is None and st not in pool.stores()
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("jobs whose caller gave up: no GAP, and close() ends  OK")


def test_session_close_without_room():
    """A session whose close record had no room is shown ended, not open for good."""
    class Few(Small):
        HELD_MAX = 20

    d = tmpdir()
    pool = WriterPool(threads=1)

    def shown(f: str, sid: int) -> tuple:
        with HistoryReader(f) as r:
            s = r.session(sid)
        return s.get("user"), s["open"], s.get("reason")

    try:
        for way in ("paused", "held open", "queue"):
            f = os.path.join(d, way.replace(" ", "-"), KEY)
            with Disk() as disk:
                st = mk(f, cls=Few, pool=pool)
                early = st.open_session("raw", "10.0.0.9:1", "ali", "")
                stays = st.open_session("raw", "10.0.0.8:1", "can", "")
                st.flush().result(60)
                late = 0
                if way == "queue":
                    pool.control_line_max = 30
                    disk.go.clear()
                    st.from_device(b"x")
                    st.flush()
                    assert disk.waiting.wait(30)
                else:
                    disk.fail = errno.EIO
                    st.from_device(b"x")
                    st.flush()
                    wait_for(lambda: st.usage()["paused"], what="the pause")
                    if way == "held open":
                        late = st.open_session("raw", "10.0.0.7:1", "veli", "")
                for i in range(60):
                    st.event("refused", peer=f"10.1.0.{i}")
                if way != "queue":
                    idle(st)
                for sid in filter(None, (early, late)):
                    st.close_session(sid, "closed")
                if way == "queue":
                    disk.go.set()
                else:
                    idle(st)
                    disk.fail = 0
                wait_for(lambda: not st.usage()["paused"] and not st._q, what="going on")
                pool.control_line_max = pool_module.CONTROL_LINE_MAX
                for _ in range(40):   # (the next segment's SNAPSHOT)
                    st.from_device(os.urandom(500))
                st.flush().result(60)
                assert shown(f, early) == ("ali", False, "not-recorded"), (way, shown(f, early))
                assert shown(f, stays)[:2] == ("can", True), (way, shown(f, stays))
                if late:
                    assert shown(f, late) == ("veli", False, "not-recorded"), shown(f, late)
                assert st.usage()["open_sessions"] == 1, (way, st.usage())
                st.close()
            assert shown(f, early)[2] == "not-recorded" and shown(f, stays)[2] == "shutdown"
    finally:
        pool.stop()
        shutil.rmtree(d, ignore_errors=True)
    print("a session whose close had no room (paused, its open held too, the queue's budget "
          "full) is shown ended  OK")


def test_segment_not_opened_at_start():
    """A segment that can't be opened for a moment at a start: the chain stays whole; one
    that never can: the start goes on after a time, and an older one's chain value is read
    when it is needed."""
    d = tmpdir()
    left: dict = {}

    def flaky(path, mode="r", *a, **kw):
        if mode == "rb" and left.get(str(path), 0) > 0:
            left[str(path)] -= 1
            raise PermissionError(errno.EACCES, "in use (test)")
        return builtins.open(path, mode, *a, **kw)

    class Quick(Small):
        OPEN_WAIT_S = 0.2

    try:
        for seq in (6, 2):
            f = os.path.join(d, f"s{seq}")
            _closed_history(f, n=6)
            path = dict(list_segments(f))[seq]
            store_module.open = flaky
            left[path] = 2
            st = mk(f)
            st.from_device(b"goes on")
            st.flush().result(60)
            assert left[path] == 0
            assert verify_path(f)["status"] == "verified", verify_path(f)
            st.close()
        # not in time: the oldest is dropped later, and the anchor is right all the same
        path = dict(list_segments(f))[2]
        left[path] = 10**6
        st = mk(f, cls=Quick)
        left.clear()
        assert not st._closed[1].known
        assert st._drop_for_room()
        st.flush().result(60)
        assert read_manifest(f)["anchor_seq"] == 2
        assert verify_path(f)["status"] == "verified", verify_path(f)
        st.close()
        # a line without a store
        f = os.path.join(d, "dormant")
        _closed_history(f, n=3)
        left[dict(list_segments(f))[2]] = 1
        assert drop_dormant(f, True) and verify_path(f)["status"] == "verified", verify_path(f)
    finally:
        if "open" in vars(store_module):
            del store_module.open
        shutil.rmtree(d, ignore_errors=True)
    print("a segment that can't be opened for a moment at a start: the chain stays whole  OK")


def test_stop_while_a_store_closes():
    class OneAtATime(Small):
        BATCH = 1

    d = tmpdir()
    pool = WriterPool(threads=1)
    a = b = c = None
    with Disk() as disk:
        try:
            fa, fb = os.path.join(d, "m-a"), os.path.join(d, "m-b")
            a = HistoryStore(fa, "m-a", limit=10**8, pool=pool)
            b = OneAtATime(fb, "m-b", limit=10**8, pool=pool)
            a.flush().result(60)
            b.flush().result(60)
            b.event("first")
            b.event("second")
            disk.go.clear()          # (a disk that hangs: the one writer waits in a write)
            a.flush()
            a.from_device(b"held up")
            a.flush()
            assert disk.waiting.wait(10)
            assert b.close(0.05) is False   # (behind the hung writer)
            late = b.flush()                # (asked after close: never run, None)
            pool.stop(0.05)
            disk.go.set()
            assert b.close(10) is True
            assert late.result(60) is None
            v = verify_path(fb)
            assert v["ok"] and not v["open"], v
            assert [e.attrs["what"] for e in events(fb) if e.type == R.LINE_EVENT] == [
                "first", "second"]
            # the pool's threads begin again with the next store; the other one closes then
            c = HistoryStore(os.path.join(d, "m-c"), "m-c", limit=10**8, pool=pool)
            assert a.close(10) and c.close(10)
            assert [e.data for e in events(fa) if e.type == R.FROM_DEVICE] == [b"held up"]
        finally:
            disk.go.set()
            for st in (a, b, c):
                if st is not None:
                    st.close(5)
            pool.stop()
            shutil.rmtree(d, ignore_errors=True)
    print("stop() while a store closes behind a disk that hangs: the writer finishes it once "
          "the disk answers (a job asked after close: None); the threads begin again  OK")


def main() -> None:
    started = time.monotonic()
    test_api_edges()
    test_oversized_and_bad_items()
    test_budget_and_given_offsets()
    test_a_megabyte_wakes_the_writer()
    test_folder_that_cannot_be_made()
    test_writes_that_fail()
    test_header_refused_once()
    test_a_failure_right_after_a_pause()
    test_clock_step_while_a_write_fails()
    test_close_and_restart_after_failures()
    test_manifest_that_cannot_be_written()
    test_start_on_odd_files()
    test_begun_again_and_crafted_footer()
    test_session_ids_go_round()
    test_files_below_the_anchor()
    test_limit_and_close_edges()
    test_dormant_folders()
    test_pool_edges()
    test_room_that_shows_late()
    test_room_written_full_again()
    test_first_drop_after_a_boot_is_logged()
    test_given_up_jobs()
    test_session_close_without_room()
    test_segment_not_opened_at_start()
    test_stop_while_a_store_closes()
    print(f"\nPASS: the traffic history's writer where things misbehave "
          f"({time.monotonic() - started:.1f} s)")


if __name__ == "__main__":
    main()
