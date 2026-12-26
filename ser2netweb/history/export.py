"""A line's traffic history as a file: the downloads of the History tab and the REST API,
`ser2netweb history export`, and the archive destinations' uploads.

    FORMATS                       name -> ExportFormat (extension, media type, the line
                                  kinds it fits, whether it holds the traffic itself)
    iter_export(reader, fmt, start, end, filters, gzip=False, **opts) -> Iterator[bytes]
                                  the file, piece by piece (raises ValueError /
                                  FormatUnavailable / storage.LowSpace before the first
                                  piece; ExportError on the way when the history can't
                                  be read on, or the export is cancelled: the file is then
                                  incomplete and must not be taken as whole)
    filename(label, fmt, start, end, gzip)   a file name for it
    media_type(fmt, gzip)         its Content-Type

The formats:

    text           the trace format with ms, the UTC offset, the session and its address:
                   2026-12-12 19:52:07.123+03:00 #3 10.0.0.5:51234 net>ser [8] 01 03 ...
                   (sessions, line events and gaps on lines of their own; Modbus decoded
                   after " | " with modbus=True)
    csv            one row per event: UTC time, epoch ns, record no, type, session, its kind,
                   user and address, direction, length, CAN id (as candump writes it) and
                   flags, hex, text, info. UTF-8 with a BOM (a spreadsheet then reads it as
                   UTF-8); a text cell that begins with = + - @ TAB or CR gets a ' in front, also
                   after a ";" in it, where some spreadsheets split the line (none runs it
                   as a formula: the hex column has the bytes)
    jsonl          one JSON object per event, every field (scripts, SIEM)
    pcapng         Wireshark: one interface for the line, a packet per data record with its
                   direction (EPB flags) and ns time stamp; the session, its address and
                   the line's events in packet comments. A CAN bus as
                   LINKTYPE_CAN_SOCKETCAN, a mapping's bytes as LINKTYPE_USER0 (raw payload)
    candump, asc, trc, blf
                   a CAN bus's frames in the formats of can/formats (sessions, line events
                   and gaps as comments where the format has them: not BLF); BLF needs
                   python-can
    raw            the segments and manifest.json as stored (.zip, reader.write_archive):
                   `ser2netweb history verify` checks it offline, `history export` converts it
    sessions-csv, sessions-json
                   the session list only (no traffic: a viewer may download it), made in
                   one pass (iter_sessions: the sessions a segment ends after it, those
                   still open last)

opts: key / label (the line; default: what its manifest.json says), encoding (the text of a
mapping's bytes: its console_encoding), modbus (decode Modbus in text, csv and jsonl),
content ("hex" | "text" | "both": a text line's bytes), utc (times in UTC instead of this
computer's local time), head (raw: the line's chain head for the archive's manifest), node
(this node's name for the headers), now_ns (the export's time in the headers; default now),
cancel (a threading.Event: once set, the export ends at the next block with ExportError),
tmp_dir (where a BLF file is made before it is sent: the data folder, kept above
storage.floor(); default the system's temporary folder). A BLF file is made whole first
(python-can writes its header last): at most BLF_RECORDS_MAX records of the range.

filters: what reader.iter_events() takes (session, direction, types, text, hex, can_id,
can_mask); a raw archive takes whole segments of the time range and no filter. Every
exporter reads the history as it goes (blocking file I/O: iterate it off the event loop)
and keeps little in memory, whatever the range: Modbus is decoded as a stream, at most
NOTES_PER_PACKET comments wait for a packet, the session lists hold only the sessions
open at a time. Text that could start a line or turn it around (C0 and C1 controls,
U+2028 / U+2029, bidi controls) is written as \\uXXXX in text and JSON lines, as a
symbol in a mapping's text.

Standard library only (python-can for BLF, imported only then).
"""
from __future__ import annotations

import contextlib
import csv
import datetime
import io
import json
import os
import queue
import re
import struct
import tempfile
import threading
import time
import zlib
from typing import IO, Any, Callable, Iterable, Iterator, NamedTuple, Optional, cast

from ..i18n import _
from . import records as R
from .modbus import ModbusDecoder
from .records import Event

CHUNK = 64 * 1024
LINKTYPE_USER0 = 147
NOTES_PER_PACKET = 16
_FILTER_KEYS = frozenset({"session", "direction", "types", "text", "hex", "can_id",
                          "can_mask"})
_LINE_KINDS = frozenset({"mapping", "can"})
_CAN_ONLY = frozenset({"can"})


class ExportFormat(NamedTuple):
    name: str
    title: str
    extension: str
    media_type: str
    lines: frozenset      # the line kinds it fits ("mapping", "can")
    content: bool         # it holds the traffic (bytes, frames): operators and admins
    needs: str = ""       # an optional package it needs ("" none)


FORMATS: dict[str, ExportFormat] = {f.name: f for f in (
    ExportFormat("text", "Text (trace format)", ".log", "text/plain; charset=utf-8",
                 _LINE_KINDS, True),
    ExportFormat("csv", "CSV", ".csv", "text/csv; charset=utf-8", _LINE_KINDS, True),
    ExportFormat("jsonl", "JSON Lines", ".jsonl", "application/x-ndjson", _LINE_KINDS, True),
    ExportFormat("pcapng", "pcapng (Wireshark)", ".pcapng", "application/x-pcapng",
                 _LINE_KINDS, True),
    ExportFormat("candump", "candump log (can-utils)", ".log", "text/plain; charset=utf-8",
                 _CAN_ONLY, True),
    ExportFormat("asc", "Vector ASC", ".asc", "text/plain; charset=utf-8", _CAN_ONLY, True),
    ExportFormat("trc", "PEAK TRC 2.1", ".trc", "text/plain; charset=utf-8", _CAN_ONLY, True),
    ExportFormat("blf", "Vector BLF", ".blf", "application/octet-stream", _CAN_ONLY, True,
                 "python-can"),
    ExportFormat("raw", "Raw archive (.zip)", ".zip", "application/zip", _LINE_KINDS, True),
    ExportFormat("sessions-csv", "Sessions (CSV)", ".csv", "text/csv; charset=utf-8",
                 _LINE_KINDS, False),
    ExportFormat("sessions-json", "Sessions (JSON)", ".json", "application/json",
                 _LINE_KINDS, False),
)}
CONTENT_MODES = ("hex", "text", "both")


class ExportError(RuntimeError):
    """The history could not be read on in the middle of an export (a block that can't be
    read or a segment gone meanwhile, a raw archive's segment that can't be read): what was
    made so far is incomplete. Raised from the iterator, never swallowed: a download then
    breaks off (the client sees an incomplete answer), an upload fails."""


class FormatUnavailable(RuntimeError):
    """A format whose optional package is missing (the text says what to install)."""


def line_kind(key: str) -> str:
    """"mapping" (m-<id>) or "can" (c-<id>) of a line key ("" for anything else)."""
    return {"m-": "mapping", "c-": "can"}.get(str(key)[:2], "")


def formats_for(kind: str, content: bool = True) -> list[ExportFormat]:
    """The formats a line of this kind offers (only those without the traffic when
    `content` is False)."""
    return [f for f in FORMATS.values() if kind in f.lines and (content or not f.content)]


def check(fmt: str, kind: str) -> ExportFormat:
    """The format, if a line of this kind can be exported in it. Raises ValueError, and
    FormatUnavailable when its optional package is missing."""
    info = FORMATS.get(fmt)
    if info is None:
        raise ValueError(f"no export format {fmt!r} (one of {', '.join(FORMATS)})")
    if kind and kind not in info.lines:
        raise ValueError(f"the format {fmt} is for CAN buses only")
    if info.needs == "python-can":
        try:
            import can  # noqa: F401
        except ImportError:
            raise FormatUnavailable(_("BLF files are written through python-can, which is not "
                                      "installed: pip install python-can")) from None
    return info


def media_type(fmt: str, gzip: bool = False) -> str:
    return "application/gzip" if gzip else FORMATS[fmt].media_type


_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def filename(label: str, fmt: str, start: Optional[int] = None, end: Optional[int] = None,
             gzip: bool = False) -> str:
    """"<label>_history[_<start>][_<end>].<ext>[.gz]" (times in UTC, the label made safe)."""
    stem = _UNSAFE.sub("_", label).strip("._") or "line"
    parts = [stem[:64], "sessions" if fmt.startswith("sessions") else "history"]
    for ns in (start, end):
        if ns is not None and TIME_MIN_NS <= ns <= TIME_MAX_NS:
            t = utc_datetime(ns // 1_000_000_000)
            parts.append(f"{t.year:04d}{t.month:02d}{t.day:02d}-{t.hour:02d}{t.minute:02d}"
                         f"{t.second:02d}")
    return "_".join(parts) + FORMATS[fmt].extension + (".gz" if gzip else "")


# ---------------------------------------------------------------------------- text helpers
# What can start a line or turn text around where a text line, a log reader or a
# spreadsheet shows it: C0 and C1 controls, DEL, U+2028 / U+2029 (line / paragraph
# separators) and the bidi embeddings, overrides and isolates
_UNSAFE_CHARS = [*range(32), 0x7F, *range(0x80, 0xA0), 0x2028, 0x2029,
                 *range(0x202A, 0x202F), *range(0x2066, 0x206A)]
_TEXT_TABLE = {**{c: "·" for c in _UNSAFE_CHARS}, 0x0D: "␍", 0x0A: "␊", 0x09: "␉"}
# ... in a text line or a JSON line of an export: as \uXXXX (readable, and nothing breaks)
_LINE_TABLE = {c: f"\\u{c:04x}" for c in _UNSAFE_CHARS}


def text_of(data: bytes, encoding: str = "utf-8") -> str:
    """Bytes as text in `encoding` (bytes it does not have as U+FFFD), control characters
    as visible symbols (␍ ␊ ␉, the others ·, also the C1 controls, the line separators
    and the bidi controls): one line, safe to show."""
    try:
        s = data.decode(encoding, "replace")
    except LookupError:
        s = data.decode("utf-8", "replace")
    return s.translate(_TEXT_TABLE)


def safe_line(text: str) -> str:
    """A line of a text or JSON Lines export with nothing in it that starts another line or
    turns the text around (as \\uXXXX)."""
    return text.translate(_LINE_TABLE)


# a cell a spreadsheet would run as a formula: = + - @ (also full width), TAB, CR, also
# after blanks and zero-width characters (an importer that trims them)
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\uff1d", "\uff0b", "\uff0d", "\uff20")
_ZERO_WIDTH = "\u200b\u200c\u200d\u2060\ufeff\u180e"


# ... and where a spreadsheet splits the line at ";" (the list separator of Turkish or
# German regional settings), also within a cell: then a cell begins after each one (a
# quotation mark there would only begin a quoted cell)
_FORMULA_INNER = re.compile("(;)(?=[\\s\"" + _ZERO_WIDTH + "]*["
                            + re.escape("".join(_FORMULA_START)) + "])")


def csv_cell(value: Any) -> Any:
    """A CSV cell that no spreadsheet runs as a formula: text that begins with = + - @,
    TAB or CR, also after blanks or zero-width characters, gets a ' in front, also after a
    ";" in it (the hex column keeps the bytes exactly); controls and line separators as in
    safe_line."""
    if not isinstance(value, str):
        return value
    value = _FORMULA_INNER.sub(r"\1'", safe_line(value))
    bare = value.lstrip()
    while bare and bare[0] in _ZERO_WIDTH:
        bare = bare[1:].lstrip()
    return "'" + value if bare.startswith(_FORMULA_START) else value


_EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def utc_datetime(sec: int) -> datetime.datetime:
    """A time (s since 1970) as a UTC datetime, for every year 1 to 9999 on every system
    (fromtimestamp / gmtime refuse times before 1970 or after 3000 on Windows)."""
    return _EPOCH + datetime.timedelta(seconds=sec)


def _ymd_hms(t: datetime.datetime, sep: str) -> str:
    return (f"{t.year:04d}-{t.month:02d}-{t.day:02d}{sep}{t.hour:02d}:{t.minute:02d}:"
            f"{t.second:02d}")


def time_text(ns: int, utc: bool = False) -> str:
    """"2026-12-12 19:52:07.123+03:00" (this computer's local time with its offset then),
    or "2026-12-12 16:52:07.123Z" (also for a time the system can't put in local time)."""
    sec, rem = divmod(int(ns), 1_000_000_000)
    ms = rem // 1_000_000
    if not utc:
        try:
            t = datetime.datetime.fromtimestamp(sec).astimezone()
        except (OverflowError, OSError, ValueError):
            pass
        else:
            off = t.strftime("%z") or "+0000"
            return f"{_ymd_hms(t, ' ')}.{ms:03d}{off[:3]}:{off[3:5]}"
    return f"{_ymd_hms(utc_datetime(sec), ' ')}.{ms:03d}Z"


def iso_utc(ns: Optional[int]) -> str:
    """RFC 3339 in UTC with ns: "2026-12-12T16:52:07.123456789Z" ("" for None)."""
    if ns is None:
        return ""
    sec, rem = divmod(int(ns), 1_000_000_000)
    return f"{_ymd_hms(utc_datetime(sec), 'T')}.{rem:09d}Z"


# the times a REST call or the command line may name: the years 1..9999 (ns since 1970)
TIME_MIN_NS = -62135596800 * 1_000_000_000
TIME_MAX_NS = 253402300799 * 1_000_000_000 + 999_999_999
_RFC3339 = re.compile(r"(\d{4})-(\d\d)-(\d\d)[Tt ](\d\d):(\d\d)(?::(\d\d)(?:[.,](\d{1,9}))?)?"
                      r"\s*(Z|z|[+-]\d\d:?\d\d)?")


def parse_time(text: Any) -> Optional[int]:
    """A time as the REST API and the command line take it: RFC 3339
    ("2026-12-12T19:52:07.123+03:00", "...Z"; without an offset this computer's local
    time; seconds and their fraction may be left out) or epoch ns (digits). None for
    "" / None. Raises ValueError for anything else."""
    if text is None:
        return None
    t = str(text).strip()
    if not t:
        return None
    if t.lstrip("-").isdigit():
        if len(t) > 22 or not TIME_MIN_NS <= int(t) <= TIME_MAX_NS:
            raise ValueError(f"not a time of the years 1 to 9999: {t!r}")
        return int(t)
    m = _RFC3339.fullmatch(t)
    if m is None:
        raise ValueError(f"not a time (RFC 3339 or epoch ns): {t!r}")
    year, mon, day, hh, mm = (int(m.group(i)) for i in range(1, 6))
    ss = int(m.group(6) or 0)
    frac = (m.group(7) or "").ljust(9, "0")
    zone = m.group(8)
    try:
        if zone is None:
            dt = datetime.datetime(year, mon, day, hh, mm, ss).astimezone()
        elif zone in ("Z", "z"):
            dt = datetime.datetime(year, mon, day, hh, mm, ss, tzinfo=datetime.timezone.utc)
        else:
            sign = -1 if zone[0] == "-" else 1
            digits = zone[1:].replace(":", "")
            off = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
            dt = datetime.datetime(year, mon, day, hh, mm, ss,
                                   tzinfo=datetime.timezone(sign * off))
    except (ValueError, OverflowError, OSError) as e:   # (OSError: Windows, local time before 1970)
        raise ValueError(f"not a time: {t!r} ({e})") from None
    delta = dt - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    ns = (delta.days * 86400 + delta.seconds) * 1_000_000_000 + int(frac)
    if not TIME_MIN_NS <= ns <= TIME_MAX_NS:
        raise ValueError(f"not a time of the years 1 to 9999: {t!r}")
    return ns


def _value(v: Any) -> str:
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False) if (not v or re.search(r"[\s=\"]", v)) else v
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (int, float)) or v is None:
        return json.dumps(v)
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


# a JSON record's attributes that are the engine's own book-keeping, not the event's:
# the steady clock's time (JSON Lines keeps every field)
ENGINE_ATTRS = frozenset({"mono_ns"})


def shown_attrs(attrs: dict[str, Any]) -> dict[str, Any]:
    """A JSON record's attributes without the engine's own (ENGINE_ATTRS)."""
    return {k: v for k, v in attrs.items() if k not in ENGINE_ATTRS}


def attrs_text(attrs: dict[str, Any], skip: Iterable[str] = ()) -> str:
    """A JSON record's attributes as "key=value" words (not the engine's own)."""
    left_out = set(skip) | ENGINE_ATTRS
    return " ".join(f"{k}={_value(v)}" for k, v in attrs.items() if k not in left_out)


def can_text(ev: Event) -> str:
    """A CAN record's frame: "18FF50E5x [8] 1F 40 00 .. FD BRS" (a remote request: the
    length it asks for, "7DF [8] RTR")."""
    from ..can.frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG,
                             CAN_SFF_MASK, F_BRS, F_ESI, F_FD)
    cid = ev.can_id or 0
    ident = (f"{cid & CAN_EFF_MASK:08X}x" if cid & CAN_EFF_FLAG else
             f"{cid & CAN_SFF_MASK:03X}")
    data = ev.data
    flags = ev.can_flags
    extra = [name for bit, name in ((F_FD, "FD"), (F_BRS, "BRS"), (F_ESI, "ESI"))
             if flags & bit]
    if cid & CAN_RTR_FLAG:
        extra.append("RTR")
    if cid & CAN_ERR_FLAG:
        extra.append("ERR")
    out = f"{ident} [{ev.can_len}]" + (f" {data.hex(' ').upper()}" if data else "")
    return out + ("".join(f" {x}" for x in extra))


SESSIONS_KNOWN = 256    # sessions an export keeps looked up

# ---------------------------------------------------------------------------- the line
class _Line:
    """What every exporter knows of the line and its sessions."""

    def __init__(self, reader: Any, key: Optional[str], label: Optional[str],
                 opts: dict[str, Any]) -> None:
        man = reader.manifest() or {}
        self.reader = reader
        self.key = key or str(man.get("key") or "")
        self.label = label or str(man.get("label") or self.key or "line")
        self.kind = line_kind(self.key) or ("can" if man.get("kind") == "can" else "mapping")
        self.encoding = str(opts.get("encoding") or "utf-8")
        self.modbus = bool(opts.get("modbus")) and self.kind == "mapping"
        self.content = opts.get("content") if opts.get("content") in CONTENT_MODES else "hex"
        self.utc = bool(opts.get("utc"))
        self.node = str(opts.get("node") or "")
        self.now_ns = int(opts.get("now_ns") or time.time_ns())
        self.cancel: Optional[threading.Event] = opts.get("cancel")
        self.tmp_dir: Optional[str] = opts.get("tmp_dir")
        # the sessions looked up (reader.session: its index), a few hundred at most; one
        # not known is looked up again after a second (it may have begun since)
        self._known: dict[int, tuple[float, dict[str, Any]]] = {}
        self._infos: Optional[tuple[float, Any]] = None   # (when, reader.segments())

    def session(self, sid: int) -> dict[str, Any]:
        if sid == 0:
            return {}
        now = time.monotonic()
        hit = self._known.get(sid)
        if hit is not None and (hit[1] or now - hit[0] < 1.0):
            return hit[1]
        if len(self._known) >= SESSIONS_KNOWN:
            self._known.clear()
        if self._infos is None or now - self._infos[0] > 1.0:   # (the folder listed once
            self._infos = (now, self.reader.segments())         # a second, not per session)
        s = self.reader.session(sid, self._infos[1]) or {}
        self._known[sid] = (now, s)
        return s

    def who(self, sid: int) -> str:
        """"#3 10.0.0.5:51234" ("#0 -" for the device side, "#7 ?" for one not kept)."""
        if sid == 0:
            return "#0 -"
        s = self.session(sid)
        if not s:
            return f"#{sid} ?"
        return f"#{sid} {s.get('peer') or s.get('kind') or '-'}"

    def header(self, start: Optional[int], end: Optional[int]) -> list[str]:
        span = " – ".join(time_text(t, self.utc) if t is not None else "…"
                          for t in (start, end))
        lines = [f"ser2netweb traffic history: {self.label} ({self.key})"
                 + (f" on {self.node}" if self.node else ""),
                 f"range: {span}; exported {time_text(self.now_ns, self.utc)}",
                 "times: " + ("UTC" if self.utc else "this computer's local time with "
                              "its UTC offset")]
        return [safe_line(h) for h in lines]

    def cancelled(self) -> None:
        """Raise ExportError when whoever reads the file went away (opts["cancel"] set)."""
        if self.cancel is not None and self.cancel.is_set():
            raise ExportError(f"the export of {self.key} was cancelled")


_ALL_TYPES = [name for name in R.NAMES.values() if name != "meta"]


def damage_of(ev: Event) -> Optional[str]:
    """Why the reader could not read the block an event stands for, when it is one of the
    reader's own (HistoryReader._events_of: a GAP "damaged", or "dropped" when the limit
    dropped its segment while it was read, with the segment and the error), else None."""
    if ev.type != R.GAP or ev.sid != 0:
        return None
    a = ev.attrs
    if a.get("why") in ("damaged", "dropped") and "seq" in a and "error" in a:
        return f"segment {a['seq']}: {a['error']}" + (" (dropped by the limit meanwhile)"
                                                     if a.get("why") == "dropped" else "")
    return None


def _unread_segments(reader: Any) -> list[tuple[Any, Any, dict[int, str]]]:
    """Where whole segments are missing or can't be opened: (the segment read before them,
    the one after them (None: none), {number: why}). The segments beside them are whole, so
    nothing else would say that their records are not in a file. (None for an archive
    destination's part of a line: that reader says itself what it can't read, or one damaged
    segment would hold up the line for good.)"""
    from .reader import HistoryReader
    if not isinstance(reader, HistoryReader):
        return []
    man = reader.manifest() or {}
    with reader._lock:
        known = reader._infos
    infos = reader.segments()
    failed = [i.seq for i in infos if i.problem and known.get(i.seq) is i]
    if failed:   # (a kept reader's, from an earlier listing: read again, from the start)
        with reader._lock:
            for seq in failed:
                reader._infos.pop(seq, None)
        infos = reader.segments()
    out: list[tuple[Any, Any, dict[int, str]]] = []

    def add(prev: Any, after: Any, bad: dict[int, str]) -> None:
        kept_from = int((reader.manifest() or {}).get("anchor_seq") or 0) if bad else 0
        bad = {seq: why for seq, why in bad.items()
               if seq >= kept_from}   # (else dropped by the limit since it was listed)
        if bad:
            out.append((prev, after, bad))

    prev: Any = None
    bad: dict[int, str] = {}
    expected = int(man["anchor_seq"]) if "anchor_seq" in man else None
    for n, info in enumerate(infos):
        if expected is not None and info.seq > expected:
            bad[expected] = "it is missing"
        expected = info.seq + 1
        if info.problem:
            if n == len(infos) - 1 and not info.blocks:   # (perhaps begun only just now)
                try:
                    reader._src.open(info.name).close()
                except OSError as e:
                    bad[info.seq] = str(e)
            else:
                bad[info.seq] = info.problem
        elif not info.blocks and n < len(infos) - 1:   # (its header alone is left)
            bad[info.seq] = "it is cut short"
        elif info.blocks:
            add(prev, info, bad)
            prev, bad = info, {}
    add(prev, None, bad)
    return out


def _check_segments(reader: Any, key: str, start: Optional[int], end: Optional[int],
                    nos: Optional[tuple[int, int]] = None) -> None:
    """Raise ExportError when a whole segment can't be read (_unread_segments) and records of
    [start, end] (and of the record numbers `nos`) may be in it."""
    for prev, after, bad in _unread_segments(reader):
        first_no = prev.blocks[-1].last_no + 1 if prev is not None else 1
        last_no = after.blocks[0].first_no - 1 if after is not None else 1 << 63
        times = [t for t in (prev.max_ts if prev is not None else None,
                             after.min_ts if after is not None else None) if t is not None]
        if first_no > last_no or (
                nos is not None and (last_no < nos[0] or first_no > nos[1])) or (
                end is not None and prev is not None and min(times) > end) or (
                start is not None and after is not None and max(times) < start):
            continue
        seq, why = min(bad.items())
        raise ExportError(f"the history of {key} can't be read (segment {seq}: {why}): the "
                          "file would be incomplete; `ser2netweb history verify` checks the "
                          "line")


def _lost_sessions(reader: Any, start: Optional[int], end: Optional[int]
                   ) -> tuple[Optional[tuple[int, int, str]], set[int], set[int]]:
    """The sessions that began or may have ended in a segment that can't be read, also one
    of another time than [start, end]: (the id, the segment, why) of one that was open at
    some time in the range (None: none), the ids of those that began after it (the reader
    does not know when), and the segments looked at so. The sessions open at the end of the segment before it are
    compared with those the SNAPSHOT after it lists."""
    later: set[int] = set()
    gaps = _unread_segments(reader)
    seen = {seq for _prev, _after, bad in gaps for seq in bad}
    infos = reader.segments() if gaps else []
    for prev, after, bad in gaps:
        if prev is None and after is not None and (not infos or infos[0].seq >= after.seq):
            continue   # (nothing kept before it: its SNAPSHOT has the sessions open then)
        before: set[int] = set()
        if prev is not None:
            before.update(reader._snap_sessions(prev))
            ix = reader._index(prev)
            before.update(sid for sid, no in zip(ix.sids, ix.opens, strict=True) if no >= 0)
            before.difference_update(
                sid for sid, no in zip(ix.sids, ix.closes, strict=True) if no >= 0)
        listed = reader._snap_sessions(after) if after is not None else {}
        for sid in sorted(before.symmetric_difference(listed) if after is not None else before):
            s = reader.session(sid, infos) or {}
            if s.get("close_no" if sid in before else "open_no") is not None:
                continue   # (that record is kept)
            opened, closed = s.get("opened"), s.get("closed")
            if opened is None:
                opened = listed.get(sid, {}).get("ts")
            if end is not None and opened is not None and opened > end:
                later.add(sid)
            elif start is None or closed is None or closed >= start:
                return (sid, *min(bad.items())), later, seen
    return None, later, seen


def _events(line: _Line, start: Optional[int], end: Optional[int],
            filters: dict[str, Any]) -> Iterator[Event]:
    """The events of the range that match the filters, in order. A block the reader can't
    read (damaged, or its segment deleted meanwhile) raises ExportError, also where the
    filters would have left its place out: the file would be incomplete without a word.
    (So the filters are applied here, after the reader, on every record of the range.)
    The scan stops at the next block once opts["cancel"] is set (ExportError)."""
    match = None
    nos: Optional[tuple[int, int]] = None
    if filters:
        match, lo_no, hi_no = line.reader._filter(
            filters.get("session"), filters.get("direction"), filters.get("types"),
            filters.get("text"), filters.get("hex"), filters.get("can_id"),
            filters.get("can_mask"))[:3]
        if (lo_no, hi_no) != (0, 1 << 63):
            # (a session's record range: a block outside it holds none of its records and
            # none of the device side's in its time, damaged or not, so it isn't read)
            nos = (lo_no, hi_no)
    _check_segments(line.reader, line.key, start, end, nos)
    for ev in line.reader.iter_events(start, end, types=_ALL_TYPES, cancel=line.cancel,
                                      blocks=nos):
        why = damage_of(ev)
        if why is not None:
            raise ExportError(f"the history of {line.key} can't be read on ({why}): what was "
                              "written so far is incomplete; `ser2netweb history verify` "
                              "checks the line")
        if match is None:
            if ev.type != R.SNAPSHOT:
                yield ev
        elif match(ev):
            yield ev
    line.cancelled()


def _modbus_of(line: _Line) -> Optional[ModbusDecoder]:
    """A streaming decoder (it keeps no frame: a download of any length holds only the
    pieces and requests waiting)."""
    return ModbusDecoder(tcp=True, keep=False) if line.modbus else None


def _chunks(pieces: Iterable[bytes]) -> Iterator[bytes]:
    """The pieces joined into chunks of about CHUNK bytes."""
    buf: list[bytes] = []
    size = 0
    for p in pieces:
        if not p:
            continue
        buf.append(p)
        size += len(p)
        if size >= CHUNK:
            yield b"".join(buf)
            buf, size = [], 0
    if buf:
        yield b"".join(buf)


def _gzip(pieces: Iterable[bytes]) -> Iterator[bytes]:
    z = zlib.compressobj(6, zlib.DEFLATED, 31)
    for p in pieces:
        out = z.compress(p)
        if out:
            yield out
    yield z.flush()


# ---------------------------------------------------------------------------- text
def _direction_word(ev: Event, kind: str) -> str:
    t = ev.type
    if t == R.TO_DEVICE:
        return "net>ser"
    if t == R.FROM_DEVICE:
        return "ser>net"
    if t == R.PAIR:
        return ev.direction
    if t == R.CAN_RX:
        return "rx"
    if t == R.CAN_TX:
        return "tx" if ev.can_result == "ok" else f"tx[{ev.can_result}]"
    return ""


def event_line(line: _Line, ev: Event, frames: Optional[list[dict[str, Any]]] = None) -> str:
    """One event as a line of the text format (no line end; nothing in it starts another
    line: safe_line)."""
    head = f"{time_text(ev.ts, line.utc)} {line.who(ev.sid)}"
    t = ev.type
    if t in R.DATA_TYPES:
        word = _direction_word(ev, line.kind)
        if t in R.CAN_TYPES:
            body = can_text(ev)
        else:
            data = ev.data
            hexed = data.hex(" ")
            body = (f"[{len(data)}] {hexed}" if line.content == "hex" else
                    f"[{len(data)}] {text_of(data, line.encoding)}" if line.content == "text"
                    else f"[{len(data)}] {hexed} | {text_of(data, line.encoding)}")
        if ev.meta:
            body += " {" + attrs_text(ev.meta) + "}"
        if frames:
            body += " | " + " ; ".join(f["summary"] for f in frames)
        return safe_line(f"{head} {word} {body}")
    a = ev.attrs
    if t == R.SESSION_OPEN:
        out = f"{head} open {attrs_text(a, ('peer',))}"
    elif t == R.SESSION_CLOSE:
        out = f"{head} close {attrs_text(a)}"
    elif t == R.LINE_EVENT:
        out = f"{head} event {a.get('what', '')} {attrs_text(a, ('what',))}"
    elif t == R.GAP:
        counts = ", ".join(f"{a[u]} {u}" for u in ("bytes", "frames", "records")
                           if isinstance(a.get(u), int))
        why = a.get("why", "")
        out = (f"{head} !! not recorded: {counts or 'traffic'}"
               + (f" ({why})" if why else "")
               + (" " + attrs_text(a, ("bytes", "frames", "records", "why"))
                  if set(a) - {"bytes", "frames", "records", "why"} else ""))
    elif t == R.CLOCK:
        step = a.get("step_ns")
        shown = f"{step / 1e9:+.3f} s" if isinstance(step, (int, float)) else "?"
        out = f"{head} clock step {shown} {attrs_text(a, ('step_ns',))}"
    elif t == R.MARK:
        out = f"{head} mark {attrs_text(a)}"
    else:
        out = f"{head} {ev.name} {attrs_text(a)}"
    return safe_line(out.rstrip())


def _text(line: _Line, start, end, filters) -> Iterator[bytes]:
    yield "".join(f"# {h}\n" for h in line.header(start, end)).encode("utf-8")
    dec = _modbus_of(line)
    for ev in _events(line, start, end, filters):
        frames = None
        if dec is not None and ev.is_data:
            frames = [f for _no, f in dec.feed(ev)]
        yield (event_line(line, ev, frames) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------- CSV
CSV_COLUMNS = ("time_utc", "ts_ns", "no", "type", "session", "kind", "user", "address",
               "direction", "length", "can_id", "can_flags", "hex", "text", "info")
BOM = "﻿".encode("utf-8")   # (a spreadsheet opened from the file then reads UTF-8)


def can_id_text(can_id: Optional[int]) -> str:
    """A CAN identifier as the text and candump formats write it ("123", "18FF50E5x"),
    without its flag bits."""
    if can_id is None:
        return ""
    from ..can.frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_SFF_MASK
    if can_id & CAN_EFF_FLAG:
        return f"{can_id & CAN_EFF_MASK:08X}x"
    return f"{can_id & CAN_SFF_MASK:03X}"


def can_flags_text(ev: Event) -> str:
    """A CAN record's flags as words: FD BRS ESI RTR ERR."""
    from ..can.frame import CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD
    cid, flags = ev.can_id or 0, ev.can_flags
    words = [w for bit, w in ((F_FD, "FD"), (F_BRS, "BRS"), (F_ESI, "ESI")) if flags & bit]
    words += [w for bit, w in ((CAN_RTR_FLAG, "RTR"), (CAN_ERR_FLAG, "ERR")) if cid & bit]
    return " ".join(words)


class _CsvRows:
    """Rows into CSV bytes, every text cell through csv_cell."""

    def __init__(self) -> None:
        self._out = io.StringIO()
        self._w = csv.writer(self._out, lineterminator="\r\n")

    def row(self, cells: Iterable[Any]) -> bytes:
        self._w.writerow([csv_cell(c) for c in cells])
        data = self._out.getvalue().encode("utf-8")
        self._out.seek(0)
        self._out.truncate()
        return data


def _csv(line: _Line, start, end, filters) -> Iterator[bytes]:
    rows = _CsvRows()
    yield BOM + rows.row(CSV_COLUMNS)
    dec = _modbus_of(line)
    for ev in _events(line, start, end, filters):
        s = line.session(ev.sid)
        t = ev.type
        if t in R.DATA_TYPES:
            data = ev.data
            info = []
            if t == R.CAN_TX:
                info.append(f"result={ev.can_result}")
            if ev.meta:
                info.append(attrs_text(ev.meta))
            if dec is not None:
                info += [f["summary"] for _no, f in dec.feed(ev)]
            can = t in R.CAN_TYPES   # (a remote request's length: what it asks for)
            yield rows.row((iso_utc(ev.ts), ev.ts, ev.no, ev.name, ev.sid, s.get("kind", ""),
                            s.get("user", ""), s.get("peer", ""), ev.direction,
                            ev.can_len if can else len(data),
                            can_id_text(ev.can_id), can_flags_text(ev) if can else "",
                            data.hex(), "" if can else text_of(data, line.encoding),
                            " ; ".join(info)))
        else:
            yield rows.row((iso_utc(ev.ts), ev.ts, ev.no, ev.name, ev.sid, s.get("kind", ""),
                            s.get("user", ""), s.get("peer", ""), "", "", "", "", "", "",
                            json.dumps(shown_attrs(ev.attrs), ensure_ascii=False,
                                       separators=(",", ":"),
                                       sort_keys=True)))


# ---------------------------------------------------------------------------- JSON Lines
def event_json(line: _Line, ev: Event, frames: Optional[list[dict[str, Any]]] = None,
               content: bool = True) -> dict[str, Any]:
    """An event with every field: Event.to_dict() and its time as text, the session's
    kind, user, address and role, the text of a mapping's bytes, Modbus frames."""
    d = ev.to_dict(content=content)
    d["time"] = iso_utc(ev.ts)
    s = line.session(ev.sid)
    if s:
        d["session"] = {k: s.get(k) for k in ("kind", "user", "peer", "role") if k in s}
    if content and ev.type in R.DATA_TYPES and ev.type not in R.CAN_TYPES:
        d["text"] = text_of(ev.data, line.encoding)
    if frames:
        d["modbus"] = frames
    return d


def json_line(d: Any) -> bytes:
    """One JSON Lines line: compact, UTF-8, with the line separators and controls escaped
    (a reader that splits on them stays in step)."""
    return (safe_line(json.dumps(d, ensure_ascii=False, separators=(",", ":")))
            + "\n").encode("utf-8")


def _jsonl(line: _Line, start, end, filters) -> Iterator[bytes]:
    dec = _modbus_of(line)
    for ev in _events(line, start, end, filters):
        frames = [f for _no, f in dec.feed(ev)] if dec is not None and ev.is_data else None
        yield json_line(event_json(line, ev, frames))


# ---------------------------------------------------------------------------- pcapng
def utf8_cut(text: str, n: int) -> bytes:
    """`text` as UTF-8, at most n bytes, never cut inside a character."""
    data = text.encode("utf-8", "replace")
    if len(data) <= n:
        return data
    return data[:n].decode("utf-8", "ignore").encode("utf-8")


class _Notes:
    """The events between two packets, for the next packet's comments: the first `most`
    kept (a gap takes the place of another event), the others counted."""

    def __init__(self, most: int = NOTES_PER_PACKET) -> None:
        self.most = most
        self.kept: list[str] = []
        self.gaps: list[bool] = []   # which of them say that something is missing
        self.more = 0

    def add(self, text: str, gap: bool = False) -> None:
        if len(self.kept) >= self.most:
            self.more += 1
            if not gap or all(self.gaps):
                return
            last = len(self.gaps) - 1 - self.gaps[::-1].index(False)
            del self.kept[last], self.gaps[last]
        self.kept.append(text)
        self.gaps.append(gap)

    def take(self) -> list[str]:
        out = self.kept + ([f"... {self.more} more events (see a text export)"]
                           if self.more else [])
        self.kept, self.gaps, self.more = [], [], 0
        return out


def _pcapng_bytes(line: _Line, start, end, filters) -> Iterator[bytes]:
    """A mapping's bytes: LINKTYPE_USER0, one interface for the line."""
    from ..can.formats.pcapng import (BYTE_ORDER_MAGIC, EPB, EPB_FLAGS, FLAG_INBOUND,
                                      FLAG_OUTBOUND, IDB, IF_DESCRIPTION, IF_NAME,
                                      IF_TSRESOL, OPT_COMMENT, OPT_END, SHB, SHB_USERAPPL,
                                      _block, _option)
    shb_opts = (_option(OPT_COMMENT, utf8_cut("; ".join(line.header(start, end)), 1024))
                + _option(SHB_USERAPPL, b"ser2netweb") + _option(OPT_END, b""))
    yield _block(SHB, struct.pack("<IHHq", BYTE_ORDER_MAGIC, 1, 0, -1) + shb_opts)
    if_opts = (_option(IF_NAME, utf8_cut(line.label, 255))
               + _option(IF_DESCRIPTION, utf8_cut(f"ser2netweb traffic history of {line.label} "
                                                  f"({line.key}): the serial / network "
                                                  "payload", 1024))
               + _option(IF_TSRESOL, b"\x09") + _option(OPT_END, b""))
    yield _block(IDB, struct.pack("<HHI", LINKTYPE_USER0, 0, 262144) + if_opts)
    notes = _Notes()
    dec = _modbus_of(line)

    def packet(ts: int, data: bytes, flags: int, comments: list[str]) -> bytes:
        opts = _option(EPB_FLAGS, struct.pack("<I", flags)) if flags else b""
        for c in comments:
            opts += _option(OPT_COMMENT, utf8_cut(c, 1024))
        ts = max(0, ts)
        body = struct.pack("<IIIII", 0, ts >> 32, ts & 0xFFFFFFFF, len(data), len(data)) \
            + data + b"\x00" * (-len(data) % 4) + opts + _option(OPT_END, b"")
        return _block(EPB, body)

    last_ts = start or 0
    for ev in _events(line, start, end, filters):
        last_ts = ev.ts
        if not ev.is_data:
            notes.add(event_line(line, ev), ev.type == R.GAP)
            continue
        d = ev.direction
        flags = FLAG_OUTBOUND if d in ("to", "A>B") else FLAG_INBOUND
        s = line.session(ev.sid)
        who = line.who(ev.sid) + (f" {s['user']}" if s.get("user") else "")
        own = f"{who} {_direction_word(ev, line.kind)}"
        if ev.meta:
            own += " {" + attrs_text(ev.meta) + "}"
        comments = [safe_line(own)]   # (the packet's own first: never the one left out)
        if dec is not None:
            comments += [f["summary"] for _no, f in dec.feed(ev)]
        yield packet(ev.ts, ev.data, flags, comments + notes.take())
    rest = notes.take()
    if rest:   # (what came after the last packet: on a packet without data)
        yield packet(last_ts, b"", 0, rest)


def _frame_of(ev: Event) -> Any:
    from ..can.frame import F_TX, Frame
    flags = ev.can_flags | (F_TX if ev.type == R.CAN_TX else 0)
    return Frame(ev.no, ev.ts, 0, ev.can_id or 0, flags, ev.can_len, ev.data,
                 -1 if ev.type == R.CAN_TX else 0)


def _bus_name(line: _Line) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", line.label).strip("_")
    return name[:32] or "can0"


def _can_note(line: _Line, ev: Event) -> Optional[str]:
    """The comment a CAN file gets for an event: a frame a session sent (its session,
    address and user, and the result), the events that are no frame; None for a frame
    from the bus."""
    if ev.type == R.CAN_RX:
        return None
    if ev.type == R.CAN_TX:
        s = line.session(ev.sid)
        return safe_line(f"{line.who(ev.sid)}" + (f" {s['user']}" if s.get("user") else "")
                         + f" tx {ev.can_result}")
    return event_line(line, ev)


# a CAN packet's comments in pcapng: its encoder takes 16 (can/formats/pcapng.py), of
# which 3 may be the file's header, one the packet's own and one the count of those left out
CAN_NOTES = 11


def _can_pcapng(line: _Line, enc: Any, bus: str, start, end, filters) -> Iterator[bytes]:
    """A bus's frames as pcapng. The format has comments on packets only, so what came after
    the last frame (or a range without any) is on a packet without data at the end, as in a
    mapping's file."""
    from ..can.formats.pcapng import EPB, OPT_COMMENT, OPT_END, _block, _option
    notes = _Notes(CAN_NOTES)
    header = line.header(start, end)
    last_ts = start or 0
    yield enc.head()
    for ev in _events(line, start, end, filters):
        last_ts = ev.ts
        note = _can_note(line, ev)
        if ev.type not in R.CAN_TYPES:
            notes.add(note or "", ev.type == R.GAP)
            continue
        for text in ([note] if note is not None else []) + header + notes.take():
            enc.note(text)
        header = []
        yield enc.encode([_frame_of(ev)], bus)
    rest = notes.take()
    if rest:
        ts = max(0, last_ts)
        yield _block(EPB, struct.pack("<IIIII", enc.interfaces[bus], ts >> 32, ts & 0xFFFFFFFF,
                                      0, 0)
                     + b"".join(_option(OPT_COMMENT, utf8_cut(c, 1024)) for c in header + rest)
                     + _option(OPT_END, b""))


def _can_encoded(line: _Line, fmt: str, start, end, filters) -> Iterator[bytes]:
    from ..can.formats import encoder
    bus = _bus_name(line)
    opts: dict[str, Any] = {"buses": [bus]}
    if fmt == "pcapng":
        opts.update(descriptions={bus: f"ser2netweb traffic history of {line.label} "
                                       f"({line.key})"})
    enc = encoder(fmt, **opts)
    if fmt == "pcapng":
        yield from _can_pcapng(line, enc, bus, start, end, filters)
        return
    header = line.header(start, end)
    if line.utc and fmt in ("asc", "trc"):   # (their readers take the date as local time)
        header = ["times in these comments: UTC; the file's own date and start time: this "
                  "computer's local time" if h == "times: UTC" else h for h in header]
    if start is not None:
        enc.start_ns = start
    for ev in _events(line, start, end, filters):
        if enc.start_ns is None:   # (the file's start: its first record's time, so no note
            enc.start_ns = ev.ts   # waits in memory for a first frame)
        if header:
            yield b"".join(enc.note(h) for h in header)
            header = []
        note = _can_note(line, ev)
        if note is not None:
            yield enc.note(note)
        if ev.type in R.CAN_TYPES:
            yield enc.encode([_frame_of(ev)], bus)
    if header:   # (nothing in the range)
        if enc.start_ns is None:
            enc.start_ns = line.now_ns
        yield b"".join(enc.note(h) for h in header)
    yield enc.tail()


# a BLF file is made whole in a temporary file before its first byte goes out (python-can
# writes its header at the end): at most this many records of the range, and the temporary
# file kept above the data disk's floor
BLF_RECORDS_MAX = 500_000
BLF_SPACE_CHECK = 50_000   # frames between two looks at the free space


def records_in(reader: Any, start: Optional[int], end: Optional[int]) -> int:
    """How many records the blocks of the range hold, at most (from the block index: no
    block is read)."""
    lo = start if start is not None else -(1 << 63)
    hi = end if end is not None else (1 << 63)
    return sum(ref.nrec for info in reader.segments() for ref in info.blocks
               if ref.max_ts >= lo and ref.min_ts <= hi)


def _blf(line: _Line, start, end, filters) -> Iterator[bytes]:
    from .. import storage
    from ..can.formats import open_writer
    bus = _bus_name(line)
    where = line.tmp_dir
    with tempfile.TemporaryFile(dir=where) as fh:
        w = open_writer("blf", fh, buses=[bus])
        batch: list[Any] = []
        done = 0
        for ev in _events(line, start, end, filters):
            # (a frame that was refused, expired or failed was never on the bus, and a BLF
            # file has no comment to say so)
            if ev.type in R.CAN_TYPES and (ev.type != R.CAN_TX or ev.can_result == "ok"):
                batch.append(_frame_of(ev))
                if len(batch) >= 1024:
                    w.write(batch, bus)
                    done += len(batch)
                    batch = []
                    line.cancelled()
                    if where is not None and done % BLF_SPACE_CHECK < 1024:
                        try:
                            storage.check_space(where)
                        except storage.LowSpace as e:
                            raise ExportError(f"the BLF file of {line.key} was not made "
                                              f"whole: {e}") from e
        if batch:
            w.write(batch, bus)
        w.close()
        fh.seek(0)
        while True:
            line.cancelled()
            piece = fh.read(CHUNK)
            if not piece:
                break
            yield piece


# ---------------------------------------------------------------------------- raw archive
class _QueueWriter(io.RawIOBase):
    """A binary file a thread writes into and a generator reads from (no seeking)."""

    def __init__(self) -> None:
        super().__init__()
        self.q: queue.Queue = queue.Queue(maxsize=16)
        self.cancelled = threading.Event()

    def writable(self) -> bool:
        return True

    def write(self, b: Any) -> int:
        if self.cancelled.is_set():
            raise OSError("the download was cancelled")
        data = bytes(b)
        try:
            self.q.put_nowait(data)
            return len(data)
        except queue.Full:
            pass
        from . import budget
        with budget.suspend():
            while True:
                try:
                    self.q.put(data, timeout=0.5)
                    return len(data)
                except queue.Full:
                    if self.cancelled.is_set():
                        raise OSError("the download was cancelled") from None


def _folder_of(reader: Any) -> Optional[str]:
    """The line's folder a reader reads (None: a raw archive)."""
    return getattr(getattr(reader, "_src", None), "folder", None)


def _raw(line: _Line, folder: str, start, end, head: Optional[dict[str, Any]],
         budget_kind: str = "") -> Iterator[bytes]:
    from . import budget
    from .reader import Cancelled, write_archive
    out = _QueueWriter()
    done = object()
    failure: list[BaseException] = []

    def work() -> None:
        cm = budget.slot(budget_kind, out.cancelled) if budget_kind else contextlib.nullcontext()
        try:
            with cm:
                write_archive(folder, cast(IO[bytes], out), start, end, head, strict=True,
                              cancel=out.cancelled)
        except Cancelled:
            pass
        except BaseException as e:  # (handed to the reader of the queue)
            failure.append(e)
        finally:
            while True:
                try:
                    out.q.put(done, timeout=0.5)
                    break
                except queue.Full:
                    if out.cancelled.is_set():
                        break

    t = threading.Thread(target=work, name=f"history-archive:{line.key}", daemon=True)
    t.start()
    try:
        while True:
            try:
                item = out.q.get(timeout=0.5)
            except queue.Empty:
                line.cancelled()
                continue
            if item is done:
                break
            yield item
        if failure and not out.cancelled.is_set():
            raise ExportError(f"the raw archive of {line.key} could not be made whole: "
                              f"{failure[0]}") from failure[0]
    finally:
        out.cancelled.set()
        while t.is_alive():
            try:
                out.q.get(timeout=0.1)
            except queue.Empty:
                pass
        t.join()


# ---------------------------------------------------------------------------- sessions
SESSION_COLUMNS = ("sid", "kind", "user", "role", "peer", "tls_subject", "may_write",
                   "opened", "opened_ns", "closed", "closed_ns", "duration_s", "open",
                   "reason", "bytes_in", "bytes_out", "frames_in", "frames_out", "other")
_SESSION_OWN = frozenset(SESSION_COLUMNS) | {"open_no", "close_no"}


def iter_sessions(reader: Any, start: Optional[int] = None, end: Optional[int] = None,
                  cancel: Optional[threading.Event] = None) -> Iterator[dict[str, Any]]:
    """The sessions open at some time in [start, end], as HistoryReader.iter_sessions gives
    them (one pass: each once it ended, those still open last; only the open ones held).
    What can't be read raises ExportError (a session would be missing, or without its user
    and times): a segment in the range or one that a session of the range began or may have
    ended in, a block of the one being written, the first block kept (the sessions open
    there), the record a session began or ended with. So does `cancel` once set."""
    from .budget import tick
    from .reader import Cancelled
    from .records import FormatError

    def failed(where: str, why: Any) -> ExportError:
        return ExportError(f"the session list can't be read on ({where}: {why}): what was "
                           "written so far is incomplete; `ser2netweb history verify` checks "
                           "the line")

    _check_segments(reader, str((reader.manifest() or {}).get("key") or "the line"), start, end)
    lost, later, unread = _lost_sessions(reader, start, end)
    if lost is not None:
        raise failed(f"session {lost[0]} began or may have ended in segment {lost[1]}", lost[2])
    for n, info in enumerate(reader.segments()):
        if info.problem and info.seq in unread:
            continue   # (nothing of this list is in it)
        # (a closed segment's sessions are in its footer's index)
        for ref in (info.blocks if not info.closed else
                    [info.blocks[0]] if n == 0 and info.blocks else ()):
            if cancel is not None and cancel.is_set():
                raise ExportError("the session list was cancelled")
            tick()
            try:
                reader._records(info, ref)
            except (OSError, FormatError) as e:
                raise failed(f"segment {info.seq}", e) from e
    try:
        for s in reader.iter_sessions(start, end, cancel):
            if s["sid"] in later:
                continue
            for no, ts in (("open_no", "opened"), ("close_no", "closed")):
                if s.get(no) is not None and s.get(ts) is None:
                    raise failed(f"session {s['sid']}", f"record {s[no]} can't be read")
            yield s
    except Cancelled as e:
        raise ExportError("the session list was cancelled") from e


def session_row(s: dict[str, Any]) -> dict[str, Any]:
    """A session as a row of the session list (no traffic)."""
    opened, closed = s.get("opened"), s.get("closed")
    row = {k: s.get(k) for k in SESSION_COLUMNS if k in s}
    row.update(opened=iso_utc(opened), opened_ns=opened, closed=iso_utc(closed),
               closed_ns=closed,
               duration_s=(round((closed - opened) / 1e9, 3)
                           if opened is not None and closed is not None else None),
               open=bool(s.get("open")))
    other = {k: v for k, v in s.items() if k not in _SESSION_OWN}
    if other:
        row["other"] = other
    return row


def session_rows(reader: Any, start: Optional[int] = None,
                 end: Optional[int] = None) -> list[dict[str, Any]]:
    """Every row of iter_sessions() as a list (small histories, tests)."""
    return [session_row(s) for s in iter_sessions(reader, start, end)]


def _sessions_of(line: _Line, start, end, filters: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """The rows of a session list: with the filter `session` that one only (the others are
    of the traffic: they say nothing of a session)."""
    only = filters.get("session")
    for s in iter_sessions(line.reader, start, end, line.cancel):
        if only is None or s["sid"] == int(only):
            yield session_row(s)


def _sessions_csv(line: _Line, start, end, filters) -> Iterator[bytes]:
    rows = _CsvRows()
    yield BOM + rows.row(SESSION_COLUMNS)
    for r in _sessions_of(line, start, end, filters):
        yield rows.row(["" if r.get(k) is None else
                        json.dumps(r[k], ensure_ascii=False, sort_keys=True)
                        if isinstance(r.get(k), (dict, list)) else
                        ("yes" if r[k] else "no") if isinstance(r.get(k), bool) else r[k]
                        for k in SESSION_COLUMNS])


def _sessions_json(line: _Line, start, end, filters) -> Iterator[bytes]:
    head = {"key": line.key, "label": line.label, "from": iso_utc(start) or None,
            "to": iso_utc(end) or None, "exported": iso_utc(line.now_ns)}
    yield (safe_line(json.dumps(head, ensure_ascii=False))[:-1]
           + ', "sessions": [').encode("utf-8")
    first = True
    for r in _sessions_of(line, start, end, filters):
        yield (("\n  " if first else ",\n  ")
               + safe_line(json.dumps(r, ensure_ascii=False))).encode("utf-8")
        first = False
    yield b"\n ]\n}\n"


# ---------------------------------------------------------------------------- the API
def iter_export(reader: Any, fmt: str, start: Optional[int] = None, end: Optional[int] = None,
                filters: Optional[dict[str, Any]] = None, gzip: bool = False,
                **opts: Any) -> Iterator[bytes]:
    """The line `reader` reads (reader.HistoryReader of a folder or a raw archive) as a
    file of format `fmt` (FORMATS), of the records in [start, end] (ns; None: open) that
    match `filters`, gzip-compressed with `gzip`. The opts and filters: see the module
    docstring. Checks the format, the line kind and the filters now (ValueError,
    FormatUnavailable); the file is then made as it is read."""
    line = _Line(reader, opts.pop("key", None), opts.pop("label", None), opts)
    check(fmt, line.kind)
    flt = dict(filters or {})
    unknown = set(flt) - _FILTER_KEYS
    if unknown:
        raise ValueError(f"no such filter: {', '.join(sorted(unknown))}")
    flt = {k: v for k, v in flt.items() if v is not None and v != ""}
    if fmt == "raw" and flt:
        raise ValueError("a raw archive holds whole segments: no filter but the time range")
    folder = _folder_of(reader)
    if fmt == "raw" and folder is None:
        raise ValueError("a raw archive is made of a line's folder (this is an archive "
                         "already)")
    if flt:   # (a filter that is no filter is refused now, not in the middle of the file)
        reader._filter(flt.get("session"), flt.get("direction"), flt.get("types"),
                       flt.get("text"), flt.get("hex"), flt.get("can_id"), flt.get("can_mask"))
    if fmt == "blf" and line.tmp_dir is not None:
        from .. import storage
        storage.check_space(line.tmp_dir)   # (LowSpace: refused before the first byte)
    if fmt == "blf" and records_in(reader, start, end) > BLF_RECORDS_MAX:
        raise ValueError(_("a BLF file of this range would be made whole before it is sent: "
                           "choose a range of at most {0} records, or take candump or ASC, "
                           "which are sent as they are made").format(BLF_RECORDS_MAX))
    makers: dict[str, Callable[[], Iterator[bytes]]] = {
        "text": lambda: _chunks(_text(line, start, end, flt)),
        "csv": lambda: _chunks(_csv(line, start, end, flt)),
        "jsonl": lambda: _chunks(_jsonl(line, start, end, flt)),
        "pcapng": lambda: _chunks(_can_encoded(line, "pcapng", start, end, flt)
                                  if line.kind == "can" else
                                  _pcapng_bytes(line, start, end, flt)),
        "candump": lambda: _chunks(_can_encoded(line, "candump", start, end, flt)),
        "asc": lambda: _chunks(_can_encoded(line, "asc", start, end, flt)),
        "trc": lambda: _chunks(_can_encoded(line, "trc", start, end, flt)),
        "blf": lambda: _blf(line, start, end, flt),
        "raw": lambda: _raw(line, folder or "", start, end, opts.get("head"),
                            str(opts.get("budget_kind") or "")),
        "sessions-csv": lambda: _chunks(_sessions_csv(line, start, end, flt)),
        "sessions-json": lambda: _chunks(_sessions_json(line, start, end, flt)),
    }
    pieces = makers[fmt]()
    return _gzip(pieces) if gzip else pieces


def write_export(reader: Any, fmt: str, out: Any, start: Optional[int] = None,
                 end: Optional[int] = None, filters: Optional[dict[str, Any]] = None,
                 gzip: bool = False, **opts: Any) -> int:
    """iter_export() into a binary file (or a path); the bytes written."""
    pieces = iter_export(reader, fmt, start, end, filters, gzip, **opts)
    if isinstance(out, (str, os.PathLike)):
        with open(out, "wb") as fh:
            return sum(fh.write(p) for p in pieces)
    return sum(out.write(p) for p in pieces)


__all__ = ["FORMATS", "BLF_RECORDS_MAX", "CONTENT_MODES", "CSV_COLUMNS", "SESSION_COLUMNS",
           "ExportError", "ExportFormat", "FormatUnavailable", "can_flags_text", "can_id_text",
           "check", "csv_cell", "damage_of", "event_json", "event_line", "filename",
           "formats_for", "iso_utc", "iter_export", "iter_sessions", "json_line", "line_kind",
           "media_type", "parse_time", "records_in", "safe_line", "session_row",
           "session_rows", "text_of", "time_text", "utf8_cut", "write_export"]
