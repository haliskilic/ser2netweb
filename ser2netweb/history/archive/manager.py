"""ArchiveManager (state.archive): sends each line's traffic history to the archive
destinations (config.json's history.archive), file after file, and the configuration
backups too (encrypted).

What a destination has of a line is its watermark: the number of the last record it got
(record numbers go on across segments and restarts, history/reader.py) and the identity of
the line's history it belongs to (the manifest's created_ns: a history deleted and begun
again, a mapping id brought back by a restore, a lost folder, numbers its records anew;
and the segment that holds that record, by its number and its header's time, so a
manifest.json that was damaged and written again is still the same history).
Each upload is the records after the watermark up to the newest one written, so nothing is
sent twice and nothing is left out; when the identity changes, or the watermark is above
the newest record, the history began again: the destination takes it from its first
record, and the next file and the log say so. The watermark moves only once the file is in
place, and it is kept in data/history/archive.json (private, written atomically, the folder
synced), so a restart goes on where it was. Before a file goes up its name, records and
SHA-256 are noted there too (before each try, with the identity of the history it was made
of): a round after a lost answer or a crash finds the file in place (exactly its size) and
finishes it (.sha256, that history's watermark) instead of sending it again; when its size
can't be told the file is made again from the last record confirmed (a duplicate, never a
gap).

A file holds at most FILE_SOURCE_MAX bytes of the history as stored and FILE_OUTPUT_MAX
bytes as written (an export cut there goes on in the next file). It is made in
data/history/.archive-tmp, gzip-compressed while it is written when the destination wants
gzip (never a whole uncompressed copy beside it); it may not take the data disk below its
free-space floor (with what the other destinations' files hold), so archiving never makes
the history delete records to make room: without that room the round fails and says so. A
round sends as many files as it takes. The raw archive format sends whole segments, each
once it is closed; a BLF file holds at most export.BLF_RECORDS_MAX records (it is made whole
before it is sent). A block whose bytes are wrong (the reader's GAP "damaged" of kind
"format", read again to be sure: still_damaged) ends the file before it; its records are
passed over and said in the next file (and its .sha256), counted (status "damaged") and
logged, and the archive goes on after it. A read that failed otherwise (kind "io": no file
descriptor left, a file another program holds, a segment gone) is not passed over: the file
is not sent (export.ExportError), the line fails this round and waits for its back-off, its
watermark stays. A segment the line dropped while the file waited for the make thread makes
the file planned again (_Replan): those records are missed, never claimed. A snapshot alone
is no file.

The files are made in the archive's own threads, one at a time (THREADS["make"]: making
them is Python that holds the GIL; one at a time keeps the event loop's lag low, more at once
would not be faster), and sent in THREADS["upload"] (I/O); the watcher's look at the lines
and archive.json in THREADS["check"], an admin's passphrase in THREADS["admin"], Test
connection in THREADS["test"] (never behind a transfer): never in the event loop's default threads
(serial ports, config.json) or the History tab's.

When a destination uploads (a round of all its lines, then the configuration backup):
  * on its schedule: hourly (at the full hour, plus up to two minutes that differ per
    destination), daily (after local midnight) or when a segment of a line closes; at the
    start when such a time went by while ser2netweb did not run;
  * at once when the data a line has not sent yet reaches TRIGGER (half) of the line's
    size, whatever the schedule (the next drop of the oldest segment would come before
    the schedule otherwise);
  * at once when config.json changed and the destination receives the backups;
  * when an admin asks (Upload now).
Each line on its own: a line that fails, whatever it raised (a name the destination
refuses, a full folder, a format whose package is missing), does not stop the others (the
destination is "partial", the line's error is shown; a lost connection is made again once,
then the round ends), and waits for its own back-off (BACKOFF_S, in line_next_try; the
triggers don't start a round for it meanwhile; Upload now tries it at once); once it is
over, a round of its own ("retry") tries it, whatever the schedule. A round that can't
connect, or where no line went, is tried again likewise by a round of its own after
BACKOFF_S (30 s, 1, 2, 5, 10, 20, 30 min, then every 30 min; an SFTP host key to confirm
after HOST_KEY_RETRY_S); the waits run on time.monotonic(), so a clock set back or forward
does not move them. The configuration backup goes in every round that connects, also when
every line fails. From the FAILING_AFTER-th failure in a row (of the destination, or of one
line) it sends archive_failing, then at most once in NOTIFY_AGAIN_S (a day) while it goes
on. A pending retry is kept in archive.json: it goes on after a restart. A line whose oldest segment still holds data the destination has not got
while the line is within two segments of its size sends archive_behind (once until it is
caught up). Records the line dropped before they were sent are said in the next file's
.sha256 (and in a text file's first lines), counted, logged, and written to the line's
history as a GAP record. The count, and up to which record of each line it went, is kept in
data/history/archive-missed.json (written atomically): a restart neither counts nor says the
same records again. The destination's warning stays until an admin acknowledges it
(acknowledge_missed: audited, archive_missed_ack); the count itself goes on.

Each file goes to the name the destination's template gives (template.py; always ending in
the format's extension; "-2", "-3" when it is taken), under a temporary name first where
the protocol can rename, and gets a <file>.sha256 next to it: the SHA-256 in the form
`sha256sum -c` checks, then comment lines with the line, the records and times, the line's
chain head (HistoryManager.chain_head: `ser2netweb history verify --anchor` checks a line
against it) and what was not archived. Remote files are never deleted or written over.
"""
from __future__ import annotations

import asyncio
import contextvars
import datetime
import hashlib
import json
import os
import socket
import tempfile
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

from ... import __version__, asyncwait, storage
from ...config import CONSOLE_ENCODINGS, ConfigError, history_key_kind, node_label
from .. import budget
from .. import export as hx
from .. import records as R
from ..reader import HistoryReader, SegInfo, anchor_text, write_archive
from ..segment import BlockRef, SegHeader, read_manifest, while_busy
from ..store import HistoryStore
from . import crypto, template
from .protocols import (TIMEOUT_S, HostKeyUnknown, NameTaken, UploadError, describe,
                        load_protocol, open_destination, reason, unavailable)

STATE_FILE = "archive.json"        # data/history/archive.json: the watermarks, the status
MISSED_FILE = "archive-missed.json"   # ... and next to it what was counted dropped
TMP_DIR = ".archive-tmp"           # data/history/.archive-tmp: the files being made
CHECK_S = 15.0                     # how often the triggers are looked at
TRIGGER = 0.5                      # of a line's size not sent yet: upload now
FILE_SOURCE_MAX = 256 * 1024 * 1024   # the stored history one file holds at most
FILE_OUTPUT_MAX = 256 * 1024 * 1024   # ... and the bytes it is at most, as written
FILE_OUTPUT_MIN = 4 * 1024 * 1024     # the room a file needs at least above the floor
SPACE_MARGIN = 32 * 1024 * 1024       # kept free besides, above the shared floor (the
                                      # history keeps storage.history_floor(), above it);
                                      # on a small disk a quarter of the history's headroom
                                      # (margin())
SPACE_CHECK_BYTES = 8 * 1024 * 1024   # free space looked at again after so much written
FILES_PER_ROUND = 1000
BACKOFF_S = (30, 60, 120, 300, 600, 1200, 1800)
FAILING_AFTER = 3
PENDING_MAX = 200                  # .sha256 files of a destination kept to be sent again
CLOSE_S = 5.0                      # how long a stop waits for the rounds under way
TEST_S = TIMEOUT_S + 15            # ... and an admin for a Test connection's answer
STATE_TRIES_S = 2.0                # archive.json that can't be read: tried so long
NOTIFY_AGAIN_S = 24 * 3600         # archive_failing again for the same failure: once a day
HOST_KEY_RETRY_S = 3600            # an unconfirmed SFTP host key: tried again so seldom
SPREAD_S = 120                     # an hourly / daily round starts up to so long after
PERIOD_S = {"hourly": 3600, "daily": 25 * 3600}   # (a due time further off: the clock went back)
THREADS = {"upload": 4,            # the archive's own threads: files sent (I/O)
           "make": 1,              # ... files made (CPU: one at a time keeps the loop free)
           "check": 2,             # ... the watcher's look at the lines, archive.json
           "admin": 1,             # ... an admin's passphrase
           "test": 4}              # ... Test connection (one may hang: a dead mount)
# what a destination is: where it connects and who it signs in as there. A stored secret
# goes only to the destination it was saved for: when one of these changes, it has to be
# typed again
TARGET_FIELDS = ("protocol", "host", "port", "url", "username", "folder", "bucket", "region",
                 "s3_addressing", "ca_file", "plain_trusted", "service_account")


def _mono() -> float:
    """The clock back-off deadlines run on (a clock set back or forward does not move
    them)."""
    return time.monotonic()


def _now() -> float:
    return time.time()


def next_due(schedule: str, now: float, offset: float = 0.0) -> Optional[float]:
    """When a round on this schedule is due next (unix time), None for "segment" (no time
    of its own)."""
    if schedule == "hourly":
        due = (now // 3600) * 3600 + offset
        return due + 3600 if due <= now else due
    if schedule == "daily":
        t = datetime.datetime.fromtimestamp(now).astimezone()
        midnight = t.replace(hour=0, minute=0, second=0, microsecond=0)
        due = midnight.timestamp() + offset
        if due <= now:
            due = (midnight + datetime.timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp() + offset
            if due <= now:   # (a day of 25 hours)
                due += 3600
        return due
    return None


def last_due(schedule: str, now: float, offset: float = 0.0) -> Optional[float]:
    """When a round on this schedule was due last (at or before `now`), None for "segment"."""
    if schedule == "hourly":
        due = (now // 3600) * 3600 + offset
        return due if due <= now else due - 3600
    if schedule == "daily":
        midnight = datetime.datetime.fromtimestamp(now).replace(
            hour=0, minute=0, second=0, microsecond=0)
        due = midnight.timestamp() + offset
        if due > now:
            due = (midnight - datetime.timedelta(days=1)).timestamp() + offset
        return due
    return None


def backoff(failures: int) -> float:
    """The wait before the next try after `failures` failed rounds in a row."""
    return float(BACKOFF_S[min(max(failures, 1), len(BACKOFF_S)) - 1])


def spread(dest_id: str) -> float:
    try:
        return float(int(dest_id[:6], 16) % SPREAD_S)
    except ValueError:
        return 0.0


@dataclass
class Plan:
    """One file of a line: the records after `after` up to `upto`; missed: the records the
    line dropped before the destination got them ((first, last), None); seqs: the raw
    archive's segments (first, last); more: records beyond it wait for the next file."""
    after: int
    upto: int
    missed: Optional[tuple[int, int]]
    seqs: Optional[tuple[int, int]]
    more: bool
    first_ts: Optional[int] = None
    last_ts: Optional[int] = None
    restarted: bool = False
    skipped: Optional[list] = None   # [[first, last, why], ...]: damaged blocks passed over
    lost: Optional[int] = None       # how many records `missed` is (None: all its numbers)


@dataclass
class Made:
    """A file made for a destination: its local temporary path, sha256, size, the times of
    its first and last records, the number of events."""
    path: str
    sha256: str
    size: int
    first_ts: Optional[int]
    last_ts: Optional[int]
    count: int
    damaged: Optional[tuple[int, int, str]] = None


class _Replan(Exception):
    """The line's history changed under a plan (a segment dropped while the file waited
    to be made): plan the file again from `after` (what was dropped is then missed)."""

    def __init__(self, after: int) -> None:
        super().__init__(after)
        self.after = after


class _Superseded(Exception):
    """The destination of a round was changed, switched off or deleted meanwhile: the round
    ends without a failure (_give_way)."""


class _Either:
    """Set when either flag is (the manager stops, or this round ended)."""

    def __init__(self, a: Any, b: Any) -> None:
        self.a, self.b = a, b

    def is_set(self) -> bool:
        return self.a.is_set() or self.b.is_set()


def still_damaged(reader: Any, no: int) -> bool:
    """Is the block that holds record `no` (a file may end inside one) damaged when read again (no cache)?
    Its bytes are wrong only then; a block that reads fine now, or whose segment is gone, is
    not passed over."""
    for info in reader.segments():
        for ref in info.blocks:
            if ref.first_no <= no <= ref.last_no:   # (a block that can't be read is never cached)
                evs = reader._events_of(info, ref)
                return len(evs) == 1 and hx.damage_of(evs[0]) is not None and \
                    evs[0].attrs.get("kind") == "format"
    return False


@dataclass(frozen=True)
class Segment:
    """What the archive looks at of a segment: its blocks as one that spans them all (the
    first and last record, the smallest and largest time), [] when it has none; steps: the
    record numbers skipped inside it (first, last: _learn_skips); skipped: those its
    "unclean-stop" MARK names, looked for only when its numbers do not go on from the
    segment before it; unread: why reading it failed just now ("" when it did not; wrong
    bytes are no such failure)."""
    seq: int
    size: int
    closed: bool
    header: Optional[SegHeader]
    blocks: list[BlockRef]
    steps: tuple[tuple[int, int], ...] = ()
    unread: str = ""
    skipped: Optional[tuple[int, int]] = None


def unread(infos: list[Segment], after: Optional[int]) -> Optional[Segment]:
    """A segment that could not be read just now and may hold records after `after` (None:
    any may): no file is planned without it, its records would be left out unsaid."""
    for i in reversed(infos):
        if i.unread:
            return i
        if after is not None and i.blocks and i.blocks[0].first_no <= after + 1:
            return None   # (all before it were sent)
    return None


class LineIndex:
    """A line's segments as the watcher and the plans need them (Segment), without the
    block index a HistoryReader keeps (some 300 bytes a block, and a quiet line has a block
    a second): a closed segment is read once, of the one being written only what came since
    the last look; one whose reading failed is read again at the next look. Any thread; the
    reading holds a place of the CPU budget."""

    def __init__(self, folder: str, cancel: Any = None) -> None:
        self.folder, self.cancel = folder, cancel
        self._lock = threading.Lock()
        self._infos: dict[int, SegInfo] = {}
        self._steps: dict[int, tuple[tuple[int, int], ...]] = {}
        self._skipped: dict[int, Optional[tuple[int, int]]] = {}   # (_mark_of)
        self._gen: Any = None

    def look(self) -> tuple[list[Segment], Optional[dict[str, Any]]]:
        """(the segments kept, oldest first, the manifest) as they are now. Blocking."""
        with self._lock, HistoryReader(self.folder, folder=True) as reader:
            man = reader.manifest()
            oldest = man["anchor_seq"] if man is not None else 0
            gen = (man or {}).get("created_ns")
            if gen != self._gen:   # (a history begun again: other files of the same names)
                self._gen, self._infos, self._skipped = gen, {}, {}
            infos: dict[int, SegInfo] = {}
            for seq, name, size, mtime in reader._src.segments():
                if seq < oldest:
                    continue
                info = self._infos.get(seq)
                if info is None or info.header is None or info.name != name or \
                        size < info.size or (
                            info.closed and (size, mtime) != (info.size, info.mtime)):
                    info = SegInfo(seq, name, size, mtime)   # (new, or not readable then)
                    self._steps.pop(seq, None)
                    self._skipped.pop(seq, None)
                    self._read(reader, info)
                elif info.problem or (not info.closed and size > info.size):
                    info.size, info.mtime = size, mtime
                    self._read(reader, info)
                if info.problem and reader._dropped(info):   # (since it was listed)
                    continue
                infos[seq] = info
            self._infos = infos
            self._steps = {seq: v for seq, v in self._steps.items() if seq in infos}
            self._skipped = {seq: v for seq, v in self._skipped.items() if seq in infos}
            for seq, info in infos.items():
                before = infos.get(seq - 1)
                if before is not None and before.blocks and info.blocks and \
                        info.blocks[0].first_no > before.blocks[-1].last_no + 1:
                    self._mark_of(reader, info)
            return [Segment(i.seq, i.size, i.closed, i.header, list(i.blocks),
                            self._steps.get(i.seq, ()),
                            # (reading failed, that may go by; wrong bytes stay wrong)
                            i.problem if i.io else "", self._skipped.get(i.seq))
                    for i in infos.values()], man

    def _mark_of(self, reader: HistoryReader, info: SegInfo) -> None:
        """The numbers a segment's "unclean-stop" MARK says were skipped, read once (the
        block index is not kept: read again for it)."""
        if info.seq in self._skipped:
            return
        fresh = SegInfo(info.seq, info.name, info.size, info.mtime)
        with budget.slot("archive", self.cancel):
            reader._read(fresh)
            if fresh.problem:   # (tried again at the next look)
                return
            try:
                skipped = reader.skipped_numbers(fresh)
            except OSError:
                return
        if skipped is not None or fresh.closed:   # (else it may still be written)
            self._skipped[info.seq] = skipped

    def _read(self, reader: HistoryReader, info: SegInfo) -> None:
        info.problem = ""
        with budget.slot("archive", self.cancel):
            reader._read(info)
        info.sx = None
        if len(info.blocks) > 1:
            steps = {(a.last_no + 1, b.first_no - 1) for a, b in
                     zip(info.blocks, info.blocks[1:], strict=False)
                     if b.first_no - a.last_no > HistoryStore.NO_MARGIN}
            if steps:   # (the store goes on in the same segment after an unclean stop)
                self._steps[info.seq] = tuple(sorted({*self._steps.get(info.seq, ()), *steps}))
            first, last = info.blocks[0].first_no, info.blocks[-1].last_no
            info.blocks = [info.blocks[0]._replace(
                first_no=first, nrec=last - first + 1,
                min_ts=min(b.min_ts for b in info.blocks),
                max_ts=max(b.max_ts for b in info.blocks))]


class NotMade(UploadError):
    """A line's file could not be made here (the history can't be read on, the data disk
    has no room for it): nothing was sent, the line fails this round, its watermark stays
    and the connection is kept for the other lines."""


class _Range:
    """A HistoryReader that gives the exporters only the records after `after` up to
    `upto` (and notes the first and last it gave); it stops early once `full()` says the
    file is as large as it may be (`cut`, `last_no`: where the file ends then), and before a
    block the reader can't read (`damaged`: (first, last, why) of its records after
    `after`). A snapshot alone is no event of a file (the exporters leave it out)."""

    def __init__(self, reader: Any, after: int, upto: int,
                 full: Optional[Callable[[], bool]] = None, narrow: bool = False) -> None:
        self._r = reader
        self.after, self.upto = after, upto
        self.narrow = narrow
        self.full = full
        self.first_ts: Optional[int] = None
        self.last_ts: Optional[int] = None
        self.last_no = after
        self.count = 0
        self.cut = False
        self.checked = False
        self.damaged: Optional[tuple[int, int, str]] = None

    def __getattr__(self, name: str) -> Any:   # (manifest, the session table, ...)
        return getattr(self._r, name)

    def segments(self) -> list:
        """The reader's segments; with `narrow` (a BLF file: what export.records_in counts)
        only those that hold records of the range, each with only those blocks (the rest of
        a segment as the reader has it)."""
        infos = self._r.segments()
        if not self.narrow:   # (the session lookups need the reader's own)
            return infos
        out = []
        for info in infos:
            blocks = [b for b in info.blocks
                      if b.last_no > self.after and b.first_no <= self.upto]
            if blocks:
                out.append(_Blocks(info, blocks))
        return out

    def _start(self) -> int:
        """The cursor the reader starts after: before the block that holds the first record
        of the range (a damaged block is one event numbered by its first record)."""
        for info in self._r.segments():
            if not info.blocks or info.blocks[-1].last_no <= self.after:
                continue   # (sent: its block index is not read)
            for b in info.blocks:
                if b.first_no <= self.after + 1 <= b.last_no:
                    return b.first_no - 1
        return self.after

    def _check_start(self) -> None:
        """The oldest record kept is still at most the first of the range (once events come:
        what was listed for them had it then too). Raises _Replan: the line dropped some
        since the plan, they are missed."""
        self.checked = True
        oldest = next((i.blocks[0].first_no for i in self._r.segments() if i.blocks), None)
        if oldest is None or oldest > self.after + 1:
            raise _Replan(self.after)

    def iter_events(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
                    **filters: Any) -> Any:
        filters.pop("cursor", None)
        for ev in self._r.iter_events(from_ns, to_ns, cursor=str(self._start()), **filters):
            if not self.checked:
                self._check_start()
            why = hx.damage_of(ev)
            if why is not None:
                last = ev.no + max(1, int(ev.attrs.get("records") or 1)) - 1
                if last <= self.after:
                    continue
                if ev.no > self.upto:
                    break
                if ev.attrs.get("why") == "dropped":   # (the limit dropped its segment
                    raise _Replan(self.after)           # while it was read: missed)
                if ev.attrs.get("kind") != "format":   # (reading failed: it may go by)
                    raise hx.ExportError(f"the history could not be read ({why}): tried "
                                         "again later")
                self.damaged = (max(ev.no, self.after + 1), last, why)
                self.cut = True
                break
            if ev.no <= self.after:
                continue
            if ev.no > self.upto:
                break
            if self.count and self.full is not None and self.full():
                self.cut = True
                break
            if ev.type != R.SNAPSHOT:   # (no line of a file: not counted, not timed)
                if self.first_ts is None:
                    self.first_ts = ev.ts
                self.last_ts = ev.ts
                self.count += 1
            self.last_no = ev.no
            yield ev
        if not self.checked:
            self._check_start()


class _Blocks:
    """A segment of the reader with only some of its blocks."""

    def __init__(self, info: Any, blocks: list) -> None:
        self._info, self.blocks = info, blocks

    def __getattr__(self, name: str) -> Any:
        return getattr(self._info, name)


def records_cap(infos: list, after: int, upto: int, most: int) -> int:
    """The record a file of at most `most` records after `after` ends at (by the block
    index, whole blocks): `upto`, or the last record of the last block that still fits
    (the first block at least)."""
    total, end = 0, after
    for info in infos:
        for b in info.blocks:
            if b.last_no <= after or b.first_no > upto:
                continue
            total += b.nrec
            if total > most and end > after:
                return end
            end = min(b.last_no, upto)
    return upto


def unsent_bytes(infos: list, after: int) -> int:
    """The stored bytes of the records after `after` (a segment that is partly sent counts
    in proportion to its records)."""
    total = 0
    for info in infos:
        if not info.blocks:
            continue
        lo, hi = info.blocks[0].first_no, info.blocks[-1].last_no
        if hi <= after:
            continue
        if lo > after:
            total += info.size
        else:
            total += int(info.size * (hi - after) / max(1, hi - lo + 1))
    return total


def newest_no(infos: list) -> int:
    with_blocks = [i for i in infos if i.blocks]
    return with_blocks[-1].blocks[-1].last_no if with_blocks else 0


def seg_of(infos: list, no: int) -> Optional[list]:
    """[seq, created_ns] of the segment that holds record `no` (its header's time: a
    segment of a history begun again never has it), None when none does."""
    for i in infos:
        if i.blocks and i.blocks[0].first_no <= no <= i.blocks[-1].last_no and i.header:
            return [i.seq, i.header.created_ns]
    return None


def same_history(mark: dict[str, Any], infos: list) -> bool:
    """Is the line's history still the one the watermark belongs to although its manifest
    names another (a manifest.json that was damaged and written again)? Yes when the
    watermark's segment is there with its own header time, or when it was dropped since
    and the oldest segment kept goes on after it (later number, records after the
    watermark)."""
    seg = mark.get("seg")
    if not isinstance(seg, list) or len(seg) != 2 or not infos:
        return False
    newest = newest_no(infos)
    if not newest or int(mark["no"]) > newest:
        return False
    for i in infos:
        if i.seq == seg[0]:
            return i.header is not None and i.header.created_ns == seg[1]
    first = next((i for i in infos if i.blocks), None)
    return first is not None and first.seq > seg[0] and first.blocks[0].first_no > int(mark["no"])


def restarted(mark: Optional[dict[str, Any]], gen: Any, infos: list) -> bool:
    """Did the line's history begin again since the destination's watermark? (another
    identity that is not the same history, or a watermark above the newest record)"""
    if not mark or "no" not in mark:
        return False
    if mark.get("gen") is not None and gen is not None and mark["gen"] != gen:
        return not same_history(mark, infos)
    newest = newest_no(infos)
    return bool(newest) and int(mark["no"]) > newest


def _absent(infos: list, first: int, last: int) -> bool:
    """Is the file of a segment between the segments `first` and `last` not there? (one
    that is there but damaged is listed, without blocks: its records are passed over when
    they are read)"""
    return last - first - 1 > sum(first < i.seq < last for i in infos)


def plan(infos: list, mark: Optional[dict[str, Any]], raw: bool,
         limit: int = FILE_SOURCE_MAX) -> Optional[Plan]:
    """The next file of a line whose segments are `infos` (reader.segments()) for a
    destination whose watermark entry is `mark` (None, or one without "no": it has none of
    the line yet). None when there is nothing to send."""
    with_blocks = [i for i in infos if i.blocks]
    if not with_blocks:
        return None
    first_no = with_blocks[0].blocks[0].first_no
    known = bool(mark) and "no" in mark   # type: ignore[operator]
    after = int(mark["no"]) if known else first_no - 1   # type: ignore[index]
    missed = None
    if known and first_no > after + 1:
        missed = (after + 1, first_no - 1)
        after = first_no - 1
    cut = False
    for a, b in zip(with_blocks, with_blocks[1:], strict=False):
        lo, hi = a.blocks[-1].last_no + 1, b.blocks[0].first_no - 1
        if hi < lo or hi <= after or not _absent(infos, a.seq, b.seq):
            continue
        if lo <= after + 1:   # (next: missed like those the line dropped)
            missed = (missed[0] if missed else after + 1, hi)
            after = hi
        else:   # (the file ends before them)
            with_blocks, cut = [i for i in with_blocks if i.seq <= a.seq], True
            break
    if raw:
        todo = [i for i in with_blocks if i.closed and i.blocks[-1].last_no > after]
        if not todo:
            return None
        taken: list[Any] = []
        size = 0
        for i in todo:
            if taken and size + i.size > limit:
                break
            taken.append(i)
            size += i.size
        return Plan(after, taken[-1].blocks[-1].last_no, missed,
                    (taken[0].seq, taken[-1].seq), cut or len(taken) < len(todo),
                    min(b.min_ts for i in taken for b in i.blocks),
                    max(b.max_ts for i in taken for b in i.blocks))
    last_no = with_blocks[-1].blocks[-1].last_no
    if last_no <= after:
        return None if missed is None else Plan(after, after, missed, None, False)
    size, upto = 0, last_no
    for i in with_blocks:
        hi = i.blocks[-1].last_no
        if hi <= after:
            continue
        size += unsent_bytes([i], after)
        if size >= limit:
            upto = hi
            break
    return Plan(after, upto, missed, None, cut or upto < last_no)


def _bare(mark: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A watermark entry without a file it was about to send."""
    return {k: v for k, v in (mark or {}).items() if k != "intent"}


def _sent_of(mark: Optional[dict[str, Any]]) -> dict[str, Any]:
    """The time a file of the line last went to the destination, kept over a watermark
    entry made again (the files there stay)."""
    sent = (mark or {}).get("sent")
    return {"sent": sent} if isinstance(sent, (int, float)) and not isinstance(sent, bool) \
        else {}


def at_risk(infos: list, after: Optional[int], limit: Optional[int],
            disk_low: bool = False) -> bool:
    """Would the line's next segment drops lose records the destination has not got? (its
    oldest segment holds some, and the line is within two segments of its size, or the disk
    is near the history's floor, where the oldest segments of all lines go: disk_low)"""
    with_blocks = [i for i in infos if i.blocks]
    if not with_blocks:
        return False
    oldest = with_blocks[0]
    if after is not None and oldest.blocks[-1].last_no <= after:
        return False
    if disk_low and len(with_blocks) > 1:   # (a line keeps its newest segment)
        return True
    if not limit:
        return False
    used = sum(i.size for i in infos)
    seg = max((i.size for i in infos if i.closed), default=limit // 8)
    return used + 2 * seg >= limit


class _Sink:
    """The local file of an upload: written through gzip when asked (never uncompressed
    first), hashed and counted as written; it stops the export once `limit` bytes are
    written (full()), and fails when the data disk comes within `margin` (SPACE_MARGIN, less
    on a small disk: margin()) of its floor or the manager stops."""

    def __init__(self, path: str, gz: bool, limit: int, room: Callable[[], Optional[int]],
                 cancel: Any, margin: int = SPACE_MARGIN) -> None:
        self.fh = open(path, "wb")
        self.z = zlib.compressobj(6, zlib.DEFLATED, 31) if gz else None
        self.limit, self.room, self.cancel, self.margin = limit, room, cancel, margin
        self.digest = hashlib.sha256()
        self.size = 0
        self._checked = 0

    def full(self) -> bool:
        return self.size >= self.limit

    def _out(self, data: bytes) -> None:
        if not data:
            return
        self.fh.write(data)
        self.digest.update(data)
        self.size += len(data)
        if self.size - self._checked >= SPACE_CHECK_BYTES:
            self._checked = self.size
            free = self.room()
            if free is not None and free < self.margin:
                raise NotMade("the data disk is almost full: the file to send was not "
                              "finished (the history's oldest records would go for it)")

    def write(self, data: bytes) -> None:
        if self.cancel.is_set():
            raise UploadError("stopped")
        self._out(self.z.compress(data) if self.z is not None else data)

    def close(self) -> None:
        try:
            if self.z is not None:
                z, self.z = self.z, None
                self._out(z.flush())
        finally:   # (a full disk: closed too, Windows can't remove an open file)
            self.fh.close()


def check_destination(dest: Any) -> None:
    """Raises ConfigError when a destination can't be kept (ArchiveDestination.problem)."""
    if problem := dest.problem():
        raise ConfigError(problem)


# ---------------------------------------------------------------------------- changes (admin)
_TEXT_FIELDS = ("name", "protocol", "host", "url", "username", "folder", "bucket", "region",
                "s3_addressing", "ca_file", "format", "can_format", "schedule", "template",
                "host_key")
_BOOL_FIELDS = ("enabled", "plain_trusted", "gzip", "backups", "service_account")


def destination_from(data: Any, base: Any = None, key_confirmed: bool = False) -> Any:
    """A destination from what an edit sent (the REST API's JSON, the form's fields read
    into the same shape) over `base` (the stored one, None for a new one). A secret that is
    left out, "" or REDACTED keeps the stored one — only while the destination stays the
    same (TARGET_FIELDS): when one of them changes, every stored secret must be typed again
    (or removed with null), so it never goes to another server, port, account or folder
    than the one it was saved for. An SFTP host key goes with its server: another server has
    none, unless `key_confirmed` (the admin confirmed this very key for it in the form).
    Raises ConfigError (not an object, a value of the wrong type, a secret to type again);
    the rest is ArchiveDestination.problem()'s."""
    import copy

    from ...config import (ARCHIVE_SECRETS, REDACTED, ArchiveDestination, new_api_token_id)
    from ...i18n import _

    if not isinstance(data, dict):
        raise ConfigError(_("A destination is a JSON object."))
    known = set(_TEXT_FIELDS) | set(_BOOL_FIELDS) | {"port", "lines", "credentials", "id"}
    if unknown := sorted(set(data) - known):
        raise ConfigError(_("Not a setting of an archive destination: {0}.").format(
            ", ".join(unknown)))
    dest = copy.deepcopy(base) if base is not None else ArchiveDestination(id=new_api_token_id())
    for key in _TEXT_FIELDS:
        if key in data:
            value = data[key]
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise ConfigError(_("{0} is text.").format(key))
            setattr(dest, key, value.strip())
    for key in _BOOL_FIELDS:
        if key in data:
            if not isinstance(data[key], bool):
                raise ConfigError(_("{0}: use true or false (JSON booleans), not a string.")
                                  .format(key))
            setattr(dest, key, data[key])
    if "port" in data:
        port = data["port"]
        if isinstance(port, str) and port.strip().isdigit():
            port = int(port.strip())
        elif port in (None, ""):
            port = 0
        if isinstance(port, bool) or not isinstance(port, int):
            raise ConfigError(_("The port is a number from 1 to 65535 (0: the protocol’s own)."))
        dest.port = port
    if "lines" in data:
        lines = data["lines"]
        if lines in (None, "all", ""):
            lines = []
        if not isinstance(lines, list) or not all(isinstance(k, str) for k in lines):
            raise ConfigError(_("The lines are all, or a list of line keys (m-… for a "
                                "mapping, c-… for a CAN bus)."))
        dest.lines = sorted(set(lines))
    fresh: set[str] = set()
    removed: set[str] = set()
    if "credentials" in data:
        creds = data["credentials"]
        if creds is None:
            creds = {k: None for k in ARCHIVE_SECRETS}
        if not isinstance(creds, dict):
            raise ConfigError(_("The credentials are a JSON object."))
        if unknown := sorted(set(creds) - set(ARCHIVE_SECRETS)):
            raise ConfigError(_("Not a credential of an archive destination: {0}.").format(
                ", ".join(unknown)))
        kept = dict(dest.credentials or {})
        for k, v in creds.items():
            if v is None:
                kept.pop(k, None)
                removed.add(k)
            elif not isinstance(v, str):
                raise ConfigError(_("{0} is text.").format(k))
            elif v not in ("", REDACTED):
                kept[k] = v.replace("\r\n", "\n") if k == "ssh_key" else v
                fresh.add(k)
        dest.credentials = kept
    target = base is not None and any(getattr(dest, f) != getattr(base, f)
                                      for f in TARGET_FIELDS)
    repinned = base is not None and bool(base.host_key) and dest.host_key != base.host_key
    if base is not None and (target or repinned):
        stale = [k for k in (base.credentials or {}) if base.secret(k)
                 and k not in fresh and k not in removed]
        if stale and target:
            raise ConfigError(_("The server, its port, the account or the folder changed: type "
                                "the password and keys again (a stored one goes only to where "
                                "it was saved for)."))
        if stale:   # (the pin is all that stands between the password and another server)
            raise ConfigError(_("The confirmed SSH host key changed: type the password and "
                                "keys again in the destination’s form (a stored one goes only "
                                "to the server it was confirmed for)."))
        if dest.protocol == "sftp" and dest.host_key == base.host_key and not key_confirmed and (
                dest.host, dest.port, dest.protocol) != (base.host, base.port, base.protocol):
            # (another server: its key is to be confirmed; the form sends the old one along)
            dest.host_key = ""
    if base is not None:
        dest.id = base.id
    return dest


def _settings(dest: Any) -> dict[str, Any]:
    """What a round goes by of a destination's settings."""
    return {k: v for k, v in dest.to_dict().items()
            if k not in ("name", "enabled", "schedule", "backups")}


def _whole_number(v: Any, least: int = 0) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= least


def _clean_mark(mark: Any) -> Optional[dict[str, Any]]:
    """A line's watermark entry read from archive.json: what is of another type than it
    should be is left out; None when the watermark itself is."""
    if not isinstance(mark, dict) or not _whole_number(mark.get("no", 0), -1):
        return None

    def numbers(v: Any, n: int) -> bool:
        return isinstance(v, list) and len(v) >= n and all(_whole_number(x) for x in v[:n])

    def intent(v: Any) -> bool:
        return isinstance(v, dict) and all(_whole_number(v.get(k)) for k in
                                           ("upto", "seq", "size"))

    fits: dict[str, Callable[[Any], bool]] = {
        "seq": _whole_number, "missed": lambda v: numbers(v, 2), "intent": intent,
        "skipped": lambda v: isinstance(v, list) and all(
            numbers(x, 2) and len(x) == 3 for x in v)}
    return {k: v for k, v in mark.items() if k not in fits or fits[k](v)}


def _clean_marks(m: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """(a destination's entry read from archive.json, the lines whose watermark was none)."""
    out = {k: v for k, v in m.items() if k not in ("lines", "pending", "backup", "since")}
    lines = m.get("lines")
    marks = {k: _clean_mark(v) for k, v in lines.items()} if isinstance(lines, dict) else {}
    out["lines"] = {k: v for k, v in marks.items() if v is not None}
    pending = m.get("pending")
    kept = [x for x in pending if isinstance(x, dict) and isinstance(x.get("path"), str)
            and isinstance(x.get("data"), str)] if isinstance(pending, list) else []
    if kept:
        out["pending"] = kept
    backup = m.get("backup")
    if isinstance(backup, dict) and _whole_number(backup.get("seq", 0)):
        out["backup"] = backup
    if isinstance(m.get("since"), (int, float)):
        out["since"] = m["since"]
    return out, [k for k, v in marks.items() if v is None]


def view(dest: Any) -> dict[str, Any]:
    """A destination as the pages and the REST API show it: its secrets REDACTED where set
    (never their value)."""
    from ...config import ARCHIVE_SECRETS, REDACTED
    from .protocols import fingerprint

    d = dest.to_dict()
    d["credentials"] = {k: REDACTED if dest.secret(k) else "" for k in ARCHIVE_SECRETS}
    d["where"] = describe(dest)
    d["host_key_fingerprint"] = fingerprint(dest.host_key) if dest.host_key else ""
    return d


class _Changes:
    """The admin's changes of history.archive (mixed into ArchiveManager)."""

    state: Any

    def _audit(self, action: str, detail: str, user: str, ip: str) -> None:
        self.state.audit(ip, action, detail, user)

    async def save_destination(self: Any, data: Any, dest_id: str = "", *, user: str = "",
                               ip: str = "local", key_confirmed: bool = False) -> Any:
        """Add a destination (no dest_id) or change one; written to config.json at once,
        audited (archive_add / archive_change, without secrets). Returns it. Raises
        ConfigError (KeyError for an unknown dest_id)."""
        from ...config import ARCHIVE_DESTINATIONS_MAX
        from ...i18n import _
        from .protocols import fingerprint

        settings = self.state.config.history.archive
        base = settings.get(dest_id) if dest_id else None
        if dest_id and base is None:
            raise KeyError(dest_id)
        if not dest_id and len(settings.destinations) >= ARCHIVE_DESTINATIONS_MAX:
            raise ConfigError(_("At most {0} archive destinations.").format(
                ARCHIVE_DESTINATIONS_MAX))
        dest = destination_from(data, base, key_confirmed)
        if dest.backups and not settings.backup_secret:
            raise ConfigError(_("Configuration backups go to a destination only encrypted: "
                                "set the backup passphrase first."))
        check_destination(dest)
        if dest.protocol == "folder":   # (#228: only in the folders it may use)
            from ...config import (archive_allowed_folders, archive_folder_inside,
                                   archive_folder_refusal)
            allowed, source = archive_allowed_folders(settings)
            if allowed is not None:
                try:   # (resolved: in a thread)
                    inside = await self._in("check", archive_folder_inside,
                                            dest.folder.strip(), allowed)
                except (OSError, ValueError):
                    inside = False
                if not inside:
                    raise ConfigError(archive_folder_refusal(dest.folder.strip(), allowed,
                                                             source))
        if dest.can_format == "blf" and (base is None or base.can_format != "blf"):
            try:   # (BLF is written through python-can: refused here, not in every round;
                # in the caller's context: the page's language)
                await self._in("check", contextvars.copy_context().run, hx.check, "blf", "can")
            except hx.FormatUnavailable as e:
                raise ConfigError(str(e)) from None
        if any(d.name == dest.name and d.id != dest.id for d in settings.destinations):
            raise ConfigError(_("Another destination is called {0}.").format(dest.name))
        async with self.state.edit_config():
            dests = self.state.config.history.archive.destinations
            if base is None:
                dests.append(dest)
            else:
                dests[[d.id for d in dests].index(dest.id)] = dest
        what = "archive_add" if base is None else "archive_change"
        detail = f"{dest.name} ({dest.protocol}, {describe(dest)})"
        if base is not None and base.credentials != dest.credentials:
            detail += " credentials changed"   # (never which, never their value)
        if dest.host_key and dest.host_key != (base.host_key if base is not None else ""):
            detail += f" host key {fingerprint(dest.host_key)}"
        self._audit(what, detail, user, ip)
        self.changed(dest.id)
        return dest

    async def delete_destination(self: Any, dest_id: str, *, user: str = "",
                                 ip: str = "local") -> Any:
        """Delete a destination (what it received stays where it is). Raises KeyError."""
        settings = self.state.config.history.archive
        dest = settings.get(dest_id)
        if dest is None:
            raise KeyError(dest_id)
        async with self.state.edit_config():
            dests = self.state.config.history.archive.destinations
            dests[:] = [d for d in dests if d.id != dest_id]
        self.forget(dest_id)
        await self._save()
        self._audit("archive_delete", f"{dest.name} ({dest.protocol}, {describe(dest)})",
                    user, ip)
        return dest

    async def pin_host_key(self: Any, dest_id: str, key: Any, *, user: str = "",
                           ip: str = "local") -> Any:
        """Confirm an SFTP server's host key (the line Test connection showed)."""
        from ...i18n import _
        from .protocols import fingerprint

        dest = self.state.config.history.archive.get(dest_id)
        if dest is None:
            raise KeyError(dest_id)
        if not isinstance(key, str) or not fingerprint(key.strip()):
            raise ConfigError(_("The SSH host key is not one (as “ssh-ed25519 AAAA…”)."))
        line = " ".join(key.split()[:2])
        await self.save_destination({"host_key": line}, dest_id, user=user, ip=ip)
        self._audit("archive_host_key", f"{dest.name}: {fingerprint(line)}", user, ip)
        return self.state.config.history.archive.get(dest_id)

    async def set_passphrase(self: Any, passphrase: Optional[str], *, user: str = "",
                             ip: str = "local") -> None:
        """Set the backup passphrase (only the public key and the authentication key it
        gives are kept: a new passphrase gives both anew), or remove it (None: no
        destination receives the backups any more). One at a time; audited (never the
        passphrase)."""
        from ...i18n import _

        if passphrase is not None:
            if problem := crypto.passphrase_problem(passphrase):
                raise ConfigError(problem)
            if (missing := crypto.missing()) is not None:
                raise ConfigError(_("Encrypted backups need the cryptography package: {0}")
                                  .format(missing.hint))
        async with self._passphrase_lock:   # (scrypt takes 128 MB: one at a time)
            if passphrase is None:
                async with self.state.edit_config():
                    a = self.state.config.history.archive
                    a.backup_secret = {}
                    for d in a.destinations:
                        d.backups = False
                self._audit("archive_passphrase", "removed: no configuration backup is sent",
                            user, ip)
                return
            secret = await self._in("admin", crypto.derive, passphrase)
            async with self.state.edit_config():
                self.state.config.history.archive.backup_secret = secret
        for d in self.state.config.history.archive.destinations:   # (sent again, new key)
            (self._marks.get(d.id) or {}).pop("backup", None)
        await self._save()
        self._audit("archive_passphrase", "set (new keys for the configuration backups)",
                    user, ip)
        self.wake()


class ArchiveManager(_Changes):
    """See the module docstring. Created with the AppState; start() / close() with its
    engine."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.folder = os.path.join(state.data_dir, "history")
        self.path = os.path.join(self.folder, STATE_FILE)
        self.missed_path = os.path.join(self.folder, MISSED_FILE)
        self.tmp = os.path.join(self.folder, TMP_DIR)
        self._marks: dict[str, dict[str, Any]] = {}
        self._status: dict[str, dict[str, Any]] = {}
        self._workers: dict[str, asyncio.Task] = {}
        self._asked: set[str] = set()          # Upload now, not started yet
        self._seen_seq: dict[tuple[str, str], int] = {}
        self._behind: dict[tuple[str, str], bool] = {}
        self._dropped_seen: dict[tuple[str, str], int] = {}    # (dest, line) -> first record
        self._missed_upto: dict[tuple[str, str], int] = {}     # ... the last one counted
        self._dropped_said: dict[tuple[str, str], dict[str, Any]] = {}
        self._missed_changed = False   # (seen, upto and the counts: archive-missed.json)
        self._missed_unwritten = False   # (its write failed: logged once until one works)
        self._indexes: dict[str, LineIndex] = {}   # line -> what _look() keeps of it
        self._reserved: dict[str, int] = {}    # dest id -> the bytes its file may take
        self._reserved_lock = threading.Lock()
        # line -> {"gen", "ranges", "no", "seg"}: record numbers no record ever had
        # (_learn_skips)
        self._skips: dict[str, dict[str, Any]] = {}
        # dest id -> (the destination its round began with, the flag that ends the round)
        self._rounds: dict[str, tuple[Any, threading.Event]] = {}
        self._again: set[str] = set()          # changed during its round: looked at at once
        self._tests: set[asyncio.Task] = set()   # Test connections given up, not ended yet
        self._cancel = threading.Event()       # set at close(): copy loops stop
        self._pools: dict[str, ThreadPoolExecutor] = {}
        self._backup_no: dict[str, Any] = {}   # {"digest", "number"}: config.json backed up
        self._task: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._save_lock = asyncio.Lock()
        self._passphrase_lock = asyncio.Lock()
        self._loaded = False
        self.started = False
        self._closed = False   # (close() is through: no new pool, nothing saved any more)

    # ---------------------------------------------------------------- life
    def pool(self, kind: str) -> ThreadPoolExecutor:
        """The archive's own threads of `kind` (THREADS), made when first needed. After
        close() there are none: a round that outlasted it ends as one cancelled."""
        if self._closed:
            raise asyncio.CancelledError("the archive is closed")
        pool = self._pools.get(kind)
        if pool is None:
            pool = self._pools[kind] = ThreadPoolExecutor(
                THREADS[kind], thread_name_prefix=f"history-archive-{kind}")
        return pool

    async def _in(self, kind: str, fn: Callable[..., Any], *args: Any) -> Any:
        """fn(*args) in the archive's `kind` threads (a file made: the CPU budget's,
        history/budget.py, deferring to the event loop)."""
        if kind == "make":
            budget.follow()
        return await asyncio.get_running_loop().run_in_executor(self.pool(kind), fn, *args)

    async def start(self) -> None:
        self._closed = False
        self._cancel.clear()
        await self._in("check", self._load)
        self._wake = asyncio.Event()
        self.started = True
        self._task = asyncio.create_task(self._watch(), name="history-archive")

    async def close(self) -> None:
        self.started = False
        self._cancel.set()
        task, self._task = self._task, None
        tasks = [t for t in [task, *self._workers.values()] if t is not None]
        for t in tasks:
            t.cancel()
        if tasks:   # (a round whose server is silent, a dead mount: not waited for)
            _done, late = await asyncio.wait(tasks, timeout=CLOSE_S)
            for t in late:
                t.add_done_callback(lambda t: t.cancelled() or t.exception())
        self._workers.clear()
        if self._loaded:
            await self._save()
        self._closed = True   # (a round not waited for: archive.json may be another's now)
        pools, self._pools = self._pools, {}
        for pool in pools.values():   # (a copy still running stops at `_cancel`)
            pool.shutdown(wait=False, cancel_futures=True)

    def _load(self) -> None:
        self._marks = {}
        try:
            doc = json.loads(self._read_state())
            marks = doc.get("destinations") if isinstance(doc, dict) else None
            for dest_id, m in (marks.items() if isinstance(marks, dict) else []):
                if isinstance(m, dict):
                    self._marks[dest_id], bad = _clean_marks(m)
                    for key in bad:
                        self.state.log(f"history archive: {self.path}: the watermark of "
                                       f"{key} is none: destination {dest_id} gets the line "
                                       "again from the oldest record kept")
            numbered = doc.get("backup") if isinstance(doc, dict) else None
            self._backup_no = numbered if isinstance(numbered, dict) and _whole_number(
                numbered.get("number", 0)) else {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            kept = self.path + ".unread"
            try:   # (what it says is not lost for good)
                while_busy(os.replace, self.path, kept)
                said = f", kept as {os.path.basename(kept)}"
            except OSError:
                said = ""
            self.state.log(f"history archive: {self.path} can't be read ({e}){said}: every "
                           "destination starts again from the oldest record kept")
        mono, now = _mono(), _now()
        for dest_id, m in self._marks.items():
            st = m.get("status")
            if isinstance(st, dict):
                try:
                    self._status[dest_id] = self._status_from(st, mono, now)
                except (TypeError, ValueError, OverflowError):   # (edited by hand, damaged)
                    self.state.log(f"history archive: {self.path}: the status of destination "
                                   f"{dest_id} is none: begun anew (its watermarks stay)")
        self._load_missed()
        self._loaded = True
        try:   # (what a stop left half made)
            for name in os.listdir(self.tmp):
                os.remove(os.path.join(self.tmp, name))
        except OSError:
            pass

    def _read_state(self) -> str:
        """archive.json's text; one that can't be read now (another program has it open on
        Windows, no file descriptor left) is tried again for STATE_TRIES_S. Blocking."""
        end = _mono() + STATE_TRIES_S
        while True:
            try:
                with open(self.path, encoding="utf-8") as fh:
                    return fh.read()
            except FileNotFoundError:
                raise
            except OSError:
                if _mono() >= end:
                    raise
                time.sleep(0.05)

    def _status_from(self, st: dict[str, Any], mono: float, now: float) -> dict[str, Any]:
        """A destination's status as archive.json has it."""
        cur = self._blank_status()
        for k in ("last_ok", "last_try"):
            cur[k] = float(st[k]) if st.get(k) is not None else None
        for k in ("error", "last_file"):
            cur[k] = str(st.get(k) or "")
        # a pending retry goes on after a restart: at its time, or sooner
        failures = cur["failures"] = int(st.get("failures") or 0)
        if failures:
            wait = min(float(st.get("retry_in") or 0), backoff(failures))
            cur.update(state="failing", retry=True, retry_at=mono + wait, next_try=now + wait)
        lines = st.get("line_errors")
        for key, entry in (lines.items() if isinstance(lines, dict) else []):
            if not isinstance(entry, dict) or not int(entry.get("failures") or 0):
                continue
            n = int(entry["failures"])
            wait = min(float(entry.get("retry_in") or 0), backoff(n))
            cur["line_errors"][key] = {"failures": n, "error": str(entry.get("error") or ""),
                                       "retry_at": mono + wait, "next_try": now + wait}
        return cur

    def _load_missed(self) -> None:
        """archive-missed.json: each destination's count of records dropped before it got
        them and how many of them an admin acknowledged, and per line the newest of them
        counted and the oldest record seen then (_count_missed, _note_behind). Blocking."""
        try:
            with open(self.missed_path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            self.state.log(f"history archive: {self.missed_path} can't be read ({e}): the "
                           "count of records dropped before they were sent starts again")
            return
        dests = doc.get("destinations") if isinstance(doc, dict) else None
        for dest_id, d in (dests.items() if isinstance(dests, dict) else []):
            if not isinstance(d, dict):
                continue
            try:
                missed = int(d.get("missed") or 0)
                acked = min(missed, max(0, int(d.get("acknowledged") or 0)))
                upto = {str(k): int(v) for k, v in (d.get("upto") or {}).items()}
                seen = {str(k): int(v) for k, v in (d.get("seen") or {}).items()}
            except (TypeError, ValueError, AttributeError):
                continue
            if missed > 0:
                self._st(dest_id).update(missed=missed, missed_acknowledged=acked)
            self._missed_upto.update({(dest_id, k): v for k, v in upto.items()})
            self._dropped_seen.update({(dest_id, k): v for k, v in seen.items()})
        skips = doc.get("skipped") if isinstance(doc, dict) else None
        for key, entry in (skips.items() if isinstance(skips, dict) else []):
            ranges = entry.get("ranges") if isinstance(entry, dict) else None
            if isinstance(ranges, list):
                no, seg = entry.get("no"), entry.get("seg")
                known = _whole_number(no) and isinstance(seg, list) and len(seg) == 2 and \
                    all(_whole_number(x) for x in seg)
                self._skips[key] = {"gen": entry.get("gen"), "ranges": [
                    r for r in ranges if isinstance(r, list) and len(r) == 2
                    and _whole_number(r[0]) and _whole_number(r[1], r[0])],
                    "no": no if known else 0, "seg": seg if known else None}

    def _dump_missed(self) -> str:
        """archive-missed.json's text: the destinations configured now (one that went
        without forget(), a config.json restored or edited while ser2netweb was stopped, is
        left out)."""
        doc: dict[str, Any] = {}
        known = {d.id for d in self.settings.destinations}
        for dest_id in sorted(({k[0] for k in (*self._missed_upto, *self._dropped_seen)}
                               | {k for k, v in self._status.items() if v.get("missed")})
                              & known):
            st = self._status.get(dest_id) or {}
            doc[dest_id] = {
                "missed": int(st.get("missed") or 0),
                "acknowledged": int(st.get("missed_acknowledged") or 0),
                "upto": {k: v for (d, k), v in self._missed_upto.items() if d == dest_id},
                "seen": {k: v for (d, k), v in self._dropped_seen.items() if d == dest_id}}
        return json.dumps({"destinations": doc, "skipped": self._skips}, indent=1,
                          sort_keys=True)

    def _folders_gone(self, keys: list[str]) -> list[str]:
        """Those of the lines whose history is no longer there. Blocking."""
        return [k for k in keys if not os.path.exists(os.path.join(self.folder, k))]

    async def _save_missed(self) -> None:
        """archive-missed.json, when what it holds changed."""
        if not self._missed_changed:
            return
        async with self._save_lock:
            if self._closed:
                return
            for key in await self._in("check", self._folders_gone, list(self._skips)):
                self._skips.pop(key, None)
            self._missed_changed = False
            text = self._dump_missed()
            try:
                await self._in("check", self._write, text, self.missed_path)
            except OSError as e:
                self._missed_changed = True   # (tried again at the next check)
                if not self._missed_unwritten:   # (once until a write works: a full disk
                    self._missed_unwritten = True   # is when records are dropped)
                    self.state.log(f"history archive: {self.missed_path} can't be written: "
                                   f"{e} (tried again at every check; said again once it "
                                   "has been written)")
                return
            self._missed_unwritten = False

    def _dump(self) -> str:
        doc: dict[str, Any] = {"destinations": {}, "backup": self._backup_no}
        mono = _mono()

        def left(retry_at: Any) -> Optional[float]:
            return max(0.0, float(retry_at) - mono) if retry_at else None

        for dest_id, m in self._marks.items():
            st = self._status.get(dest_id) or {}
            doc["destinations"][dest_id] = {**m, "status": {
                **{k: st.get(k) for k in ("last_ok", "last_try", "error", "last_file",
                                          "failures")},
                "retry_in": left(st.get("retry_at")),
                "line_errors": {k: {"failures": e.get("failures"), "error": e.get("error"),
                                    "retry_in": left(e.get("retry_at"))}
                                for k, e in (st.get("line_errors") or {}).items()}}}
        return json.dumps(doc, indent=1, sort_keys=True)

    def _write(self, text: str, path: str = "") -> None:
        """`text` as archive.json (or `path` next to it), atomically. Blocking."""
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.folder, prefix=".archive.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
            while_busy(os.replace, tmp, path or self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        if os.name == "posix":   # (the rename itself survives a power cut)
            try:
                dfd = os.open(self.folder, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass

    async def _save(self) -> None:
        await self._save_marks()
        await self._save_missed()

    async def _save_marks(self) -> None:
        """archive.json."""
        async with self._save_lock:
            if self._closed:
                return
            text = self._dump()
            try:
                await self._in("check", self._write, text)
            except OSError as e:
                self.state.log(f"history archive: {self.path} can't be written: {e}")

    # ---------------------------------------------------------------- config
    @property
    def settings(self) -> Any:
        return self.state.config.history.archive

    def destination(self, dest_id: str) -> Any:
        return self.settings.get(dest_id)

    def last_upload(self, key: str) -> Optional[float]:
        """When a file of the line's history last went to one of the destinations (epoch
        seconds), None when none has one (the History overview's "Last archive")."""
        times = []
        for m in self._marks.values():
            lines = m.get("lines")
            mark = lines.get(key) if isinstance(lines, dict) else None
            if isinstance(mark, dict) and _sent_of(mark):
                times.append(float(mark["sent"]))
        return max(times) if times else None

    def forget(self, dest_id: str) -> None:
        """A deleted destination: its watermarks and status go."""
        self._marks.pop(dest_id, None)
        self._status.pop(dest_id, None)
        for k in [k for k in self._seen_seq if k[0] == dest_id]:
            self._seen_seq.pop(k, None)
        for k in [k for k in self._behind if k[0] == dest_id]:
            self._behind.pop(k, None)
        for held in (self._missed_upto, self._dropped_seen, self._dropped_said):
            for k in [k for k in held if k[0] == dest_id]:
                held.pop(k, None)
        self._missed_changed = True
        if dest_id in self._rounds:   # (a file on its way there stops too)
            self._rounds[dest_id][1].set()
        task = self._workers.pop(dest_id, None)
        if task is not None:
            task.cancel()

    def changed(self, dest_id: str = "") -> None:
        """A destination was added or changed: its failures are forgotten (tried at the next
        check, not after its back-off, nor its lines after theirs). A round under way ends
        at once when the destination was switched off or is another server or account now,
        else before its next file (_superseded)."""
        if dest_id:
            st = self._status.get(dest_id)
            if st is not None:
                if st.get("state") in ("failing", "host-key"):
                    st["retry"] = True   # (tried at the next check)
                st.update(next_try=None, retry_at=None, host_key=None, failures=0,
                          notified_at=None)
                if st.get("state") == "host-key":
                    st["state"] = "idle"
                dest = self.destination(dest_id)
                errors = st.get("line_errors") or {}
                for key in list(errors):   # (a line taken off it: its error goes)
                    if dest is not None and dest.lines and key not in dest.lines:
                        errors.pop(key, None)
                    else:
                        errors[key] = {"failures": 0, "error": errors[key].get("error", "")}
            began, stop = self._rounds.get(dest_id, (None, None))
            now = self.destination(dest_id)
            if began is not None and stop is not None and (
                    now is None or not now.enabled or any(
                        getattr(now, f) != getattr(began, f)
                        for f in (*TARGET_FIELDS, "credentials", "host_key"))):
                stop.set()
        self.wake()

    def wake(self) -> None:
        if self._wake is not None:
            self._wake.set()

    def upload_now(self, dest_id: str) -> None:
        self._asked.add(dest_id)
        self.wake()

    # ---------------------------------------------------------------- status
    @staticmethod
    def _blank_status() -> dict[str, Any]:
        return {"state": "idle", "last_ok": None, "last_try": None, "error": "",
                "failures": 0, "next_try": None, "next_due": None, "files": 0, "bytes": 0,
                "missed": 0, "missed_acknowledged": 0, "damaged": 0, "restarts": 0,
                "last_file": "", "unsent": {},
                "behind": [],
                "host_key": None, "uploading": False, "line_errors": {}}

    def _st(self, dest_id: str) -> dict[str, Any]:
        st = self._status.get(dest_id)
        if st is None:
            st = self._status[dest_id] = self._blank_status()
        return st

    def status(self, dest_id: str) -> dict[str, Any]:
        """What a destination did last (for the page, the REST API and the metrics): state
        (idle | uploading | ok | waiting | partial | failing | host-key | unavailable | off), last_ok
        / last_try (unix time), error, failures (in a row), next_try / next_due (unix
        time), files / bytes / restarts (since the start), missed (kept over a restart:
        archive-missed.json) and missed_acknowledged (of them, what an admin acknowledged:
        the warning is the rest), last_file, unsent
        ({line: bytes}), behind ([line keys]), line_errors ({line: why}), line_next_try
        ({line: unix time}: a failing line's own back-off), host_key ({key, fingerprint,
        changed} of an SFTP server whose key waits for an admin)."""
        dest = self.destination(dest_id)
        raw = self._st(dest_id)
        st = {k: v for k, v in raw.items() if k not in ("retry", "retry_at", "notified_at")}
        now, mono = _now(), _mono()

        def shown(retry_at: Any) -> float:
            """A monotonic deadline as the time it falls at (right after a clock step)."""
            return now + max(0.0, float(retry_at) - mono)

        if raw.get("retry_at"):
            st["next_try"] = shown(raw["retry_at"])
        st["unsent"] = dict(st.get("unsent") or {})
        st["behind"] = list(st.get("behind") or [])
        errors = st.get("line_errors") or {}
        st["line_errors"] = {k: str(v.get("error", "")) for k, v in errors.items()}
        st["line_next_try"] = {k: shown(v.get("retry_at")) for k, v in errors.items()
                               if v.get("retry_at")}
        st["waiting"] = list(st.get("waiting") or [])
        if st.get("state") == "ok" and st["waiting"]:
            st["state"] = "waiting"   # (raw: what it has not got is in the open segments)
        if dest is not None and not dest.enabled:
            st["state"] = "off"
        elif dest is not None and (problem := unavailable(dest.protocol)) is not None:
            st["state"], st["error"] = "unavailable", str(problem)
        if dest is not None and dest.schedule != "segment":
            st["next_due"] = next_due(dest.schedule, _now(), spread(dest.id))
        lines = (self._marks.get(dest_id) or {}).get("lines") or {}
        st["lines"] = {k: {"no": v.get("no"), "seq": v.get("seq"), "at": v.get("at")}
                       for k, v in lines.items() if isinstance(v, dict)}
        backup = (self._marks.get(dest_id) or {}).get("backup") or {}
        st["backup_at"] = backup.get("at")
        return st

    # ---------------------------------------------------------------- the watcher
    async def _watch(self) -> None:
        wake = self._wake or asyncio.Event()
        due: dict[str, float] = {}
        first = True
        while True:
            try:   # (close() cancels it: never lost on Python 3.10 / 3.11 - asyncwait)
                await asyncwait.wait_for(wake.wait(), CHECK_S)
            except asyncio.TimeoutError:
                pass
            wake.clear()
            try:
                await self._check(due, first)
                first = False
            except Exception as e:   # (the watcher never dies)
                self.state.log(f"history archive: the check failed: {e!r}")

    async def _check(self, due: dict[str, float], first: bool) -> None:
        dests = [d for d in self.settings.destinations if d.enabled]
        ids = {d.id for d in dests}
        for k in [k for k in due if k not in ids]:
            due.pop(k)
        now = _now()
        if not self._indexes:   # (the first look reads every line: the event loop first)
            budget.follow()
        measured = await self._in("check", self._measure, dests)
        new = False
        for dest in dests:
            if self.destination(dest.id) is None:   # (deleted while the lines were looked at)
                continue
            st = self._st(dest.id)
            info = measured.get(dest.id) or {}
            st["unsent"] = {k: v["unsent"] for k, v in info.items()}
            for key, v in info.items():
                self._learn_skips(key, v["gen"], v["infos"])
            self._note_behind(dest, info)
            marks = self._marks_of(dest.id)
            if not st.get("last_ok") and "since" not in marks:
                marks["since"], new = now, True   # (_overdue, after a restart)
            if dest.id in self._workers:
                continue
            reasons = []
            if dest.id in self._asked:
                reasons.append("asked")
            sched = next_due(dest.schedule, now, spread(dest.id))
            if dest.id not in due:
                due[dest.id] = sched if sched is not None else float("inf")
                if first and self._overdue(dest, now):
                    reasons.append(dest.schedule)
            elif now >= due[dest.id]:
                reasons.append(dest.schedule)
                due[dest.id] = sched if sched is not None else float("inf")
            elif sched is not None and due[dest.id] - now > PERIOD_S.get(dest.schedule, 0) + \
                    SPREAD_S:
                due[dest.id] = sched   # (the clock went back: the next one from now)
            mono = _mono()
            errors = st.get("line_errors") or {}
            for key, v in info.items():
                if self._line_waits(dest.id, key, mono):   # (its own back-off: its
                    continue                               # triggers wait with it)
                if key in errors:   # (its back-off is over: tried again now)
                    reasons.append("retry")
                seen = self._seen_seq.get((dest.id, key))
                if seen is None:
                    self._seen_seq[(dest.id, key)] = v["last_seq"]
                    if first and dest.schedule == "segment" and v["closed"]:
                        reasons.append("segment")   # (it closed while nothing ran)
                elif v["last_seq"] > seen:
                    self._seen_seq[(dest.id, key)] = v["last_seq"]
                    if dest.schedule == "segment":
                        reasons.append("segment")
                if v["limit"] and v["unsent"] >= TRIGGER * v["limit"]:
                    reasons.append("half")
                if v["risk"] and v["unsent"] and not v.get("waiting"):
                    reasons.append("behind")   # (before its oldest records are dropped)
            if st.get("retry") and mono >= float(st.get("retry_at") or 0):
                reasons.append("retry")   # (a failed destination's back-off is over)
            if dest.backups and self.settings.backup_secret and (
                    await self._backup_changed(dest.id)):
                reasons.append("backup")
            if not reasons:
                continue
            if "asked" not in reasons and st.get("retry_at") and mono < st["retry_at"]:
                continue   # (failing: its back-off decides)
            self._asked.discard(dest.id)
            self._workers[dest.id] = asyncio.create_task(
                self._run(dest.id, reasons), name=f"history-archive:{dest.id}")
        if new:
            await self._save_marks()
        await self._save_missed()   # (what _note_behind counted, once for all of them)

    def _overdue(self, dest: Any, now: float) -> bool:
        """At the first look after a start: did a time of its schedule go by since the last
        good round (or, without one, since the destination was first seen) while ser2netweb
        did not run?"""
        since = self._st(dest.id).get("last_ok") or self._marks_of(dest.id).get("since") or now
        last = last_due(dest.schedule, now, spread(dest.id))
        return last is not None and float(since) < last

    def _learn_skips(self, key: str, gen: Any, infos: list) -> None:
        """After an unclean stop the store goes on NO_MARGIN record numbers further (from
        the last it could read: between two segments the step may be smaller, the MARK says
        which were skipped): note such steps, kept once their segment is dropped, so numbers no record had are not
        counted as records dropped before they were sent. They go with the history they
        belong to ("no", "seg": its newest record then, as a watermark has them: a manifest
        only written again is the same history); numbers above the newest record are not
        skipped yet."""
        newest = newest_no(infos)
        if gen is None or not newest:   # (nothing to tell the history by, or no record)
            return
        entry = self._skips.get(key)
        ranges: list = []
        if entry is not None and (entry["gen"] in (None, gen) or same_history(entry, infos)):
            ranges = [r for r in entry["ranges"] if r[1] < newest]
        steps = [list(step) for i in infos for step in i.steps]
        kept = [i for i in infos if i.blocks]
        for a, b in zip(kept, kept[1:], strict=False):
            lo, hi = a.blocks[-1].last_no + 1, b.blocks[0].first_no - 1
            if b.seq != a.seq + 1 or hi < lo:
                continue
            named = b.skipped
            if named is not None and named[0] <= hi and named[1] >= lo:
                # (its MARK says which; the rest was lost)
                steps.append([max(lo, named[0]), min(hi, named[1])])
            elif hi - lo + 1 >= HistoryStore.NO_MARGIN:
                steps.append([lo, hi])
        found = (ranges + [step for step in steps if step not in ranges])[-100:]
        if not found:
            if self._skips.pop(key, None) is not None:
                self._missed_changed = True
        elif entry is None or entry["gen"] != gen or entry["ranges"] != found:
            self._skips[key] = {"gen": gen, "ranges": found, "no": newest,
                                "seg": seg_of(infos, newest)}
            self._missed_changed = True

    def _records(self, key: str, first: int, last: int) -> int:
        """How many records the numbers first..last are (without those skipped)."""
        n = last - first + 1
        for lo, hi in (self._skips.get(key) or {}).get("ranges") or []:
            n -= max(0, min(last, hi) - max(first, lo) + 1)
        return max(0, n)

    def _lines_of(self, dest: Any) -> list[str]:
        """The line keys a destination takes: its own list, or every line with a history
        (also a deleted line's: what it kept is sent too). Blocking (a folder listing)."""
        history = self.state.history
        present = list(history.present())
        try:
            on_disk = history._folders()
        except Exception:
            on_disk = []
        keys = sorted(set(present) | set(on_disk))
        if dest.lines:
            wanted = set(dest.lines)
            keys = [k for k in keys if k in wanted]
        return keys

    def _look(self, key: str) -> tuple[list[Segment], Optional[dict[str, Any]]]:
        """A line's segments and manifest (LineIndex: not through HistoryManager.reader(),
        which keeps every block of the lines read last). Blocking."""
        index = self._indexes.get(key)
        if index is None:
            index = self._indexes.setdefault(
                key, LineIndex(os.path.join(self.folder, key), self._cancel))
        return index.look()

    def _reader(self, key: str) -> HistoryReader:
        """A reader to make a line's files from, closed after them (its block index is
        large: HistoryManager.reader()'s would stay for minutes, for each line)."""
        reader = HistoryReader(os.path.join(self.folder, key), folder=True)
        reader.live_index = lambda seq: self.state.history._live_index(key, seq)
        return reader

    def _measure(self, dests: list) -> dict[str, dict[str, dict[str, Any]]]:
        """Blocking: for each destination and line, what it has not got yet (bytes), the
        line's limit and newest segment number, whether its next drops lose some."""
        history = self.state.history
        out: dict[str, dict[str, dict[str, Any]]] = {}
        seen: dict[str, tuple[list, Any]] = {}
        disk_low = self._disk_low()
        for dest in dests:
            marks = (self._marks.get(dest.id) or {}).get("lines") or {}
            for key in self._lines_of(dest):
                if key not in seen:
                    try:
                        found, man = self._look(key)
                        seen[key] = (found, (man or {}).get("created_ns"))
                    except Exception:
                        seen[key] = ([], None)
                infos, gen = seen[key]
                mark = marks.get(key)
                mark = mark if isinstance(mark, dict) else None
                after: Optional[int] = None
                if mark and "no" in mark and not restarted(mark, gen, infos):
                    after = int(mark["no"])
                limit = history.limit(key) if key in history.present() else None
                first = next((i.blocks[0].first_no - 1 for i in infos if i.blocks), 0)
                unsent = unsent_bytes(infos, after if after is not None else first)
                # a raw destination sends a segment once it is closed: what it has not got
                # is all in the open one
                waiting = dest.format == "raw" and key[:2] != "c-" or \
                    dest.can_format == "raw" and key[:2] == "c-"
                waiting = waiting and unsent > 0 and not any(
                    i.closed and i.blocks and i.blocks[-1].last_no > (
                        after if after is not None else first) for i in infos)
                out.setdefault(dest.id, {})[key] = {
                    "unsent": unsent, "limit": limit,
                    "last_seq": infos[-1].seq if infos else 0,
                    "risk": at_risk(infos, after, limit, disk_low),
                    "dropped": max(0, first - after) if after is not None and
                    unread(infos, after) is None else 0,
                    "first": first, "waiting": waiting, "label": self._label(key),
                    "closed": after is not None and any(
                        i.closed and i.blocks and i.blocks[-1].last_no > after for i in infos),
                    "gen": gen, "infos": infos}
        for key in [k for k in list(self._indexes) if k not in seen]:   # (gone, or no
            self._indexes.pop(key, None)                                # destination's)
        return out

    def _disk_low(self) -> bool:
        """Is the data disk near the history's floor (within twice the band its deletions
        keep), where the oldest segments of all lines are deleted for room? Blocking."""
        found = storage.space(self.state.data_dir)
        if found is None:
            return False
        free, total = found
        band = storage.history_resume(total) - storage.history_floor(total)
        return free + self.held() < storage.history_floor(total) + 2 * band

    def held(self) -> int:
        """The bytes the files being made hold in data/history/.archive-tmp (the history
        counts them as free: archiving never makes it delete records). Cheap, any thread."""
        total = 0
        try:
            with os.scandir(self.tmp) as it:
                for entry in it:
                    try:
                        # (os.lstat, not entry.stat(): on Windows a listing has the size
                        # a file had when it was last closed, 0 for the one being made)
                        if entry.is_file(follow_symlinks=False):
                            total += os.lstat(entry.path).st_size
                    except OSError:
                        pass
        except OSError:
            return 0
        return total

    def _note_behind(self, dest: Any, info: dict[str, dict[str, Any]]) -> None:
        st = self._st(dest.id)
        behind = []
        st["waiting"] = sorted(k for k, v in info.items() if v.get("waiting"))
        for key, v in info.items():
            if v.get("dropped") and self._dropped_seen.get((dest.id, key)) != v["first"]:
                # records after the watermark gone before this destination got them (the
                # line's limit, the disk's floor): counted and said now, not only in the
                # next file (which a full disk may keep from being made)
                self._dropped_seen[(dest.id, key)] = v["first"]
                self._missed_changed = True
                gone = (v["first"] - v["dropped"] + 1, v["first"])
                self._count_missed(dest, key, *gone)
                n = self._records(key, *gone)
                holder = self._dropped_said.setdefault((dest.id, key), {})
                if n and self._time_to_say(holder, FAILING_AFTER):
                    text = (f"archive {dest.name}: {v['label']} ({key}) dropped "
                            f"{n} records before this destination got them (the "
                            "next file says so)")
                    self.state.log(f"WARNING: history {text}")
                    self._notify("archive_behind", f"{dest.id}:{key}", dest.name, text)
            was = self._behind.get((dest.id, key), False)
            if v["risk"]:
                behind.append(key)
                if not was:
                    text = (f"archive {dest.name}: {v['label']} ({key}) has "
                            f"{v['unsent'] // 1024} KB this destination has not got yet, and "
                            "its oldest records go when the line drops its next segments")
                    self.state.log(f"WARNING: history {text}")
                    self._notify("archive_behind", f"{dest.id}:{key}", dest.name, text)
            self._behind[(dest.id, key)] = bool(v["risk"])
        st["behind"] = behind

    def urgent(self, dest_id: str) -> bool:
        """Is a line of the destination about to drop records it has not got (its files
        then go before all other history work: history/budget.py)?"""
        st = self._status.get(dest_id)
        return bool(st and st.get("behind"))

    def _notify(self, event: str, key: str, name: str, text: str) -> None:
        notifier = getattr(self.state, "notifier", None)
        if notifier is not None:
            notifier.emit(event, key, name, text)

    async def _backup_changed(self, dest_id: str) -> bool:
        digest = await self._in("check", self._config_digest)
        mark = (self._marks.get(dest_id) or {}).get("backup") or {}
        return digest is not None and mark.get("digest") != digest

    def _config_digest(self) -> Optional[str]:
        data = self._config_bytes()
        return hashlib.sha256(data).hexdigest() if data is not None else None

    # ---------------------------------------------------------------- a round
    async def _run(self, dest_id: str, reasons: list[str]) -> None:
        try:
            await self.round(dest_id, reasons)
        finally:
            if self._workers.get(dest_id) is asyncio.current_task():
                self._workers.pop(dest_id, None)
            if dest_id in self._again:   # (changed meanwhile: a round as it is now)
                self._again.discard(dest_id)
                self.wake()

    def _superseded(self, dest: Any) -> bool:
        """Is the destination a round began with changed, switched off or deleted since?"""
        now = self.destination(dest.id)
        return now is None or (dest.enabled and not now.enabled) or \
            _settings(now) != _settings(dest)

    def _go_on(self, dest: Any) -> None:
        """(Before each line and file.) Raises _Superseded."""
        if self._superseded(dest):
            raise _Superseded()

    def _give_way(self, dest: Any) -> None:
        """A round of a destination that is another now ends without a failure: the next
        check tries it as it is."""
        if self.destination(dest.id) is None:   # (deleted: forget())
            self._status.pop(dest.id, None)
            self._marks.pop(dest.id, None)
            return
        self._st(dest.id).update(uploading=False, state="idle", error="", failures=0,
                                 host_key=None, retry=True, next_try=None, retry_at=None,
                                 notified_at=None)
        self._again.add(dest.id)
        self.wake()

    def _open(self, dest: Any, pool: str = "upload",
              stop: Optional[threading.Event] = None) -> Any:
        from ...config import archive_allowed_folders

        conn = open_destination(dest, salt=str(getattr(self.state.config, "instance_id", "")))
        conn.cancel = _Either(self._cancel, stop) if stop is not None else self._cancel
        conn.executor = self.pool(pool)
        conn.allowed = archive_allowed_folders(self.state.config.history.archive)
        conn.holds_files = dest.protocol == "folder" and \
            (self._marks.get(dest.id) or {}).get("folder") == dest.folder
        return conn

    def _note_folder(self, dest: Any) -> None:
        """A file went to a folder destination: from now on its folder is expected there
        (FolderDestination._there)."""
        if dest.protocol == "folder":
            self._marks_of(dest.id)["folder"] = dest.folder

    async def round(self, dest_id: str, reasons: Optional[list[str]] = None) -> bool:
        """Send a destination what it has not got (every line, each on its own, then the
        configuration backup); True when everything went. A failure is noted in its status
        (a destination that could not be reached is tried again after the back-off)."""
        dest = self.destination(dest_id)
        if dest is None:
            return False
        st = self._st(dest_id)
        asked = "asked" in (reasons or [])
        keys = await self._in("check", self._lines_of, dest)
        errors = st.get("line_errors") or {}
        for key in [k for k in errors if k not in keys]:   # (taken off, or its history gone)
            errors.pop(key, None)
        todo = [k for k in keys if asked or not self._line_waits(dest.id, k, _mono())]
        # (the lines about to drop records this destination has not got go first)
        todo.sort(key=lambda k: not self._behind.get((dest.id, k), False))
        if keys and not todo and "backup" not in (reasons or []):
            if st.get("retry"):   # (the destination's next try: when the first line's is)
                st["retry_at"] = min(float((errors.get(k) or {}).get("retry_at") or 0)
                                     for k in keys)
            return False   # (every line waits for its own back-off: nothing to do yet)
        st.update(uploading=True, last_try=_now(), state="uploading")
        # (the protocol's package imported here, in a thread, the first time it is used)
        problem = await self._in("upload", load_protocol, dest.protocol)
        if problem is not None:
            st.update(uploading=False, state="unavailable", error=str(problem))
            return False
        stop = threading.Event()
        self._rounds[dest_id] = (dest, stop)
        conn = self._open(dest, stop=stop)
        failed_lines: dict[str, str] = {}
        ok_lines = 0
        try:
            await conn.connect()
            conn, unsent = await self._pending(dest, conn, set(keys) - set(todo))
            for key in todo:
                self._go_on(dest)
                try:
                    await self._send_line(dest, conn, key)
                    ok_lines += 1
                    if key in unsent:   # (its files go, a .sha256 of before does not)
                        failed_lines[key] = str(unsent[key])
                        self._line_failed(dest, key, unsent[key])
                    else:
                        self._line_ok(dest, key)
                except (asyncio.CancelledError, HostKeyUnknown, _Superseded):
                    raise
                except Exception as e:   # (each line on its own, whatever it raised)
                    self._go_on(dest)
                    err = e if isinstance(e, UploadError) else UploadError(
                        str(e) if isinstance(e, hx.FormatUnavailable) else reason(e))
                    if not isinstance(e, UploadError):
                        self.state.log(f"history archive {dest.name}: line {key}: {e!r}")
                    failed_lines[key] = str(err)
                    self._line_failed(dest, key, err)
                    if isinstance(e, NotMade) or not isinstance(e, UploadError):
                        continue   # (nothing was sent: the connection is fine)
                    # (the connection may be gone: made again once, else the round ends)
                    await conn.close()
                    conn = self._open(dest, stop=stop)
                    await conn.connect()
            self._go_on(dest)
            backup_error: Optional[UploadError] = \
                unsent.get("") if dest.backups else None
            if dest.backups and self.settings.backup_secret:
                try:   # (the configuration backup whatever the lines did)
                    await self._send_backup(dest, conn)
                except UploadError as e:
                    backup_error = e
            if failed_lines and not ok_lines and backup_error is not None:
                self.state.log(f"history archive {dest.name}: the configuration backup: "
                               f"{backup_error}")
            if failed_lines and not ok_lines:   # (no line went: the destination fails, and
                for key in failed_lines:          # its back-off rules, not the lines' own)
                    entry = (st.get("line_errors") or {}).get(key, {})
                    entry.pop("next_try", None)
                    entry.pop("retry_at", None)
                raise UploadError(next(iter(failed_lines.values())))
            if backup_error is not None:
                raise backup_error
        except asyncio.CancelledError:
            stop.set()   # (a copy under way in its thread too)
            st.update(uploading=False, state="idle")
            raise
        except _Superseded:
            self._give_way(dest)
            return False
        except HostKeyUnknown as e:
            self._failed(dest, e, host_key=e)
            return False
        except UploadError as e:
            self._failed(dest, e)
            return False
        except Exception as e:
            self.state.log(f"history archive {dest.name}: {e!r}")
            self._failed(dest, UploadError(reason(e)))
            return False
        finally:
            try:
                await conn.close()
            finally:
                if self._rounds.get(dest_id, (None, None))[1] is stop:
                    self._rounds.pop(dest_id, None)
            await self._save()
        if self._superseded(dest):
            self._give_way(dest)
            return False
        if failed_lines:
            self._notify_lines(dest, failed_lines)
        errors = {k: v.get("error", "") for k, v in (st.get("line_errors") or {}).items()}
        if errors:   # (failed now, or waiting for their own back-off)
            st.update(uploading=False, state="partial", last_ok=_now(), failures=0,
                      next_try=None, retry_at=None, retry=False, host_key=None,
                      notified_at=None,
                      error="; ".join(f"{k}: {v}" for k, v in sorted(errors.items())))
        else:
            st.update(uploading=False, state="ok", last_ok=_now(), error="", failures=0,
                      next_try=None, retry_at=None, retry=False, host_key=None,
                      notified_at=None)
        await self._save()
        return not errors

    def _line_ok(self, dest: Any, key: str) -> None:
        (self._st(dest.id).get("line_errors") or {}).pop(key, None)

    def _line_failed(self, dest: Any, key: str, e: UploadError) -> None:
        errors = self._st(dest.id).setdefault("line_errors", {})
        entry = errors.setdefault(key, {"failures": 0})
        entry["failures"] = int(entry.get("failures") or 0) + 1
        entry["error"] = str(e)
        wait = backoff(entry["failures"])
        entry["next_try"] = _now() + wait   # (shown)
        entry["retry_at"] = _mono() + wait  # (kept)
        self.state.log(f"history archive {dest.name}: line {key}: {e} (failure "
                       f"{entry['failures']} in a row; the other lines go on, this one is "
                       f"tried again in {int(wait)} s)")

    def _line_waits(self, dest_id: str, key: str, mono: float) -> bool:
        """Is a failing line still in its own back-off (monotonic time)? Upload now tries
        it anyway; once it is over the next check tries it ("retry")."""
        entry = (self._st(dest_id).get("line_errors") or {}).get(key) or {}
        return bool(entry.get("retry_at")) and mono < float(entry["retry_at"])

    def _notify_lines(self, dest: Any, keys: Any) -> None:
        """archive_failing for each line of a partial round failing FAILING_AFTER times in a
        row (a round where no line went fails as a whole: _failed says it)."""
        errors = self._st(dest.id).get("line_errors") or {}
        for key in keys:
            entry = errors.get(key) or {}
            if self._time_to_say(entry, int(entry.get("failures") or 0)):
                self._notify("archive_failing", f"{dest.id}:{key}", dest.name,
                             f"archive {dest.name} ({describe(dest)}): line {key}: "
                             f"{entry.get('error', '')} ({entry['failures']} failures in a row)")

    @staticmethod
    def _time_to_say(holder: dict[str, Any], failures: int, at_once: bool = False) -> bool:
        """archive_failing for a failure? At the FAILING_AFTER-th in a row (or at once),
        then at most once in NOTIFY_AGAIN_S while it goes on (a destination tried every 30
        minutes must not send 48 a day)."""
        if failures < FAILING_AFTER and not at_once:
            return False
        last = holder.get("notified_at")
        if last is not None and _mono() - float(last) < NOTIFY_AGAIN_S:
            return False
        holder["notified_at"] = _mono()
        return True

    def _failed(self, dest: Any, e: UploadError, host_key: Optional[HostKeyUnknown] = None) -> None:
        if self._superseded(dest):
            # corrected while this round tried it as it was (another server named, a host key
            # confirmed): its failure says nothing of the destination now, and a host key it
            # was shown is not offered (a confirmation made meanwhile is not undone: #294)
            self._give_way(dest)
            return
        st = self._st(dest.id)
        failures = int(st.get("failures") or 0) + 1
        wait = HOST_KEY_RETRY_S if host_key is not None else backoff(failures)
        st.update(uploading=False, state="host-key" if host_key is not None else "failing",
                  error=str(e), failures=failures, next_try=_now() + wait,
                  retry_at=_mono() + wait, retry=True,
                  host_key=({"key": host_key.key, "fingerprint": host_key.fingerprint,
                             "changed": type(host_key).__name__ == "HostKeyChanged"}
                            if host_key is not None else None))
        self.state.log(f"history archive {dest.name} ({describe(dest)}): {e} (failure "
                       f"{failures} in a row; tried again in {int(wait)} s)")
        if self._time_to_say(st, failures, at_once=host_key is not None):
            self._notify("archive_failing", dest.id, dest.name,
                         f"archive {dest.name} ({describe(dest)}): {e} ({failures} "
                         "failures in a row)")

    def _marks_of(self, dest_id: str) -> dict[str, Any]:
        m = self._marks.setdefault(dest_id, {})
        m.setdefault("lines", {})
        return m

    async def _pending(self, dest: Any, conn: Any,
                       waiting: Any = ()) -> tuple[Any, dict[str, UploadError]]:
        """The .sha256 files a round before did not send after their file (not those of the
        lines `waiting` for their back-off), each on its own: one that fails is kept, and
        neither the lines nor the backup wait for it. After a failure the others of its line
        (without a line: of its folder) wait for the next round, which begins with them: a
        server that refuses them all is not connected to again for each. (the connection,
        made again after a failure; {line key, "" for a backup's: why one of its files did
        not go})."""
        m = self._marks_of(dest.id)
        failed: dict[str, UploadError] = {}
        refused: set[tuple[str, str]] = set()
        for item in list(m.get("pending") or []):
            key = str(item.get("key") or "")
            group = (key, "" if key else item["path"].rpartition("/")[0])
            if key in waiting or group in refused:
                continue
            self._go_on(dest)
            try:
                await conn.put(item["data"].encode("utf-8"), item["path"])
            except NameTaken:
                pass   # (it went up after all)
            except HostKeyUnknown:
                raise
            except UploadError as e:
                self._go_on(dest)
                failed[key] = e
                refused.add(group)
                m["pending"] = [x for x in m.get("pending") or [] if x is not item] + [item]
                if not item.get("said"):
                    item["said"] = True
                    self.state.log(f"history archive {dest.name}: {item['path']}: {e} (kept, "
                                   "tried again at the next rounds; the files go on)")
                await conn.close()   # (the connection may be gone)
                conn = self._open(dest, stop=self._rounds.get(dest.id, (None, None))[1])
                try:
                    await conn.connect()
                except BaseException:
                    await conn.close()
                    raise
                continue
            self._sidecar_done(m, item["path"])
        await self._save()
        return conn, failed

    def _note_sidecar(self, dest: Any, path: str, text: str, key: str) -> None:
        """A .sha256 that is about to go up is kept until it did (_sidecar_done), in the same
        archive.json as its file's watermark: a stop in between does not lose it."""
        m = self._marks_of(dest.id)
        pending = [x for x in m.get("pending") or [] if x["path"] != path]
        pending.append({"path": path, "data": text, "key": key})
        for gone in pending[:-PENDING_MAX]:
            self.state.log(f"history archive {dest.name}: {gone['path']} is not tried any "
                           f"more ({PENDING_MAX} later ones wait)")
        m["pending"] = pending[-PENDING_MAX:]

    @staticmethod
    def _sidecar_done(m: dict[str, Any], path: str) -> None:
        left = [x for x in m.get("pending") or [] if x["path"] != path]
        if left:
            m["pending"] = left
        else:
            m.pop("pending", None)

    def _label(self, key: str) -> str:
        """A line's name (a deleted line's from its manifest: blocking, call it in a
        thread)."""
        present = self.state.history.present()
        if key in present:
            return present[key][1]
        man = read_manifest(os.path.join(self.folder, key)) or {}
        return str(man.get("label") or key)

    def values(self, key: str, seq: int = 1, ext: str = "log",
               label: Optional[str] = None) -> dict[str, Any]:
        """The template's fields of a line (see template.py)."""
        cfg = self.state.config
        kind, ident = history_key_kind(key) or ("", key)
        out: dict[str, Any] = {"node": node_label(cfg.admin_ui), "host": socket.gethostname(),
                               "line": label if label is not None else self._label(key),
                               "line_id": ident, "kind": kind,
                               "port": "", "tcp": "", "seq": seq, "ext": ext}
        if kind == "mapping" and (m := cfg.get_mapping(ident)) is not None:
            out["port"] = m.serial.port
            net = m.network
            out["tcp"] = net.remote_port if net.mode == "client" else net.port
        elif kind == "can" and (b := cfg.get_can_bus(ident)) is not None:
            out["port"] = getattr(b.adapter, "channel", "") or ""
        return out

    async def _free(self, conn: Any, path: str, ext: str) -> str:
        """`path`, or its -2, -3, ... name when it (or its .sha256) is taken."""
        candidate = path
        for n in range(2, template.SUFFIX_MAX + 2):
            if not await conn.exists(candidate) and not await conn.exists(candidate + ".sha256"):
                return candidate
            candidate = template.with_suffix(path, n, ext)
        raise UploadError(f"{path}: {template.SUFFIX_MAX} files of that name are there "
                          "already (add {time} or {seq} to the file name template)")

    async def _put_new(self, conn: Any, src: Any, path: str, ext: str,
                       before: Optional[Callable[[str], Any]] = None) -> str:
        """Put a file under `path` or the next free name (a name taken meanwhile, an S3
        object that is there: NameTaken); the name it got. `before(name)` is awaited
        before each try (the intent names the file it is about to be)."""
        for n in range(2, template.SUFFIX_MAX + 2):
            try:
                if before is not None:
                    await before(path)
                await conn.put(src, path)
                return path
            except NameTaken:
                path = await self._free(conn, template.with_suffix(path, n, ext), ext)
        raise UploadError(f"{path}: no free name")

    def margin(self) -> int:
        """What a file being made leaves free above the shared floor: SPACE_MARGIN, or a
        quarter of the history's headroom on a disk too small for that (64 MB: 2 MB), so
        the headroom always has room for a file."""
        found = storage.space(self.state.data_dir)
        if found is None:
            return SPACE_MARGIN
        total = found[1]
        return min(SPACE_MARGIN, (storage.history_floor(total) - storage.floor(total)) // 4)

    def _room(self, dest_id: str) -> Optional[int]:
        """The bytes a file of this destination may take on the data disk: what is free
        above the shared floor (storage.floor(): traces and CAN recordings pause there),
        less what the other destinations' files hold (None: unknown). The history keeps a
        headroom of its own above that floor (storage.history_floor()) and counts the
        archive's files as free, so a file made here never makes it delete records."""
        found = storage.space(self.state.data_dir)
        if found is None:
            return None
        free, total = found
        with self._reserved_lock:
            others = sum(v for k, v in self._reserved.items() if k != dest_id)
        return free - storage.floor(total) - others

    async def _send_line(self, dest: Any, conn: Any, key: str) -> None:
        reader = self._reader(key)   # (reads nothing before a file is made)
        try:
            await self._send_files(dest, conn, key, reader)
        finally:
            if self._closed:   # (no threads any more; a folder's reader holds no file)
                reader.close()
            else:
                await self._in("upload", reader.close)

    async def _send_files(self, dest: Any, conn: Any, key: str, reader: HistoryReader) -> None:
        history = self.state.history
        kind = hx.line_kind(key)
        fmt = dest.can_format if kind == "can" else dest.format
        info = hx.FORMATS[fmt]
        raw = fmt == "raw"
        gz = dest.gzip and not raw
        ext = info.extension.lstrip(".") + (".gz" if gz else "")
        label = await self._in("upload", self._label, key)
        for _n in range(FILES_PER_ROUND):
            self._go_on(dest)
            st_store = history.store(key)
            if st_store is not None:
                await asyncio.wrap_future(st_store.flush())
            m = self._marks_of(dest.id)
            mark = m["lines"].get(key)
            infos, man = await self._in("upload", self._look, key)
            gen = (man or {}).get("created_ns")
            self._learn_skips(key, gen, infos)
            had = mark["no"] if mark and "no" in mark and mark.get("gen") in (None, gen) \
                else None
            if (bad := unread(infos, had)) is not None:
                raise NotMade(f"segment {bad.seq} of the history could not be read "
                              f"({bad.unread}): tried again later")
            if await self._finish_intent(dest, conn, key, mark, gen, infos):
                continue
            mark = m["lines"].get(key)   # (without the intent _finish_intent let go)
            if mark and mark.get("gen") not in (None, gen) and not restarted(mark, gen, infos):
                self.state.log(f"history archive {dest.name}: {label} ({key}): its manifest "
                               "was written again, the history is the same (its segments "
                               "are): it goes on from the same record")
                mark = m["lines"][key] = {**mark, "gen": gen}
                await self._save()
            if restarted(mark, gen, infos):
                self._note_restart(dest, key, label, mark, infos)
                mark = m["lines"][key] = {"gen": gen, "seq": (mark or {}).get("seq") or 0,
                                          "restarted": True, "at": _now(),
                                          **_sent_of(mark)}
                await self._save()
            room = self._room(dest.id) if raw else None   # (raw: whole segments, in the
            limit = FILE_SOURCE_MAX                       # room the disk has for them)
            if room is not None:
                limit = max(1, min(limit, room - self.margin()))
            p = plan(infos, mark, raw, limit)
            if p is None:
                return
            p.restarted = bool((mark or {}).get("restarted"))
            p.skipped = list((mark or {}).get("skipped") or []) or None
            if p.missed is not None:
                # said once (log, count, GAP record); the next file says it too
                prev = (mark or {}).get("missed")
                mark = {**_bare(mark), "no": p.after, "gen": gen,
                        "seg": seg_of(infos, p.after + 1), "at": _now()}
                if self._records(key, *p.missed):   # (else numbers no record had)
                    self._note_missed(dest, key, label, p.missed)
                    mark["missed"] = [prev[0] if prev else p.missed[0], p.missed[1]]
                m["lines"][key] = mark
                await self._save()
                p.missed = (mark["missed"][0], mark["missed"][1]) if mark.get("missed") \
                    else None
            elif mark and isinstance(mark.get("missed"), list):
                p.missed = (int(mark["missed"][0]), int(mark["missed"][1]))
            if p.missed is not None:
                p.lost = self._records(key, *p.missed)
            if p.upto <= p.after:   # (only what was missed: nothing to send)
                return
            head = await history.chain_head(key) or history.anchor(key)
            seq = int((mark or {}).get("seq") or 0) + 1
            # (this round ended: its build stops too)
            stop = self._rounds.get(dest.id, (None, None))[1] or threading.Event()
            try:
                made = await self._in("make", self._make, reader, key, label, fmt, gz,
                                      p, head, dest, stop)
            except _Replan as again:
                # the records after the plan's start that are gone now are missed
                if not (mark and "no" in mark):
                    m["lines"][key] = {**_bare(mark), "no": again.after, "gen": gen}
                    await self._save()
                continue
            except asyncio.CancelledError:
                stop.set()
                raise
            try:
                if made.count == 0:   # (nothing an export shows: a snapshot alone, a
                    mark = m["lines"][key] = {   # damaged block passed over)
                        **_bare(mark), "no": p.upto, "gen": gen,
                        "seg": seg_of(infos, p.upto), "at": _now()}
                    if made.damaged is not None:
                        self._note_damaged(dest, key, label, made.damaged)
                        mark["skipped"] = [*(mark.get("skipped") or []),
                                           list(made.damaged)][-20:]
                    await self._save()
                else:
                    await self._upload(dest, conn, key, label, fmt, gz, ext, p, head, seq,
                                       made, mark, gen, seg_of(infos, p.upto))
            finally:
                try:
                    os.remove(made.path)
                except OSError:
                    pass
            if not p.more:
                return

    def _reserve(self, dest: Any, raw: bool, infos: list, p: Plan) -> int:
        """The bytes the next file may take (FILE_OUTPUT_MAX, or less where the disk has
        less room above its floor), held for it against the other destinations. Raises
        UploadError when there is not room for even FILE_OUTPUT_MIN."""
        room = self._room(dest.id)
        need_raw = sum(i.size for i in infos if p.seqs and p.seqs[0] <= i.seq <= p.seqs[1])
        limit = FILE_OUTPUT_MAX
        if room is not None:
            limit = min(limit, room - self.margin())
            want = need_raw if raw else FILE_OUTPUT_MIN
            if limit < max(want, FILE_OUTPUT_MIN):
                raise NotMade(f"the data disk has {storage.size_text(max(room, 0))} free "
                              "above its floor: not enough to make the file to send "
                              "(archiving never makes the history delete records)")
        with self._reserved_lock:
            self._reserved[dest.id] = limit
        return limit

    async def _upload(self, dest: Any, conn: Any, key: str, label: str, fmt: str, gz: bool,
                      ext: str, p: Plan, head: Optional[dict[str, Any]], seq: int, made: Made,
                      mark: Optional[dict[str, Any]], gen: Any, seg: Optional[list]) -> None:
        values = await self._in("upload", self.values, key, seq, ext, label)
        try:
            path = template.render(dest.template, values, made.first_ts, made.last_ts)
        except template.TemplateError as e:
            raise UploadError(str(e)) from None
        path = await self._free(conn, path, ext)
        m = self._marks_of(dest.id)
        base = {**_bare(mark), "gen": gen}

        async def noted(name: str) -> None:
            # the intent before each try (with its own history's gen): a round after a lost
            # answer finds this very file and finishes it
            m["lines"][key] = {**base, "intent": {
                "path": name, "upto": p.upto, "seq": seq, "size": made.size,
                "sha256": made.sha256, "gen": gen, "seg": seg,
                "sidecar": self.sidecar(name, made, key, label, fmt, gz, p, head)}}
            await self._save()

        path = await self._put_new(conn, made.path, path, ext, noted)
        side = m["lines"][key]["intent"]["sidecar"]
        await self._done(dest, conn, key, path, p.upto, seq, made.size, side, gen, seg)

    async def _done(self, dest: Any, conn: Any, key: str, path: str, upto: int, seq: int,
                    size: int, side: str, gen: Any, seg: Optional[list] = None) -> None:
        m = self._marks_of(dest.id)
        now = _now()   # ("sent": a file of the line went there; "at" moves without one too)
        m["lines"][key] = {"no": upto, "seq": seq, "gen": gen, "seg": seg, "at": now,
                           "sent": now}
        self._note_folder(dest)
        st = self._st(dest.id)
        st["files"] = int(st.get("files") or 0) + 1
        st["bytes"] = int(st.get("bytes") or 0) + size
        st["last_file"] = path
        if side:
            self._note_sidecar(dest, path + ".sha256", side, key)
        await self._save()
        await self._put_sidecar(dest, conn, path + ".sha256", side, key)

    async def _finish_intent(self, dest: Any, conn: Any, key: str,
                             mark: Optional[dict[str, Any]], gen: Any, infos: list) -> bool:
        """A file a round before put up (or tried to) but did not note as done: in place
        with exactly its size, it is done now (.sha256, the watermark of the history it was
        made of): True. Else (not there, another size, a size the server does not tell)
        forgotten: it is made again from the last record confirmed (a duplicate rather than
        a gap). When the history began again meanwhile the watermark stays the old
        history's, so the new one is sent from its first record."""
        intent = (mark or {}).get("intent")
        if not isinstance(intent, dict):
            return False
        m = self._marks_of(dest.id)
        path = str(intent.get("path") or "")
        size = await conn.size(path) if path else None
        want = int(intent.get("size") or -2)
        digest = await conn.digest(path) if path and size == want else None
        if size is not None and size >= 0 and size == want and digest in (
                None, intent.get("sha256")):
            made_of = intent.get("gen", (mark or {}).get("gen"))
            self.state.log(f"history archive {dest.name}: {path} is in place already (a "
                           "round before lost its answer): not sent again")
            await self._done(dest, conn, key, path, int(intent["upto"]), int(intent["seq"]),
                             want, str(intent.get("sidecar") or ""), made_of,
                             intent.get("seg"))
            return True
        if size == -1 or (size == want and digest is not None):
            self.state.log(f"history archive {dest.name}: {path} is there but can't be told "
                           "to be this file: it is made and sent again (a duplicate rather "
                           "than a gap)")
        elif size is None and path:   # (a transfer that broke off: its temporary file goes)
            await conn.discard(path)
        m["lines"][key] = _bare(mark)
        await self._save()
        return False

    async def _put_sidecar(self, dest: Any, conn: Any, path: str, text: str,
                           key: str = "") -> None:
        if not text:
            return
        self._note_sidecar(dest, path, text, key)
        try:
            await conn.put(text.encode("utf-8"), path)
        except NameTaken:
            pass   # (it is there: a round before put it up)
        except UploadError:
            await self._save()
            raise
        self._sidecar_done(self._marks_of(dest.id), path)   # (written with the next save:
        #                                    till then a restart finds the name taken)

    def _count_missed(self, dest: Any, key: str, first: int, last: int) -> int:
        """Count records first..last dropped before this destination got them in its
        status ("missed", the metric), each once (the watcher may see them before a round
        plans its file); the number newly counted."""
        done = self._missed_upto.get((dest.id, key), 0)
        if last <= done:
            return 0
        self._missed_upto[(dest.id, key)] = last
        self._missed_changed = True
        new = self._records(key, max(first, done + 1), last)
        st = self._st(dest.id)
        st["missed"] = int(st.get("missed") or 0) + new
        return new

    def _note_missed(self, dest: Any, key: str, label: str, missed: tuple[int, int]) -> None:
        n = self._records(key, *missed)
        self._count_missed(dest, key, missed[0], missed[1])
        why = f"archive {dest.name}: dropped before it was sent"
        self.state.log(f"WARNING: history archive {dest.name}: {label} ({key}) dropped records "
                       f"{missed[0]}-{missed[1]} ({n}) before this destination got them")
        self.state.history.line(key).lost(n, "records", why)

    async def acknowledge_missed(self, dest_id: str, upto: Optional[int] = None, *,
                                 user: str = "", ip: str = "local") -> int:
        """An admin acknowledges the records dropped before the destination got them: its
        warning goes (up to `upto`, the count the admin was shown; None: all counted now),
        and the next drop is said at once again (its announce markers go). The count stays
        (status, metrics); records already counted are never counted again. Audited
        (archive_missed_ack, with the number acknowledged). The number newly acknowledged.
        Raises KeyError for an unknown destination."""
        dest = self.destination(dest_id)
        if dest is None:
            raise KeyError(dest_id)
        st = self._st(dest_id)
        missed = int(st.get("missed") or 0)
        before = int(st.get("missed_acknowledged") or 0)
        to = missed if upto is None else max(before, min(int(upto), missed))
        st["missed_acknowledged"] = to
        for k in [k for k in self._dropped_said if k[0] == dest_id]:
            self._dropped_said.pop(k, None)
        self._missed_changed = True
        await self._save_missed()
        self._audit("archive_missed_ack", f"{dest.name}: {to - before} records dropped before "
                    f"they were sent acknowledged ({to} of {missed} counted)", user, ip)
        return to - before

    def _note_damaged(self, dest: Any, key: str, label: str,
                      damaged: tuple[int, int, str]) -> None:
        first, last, why = damaged
        st = self._st(dest.id)
        st["damaged"] = int(st.get("damaged") or 0) + last - first + 1
        self.state.log(f"WARNING: history archive {dest.name}: {label} ({key}): records "
                       f"{first}-{last} are in a block that can't be read ({why}): not "
                       "archived, the next file says so; the archive goes on after it")

    def _note_restart(self, dest: Any, key: str, label: str, mark: Optional[dict[str, Any]],
                      infos: list) -> None:
        st = self._st(dest.id)
        st["restarts"] = int(st.get("restarts") or 0) + 1
        self._missed_upto.pop((dest.id, key), None)   # (its record numbers begin again)
        self._dropped_seen.pop((dest.id, key), None)
        self._missed_changed = True
        self.state.log(f"WARNING: history archive {dest.name}: the history of {label} ({key}) "
                       f"began again (record {newest_no(infos)} is its newest, this "
                       f"destination had up to {(mark or {}).get('no')} of the one before): it "
                       "is sent from its first record")

    def _make(self, reader: Any, key: str, label: str, fmt: str, gz: bool, p: Plan,
              head: Optional[dict[str, Any]], dest: Any,
              stop: Optional[threading.Event] = None) -> Made:
        """Blocking (the make thread): the file of a plan, in data/history/.archive-tmp
        (compressed as it is written, at most the bytes reserved for it now; see the module
        docstring). A text export cut at the limit moves p.upto / p.more. Raises _Replan
        when the line dropped records of the plan while it waited for this thread."""
        infos, _man = self._look(key)
        first = next((i.blocks[0].first_no for i in infos if i.blocks), None)
        if first is None or first > p.after + 1:
            raise _Replan(p.after)   # (dropped meanwhile: the next plan says them missed)
        limit = self._reserve(dest, fmt == "raw", infos, p)   # (when the build starts)
        try:
            cancel = _Either(self._cancel, stop or threading.Event())
            # (the CPU budget, history/budget.py: before all other work while a line of the
            # destination is about to drop records it has not got - archive_behind - since
            # its lines are sent one after the other; asked again while the file is made)
            with budget.slot("archive", cancel, urgent=lambda: self.urgent(dest.id)):
                return self._build(reader, key, label, fmt, gz, p, head, limit, dest.id,
                                   cancel)
        finally:
            with self._reserved_lock:
                self._reserved.pop(dest.id, None)

    def _build(self, reader: Any, key: str, label: str, fmt: str, gz: bool, p: Plan,
               head: Optional[dict[str, Any]], limit: int, dest_id: str,
               cancel: Any) -> Made:
        os.makedirs(self.tmp, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(dir=self.tmp, prefix="up.")
        os.close(fd)
        try:
            if fmt == "raw" and p.seqs is not None:
                from ..reader import Cancelled

                folder = os.path.join(self.folder, key)
                try:   # (strict: a segment that can't be read fails the file)
                    wrote = write_archive(folder, path, head=head, strict=True,
                                          seqs=p.seqs, cancel=cancel)
                except Cancelled:
                    raise NotMade("cancelled") from None
                except OSError as e:
                    raise NotMade(f"the raw archive of segments {p.seqs[0]}-{p.seqs[1]} "
                                  f"could not be made whole ({reason(e)}): not sent, the "
                                  "next round makes it again") from None
                if (wrote["first_seq"], wrote["last_seq"]) != p.seqs:
                    raise _Replan(p.after)   # (one was dropped since the plan: missed)
                digest = hashlib.sha256()
                with open(path, "rb") as fh:
                    while chunk := fh.read(1024 * 1024):
                        if cancel.is_set():
                            raise NotMade("cancelled")
                        budget.tick()
                        digest.update(chunk)
                return Made(path, digest.hexdigest(), os.path.getsize(path), p.first_ts,
                            p.last_ts, self._records(key, p.after + 1, p.upto))
            if fmt == "blf":   # (made whole before it is sent: at most so many records)
                upto = records_cap(reader.segments(), p.after, p.upto, hx.BLF_RECORDS_MAX)
                if upto < p.upto:
                    p.upto, p.more = upto, True
            sink = _Sink(path, gz, limit, lambda: self._room(dest_id), cancel, self.margin())
            rng = _Range(reader, p.after, p.upto, sink.full, narrow=fmt == "blf")
            enc = "utf-8"
            if key[:2] == "m-" and (m := self.state.config.get_mapping(key[2:])) is not None:
                enc = getattr(getattr(m, "options", None), "console_encoding", "") or "utf-8"
                if enc not in CONSOLE_ENCODINGS:
                    enc = "utf-8"
            node = node_label(self.state.config.admin_ui)
            try:
                if fmt == "text":   # (what the file does not hold, in its first lines)
                    for note in self.notes(p):
                        word, _sep, rest = note.partition(":")
                        sink.write(f"# {word.upper()}:{rest}\n".encode("utf-8"))
                for chunk in hx.iter_export(rng, fmt, key=key, label=label, encoding=enc,
                                            node=node, cancel=cancel, tmp_dir=self.tmp):
                    sink.write(chunk)
            except (hx.ExportError, hx.FormatUnavailable, ValueError, OSError) as e:
                if isinstance(e, UploadError):
                    raise
                if cancel.is_set():
                    raise UploadError("stopped") from None
                said = (hx.ExportError, hx.FormatUnavailable, ValueError, storage.LowSpace)
                why = str(e) if isinstance(e, said) else reason(e)
                raise NotMade(f"the file could not be made ({why}): not sent, the next "
                              "round makes it again") from None
            finally:
                sink.close()
            if rng.damaged is not None and not rng.count:
                # nothing before it: passed over, if its bytes are wrong when read again
                if not still_damaged(reader, rng.damaged[0]):
                    raise NotMade(f"records {rng.damaged[0]}-{rng.damaged[1]} could not be "
                                  "read, but read fine again: tried again later")
                p.upto, p.more = rng.damaged[1], True
            elif rng.cut:   # (full, or a damaged block next: the next file goes on there)
                p.upto, p.more = rng.last_no, True
            return Made(path, sink.digest.hexdigest(), sink.size, rng.first_ts, rng.last_ts,
                        rng.count, rng.damaged if not rng.count else None)
        except BaseException:
            try:
                os.remove(path)
            except OSError:
                pass
            raise

    @staticmethod
    def notes(p: Plan) -> list[str]:
        """What a file says about the records it does not hold."""
        out = []
        if p.restarted:
            out.append("history began again: the line's record numbers restarted (its "
                       "history was deleted, or a mapping or CAN bus id came back); this file "
                       "holds the new history from its first record")
        if p.missed is not None:
            n = p.lost if p.lost is not None else p.missed[1] - p.missed[0] + 1
            out.append(f"not archived: records {p.missed[0]}-{p.missed[1]} ({n}) were "
                       "dropped from the line's history before this destination got them")
        for first, last, why in p.skipped or []:
            out.append(f"not archived: records {first}-{last} ({last - first + 1}) are in a "
                       f"block of the line's history that can't be read ({why})")
        return out

    def sidecar(self, path: str, made: Made, key: str, label: str, fmt: str, gz: bool,
                p: Plan, head: Optional[dict[str, Any]]) -> str:
        """The <file>.sha256 text (see the module docstring)."""
        name = path.rsplit("/", 1)[-1]
        node = node_label(self.state.config.admin_ui)
        lines = [f"{made.sha256}  {name}",
                 f"# ser2netweb {__version__} traffic history of {label} ({key}) on {node}",
                 f"# records {p.after + 1}-{p.upto}: {hx.iso_utc(made.first_ts)} - "
                 f"{hx.iso_utc(made.last_ts)} ({made.count} events), format {fmt}"
                 + (", gzip" if gz else ""),
                 "# chain head: " + (anchor_text(head) if head else "none (the line does "
                                     "not record now)")]
        lines += [f"# {note}" for note in self.notes(p)]
        return "\n".join(lines) + "\n"

    async def _send_backup(self, dest: Any, conn: Any) -> None:
        secret = self.settings.backup_secret
        data = await self._in("upload", self._config_bytes)
        if data is None or not secret:
            return
        digest = hashlib.sha256(data).hexdigest()
        m = self._marks_of(dest.id)
        mark = m.get("backup") or {}
        if mark.get("digest") == digest:
            return
        if (problem := crypto.missing()) is not None:
            raise UploadError(f"the configuration backup can't be encrypted: {problem}")
        if self._backup_no.get("digest") != digest:
            # one number per config.json backed up, the same at every destination; never
            # below the Unix time in seconds, so it never starts again (archive.json lost)
            self._backup_no = {"digest": digest, "number": max(
                int(self._backup_no.get("number") or 0) + 1, int(time.time()))}
        number = int(self._backup_no["number"])
        node = str(getattr(self.state.config, "instance_id", "") or "")
        blob = await self._in("upload", crypto.encrypt, data, secret, node, time.time_ns(),
                              number)
        seq = int(mark.get("seq") or 0) + 1
        cfg = self.state.config
        values = {"node": node_label(cfg.admin_ui), "host": socket.gethostname(), "seq": seq,
                  "ext": crypto.EXTENSION}
        now_ns = time.time_ns()
        path = template.render(template.BACKUP_DEFAULT, values, now_ns, now_ns)
        path = await self._free(conn, path, crypto.EXTENSION)
        path = await self._put_new(conn, blob, path, crypto.EXTENSION)
        side = (f"{hashlib.sha256(blob).hexdigest()}  {path.rsplit('/', 1)[-1]}\n"
                f"# ser2netweb {__version__} configuration backup #{number} of "
                f"{values['node']} (node {node}), encrypted to and authenticated with "
                "the keys of the backup passphrase (X25519, HKDF-SHA256, AES-256-GCM; no "
                "session key): ser2netweb backup decrypt <file>\n"
                f"# {crypto.key_names(secret)}\n")
        m["backup"] = {"digest": digest, "seq": seq, "at": _now()}
        self._note_folder(dest)
        self._note_sidecar(dest, path + ".sha256", side, "")
        await self._save()
        await self._put_sidecar(dest, conn, path + ".sha256", side)

    def _config_bytes(self) -> Optional[bytes]:
        """config.json as a backup sends it: without the session key."""
        try:
            with open(self.state.store.path, "rb") as fh:
                return crypto.without_session_key(fh.read())
        except OSError:
            return None

    # ---------------------------------------------------------------- for the pages
    async def test(self, dest: Any) -> dict[str, Any]:
        """Test connection: {"ok", "detail", and for an SFTP server whose key is not the
        confirmed one: "host_key", "fingerprint", "changed"}. It writes no file (it makes
        the folder when it is missing). An answer after TEST_S at most: a call that hangs (a
        mount whose server is gone) is left behind in its thread."""
        stop = threading.Event()
        task = asyncio.ensure_future(self._test(dest, stop))
        try:
            await asyncio.wait({task}, timeout=TEST_S)
        finally:   # (also when the caller went)
            if not task.done():
                stop.set()
                task.cancel()
                self._tests.add(task)
                task.add_done_callback(self._tests.discard)
        return task.result() if task.done() else {"ok": False, "detail": "no answer in time"}

    async def _test(self, dest: Any, stop: threading.Event) -> dict[str, Any]:
        if (problem := await self._in("test", load_protocol, dest.protocol)) is not None:
            return {"ok": False, "detail": str(problem)}
        try:   # (threads of their own: never behind the transfers)
            detail = await self._open(dest, "test", stop).check()
        except HostKeyUnknown as e:
            return {"ok": False, "detail": str(e), "host_key": e.key,
                    "fingerprint": e.fingerprint,
                    "changed": type(e).__name__ == "HostKeyChanged"}
        except UploadError as e:
            return {"ok": False, "detail": str(e)}
        except Exception as e:
            return {"ok": False, "detail": reason(e)}
        return {"ok": True, "detail": detail}

    def preview(self, tmpl: str, key: str = "", fmt: str = "text", gz: bool = True,
                backup: bool = False) -> dict[str, Any]:
        """The name a file would get now (template.preview) for a line (the first one when
        none is named), or a configuration backup's."""
        now = time.time_ns()
        if backup:
            values = {"node": node_label(self.state.config.admin_ui),
                      "host": socket.gethostname(), "seq": 1, "ext": crypto.EXTENSION}
            return template.preview(template.BACKUP_DEFAULT, values, now, now)
        present = self.state.history.present()
        key = key if key in present else next(iter(present), "")
        info = hx.FORMATS.get(fmt) or hx.FORMATS["text"]
        ext = info.extension.lstrip(".") + (".gz" if gz and fmt != "raw" else "")
        if key:
            values = self.values(key, 1, ext)
        else:   # (no line yet: an example)
            values = {"node": node_label(self.state.config.admin_ui),
                      "host": socket.gethostname(), "line": "line", "line_id": "000000000000",
                      "kind": "mapping", "port": "ttyUSB0", "tcp": 4001, "seq": 1, "ext": ext}
        out = template.preview(tmpl, values, now - 3600 * 10**9, now)
        out["line"] = key
        return out


__all__ = ["ArchiveManager", "Plan", "plan", "unsent_bytes", "at_risk", "restarted",
           "next_due", "last_due", "backoff", "check_destination", "destination_from", "view",
           "STATE_FILE", "TRIGGER", "FILE_SOURCE_MAX", "FILE_OUTPUT_MAX", "TARGET_FIELDS"]
