"""Commands and sequences as data: their JSON form, its validation, parameters and the
compiled form the step engine runs (engine.py).

A command sends one thing: {"name", "text" | "hex" | "key", "eol", "repeat_s"}.

A sequence is a list of steps with run options:

    {"name": "Set the IP address",
     "eol": "cr",                 # line ending of a text send: cr, lf, crlf, none
     "char_delay_ms": 0,          # pause after each character sent
     "line_delay_ms": 0,          # pause after each line sent
     "echo": false,               # check that the device echoes each text line
     "echo_timeout_s": 2,
     "timeout_s": 10,             # a wait / verify without its own timeout
     "errors": [{"text": "Unknown command"}, {"regex": "## Error.*"}],
     "params": [{"name": "ipaddr", "label": "IP address", "kind": "ipv4"}],
     "steps": [
       {"type": "wait", "text": "Hit any key to stop autoboot", "timeout_s": 30},
       {"type": "send", "key": "space"},
       {"type": "wait", "text": "=> "},
       {"type": "send", "text": "setenv ipaddr {ipaddr}"},
       {"type": "wait", "text": "=> "},
       {"type": "send", "text": "printenv ipaddr"},
       {"type": "verify", "regex": "ipaddr={ipaddr}"},
       {"type": "delay", "seconds": 0.5}]}

Steps:
  send    text (its lines, each followed by the line ending), hex bytes, or a key
          (KEYS: ctrl-a .. ctrl-z, esc, enter, tab, backspace, delete, space, break = a
          serial BREAK, for "ms" milliseconds when given); "eol" and "echo" override the
          sequence's;
  wait    for text (literal) or a regex in what the device sends after the last send /
          the last match (timeout_s);
  verify  a text or regex must be in what the device sent since the last send (timeout_s);
  delay   seconds;
  line    switches DTR / RTS (3.13.0): "action", the name of one of the mapping's line
          actions, or "set", a pattern such as "dtr off, rts on, 100 ms, rts off"
          (ser2netweb/linesteps.py).
Each step may have a "note" (shown in the results).

Parameters: {name} in a send's text or hex and in a wait's or verify's pattern is replaced
by the value given when the sequence runs ({{name}} is the text {name}, {{{name}}} the
value in braces; every other brace stays as it is typed; in a regex the value is matched
literally). A value is at most PARAM_VALUE_MAX characters without control
characters, of its kind (PARAM_KINDS) and matches the parameter's own pattern, if any (in the
regex worker, regexwork.check_params). No user's regular expression is compiled or matched
in this process: here they are text (at most REGEX_TOTAL_MAX characters of them in a
sequence); the regex worker checks them (regexwork.check_regexes, probe_sequence) and
matches them.

Everything here is pure (no I/O): parse_* raise SequenceError with the path of what is
wrong; compile_sequence turns a sequence and its values into engine actions.
"""
from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from .. import linesteps
from ..i18n import _

# ------------------------------------------------------------------ limits
NAME_MAX = 64
DESCRIPTION_MAX = 500
TEXT_MAX = 4096          # a send's text or hex, a pattern
REGEX_TOTAL_MAX = 65536  # all regular expressions of a sequence together
STEPS_MAX = 500
PARAMS_MAX = 32
ERRORS_MAX = 16
PARAM_VALUE_MAX = 256
FILLED_MAX = 65536       # a step's text, hex or pattern with its values filled in ...
FILLED_TOTAL_MAX = 1024 * 1024   # ... and what the values add to a sequence's in all
CHOICES_MAX = 64
TIMEOUT_RANGE_S = (0.1, 3600.0)
DELAY_RANGE_S = (0.0, 3600.0)
CHAR_DELAY_MAX_MS = 1000
LINE_DELAY_MAX_MS = 10000
REPEAT_RANGE_S = (0.1, 86400.0)
TIMEOUT_DEFAULT_S = 10.0
BREAK_RANGE_MS = (50, 3000)     # (config.BREAK_RANGE_MS, which imports this package)
ECHO_TIMEOUT_DEFAULT_S = 2.0

LINE_ENDINGS = {"cr": b"\r", "lf": b"\n", "crlf": b"\r\n", "none": b""}
STEP_TYPES = ("send", "wait", "verify", "delay", "line")
PARAM_KINDS = ("text", "integer", "ipv4", "mac", "hex", "choice")
BREAK_KEY = "break"
KEYS: dict[str, bytes] = {
    **{f"ctrl-{chr(c)}": bytes([c - 96]) for c in range(ord("a"), ord("z") + 1)},
    "esc": b"\x1b", "enter": b"\r", "tab": b"\t", "backspace": b"\x08", "delete": b"\x7f",
    "space": b" ", BREAK_KEY: b"",
}
ITEM_KINDS = ("command", "sequence")

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,31}")
# {{{name}}} (the value in braces), {{name}} (the text {name}), {name} (the value)
_PLACEHOLDER = re.compile(r"(?<!\{)\{\{\{([A-Za-z_][A-Za-z0-9_]{0,31})\}\}\}"
                          r"|\{(\{[A-Za-z_][A-Za-z0-9_]{0,31}\})\}"
                          r"|\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")
# what ser2netweb 3.12.0 and earlier replaced: every {{ and }} was one brace
_PLACEHOLDER_3_12_0 = re.compile(r"\{\{|\}\}|\{([A-Za-z_][A-Za-z0-9_]{0,31})\}")
_HEX_SEP = re.compile(r"[\s:,-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_MAC = re.compile(r"[0-9A-Fa-f]{2}([:-])[0-9A-Fa-f]{2}(\1[0-9A-Fa-f]{2}){4}")


class SequenceError(ValueError):
    """What is wrong with a command, a sequence or a parameter value: `path` names the
    part ("steps[3].timeout_s"), the message says why (English)."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}" if path else message)
        self.path = path
        self.message = message


# ------------------------------------------------------------------ the parts
@dataclass
class Pattern:
    """A literal text or a regular expression to look for."""
    text: str = ""
    regex: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"regex": self.regex} if self.regex else {"text": self.text}


@dataclass
class Param:
    name: str
    label: str = ""
    kind: str = "text"
    default: str = ""
    pattern: str = ""
    choices: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name}
        for key in ("label", "default", "pattern"):
            if getattr(self, key):
                d[key] = getattr(self, key)
        if self.kind != "text":
            d["kind"] = self.kind
        if self.choices:
            d["choices"] = list(self.choices)
        return d


@dataclass
class Step:
    type: str
    text: str = ""          # send: text; wait / verify: a literal pattern
    hex: str = ""           # send
    key: str = ""           # send
    regex: str = ""         # wait / verify
    eol: str = ""           # send: "" = the sequence's (text), none (hex, key)
    echo: Optional[bool] = None
    timeout_s: Optional[float] = None
    seconds: float = 0.0    # delay
    note: str = ""
    action: str = ""        # line: a line action of the mapping
    set: str = ""           # line: a pattern
    ms: int = 0             # send: how long a BREAK lasts (0: as the mapping says)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"type": self.type}
        if self.type == "send":
            if self.hex or self.key:
                d.update({"hex": self.hex} if self.hex else {"key": self.key})
            else:
                d["text"] = self.text   # (an empty one: only the line ending)
            if self.eol:
                d["eol"] = self.eol
            if self.echo is not None:
                d["echo"] = self.echo
            if self.ms:
                d["ms"] = self.ms
        elif self.type in ("wait", "verify"):
            d.update({"regex": self.regex} if self.regex else {"text": self.text})
            if self.timeout_s is not None:
                d["timeout_s"] = self.timeout_s
        elif self.type == "line":
            d.update({"action": self.action} if self.action else {"set": self.set})
        else:
            d["seconds"] = self.seconds
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class Sequence:
    name: str
    description: str = ""
    eol: str = "cr"
    char_delay_ms: float = 0
    line_delay_ms: float = 0
    echo: bool = False
    echo_timeout_s: float = ECHO_TIMEOUT_DEFAULT_S
    timeout_s: float = TIMEOUT_DEFAULT_S
    errors: list[Pattern] = field(default_factory=list)
    params: list[Param] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name}
        if self.description:
            d["description"] = self.description
        d.update(eol=self.eol, char_delay_ms=self.char_delay_ms,
                 line_delay_ms=self.line_delay_ms, echo=self.echo,
                 echo_timeout_s=self.echo_timeout_s, timeout_s=self.timeout_s)
        if self.errors:
            d["errors"] = [e.to_dict() for e in self.errors]
        if self.params:
            d["params"] = [p.to_dict() for p in self.params]
        d["steps"] = [s.to_dict() for s in self.steps]
        return d


@dataclass
class Command:
    name: str
    description: str = ""
    text: str = ""
    hex: str = ""
    key: str = ""
    eol: str = ""           # "" = cr for a text, none for hex / a key
    repeat_s: float = 0.0   # 0: once
    ms: int = 0             # how long a BREAK lasts (0: as the mapping says)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"name": self.name}
        if self.description:
            d["description"] = self.description
        if self.hex or self.key:
            d.update({"hex": self.hex} if self.hex else {"key": self.key})
        else:
            d["text"] = self.text
        if self.eol:
            d["eol"] = self.eol
        if self.repeat_s:
            d["repeat_s"] = self.repeat_s
        if self.ms:
            d["ms"] = self.ms
        return d

    def as_sequence(self) -> Sequence:
        """The command as a one-step sequence (what the engine runs)."""
        return Sequence(name=self.name, eol=self.eol or "cr",
                        steps=[Step("send", text=self.text, hex=self.hex, key=self.key,
                                    eol=self.eol, ms=self.ms)])


# ------------------------------------------------------------------ reading JSON
def _obj(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SequenceError(path, _("must be a JSON object"))
    return value


def _keys(d: dict[str, Any], allowed: set[str], path: str) -> None:
    unknown = sorted(set(d) - allowed)
    if unknown:
        raise SequenceError(path, _("unknown fields: {0}").format(", ".join(unknown)))


def _whole(value: str, path: str) -> str:
    """`value`, unless it holds half of a surrogate pair (a client cut a text inside an
    emoji): it can't be written to a file or sent (SequenceError)."""
    if _SURROGATE.search(value):
        raise SequenceError(path, _("holds half of a character (such as an emoji cut in two)"))
    return value


def _str(d: dict[str, Any], key: str, path: str, limit: int = TEXT_MAX,
         default: str = "") -> str:
    value = d.get(key, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise SequenceError(f"{path}{key}", _("must be text"))
    if len(value) > limit:
        raise SequenceError(f"{path}{key}", _("is longer than {0} characters").format(limit))
    return _whole(value, f"{path}{key}")


def _number(d: dict[str, Any], key: str, path: str, low: float, high: float,
            default: Optional[float]) -> Optional[float]:
    value = d.get(key, default)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value \
            or not low <= value <= high:
        raise SequenceError(f"{path}{key}", _("must be a number from {0} to {1}").format(
            f"{low:g}", f"{high:g}"))
    return float(value) if isinstance(value, float) else value


def _flag(d: dict[str, Any], key: str, path: str, default: Optional[bool]) -> Optional[bool]:
    value = d.get(key, default)
    if value is None:
        return default
    if not isinstance(value, bool):
        raise SequenceError(f"{path}{key}", _("must be true or false"))
    return value


def _name(d: dict[str, Any], path: str) -> str:
    name = _str(d, "name", path, NAME_MAX).strip()
    if not name or _CONTROL.search(name):
        raise SequenceError(f"{path}name", _("must be 1 to {0} characters without control "
                                             "characters").format(NAME_MAX))
    return name


def _eol(d: dict[str, Any], path: str, default: str = "") -> str:
    eol = _str(d, "eol", path, 8, default)
    if eol and eol not in LINE_ENDINGS:
        raise SequenceError(f"{path}eol", _("must be one of {0}").format(", ".join(LINE_ENDINGS)))
    return eol


def hex_bytes(text: str) -> bytes:
    """Hex digits (spaces, ':' ',' '-' between bytes allowed; an optional 0x) as bytes.
    Raises ValueError."""
    clean = _HEX_SEP.sub("", text.strip())
    if clean[:2].lower() == "0x":
        clean = clean[2:]
    if len(clean) % 2 or not re.fullmatch(r"[0-9A-Fa-f]*", clean):
        raise ValueError(_("is not hex bytes (two hex digits per byte)"))
    return bytes.fromhex(clean)


def _payload(d: dict[str, Any], path: str) -> tuple[str, str, str]:
    """The text, hex or key a send / command has (exactly one of them)."""
    text, hexs, key = (_str(d, k, path) for k in ("text", "hex", "key"))
    given = [k for k, v in (("text", text), ("hex", hexs), ("key", key)) if v]
    if not given and isinstance(d.get("text"), str):
        given = ["text"]   # (an empty text: only the line ending, an empty line)
    if len(given) != 1:
        raise SequenceError(path.rstrip("."), _("needs exactly one of text, hex or key"))
    if hexs and not placeholders(hexs):
        try:
            hex_bytes(hexs)
        except ValueError as e:
            raise SequenceError(f"{path}hex", str(e)) from None
    if key and key.lower() not in KEYS:
        raise SequenceError(f"{path}key", _("must be one of ctrl-a .. ctrl-z, esc, enter, tab, "
                                            "backspace, delete, space, break"))
    return text, hexs, key.lower()


def _break_ms(d: dict[str, Any], path: str, key: str) -> int:
    """A send's or command's "ms", which only a BREAK has (0: not given)."""
    if d.get("ms") is None:
        return 0
    if key != BREAK_KEY:
        raise SequenceError(f"{path}ms", _("goes with the key break only"))
    return int(_number(d, "ms", path, *BREAK_RANGE_MS, None) or 0)


def _pattern(d: dict[str, Any], path: str, allowed: set[str]) -> Pattern:
    _keys(d, allowed, path.rstrip("."))
    text, regex = _str(d, "text", path), _str(d, "regex", path)
    if bool(text) == bool(regex):
        raise SequenceError(path.rstrip("."), _("needs a text or a regex (one of them)"))
    return Pattern(text=text, regex=regex)   # (a regex: compiled in the regex worker)


def parse_param(raw: Any, path: str) -> Param:
    d = _obj(raw, path)
    p = path + "."
    _keys(d, {"name", "label", "kind", "default", "pattern", "choices"}, path)
    name = _str(d, "name", p, 32)
    if not _NAME.fullmatch(name):
        raise SequenceError(f"{p}name", _("must be a letter or '_', then letters, digits or "
                                          "'_' (at most 32)"))
    kind = _str(d, "kind", p, 16, "text") or "text"
    if kind not in PARAM_KINDS:
        raise SequenceError(f"{p}kind", _("must be one of {0}").format(", ".join(PARAM_KINDS)))
    choices = d.get("choices") or []
    if not isinstance(choices, list) or len(choices) > CHOICES_MAX or not all(
            isinstance(c, str) and 0 < len(c) <= PARAM_VALUE_MAX for c in choices):
        raise SequenceError(f"{p}choices", _("must be a list of at most {0} texts").format(
            CHOICES_MAX))
    for c in choices:
        _whole(c, f"{p}choices")
    if kind == "choice" and not choices:
        raise SequenceError(f"{p}choices", _("a choice needs its choices"))
    pattern = _str(d, "pattern", p, 500)   # (compiled in the regex worker: module docstring)
    param = Param(name=name, label=_str(d, "label", p, NAME_MAX).strip(), kind=kind,
                  default=_str(d, "default", p, PARAM_VALUE_MAX), pattern=pattern,
                  choices=list(choices))
    if param.default:   # (its pattern: regexwork.probe_sequence, when it is saved)
        check_value(param, param.default, f"{p}default")
    return param


def parse_step(raw: Any, path: str) -> Step:
    d = _obj(raw, path)
    p = path + "."
    kind = d.get("type")
    if kind not in STEP_TYPES:
        raise SequenceError(f"{p}type", _("must be one of {0}").format(", ".join(STEP_TYPES)))
    note = _str(d, "note", p, 200)
    if kind == "send":
        _keys(d, {"type", "text", "hex", "key", "eol", "echo", "ms", "note"}, path)
        text, hexs, key = _payload(d, p)
        return Step("send", text=text, hex=hexs, key=key, eol=_eol(d, p),
                    echo=_flag(d, "echo", p, None), note=note, ms=_break_ms(d, p, key))
    if kind in ("wait", "verify"):
        pat = _pattern(d, p, {"type", "text", "regex", "timeout_s", "note"})
        return Step(kind, text=pat.text, regex=pat.regex, note=note,
                    timeout_s=_number(d, "timeout_s", p, *TIMEOUT_RANGE_S, None))
    if kind == "line":
        _keys(d, {"type", "action", "set", "note"}, path)
        action = _str(d, "action", p, linesteps.NAME_MAX).strip()
        pattern = _str(d, "set", p, linesteps.TEXT_MAX).strip()
        if bool(action) == bool(pattern):
            raise SequenceError(path, _("needs an action or a set (one of them)"))
        if pattern:
            try:
                pattern = linesteps.to_text(linesteps.parse(pattern))
            except ValueError as e:
                raise SequenceError(f"{p}set", str(e)) from None
        return Step("line", action=action, set=pattern, note=note)
    _keys(d, {"type", "seconds", "note"}, path)
    seconds = _number(d, "seconds", p, *DELAY_RANGE_S, None)
    if seconds is None:
        raise SequenceError(f"{p}seconds", _("a delay needs its seconds"))
    return Step("delay", seconds=seconds, note=note)


_SEQUENCE_KEYS = {"name", "description", "eol", "char_delay_ms", "line_delay_ms", "echo",
                  "echo_timeout_s", "timeout_s", "errors", "params", "steps"}


def parse_sequence(raw: Any, path: str = "") -> Sequence:
    """A sequence from its JSON (module docstring). Raises SequenceError."""
    d = _obj(raw, path or "sequence")
    p = f"{path}." if path else ""
    _keys(d, _SEQUENCE_KEYS | {"id", "kind"}, path or "sequence")
    seq = Sequence(
        name=_name(d, p), description=_str(d, "description", p, DESCRIPTION_MAX),
        eol=_eol(d, p, "cr") or "cr",
        char_delay_ms=_number(d, "char_delay_ms", p, 0, CHAR_DELAY_MAX_MS, 0) or 0,
        line_delay_ms=_number(d, "line_delay_ms", p, 0, LINE_DELAY_MAX_MS, 0) or 0,
        echo=bool(_flag(d, "echo", p, False)),
        echo_timeout_s=_number(d, "echo_timeout_s", p, *TIMEOUT_RANGE_S,
                               ECHO_TIMEOUT_DEFAULT_S) or ECHO_TIMEOUT_DEFAULT_S,
        timeout_s=_number(d, "timeout_s", p, *TIMEOUT_RANGE_S,
                          TIMEOUT_DEFAULT_S) or TIMEOUT_DEFAULT_S)
    for key, limit in (("errors", ERRORS_MAX), ("params", PARAMS_MAX), ("steps", STEPS_MAX)):
        items = d.get(key) or []
        if not isinstance(items, list):
            raise SequenceError(f"{p}{key}", _("must be a list"))
        if len(items) > limit:
            raise SequenceError(f"{p}{key}", _("at most {0} are allowed").format(limit))
    seq.errors = [_pattern(_obj(e, f"{p}errors[{i}]"), f"{p}errors[{i}].", {"text", "regex"})
                  for i, e in enumerate(d.get("errors") or [])]
    for e in seq.errors:
        if placeholders(e.text or e.regex):
            raise SequenceError(f"{p}errors", _("an error pattern can't use parameters"))
    seq.params = [parse_param(x, f"{p}params[{i}]") for i, x in enumerate(d.get("params") or [])]
    names = [x.name for x in seq.params]
    if len(set(names)) != len(names):
        raise SequenceError(f"{p}params", _("two parameters have the same name"))
    seq.steps = [parse_step(x, f"{p}steps[{i}]") for i, x in enumerate(d.get("steps") or [])]
    if not seq.steps:
        raise SequenceError(f"{p}steps", _("a sequence needs at least one step"))
    for i, step in enumerate(seq.steps):
        for key in ("text", "hex", "regex"):
            unknown = placeholders(getattr(step, key)) - set(names)
            if unknown:
                raise SequenceError(f"{p}steps[{i}].{key}",
                                    _("uses {0}, which is no parameter").format(
                                        "{" + sorted(unknown)[0] + "}"))
    total = (sum(len(x.pattern) for x in seq.params) + sum(len(e.regex) for e in seq.errors)
             + sum(len(s.regex) for s in seq.steps))
    if total > REGEX_TOTAL_MAX:
        raise SequenceError(path or "sequence", _("its regular expressions are longer than "
                                                  "{0} characters together").format(
                                                      REGEX_TOTAL_MAX))
    return seq


def parse_command(raw: Any, path: str = "") -> Command:
    """A command from its JSON. Raises SequenceError."""
    d = _obj(raw, path or "command")
    p = f"{path}." if path else ""
    _keys(d, {"id", "kind", "name", "description", "text", "hex", "key", "eol", "repeat_s", "ms"},
          path or "command")
    text, hexs, key = _payload(d, p)
    for value, what in ((text, "text"), (hexs, "hex")):
        if placeholders(value):
            raise SequenceError(f"{p}{what}", _("a command can't use parameters: make it "
                                                "a sequence"))
    repeat = d.get("repeat_s") or 0
    if repeat:
        repeat = _number(d, "repeat_s", p, *REPEAT_RANGE_S, 0) or 0
    if key == BREAK_KEY and repeat:
        raise SequenceError(f"{p}repeat_s", _("a serial BREAK is not repeated"))
    return Command(name=_name(d, p), description=_str(d, "description", p, DESCRIPTION_MAX),
                   text=text, hex=hexs, key=key, eol=_eol(d, p), repeat_s=repeat,
                   ms=_break_ms(d, p, key))


def parse_item(raw: Any, path: str = "") -> Command | Sequence:
    """A library item: {"kind": "command" | "sequence", ...} (without a kind: a sequence
    when it has steps)."""
    d = _obj(raw, path or "item")
    kind = d.get("kind") or ("sequence" if "steps" in d else "command")
    if kind not in ITEM_KINDS:
        raise SequenceError(f"{path}.kind" if path else "kind",
                            _("must be one of {0}").format(", ".join(ITEM_KINDS)))
    return parse_sequence(d, path) if kind == "sequence" else parse_command(d, path)


def item_kind(item: Command | Sequence) -> str:
    return "sequence" if isinstance(item, Sequence) else "command"


# ------------------------------------------------------------------ parameters
def placeholders(text: str) -> set[str]:
    """The parameter names {name} in `text`."""
    return {m.group(1) or m.group(3) for m in _PLACEHOLDER.finditer(text or "")
            if not m.group(2)}


def substitute(text: str, values: dict[str, str], quote=None, missing=None) -> str:
    """`text` with each {name} replaced by values[name] (through `quote`, e.g. re.escape;
    `missing(name)` for a name without a value, else KeyError), {{name}} written {name}
    and {{{name}}} the value in braces; every other brace stays (JSON, Lua, ...)."""
    def repl(m: re.Match[str]) -> str:
        if m.group(2):
            return m.group(2)
        name = m.group(1) or m.group(3)
        if name in values:
            value = values[name]
        elif missing is not None:
            value = missing(name)
        else:
            raise KeyError(name)
        if quote is not None:
            value = quote(value)
        return "{" + value + "}" if m.group(1) else value
    return _PLACEHOLDER.sub(repl, text)


def braces_changed(text: str) -> bool:
    """Does `text` go out otherwise than with ser2netweb 3.12.0, which sent one brace for
    every {{ and }}?"""
    if "{{" not in text and "}}" not in text:
        return False

    def before(m: re.Match[str]) -> str:
        return f"\0{m.group(1)}\0" if m.group(1) else m.group(0)[0]
    return _PLACEHOLDER_3_12_0.sub(before, text) != substitute(
        text, {}, missing=lambda name: f"\0{name}\0")


def check_value(param: Param, value: Any, path: str = "") -> str:
    """`value` for `param`, checked (module docstring). Raises SequenceError."""
    where = path or f"params.{param.name}"
    if not isinstance(value, str):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SequenceError(where, _("must be text"))
        value = str(value)
    if len(value) > PARAM_VALUE_MAX:
        raise SequenceError(where, _("is longer than {0} characters").format(PARAM_VALUE_MAX))
    if _CONTROL.search(value):
        raise SequenceError(where, _("can't hold control characters (line breaks, tabs, ...)"))
    _whole(value, where)
    kind = param.kind
    if kind == "integer" and not re.fullmatch(r"[+-]?[0-9]+", value):
        raise SequenceError(where, _("must be a whole number"))
    if kind == "ipv4":
        try:
            ipaddress.IPv4Address(value)
        except ValueError:
            raise SequenceError(where, _("must be an IPv4 address (such as 192.168.1.10)")) \
                from None
    if kind == "mac" and not _MAC.fullmatch(value):
        raise SequenceError(where, _("must be a MAC address (such as 00:11:22:33:44:55)"))
    if kind == "hex" and not re.fullmatch(r"(0x)?[0-9A-Fa-f]+", value):
        raise SequenceError(where, _("must be hex digits"))
    if kind == "choice" and value not in param.choices:
        raise SequenceError(where, _("must be one of {0}").format(", ".join(param.choices)))
    # (the parameter's own pattern is matched in the regex worker: regexwork.check_params)
    return value


def resolve_params(seq: Sequence, given: Any, path: str = "params") -> dict[str, str]:
    """The values of a run: `given` ({name: value}) checked, a missing one from its
    default; an empty value only where that is the default. Raises SequenceError."""
    if given is None:
        given = {}
    if not isinstance(given, dict):
        raise SequenceError(path, _("must be an object of parameter values"))
    known = {p.name: p for p in seq.params}
    unknown = sorted(set(given) - set(known))
    if unknown:
        raise SequenceError(path, _("not a parameter of “{0}”: {1}").format(
            seq.name, ", ".join(unknown)))
    out: dict[str, str] = {}
    for p in seq.params:
        value = given.get(p.name)
        if value is None or value == "":
            if not p.default:
                raise SequenceError(f"{path}.{p.name}", _("needs a value"))
            value = p.default
        out[p.name] = check_value(p, value, f"{path}.{p.name}")
    return out


def pattern_checks(seq: Sequence, values: dict[str, str]) -> list[tuple[str, str, str]]:
    """(name, pattern, value) of each value whose parameter has a pattern the value must
    match whole (regexwork.check_params matches them, never in the server process)."""
    out = []
    for p in seq.params:
        if p.pattern and p.name in values:
            out.append((p.name, p.pattern, values[p.name]))
    return out


def regexes(seq: Sequence) -> list[tuple[str, str]]:
    """(path, regular expression) of everything `seq` matches with one: its parameters'
    patterns, its waits' and verifies' regexes (a {name} as a plain letter) and its error
    patterns (regexwork.probe_sequence tries them before the sequence is saved)."""
    out = [(f"params[{i}].pattern", p.pattern) for i, p in enumerate(seq.params) if p.pattern]
    for i, step in enumerate(seq.steps):
        if step.regex:
            out.append((f"steps[{i}].regex",
                        substitute(step.regex, {}, missing=lambda name: "x")))
    out += [(f"errors[{i}].regex", e.regex) for i, e in enumerate(seq.errors) if e.regex]
    return out


# ------------------------------------------------------------------ compiled form
@dataclass
class Action:
    """A step as the engine runs it (compile_sequence): `lines` the bytes of a text send,
    each line without its ending (`eol` after each); `data` hex or a key's bytes;
    `brk` a serial BREAK; `pattern` (a literal text) / `regex` (a regular expression, as
    text: the regex worker compiles and matches it) what a wait or verify looks for,
    `timeout`; `seconds` of a delay; `shown` the step with its values, for the preview and
    the transcript."""
    index: int
    type: str
    shown: str
    note: str = ""
    lines: list[bytes] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)   # the lines as text (echo check)
    data: bytes = b""
    brk: bool = False
    ms: int = 0          # the BREAK's length (0: as the mapping says)
    eol: bytes = b""
    echo: bool = False
    pattern: str = ""
    regex: str = ""
    timeout: float = TIMEOUT_DEFAULT_S
    seconds: float = 0.0
    lines_action: str = ""     # line: the mapping's action of this name, or ...
    lines_text: str = ""       # ... this pattern

    def preview(self) -> dict[str, Any]:
        d: dict[str, Any] = {"index": self.index, "type": self.type, "shown": self.shown}
        if self.type == "send":
            data = self.data if not self.lines else b"".join(
                line + self.eol for line in self.lines)
            d["bytes"] = data.hex(" ")
            if self.brk:
                d["break"] = True
        if self.note:
            d["note"] = self.note
        return d


def _eol_name(eol: bytes) -> str:
    return next((k for k, v in LINE_ENDINGS.items() if v == eol), "none")


def compile_sequence(seq: Sequence, values: dict[str, str], encoding: str = "utf-8"
                     ) -> list[Action]:
    """The engine's actions for `seq` with `values` (resolve_params): text encoded in the
    mapping's console encoding. Raises SequenceError (a character the encoding lacks, hex
    that is no hex once filled in, a step over FILLED_MAX or values that add more than
    FILLED_TOTAL_MAX in all)."""
    out: list[Action] = []
    added = 0

    def fill(text: str, where: str, quote=None) -> str:
        nonlocal added
        filled = substitute(text, values, quote=quote)
        added += max(0, len(filled) - len(text))
        if len(filled) > FILLED_MAX:
            raise SequenceError(where, _("is longer than {0} characters with its values "
                                         "filled in").format(FILLED_MAX))
        if added > FILLED_TOTAL_MAX:
            raise SequenceError(where, _("the values filled in make the sequence too long "
                                         "(more than {0} KB added)").format(
                                             FILLED_TOTAL_MAX // 1024))
        return filled
    for i, step in enumerate(seq.steps):
        path = f"steps[{i}]"
        if step.type == "send":
            if step.key == BREAK_KEY:
                out.append(Action(i, "send", f"BREAK {step.ms} ms" if step.ms else "BREAK",
                                  step.note, brk=True, ms=step.ms))
            elif step.key:
                out.append(Action(i, "send", f"key {step.key}", step.note, data=KEYS[step.key]))
            elif step.hex:
                filled = fill(step.hex, f"{path}.hex")
                try:
                    data = hex_bytes(filled)
                except ValueError as e:
                    raise SequenceError(f"{path}.hex", f"{filled!r}: {e}") from None
                out.append(Action(i, "send", f"hex {data.hex(' ')}", step.note, data=data))
            else:
                eol = LINE_ENDINGS[step.eol or seq.eol]
                text = fill(step.text, f"{path}.text")
                texts = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
                try:
                    lines = [t.encode(encoding) for t in texts]
                except UnicodeEncodeError as e:   # (e.object: the line, which e.start indexes)
                    raise SequenceError(f"{path}.text", _("{0} can't be sent in the encoding "
                                                          "{1}").format(
                        repr(e.object[e.start:e.end]), encoding)) from None
                echo = seq.echo if step.echo is None else step.echo
                out.append(Action(i, "send", text + (f" ⏎{_eol_name(eol)}" if eol else ""),
                                  step.note, lines=lines, texts=texts, eol=eol, echo=echo))
        elif step.type in ("wait", "verify"):
            timeout = step.timeout_s if step.timeout_s is not None else seq.timeout_s
            if step.regex:
                filled = fill(step.regex, f"{path}.regex", quote=re.escape)
                out.append(Action(i, step.type, f"{step.type} /{filled}/", step.note,
                                  regex=filled, timeout=timeout))
            else:
                filled = fill(step.text, f"{path}.text")
                out.append(Action(i, step.type, f"{step.type} “{filled}”", step.note,
                                  pattern=filled, timeout=timeout))
        elif step.type == "line":
            out.append(Action(i, "line", f"line action {step.action}" if step.action
                              else f"lines {step.set}", step.note, lines_action=step.action,
                              lines_text=step.set))
        else:
            out.append(Action(i, "delay", f"delay {step.seconds:g} s", step.note,
                              seconds=step.seconds))
    return out


def compile_errors(seq: Sequence) -> list[tuple[str, str]]:
    """The sequence's error patterns as (literal text, regular expression) pairs, one of
    the two empty (the engine matches a regex in the regex worker)."""
    return [(e.text, e.regex) for e in seq.errors]
