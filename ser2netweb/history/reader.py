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
oldest record kept.

Record order is the order the records were handed over; their times need not follow it: a
control record a capture point hands over later carries the time it happened (ts=), a CAN
frame its own stamp, and the wall clock can be stepped (a CLOCK record says so where the
writer noticed it). Time ranges match by every block's smallest and largest time and then
record by record, so no record is missed; a consumer that needs times in order (an export
format) passes the events through time_ordered(); clock_steps() and Event.mono_ns (the
steady clock of each control record, ref_ns in each SNAPSHOT) place records against a step
by time. The writer keeps given times within an hour back and ten minutes ahead of its
clock.
"""
from __future__ import annotations

import collections
import datetime
import hashlib
import heapq
import io
import json
import os
import re
import threading
import time
import zipfile
import zlib
from typing import IO, Any, Iterable, Iterator, Optional, Union

from .. import storage
from . import records as R
from .records import Event, FormatError, decode_block, first_record
from .segment import (BLOCK_HEAD_LEN, MANIFEST, ZERO_CHAIN, BlockRef, Footer, SegHeader,
                      chain_next, check_block, footer_blocks, parse_header, parse_manifest,
                      read_footer, read_manifest, scan_blocks, segment_seq)

PAGE_MAX = 10000
SCAN_BUDGET_S = 3.0
# sid-0 records that belong to every session open at their time (the session filter)
_DEVICE_TYPES = frozenset({R.FROM_DEVICE, R.CAN_RX, R.LINE_EVENT, R.GAP, R.CLOCK, R.MARK})
_CAN_DEFAULT_MASK = 0x80000000 | 0x1FFFFFFF   # the identifier and its EFF flag


# ---------------------------------------------------------------------------- sources
class _FolderSource:
    def __init__(self, folder: str) -> None:
        self.folder = folder

    def segments(self) -> list[tuple[int, str, int, int]]:
        """(seq, name, size, mtime ns) of the segment files, oldest first. Each is looked at
        with os.stat: on Windows a directory listing has the size a file had when it was
        last closed, not the size of the segment being written."""
        try:
            names = os.listdir(self.folder)
        except OSError:
            return []
        out = []
        for name in names:
            seq = segment_seq(name)
            if seq is None:
                continue
            try:
                st = os.stat(os.path.join(self.folder, name))
            except OSError:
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
    def __init__(self, path: str) -> None:
        self.path = path
        self._zf = zipfile.ZipFile(path)
        self._names: dict[str, zipfile.ZipInfo] = {}
        self._manifest: Optional[str] = None
        for info in self._zf.infolist():
            base = info.filename.rsplit("/", 1)[-1]
            if segment_seq(base) is not None:
                self._names[info.filename] = info
            elif base == MANIFEST and self._manifest is None:
                self._manifest = info.filename

    def segments(self) -> list[tuple[int, str, int, int]]:
        return sorted((segment_seq(n.rsplit("/", 1)[-1]) or 0, n, i.file_size, 0)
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
class SegInfo:
    """What a reader knows of one segment."""

    __slots__ = ("seq", "name", "size", "mtime", "header", "footer", "blocks", "body_end",
                 "problem", "summary", "summarized", "snapshot")

    def __init__(self, seq: int, name: str, size: int, mtime: int = 0) -> None:
        self.seq = seq
        self.name = name
        self.size = size
        self.mtime = mtime
        self.header: Optional[SegHeader] = None
        self.footer: Optional[Footer] = None
        self.blocks: list[BlockRef] = []
        self.body_end = 0           # the end of its last whole block (the footer's start)
        self.problem = ""           # why it can't be read (damaged)
        self.summary: dict[int, dict[str, Any]] = {}   # open segment: sessions so far
        self.summarized = 0         # of its blocks
        self.snapshot: Optional[dict[str, Any]] = None

    @property
    def closed(self) -> bool:
        return self.footer is not None

    @property
    def min_ts(self) -> Optional[int]:
        return min((b.min_ts for b in self.blocks), default=None)

    @property
    def max_ts(self) -> Optional[int]:
        return max((b.max_ts for b in self.blocks), default=None)


class _Scan:
    """How far a scan got (for the cursor of a page cut short)."""

    def __init__(self) -> None:
        self.last: Optional[int] = None   # the last record number looked at
        self.stopped = False              # the time budget ended it


def _fmt(info: "SegInfo") -> int:
    return info.header.fmt if info.header is not None else 2


class HistoryReader:
    """See the module docstring. `source`: a line's folder or a raw archive's path."""

    CACHE_BLOCKS = 32

    def __init__(self, source: Union[str, _FolderSource, _ZipSource]) -> None:
        self._src = open_source(source) if isinstance(source, str) else source
        self._lock = threading.Lock()
        self._summary_lock = threading.Lock()
        self._infos: dict[int, SegInfo] = {}
        self._cache: collections.OrderedDict = collections.OrderedDict()

    def close(self) -> None:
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
        as they are written now."""
        man = self._src.manifest()
        first = man["anchor_seq"] if man is not None else 0
        listed = [s for s in self._src.segments() if s[0] >= first]
        with self._lock:
            infos = {}
            for seq, name, size, mtime in listed:
                info = self._infos.get(seq)
                if info is None or info.name != name or size < info.size or (
                        info.closed and (size, mtime) != (info.size, info.mtime)):
                    info = SegInfo(seq, name, size, mtime)
                    self._read(info)
                elif not info.closed and size > info.size:
                    info.size, info.mtime = size, mtime
                    self._read(info)
                infos[seq] = info
            self._infos = infos
            return list(infos.values())

    def _read(self, info: SegInfo) -> None:
        """Read (or read on) a segment's header, footer and blocks."""
        try:
            with self._src.open(info.name) as fh:
                if info.header is None:
                    info.header = parse_header(fh.read(4096))
                    info.body_end = info.header.length

                def read_at(offset: int, n: int) -> bytes:
                    fh.seek(offset)
                    return fh.read(n)

                try:  # (the size of what is open now; a zip member's is its own)
                    info.size = max(info.size, os.fstat(fh.fileno()).st_size)
                except (AttributeError, OSError, io.UnsupportedOperation):
                    pass
                foot = read_footer(read_at, info.size, info.header.length)
                if foot is not None:
                    info.footer = foot
                    info.blocks = footer_blocks(foot.meta)
                    info.body_end = foot.body_end
                    return
                start = info.body_end
                if info.size <= start:
                    return
                fh.seek(start)
                data = fh.read(info.size - start)
        except (OSError, FormatError) as e:
            info.problem = str(e)
            return
        blocks, end, _why = scan_blocks(data, start, start)
        info.blocks = info.blocks + blocks
        info.body_end = end

    def _block(self, info: SegInfo, ref: BlockRef) -> list:
        """[raw bytes, records or None] of a block (cached). Raises FormatError, OSError."""
        key = (info.seq, info.name, ref.offset)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit
        with self._src.open(info.name) as fh:
            fh.seek(ref.offset)
            buf = fh.read(BLOCK_HEAD_LEN + ref.comp_len)
        got, why = check_block(buf, 0, ref.offset)
        if got is None or got != ref:
            raise FormatError(why or f"the block at offset {ref.offset} is cut off or moved")
        try:
            raw = zlib.decompress(buf[BLOCK_HEAD_LEN:])
        except zlib.error as e:
            raise FormatError(f"the block at offset {ref.offset} does not decompress: {e}") \
                from None
        entry = [raw, None]
        with self._lock:
            self._cache[key] = entry
            while len(self._cache) > self.CACHE_BLOCKS:
                self._cache.popitem(last=False)
        return entry

    def _events_of(self, info: SegInfo, ref: BlockRef) -> list[Event]:
        """The events of a block, META merged into the record after it; a damaged block is
        one GAP event (why: damaged)."""
        try:
            entry = self._block(info, ref)
            if entry[1] is None:
                recs = decode_block(entry[0], ref.min_ts, _fmt(info))
                if len(recs) != ref.nrec:
                    raise FormatError(f"the block at offset {ref.offset} has the wrong "
                                      "number of records")
                entry[1] = recs
            recs = entry[1]
        except (OSError, FormatError) as e:
            return [Event(ref.first_no, ref.min_ts, R.GAP, 0, R.json_payload(
                {"why": "damaged", "records": ref.nrec, "seq": info.seq, "error": str(e)}))]
        out = []
        meta: Optional[dict[str, Any]] = None
        no = ref.first_no
        for rtype, ts, sid, payload in recs:
            if rtype == R.META:
                meta = Event(no, ts, rtype, sid, payload).attrs
            else:
                out.append(Event(no, ts, rtype, sid, payload, meta))
                meta = None
            no += 1
        return out

    def _snapshot(self, info: SegInfo) -> dict[str, Any]:
        """The SNAPSHOT record that begins a segment ({} when it has none)."""
        if info.snapshot is not None:
            return info.snapshot
        snap: dict[str, Any] = {}
        if info.blocks:
            try:
                raw = self._block(info, info.blocks[0])[0]
                first = first_record(raw, info.blocks[0].min_ts, _fmt(info))
                if first is not None and first[0] == R.SNAPSHOT:
                    snap = Event(0, first[1], first[0], first[2], first[3]).attrs
                    snap = {**snap, "ts": first[1]}
            except (OSError, FormatError):
                pass
        info.snapshot = snap
        return snap

    # ---------------------------------------------------------------- usage
    def usage(self) -> dict[str, Any]:
        """used (bytes of the folder's files), segments, oldest / newest (ns of the first
        and last record kept; None: none), first_seq / last_seq."""
        infos = self.segments()
        return {"used": self._src.used(), "segments": len(infos),
                "oldest": next((i.min_ts for i in infos if i.min_ts is not None), None),
                "newest": next((i.max_ts for i in reversed(infos) if i.max_ts is not None),
                               None),
                "first_seq": infos[0].seq if infos else None,
                "last_seq": infos[-1].seq if infos else None,
                "records": (infos[-1].blocks[-1].last_no if infos and infos[-1].blocks
                            else None)}

    # ---------------------------------------------------------------- sessions
    def session_table(self) -> dict[int, dict[str, Any]]:
        """Every session the history knows of: sid -> {sid, the open attrs (kind, peer,
        user, role, ...), the close attrs (reason, bytes_in, bytes_out, ...), opened /
        closed (ns; None: not known / still open), open (bool), open_no / close_no (record
        numbers; None: not kept / still open)}. A session open at the start of the oldest
        segment kept comes from its SNAPSHOT (opened known, open_no None); one that a later
        segment's SNAPSHOT no longer lists ended unrecorded (reason "not-recorded")."""
        infos = self.segments()
        table: dict[int, dict[str, Any]] = {}
        for n, info in enumerate(infos):
            snap = self._snapshot(info)
            raw = snap.get("sessions")
            listed: dict[str, Any] = raw if isinstance(raw, dict) else {}
            if n == 0:
                for k, attrs in listed.items():
                    try:
                        sid = int(k)
                    except (TypeError, ValueError):
                        continue
                    a = dict(attrs) if isinstance(attrs, dict) else {}
                    opened = a.pop("ts", None)
                    a.pop("mono_ns", None)
                    table[sid] = {"sid": sid, **a, "opened": opened, "closed": None,
                                  "open": True, "open_no": None, "close_no": None}
            elif snap:
                for sid, s in table.items():
                    if s["open"] and str(sid) not in listed:
                        s.update(open=False, closed=snap.get("ts"), reason="not-recorded")
            if info.footer is not None:
                entries = info.footer.meta.get("sessions") or []
            else:
                entries = list(self._open_summary(info).values())
            for e in entries:
                if not isinstance(e, dict) or not isinstance(e.get("sid"), int):
                    continue
                sid = e["sid"]
                if isinstance(e.get("open"), dict):
                    o = dict(e["open"])
                    s = table.setdefault(sid, {"sid": sid})
                    s.update({k: v for k, v in o.items() if k not in ("ts", "no", "mono_ns")},
                             opened=o.get("ts"), open_no=o.get("no"), open=True,
                             closed=None, close_no=None)
                if isinstance(e.get("close"), dict):
                    c = dict(e["close"])
                    s = table.setdefault(sid, {"sid": sid, "opened": None, "open_no": None})
                    s.update({k: v for k, v in c.items() if k not in ("ts", "no", "mono_ns")},
                             closed=c.get("ts"), close_no=c.get("no"), open=False)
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

    def _open_summary(self, info: SegInfo) -> dict[int, dict[str, Any]]:
        """The sessions opened / closed in a segment being written, so far (read on)."""
        with self._summary_lock:
            while info.summarized < len(info.blocks):
                ref = info.blocks[info.summarized]
                for ev in self._events_of(info, ref):
                    if ev.type == R.SESSION_OPEN:
                        info.summary.setdefault(ev.sid, {"sid": ev.sid})["open"] = \
                            {"ts": ev.ts, "no": ev.no, **ev.attrs}
                    elif ev.type == R.SESSION_CLOSE:
                        info.summary.setdefault(ev.sid, {"sid": ev.sid})["close"] = \
                            {"ts": ev.ts, "no": ev.no, **ev.attrs}
                info.summarized += 1
            return dict(info.summary)

    def sessions(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None,
                 cursor: Optional[str] = None, limit: int = 100) -> dict[str, Any]:
        """The sessions that were open at some time in [from_ns, to_ns] (either may be
        None), newest (highest sid) first: {"sessions": [session_table() items],
        "next": the cursor of the next page (None: no more)}. cursor: from a "next"."""
        limit = max(1, min(int(limit), PAGE_MAX))
        below = int(cursor) if cursor not in (None, "") else None
        found = []
        for sid, s in sorted(self.session_table().items(), reverse=True):
            if below is not None and sid >= below:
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
        return {"sessions": found, "next": str(found[-1]["sid"]) if more else None}

    # ---------------------------------------------------------------- events
    def iter_events(self, from_ns: Optional[int] = None, to_ns: Optional[int] = None, *,
                    session: Optional[int] = None, direction: Optional[str] = None,
                    types: Optional[Iterable[Union[str, int]]] = None,
                    text: Optional[str] = None, hex: Optional[Union[str, bytes]] = None,
                    can_id: Optional[int] = None, can_mask: Optional[int] = None,
                    cursor: Optional[str] = None, order: str = "asc",
                    deadline: Optional[float] = None,
                    scan: Optional[_Scan] = None) -> Iterator[Event]:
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
        across two records is not found. Raises ValueError for a filter that is no filter."""
        match, lo_no, hi_no, needle, folded = self._filter(
            session, direction, types, text, hex, can_id, can_mask)
        asc = order != "desc"
        if order not in ("asc", "desc"):
            raise ValueError(f"order is asc or desc, not {order!r}")
        at = int(cursor) if cursor not in (None, "") else None
        lo_ts = from_ns if from_ns is not None else -(1 << 63)
        hi_ts = to_ns if to_ns is not None else (1 << 63)
        scan = scan if scan is not None else _Scan()
        infos = self.segments()
        for info in (infos if asc else reversed(infos)):
            if info.blocks and (info.max_ts is not None and info.max_ts < lo_ts
                                or info.min_ts is not None and info.min_ts > hi_ts):
                continue
            for ref in (info.blocks if asc else reversed(info.blocks)):
                if at is not None and (ref.last_no <= at if asc else ref.first_no >= at):
                    continue
                if ref.last_no < lo_no or ref.first_no > hi_no:
                    continue
                if deadline is not None and scan.last is not None and time.monotonic() > deadline:
                    scan.stopped = True
                    return
                edge = ref.last_no if asc else ref.first_no
                if ref.max_ts < lo_ts or ref.min_ts > hi_ts:
                    scan.last = edge
                    continue
                if needle is not None:
                    try:
                        raw = self._block(info, ref)[0]
                    except (OSError, FormatError):
                        raw = needle
                    if needle not in (raw.lower() if folded else raw):
                        scan.last = edge
                        continue
                events = self._events_of(info, ref)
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
               budget_s: float = SCAN_BUDGET_S) -> dict[str, Any]:
        """One page of iter_events(): {"events": [Event], "next": the cursor that goes on in
        the same order (None: nothing more now), "complete": the scan reached the end
        (False: the page was cut short by `limit` or by the time budget, see "next"),
        "last": the record number the scan got to (a tail goes on after it with
        order "asc")}. A search that finds little stops after budget_s seconds with what
        it found and a "next" to go on from."""
        limit = max(1, min(int(limit), PAGE_MAX))
        scan = _Scan()
        out: list[Event] = []
        it = self.iter_events(from_ns, to_ns, session=session, direction=direction,
                              types=types, text=text, hex=hex, can_id=can_id,
                              can_mask=can_mask, cursor=cursor, order=order,
                              deadline=time.monotonic() + budget_s if budget_s else None,
                              scan=scan)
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
            s = self.session_table().get(session)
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
        segment is still being written), "key", "anchor" (see below), "seconds"}. It finds a
        segment changed, removed or put in from elsewhere, also in the middle.

        anchor: a chain head kept elsewhere (HistoryStore.chain_head(): seq, size, chain;
        the audit log's history_anchor records, HistoryManager.anchor()): the segment it
        names must still begin with exactly what it covered, so removing or cutting the
        newest segments since is found too ("anchor": "matched"); one whose segment was
        dropped by the limit or a clear since can't be checked ("anchor": "gone"). None:
        "anchor": None. Whoever can write the folder and the place the anchors are kept
        can still replace all of it (it is no protection against root)."""
        started = time.monotonic()
        man = self._src.manifest()
        listed = self._src.segments()
        out: dict[str, Any] = {"ok": True, "status": "verified", "segments": 0, "bytes": 0,
                               "first_seq": None, "last_seq": None, "broken_at": None,
                               "problem": "", "open": False, "anchor": None,
                               "key": man.get("key", "") if man else ""}
        a_seq = a_size = None
        a_chain = b""
        if anchor is not None:
            try:
                a_seq, a_size = int(anchor["seq"]), int(anchor["size"])
                a_chain = bytes.fromhex(str(anchor["chain"]))
            except (KeyError, TypeError, ValueError):
                raise ValueError(f"not a chain head: {anchor!r}") from None
        named = (f"the chain head of {anchor_time(anchor)} (segment {a_seq}, {a_size} bytes)"
                 if anchor is not None else "")

        def broken(seq: Optional[int], problem: str) -> dict[str, Any]:
            out.update(ok=False, status="broken", broken_at=seq, problem=problem,
                       seconds=round(time.monotonic() - started, 3))
            return out

        if man is None:
            if not listed:
                out.update(status="empty", seconds=0.0)
                return out
            return broken(listed[0][0], "manifest.json is missing or damaged")
        start = bytes.fromhex(man["anchor"])
        seq0 = man["anchor_seq"]
        segs = [s for s in listed if s[0] >= seq0]
        dropped = [n.get("seq") for n in man.get("dropped") or [] if isinstance(n, dict)]
        if not segs:
            if (start == ZERO_CHAIN and seq0 == 1) or (dropped and dropped[-1] == seq0 - 1):
                out.update(status="empty", seconds=round(time.monotonic() - started, 3))
                return out
            return broken(seq0, f"segment {seq0} is missing")
        chain, expected, key = start, seq0, str(man.get("key") or "")
        for i, (seq, name, _size, _mtime) in enumerate(segs):
            if seq != expected:
                return broken(expected, f"segment {expected} is missing")
            try:
                with self._src.open(name) as fh:
                    data = fh.read()
            except OSError as e:
                return broken(seq, f"segment {seq} can't be read: {e}")
            last = i == len(segs) - 1
            if seq == a_seq and a_size is not None:
                if a_size > len(data) or chain_next(
                        chain, hashlib.sha256(memoryview(data)[:a_size]).digest()) != a_chain:
                    return broken(seq, f"segment {seq} no longer holds what {named} covered "
                                       "(cut or changed since)")
                out["anchor"] = "matched"
            chain, problem, still_open = _check_segment(data, chain, key, seq, last,
                                                        seq == seq0)
            if problem:
                return broken(seq, f"segment {seq}: {problem}")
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
        out["seconds"] = round(time.monotonic() - started, 3)
        return out


def _check_segment(data: bytes, prev: bytes, key: str, seq: int, last: bool,
                   first: bool) -> tuple[bytes, str, bool]:
    """(its chain value, what is wrong with it ("" if nothing), whether it is still being
    written) of the bytes of segment `seq`, which should follow chain value `prev`."""
    try:
        head = parse_header(data)
    except FormatError as e:
        return prev, str(e), False
    if head.seq != seq:
        return prev, f"its header says it is segment {head.seq} (renamed)", False
    if head.prev_chain != prev:
        return prev, ("it does not follow the anchor in manifest.json (a segment before it was "
                      "changed or removed)" if first else
                      "it does not follow the segment before it (the hash chain is broken)"), \
            False
    if key and head.key != key:
        return prev, f"it belongs to the history of {head.key!r}", False
    view = memoryview(data)
    foot = read_footer(lambda o, n: data[o:o + n], len(data), head.length)
    if foot is not None:
        blocks, end, why = scan_blocks(data, 0, head.length, foot.body_end)
        if why:
            return prev, why, False
        try:
            index = footer_blocks(foot.meta)
        except FormatError as e:
            return prev, str(e), False
        if index != blocks:
            return prev, "its block index does not match its blocks", False
        digest = hashlib.sha256(view[:foot.body_end]).digest()
        if digest != foot.body_sha256:
            return prev, "its content was changed after it was closed (SHA-256)", False
        chain = chain_next(prev, digest)
        if chain != foot.chain:
            return prev, "its chain value is wrong", False
        return chain, "", False
    blocks, end, why = scan_blocks(data, 0, head.length)
    if why:
        return prev, why, False
    if not last and end != len(data):
        return prev, "it has no footer and ends in the middle of a block", False
    return chain_next(prev, hashlib.sha256(view[:end]).digest()), "", last


# ---------------------------------------------------------------------------- archive
def write_archive(folder: str, out: Union[IO[bytes], str], from_ns: Optional[int] = None,
                  to_ns: Optional[int] = None,
                  head: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """Write the raw archive of a line's history to `out` (a path, or a binary file; a
    stream that can't seek works too): a .zip (stored, the segments are compressed
    already) of manifest.json and the segments as they are, the one being written up to its
    last whole block. With from_ns / to_ns, only the segments from the first to the last
    that hold records of that time; the archive's manifest then has the chain value before
    its first segment as its anchor (and the line's own in "archive"), so
    `ser2netweb history verify <zip>` checks it on its own. head: the line's chain head
    (HistoryStore.chain_head()) to keep in the manifest's "archive" (for the file next to an
    upload). Blocking. Returns {"segments", "bytes", "first_seq", "last_seq"}."""
    reader = HistoryReader(folder)
    man = reader.manifest() or {}
    infos = reader.segments()
    if from_ns is not None or to_ns is not None:
        lo = from_ns if from_ns is not None else -(1 << 63)
        hi = to_ns if to_ns is not None else (1 << 63)
        hits = [n for n, i in enumerate(infos) if i.blocks and i.max_ts is not None
                and i.min_ts is not None and i.max_ts >= lo and i.min_ts <= hi]
        infos = infos[hits[0]:hits[-1] + 1] if hits else []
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
            try:
                with reader._src.open(info.name) as fh:
                    whole = info.closed or info.header is None
                    data = fh.read(info.size if whole else info.body_end)
            except OSError:
                continue
            header = info.header
            zf.writestr(_zip_info(info.name, header.created_ns if header else time.time_ns()),
                        data)
            total += len(data)
    reader.close()
    return {"segments": len(infos), "bytes": total,
            "first_seq": infos[0].seq if infos else None,
            "last_seq": infos[-1].seq if infos else None}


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
    """verify() of a line's folder or a raw archive."""
    with HistoryReader(path) as reader:
        return reader.verify(anchor)


_ANCHOR_TEXT = re.compile(r"(?P<key>[mc]-[A-Za-z0-9_]{1,64}) seq=(?P<seq>\d+) "
                          r"size=(?P<size>\d+) records=(?P<records>\d+) "
                          r"chain=(?P<chain>[0-9a-f]{64}) ts=(?P<ts>\d+)")


def anchor_text(head: dict[str, Any]) -> str:
    """A chain head as one line (the audit log's history_anchor record, a file next to an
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


def anchor_time(head: Optional[dict[str, Any]]) -> str:
    """When a chain head was taken, as UTC text ("?" when unknown)."""
    try:
        t = datetime.datetime.fromtimestamp(int((head or {})["ts"]) / 1e9,
                                            datetime.timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return "?"
    return t.strftime("%Y-%m-%d %H:%M:%S UTC")


__all__ = ["HistoryReader", "SegInfo", "write_archive", "verify_path", "open_source",
           "anchor_text", "parse_anchor", "anchor_time", "time_ordered", "PAGE_MAX"]
