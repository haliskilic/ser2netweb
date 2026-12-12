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
             record numbers, counts per type, the sessions opened or closed in it, those
             still open at its end, the next session id; then the trailer: body_sha256 32 |
             chain 32 | footer_len u32 | footer crc32 u32 | magic "S2NF"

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
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import struct
import sys
import time
import zlib
from typing import Any, Callable, NamedTuple, Optional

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
RAW_MAX = 64 * 1024 * 1024      # a block's raw or compressed length past this is damage
FOOTER_MAX = 64 * 1024 * 1024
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


class Footer(NamedTuple):
    body_end: int
    body_sha256: bytes
    chain: bytes
    meta: dict[str, Any]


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


def block_records(buf: bytes, pos: int, ref: BlockRef,
                  fmt: int = FORMAT) -> list[tuple[int, int, int, bytes]]:
    """The records of the block whose header is at buf[pos:] (checked by check_block), of a
    segment of format `fmt`. Raises FormatError."""
    comp = buf[pos + BLOCK_HEAD_LEN:pos + BLOCK_HEAD_LEN + ref.comp_len]
    try:
        raw = zlib.decompress(comp)
    except zlib.error as e:
        raise FormatError(f"the block at offset {ref.offset} does not decompress: {e}") from None
    if len(raw) != ref.raw_len:
        raise FormatError(f"the block at offset {ref.offset} has the wrong length")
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


def read_footer(read_at: Callable[[int, int], bytes], size: int,
                header_len: int) -> Optional[Footer]:
    """The footer of a segment of `size` bytes (read_at(offset, n) reads from it), None
    when it has none (still written, or cut off) or it is damaged."""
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
        meta = json.loads(zlib.decompress(payload).decode("utf-8"))
    except (zlib.error, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    return Footer(body_end, body_sha, chain, meta)


def footer_blocks(meta: dict[str, Any]) -> list[BlockRef]:
    """The block index a footer holds. Raises FormatError when it is not one."""
    try:
        return [BlockRef(*(int(v) for v in b)) for b in meta.get("blocks", ())]
    except (TypeError, ValueError):
        raise FormatError("the footer's block index is damaged") from None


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
        seq = int(doc.get("anchor_seq", 0))
    except (TypeError, ValueError):
        return None
    if len(anchor) != 32 or seq < 1:
        return None
    doc["anchor_seq"] = seq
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
