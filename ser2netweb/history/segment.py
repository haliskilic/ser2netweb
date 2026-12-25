"""The files of a line's traffic history (data/history/<key>/) and their layout.

    manifest.json        {"format", "key", "kind", "label", "deleted", "anchor", "anchor_seq",
                          "updated_ns"}: anchor is the chain value before the oldest segment
                          kept (hex), anchor_seq that segment's number
    00000001.s2h ...     the segments, numbered from 1; the newest is the one written

A segment:

    header   magic "S2NH" | format u16 | flags u16 | seq u64 | created_ns i64 |
             prev_chain 32 bytes | key_len u16 | key (UTF-8) | crc32 u32 (of all before it)
    blocks   each: magic "S2NB" | raw_len u32 | comp_len u32 | min_ts i64 | max_ts i64 |
             mono_ns i64 | first_no u64 | nrec u32 | crc32 u32 (of the header before it and
             the compressed bytes) | comp_len bytes: the records (records.py), compressed
             with zlib on their own (level 1)
    footer   (once the segment is closed) zlib-compressed JSON: the block index, the
             record numbers, counts per type, the session index ("sx": where each session
             opened or closed in it has its SESSION_OPEN / SESSION_CLOSE record, see
             encode_session_index), the sessions still open at its end, the next session
             id; then the trailer: body_sha256 32 | chain 32 | footer_len u32 | footer
             crc32 u32 | magic "S2NF"

min_ts / max_ts are the smallest and largest record time in the block (ns since the
epoch), mono_ns the steady clock (clockwatch.steady) when the block was written, first_no
the line's number of its first record (numbers go on across segments and restarts) and
nrec how many records it has.

The body of a segment is everything before its footer. chain(n) = SHA-256(chain(n-1) ||
SHA-256(body(n))); the header of segment n holds chain(n-1) and its trailer chain(n), and
the manifest's anchor is the chain value before the oldest segment kept (32 zero bytes for
a line whose first segment is still there). A segment without a footer is the one being
written, or one a crash left (cut back to its last whole block and closed at the next
start).

What a reader takes from a file is bounded, so a crafted segment or archive can't make it
take memory without end: a block decompresses to at most its raw_len (RAW_MAX at most:
above the largest record a store writes, store.RECORD_MAX, and a block's worth more), a
footer to FOOTER_RAW_MAX, and a file larger than SEGMENT_FILE_MAX is no segment.
"""
from __future__ import annotations

import array
import bisect
import collections.abc
import hashlib
import itertools
import json
import operator
import os
import re
import secrets
import struct
import sys
import time
import zlib
from typing import Any, Callable, Iterable, Iterator, NamedTuple, Optional, Union, overload

from .records import FormatError, decode_block

SEG_MAGIC = b"S2NH"
BLOCK_MAGIC = b"S2NB"
FOOT_MAGIC = b"S2NF"
FORMAT = 2          # (1: blocks without base_ts; still read, never written: records.py)
FORMATS = (1, 2)
ZERO_CHAIN = bytes(32)
SUFFIX = ".s2h"
MANIFEST = "manifest.json"

SEG_HEAD = struct.Struct("<4sHHQq32sH")
BLOCK_HEAD = struct.Struct("<4sIIqqqQI")
_CRC = struct.Struct("<I")
BLOCK_HEAD_LEN = BLOCK_HEAD.size + _CRC.size
TRAILER = struct.Struct("<32s32sII4s")
KEY_MAX = 200
RAW_MAX = 32 * 1024 * 1024      # a block's raw or compressed length past this is damage
FOOTER_MAX = 16 * 1024 * 1024   # a footer's compressed length ...
FOOTER_RAW_MAX = 8 * 1024 * 1024    # ... its JSON (a writer's: a few MB at most) ...
FOOTER_CONTAINERS_MAX = 400_000     # ... and its objects and lists (blocks, sessions)
SEGMENT_FILE_MAX = 64 * 1024 * 1024   # a larger file is no segment (none is read whole)
I64 = 1 << 63
NO_MAX = 1 << 62      # a record number this high is damage (they go on from 1, by one)
RESYNC_TRIES = 4096   # places a block header is looked for after a damaged block
_NAME = re.compile(r"(\d{8,20})\.s2h")
BUSY_RETRY_S = 2.0


class SegHeader(NamedTuple):
    seq: int
    created_ns: int
    prev_chain: bytes
    key: str
    length: int   # bytes of the header
    fmt: int = FORMAT


class BlockRef(NamedTuple):
    offset: int     # of its header in the segment
    comp_len: int
    raw_len: int
    min_ts: int
    max_ts: int
    mono_ns: int
    first_no: int
    nrec: int

    @property
    def end(self) -> int:
        return self.offset + BLOCK_HEAD_LEN + self.comp_len

    @property
    def last_no(self) -> int:
        return self.first_no + self.nrec - 1


class BlockIndex(collections.abc.Sequence):
    """The blocks of a segment as eight columns of whole numbers: 64 bytes a block, a
    fifth of a list of BlockRefs (a slow line has a block a second: half a million in
    100 MB). It reads as a list of BlockRefs and is never changed once made."""

    __slots__ = ("cols", "ordered")
    COST = 64   # bytes a block

    def __init__(self, cols: Optional[list[Any]] = None) -> None:
        self.cols = cols if cols is not None else [array.array("q") for _f in BlockRef._fields]
        firsts = self.cols[6]
        # (the record numbers go up, as a writer's do: window() may search for one)
        self.ordered = all(map(operator.le, firsts, itertools.islice(firsts, 1, None)))

    @classmethod
    def of(cls, refs: Iterable[BlockRef]) -> "BlockIndex":
        return cls().plus(refs)

    def plus(self, refs: Iterable[BlockRef]) -> "BlockIndex":
        """A new index: these blocks after its own."""
        cols = [array.array("q", c) for c in self.cols]
        for ref in refs:
            for col, v in zip(cols, ref, strict=True):
                col.append(v)
        return BlockIndex(cols)

    def __len__(self) -> int:
        return len(self.cols[0])

    @overload
    def __getitem__(self, i: int) -> BlockRef: ...
    @overload
    def __getitem__(self, i: slice) -> list[BlockRef]: ...

    def __getitem__(self, i: Union[int, slice]) -> Union[BlockRef, list[BlockRef]]:
        if isinstance(i, slice):
            return [BlockRef(*v) for v in zip(*(c[i] for c in self.cols), strict=True)]
        return BlockRef(*(c[i] for c in self.cols))

    def __iter__(self) -> Iterator[BlockRef]:
        return map(BlockRef._make, zip(*self.cols, strict=True))

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, collections.abc.Sequence):
            return NotImplemented
        return len(self) == len(other) and all(map(operator.eq, self, other))

    __hash__ = None   # type: ignore[assignment]

    @property
    def min_ts(self) -> Optional[int]:
        return min(self.cols[3], default=None)

    @property
    def max_ts(self) -> Optional[int]:
        return max(self.cols[4], default=None)

    def window(self, lo: int, hi: int) -> range:
        """The places of the blocks that may hold records numbered within lo..hi."""
        if not self.ordered:
            return range(len(self))
        firsts = self.cols[6]
        return range(max(0, bisect.bisect_right(firsts, lo) - 1),
                     bisect.bisect_right(firsts, hi))


class Footer(NamedTuple):
    body_end: int
    body_sha256: bytes
    chain: bytes
    meta: dict[str, Any]


class BlockEnds(NamedTuple):
    """What split_footer() says of a block index it did not read."""
    number: int     # of blocks
    first: BlockRef
    last: BlockRef


def segment_name(seq: int) -> str:
    return f"{seq:08d}{SUFFIX}"


def segment_seq(name: str) -> Optional[int]:
    m = _NAME.fullmatch(name)
    return int(m.group(1)) if m else None


def list_segments(folder: str) -> list[tuple[int, str]]:
    """(seq, path) of the segment files in `folder`, oldest first; [] when it can't be
    listed."""
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found = [(seq, os.path.join(folder, n)) for n in names
             if (seq := segment_seq(n)) is not None]
    return sorted(found)


def chain_next(prev: bytes, body_sha256: bytes) -> bytes:
    return hashlib.sha256(prev + body_sha256).digest()


# ---------------------------------------------------------------------------- header
def build_header(key: str, seq: int, created_ns: int, prev_chain: bytes,
                 fmt: int = FORMAT) -> bytes:
    k = key.encode("utf-8")[:KEY_MAX]
    head = SEG_HEAD.pack(SEG_MAGIC, fmt, 0, seq, created_ns, prev_chain, len(k)) + k
    return head + _CRC.pack(zlib.crc32(head))


def parse_header(buf: bytes) -> SegHeader:
    """The header at the start of `buf`. Raises FormatError."""
    if len(buf) < SEG_HEAD.size:
        raise FormatError("the segment is shorter than its header")
    magic, fmt, _flags, seq, created, prev, klen = SEG_HEAD.unpack_from(buf)
    if magic != SEG_MAGIC:
        raise FormatError("not a history segment (no S2NH header)")
    if fmt not in FORMATS:
        raise FormatError(f"segment format {fmt} is not known to this version")
    end = SEG_HEAD.size + klen
    if klen > KEY_MAX or len(buf) < end + _CRC.size:
        raise FormatError("the segment header is cut off")
    (crc,) = _CRC.unpack_from(buf, end)
    if crc != zlib.crc32(buf[:end]):
        raise FormatError("the segment header's checksum is wrong")
    return SegHeader(seq, created, prev, buf[SEG_HEAD.size:end].decode("utf-8", "replace"),
                     end + _CRC.size, fmt)


def unknown_format(buf: bytes) -> bool:
    """Is the header at the start of `buf` a whole one of a format this version does not know
    (not one of ours that was damaged)?"""
    if len(buf) < SEG_HEAD.size:
        return False
    magic, fmt, _flags, _seq, _created, _prev, klen = SEG_HEAD.unpack_from(buf)
    end = SEG_HEAD.size + klen
    return magic == SEG_MAGIC and fmt not in FORMATS and len(buf) >= end + _CRC.size and \
        _CRC.unpack_from(buf, end)[0] == zlib.crc32(buf[:end])


# ---------------------------------------------------------------------------- blocks
def build_block(raw: bytes | bytearray, min_ts: int, max_ts: int, mono_ns: int, first_no: int,
                nrec: int) -> bytes:
    comp = zlib.compress(raw, 1)
    head = BLOCK_HEAD.pack(BLOCK_MAGIC, len(raw), len(comp), min_ts, max_ts, mono_ns,
                           first_no, nrec)
    return head + _CRC.pack(zlib.crc32(comp, zlib.crc32(head))) + comp


def check_block(buf: bytes, pos: int, offset: int) -> tuple[Optional[BlockRef], str]:
    """The block whose header is at buf[pos:] (offset: where that is in the segment):
    (its BlockRef, "") when it is whole and its checksum is right; (None, "") when buf
    ends before it does (a block still being written, or cut off); (None, why) for a
    damaged one."""
    if len(buf) - pos < BLOCK_HEAD_LEN:
        return None, ""
    magic, raw_len, comp_len, min_ts, max_ts, mono, first_no, nrec = \
        BLOCK_HEAD.unpack_from(buf, pos)
    if magic != BLOCK_MAGIC:
        return None, f"no block header at offset {offset}"
    if raw_len > RAW_MAX or comp_len > RAW_MAX:
        return None, f"the block at offset {offset} has an impossible length"
    if first_no >= NO_MAX:
        return None, f"the block at offset {offset} has an impossible record number"
    end = pos + BLOCK_HEAD_LEN + comp_len
    if end > len(buf):
        return None, ""
    (crc,) = _CRC.unpack_from(buf, pos + BLOCK_HEAD.size)
    if zlib.crc32(buf[pos + BLOCK_HEAD_LEN:end], zlib.crc32(buf[pos:pos + BLOCK_HEAD.size])) \
            != crc:
        return None, f"the block at offset {offset} has a wrong checksum"
    return BlockRef(offset, comp_len, raw_len, min_ts, max_ts, mono, first_no, nrec), ""


def scan_blocks(buf: bytes, base: int, start: int,
                stop: Optional[int] = None) -> tuple[list[BlockRef], int, str]:
    """Walk the blocks of a segment from file offset `start` (buf holds the file from
    offset `base`) up to `stop` (default: the end of buf): (the whole blocks, the offset
    after the last of them, why the walk stopped early: "" when it reached `stop` or a
    block cut off at the end, else the damage found)."""
    end = len(buf) if stop is None else stop - base
    view = buf[:end] if end < len(buf) else buf
    blocks: list[BlockRef] = []
    pos = start - base
    while pos < len(view):
        ref, why = check_block(view, pos, base + pos)
        if ref is None:
            if not why and stop is not None:
                why = f"the block at offset {base + pos} is cut off"
            return blocks, base + pos, why
        blocks.append(ref)
        pos += BLOCK_HEAD_LEN + ref.comp_len
    return blocks, base + pos, ""


def scan_resync(buf: bytes, start: int) -> tuple[list[BlockRef], int, list[tuple[int, int]], str]:
    """scan_blocks() of a whole segment file (buf) from offset `start` that goes on after
    damage: (the whole blocks, the offset after the last of them, the damaged places with
    whole blocks after them as (offset, bytes), why the walk ended before the end of buf:
    "" when it reached it or a block cut off there, else the damage after the last whole
    block: a torn tail either way). A block that reads as cut off (its length runs past
    the end of buf) is damage only where its length field was damaged (after_cut). The
    blocks after damage are only those whose record numbers go on from the blocks before
    it (_goes_on): the traffic is stored as it came (zlib keeps bytes that don't compress),
    so a block's bytes may be anything a device or a client sent - a block's too."""
    blocks, end, why = scan_blocks(buf, 0, start)
    damaged: list[tuple[int, int]] = []
    while end < len(buf):
        ref = _after_damage(buf, blocks, end) if why else after_cut(buf, blocks, end)
        if ref is None:
            break
        damaged.append((end, ref.offset - end))
        more, end, why = scan_blocks(buf, 0, ref.offset)
        blocks += more
    return blocks, end, damaged, why


CANDIDATES_MAX = 64   # whole blocks looked at after damage for one that goes on from it


def _goes_on(blocks: list[BlockRef], ref: BlockRef, gap: int) -> bool:
    """Do the record numbers of `ref`, the first whole block after `gap` damaged bytes, go
    on from the last of `blocks` (none: nothing to go by) - by no more than those bytes can
    hold (a block in each BLOCK_HEAD_LEN + 1 of them, RAW_MAX records in each)?"""
    if not blocks:
        return True
    after = blocks[-1].first_no + blocks[-1].nrec
    return after <= ref.first_no <= after + (gap // (BLOCK_HEAD_LEN + 1) + 1) * RAW_MAX


def _after_damage(buf: bytes, blocks: list[BlockRef], end: int) -> Optional[BlockRef]:
    """The first whole block after damage at file offset `end` (buf holds the file from
    offset 0) whose record numbers go on from the blocks before it; None when there is
    none."""
    pos = end
    for _try in range(CANDIDATES_MAX):
        ref = resync(buf, 0, pos)
        if ref is None:
            return None
        if _goes_on(blocks, ref, ref.offset - end):
            return ref
        pos = ref.offset
    return None


def after_cut(buf: bytes, blocks: list[BlockRef], end: int) -> Optional[BlockRef]:
    """The block after the one at file offset `end` that reads as cut off (its length runs
    past the end of buf; buf holds the file from offset 0) when what was damaged is that
    block's length field: the first whole block whose record numbers go on from that
    block's, with that block whole (its checksum right) when its length is taken as
    running up to it. None: a torn tail (a block a crash cut off) - also when its bytes hold
    a whole block of other numbers, or one it was not written with."""
    if len(buf) - end < BLOCK_HEAD_LEN:
        return None
    magic, raw_len, _comp, min_ts, max_ts, mono, first_no, nrec = \
        BLOCK_HEAD.unpack_from(buf, end)
    if magic != BLOCK_MAGIC or (blocks and first_no != blocks[-1].first_no + blocks[-1].nrec):
        return None
    (crc,) = _CRC.unpack_from(buf, end + BLOCK_HEAD.size)
    pos = end
    for _try in range(CANDIDATES_MAX):
        ref = resync(buf, 0, pos)
        if ref is None:
            return None
        if ref.first_no == first_no + nrec:
            head = BLOCK_HEAD.pack(magic, raw_len, ref.offset - end - BLOCK_HEAD_LEN, min_ts,
                                   max_ts, mono, first_no, nrec)
            if zlib.crc32(buf[end + BLOCK_HEAD_LEN:ref.offset], zlib.crc32(head)) == crc:
                return ref
        pos = ref.offset
    return None


def resync(buf: bytes, base: int, start: int) -> Optional[BlockRef]:
    """The first whole block (header and checksum right) whose header begins after file
    offset `start` (buf holds the file from offset `base`), None when there is none: where
    the blocks go on after a damaged one. Looks at RESYNC_TRIES places at most."""
    pos = start - base + 1
    for _try in range(RESYNC_TRIES):
        pos = buf.find(BLOCK_MAGIC, pos)
        if pos < 0:
            return None
        ref, _why = check_block(buf, pos, base + pos)
        if ref is not None:
            return ref
        pos += 1
    return None


def inflate(comp: bytes, raw_len: int, offset: int) -> bytes:
    """A block's compressed bytes decompressed: exactly raw_len bytes (never more are made).
    Raises FormatError."""
    d = zlib.decompressobj()
    try:
        raw = d.decompress(comp, raw_len + 1)
    except zlib.error as e:
        raise FormatError(f"the block at offset {offset} does not decompress: {e}") from None
    if len(raw) != raw_len or not d.eof or d.unconsumed_tail or d.unused_data:
        raise FormatError(f"the block at offset {offset} has the wrong length")
    return raw


def block_records(buf: bytes, pos: int, ref: BlockRef,
                  fmt: int = FORMAT) -> list[tuple[int, int, int, bytes]]:
    """The records of the block whose header is at buf[pos:] (checked by check_block), of a
    segment of format `fmt`. Raises FormatError."""
    comp = buf[pos + BLOCK_HEAD_LEN:pos + BLOCK_HEAD_LEN + ref.comp_len]
    raw = inflate(comp, ref.raw_len, ref.offset)
    recs = decode_block(raw, ref.min_ts, fmt)
    if len(recs) != ref.nrec:
        raise FormatError(f"the block at offset {ref.offset} has the wrong number of records")
    return recs


# ---------------------------------------------------------------------------- footer
def build_footer(meta: dict[str, Any], body_sha256: bytes, chain: bytes) -> bytes:
    payload = zlib.compress(json.dumps(meta, separators=(",", ":"), ensure_ascii=False,
                                       default=str).encode("utf-8"), 6)
    return payload + TRAILER.pack(body_sha256, chain, len(payload), zlib.crc32(payload),
                                  FOOT_MAGIC)


def _footer_text(read_at: Callable[[int, int], bytes], size: int,
                 header_len: int) -> Optional[tuple[int, bytes, bytes, bytes]]:
    """(where the body ends, its SHA-256, the chain value, the footer's JSON) of a segment
    of `size` bytes; None as read_footer()."""
    if size < header_len + TRAILER.size:
        return None
    tail = read_at(size - TRAILER.size, TRAILER.size)
    if len(tail) != TRAILER.size:
        return None
    body_sha, chain, flen, crc, magic = TRAILER.unpack(tail)
    if magic != FOOT_MAGIC or flen > FOOTER_MAX:
        return None
    body_end = size - TRAILER.size - flen
    if body_end < header_len:
        return None
    payload = read_at(body_end, flen)
    if len(payload) != flen or zlib.crc32(payload) != crc:
        return None
    try:
        d = zlib.decompressobj()
        text = d.decompress(payload, FOOTER_RAW_MAX + 1)
    except zlib.error:
        return None
    if len(text) > FOOTER_RAW_MAX or not d.eof:
        return None
    if text.count(b"{") + text.count(b"[") > FOOTER_CONTAINERS_MAX:
        return None   # (tiny objects by the million: no footer a writer makes)
    return body_end, body_sha, chain, text


def _footer_meta(text: bytes) -> Optional[dict[str, Any]]:
    try:
        meta = json.loads(text.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return meta if isinstance(meta, dict) else None


def read_footer(read_at: Callable[[int, int], bytes], size: int,
                header_len: int) -> Optional[Footer]:
    """The footer of a segment of `size` bytes (read_at(offset, n) reads from it), None
    when it has none (still written, or cut off) or it is damaged."""
    got = _footer_text(read_at, size, header_len)
    meta = _footer_meta(got[3]) if got is not None else None
    if got is None or meta is None:
        return None
    return Footer(*got[:3], meta)


# where a footer's block index begins and ends in its JSON as build_footer() writes it (no
# text in it can hold either: a quote inside a JSON text has a backslash before it)
_INDEX_FROM = b',"blocks":[['
_INDEX_TO = b']],"'


def _split(text: bytes) -> Optional[tuple[bytes, bytes]]:
    """(a footer's JSON without its block index, the block index's); None when it is not
    laid out as build_footer() does, or has no block."""
    a = text.find(_INDEX_FROM)
    b = text.find(_INDEX_TO, a) if a >= 0 else -1
    if b < 0:
        return None
    return text[:a] + text[b + 2:], text[a + len(_INDEX_FROM) - 2:b + 2]


def split_footer(read_at: Callable[[int, int], bytes], size: int, header_len: int
                 ) -> Optional[tuple[Footer, Optional[BlockEnds]]]:
    """read_footer() without its block index, which is nearly all of a slow line's footer
    and takes a hundred times as long to read as the rest: (the footer, its meta without
    "blocks"; how many blocks it lists, the first and the last of them). (footer, None):
    the footer whole, "blocks" in its meta (one laid out otherwise, or without a block)."""
    got = _footer_text(read_at, size, header_len)
    if got is None:
        return None
    parts = _split(got[3])
    if parts is not None:
        meta, index = _footer_meta(parts[0]), parts[1]
        try:
            ends = footer_blocks({"blocks": [json.loads(index[1:index.index(b"]") + 1]),
                                             json.loads(index[index.rindex(b"["):-1])]})
        except (ValueError, RecursionError, FormatError):
            meta = None
        if meta is not None:
            return Footer(*got[:3], meta), BlockEnds(index.count(b"[") - 1, *ends)
    meta = _footer_meta(got[3])
    return (Footer(*got[:3], meta), None) if meta is not None else None


def read_index(read_at: Callable[[int, int], bytes], size: int, header_len: int) -> BlockIndex:
    """The block index of a closed segment's footer (which split_footer() left out). Raises
    FormatError when there is none."""
    bad = FormatError("the footer's block index is damaged")
    got = _footer_text(read_at, size, header_len)
    if got is None:
        raise FormatError("the footer is damaged")
    parts = _split(got[3])
    if parts is None:
        meta = _footer_meta(got[3])
        if meta is None:
            raise bad
        return BlockIndex.of(footer_blocks(meta))
    # (as one flat list of numbers: no list object per block)
    n = len(BlockRef._fields)
    try:
        flat = json.loads(b"[" + parts[1].replace(b"[", b"").replace(b"]", b"") + b"]")
        if len(flat) != n * (parts[1].count(b"[") - 1) or set(map(type, flat)) != {int}:
            raise bad
        cols = [array.array("q", flat[i::n]) for i in range(n)]
    except (ValueError, OverflowError):
        raise bad from None
    offsets, comps, raws, firsts, nrecs = cols[0], cols[1], cols[2], cols[6], cols[7]
    if min(map(min, (offsets, comps, raws, firsts, nrecs))) < 0 or \
            max(max(comps), max(raws)) > RAW_MAX or max(firsts) >= NO_MAX:
        raise bad
    return BlockIndex(cols)


def meta_int(meta: Any, key: str, default: Optional[int] = None) -> Optional[int]:
    """meta[key] when it is a whole number within a signed 64-bit range (not a bool), else
    `default`: what a footer, a manifest or a record says is read with it, so a crafted
    value is damage, not a crash."""
    v = meta.get(key) if isinstance(meta, dict) else None
    if isinstance(v, int) and not isinstance(v, bool) and -I64 <= v < I64:
        return v
    return default


def _whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and -I64 <= v < I64


def footer_blocks(meta: dict[str, Any]) -> list[BlockRef]:
    """The block index a footer holds. Raises FormatError when it is not one."""
    raw = meta.get("blocks", [])
    if not isinstance(raw, list):
        raise FormatError("the footer's block index is damaged")
    out = []
    for b in raw:
        if not isinstance(b, list) or len(b) != len(BlockRef._fields) or not all(
                _whole(v) for v in b):
            raise FormatError("the footer's block index is damaged")
        ref = BlockRef(*b)
        if ref.offset < 0 or not 0 <= ref.comp_len <= RAW_MAX or not 0 <= ref.raw_len <= RAW_MAX \
                or not 0 <= ref.first_no < NO_MAX or ref.nrec < 0:
            raise FormatError("the footer's block index is damaged")
        out.append(ref)
    return out


# ---------------------------------------------------------------------------- sessions
# A segment's session index (the footer's "sx"): for every session with a SESSION_OPEN or
# SESSION_CLOSE record in the segment, by session id, the record numbers of both (-1: not
# in this segment). Three lists of whole numbers, small and alike, so that they compress to
# a few bytes a session:
#   "sid"    the first session id, then the step to each next one (> 0)
#   "o"      the open record's number - the segment's first_no, as the step from the last
#            such value (0 at first); null: opened before this segment
#   "c"      the close record's number - the open record's (opened here), else - first_no;
#            null: not closed in this segment
SX_MAX = 1 << 24      # sessions in one segment's index at most (a writer rolls far below)


class SessionIndex(NamedTuple):
    """A segment's sessions, sorted by id: sids, open / close record numbers (-1: none)."""
    sids: Any       # array("q") each
    opens: Any
    closes: Any

    def find(self, sid: int) -> Optional[tuple[int, int]]:
        i = bisect.bisect_left(self.sids, sid)
        if i < len(self.sids) and self.sids[i] == sid:
            return self.opens[i], self.closes[i]
        return None


def session_index(entries: dict[int, list[int]]) -> SessionIndex:
    """A SessionIndex of {sid: [open_no, close_no]} (-1: none)."""
    sids, opens, closes = array.array("q"), array.array("q"), array.array("q")
    for sid in sorted(entries):
        o, c = entries[sid]
        sids.append(sid)
        opens.append(o)
        closes.append(c)
    return SessionIndex(sids, opens, closes)


def encode_session_index(ix: SessionIndex, first_no: int) -> dict[str, list[Any]]:
    """The footer's "sx" of a segment whose first record is number first_no."""
    sid_out: list[Any] = []
    o_out: list[Any] = []
    c_out: list[Any] = []
    last_sid, last_o = 0, 0
    for sid, o, c in zip(ix.sids, ix.opens, ix.closes, strict=True):
        sid_out.append(sid - last_sid)
        last_sid = sid
        if o >= 0:
            rel = o - first_no
            o_out.append(rel - last_o)
            last_o = rel
            c_out.append(c - o if c >= 0 else None)
        else:
            o_out.append(None)
            c_out.append(c - first_no if c >= 0 else None)
    return {"sid": sid_out, "o": o_out, "c": c_out}


def decode_session_index(sx: Any, first_no: int, next_no: int) -> SessionIndex:
    """The footer's "sx" read back (record numbers within first_no .. next_no - 1). Raises
    FormatError when it is not one."""
    bad = FormatError("the footer's session index is damaged")
    if not isinstance(sx, dict):
        raise bad
    sid_in, o_in, c_in = sx.get("sid"), sx.get("o"), sx.get("c")
    if not (isinstance(sid_in, list) and isinstance(o_in, list) and isinstance(c_in, list)
            and len(sid_in) == len(o_in) == len(c_in) <= SX_MAX):
        raise bad
    # (a page of sessions reads every segment's index: in passes C does, not a loop)
    if not sid_in:
        return SessionIndex(array.array("q"), array.array("q"), array.array("q"))
    try:   # (an array takes whole numbers only: text, a float or a list raises)
        deltas = array.array("q", sid_in)
        o_d = array.array("q", [0 if v is None else v for v in o_in])
        array.array("q", [0 if v is None else v for v in c_in])
        if min(deltas) <= 0:
            raise bad
        sids = array.array("q", itertools.accumulate(deltas))
        opens = array.array("q", [-1 if v is None else first_no + a for a, v in
                                  zip(itertools.accumulate(o_d), o_in, strict=True)])
        closes = array.array("q", [-1 if v is None else (o + v if o >= 0 else first_no + v)
                                   for o, v in zip(opens, c_in, strict=True)])
    except (TypeError, OverflowError):
        raise bad from None
    if sids[-1] >= 1 << 32:
        raise bad
    for nos, given in ((opens, o_in), (closes, c_in)):
        kept = [n for n, v in zip(nos, given, strict=True) if v is not None]
        if kept and (min(kept) < first_no or max(kept) >= next_no):
            raise bad
    if min(map(max, opens, closes)) < 0:   # (neither its open nor its close)
        raise bad
    return SessionIndex(sids, opens, closes)


def footer_sessions(meta: dict[str, Any]) -> Optional[SessionIndex]:
    """A footer's session index ("sx"; a footer an earlier build wrote has the sessions
    whole in "sessions"); None when it is damaged (a reader then reads the segment's
    records for it)."""
    first, nxt = meta_int(meta, "first_no"), meta_int(meta, "next_no")
    try:
        if "sx" in meta:
            if first is None or nxt is None:
                return None
            return decode_session_index(meta["sx"], first, nxt)
    except FormatError:
        return None
    entries: dict[int, list[int]] = {}
    old = meta.get("sessions") or []
    if not isinstance(old, list):
        return None
    for e in old:
        sid = meta_int(e, "sid")
        if sid is None or not 0 < sid < 1 << 32:
            return None
        o, c = meta_int(e.get("open"), "no"), meta_int(e.get("close"), "no")
        entries[sid] = [o if o is not None else -1, c if c is not None else -1]
    return session_index(entries)


def file_reader(fh) -> Callable[[int, int], bytes]:
    def read_at(offset: int, n: int) -> bytes:
        fh.seek(offset)
        return fh.read(n)
    return read_at


# ---------------------------------------------------------------------------- manifest
def read_manifest(folder: str) -> Optional[dict[str, Any]]:
    """manifest.json of a line's folder, None when it is missing or not one."""
    try:
        with open(os.path.join(folder, MANIFEST), "rb") as fh:
            raw = fh.read(1024 * 1024)
    except OSError:
        return None
    return parse_manifest(raw)


def parse_manifest(raw: bytes) -> Optional[dict[str, Any]]:
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(doc, dict):
        return None
    try:
        anchor = bytes.fromhex(str(doc.get("anchor", "")))
    except (TypeError, ValueError):
        return None
    seq = meta_int(doc, "anchor_seq")
    if len(anchor) != 32 or seq is None or not 1 <= seq < 1 << 62:
        return None
    # (what the readers and the store use is of its type: a crafted value is left out)
    doc["anchor_seq"] = seq
    for k in ("key", "label", "kind"):
        if k in doc and not isinstance(doc[k], str):
            doc.pop(k)
    doc["deleted"] = doc.get("deleted") is True
    created = meta_int(doc, "created_ns")
    if created is None:
        doc.pop("created_ns", None)
    else:
        doc["created_ns"] = created
    if "dropped" in doc:
        notes = doc["dropped"]
        doc["dropped"] = [n for n in notes if isinstance(n, dict)] if isinstance(notes, list) \
            else []
    return doc


def write_manifest(folder: str, doc: dict[str, Any]) -> None:
    """Write manifest.json whole (a new file beside it, renamed over it). Raises OSError."""
    path = os.path.join(folder, MANIFEST)
    doc = {**doc, "format": FORMAT, "updated_ns": time.time_ns()}
    tmp = f"{path}.{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write((json.dumps(doc, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        while_busy(os.replace, tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def while_busy(op: Callable[..., Any], *args: Any) -> Any:
    """op(*args); on Windows, while another handle has the file open (PermissionError: a
    sharing violation, a reader that has it open for a moment), tried again for up to
    BUSY_RETRY_S."""
    end = time.monotonic() + BUSY_RETRY_S
    while True:
        try:
            return op(*args)
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= end:
                raise
            time.sleep(0.02)
