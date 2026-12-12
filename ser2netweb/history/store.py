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
    for a small limit) and the next one begins with a SNAPSHOT record (the sessions open
    then, the line's settings), so each segment stands alone;
  * the segments together stay within the line's limit: the oldest closed segment is
    deleted first (manifest.json's anchor moved before that, a MARK record says so). On
    Windows a segment a reader has open can't be deleted: it is tried again later (the
    manifest already leaves it out);
  * the traffic waiting in memory shares the pool's budget (pool.BUDGET for all lines,
    pool.LINE_MAX for one): what does not fit is counted and a GAP record of the line says
    how much is missing (session opens and closes, line events and gaps are never dropped
    for this);
  * below storage.floor() free space (checked when a segment begins and after every
    SPACE_CHECK_BYTES written) the oldest segments of all lines are deleted to make room
    (WriterPool.make_room: each line keeps one, the line that loses one gets a MARK record
    "disk-low") and recording goes on. Only when nothing is left to delete, or the folder
    can't be written, the store pauses: traffic is counted, records that say who did what
    (sessions, line events) are held in memory (up to HELD_MAX), and every RETRY_S it
    tries again; going on it begins a new segment with a GAP record and writes what it
    held;
  * a step of the wall clock (against clockwatch.steady(), as clockwatch.ClockWatch sees
    them) ends the block and writes a CLOCK record;
  * session ids go on across restarts (the next one after the newest segment's), and so do
    the record numbers (Event.no, the readers' cursors) and the hash chain;
  * chain_head() gives the chain value of everything written so far (the segment being
    written up to its last block: {seq, size, chain}); HistoryManager writes it to the
    audit log every hour and at shutdown, and HistoryReader.verify(anchor=...) checks that
    what it named is still there, so removing the newest segments is found too.

Start (in the constructor, blocking: call it off the event loop): segments older than the
manifest's anchor_seq (left by a delete that failed) are deleted; the newest segment, when
it has no footer (a crash, a power cut), is read through, cut back to its last whole block
(a GAP record says how many bytes went) and given a SESSION_CLOSE "unclean-stop" for each
session it left open; a newest segment smaller than REOPEN_MAX is written on (its footer
cut off) instead of beginning a new one for every restart. close() closes the sessions
still open ("shutdown") and the segment (footer).
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import hashlib
import os
import threading
import time
from typing import Any, Callable, NamedTuple, Optional

from .. import clockwatch, storage
from . import records as R
from .records import FormatError
from .segment import (BLOCK_HEAD_LEN, FORMAT, ZERO_CHAIN, BlockRef, block_records, build_block,
                      build_footer, build_header, chain_next, file_reader, footer_blocks,
                      list_segments, parse_header, read_footer, read_manifest, scan_blocks,
                      segment_name, write_manifest)
from .pool import WriterPool, default_pool

MB = 1024 * 1024
DROPPED_NOTES = 100   # what a deleted line's manifest keeps of the segments dropped for room

# what the queue carries (the first item of a tuple)
_REC, _META, _OPEN, _CLOSE, _JSON, _CAN, _CANTX, _SETTINGS, _BATCH, _CANTXB = range(10)
_CONTROL = frozenset({_OPEN, _CLOSE, _JSON})


class Paused(OSError):
    """What the store refuses to do while it is paused (clear)."""


class _Job:
    """Something the writer does in turn with the records queued before it."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self.fn = fn
        self.future: concurrent.futures.Future = concurrent.futures.Future()

    def run(self, on_error: Optional[Callable[[BaseException], None]] = None) -> None:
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
    RECORD_COST = 64    # bytes of memory a queued record takes besides its payload
    FRAME_COST = 160    # a queued CAN frame (a can.frame.Frame and its data)
    STEP_MIN_NS = int(clockwatch.STEP_MIN_S * 1e9)
    # a time a caller gives (ts=, a CAN frame's stamp) is kept within now - TS_PAST_NS ..
    # now + TS_FUTURE_NS: a bogus one would make its segment look the oldest of all (the
    # free-space floor deletes those first) or spoil the coverage shown
    TS_PAST_NS = 3600 * 10**9
    TS_FUTURE_NS = 600 * 10**9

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
        self._wall = wall_ns
        self._ref = ref_ns
        self._segment_bytes = segment_bytes or self.SEGMENT_BYTES
        self._pool = pool if pool is not None else default_pool()
        # shared with the callers (under _lock; _queued under the pool's lock)
        self._lock = threading.Lock()
        self._q: collections.deque = collections.deque()
        self._queued = 0          # bytes of traffic queued (WriterPool.reserve / release)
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
        self._seg_sessions: dict[int, dict[str, Any]] = {}
        self._seg_min_ts: Optional[int] = None
        self._seg_max_ts: Optional[int] = None
        self._reopen: Optional[tuple[str, int]] = None   # (path, size): written on at start
        self._reopen_close = False
        # the block being collected (encoded as the records come: records.put_record)
        self._raw = bytearray()
        self._blk_n = 0                     # its records (a CAN_RX_BATCH counts its frames)
        self._blk_base = 0                  # its first record's time (the deltas' base)
        self._blk_lo = self._blk_hi = 0     # its smallest / largest record time
        self._blk_since = 0.0               # time.monotonic() at its first record
        self._blk_types = [0] * 16          # its records per type
        self._blk_loss = [0, 0, 0]          # bytes, frames, records in it (lost if unwritten)
        self._blk_sess: list[tuple[int, str, int, int, dict[str, Any]]] = []
        self._wake_pending = False          # the pool will wake the writer (COALESCE_S)
        self._slice_end = 0.0               # time.perf_counter() the writer breathes at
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
        self._clock: Optional[tuple[int, int]] = None
        self._stat: dict[str, Any] = {}
        self._start_records: list[tuple] = []   # what recovery has to say first
        self._recover()
        self._update_stat()
        self._pool.register(self)
        self._kick()

    # ================================================================ the API (any thread)
    def open_session(self, kind: str, peer: str = "", user: str = "", role: str = "", *,
                     ts: Optional[int] = None, **attrs: Any) -> int:
        """A party begins talking on the line: its session id (0 once the store is
        closed). attrs: tls_subject, may_write and whatever the kind of session has. `ts`:
        when it began (ns; default now), for a caller that hands it over later; see
        _stamp for what a control record keeps of its time."""
        with self._lock:
            if self._closing:
                return 0
            sid = self._next_sid
            self._next_sid += 1
        a = {"kind": kind, "peer": peer, "user": user, "role": role, **attrs}
        self._put((_OPEN, self._stamp(a, ts), sid, a))
        return sid

    def close_session(self, sid: int, reason: str = "", *, ts: Optional[int] = None,
                      **counters: Any) -> None:
        """The session ended: why, and its counters (bytes_in, bytes_out; frames...);
        `ts`: when (default now)."""
        if sid > 0 and not self._closing:
            a = {"reason": reason, **counters}
            self._put((_CLOSE, self._stamp(a, ts), sid, a))

    def to_device(self, sid: int, data: bytes, **meta: Any) -> None:
        """Bytes session `sid` sent to the device (0: ser2netweb itself, e.g. a poll)."""
        self._data(R.TO_DEVICE, sid, data, meta)

    def from_device(self, data: bytes, sid: int = 0, **meta: Any) -> None:
        """Bytes from the device: to every client (sid 0) or to one session (the Modbus
        gateway's reply: meta unit=, tid= go into a META record before it)."""
        self._data(R.FROM_DEVICE, sid, data, meta)

    def pair(self, tag: str, data: bytes) -> None:
        """Bytes a serial<->serial bridge passed on: tag "A>B" or "B>A"."""
        if data:
            self._data(R.PAIR, 0, R.pair_payload(tag, data), {})

    def can_rx(self, frames: Any) -> None:
        """Frames from the bus (can.frame.Frame: ts, can_id, flags, data), in order."""
        frames = tuple(frames)
        if not frames or self._closing:
            return
        if not self._pool.reserve(self, len(frames) * self.FRAME_COST):
            with self._lock:
                self._lost["frames"] += len(frames)
            return
        self._put((_CAN, frames))

    def offer_can_rx(self, frames: Any) -> bool:
        """can_rx() for a caller that keeps what does not fit (the CAN bus's history feed,
        can/history.py): False, with nothing queued and nothing counted as lost, when the
        memory budget has no room for the frames now; the caller tries again later, or
        says what is missing itself (lost())."""
        frames = tuple(frames)
        if not frames or self._closing:
            return True
        if not self._pool.reserve(self, len(frames) * self.FRAME_COST):
            return False
        self._put((_CAN, frames))
        return True

    def data_batch(self, records: Any) -> None:
        """Traffic records a capture point collected, in order: (rtype, ts ns, sid, payload
        bytes, meta dict or None), rtype TO_DEVICE, FROM_DEVICE or PAIR (its payload
        records.pair_payload's). One memory reservation, one queue item and one wake-up for
        all of them; when the budget has no room for the batch its bytes are counted for a
        GAP record, as single records' are."""
        records = list(records)
        if not records or self._closing:
            return
        size = sum(len(r[3]) for r in records)
        cost = size + len(records) * self.RECORD_COST
        if not self._pool.reserve(self, cost):
            with self._lock:
                self._lost["bytes"] += size
            return
        self._put((_BATCH, records, cost))

    def can_tx(self, sid: int, frame: Any, result: str) -> None:
        """A frame session `sid` had sent, and what became of it (records.CAN_RESULTS:
        ok, refused, expired, failed). frame: a can.frame.Frame (its ts is used, kept
        within the TS_PAST_NS / TS_FUTURE_NS window) or a TxRequest (now is)."""
        if not self.offer_can_tx(sid, frame, result):
            with self._lock:
                self._lost["frames"] += 1

    def offer_can_tx(self, sid: int, frame: Any, result: str) -> bool:
        """can_tx() for a caller that keeps what does not fit (as offer_can_rx): False,
        with nothing queued and nothing counted, when the memory budget has no room now."""
        return self.offer_can_tx_many([(sid, frame, result)])

    def offer_can_tx_many(self, items: Any) -> bool:
        """offer_can_tx() of several (sid, frame, result), in order: one memory
        reservation and one queue item for all of them; False (nothing queued, nothing
        counted) when the budget has no room for them now."""
        if self._closing:
            return True
        wall = self._wall()
        out = []
        for sid, frame, result in items:
            ts = getattr(frame, "ts", 0) or wall
            out.append((self._bounded(ts, wall), sid, R.can_tx_payload(
                result, frame.can_id, frame.flags, frame.data, getattr(frame, "length", 0))))
        if not out:
            return True
        if not self._pool.reserve(self, len(out) * self.FRAME_COST):
            return False
        self._put((_CANTXB, out) if len(out) > 1 else (_CANTX, *out[0]))
        return True

    def event(self, what: str, user: str = "", sid: int = 0, *, ts: Optional[int] = None,
              **details: Any) -> None:
        """A LINE_EVENT: what happened on the line (port open/close/error, a setting
        changed, a kick, a refusal, a live change, start/stop, ...), by whom (`user`, and
        `sid` when a session did it), and its details (JSON values); `ts`: when (default
        now)."""
        if not self._closing:
            a = {"what": what, "user": user, **details}
            self._put((_JSON, R.LINE_EVENT, self._stamp(a, ts), sid, a))

    def lost(self, count: int, unit: str = "bytes", why: str = "", sid: int = 0, *,
             ts: Optional[int] = None, **details: Any) -> None:
        """A GAP record for traffic that never reached the history (a session's queue
        overflowed, the hub dropped frames): `count` of `unit` (bytes | frames), and
        details (JSON values: which frames, by their sequence numbers); `ts`: when (default
        now)."""
        if count > 0 and not self._closing:
            a = {"why": why, unit: count, **details}
            self._put((_JSON, R.GAP, self._stamp(a, ts), sid, a))

    def _stamp(self, attrs: dict[str, Any], ts: Any = None) -> int:
        """The time of a control record (sessions, line events, gaps): now, or the `ts` a
        caller gives (an event it hands over later), kept within now - TS_PAST_NS .. now +
        TS_FUTURE_NS (the given value is kept in attrs as ts_given when it is not); and in
        attrs mono_ns, the steady clock now (clockwatch.steady): with it a reader places
        the record against a CLOCK record's ref_ns by time, not by record order."""
        now = self._wall()
        attrs["mono_ns"] = self._ref()
        if ts is None:
            return now
        try:
            t = int(ts)
        except (TypeError, ValueError):
            attrs["ts_given"] = str(ts)[:40]
            return now
        bounded = self._bounded(t, now)
        if bounded != t:
            attrs["ts_given"] = t
        return bounded

    def _bounded(self, t: int, now: int) -> int:
        return min(max(t, now - self.TS_PAST_NS), now + self.TS_FUTURE_NS)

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

    def close(self, timeout: float = 30.0) -> None:
        """Write what is queued, close the open sessions ("shutdown") and the segment.
        Blocking (aclose() waits off the event loop)."""
        with self._lock:
            if self._closing:
                closing = False
            else:
                self._closing = closing = True
        if closing:
            self._q.append(None)
            self._kick()
        self._finished.wait(timeout)

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)

    # ---------------------------------------------------------------- caller helpers
    def _data(self, rtype: int, sid: int, data: bytes, meta: dict[str, Any]) -> None:
        n = len(data)
        if not n or self._closing:
            return
        cost = n + self.RECORD_COST
        if not self._pool.reserve(self, cost):
            with self._lock:
                self._lost["bytes"] += n
            return
        if meta:
            self._put((_META, rtype, self._wall(), sid, bytes(data), meta))
        else:
            self._put((_REC, rtype, self._wall(), sid, bytes(data)))

    def _job(self, fn: Callable[[], Any]) -> concurrent.futures.Future:
        job = _Job(fn)
        with self._lock:
            if self._done:
                return _done_future()
            self._q.append(job)
        self._kick()
        return job.future

    def _put(self, item: Any) -> None:
        """Queue a record: the writer is woken within COALESCE_S (at once once EAGER_BYTES
        of traffic wait), not for every record."""
        self._q.append(item)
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
            self._created_ns = int(man.get("created_ns") or 0)
            notes = man.get("dropped")
            self._dropped_notes = list(notes)[-DROPPED_NOTES:] if isinstance(notes, list) else []
            if man.get("deleted") or man.get("label") != self.label or man.get("key") != self.key:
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
            next_sid = max(next_sid, int(meta.get("next_sid", 1)))
            next_no = max(next_no, int(meta.get("next_no", 1)))
        self._next_sid, self._next_no = next_sid, next_no
        if segs:
            self._recover_newest(*segs[-1])
        elif self._seq < self._anchor_seq - 1:
            self._seq = self._anchor_seq - 1
        if not segs:
            self._chain = self._anchor
        self._closed_bytes = sum(s.size for s in self._closed)

    def _read_head(self, path: str):
        try:
            with open(path, "rb") as fh:
                return parse_header(fh.read(4096))
        except (OSError, FormatError):
            return None

    def _closed_segment(self, seq: int, path: str) -> tuple[_Seg, dict[str, Any]]:
        """A segment before the newest: what the store keeps of it, and its footer's meta
        ({} without one). One without a footer (a failed write) is read through."""
        try:
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                head = parse_header(fh.read(4096))
                foot = read_footer(file_reader(fh), size, head.length)
                if foot is not None:
                    m = foot.meta
                    return _Seg(seq, path, size, head.prev_chain, m.get("min_ts"),
                                m.get("max_ts"), foot.body_end), m
                fh.seek(0)
                data = fh.read()
        except (OSError, FormatError):
            return _Seg(seq, path, _size(path), ZERO_CHAIN, None, None), {}
        blocks, end, _why = scan_blocks(data, 0, head.length)
        meta = {"next_no": blocks[-1].first_no + blocks[-1].nrec} if blocks else {}
        return _Seg(seq, path, size, head.prev_chain,
                    min((b.min_ts for b in blocks), default=None),
                    max((b.max_ts for b in blocks), default=None), end), meta

    def _recover_newest(self, seq: int, path: str) -> None:
        try:
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                head = parse_header(fh.read(4096))
                foot = read_footer(file_reader(fh), size, head.length)
                if foot is not None and (foot.body_end > self.REOPEN_MAX
                                         or head.fmt != FORMAT):
                    m = foot.meta
                    self._closed.append(_Seg(seq, path, size, head.prev_chain,
                                             m.get("min_ts"), m.get("max_ts"),
                                             foot.body_end))
                    self._chain = foot.chain
                    self._next_sid = max(self._next_sid, int(m.get("next_sid", 1)))
                    self._next_no = max(self._next_no, int(m.get("next_no", 1)))
                    self._sessions = _sessions_of(m.get("open_sessions"))
                    self._close_left_open(m.get("max_ts"))
                    return
                fh.seek(0)
                data = fh.read(foot.body_end if foot is not None else size)
        except (OSError, FormatError, ValueError, TypeError) as e:
            # (not readable as a segment: left as it is, a new one begins after it)
            self._log(f"history {self.key}: segment {seq} can't be read ({e}); a new "
                      "segment begins after it")
            self._closed.append(_Seg(seq, path, _size(path), ZERO_CHAIN, None, None))
            self._chain = ZERO_CHAIN
            return
        blocks, good_end, why = scan_blocks(data, 0, head.length)
        if foot is not None:
            try:
                blocks = footer_blocks(foot.meta)
                good_end = foot.body_end
            except FormatError:
                pass
        # read the records through: the sessions open at its end, the ids and numbers
        sessions: dict[int, dict[str, Any]] = {}
        next_sid = self._next_sid
        if foot is not None:
            next_sid = max(next_sid, int(foot.meta.get("next_sid") or 1))
        counts: collections.Counter = collections.Counter()
        summary: dict[int, dict[str, Any]] = {}
        kept: list[BlockRef] = []
        max_ts: Optional[int] = None
        for ref in blocks:
            try:
                recs = block_records(data, ref.offset, ref, head.fmt)
            except FormatError as e:
                why = why or str(e)
                good_end = ref.offset
                break
            kept.append(ref)
            for i, (rtype, ts, sid, payload) in enumerate(recs):
                counts[rtype] += 1
                if rtype == R.SNAPSHOT:
                    attrs = R.Event(0, ts, rtype, sid, payload).attrs
                    sessions = _sessions_of(attrs.get("sessions"))
                    next_sid = max(next_sid, int(attrs.get("next_sid") or 1))
                elif rtype == R.SESSION_OPEN:
                    attrs = R.Event(0, ts, rtype, sid, payload).attrs
                    sessions[sid] = {"ts": ts, **attrs}
                    summary.setdefault(sid, {"sid": sid})["open"] = \
                        {"ts": ts, "no": ref.first_no + i, **attrs}
                    next_sid = max(next_sid, sid + 1)
                elif rtype == R.SESSION_CLOSE:
                    attrs = R.Event(0, ts, rtype, sid, payload).attrs
                    sessions.pop(sid, None)
                    summary.setdefault(sid, {"sid": sid})["close"] = \
                        {"ts": ts, "no": ref.first_no + i, **attrs}
            max_ts = ref.max_ts if max_ts is None else max(max_ts, ref.max_ts)
        cut = len(data) - good_end if foot is None else 0
        self._seq = seq
        self._seg_path = path
        self._seg_size = good_end
        self._seg_hash = hashlib.sha256(data[:good_end])
        self._seg_prev = head.prev_chain
        self._seg_created = head.created_ns
        self._seg_index = kept
        self._seg_first_no = kept[0].first_no if kept else self._next_no
        self._seg_counts = counts
        self._seg_sessions = summary
        self._seg_min_ts = min((b.min_ts for b in kept), default=None)
        self._seg_max_ts = max_ts
        if kept:
            self._next_no = max(self._next_no, kept[-1].first_no + kept[-1].nrec)
        self._next_sid = next_sid
        self._sessions = sessions
        self._reopen = (path, good_end)
        self._reopen_close = head.fmt != FORMAT   # (an older format: closed, not written on)
        if cut:
            self._log(f"history {self.key}: segment {seq} was not closed (ser2netweb did not "
                      f"stop cleanly); {cut} bytes at its end were cut off"
                      + (f" ({why})" if why else ""))
            self._start_records.append((_JSON, R.GAP, max_ts or self._wall(), 0,
                                        {"why": "torn-tail", "bytes_on_disk": cut,
                                         "seq": seq, "error": why}))
        self._close_left_open(max_ts, "unclean-stop" if foot is None else "shutdown")

    def _close_left_open(self, ts: Optional[int], reason: str = "unclean-stop") -> None:
        """SESSION_CLOSE records (written first) for the sessions the history found open."""
        for sid in sorted(self._sessions):
            self._start_records.append((_CLOSE, ts or self._wall(), sid, {"reason": reason}))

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
        freed = 0
        stop = False
        # (never let a failure end the history unnoticed: a failed write pauses it, and
        # the items after it are counted or held)
        try:
            self._look_at_clock()
            self._note_lost()
        except Exception as e:
            self._failed(e)
        for n, item in enumerate(batch):
            try:
                if item is None:
                    stop = True
                elif isinstance(item, _Job):
                    if not self._paused:
                        try:
                            self._seal()
                        except Exception as e:
                            self._failed(e)
                    item.run(self._failed)
                else:
                    freed += self._cost(item)
                    self._take(item)
            except Exception as e:
                self._failed(e)
            if n & 63 == 63:   # (a big item breathes inside: a batch, a CAN hand-over)
                self._breathe()
        try:
            self._tick()
        except Exception as e:
            self._failed(e)
        if freed:
            self._pool.release(self, freed)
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
        if kind == _CAN:
            return len(item[1]) * self.FRAME_COST
        if kind == _CANTX:
            return self.FRAME_COST
        if kind == _BATCH:
            return item[2]
        if kind == _CANTXB:
            return len(item[1]) * self.FRAME_COST
        return 0

    def _take(self, item: tuple) -> None:
        """One queued item into the block (or, while paused, counted or held)."""
        kind = item[0]
        if self._paused:
            self._miss(item)
            return
        if kind == _REC:
            _k, rtype, ts, sid, payload = item
            self._add1(rtype, ts, sid, payload)
            if len(self._raw) >= self.BLOCK_RAW_MAX:
                self._seal()
                self._after_write()
            return
        if kind == _CAN:
            self._take_can(item[1])
            return
        elif kind == _CANTX:
            _k, ts, sid, payload = item
            self._add(R.CAN_TX, ts, sid, payload)
        elif kind == _META:
            _k, rtype, ts, sid, payload, meta = item
            self._add(R.META, ts, sid, R.json_payload(meta))
            self._add(rtype, ts, sid, payload)
        elif kind == _OPEN:
            _k, ts, sid, attrs = item
            self._blk_sess.append((self._blk_n, "open", sid, ts, attrs))
            self._add(R.SESSION_OPEN, ts, sid, R.json_payload(attrs))
            self._sessions[sid] = {"ts": ts, **{k: v for k, v in attrs.items()
                                                if k != "mono_ns"}}
            if sid >= self._next_sid:  # (an id from a store before a restart)
                with self._lock:
                    self._next_sid = max(self._next_sid, sid + 1)
        elif kind == _CLOSE:
            _k, ts, sid, attrs = item
            self._blk_sess.append((self._blk_n, "close", sid, ts, attrs))
            self._add(R.SESSION_CLOSE, ts, sid, R.json_payload(attrs))
            self._sessions.pop(sid, None)
        elif kind == _JSON:
            _k, rtype, ts, sid, attrs = item
            self._add(rtype, ts, sid, R.json_payload(attrs))
            if rtype == R.GAP:
                totals = self._totals
                totals["gaps"] += 1
                for unit in ("bytes", "frames", "records"):
                    n = attrs.get(unit)
                    if isinstance(n, int) and not isinstance(n, bool) and n > 0:
                        totals[unit] += n
        elif kind == _BATCH:
            self._take_batch(item[1])
            return
        elif kind == _CANTXB:
            for ts, sid, payload in item[1]:
                self._add(R.CAN_TX, ts, sid, payload)
        elif kind == _SETTINGS:
            self.settings = item[1]
            return
        if len(self._raw) >= self.BLOCK_RAW_MAX:
            self._seal()
            self._after_write()

    def _add(self, rtype: int, ts: int, sid: int, payload: bytes, n: int = 1,
             lo: Optional[int] = None, hi: Optional[int] = None,
             counted: Optional[int] = None) -> None:
        """One record into the block being collected (n: the records it stands for, lo /
        hi: the times they span; counted: the type they count as)."""
        lo = ts if lo is None else lo
        hi = ts if hi is None else hi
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

    def _take_batch(self, records: list) -> None:
        """data_batch()'s records into the block."""
        cap = self.BLOCK_RAW_MAX
        for i, (rtype, ts, sid, payload, meta) in enumerate(records):
            if meta:
                self._add(R.META, ts, sid, R.json_payload(meta))
            self._add1(rtype, ts, sid, payload)
            if len(self._raw) >= cap:
                try:
                    self._seal()
                    self._after_write()
                except Exception:   # (the ones not taken yet are counted as missed)
                    self._missed["bytes"] += sum(len(r[3]) for r in records[i + 1:])
                    raise
            if i & 63 == 63:
                self._breathe()

    def _take_can(self, frames: tuple) -> None:
        """The frames of a can_rx() hand-over: CAN_RX_BATCH records of CAN_PIECE frames at
        most (a frame the columns can't hold: a CAN_RX record each)."""
        step = self.CAN_PIECE
        for i in range(0, len(frames), step):
            piece = frames[i:i + step]
            t0 = piece[0].ts
            enc = R.can_batch_payload(piece, t0)
            if enc is not None:
                now = self._wall()
                if enc[1] < now - self.TS_PAST_NS or enc[2] > now + self.TS_FUTURE_NS:
                    for f in piece:   # (stamps out of the window: each frame kept within it)
                        self._add(R.CAN_RX, self._bounded(f.ts, now), 0, R.can_payload(
                            f.can_id, f.flags, f.data, getattr(f, "length", 0)))
                    self._totals["clamped"] += len(piece)
                    enc = None
                    piece = ()
            if enc is None:
                for f in piece:
                    self._add(R.CAN_RX, f.ts, 0, R.can_payload(
                        f.can_id, f.flags, f.data, getattr(f, "length", 0)))
            else:
                payload, lo, hi = enc
                self._add(R.CAN_RX_BATCH, t0, 0, payload, len(piece), lo, hi, R.CAN_RX)
            if len(self._raw) >= self.BLOCK_RAW_MAX:
                try:
                    self._seal()
                    self._after_write()
                except Exception:
                    self._missed["frames"] += len(frames) - i - len(piece)  # (not taken yet)
                    raise
            self._breathe()

    def _breathe(self) -> None:
        """After YIELD_EVERY_S of work in a row, sleep YIELD_S: the GIL goes to the threads
        that wait for it (a mere release would mostly be taken back at once). Not while
        the writer is behind: then it keeps up first."""
        now = time.perf_counter()
        if now >= self._slice_end:
            if self._queued < self._pool.line_max // 4:
                time.sleep(self.YIELD_S)
                now = time.perf_counter()
            self._slice_end = now + self.YIELD_EVERY_S

    def _reset_block(self) -> None:
        self._raw = bytearray()
        self._blk_n = 0
        self._blk_types = [0] * 16
        self._blk_loss = [0, 0, 0]
        self._blk_sess = []

    def _miss(self, item: tuple) -> None:
        """While paused: traffic is counted, the records that say who did what are held."""
        kind = item[0]
        if kind == _SETTINGS:
            self.settings = item[1]
        elif kind in _CONTROL:
            if len(self._held) < self.HELD_MAX:
                self._held.append(item)
            else:
                self._missed["records"] += 1
        elif kind == _CAN:
            self._missed["frames"] += len(item[1])
        elif kind == _BATCH:
            self._missed["bytes"] += sum(len(r[3]) for r in item[1])
        elif kind == _CANTXB:
            self._missed["frames"] += len(item[1])
        elif kind == _CANTX:
            self._missed["frames"] += 1
        else:
            self._missed["bytes"] += len(item[4])

    def _control(self, rtype: int, attrs: dict[str, Any], sid: int = 0,
                 ts: Optional[int] = None) -> None:
        """A record of the store's own (GAP, CLOCK, MARK, LINE_EVENT), with mono_ns."""
        attrs = {**attrs, "mono_ns": self._ref()}
        self._take((_JSON, rtype, self._wall() if ts is None else ts, sid, attrs))

    def _note_lost(self) -> None:
        """A GAP record for traffic the queue had no room for (since the last one)."""
        with self._lock:
            lost = self._lost
            if not any(lost.values()):
                return
            self._lost = {"bytes": 0, "frames": 0, "records": 0}
        self._control(R.GAP, {"why": "queue-full", **{k: v for k, v in lost.items() if v}})

    def _look_at_clock(self) -> None:
        wall, ref = self._wall(), self._ref()
        last, self._clock = self._clock, (wall, ref)
        if last is None:
            return
        step = (wall - last[0]) - (ref - last[1])
        if abs(step) < self.STEP_MIN_NS:
            return
        if not self._paused:
            self._seal()  # (no block spans the step)
        # (the step happened between ref_from_ns and ref_ns; a control record's ts - mono_ns
        # is offset_before_ns or offset_after_ns: the side of the step it is on)
        self._control(R.CLOCK, {"step_ns": step, "wall_ns": wall, "ref_ns": ref,
                                "ref_from_ns": last[1], "offset_before_ns": last[0] - last[1],
                                "offset_after_ns": wall - ref, "ref": clockwatch.REFERENCE},
                      ts=wall)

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
            storage.check_space(self.folder, resuming=resuming)
        except storage.LowSpace:
            if not self._pool.make_room(self.folder):
                raise

    def _seg_target(self) -> int:
        return min(self._segment_bytes, max(self.SEGMENT_MIN, self._limit_now // 8))

    def _new_segment(self) -> None:
        seq = max(self._seq + 1, self._anchor_seq)
        path = os.path.join(self.folder, segment_name(seq))
        created = self._wall()
        header = build_header(self.key, seq, created, self._chain)
        fh = open(path, "xb")
        try:
            fh.write(header)
            fh.flush()
        except BaseException:
            fh.close()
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
            self._seg_sessions = {}
            self._seg_min_ts = self._seg_max_ts = None
        held = None
        if self._blk_n:  # (never so: every caller writes its block first)
            held = (self._raw, self._blk_n, self._blk_base, self._blk_lo, self._blk_hi,
                    self._blk_since, self._blk_types, self._blk_loss, self._blk_sess)
            self._reset_block()
        self._add(R.SNAPSHOT, created, 0, R.json_payload(self._snapshot(seq)))
        self._seal()
        if held is not None:
            (self._raw, self._blk_n, self._blk_base, self._blk_lo, self._blk_hi,
             self._blk_since, self._blk_types, self._blk_loss, self._blk_sess) = held

    def _snapshot(self, seq: int) -> dict[str, Any]:
        with self._lock:
            next_sid = self._next_sid
        return {"line": self.key, "label": self.label, "kind": self.kind, "seq": seq,
                "ref_ns": self._ref(), "ref": clockwatch.REFERENCE,
                "next_sid": next_sid, "limit": self._limit_now, "settings": self.settings,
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
        self._unchecked += len(block)
        self._seg_index.append(BlockRef(offset, len(block) - BLOCK_HEAD_LEN, len(raw), lo, hi,
                                        mono, first_no, n))
        self._next_no += n
        for t, c in enumerate(self._blk_types):
            if c:
                self._seg_counts[t] += c
        for i, what, sid, ts, attrs in self._blk_sess:
            entry = self._seg_sessions.setdefault(sid, {"sid": sid})
            entry[what] = {"ts": ts, "no": first_no + i, **attrs}
        if self._seg_min_ts is None or lo < self._seg_min_ts:
            self._seg_min_ts = lo
        if self._seg_max_ts is None or hi > self._seg_max_ts:
            self._seg_max_ts = hi
        self._reset_block()
        self._update_stat()

    def _after_write(self) -> None:
        if self._fh is not None and self._seg_size >= self._seg_target():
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
                "closed_ns": self._wall(), "first_no": self._seg_first_no,
                "next_no": self._next_no, "records": self._next_no - self._seg_first_no,
                "min_ts": self._seg_min_ts, "max_ts": self._seg_max_ts,
                "next_sid": next_sid,
                "counts": {R.NAMES.get(t, str(t)): c for t, c in sorted(self._seg_counts.items())},
                "blocks": [list(b) for b in self._seg_index],
                "sessions": [self._seg_sessions[s] for s in sorted(self._seg_sessions)],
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
            self._anchor = rest[0].prev_chain if rest else self._seg_prev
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
        self._put((_JSON, R.MARK, self._wall(), 0, {
            "why": "disk-low", "user": "", "dropped": [s.seq for s in dropped],
            "anchor_seq": anchor_seq}))
        self._log(f"history {self.key}: segment {dropped[0].seq} deleted, the disk is almost "
                  "full")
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
        if not self._paused:
            self._missed_since = self._wall()
        low = isinstance(e, storage.LowSpace)
        reason = (e.strerror if isinstance(e, OSError) and e.strerror else str(e)) \
            or type(e).__name__
        self._paused = "disk-low" if low else "write-error"
        self._low_space = low
        lost_bytes, lost_frames, lost_records = self._blk_loss
        self._missed["bytes"] += lost_bytes
        self._missed["frames"] += lost_frames
        self._missed["records"] += lost_records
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
        held, self._held = self._held, []
        for item in held:
            self._take(item)
        self._log(f"history {self.key}: written again")
        self._update_stat()

    def _shutdown(self) -> None:
        with self._lock:
            self._done = True
        try:
            if self._paused:
                self._try_resume()
            if not self._paused:
                for sid in sorted(self._sessions):
                    self._take((_CLOSE, self._wall(), sid, {"reason": "shutdown"}))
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
        while True:  # (a job queued as the writer ended)
            try:
                item = self._q.popleft()
            except IndexError:
                break
            if isinstance(item, _Job):
                item.future.set_result(None)
            elif isinstance(item, tuple):
                self._pool.release(self, self._cost(item))
        self._pool.unregister(self)
        self._finished.set()

    def _update_stat(self) -> None:
        with self._segs:   # (no list copied, nothing summed but the deletes left over)
            n_closed, closed_bytes = len(self._closed), self._closed_bytes
            first = self._closed[0] if self._closed else None
            last = self._closed[-1] if self._closed else None
            pending = sum(size for _p, size in self._pending) if self._pending else 0
        oldest = first.min_ts if first is not None and first.min_ts is not None \
            else self._seg_min_ts
        newest = self._seg_max_ts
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
            foot = read_footer(file_reader(fh), size, head.length)
    except (OSError, FormatError):
        return float("-inf")
    ts = foot.meta.get("min_ts") if foot is not None else head.created_ns
    return float(ts) if isinstance(ts, int) else float(head.created_ns)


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
            anchor = ZERO_CHAIN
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
