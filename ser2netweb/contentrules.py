"""What a mapping's content rule matches (config.ContentRule, MappingOptions.content_rules;
ser2netweb/contentwatch.py runs them): a text, a regular expression or hex bytes in what
the device sends, in what is sent to it, or in both.

Text and regular expressions are matched in the traffic decoded with the mapping's console
text encoding (bytes it can't decode read as U+FFFD), line by line: a line ends at a CR or
an LF, so ^ and $ are its start and its end. A line is searched as it grows, so a prompt
without a line end is found too, and each match is reported once. A line longer than
LINE_MAX characters is searched in windows of LINE_MAX characters, STEP apart: a match of
up to LINE_MAX - STEP characters is found wherever it is, and no search reads more than
LINE_MAX characters. Hex bytes are found in the raw bytes. Patterns split over several
reads are found either way (what came before is kept: the line, or the last bytes).

Text and hex rules are searched with str.find / bytes.find (CPython's fastsearch: linear in
the text for a pattern of bounded length, PATTERN_MAX characters or HEX_MAX bytes), in
contentwatch's thread. Regular expressions have no such bound, and Python's re has no
timeout and holds the GIL while it searches: they run in a process of their own
(contentworker.py), where each search has LIMIT_S of processor time and a rule over it is
switched off. An edit also refuses the expressions known to take time out of proportion to
the line (regex_problem): a group repeated without bound around another unbounded repeat
("(a+)+"), alternatives inside such a repeat that can begin alike ("(a|a)*"), a back
reference, two unbounded repeats of the same characters that something must still follow
(".*a.*b", "\\w+\\d+x"), and an expression that matches an empty text (it would match every
line). One stored in config.json all the same runs in that process like any other.
"""
from __future__ import annotations

import codecs
import contextlib
import importlib
import re
import string
from typing import Any, Callable, ContextManager, Iterator, NamedTuple, Optional

from .i18n import _

MATCH_TYPES = ("text", "regex", "hex")
DIRECTIONS = ("from_device", "to_device", "both")
RULES_MAX = 20             # rules of one mapping
NAME_MAX = 64              # characters of a rule's name
PATTERN_MAX = 256          # characters of a text or a regular expression
HEX_MAX = 64               # bytes of a hex pattern
INTERVAL_DEFAULT_S = 60    # at most one notification of a rule per this many seconds ...
INTERVAL_RANGE_S = (1, 86400)
LINE_MAX = 4096            # characters of a line a search reads at most
STEP = LINE_MAX // 2       # ... and how far apart the windows of a longer one are
LIMIT_S = 0.1              # a regex search taking more processor time switches its rule off
REASON_MAX = 300           # characters of why a rule was switched off (disabled_reason)
EXCERPT_CHARS = 200        # text: what an excerpt shows of the line at most
EXCERPT_CONTEXT = 16       # hex: bytes shown before and after the match
FROM_DEVICE, TO_DEVICE = 0, 1   # engine/bridge.py's directions
SIDES = {"from_device": (FROM_DEVICE,), "to_device": (TO_DEVICE,),
         "both": (FROM_DEVICE, TO_DEVICE)}
DIRECTION_NAMES = {FROM_DEVICE: "from_device", TO_DEVICE: "to_device"}

_LINE_END = re.compile(r"[\r\n]")
_HEX_SEP = re.compile(r"[\s,:;-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def parse_hex(text: str) -> bytes:
    """The bytes of a hex pattern: pairs of hex digits, with or without spaces, colons,
    commas or dashes between them, each group optionally with 0x ("02 FF 10", "02:ff:10",
    "0x02 0xFF", "02ff10"). Raises ValueError (its text: the part that is no hex)."""
    out = bytearray()
    for token in _HEX_SEP.split(str(text).strip()):
        if not token:
            continue
        digits = token[2:] if token[:2].lower() == "0x" else token
        if not digits or len(digits) % 2 or not all(c in string.hexdigits for c in digits):
            raise ValueError(token)
        out += bytes.fromhex(digits)
    return bytes(out)


def pattern_problem(match: str, pattern: Any, strict: bool = True) -> Optional[str]:
    """Why `pattern` can't be a rule's pattern of the match type `match` (in the UI's
    language), None when it can. `strict` (an edit): also the regular expressions whose
    search can take very long (regex_problem); not strict (running a stored rule): only
    what can't run at all."""
    if not isinstance(pattern, str) or not pattern:
        return _("it needs a pattern")
    if match == "hex":
        try:
            data = parse_hex(pattern)
        except ValueError as e:
            return _("{0} is not hex bytes (such as 02 FF 10)").format(repr(str(e)[:20]))
        if not data:
            return _("it needs a pattern")
        if len(data) > HEX_MAX:
            return _("a hex pattern has at most {0} bytes").format(HEX_MAX)
        return None
    if len(pattern) > PATTERN_MAX:
        return _("a pattern has at most {0} characters").format(PATTERN_MAX)
    if "\r" in pattern or "\n" in pattern or "\0" in pattern:
        return _("a pattern can't hold a line break or NUL: lines are matched one by one")
    if match == "regex":
        return regex_problem(pattern, strict)
    return None


# ---------------------------------------------------------------- regular expressions
class _Refused(Exception):
    pass


def regex_problem(pattern: str, strict: bool = True) -> Optional[str]:
    """Why the regular expression `pattern` is refused (in the UI's language): it doesn't
    compile, it matches an empty text, or (`strict`) its search can take time out of
    proportion to the line (see the module docstring). None when it is fine."""
    try:
        compiled = re.compile(pattern)
    except (re.error, OverflowError, RecursionError) as e:
        return _("not a valid regular expression: {0}").format(str(e))
    if compiled.search("") is not None:
        return _("it matches an empty text, so it would match every line")
    if not strict:
        return None
    try:
        _Analysis(pattern).check()
    except _Refused as e:
        return str(e)
    except Exception:  # (the parser's internals changed: compiled is still bounded by the window)
        return None
    return None


def _sre() -> tuple[Any, Any]:
    """The regular expression parser and its constants (re._parser since Python 3.11,
    sre_parse before)."""
    try:
        return importlib.import_module("re._parser"), importlib.import_module("re._constants")
    except ImportError:
        return importlib.import_module("sre_parse"), importlib.import_module("sre_constants")


def _bits(chars: str) -> int:
    out = 0
    for c in chars:
        out |= _char_bit(ord(c))
    return out


# What an item can match, as a bit set: bits 0-255 are those characters, bit 256 any other
# (always part of a negated set and of the categories, so two sets that may share a
# character outside Latin-1 always overlap).
_OTHER = 1 << 256
_ALL = (1 << 257) - 1


def _char_bit(code: int) -> int:
    return 1 << code if code < 256 else _OTHER


_DIGIT = _bits(string.digits) | _OTHER
_SPACE = _bits(" \t\n\r\f\v\x1c\x1d\x1e\x1f\x85\xa0") | _OTHER
_WORD = _bits(string.ascii_letters + string.digits + "_") | _OTHER | sum(
    1 << c for c in range(0xC0, 0x100) if c not in (0xD7, 0xF7)) | (1 << 0xAA) | (1 << 0xB5) \
    | (1 << 0xBA)
_CATEGORIES = {"CATEGORY_DIGIT": _DIGIT, "CATEGORY_NOT_DIGIT": (_ALL & ~_DIGIT) | _OTHER,
               "CATEGORY_SPACE": _SPACE, "CATEGORY_NOT_SPACE": (_ALL & ~_SPACE) | _OTHER,
               "CATEGORY_WORD": _WORD, "CATEGORY_NOT_WORD": (_ALL & ~_WORD) | _OTHER}
_REPEATS = ("MAX_REPEAT", "MIN_REPEAT")
_BACKREFS = ("GROUPREF", "GROUPREF_EXISTS", "GROUPREF_IGNORE", "GROUPREF_LOC_IGNORE",
             "GROUPREF_UNI_IGNORE")
_LONG = 64   # a bounded repeat of more than this many counts as unbounded


def _name(op: Any) -> str:
    return str(getattr(op, "name", op))


def _fold(bits: int) -> int:
    """The bit set with the other case of each ASCII letter in it (IGNORECASE)."""
    for c in string.ascii_letters:
        if bits >> ord(c) & 1:
            bits |= 1 << ord(c.swapcase())
    return bits


class _Item(NamedTuple):
    chars: int        # what it can match (approximately: too much rather than too little)
    required: bool    # it takes at least one character
    unbounded: bool   # it can take any number of them (and give them back one by one)
    zero: bool = False  # zero-width (an anchor, a lookaround): it can still fail


class _Analysis:
    """The items of a parsed regular expression, checked for the shapes regex_problem
    refuses."""

    def __init__(self, pattern: str) -> None:
        self.parser, self.c = _sre()
        self.parsed = self.parser.parse(pattern)
        self.maxrepeat = int(self.c.MAXREPEAT)
        state = getattr(self.parsed, "state", None)
        self.icase = bool(getattr(state, "flags", 0) & re.IGNORECASE)

    def check(self) -> None:
        self._sequence(self._items(self.parsed, self.icase))

    def _unbounded(self, hi: int) -> bool:
        return int(hi) >= self.maxrepeat or int(hi) > _LONG

    def _chars(self, name: str, av: Any, icase: bool) -> int:
        if name == "LITERAL":
            bits = _char_bit(av)
        elif name == "NOT_LITERAL":
            bits = (_ALL & ~_char_bit(av)) | _OTHER
        elif name == "ANY":
            bits = _ALL
        elif name == "CATEGORY":
            bits = _CATEGORIES.get(_name(av), _ALL)
        else:  # IN: a set
            bits, negate = 0, False
            for op, arg in av:
                kind = _name(op)
                if kind == "NEGATE":
                    negate = True
                elif kind == "LITERAL":
                    bits |= _char_bit(arg)
                elif kind == "RANGE":
                    lo, hi = arg
                    bits |= sum(1 << c for c in range(lo, min(hi, 255) + 1)) | (
                        _OTHER if hi > 255 else 0)
                elif kind == "CATEGORY":
                    bits |= _CATEGORIES.get(_name(arg), _ALL)
                else:
                    bits = _ALL
            if icase:
                bits = _fold(bits)
            if negate:
                bits = (_ALL & ~bits) | _OTHER
            return bits
        return _fold(bits) if icase else bits

    def _items(self, sub: Any, icase: bool, in_repeat: bool = False) -> list[_Item]:
        out: list[_Item] = []
        for op, av in sub:
            name = _name(op)
            if name in ("LITERAL", "NOT_LITERAL", "ANY", "IN", "CATEGORY"):
                out.append(_Item(self._chars(name, av, icase), True, False))
            elif name in _REPEATS:
                lo, hi, body = av
                out.append(self._repeat(int(lo), int(hi), body, icase, in_repeat))
            elif name == "POSSESSIVE_REPEAT":   # nothing given back: no backtracking into it
                lo, hi, body = av
                inner = self._items(body, icase)
                self._sequence(inner)
                out.append(_Item(self._union(inner), int(lo) > 0 and _takes(inner), False))
            elif name == "SUBPATTERN":
                _group, add, remove, body = av
                flags = icase
                if add & re.IGNORECASE:
                    flags = True
                if remove & re.IGNORECASE:
                    flags = False
                out.extend(self._items(body, flags, in_repeat))
            elif name == "ATOMIC_GROUP":
                inner = self._items(av, icase)
                self._sequence(inner)
                out.append(_Item(self._union(inner), _takes(inner), False))
            elif name == "BRANCH":
                out.append(self._branch(av[1], icase, in_repeat))
            elif name in ("ASSERT", "ASSERT_NOT"):
                self._sequence(self._items(av[1], icase))
                out.append(_Item(0, False, False, zero=True))
            elif name == "AT":
                out.append(_Item(0, False, False, zero=True))
            elif name in _BACKREFS:
                raise _Refused(_("a back reference (\\1, (?P=name)) is not allowed: it can "
                                 "make a search take very long"))
            else:  # (something new: as wide as it gets)
                out.append(_Item(_ALL, False, True))
        return out

    def _repeat(self, lo: int, hi: int, body: Any, icase: bool, in_repeat: bool) -> _Item:
        unbounded = self._unbounded(hi)
        inner = self._items(body, icase, in_repeat or unbounded)
        if unbounded and any(i.unbounded for i in inner):
            raise _Refused(_("a repeated group with a repeat inside, such as (a+)+ or "
                             "(\\w+\\s)*, is not allowed: it can make a search take very "
                             "long; write it as one repeat, such as [\\w\\s]+"))
        if unbounded and not _takes(inner):
            raise _Refused(_("a repeat of something that can be empty, such as (a?)*, is "
                             "not allowed: it can make a search take very long"))
        self._sequence(inner)
        return _Item(self._union(inner), lo > 0 and _takes(inner),
                     unbounded or any(i.unbounded for i in inner))

    def _branch(self, branches: list, icase: bool, in_repeat: bool) -> _Item:
        items = [self._items(b, icase, in_repeat) for b in branches]
        for seq in items:
            self._sequence(seq)
        if in_repeat:
            # (the parser takes a common beginning out: (a|a)* is a(|)*, two empty ones)
            firsts = [_first(seq) for seq in items]
            empty = sum(1 for seq in items if not _takes(seq))
            for i, a in enumerate(firsts):
                if empty > 1 or any(a & b for b in firsts[i + 1:]):
                    raise _Refused(_("alternatives inside a repeat that can begin alike, "
                                     "such as (a|a)*, are not allowed: they can make a "
                                     "search take very long"))
        return _Item(self._union([i for seq in items for i in seq]),
                     all(_takes(seq) for seq in items),
                     any(i.unbounded for seq in items for i in seq))

    @staticmethod
    def _union(items: list[_Item]) -> int:
        bits = 0
        for i in items:
            bits |= i.chars
        return bits

    @staticmethod
    def _sequence(items: list[_Item]) -> None:
        """Two unbounded repeats `a` ... `b` that can take the same characters, where all
        that must match between them can be taken by both and something must still match
        after `b`: each way of sharing a long run between them is tried when that fails."""
        for i, a in enumerate(items):
            if not a.unbounded:
                continue
            for j in range(i + 1, len(items)):
                b = items[j]
                if b.zero:
                    continue
                if b.required and not b.chars & a.chars:
                    break        # `a` can't run past it
                if not (b.unbounded and b.chars & a.chars):
                    continue
                between = [m for m in items[i + 1:j] if m.required and not m.zero]
                if any(not m.chars & b.chars for m in between):
                    continue     # `b` can't take what lies between them
                if any(m.required or m.zero for m in items[j + 1:]):
                    raise _Refused(_("two repeats that can take the same characters, such "
                                     "as .*a.*b or \\w+\\d+x, are not allowed: a search can "
                                     "take very long; a rule matches anywhere in a line, so "
                                     "a leading .* is not needed"))


def _takes(items: list[_Item]) -> bool:
    """A sequence of items takes at least one character."""
    return any(i.required for i in items)


def _first(items: list[_Item]) -> int:
    """The characters a sequence of items can begin with."""
    bits = 0
    for i in items:
        if i.zero:
            continue
        bits |= i.chars
        if i.required:
            break
    return bits


# ---------------------------------------------------------------- matching
class Hit(NamedTuple):
    """What a matcher found in one feed: the first match's excerpt and how many matches."""
    excerpt: str
    matches: int


def printable(text: str) -> str:
    """`text` with each character that is not printable written as an escape (\\x1b,
    \\u200b), a tab as \\t: an excerpt must not hold control characters."""
    return "".join(ch if ch.isprintable() else "\\t" if ch == "\t" else
                   f"\\x{ord(ch):02x}" if ord(ch) < 256 else f"\\u{ord(ch):04x}"
                   for ch in text)


def text_excerpt(line: str, start: int, end: int) -> str:
    """At most EXCERPT_CHARS characters of `line` around the match start..end ("…" where
    the line goes on), printable."""
    lo, hi = 0, len(line)
    if hi > EXCERPT_CHARS:
        lo = max(0, start - EXCERPT_CHARS // 5)
        hi = min(len(line), lo + EXCERPT_CHARS)
        lo = max(0, hi - EXCERPT_CHARS)
    return ("…" if lo else "") + printable(line[lo:hi]) + ("…" if hi < len(line) else "")


def hex_excerpt(buf: bytes, start: int, end: int) -> str:
    """The matched bytes in brackets, with up to EXCERPT_CONTEXT bytes before and after
    them as far as they are known: "… 10 20 [01 03 02] 00 0A"."""
    lo, hi = max(0, start - EXCERPT_CONTEXT), min(len(buf), end + EXCERPT_CONTEXT)
    parts = [buf[lo:start].hex(" ").upper(), "[" + buf[start:end].hex(" ").upper() + "]",
             buf[end:hi].hex(" ").upper()]
    return ("… " if lo else "") + " ".join(p for p in parts if p)


class _Line:
    """One direction of a text or regex rule: its line as far as it came."""
    __slots__ = ("line", "pos", "cut")

    def __init__(self) -> None:
        self.line = ""
        self.pos = 0       # where the next search begins: after the last match
        self.cut = False   # the line's beginning was dropped (it is longer than LINE_MAX)


def literal_spans(text: str) -> Callable[[str, int], Iterator[tuple[int, int]]]:
    """The non-overlapping occurrences of `text` from a position on, by str.find (linear in
    what is searched: CPython's fastsearch, with a pattern of at most PATTERN_MAX
    characters)."""
    n = len(text)

    def spans(subject: str, pos: int) -> Iterator[tuple[int, int]]:
        i = subject.find(text, pos)
        while i != -1:
            yield i, i + n
            i = subject.find(text, i + n)
    return spans


def regex_spans(regex: Any) -> Callable[[str, int], Iterator[tuple[int, int]]]:
    """The matches of a compiled regular expression from a position on (no bound on what a
    search may cost: run it in contentworker's process)."""
    def spans(subject: str, pos: int) -> Iterator[tuple[int, int]]:
        for m in regex.finditer(subject, pos):
            yield m.start(), m.end()
    return spans


class LineMatcher:
    """A text or regular expression in the decoded traffic of the directions `sides` (see
    the module docstring); `spans(subject, pos)` finds it (literal_spans, regex_spans).
    feed() returns what it found, or None; `guard`: a context manager made for each search
    (contentworker: its time limit)."""

    def __init__(self, spans: Callable[[str, int], Iterator[tuple[int, int]]],
                 sides: tuple[int, ...]) -> None:
        self.spans = spans
        self.sides = {d: _Line() for d in sides}

    def reset(self) -> None:
        for d in self.sides:
            self.sides[d] = _Line()

    def feed(self, direction: int, text: str,
             guard: Optional[Callable[[], ContextManager[Any]]] = None) -> Optional[Hit]:
        side = self.sides.get(direction)
        if side is None or not text:
            return None
        first, count = "", 0
        parts = _LINE_END.split(text)
        for i, part in enumerate(parts):
            for k in range(0, len(part), STEP):
                side.line += part[k:k + STEP]
                if len(side.line) > LINE_MAX:
                    drop = len(side.line) - LINE_MAX
                    side.line = side.line[drop:]
                    side.pos = max(0, side.pos - drop)
                    side.cut = True
                with guard() if guard is not None else contextlib.nullcontext():
                    excerpt, n = self._search(side)
                if n:
                    first = first or excerpt
                    count += n
            if i < len(parts) - 1:   # the line ended
                side.line, side.pos, side.cut = "", 0, False
        return Hit(first, count) if count else None

    def _search(self, side: _Line) -> tuple[str, int]:
        # a line whose beginning was dropped is searched behind a character that is no
        # line start, so ^ doesn't match where it was cut
        subject, offset = ("\0" + side.line, 1) if side.cut else (side.line, 0)
        first, count = "", 0
        for start, end in self.spans(subject, side.pos + offset):
            start, end = start - offset, end - offset
            if end == start:   # (an empty match: an edit refuses such an expression)
                continue
            count += 1
            if not first:
                first = text_excerpt(side.line, start, end)
            side.pos = end
        return first, count


class _Bytes:
    __slots__ = ("tail", "free")

    def __init__(self) -> None:
        self.tail = b""    # the last bytes seen (the beginning of a match split over reads)
        self.free = 0      # where in tail a match may begin: after the last one


class BytesMatcher:
    """Hex bytes in the raw traffic of the directions `sides`, by bytes.find (linear, as
    literal_spans); each occurrence once (they don't overlap)."""

    def __init__(self, needle: bytes, sides: tuple[int, ...]) -> None:
        self.needle = needle
        self.sides = {d: _Bytes() for d in sides}

    def reset(self) -> None:
        for d in self.sides:
            self.sides[d] = _Bytes()

    def feed(self, direction: int, data: bytes) -> Optional[Hit]:
        side = self.sides.get(direction)
        if side is None or not data:
            return None
        n = len(self.needle)
        buf = side.tail + data
        start = max(side.free, len(side.tail) - (n - 1))
        first, count, after = "", 0, start
        i = buf.find(self.needle, start)
        while i != -1:
            count += 1
            if not first:
                first = hex_excerpt(buf, i, i + n)
            after = i + n
            i = buf.find(self.needle, after)
        keep = buf[-max(n - 1, EXCERPT_CONTEXT):]
        cut = len(buf) - len(keep)
        side.tail, side.free = keep, max(0, after - cut)
        return Hit(first, count) if count else None


def matcher(match: str, pattern: str, direction: str) -> Any:
    """The matcher of a rule (its pattern checked: pattern_problem): text and hex for this
    process, regex for contentworker's."""
    sides = SIDES.get(direction, SIDES["from_device"])
    if match == "hex":
        return BytesMatcher(parse_hex(pattern), sides)
    if match == "regex":
        return LineMatcher(regex_spans(re.compile(pattern)), sides)
    return LineMatcher(literal_spans(pattern), sides)


def decoder(encoding: str) -> Any:
    """An incremental decoder of the traffic for text and regex rules."""
    try:
        return codecs.getincrementaldecoder(encoding)("replace")
    except LookupError:
        return codecs.getincrementaldecoder("utf-8")("replace")


def label(name: str, pattern: str) -> str:
    """A rule as a notification names it: its name, or else its pattern (shortened)."""
    name = _CONTROL.sub(" ", str(name or "")).strip()
    if name:
        return name
    text = printable(str(pattern))
    return text if len(text) <= 40 else text[:39] + "…"
