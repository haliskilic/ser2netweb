"""Reading a line's traffic history: its sessions, its events (filtered, paged with stable
cursors), what it takes and covers, the check of its hash chain, and the raw archive.

A HistoryReader reads a line's folder (data/history/<key>/) or a raw archive (.zip of the
segments and manifest.json, write_archive()) while the store may be writing it: it reads
closed segments by their footer's block index and walks the block headers of the one being
written up to its last whole block, and it reads only the blocks a time range, a cursor or
a session needs. Every method is blocking (file I/O): call it off the event loop. One
reader may be used from several threads at once.

Cursors are record numbers (Event.no): they go on across segments and restarts and never
change, so a page that begins after a cursor stays the same while newer records come in;
once the segments a cursor points into are dropped by the limit, a page begins at the
oldest record kept. (After an unclean stop the numbers go on a margin further: a MARK
record "unclean-stop" says which were skipped.)

Record order is the order the records were handed over; their times need not follow it: a
control record a capture point hands over later carries the time it happened (ts=), a CAN
frame its own stamp, and the wall clock can be stepped (a CLOCK record says so where the
writer noticed it). Time ranges match by every block's smallest and largest time and then
record by record, so no record is missed; a consumer that needs times in order (an export
format) passes the events through time_ordered(); clock_steps() and Event.mono_ns (the
steady clock of each control record, ref_ns in each SNAPSHOT) place records against a step
by time. The writer keeps given times within an hour back and ten minutes ahead of its
clock.

Sessions come from each segment's session index (its footer's; for the segment being
written, read from its records as it grows): session(sid) and a page of sessions() read
only the records of the sessions they show. Decoded blocks are kept in one cache for all
readers of the process (CACHE_BYTES), and what a reader takes from a file is bounded
(segment.py), also for an archive from elsewhere. Of a closed segment a reader keeps the
record numbers and times it spans; its block index (a slow line has a block a second, half
a million in 100 MB) is read when a block of it is needed and kept in a cache of its own
for all readers (INDEX_BYTES).

What can't be read is said, never left out without a word: a block, the damaged place
between two whole blocks and a segment that can't be opened are each one GAP event
("damaged", or "dropped" when the limit dropped the segment meanwhile), so that a page
shows it and an export stops there. A segment that could not be opened is tried again
each time the segments are listed. A list of sessions has no place for such a gap: it is
made from the segments that can be read, so sessions that began and ended in the others are
not in it, and one that ended in the newest of them is still open there (an export of the
list fails instead). A damaged segment header holds no record: the blocks
after it are read (verify() names it).
"""
from __future__ import annotations

import bisect
import collections
import collections.abc
import datetime
import hashlib
import heapq
import io
import itertools
import json
import os
import re
import threading
import time
import zipfile
from typing import IO, Any, Callable, Iterable, Iterator, Optional, Sequence, Union

from .. import storage
from . import records as R
from .budget import tick
from .records import Event, FormatError, decode_block
from .segment import (BLOCK_HEAD_LEN, MANIFEST, SEGMENT_FILE_MAX, ZERO_CHAIN, BlockEnds,
                      BlockIndex, BlockRef, Footer, SegHeader, SessionIndex, after_cut,
                      chain_next, check_block, file_reader, footer_blocks, footer_sessions,
                      inflate, parse_header, parse_manifest, read_footer, read_index,
                      read_manifest, resync, scan_blocks, scan_resync, segment_seq,
                      session_index, split_footer, meta_int, unknown_format)

PAGE_MAX = 10000
SCAN_BUDGET_S = 3.0
CACHE_BYTES = 32 * 1024 * 1024   # decoded blocks kept, all readers of the process together
INDEX_BYTES = 32 * 1024 * 1024   # block indexes of closed segments kept, all readers together
USAGES_MAX = 256      # folders whose usage() is kept while their files stay the same
MARK_BLOCKS = 4      # a segment's first blocks looked through for its "unclean-stop" MARK
INDEX_RETRY_S = 1.0   # a session index with a block that could not be read is made again after
VERIFY_TRIES = 5      # verify() reads again while segments are dropped under it
GROW_READ = 1024 * 1024   # ... reading a segment up to this much past its listed size
ARCHIVE_MEMBERS_MAX = 1_000_000
ARCHIVE_TOTAL_MAX = 128 * 1024 ** 3
# sid-0 records that belong to every session open at their time (the session filter)
_DEVICE_TYPES = frozenset({R.FROM_DEVICE, R.CAN_RX, R.LINE_EVENT, R.GAP, R.CLOCK, R.MARK})
_CAN_DEFAULT_MASK = 0x80000000 | 0x1FFFFFFF   # the identifier and its EFF flag
_SESSION_SKIP = ("ts", "no", "mono_ns")


# ---------------------------------------------------------------------------- the cache
class _BlockCache:
    """The decoded records of blocks, kept for all readers together within `budget` bytes
    (an estimate: the raw bytes and RECORD_COST a record), least recently used first out.
    One that takes more than a `part`th of the budget is not kept."""

    RECORD_COST = 140

    def __init__(self, budget: int, part: int = 4) -> None:
        self.budget = budget
        self.part = part
        self.used = 0
        self._d: collections.OrderedDict = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: Any) -> Any:
        with self._lock:
            hit = self._d.get(key)
            if hit is None:
                return None
            self._d.move_to_end(key)
            return hit[0]

    def __contains__(self, key: Any) -> bool:
        return key in self._d

    def put(self, key: Any, value: Any, cost: int) -> None:
        if cost > self.budget // self.part:
            return   # (a block that large is not kept)
        with self._lock:
            if key in self._d:
                return
            self._d[key] = (value, cost)
            self.used += cost
            while self.used > self.budget:
                _k, (_v, c) = self._d.popitem(last=False)
                self.used -= c

    def drop(self, token: int) -> None:
        """Forget the blocks of one reader (closed)."""
        with self._lock:
            for key in [k for k in self._d if k[0] == token]:
                self.used -= self._d.pop(key)[1]


_CACHE = _BlockCache(CACHE_BYTES)
_INDEXES = _BlockCache(INDEX_BYTES, part=1)
# folder -> (its files as listed, their usage()): the folder of a line without a store is
# asked for by every metrics scrape, and nothing but a delete changes it
_USAGES: collections.OrderedDict[str, tuple[Any, dict[str, Any]]] = collections.OrderedDict()
_USAGES_LOCK = threading.Lock()
_TOKENS = itertools.count(1)


# ---------------------------------------------------------------------------- sources
class _FolderSource:
    def __init__(self, folder: str) -> None:
        self.folder = folder

    def segments(self) -> list[tuple[int, str, int, int]]:
        """(seq, name, size, mtime ns) of the segment files, oldest first. Each is looked at
        with os.stat: on Windows a directory listing has the size a file had when it was
        last closed, not the size of the segment being written. Raises OSError for a folder
        that is there but can't be listed (it is not empty)."""
        try:
            names = os.listdir(self.folder)
        except (FileNotFoundError, NotADirectoryError):
            return []
        out = []
        for name in names:
            seq = segment_seq(name)
            if seq is None:
                continue
            try:
                st = os.stat(os.path.join(self.folder, name))
            except FileNotFoundError:
                continue
            except OSError:   # (there, but it can't be looked at: opening it says why)
                out.append((seq, name, 0, 0))
                continue
            out.append((seq, name, st.st_size, st.st_mtime_ns))
        return sorted(out)

    def open(self, name: str) -> IO[bytes]:
        return open(os.path.join(self.folder, name), "rb")

    def manifest(self) -> Optional[dict[str, Any]]:
        return read_manifest(self.folder)

    def used(self) -> int:
        return storage.folder_bytes(self.folder)

    def close(self) -> None:
        pass


class _ZipSource:
    """A raw archive. One from elsewhere is read with bounds: only stored (uncompressed),
    unencrypted members, each at most SEGMENT_FILE_MAX, no name with an absolute path or a
    ".." in it, none twice; anything else raises FormatError (it is no raw archive)."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._zf = zipfile.ZipFile(path)
        try:
            self._names: dict[str, zipfile.ZipInfo] = {}
            self._manifest: Optional[str] = None
            infos = self._zf.infolist()
            if len(infos) > ARCHIVE_MEMBERS_MAX:
                raise FormatError(f"{len(infos)} members: no raw archive of a history")
            seen: set[str] = set()
            total = 0
            for info in infos:
                name = info.filename
                parts = re.split(r"[/\\]", name)
                base = parts[-1]
                ours = segment_seq(base) is not None or base == MANIFEST
                if not ours:
                    continue
                if name.startswith(("/", "\\")) or ".." in parts or re.match(r"[A-Za-z]:", name):
                    raise FormatError(f"member {name!r}: not a name in a raw archive")
                if base in seen:
                    raise FormatError(f"member {base!r} is in it twice")
                seen.add(base)
                if info.compress_type != zipfile.ZIP_STORED or info.flag_bits & 0x1:
                    raise FormatError(f"member {name!r} is compressed or encrypted: a raw "
                                      "archive stores its files as they are")
                if info.file_size > SEGMENT_FILE_MAX:
                    raise FormatError(f"member {name!r} is too large to be a segment")
                total += info.file_size
                if total > ARCHIVE_TOTAL_MAX:
                    raise FormatError("the archive is too large")
                if base == MANIFEST:
                    self._manifest = name
                else:
                    self._names[name] = info
        except BaseException:
            self._zf.close()
            raise

    def segments(self) -> list[tuple[int, str, int, int]]:
        return sorted((segment_seq(re.split(r"[/\\]", n)[-1]) or 0, n, i.file_size, 0)
                      for n, i in self._names.items())

    def open(self, name: str) -> IO[bytes]:
        return self._zf.open(name)

    def manifest(self) -> Optional[dict[str, Any]]:
        if self._manifest is None:
            return None
        with self._zf.open(self._manifest) as fh:
            return parse_manifest(fh.read(1024 * 1024))

    def used(self) -> int:
        return sum(i.file_size for i in self._names.values())

    def close(self) -> None:
        self._zf.close()


def open_source(path: str) -> Union[_FolderSource, _ZipSource]:
    """A line's folder, or a raw archive (.zip)."""
    if os.path.isfile(path):
        return _ZipSource(path)
    return _FolderSource(path)


# ---------------------------------------------------------------------------- segments
class _Blocks(collections.abc.Sequence):
    """The blocks of a closed segment as a list: how many, the first and the last are known;
    anything else reads the segment's block index (`load`; the cache _INDEXES keeps it)."""

    __slots__ = ("ends", "load")

    def __init__(self, ends: BlockEnds, load: Callable[[], BlockIndex]) -> None:
        self.ends, self.load = ends, load

    def __len__(self) -> int:
        return self.ends.number

    def __getitem__(self, i: Any) -> Any:
        if i == 0:
            return self.ends.first
        if i == -1:
            return self.ends.last
        return self.load()[i]

    def __iter__(self) -> Iterator[BlockRef]:
        return iter(self.load())

    def __reversed__(self) -> Iterator[BlockRef]:
        return reversed(self.load())


class SegInfo:
    """What a reader knows of one segment."""

    __slots__ = ("seq", "name", "size", "mtime", "header", "footer", "blocks", "min_ts",
                 "max_ts", "body_end", "problem", "io", "missing", "begun", "sx", "sx_open",
                 "sx_built", "summarized", "retry_at", "snapshot", "snap_sids",
                 "goes_on")

    def __init__(self, seq: int, name: str, size: int, mtime: int = 0) -> None:
        self.seq = seq
        self.name = name
        self.size = size
        self.mtime = mtime
        self.header: Optional[SegHeader] = None   # (None: damaged, or not read)
        self.footer: Optional[Footer] = None   # (its meta is not kept: see sx, blocks)
        # its blocks; of a segment that can't be read one that stands for all of it
        # (offset -1, HistoryReader._stand_in)
        self.blocks: Sequence[BlockRef] = BlockIndex()
        self.min_ts: Optional[int] = None   # the smallest / largest time in its blocks
        self.max_ts: Optional[int] = None
        self.body_end = 0           # the end of its last whole block (the footer's start)
        self.problem = ""           # why it can't be read ("": it can)
        self.io = False             # ... reading failed (that may go by), no wrong bytes
        self.missing = False        # ... there is no such file (any more)
        self.begun = False          # ... it holds no whole block
        self.sx: Optional[SessionIndex] = None   # its footer's session index
        # the segment being written (or a footer's index damaged): read from its records
        self.sx_open: dict[int, list[int]] = {}
        self.sx_built: Optional[tuple[int, SessionIndex]] = None
        self.summarized = 0         # of its blocks
        self.retry_at = 0.0         # a block of them could not be read: again from then on
        self.snapshot: Optional[dict[str, Any]] = None
        self.snap_sids: Optional[dict[int, dict[str, Any]]] = None
        self.goes_on: Optional[int] = None   # the next segment's first record, found to
        #                                      follow its last (_cut_short)

    @property
    def closed(self) -> bool:
        return self.footer is not None

    def take(self, blocks: BlockIndex) -> None:
        self.blocks = blocks
        self.min_ts, self.max_ts = blocks.min_ts, blocks.max_ts


def _with_damage(refs: list[BlockRef], damaged: list[tuple[int, int]]) -> list[BlockRef]:
    """The blocks of a segment with one for each damaged place between them (offset, bytes),
    which stands for the records missing there: reading it fails."""
    out: list[BlockRef] = []
    left = list(damaged)
    for ref in refs:
        if left and left[0][0] < ref.offset:
            at, size = left.pop(0)
            prev = out[-1] if out else None
            first = prev.last_no + 1 if prev is not None else max(0, ref.first_no - 1)
            times = (prev.max_ts if prev is not None else ref.min_ts, ref.min_ts)
            out.append(BlockRef(at, max(0, size - BLOCK_HEAD_LEN), 0, min(times), max(times),
                                ref.mono_ns, first, max(1, ref.first_no - first)))
        out.append(ref)
    return out


def _unread(ev: Event) -> bool:
    """Is the event the reader's own for records it could not read (_events_of)?"""
    return ev.type == R.GAP and ev.sid == 0 and "error" in ev.attrs and "seq" in ev.attrs \
        and ev.attrs.get("why") in ("damaged", "dropped")


class Cancelled(Exception):
    """A scan whose `cancel` event was set (iter_sessions)."""


class _Scan:
    """How far a scan got (for the cursor of a page cut short)."""

    def __init__(self) -> None:
        self.last: Optional[int] = None   # the last record number looked at
        self.stopped = False              # the time budget ended it


def _fmt(info: "SegInfo") -> int:
    return info.header.fmt if info.header is not None else 2


def _session_attrs(attrs: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in attrs.items() if k not in _SESSION_SKIP}


class HistoryReader:
    """See the module docstring. `source`: a line's folder or a raw archive's path (with
    folder=True a folder, not looked at first: HistoryManager's, on the event loop)."""

    def __init__(self, source: Union[str, _FolderSource, _ZipSource], *,
                 folder: bool = False) -> None:
        if isinstance(source, str):
            self._src: Union[_FolderSource, _ZipSource] = \
                _FolderSource(source) if folder else open_source(source)
        else:
            self._src = source
        self._lock = threading.Lock()
        self._summary_lock = threading.Lock()
        self._infos: dict[int, SegInfo] = {}
        self._token = next(_TOKENS)
        self.used_at = time.monotonic()   # (HistoryManager lets idle readers go)
        # seq -> (seq, the last record number written, SessionIndex) of the segment being
        # written, from its store (HistoryManager sets it; None: read it from the records)
        self.live_index: Optional[Callable[[int], Any]] = None

    def close(self) -> None:
        _CACHE.drop(self._token)
        _INDEXES.drop(self._token)
        self._src.close()

    def __enter__(self) -> "HistoryReader":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # ---------------------------------------------------------------- segments
    def manifest(self) -> Optional[dict[str, Any]]:
        return self._src.manifest()

    def segments(self) -> list[SegInfo]:
        """The segments kept (from the manifest's anchor_seq on), oldest first, read as far
        as they are written now. One that can't be read has a `problem` and one block that
        stands for its records (reading it fails). Raises OSError when the folder can't be
        listed."""
        self.used_at = time.monotonic()
        man = self._src.manifest()
        first = man["anchor_seq"] if man is not None else 0
        listed = [s for s in self._src.segments() if s[0] >= first]
        with self._lock:
            known = self._infos
        fresh: dict[int, SegInfo] = {}
        for seq, name, size, mtime in listed:   # (not under the lock: it gives way)
            if self._stale(known.get(seq), name, size, mtime):
                tick()
                fresh[seq] = self._read_new(seq, name, size, mtime)
        with self._lock:
            infos = {}
            for seq, name, size, mtime in listed:
                info = self._infos.get(seq)
                if info is None or self._stale(info, name, size, mtime):
                    new = fresh.get(seq) or self._read_new(seq, name, size, mtime)
                    if new.problem and new.io:
                        if self._gone(new):
                            continue
                        if info is not None and info.name == name and not info.problem:
                            new = info   # (what was read of it before; tried again)
                    info = new
                elif not info.closed and size > info.size:
                    self._read(info)
                    if info.problem and info.blocks:   # (what was read of it before stays;
                        info.problem, info.io, info.missing = "", False, False   # again at
                    info.mtime = mtime                                 # the next listing)
                infos[seq] = info
            self._infos = infos
            out = list(infos.values())
        for info, after in zip(out, out[1:], strict=False):
            if info.footer is None and not info.problem and info.blocks and after.blocks \
                    and not after.problem:
                self._cut_short(info, after)
        if any(i.problem for i in out):
            self._stand_ins(out)
        return out

    def _cut_short(self, info: SegInfo, following: SegInfo) -> None:
        """A segment before the newest that lost its end (no footer, and the next segment's
        first block does not go on from its last): one block for the records missing. The
        numbers an unclean stop skipped are no records (skipped_numbers)."""
        last, after = info.blocks[-1], following.blocks[0]
        first, end = last.last_no + 1, after.first_no - 1
        if end < first or info.goes_on == after.first_no:
            return
        try:
            skipped = self.skipped_numbers(following)
        except OSError:   # (that may go by: seen at the next listing, its block is said)
            return
        missing = [(first, end)]
        if skipped is not None and skipped[0] <= end and skipped[1] >= first:
            missing = [(a, b) for a, b in ((first, skipped[0] - 1), (skipped[1] + 1, end))
                       if a <= b]
        if not missing:
            info.goes_on = after.first_no
            return
        times = (last.max_ts, after.min_ts)
        info.take(BlockIndex.of(info.blocks).plus([BlockRef(
            info.body_end, 0, 0, min(times), max(times), last.mono_ns, a, b - a + 1)
            for a, b in missing]))
        info.goes_on = after.first_no

    def skipped_numbers(self, info: SegInfo) -> Optional[tuple[int, int]]:
        """The record numbers (first, last) that the "unclean-stop" MARK among a segment's
        first records says were skipped before it; None without one. Raises OSError."""
        for ref in itertools.islice(self._blocks(info), MARK_BLOCKS):
            try:
                recs = self._records(info, ref)
            except FormatError:
                continue
            for i, (rtype, ts, sid, payload) in enumerate(recs):
                if rtype != R.MARK:
                    continue
                attrs = Event(ref.first_no + i, ts, rtype, sid, payload).attrs
                nos = attrs.get("skipped_no")
                if attrs.get("why") == "unclean-stop" and isinstance(nos, list) and \
                        len(nos) == 2 and all(type(n) is int for n in nos) and \
                        0 <= nos[0] <= nos[1] < ref.first_no + i:
                    return nos[0], nos[1]
        return None

    @staticmethod
    def _stale(info: Optional[SegInfo], name: str, size: int, mtime: int) -> bool:
        """Is a segment as listed to be read from its start (again)?"""
        if info is None or info.name != name or size < info.size:
            return True
        changed = (size, mtime) != (info.size, info.mtime)
        return bool(info.problem) and (info.io or changed) or info.closed and changed

    def _read_new(self, seq: int, name: str, size: int, mtime: int) -> SegInfo:
        info = SegInfo(seq, name, size, mtime)
        self._read(info)
        return info

    def _gone(self, info: SegInfo) -> bool:
        """A segment that could not be opened: dropped since it was listed, or the whole
        folder deleted?"""
        man = self._src.manifest()
        return info.missing if man is None else man["anchor_seq"] > info.seq

    def _stand_ins(self, infos: list[SegInfo]) -> None:
        """One block for the records of each segment that can't be read, numbered from the
        segment before it to the one after it (the newest: to the last its store wrote)."""
        for n, info in enumerate(infos):
            if not info.problem or info.begun and n == len(infos) - 1:
                continue   # (begun, nothing in it yet)
            prev = next((i for i in reversed(infos[:n]) if i.blocks), None)
            after = next((i for i in infos[n + 1:] if i.blocks and not i.problem), None)
            first = prev.blocks[-1].last_no + 1 if prev is not None else 1
            last = after.blocks[0].first_no - 1 if after is not None else first
            if after is None and info.io and self.live_index is not None:
                try:
                    got = self.live_index(info.seq)
                    last = got[1] if got and got[0] == info.seq else first
                except Exception:   # (no store, a slow one)
                    pass
            times = [t for t in (prev.max_ts if prev is not None else None,
                                 after.min_ts if after is not None else info.mtime or None)
                     if t is not None] or [0]
            info.take(BlockIndex.of([BlockRef(-1, 0, 0, min(times), max(times), 0, first,
                                              max(1, last - first + 1))]))

    def _read(self, info: SegInfo) -> None:
        """Read (or read on) a segment's header, footer and blocks. What fails is in
        info.problem, also of one read before (its blocks stay as they were)."""
        try:
            with self._src.open(info.name) as fh:
                size = info.size
                try:  # (the size of what is open now; a zip member's is its own)
                    size = max(size, os.fstat(fh.fileno()).st_size)
                except (AttributeError, OSError, io.UnsupportedOperation):
                    pass
                self._read_from(info, file_reader(fh), size)
                info.size = size
        except (OSError, FormatError) as e:
            info.problem = str(e) or type(e).__name__
            info.io = isinstance(e, OSError)
            info.missing = isinstance(e, FileNotFoundError)

    def _read_from(self, info: SegInfo, read_at: Callable[[int, int], bytes],
                   size: int) -> None:
        damaged_head = ""
        if info.header is None:
            head = read_at(0, 4096)
            try:
                info.header = parse_header(head)
                info.body_end = max(info.body_end, info.header.length)
            except FormatError as e:
                if unknown_format(head):   # (a later version's: not read)
                    raise
                damaged_head = str(e)
        start = info.body_end   # (0: the header is damaged)
        foot = split_footer(read_at, size, start)
        if foot is not None:
            footer, ends = foot
            if ends is None:
                info.take(BlockIndex.of(footer_blocks(footer.meta)))
            else:
                lo, hi = meta_int(footer.meta, "min_ts"), meta_int(footer.meta, "max_ts")
                if lo is None or hi is None:
                    info.take(read_index(read_at, size, start))
                else:
                    info.min_ts, info.max_ts = lo, hi
                info.blocks = _Blocks(ends, lambda: self._load(info))
            info.sx = footer_sessions(footer.meta)   # (None: read from the records)
            info.body_end = footer.body_end
            info.footer = Footer(footer.body_end, footer.body_sha256, footer.chain, {})
            return
        if size <= start:
            if damaged_head:
                info.begun = True
                raise FormatError(damaged_head)
            return
        if size - start > SEGMENT_FILE_MAX:
            raise FormatError("the segment is too large to be one")
        data = read_at(start, size - start)
        begin = start
        if damaged_head and not info.blocks:
            block = resync(data, 0, -1)
            if block is None:
                info.begun = True
                raise FormatError(damaged_head)
            begin = block.offset
        blocks, end, _why = scan_blocks(data, start, begin)
        if end < start + len(data):
            # damaged there, or a block being written: read whole to see whether the blocks
            # go on after it
            whole = read_at(0, size) if start else data
            top = info.header.length if info.header is not None else \
                info.blocks[0].offset if info.blocks else begin
            refs, last, damaged, _why = scan_resync(whole, top)
            if damaged:
                info.take(BlockIndex.of(_with_damage(refs, damaged)))
                info.body_end = last
                return
        info.take(BlockIndex.of(info.blocks).plus(blocks) if info.blocks
                  else BlockIndex.of(blocks))
        info.body_end = end

    def _index_of(self, info: SegInfo) -> BlockIndex:
        """A closed segment's block index, read from its footer. Raises FormatError,
        OSError."""
        key = (self._token, info.name, info.size, info.mtime)
        hit = _INDEXES.get(key)
        if hit is None:
            with self._src.open(info.name) as fh:
                hit = read_index(file_reader(fh), info.size, 0)
            _INDEXES.put(key, hit, len(hit) * BlockIndex.COST)
        return hit

    def _load(self, info: SegInfo) -> BlockIndex:
        """_index_of(); when it can't be read one block that stands for all of them."""
        try:
            return self._index_of(info)
        except (OSError, FormatError):
            a, b = info.blocks[0], info.blocks[-1]
            return BlockIndex.of([BlockRef(
                -1, 0, 0, info.min_ts if info.min_ts is not None else a.min_ts,
                info.max_ts if info.max_ts is not None else b.max_ts, b.mono_ns, a.first_no,
                max(1, b.last_no - a.first_no + 1))])

    def _blocks(self, info: SegInfo) -> BlockIndex:
        blocks = info.blocks
        if isinstance(blocks, _Blocks):
            return blocks.load()
        return blocks if isinstance(blocks, BlockIndex) else BlockIndex.of(blocks)

    def _records(self, info: SegInfo, ref: BlockRef) -> list[tuple[int, int, int, bytes]]:
        """The records of a block (kept in the shared cache). Raises FormatError, OSError."""
        key = (self._token, info.name, ref)
        hit = _CACHE.get(key)
        if hit is not None:
            return hit
        recs = decode_block(self._raw(info, ref), ref.min_ts, _fmt(info))
        if len(recs) != ref.nrec:
            raise FormatError(f"the block at offset {ref.offset} has the wrong number of "
                              "records")
        if info.header is None and recs and not (   # (its format is a guess then)
                ref.min_ts <= min(r[1] for r in recs) and max(r[1] for r in recs) <= ref.max_ts):
            raise FormatError(f"the block at offset {ref.offset} has times that are not its own")
        _CACHE.put(key, recs, ref.raw_len + ref.nrec * _BlockCache.RECORD_COST)
        return recs

    def _raw(self, info: SegInfo, ref: BlockRef) -> bytes:
        """A block's raw bytes (not kept). Raises FormatError, OSError."""
        if ref.offset < 0:   # (it stands for a segment, or its index, that can't be read)
            if info.problem:
                raise OSError(info.problem) if info.io else FormatError(info.problem)
            self._index_of(info)
            raise OSError("it could not be read a moment ago, but reads fine again")
        with self._src.open(info.name) as fh:
            fh.seek(ref.offset)
            buf = fh.read(BLOCK_HEAD_LEN + ref.comp_len)
        got, why = check_block(buf, 0, ref.offset)
        if got is None or got != ref:
            raise FormatError(why or f"the block at offset {ref.offset} is cut off or moved")
        return inflate(buf[BLOCK_HEAD_LEN:], ref.raw_len, ref.offset)

    def _dropped(self, info: SegInfo) -> bool:
        """The segment was dropped since it was listed (the limit, the disk floor, a
        clear: the manifest's anchor moved past it)."""
        man = self._src.manifest()
        return man is not None and man["anchor_seq"] > info.seq

    def _events_of(self, info: SegInfo, ref: BlockRef) -> list[Event]:
        """The events of a block, META merged into the record after it; one that can't be
        read is one GAP event (why: damaged; dropped, when the limit dropped its segment
        while it was read)."""
        try:
            recs = self._records(info, ref)
        except (OSError, FormatError) as e:
            if isinstance(e, OSError) and self._dropped(info):   # (Windows: a delete
                gap = {"why": "dropped"}                         # pending, PermissionError)
            else:   # (kind "io": reading failed, that may go by; "format": wrong bytes)
                gap = {"why": "damaged", "kind": "io" if isinstance(e, OSError) else "format"}
            return [Event(ref.first_no, ref.min_ts, R.GAP, 0, R.json_payload(
                {**gap, "records": ref.nrec, "seq": info.seq, "error": str(e)}))]
        out = []
        meta: Optional[dict[str, Any]] = None
        offset: Optional[int] = None
        no = ref.first_no
        for rtype, ts, sid, payload in recs:
            if rtype == R.META:
                meta = Event(no, ts, rtype, sid, payload).attrs
            elif rtype == R.OFFSET:
                offset = int.from_bytes(payload, "little", signed=True) \
                    if len(payload) == 8 else None
            else:
                ev = Event(no, ts, rtype, sid, payload, meta)
                if offset is not None and (rtype == R.CAN_RX or rtype == R.CAN_TX):
                    ev.steady = ts - offset
                out.append(ev)
                meta = None
            no += 1
        return out

    def _record_at(self, info: SegInfo, no: int) -> Optional[tuple[int, int, int, bytes]]:
        """The record numbered `no` in a segment (None: not there, or not readable)."""
        blocks = self._blocks(info)
        for i in reversed(blocks.window(no, no)):
            ref = blocks[i]
            if ref.first_no <= no <= ref.last_no:
                try:
                    return self._records(info, ref)[no - ref.first_no]
                except (OSError, FormatError, IndexError):
                    return None
        return None

    def _snapshot(self, info: SegInfo) -> dict[str, Any]:
        """The SNAPSHOT record that begins a segment ({} when it has none)."""
        if info.snapshot is not None:
            return info.snapshot
        snap: dict[str, Any] = {}
        if info.blocks:
            try:
                first = self._records(info, info.blocks[0])[0]
                if first[0] == R.SNAPSHOT:
                    snap = Event(0, first[1], first[0], first[2], first[3]).attrs
                    snap = {**snap, "ts": first[1]}
            except OSError:   # (that may go by)
                return snap
            except (FormatError, IndexError):
                pass
        info.snapshot = snap
        return snap

    def _snap_sessions(self, info: SegInfo) -> dict[int, dict[str, Any]]:
        """The sessions a segment's SNAPSHOT lists as open: sid -> their attrs."""
        if info.snap_sids is None:
            snap = self._snapshot(info)
            if info.snapshot is None:   # (not read this time)
                return {}
            raw = snap.get("sessions")
            out: dict[int, dict[str, Any]] = {}
            if isinstance(raw, dict):
                for k, attrs in raw.items():
                    try:
                        sid = int(k)
                    except (TypeError, ValueError):
                        continue
                    out[sid] = dict(attrs) if isinstance(attrs, dict) else {}
            info.snap_sids = out
        return info.snap_sids

    # ---------------------------------------------------------------- usage
    def usage(self) -> dict[str, Any]:
        """used (bytes of the folder's files), segments, oldest / newest (ns of the first
        and last record kept, newest: the last block's largest time, the last record by the
        steady clock; None: none), first_seq / last_seq."""
        src = self._src
        listed: Any = None
        if isinstance(src, _FolderSource):
            listed = (src.manifest() or {}).get("anchor_seq"), src.segments()
            with _USAGES_LOCK:
                kept = _USAGES.get(src.folder)
                if kept is not None and kept[0] == listed:
                    _USAGES.move_to_end(src.folder)
                    return {**kept[1], "used": src.used()}
        infos = self.segments()
        read = [i for i in infos if i.blocks and not i.problem]
        last = read[-1].blocks[-1] if read else None
        out = {"used": src.used(), "segments": len(infos),
               "oldest": read[0].min_ts if read else None,
               "newest": last.max_ts if last is not None else None,
               "first_seq": infos[0].seq if infos else None,
               "last_seq": infos[-1].seq if infos else None,
               "records": last.last_no if last is not None else None}
        if isinstance(src, _FolderSource) and infos and len(infos) == len(read) and \
                infos[-1].closed:
            with _USAGES_LOCK:
                _USAGES[src.folder] = (listed, out)
                _USAGES.move_to_end(src.folder)
                while len(_USAGES) > USAGES_MAX:
                    _USAGES.popitem(last=False)
        return dict(out)

    # ---------------------------------------------------------------- sessions
    def _index(self, info: SegInfo) -> SessionIndex:
        """A segment's session index: its footer's; for the segment being written (or a
        damaged index) read from its records, and read on as it grows."""
        if info.sx is not None:
            return info.sx
        with self._summary_lock:
            blocks = self._blocks(info)   # (one list all through: it may grow meanwhile)
            if not info.summarized and len(blocks) > 4 and self.live_index is not None:
                self._take_live_index(info, blocks)
            if time.monotonic() < info.retry_at and info.sx_built is not None:
                return info.sx_built[1]
            failed: Optional[int] = None   # the first block that could not be read
            while info.summarized < len(blocks):
                ref = blocks[info.summarized]
                try:   # (decoded for the index alone: not put in the shared cache)
                    recs = _CACHE.get((self._token, info.name, ref)) or decode_block(
                        self._raw(info, ref), ref.min_ts, _fmt(info))
                except FormatError:
                    recs = []
                except OSError:   # (that may go by: read again later)
                    recs = []
                    if failed is None:
                        failed = info.summarized
                for i, (rtype, _ts, sid, _payload) in enumerate(recs):
                    if rtype == R.SESSION_OPEN or rtype == R.SESSION_CLOSE:
                        entry = info.sx_open.get(sid)
                        if entry is None:
                            entry = info.sx_open[sid] = [-1, -1]
                        entry[rtype == R.SESSION_CLOSE] = ref.first_no + i
                info.summarized += 1
            built = info.sx_built
            if built is None or built[0] != info.summarized or info.retry_at:
                built = info.sx_built = (info.summarized, session_index(info.sx_open))
            info.retry_at = 0.0
            if failed is not None:
                info.summarized = failed
                info.retry_at = time.monotonic() + INDEX_RETRY_S
            return built[1]

    def _take_live_index(self, info: SegInfo, blocks: BlockIndex) -> None:
        """The session index of the segment being written from its store (a busy line's
        open segment is not decoded whole for it), up to the last of `blocks` it covers."""
        fn = self.live_index
        if fn is None:
            return
        try:
            got = fn(info.seq)
        except Exception:   # (no store, a slow one: read from the records)
            return
        if not got or got[0] != info.seq:
            return
        last = min(blocks[-1].last_no, got[1])
        n = len(blocks)
        while n and blocks[n - 1].last_no > last:
            n -= 1
        ix = got[2]
        for sid, o, c in zip(ix.sids, ix.opens, ix.closes, strict=True):
            o = o if 0 <= o <= last else -1
            c = c if 0 <= c <= last else -1
            if o >= 0 or c >= 0:
                info.sx_open[sid] = [o, c]
        info.summarized = n

    def session(self, sid: int, _infos: Optional[list[SegInfo]] = None
                ) -> Optional[dict[str, Any]]:
        """One session (None: the history knows none of that id): {sid, the open attrs
        (kind, peer, user, role, ...), the close attrs (reason, bytes_in, bytes_out, ...),
        opened / closed (ns; None: not known / still open), open (bool), open_no / close_no
        (record numbers; None: not kept / still open)}. A session open at the start of the
        oldest segment kept comes from its SNAPSHOT (opened known, open_no None); one that
        a later segment's SNAPSHOT no longer lists ended unrecorded (reason
        "not-recorded")."""
        infos = self.segments() if _infos is None else _infos
        sid = int(sid)
        open_at: Optional[tuple[int, int]] = None
        close_at: Optional[tuple[int, int]] = None
        for n, info in enumerate(infos):
            ix = self._index(info)
            if not ix.sids or sid < ix.sids[0] or sid > ix.sids[-1]:
                continue
            hit = ix.find(sid)
            if hit is not None:
                if hit[0] >= 0:
                    open_at = (n, hit[0])
                if hit[1] >= 0:
                    close_at = (n, hit[1])
        listed = self._snap_sessions(infos[0]).get(sid) if infos and open_at is None else None
        if open_at is None and close_at is None and listed is None:
            return None
        s: dict[str, Any] = {"sid": sid}
        if open_at is not None:
            rec = self._record_at(infos[open_at[0]], open_at[1])
            if rec is not None and rec[0] == R.SESSION_OPEN:
                s.update(_session_attrs(Event(0, rec[1], rec[0], rec[2], rec[3]).attrs))
            s.update(opened=rec[1] if rec is not None else None, open_no=open_at[1])
        elif listed is not None:
            a = dict(listed)
            opened = a.pop("ts", None)
            s.update(_session_attrs(a), opened=opened, open_no=None)
        else:
            s.update(opened=None, open_no=None)
        if close_at is not None:
            rec = self._record_at(infos[close_at[0]], close_at[1])
            if rec is not None and rec[0] == R.SESSION_CLOSE:
                s.update(_session_attrs(Event(0, rec[1], rec[0], rec[2], rec[3]).attrs))
            s.update(closed=rec[1] if rec is not None else None, close_no=close_at[1],
                     open=False)
            return s
        s.update(closed=None, close_no=None, open=True)
        for info in infos[(open_at[0] + 1) if open_at is not None else 1:]:
            snap = self._snapshot(info)
            if snap and sid not in self._snap_sessions(info):
                s.update(open=False, closed=snap.get("ts"), reason="not-recorded")
                break
        return s

    def _sids(self, infos: list[SegInfo], below: Optional[int]) -> Iterator[int]:
        """The session ids the history knows, highest first (below `below`)."""
        def down(ix: SessionIndex) -> Iterator[int]:
            sids = ix.sids
            hi = len(sids) if below is None else bisect.bisect_left(sids, below)
            for i in range(hi - 1, -1, -1):
                yield sids[i]

        sources: list[Iterable[int]] = [down(self._index(info)) for info in infos]
        if infos:
            sources.append(sorted((s for s in self._snap_sessions(infos[0])
                                   if below is None or s < below), reverse=True))
        last = None
        for sid in heapq.merge(*sources, reverse=True):
            if sid != last:
                last = sid
                yield sid

    def iter_sessions(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
                      cancel: Optional[threading.Event] = None) -> Iterator[dict[str, Any]]:
        """The sessions open at some time in [from_ns, to_ns] (session() items), in one pass
        over the segments: each as soon as the history says it ended (within a segment by
        sid), those still open at the history's end last (by sid). Only the sessions open
        at a time are held, whatever the history's size (an export of all of them). Raises
        Cancelled once `cancel` is set (checked at each segment)."""
        infos = self.segments()

        def wanted(s: dict[str, Any]) -> bool:
            opened, closed = s.get("opened"), s.get("closed")
            if to_ns is not None and opened is not None and opened > to_ns:
                return False
            return not (from_ns is not None and closed is not None and closed < from_ns)

        def attrs_of(at: Optional[tuple[int, int]], rtype: int) -> tuple[dict[str, Any],
                                                                         Optional[int]]:
            if at is None:
                return {}, None
            rec = self._record_at(infos[at[0]], at[1])
            if rec is None:
                return {}, None
            a = Event(0, rec[1], rec[0], rec[2], rec[3]).attrs if rec[0] == rtype else {}
            return _session_attrs(a), rec[1]

        def built(sid: int, opened_at: Any, close_at: Optional[tuple[int, int]],
                  ended: Optional[int] = None) -> dict[str, Any]:
            s: dict[str, Any] = {"sid": sid}
            if isinstance(opened_at, dict):   # (open at the start: from the first SNAPSHOT)
                a = dict(opened_at)
                opened = a.pop("ts", None)
                s.update(_session_attrs(a), opened=opened, open_no=None)
            else:
                a, ts = attrs_of(opened_at, R.SESSION_OPEN)
                s.update(a, opened=ts, open_no=opened_at[1] if opened_at else None)
            if close_at is not None:
                a, ts = attrs_of(close_at, R.SESSION_CLOSE)
                s.update(a, closed=ts, close_no=close_at[1], open=False)
            elif ended is not None:
                s.update(closed=ended, close_no=None, open=False, reason="not-recorded")
            else:
                s.update(closed=None, close_no=None, open=True)
            return s

        held: dict[int, Any] = {}   # sid -> (segment, open record number) or SNAPSHOT attrs
        for n, info in enumerate(infos):
            if cancel is not None and cancel.is_set():
                raise Cancelled("the session list was cancelled")
            tick()
            if n == 0:
                held.update(self._snap_sessions(info))
            else:
                snap = self._snapshot(info)
                if snap:
                    listed = self._snap_sessions(info)
                    for sid in sorted(s for s in held if s not in listed):
                        s = built(sid, held.pop(sid), None, snap.get("ts"))
                        if wanted(s):
                            yield s
            ix = self._index(info)
            for sid, o, c in zip(ix.sids, ix.opens, ix.closes, strict=True):
                if o >= 0:
                    held[sid] = (n, o)
                if c >= 0:
                    s = built(sid, held.pop(sid, None), (n, c))
                    if wanted(s):
                        yield s
        for sid in sorted(held):
            s = built(sid, held[sid], None)
            if wanted(s):
                yield s

    def session_info(self, sids: Iterable[int]) -> dict[int, dict[str, Any]]:
        """session() of these sessions (those the history knows of): what a page of events
        needs."""
        infos = self.segments()
        out = {}
        for sid in sids:
            s = self.session(sid, infos)
            if s is not None:
                out[int(sid)] = s
        return out

    def session_table(self) -> dict[int, dict[str, Any]]:
        """Every session the history knows of: sid -> session(sid). It reads the records of
        every session: for a line with very many, use session() or a page of sessions()."""
        infos = self.segments()
        table = {}
        for sid in self._sids(infos, None):
            tick()
            s = self.session(sid, infos)
            if s is not None:
                table[sid] = s
        return table

    def clock_steps(self, from_ns: Optional[int] = None,
                    to_ns: Optional[int] = None) -> list[dict[str, Any]]:
        """The steps of the wall clock the writer noticed (CLOCK records): {no, ts, step_ns,
        wall_ns, ref_ns, ref_from_ns, offset_before_ns, offset_after_ns}. The step happened
        between the steady clock's ref_from_ns and ref_ns (when the writer noticed it,
        which is where the record is); a control record's ts - Event.mono_ns is
        offset_before_ns before the step and offset_after_ns after it, whatever its place
        in the records, and mono_ns + offset_after_ns is its time on the clock as set
        afterwards."""
        keys = ("step_ns", "wall_ns", "ref_ns", "ref_from_ns", "offset_before_ns",
                "offset_after_ns")
        return [{"no": e.no, "ts": e.ts, **{k: e.attrs.get(k) for k in keys}}
                for e in self.iter_events(from_ns, to_ns, types=["clock"])]

    def sessions(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
                 cursor: Optional[str] = None, limit: int = 100,
                 budget_s: float = SCAN_BUDGET_S) -> dict[str, Any]:
        """The sessions that were open at some time in [from_ns, to_ns] (either may be
        None), newest (highest sid) first: {"sessions": [session() items], "next": the
        cursor of the next page (None: no more), "complete": no page follows (False: cut
        short by `limit` or by the time budget)}. cursor: from a "next". A page reads only
        the records of the sessions it looks at; one that finds few in the time window
        stops after budget_s seconds with what it found and a "next" to go on from."""
        limit = max(1, min(int(limit), PAGE_MAX))
        below = int(cursor) if cursor not in (None, "") else None
        deadline = time.monotonic() + budget_s if budget_s else None
        infos = self.segments()
        found: list[dict[str, Any]] = []
        last: Optional[int] = None
        stopped = False
        for sid in self._sids(infos, below):
            if deadline is not None and last is not None and time.monotonic() > deadline:
                stopped = True
                break
            last = sid
            tick()
            s = self.session(sid, infos)
            if s is None:
                continue
            opened, closed = s.get("opened"), s.get("closed")
            if to_ns is not None and opened is not None and opened > to_ns:
                continue
            if from_ns is not None and closed is not None and closed < from_ns:
                continue
            found.append(s)
            if len(found) > limit:
                break
        more = len(found) > limit
        found = found[:limit]
        if more:
            nxt: Optional[str] = str(found[-1]["sid"])
        elif stopped:
            nxt = str(last)
        else:
            nxt = None
        return {"sessions": found, "next": nxt, "complete": not more and not stopped}

    # ---------------------------------------------------------------- events
    def iter_events(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None, *,
                    session: Optional[int] = None, direction: Optional[str] = None,
                    types: Optional[Iterable[Union[str, int]]] = None,
                    text: Optional[str] = None, hex: Optional[Union[str, bytes]] = None,
                    can_id: Optional[int] = None, can_mask: Optional[int] = None,
                    cursor: Optional[str] = None, order: str = "asc",
                    deadline: Optional[float] = None,
                    scan: Optional[_Scan] = None,
                    cancel: Optional[threading.Event] = None,
                    blocks: Optional[tuple[int, int]] = None) -> Iterator[Event]:
        """Every event that matches, in record order ("asc", oldest first) or the other way
        ("desc"), after (asc) / before (desc) `cursor`: what the exporters read. Filters
        (all of the given ones must hold):

          from_ns / to_ns   the record's time (ns) within them
          session           records of that session, and the device side's records (sid 0:
                            from_device, can_rx, line events, gaps, clock steps, marks) of
                            its time
          direction         "to" | "from" | "A>B" | "B>A": data records of the other
                            directions are left out (records that carry no traffic stay)
          types             record type names (records.NAMES) or numbers; SNAPSHOT records
                            only when named
          text              in the bytes of a data record, or a JSON record's text (letter
                            case of ASCII aside)
          hex               these bytes in a data record ("01 03" or b"\\x01\\x03")
          can_id / can_mask CAN records whose (id & mask) == (can_id & mask); the mask by
                            default compares the identifier and its EFF flag
        The content filters (text, hex, can_id) keep only records that match them. A match
        across two records is not found. Raises ValueError for a filter that is no filter.
        `deadline` (time.monotonic()) and `cancel` (a threading.Event someone sets) end the
        scan at the next block, matching or not (scan.stopped then). `blocks` (lo, hi):
        only the blocks with records numbered within lo..hi are read (from the index; the
        events of a block read are given as the other filters say)."""
        match, lo_no, hi_no, needle, folded = self._filter(
            session, direction, types, text, hex, can_id, can_mask)
        asc = order != "desc"
        if order not in ("asc", "desc"):
            raise ValueError(f"order is asc or desc, not {order!r}")
        at = int(cursor) if cursor not in (None, "") else None
        lo_ts = from_ns if from_ns is not None else -(1 << 63)
        hi_ts = to_ns if to_ns is not None else (1 << 63)
        scan = scan if scan is not None else _Scan()
        # the record numbers looked at (the segments' ends and the block index say where)
        lo_rec, hi_rec = lo_no, hi_no
        if at is not None:
            lo_rec, hi_rec = (max(lo_rec, at + 1), hi_rec) if asc else \
                (lo_rec, min(hi_rec, at - 1))
        if blocks is not None:
            lo_rec, hi_rec = max(lo_rec, blocks[0]), min(hi_rec, blocks[1])
        infos = self.segments()
        for info in (infos if asc else reversed(infos)):
            if not info.blocks or (info.max_ts is not None and info.max_ts < lo_ts
                                   or info.min_ts is not None and info.min_ts > hi_ts):
                continue
            if info.blocks[-1].last_no < lo_rec or info.blocks[0].first_no > hi_rec:
                continue
            index = self._blocks(info)
            window = index.window(lo_rec, hi_rec)
            for i in (window if asc else reversed(window)):
                ref = index[i]
                if ref.last_no < lo_rec or ref.first_no > hi_rec:
                    continue
                if deadline is not None and scan.last is not None and time.monotonic() > deadline:
                    scan.stopped = True
                    return
                if cancel is not None and cancel.is_set():
                    scan.stopped = True
                    return
                tick()   # (the CPU budget: budget.py)
                edge = ref.last_no if asc else ref.first_no
                if ref.max_ts < lo_ts or ref.min_ts > hi_ts:
                    scan.last = edge
                    continue
                if needle is not None and (self._token, info.name, ref) not in _CACHE:
                    try:   # (the raw block is looked at before it is decoded)
                        raw = self._raw(info, ref)
                    except (OSError, FormatError):
                        raw = needle
                    if needle not in (raw.lower() if folded else raw):
                        scan.last = edge
                        continue
                events = self._events_of(info, ref)
                if len(events) == 1 and ref.nrec > 1 and _unread(events[0]):
                    # (it stands for all records of the block: also where the range begins
                    # within them, or the cursor - one past its own number, else it would
                    # follow itself)
                    ev = events[0]
                    ev.ts = max(ev.ts, lo_ts)
                    if asc and at is not None and ev.no < at:
                        ev.no = ref.last_no
                for ev in (events if asc else reversed(events)):
                    if at is not None and (ev.no <= at if asc else ev.no >= at):
                        continue
                    scan.last = ev.no
                    if lo_ts <= ev.ts <= hi_ts and lo_no <= ev.no <= hi_no and match(ev):
                        yield ev
                scan.last = edge

    def events(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None, *,
               session: Optional[int] = None, direction: Optional[str] = None,
               types: Optional[Iterable[Union[str, int]]] = None, text: Optional[str] = None,
               hex: Optional[Union[str, bytes]] = None, can_id: Optional[int] = None,
               can_mask: Optional[int] = None, cursor: Optional[str] = None,
               limit: int = 500, order: str = "asc",
               budget_s: float = SCAN_BUDGET_S,
               cancel: Optional[threading.Event] = None) -> dict[str, Any]:
        """One page of iter_events(): {"events": [Event], "next": the cursor that goes on in
        the same order (None: nothing more now), "complete": the scan reached the end
        (False: the page was cut short by `limit` or by the time budget, see "next"),
        "last": the record number the scan got to (a tail goes on after it with
        order "asc")}. A search that finds little stops after budget_s seconds (or when
        `cancel` is set) with what it found and a "next" to go on from."""
        limit = max(1, min(int(limit), PAGE_MAX))
        scan = _Scan()
        out: list[Event] = []
        it = self.iter_events(from_ns, to_ns, session=session, direction=direction,
                              types=types, text=text, hex=hex, can_id=can_id,
                              can_mask=can_mask, cursor=cursor, order=order,
                              deadline=time.monotonic() + budget_s if budget_s else None,
                              scan=scan, cancel=cancel)
        full = False
        for ev in it:
            out.append(ev)
            if len(out) >= limit:
                full = True
                break
        if full:
            nxt: Optional[str] = str(out[-1].no)
        elif scan.stopped and scan.last is not None:
            nxt = str(scan.last)
        elif scan.stopped:
            nxt = cursor
        else:
            nxt = None
        return {"events": out, "next": nxt, "complete": not full and not scan.stopped,
                "last": scan.last}

    def _filter(self, session, direction, types, text, hexpat, can_id, can_mask):
        lo_no, hi_no = 0, 1 << 63
        srange = (0, 1 << 63)
        if session is not None:
            session = int(session)
            s = self.session(session)
            if s is not None:
                srange = (s.get("open_no") or 0,
                          s["close_no"] if s.get("close_no") is not None else 1 << 63)
            else:
                srange = (1 << 63, 0)  # (no such session: nothing of sid 0 either)
            lo_no, hi_no = (srange if s is not None else (0, 1 << 63))
        want_dir = None
        if direction:
            d = str(direction)
            want_dir = d.upper() if ">" in d else d.lower()
            if want_dir not in R.DIRECTIONS:
                raise ValueError(f"direction is one of {', '.join(R.DIRECTIONS)}, not {d!r}")
        type_set = None
        if types is not None:
            type_set = set()
            for t in types:
                if isinstance(t, int) and t in R.NAMES:
                    type_set.add(t)
                elif isinstance(t, str) and t.strip().lower() in R.TYPES:
                    type_set.add(R.TYPES[t.strip().lower()])
                else:
                    raise ValueError(f"no record type {t!r}")
        needle: Optional[bytes] = None
        folded = False
        text_b = None
        if text:
            text_b = str(text).encode("utf-8").lower()
            needle, folded = text_b, True
        hex_b = None
        if hexpat is not None and hexpat != "":
            hex_b = bytes(hexpat) if isinstance(hexpat, (bytes, bytearray)) else \
                bytes.fromhex(re.sub(r"[\s:,-]", "", str(hexpat)))
            if not text:
                needle, folded = hex_b, False
        mask = None
        if can_id is not None:
            can_id = int(can_id)
            mask = int(can_mask) if can_mask is not None else _CAN_DEFAULT_MASK
        data_types, can_types = R.DATA_TYPES, R.CAN_TYPES

        def match(ev: Event) -> bool:
            t = ev.type
            if type_set is not None:
                if t not in type_set:
                    return False
            elif t == R.SNAPSHOT:
                return False
            if session is not None and ev.sid != session and not (
                    ev.sid == 0 and t in _DEVICE_TYPES and srange[0] <= ev.no <= srange[1]):
                return False
            if want_dir is not None and t in data_types and ev.direction != want_dir:
                return False
            if mask is not None:
                cid = ev.can_id
                if t not in can_types or cid is None or (cid & mask) != (can_id & mask):
                    return False
            if hex_b is not None and (t not in data_types or hex_b not in ev.data):
                return False
            if text_b is not None:
                hay = ev.data if t in data_types else ev.payload
                if text_b not in hay.lower():
                    return False
            return True

        return match, lo_no, hi_no, needle, folded

    # ---------------------------------------------------------------- verify
    def verify(self, anchor: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Check the hash chain from the manifest's anchor through every segment kept, and
        every block's checksum: {"ok", "status": "verified" | "broken" | "empty",
        "segments", "bytes" (checked), "first_seq", "last_seq", "broken_at" (the segment
        number where it breaks, None), "problem" (English, "" when ok), "open" (the newest
        segment is still being written), "tail" (None, or {seq, bytes, why}: the newest
        segment ends in bytes that are no whole block yet), "warning" (English, "" when
        none: the tail), "key", "anchor" (see below), "seconds"}. It finds a segment
        changed, removed or put in from elsewhere, also in the middle.

        A live line is read as it is written: segments the limit, the disk floor or a clear
        drop meanwhile are no damage (it reads again from the manifest's new anchor), and
        the end of the newest segment that is no whole block yet (a block or its footer
        being written, or what a crash left, which the store cuts off when it starts again)
        is a "tail", not damage.

        anchor: a chain head kept elsewhere (HistoryStore.chain_head(): key, seq, size,
        chain; HistoryManager.anchor(): the newest written to anchors.log and checked by
        the audit log): the segment it names must still begin with exactly what it
        covered, so removing or cutting the newest segments since is found too, and so is
        a line whose files are all gone ("anchor": "matched"); one whose segment was
        dropped by the limit or a clear since can't be checked ("anchor": "gone"). None:
        "anchor": None. Raises ValueError for an anchor that is no chain head, or one of
        another line. Whoever can write the folder and the places the anchors are kept can
        still replace all of it (it is no protection against root); removing the oldest
        segments and moving the manifest's anchor past them reads as a drop by the limit
        (the MARK records say which drops there were)."""
        started = time.monotonic()
        a = _anchor_of(anchor)
        out: dict[str, Any] = {}
        for _try in range(VERIFY_TRIES):
            man = self._src.manifest()
            out = self._verify_once(man, a, anchor)
            if out["ok"]:
                break
            now = self._src.manifest()
            if (man or {}).get("anchor_seq") == (now or {}).get("anchor_seq") and \
                    (man or {}).get("anchor") == (now or {}).get("anchor") and \
                    (man is None) == (now is None):
                break   # (nothing was dropped meanwhile: it is broken)
        out["seconds"] = round(time.monotonic() - started, 3)
        return out

    def _verify_once(self, man: Optional[dict[str, Any]], a: Optional[tuple[str, int, int, bytes]],
                     anchor: Optional[dict[str, Any]]) -> dict[str, Any]:
        try:
            listed = self._src.segments()
        except OSError:
            listed = []
        key = str((man or {}).get("key") or "")
        out: dict[str, Any] = {"ok": True, "status": "verified", "segments": 0, "bytes": 0,
                               "first_seq": None, "last_seq": None, "broken_at": None,
                               "problem": "", "open": False, "tail": None, "warning": "",
                               "anchor": None, "key": key}
        a_key, a_seq, a_size, a_chain = a if a is not None else ("", None, None, b"")
        if a_key and key and a_key != key:
            raise ValueError(f"the chain head is of {a_key}, this is the history of {key}")
        named = (f"the chain head of {anchor_time(anchor)} (segment {a_seq}, {a_size} bytes)"
                 if a is not None else "")

        def broken(seq: Optional[int], problem: str) -> dict[str, Any]:
            out.update(ok=False, status="broken", broken_at=seq, problem=problem)
            return out

        if man is None:
            if not listed:
                if a_seq is not None:
                    return broken(a_seq, f"the history's files are gone, but {named} says "
                                         "it held records")
                out["status"] = "empty"
                return out
            return broken(listed[0][0], "manifest.json is missing or damaged")
        start = bytes.fromhex(man["anchor"])
        seq0 = man["anchor_seq"]
        segs = [s for s in listed if s[0] >= seq0]
        if not segs:
            if a_seq is not None and a_seq >= seq0:
                return broken(a_seq, f"segment {a_seq}, named by {named}, is missing: the "
                                     "newest segments were removed")
            dropped = [n.get("seq") for n in man.get("dropped") or []]
            if (start == ZERO_CHAIN and seq0 == 1) or (dropped and dropped[-1] == seq0 - 1):
                out.update(status="empty", anchor="gone" if a_seq is not None else None)
                return out
            return broken(seq0, f"segment {seq0} is missing")
        chain, expected = start, seq0
        for i, (seq, name, size, _mtime) in enumerate(segs):
            tick()
            if seq != expected:
                return broken(expected, f"segment {expected} is missing")
            if size > SEGMENT_FILE_MAX:
                return broken(seq, f"segment {seq} is too large to be a segment ({size} bytes)")
            try:
                with self._src.open(name) as fh:
                    # (by its listed size and what it may have grown since: a read of the
                    # whole cap would take that much memory for a small file)
                    data = fh.read(min(size + GROW_READ, SEGMENT_FILE_MAX + 1))
            except OSError as e:
                return broken(seq, f"segment {seq} can't be read: {e}")
            if len(data) > SEGMENT_FILE_MAX:
                return broken(seq, f"segment {seq} is too large to be a segment")
            last = i == len(segs) - 1
            if seq == a_seq and a_size is not None:
                if a_size > len(data) or chain_next(
                        chain, hashlib.sha256(memoryview(data)[:a_size]).digest()) != a_chain:
                    return broken(seq, f"segment {seq} no longer holds what {named} covered "
                                       "(cut or changed since)")
                out["anchor"] = "matched"
            chain, problem, still_open, tail = _check_segment(data, chain, key, seq, last,
                                                              seq == seq0)
            if problem:
                return broken(seq, f"segment {seq}: {problem}")
            if tail is not None:
                out["tail"] = {"seq": seq, "bytes": tail[0], "why": tail[1]}
                out["warning"] = (f"segment {seq} ends in {tail[0]} bytes that are no whole "
                                  "block (being written, or left by a crash: the store cuts "
                                  "them off when it starts again)")
            out["segments"] += 1
            out["bytes"] += len(data)
            out["first_seq"] = out["first_seq"] or seq
            out["last_seq"] = seq
            out["open"] = still_open
            expected += 1
        if a_seq is not None and out["anchor"] is None:
            if a_seq < seq0:
                out["anchor"] = "gone"
            else:
                return broken(a_seq, f"segment {a_seq}, named by {named}, is missing: the "
                                     "newest segments were removed")
        return out


def _anchor_of(anchor: Optional[dict[str, Any]]) -> Optional[tuple[str, int, int, bytes]]:
    """(key, seq, size, chain) of a chain head. Raises ValueError for one that is none."""
    if anchor is None:
        return None
    try:
        seq, size = int(anchor["seq"]), int(anchor["size"])
        chain = bytes.fromhex(str(anchor["chain"]))
    except (KeyError, TypeError, ValueError):
        raise ValueError(f"not a chain head: {anchor!r}") from None
    if len(chain) != 32 or seq < 0 or size < 0:
        raise ValueError(f"not a chain head: {anchor!r}")
    return str(anchor.get("key") or ""), seq, size, chain


def _check_segment(data: bytes, prev: bytes, key: str, seq: int, last: bool, first: bool
                   ) -> tuple[bytes, str, bool, Optional[tuple[int, str]]]:
    """(its chain value, what is wrong with it ("" if nothing), whether it is still being
    written, its tail: None, or (bytes, why) after its last whole block that are no block,
    with no whole block after them: only in the newest segment, when it has no footer) of
    the bytes of segment `seq`, which should follow chain value `prev`."""
    try:
        head = parse_header(data)
    except FormatError as e:
        if last and resync(data, 0, -1) is None:   # (begun, its header not written yet)
            return prev, "", True, (len(data), str(e))
        return prev, str(e), False, None
    if head.seq != seq:
        return prev, f"its header says it is segment {head.seq} (renamed)", False, None
    if head.prev_chain != prev:
        return prev, ("it does not follow the anchor in manifest.json (a segment before it was "
                      "changed or removed)" if first else
                      "it does not follow the segment before it (the hash chain is broken)"), \
            False, None
    if key and head.key != key:
        return prev, f"it belongs to the history of {head.key!r}", False, None
    view = memoryview(data)
    foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
    if foot is not None:
        blocks, end, why = scan_blocks(data, 0, head.length, foot.body_end)
        if why:
            return prev, why, False, None
        try:
            index = footer_blocks(foot.meta)
        except FormatError as e:
            return prev, str(e), False, None
        if index != blocks:
            return prev, "its block index does not match its blocks", False, None
        digest = hashlib.sha256(view[:foot.body_end]).digest()
        if digest != foot.body_sha256:
            return prev, "its content was changed after it was closed (SHA-256)", False, None
        chain = chain_next(prev, digest)
        if chain != foot.chain:
            return prev, "its chain value is wrong", False, None
        return chain, "", False, None
    blocks, end, why = scan_blocks(data, 0, head.length)
    tail = None
    if end != len(data):
        if not last:
            return prev, why or "it has no footer and ends in the middle of a block", False, None
        if why and resync(data, 0, end) is not None:
            return prev, why, False, None   # (whole blocks after the damage: no tail)
        if not why and after_cut(data, blocks, end) is not None:   # (no tail either)
            return prev, f"the block at offset {end} has a wrong length (whole blocks " \
                "follow it)", False, None
        tail = (len(data) - end, why or "a block cut off")
    return chain_next(prev, hashlib.sha256(view[:end]).digest()), "", last, tail


# ---------------------------------------------------------------------------- archive
def write_archive(folder: str, out: Union[IO[bytes], str], from_ns: Optional[int] = None,
                  to_ns: Optional[int] = None,
                  head: Optional[dict[str, Any]] = None, *,
                  strict: bool = False,
                  seqs: Optional[tuple[int, int]] = None,
                  cancel: Optional[Any] = None) -> dict[str, Any]:
    """Write the raw archive of a line's history to `out` (a path, or a binary file; a
    stream that can't seek works too): a .zip (stored, the segments are compressed
    already) of manifest.json and the segments as they are, the one being written up to its
    last whole block. With from_ns / to_ns, only the segments from the first to the last
    that hold records of that time; the archive's manifest then has the chain value before
    its first segment as its anchor (and the line's own in "archive"), so
    `ser2netweb history verify <zip>` checks it on its own. head: the line's chain head
    (HistoryStore.chain_head()) to keep in the manifest's "archive" (for the file next to an
    upload), kept only when the archive has the segment it names (a time range before it
    has not). A segment that can't be read (deleted by the limit meanwhile) is left out, or
    with `strict` raises OSError (a download or an upload must not look whole then).
    seqs: (first, last), only the segments of these numbers (an archive destination's
    upload of the segments it has not got yet). Blocking. Returns {"segments", "bytes",
    "first_seq", "last_seq", "head" (the head kept, None)}."""
    reader = HistoryReader(folder, folder=True)
    man = reader.manifest() or {}
    infos = reader.segments()
    if seqs is not None:
        infos = [i for i in infos if seqs[0] <= i.seq <= seqs[1]]
    if from_ns is not None or to_ns is not None:
        lo = from_ns if from_ns is not None else -(1 << 63)
        hi = to_ns if to_ns is not None else (1 << 63)
        hits = [n for n, i in enumerate(infos) if i.blocks and i.max_ts is not None
                and i.min_ts is not None and i.max_ts >= lo and i.min_ts <= hi]
        infos = infos[hits[0]:hits[-1] + 1] if hits else []
    if strict and (bad := next((i for i in infos if i.problem and i.io), None)) is not None:
        reader.close()   # (else it would be left out, or only its start be in the archive)
        raise OSError(bad.problem)
    if head is not None and not (infos and infos[0].seq <= int(head.get("seq", -1))
                                 <= infos[-1].seq):
        head = None
    doc = dict(man)
    doc["archive"] = {"created_ns": time.time_ns(), "from_ns": from_ns, "to_ns": to_ns,
                      "line_anchor": man.get("anchor"), "line_anchor_seq": man.get("anchor_seq"),
                      "head": head}
    if infos and infos[0].header is not None:
        doc["anchor"] = infos[0].header.prev_chain.hex()
        doc["anchor_seq"] = infos[0].seq
    total = 0
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(_zip_info(MANIFEST, time.time_ns()),
                    json.dumps(doc, sort_keys=True, ensure_ascii=False, indent=1) + "\n")
        for info in infos:
            if cancel is not None and cancel.is_set():
                reader.close()
                raise Cancelled()
            tick()
            try:
                with reader._src.open(info.name) as fh:
                    whole = info.closed or info.header is None
                    data = fh.read(info.size if whole else info.body_end)
            except OSError:
                if strict:
                    reader.close()
                    raise
                continue
            header = info.header
            zf.writestr(_zip_info(info.name, header.created_ns if header else time.time_ns()),
                        data)
            total += len(data)
    reader.close()
    return {"segments": len(infos), "bytes": total,
            "first_seq": infos[0].seq if infos else None,
            "last_seq": infos[-1].seq if infos else None, "head": head}


def _zip_info(name: str, ns: int) -> zipfile.ZipInfo:
    t = datetime.datetime.fromtimestamp(max(ns // 1_000_000_000, 315532800),
                                        datetime.timezone.utc)
    info = zipfile.ZipInfo(name, date_time=t.timetuple()[:6])
    info.compress_type = zipfile.ZIP_STORED
    info.external_attr = 0o600 << 16
    return info


def time_ordered(events: Iterable[Event], slack_ns: int = 10**9) -> Iterator[Event]:
    """The events in time order, for a consumer that needs it (pcapng, candump): records out
    of order by up to `slack_ns` (control records handed over later, CAN stamps) come out
    in place; one later than that comes out as soon as possible (never dropped). Holds the
    events of `slack_ns` in memory."""
    heap: list[tuple[int, int, Event]] = []
    newest = None
    for ev in events:
        heapq.heappush(heap, (ev.ts, ev.no, ev))
        if newest is None or ev.ts > newest:
            newest = ev.ts
        while heap and heap[0][0] <= newest - slack_ns:
            yield heapq.heappop(heap)[2]
    while heap:
        yield heapq.heappop(heap)[2]


def verify_path(path: str, anchor: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """verify() of a line's folder or a raw archive. Raises what reading it raises
    (OSError, zipfile.BadZipFile, FormatError for an archive that is none, ...)."""
    with HistoryReader(path) as reader:
        return reader.verify(anchor)


_ANCHOR_TEXT = re.compile(r"(?P<key>[mc]-[A-Za-z0-9_]{1,64}) seq=(?P<seq>\d+) "
                          r"size=(?P<size>\d+) records=(?P<records>\d+) "
                          r"chain=(?P<chain>[0-9a-f]{64}) ts=(?P<ts>\d+)")


def anchor_text(head: dict[str, Any]) -> str:
    """A chain head as one line (a line of data/history/anchors.log, a file next to an
    upload): "<key> seq=N size=N records=N chain=<hex> ts=<ns>"."""
    return (f"{head['key']} seq={head['seq']} size={head['size']} records={head['records']} "
            f"chain={head['chain']} ts={head['ts']}")


def parse_anchor(text: str) -> Optional[dict[str, Any]]:
    """anchor_text()'s line read back (None for anything else)."""
    m = _ANCHOR_TEXT.fullmatch(text.strip())
    if m is None:
        return None
    return {"key": m["key"], "seq": int(m["seq"]), "size": int(m["size"]),
            "records": int(m["records"]), "chain": m["chain"], "ts": int(m["ts"])}


_RESET_TEXT = re.compile(r"(?P<key>[mc]-[A-Za-z0-9_]{1,64}) reset ts=(?P<ts>\d+)(?: why=(?P<why>\S*))?")


def reset_text(key: str, ts: int, why: str = "deleted") -> str:
    """The line of anchors.log that says a line's history was deleted (its older chain
    heads no longer apply): "<key> reset ts=<ns> why=<word>"."""
    return f"{key} reset ts={ts} why={re.sub(r'[^A-Za-z0-9_-]', '-', why) or '-'}"


# anchors.log is a hash chain of lines: each ends in " prev=<hex>", the SHA-256 of the line
# before it (64 zeros for the first). The audit log's record of it names how many lines it
# had and the hash of the last (anchors_digest_text): a line changed or removed up to there
# breaks the chain or that hash; lines after it are "unconfirmed" (written after the last
# record: a stop before it was recorded, or put in by hand) and not used.
ZERO_HASH = "0" * 64
_DIGEST_TEXT = re.compile(r"anchors\.log (\d+) lines last=([0-9a-f]{64})")


def line_hash(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def chained_lines(texts: Iterable[str], prev: str = ZERO_HASH) -> tuple[str, str]:
    """(anchors.log text of these lines, each with its " prev=", one per row; the hash of
    the last one)."""
    out = []
    for text in texts:
        line = f"{text} prev={prev}"
        out.append(line + "\n")
        prev = line_hash(line)
    return "".join(out), prev


def anchors_digest_text(lines: int, last: str) -> str:
    return f"anchors.log {lines} lines last={last}"


def parse_anchors_digest(text: str) -> Optional[tuple[int, str]]:
    m = _DIGEST_TEXT.search(text or "")
    return (int(m[1]), m[2]) if m else None


def anchors_log(text: str, digest: Optional[tuple[int, str]]) -> dict[str, Any]:
    """anchors.log read against the audit log's newest record of it (`digest`: lines, the
    hash of the last; None: none found): {"heads": the newest head per line of the lines
    the record confirms (a reset removes a line's; none when there is no record or the file
    does not hold what it says), "chained": the same of every line whose chain holds (for a
    check without the audit log), "unconfirmed": the keys of the lines after the confirmed
    ones, "lines" / "last": the confirmed lines and the hash of the last, "problem": English
    text ("" when the file holds what the record says)}."""
    rows = text.split("\n")
    rows.pop()   # ("" after the last line feed, or a line a stop cut: not written whole)
    hashes: list[str] = []
    prev = ZERO_HASH
    for row in rows:
        _body, sep, link = row.rpartition(" prev=")
        if not sep or link != prev:
            break
        prev = line_hash(row)
        hashes.append(prev)
    ok = len(hashes)
    problem = ""
    if digest is None:
        n = 0
        if rows:
            problem = ("the audit log has no record of anchors.log (rotated out, or replaced): "
                       "its chain heads are not confirmed")
    else:
        n = digest[0]
        if n > ok or (n and hashes[n - 1] != digest[1]):
            problem = (f"anchors.log does not hold what the audit log's record of it says "
                       f"({digest[0]} lines, the last {digest[1][:16]}...): chain heads in it "
                       "were changed or removed")
            n = 0

    def heads_of(part: list[str]) -> dict[str, dict[str, Any]]:
        heads: dict[str, dict[str, Any]] = {}
        for row in part:
            body = row.rpartition(" prev=")[0]
            head = parse_anchor(body) if " seq=" in body else None
            if head is not None:
                heads[head["key"]] = head
                continue
            m = _RESET_TEXT.fullmatch(body.strip())
            if m is not None:
                heads.pop(m["key"], None)
        return heads

    unconfirmed = set()
    for row in rows[n:]:
        m = re.match(r"([mc]-[A-Za-z0-9_]{1,64}) ", row)
        if m:
            unconfirmed.add(m[1])
    return {"heads": heads_of(rows[:n]), "chained": heads_of(rows[:ok]),
            "unconfirmed": unconfirmed, "lines": n, "last": hashes[n - 1] if n else ZERO_HASH,
            "problem": problem}


def read_anchors(path: str, text: Optional[str] = None,
                 digest: Optional[tuple[int, str]] = None) -> dict[str, dict[str, Any]]:
    """The newest chain head per line in anchors.log (`text`: its content, else read from
    `path`; missing: {}), from its lines whose hash chain holds (with `digest`, the audit
    log's record of it: only the lines it confirms). See anchors_log."""
    if text is None:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            return {}
    got = anchors_log(text, digest)
    return got["heads"] if digest is not None else got["chained"]


def anchor_time(head: Optional[dict[str, Any]]) -> str:
    """When a chain head was taken, as UTC text ("?" when unknown)."""
    try:
        t = datetime.datetime.fromtimestamp(int((head or {})["ts"]) / 1e9,
                                            datetime.timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return "?"
    return t.strftime("%Y-%m-%d %H:%M:%S UTC")


__all__ = ["HistoryReader", "SegInfo", "Cancelled", "write_archive", "verify_path",
           "chained_lines", "anchors_log", "anchors_digest_text", "parse_anchors_digest",
           "open_source",
           "anchor_text", "parse_anchor", "anchor_time", "reset_text", "read_anchors",
           "time_ordered", "PAGE_MAX"]
