"""DBC text into the plain model of ``dbc`` (dicts and lists only): runs in the parser
process that ``dbc.load`` starts, never in the server.

Read: VERSION, BU_, BO_ / SG_ (with simple and extended multiplexing), BO_TX_BU_, CM_,
BA_DEF_ / BA_DEF_DEF_ / BA_ (GenMsgCycleTime, GenSigStartValue, VFrameFormat, ProtocolType,
SystemSignalLongSymbol, SystemMessageLongSymbol), VAL_, SIG_VALTYPE_, SG_MUL_VAL_. The rest
(EV_, VAL_TABLE_, SIG_GROUP_, ...) is skipped. Every number is checked before it is used:
a message longer than any protocol on CAN has, a signal longer than 64 bits or starting past
bit 511 stop the file (no CAN database has them); a signal that does not fit its message is
left out with a warning, as are messages with a broken line and J1939 messages of 65 to 1785
bytes, which come in several frames (the transport protocol)."""
from __future__ import annotations

import math
import re
from typing import Any, Callable, Iterator

MAX_MESSAGE_BYTES = 64
MAX_J1939_BYTES = 1785    # a parameter group sent by the transport protocol
MAX_SIGNAL_BITS = 64
MAX_START_BIT = 8 * MAX_MESSAGE_BYTES - 1
MAX_TEXT = 4096                  # characters of a comment / choice / unit kept
MAX_WARNINGS = 200
MAX_CYCLE_MS = 1 << 31           # a cycle time the model takes (dbc._model), at most
INDEPENDENT_SIGNALS = 0xC0000000  # Vector's pseudo message VECTOR__INDEPENDENT_SIG_MSG
# raise it with every change of what a file's model holds (here, in _dbccantools or in
# dbc._model): the models stored by an earlier reader are then made anew
# (signals.DatabaseStore)
READER_VERSION = 2
# what the numbers of VFrameFormat mean when the file does not list them (an INT attribute)
_FRAME_FORMATS = {0: "StandardCAN", 1: "ExtendedCAN", 3: "J1939PG", 14: "StandardCAN_FD",
                  15: "ExtendedCAN_FD"}


class DbcSyntaxError(ValueError):
    """The file cannot be a CAN database (str: an English sentence with the line)."""


_STR = r'"((?:\\"|[^"])*)"'
_BO = re.compile(r"BO_\s+(\d{1,10})\s+(\w+)\s*:\s*(\d{1,10})\s*(\w+)?\s*$")
_SG = re.compile(r"SG_\s+(\w+)\s*(M|m\d{1,10}M?)?\s*:\s*(\d{1,10})\s*\|\s*(\d{1,10})\s*@\s*([01])\s*([+-])\s*"
                 r"\(\s*([^,()\s]+)\s*,\s*([^,()\s]+)\s*\)\s*\[\s*([^|\]\s]*)\s*\|\s*([^|\]\s]*)\s*\]\s*"
                 + _STR + r"\s*(.*)$", re.S)
_CM = re.compile(r"CM_\s+(?:(BU_)\s+(\w+)\s+|(BO_)\s+(\d{1,10})\s+|(SG_)\s+(\d{1,10})\s+(\w+)\s+|(EV_)\s+(\w+)\s+)?"
                 + _STR + r"\s*;$", re.S)
_BA_DEF = re.compile(r"BA_DEF_\s+(BU_|BO_|SG_|EV_)?\s*" + _STR + r"\s+(\w+)\s*(.*?)\s*;$", re.S)
_BA_DEF_DEF = re.compile(r"BA_DEF_DEF_\s+" + _STR + r"\s+(.*?)\s*;$", re.S)
_BA = re.compile(r"BA_\s+" + _STR + r"\s+(?:(BU_)\s+(\w+)\s+|(BO_)\s+(\d{1,10})\s+|(SG_)\s+(\d{1,10})\s+(\w+)\s+|"
                 r"(EV_)\s+(\w+)\s+)?(.*?)\s*;$", re.S)
_VAL = re.compile(r"VAL_\s+(\d{1,10})\s+(\w+)\s+(.*?)\s*;$", re.S)
_PAIR = re.compile(r"(-?\d{1,20})\s+" + _STR, re.S)
# with a backslash before a quote: the quote ends the name where the next value (or the
# end) follows
_PAIR_ESCAPED = re.compile(_PAIR.pattern + r'(?=\s*(?:-?\d{1,20}\s+"|$))', re.S)
_VALTYPE = re.compile(r"SIG_VALTYPE_\s+(\d{1,10})\s+(\w+)\s*:?\s*(\d)\s*;$")
_MUL_VAL = re.compile(r"SG_MUL_VAL_\s+(\d{1,10})\s+(\w+)\s+(\w+)\s+(.*?)\s*;$", re.S)
_RANGE = re.compile(r"(\d{1,20})\s*-\s*(\d{1,20})")
_TX_BU = re.compile(r"BO_TX_BU_\s+(\d{1,10})\s*:\s*(.*?)\s*;$", re.S)
_VERSION = re.compile(r"VERSION\s+" + _STR)
_QUOTE = re.compile(r'(?<!\\)"')
_STRING_END = re.compile(r'"\s*;\s*$')
_ENUM_ITEM = re.compile(_STR)

# statements that end with ";" (and may span lines); the others take one line
_TERMINATED = ("CM_", "BA_DEF_DEF_REL_", "BA_DEF_DEF_", "BA_DEF_REL_", "BA_DEF_SGTYPE_", "BA_DEF_",
               "BA_REL_", "BA_SGTYPE_", "BA_", "VAL_TABLE_", "VAL_", "SIG_VALTYPE_", "SG_MUL_VAL_",
               "BO_TX_BU_", "EV_", "ENVVAR_DATA_", "SGTYPE_VAL_", "SGTYPE_", "SIG_GROUP_",
               "SIG_TYPE_REF_", "CAT_DEF_", "CAT_", "FILTER", "BU_SG_REL_", "BU_EV_REL_",
               "BU_BO_REL_")
_KNOWN_LINES = ("VERSION", "NS_", "BS_", "BU_", "BO_", "SG_", "NS_DESC_")
_KEYWORDS = frozenset(_TERMINATED + _KNOWN_LINES)


def _num(text: str, what: str, where: str) -> int | float:
    """A number as cantools reads it: int when it is one, else float."""
    if len(text) > 64:
        raise DbcSyntaxError(f"{where}: {what} {text[:20]}... is not a number")
    try:
        return int(text)
    except ValueError:
        pass
    try:
        value = float(text)
    except ValueError:
        raise DbcSyntaxError(f"{where}: {what} {text!r} is not a number") from None
    return value


def _finite(value: int | float) -> int | float | None:
    return value if isinstance(value, int) or math.isfinite(value) else None


def _text(raw: str) -> str:
    return raw.replace('\\"', '"')[:MAX_TEXT]


def _first_word(line: str) -> str:
    return re.split(r"[\s:]", line.strip(), maxsplit=1)[0]


def _keyword_follows(lines: list[str], i: int) -> bool:
    """Whether the next line with text (from `i` on) starts a statement, or none is left."""
    while i < len(lines) and not lines[i].strip():
        i += 1
    return i >= len(lines) or _first_word(lines[i]) in _KEYWORDS


def _statements(text: str) -> Iterator[tuple[int, str]]:
    """(line number, statement) in file order; a ";"-terminated statement is joined over
    the lines it spans (strings may hold line breaks). A string whose last character is a
    backslash (a path; the second byte of a Shift-JIS character) looks open after its
    closing quote: a line that ends with `";` ends the statement all the same when the next
    one starts with a keyword."""
    lines = text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        start = i + 1
        i += 1
        stripped = line.strip()
        if not stripped:
            continue
        word = _first_word(stripped)
        if word in _TERMINATED:
            parts = [stripped]
            in_string = len(_QUOTE.findall(stripped)) % 2 == 1
            while (in_string or not parts[-1].rstrip().endswith(";")) and i < n:
                if in_string and _STRING_END.search(parts[-1]) and _keyword_follows(lines, i):
                    break
                nxt = lines[i]
                i += 1
                parts.append(nxt if in_string else nxt.strip())
                if len(_QUOTE.findall(nxt)) % 2:
                    in_string = not in_string
                if len(parts) > 100000:
                    raise DbcSyntaxError(f"line {start}: a statement that does not end")
            yield start, "\n".join(parts).strip()
        elif word == "NS_":
            # the list of new symbols: the lines that follow, indented or of one word
            while i < n and (not lines[i].strip() or lines[i][:1] in (" ", "\t")
                             or re.fullmatch(r"\w+", lines[i].strip())):
                i += 1
            yield start, "NS_"
        elif word == "BU_":
            # the nodes may go on in the next lines (names alone)
            parts = [stripped]
            while i < n and re.fullmatch(r"\w+(?:\s+\w+)*", lines[i].strip()) \
                    and _first_word(lines[i]) not in _KEYWORDS:
                parts.append(lines[i].strip())
                i += 1
            yield start, " ".join(parts)
        else:
            yield start, stripped


def _cycle_ms(value: Any) -> int | None:
    """A cycle time attribute in whole ms (a FLOAT one is rounded, at least 1; a number in
    quotes is read); 0: none. None: it is no such number."""
    if isinstance(value, str):
        try:
            value = _num(value.strip(), "cycle time", "")
        except DbcSyntaxError:
            return None
    if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return max(1, round(value)) if value else 0


def _attr_value(text: str) -> Any:
    t = text.strip()
    m = re.fullmatch(_STR, t, re.S)
    if m:
        return _text(m.group(1))
    try:
        return _num(t, "attribute value", "")
    except DbcSyntaxError:
        return t[:MAX_TEXT]


def parse(text: str, *, max_messages: int = 20000, max_signals: int = 200000,
          max_choices: int = 500000) -> dict[str, Any]:
    """The model (``dbc.Database.to_dict()`` form) of a DBC file's text."""
    warnings: list[str] = []

    def warn(msg: str) -> None:
        if len(warnings) < MAX_WARNINGS:
            warnings.append(msg)

    version = ""
    nodes: list[str] = []
    messages: dict[int, dict[str, Any]] = {}       # DBC id -> message
    order: list[int] = []
    current: dict[str, Any] | None = None
    comments: dict[tuple[str, Any], str] = {}
    attr_defs: dict[str, tuple[str, str, list[str]]] = {}   # name -> (object, type, enum values)
    attr_defaults: dict[str, Any] = {}
    attrs: dict[tuple[str, Any], dict[str, Any]] = {}       # (kind, key) -> {name: value}
    choices: dict[tuple[int, str], dict[str, str]] = {}
    valtypes: dict[tuple[int, str], int] = {}
    mul_vals: dict[tuple[int, str], tuple[str, list[list[int]]]] = {}
    tx_nodes: dict[int, list[str]] = {}
    n_signals = n_choices = 0
    skipped_kinds: set[str] = set()

    for ln, st in _statements(text):
        where = f"line {ln}"
        if st.startswith("BO_ ") or st == "BO_" or st.startswith("BO_\t"):
            current = None
            m = _BO.match(st)
            if not m:
                raise DbcSyntaxError(f"{where}: a message (BO_) line this reader does not understand")
            dbc_id, name, length, sender = int(m[1]), m[2], int(m[3]), m[4] or ""
            if MAX_MESSAGE_BYTES < length <= MAX_J1939_BYTES:
                warn(f"{where}: message {name} is {length} bytes long: more than one CAN frame "
                     "has (a J1939 transport protocol message); left out")
                current = {"skip": True, "signals": []}
                continue
            if length > MAX_MESSAGE_BYTES:
                raise DbcSyntaxError(f"{where}: message {name} is {length} bytes long; a CAN frame "
                                     f"has at most {MAX_MESSAGE_BYTES}")
            if dbc_id == INDEPENDENT_SIGNALS:
                current = {"skip": True, "signals": []}
                continue
            extended = bool(dbc_id & 0x80000000)
            frame_id = dbc_id & 0x1FFFFFFF
            if dbc_id & 0x60000000 or (not extended and frame_id > 0x7FF):
                warn(f"{where}: message {name} has the identifier {dbc_id}, which is no CAN "
                     "identifier; left out")
                current = {"skip": True, "signals": []}
                continue
            if len(messages) >= max_messages and dbc_id not in messages:
                raise DbcSyntaxError(f"more than {max_messages} messages")
            if dbc_id in messages:
                warn(f"{where}: a second message with the identifier {dbc_id} ({name}); the "
                     "later one counts")
                order.remove(dbc_id)
            current = {"frame_id": frame_id, "extended": extended, "name": name, "length": length,
                       "senders": [] if sender in ("", "Vector__XXX") else [sender],
                       "cycle_time": None, "comment": "", "fd": False, "protocol": "",
                       "signals": [], "_dbc_id": dbc_id, "_line": ln}
            messages[dbc_id] = current
            order.append(dbc_id)
            continue
        if st.startswith(("SG_ ", "SG_\t")):
            if current is None:
                warn(f"{where}: a signal outside any message; left out")
                continue
            m = _SG.match(st)
            if not m:
                raise DbcSyntaxError(f"{where}: a signal (SG_) line this reader does not understand")
            if current.get("skip"):
                continue
            name, mux, start, length = m[1], m[2] or "", int(m[3]), int(m[4])
            if not 1 <= length <= MAX_SIGNAL_BITS:
                raise DbcSyntaxError(f"{where}: signal {name} is {length} bits long; at most "
                                     f"{MAX_SIGNAL_BITS}")
            if start > MAX_START_BIT:
                raise DbcSyntaxError(f"{where}: signal {name} starts at bit {start}; a CAN frame "
                                     f"has {MAX_START_BIT + 1} bits at most")
            n_signals += 1
            if n_signals > max_signals:
                raise DbcSyntaxError(f"more than {max_signals} signals")
            lo, hi = m[9], m[10]
            sig: dict[str, Any] = {"name": name, "start": start, "length": length,
                   "byte_order": "big_endian" if m[5] == "0" else "little_endian",
                   "signed": m[6] == "-", "float": False,
                   "scale": _num(m[7], "scale", where), "offset": _num(m[8], "offset", where),
                   "minimum": None, "maximum": None, "unit": _text(m[11]),
                   "choices": {}, "comment": "", "initial": None,
                   "receivers": [r for r in re.split(r"[\s,]+", m[12].strip())
                                 if r and r != "Vector__XXX"][:256],
                   "is_multiplexer": mux.endswith("M"), "multiplexer_ids": None,
                   "multiplexer_signal": None, "_mux": mux, "_line": ln}
            if sig["scale"] == 0:
                warn(f"{where}: signal {name} has the scale 0; 1 is used")
                sig["scale"] = 1
            # (NaN or infinity makes no value; the model refuses NaN, without the line)
            elif not math.isfinite(sig["scale"]):
                warn(f"{where}: signal {name} has the scale {m[7]}; 1 is used")
                sig["scale"] = 1
            if not math.isfinite(sig["offset"]):
                warn(f"{where}: signal {name} has the offset {m[8]}; 0 is used")
                sig["offset"] = 0
            if lo and hi:
                low, high = _num(lo, "minimum", where), _num(hi, "maximum", where)
                if low or high:          # ([0|0], [0.0|0.0]: no range)
                    sig["minimum"], sig["maximum"] = _finite(low), _finite(high)
            current["signals"].append(sig)
            continue
        current = None
        if st.startswith("VERSION"):
            m = _VERSION.match(st)
            version = _text(m[1]) if m else ""
        elif st.startswith("BU_"):
            nodes = [n for n in re.split(r"\s+", st[3:].lstrip(" \t:").strip()) if n][:4096]
        elif st.startswith("CM_"):
            m = _CM.match(st)
            if not m:
                warn(f"{where}: a comment this reader does not understand; left out")
                continue
            body = _text(m[10])
            if m[1]:
                comments[("node", m[2])] = body
            elif m[3]:
                comments[("message", int(m[4]))] = body
            elif m[5]:
                comments[("signal", (int(m[6]), m[7]))] = body
            elif m[8]:
                pass
            else:
                comments[("database", None)] = body
        elif st.startswith("BA_DEF_DEF_"):
            if st.startswith("BA_DEF_DEF_REL_"):
                continue
            m = _BA_DEF_DEF.match(st)
            if m:
                attr_defaults[m[1]] = _attr_value(m[2])
        elif st.startswith("BA_DEF_"):
            if st.startswith(("BA_DEF_REL_", "BA_DEF_SGTYPE_")):
                continue
            m = _BA_DEF.match(st)
            if m:
                enum = [_text(x) for x in _ENUM_ITEM.findall(m[4])][:1024] if m[3] == "ENUM" else []
                attr_defs[m[2]] = (m[1] or "", m[3], enum)
        elif st.startswith("BA_"):
            if st.startswith(("BA_REL_", "BA_SGTYPE_")):
                continue
            m = _BA.match(st)
            if not m:
                warn(f"{where}: an attribute this reader does not understand; left out")
                continue
            value = _attr_value(m[11])
            if m[4]:
                key: tuple[str, Any] = ("message", int(m[5]))
            elif m[6]:
                key = ("signal", (int(m[7]), m[8]))
            elif m[2]:
                key = ("node", m[3])
            elif m[9]:
                continue
            else:
                key = ("database", None)
            attrs.setdefault(key, {})[m[1]] = value
        elif st.startswith("VAL_TABLE_"):
            continue
        elif st.startswith("VAL_"):
            m = _VAL.match(st)
            if not m:
                continue            # the value descriptions of an environment variable
            table: dict[str, str] = {}
            for value_text, label in (_PAIR_ESCAPED if '\\"' in m[3] else _PAIR).findall(m[3]):
                n_choices += 1
                if n_choices > max_choices:
                    raise DbcSyntaxError(f"more than {max_choices} value descriptions")
                table[str(int(value_text))] = _text(label)
            choices[(int(m[1]), m[2])] = table
        elif st.startswith("SIG_VALTYPE_"):
            m = _VALTYPE.match(st)
            if m:
                valtypes[(int(m[1]), m[2])] = int(m[3])
        elif st.startswith("SG_MUL_VAL_"):
            m = _MUL_VAL.match(st)
            if not m:
                warn(f"{where}: a multiplexer value line this reader does not understand; left out")
                continue
            ranges = []
            for a, b in _RANGE.findall(m[4])[:4096]:
                lo_i, hi_i = int(a), int(b)
                if lo_i > hi_i or hi_i >= 1 << MAX_SIGNAL_BITS:
                    raise DbcSyntaxError(f"{where}: the multiplexer range {a}-{b} is impossible")
                ranges.append([lo_i, hi_i])
            mul_vals[(int(m[1]), m[2])] = (m[3], ranges)
        elif st.startswith("BO_TX_BU_"):
            m = _TX_BU.match(st)
            if m:
                tx_nodes[int(m[1])] = [n for n in re.split(r"[\s,]+", m[2]) if n][:256]
        elif st.startswith(_KNOWN_LINES) or st.startswith(_TERMINATED):
            continue
        else:
            kind = st.split(None, 1)[0][:20]
            if kind not in skipped_kinds:
                skipped_kinds.add(kind)
                warn(f"{where}: {kind} is not a DBC keyword this reader knows; left out")

    db_attrs = attrs.get(("database", None), {})

    def attr(key: tuple[str, Any], name: str) -> Any:
        got = attrs.get(key, {})
        return got[name] if name in got else attr_defaults.get(name)

    def enum_value(name: str, value: Any) -> Any:
        definition = attr_defs.get(name)
        if definition and definition[1] == "ENUM" and isinstance(value, int):
            values = definition[2]
            return values[value] if 0 <= value < len(values) else value
        return value

    def frame_format(value: Any) -> str:
        definition = attr_defs.get("VFrameFormat")
        if not (definition and definition[1] == "ENUM") and isinstance(value, (int, float)):
            return _FRAME_FORMATS.get(int(value), "") if math.isfinite(value) else ""
        return str(enum_value("VFrameFormat", value) or "")

    protocol = str(enum_value("ProtocolType", attr(("database", None), "ProtocolType")) or "")
    out_messages = []
    for dbc_id in order:
        msg = messages[dbc_id]
        mkey = ("message", dbc_id)
        msg["comment"] = comments.get(mkey, "")
        given = attr(mkey, "GenMsgCycleTime")
        cycle = _cycle_ms(given)
        if cycle is not None and cycle > MAX_CYCLE_MS:   # (the model would refuse the file)
            warn(f"line {msg['_line']}: message {msg['name']} has the cycle time {given} ms; "
                 "left out")
            cycle = None
        elif cycle is None and "GenMsgCycleTime" in attrs.get(mkey, {}):
            warn(f"line {msg['_line']}: message {msg['name']} has the cycle time "
                 f"{str(given)[:40]!r}, which is no number of ms; left out")
        msg["cycle_time"] = cycle or None
        long_name = attrs.get(mkey, {}).get("SystemMessageLongSymbol")
        if isinstance(long_name, str) and long_name:
            msg["name"] = long_name[:256]
        fmt = frame_format(attr(mkey, "VFrameFormat"))
        msg["fd"] = fmt.endswith("CAN_FD")
        msg["protocol"] = "j1939" if fmt == "J1939PG" or (protocol.upper() == "J1939" and msg["extended"]) \
            else ""
        for node in tx_nodes.get(dbc_id, []):
            if node not in msg["senders"] and node != "Vector__XXX":
                msg["senders"].append(node)
        _finish_signals(msg, dbc_id, comments, attrs, choices, valtypes, mul_vals, warn)
        del msg["_dbc_id"], msg["_line"]
        out_messages.append(msg)
    return {"format": "dbc", "version": version, "nodes": nodes, "protocol": protocol.lower(),
            "comment": comments.get(("database", None), ""), "messages": out_messages,
            "warnings": warnings, "bus_type": str(db_attrs.get("BusType", ""))[:64]}


def bit_range(sig: dict[str, Any]) -> tuple[int, int]:
    """(first, last) bit a signal covers, counted from bit 0 of byte 0 upwards for little
    endian and from the most significant bit of byte 0 for big endian (both 0-based)."""
    start, length = sig["start"], sig["length"]
    if sig["byte_order"] == "little_endian":
        return start, start + length - 1
    msb = (start // 8) * 8 + (7 - start % 8)
    return msb, msb + length - 1


def _finish_signals(msg: dict[str, Any], dbc_id: int, comments: dict[tuple[str, Any], str],
                    attrs: dict[tuple[str, Any], dict[str, Any]],
                    choices: dict[tuple[int, str], dict[str, str]], valtypes: dict[tuple[int, str], int],
                    mul_vals: dict[tuple[int, str], tuple[str, list[list[int]]]],
                    warn: Callable[[str], None]) -> None:
    kept = []
    bits = 8 * msg["length"]
    muxes = [s["name"] for s in msg["signals"] if s["_mux"].endswith("M")]
    simple = muxes[0] if len(muxes) == 1 else None
    names = set()
    named = {}   # a kept signal's name in the DBC (M, m<n>, SG_MUL_VAL_) -> in the model
    for sig in msg["signals"]:
        ln = sig.pop("_line")
        mux = sig.pop("_mux")
        name = sig["name"]
        skey = ("signal", (dbc_id, name))
        first, last = bit_range(sig)
        if last >= bits:
            warn(f"line {ln}: signal {name} does not fit in message {msg['name']} "
                 f"({msg['length']} bytes); left out")
            continue
        vt = valtypes.get((dbc_id, name), 0)
        if vt in (1, 2):
            if sig["length"] != (32 if vt == 1 else 64):
                warn(f"line {ln}: signal {name} is a {'float' if vt == 1 else 'double'} of "
                     f"{sig['length']} bits; left out")
                continue
            sig["float"] = True
        if name in names:
            warn(f"line {ln}: a second signal {name} in message {msg['name']}; left out")
            continue
        names.add(name)
        sig["comment"] = comments.get(skey, "")
        sig["choices"] = choices.get((dbc_id, name), {})
        got = attrs.get(skey, {})
        init = got.get("GenSigStartValue")
        sig["initial"] = init if isinstance(init, (int, float)) and _finite(init) is not None else None
        long_name = got.get("SystemSignalLongSymbol")
        if isinstance(long_name, str) and long_name:
            sig["name"] = long_name[:256]
        named[name] = sig["name"]
        # multiplexing, as cantools reads it: one multiplexer in the message: m<n>
        # markers (plus SG_MUL_VAL_); several: SG_MUL_VAL_ alone
        mv = mul_vals.get((dbc_id, name))
        if simple is not None:
            if mux and name != simple:
                ids = [[int(mux[1:]), int(mux[1:])]] if mux.startswith("m") and not mux.endswith("M") else []
                if mv and mv[0] == simple:
                    ids += mv[1]
                sig["multiplexer_signal"] = simple
                sig["multiplexer_ids"] = _merge(ids) or None
        elif mv is not None:
            sig["multiplexer_signal"] = mv[0]
            sig["multiplexer_ids"] = _merge(mv[1]) or None
        kept.append(sig)
    # the multiplexer by its name in the model: its long one (SystemSignalLongSymbol) too
    by_name = {s["name"] for s in kept}
    for sig in kept:
        if sig["multiplexer_signal"] is not None:
            sig["multiplexer_signal"] = named.get(sig["multiplexer_signal"],
                                                  sig["multiplexer_signal"])
        if sig["multiplexer_signal"] is not None and sig["multiplexer_signal"] not in by_name:
            warn(f"signal {sig['name']} of message {msg['name']} is multiplexed by "
                 f"{sig['multiplexer_signal']}, which the message does not have; it is always decoded")
            sig["multiplexer_signal"] = sig["multiplexer_ids"] = None
    msg["signals"] = kept


def _merge(ranges: list[list[int]]) -> list[list[int]]:
    out: list[list[int]] = []
    for lo, hi in sorted(ranges):
        if out and lo <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return out
