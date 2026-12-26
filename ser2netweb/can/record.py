"""Recordings of a CAN bus into files (traces/can/), in any format of formats/:

- the flight recorder: export_ring() / ExportJob write what the hub's ring buffer holds
  (a time window or a range of sequence numbers, filtered) into a file;
- captures (Capture): started and stopped by hand or by a trigger (an identifier with a
  mask and a data pattern, an error frame, a change of the bus state, a signal condition
  of the signals hook, a serial console's text through timeline.SerialTrigger, or an
  external call), with the pre-trigger time taken from the ring and a post-trigger time,
  or until a stop trigger;
- the continuous trace of a bus (ContinuousTrace, the bus's `record` settings).

Files are traces/can/<bus id>-<label>-<UTC time>[-n].<ext>[.gz]: what the start-up pruning
(CanManager.prune_files) and a deleted bus (CanManager.delete_files) know as the bus's.
A recording begins a new file after rotate_mb (before compression) or rotate_minutes;
each file stands on its own (header and trailer). Retention (prune_bus_files): the hourly
maintenance (RecordManager.maintenance, from AppState's maintenance loop) deletes a bus's
files older than record.keep_days (0: Settings' trace age) and the oldest while they take
more than record.keep_mb; the continuous trace does the same at each new file. Files being
written or replayed (RecordManager.busy_files) stay. Below the free-space floor of
storage.floor() a recording pauses (as a mapping's trace does) and goes on with a new file
once there is room again.

Nothing here runs in the hub's reader thread but _Feed.frames(), which only queues: each
recording has a thread of its own and a bounded queue. A batch the queue has no room for is
dropped and counted, and the recording takes those frames from the ring instead while it
still has them (sequence numbers say which are missing); what the ring no longer has is
lost, counted, and said in the file as a comment where the format has comments (candump,
ASC, TRC, pcapng; not CSV or BLF)."""
from __future__ import annotations

import contextlib
import dataclasses
import gzip as gzip_module
import io
import itertools
import json
import os
import re
import stat
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Iterable, Iterator, Optional

from .. import clockwatch, storage
from ..config import ConfigError, mapping_file, valid_mapping_id
from ..i18n import _, ngettext
from .config import RECORD_FORMATS, CanBusConfig, allow_ids_ranges, hex_bytes, id_allowed
from .errors import CLASS_NAMES, STATES, reported_state
from .formats import FORMATS, EncodedWriter, FormatUnavailable, PcapngEncoder, Writer, open_writer
from .frame import (CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, CAN_SFF_MASK, F_TX,
                    Frame, parse_id)
from .hub import ROLE_RANK
from .jobs import INBOX_FRAMES, EndedHub, HubPort, Job, JobError
from .textregex import WORKER, RegexUnavailable
from .textregex import check as check_regex

if TYPE_CHECKING:
    import logging

    from .manager import CanManager

MB = 1024 * 1024
RING_CHUNK = 5000          # frames read from the ring at a time (the reader waits that long)
WRITE_CHUNK = 1000         # frames written between two looks at the file's size
PRE_MAX_S = 3600.0
POST_MAX_S = 7 * 86400.0
TRACE_FILES_NAMED = 20     # files a continuous trace's status names (the newest)
FILES_NAMED = 1000         # ... and a capture's
RELATIVE_TIMES = ("asc", "trc", "blf")   # formats that count from the file's first frame
CLOCK_STEP_NS = 1_000_000_000            # a wall clock set back by more: a new file of those
TIME_LIMIT_NS = 253_402_300_800 * 1_000_000_000   # the year 10000: no time of a record
TRIGGER_KINDS = ("frame", "error", "state", "signal", "serial", "external")
_LABEL_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")

# The signals lane's hook for "signal" triggers: hook(bus_id, condition) -> a function of
# a Frame that returns a short text when the condition holds (else None/""); it raises
# ValueError for a condition it can't use (no database, no such signal).
SignalHook = Callable[[str, dict], Callable[[Frame], Optional[str]]]
_signal_hook: Optional[SignalHook] = None


def set_signal_hook(hook: Optional[SignalHook]) -> None:
    """Install (None: remove) what turns a "signal" trigger's condition into a test."""
    global _signal_hook
    _signal_hook = hook


# ---------------------------------------------------------------------------- files
def safe_label(text: Any, default: str) -> str:
    """A label as part of a file name: letters, digits, "_", "." and "-" (others become
    "_"), at most 40 characters; `default` when nothing is left."""
    t = _LABEL_CHARS.sub("_", str(text or "")).strip("._-")[:40].strip("._-")
    return t or default


def extension(fmt: str, gz: bool = False) -> str:
    return FORMATS[fmt].extension + (".gz" if gz else "")


def _stamp(ns: int) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ns / 1e9))


def new_trace_path(folder: str, bus_id: str, label: str, fmt: str, *, gz: bool = False,
                   ts_ns: Optional[int] = None) -> str:
    """A file name of the bus that is not taken yet: <folder>/<bus id>-<label>-<UTC time of
    ts_ns>[-n].<ext>[.gz]. ValueError for an invalid bus id."""
    base = f"-{safe_label(label, 'trace')}-{_stamp(ts_ns or time.time_ns())}"
    ext = extension(fmt, gz)
    for n in itertools.count(1):
        path = mapping_file(folder, bus_id, base + (f"-{n}" if n > 1 else "") + ext)
        if not os.path.lexists(path):
            return path
    raise AssertionError("unreachable")


def create_trace_file(folder: str, bus_id: str, label: str, fmt: str, *, gz: bool = False,
                      ts_ns: Optional[int] = None) -> tuple[str, io.BufferedWriter]:
    """A new file under the name new_trace_path() gives, made and opened at once: of two
    recordings that begin together under one name, the second takes the next number."""
    while True:
        path = new_trace_path(folder, bus_id, label, fmt, gz=gz, ts_ns=ts_ns)
        try:
            return path, open(path, "xb")  # (the caller closes it)
        except FileExistsError:
            continue


def _format_of(name: str) -> tuple[str, bool]:
    gz = name.endswith(".gz")
    stem = name[:-3] if gz else name
    for fmt, info in FORMATS.items():
        if info.writable and stem.endswith(info.extension):
            return fmt, gz
    return "", gz


def bus_files(folder: str, bus_id: str) -> list[dict[str, Any]]:
    """The trace files of a bus in `folder` (traces/can): {name, path, size, mtime, format,
    gzip}, oldest first. Blocking."""
    if not valid_mapping_id(bus_id):
        return []
    prefix = bus_id + "-"
    out = []
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return []
    for entry in entries:
        if not entry.name.startswith(prefix):
            continue
        try:
            # (not entry.stat(): on Windows that is the size and time the directory has of a
            # file, the ones it had when it was last closed)
            st = os.stat(entry.path, follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        fmt, gz = _format_of(entry.name)
        out.append({"name": entry.name, "path": entry.path, "size": st.st_size,
                    "mtime": st.st_mtime, "format": fmt, "gzip": gz})
    out.sort(key=lambda f: (f["mtime"], f["name"]))
    return out


def prune_bus_files(folder: str, bus_id: str, *, max_age_s: float = 0.0, max_bytes: float = 0,
                    now: Optional[float] = None, busy: tuple[str, ...] = ()) -> list[str]:
    """Retention of a bus's trace files: those not written for max_age_s go, then the oldest
    while all of them take more than max_bytes (0: no such limit). Files in `busy` (being
    written) stay. Returns the names deleted. Blocking."""
    now = storage.now() if now is None else now
    keep = {os.path.normcase(os.path.abspath(p)) for p in busy}
    files, busy_bytes = [], 0
    for f in bus_files(folder, bus_id):
        if os.path.normcase(os.path.abspath(f["path"])) in keep:
            busy_bytes += f["size"]
        else:
            files.append(f)
    deleted: list[str] = []

    def remove(f: dict[str, Any]) -> bool:
        try:
            os.remove(f["path"])
        except FileNotFoundError:
            pass
        except OSError:
            return False
        deleted.append(f["name"])
        return True

    rest = []
    for f in files:
        if max_age_s and f["mtime"] < now - max_age_s and remove(f):
            continue
        rest.append(f)
    if max_bytes:
        total = busy_bytes + sum(f["size"] for f in rest)
        for f in rest:
            if total <= max_bytes:
                break
            if remove(f):
                total -= f["size"]
    return deleted


class TraceFiles:
    """The files of one recording: opened at the first frame, a new one after rotate_bytes
    (before compression) or rotate_s, optionally gzip-compressed; comments for what is
    missing (note(), lost(), gap); the free-space floor (storage.check_space: LowSpace) at each
    open and every SPACE_CHECK_BYTES. Not thread-safe: one recording's thread uses it.

    `frames` counts the frames written; those still in a buffer when a file can't be
    written on (a flush or the close fails) are taken out again, as far as can be told from
    the file. A file nothing of which reached the disk is removed. A format whose times
    count from the first frame (RELATIVE_TIMES) goes on in a new file when the clock was set
    back to before that."""

    SPACE_CHECK_BYTES = 8 * MB

    def __init__(self, folder: str, bus_id: str, label: str, fmt: str, *, gz: bool = False,
                 rotate_bytes: float = 0, rotate_s: float = 0.0, bus_tag: str = "can0",
                 description: str = "", notes: bool = True, python_can: bool = False,
                 on_new_file: Optional[Callable[[str], None]] = None,
                 names: int = FILES_NAMED) -> None:
        if fmt not in FORMATS or not FORMATS[fmt].writable:
            raise ValueError(f"not a format CAN traces are written in: {fmt!r}")
        if fmt == "blf" and gz:
            raise ValueError("a BLF file is compressed already")
        self.folder = folder
        self.bus_id = bus_id
        self.label = safe_label(label, "trace")
        self.fmt = fmt
        self.gz = gz
        self.rotate_bytes = int(rotate_bytes or 0)
        self.rotate_s = float(rotate_s or 0.0)
        self.bus_tag = "".join(c for c in bus_tag if not c.isspace()) or "can0"
        self.description = description
        self.notes = notes
        self.on_new_file = on_new_file
        self._opts: dict[str, Any] = {}
        if fmt == "candump" and python_can:
            self._opts = {"raw_dlc": False}
        elif fmt == "csv" and python_can:
            self._opts = {"dialect": "python-can"}
        elif fmt == "pcapng" and description:
            self._opts = {"descriptions": {self.bus_tag: description}}
        if python_can:
            self.notes = False
        self.names = names
        self.files: list[str] = []     # names, in order (the newest `names` of them)
        self.frames = 0                # frames written
        self.closed_bytes = 0          # bytes on disk of the files closed
        self._writer: Optional[Writer] = None
        self._raw: Optional[io.BufferedWriter] = None
        self._gzf: Optional[gzip_module.GzipFile] = None
        self._path = ""
        self._opened = 0.0             # time.monotonic() of the current file's opening
        self._unchecked = 0
        self._notes: list[str] = []    # for the next file (or the current one's next frames)
        self._dropped = 0              # pcapng: frames lost before the next packet
        self.gap: Optional[tuple[int, str]] = None   # frames missing before the next one, why
        self.resuming = False          # the last open failed for space: wait for some spare
        self._t0 = 0                   # the time of the current file's first frame
        self._held = 0                 # frames written into the current file ...
        self._safe = 0                 # ... of them known to be on the disk
        # (what the file's size was after each write since then, and its frames)
        self._marks: deque[tuple[int, int]] = deque(maxlen=4096)

    @property
    def path(self) -> str:
        """The file being written ("" none)."""
        return self._path

    @property
    def size(self) -> int:
        """Bytes on disk of every file of the recording (of the one being written: what
        its file has; for BLF, which python-can writes, the writer's own count)."""
        current = 0
        if self._raw is not None:
            try:
                current = self._raw.tell()
            except (OSError, ValueError):
                pass
        elif self._writer is not None:
            current = self._writer.size
        return self.closed_bytes + current

    def write(self, frames: list[Frame]) -> None:
        """Writes frames (opening a file, rotating at its size). Raises OSError
        (storage.LowSpace: the disk is almost full); the file is closed then."""
        i = 0
        while i < len(frames):
            chunk = frames[i:i + WRITE_CHUNK]
            if self.fmt in RELATIVE_TIMES:
                start = self._t0 if self._writer is not None else chunk[0].ts
                back = next((k for k, f in enumerate(chunk) if f.ts < start - CLOCK_STEP_NS),
                            None)
                if back == 0:
                    self.close()
                    self.note("ser2netweb: the clock was set back: a new file")
                elif back:
                    chunk = chunk[:back]
            i += len(chunk)
            w = self._writer if self._writer is not None else self._open(chunk[0].ts)
            try:
                self._put_notes(w)
                before = w.size
                w.write(chunk, self.bus_tag)
                self.frames += len(chunk)
                if self.fmt == "blf" and w.size > before:
                    self._safe = self._held    # (a container with all that waited was written)
                self._held += len(chunk)
                if self._raw is not None and self._gzf is None:
                    self._marks.append((w.size, self._held))
                self._unchecked += w.size - before
                if self._unchecked >= self.SPACE_CHECK_BYTES:
                    self._unchecked = 0
                    storage.check_space(self.folder)
            except BaseException:
                self._close_quietly()
                raise
            if self.rotate_bytes and w.size >= self.rotate_bytes:
                self.close()

    def note(self, text: str) -> None:
        """A comment in turn with the frames (in the next file when none is open)."""
        if not self.notes:
            return
        self._notes.append(text)
        if self._writer is not None:
            try:
                self._put_notes(self._writer)
            except OSError:
                self._close_quietly()
                raise

    def lost(self, count: int, why: str) -> None:
        """`count` frames are missing here: a comment, and pcapng's drop count."""
        if count <= 0:
            return
        self._dropped += count
        self.note(_lost_text(count, why))

    def tick(self) -> None:
        """A file open for rotate_s ends (the next frame begins a new one)."""
        if self._writer is not None and self.rotate_s and \
                time.monotonic() - self._opened >= self.rotate_s:
            self.close()

    def flush(self) -> None:
        if self._writer is None:
            return
        try:
            self._writer.flush()
            if self._gzf is not None:
                self._gzf.flush()
            if self._raw is not None:
                self._raw.flush()
                self._safe = self._held
                self._marks.clear()
        except OSError:
            self._close_quietly()
            raise

    def close(self) -> None:
        """Ends the file being written (its trailer); the next frame begins a new one."""
        w, self._writer = self._writer, None
        if w is None:
            return
        try:
            _close_files(w, self._gzf, self._raw)
        except BaseException:
            self._take_back()
            raise
        finally:
            self._gzf = self._raw = None
            self._count_closed()
            self._held = self._safe = 0
            self._marks.clear()

    def _take_back(self) -> None:
        """The file (closed now) could not be written to its end: the frames that did not
        reach it are not counted as written; a file still empty is removed."""
        try:
            size = os.path.getsize(self._path)
        except OSError:
            size = -1
        there = max([self._safe] + [n for at, n in self._marks if at <= size])
        self.frames -= self._held - there
        if size == 0:
            try:
                os.remove(self._path)
            except OSError:
                return
            name = os.path.basename(self._path)
            self.files = [n for n in self.files if n != name]

    # ------------------------------------------------------------------ inside
    def _put_notes(self, w: Writer) -> None:
        gap, self.gap = self.gap, None
        if gap is not None and gap[0] > 0:
            self._dropped += gap[0]
            if self.notes:
                self._notes.insert(0, _lost_text(*gap))
        if self._dropped and isinstance(w, EncodedWriter) and \
                isinstance(w.encoder, PcapngEncoder):
            w.encoder.note_dropped(self._dropped)
        self._dropped = 0
        notes, self._notes = self._notes, []
        for text in notes:
            w.note(text)

    def _open(self, ts: int) -> Writer:
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        storage.check_space(self.folder, resuming=self.resuming)
        raw: Optional[io.BufferedWriter]
        path, raw = create_trace_file(self.folder, self.bus_id, self.label, self.fmt,
                                      gz=self.gz, ts_ns=ts)
        gzf: Optional[gzip_module.GzipFile] = None
        try:
            if self.fmt == "blf":
                raw.close()             # (python-can opens the file itself)
                raw = None
                w = open_writer("blf", path, buses=[self.bus_tag])
            else:
                out: Any = raw
                if self.gz:
                    gzf = gzip_module.GzipFile(filename=os.path.basename(path)[:-3], mode="wb",
                                               fileobj=raw, mtime=int(ts // 1_000_000_000))
                    out = gzf
                w = open_writer(self.fmt, out, buses=[self.bus_tag], **self._opts)
        except BaseException:
            for f in (gzf, raw):
                if f is not None:
                    try:
                        f.close()
                    except Exception:
                        pass
            _remove_empty(path)
            raise
        self._t0 = ts
        self._writer, self._raw, self._gzf, self._path = w, raw, gzf, path
        self._opened = time.monotonic()
        self._unchecked = 0
        self.resuming = False
        self.files = [*self.files, os.path.basename(path)][-self.names:]
        if self.on_new_file is not None:
            self.on_new_file(path)
        return w

    def _count_closed(self) -> None:
        if self._path:
            try:
                self.closed_bytes += os.path.getsize(self._path)
            except OSError:
                pass
        self._path = ""

    def _close_quietly(self) -> None:
        try:
            self.close()      # (it lets the file go also when it fails)
        except Exception:
            pass


def _remove_empty(path: str) -> None:
    """Removes a file this process has just made and could not write into."""
    try:
        if os.path.isfile(path) and os.path.getsize(path) == 0:
            os.remove(path)
    except OSError:
        pass


def _lost_text(count: int, why: str) -> str:
    return f"ser2netweb: {count} frame(s) of the bus not recorded here ({why})"


def _close_files(w: Writer, gzf: Any, raw: Any) -> None:
    """Closes a writer, then its gzip stream and file. When the writer's close fails (its
    trailer, the last flush: an I/O error, a full disk), they are closed all the same, not
    left open until the garbage collector gets to them, and its error is raised."""
    try:
        w.close()
    except BaseException:
        for f in (gzf, raw):
            if f is not None:
                try:
                    f.close()
                except Exception:
                    pass
        raise
    try:
        if gzf is not None:
            gzf.close()
    finally:
        if raw is not None:
            raw.close()


# ---------------------------------------------------------------------------- what to take
def _bool(d: dict, key: str, default: bool, what: str) -> bool:
    value = d.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise JobError("bad-request", f"{what}.{key} must be true or false.")
    return value


def _number(d: dict, key: str, default: Optional[float], what: str, low: float, high: float,
            *, none: bool = False) -> Optional[float]:
    value = d.get(key, default)
    if value is None:
        if none:
            return None
        value = default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise JobError("bad-request", f"{what}.{key} must be a number.")
    if not low <= value <= high:
        raise JobError("bad-request", f"{what}.{key} must be between {low:g} and {high:g}.")
    return float(value)


def _text(d: dict, key: str, default: str, what: str, most: int = 200) -> str:
    value = d.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str) or len(value) > most:
        raise JobError("bad-request", f"{what}.{key} must be a text of at most {most} "
                       "characters.")
    return _plain_text(value, f"{what}.{key}")


def _plain_text(value: str, what: str) -> str:
    """The text; bad-request for one no answer could carry (half a surrogate pair)."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise JobError("bad-request", f"{what} is not valid Unicode text.") from None
    return value


def digits(text: str) -> Optional[int]:
    """A text of ASCII digits as a number, None for any other text."""
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 30 else None


def _known_keys(d: Any, keys: tuple[str, ...], what: str) -> dict:
    if d is None:
        return {}
    if not isinstance(d, dict):
        raise JobError("bad-request", f"{what} must be an object.")
    unknown = sorted(set(d) - set(keys))
    if unknown:
        raise JobError("bad-request", f"{what}: unknown key(s) {', '.join(unknown)}.")
    return d


def _ranges(text: str, what: str) -> list[tuple[int, int]]:
    try:
        return allow_ids_ranges(text)
    except ConfigError as e:
        raise JobError("bad-request", f"{what}: {e}") from None


@dataclass
class FrameFilter:
    """Which frames a recording keeps. `ids`: identifiers and ranges as tx.allow_ids writes
    them ("100-1FF, 7DF, 18DA0000x-18DAFFFFx"; "" every identifier); `exclude`: every frame
    but those; `errors`: error frames; `rx` / `tx`: frames received / sent by this
    adapter."""
    ids: str = ""
    exclude: bool = False
    errors: bool = True
    rx: bool = True
    tx: bool = True

    KEYS = ("ids", "exclude", "errors", "rx", "tx")

    def __post_init__(self) -> None:
        # (not a field: asdict() and the job's params leave it out)
        self._ranges: list[tuple[int, int]] = _ranges(self.ids, "filter.ids") if self.ids else []

    @classmethod
    def from_dict(cls, d: Any, what: str = "filter") -> FrameFilter:
        d = _known_keys(d, cls.KEYS, what)
        return cls(ids=_text(d, "ids", "", what, 2000), exclude=_bool(d, "exclude", False, what),
                   errors=_bool(d, "errors", True, what), rx=_bool(d, "rx", True, what),
                   tx=_bool(d, "tx", True, what))

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.KEYS}

    @property
    def everything(self) -> bool:
        return not self._ranges and self.errors and self.rx and self.tx

    def match(self, f: Frame) -> bool:
        can_id = f.can_id
        if can_id & CAN_ERR_FLAG:
            return self.errors
        if not (self.tx if f.flags & F_TX else self.rx):
            return False
        if not self._ranges:
            return True
        return id_allowed(self._ranges, can_id & ~CAN_RTR_FLAG) != self.exclude

    def keep(self, frames: list[Frame]) -> list[Frame]:
        return frames if self.everything else [f for f in frames if self.match(f)]


def _class_bits(names: list[str]) -> int:
    by_name = {v: k for k, v in CLASS_NAMES.items()}
    bits = 0
    for name in names:
        if name not in by_name:
            raise JobError("bad-request", f"Not an error class: {name} (known: "
                           f"{', '.join(CLASS_NAMES.values())}).")
        bits |= by_name[name]
    return bits


@dataclass
class Trigger:
    """What starts or stops a capture.

    kind "frame": an identifier (`can_id`, "" any) compared in the bits of `mask` (hex, ""
    all of them; extended and remote flags always), and a payload that begins with `data`
    compared in the bits of `data_mask` (hex bytes, "" all); "error": an error frame (of
    one of `classes`, errors.CLASS_NAMES; [] any); "state": the bus enters one of `states`
    (errors.STATES; [] any change); "signal": `signal`, a condition for the signals hook
    (set_signal_hook); "serial": `pattern` (a text, or a regular expression with `regex`) in
    what mapping `mapping` receives (`direction` rx) or sends (tx) or both
    (timeline.SerialTrigger); "external": a call of fire()."""
    kind: str = "external"
    can_id: str = ""
    mask: str = ""
    data: str = ""
    data_mask: str = ""
    classes: list[str] = field(default_factory=list)
    states: list[str] = field(default_factory=list)
    signal: dict[str, Any] = field(default_factory=dict)
    mapping: str = ""
    pattern: str = ""
    regex: bool = False
    direction: str = "rx"
    note: str = ""

    KEYS = ("kind", "can_id", "mask", "data", "data_mask", "classes", "states", "signal",
            "mapping", "pattern", "regex", "direction", "note")

    @classmethod
    def from_dict(cls, d: Any, what: str = "trigger") -> Trigger:
        """A trigger from JSON; JobError bad-request for anything it can't be."""
        d = _known_keys(d, cls.KEYS, what)
        kind = _text(d, "kind", "external", what)
        if kind not in TRIGGER_KINDS:
            raise JobError("bad-request", f"{what}.kind must be one of "
                           f"{', '.join(TRIGGER_KINDS)}.")
        t = cls(kind=kind, can_id=_text(d, "can_id", "", what), mask=_text(d, "mask", "", what),
                data=_text(d, "data", "", what), data_mask=_text(d, "data_mask", "", what),
                mapping=_text(d, "mapping", "", what), pattern=_text(d, "pattern", "", what),
                regex=_bool(d, "regex", False, what),
                direction=_text(d, "direction", "rx", what), note=_text(d, "note", "", what))
        for key in ("classes", "states"):
            value = d.get(key) or []
            if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
                raise JobError("bad-request", f"{what}.{key} must be a list of texts.")
            for x in value:
                _plain_text(x, f"{what}.{key}")
            setattr(t, key, list(value))
        signal = d.get("signal") or {}
        if not isinstance(signal, dict):
            raise JobError("bad-request", f"{what}.signal must be an object.")
        try:    # (it is in every answer that lists the job)
            json.dumps(signal, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise JobError("bad-request", f"{what}.signal: finite numbers and valid Unicode "
                           "texts only.") from None
        t.signal = dict(signal)
        t.check(what)
        return t

    def to_dict(self) -> dict[str, Any]:
        return {k: (list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
                for k in self.KEYS for v in (getattr(self, k),)}

    def check(self, what: str = "trigger") -> None:
        if self.kind == "frame":
            self._frame_parts(what)
        elif self.kind == "error":
            _class_bits(self.classes)
        elif self.kind == "state":
            bad = [s for s in self.states if s not in STATES]
            if bad:
                raise JobError("bad-request", f"Not a bus state: {', '.join(bad)} (known: "
                               f"{', '.join(STATES)}).")
        elif self.kind == "serial":
            if not valid_mapping_id(self.mapping):
                raise JobError("bad-request", f"{what}.mapping must be a mapping id.")
            if not self.pattern:
                raise JobError("bad-request", f"{what}.pattern must not be empty.")
            if self.direction not in ("rx", "tx", "both"):
                raise JobError("bad-request", f"{what}.direction must be rx, tx or both.")
            if self.regex:
                try:
                    check_regex(self.pattern)
                except ValueError as e:
                    raise JobError("bad-request", f"{what}.pattern: {e}") from None
                except RegexUnavailable as e:
                    raise JobError("unavailable", f"{what}.pattern: regular expressions can't "
                                   f"be checked now: {e}") from None
        elif self.kind == "signal" and not self.signal:
            raise JobError("bad-request", f"{what}.signal must name the condition.")

    def _frame_parts(self, what: str) -> tuple[Optional[int], int, bytes, bytes]:
        can_id: Optional[int] = None
        mask = 0
        if self.can_id:
            try:
                can_id = parse_id(self.can_id)
            except ValueError as e:
                raise JobError("bad-request", f"{what}.can_id: {e}") from None
            full = CAN_EFF_MASK if can_id & CAN_EFF_FLAG else CAN_SFF_MASK
            if self.mask:
                try:
                    mask = int(self.mask.removeprefix("0x").removeprefix("0X").rstrip("xX"), 16)
                except ValueError:
                    raise JobError("bad-request", f"{what}.mask must be hex.") from None
                mask &= full
            else:
                mask = full
            mask |= CAN_EFF_FLAG | CAN_RTR_FLAG
        try:
            data = hex_bytes(self.data)
            dmask = hex_bytes(self.data_mask) if self.data_mask else b"\xff" * len(data)
        except ConfigError as e:
            raise JobError("bad-request", f"{what}: {e}") from None
        if len(dmask) != len(data):
            raise JobError("bad-request", f"{what}.data_mask must be as long as data.")
        if len(data) > 64:
            raise JobError("bad-request", f"{what}.data is at most 64 bytes.")
        return can_id, mask, data, dmask

    def describe_text(self) -> str:
        """For the log, the audit log and the file's comments (English)."""
        if self.kind == "frame":
            text = f"frame {self.can_id or 'any id'}"
            if self.mask:
                text += f"/{self.mask}"
            if self.data:
                text += f" data {self.data}" + (f"/{self.data_mask}" if self.data_mask else "")
            return text
        if self.kind == "error":
            return "error frame" + (f" ({', '.join(self.classes)})" if self.classes else "")
        if self.kind == "state":
            return "bus state " + (", ".join(self.states) if self.states else "change")
        if self.kind == "serial":
            return f"serial {self.mapping} {'regex' if self.regex else 'text'} {self.pattern!r}"
        if self.kind == "signal":
            return "signal " + ", ".join(f"{k}={v}" for k, v in sorted(self.signal.items()))
        return "external"

    def frame_test(self, bus_id: str) -> Optional[Callable[[Frame], Optional[str]]]:
        """A test of one frame for the kinds that look at frames (frame, error, signal),
        None for the others. JobError when a signal condition can't be used."""
        if self.kind == "frame":
            can_id, mask, data, dmask = self._frame_parts("trigger")
            n = len(data)
            want = bytes(a & b for a, b in zip(data, dmask, strict=True))
            label = self.describe_text()

            def frame(f: Frame) -> Optional[str]:
                if f.can_id & CAN_ERR_FLAG:
                    return None
                if can_id is not None and (f.can_id & mask) != (can_id & mask):
                    return None
                if n:
                    # (the bytes the frame has: a remote request has none, whatever length
                    # it asks for)
                    payload = f.data
                    if len(payload) < n:
                        return None
                    for i in range(n):
                        if payload[i] & dmask[i] != want[i]:
                            return None
                return label
            return frame
        if self.kind == "error":
            bits = _class_bits(self.classes)

            def error(f: Frame) -> Optional[str]:
                if not f.can_id & CAN_ERR_FLAG or (bits and not f.can_id & bits):
                    return None
                names = [name for bit, name in CLASS_NAMES.items() if f.can_id & bit]
                return "error frame (" + (", ".join(names) or "unspecified") + ")"
            return error
        if self.kind == "signal":
            hook = _signal_hook
            if hook is None:
                raise JobError("unavailable", "A signal trigger needs the CAN signals "
                               "(a database of the bus), which are not set up.")
            try:
                return hook(bus_id, dict(self.signal))
            except ValueError as e:
                raise JobError("bad-request", f"signal trigger: {e}") from None
        return None


# ---------------------------------------------------------------------------- the ring
def seq_at_time(hub: Any, ts_ns: int, until_seq: int) -> int:
    """The seq of the first frame in the ring stamped at or after ts_ns (time stamps rise
    with the seq, closely enough to search them), at most until_seq + 1."""
    first = hub.recent(0, 1)
    if not first:
        return until_seq + 1
    lo, hi = first[0].seq, until_seq + 1
    if first[0].ts >= ts_ns:
        return lo
    while lo < hi:
        mid = (lo + hi) // 2
        got = hub.recent(mid - 1, 1)
        if not got:
            hi = mid
            continue
        f = got[0]
        if f.seq > mid:      # it left the ring meanwhile
            lo = f.seq
            continue
        if f.ts < ts_ns:
            lo = mid + 1
        else:
            hi = mid
    return lo


def ring_frames(hub: Any, after_seq: int, until_seq: int = 0, *, start_ns: int = 0,
                end_ns: int = 0, missing: Optional[list[int]] = None) -> Iterator[list[Frame]]:
    """Chunks of the ring's frames with after_seq < seq <= until_seq (0: to its end), stamped
    within [start_ns, end_ns] (0: no limit; a scan ends one second past end_ns). Frames that
    left the ring before they were read are added up in missing[0]."""
    after = after_seq
    first = True
    while True:
        chunk = hub.recent(after, RING_CHUNK)
        if not chunk:
            return
        if missing is not None and chunk[0].seq > after + 1 and (after_seq > 0 or not first):
            missing[0] += chunk[0].seq - after - 1
        first = False
        out = []
        done = False
        for f in chunk:
            if until_seq and f.seq > until_seq:
                done = True
                break
            if end_ns and f.ts > end_ns:
                if f.ts > end_ns + 1_000_000_000:
                    done = True
                    break
                continue
            if f.ts >= start_ns:
                out.append(f)
        if out:
            yield out
        if done:
            return
        after = chunk[-1].seq


def bus_tag(bus: CanBusConfig) -> str:
    """The name of the bus in a file's lines (candump's interface, pcapng's): its adapter's
    channel (can0), else its name or id, without spaces."""
    tag = bus.adapter.channel or bus.name or bus.id
    return "".join(c for c in tag if not c.isspace()) or bus.id


def _format_gzip(d: dict[str, Any], w: str) -> tuple[str, bool]:
    """The format and gzip of a spec: a bad pair is refused before a format that needs a
    missing package (a bad request whatever is installed)."""
    fmt, gz = _text(d, "format", "candump", w), _bool(d, "gzip", False, w)
    if fmt == "blf" and gz:
        raise JobError("bad-request", "A BLF file is compressed already: switch gzip off.")
    return _format(fmt), gz


def _format(fmt: str) -> str:
    if fmt not in RECORD_FORMATS:
        raise JobError("bad-request", f"format must be one of {', '.join(RECORD_FORMATS)}.")
    if FORMATS[fmt].needs:
        try:
            import importlib.util
            missing = importlib.util.find_spec("can") is None
        except (ImportError, ValueError):
            missing = True
        if missing:
            raise JobError("unavailable", f"{FORMATS[fmt].title} files need python-can, "
                           "which is not installed.")
    return fmt


def export_ring(hub: Any, out: Any, fmt: str, *, start_ns: int = 0, end_ns: int = 0,
                after_seq: int = 0, until_seq: int = 0, filt: Optional[FrameFilter] = None,
                gz: bool = False, tag: str = "can0", description: str = "",
                notes: bool = True, python_can: bool = False,
                cancel: Optional[threading.Event] = None,
                progress: Optional[Callable[[int], None]] = None) -> dict[str, Any]:
    """Write what the ring holds (seq in (after_seq, until_seq], stamped in [start_ns,
    end_ns]; 0: no limit) through `filt` into `out` (a path or a binary file, left open) as
    `fmt`. Blocking (a worker thread). Returns {frames, first_seq, last_seq, first_ts,
    last_ts, missing (frames that left the ring before they were read), cancelled}."""
    filt = filt or FrameFilter()
    if fmt == "blf" and gz:
        raise ValueError("a BLF file is compressed already")
    asked_seq = after_seq > 0
    if start_ns and not after_seq:
        bound = until_seq or (1 << 62)
        after_seq = max(0, seq_at_time(hub, start_ns, bound) - 1)
    missing = [0]
    result: dict[str, Any] = {"frames": 0, "first_seq": 0, "last_seq": 0, "first_ts": 0,
                              "last_ts": 0, "missing": 0, "cancelled": False}
    raw: Any = None
    if isinstance(out, (str, os.PathLike)) and fmt != "blf":
        raw = out = open(out, "wb")  # (closed below)
    gzf = gzip_module.GzipFile(mode="wb", fileobj=out) if gz else None
    opts: dict[str, Any] = {}
    if fmt == "candump" and python_can:
        opts["raw_dlc"] = False
    if fmt == "csv" and python_can:
        opts["dialect"] = "python-can"
    if fmt == "pcapng" and description:
        opts["descriptions"] = {tag: description}
    target: Any = gzf if gzf is not None else out
    # (the header comes with the first frame, whose time the file's relative times count
    # from; a note before it waits for it; with no frame at all, close() writes it)
    try:
        writer = open_writer(fmt, target, buses=[tag], **opts)
    except BaseException:   # (an open file can't be removed on Windows)
        with contextlib.suppress(Exception):
            if gzf is not None:
                gzf.close()
        if raw is not None:
            with contextlib.suppress(Exception), raw:
                raw.truncate(0)     # (gzip's header: nothing is in the file)
        raise
    try:
        oldest = hub.recent(0, 1)
        if notes and not python_can and oldest and (
                (asked_seq and after_seq + 1 < oldest[0].seq)
                or (start_ns and oldest[0].ts > start_ns)):
            writer.note(f"ser2netweb: the ring held frames from seq {oldest[0].seq} "
                        f"({oldest[0].ts / 1e9:.6f}) on")
        for chunk in ring_frames(hub, after_seq, until_seq, start_ns=start_ns, end_ns=end_ns,
                                 missing=missing):
            if cancel is not None and cancel.is_set():
                result["cancelled"] = True
                break
            kept = filt.keep(chunk)
            if not kept:
                continue
            writer.write(kept, tag)
            if not result["first_seq"]:
                result["first_seq"], result["first_ts"] = kept[0].seq, kept[0].ts
            result["last_seq"], result["last_ts"] = kept[-1].seq, kept[-1].ts
            result["frames"] += len(kept)
            if progress is not None:
                progress(result["frames"])
        if missing[0] and notes and not python_can:
            writer.note(f"ser2netweb: {missing[0]} frame(s) left the ring before they were "
                        "exported")
    finally:
        _close_files(writer, gzf, raw)
    result["missing"] = missing[0]
    return result


# ---------------------------------------------------------------------------- recording
CMD = "record"    # a HubPort event of a recording's own (in turn with the frames)


class _Recording:
    """What a capture and the continuous trace share: the frames of a hub session
    (jobs.HubPort; it drops what does not fit and counts it) written in order into
    TraceFiles, a gap the port left (found by the sequence numbers) filled from the ring
    while it still has those frames and the rest counted as lost and said in the file,
    paused while the disk is almost full. Commands (start, fire, stop) come through the
    port too (CMD events), in turn with the frames delivered before them."""

    TICK_S = 0.25
    FLUSH_S = 1.0
    RETRY_S = 5.0

    def _setup(self, hub: Any, files: TraceFiles, filt: FrameFilter,
               log: Optional[logging.Logger], what: str) -> None:
        self.rec_hub = hub
        self.files = files
        self.filter = filt
        self.log = log
        self.what = what               # for the log: "capture c3 of lab"
        self.rec_port: Optional[HubPort] = None
        self.recording = False         # frames are written (else only looked at)
        self.written = 0               # frames written
        self.lost = 0                  # frames not recorded (and said so)
        self.recovered = 0             # frames taken from the ring after the port dropped them
        self.paused = ""               # why nothing is written now ("" while it is)
        self.write_error = ""
        self.hub_gone = ""             # the hub closed the session (it stopped)
        self._paused_lost = 0          # frames lost since a write failed (noted at the next)
        self._failing = ""             # why the last write failed ("" since one went through)
        self._said = ""                # the reason the log has of the failure under way
        self._retry_at = 0.0
        self._flush_at = 0.0
        self._last_seq = 0             # the last frame handled (live or from the ring)
        self._quit = threading.Event()

    def _command(self, what: str, **data: Any) -> None:
        port = self.rec_port
        if port is not None:
            port.event(CMD, {"what": what, **data})

    def _loop(self, halt: threading.Event) -> None:
        """Takes and handles what the port has until the recording ends (or `halt`)."""
        port = self.rec_port
        if port is None:
            return
        try:
            while not self._quit.is_set() and not halt.is_set():
                for item in port.take(self.TICK_S, halt):
                    self._handle(item)
                    if self._quit.is_set() or halt.is_set():
                        break
                if not self._quit.is_set() and not halt.is_set():
                    self._tick()
        finally:
            before = self.files.frames
            try:
                self.files.close()
            except OSError as e:
                self._write_failed(e, before)

    # ------------------------------------------------------------------ for subclasses
    def _frames(self, frames: list[Frame]) -> None:
        self._write(frames)

    def _event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "closed":
            self.hub_gone = str(data.get("reason") or "closed")
            self._quit.set()

    def _do(self, data: dict[str, Any]) -> None:
        if data.get("what") == "stop":
            self._quit.set()

    def _tick(self) -> None:
        now = time.monotonic()
        if self.paused and self.files.resuming and now >= self._retry_at:
            self._look_for_room()
        if now >= self._flush_at:
            self._flush_at = now + self.FLUSH_S
            before = self.files.frames
            try:
                self.files.flush()
                self.files.tick()
            except OSError as e:
                self._write_failed(e, before)

    # ------------------------------------------------------------------ frames
    def _handle(self, item: tuple[Any, ...]) -> None:
        if item[0] == "frames":
            if item[1]:
                frames = self._continue(item[1])
                if frames:
                    self._frames(frames)
        elif item[1] == CMD:
            self._do(item[2])
        else:
            self._event(item[1], item[2])

    def _continue(self, batch: list[Frame]) -> list[Frame]:
        """The frames of a batch after the last handled one; while recording, a gap before
        them (frames the port dropped) is filled from the ring."""
        last = self._last_seq
        if last and batch[0].seq <= last:
            batch = [f for f in batch if f.seq > last]
            if not batch:
                return []
        first = batch[0].seq
        if last and first > last + 1 and self.recording:
            batch = self._from_ring(last, first - 1) + batch
        self._last_seq = batch[-1].seq
        return batch

    def _from_ring(self, after: int, upto: int) -> list[Frame]:
        """Frames after..upto the ring still has; the others are counted as lost."""
        got: list[Frame] = []
        for chunk in ring_frames(self.rec_hub, after, upto):
            got += chunk
        self.recovered += len(got)
        lost = upto - after - len(got)
        if lost > 0:
            self._lost(lost, "the recording could not keep up and the ring no longer had them")
        return got

    def _catch_up(self, end_ns: int = 0) -> None:
        """Writes what the ring has after the last handled frame (up to end_ns): frames the
        port dropped at the end of a recording."""
        if not self._last_seq:
            return
        missing, said = [0], 0
        why = "the recording could not keep up and the ring no longer had them"
        for chunk in ring_frames(self.rec_hub, self._last_seq, 0, end_ns=end_ns,
                                 missing=missing):
            if missing[0] > said:
                self._lost(missing[0] - said, why)
                said = missing[0]
            self.recovered += len(chunk)
            self._last_seq = chunk[-1].seq
            self._write(chunk)
        if missing[0] > said:
            self._lost(missing[0] - said, why)

    def _write(self, frames: list[Frame]) -> None:
        kept = self.filter.keep(frames)
        if not kept:
            return
        if self.paused and time.monotonic() < self._retry_at:
            self._paused_lost += len(kept)
            return
        failing = self._failing
        wanted = self.files.frames + len(kept)
        try:
            if failing:      # (tried again: one note for all that is missing)
                self.files.gap = (self._paused_lost, f"{failing} meanwhile")
            self.files.write(kept)
            if failing:      # (a write only fills a buffer: this says whether it works)
                self.files.flush()
        except OSError as e:
            self._write_failed(e, wanted)
            return
        self.written = self.files.frames
        if failing:
            self._written_again()

    def _lost(self, count: int, why: str) -> None:
        if self._failing:   # (said in the file when it is written again, with the others)
            self._paused_lost += count
            return
        self.lost += count
        before = self.files.frames
        try:
            self.files.lost(count, why)
        except OSError as e:
            self._write_failed(e, before)

    def _write_failed(self, e: OSError, wanted: int) -> None:
        """A write, a flush or a close failed; `wanted`: the frames that would be written
        had it gone well. Those that are not are lost (TraceFiles.frames: also frames of
        before that were still in a buffer)."""
        low = isinstance(e, storage.LowSpace)
        reason = (e.strerror if e.strerror else str(e)) or type(e).__name__
        self.paused = self._failing = "the disk was almost full" if low \
            else "the file could not be written"
        self.write_error = reason
        self.written = self.files.frames
        self._paused_lost += max(0, wanted - self.written)
        self.files.resuming = low
        self._retry_at = time.monotonic() + self.RETRY_S
        said = self.paused if low else reason
        if self.log is not None and said != self._said:   # (a reason that lasts: once)
            self.log.warning("CAN %s: not written (%s); trying again every %g s", self.what,
                             reason, self.RETRY_S)
        self._said = said

    def _look_for_room(self) -> None:
        """Paused below the free-space floor: over once there is room (another failure is
        only over when a frame could be written: _write)."""
        try:
            storage.check_space(self.files.folder, resuming=True)
        except storage.LowSpace:
            self._retry_at = time.monotonic() + self.RETRY_S
            return
        self.paused = self.write_error = ""
        self._retry_at = 0.0

    def _written_again(self) -> None:
        missing, self._paused_lost = self._paused_lost, 0
        self.lost += missing
        self.paused = self.write_error = self._failing = self._said = ""
        if self.log is not None:
            self.log.info("CAN %s: written again (%d frame(s) missing)", self.what, missing)

    def _stats(self) -> dict[str, Any]:
        port = self.rec_port
        return {"frames": self.written, "lost": self.lost + self._paused_lost,
                "recovered": self.recovered, "port_dropped": port.lost if port else 0,
                "paused": self.paused, "write_error": self.write_error,
                "files": list(self.files.files), "file": os.path.basename(self.files.path),
                "bytes": self.files.size, "format": self.files.fmt, "gzip": self.files.gz}


# ---------------------------------------------------------------------------- captures
@dataclass
class CaptureSpec:
    """What a capture records (Capture). start None: at once; stop None: post_s after the
    start (None: until it is stopped); with a stop trigger, post_s after that (None: 0).
    pre_s: the time before the start taken from the ring."""
    label: str = "capture"
    format: str = "candump"
    gzip: bool = False
    notes: bool = True
    python_can: bool = False       # candump without raw DLC and comments; CSV python-can's
    start: Optional[Trigger] = None
    stop: Optional[Trigger] = None
    pre_s: float = 0.0
    post_s: Optional[float] = None
    max_s: float = 86400.0         # the longest it records (0: no limit)
    max_mb: float = 1024.0         # the most it writes (0: no limit)
    arm_timeout_s: float = 0.0     # not triggered within this: it ends (0: it waits)
    rotate_mb: float = 0.0         # a new file after this many MB (0: never)
    rotate_minutes: float = 0.0
    filter: FrameFilter = field(default_factory=FrameFilter)

    KEYS = ("label", "format", "gzip", "notes", "python_can", "start", "stop", "pre_s",
            "post_s", "max_s", "max_mb", "arm_timeout_s", "rotate_mb", "rotate_minutes",
            "filter")

    @classmethod
    def from_dict(cls, d: Any) -> CaptureSpec:
        with WORKER:       # (one process for the expressions of both triggers)
            return cls._read(_known_keys(d, cls.KEYS, "capture"))

    @classmethod
    def _read(cls, d: dict[str, Any]) -> CaptureSpec:
        w = "capture"
        fmt, gz = _format_gzip(d, w)
        spec = cls(
            label=safe_label(_text(d, "label", "capture", w, 64), "capture"),
            format=fmt, gzip=gz, notes=_bool(d, "notes", True, w),
            python_can=_bool(d, "python_can", False, w),
            start=Trigger.from_dict(d["start"], "capture.start") if d.get("start") else None,
            stop=Trigger.from_dict(d["stop"], "capture.stop") if d.get("stop") else None,
            pre_s=_number(d, "pre_s", 0.0, w, 0, PRE_MAX_S) or 0.0,
            post_s=_number(d, "post_s", None, w, 0, POST_MAX_S, none=True),
            max_s=_number(d, "max_s", 86400.0, w, 0, POST_MAX_S) or 0.0,
            max_mb=_number(d, "max_mb", 1024.0, w, 0, 1024.0 * 1024) or 0.0,
            arm_timeout_s=_number(d, "arm_timeout_s", 0.0, w, 0, POST_MAX_S) or 0.0,
            rotate_mb=_number(d, "rotate_mb", 0.0, w, 0, 4096) or 0.0,
            rotate_minutes=_number(d, "rotate_minutes", 0.0, w, 0, 7 * 1440) or 0.0,
            filter=FrameFilter.from_dict(d.get("filter"), "capture.filter"))
        return spec

    def to_dict(self) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in self.KEYS}
        d["start"] = self.start.to_dict() if self.start is not None else None
        d["stop"] = self.stop.to_dict() if self.stop is not None else None
        d["filter"] = self.filter.to_dict()
        return d


class Capture(Job, _Recording):
    """A recording of one bus, started and stopped by hand or by triggers (CaptureSpec), a
    job of the bus (jobs.Job: started by JobRegistry.add, status(), cancel()).

    While it waits for its start trigger its result says phase "armed", then "recording";
    stop() ends it as done, cancel() as cancelled (the files written are kept either way). A
    trigger found in a frame is placed at that frame; one from an event (a state change,
    fire()) at the moment it stands for. Pre-trigger frames come from the ring, as far back
    as it holds them (`pre_from_ring` says how many seconds it had)."""

    kind = "capture"
    Params = CaptureSpec
    transmits = False
    EARLY_STOPS = 64               # matches of the stop text remembered while it is armed
    ORDER_NS = 50_000_000          # a stop text this much before the trigger is not its end
    OLD_CLOCK_MARGIN_NS = 100_000_000
    PORT_FRAMES = INBOX_FRAMES     # frames its session holds for its thread

    def __init__(self, hub: Any, params: Any = None, *, user: str, role: str, peer: str = "",
                 audit: Optional[Callable[[str, str, str, str], None]] = None,
                 folder: str = "", log: Optional[logging.Logger] = None) -> None:
        spec = params if isinstance(params, CaptureSpec) else CaptureSpec.from_dict(params)
        Job.__init__(self, hub, spec, user=user, role=role, peer=peer, audit=audit)
        bus: CanBusConfig = hub.bus
        try:
            files = TraceFiles(folder, bus.id, spec.label, spec.format, gz=spec.gzip,
                               rotate_bytes=spec.rotate_mb * MB,
                               rotate_s=spec.rotate_minutes * 60, bus_tag=bus_tag(bus),
                               description=bus.label(), notes=spec.notes,
                               python_can=spec.python_can)
        except ValueError as e:
            raise JobError("bad-request", str(e)) from None
        self._setup(hub, files, spec.filter, log, f"capture {self.id} of {bus.label()}")
        self.spec = spec
        self.folder = folder
        self._start_test: Optional[Callable[[Frame], Optional[str]]] = None
        self._stop_test: Optional[Callable[[Frame], Optional[str]]] = None
        self.trigger: Optional[dict[str, Any]] = None       # what started it
        self.stop_trigger: Optional[dict[str, Any]] = None  # what ends it
        self.pre_frames = 0
        self.pre_from_ring = 0.0
        self.end_reason = ""
        self.stopped_by = ""
        self._end_at = 0               # ns: the last frame time recorded (0: open)
        self._clock = 0                # the wall clock less the steady one as _end_at counts
        self._old_clock = 0            # frames up to this time are of before a step back
        self._began_clock = 0          # the same difference of clocks when it was triggered
        # matches of the stop text while armed: (ts, that difference then, detail). One may
        # come before the start it follows (another thread or the bus brings that)
        self._early: deque[tuple[int, int, str]] = deque(maxlen=self.EARLY_STOPS)
        self._began_mono = 0.0
        self._armed_mono = 0.0
        self._link_state = ""
        self.watchers: list[Any] = []  # what feeds it external triggers (SerialTrigger)

    # ------------------------------------------------------------------ the job
    def check(self) -> None:
        super().check()
        if ROLE_RANK.get(self.role, 0) < 1:
            raise JobError("not-allowed", "A capture writes files on the server: it needs "
                           "the operator role.")
        if not self.folder:
            raise JobError("bad-request", "A capture needs the folder of the traces.")

    def prepare(self) -> None:
        bus_id = getattr(self.hub.bus, "id", "")
        self._start_test = self.spec.start.frame_test(bus_id) if self.spec.start else None
        self._stop_test = self.spec.stop.frame_test(bus_id) if self.spec.stop else None
        link = getattr(self.hub, "link", None)
        if link is not None:
            state = getattr(link(), "state", "")
            self._link_state = state if state in STATES else ""
        self.rec_port = self.port(kind="job", may_tx=False, want_own=True, want_errors=True,
                                  max_frames=self.PORT_FRAMES)
        self._armed_mono = time.monotonic()
        if self.spec.start is None:
            self._command("start", ts=time.time_ns(), detail="started")
        self._publish()

    def run(self) -> None:
        self._loop(self._stop)
        for w in list(self.watchers):
            try:
                w.stop()
            except Exception:
                pass
        if self.hub_gone:
            port = self.rec_port
            if not self.recording:
                raise JobError("closed", "The CAN bus stopped before the capture was "
                               "triggered.")
            self.end_reason = self.end_reason or "the CAN bus stopped"
            if port is not None:     # (what it recorded is a result, not an error)
                self.drop_port(port)
        if self._stop.is_set() and not self.end_reason:
            self.end_reason = "cancelled"
        self._publish()
        if self.log is not None:
            self.log.info("CAN %s ended (%s): %d frame(s), %d lost, files %s", self.what,
                          self.end_reason or "done", self.written,
                          self.lost + self._paused_lost, ", ".join(self.files.files) or "none")

    def summary(self) -> str:
        if not self.recording:
            return _("Waiting for its trigger.") if not self.finished else \
                _("It was not triggered.")
        return ngettext("{0} frame recorded.", "{0} frames recorded.",
                        self.written).format(self.written)

    def fire(self, reason: str = "external", detail: str = "", user: str = "",
             ts: Optional[int] = None, role: str = "") -> None:
        """An external trigger (the API, a serial match, a timeline rule): starts an armed
        capture (whatever its start trigger), or ends a running one that has a stop
        trigger. `ts`: the moment it stands for (time.time_ns(), default now): the
        pre-trigger time counts back from it. `role` "start" / "stop": it is that trigger
        of the capture's own, which does only the one (the stop text of an armed capture
        ends it when a trigger of before it is still to come)."""
        detail = (detail or user).encode("utf-8", "backslashreplace").decode("utf-8")
        self._command("fire", reason=reason, ts=ts or time.time_ns(), detail=detail,
                      role=role, late=bool(ts))

    def stop(self, user: str = "") -> None:
        """Ends the recording now as done (what the ring has up to now is written first)."""
        if user:
            self.stopped_by = user
        self._command("stop", ts=time.time_ns(), detail=user)

    def _release(self, hub: EndedHub) -> None:
        super()._release(hub)
        self.rec_hub = hub
        self.watchers = []
        self._start_test = self._stop_test = None

    # ------------------------------------------------------------------ the thread
    def _publish(self) -> None:
        with self._lock:
            self.result_data = {
                "phase": "recording" if self.recording else "armed", "trigger": self.trigger,
                "stop_trigger": self.stop_trigger, "pre_frames": self.pre_frames,
                "pre_from_ring": self.pre_from_ring, "end_reason": self.end_reason,
                "stopped_by": self.stopped_by, **self._stats()}
        self.progress(self.written)

    def _tick(self) -> None:
        super()._tick()
        self._publish()
        if self._quit.is_set():
            return
        now = time.monotonic()
        if not self.recording:
            timeout = self.spec.arm_timeout_s
            if timeout and now - self._armed_mono >= timeout:
                self._finish("not triggered")
            return
        self._follow_clock()
        if self._end_at and time.time_ns() > self._end_at + 300_000_000:
            self._catch_up(self._end_at)
            self._finish("post-trigger time over" if self.stop_trigger is None
                         else "stop trigger")
        elif self.spec.max_s and now - self._began_mono >= self.spec.max_s:
            self._catch_up()
            self._finish("max_s reached")
        else:
            self._check_size()

    def _frames(self, frames: list[Frame]) -> None:
        if not self.recording:
            frames = self._armed(frames)
            if not frames:
                return
        self._record_frames(frames)

    def _hit(self, f: Frame, trigger: Trigger,
             test: Optional[Callable[[Frame], Optional[str]]]) -> Optional[str]:
        """Whether a frame fires a trigger (its test; a "state" one in error frames)."""
        hit = test(f) if test is not None else None
        if f.can_id & CAN_ERR_FLAG:
            state = reported_state(f.can_id, f.data)
            if state:
                if trigger.kind == "state":
                    if self._state_entered(state, trigger):
                        hit = hit or f"bus state {state}"
                else:
                    self._link_state = state
        return hit

    def _armed(self, frames: list[Frame]) -> list[Frame]:
        """Looks for the start trigger; the frames from the one that fired it on."""
        start = self.spec.start
        if start is None:
            return []
        test = self._start_test
        if test is None and start.kind != "state":
            return []
        for i, f in enumerate(frames):
            hit = self._hit(f, start, test)
            if hit:
                self._triggered(f.ts, f.seq - 1, hit, f.seq)
                return frames[i:]
        return []

    def _state_entered(self, state: str, trigger: Trigger) -> bool:
        before, self._link_state = self._link_state, state
        if state == before or (not before and not trigger.states):
            return False
        return not trigger.states or state in trigger.states

    def _record_frames(self, frames: list[Frame]) -> None:
        """Writes frames up to the end time; looks for the stop trigger."""
        stop = self.spec.stop
        if stop is not None and self.stop_trigger is None:
            for i, f in enumerate(frames):
                hit = self._hit(f, stop, self._stop_test)
                if hit:
                    self._write(frames[:i + 1])
                    self._stop_at(f.ts, hit, f.seq)
                    frames = frames[i + 1:]
                    break
            if self._quit.is_set():
                return
        if self._end_at:
            self._follow_clock()
            old = (time.time_ns() + 1_000_000_000, self._old_clock)
            cut = next((i for i, f in enumerate(frames) if f.ts > self._end_at
                        and not old[0] < f.ts <= old[1]), len(frames))
            self._write(frames[:cut])
            if cut < len(frames):
                self._finish("post-trigger time over" if self.stop_trigger is None
                             else "stop trigger")
                return
        else:
            self._write(frames)
        self._check_size()

    def _end_after(self, ts: int, seconds: float) -> None:
        """The recording ends `seconds` after ts, by the steady clock (_follow_clock)."""
        self._end_at = ts + int(seconds * 1e9)
        self._clock = _wall_less_steady()

    def _follow_clock(self) -> None:
        """The end is a time of the wall clock, as the frames have: when that is set while
        the capture runs, the end moves with it."""
        if not self._end_at:
            return
        step = _clock_step(self._clock)
        if not step:
            return
        self._end_at += step
        self._clock += step
        if step < 0:       # (frames stamped before the step may still come; `step` is off by
            # up to a tick of the steady clock, 16 ms on Windows, and no frame of the new
            # clock is near that time)
            self._old_clock = time.time_ns() - step + self.OLD_CLOCK_MARGIN_NS

    def _triggered(self, ts: int, last_before: int, detail: str, seq: int = 0,
                   late: bool = False) -> None:
        """Starts recording at time ts: the pre-trigger frames from the ring first (frames
        up to seq last_before; 0: as far as the ring goes, the live ones after it are told
        by their seq; but with `seq`, the frame that is the trigger, there is none before
        it). `late`: ts is a moment that passed before the capture was told: the frames
        since then come from the ring too."""
        self.trigger = {"kind": self.spec.start.kind if self.spec.start else "manual",
                        "detail": detail, "ts": str(ts), "seq": seq}
        self.recording = True
        self._began_mono = time.monotonic()
        self._began_clock = _wall_less_steady()
        if self.spec.post_s is not None and self.spec.stop is None:
            self._end_after(ts, self.spec.post_s)
        for stop_ts, clock, text in self._early:
            stop_ts += _clock_step(clock)
            if stop_ts > ts:       # (written up to there, then _tick or a later frame ends it)
                self._set_end(stop_ts, text)
                break
        self._early.clear()
        if self.log is not None:
            self.log.info("CAN %s: triggered (%s)", self.what, detail)
        pre = int(self.spec.pre_s * 1e9)
        if pre or late:
            want_from = ts - pre
            upto = max(0, last_before)
            count = 0
            if upto or not seq:
                start_seq = seq_at_time(self.rec_hub, want_from, upto or (1 << 62))
                for chunk in ring_frames(self.rec_hub, start_seq - 1, upto,
                                         start_ns=want_from):
                    self._last_seq = max(self._last_seq, chunk[-1].seq)
                    n = len(chunk) if seq else next(
                        (i for i, f in enumerate(chunk) if f.ts >= ts), len(chunk))
                    count += n
                    self._write(chunk[:n])
                    if n < len(chunk):      # (after the trigger: they may end it, too)
                        self._record_frames(chunk[n:])
                    if self._quit.is_set():
                        break
            self.pre_frames = count
            first = self.rec_hub.recent(0, 1) if pre else []
            if first and first[0].ts > want_from:     # the ring does not reach that far back
                self.pre_from_ring = max(0.0, (ts - first[0].ts) / 1e9)
                self._note(f"ser2netweb: pre-trigger time {self.spec.pre_s:g} s asked, "
                           f"the ring had {self.pre_from_ring:.3f} s")
            else:
                self.pre_from_ring = self.spec.pre_s
        self._last_seq = max(self._last_seq, last_before)
        self._publish()

    def _note(self, text: str) -> None:
        before = self.files.frames
        try:
            self.files.note(text)
        except OSError as e:
            self._write_failed(e, before)

    def _set_end(self, ts: int, detail: str, seq: int = 0) -> None:
        self.stop_trigger = {"kind": self.spec.stop.kind if self.spec.stop else "manual",
                             "detail": detail, "ts": str(ts), "seq": seq}
        self._end_after(ts, self.spec.post_s or 0.0)

    def _stop_at(self, ts: int, detail: str, seq: int = 0) -> None:
        self._set_end(ts, detail, seq)
        if not self.spec.post_s:
            self._finish("stop trigger")

    def _event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "closed":
            super()._event(kind, data)
            return
        if kind != "state":
            return
        state = (data.get("link") or {}).get("state") or ""
        if state not in STATES:
            return
        trig = self.spec.stop if self.recording else self.spec.start
        if trig is None or trig.kind != "state" or (self.recording and self.stop_trigger):
            self._link_state = state
            return
        if self._state_entered(state, trig):
            now = time.time_ns()
            if self.recording:
                self._stop_at(now, f"bus state {state}", self._last_seq)
            else:
                self._triggered(now, self._last_seq, f"bus state {state}", 0)

    def _do(self, data: dict[str, Any]) -> None:
        what, ts, detail = data.get("what"), int(data.get("ts") or 0), str(data.get("detail") or "")
        if what == "stop":
            if self.recording:
                self._catch_up(self._end_at)
            self._finish(f"stopped by {detail}" if detail else "stopped")
        elif what == "start":
            self._triggered(ts, self._last_seq, detail or "started", 0)
        elif what == "fire":
            reason = str(data.get("reason") or "external")
            text = f"{reason}: {detail}" if detail else reason
            role = data.get("role") or ""
            if not self.recording:
                if role == "stop":
                    self._early.append((ts, _wall_less_steady(), text))
                else:
                    self._triggered(ts, self._last_seq, text, 0, bool(data.get("late")))
            elif self.stop_trigger is None and self.spec.stop is not None and role != "start":
                if role == "stop" and self.trigger is not None and ts + self.ORDER_NS < \
                        int(self.trigger["ts"]) + _clock_step(self._began_clock):
                    return       # (a text of before the trigger, told late)
                self._catch_up(ts)
                self._stop_at(ts, text, self._last_seq)

    def _check_size(self) -> None:
        if self.spec.max_mb and self.files.size >= self.spec.max_mb * MB:
            self._finish("max_mb reached")

    def _finish(self, reason: str) -> None:
        if not self._quit.is_set():
            self.end_reason = reason
        self._quit.set()


def _wall_less_steady() -> int:
    """ns the wall clock is ahead of a clock no step of it changes (clockwatch)."""
    return time.time_ns() - int(clockwatch.steady() * 1e9)


def _clock_step(before: int) -> int:
    """ns the wall clock was set by since _wall_less_steady() was `before` (0: it was not,
    but for the small corrections of a time service)."""
    step = _wall_less_steady() - before
    return step if abs(step) >= 500_000_000 else 0


# ---------------------------------------------------------------------------- the trace
class ContinuousTrace(_Recording):
    """The bus's continuous trace (record.trace; extras.BusExtras runs it beside the hub):
    every frame, rotated and kept as the bus's record settings say (retention by
    record.keep_days and keep_mb also at each new file). `busy`: the paths being written
    or replayed now (RecordManager.busy_files: the files of captures, exports and replays
    of the bus, which share its folder), left alone by that retention."""

    def __init__(self, hub: Any, bus: CanBusConfig, folder: str, *,
                 log: Optional[logging.Logger] = None,
                 busy: Optional[Callable[[], Iterable[str]]] = None) -> None:
        r = bus.record
        fmt = r.format if r.format in RECORD_FORMATS else "candump"
        gz = bool(r.gzip is True)
        self.fallback = ""
        if fmt == "blf":
            try:
                _format("blf")
            except JobError as e:
                self.fallback = f"{e.detail} The trace is written as a candump log."
                fmt = "candump"
            gz = False
        self.bus_id = bus.id
        self.settings = dataclasses.replace(r)
        self.started = time.time()
        self.busy = busy
        files = TraceFiles(folder, bus.id, "trace", fmt, gz=gz,
                           rotate_bytes=max(0.01, float(r.rotate_mb or 64)) * MB,
                           rotate_s=max(0.0, float(r.rotate_minutes or 0)) * 60,
                           bus_tag=bus_tag(bus), description=bus.label(),
                           on_new_file=self._new_file, names=TRACE_FILES_NAMED)
        self._setup(hub, files, FrameFilter(), log, f"trace of {bus.label()}")
        self.recording = True
        self.stop_seq = 0        # the bus's last frame when it was told to stop
        self.ended = threading.Event()
        self._halt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> ContinuousTrace:
        if self.fallback and self.log is not None:
            self.log.warning("CAN trace: %s", self.fallback)
        self.rec_port = HubPort(self.rec_hub, user="record", role="operator", kind="job",
                                may_tx=False, want_own=True, want_errors=True)
        self._thread = threading.Thread(target=self._run, name=f"can-trace-{self.bus_id}",
                                        daemon=True)
        self._thread.start()
        if self.log is not None:
            self.log.info("continuous trace on (%s%s, a new file after %g MB%s)",
                          self.files.fmt, ", gzip" if self.files.gz else "",
                          self.files.rotate_bytes / MB,
                          f" or {self.files.rotate_s / 60:g} min" if self.files.rotate_s else "")
        return self

    def follow(self, before: ContinuousTrace) -> None:
        """Goes on after the last frame of the bus's trace `before`, which was told to stop
        (other settings): what came since is taken from the ring. Before start()."""
        self._last_seq = before._last_seq if before.ended.is_set() else before.stop_seq

    def stop(self, timeout: float = 2.0) -> bool:
        """Writes what is queued, closes the file; False when that took longer."""
        self.stop_seq = int(getattr(self.rec_hub, "last_seq", lambda: 0)())
        self._command("stop")
        t = self._thread
        if t is not None:
            t.join(timeout)
            return not t.is_alive()
        return True

    def _run(self) -> None:
        try:
            self._loop(self._halt)
        except Exception:
            if self.log is not None:
                self.log.exception("CAN %s failed", self.what)
        finally:
            port = self.rec_port
            if port is not None:
                port.close()
            self.ended.set()
            if self.log is not None:
                self.log.info("continuous trace off: %d frame(s) written, %d lost",
                              self.written, self.lost + self._paused_lost)

    def _new_file(self, path: str) -> None:
        r = self.settings
        if not r.keep_days and not r.keep_mb:
            return
        busy = [path]
        if self.busy is not None:
            try:
                busy += self.busy()
            except Exception as e:  # (not knowing them, it deletes nothing: maintenance will)
                if self.log is not None:
                    self.log.warning("trace retention skipped: the files in use are not "
                                     "known (%r)", e)
                return
        try:
            gone = prune_bus_files(self.files.folder, self.bus_id,
                                   max_age_s=float(r.keep_days or 0) * 86400.0,
                                   max_bytes=float(r.keep_mb or 0) * MB, busy=tuple(busy))
        except OSError:
            gone = []
        if gone and self.log is not None:
            self.log.info("trace retention: deleted %s", ", ".join(gone))

    def describe(self) -> dict[str, Any]:
        return {"state": "stopped" if self.ended.is_set() else "running",
                "since": self.started, "warning": self.fallback, **self._stats()}


# ---------------------------------------------------------------------------- exports
@dataclass
class ExportSpec:
    """What an export of the ring takes: a window of time (start_ns .. end_ns, or the last
    last_s seconds) or of sequence numbers (after_seq .. until_seq); 0: no limit."""
    label: str = "export"
    format: str = "candump"
    gzip: bool = False
    notes: bool = True
    python_can: bool = False
    start_ns: int = 0
    end_ns: int = 0
    last_s: float = 0.0
    after_seq: int = 0
    until_seq: int = 0
    filter: FrameFilter = field(default_factory=FrameFilter)

    KEYS = ("label", "format", "gzip", "notes", "python_can", "start_ns", "end_ns", "last_s",
            "after_seq", "until_seq", "filter")

    @classmethod
    def from_dict(cls, d: Any) -> ExportSpec:
        d = _known_keys(d, cls.KEYS, "export")
        w = "export"
        ints = {}
        for key in ("start_ns", "end_ns", "after_seq", "until_seq"):
            value = d.get(key, 0)
            if isinstance(value, str):
                value = digits(value)     # (ns as text, as the JSON frames have them)
                value = -1 if value is None else value
            if value is None:
                value = 0
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise JobError("bad-request", f"{w}.{key} must be a whole number >= 0.")
            if value >= TIME_LIMIT_NS:
                raise JobError("bad-request", f"{w}.{key} is too large.")
            ints[key] = value
        fmt, gz = _format_gzip(d, w)
        spec = cls(label=safe_label(_text(d, "label", "export", w, 64), "export"),
                   format=fmt, gzip=gz, notes=_bool(d, "notes", True, w),
                   python_can=_bool(d, "python_can", False, w),
                   last_s=_number(d, "last_s", 0.0, w, 0, 30 * 86400.0) or 0.0,
                   filter=FrameFilter.from_dict(d.get("filter"), "export.filter"), **ints)
        return spec

    def to_dict(self) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in self.KEYS}
        d["filter"] = self.filter.to_dict()
        for key in ("start_ns", "end_ns"):
            d[key] = str(d[key])
        return d


class ExportJob(Job):
    """An export of the ring (export_ring), a job of the bus: into a new trace file of the
    bus (traces/can; operators), or into `out`, a binary file of the caller (a download;
    viewers too)."""

    kind = "export"
    Params = ExportSpec
    transmits = False

    def __init__(self, hub: Any, params: Any = None, *, user: str, role: str, peer: str = "",
                 audit: Optional[Callable[[str, str, str, str], None]] = None,
                 folder: str = "", out: Any = None,
                 log: Optional[logging.Logger] = None) -> None:
        spec = params if isinstance(params, ExportSpec) else ExportSpec.from_dict(params)
        super().__init__(hub, spec, user=user, role=role, peer=peer, audit=audit)
        self.spec = spec
        self.folder = folder
        self.out = out
        self.log = log
        self.path = ""

    def check(self) -> None:
        # (not Job.check(): it only reads what the hub keeps, also while the adapter is away)
        if getattr(self.hub, "state", "") == "stopped":
            raise JobError("stopped", "The bus is not running.")
        if self.out is None and ROLE_RANK.get(self.role, 0) < 1:
            raise JobError("not-allowed", "Saving an export on the server needs the operator "
                           "role.")
        if self.out is None and not self.folder:
            raise JobError("bad-request", "An export needs the folder of the traces.")

    def run(self) -> None:
        spec = self.spec
        bus: CanBusConfig = self.hub.bus
        start_ns, end_ns = spec.start_ns, spec.end_ns
        if spec.last_s and not start_ns:
            end = end_ns or time.time_ns()
            start_ns = end - int(spec.last_s * 1e9)
        out = self.out
        try:
            if out is None:
                os.makedirs(self.folder, mode=0o700, exist_ok=True)
                storage.check_space(self.folder)
                first = self.hub.recent(0, 1)
                ts = start_ns or (first[0].ts if first else time.time_ns())
                self.path, made = create_trace_file(self.folder, bus.id, spec.label,
                                                    spec.format, gz=spec.gzip, ts_ns=ts)
                made.close()     # (its name is taken: export_ring opens it by its path)
                out = self.path
            with self._lock:
                self.result_data = {"files": [os.path.basename(self.path)] if self.path
                                    else [], "frames": 0}
            result = export_ring(
                self.hub, out, spec.format, start_ns=start_ns, end_ns=end_ns,
                after_seq=spec.after_seq, until_seq=spec.until_seq, filt=spec.filter,
                gz=spec.gzip, tag=bus_tag(bus), description=bus.label(), notes=spec.notes,
                python_can=spec.python_can, cancel=self._stop, progress=self._frames_done)
        except FormatUnavailable as e:
            self._drop_empty()
            raise JobError("unavailable", str(e)) from None
        except (OSError, ValueError) as e:
            self._drop_empty()
            reason = (e.strerror if isinstance(e, OSError) and e.strerror else str(e)) \
                or type(e).__name__
            raise JobError("failed", reason) from None
        size = 0
        if self.path:
            try:
                size = os.path.getsize(self.path)
            except OSError:
                pass
        with self._lock:
            self.result_data = {"files": [os.path.basename(self.path)] if self.path else [],
                                "bytes": size, **{k: (str(v) if k.endswith("_ts") else v)
                                                  for k, v in result.items()}}

    def _drop_empty(self) -> None:
        if self.path:
            _remove_empty(self.path)

    def _frames_done(self, frames: int) -> None:
        self.progress(frames)

    def summary(self) -> str:
        return ngettext("{0} frame exported.", "{0} frames exported.",
                        self.progress_done).format(self.progress_done)


# ---------------------------------------------------------------------------- signals
SIGNAL_OPS = (">", ">=", "<", "<=", "==", "!=", "inside", "outside", "change")


def signal_test(signals: Any, cond: dict[str, Any]) -> Callable[[Frame], Optional[str]]:
    """A "signal" trigger's test on the decoded signals of a bus (signals.BusSignals):
    {"message": name, "signal": name, "op": one of SIGNAL_OPS, "value": number (for the
    comparisons; for change: by more than it, default 0), "low", "high" (inside /
    outside)}. ValueError for a condition it can't use."""
    from .signals import SignalsError, unpack
    unknown = set(cond) - {"message", "signal", "op", "value", "low", "high"}
    if unknown:
        raise ValueError(f"unknown key(s) {', '.join(sorted(unknown))}")
    message, signal, op = cond.get("message"), cond.get("signal"), cond.get("op", ">")
    if not isinstance(message, str) or not isinstance(signal, str) or op not in SIGNAL_OPS:
        raise ValueError(f"name the message and the signal, and an op of {', '.join(SIGNAL_OPS)}")
    nums = {}
    for key in ("value", "low", "high"):
        v = cond.get(key, 0 if key == "value" else None)
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))
                              or not -1e300 < v < 1e300):    # (nor NaN, nor infinite)
            raise ValueError(f"{key} must be a number")
        nums[key] = v
    if op in ("inside", "outside") and (nums["low"] is None or nums["high"] is None):
        raise ValueError("inside / outside need low and high")
    try:
        msg = signals.message(message)
    except SignalsError as e:
        raise ValueError(e.detail) from None
    try:
        msg.signal(signal)
    except KeyError:
        raise ValueError(f"the message {message} has no signal {signal}") from None
    value = float(nums["value"] or 0)
    low, high = nums["low"], nums["high"]
    prev: list[Optional[float]] = [None]

    def test(f: Frame) -> Optional[str]:
        if f.can_id & CAN_ERR_FLAG:
            return None
        m = signals.index.find(f.can_id)
        if m is None or m.name != message:
            return None
        for sig, _raw, phys in unpack(m, f.data):
            if sig.name != signal:
                continue
            try:
                v = float(phys)
            except (TypeError, ValueError):
                return None
            before, prev[0] = prev[0], v
            hit = {">": v > value, ">=": v >= value, "<": v < value, "<=": v <= value,
                   "==": v == value, "!=": v != value,
                   "inside": low is not None and high is not None and low <= v <= high,
                   "outside": low is not None and high is not None and not low <= v <= high,
                   "change": before is not None and abs(v - before) > value}[op]
            return f"{message}.{signal} = {v:g}" if hit else None
        return None
    return test


# ---------------------------------------------------------------------------- the manager
def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


class RecordManager:
    """The recordings of the buses (CanManager.records): captures, exports and replays are
    jobs of their bus in the CAN jobs (CanManager.jobs: listed, cancelled and limited per
    bus with the other jobs); timelines span buses and mappings and are kept here; the
    trace files in traces/can (files, delete_files, maintenance). The continuous trace of
    a bus runs beside its hub (extras.BusExtras)."""

    KEEP_TIMELINES = 16
    KEEP_TIMELINES_S = 24 * 3600.0       # an ended timeline's items are kept this long
    TIMELINES_PER_USER = 4               # running at once
    TIMELINES_RUNNING = 16

    def __init__(self, can: CanManager) -> None:
        self.can = can
        self.timelines: dict[str, Any] = {}
        self._lock = threading.RLock()
        self.loop: Any = None          # the event loop (serial taps attach there)
        # the folders upload_path() handed out whose replay has not started yet (the upload
        # is still coming): prune_uploads() leaves them; _upload_lock keeps the two apart
        self._uploading: set[str] = set()
        self._upload_lock = threading.Lock()
        # bus id -> held while a history replay's source is checked (one at a time per bus)
        self._history_gates: dict[str, threading.Lock] = {}
        set_signal_hook(self._signal_hook)

    @property
    def folder(self) -> str:
        return self.can.traces_dir

    @property
    def jobs(self) -> Any:
        return self.can.jobs

    def _hub(self, bus_id: str) -> Any:
        if self.can.state.config.get_can_bus(bus_id) is None:
            raise JobError("not-found", f"No such CAN bus: {bus_id}.")
        hub = self.can.hub(bus_id)
        if hub is None or getattr(hub, "state", "") == "stopped":
            raise JobError("stopped", "The bus is not running.")
        return hub

    def _logger(self, bus_id: str) -> Optional[logging.Logger]:
        return self.can.loggers.get(bus_id)

    def _signal_hook(self, bus_id: str, cond: dict) -> Callable[[Frame], Optional[str]]:
        extras = self.can.extras(bus_id)
        signals = getattr(extras, "signals", None)
        if signals is None or not len(signals.index):
            raise ValueError("no CAN database is attached to this bus")
        return signal_test(signals, cond)

    def _read_first(self, bus_ids: Iterable[str], triggers: Iterable[Optional[Trigger]]) -> None:
        """With a signal trigger among `triggers`: waits while the databases of these
        buses are being read, at most signals.LOAD_WAIT_S in all (blocking: a worker
        thread, before the job starts, not under its lock), so that a capture asked for
        right after an upload or an attach finds what they define. (A timeline's rules
        have no signal triggers.)"""
        if not any(t is not None and t.kind == "signal" for t in triggers):
            return
        from .signals import LOAD_WAIT_S
        end = time.monotonic() + LOAD_WAIT_S
        for bid in dict.fromkeys(bus_ids):
            signals = getattr(self.can.extras(bid), "signals", None)
            if signals is not None:
                signals.wait_loaded(max(0.0, end - time.monotonic()))

    # ------------------------------------------------------------------ jobs
    def capture(self, bus_id: str, spec: CaptureSpec | dict[str, Any], *, user: str,
                role: str, peer: str = "", wait: bool = True) -> Capture:
        """Starts a capture of the bus (operators): JobError when it can't. `wait`: for a
        reading of the bus's databases under way first, when a trigger is a signal's
        (_read_first; a timeline rule's capture, on the timeline's own thread, doesn't)."""
        hub = self._hub(bus_id)
        spec = spec if isinstance(spec, CaptureSpec) else CaptureSpec.from_dict(spec)
        if wait:
            self._read_first([bus_id], (spec.start, spec.stop))
        job = Capture(hub, spec, user=user, role=role, peer=peer,
                      audit=self.can.job_audit(bus_id), folder=self.folder,
                      log=self._logger(bus_id))
        start, stop = job.spec.start, job.spec.stop
        # (one text for both: the first match starts it, the next one ends it)
        same = start is not None and stop is not None and \
            dataclasses.replace(start, note="") == dataclasses.replace(stop, note="")
        roles = [(start, "")] if same else [(start, "start"), (stop, "stop")]
        watchers: list[Any] = []
        for t, role in roles:
            if t is not None and t.kind == "serial":
                # (two texts of one mapping: one tap, their matches in the stream's order)
                joins = watchers[0] if watchers and start is not None \
                    and start.mapping == t.mapping else None
                watchers.append(self._serial_trigger(t, job, role, joins))
        job.watchers = watchers
        self.jobs.add(job)
        for w in watchers:
            w.start()
        return job

    def _serial_trigger(self, trigger: Trigger, job: Capture, role: str,
                        joins: Any = None) -> Any:
        from .timeline import SerialTrigger  # (it imports this module)
        supervisor = getattr(self.can.state, "supervisor", None)
        if supervisor is None or self.loop is None:
            raise JobError("unavailable", "A serial trigger needs the running application.")
        if self.can.state.config.get_mapping(trigger.mapping) is None:
            raise JobError("not-found", f"No such mapping: {trigger.mapping}.")

        def notice(text: str) -> None:
            if job.log is not None:
                job.log.warning("CAN %s: %s", job.what, text)
        # (every match of a stop text counts: the one before the start says nothing about
        # the one after it; one text that starts and ends it says both once, though it comes
        # twice in a row, as a command and its echo do)
        return SerialTrigger(supervisor, self.loop, trigger,
                             lambda detail, ts: job.fire("serial", detail, role=role, ts=ts),
                             holdoff_s=0.0 if role == "stop" else 1.0,
                             on_notice=notice, joins=joins)

    def export(self, bus_id: str, spec: ExportSpec | dict[str, Any], *, user: str,
               role: str, peer: str = "", out: Any = None) -> ExportJob:
        """Starts an export of the bus's ring: into a new file of traces/can (operators), or
        into `out`, a binary file of the caller (viewers too)."""
        hub = self._hub(bus_id)
        job = ExportJob(hub, spec, user=user, role=role, peer=peer,
                        audit=self.can.job_audit(bus_id), folder=self.folder, out=out,
                        log=self._logger(bus_id))
        return self.jobs.add(job)

    def replay(self, bus_id: str, path: str, spec: Any, *, user: str, role: str,
               peer: str = "", name: str = "", discard: bool = False) -> Any:
        """Starts a replay of a log file into the bus (replay.ReplayJob; operators):
        JobError with the hub's refusal code when transmission is not allowed. `discard`:
        the file is an upload (upload_path), deleted when the replay ends; also when it
        can't start."""
        from .replay import ReplayJob, discard_upload
        try:
            hub = self._hub(bus_id)
            if path.lower().endswith((".gz", ".blf")) and \
                    _norm_path(path) in self.written_files():
                raise JobError("bad-request", f"{name or os.path.basename(path)}: it is still "
                               "being written; a compressed or BLF recording can be replayed "
                               "once its file is closed.")
            job = ReplayJob(hub, spec, user=user, role=role, peer=peer,
                            audit=self.can.job_audit(bus_id), path=path,
                            log=self._logger(bus_id), name=name, discard=discard)
            job.check()          # (the file is read here, not under the registry's lock)
            self.jobs.check_room(job)
            job.check_source()
            return self.jobs.add(job)
        except BaseException:
            if discard:
                discard_upload(path)
            raise
        finally:
            if discard:   # (from now on the replay keeps it, or it is gone)
                with self._upload_lock:
                    self._uploading.discard(_norm_path(os.path.dirname(path)))

    def _history_source(self, bus_id: str) -> tuple[Any, Any, str]:
        """(the reader of the bus's traffic history, a function that has its store write
        what it collected or None, the line's key). JobError when there is no history."""
        history = getattr(self.can.state, "history", None)
        if history is None:
            raise JobError("unavailable", "This server keeps no traffic history.")
        from ..history.manager import bus_key
        key = bus_key(bus_id)
        store = history.store(key)

        def flush() -> None:
            from .history_replay import FLUSH_S
            feed = getattr(self.can.hub(bus_id), "history", None)
            if feed is not None:   # (what the hub queued for the history, handed over)
                feed.sync()
            store.flush().result(timeout=FLUSH_S)

        return history.reader(key), (flush if store is not None else None), key

    def history_replay(self, bus_id: str, spec: Any, *, user: str, role: str,
                       peer: str = "") -> Any:
        """Starts a replay of a time range or a session of the bus's traffic history into
        the bus (history_replay.HistoryReplayJob; operators): the same job, policy, locks
        and refusals as replay() of a file. Blocking: the history is written and read
        (check_source) here, before the job registry's lock, which the bus pages wait for."""
        from .history_replay import HistoryReplayJob
        hub = self._hub(bus_id)
        reader, flush, key = self._history_source(bus_id)
        self._watch_history()
        job = HistoryReplayJob(hub, spec, user=user, role=role, peer=peer,
                               audit=self.can.job_audit(bus_id), reader=reader, flush=flush,
                               log=self._logger(bus_id), key=key)
        job.check()
        self.jobs.check_room(job)   # (the limits first: the check of the source is costly)
        with self._lock:
            gate = self._history_gates.setdefault(bus_id, threading.Lock())
        if not gate.acquire(blocking=False):
            raise JobError("busy", "Another replay from the traffic history of this bus is "
                           "being started; try again in a moment.")
        try:
            job.check_source()
        finally:
            gate.release()
        return self.jobs.add(job)

    def _watch_history(self) -> None:
        """Have the history say when a bus's is cleared or deleted (once)."""
        told = getattr(getattr(self.can.state, "history", None), "on_clear", None)
        with self._lock:
            if isinstance(told, list) and self._history_cleared not in told:
                told.append(self._history_cleared)

    def _history_cleared(self, key: str, why: str) -> None:
        for job in self.jobs.jobs():
            if getattr(job, "key", None) == key and hasattr(job, "history_gone"):
                job.history_gone(why)

    def history_preview(self, bus_id: str, spec: Any) -> dict[str, Any]:
        """What history_replay() of `spec` would send (history_replay.preview). Blocking."""
        from .history_replay import HistoryReplaySpec, preview
        if self.can.state.config.get_can_bus(bus_id) is None:
            raise JobError("not-found", f"No such CAN bus: {bus_id}.")
        if not isinstance(spec, HistoryReplaySpec):
            spec = HistoryReplaySpec.from_dict(spec)
        reader, flush, _key = self._history_source(bus_id)
        return preview(reader, spec, flush=flush)

    def upload_path(self, bus_id: str, name: str) -> str:
        """Where a log file uploaded for a replay of the bus goes: <data>/can/<bus id>/replay/
        <random>/<name> (a folder of its own, made now; the name is the caller's safe
        one). Uploads no running replay uses are deleted first (left by a crash), but not
        those still coming: the folder is left alone until replay() takes it (or it is
        deleted). Raises ValueError for an invalid bus id. Blocking."""
        import secrets
        root = os.path.join(self.can.data_path(bus_id), "replay")
        os.makedirs(root, mode=0o700, exist_ok=True)
        with self._upload_lock:
            self._prune_uploads_locked(bus_id)
            folder = os.path.join(root, secrets.token_hex(8))
            os.mkdir(folder, 0o700)
            self._uploading.add(_norm_path(folder))
        return os.path.join(folder, name)

    def prune_uploads(self, bus_id: str) -> int:
        """Deletes the uploads of a bus that no running replay uses and that are not still
        coming (upload_path); how many. Blocking."""
        with self._upload_lock:
            return self._prune_uploads_locked(bus_id)

    def _prune_uploads_locked(self, bus_id: str) -> int:
        import shutil
        root = os.path.join(self.can.data_path(bus_id), "replay")
        # (an upload whose folder went, discard_upload, is not coming any more)
        self._uploading = {p for p in self._uploading if os.path.isdir(p)}
        used = {_norm_path(os.path.dirname(j.path)) for j in self.jobs.jobs(bus_id)
                if not j.finished and getattr(j, "discard", False)}
        used |= self._uploading
        gone = 0
        try:
            entries = list(os.scandir(root))
        except OSError:
            return 0
        for entry in entries:
            if _norm_path(entry.path) in used:
                continue
            if entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
            else:
                try:
                    os.remove(entry.path)
                except OSError:
                    continue
            gone += 1
        return gone

    def timeline(self, spec: Any, *, user: str, role: str, peer: str = "") -> Any:
        """Starts a serial + CAN timeline (timeline.Timeline; viewers watch, rules that
        start captures or mark traces need operators)."""
        from .timeline import Timeline, TimelineSpec
        spec = spec if isinstance(spec, TimelineSpec) else TimelineSpec.from_dict(spec)
        if spec.rules and ROLE_RANK.get(role, 0) < 1:
            raise JobError("not-allowed", "A timeline with triggers needs the operator role.")
        hubs = {bid: self._hub(bid) for bid in spec.buses}
        for mid in spec.mappings:
            if self.can.state.config.get_mapping(mid) is None:
                raise JobError("not-found", f"No such mapping: {mid}.")
        supervisor = getattr(self.can.state, "supervisor", None)
        if spec.mappings and (supervisor is None or self.loop is None):
            raise JobError("unavailable", "Serial sources need the running application.")
        job = Timeline(spec, hubs, supervisor, self.loop, user=user, role=role, peer=peer,
                       records=self)
        with self._lock:
            self._prune_timelines_locked()
            running = [t for t in self.timelines.values() if not t.finished]
            mine = sum(1 for t in running if t.user == user)
            if mine >= self.TIMELINES_PER_USER or len(running) >= self.TIMELINES_RUNNING:
                raise JobError("busy", (
                    f"{mine} timelines of {user} run already" if mine >= self.TIMELINES_PER_USER
                    else f"{len(running)} timelines run already") + ": end one first.")
            ended = [t for t in self.timelines.values() if t.finished]
            for old in ended[:max(0, len(ended) - self.KEEP_TIMELINES + 1)]:
                del self.timelines[old.id]
            self.timelines[job.id] = job
        try:
            return job.start()
        except BaseException:
            with self._lock:    # (it never ran: it takes no place)
                self.timelines.pop(job.id, None)
            raise

    def _prune_timelines_locked(self) -> None:
        now = time.time()
        for t in [t for t in self.timelines.values()
                  if t.finished and now - t.ended > self.KEEP_TIMELINES_S]:
            del self.timelines[t.id]

    def timeline_jobs(self) -> list[Any]:
        """The timelines kept (running, and the last ones that ended)."""
        with self._lock:
            self._prune_timelines_locked()
            return list(self.timelines.values())

    def job(self, job_id: str) -> Any:
        """A job of the CAN jobs, or a timeline; None when there is none of that id."""
        with self._lock:
            found = self.timelines.get(job_id)
        return found if found is not None else self.jobs.get(job_id)

    def _control(self, job_id: str, user: str, role: str) -> Any:
        job = self.job(job_id)
        if job is None:
            raise JobError("not-found", f"No such job: {job_id}.")
        if job.user != user and role != "admin":
            raise JobError("not-allowed", "That job belongs to another user.")
        return job

    def fire(self, job_id: str, *, user: str, role: str, reason: str = "external",
             detail: str = "") -> Any:
        """An external trigger of a capture (its user's, or an admin's)."""
        job = self._control(job_id, user, role)
        if not isinstance(job, Capture):
            raise JobError("bad-request", "Only a capture takes a trigger.")
        job.fire(reason, detail, user)
        return job

    def stop_job(self, job_id: str, *, user: str, role: str) -> Any:
        """Ends a capture, a replay or a timeline the way it ends by itself (done; the
        files are kept); another job is cancelled."""
        job = self._control(job_id, user, role)
        stop = getattr(job, "stop", None)
        if callable(stop):
            stop(user)
        else:
            job.cancel()
        return job

    def forget_timeline(self, job_id: str, *, user: str, role: str) -> Any:
        """Ends a timeline (its user's, or an admin's) and lets go of what it holds."""
        job = self._control(job_id, user, role)
        if job.kind != "timeline":
            raise JobError("bad-request", "Only a timeline is forgotten this way.")
        job.stop(user)
        with self._lock:
            self.timelines.pop(job.id, None)
        return job

    def stop_all(self, timeout: float = 1.0) -> None:
        """Ends the timelines (the application stops; the jobs end with their buses).
        Blocking."""
        with self._lock:
            timelines = [t for t in self.timelines.values() if not t.finished]
        for t in timelines:
            t.stop()
        deadline = time.monotonic() + timeout
        for t in timelines:
            t.wait(max(0.0, deadline - time.monotonic()))

    # ------------------------------------------------------------------ files
    def busy_files(self) -> set[str]:
        """Paths being written or replayed now (left alone by retention and deletion)."""
        return self.written_files() | self.replayed_files()

    def replayed_files(self) -> set[str]:
        """Paths a running replay reads."""
        return {os.path.normcase(os.path.abspath(j.path)) for j in self.jobs.jobs()
                if not j.finished and j.kind == "replay" and getattr(j, "path", "")}

    def written_files(self) -> set[str]:
        """Paths being written now."""
        out = set()
        for bus in list(self.can.state.config.can_buses):
            trace = getattr(self.can.extras(bus.id), "trace", None)
            path = getattr(getattr(trace, "files", None), "path", "")
            if path:
                out.add(path)
        for job in self.jobs.jobs():
            if job.finished or job.kind == "replay":
                continue
            files = getattr(job, "files", None)
            path = files.path if isinstance(files, TraceFiles) else getattr(job, "path", "")
            if path:
                out.add(path)
        return {os.path.normcase(os.path.abspath(p)) for p in out}

    def files(self, bus_id: str) -> list[dict[str, Any]]:
        """The trace files of a bus, newest first, with `writing` for the ones being written
        and `replaying` for those a running replay reads. Blocking."""
        written, replayed = self.written_files(), self.replayed_files()
        out = []
        for f in reversed(bus_files(self.folder, bus_id)):
            path = os.path.normcase(os.path.abspath(f["path"]))
            f["writing"] = path in written
            f["replaying"] = path in replayed
            out.append(f)
        return out

    def file_path(self, bus_id: str, name: str) -> Optional[str]:
        """The path of one of a bus's trace files (for a download), None when it has none
        of that name."""
        for f in bus_files(self.folder, bus_id):
            if f["name"] == name:
                return str(f["path"])
        return None

    def delete_files(self, bus_id: str, names: Optional[list[str]] = None,
                     ) -> tuple[list[str], list[tuple[str, str]]]:
        """Deletes trace files of a bus (all when None): (deleted, [(name, why not)]). A
        file being written is not deleted. Blocking."""
        files = {f["name"]: f for f in bus_files(self.folder, bus_id)}
        wanted = list(files) if names is None else list(dict.fromkeys(names))
        written, replayed = self.written_files(), self.replayed_files()
        deleted: list[str] = []
        failed: list[tuple[str, str]] = []
        for name in wanted:
            f = files.get(name)
            if f is None:
                failed.append((name, "Trace file not found"))
                continue
            path = os.path.normcase(os.path.abspath(f["path"]))
            if path in written or path in replayed:
                failed.append((name, "being written" if path in written else "being replayed"))
                continue
            try:
                os.remove(f["path"])
                deleted.append(name)
            except FileNotFoundError:
                deleted.append(name)
            except OSError as e:
                failed.append((name, e.strerror or str(e)))
        return deleted, failed

    def max_age_s(self, bus: CanBusConfig) -> float:
        """How old a trace file of the bus may get: record.keep_days, else Settings' trace
        age (trace_max_age_days); 0: no limit."""
        days = float(bus.record.keep_days or 0) or float(
            getattr(self.can.state.config, "trace_max_age_days", 0) or 0)
        return days * 86400.0

    def maintenance(self) -> int:
        """The hourly retention of every bus's trace files (max_age_s, record.keep_mb).
        Logged per bus; returns how many files went. Blocking. Does nothing (and makes no
        folder) while there is no traces/can."""
        if not os.path.isdir(self.folder):
            return 0
        busy = tuple(self.busy_files())
        total = 0
        for bus in list(self.can.state.config.can_buses):
            gone = prune_bus_files(self.folder, bus.id, max_age_s=self.max_age_s(bus),
                                   max_bytes=float(bus.record.keep_mb or 0) * MB, busy=busy)
            if gone:
                total += len(gone)
                lg = self._logger(bus.id)
                if lg is not None:
                    lg.info(f"trace retention: deleted {len(gone)} file(s): "
                            f"{', '.join(gone[:10])}" + (" …" if len(gone) > 10 else ""))
        return total


__all__ = ["CMD", "Capture", "CaptureSpec", "ContinuousTrace", "ExportJob", "ExportSpec",
           "FrameFilter", "RecordManager", "SIGNAL_OPS", "TraceFiles", "Trigger", "bus_files",
           "bus_tag", "export_ring", "extension", "new_trace_path", "prune_bus_files",
           "ring_frames", "safe_label", "seq_at_time", "set_signal_hook", "signal_test"]
