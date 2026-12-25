"""The writer of one line's traffic history (data/history/<key>/, segment.py has the layout).

Every call of the API below only queues (the event loop, the CAN hub's reader thread and
any other thread may call it); the writer threads all lines share (pool.WriterPool) encode,
compress and write, one store at a time each:

  * records are encoded into the block as they come (records.put_record; the frames of a
    can_rx() hand-over as one record of columns, packed in C) until it has BLOCK_RAW_MAX
    raw bytes or its first record is FLUSH_S old; the block is then compressed (zlib lets
    other threads run meanwhile) and written, so what was handed over is on disk about a
    second later;
  * the writer holds the GIL in short stretches: traffic wakes it at most every COALESCE_S
    (or once EAGER_BYTES wait; jobs and close at once), a turn takes up to BATCH items,
    and after every YIELD_EVERY_S of work in a row it sleeps YIELD_S so that the event loop
    and the CAN hub's reader get their turn;
  * a segment is closed (footer, fsync) once it reaches its size (SEGMENT_BYTES, smaller
    for a small limit) or SESSIONS_MAX sessions began in it, and the next one begins with
    a SNAPSHOT record (the sessions open then, the line's settings), so each segment stands
    alone; its footer has the session index (segment.encode_session_index: a few bytes a
    session), and what the writer keeps of the sessions of the segment being written is a
    pair of numbers each;
  * the segments together stay within the line's limit: the oldest closed segment is
    deleted first (manifest.json's anchor moved before that, a MARK record says so). On
    Windows a segment a reader has open can't be deleted: it is tried again later (the
    manifest already leaves it out);
  * the traffic waiting in memory shares the pool's budget (pool.BUDGET for all lines,
    pool.LINE_MAX for one): what does not fit is counted and a GAP record of the line says
    how much is missing (session opens and closes, line events and gaps are never dropped
    for this);
  * below storage.history_floor() free space (checked when a segment begins and after every
    SPACE_CHECK_BYTES written) the oldest segments of all lines are deleted to make room
    (WriterPool.make_room: each line keeps one, the line that loses one gets a MARK record
    "disk-low") and recording goes on. Only when nothing is left to delete, or the folder
    can't be written, the store pauses: traffic is counted, records that say who did what
    (sessions, line events) are held in memory (up to HELD_MAX), and every RETRY_S it
    tries again; going on it begins a new segment with a GAP record and writes what it
    held;
  * a step of the wall clock (against clockwatch.steady(), as clockwatch.ClockWatch sees
    them) ends the block and writes a CLOCK record; so does one made while ser2netweb was
    stopped, found at the start within the same boot (clockwatch.boot_id: the footer, the
    SNAPSHOT and the CLOCK records keep it with their steady time);
  * session ids go on across restarts (the next one after the newest segment's), and so do
    the record numbers (Event.no, the readers' cursors) and the hash chain;
  * chain_head() gives the chain value of everything written so far (the segment being
    written up to its last block: {seq, size, chain}); HistoryManager appends it to
    anchors.log every hour (when it moved) and at shutdown, with an audit record of that
    file, and HistoryReader.verify(anchor=...) checks that what it named is still there,
    so removing the newest segments is found too.

Start (in the constructor, blocking: call it off the event loop): segments older than the
manifest's anchor_seq (left by a delete that failed) are deleted; the newest segment, when
it has no footer (a crash, a power cut), is read through: a torn tail (nothing whole after
its last whole block) is cut off (a GAP record says how many bytes went), while damage
with whole blocks after it is kept (the segment is closed as it is, a GAP "damaged" says
where); each session it left open gets a SESSION_CLOSE "unclean-stop", and the record
numbers and session ids go on NO_MARGIN / SID_MARGIN further (a MARK "unclean-stop"),
since a reader may have seen ones that never reached the disk. A newest segment begun
right before a power cut, with no header and no whole block on disk, is begun again in
place, so the chain goes on from the segment before it (segments are synced to disk when
they begin and when they close). A newest segment smaller than REOPEN_MAX is written on
(its footer cut off) instead of beginning a new one for every restart. close() closes the
sessions still open ("shutdown") and the segment (footer): traffic still queued when its
time is nearly up is counted, not written (a GAP "shutdown"), so that the footer and the
last chain head are written in time.
"""
from __future__ import annotations

import array
import asyncio
import collections
import concurrent.futures
import contextlib
import errno
import hashlib
import os
import struct
import threading
import time
from typing import Any, Callable, NamedTuple, Optional

from .. import clockwatch, storage
from . import records as R
from .records import FormatError
from .segment import (BLOCK_HEAD_LEN, FORMAT, SEGMENT_FILE_MAX, ZERO_CHAIN, BlockRef,
                      block_records, build_block, build_footer, build_header, chain_next,
                      encode_session_index, file_reader, footer_blocks, list_segments,
                      meta_int, NO_MAX, parse_header, read_footer, read_manifest, resync,
                      scan_blocks, scan_resync, segment_name, session_index, split_footer,
                      write_manifest)
from .pool import WriterPool, default_pool

MB = 1024 * 1024
DROPPED_NOTES = 100   # what a deleted line's manifest keeps of the segments dropped for room

# what the queue carries (the first item of a tuple)
_REC, _META, _OPEN, _CLOSE, _JSON, _CAN, _CANMIX, _SETTINGS, _BATCH, _OWN, _ENDED = range(11)
_CONTROL = frozenset({_OPEN, _CLOSE, _JSON})   # (counted in the control budget)
_HELD = frozenset({_OPEN, _CLOSE, _JSON, _OWN})   # (held while paused)
_DATA_TYPES = frozenset({R.TO_DEVICE, R.FROM_DEVICE, R.PAIR})
_UNITS = ("bytes", "frames", "records")   # what a GAP record counts
_DISK_FULL = frozenset(e for e in (getattr(errno, "ENOSPC", None), getattr(errno, "EDQUOT", None))
                        if e is not None)   # (a write that found the disk full)
I64 = 1 << 63


class Paused(OSError):
    """What the store refuses to do while it is paused (clear)."""


class _Job:
    """Something the writer does in turn with the records queued before it."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.future: concurrent.futures.Future = concurrent.futures.Future()

    def run(self, on_error: Optional[Callable[[BaseException], None]] = None) -> None:
        if not self.future.set_running_or_notify_cancel():
            return   # (whoever asked stopped waiting: not done; from here on it is)
        try:
            self.future.set_result(self.fn())
        except BaseException as e:  # (for the waiter; a failed write pauses the store too)
            if on_error is not None and isinstance(e, OSError) and not isinstance(e, Paused):
                on_error(e)
            self.future.set_exception(e)


class _Seg(NamedTuple):
    """A closed segment the store keeps."""
    seq: int
    path: str
    size: int
    prev_chain: bytes
    min_ts: Optional[int]
    max_ts: Optional[int]
    body: int = 0        # bytes before its footer (what its chain value covers)
    known: bool = True   # prev_chain was read (False: the segment could not be)


class _Every:
    """A log line at most once per `every_s` (the first one at once)."""

    def __init__(self, log: Callable[[str], None], every_s: float) -> None:
        self._log, self._every, self._next = log, every_s, 0.0

    def __call__(self, msg: str) -> None:
        now = time.monotonic()
        if now >= self._next:
            self._next = now + self._every
            self._log(msg)


def _steady_ns() -> int:
    return int(clockwatch.steady() * 1e9)


def _done_future(value: Any = None) -> concurrent.futures.Future:
    f: concurrent.futures.Future = concurrent.futures.Future()
    f.set_result(value)
    return f


class HistoryStore:
    """The traffic history of one line (a mapping or a CAN bus): see the module docstring.

    folder: data/history/<key>; key: "m-<mapping id>" / "c-<bus id>"; limit: bytes all
    its segments may take; label / kind ("mapping" | "can"): for manifest.json and the
    SNAPSHOT records; settings: the line's settings as the SNAPSHOT records show them
    (set_settings() changes them); log: a function taking one English line (all.log);
    pool: the writer threads, memory budget and disk it shares with other lines (default:
    pool.default_pool()). wall_ns / ref_ns: the wall clock and the steady clock, for
    tests."""

    BLOCK_RAW_MAX = 64 * 1024
    FLUSH_S = 1.0
    SEGMENT_BYTES = 4 * MB
    SEGMENT_MIN = 16 * 1024
    SESSIONS_MAX = 32768    # sessions begun in one segment at most (then it rolls)
    NO_MARGIN = 1_000_000   # record numbers skipped after an unclean stop
    SID_MARGIN = 10_000     # ... and session ids
    RECORD_MAX = 16 * MB    # a data record's bytes at most (a larger one is counted lost)
    JSON_MAX = 64 * 1024    # a control record's JSON at most (longer values are left out)
    CLOSE_MARGIN_S = 1.0    # close(): traffic still queued this long before its time is up
    #                         is counted, not written
    YIELD_COARSE_S = 0.002  # a breathing sleep this long means a coarse timer (then sleep(0))
    REOPEN_MAX = 512 * 1024
    RETRY_S = 5.0
    SPACE_CHECK_BYTES = MB
    HELD_MAX = 10000
    BATCH = 4096
    COALESCE_S = 0.05       # traffic waits this long for the writer (jobs, close: not)
    EAGER_BYTES = MB        # ... unless this much of it waits
    YIELD_EVERY_S = 0.001   # the writer works this long in a row at most, then
    YIELD_S = 0.0001        # sleeps this long (other threads take the GIL), unless it is
    #                         behind (a quarter of the line's memory share queued)
    CAN_PIECE = 1024        # frames in one CAN_RX_BATCH record at most
    LOG_EVERY_S = 600.0
    OPEN_WAIT_S = 2.0       # a start tries segments that can't be opened again this long
    RECORD_COST = 64    # bytes of memory a queued record takes besides its payload
    FRAME_COST = 160    # a queued CAN frame (a can.frame.Frame and its data)
    STEP_MIN_NS = int(clockwatch.STEP_MIN_S * 1e9)
    # a time a caller gives (ts=, a CAN frame's stamp) is kept within now - TS_PAST_NS ..
    # now + TS_FUTURE_NS: a bogus one would make its segment look the oldest of all (the
    # free-space floor deletes those first) or spoil the coverage shown
    TS_PAST_NS = 3600 * 10**9
    TS_FUTURE_NS = 600 * 10**9
    OFFSETS_MAX = 64        # the clock's offsets kept (one per step seen)
    MONO_PAST_NS = 86400 * 10**9   # a given steady time of capture may be this old at most

    def __init__(self, folder: str, key: str, *, limit: int, label: str = "", kind: str = "",
                 settings: Optional[dict[str, Any]] = None,
                 log: Optional[Callable[[str], None]] = None,
                 wall_ns: Callable[[], int] = time.time_ns,
                 ref_ns: Callable[[], int] = _steady_ns,
                 segment_bytes: Optional[int] = None,
                 pool: Optional[WriterPool] = None) -> None:
        self.folder = folder
        self.key = key
        self.label = label or key
        self.kind = kind
        self.limit = max(1, int(limit))
        self._limit_now = self.limit   # (the writer's: set_limit takes effect in turn)
        self.settings: dict[str, Any] = dict(settings or {})
        self.deleted = False
        self._log = log or (lambda _m: None)
        self._log_failure = _Every(self._log, self.LOG_EVERY_S)
        self._log_bad = _Every(self._log, self.LOG_EVERY_S)
        self._wall = wall_ns
        self._ref = ref_ns
        self._segment_bytes = segment_bytes or self.SEGMENT_BYTES
        self._pool = pool if pool is not None else default_pool()
        # shared with the callers (under _lock; _queued under the pool's lock)
        self._lock = threading.Lock()
        self._q: collections.deque = collections.deque()
        self._queued = 0          # bytes of traffic queued (WriterPool.reserve / release)
        self._ctl_queued = 0      # control records queued (WriterPool.reserve_control)
        self._scheduled = False   # in the pool's line, or being handled by a writer thread
        self._finished = threading.Event()   # the writer has ended (close)
        self._begun = False
        # the segments kept, the anchor and the deletes to try again: also changed by the
        # pool's make_room, from another line's writer
        self._segs = threading.RLock()
        self.final_head: Optional[dict[str, Any]] = None   # chain_head() once closed
        self._lost = {"bytes": 0, "frames": 0, "records": 0}   # did not fit in the queue
        self._next_sid = 1
        self._closing = False
        self._done = False
        self.error = ""          # why nothing is written now ("" while it is)
        # the writer's own
        self._anchor = ZERO_CHAIN
        self._anchor_seq = 1
        self._created_ns = 0
        self._dropped_notes: list[Any] = []   # manifest "dropped": a deleted line's drops
        self._manifest_dirty = False
        self._closed: list[_Seg] = []
        self._closed_bytes = 0            # their sizes, added up (under _segs)
        self._pending: list[tuple[str, int]] = []    # (path, size): deletes to try again
        self._chain = ZERO_CHAIN          # the chain value of the newest closed segment
        self._next_no = 1                 # the record number of the next record
        self._sessions: dict[int, dict[str, Any]] = {}   # open: sid -> {ts, attrs...}
        # sessions whose close record had no room (_end_unsaid)
        self._accepted: set[int] = set()      # open for the callers: their open was queued
        self._held_opens: set[int] = set()    # their open is among _held, no close yet
        self._ended: set[int] = set()         # ... and there was no room for the close
        # the segment being written (path None: none; fh None with a path: one left open
        # by a failure, closed with a footer when writing goes on)
        self._fh: Any = None
        self._seq = 0
        self._seg_path: Optional[str] = None
        self._seg_size = 0
        self._seg_hash: Any = None
        self._seg_prev = ZERO_CHAIN
        self._seg_created = 0
        self._seg_index: list[BlockRef] = []
        self._seg_first_no = 1
        self._seg_counts: collections.Counter = collections.Counter()
        # its sessions' records (the footer's session index): sid * 2 + (1: close, 0: open)
        # and the record's number, in record order; and how many sessions began in it
        self._seg_sx_keys = array.array("q")
        self._seg_sx_nos = array.array("q")
        self._seg_opens = 0
        self._seg_min_ts: Optional[int] = None
        self._seg_max_ts: Optional[int] = None
        # the newest block's largest time: "newest" (the last record by the steady clock,
        # not the largest time: one before the wall clock was stepped back is larger)
        self._last_ts: Optional[int] = None
        # (wall ns, steady ns, boot id) the last run left (recovery: _clock_across_stop)
        self._last_clock: Optional[tuple[int, int, str]] = None
        self._reopen: Optional[tuple[str, int]] = None   # (path, size): written on at start
        self._reopen_close = False
        self._unclean = False               # recovery found an unclean stop
        # the block being collected (encoded as the records come: records.put_record)
        self._raw = bytearray()
        self._blk_n = 0                     # its records (a CAN_RX_BATCH counts its frames)
        self._blk_base = 0                  # its first record's time (the deltas' base)
        self._blk_lo = self._blk_hi = 0     # its smallest / largest record time
        self._blk_since = 0.0               # time.monotonic() at its first record
        self._blk_types = [0] * 16          # its records per type
        self._blk_loss = [0, 0, 0]          # bytes, frames, records in it (lost if unwritten)
        # what the GAP records in it say is missing (_UNITS), how many they are, and since
        # when the oldest of the store's own says so: in the totals once the block is
        # written, said by the next GAP when it can't be (_failed)
        self._blk_gap = [0, 0, 0, 0]
        self._blk_gap_since = 0
        self._blk_sess: list[tuple[int, int, int]] = []   # (record in it, 1: close, sid)
        self._blk_off: Optional[int] = None  # the offset of its CAN records (OFFSET record)
        self._wake_pending = False          # the pool will wake the writer (COALESCE_S)
        self._slice_end = 0.0               # time.perf_counter() the writer breathes at
        self._yield_s = self.YIELD_S
        self._coarse = 0                    # breathing sleeps in a row that took long
        self._close_by = float("inf")       # close(): time.monotonic() to stop writing traffic
        self._dropping = False              # ... past it: traffic counted, not written
        self._bad = 0                       # items that could not be encoded (a GAP says so)
        self._bad_error = ""
        self._rejected = 0                  # ... refused by the API (under _lock)
        self._rejected_error = ""
        self._rejected_times = 0            # steady times / offsets not used (under _lock)
        # since the store opened (metrics, notifications): bytes of blocks written, and
        # what the GAP records said was not recorded (gaps: how many GAP records)
        self._totals = {"written": 0, "gaps": 0, "bytes": 0, "frames": 0, "records": 0,
                        "clamped": 0}
        # pausing
        self._paused = ""                 # why ("disk-low" | "write-error"), "" while writing
        self._low_space = False
        self._retry_at = 0.0
        self._unchecked = 0
        self._held: list[tuple] = []
        self._missed = {"bytes": 0, "frames": 0, "records": 0}   # not written while paused
        self._missed_since = 0
        # the wall clock against the steady one: [(ref_from, ref_at, wall - steady)], one
        # per step the writer saw (it happened between ref_from and ref_at), replaced whole
        # (callers read it: see _fix)
        w0, r0 = self._wall(), self._ref()
        self._offsets: list[tuple[int, int, int]] = [(-(1 << 63), r0, w0 - r0)]
        self._clock: Optional[tuple[int, int]] = (w0, r0)
        self._stat: dict[str, Any] = {}
        self._start_records: list[tuple] = []   # what recovery has to say first
        self._open_by: Optional[float] = None   # (_open_old)
        self._recover()
        self._update_stat()
        self._pool.register(self)
        self._kick()

    # ================================================================ the API (any thread)
    def open_session(self, kind: str, peer: str = "", user: str = "", role: str = "", *,
                     ts: Optional[int] = None, mono_ns: Optional[int] = None,
                     **attrs: Any) -> int:
        """A party begins talking on the line: its session id (1 .. records.SID_LAST;
        records.SID_UNATTRIBUTED once the store is closed: what is handed over with it is
        then no session's, never ser2netweb's own, sid 0). attrs: tls_subject, may_write
        and whatever the kind of session has. `ts` / `mono_ns`: when it began (the wall
        clock's ns / clockwatch.steady's; default now), for a caller that hands it over
        later; see _stamp for what a control record keeps of its time."""
        with self._lock:
            if self._closing:
                return R.SID_UNATTRIBUTED
            sid = self._next_sid
            self._next_sid = sid + 1 if sid < R.SID_LAST else 1
        a = {"kind": kind, "peer": peer, "user": user, "role": role, **attrs}
        self._accepted.add(sid)
        if not self._put_control((_OPEN, self._stamp(a, ts, mono_ns), sid, a)):
            self._accepted.discard(sid)
        return sid

    def close_session(self, sid: int, reason: str = "", *, ts: Optional[int] = None,
                      mono_ns: Optional[int] = None, **counters: Any) -> None:
        """The session ended: why, and its counters (bytes_in, bytes_out; frames...);
        `ts` / `mono_ns`: when (default now)."""
        if sid.__class__ is int and 0 < sid <= R.SID_LAST and not self._closing:
            a = {"reason": reason, **counters}
            was = sid in self._accepted
            self._accepted.discard(sid)
            if not self._put_control((_CLOSE, self._stamp(a, ts, mono_ns), sid, a)) and was:
                self._put((_ENDED, sid))   # (one at most for each session that was open)

    def to_device(self, sid: int, data: bytes, **meta: Any) -> None:
        """Bytes session `sid` sent to the device (0: ser2netweb itself, e.g. a poll;
        records.SID_UNATTRIBUTED: a party whose session was not recorded)."""
        self._data(R.TO_DEVICE, sid, data, meta)

    def from_device(self, data: bytes, sid: int = 0, **meta: Any) -> None:
        """Bytes from the device: to every client (sid 0) or to one session (the Modbus
        gateway's reply: meta unit=, tid= go into a META record before it)."""
        self._data(R.FROM_DEVICE, sid, data, meta)

    def pair(self, tag: str, data: bytes) -> None:
        """Bytes a serial<->serial bridge passed on: tag "A>B" or "B>A"."""
        if data:
            self._data(R.PAIR, 0, R.pair_payload(tag, data), {})

    def can_rx(self, frames: Any, mono_ns: Optional[int] = None, *,
               offset_ns: Optional[int] = None) -> None:
        """Frames from the bus (can.frame.Frame: ts, can_id, flags, data), in order.
        mono_ns: the steady clock (clockwatch.steady, ns) when the newest of them was
        received (default: now); or offset_ns: the wall clock minus the steady clock when
        they were taken (a frame's steady time is its ts - offset_ns; kept with the
        records: Event.mono_ns). See _fix for how the frames' times are checked."""
        frames = tuple(frames)
        if not frames or self._closing:
            return
        if not self._offer((_CAN, frames, *self._can_clock(frames, mono_ns, offset_ns)),
                           len(frames) * self.FRAME_COST):
            with self._lock:
                self._lost["frames"] += len(frames)

    def offer_can_rx(self, frames: Any, mono_ns: Optional[int] = None, *,
                     offset_ns: Optional[int] = None) -> bool:
        """can_rx() for a caller that keeps what does not fit (the CAN bus's history feed,
        can/history.py): False, with nothing queued and nothing counted as lost, when the
        memory budget has no room for the frames now; the caller tries again later, or
        says what is missing itself (lost())."""
        frames = tuple(frames)
        if not frames or self._closing:
            return True
        return self._offer((_CAN, frames, *self._can_clock(frames, mono_ns, offset_ns)),
                           len(frames) * self.FRAME_COST)

    def offer_can(self, items: Any, mono_ns: Optional[int] = None, *,
                  offset_ns: Optional[int] = None) -> bool:
        """Frames from the bus and the results of frames sessions sent, in the order they
        happened, as one hand-over: each item a can.frame.Frame (received, as can_rx) or a
        (sid, frame, result) tuple (sent, as can_tx). One memory reservation and one queue
        item for all; False (nothing queued, nothing counted) when the budget has no room
        for them now. mono_ns / offset_ns: as can_rx."""
        items = tuple(items)
        if not items or self._closing:
            return True
        return self._offer((_CANMIX, items, *self._can_clock(items, mono_ns, offset_ns)),
                           len(items) * self.FRAME_COST)

    def data_batch(self, records: Any, mono_ns: Optional[int] = None) -> None:
        """Traffic records a capture point collected, in order: (rtype, ts ns, sid, payload
        bytes, meta dict or None), rtype TO_DEVICE, FROM_DEVICE or PAIR (its payload
        records.pair_payload's). One memory reservation, one queue item and one wake-up for
        all of them; when the budget has no room for the batch its bytes are counted for a
        GAP record, as single records' are. A record that can't be written (a sid that is
        no u32, meta that is no JSON) is left out and counted (a GAP "bad-record").
        mono_ns: the steady clock when the newest record was taken (default: now); see
        _fix for how the records' times are checked."""
        if self._closing:
            return
        good = []
        for r in records:
            try:   # (each record checked before anything is queued: a bad one is counted)
                rtype, ts, sid, payload, meta = r
                if rtype not in _DATA_TYPES or ts.__class__ is not int or not -I64 <= ts < I64:
                    raise ValueError(f"record type {rtype!r} / time {ts!r}")
                if payload.__class__ is not bytes:
                    payload = _as_bytes(payload)
                if sid.__class__ is not int or not 0 <= sid <= R.SID_UNATTRIBUTED:
                    sid = R.SID_UNATTRIBUTED
                good.append((rtype, ts, sid, payload, meta))
            except (TypeError, ValueError) as e:
                self._reject(e)
        if not good:
            return
        size = sum(len(r[3]) for r in good)
        cost = size + len(good) * self.RECORD_COST
        if not self._offer((_BATCH, good, cost, self._mono(mono_ns)), cost):
            with self._lock:
                self._lost["bytes"] += size

    def can_tx(self, sid: int, frame: Any, result: str, mono_ns: Optional[int] = None, *,
               offset_ns: Optional[int] = None) -> None:
        """A frame session `sid` had sent, and what became of it (records.CAN_RESULTS:
        ok, refused, expired, failed). frame: a can.frame.Frame (its ts is used, checked as
        a received frame's) or a TxRequest (now is). mono_ns / offset_ns: as can_rx."""
        if not self.offer_can_tx(sid, frame, result, mono_ns, offset_ns=offset_ns):
            with self._lock:
                self._lost["frames"] += 1

    def offer_can_tx(self, sid: int, frame: Any, result: str,
                     mono_ns: Optional[int] = None, *, offset_ns: Optional[int] = None) -> bool:
        """can_tx() for a caller that keeps what does not fit (as offer_can_rx): False,
        with nothing queued and nothing counted, when the memory budget has no room now."""
        return self.offer_can_tx_many([(sid, frame, result)], mono_ns, offset_ns=offset_ns)

    def offer_can_tx_many(self, items: Any, mono_ns: Optional[int] = None, *,
                          offset_ns: Optional[int] = None) -> bool:
        """offer_can_tx() of several (sid, frame, result), in order: one memory
        reservation and one queue item for all of them; False (nothing queued, nothing
        counted) when the budget has no room for them now. mono_ns / offset_ns: as
        can_rx."""
        items = tuple(items)
        if not items or self._closing:
            return True
        return self._offer((_CANMIX, items, *self._can_clock(items, mono_ns, offset_ns)),
                           len(items) * self.FRAME_COST)

    def event(self, what: str, user: str = "", sid: int = 0, *, ts: Optional[int] = None,
              mono_ns: Optional[int] = None, **details: Any) -> None:
        """A LINE_EVENT: what happened on the line (port open/close/error, a setting
        changed, a kick, a refusal, a live change, start/stop, ...), by whom (`user`, and
        `sid` when a session did it), and its details (JSON values); `ts` / `mono_ns`:
        when (default now), see _stamp."""
        if not self._closing:
            a = {"what": what, "user": user, **details}
            self._put_control((_JSON, R.LINE_EVENT, self._stamp(a, ts, mono_ns), _sid_in(sid),
                               a))

    def lost(self, count: int, unit: str = "bytes", why: str = "", sid: int = 0, *,
             ts: Optional[int] = None, mono_ns: Optional[int] = None, **details: Any) -> None:
        """A GAP record for traffic that never reached the history (a session's queue
        overflowed, the hub dropped frames): `count` of `unit` (bytes | frames), and
        details (JSON values: which frames, by their sequence numbers); `ts` / `mono_ns`:
        when (default now), see _stamp."""
        if count > 0 and not self._closing:
            a = {"why": why, unit: count, **details}
            self._put_control((_JSON, R.GAP, self._stamp(a, ts, mono_ns), _sid_in(sid), a))

    # ---------------------------------------------------------------- times
    # One way for every time a caller hands over (ts= of a control record, a CAN frame's
    # stamp, a capture point's record times): it is checked against the steady clock of
    # when it was taken (mono_ns; default: the hand-over), with the wall clock's offsets to
    # the steady clock the writer has seen (one per CLOCK record, in _offsets, and the
    # clock's own now). A time that fits an offset the clock had at some moment from an
    # hour before that steady time to it (TS_PAST_NS before .. TS_FUTURE_NS after that
    # moment's wall time) is kept as it is: records taken before a step of the wall clock
    # (a first NTP sync that jumps years, two opposite steps minutes apart) keep their own
    # times. Anything else is a bogus time (an adapter's clock, a caller's bug): it is
    # brought to the nearest edge of that window, and the CLOCK records with their offsets
    # (HistoryReader.clock_steps) let readers place every record against the steps.

    def _mono(self, mono_ns: Any) -> int:
        """A steady time of capture a caller gives (default: now), within MONO_PAST_NS before
        the steady clock now up to now: one outside that (a wall time given by mistake, an
        adapter's clock, past 64 bits) is no steady time of this machine: now instead,
        counted (totals "clamped")."""
        now = self._ref()
        if mono_ns is None:
            return now
        if mono_ns.__class__ is int and now - self.MONO_PAST_NS <= mono_ns <= now + MONO_SLACK_NS:
            return min(mono_ns, now)
        self._reject_time()
        return now

    def _can_clock(self, items: tuple, mono_ns: Any,
                   offset_ns: Any) -> tuple[int, Optional[int]]:
        """(the steady time of a CAN hand-over's newest item, its offset or None): with
        offset_ns (the wall clock minus the steady clock when they were taken: it must be
        one the clock has had in the last TS_PAST_NS, else it is not used), the newest
        stamp - offset_ns, bounded as _mono's."""
        if offset_ns is None:
            return self._mono(mono_ns), None
        if offset_ns.__class__ is not int or not self._known_offset(offset_ns):  # (N3)
            self._reject_time()
            return self._mono(mono_ns), None
        stamps = [ts for ts in (getattr(it[1] if len(it) == 3 else it, "ts", 0) for it in items)
                  if ts.__class__ is int and ts]
        if not stamps:
            return self._mono(mono_ns), offset_ns
        return self._mono(max(stamps) - offset_ns), offset_ns

    def _known_offset(self, off: int) -> bool:
        """An offset (wall - steady) the clock has had within the last MONO_PAST_NS, give or
        take TS_FUTURE_NS (the writer's, or now)."""
        now = self._ref()
        offs = self._offsets
        cands = [o for i, (_f, _at, o) in enumerate(offs)
                 if i + 1 == len(offs) or offs[i + 1][1] >= now - self.MONO_PAST_NS]
        cands.append(self._wall() - now)
        return any(abs(off - c) <= self.TS_FUTURE_NS for c in cands)

    def _reject_time(self) -> None:
        with self._lock:
            self._rejected_times += 1

    def _reject(self, e: BaseException) -> None:
        """A record a caller handed over that is none (counted: a GAP "bad-record")."""
        with self._lock:
            self._rejected += 1
            self._rejected_error = f"{type(e).__name__}: {e}"[:200]

    def _offer(self, item: tuple, cost: int) -> bool:
        if not self._pool.reserve(self, cost):
            return False
        self._put(item)
        return True

    def _window(self, m: int) -> tuple[int, int]:
        """The times that fit steady time m with the newest offset the writer saw."""
        off = self._offsets[-1][2]
        return m + off - self.TS_PAST_NS, m + off + self.TS_FUTURE_NS

    def _offset_at(self, m: int) -> int:
        """The offset the wall clock had at steady time m, as far as the writer saw (one
        between a step and the writer noticing it: the one before the step)."""
        for _ref_from, ref_at, off in reversed(self._offsets):
            if ref_at <= m:
                return off
        return self._offsets[0][2]

    def _fix(self, t: int, m: int) -> int:
        """A handed-over time `t` taken at steady time `m`: as it is, or brought into the
        window (see above)."""
        lo, hi = self._window(m)
        if lo <= t <= hi:
            return t
        offs = self._offsets
        since = m - self.TS_PAST_NS
        live = self._wall() - self._ref()   # (also a step the writer has not seen yet)
        cands = [off for i, (ref_from, _at, off) in enumerate(offs)
                 if ref_from <= m and (i + 1 == len(offs) or offs[i + 1][1] >= since)]
        for off in cands + [live]:
            if m + off - self.TS_PAST_NS <= t <= m + off + self.TS_FUTURE_NS:
                return t
        # (a bogus time: into the window of the offset the clock had at m)
        off = live if m >= offs[-1][1] else self._offset_at(m)
        return min(max(t, m + off - self.TS_PAST_NS), m + off + self.TS_FUTURE_NS)

    def _stamp(self, attrs: dict[str, Any], ts: Any = None, mono_ns: Any = None) -> int:
        """The time of a control record (sessions, line events, gaps): now, or the `ts` a
        caller gives (an event it hands over later; checked by _fix, the given value kept in
        attrs as ts_given when it is changed); and in attrs mono_ns, the steady clock
        (clockwatch.steady) when it happened (`mono_ns`, default now): with it a reader
        places the record against a CLOCK record's ref_ns by time, not by record order.
        With mono_ns and no ts, its time is the wall time of that steady time."""
        now = self._wall()
        given = mono_ns is not None
        m = attrs["mono_ns"] = self._mono(mono_ns) if given else self._ref()
        if given and m != mono_ns:
            attrs["mono_given"] = mono_ns if mono_ns.__class__ is int and -I64 <= mono_ns < I64 \
                else str(mono_ns)[:40]
        if ts is None:
            if not given:
                return now
            # (after the newest step the writer saw: the clock's offset now, also for a step
            # it has not seen yet)
            off = now - self._ref() if m >= self._offsets[-1][1] else self._offset_at(m)
            return m + off
        try:
            t = int(ts)
        except (TypeError, ValueError):
            attrs["ts_given"] = str(ts)[:40]
            return now
        fixed = self._fix(t, m)
        if fixed != t:
            attrs["ts_given"] = t
        return fixed

    def set_settings(self, settings: dict[str, Any]) -> None:
        """The line's settings for the next SNAPSHOT records (no record of its own)."""
        if not self._closing:
            self._put((_SETTINGS, dict(settings)))

    def set_limit(self, limit: int, user: str = "") -> concurrent.futures.Future:
        """A new limit (bytes): `limit` says it at once; in turn, a LINE_EVENT history-limit
        (by `user`), then the oldest segments are dropped until the rest fits (MARK)."""
        was, self.limit = self.limit, max(1, int(limit))
        new = self.limit
        return self._job(lambda: self._set_limit(new, user, was))

    def clear(self, user: str = "") -> concurrent.futures.Future:
        """Delete everything recorded so far: the segment being written is closed, the
        anchor moves past it, the segments are deleted, and a new segment begins (the
        session ids, record numbers and the chain go on) with a MARK and a LINE_EVENT
        history-cleared by `user`."""
        return self._job(lambda: self._clear(user))

    def set_label(self, label: str) -> concurrent.futures.Future:
        """The line was renamed: `label` says it at once, manifest.json (and the next
        SNAPSHOT records) in turn."""
        self.label = label
        return self._job(lambda: self._set_manifest(label=label))

    def set_deleted(self, deleted: bool) -> concurrent.futures.Future:
        """The line was deleted (or came back): `deleted` says it at once, manifest.json in
        turn."""
        self.deleted = deleted
        return self._job(lambda: self._set_manifest(deleted=deleted))

    def flush(self) -> concurrent.futures.Future:
        """Write the block collected so far now (before a download, a test); the future's
        result: None."""
        return self._job(self._flush)

    def open_index(self) -> concurrent.futures.Future:
        """(seq, the last record number written, segment.SessionIndex) of the segment being
        written once what is collected is written (None: none): what a reader would
        otherwise decode the whole segment for."""
        def index() -> Any:
            if self._seg_path is None:
                return None
            return self._seq, self._next_no - 1, self._seg_session_index()
        return self._job(index)

    def chain_head(self) -> concurrent.futures.Future:
        """The chain value of everything written so far, once what is collected is written
        and synced to disk: {"key", "seq" (the newest segment), "size" (its bytes the
        value covers: up to its last block, or its footer), "chain" (hex), "records" (the
        records written), "ts" (ns)}. HistoryReader.verify(anchor=...) checks it later.
        After close(): final_head."""
        return self._job(self._chain_head)

    def usage(self) -> dict[str, Any]:
        """What the store takes and covers now (no I/O): used (bytes of its files), limit,
        segments, oldest / newest (ns of the first and the last record written; None:
        none yet), records (the next record number - 1), open_sessions, paused ("" or
        why: disk-low | write-error), error (the reason as text), totals (since the store
        opened: written, the bytes of blocks written; gaps, the GAP records written, and
        the bytes / frames / records they said were not recorded)."""
        return dict(self._stat)

    @property
    def recording(self) -> bool:
        return not self._closing

    def close(self, timeout: float = 30.0) -> bool:
        """Write what is queued, close the open sessions ("shutdown") and the segment,
        within `timeout` seconds: traffic still queued CLOSE_MARGIN_S before that is
        counted (a GAP "shutdown"), not written. Blocking (aclose() waits off the event
        loop); False when the writer did not end in time (a disk that hangs)."""
        with self._lock:
            # (a second call with less time left brings the end forward)
            self._close_by = min(self._close_by,
                                 time.monotonic() + max(0.0, timeout - self.CLOSE_MARGIN_S))
            if self._closing:
                closing = False
            else:
                self._closing = closing = True
        if closing:
            self._q.append(None)
        self._kick()
        return self._finished.wait(timeout)

    async def aclose(self, timeout: float = 30.0) -> bool:
        return await asyncio.to_thread(self.close, timeout)

    # ---------------------------------------------------------------- caller helpers
    def _data(self, rtype: int, sid: int, data: bytes, meta: dict[str, Any]) -> None:
        if self._closing:
            return
        if data.__class__ is not bytes:
            try:   # (before the reservation: a str, a list, wider items are no bytes)
                data = _as_bytes(data)
            except TypeError as e:
                self._reject(e)
                return
        n = len(data)
        if not n:
            return
        if sid.__class__ is not int or not 0 <= sid <= R.SID_UNATTRIBUTED:
            sid = R.SID_UNATTRIBUTED
        cost = n + self.RECORD_COST
        if n > self.RECORD_MAX or not self._pool.reserve(self, cost):
            with self._lock:
                self._lost["bytes"] += n
            return
        if meta:
            self._put((_META, rtype, self._wall(), sid, data, meta))
        else:
            self._put((_REC, rtype, self._wall(), sid, data))

    def _job(self, fn: Callable[[], Any]) -> concurrent.futures.Future:
        job = _Job(fn)
        with self._lock:
            if self._done:
                return _done_future()
            self._q.append(job)
        self._kick()
        return job.future

    def _put_control(self, item: Any) -> bool:
        """Queue a control record (session, line event, gap): they have a budget of their
        own (WriterPool.reserve_control); past it one is counted (a GAP "queue-full"), False
        then."""
        if not self._pool.reserve_control(self):
            with self._lock:
                _count_out(self._lost, item)
            return False
        self._put(item)
        return True

    def _put(self, item: Any) -> None:
        """Queue a record: the writer is woken within COALESCE_S (at once once EAGER_BYTES
        of traffic wait), not for every record."""
        self._q.append(item)
        if self._done:   # (the writer ended as it was queued: nothing takes it)
            self._drain()
            return
        if self._scheduled or self._wake_pending:
            return  # (a writer has it in turn: it looks at the queue again before it stops)
        if self._queued >= self.EAGER_BYTES:
            self._kick()
        else:
            self._wake_soon()

    def _wake_soon(self) -> None:
        if not self._wake_pending:
            self._wake_pending = True
            self._pool.wake_at(self, time.monotonic() + self.COALESCE_S)

    def _kick(self) -> None:
        """Put the store in the pool's line unless it is there (or ended)."""
        if self._scheduled:
            return
        with self._lock:
            if self._scheduled or self._finished.is_set():
                return
            self._scheduled = True
        self._pool.schedule(self)

    # ================================================================ start (recovery)
    def _recover(self) -> None:
        """Read where the line's history stands (blocking; see the module docstring).
        Nothing here raises: what can't be read is left as it is and written around."""
        try:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
        except OSError:
            pass  # (the writer pauses on it and tries again)
        man = read_manifest(self.folder)
        segs = list_segments(self.folder)
        next_sid, next_no = 1, 1
        if man is not None:
            self._anchor = bytes.fromhex(man["anchor"])
            self._anchor_seq = man["anchor_seq"]
            self._created_ns = meta_int(man, "created_ns", 0) or 0
            self._dropped_notes = list(man.get("dropped") or [])[-DROPPED_NOTES:]
            if man.get("deleted") or man.get("label") != self.label or man.get("key") != self.key \
                    or not self._created_ns:   # (also one whose values were left out)
                self._manifest_dirty = True
        else:
            self._manifest_dirty = True
            if segs:
                head = self._read_head(segs[0][1])
                self._anchor = head.prev_chain if head else ZERO_CHAIN
                self._anchor_seq = segs[0][0]
                self._log(f"history {self.key}: manifest.json was missing or damaged; the "
                          f"history begins at segment {self._anchor_seq} now")
        self._created_ns = self._created_ns or self._wall()
        for seq, path in segs:
            if seq < self._anchor_seq:  # (a delete that failed before)
                self._pending.append((path, _size(path)))
        segs = [(seq, path) for seq, path in segs if seq >= self._anchor_seq]
        self._seq = segs[-1][0] if segs else self._anchor_seq - 1
        for seq, path in segs[:-1]:
            seg, meta = self._closed_segment(seq, path)
            self._closed.append(seg)
            next_sid = max(next_sid, _sid_of(meta_int(meta, "next_sid", 1)))
            next_no = max(next_no, _no_of(meta_int(meta, "next_no")))
        self._next_sid, self._next_no = next_sid, next_no
        self._chain = self._anchor
        if segs:
            self._recover_newest(*segs[-1])
            self._clock_across_stop()
        elif self._seq < self._anchor_seq - 1:
            self._seq = self._anchor_seq - 1
        self._closed_bytes = sum(s.size for s in self._closed)
        if self._unclean:
            self._skip_numbers()

    def _open_old(self, path: str) -> Any:
        """Open a segment at start. One that can't be opened for a moment (Windows: a backup
        or a scanner has it) is tried again, OPEN_WAIT_S for all of them together: to go on
        without it would break the hash chain."""
        while True:
            try:
                return open(path, "rb")
            except OSError as e:
                now = time.monotonic()
                if self._open_by is None:
                    self._open_by = now + self.OPEN_WAIT_S
                if isinstance(e, FileNotFoundError) or os.path.isdir(path) or \
                        now >= self._open_by:
                    raise
                time.sleep(0.05)

    def _read_head(self, path: str):
        try:
            with open(path, "rb") as fh:
                return parse_header(fh.read(4096))
        except (OSError, FormatError):
            return None

    def _closed_segment(self, seq: int, path: str) -> tuple[_Seg, dict[str, Any]]:
        """A segment before the newest: what the store keeps of it, and its footer's meta
        (without its block index; {} without one). One without a footer (a failed write) is
        read through."""
        try:
            with self._open_old(path) as fh:
                size = os.fstat(fh.fileno()).st_size
                head = parse_header(fh.read(4096))
                got = split_footer(file_reader(fh), size, head.length)
                if got is not None:
                    foot, m = got[0], got[0].meta
                    return _Seg(seq, path, size, head.prev_chain, meta_int(m, "min_ts"),
                                meta_int(m, "max_ts"), foot.body_end), m
                fh.seek(0)
                data = fh.read()
        except (OSError, FormatError):
            return _Seg(seq, path, _size(path), ZERO_CHAIN, None, None, known=False), {}
        blocks, end, _damaged, _why = scan_resync(data, head.length)
        meta = {"next_no": max(b.first_no + b.nrec for b in blocks)} if blocks else {}
        return _Seg(seq, path, size, head.prev_chain,
                    min((b.min_ts for b in blocks), default=None),
                    max((b.max_ts for b in blocks), default=None), end), meta

    def _chain_before_newest(self) -> bytes:
        """The chain value the newest segment follows: the segment before it's, or the
        manifest's anchor when it is the oldest kept (never zeros while one is known)."""
        if self._closed:
            return _chain_of(self._closed[-1].path)
        return self._anchor

    def _recover_newest(self, seq: int, path: str) -> None:
        """The newest segment at start: one closed cleanly is kept (a small one is written
        on), one without a footer is read through (_recover_open); one begun right before a
        power cut, with no header and no whole block on disk, is begun again in place (its
        number kept, so the chain has no hole: it goes on from the segment before it)."""
        try:
            with self._open_old(path) as fh:
                data = fh.read()
        except OSError as e:
            self._log(f"history {self.key}: segment {seq} can't be read ({e}); a new "
                      "segment begins after it")
            prev = self._chain_before_newest()
            self._closed.append(_Seg(seq, path, _size(path), prev, None, None))
            self._chain = prev
            self._unclean = True
            return
        try:
            head = parse_header(data)
            if head.seq != seq:
                raise FormatError(f"its header says it is segment {head.seq}")
        except FormatError as e:
            prev = self._chain_before_newest()
            self._unclean = True
            if resync(data, 0, -1) is None:
                self._seq = seq - 1   # (_segment_file)
                self._chain = prev
                self._log(f"history {self.key}: segment {seq} was begun but not written "
                          f"({len(data)} bytes on disk: ser2netweb did not stop cleanly); "
                          "it is begun again")
                if data:
                    self._start_records.append((_JSON, R.GAP, self._wall(), 0, {
                        "why": "torn-tail", "bytes_on_disk": len(data), "seq": seq,
                        "error": str(e), "mono_ns": self._ref()}))
                return
            self._log(f"history {self.key}: segment {seq} can't be read ({e}); it is kept "
                      "as it is, a new segment begins after it")
            self._closed.append(_Seg(seq, path, len(data), prev, None, None, len(data)))
            self._chain = chain_next(prev, hashlib.sha256(data).digest())
            return
        foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
        if foot is not None:
            self._recover_closed(seq, path, data, head, foot)
        else:
            self._recover_open(seq, path, data, head)

    def _recover_closed(self, seq: int, path: str, data: bytes, head: Any, foot: Any) -> None:
        """The newest segment has its footer: a small one is written on (the footer cut
        off) instead of beginning a segment for every restart; a larger one, one of an
        older format or one with a damaged block is kept as it is (a footer is never cut
        off a segment with a damaged block)."""
        m = foot.meta
        closed, closed_ref = meta_int(m, "closed_ns"), meta_int(m, "closed_ref_ns")
        if closed and closed_ref is not None:   # (the clocks when it was closed)
            self._last_clock = (closed, closed_ref, str(m.get("boot") or ""))
        self._next_sid = max(self._next_sid, _sid_of(meta_int(m, "next_sid", 1)))
        self._next_no = max(self._next_no, _no_of(meta_int(m, "next_no")))
        try:
            blocks: Optional[list[BlockRef]] = footer_blocks(m)
        except FormatError:
            blocks = None
        got = None
        if blocks is not None and foot.body_end <= self.REOPEN_MAX and head.fmt == FORMAT:
            got = self._replay(data, head, blocks)
            if not got.damaged:
                self._take_over(seq, path, data, head, blocks, foot.body_end, got)
                self._reopen = (path, foot.body_end)
                self._close_left_open(got.max_ts, "shutdown")
                return
        self._closed.append(_Seg(seq, path, len(data), head.prev_chain, meta_int(m, "min_ts"),
                                 meta_int(m, "max_ts"), foot.body_end))
        self._last_ts = blocks[-1].max_ts if blocks else meta_int(m, "max_ts")
        self._chain = foot.chain
        self._seq = seq
        if got is not None:   # (a damaged block)
            self._sessions = got.sessions
            self._next_no = max(self._next_no, got.next_no)
            self._next_sid = max(self._next_sid, got.next_sid)
            self._note_damage(seq, [(r.offset, BLOCK_HEAD_LEN + r.comp_len) for r in got.damaged],
                              got.max_ts)
        else:
            self._sessions = _sessions_of(m.get("open_sessions"))
        self._close_left_open(meta_int(m, "max_ts"))

    def _recover_open(self, seq: int, path: str, data: bytes, head: Any) -> None:
        """The newest segment has no footer (a crash, a power cut): read through. A torn
        tail (nothing whole after the last whole block) is cut off and the segment is
        written on; damage with whole blocks after it is kept: the segment is closed as it
        is (its footer lists every whole block, the damage stays for verify to find) and a
        new one begins. The sessions it left open are closed "unclean-stop"."""
        self._unclean = True
        blocks, end, damaged, why = scan_resync(data, head.length)
        got = self._replay(data, head, blocks)
        self._last_clock = got.clock
        damaged += [(r.offset, BLOCK_HEAD_LEN + r.comp_len) for r in got.damaged]
        self._take_over(seq, path, data, head, blocks, end, got)
        self._reopen = (path, end)
        self._reopen_close = head.fmt != FORMAT or bool(damaged)
        cut = len(data) - end
        if cut:
            self._log(f"history {self.key}: segment {seq} was not closed (ser2netweb did not "
                      f"stop cleanly); {cut} bytes at its end were cut off"
                      + (f" ({why})" if why else ""))
            self._start_records.append((_JSON, R.GAP, got.max_ts or self._wall(), 0,
                                        {"why": "torn-tail", "bytes_on_disk": cut,
                                         "seq": seq, "error": why, "mono_ns": self._ref()}))
        if damaged:
            self._note_damage(seq, damaged, got.max_ts)
        self._close_left_open(got.max_ts, "unclean-stop")

    def _note_damage(self, seq: int, damaged: list[tuple[int, int]], ts: Optional[int]) -> None:
        total = sum(n for _o, n in damaged)
        self._log(f"history {self.key}: segment {seq} has {len(damaged)} damaged place(s) "
                  f"({total} bytes); the blocks after them are kept, a new segment begins")
        self._start_records.append((_JSON, R.GAP, ts or self._wall(), 0, {
            "why": "damaged", "seq": seq, "bytes_on_disk": total,
            "at": [o for o, _n in damaged[:20]], "mono_ns": self._ref()}))

    def _replay(self, data: bytes, head: Any, blocks: list[BlockRef]) -> "_Replay":
        """The records of a segment's blocks read through: the sessions open at its end,
        its session index, the ids and numbers it used. A block that can't be read is
        skipped (in .damaged)."""
        got = _Replay(self._next_sid)
        for ref in blocks:
            try:
                recs = block_records(data, ref.offset, ref, head.fmt)
            except FormatError:
                got.damaged.append(ref)
                continue
            for i, (rtype, ts, sid, payload) in enumerate(recs):
                got.counts[rtype] += 1
                if rtype == R.SNAPSHOT:
                    attrs = R.Event(0, ts, rtype, sid, payload).attrs
                    got.sessions = _sessions_of(attrs.get("sessions"))
                    got.next_sid = max(got.next_sid, _sid_of(meta_int(attrs, "next_sid", 1)))
                    got.saw_clock(ts, attrs)
                elif rtype == R.CLOCK:
                    attrs = R.Event(0, ts, rtype, sid, payload).attrs
                    got.saw_clock(meta_int(attrs, "wall_ns"), attrs)
                elif rtype == R.SESSION_OPEN:
                    attrs = dict(R.Event(0, ts, rtype, sid, payload).attrs)
                    attrs.pop("mono_ns", None)
                    got.sessions[sid] = {"ts": ts, **attrs}
                    got.keys.append(sid * 2)
                    got.nos.append(ref.first_no + i)
                    got.opens += 1
                    got.next_sid = max(got.next_sid, _sid_of(sid + 1))
                elif rtype == R.SESSION_CLOSE:
                    got.sessions.pop(sid, None)
                    got.keys.append(sid * 2 + 1)
                    got.nos.append(ref.first_no + i)
            got.min_ts = ref.min_ts if got.min_ts is None else min(got.min_ts, ref.min_ts)
            got.max_ts = ref.max_ts if got.max_ts is None else max(got.max_ts, ref.max_ts)
        got.next_no = max((ref.first_no + ref.nrec for ref in blocks), default=0)
        return got

    def _take_over(self, seq: int, path: str, data: bytes, head: Any, blocks: list[BlockRef],
                   end: int, got: "_Replay") -> None:
        """The newest segment becomes the one being written (up to `end`)."""
        self._seq = seq
        self._seg_path = path
        self._seg_size = end
        self._seg_hash = hashlib.sha256(data[:end])
        self._seg_prev = head.prev_chain
        self._chain = head.prev_chain
        self._seg_created = head.created_ns
        self._seg_index = list(blocks)
        self._seg_first_no = blocks[0].first_no if blocks else self._next_no
        self._seg_counts = got.counts
        self._seg_sx_keys, self._seg_sx_nos, self._seg_opens = got.keys, got.nos, got.opens
        self._seg_min_ts, self._seg_max_ts = got.min_ts, got.max_ts
        self._last_ts = blocks[-1].max_ts if blocks else None
        self._next_no = max(self._next_no, got.next_no)
        self._next_sid = max(self._next_sid, got.next_sid)
        self._sessions = got.sessions

    def _skip_numbers(self) -> None:
        """After an unclean stop the record numbers and session ids handed out last may
        not have reached the disk while a reader saw them (a follow-mode client's cursor,
        a session shown): the next ones begin NO_MARGIN / SID_MARGIN further on, and a MARK
        record says which were skipped."""
        no, sid = self._next_no, self._next_sid
        self._next_no += self.NO_MARGIN
        self._next_sid = _sid_of(sid + self.SID_MARGIN) if sid + self.SID_MARGIN <= R.SID_LAST \
            else 1
        self._start_records.append((_JSON, R.MARK, self._wall(), 0, {
            "why": "unclean-stop", "skipped_no": [no, self._next_no - 1],
            "skipped_sid": [sid, self._next_sid - 1], "mono_ns": self._ref()}))

    def _close_left_open(self, ts: Optional[int], reason: str = "unclean-stop") -> None:
        """SESSION_CLOSE records (written first) for the sessions the history found open."""
        for sid in sorted(self._sessions):
            self._start_records.append((_CLOSE, ts or self._wall(), sid,
                                        {"reason": reason, "mono_ns": self._ref()}))

    # ================================================================ the writer's turn
    def _work(self) -> None:
        """One turn of a pool thread at this store: up to BATCH queued items, then what is
        due (a flush, a retry, a delete to try again); back in the pool's line while more
        wait, else woken by the pool when the next thing is due."""
        if self._finished.is_set():
            return
        self._wake_pending = False
        self._slice_end = time.perf_counter() + self.YIELD_EVERY_S
        if not self._begun:
            self._begun = True
            try:
                self._start_writing()
            except Exception as e:
                self._failed(e)
            for item in self._start_records:
                try:
                    self._take(item)
                except Exception as e:
                    self._failed(e)
            self._start_records = []
        batch: list[Any] = []
        q = self._q
        while len(batch) < self.BATCH:
            try:
                batch.append(q.popleft())
            except IndexError:
                break
        freed = control = 0
        stop = False
        if self._closing and not self._dropping and time.monotonic() >= self._close_by:
            self._dropping = True   # (close()'s time is nearly up: traffic is counted)
            if not self._paused:
                self._missed_since = self._wall()
        # (never let a failure end the history unnoticed: a failed write pauses it, and
        # the items after it are counted or held; an item that can't be encoded is left
        # out and counted)
        try:
            self._look_at_clock()
            self._note_lost()
        except Exception as e:
            self._failed(e)
        for n, item in enumerate(batch):
            if self._closing and not self._dropping and time.monotonic() >= self._close_by:
                self._dropping = True   # (also within a long turn: a slow disk)
                if not self._paused:
                    self._missed_since = self._wall()
            try:
                if item is None:
                    stop = True
                elif isinstance(item, _Job):
                    if not self._paused:
                        try:   # (what was lost so far is said before a flush, a head)
                            self._note_lost()
                            self._seal()
                        except Exception as e:
                            self._failed(e)
                    item.run(self._failed)
                else:
                    freed += self._cost(item)
                    if item[0] in _CONTROL:
                        control += 1
                    self._take(item)
            except OSError as e:
                self._failed(e)
            except Exception as e:
                self._bad_item(e)
            if n & 63 == 63:   # (a big item breathes inside: a batch, a CAN hand-over)
                self._breathe()
        try:
            self._tick()
        except Exception as e:
            self._failed(e)
        if freed:
            self._pool.release(self, freed)
        if control:
            self._pool.release_control(self, control)
        if stop:
            self._shutdown()
            return
        with self._lock:
            again = bool(q)
            if not again:
                self._scheduled = False
        if again:
            self._pool.schedule(self)
            return
        if q:   # (queued while it stopped: _put saw it scheduled)
            self._wake_soon()
        wait = self._timeout()
        if wait is not None:
            self._pool.wake_at(self, time.monotonic() + wait)

    def _timeout(self) -> Optional[float]:
        now = time.monotonic()
        waits = []
        if self._paused:
            waits.append(self._retry_at - now)
        elif self._blk_n:
            waits.append(self._blk_since + self.FLUSH_S - now)
        if self._pending:
            waits.append(self.RETRY_S)
        return max(0.0, min(waits)) if waits else None

    def _cost(self, item: tuple) -> int:
        kind = item[0]
        if kind == _REC or kind == _META:
            return len(item[4]) + self.RECORD_COST
        if kind == _CAN or kind == _CANMIX:
            return len(item[1]) * self.FRAME_COST
        if kind == _BATCH:
            return item[2]
        return 0

    def _take(self, item: tuple) -> None:
        """One queued item into the block (or, while paused, counted or held)."""
        kind = item[0]
        if kind == _ENDED:
            self._end_unsaid(item[1])
            return
        if self._paused or self._dropping:
            self._miss(item)
            return
        if kind == _REC:
            _k, rtype, ts, sid, payload = item
            if sid and sid not in self._sessions:
                sid = R.SID_UNATTRIBUTED   # (no session of this store: a stale id)
            self._add1(rtype, ts, sid, payload)
            if len(self._raw) >= self.BLOCK_RAW_MAX:
                self._seal()
                self._after_write()
            return
        if kind == _CAN:
            self._take_can(item[1], item[2], item[3])
            return
        if kind == _CANMIX:
            self._take_mixed(item[1], item[2], item[3])
            return
        if kind == _META:
            _k, rtype, ts, sid, payload, meta = item
            if sid and sid not in self._sessions:
                sid = R.SID_UNATTRIBUTED
            self._add(R.META, ts, sid, R.json_payload(meta))
            self._add(rtype, ts, sid, payload)
        elif kind == _OPEN:
            _k, ts, sid, attrs = item
            payload, attrs = self._json(attrs)
            self._blk_sess.append((self._blk_n, 0, sid))
            self._add(R.SESSION_OPEN, ts, sid, payload)
            self._sessions[sid] = {"ts": ts, **{k: v for k, v in attrs.items()
                                                if k != "mono_ns"}}
            if sid in self._ended:   # (it ended while its open was held)
                self._ended.discard(sid)
                self._sessions.pop(sid)
            # (no _next_sid from it: open_session handed it out after _recover set where the
            # ids go on - one above _next_sid is from before the ids went round to 1, and
            # its successor would hand out SID_UNATTRIBUTED or an id given already)
        elif kind == _CLOSE:
            _k, ts, sid, attrs = item
            payload, attrs = self._json(attrs)
            self._blk_sess.append((self._blk_n, 1, sid))
            self._add(R.SESSION_CLOSE, ts, sid, payload)
            self._sessions.pop(sid, None)
        elif kind == _JSON or kind == _OWN:
            _k, rtype, ts, sid, attrs = item
            payload, attrs = self._json(attrs)
            self._add(rtype, ts, sid, payload)
            if rtype == R.GAP:
                self._gap_taken(attrs, kind == _OWN)
        elif kind == _BATCH:
            self._take_batch(item[1], item[3])
            return
        elif kind == _SETTINGS:
            self.settings = item[1]
            return
        if len(self._raw) >= self.BLOCK_RAW_MAX:
            self._seal()
            self._after_write()

    def _gap_taken(self, attrs: dict[str, Any], own: bool) -> None:
        """A GAP record went into the block. What one of the store's own says is said again
        by the next one when the block can't be written: it is no record lost itself."""
        gap = self._blk_gap
        for i, n in enumerate(_missing(attrs)):
            gap[i] += n
        gap[3] += 1
        if own:
            self._blk_loss[2] -= 1
            since = meta_int(attrs, "since_ns", 0) or 0
            if since and (not self._blk_gap_since or since < self._blk_gap_since):
                self._blk_gap_since = since

    def _add(self, rtype: int, ts: int, sid: int, payload: bytes, n: int = 1,
             lo: Optional[int] = None, hi: Optional[int] = None,
             counted: Optional[int] = None) -> None:
        """One record into the block being collected (n: the records it stands for, lo /
        hi: the times they span; counted: the type they count as)."""
        lo = ts if lo is None else lo
        hi = ts if hi is None else hi
        if not (ts.__class__ is int and -I64 <= lo <= hi < I64 and -I64 <= ts < I64):
            raise ValueError(f"a record time {ts!r} out of range")   # (nothing changed yet)
        if not self._blk_n:
            self._raw = R.block_start(ts)
            self._blk_base, self._blk_lo, self._blk_hi = ts, lo, hi
            self._blk_since = time.monotonic()
        else:
            if lo < self._blk_lo:
                self._blk_lo = lo
            if hi > self._blk_hi:
                self._blk_hi = hi
        R.put_record(self._raw, rtype, ts - self._blk_base, sid, payload)
        self._blk_n += n
        t = rtype if counted is None else counted
        self._blk_types[t] += n
        if t in R.CAN_TYPES:
            self._blk_loss[1] += n
        elif t in R.DATA_TYPES:
            self._blk_loss[0] += len(payload)
        else:
            self._blk_loss[2] += n

    def _add1(self, rtype: int, ts: int, sid: int, payload: bytes) -> None:
        """_add() of one data record (TO_DEVICE, FROM_DEVICE, PAIR): the serial lines'
        path, kept short."""
        if self._blk_n:
            if ts < self._blk_lo:
                self._blk_lo = ts
            elif ts > self._blk_hi:
                self._blk_hi = ts
        else:
            self._raw = R.block_start(ts)
            self._blk_base = self._blk_lo = self._blk_hi = ts
            self._blk_since = time.monotonic()
        R.put_record(self._raw, rtype, ts - self._blk_base, sid, payload)
        self._blk_n += 1
        self._blk_types[rtype] += 1
        self._blk_loss[0] += len(payload)

    def _take_batch(self, records: list, m: int) -> None:
        """data_batch()'s records into the block (taken by steady time m: _fix)."""
        cap = self.BLOCK_RAW_MAX
        lo, hi = self._window(m)
        sessions = self._sessions
        for i, rec in enumerate(records):
            try:
                rtype, ts, sid, payload, meta = rec
                if not lo <= ts <= hi:
                    ts = self._fixed(ts, m)
                if sid and sid not in sessions and sid != R.SID_UNATTRIBUTED:
                    sid = R.SID_UNATTRIBUTED   # (no session of this store: a stale id)
                if len(payload) > self.RECORD_MAX:
                    raise ValueError(f"a record of {len(payload)} bytes")
                if meta:
                    if sid.__class__ is not int or not 0 <= sid <= R.SID_UNATTRIBUTED:
                        raise ValueError(f"session id {sid!r}")
                    self._add(R.META, ts, sid, R.json_payload(meta))
                self._add1(rtype, ts, sid, payload)
            except (TypeError, ValueError, OverflowError, struct.error) as e:
                self._bad_item(e)
                continue
            if len(self._raw) >= cap:
                try:
                    self._seal()
                    self._after_write()
                except Exception:   # (the ones not taken yet are counted as missed)
                    self._missed["bytes"] += sum(len(r[3]) for r in records[i + 1:])
                    raise
            if i & 63 == 63:
                self._breathe()

    def _mark_offset(self, offset: Optional[int], ts: int) -> None:
        """An OFFSET record before CAN records whose offset differs from the block's (at a
        checked time, `ts`; it moves no time range of a block already begun)."""
        if offset == self._blk_off:   # (a new block's is None)
            return
        payload = b"" if offset is None else _I64.pack(offset)
        if self._blk_n:
            self._add(R.OFFSET, ts, 0, payload, 1, self._blk_lo, self._blk_hi)
        else:
            self._add(R.OFFSET, ts, 0, payload)
        self._blk_off = offset

    def _frames_only(self, items: Any) -> tuple:
        """The items of a CAN hand-over that are frames; each other one counted."""
        out = []
        for f in items:
            if (getattr(f, "ts", None).__class__ is int and isinstance(getattr(f, "can_id", None), int)
                    and isinstance(getattr(f, "flags", None), int)
                    and isinstance(getattr(f, "data", None), (bytes, bytearray))):
                out.append(f)
            else:
                self._bad_item(TypeError(f"not a CAN frame: {type(f).__name__}"))
        return tuple(out)

    def _take_can(self, frames: tuple, m: int, offset: Optional[int] = None) -> None:
        """The frames of a can_rx() hand-over (received by steady time m: their stamps are
        checked by _fix): CAN_RX_BATCH records of CAN_PIECE frames at most (a frame the
        columns can't hold, or a piece with a stamp _fix changes: a CAN_RX record each);
        their offset (offset_ns) in an OFFSET record when it is not the block's."""
        step = self.CAN_PIECE
        lo, hi = self._window(m)
        for i in range(0, len(frames), step):
            piece = frames[i:i + step]
            try:
                t0 = piece[0].ts
                enc = R.can_batch_payload(piece, t0)
            except (TypeError, ValueError, AttributeError, OverflowError, struct.error):
                piece = self._frames_only(piece)   # (an item that is no frame: counted)
                if not piece:
                    continue
                t0 = piece[0].ts
                enc = R.can_batch_payload(piece, t0)
            times = None
            if enc is None or enc[1] < lo or enc[2] > hi:
                times = [f.ts if lo <= f.ts <= hi else self._fixed(f.ts, m) for f in piece]
                if enc is not None and all(t == f.ts for t, f in zip(times, piece, strict=True)):
                    times = None   # (each fits an offset of its time: a step among them)
                elif enc is not None:
                    enc = None
            times = times or [f.ts for f in piece]
            self._mark_offset(offset, times[0])
            if enc is None:
                for f, t in zip(piece, times, strict=True):
                    self._add(R.CAN_RX, t, 0, R.can_payload(
                        f.can_id, f.flags, f.data, getattr(f, "length", 0)))
            else:
                payload, p_lo, p_hi = enc
                self._add(R.CAN_RX_BATCH, t0, 0, payload, len(piece), p_lo, p_hi, R.CAN_RX)
            if len(self._raw) >= self.BLOCK_RAW_MAX:
                try:
                    self._seal()
                    self._after_write()
                except Exception:
                    self._missed["frames"] += len(frames) - i - len(piece)  # (not taken yet)
                    raise
            self._breathe()

    def _fixed(self, t: int, m: int) -> int:
        """_fix() in the writer: a time it changes is counted (totals "clamped")."""
        fixed = self._fix(t, m)
        if fixed != t:
            self._totals["clamped"] += 1
        return fixed

    def _take_mixed(self, items: tuple, m: int, offset: Optional[int] = None) -> None:
        """offer_can()'s and offer_can_tx_many()'s items: runs of received frames as
        _take_can, a sent frame's result as a CAN_TX record (an item that is none is left
        out and counted: _bad_item)."""
        run: list[Any] = []
        lo, hi = self._window(m)
        now_ts = m + self._offset_at(m)   # (a TxRequest's: when it was handed over)
        sessions, tx_payload = self._sessions, R.can_tx_payload
        for n, item in enumerate(items):
            if len(item) != 3:
                run.append(item)
                continue
            if run:
                try:
                    self._take_can(tuple(run), m, offset)
                except Exception:   # (it counted its own: this one and those after it)
                    self._missed["frames"] += len(items) - n
                    raise
                run = []
            try:
                sid, frame, result = item
                ts = getattr(frame, "ts", 0) or now_ts
                if not lo <= ts <= hi:
                    ts = self._fixed(ts, m)
                if offset != self._blk_off:
                    self._mark_offset(offset, ts)
                payload = tx_payload(result, frame.can_id, frame.flags, frame.data,
                                     getattr(frame, "length", 0))
                if sid.__class__ is not int or not (sid == 0 or sid in sessions):
                    sid = R.SID_UNATTRIBUTED   # (no session of this store, no u32)
                self._add(R.CAN_TX, ts, sid, payload)
            except (TypeError, ValueError, AttributeError, OverflowError, struct.error) as e:
                self._bad_item(e)
                continue
            if n & 15 == 15:   # (a run of results breathes: time-based, cheap to ask)
                self._breathe()
            if len(self._raw) >= self.BLOCK_RAW_MAX:
                try:
                    self._seal()
                    self._after_write()
                except Exception:   # (the ones not taken yet are counted as missed)
                    self._missed["frames"] += len(items) - n - 1
                    raise
        if run:
            self._take_can(tuple(run), m, offset)

    def _breathe(self) -> None:
        """After YIELD_EVERY_S of work in a row, sleep YIELD_S: the GIL goes to the threads
        that wait for it (a mere release would mostly be taken back at once). Not while
        the writer is behind (a quarter of the line's share or of the pool's budget
        queued): then it keeps up first. Where a timer can't sleep that short (each sleep
        takes over YIELD_COARSE_S) it sleeps 0."""
        now = time.perf_counter()
        if now >= self._slice_end:
            pool = self._pool
            if self._queued < pool.line_max // 4 and pool.queued < pool.budget // 4:
                time.sleep(self._yield_s)
                after = time.perf_counter()
                if after - now > self.YIELD_COARSE_S:   # (a coarse timer: Windows, ~1-16 ms)
                    self._coarse += 1
                    if self._coarse >= 8:
                        self._yield_s = 0.0   # (sleep(0) still lets the others run)
                else:
                    self._coarse = 0
                now = after
            self._slice_end = now + self.YIELD_EVERY_S

    def _reset_block(self) -> None:
        self._raw = bytearray()
        self._blk_n = 0
        self._blk_types = [0] * 16
        self._blk_loss = [0, 0, 0]
        self._blk_gap = [0, 0, 0, 0]
        self._blk_gap_since = 0
        self._blk_sess = []
        self._blk_off = None

    def _miss(self, item: tuple) -> None:
        """While paused: traffic is counted, the records that say who did what are held."""
        kind = item[0]
        if kind == _SETTINGS:
            self.settings = item[1]
        elif kind in _HELD:
            if len(self._held) < self.HELD_MAX:
                self._held.append(item)
                if kind == _OPEN:
                    self._held_opens.add(item[2])
                elif kind == _CLOSE:
                    self._held_opens.discard(item[2])
            else:
                _count_out(self._missed, item)
                if kind == _CLOSE:
                    self._end_unsaid(item[2])
        elif kind == _CAN or kind == _CANMIX:
            self._missed["frames"] += len(item[1])
        elif kind == _BATCH:
            self._missed["bytes"] += sum(len(r[3]) for r in item[1])
        else:
            self._missed["bytes"] += len(item[4])

    def _end_unsaid(self, sid: int) -> None:
        """A session ended and there was no room for its close record: the next SNAPSHOT no
        longer lists it, so readers show it ended ("not-recorded"), not open for good."""
        if self._sessions.pop(sid, None) is not None:
            self._update_stat()
        elif sid in self._held_opens:
            self._held_opens.discard(sid)
            self._ended.add(sid)

    def _control(self, rtype: int, attrs: dict[str, Any], sid: int = 0,
                 ts: Optional[int] = None) -> None:
        """A record of the store's own (GAP, CLOCK, MARK, LINE_EVENT), with mono_ns."""
        attrs = {**attrs, "mono_ns": self._ref()}
        self._take((_OWN, rtype, self._wall() if ts is None else ts, sid, attrs))

    def _note_lost(self) -> None:
        """A GAP record for traffic the queue had no room for (since the last one), and
        one for the items that could not be encoded."""
        with self._lock:
            rejected, rejected_error = self._rejected, self._rejected_error
            self._rejected, self._rejected_error = 0, ""
            times, self._rejected_times = self._rejected_times, 0
        if times:
            self._totals["clamped"] += times
        if rejected:
            self._bad += rejected
            self._bad_error = self._bad_error or rejected_error
        if self._bad:
            bad, error, self._bad, self._bad_error = self._bad, self._bad_error, 0, ""
            self._control(R.GAP, {"why": "bad-record", "records": bad, "error": error})
        with self._lock:
            lost = self._lost
            if not any(lost.values()):
                return
            self._lost = {"bytes": 0, "frames": 0, "records": 0}
        self._control(R.GAP, {"why": "queue-full", **{k: v for k, v in lost.items() if v}})

    def _bad_item(self, e: BaseException) -> None:
        """An item that could not be encoded (a session id that is no u32, meta or details
        that are no JSON): left out and counted; the next turn writes a GAP "bad-record"
        (the store does not pause for it)."""
        self._bad += 1
        self._bad_error = f"{type(e).__name__}: {e}"[:200]
        self._log_bad(f"history {self.key}: a record could not be written ({self._bad_error})")

    def _json(self, attrs: dict[str, Any]) -> tuple[bytes, dict[str, Any]]:
        """A control record's payload (and the attrs it holds): past JSON_MAX, only the
        short values are kept, with "truncated": the length it had."""
        payload = R.json_payload(attrs)
        if len(payload) <= self.JSON_MAX:
            return payload, attrs
        short = {k: v for k, v in attrs.items() if isinstance(k, str) and (
            v is None or isinstance(v, (bool, int, float)) or isinstance(v, str) and len(v) <= 256)}
        short["truncated"] = len(payload)
        out = R.json_payload(short)
        if len(out) > self.JSON_MAX:
            short = {"truncated": len(payload), "mono_ns": attrs.get("mono_ns")}
            out = R.json_payload(short)
        return out, short

    def _look_at_clock(self) -> None:
        wall, ref = self._wall(), self._ref()
        last, self._clock = self._clock, (wall, ref)
        if last is None:
            return
        step = (wall - last[0]) - (ref - last[1])
        if abs(step) < self.STEP_MIN_NS:
            return
        self._offsets = (self._offsets + [(last[1], ref, wall - ref)])[-self.OFFSETS_MAX:]
        if not self._paused:
            try:
                self._seal()  # (no block spans the step)
            except Exception as e:
                # (paused now: the CLOCK record below is held as one said while paused,
                # and written after the GAP - the step is never noticed again)
                self._failed(e)
        # (the step happened between ref_from_ns and ref_ns; a control record's ts - mono_ns
        # is offset_before_ns or offset_after_ns: the side of the step it is on)
        self._control(R.CLOCK, {"step_ns": step, "wall_ns": wall, "ref_ns": ref,
                                "ref_from_ns": last[1], "offset_before_ns": last[0] - last[1],
                                "offset_after_ns": wall - ref, "ref": clockwatch.REFERENCE,
                                "boot": clockwatch.boot_id()},
                      ts=wall)

    def _clock_across_stop(self) -> None:
        """At start: a step of the wall clock while ser2netweb was stopped gets a CLOCK
        record, as one noticed while running does. The wall and steady times the last run
        left (its newest segment's footer, else its newest SNAPSHOT or CLOCK record) are
        compared with now; only within the same boot, since the steady clock counts from it
        (no boot id, as on Windows: not compared)."""
        last, self._last_clock = self._last_clock, None
        boot = clockwatch.boot_id()
        if last is None or not boot or last[2] != boot:
            return
        wall0, ref0 = last[0], last[1]
        wall, ref = self._wall(), self._ref()
        step = (wall - wall0) - (ref - ref0)
        if ref < ref0 or abs(step) < self.STEP_MIN_NS:
            return
        self._start_records.append((_JSON, R.CLOCK, wall, 0, {
            "step_ns": step, "wall_ns": wall, "ref_ns": ref, "ref_from_ns": ref0,
            "offset_before_ns": wall0 - ref0, "offset_after_ns": wall - ref,
            "ref": clockwatch.REFERENCE, "boot": boot, "restart": True, "mono_ns": ref}))

    def _tick(self) -> None:
        now = time.monotonic()
        if self._paused:
            if now >= self._retry_at:
                self._try_resume()
            return
        if self._blk_n and now >= self._blk_since + self.FLUSH_S:
            self._seal()
            self._after_write()
        if self._pending:
            self._delete_pending()

    # ---------------------------------------------------------------- writing
    def _start_writing(self) -> None:
        """Open the segment to write: the newest one again (recovery), or a new one.
        Raises OSError (storage.LowSpace: the disk is almost full)."""
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        self._ensure_space(resuming=self._low_space)
        self._unchecked = 0
        if self._reopen is not None:
            path, end = self._reopen
            fh = open(path, "r+b")
            try:
                fh.truncate(end)
                fh.seek(end)
            except BaseException:
                fh.close()
                raise
            self._fh = fh
            self._reopen = None
            if self._manifest_dirty:
                self._write_manifest()
            if self._reopen_close:
                self._reopen_close = False
                self._finalize()
                self._new_segment()
            elif self._seg_size >= self._seg_target():
                self._roll()
        else:
            if self._manifest_dirty:
                self._write_manifest()
            self._new_segment()
        self._low_space = False

    def _ensure_space(self, resuming: bool = False) -> None:
        """Below the free-space floor, have the pool delete the oldest segments of all
        lines; raises storage.LowSpace when that finds nothing more to delete."""
        try:
            storage.check_history_space(self.folder, resuming=resuming,
                                        credit=self._pool.held())
        except storage.LowSpace:
            if not self._pool.make_room(self.folder):
                raise

    def _seg_target(self) -> int:
        return min(self._segment_bytes, max(self.SEGMENT_MIN, self._limit_now // 8))

    @staticmethod
    def _segment_file(path: str) -> tuple[Any, bool]:
        """A new segment's file, and whether it was made now. One that is there with no whole
        block in it is begun again in place: a segment begun right before a power cut
        (_recover_newest), or a header whose write failed and whose file could not be
        deleted. Raises OSError (FileExistsError: it holds records)."""
        try:
            return open(path, "xb"), True
        except FileExistsError:
            if not _nothing_whole(path):
                raise
        return open(path, "r+b"), False

    def _new_segment(self) -> None:
        seq = max(self._seq + 1, self._anchor_seq)
        path = os.path.join(self.folder, segment_name(seq))
        created = self._wall()
        header = build_header(self.key, seq, created, self._chain)
        fh, made = self._segment_file(path)
        try:
            if not made:
                fh.truncate(0)
            fh.write(header)
            fh.flush()
        except BaseException:
            with contextlib.suppress(OSError):   # (it writes what it still holds once more:
                fh.close()                       # that fails as well, the file is closed)
            if made:
                with contextlib.suppress(OSError):
                    os.remove(path)
            raise
        with self._segs:
            self._fh = fh
            self._seq = seq
            self._seg_path = path
            self._seg_size = len(header)
            self._seg_hash = hashlib.sha256(header)
            self._seg_prev = self._chain
            self._seg_created = created
            self._seg_index = []
            self._seg_first_no = self._next_no
            self._seg_counts = collections.Counter()
            self._seg_sx_keys = array.array("q")
            self._seg_sx_nos = array.array("q")
            self._seg_opens = 0
            self._seg_min_ts = self._seg_max_ts = None
        held = None
        if self._blk_n:  # (never so: every caller writes its block first)
            held = (self._raw, self._blk_n, self._blk_base, self._blk_lo, self._blk_hi,
                    self._blk_since, self._blk_types, self._blk_loss, self._blk_gap,
                    self._blk_gap_since, self._blk_sess, self._blk_off)
            self._reset_block()
        self._add(R.SNAPSHOT, created, 0, R.json_payload(self._snapshot(seq)))
        self._seal()
        # (on disk before anything is written into it: a power cut can't leave the newest
        # segment without its header while the one before it is closed)
        os.fsync(fh.fileno())
        _fsync_dir(self.folder)
        if held is not None:
            (self._raw, self._blk_n, self._blk_base, self._blk_lo, self._blk_hi,
             self._blk_since, self._blk_types, self._blk_loss, self._blk_gap,
             self._blk_gap_since, self._blk_sess, self._blk_off) = held

    def _snapshot(self, seq: int) -> dict[str, Any]:
        with self._lock:
            next_sid = self._next_sid
        return {"line": self.key, "label": self.label, "kind": self.kind, "seq": seq,
                "ref_ns": self._ref(), "ref": clockwatch.REFERENCE,
                "boot": clockwatch.boot_id(), "next_sid": next_sid, "limit": self._limit_now,
                "settings": self.settings,
                "sessions": {str(sid): s for sid, s in sorted(self._sessions.items())}}

    def _seal(self) -> None:
        """Write the block collected so far. Raises OSError (the records are lost then,
        and counted by _failed)."""
        if not self._blk_n:
            return
        if self._fh is None:
            raise OSError(f"no segment of {self.key} is open")
        if self._unchecked >= self.SPACE_CHECK_BYTES:
            self._unchecked = 0
            self._ensure_space()
        raw, lo, hi = self._raw, self._blk_lo, self._blk_hi
        first_no, n = self._next_no, self._blk_n
        mono = self._ref()
        block = build_block(raw, lo, hi, mono, first_no, n)
        offset = self._seg_size
        self._fh.write(block)
        self._fh.flush()
        # (counted only once it is written)
        self._seg_hash.update(block)
        self._seg_size += len(block)
        self._totals["written"] += len(block)
        if self._blk_gap[3]:
            for key, amount in zip((*_UNITS, "gaps"), self._blk_gap, strict=True):
                self._totals[key] += amount
        self._unchecked += len(block)
        self._seg_index.append(BlockRef(offset, len(block) - BLOCK_HEAD_LEN, len(raw), lo, hi,
                                        mono, first_no, n))
        self._next_no += n
        for t, c in enumerate(self._blk_types):
            if c:
                self._seg_counts[t] += c
        for i, close, sid in self._blk_sess:
            self._seg_sx_keys.append(sid * 2 + close)
            self._seg_sx_nos.append(first_no + i)
            if not close:
                self._seg_opens += 1
        if self._seg_min_ts is None or lo < self._seg_min_ts:
            self._seg_min_ts = lo
        if self._seg_max_ts is None or hi > self._seg_max_ts:
            self._seg_max_ts = hi
        self._last_ts = hi
        self._reset_block()
        self._update_stat()

    def _after_write(self) -> None:
        if self._fh is not None and (self._seg_size >= self._seg_target()
                                     or self._seg_opens >= self.SESSIONS_MAX):
            self._roll()
        self._enforce_limit()

    def _roll(self) -> None:
        """Close the segment being written and begin the next one."""
        self._seal()
        self._finalize()
        self._new_segment()

    def _finalize(self) -> None:
        """Write the footer of the segment being written and close it."""
        digest = self._seg_hash.digest()
        chain = chain_next(self._seg_prev, digest)
        with self._lock:
            next_sid = self._next_sid
        meta = {"key": self.key, "seq": self._seq, "created_ns": self._seg_created,
                "closed_ns": self._wall(), "closed_ref_ns": self._ref(),
                "boot": clockwatch.boot_id(), "first_no": self._seg_first_no,
                "next_no": self._next_no, "records": self._next_no - self._seg_first_no,
                "min_ts": self._seg_min_ts, "max_ts": self._seg_max_ts,
                "next_sid": next_sid,
                "counts": {R.NAMES.get(t, str(t)): c for t, c in sorted(self._seg_counts.items())},
                "blocks": [list(b) for b in self._seg_index],
                "sx": encode_session_index(self._seg_session_index(), self._seg_first_no),
                "open_sessions": {str(s): a for s, a in sorted(self._sessions.items())}}
        footer = build_footer(meta, digest, chain)
        fh = self._fh
        fh.write(footer)
        fh.flush()
        os.fsync(fh.fileno())
        fh.close()
        self._fh = None
        with self._segs:
            self._closed.append(_Seg(self._seq, self._seg_path or "",
                                     self._seg_size + len(footer), self._seg_prev,
                                     self._seg_min_ts, self._seg_max_ts, self._seg_size))
            self._closed_bytes += self._seg_size + len(footer)
            self._chain = chain
            self._seg_path = None
        self._update_stat()

    def _seg_session_index(self):
        """The session index of the segment being written (segment.SessionIndex)."""
        entries: dict[int, list[int]] = {}
        for key, no in zip(self._seg_sx_keys, self._seg_sx_nos, strict=True):
            entry = entries.get(key >> 1)
            if entry is None:
                entry = entries[key >> 1] = [-1, -1]
            entry[key & 1] = no
        return session_index(entries)

    def _finish_left_open(self) -> None:
        """A segment a failure left open: cut back to what was written whole and closed
        with its footer; when that fails too (its file is gone), the chain goes on from
        what the writer had written into it."""
        path = self._seg_path
        if path is None or self._fh is not None:
            return
        try:
            fh = open(path, "r+b")
        except FileNotFoundError:
            fh = None
        if fh is not None:
            try:
                fh.truncate(self._seg_size)
                fh.seek(self._seg_size)
            except BaseException:
                fh.close()
                raise
            self._fh = fh
            self._finalize()
        else:
            with self._segs:
                self._chain = chain_next(self._seg_prev, self._seg_hash.digest())
                self._closed.append(_Seg(self._seq, path, 0, self._seg_prev, self._seg_min_ts,
                                         self._seg_max_ts, self._seg_size))
                self._seg_path = None
        self._reopen = None  # (a segment recovery was to write on is closed now: a new one)

    def _enforce_limit(self, user: str = "") -> None:
        """Drop the oldest segments while all of them take more than the limit (MARK)."""
        total = self._seg_size + self._closed_bytes
        if total <= self._limit_now:
            return
        if not self._closed and self._fh is not None:
            self._roll()   # (the limit was lowered below the segment being written)
            total = self._seg_size + self._closed_bytes
        n = 0
        for seg in self._closed:
            if total <= self._limit_now:
                break
            total -= seg.size
            n += 1
        dropped = self._drop_oldest(n)
        if dropped:
            self._control(R.MARK, {"why": "limit", "user": user, "limit": self._limit_now,
                                   "dropped": [s.seq for s in dropped],
                                   "anchor_seq": self._anchor_seq})
            self._update_stat()

    def _drop_oldest(self, n: int) -> list[_Seg]:
        """Drop the `n` oldest closed segments: the manifest's anchor is moved past them
        first, then their files are deleted (one in use is tried again later). Raises
        OSError when the manifest can't be written (nothing is dropped then)."""
        with self._segs:
            dropped, rest = self._closed[:n], self._closed[n:]
            if not dropped:
                return []
            if not rest and self._seg_path is None:
                raise OSError(f"the last segment of {self.key} is not dropped")
            before = (self._anchor, self._anchor_seq)
            self._anchor_seq = rest[0].seq if rest else self._seq
            self._anchor = self._seg_prev if not rest else rest[0].prev_chain \
                if rest[0].known else self._chain_between(dropped[-1], rest[0])
            try:
                self._write_manifest()
            except BaseException:
                self._anchor, self._anchor_seq = before
                raise
            self._closed = rest
            self._closed_bytes -= sum(seg.size for seg in dropped)
            self._pending += [(seg.path, seg.size) for seg in dropped]
            self._delete_pending()
        return dropped

    def _chain_between(self, before: _Seg, seg: _Seg) -> bytes:
        """The chain value `seg` follows, which could not be read at start: its header's,
        else that of the segment `before` it."""
        head = self._read_head(seg.path)
        return head.prev_chain if head is not None else _chain_of(before.path)

    def _oldest_size(self) -> int:
        """For the pool's make_room: the bytes _drop_for_room() deletes."""
        with self._segs:
            return self._closed[0].size if self._closed else 0

    def _droppable(self) -> Optional[float]:
        """For the pool's make_room: the time of the oldest record of this line's oldest
        segment when it may be dropped (the line keeps one segment), else None."""
        with self._segs:
            if not self._closed or (self._seg_path is None and len(self._closed) < 2):
                return None
            ts = self._closed[0].min_ts
            return float("-inf") if ts is None else float(ts)

    def _drop_for_room(self) -> bool:
        """For the pool's make_room (from any writer thread): drop this line's oldest
        segment, a MARK record "disk-low" follows in turn. False when it has none to
        give."""
        with self._segs:
            if self._droppable() is None:
                return False
            dropped = self._drop_oldest(1)
            anchor_seq = self._anchor_seq
        if not dropped:
            return False
        self._put((_OWN, R.MARK, self._wall(), 0, {   # (the store's own: no control budget)
            "why": "disk-low", "user": "", "dropped": [s.seq for s in dropped],
            "anchor_seq": anchor_seq, "mono_ns": self._ref()}))
        note = getattr(self._pool, "note_drop", None)
        if note is not None:   # (at most a line a minute: WriterPool.note_drop)
            note(self.key, dropped[0].seq)
        else:
            self._log(f"history {self.key}: segment {dropped[0].seq} deleted, the disk is "
                      "almost full")
        return True

    def _delete_pending(self) -> None:
        with self._segs:
            left = []
            for path, size in self._pending:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError:  # (Windows: a reader has it open; tried again later)
                    left.append((path, size))
            self._pending = left

    def _write_manifest(self) -> None:
        with self._segs:
            write_manifest(self.folder, {
                "key": self.key, "kind": self.kind, "label": self.label,
                "deleted": self.deleted, "anchor": self._anchor.hex(),
                "anchor_seq": self._anchor_seq, "created_ns": self._created_ns,
                **({"dropped": self._dropped_notes} if self._dropped_notes else {})})
            self._manifest_dirty = False

    def _chain_head(self) -> dict[str, Any]:
        if self._fh is not None:
            self._seal()
            self._fh.flush()
            os.fsync(self._fh.fileno())
        return self._head()

    def _head(self) -> dict[str, Any]:
        """chain_head() of what is on disk now (no I/O)."""
        with self._segs:
            if self._seg_path is not None and self._seg_hash is not None:
                seq, size = self._seq, self._seg_size
                chain = chain_next(self._seg_prev, self._seg_hash.copy().digest())
            elif self._closed:
                seq, size, chain = self._closed[-1].seq, self._closed[-1].body, self._chain
            else:
                seq, size, chain = self._anchor_seq - 1, 0, self._anchor
        return {"key": self.key, "seq": seq, "size": size, "chain": chain.hex(),
                "records": self._next_no - 1, "ts": self._wall()}

    def _set_manifest(self, label: Optional[str] = None,
                      deleted: Optional[bool] = None) -> None:
        if label is not None:
            self.label = label
        if deleted is not None:
            self.deleted = deleted
        self._manifest_dirty = True
        if not self._paused:
            self._write_manifest()

    def _flush(self) -> None:
        if not self._paused:
            self._seal()
            self._after_write()

    def _set_limit(self, limit: int, user: str, was: int) -> None:
        self._limit_now = limit
        event = {"what": "history-limit", "user": user, "limit": limit, "was": was}
        if self._paused:
            self._control(R.LINE_EVENT, event)
            return
        # (the segment being written is closed first when it is past the new size, so that
        # the record of the change goes into the next one: dropping the old segments for
        # the smaller size never takes it with them)
        self._seal()
        if self._fh is not None and self._seg_size >= self._seg_target():
            self._roll()
        self._control(R.LINE_EVENT, event)
        self._enforce_limit(user)
        self._update_stat()

    def _clear(self, user: str) -> None:
        if self._paused:
            raise Paused(f"the history of {self.key} can't be written now: {self.error}")
        self._seal()
        self._finalize()
        with self._segs:
            dropped = list(self._closed)
            before = (self._anchor, self._anchor_seq)
            self._anchor, self._anchor_seq = self._chain, self._seq + 1
            try:
                self._write_manifest()
            except BaseException:
                self._anchor, self._anchor_seq = before
                raise
            self._closed = []
            self._closed_bytes = 0
            self._pending += [(s.path, s.size) for s in dropped]
            self._delete_pending()
        self._new_segment()
        self._control(R.MARK, {"why": "cleared", "user": user,
                               "dropped": [s.seq for s in dropped],
                               "anchor_seq": self._anchor_seq})
        self._control(R.LINE_EVENT, {"what": "history-cleared", "user": user})
        self._seal()
        self._update_stat()

    # ---------------------------------------------------------------- pausing
    def _failed(self, e: BaseException) -> None:
        """Writing failed: the records not written are counted, and the store pauses until
        it can write again (every RETRY_S)."""
        fh, self._fh = self._fh, None
        if fh is not None:
            with contextlib.suppress(Exception):
                fh.close()
        if not self._paused:   # (a GAP lost with the block: since the pause it told of)
            self._missed_since = self._blk_gap_since or self._wall()
        # (a disk another program filled: the retry makes room from the history's own
        # oldest segments first, as below its floor)
        low = isinstance(e, storage.LowSpace) or (
            isinstance(e, OSError) and e.errno in _DISK_FULL)
        reason = (e.strerror if isinstance(e, OSError) and e.strerror else str(e)) \
            or type(e).__name__
        self._paused = "disk-low" if low else "write-error"
        self._low_space = low
        for i, unit in enumerate(_UNITS):
            self._missed[unit] += self._blk_loss[i] + self._blk_gap[i]
        self._reset_block()
        self._retry_at = time.monotonic() + self.RETRY_S
        with self._lock:
            self.error = reason
        self._update_stat()
        self._log_failure(f"history {self.key}: not written ({reason}); trying again every "
                          f"{self.RETRY_S:g} s (a gap record will say how much is missing)")

    def _try_resume(self) -> None:
        try:
            if self._low_space:
                self._ensure_space(resuming=True)
            self._finish_left_open()
            self._start_writing()
        except Exception as e:
            self._failed(e)
            return
        why, self._paused = self._paused, ""
        with self._lock:
            self.error = ""
        missed = {k: v for k, v in self._missed.items() if v}
        self._missed = {"bytes": 0, "frames": 0, "records": 0}
        self._control(R.GAP, {"why": why, "since_ns": self._missed_since, **missed})
        self._take_held()
        self._log(f"history {self.key}: written again")
        self._update_stat()

    def _take_held(self) -> None:
        """Write the records held while paused, in their order. Raises OSError when that
        fails again: the ones not taken yet stay held (those of the block being written are
        lost, and counted by _failed)."""
        held, self._held = self._held, []
        for n, item in enumerate(held):
            try:
                self._take(item)
            except OSError:
                self._held = held[n + 1:]
                raise
            except Exception as e:   # (one that can't be encoded)
                self._bad_item(e)
        self._held_opens.clear()

    def _shutdown(self) -> None:
        with self._lock:
            self._done = True
        dropping, self._dropping = self._dropping, False
        try:
            if self._paused:
                self._try_resume()
            if not self._paused:
                if dropping:   # (close()'s time was nearly up: what was counted, and held)
                    missed = {k: v for k, v in self._missed.items() if v}
                    self._missed = {"bytes": 0, "frames": 0, "records": 0}
                    if missed:
                        self._control(R.GAP, {"why": "shutdown",
                                              "since_ns": self._missed_since, **missed})
                    self._take_held()
                for sid in sorted(self._sessions):
                    self._take((_CLOSE, self._wall(), sid, {"reason": "shutdown",
                                                            "mono_ns": self._ref()}))
                self._seal()
                if self._fh is not None:
                    self._finalize()
            self.final_head = self._head()
        except Exception as e:
            self._log(f"history {self.key}: could not be closed cleanly ({e}); the next "
                      "start reads it through")
        finally:
            fh, self._fh = self._fh, None
            if fh is not None:
                with contextlib.suppress(Exception):
                    fh.close()
            self._closing = True
            self._update_stat()
        try:
            self._drain()   # (a job or a record queued as the writer ended)
        finally:   # (close() waits for it)
            self._pool.unregister(self)
            self._finished.set()

    def _drain(self) -> None:
        """Empty the queue once the writer ended: a job's future gets None, the memory
        and control budget the records held are given back (from any thread)."""
        freed = control = 0
        while True:
            try:
                item = self._q.popleft()
            except IndexError:
                break
            if isinstance(item, _Job):
                if item.future.set_running_or_notify_cancel():   # (not given up)
                    item.future.set_result(None)
            elif isinstance(item, tuple):
                freed += self._cost(item)
                control += item[0] in _CONTROL
        if freed:
            self._pool.release(self, freed)
        if control:
            self._pool.release_control(self, control)

    def _update_stat(self) -> None:
        with self._segs:   # (no list copied, nothing summed but the deletes left over)
            n_closed, closed_bytes = len(self._closed), self._closed_bytes
            first = self._closed[0] if self._closed else None
            last = self._closed[-1] if self._closed else None
            pending = sum(size for _p, size in self._pending) if self._pending else 0
        oldest = first.min_ts if first is not None and first.min_ts is not None \
            else self._seg_min_ts
        newest = self._last_ts if self._last_ts is not None else self._seg_max_ts
        if newest is None and last is not None:
            newest = last.max_ts
        self._stat = {
            "used": closed_bytes + (self._seg_size if self._seg_path else 0) + pending,
            "limit": self.limit, "segments": n_closed + (1 if self._seg_path else 0),
            "oldest": oldest, "newest": newest, "records": self._next_no - 1,
            "open_sessions": len(self._sessions), "paused": self._paused,
            "error": self.error, "label": self.label, "deleted": self.deleted,
            "totals": dict(self._totals)}


# ---------------------------------------------------------------------------- dormant folders
# The folder of a line without a store (deleted: manifest deleted=true; or its history off)
# takes part in the pool's make_room too, from any writer thread under the pool's room lock.

def _kept_segments(folder: str) -> tuple[Optional[dict[str, Any]], list[tuple[int, str]],
                                         list[tuple[int, str]]]:
    man = read_manifest(folder)
    segs = list_segments(folder)
    first = man["anchor_seq"] if man is not None else (segs[0][0] if segs else 1)
    return (man, [s for s in segs if s[0] >= first], [s for s in segs if s[0] < first])


def dormant_oldest(folder: str, keep_one: bool) -> Optional[float]:
    """The time of the oldest record of the oldest segment a line without a store can give
    up for room (keep_one: a live line keeps one segment), None when it has none. A file
    left below the anchor by a delete that failed counts as the oldest."""
    _man, kept, left = _kept_segments(folder)
    if left:
        return float("-inf")
    if not kept or (keep_one and len(kept) < 2):
        return None
    try:
        with open(kept[0][1], "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            head = parse_header(fh.read(4096))
            got = split_footer(file_reader(fh), size, head.length)
    except (OSError, FormatError):
        return float("-inf")
    ts = meta_int(got[0].meta, "min_ts") if got is not None else head.created_ns
    return float(ts if ts is not None else head.created_ns)


def dormant_size(folder: str) -> int:
    """The bytes of what drop_dormant() deletes."""
    _man, kept, left = _kept_segments(folder)
    return sum(_size(path) for _seq, path in left or kept[:1])


def drop_dormant(folder: str, keep_one: bool, why: str = "disk-low",
                 now_ns: Optional[int] = None) -> bool:
    """Drop the oldest segment of a line without a store: the manifest's anchor moves past
    it (to the next segment's chain, or the dropped one's own when it was the last) and
    notes it in "dropped" ({seq, at_ns, why, bytes}; the last DROPPED_NOTES), then the file
    is deleted. False when there is nothing to drop. Raises OSError (the manifest)."""
    man, kept, left = _kept_segments(folder)
    if left:
        gone = False
        for _seq, path in left:
            try:
                os.remove(path)
                gone = True
            except FileNotFoundError:
                gone = True
            except OSError:
                pass
        if gone:
            return True
    if not kept or (keep_one and len(kept) < 2):
        return False
    seq, path = kept[0]
    size = _size(path)
    if len(kept) > 1:
        try:
            with open(kept[1][1], "rb") as fh:
                anchor = parse_header(fh.read(4096)).prev_chain
        except (OSError, FormatError):
            anchor = _chain_of(path)
        anchor_seq = kept[1][0]
    else:
        anchor = _chain_of(path)
        anchor_seq = seq + 1
    doc = dict(man or {"key": os.path.basename(folder), "deleted": True})
    raw_notes = doc.get("dropped")
    notes: list[Any] = list(raw_notes) if isinstance(raw_notes, list) else []
    notes = notes[-(DROPPED_NOTES - 1):] + [
        {"seq": seq, "at_ns": now_ns if now_ns is not None else time.time_ns(), "why": why,
         "bytes": size}]
    doc.update(anchor=anchor.hex(), anchor_seq=anchor_seq, dropped=notes)
    write_manifest(folder, doc)
    try:
        os.remove(path)
    except OSError:  # (in use: below the anchor now, deleted later)
        pass
    return True


def _chain_of(path: str) -> bytes:
    """A segment's chain value: its footer's, else computed from its whole blocks."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
        head = parse_header(data)
    except (OSError, FormatError):
        return ZERO_CHAIN
    foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
    if foot is not None:
        return foot.chain
    _blocks, end, _why = scan_blocks(data, 0, head.length)
    return chain_next(head.prev_chain, hashlib.sha256(data[:end]).digest())


class _Replay:
    """What reading a segment's records through found (HistoryStore._replay)."""

    def __init__(self, next_sid: int) -> None:
        self.sessions: dict[int, dict[str, Any]] = {}
        self.next_sid = next_sid
        self.next_no = 0
        self.counts: collections.Counter = collections.Counter()
        self.keys = array.array("q")
        self.nos = array.array("q")
        self.opens = 0
        self.min_ts: Optional[int] = None
        self.max_ts: Optional[int] = None
        self.damaged: list[BlockRef] = []
        self.clock: Optional[tuple[int, int, str]] = None   # the newest (wall, steady, boot)

    def saw_clock(self, wall: Any, attrs: Any) -> None:
        """A SNAPSHOT's or CLOCK record's wall time with its steady time and boot id."""
        ref = meta_int(attrs, "ref_ns")
        if isinstance(wall, int) and wall and ref is not None:
            self.clock = (wall, ref, str(attrs.get("boot") or ""))   # (meta_int: a dict)


_I64 = struct.Struct("<q")


def _missing(attrs: dict[str, Any]) -> tuple[int, ...]:
    """What a GAP record says is missing (_UNITS)."""
    return tuple(max(0, meta_int(attrs, unit, 0) or 0) for unit in _UNITS)


def _count_out(counts: dict[str, int], item: tuple) -> None:
    """Count a control record there is no room for; of a GAP what it says is missing too
    (one of the store's own is no record lost itself: _gap_taken)."""
    gap = item[0] in (_JSON, _OWN) and item[1] == R.GAP
    if gap:
        for unit, n in zip(_UNITS, _missing(item[4]), strict=True):
            counts[unit] += n
    if not gap or item[0] != _OWN:
        counts["records"] += 1


def _sid_of(v: Optional[int]) -> int:
    """A next session id as a footer or a SNAPSHOT says it, within 1 .. SID_LAST."""
    return min(max(v or 1, 1), R.SID_LAST)


def _no_of(v: Optional[int]) -> int:
    """A next record number as a footer says it (one past segment.NO_MAX is damage: 1)."""
    return v if v is not None and 1 <= v < NO_MAX else 1


MONO_SLACK_NS = 10**9   # a given steady time may be this far ahead of the store's (threads)


def _as_bytes(p: Any) -> bytes:
    """A payload as bytes: a bytes-like object of single bytes (bytearray, memoryview,
    array('B')); anything else (str, a list, an int, wider items) raises TypeError."""
    if isinstance(p, (str, int)):
        raise TypeError(f"a payload is bytes, not {type(p).__name__}")
    mv = memoryview(p)   # (TypeError for what has no buffer)
    if mv.itemsize != 1:
        raise TypeError(f"a payload is bytes, not items of {mv.itemsize} bytes")
    return mv.tobytes()


def _sid_in(sid: Any) -> int:
    """A session id a caller gives: a u32, else SID_UNATTRIBUTED."""
    if sid.__class__ is int and 0 <= sid <= R.SID_UNATTRIBUTED:
        return sid
    return R.SID_UNATTRIBUTED


def _fsync_dir(folder: str) -> None:
    """Sync a folder's entries (a new file's name) to disk, where that can be done."""
    if os.name == "nt":
        return
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _nothing_whole(path: str) -> bool:
    """A segment's file that holds no whole block (a header at most). Raises OSError."""
    with open(path, "rb") as fh:
        data = fh.read(SEGMENT_FILE_MAX + 1)
    return len(data) <= SEGMENT_FILE_MAX and resync(data, 0, -1) is None


def _size(path: str) -> int:
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _sessions_of(value: Any) -> dict[int, dict[str, Any]]:
    """{sid: attrs} from a SNAPSHOT's or footer's "sessions" object (keys are text)."""
    out: dict[int, dict[str, Any]] = {}
    if isinstance(value, dict):
        for k, v in value.items():
            try:
                out[int(k)] = dict(v) if isinstance(v, dict) else {}
            except (TypeError, ValueError):
                continue
    return out


__all__ = ["HistoryStore", "Paused", "dormant_oldest", "drop_dormant"]
