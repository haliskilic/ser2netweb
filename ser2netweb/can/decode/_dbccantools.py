"""ARXML, KCD and SYM databases through cantools, into the plain model of ``dbc``: runs in
the parser process only. Before cantools sees a file, its lengths and positions are
checked (cantools builds strings as long as a message's bit count, so one absurd number
costs gigabytes) and XML with a document type or entities is refused."""
from __future__ import annotations

import re
from typing import Any

from ._dbcparse import (MAX_CYCLE_MS, MAX_MESSAGE_BYTES, MAX_SIGNAL_BITS, MAX_TEXT, MAX_WARNINGS,
                        DbcSyntaxError, _merge, bit_range)

# the largest length / position a file may name before parsing: room for the large PDUs
# of Ethernet clusters an ARXML may describe besides its CAN ones (cantools' cost per
# message is about its bit count in bytes; the parser's memory limit bounds the total)
MAX_NUMBER = 1 << 20

_XML_DECL = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.I)
_ARXML_NUMBERS = re.compile(r"<([A-Z0-9-]*(?:LENGTH|POSITION|SIZE)[A-Z0-9-]*)>\s*(\d+)\s*<")
_KCD_NUMBERS = re.compile(r"\b(length|offset)\s*=\s*[\"'](\d+)[\"']", re.I)
_SYM_NUMBERS = (re.compile(r"^\s*Len\s*=\s*(\d+)", re.M),
                re.compile(r"^\s*Var\s*=\s*\S+\s+\S+\s+(\d+)\s*,\s*(\d+)", re.M),
                re.compile(r"^\s*Sig\s*=\s*\S+\s+\S+\s+(\d+)", re.M))


def prescan(text: str, fmt: str) -> None:
    """Refuse what would make cantools allocate without bound (DbcSyntaxError)."""
    numbers: list[str] = []
    if fmt in ("arxml", "kcd"):
        m = _XML_DECL.search(text)
        if m:
            raise DbcSyntaxError(f"the file declares an XML {m[1].upper()}; databases with "
                                 "document types or entities are not read")
    if fmt == "arxml":
        numbers = [m[2] for m in _ARXML_NUMBERS.finditer(text)]
    elif fmt == "kcd":
        numbers = [m[2] for m in _KCD_NUMBERS.finditer(text)]
    elif fmt == "sym":
        for rx in _SYM_NUMBERS:
            for m in rx.finditer(text):
                numbers += [g for g in m.groups() if g]
    for n in numbers:
        if len(n) > 7 or int(n) > MAX_NUMBER:
            raise DbcSyntaxError(f"the file names a length or position of {n[:12]}; at most "
                                 f"{MAX_NUMBER} is read")


def _comment(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("EN") or value.get(None) or next(iter(value.values()), "")
    return str(value or "")[:MAX_TEXT]


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def parse(text: str, fmt: str, *, max_messages: int = 20000, max_signals: int = 200000,
          max_choices: int = 500000) -> dict[str, Any]:
    prescan(text, fmt)
    import cantools  # the parser process only; cantools is optional

    db: Any = cantools.database.load_string(text, database_format=fmt, strict=False)
    warnings: list[str] = []

    def warn(msg: str) -> None:
        if len(warnings) < MAX_WARNINGS:
            warnings.append(msg)

    messages: list[dict[str, Any]] = []
    n_signals = n_choices = 0
    # (a KCD or ARXML file may describe a whole vehicle: a bus's frame could be shown as
    # another bus's message of the same identifier)
    buses = sorted({str(m.bus_name)[:64] for m in db.messages if getattr(m, "bus_name", None)})
    if len(buses) > 1:
        warn(f"the file describes {len(buses)} CAN buses ({', '.join(buses[:8])}"
             f"{', ...' if len(buses) > 8 else ''}): their messages are read as one bus's, and "
             "of several with one identifier the first counts; a file of this bus alone is safer")
    for m in db.messages:
        if len(messages) >= max_messages:
            raise DbcSyntaxError(f"more than {max_messages} messages")
        if not 0 <= int(m.length) <= MAX_MESSAGE_BYTES:
            warn(f"message {m.name} is {m.length} bytes long; left out")
            continue
        signals = []
        for s in m.signals:
            n_signals += 1
            if n_signals > max_signals:
                raise DbcSyntaxError(f"more than {max_signals} signals")
            sig: dict[str, Any] = {
                "name": str(s.name)[:256], "start": int(s.start), "length": int(s.length),
                "byte_order": "big_endian" if s.byte_order == "big_endian" else "little_endian",
                "signed": bool(s.is_signed), "float": bool(s.is_float),
                "scale": _number(s.scale) or 1, "offset": _number(s.offset) or 0,
                "minimum": _number(s.minimum), "maximum": _number(s.maximum),
                "unit": str(s.unit or "")[:MAX_TEXT], "choices": {}, "comment": _comment(s.comment),
                "initial": _number(getattr(s, "raw_initial", None)),
                "receivers": [str(r) for r in (s.receivers or [])][:256],
                "is_multiplexer": bool(s.is_multiplexer), "multiplexer_ids": None,
                "multiplexer_signal": str(s.multiplexer_signal) if s.multiplexer_signal else None}
            if not 1 <= sig["length"] <= MAX_SIGNAL_BITS or not 0 <= sig["start"] < 8 * MAX_MESSAGE_BYTES \
                    or bit_range(sig)[1] >= 8 * int(m.length):
                warn(f"signal {s.name} of message {m.name} does not fit in it; left out")
                continue
            for k, v in (s.choices or {}).items():
                n_choices += 1
                if n_choices > max_choices:
                    raise DbcSyntaxError(f"more than {max_choices} value descriptions")
                sig["choices"][str(int(k))] = str(v)[:MAX_TEXT]
            if s.multiplexer_ids:
                sig["multiplexer_ids"] = _merge([[int(i), int(i)] for i in s.multiplexer_ids])
            signals.append(sig)
        cycle = getattr(m, "cycle_time", None)
        if isinstance(cycle, (int, float)) and cycle > MAX_CYCLE_MS:   # (the model would refuse it)
            warn(f"message {m.name} has the cycle time {cycle} ms; left out")
            cycle = None
        messages.append({
            "frame_id": int(m.frame_id) & 0x1FFFFFFF, "extended": bool(m.is_extended_frame),
            "name": str(m.name)[:256], "length": int(m.length),
            "senders": [str(x) for x in (m.senders or [])][:256],
            "cycle_time": int(cycle) if isinstance(cycle, (int, float)) and cycle > 0 else None,
            "comment": _comment(m.comment), "fd": bool(getattr(m, "is_fd", False)),
            "protocol": "j1939" if getattr(m, "protocol", None) == "j1939" else "",
            "signals": signals})
    return {"format": fmt, "version": str(getattr(db, "version", "") or "")[:MAX_TEXT],
            "nodes": [str(n.name) for n in db.nodes][:4096], "protocol": "", "comment": "",
            "messages": messages, "warnings": warnings, "bus_type": ""}
