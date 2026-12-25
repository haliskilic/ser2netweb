"""The signals of a CAN bus: its databases, its frames decoded live into signal values, and
values encoded into frames that go out through the bus's transmit policy.

Databases. A bus has its database files (DBC; ARXML, KCD and SYM with cantools) in
<data>/can/<bus id>/db/; its config's ``signals.databases`` says which of them are attached,
in order (a message the first one defines wins). A file is parsed by ``dbc.load`` in a
separate, limited process, never in the server; the model that comes back is kept next to
the file (``db/.models/<name>.json``, with the file's SHA-256 and the reader that made it),
so the next start reads it without parsing; one made by another version of the reader is made
anew. Storing a file that replaces an attached one decodes with it at once: the
latest values are decoded anew from each message's last frame and the plots start afresh.

Decoding. While a database is attached, the bus has a session of its own (kind
"signals", read only) whose frames are queued (at most QUEUE_FRAMES; beyond that the oldest
are dropped and counted) for a thread that decodes them: per signal its latest value, raw
value and time, and a short history for plots (``signals.history`` values, at most one per
``signals.sample_ms``; in all at most HISTORY_BUDGET values per bus, 16 bytes each). Frames
whose data did not change are not decoded again. Listeners (the alerts, MQTT) get every
decoded frame from that thread.

Sending. ``encode`` makes a frame of a message from signal values (a number, or a value
table's name), the others from their start values (``signals.start_values``, else the
database's GenSigStartValue, else 0) or from what the bus last carried; ``send`` hands it to
the hub (``CanHub.submit``: the session's rights and the bus's policy decide). A message
with an E2E rule (``signals.e2e``) gets its rolling counter (one step per frame sent) and
its checksum filled in: XOR, CRC-8 SAE J1850, CRC-8 AUTOSAR (polynomial 0x2F) or the
sum, over the data without the checksum's own bytes (bits of it in a byte it shares are
zero), after the 16-bit data id when the rule has one. More methods: register_checksum().

Threads: the decoder, and a short-lived loader while databases are (re)read. Everything
public is thread-safe; ``put_database`` and ``wait_loaded`` block (a parser process): call
them from a worker thread, not the event loop.

Reading. The databases are read in the background after what asked for it has been
answered (an upload, an attach or detach, the bus's start), while the index the bus decodes
with is the one before. A caller that needs them waits for the reading under way first, at
most LOAD_WAIT_S, then goes on with what there is (the refusals stay as they were when no
database is attached or its reading failed): ``wait_loaded`` in a worker thread,
``loaded`` on the event loop (it holds no thread while it waits)."""
from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import math
import os
import threading
import time
from array import array
from collections import deque
from typing import TYPE_CHECKING, Any, Callable, Mapping, NamedTuple, Optional, Union

from ..asyncwait import wait_for
from ..config import replace_when_free
from .config import CanBusConfig, CanSignalsConfig, E2eRule, valid_db_name
from .decode import dbc
from .decode._dbcparse import READER_VERSION
from .decode.dbc import Database, EncodeError, MessageDef, SignalDef
from .frame import CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_TX, Frame, TxRequest, fd_length, fmt_id

if TYPE_CHECKING:
    from .hub import CanHub, Session

DB_FOLDER = "db"
MODEL_FOLDER = ".models"
DB_FILE_MAX = 16 << 20           # one database file (dbc.Limits' cap too)
QUEUE_FRAMES = 50_000            # frames waiting to be decoded
HISTORY_BUDGET = 500_000         # history values per bus (8 MB)
NODES_MAX = 4096                 # node names an index keeps (a DBC's BU_ list has at most as many)
CHUNK = 512                      # frames decoded per hold of the lock
USER = "signals"                 # the user of the decoding session
# how long a call that needs the databases waits for a reading under way (a file read
# again after an upload is its stored model: quick; one parsed afresh takes longer)
LOAD_WAIT_S = 10.0

SignalValue = tuple[SignalDef, Union[int, float], Union[int, float]]   # (signal, raw, physical)


class SignalsError(Exception):
    """A refused call: `code` for programs (bad-name, too-large, too-many, not-found,
    unknown-message, unknown-signal, bad-value, bad-database, no-database, save-failed), the text
    (English) for people."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


# ---------------------------------------------------------------------------- checksums
def crc8_autosar(data: bytes, init: int = 0xFF, xor_out: int = 0xFF) -> int:
    """CRC-8 AUTOSAR ("CRC8H2F": polynomial 0x2F). E2E profile 2 uses this polynomial, but puts
    its data id after the data, one of 16 by the counter: no frame of that profile."""
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x2F) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ xor_out


# name -> function of the bytes covered; the values a rule's `method` may name
CHECKSUMS: dict[str, Callable[[bytes], int]] = {
    "xor": dbc.xor8, "crc8_sae_j1850": dbc.crc8_sae_j1850, "crc8_autosar": crc8_autosar,
    "sum": dbc.sum8}


def register_checksum(name: str, fn: Callable[[bytes], int]) -> None:
    """Another checksum method for E2E rules (`fn`: the covered bytes -> the value; only
    as many low bits as the checksum signal has are used). Edits accept only
    config.CHECKSUM_METHODS; a stored rule may name a registered one."""
    CHECKSUMS[name] = fn


def checksum_input(sig: SignalDef, data: bytes, data_id: int = -1) -> bytes:
    """What a checksum covers: `data` without the bytes the checksum signal fills whole,
    with its bits zeroed in a byte it shares, after the data id (low byte first) when
    there is one (0..65535)."""
    mask = bytearray(len(data))
    dbc.write_raw(sig, mask, (1 << sig.length) - 1)
    out = bytearray([data_id & 0xFF, (data_id >> 8) & 0xFF]) if data_id >= 0 else bytearray()
    for b, m in zip(data, mask, strict=True):
        if m != 0xFF:
            out.append(b & ~m & 0xFF)
    return bytes(out)


# ---------------------------------------------------------------------------- bits
def _selected(msg_signals: dict[str, SignalDef], sig: SignalDef,
              raws: Mapping[str, int | float], depth: int = 0) -> bool:
    """Whether the multiplexer values in `raws` select `sig` (as dbc.decode_message)."""
    if sig.multiplexer_signal is None:
        return True
    mux = msg_signals.get(sig.multiplexer_signal)
    if mux is None or depth > 16 or mux.name not in raws:
        return False
    return _selected(msg_signals, mux, raws, depth + 1) and sig.selected_by(raws[mux.name])


def unpack(msg: MessageDef, data: bytes) -> list[SignalValue]:
    """The signals of `msg` in `data` as (signal, raw, physical value): those that fit in
    it and that its multiplexers select."""
    raws: dict[str, int | float] = {}
    for sig in msg.signals:
        if sig.fits(len(data)):
            raws[sig.name] = dbc.read_raw(sig, data)
    by_name = {s.name: s for s in msg.signals}
    return [(s, raws[s.name], dbc.to_physical(s, raws[s.name], False))
            for s in msg.signals if s.name in raws and _selected(by_name, s, raws)]


def clip_raw(sig: SignalDef, raw: int | float) -> int | float:
    if sig.is_float:
        return float(raw)
    lo, hi = sig.raw_range
    return min(max(int(raw), lo), hi)


def pack(msg: MessageDef, raws: Mapping[str, int | float], padding: int = 0) -> bytearray:
    """The data of `msg` with these raw values (a signal without one: 0); only the
    signals the multiplexer values select are written."""
    data = bytearray([padding & 0xFF] * msg.length)
    by_name = {s.name: s for s in msg.signals}
    full = {s.name: raws.get(s.name, 0) for s in msg.signals}
    for sig in msg.signals:
        if sig.fits(len(data)) and _selected(by_name, sig, full):
            dbc.write_raw(sig, data, clip_raw(sig, full[sig.name]))
    return data


def _is_fd(msg: MessageDef) -> bool:
    """Whether a message goes out as a CAN FD frame: its database says so, or it is longer
    than a classic frame (a DBC without VFrameFormat, KCD and SYM files say nothing). J1939
    sends what is longer in parts (its transport protocol), not as CAN FD."""
    return msg.fd or (msg.length > 8 and msg.protocol != "j1939")


def _common(a: list[tuple[int, int]], b: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """The values two sorted lists of ranges have in common."""
    out = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo, hi = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if lo <= hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def _select(msg: MessageDef, raws: dict[str, int | float], given: Mapping[str, Any]) -> None:
    """Makes the multiplexers of `raws` select the signals `given` (a frame without them
    would drop their values unsaid): one that is not given itself is set when a single value
    of it fits them all. Else SignalsError bad-value, which says what is needed."""
    by_name = {s.name: s for s in msg.signals}
    needs: dict[str, tuple[list[tuple[int, int]], str]] = {}   # multiplexer -> (values, for whom)
    for name in given:
        sig = by_name[name]
        for _ in range(17):                   # (as deep as _selected goes)
            mux = by_name.get(sig.multiplexer_signal or "")
            if mux is None:
                break
            if sig.multiplexer_ids is not None:
                ids, who = sorted(sig.multiplexer_ids), name
                if mux.name in needs:
                    fits, who = needs[mux.name]
                    ids = _common(fits, ids)
                    if not ids:
                        raise SignalsError("bad-value", f"signals {who} and {name} are never in "
                                           f"the same frame ({mux.name} selects one of them)")
                needs[mux.name] = (ids, who)
            sig = mux
    for mux_name, (ids, who) in needs.items():
        if any(lo <= raws.get(mux_name, 0) <= hi for lo, hi in ids):
            continue
        if mux_name not in given and len(ids) == 1 and ids[0][0] == ids[0][1]:
            lo, hi = by_name[mux_name].raw_range
            if lo <= ids[0][0] <= hi:
                raws[mux_name] = ids[0][0]
                continue
        wanted = ", ".join(str(lo) if lo == hi else f"{lo}-{hi}" for lo, hi in ids[:8])
        raise SignalsError("bad-value", f"signal {who} is only in the frame while {mux_name} has "
                           f"the raw value {wanted}{', ...' if len(ids) > 8 else ''}")


def raw_value(sig: SignalDef, value: Any, *, strict: bool = True) -> int | float:
    """The raw value of a physical value (a number, or a value table's name); `strict`:
    EncodeError outside the signal's minimum..maximum (but for the number of a named raw
    value) or raw range, or for a name of several raw values, else cut to the raw range (and
    the first of them)."""
    if not isinstance(value, str) and (isinstance(value, bool) or not isinstance(
            value, (int, float)) or not _finite(value)):
        raise EncodeError(f"signal {sig.name}: a number or a value name is needed, not "
                          f"{dbc.short_number(value)}")
    raw = dbc.to_raw(sig, value, strict=strict)
    if strict and not isinstance(value, str) and (
            (sig.minimum is not None and value < sig.minimum)
            or (sig.maximum is not None and value > sig.maximum)) and not _names(sig, raw, value):
        raise EncodeError(f"signal {sig.name}: {value:g} is outside "
                          f"{sig.minimum:g}..{sig.maximum:g}"
                          if sig.minimum is not None and sig.maximum is not None else
                          f"signal {sig.name}: {value:g} is out of its range")
    if not sig.is_float:
        lo, hi = sig.raw_range
        if not lo <= raw <= hi:
            if strict:
                raise EncodeError(f"signal {sig.name}: raw value {raw} does not fit in "
                                  f"{sig.length} bits")
            raw = clip_raw(sig, raw)
    return raw


def _names(sig: SignalDef, raw: int | float, value: int | float) -> bool:
    """Whether `value` is the number of a raw value with a name ("not available", above the
    maximum as a rule), not one that only rounds to it."""
    return raw in sig.choices and math.isclose(raw * sig.scale + sig.offset, value,
                                               rel_tol=1e-9, abs_tol=abs(sig.scale) * 1e-6)


def _finite(v: int | float) -> bool:
    """A finite number, as a float holds it (an integer from JSON past a float's range is
    none: math.isfinite would raise OverflowError)."""
    try:
        return math.isfinite(v)
    except OverflowError:
        return False


def json_number(v: int | float) -> int | float | None:
    """A value JSON can carry (NaN and infinities are null)."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


# ---------------------------------------------------------------------------- the store
def _reader(name: str) -> str:
    """What reads a database file of this name now, as its stored model says it: the
    reader's version, for the formats cantools reads with cantools' own."""
    if name.lower().endswith(".dbc"):
        return str(READER_VERSION)
    return f"{READER_VERSION}/cantools {_cantools_version()}"


@functools.lru_cache(maxsize=1)
def _cantools_version() -> str:
    from importlib import metadata
    try:
        return metadata.version("cantools")
    except metadata.PackageNotFoundError:    # (not installed; a frozen build without it)
        return ""


class DatabaseStore:
    """The database files of one bus: <folder>/<name>, each parsed model in
    <folder>/.models/<name>.json. `loader(data, filename=..., limits=...)`: dbc.load (a
    parser process) unless a test gives another."""

    def __init__(self, folder: str, *, limits: Optional[dbc.Limits] = None,
                 loader: Optional[Callable[..., Database]] = None,
                 log: Optional[logging.Logger] = None) -> None:
        self.folder = folder
        self.log = log or logging.getLogger("ser2netweb.can")
        self.limits = limits or dbc.Limits(max_bytes=DB_FILE_MAX)
        self._loader = loader or dbc.load
        self._lock = threading.Lock()

    def path(self, name: str) -> str:
        if not valid_db_name(name):
            raise SignalsError("bad-name", f"not a database file name: {name!r} (letters, "
                               "digits, '._ -'; .dbc, .arxml, .kcd or .sym)")
        return os.path.join(self.folder, name)

    def _model_path(self, name: str) -> str:
        return os.path.join(self.folder, MODEL_FOLDER, name + ".json")

    def names(self) -> list[str]:
        try:
            found = os.listdir(self.folder)
        except OSError:
            return []
        return sorted(n for n in found if valid_db_name(n)
                      and os.path.isfile(os.path.join(self.folder, n)))

    def info(self, name: str) -> Optional[dict[str, Any]]:
        try:
            st = os.stat(self.path(name))
        except OSError:
            return None
        return {"name": name, "size": st.st_size, "modified": st.st_mtime}

    def put(self, name: str, data: bytes, *, most: int = 0) -> Database:
        """Stores a database file (a new one, or in place of the one of that name) once it
        has been parsed: a file that is not one (a DBC without any message too) is refused
        (SignalsError bad-database) and nothing is written. save-failed: it could not be
        written, what was there stays. `most`: the files a bus may have (0: no limit).
        Blocking."""
        path = self.path(name)
        if len(data) > self.limits.max_bytes:
            raise SignalsError("too-large", f"a database file is at most "
                               f"{self.limits.max_bytes >> 20} MB")
        if most and name not in self.names() and len(self.names()) >= most:
            raise SignalsError("too-many", f"a CAN bus has at most {most} database files")
        db = self._parse(name, data)
        if db.format == "dbc" and not db.messages:
            raise SignalsError("bad-database", f"{name}: no message (BO_) found in it"
                               + (f" ({db.warnings[0]})" if db.warnings else ""))
        with self._lock:
            try:
                os.makedirs(self.folder, exist_ok=True)
                _write_atomic(path, data)
            except OSError as e:
                raise SignalsError("save-failed", f"the database file {name} could not be "
                                   f"stored: {e.strerror or e}") from None
            self._save_model(name, hashlib.sha256(data).hexdigest(), db)
        return db

    def remove(self, name: str) -> bool:
        path = self.path(name)
        with self._lock:
            with contextlib.suppress(OSError):
                os.remove(self._model_path(name))
            try:
                os.remove(path)
            except FileNotFoundError:
                return False
        return True

    def load(self, name: str) -> Database:
        """The model of a stored file: its saved model when that was made of these bytes by
        this version of the reader, else parsed (and saved; when this reader refuses a file
        an earlier one took, that one's model is used on). SignalsError not-found / too-large / bad-database.
        Blocking."""
        path = self.path(name)
        try:
            with open(path, "rb") as f:
                data = f.read(self.limits.max_bytes + 1)
        except FileNotFoundError:
            raise SignalsError("not-found", f"the database file {name} is not there") from None
        except OSError as e:
            raise SignalsError("not-found", f"the database file {name} can't be read: "
                               f"{e.strerror or e}") from None
        if len(data) > self.limits.max_bytes:
            raise SignalsError("too-large", f"the database file {name} is larger than "
                               f"{self.limits.max_bytes >> 20} MB")
        digest = hashlib.sha256(data).hexdigest()
        cached, current = self._cached(name, digest)
        if cached is not None and current:
            return cached
        try:
            db = self._parse(name, data)
        except SignalsError as e:
            if cached is None:
                raise
            self.log.warning("CAN database %s: this version could not read it again, the "
                             "model stored earlier is used: %s", name, e.detail)
            return cached
        with self._lock:
            self._save_model(name, digest, db)
        return db

    def _parse(self, name: str, data: bytes) -> Database:
        try:
            return self._loader(data, filename=name, limits=self.limits)
        except dbc.DbcError as e:
            raise SignalsError("bad-database", f"{name}: {e}") from None

    def _cached(self, name: str, digest: str) -> tuple[Optional[Database], bool]:
        """(the stored model of these bytes or None, whether the reader is still the same)."""
        try:
            with open(self._model_path(name), encoding="utf-8") as f:
                saved = json.load(f)
            if not isinstance(saved, dict) or saved.get("sha256") != digest:
                return None, False
            return (Database.from_dict(saved["model"], self.limits),
                    saved.get("reader") == _reader(name))
        except (OSError, ValueError, KeyError, TypeError):   # (DbcError is a ValueError)
            return None, False

    def _save_model(self, name: str, digest: str, db: Database) -> None:
        """Keeps the model for the next start (without it the file is parsed again then: a
        failure is logged only)."""
        text = json.dumps({"sha256": digest, "reader": _reader(name), "model": db.to_dict()},
                          separators=(",", ":"))
        try:
            os.makedirs(os.path.join(self.folder, MODEL_FOLDER), exist_ok=True)
            _write_atomic(self._model_path(name), text.encode("utf-8"))
        except OSError as e:
            self.log.warning("CAN database %s: its model could not be kept (the file is read "
                             "again at the next start): %s", name, e)


def _write_atomic(path: str, data: bytes) -> None:
    """Writes a file in one step (tried again while the old one is in use: Windows). OSError:
    the old one stays, nothing is left behind."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        replace_when_free(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


# ---------------------------------------------------------------------------- the index
class SignalIndex:
    """The attached databases as one: a message by identifier or name; the first
    database that defines an identifier (or a name) wins, the others are warned about."""

    def __init__(self, databases: list[tuple[str, Database]]) -> None:
        self.databases = databases
        self.by_id: dict[int, MessageDef] = {}
        self.by_name: dict[str, MessageDef] = {}
        self.origin: dict[str, str] = {}      # message name -> database file
        self.warnings: list[str] = []
        nodes: dict[str, None] = {}           # (in order; at most NODES_MAX)
        self._pgn: list[Database] = []
        for name, db in databases:
            nodes.update(dict.fromkeys(db.nodes))
            for m in db.messages:
                if m.can_id in self.by_id or m.name in self.by_name:
                    other = self.origin.get(m.name) or self.origin.get(
                        self.by_id[m.can_id].name if m.can_id in self.by_id else "", "")
                    self.warnings.append(f"{name}: message {m.name} ({fmt_id(m.can_id)}) is "
                                         f"defined in {other} already; that one is used")
                    continue
                self.by_id[m.can_id] = m
                self.by_name[m.name] = m
                self.origin[m.name] = name
                nodes.update(dict.fromkeys(s for s in m.senders if s != "Vector__XXX"))
            if any(m.protocol == "j1939" for m in db.messages):
                self._pgn.append(db)
        self.nodes: list[str] = list(nodes)[:NODES_MAX]
        if len(nodes) > NODES_MAX:
            self.warnings.append(f"the databases name {len(nodes)} nodes; the first "
                                 f"{NODES_MAX} can be simulated")

    def __len__(self) -> int:
        return len(self.by_name)

    def find(self, can_id: int) -> Optional[MessageDef]:
        """The message of a frame's identifier (with its flags; J1939 ones also by PGN)."""
        m = self.by_id.get(can_id & ~(CAN_RTR_FLAG | CAN_ERR_FLAG))
        if m is None and self._pgn:
            for db in self._pgn:
                found = db.find(can_id)
                if found is not None and self.by_name.get(found.name) is found:
                    return found
        return m

    def message(self, which: str | int) -> MessageDef:
        m = self.by_name.get(which) if isinstance(which, str) else self.find(which)
        if m is None:
            raise SignalsError("unknown-message", f"no message {which!r} in the databases "
                               "of this bus")
        return m

    def messages(self) -> list[MessageDef]:
        return list(self.by_name.values())


# ---------------------------------------------------------------------------- E2E
class _E2e:
    __slots__ = ("rule", "counter", "checksum", "fn", "top", "n")

    def __init__(self, rule: E2eRule, counter: Optional[SignalDef],
                 checksum: Optional[SignalDef], fn: Optional[Callable[[bytes], int]]) -> None:
        self.rule = rule
        self.counter = counter
        self.checksum = checksum
        self.fn = fn
        top = (1 << counter.length) - 1 if counter is not None else 0
        self.top = min(top, rule.counter_max) if rule.counter_max > 0 else top
        self.n = 0


class E2eFiller:
    """The rolling counters and checksums of the messages with an E2E rule. A counter
    counts per message and bus, whoever sends it (an ad-hoc send, the rest-bus
    simulation): one step per frame made."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rules: dict[str, _E2e] = {}
        self.warnings: list[str] = []

    def configure(self, rules: list[E2eRule], index: SignalIndex) -> None:
        made: dict[str, _E2e] = {}
        warnings = []
        for rule in rules if len(index) else ():   # (no database: nothing to say yet)
            msg = index.by_name.get(rule.message)
            if msg is None:
                warnings.append(f"counter/checksum rule: no message {rule.message!r}")
                continue
            sigs = {s.name: s for s in msg.signals}
            counter = sigs.get(rule.counter) if rule.counter else None
            checksum = sigs.get(rule.checksum) if rule.checksum else None
            for name, sig in ((rule.counter, counter), (rule.checksum, checksum)):
                if name and (sig is None or sig.is_float):
                    warnings.append(f"counter/checksum rule of {msg.name}: no whole-number "
                                    f"signal {name!r}")
            if counter is not None and counter.is_float:
                counter = None
            if checksum is not None and checksum.is_float:
                checksum = None
            fn = CHECKSUMS.get(rule.method) if checksum is not None else None
            if checksum is not None and fn is None:
                warnings.append(f"counter/checksum rule of {msg.name}: no checksum method "
                                f"{rule.method!r}")
                checksum = None
            if counter is None and checksum is None:
                continue
            made[msg.name] = _E2e(rule, counter, checksum, fn)
        with self._lock:
            for name, e in made.items():   # (a counter goes on where it was)
                old = self._rules.get(name)
                if old is not None and old.counter is not None and e.counter is not None:
                    e.n = old.n % (e.top + 1)
            self._rules = made
            self.warnings = warnings

    def has(self, message: str) -> bool:
        return message in self._rules

    def apply(self, msg: MessageDef, data: bytearray) -> None:
        """Fills in the counter (and steps it) and then the checksum of `data`."""
        e = self._rules.get(msg.name)
        if e is None:
            return
        with self._lock:
            if e.counter is not None and e.counter.fits(len(data)):
                dbc.write_raw(e.counter, data, e.n)
                e.n = (e.n + max(1, e.rule.counter_step)) % (e.top + 1)
            if e.checksum is not None and e.fn is not None and e.checksum.fits(len(data)):
                value = e.fn(checksum_input(e.checksum, bytes(data), e.rule.data_id))
                dbc.write_raw(e.checksum, data, value & ((1 << e.checksum.length) - 1))

    def describe(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{"message": name, "counter": e.counter.name if e.counter else "",
                     "next": e.n if e.counter else None,
                     "checksum": e.checksum.name if e.checksum else "",
                     "method": e.rule.method if e.checksum else ""}
                    for name, e in self._rules.items()]


# ---------------------------------------------------------------------------- live values
class _History:
    """A ring of (time ns, value) pairs: 16 bytes each."""
    __slots__ = ("t", "v", "n", "i", "cap")

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.t = array("q", bytes(8 * cap))
        self.v = array("d", bytes(8 * cap))
        self.n = 0
        self.i = 0

    def add(self, ts: int, value: float) -> None:
        self.t[self.i] = ts
        self.v[self.i] = value
        self.i = (self.i + 1) % self.cap
        if self.n < self.cap:
            self.n += 1

    def resized(self, cap: int) -> _History:
        """A ring of `cap` pairs with the newest of these."""
        new = _History(cap)
        ts, vs = self.items()
        new.n = min(self.n, cap)
        new.i = new.n % cap
        if new.n:
            new.t[:new.n] = array("q", ts[-new.n:])
            new.v[:new.n] = array("d", vs[-new.n:])
        return new

    def items(self, since_ns: int = 0) -> tuple[list[int], list[float]]:
        start = (self.i - self.n) % self.cap
        order = [(start + k) % self.cap for k in range(self.n)]
        ts = [self.t[k] for k in order]
        vs = [self.v[k] for k in order]
        if since_ns:
            keep = [j for j, t in enumerate(ts) if t > since_ns]
            ts, vs = [ts[j] for j in keep], [vs[j] for j in keep]
        return ts, vs


class _Sig:
    __slots__ = ("sig", "raw", "value", "ts", "hist", "sampled", "lo", "hi")

    def __init__(self, sig: SignalDef) -> None:
        self.sig = sig
        self.raw: int | float = 0
        self.value: int | float = 0
        self.ts = 0
        self.hist: Optional[_History] = None
        self.sampled = 0
        self.lo: Optional[float] = None
        self.hi: Optional[float] = None


class _Msg:
    __slots__ = ("msg", "can_id", "count", "ts", "data", "tx", "values", "sigs")

    def __init__(self, msg: MessageDef) -> None:
        self.msg = msg
        self.can_id = msg.can_id
        self.count = 0
        self.ts = 0
        self.data = b""
        self.tx = False
        self.values: list[SignalValue] = []
        self.sigs: dict[str, _Sig] = {s.name: _Sig(s) for s in msg.signals}


class SignalUpdate(NamedTuple):
    """One decoded frame, as listeners get it."""
    message: MessageDef
    ts: int                     # the frame's time stamp (ns since the epoch)
    can_id: int
    data: bytes
    changed: bool               # other data than the message's frame before
    tx: bool                    # an echo of a frame this adapter sent
    values: list[SignalValue]


Listener = Callable[[list[SignalUpdate]], None]


class BusSignals:
    """The databases and the live signal values of one bus (see the module's text).

    `bus`: the settings to start with (default: the hub's); configure() takes changes.
    `folder`: where the files are (default <hub.data_dir>/db; None and no data_dir: no
    store, databases only through attach_models())."""

    def __init__(self, hub: CanHub, bus: Optional[CanBusConfig] = None, *,
                 log: Optional[logging.Logger] = None, folder: Optional[str] = None,
                 limits: Optional[dbc.Limits] = None,
                 loader: Optional[Callable[..., Database]] = None) -> None:
        self.hub = hub
        self.log = log or hub.log
        if folder is None and hub.data_dir:
            folder = os.path.join(hub.data_dir, DB_FOLDER)
        self.store = DatabaseStore(folder, limits=limits, loader=loader,
                                   log=self.log) if folder else None
        self.cfg: CanSignalsConfig = (bus or hub.bus).signals
        self.e2e = E2eFiller()
        self._lock = threading.Lock()          # the live values
        # the index in use and the E2E rules made of it: the loader swaps an index in and
        # configure() reads it, each making the rules under this lock, so they are never
        # made of the index before (#282). Held only for that (never while a file is
        # parsed, never with _loader_lock); an attribute a test may watch
        self._rules_lock = threading.Lock()
        self._cv = threading.Condition(threading.Lock())   # the frame queue
        self._queue: deque[list[Frame]] = deque()
        self._queued = 0
        self._busy = 0                         # frames taken from the queue, not decoded yet
        self.dropped = 0                       # frames the queue dropped
        self._index = SignalIndex([])
        self._db_errors: dict[str, str] = {}
        self._msgs: dict[str, _Msg] = {}
        self._decoded = 0
        self._unknown = 0
        self._unknown_ids: set[int] = set()
        self._session: Optional[Session] = None
        self._listeners: list[Listener] = []
        self._index_listeners: list[Callable[[SignalIndex], None]] = []
        self._state_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._loader_lock = threading.Lock()
        self._loading: Optional[threading.Thread] = None
        self._load_again = False
        self._waiters: list[Callable[[], None]] = []   # called once the reading ends
        self._generation = 0                   # index swaps
        self._extra: list[tuple[str, Database]] = []   # attach_models()
        self._cap = max(10, self.cfg.history)  # history values per signal
        self._warned: set[str] = set()         # start values said to be unusable
        self._undecoded: set[str] = set()      # messages said not to be decoded (_unpack)

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        """Starts the decoder and loads the attached databases (in the background)."""
        if self._worker is not None:
            return
        self._stop.clear()
        self._worker = threading.Thread(target=self._decode_loop,
                                        name=f"can-sig-{self.hub.bus.label()}", daemon=True)
        self._worker.start()
        self.reload()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.join(timeout)
        self._close_session()

    def configure(self, bus: CanBusConfig) -> None:
        """New settings of the bus (a config change): the databases are read again in the
        background when their list changed; start values, the length of the plots'
        histories (each signal's own with its next value) and E2E rules apply at once (the
        rules made of the index in use, under _rules_lock: a reading that swaps a new one
        in meanwhile makes them of that one after). Returns at once (callable from the
        event loop: the lock is held only while rules are made)."""
        old, self.cfg = self.cfg, bus.signals
        if old.databases != self.cfg.databases:
            self.reload()
        else:
            with self._rules_lock:
                self.e2e.configure(self.cfg.e2e, self._index)
                if old.history != self.cfg.history:
                    self._cap = self._history_cap(self._index)

    def _history_cap(self, index: SignalIndex) -> int:
        """The values kept per signal: signals.history, within the bus's budget."""
        return max(10, min(self.cfg.history, HISTORY_BUDGET // max(
            1, sum(len(m.signals) for m in index.by_name.values()))))

    def reload(self) -> None:
        """Reads the attached databases again (in the background)."""
        with self._loader_lock:
            # (_loading is cleared under this lock once the loader takes no more work; a
            # thread that is still alive after that would not see _load_again)
            if self._loading is not None:
                self._load_again = True
                return
            self._loading = threading.Thread(target=self._load_loop,
                                             name=f"can-db-{self.hub.bus.label()}", daemon=True)
            self._loading.start()

    @property
    def reading(self) -> bool:
        """Whether the databases are being read now (reload(): until the loader ends)."""
        return self._loading is not None

    def _wait_for(self, wake: Callable[[], None]) -> Optional[bool]:
        """`wake` is called once the reading under way ends; None when it is kept, else
        the answer at once: True (none under way), False (this is the loader's own
        thread, an index listener: it would wait for itself)."""
        with self._loader_lock:
            if self._loading is None:
                return True
            if self._loading is threading.current_thread():
                return False
            self._waiters.append(wake)
            return None

    def _forget(self, wake: Callable[[], None]) -> None:
        with self._loader_lock, contextlib.suppress(ValueError):
            self._waiters.remove(wake)

    def wait_loaded(self, timeout: float = 30.0) -> bool:
        """Waits (blocking, at most `timeout` s) while the databases are being read:
        True once no reading is under way (it ended, or failed), False after `timeout`."""
        done = threading.Event()
        now = self._wait_for(done.set)
        if now is not None:
            return now
        try:
            return done.wait(timeout)
        finally:
            self._forget(done.set)

    async def loaded(self, timeout: Optional[float] = None) -> bool:
        """wait_loaded() on the event loop, holding no thread while it waits (default:
        at most LOAD_WAIT_S): what a request that needs the databases awaits first."""
        loop = asyncio.get_running_loop()
        done = asyncio.Event()

        def wake() -> None:
            with contextlib.suppress(RuntimeError):   # (the loop has closed meanwhile)
                loop.call_soon_threadsafe(done.set)
        now = self._wait_for(wake)
        if now is not None:
            return now
        try:
            await wait_for(done.wait(), LOAD_WAIT_S if timeout is None else timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            self._forget(wake)

    def attach_models(self, models: list[tuple[str, Database]]) -> None:
        """Databases from elsewhere (tests, a caller that keeps its own), after the
        attached files; read again at once (in the background)."""
        self._extra = list(models)
        self.reload()

    # ------------------------------------------------------------------ the databases
    def put_database(self, name: str, data: bytes) -> dict[str, Any]:
        """Stores a database file (parsed first in a parser process: blocking); when it
        is attached, it is decoded with at once. Its description (databases())."""
        if self.store is None:
            raise SignalsError("no-database", "this bus has no folder for database files")
        from .config import DATABASES_MAX
        db = self.store.put(name, data, most=DATABASES_MAX)
        if name in self.cfg.databases:
            self.reload()
        return self._describe_db(name, db)

    def remove_database(self, name: str) -> bool:
        """Deletes a stored file (detach it from signals.databases too)."""
        if self.store is None:
            return False
        gone = self.store.remove(name)
        if gone and name in self.cfg.databases:
            self.reload()
        return gone

    def databases(self) -> list[dict[str, Any]]:
        """The stored and attached files: name, attached, loaded, error, format, version,
        messages, signals, nodes, size, warnings."""
        index = self._index
        loaded = dict(index.databases)
        names = list(self.cfg.databases)
        if self.store is not None:
            names += [n for n in self.store.names() if n not in names]
        names += [n for n, _db in self._extra if n not in names]
        out = []
        for name in names:
            entry = self._describe_db(name, loaded.get(name))
            entry["error"] = self._db_errors.get(name, "")
            out.append(entry)
        return out

    def _describe_db(self, name: str, db: Optional[Database]) -> dict[str, Any]:
        info = (self.store.info(name) if self.store is not None else None) or {}
        entry: dict[str, Any] = {"name": name, "attached": name in self.cfg.databases
                                 or any(n == name for n, _ in self._extra),
                                 "loaded": db is not None, "size": info.get("size"),
                                 "modified": info.get("modified"), "error": ""}
        if db is not None:
            entry.update(format=db.format, version=db.version, nodes=list(db.nodes),
                         messages=len(db.messages),
                         signals=sum(len(m.signals) for m in db.messages),
                         warnings=list(db.warnings[:20]))
        return entry

    @property
    def index(self) -> SignalIndex:
        return self._index

    def message(self, which: str | int) -> MessageDef:
        return self._index.message(which)

    def _load_loop(self) -> None:
        me = threading.current_thread()
        waiters: list[Callable[[], None]] = []
        try:
            while True:
                self._load_once()
                with self._loader_lock:
                    if not self._load_again:
                        self._loading = None
                        waiters, self._waiters = self._waiters, []
                        return
                    self._load_again = False
        finally:
            with self._loader_lock:
                if self._loading is me:          # (it failed: the next reload starts anew)
                    self._loading = None
                    self._load_again = False
                    waiters, self._waiters = self._waiters, []
            for wake in waiters:   # (they go on with what there is)
                try:
                    wake()
                except Exception:
                    self.log.exception("CAN bus %s: waking a caller after the databases "
                                       "were read failed", self.hub.bus.label())

    def _load_once(self) -> None:
        loaded: list[tuple[str, Database]] = []
        errors: dict[str, str] = {}
        for name in self.cfg.databases:
            if self.store is None:
                errors[name] = "this bus has no folder for database files"
                continue
            try:
                loaded.append((name, self.store.load(name)))
            except SignalsError as e:
                errors[name] = e.detail
                self.log.warning("CAN bus %s: database %s: %s", self.hub.bus.label(), name,
                                 e.detail)
            except Exception as e:
                errors[name] = str(e) or type(e).__name__
                self.log.exception("CAN bus %s: reading database %s failed",
                                   self.hub.bus.label(), name)
        loaded += [x for x in self._extra if x[0] not in self.cfg.databases]
        index = SignalIndex(loaded)
        for w in index.warnings[:20]:
            self.log.warning("CAN bus %s: %s", self.hub.bus.label(), w)
        self._swap(index)          # (the E2E rules too)
        self._db_errors = errors
        for w in self.e2e.warnings[:20]:
            self.log.warning("CAN bus %s: %s", self.hub.bus.label(), w)
        if loaded:
            self.log.info("CAN bus %s: decoding with %s (%d messages)", self.hub.bus.label(),
                          ", ".join(n for n, _ in loaded), len(index))
        self._call_index_listeners(index)

    def _swap(self, index: SignalIndex) -> None:
        """Decodes with `index` from now on: the latest values anew from each message's
        last frame, the histories afresh; the E2E rules made of it (with the index, under
        _rules_lock, as configure() makes them)."""
        with self._rules_lock:
            with self._lock:
                old = self._msgs
                self._index = index
                self._generation += 1
                self._undecoded.clear()
                msgs: dict[str, _Msg] = {}
                for st in old.values():
                    m = index.find(st.can_id)
                    if m is None or m.name in msgs:
                        continue
                    new = _Msg(m)
                    new.can_id, new.count, new.ts, new.data, new.tx = (st.can_id, st.count,
                                                                        st.ts, st.data, st.tx)
                    new.values = self._unpack(m, st.data) if st.data or m.length == 0 else []
                    for sig, raw, value in new.values:
                        s = new.sigs[sig.name]
                        s.raw, s.value, s.ts = raw, value, st.ts
                    msgs[m.name] = new
                self._msgs = msgs
                self._unknown_ids.clear()
                self._cap = self._history_cap(index)
            self.e2e.configure(self.cfg.e2e, index)
        if len(index) and self._worker is not None and not self._stop.is_set():
            self._open_session()      # (not for a stopped one: a load that ended late)
        else:
            self._close_session()

    # ------------------------------------------------------------------ the hub session
    def _open_session(self) -> None:
        if self._session is not None and not self._session.closed:
            return
        self._session = self.hub.open_session("signals", USER, "viewer", "", False, self,
                                              want_errors=False)

    def _close_session(self) -> None:
        s, self._session = self._session, None
        if s is not None:
            self.hub.close_session(s)

    def frames(self, batch: list[Frame]) -> None:
        """FrameSink: the hub's reader hands frames over (they are decoded in our thread)."""
        with self._cv:
            self._queue.append(batch)
            self._queued += len(batch)
            while self._queued > QUEUE_FRAMES and self._queue:
                excess = self._queued - QUEUE_FRAMES
                first = self._queue[0]
                if len(first) <= excess:
                    self._queue.popleft()
                    self._queued -= len(first)
                    self.dropped += len(first)
                else:
                    self._queue[0] = first[excess:]
                    self._queued -= excess
                    self.dropped += excess
            self._cv.notify()

    def event(self, kind: str, data: dict[str, Any]) -> None:
        """FrameSink: the hub's events (its state: for the listeners)."""
        if kind == "state":
            for fn in list(self._state_listeners):
                try:
                    fn(data)
                except Exception:
                    self.log.exception("CAN bus %s: a state listener failed",
                                       self.hub.bus.label())
        elif kind == "closed":
            self._session = None

    # ------------------------------------------------------------------ decoding
    def add_listener(self, fn: Listener) -> None:
        """fn(updates) for every decoded frame, in the decoder's thread (it must return
        fast and not call back into this object's blocking methods)."""
        with self._lock:
            self._listeners = self._listeners + [fn]

    def remove_listener(self, fn: Listener) -> None:
        with self._lock:
            self._listeners = [f for f in self._listeners if f != fn]

    def add_index_listener(self, fn: Callable[[SignalIndex], None]) -> None:
        """fn(index) after the databases were (re)read, in the loader's thread."""
        self._index_listeners = self._index_listeners + [fn]

    def remove_index_listener(self, fn: Callable[[SignalIndex], None]) -> None:
        self._index_listeners = [f for f in self._index_listeners if f != fn]

    def add_state_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        """fn(summary) when the hub's state changes (a hub thread; while a database is
        attached)."""
        self._state_listeners = self._state_listeners + [fn]

    def remove_state_listener(self, fn: Callable[[dict[str, Any]], None]) -> None:
        self._state_listeners = [f for f in self._state_listeners if f != fn]

    def _call_index_listeners(self, index: SignalIndex) -> None:
        for fn in list(self._index_listeners):
            try:
                fn(index)
            except Exception:
                self.log.exception("CAN bus %s: a database listener failed",
                                   self.hub.bus.label())

    def _decode_loop(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                while not self._queue and not self._stop.is_set():
                    self._cv.wait(0.5)
                batches = list(self._queue)
                self._queue.clear()
                self._busy, self._queued = self._queued, 0
            frames = [f for b in batches for f in b]
            for i in range(0, len(frames), CHUNK):
                if self._stop.is_set():     # (a backlog is not decoded for nobody)
                    break
                try:
                    self._decode(frames[i:i + CHUNK])
                except Exception:
                    self.log.exception("CAN bus %s: decoding failed", self.hub.bus.label())
            with self._cv:
                self._busy = 0
                self._cv.notify_all()

    def _unpack(self, m: MessageDef, data: bytes) -> list[SignalValue]:
        """unpack(); a message that fails has no values (logged once), the others go on."""
        try:
            return unpack(m, data)
        except Exception:
            if m.name not in self._undecoded:
                self._undecoded.add(m.name)
                self.log.exception("CAN bus %s: message %s could not be decoded",
                                   self.hub.bus.label(), m.name)
            return []

    def _decode(self, frames: list[Frame]) -> None:
        updates: list[SignalUpdate] = []
        listeners = self._listeners
        with self._lock:
            index = self._index
            sample_ns = max(0, int(self.cfg.sample_ms)) * 1_000_000
            cap = self._cap
            msgs = self._msgs
            for f in frames:
                if f.can_id & (CAN_ERR_FLAG | CAN_RTR_FLAG):
                    continue
                m = index.find(f.can_id)
                if m is None:
                    self._unknown += 1
                    if len(self._unknown_ids) < 256:
                        self._unknown_ids.add(f.can_id)
                    continue
                st = msgs.get(m.name)
                if st is None:
                    st = msgs[m.name] = _Msg(m)
                changed = f.data != st.data or not st.count
                st.can_id, st.ts, st.tx = f.can_id, f.ts, bool(f.flags & F_TX)
                if changed:
                    st.data = f.data
                    st.values = self._unpack(m, f.data)
                st.count += 1            # (after the data: last_data() takes no lock)
                self._decoded += 1
                for sig, raw, value in st.values:
                    s = st.sigs.get(sig.name)
                    if s is None:
                        continue
                    s.raw, s.value, s.ts = raw, value, f.ts
                    if isinstance(value, float) and not math.isfinite(value):
                        continue
                    s.lo = value if s.lo is None or value < s.lo else s.lo
                    s.hi = value if s.hi is None or value > s.hi else s.hi
                    if f.ts - s.sampled >= sample_ns or f.ts < s.sampled:
                        if s.hist is None:
                            s.hist = _History(cap)
                        elif s.hist.cap != cap:      # (signals.history changed)
                            s.hist = s.hist.resized(cap)
                        s.hist.add(f.ts, float(value))
                        s.sampled = f.ts
                if listeners:
                    updates.append(SignalUpdate(m, f.ts, f.can_id, f.data, changed, st.tx,
                                                st.values))
        if updates:
            for fn in listeners:
                try:
                    fn(updates)
                except Exception:
                    self.log.exception("CAN bus %s: a signal listener failed",
                                       self.hub.bus.label())

    def feed(self, frames: list[Frame]) -> None:
        """Decodes frames now, in the caller's thread (tests; frames from a file)."""
        for i in range(0, len(frames), CHUNK):
            self._decode(frames[i:i + CHUNK])

    def drain(self, timeout: float = 5.0) -> bool:
        """Waits until the frames handed over so far are decoded (tests)."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while self._queue or self._busy:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(min(left, 0.05))
        return True

    # ------------------------------------------------------------------ reading values
    def value(self, message: str, signal: str) -> Optional[dict[str, Any]]:
        """A signal's latest value: {value, raw, text, unit, ts (ns as text), min, max};
        None when it has none (yet)."""
        with self._lock:
            st = self._msgs.get(message)
            s = st.sigs.get(signal) if st is not None else None
            if s is None or not s.ts:
                return None
            return self._sig_dict(s)

    def values(self, message: str) -> dict[str, int | float]:
        """The latest physical values of a message's signals ({} before its first frame)."""
        with self._lock:
            st = self._msgs.get(message)
            return {sig.name: value for sig, _raw, value in st.values} if st else {}

    def last_data(self, message: str) -> Optional[bytes]:
        """The data of a message's latest frame. Without the lock, which the decoder may hold
        for a chunk of frames (this is called on the event loop): one reference is read."""
        st = self._msgs.get(message)
        return st.data if st is not None and st.count else None

    def latest(self, message: str) -> list[tuple[SignalDef, int | float, int | float, int]]:
        """(signal, raw, value, ts) of each signal of a message that has come, whatever
        multiplexer value it came with (without the lock, as last_data())."""
        st = self._msgs.get(message)
        if st is None:
            return []
        return [(s.sig, s.raw, s.value, s.ts) for s in st.sigs.values() if s.ts]

    def _last_raws(self, msg: MessageDef) -> dict[str, int | float]:
        """The latest raw value of each signal of a message, whatever multiplexer value it
        came with (without the lock, as last_data())."""
        st = self._msgs.get(msg.name)
        if st is None:
            return {}
        return {name: s.raw for name, s in st.sigs.items() if s.ts}

    @staticmethod
    def _sig_dict(s: _Sig) -> dict[str, Any]:
        sig = s.sig
        text = sig.choices.get(int(s.raw)) if sig.choices and not sig.is_float else None
        return {"value": json_number(s.value), "raw": json_number(s.raw), "text": text,
                "unit": sig.unit, "ts": str(s.ts), "min": s.lo, "max": s.hi}

    def snapshot(self, messages: Optional[list[str]] = None) -> dict[str, Any]:
        """JSON-ready: the databases, counters, and per message (seen ones; `messages`:
        just those, also unseen) its identifier, frame count, last time and data, and
        each signal's latest value (of a multiplexed message, those of every multiplexer
        value seen, each with its own time)."""
        out_msgs = []
        with self._lock:
            index = self._index
            names = messages if messages is not None else list(self._msgs)
            for name in names:
                m = index.by_name.get(name)
                if m is None:
                    continue
                st = self._msgs.get(name)
                entry: dict[str, Any] = {
                    "name": m.name, "id": fmt_id(m.can_id), "len": m.length,
                    "database": index.origin.get(m.name, ""), "senders": list(m.senders),
                    "cycle_ms": m.cycle_time, "count": st.count if st else 0,
                    "ts": str(st.ts) if st else "0", "data": st.data.hex() if st else "",
                    "tx": st.tx if st else False, "signals": []}
                if st is not None:
                    now = {sig.name for sig, _raw, _value in st.values}
                    entry["signals"] = [{"name": name, **self._sig_dict(s)}
                                        for name, s in st.sigs.items() if s.ts or name in now]
                out_msgs.append(entry)
            counts = {"decoded": self._decoded, "unknown": self._unknown,
                      "unknown_ids": sorted(fmt_id(i) for i in self._unknown_ids)[:64]}
        return {"databases": self.databases(), "messages": out_msgs,
                "dropped": self.dropped, **counts,
                "e2e": self.e2e.describe(),
                "warnings": index.warnings[:20] + self.e2e.warnings[:20],
                "decoding": self._session is not None}

    def history(self, message: str, signal: str, since_ns: int = 0) -> dict[str, Any]:
        """A signal's recent values for a plot: {message, signal, unit, t_ms: [ms since
        the epoch], values: [...]}, oldest first (empty lists when it has none)."""
        ts: list[int] = []
        vs: list[float] = []
        with self._lock:
            st = self._msgs.get(message)
            s = st.sigs.get(signal) if st is not None else None
            if s is None:
                m = self._index.by_name.get(message)
                if m is None or not any(x.name == signal for x in m.signals):
                    raise SignalsError("unknown-signal", f"no signal {message}.{signal}")
                unit = next(x.unit for x in m.signals if x.name == signal)
            else:
                unit = s.sig.unit
                if s.hist is not None:
                    ts, vs = s.hist.items(since_ns)
        return {"message": message, "signal": signal, "unit": unit,
                "t_ms": [t / 1e6 for t in ts], "values": [json_number(v) for v in vs]}

    # ------------------------------------------------------------------ sending
    def start_raws(self, msg: MessageDef) -> dict[str, int | float]:
        """The raw start values of a message's signals: signals.start_values, else the
        database's GenSigStartValue, else 0."""
        out: dict[str, int | float] = {}
        configured = self.cfg.start_values
        for sig in msg.signals:
            key = f"{msg.name}.{sig.name}"
            raw: int | float = sig.initial if sig.initial is not None else 0
            if key in configured:
                try:
                    raw = raw_value(sig, configured[key], strict=False)
                except EncodeError as e:
                    if key not in self._warned and len(self._warned) < 1000:
                        self._warned.add(key)
                        self.log.warning("CAN bus %s: start value of %s ignored: %s",
                                         self.hub.bus.label(), key, e)
            out[sig.name] = clip_raw(sig, raw)
        return out

    def raws(self, msg: MessageDef, values: Optional[Mapping[str, Any]] = None, *,
             base: str = "start", strict: bool = True) -> dict[str, int | float]:
        """Raw values for a frame of `msg`: `base` "start" (start values) or "last" (the
        latest frame of it, and the latest values of the signals its multiplexer left out,
        else start values), with `values` (physical, or a value table's name) put in; the
        multiplexers then select the signals given (_select). SignalsError for an unknown
        signal or a bad value."""
        raws = self.start_raws(msg)
        if base == "last":
            last = self.last_data(msg.name)
            if last is not None:
                raws.update(self._last_raws(msg))
                raws.update({sig.name: raw for sig, raw, _v in unpack(msg, last)})
        elif base != "start":
            raise SignalsError("bad-value", f"base is start or last, not {base!r}")
        sigs = {s.name: s for s in msg.signals}
        for name, value in (values or {}).items():
            sig = sigs.get(name)
            if sig is None:
                raise SignalsError("unknown-signal", f"message {msg.name} has no signal "
                                   f"{name!r}")
            try:
                raws[name] = raw_value(sig, value, strict=strict)
            except EncodeError as e:
                raise SignalsError("bad-value", str(e)) from None
        if values and strict:
            _select(msg, raws, values)
        return raws

    def flags_of(self, msg: MessageDef) -> int:
        """A message's frame flags: CAN FD (with bit rate switch on a bus whose data
        phase is faster) for an FD message."""
        if not _is_fd(msg):
            return 0
        b = self.hub.bus.bus
        return F_FD | (F_BRS if b.data_bitrate > b.bitrate else 0)

    def frame_data(self, msg: MessageDef, raws: Mapping[str, int | float], *,
                   e2e: bool = True) -> bytes:
        """The data of a frame of `msg` (padded to a CAN FD length when it needs one),
        its counter and checksum filled in (with `e2e`)."""
        data = pack(msg, raws)
        if _is_fd(msg) and len(data) != fd_length(len(data)):
            data += bytes(fd_length(len(data)) - len(data))
        if e2e:
            self.e2e.apply(msg, data)
        return bytes(data)

    def encode(self, message: str | int | MessageDef, values: Optional[Mapping[str, Any]] = None,
               *, base: str = "start", e2e: bool = True, strict: bool = True,
               ref: int = 0) -> TxRequest:
        """A frame of a message (by name, identifier or MessageDef) with these signal
        values (see raws()); with `e2e` its counter steps. SignalsError."""
        msg = message if isinstance(message, MessageDef) else self.message(message)
        data = self.frame_data(msg, self.raws(msg, values, base=base, strict=strict), e2e=e2e)
        return TxRequest(ref, msg.can_id, self.flags_of(msg), len(data), data, 0, 0)

    def send(self, session: Session, message: str | int | MessageDef,
             values: Optional[Mapping[str, Any]] = None, *, base: str = "start",
             e2e: bool = True, strict: bool = True, ref: int = 0) -> str:
        """Encodes a frame and submits it for `session` (CanHub.submit: "queued" or the
        refusal code; the result comes as the session's `tx` event). SignalsError for an
        unknown message or signal, or a bad value."""
        req = self.encode(message, values, base=base, e2e=e2e, strict=strict, ref=ref)
        return self.hub.submit(session, [req])[0]
