"""CAN databases: load DBC (and ARXML, KCD, SYM when cantools is installed) safely, then
decode frames into signal values and encode values into frames with a model of our own.

Loading never happens in the server process. ``load()`` starts a parser process (the same
Python, isolated: ``-I``, a bare environment; ``workerproc.py``), hands it the file, and
gets back a plain JSON model; the process runs under a wall-clock timeout everywhere, with RLIMIT_AS and
RLIMIT_CPU on POSIX, and its memory is watched (psutil, when there) where those limits do
not hold. Files over 16 MB are refused before anything is started. The parser checks every
length before it builds anything: a message longer than 64 bytes or a signal longer than
64 bits refuses the file. The returned model is checked again here, and ``decode`` /
``encode`` work on it alone: no cantools object ever reaches the server.

DBC is read by our own parser (``_dbcparse``), so the most common format needs no optional
package and its limits are ours; cantools reads ARXML, KCD and SYM (``_dbccantools``).
A frozen (PyInstaller) build has no Python to start: its entry point must hand
``WORKER_ARG`` to ``worker_main()`` before anything else."""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence, Union

from ... import workerproc
from ..frame import CAN_EFF_FLAG, CAN_EFF_MASK, CAN_ERR_FLAG, CAN_RTR_FLAG, Frame

FORMATS = ("dbc", "arxml", "kcd", "sym")
WORKER_ARG = "--can-database-worker"
_WORKER = "ser2netweb.can.decode.dbc:worker_main"
MAX_MESSAGE_BYTES = 64
MAX_SIGNAL_BITS = 64
MAX_NAME = 256
MAX_TEXT = 4096
_EXTENSIONS = {".dbc": "dbc", ".arxml": "arxml", ".xml": "arxml", ".kcd": "kcd", ".sym": "sym"}


class DbcError(ValueError):
    """A database that was not loaded (str: an English sentence for the log and the UI)."""


class EncodeError(ValueError):
    """Values that do not make a frame of the message (str: what is wrong)."""


@dataclass
class Limits:
    max_bytes: int = 16 << 20       # the file
    timeout: float = 30.0           # s, wall clock, for the whole parse
    cpu_seconds: int = 30           # RLIMIT_CPU of the parser process (POSIX)
    memory_mb: int = 1024           # RLIMIT_AS (POSIX) / resident size (watched) of the parser
    max_messages: int = 20000
    max_signals: int = 200000
    max_choices: int = 500000


# --------------------------------------------------------------------------- the model
@dataclass
class SignalDef:
    name: str
    start: int                      # start bit as the DBC has it (big endian: its MSB, sawtooth)
    length: int                     # bits, 1..64
    byte_order: str = "little_endian"   # | "big_endian"
    signed: bool = False
    is_float: bool = False          # IEEE float (32 bits) / double (64)
    scale: int | float = 1
    offset: int | float = 0
    minimum: int | float | None = None
    maximum: int | float | None = None
    unit: str = ""
    choices: dict[int, str] = field(default_factory=dict)
    comment: str = ""
    initial: int | float | None = None   # raw start value (GenSigStartValue)
    receivers: list[str] = field(default_factory=list)
    is_multiplexer: bool = False
    multiplexer_ids: list[tuple[int, int]] | None = None   # ranges of the multiplexer's raw value
    multiplexer_signal: str | None = None

    def __post_init__(self) -> None:
        if self.byte_order == "little_endian":
            self._first, self._last = self.start, self.start + self.length - 1
        else:
            msb = (self.start // 8) * 8 + (7 - self.start % 8)
            self._first, self._last = msb, msb + self.length - 1
        self._mask = (1 << self.length) - 1

    @property
    def raw_range(self) -> tuple[int, int]:
        if self.signed:
            return -(1 << (self.length - 1)), (1 << (self.length - 1)) - 1
        return 0, (1 << self.length) - 1

    def fits(self, n_bytes: int) -> bool:
        return self._last < 8 * n_bytes

    def selected_by(self, raw: int | float) -> bool:
        return self.multiplexer_ids is None or any(lo <= raw <= hi for lo, hi in self.multiplexer_ids)

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "start": self.start, "length": self.length,
                "byte_order": self.byte_order, "signed": self.signed, "float": self.is_float,
                "scale": self.scale, "offset": self.offset, "minimum": self.minimum,
                "maximum": self.maximum, "unit": self.unit,
                "choices": {str(k): v for k, v in self.choices.items()}, "comment": self.comment,
                "initial": self.initial, "receivers": list(self.receivers),
                "is_multiplexer": self.is_multiplexer,
                "multiplexer_ids": [list(r) for r in self.multiplexer_ids]
                if self.multiplexer_ids is not None else None,
                "multiplexer_signal": self.multiplexer_signal}


@dataclass
class MessageDef:
    frame_id: int                   # without flags
    extended: bool
    name: str
    length: int                     # bytes, 0..64
    senders: list[str] = field(default_factory=list)
    cycle_time: int | None = None   # ms
    comment: str = ""
    fd: bool = False
    protocol: str = ""              # "" | "j1939": matched by PGN
    signals: list[SignalDef] = field(default_factory=list)

    @property
    def can_id(self) -> int:
        return self.frame_id | (CAN_EFF_FLAG if self.extended else 0)

    def signal(self, name: str) -> SignalDef:
        for s in self.signals:
            if s.name == name:
                return s
        raise KeyError(f"message {self.name} has no signal {name}")

    def to_dict(self) -> dict[str, Any]:
        return {"frame_id": self.frame_id, "extended": self.extended, "name": self.name,
                "length": self.length, "senders": list(self.senders), "cycle_time": self.cycle_time,
                "comment": self.comment, "fd": self.fd, "protocol": self.protocol,
                "signals": [s.to_dict() for s in self.signals]}


@dataclass
class Database:
    format: str = "dbc"
    version: str = ""
    nodes: list[str] = field(default_factory=list)
    protocol: str = ""
    comment: str = ""
    bus_type: str = ""
    messages: list[MessageDef] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._index()

    def _index(self) -> None:
        self._by_id: dict[int, MessageDef] = {m.can_id: m for m in self.messages}
        self._by_name: dict[str, MessageDef] = {m.name: m for m in self.messages}
        self._by_pgn: dict[int, MessageDef] = {}
        for m in self.messages:
            if m.protocol == "j1939" and m.extended:
                self._by_pgn.setdefault(_pgn(m.frame_id), m)

    def find(self, can_id: int) -> MessageDef | None:
        """The message of a frame's identifier (with its flags); J1939 messages also by PGN
        (any source address, and destination for PDU1)."""
        m = self._by_id.get(can_id & (CAN_EFF_FLAG | CAN_EFF_MASK))
        if m is None and can_id & CAN_EFF_FLAG and self._by_pgn:
            m = self._by_pgn.get(_pgn(can_id & CAN_EFF_MASK))
        return m

    def message(self, which: str | int) -> MessageDef:
        """A message by name, or by identifier (with CAN_EFF_FLAG for 29 bits)."""
        m = self._by_name.get(which) if isinstance(which, str) else self.find(which)
        if m is None:
            raise KeyError(f"no message {which!r} in the database")
        return m

    def to_dict(self) -> dict[str, Any]:
        return {"format": self.format, "version": self.version, "nodes": list(self.nodes),
                "protocol": self.protocol, "comment": self.comment, "bus_type": self.bus_type,
                "messages": [m.to_dict() for m in self.messages], "warnings": list(self.warnings)}

    @classmethod
    def from_dict(cls, d: Any, limits: Limits | None = None) -> Database:
        """The model from its dict form, checked: DbcError for anything a parser of ours
        cannot have made."""
        lim = limits or Limits()
        try:
            return _model(d, lim)
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            if isinstance(e, DbcError):
                raise
            raise DbcError(f"the database model is broken: {type(e).__name__}: {e}") from None


def _pgn(frame_id: int) -> int:
    pf = (frame_id >> 16) & 0xFF
    pgn = (frame_id >> 8) & 0x3FF00
    return pgn | ((frame_id >> 8) & 0xFF) if pf >= 240 else pgn


def _str(v: Any, most: int = MAX_TEXT) -> str:
    if v is None:
        return ""
    if not isinstance(v, str):
        raise TypeError(f"text expected, got {type(v).__name__}")
    return v[:most]


def _numeric(v: Any, allow_none: bool = True) -> int | float | None:
    if v is None and allow_none:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise TypeError(f"number expected, got {type(v).__name__}")
    if isinstance(v, float) and v != v:
        raise ValueError("NaN")
    return v


def _int(v: Any, lo: int, hi: int, what: str) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        raise DbcError(f"the database model has {what} {v!r} (allowed {lo}..{hi})")
    return v


def _packs(sig: SignalDef, raw: int | float) -> bool:
    """Whether a floating-point signal can hold a raw value."""
    try:
        struct.pack("<f" if sig.length == 32 else "<d", float(raw))
    except OverflowError:
        return False
    return True


def _model(d: Mapping[str, Any], lim: Limits) -> Database:
    msgs = d["messages"]
    if not isinstance(msgs, list) or len(msgs) > lim.max_messages:
        raise DbcError(f"a database of more than {lim.max_messages} messages is not loaded")
    messages: list[MessageDef] = []
    warnings = [_str(w, 1000) for w in list(d.get("warnings") or [])[:200]]
    n_signals = n_choices = 0
    for m in msgs:
        ext = bool(m["extended"])
        length = _int(m["length"], 0, MAX_MESSAGE_BYTES, "a message length")
        signals = []
        for s in m["signals"]:
            n_signals += 1
            if n_signals > lim.max_signals:
                raise DbcError(f"a database of more than {lim.max_signals} signals is not loaded")
            choices = {}
            for k, v in dict(s.get("choices") or {}).items():
                n_choices += 1
                if n_choices > lim.max_choices:
                    raise DbcError(f"a database of more than {lim.max_choices} value descriptions "
                                   "is not loaded")
                choices[int(k)] = _str(v)
            ids = s.get("multiplexer_ids")
            ranges = None
            if ids is not None:
                ranges = [(int(lo), int(hi)) for lo, hi in list(ids)[:4096]]
            order = s["byte_order"]
            if order not in ("little_endian", "big_endian"):
                raise DbcError(f"the database model has the byte order {order!r}")
            sig = SignalDef(
                name=_str(s["name"], MAX_NAME), start=_int(s["start"], 0, 8 * MAX_MESSAGE_BYTES - 1, "a start bit"),
                length=_int(s["length"], 1, MAX_SIGNAL_BITS, "a signal length"), byte_order=order,
                signed=bool(s["signed"]), is_float=bool(s.get("float", False)),
                scale=_numeric(s.get("scale", 1), False) or 1, offset=_numeric(s.get("offset", 0), False) or 0,
                minimum=_numeric(s.get("minimum")), maximum=_numeric(s.get("maximum")),
                unit=_str(s.get("unit")), choices=choices, comment=_str(s.get("comment")),
                initial=_numeric(s.get("initial")),
                receivers=[_str(r, MAX_NAME) for r in list(s.get("receivers") or [])[:256]],
                is_multiplexer=bool(s.get("is_multiplexer", False)), multiplexer_ids=ranges,
                multiplexer_signal=_str(s["multiplexer_signal"], MAX_NAME) if s.get("multiplexer_signal") else None)
            if sig.is_float and sig.length not in (32, 64):
                raise DbcError(f"signal {sig.name} is a float of {sig.length} bits")
            if sig.is_float and sig.initial is not None and not _packs(sig, sig.initial):
                if len(warnings) < 200:
                    warnings.append(f"signal {sig.name} of message {_str(m['name'], MAX_NAME)} has "
                                    f"the start value {short_number(sig.initial)}, which does not "
                                    f"fit in a {sig.length}-bit float; left out")
                sig.initial = None
            if not sig.fits(length):
                raise DbcError(f"signal {sig.name} does not fit in its message ({length} bytes)")
            signals.append(sig)
        cycle = m.get("cycle_time")
        messages.append(MessageDef(
            frame_id=_int(m["frame_id"], 0, CAN_EFF_MASK if ext else 0x7FF, "an identifier"),
            extended=ext, name=_str(m["name"], MAX_NAME), length=length,
            senders=[_str(x, MAX_NAME) for x in list(m.get("senders") or [])[:256]],
            cycle_time=_int(cycle, 1, 1 << 31, "a cycle time") if cycle is not None else None,
            comment=_str(m.get("comment")), fd=bool(m.get("fd", False)),
            protocol="j1939" if m.get("protocol") == "j1939" else "", signals=signals))
    return Database(format=_str(d.get("format"), 16) or "dbc", version=_str(d.get("version")),
                    nodes=[_str(n, MAX_NAME) for n in list(d.get("nodes") or [])[:4096]],
                    protocol=_str(d.get("protocol"), 32), comment=_str(d.get("comment")),
                    bus_type=_str(d.get("bus_type"), 64), messages=messages,
                    warnings=warnings)


# --------------------------------------------------------------------------- bits
def read_raw(sig: SignalDef, data: bytes) -> int | float:
    """The raw value of a signal in a frame's data (signed / float applied)."""
    n = len(data)
    if sig.byte_order == "little_endian":
        raw = (int.from_bytes(data, "little") >> sig._first) & sig._mask
    else:
        raw = (int.from_bytes(data, "big") >> (8 * n - 1 - sig._last)) & sig._mask
    if sig.is_float:
        if sig.length == 32:
            return float(struct.unpack("<f", raw.to_bytes(4, "little"))[0])
        return float(struct.unpack("<d", raw.to_bytes(8, "little"))[0])
    if sig.signed and raw >> (sig.length - 1):
        raw -= 1 << sig.length
    return raw


def write_raw(sig: SignalDef, data: bytearray, raw: int | float) -> None:
    """Put a raw value into `data` (in place)."""
    if sig.is_float:
        bits = int.from_bytes(struct.pack("<f" if sig.length == 32 else "<d", float(raw)), "little")
    else:
        bits = int(raw) & sig._mask
    n = len(data)
    if sig.byte_order == "little_endian":
        whole = int.from_bytes(data, "little")
        shift = sig._first
        whole = (whole & ~(sig._mask << shift)) | (bits << shift)
        data[:] = whole.to_bytes(n, "little")
    else:
        whole = int.from_bytes(data, "big")
        shift = 8 * n - 1 - sig._last
        whole = (whole & ~(sig._mask << shift)) | (bits << shift)
        data[:] = whole.to_bytes(n, "big")


# integers past it are computed as floats (infinite, if need be): float() can't take them
_INT_MAX = 1 << 1000


def _is_integer(v: int | float) -> bool:
    return isinstance(v, int) or float(v).is_integer()


def to_physical(sig: SignalDef, raw: int | float, choices: bool = True) -> Any:
    """The value a raw value stands for, as cantools gives it: the choice's name (when
    `choices`), else raw * scale + offset (an int when both are integers)."""
    if choices and sig.choices:
        try:
            name = sig.choices.get(int(raw))
        except (ValueError, OverflowError):      # a float that is NaN or infinite
            name = None
        if name is not None:
            return name
    s, o = sig.scale, sig.offset
    if s == 1 and o == 0:
        return raw
    if _is_integer(s) and _is_integer(o) and not sig.is_float:
        value = raw * int(s) + int(o)
        if -_INT_MAX < value < _INT_MAX:
            return value
        s, o = float(s), float(o)
    return raw * s + o


def to_raw(sig: SignalDef, value: Any, *, strict: bool = True) -> int | float:
    """The raw value for a physical value (a number, or a choice's name), as cantools
    computes it. A name that stands for several raw values is refused with `strict`, else
    the first one of them."""
    if isinstance(value, str):
        found = [k for k, v in sig.choices.items() if v == value]
        if not found:
            raise EncodeError(f"signal {sig.name} has no value named {value!r}")
        if strict and len(found) > 1:
            numbers = ", ".join(str(to_physical(sig, k, False)) for k in found[:8])
            raise EncodeError(f"signal {sig.name} has {len(found)} values named {value!r}: "
                              f"give the number ({numbers}{', ...' if len(found) > 8 else ''})")
        return found[0]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EncodeError(f"signal {sig.name}: a number or a value name is needed, not {value!r}")
    s, o = sig.scale, sig.offset
    if sig.is_float:
        # (a value past the float's range, or an integer past any float's, can't be put in
        # the frame)
        try:
            raw = value if s == 1 and o == 0 else (value - o) / s
            struct.pack("<f" if sig.length == 32 else "<d", float(raw))
        except OverflowError:
            raise EncodeError(f"signal {sig.name}: {short_number(value)} does not fit in a "
                              f"{sig.length}-bit float") from None
        return raw
    try:
        if s == 1 and o == 0:
            return round(value)
        if _is_integer(s) and _is_integer(o):
            r = value - int(o)
            q, rem = divmod(r, int(s))
            return round(q if rem == 0 else r / int(s))
        return round((value - o) / s)
    except (OverflowError, ValueError):   # (infinite or NaN: no whole raw value)
        raise EncodeError(f"signal {sig.name}: {short_number(value)} gives no finite raw "
                          "value") from None


def short_number(value: Any) -> str:
    """A value for a message (its repr; a huge integer from JSON cut short)."""
    text = repr(value)
    if isinstance(value, int) and len(text) > 32:
        return f"{text[:24]}... ({len(text.lstrip('-'))} digits)"
    return text


# --------------------------------------------------------------------------- decode
def decode_message(msg: MessageDef, data: bytes, *, choices: bool = True) -> dict[str, Any]:
    """The signals of one message in `data`: the ones that fit in it and that the
    multiplexer selects (a value of a multiplexer not present leaves its signals out)."""
    raws: dict[str, int | float] = {}
    for sig in msg.signals:
        if sig.fits(len(data)):
            raws[sig.name] = read_raw(sig, data)
    by_name = {s.name: s for s in msg.signals}
    present: dict[str, bool] = {}

    def is_present(sig: SignalDef, depth: int = 0) -> bool:
        if sig.name in present:
            return present[sig.name]
        ok = sig.name in raws
        if ok and sig.multiplexer_signal is not None:
            mux = by_name.get(sig.multiplexer_signal)
            ok = (mux is not None and depth < 16 and is_present(mux, depth + 1)
                  and sig.selected_by(raws[mux.name]))
        present[sig.name] = ok
        return ok

    return {s.name: to_physical(s, raws[s.name], choices) for s in msg.signals if is_present(s)}


def decode(db: Database, frame: Frame, *, choices: bool = True) -> dict[str, Any] | None:
    """{signal: value} of a frame, None when the database has no message for it."""
    if frame.can_id & (CAN_ERR_FLAG | CAN_RTR_FLAG):
        return None
    msg = db.find(frame.can_id)
    if msg is None:
        return None
    return decode_message(msg, frame.data, choices=choices)


# --------------------------------------------------------------------------- encode
EncodeHook = Callable[[MessageDef, bytearray], None]


def encode(db: Database | None, message: Union[str, int, MessageDef], values: Mapping[str, Any], *,
           strict: bool = True, padding: int = 0x00,
           hooks: Sequence[EncodeHook] = ()) -> bytes:
    """The data bytes of a message (by name, identifier or MessageDef) with these values.
    The signals the multiplexer values select are written; a missing one is an error with
    `strict`, else its start value (or 0). `strict` also refuses values outside the
    signal's minimum..maximum; without it values outside the raw range are cut to it.
    `hooks` run on the finished bytes in order (counters, checksums)."""
    if isinstance(message, MessageDef):
        msg = message
    else:
        if db is None:
            raise EncodeError("a message name or identifier needs the database")
        try:
            msg = db.message(message)
        except KeyError as e:
            raise EncodeError(str(e.args[0])) from None
    data = bytearray([padding & 0xFF] * msg.length)
    by_name = {s.name: s for s in msg.signals}
    unknown = [k for k in values if k not in by_name]
    if strict and unknown:
        raise EncodeError(f"message {msg.name} has no signal {unknown[0]}")
    raws: dict[str, int | float] = {}

    def raw_of(sig: SignalDef) -> int | float | None:
        if sig.name in raws:
            return raws[sig.name]
        if sig.name in values:
            raw = to_raw(sig, values[sig.name], strict=strict)
            v = values[sig.name]
            if strict and not isinstance(v, str):
                if sig.minimum is not None and v < sig.minimum or sig.maximum is not None and v > sig.maximum:
                    raise EncodeError(f"signal {sig.name}: {v} is outside {sig.minimum}..{sig.maximum}")
        elif strict:
            return None
        else:
            raw = sig.initial if sig.initial is not None else 0
        if not sig.is_float:
            lo, hi = sig.raw_range
            if not lo <= raw <= hi:
                if strict:
                    raise EncodeError(f"signal {sig.name}: raw value {raw} does not fit in "
                                      f"{sig.length} bits")
                raw = min(max(int(raw), lo), hi)
        raws[sig.name] = raw
        return raw

    def selected(sig: SignalDef, depth: int = 0) -> bool:
        if sig.multiplexer_signal is None:
            return True
        mux = by_name.get(sig.multiplexer_signal)
        if mux is None or depth > 16 or not selected(mux, depth + 1):
            return False
        raw = raw_of(mux)
        return raw is not None and sig.selected_by(raw)

    for sig in msg.signals:
        if not selected(sig):
            continue
        raw = raw_of(sig)
        if raw is None:
            raise EncodeError(f"message {msg.name}: no value for signal {sig.name}")
        write_raw(sig, data, raw)
    for hook in hooks:
        hook(msg, data)
    return bytes(data)


def counter_hook(signal: str, start: int = 0, step: int = 1) -> EncodeHook:
    """A hook that writes a rolling counter into `signal` (wrapping at its bit length)."""
    state = {"n": start}

    def hook(msg: MessageDef, data: bytearray) -> None:
        sig = msg.signal(signal)
        write_raw(sig, data, state["n"] % (1 << sig.length))
        state["n"] += step

    return hook


def checksum_hook(signal: str, fn: Callable[[bytes], int] | None = None,
                  cover: Callable[[bytes], bytes] | None = None) -> EncodeHook:
    """A hook that writes `fn` (default: CRC-8 SAE J1850) of the data, with the checksum
    signal's own bits zeroed (or of `cover(data)`), into `signal`. Run it after the
    counter hook."""
    func = fn or crc8_sae_j1850

    def hook(msg: MessageDef, data: bytearray) -> None:
        sig = msg.signal(signal)
        write_raw(sig, data, 0)
        value = func(cover(bytes(data)) if cover else bytes(data))
        write_raw(sig, data, value & sig._mask)

    return hook


def crc8_sae_j1850(data: bytes, init: int = 0xFF, xor_out: int = 0xFF) -> int:
    """CRC-8 SAE J1850 (polynomial 0x1D, start and final XOR 0xFF). AUTOSAR E2E profile 1 has
    the polynomial, but not these start and XOR values: not the CRC of that profile."""
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1D) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ xor_out


def xor8(data: bytes) -> int:
    out = 0
    for b in data:
        out ^= b
    return out


def sum8(data: bytes) -> int:
    return sum(data) & 0xFF


# --------------------------------------------------------------------------- loading
def detect_format(data: bytes, filename: str = "") -> str:
    """dbc / arxml / kcd / sym, by the name, else by the content; DbcError if neither tells."""
    ext = os.path.splitext(filename)[1].lower()
    if ext in _EXTENSIONS:
        return _EXTENSIONS[ext]
    head = data[:4096].decode("utf-8", "replace").lstrip("﻿").lstrip()
    if head.startswith("<"):
        if "<NetworkDefinition" in head or "kayak" in head.lower():
            return "kcd"
        return "arxml"
    if "FormatVersion=" in head or head.startswith("{ENUMS}") or "{SENDRECEIVE}" in head:
        return "sym"
    if any(k in head for k in ("VERSION", "BO_ ", "NS_ ", "BU_:")):
        return "dbc"
    raise DbcError("not a CAN database this server can read (DBC, ARXML, KCD, SYM)")


def load_file(path: str, fmt: str | None = None, *, limits: Limits | None = None) -> Database:
    lim = limits or Limits()
    with open(path, "rb") as f:
        data = f.read(lim.max_bytes + 1)
    return load(data, fmt, filename=os.path.basename(path), limits=lim)


def load(data: bytes, fmt: str | None = None, *, filename: str = "", limits: Limits | None = None,
         _target: str = _WORKER) -> Database:
    """A database from a file's bytes, parsed in a separate process (see the module's
    text). Blocks for as long as the parse takes (at most `limits.timeout`): call it from
    a thread, not the event loop. DbcError says why a file was not loaded."""
    lim = limits or Limits()
    if len(data) > lim.max_bytes:
        raise DbcError(f"the database file is larger than {lim.max_bytes >> 20} MB")
    fmt = fmt or detect_format(data, filename)
    if fmt not in FORMATS:
        raise DbcError(f"unknown database format {fmt!r} (known: {', '.join(FORMATS)})")
    result = _run_worker(data, fmt, lim, _target)
    return Database.from_dict(result, lim)


def worker_command(target: str = _WORKER) -> list[str]:
    """The command line of the parser process (workerproc.command: in a frozen build it
    runs from the server's own unpacked bundle, see workerproc.py)."""
    return workerproc.command(WORKER_ARG, target)


class _MemoryWatch:
    """Kills the parser when its resident size passes the limit (psutil; where RLIMIT_AS
    does not hold, and as a second guard where it does)."""

    def __init__(self, proc: subprocess.Popen[bytes], limit_mb: int) -> None:
        self.killed = False
        self._stop = threading.Event()
        try:
            import psutil
            self._ps: Any = psutil.Process(proc.pid)
        except Exception:      # no psutil, or the process is gone already
            self._ps = None
            return
        self._proc, self._limit = proc, limit_mb << 20
        self._thread = threading.Thread(target=self._run, name="can-db-memory", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.05):
            try:
                if self._ps.memory_info().rss > self._limit:
                    self.killed = True
                    self._proc.kill()
                    return
            except Exception:
                return

    def stop(self) -> None:
        self._stop.set()


def _run_worker(data: bytes, fmt: str, lim: Limits, target: str) -> dict[str, Any]:
    head = json.dumps({"format": fmt, "size": len(data), "cpu_seconds": lim.cpu_seconds,
                       "memory_mb": lim.memory_mb, "max_messages": lim.max_messages,
                       "max_signals": lim.max_signals, "max_choices": lim.max_choices}).encode()
    payload = struct.pack(">I", len(head)) + head + data
    try:
        proc = workerproc.popen(worker_command(target), stderr=subprocess.PIPE)
    except OSError as e:
        raise DbcError(f"the database parser could not be started: {e}") from None
    watch = _MemoryWatch(proc, lim.memory_mb)
    try:
        out, err = proc.communicate(payload, timeout=lim.timeout)
    except subprocess.TimeoutExpired:
        workerproc.kill(proc)
        raise DbcError(f"reading the database took longer than {lim.timeout:g} s; it was "
                       "stopped") from None
    finally:
        watch.stop()
    if watch.killed:
        raise DbcError(f"reading the database needed more than {lim.memory_mb} MB of memory; "
                       "it was stopped")
    code = proc.returncode
    if code != 0 or not out:
        if code in (-24, -9) and sys.platform != "win32":        # SIGXCPU, SIGKILL (RLIMIT_CPU)
            raise DbcError(f"reading the database needed more than {lim.cpu_seconds} s of "
                           "processor time; it was stopped")
        last = err.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
        raise DbcError(f"the database parser stopped (exit status {code}){': ' + last[0][:300] if last[0] else ''}")
    try:
        result = json.loads(out)
    except ValueError:
        raise DbcError("the database parser gave no readable answer") from None
    if not isinstance(result, dict) or not result.get("ok"):
        error = result.get("error") if isinstance(result, dict) else None
        raise DbcError(str(error or "the database could not be read")[:1000])
    db = result.get("db")
    if not isinstance(db, dict):
        raise DbcError("the database parser gave no model")
    return db


def _limit(kind: str, value: int, hard_extra: int = 0) -> bool:
    """Lower a resource limit of this process (soft `value`, hard `value + hard_extra`)."""
    if sys.platform == "win32":
        return False
    try:
        import resource
    except ImportError:
        return False
    which = getattr(resource, kind)
    try:
        _soft, hard = resource.getrlimit(which)
        want = value + hard_extra
        new_hard = want if hard == resource.RLIM_INFINITY or hard > want else hard
        new = (min(value, new_hard), new_hard)
        if hasattr(resource, "prlimit"):   # Linux: prlimit64 (the systemd unit denies setrlimit)
            resource.prlimit(0, which, new)
        else:
            resource.setrlimit(which, new)
    except (OSError, ValueError):
        return False
    return True


def _read_exact(f: Any, n: int) -> bytes:
    chunks = []
    while n > 0:
        b = f.read(n)
        if not b:
            break
        chunks.append(b)
        n -= len(b)
    return b"".join(chunks)


def _decode_text(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):      # (UTF-16 with its byte order mark)
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def parse_here(data: bytes, fmt: str, lim: Limits) -> dict[str, Any]:
    """The model of a file, parsed in THIS process: what the parser process runs. Never
    call it in the server with a file from outside; ``load()`` is the safe way."""
    text = _decode_text(data)
    opts = {"max_messages": lim.max_messages, "max_signals": lim.max_signals,
            "max_choices": lim.max_choices}
    if fmt == "dbc":
        from ._dbcparse import parse
        return parse(text, **opts)
    from ._dbccantools import parse as parse_cantools, prescan
    prescan(text, fmt)
    try:
        import cantools  # noqa: F401
    except ImportError:
        raise ValueError(f"{fmt.upper()} databases need cantools, which is not installed "
                         "(pip install cantools)") from None
    return parse_cantools(text, fmt, **opts)


def worker_main() -> int:
    """The parser process (``WORKER_ARG`` of a frozen build runs this)."""
    return serve(parse_here)


def serve(parse: Callable[[bytes, str, Limits], dict[str, Any]]) -> int:
    """What the parser process does with `parse`: the request from stdin (u32 length,
    JSON header, the file), its own limits lowered first, the answer to stdout as JSON
    ({"ok": true, "db": model} or {"ok": false, "error": text})."""
    workerproc.ignore_stop_signals()      # (the server stops it: workerproc.py)
    inp, out = sys.stdin.buffer, sys.stdout.buffer
    raw = _read_exact(inp, 4)
    if len(raw) < 4:
        return 2
    (n,) = struct.unpack(">I", raw)
    if n > 1 << 16:
        return 2
    head = json.loads(_read_exact(inp, n))
    lim = Limits(cpu_seconds=int(head["cpu_seconds"]), memory_mb=int(head["memory_mb"]),
                 max_messages=int(head["max_messages"]), max_signals=int(head["max_signals"]),
                 max_choices=int(head["max_choices"]))
    _limit("RLIMIT_CPU", max(1, lim.cpu_seconds), 1)    # SIGXCPU first, SIGKILL a second later
    _limit("RLIMIT_AS", lim.memory_mb << 20)
    _limit("RLIMIT_FSIZE", 0)
    data = _read_exact(inp, int(head["size"]))
    fmt = str(head["format"])
    try:
        answer: dict[str, Any] = {"ok": True, "db": parse(data, fmt, lim)}
    except MemoryError:
        answer = {"ok": False, "error": f"reading the database needed more than {lim.memory_mb} MB "
                                        "of memory; it was stopped"}
    except ValueError as e:      # our parsers' DbcSyntaxError, a missing cantools
        answer = {"ok": False, "error": str(e)}
    except Exception as e:       # cantools' ParseError and anything else it raises
        answer = {"ok": False, "error": f"the {fmt.upper()} file could not be read: "
                                        f"{type(e).__name__}: {str(e)[:500]}"}
    out.write(json.dumps(answer).encode())
    out.flush()
    return 0
