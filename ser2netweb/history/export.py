"""A line's traffic history as a file: the downloads of the History tab and the REST API,
`ser2netweb history export`, and the archive destinations' uploads.

    FORMATS                       name -> ExportFormat (extension, media type, the line
                                  kinds it fits, whether it holds the traffic itself)
    iter_export(reader, fmt, start, end, filters, gzip=False, **opts) -> Iterator[bytes]
                                  the file, piece by piece (raises ValueError /
                                  FormatUnavailable before the first piece)
    filename(label, fmt, start, end, gzip)   a file name for it
    media_type(fmt, gzip)         its Content-Type

The formats:

    text           the trace format with ms, the UTC offset, the session and its address:
                   2026-12-12 19:52:07.123+03:00 #3 10.0.0.5:51234 net>ser [8] 01 03 ...
                   (sessions, line events and gaps on lines of their own; Modbus decoded
                   after " | " with modbus=True)
    csv            one row per event: UTC time, epoch ns, record no, type, session, its kind,
                   user and address, direction, length, CAN id, hex, text, info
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
                   the session list only (no traffic: a viewer may download it)

opts: key / label (the line; default: what its manifest.json says), encoding (the text of a
mapping's bytes: its console_encoding), modbus (decode Modbus in text, csv and jsonl),
content ("hex" | "text" | "both": a text line's bytes), utc (times in UTC instead of this
computer's local time), head (raw: the line's chain head for the archive's manifest), node
(this node's name for the headers), now_ns (the export's time in the headers; default now).

filters: what reader.iter_events() takes (session, direction, types, text, hex, can_id,
can_mask); a raw archive takes whole segments of the time range and no filter. Every
exporter reads the history as it goes (blocking file I/O: iterate it off the event loop,
Starlette's StreamingResponse does) and keeps little in memory, whatever the range.

Standard library only (python-can for BLF, imported only then).
"""
from __future__ import annotations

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
            raise FormatUnavailable("BLF files are written through python-can, which is not "
                                    "installed: pip install python-can") from None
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
        if ns is not None:
            parts.append(time.strftime("%Y%m%d-%H%M%S", time.gmtime(ns // 1_000_000_000)))
    return "_".join(parts) + FORMATS[fmt].extension + (".gz" if gzip else "")


# ---------------------------------------------------------------------------- text helpers
_TEXT_TABLE = {**{i: "·" for i in range(32)}, 0x7F: "·", 0x0D: "␍", 0x0A: "␊", 0x09: "␉"}


def text_of(data: bytes, encoding: str = "utf-8") -> str:
    """Bytes as text in `encoding` (bytes it does not have as U+FFFD), control characters
    as visible symbols (␍ ␊ ␉, the others ·): one line, safe to show."""
    try:
        s = data.decode(encoding, "replace")
    except LookupError:
        s = data.decode("utf-8", "replace")
    return s.translate(_TEXT_TABLE)


def time_text(ns: int, utc: bool = False) -> str:
    """"2026-12-12 19:52:07.123+03:00" (this computer's local time with its offset then),
    or "2026-12-12 16:52:07.123Z"."""
    sec, rem = divmod(int(ns), 1_000_000_000)
    ms = rem // 1_000_000
    if utc:
        t = datetime.datetime.fromtimestamp(sec, datetime.timezone.utc)
        return f"{t:%Y-%m-%d %H:%M:%S}.{ms:03d}Z"
    t = datetime.datetime.fromtimestamp(sec).astimezone()
    off = t.strftime("%z") or "+0000"
    return f"{t:%Y-%m-%d %H:%M:%S}.{ms:03d}{off[:3]}:{off[3:5]}"


def iso_utc(ns: Optional[int]) -> str:
    """RFC 3339 in UTC with ns: "2026-12-12T16:52:07.123456789Z" ("" for None)."""
    if ns is None:
        return ""
    sec, rem = divmod(int(ns), 1_000_000_000)
    t = datetime.datetime.fromtimestamp(sec, datetime.timezone.utc)
    return f"{t:%Y-%m-%dT%H:%M:%S}.{rem:09d}Z"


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
    except (ValueError, OverflowError) as e:
        raise ValueError(f"not a time: {t!r} ({e})") from None
    delta = dt - datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + int(frac)


def _value(v: Any) -> str:
    if isinstance(v, str):
        return json.dumps(v, ensure_ascii=False) if (not v or re.search(r"[\s=\"]", v)) else v
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (int, float)) or v is None:
        return json.dumps(v)
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def attrs_text(attrs: dict[str, Any], skip: Iterable[str] = ()) -> str:
    """A JSON record's attributes as "key=value" words."""
    left_out = set(skip)
    return " ".join(f"{k}={_value(v)}" for k, v in attrs.items() if k not in left_out)


def can_text(ev: Event) -> str:
    """A CAN record's frame: "18FF50E5x [8] 1F 40 00 .. FD BRS"."""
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
    out = f"{ident} [{len(data)}]" + (f" {data.hex(' ').upper()}" if data else "")
    return out + ("".join(f" {x}" for x in extra))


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
        self._sessions: Optional[dict[int, dict[str, Any]]] = None

    @property
    def sessions(self) -> dict[int, dict[str, Any]]:
        if self._sessions is None:
            self._sessions = self.reader.session_table()
        return self._sessions

    def session(self, sid: int) -> dict[str, Any]:
        if sid == 0:
            return {}
        return self.sessions.get(sid) or {}

    def who(self, sid: int) -> str:
        """"#3 10.0.0.5:51234" ("#0 -" for the device side, "#7 ?" for one not kept)."""
        if sid == 0:
            return "#0 -"
        s = self.sessions.get(sid)
        if s is None:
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
        return lines


_ALL_TYPES = [name for name in R.NAMES.values() if name != "meta"]


def damage_of(ev: Event) -> Optional[str]:
    """Why the reader could not read the block an event stands for, when it is one of the
    reader's own (HistoryReader._events_of: a GAP "damaged" with the segment and the
    error), else None."""
    if ev.type != R.GAP or ev.sid != 0:
        return None
    a = ev.attrs
    if a.get("why") == "damaged" and "seq" in a and "error" in a:
        return f"segment {a['seq']}: {a['error']}"
    return None


def _events(line: _Line, start: Optional[int], end: Optional[int],
            filters: dict[str, Any]) -> Iterator[Event]:
    """The events of the range that match the filters, in order. A block the reader can't
    read (damaged, or its segment deleted meanwhile) raises ExportError, also where the
    filters would have left its place out: the file would be incomplete without a word.
    (So the filters are applied here, after the reader, on every record of the range.)"""
    match = None
    if filters:
        match = line.reader._filter(filters.get("session"), filters.get("direction"),
                                    filters.get("types"), filters.get("text"),
                                    filters.get("hex"), filters.get("can_id"),
                                    filters.get("can_mask"))[0]
    for ev in line.reader.iter_events(start, end, types=_ALL_TYPES):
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


def _modbus_of(line: _Line) -> Optional[ModbusDecoder]:
    return ModbusDecoder(tcp=True) if line.modbus else None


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
    """One event as a line of the text format (no line end)."""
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
        return f"{head} {word} {body}"
    a = ev.attrs
    if t == R.SESSION_OPEN:
        return f"{head} open {attrs_text(a, ('peer',))}".rstrip()
    if t == R.SESSION_CLOSE:
        return f"{head} close {attrs_text(a)}".rstrip()
    if t == R.LINE_EVENT:
        what = a.get("what", "")
        return f"{head} event {what} {attrs_text(a, ('what',))}".rstrip()
    if t == R.GAP:
        counts = ", ".join(f"{a[u]} {u}" for u in ("bytes", "frames", "records")
                           if isinstance(a.get(u), int))
        why = a.get("why", "")
        return (f"{head} !! not recorded: {counts or 'traffic'}"
                + (f" ({why})" if why else "")
                + (" " + attrs_text(a, ("bytes", "frames", "records", "why"))
                   if set(a) - {"bytes", "frames", "records", "why"} else "")).rstrip()
    if t == R.CLOCK:
        step = a.get("step_ns")
        shown = f"{step / 1e9:+.3f} s" if isinstance(step, (int, float)) else "?"
        return f"{head} clock step {shown} {attrs_text(a, ('step_ns',))}".rstrip()
    if t == R.MARK:
        return f"{head} mark {attrs_text(a)}".rstrip()
    return f"{head} {ev.name} {attrs_text(a)}".rstrip()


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
               "direction", "length", "can_id", "hex", "text", "info")


def _csv(line: _Line, start, end, filters) -> Iterator[bytes]:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(CSV_COLUMNS)
    dec = _modbus_of(line)

    def take() -> bytes:
        data = out.getvalue().encode("utf-8")
        out.seek(0)
        out.truncate()
        return data

    yield take()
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
            cid = ev.can_id
            w.writerow((iso_utc(ev.ts), ev.ts, ev.no, ev.name, ev.sid, s.get("kind", ""),
                        s.get("user", ""), s.get("peer", ""), ev.direction, len(data),
                        "" if cid is None else f"{cid:08X}", data.hex(),
                        "" if t in R.CAN_TYPES else text_of(data, line.encoding),
                        " ; ".join(info)))
        else:
            w.writerow((iso_utc(ev.ts), ev.ts, ev.no, ev.name, ev.sid, s.get("kind", ""),
                        s.get("user", ""), s.get("peer", ""), "", "", "", "", "",
                        json.dumps(ev.attrs, ensure_ascii=False, separators=(",", ":"),
                                   sort_keys=True)))
        yield take()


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


def _jsonl(line: _Line, start, end, filters) -> Iterator[bytes]:
    dec = _modbus_of(line)
    for ev in _events(line, start, end, filters):
        frames = [f for _no, f in dec.feed(ev)] if dec is not None and ev.is_data else None
        yield (json.dumps(event_json(line, ev, frames), ensure_ascii=False,
                          separators=(",", ":")) + "\n").encode("utf-8")


# ---------------------------------------------------------------------------- pcapng
def _pcapng_bytes(line: _Line, start, end, filters) -> Iterator[bytes]:
    """A mapping's bytes: LINKTYPE_USER0, one interface for the line."""
    from ..can.formats.pcapng import (BYTE_ORDER_MAGIC, EPB, EPB_FLAGS, FLAG_INBOUND,
                                      FLAG_OUTBOUND, IDB, IF_DESCRIPTION, IF_NAME,
                                      IF_TSRESOL, OPT_COMMENT, OPT_END, SHB, SHB_USERAPPL,
                                      _block, _option)
    shb_opts = (_option(OPT_COMMENT, ("; ".join(line.header(start, end))).encode()[:1024])
                + _option(SHB_USERAPPL, b"ser2netweb") + _option(OPT_END, b""))
    yield _block(SHB, struct.pack("<IHHq", BYTE_ORDER_MAGIC, 1, 0, -1) + shb_opts)
    if_opts = (_option(IF_NAME, line.label.encode("utf-8", "replace")[:255])
               + _option(IF_DESCRIPTION, f"ser2netweb traffic history of {line.label} "
                                         f"({line.key}): the serial / network payload"
                         .encode("utf-8", "replace")[:1024])
               + _option(IF_TSRESOL, b"\x09") + _option(OPT_END, b""))
    yield _block(IDB, struct.pack("<HHI", LINKTYPE_USER0, 0, 262144) + if_opts)
    notes: list[str] = []
    dec = _modbus_of(line)

    def packet(ts: int, data: bytes, flags: int, comments: list[str]) -> bytes:
        opts = _option(EPB_FLAGS, struct.pack("<I", flags)) if flags else b""
        for c in comments[:NOTES_PER_PACKET]:
            opts += _option(OPT_COMMENT, c.encode("utf-8", "replace")[:1024])
        if len(comments) > NOTES_PER_PACKET:
            opts += _option(OPT_COMMENT, f"... {len(comments) - NOTES_PER_PACKET} more "
                                         "events (see a text export)".encode())
        ts = max(0, ts)
        body = struct.pack("<IIIII", 0, ts >> 32, ts & 0xFFFFFFFF, len(data), len(data)) \
            + data + b"\x00" * (-len(data) % 4) + opts + _option(OPT_END, b"")
        return _block(EPB, body)

    last_ts = start or 0
    for ev in _events(line, start, end, filters):
        last_ts = ev.ts
        if not ev.is_data:
            notes.append(event_line(line, ev))
            continue
        d = ev.direction
        flags = FLAG_OUTBOUND if d in ("to", "A>B") else FLAG_INBOUND
        s = line.session(ev.sid)
        who = line.who(ev.sid) + (f" {s['user']}" if s.get("user") else "")
        comments = notes + [f"{who} {_direction_word(ev, line.kind)}"]
        if ev.meta:
            comments[-1] += " {" + attrs_text(ev.meta) + "}"
        if dec is not None:
            comments += [f["summary"] for _no, f in dec.feed(ev)]
        notes = []
        yield packet(ev.ts, ev.data, flags, comments)
    if notes:   # (what came after the last packet: on a packet without data)
        yield packet(last_ts, b"", 0, notes)


def _frame_of(ev: Event) -> Any:
    from ..can.frame import F_TX, Frame
    flags = ev.can_flags | (F_TX if ev.type == R.CAN_TX else 0)
    data = ev.data
    return Frame(ev.no, ev.ts, 0, ev.can_id or 0, flags, len(data), data,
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
        return (f"{line.who(ev.sid)}" + (f" {s['user']}" if s.get("user") else "")
                + f" tx {ev.can_result}")
    return event_line(line, ev)


def _can_encoded(line: _Line, fmt: str, start, end, filters) -> Iterator[bytes]:
    from ..can.formats import encoder
    bus = _bus_name(line)
    opts: dict[str, Any] = {"buses": [bus]}
    if fmt == "pcapng":
        opts.update(descriptions={bus: f"ser2netweb traffic history of {line.label} "
                                       f"({line.key})"})
    enc = encoder(fmt, **opts)
    if start is not None:
        enc.start_ns = start
    for h in line.header(start, end):
        yield enc.note(h)
    for ev in _events(line, start, end, filters):
        note = _can_note(line, ev)
        if note is not None:
            yield enc.note(note)
        if ev.type in R.CAN_TYPES:
            yield enc.encode([_frame_of(ev)], bus)
    yield enc.tail()


def _blf(line: _Line, start, end, filters) -> Iterator[bytes]:
    from ..can.formats import open_writer
    bus = _bus_name(line)
    with tempfile.TemporaryFile() as fh:
        w = open_writer("blf", fh, buses=[bus])
        batch = []
        for ev in _events(line, start, end, filters):
            if ev.type in R.CAN_TYPES:
                batch.append(_frame_of(ev))
                if len(batch) >= 1024:
                    w.write(batch, bus)
                    batch = []
        if batch:
            w.write(batch, bus)
        w.close()
        fh.seek(0)
        while True:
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
        while True:
            try:
                self.q.put(data, timeout=0.5)
                return len(data)
            except queue.Full:
                if self.cancelled.is_set():
                    raise OSError("the download was cancelled") from None


def _raw(line: _Line, start, end, head: Optional[dict[str, Any]]) -> Iterator[bytes]:
    from .reader import write_archive
    folder = getattr(getattr(line.reader, "_src", None), "folder", None)
    if folder is None:
        raise ValueError("a raw archive is made of a line's folder (this is an archive "
                         "already)")
    out = _QueueWriter()
    done = object()
    failure: list[BaseException] = []

    def work() -> None:
        try:
            write_archive(folder, cast(IO[bytes], out), start, end, head, strict=True)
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
            item = out.q.get()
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


def session_rows(reader: Any, start: Optional[int] = None,
                 end: Optional[int] = None) -> list[dict[str, Any]]:
    """The sessions open at some time in the range, oldest first, as rows of the session
    list (no traffic)."""
    out: list[dict[str, Any]] = []
    cursor = None
    while True:
        page = reader.sessions(start, end, cursor=cursor, limit=10000)
        out.extend(page["sessions"])
        cursor = page["next"]
        if not cursor:
            break
    rows = []
    for s in sorted(out, key=lambda s: s["sid"]):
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
        rows.append(row)
    return rows


def _sessions_csv(reader: Any, start, end) -> Iterator[bytes]:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(SESSION_COLUMNS)
    for r in session_rows(reader, start, end):
        w.writerow(["" if r.get(k) is None else
                    json.dumps(r[k], ensure_ascii=False, sort_keys=True)
                    if isinstance(r.get(k), (dict, list)) else
                    ("yes" if r[k] else "no") if isinstance(r.get(k), bool) else r[k]
                    for k in SESSION_COLUMNS])
    yield out.getvalue().encode("utf-8")


def _sessions_json(reader: Any, line: _Line, start, end) -> Iterator[bytes]:
    doc = {"key": line.key, "label": line.label, "from": iso_utc(start) or None,
           "to": iso_utc(end) or None, "exported": iso_utc(line.now_ns),
           "sessions": session_rows(reader, start, end)}
    yield (json.dumps(doc, ensure_ascii=False, indent=1) + "\n").encode("utf-8")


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
    if flt:   # (a filter that is no filter is refused now, not in the middle of the file)
        reader._filter(flt.get("session"), flt.get("direction"), flt.get("types"),
                       flt.get("text"), flt.get("hex"), flt.get("can_id"), flt.get("can_mask"))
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
        "raw": lambda: _raw(line, start, end, opts.get("head")),
        "sessions-csv": lambda: _sessions_csv(reader, start, end),
        "sessions-json": lambda: _sessions_json(reader, line, start, end),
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


__all__ = ["FORMATS", "CONTENT_MODES", "CSV_COLUMNS", "SESSION_COLUMNS", "ExportError",
           "ExportFormat", "FormatUnavailable", "check", "damage_of", "event_json",
           "event_line", "filename", "formats_for", "iso_utc", "iter_export", "line_kind", "media_type",
           "parse_time", "session_rows", "text_of", "time_text", "write_export"]
