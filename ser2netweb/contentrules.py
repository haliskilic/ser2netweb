"""What a mapping's content rule matches (config.ContentRule, MappingOptions.content_rules;
ser2netweb/contentwatch.py runs them): a text, a regular expression or hex bytes in what
the device sends, in what is sent to it, or in both.

Text and regular expressions are matched in the traffic decoded with the mapping's console
text encoding (bytes it can't decode read as U+FFFD), line by line: a line ends at a CR or
an LF (each made an LF: normalize), so ^ and $ are its start and its end, and no match spans
two lines. A line is searched when it is complete (Lines): once its line end came, or,
while it grows past LINE_MAX characters, in parts (each beginning with the last LINE_MAX -
STEP characters of the one before). What a device sends is also searched once it got no
new traffic for IDLE_S (a prompt such as "login:" waits for no line end); what is sent to
a device once it got none for TX_IDLE_S (past a pause in typing, but a command sent without
a line end, by MQTT or a poll string, is searched too). The pauses are measured on the
monotonic clock (time.monotonic_ns of each read), so a step of the system clock changes
nothing. A line is never searched while it is still arriving (OK$ is not matched by
"status OK" of "status OK, but degraded"), and each occurrence is counted once: a match
that reached the end of a line searched at a pause is not counted again when the line goes
on (its excerpt shows the line up to the pause). A regular expression reads at most WINDOW characters per search: a line
longer than that is searched in windows of WINDOW characters WINDOW_STEP apart, so a match
of up to WINDOW - WINDOW_STEP characters is found wherever it is. Hex bytes are found in the raw bytes. Patterns split over
several reads are found either way.

Text and hex rules are searched in contentwatch's thread with str.count / str.find and
bytes.count / bytes.find over each batch (C code, linear in the text for a pattern of
bounded length: PATTERN_MAX characters or HEX_MAX bytes), not line by line in Python.
Regular expressions have no such bound, and Python's re has no timeout and holds the GIL
while it searches: they run in a process of their own (contentworker.py), where one search
of a line (or window) may take LIMIT_S of processor time; a rule whose searches take longer
repeatedly is switched off. The server's process never compiles or searches a rule's
expression, only parses it: some take minutes to compile or to search even an empty text,
and nothing else would run meanwhile. An edit refuses an expression that isn't valid or
matches an empty text (regex_problem: it would match every line), and one whose search takes longer than that on
a test text (contentworker.probe); it warns about the shapes known to take time out of
proportion to the line (regex_warning): a group repeated without bound around another
unbounded repeat ("(a+)+"), alternatives inside such a repeat that can begin alike
("(a|a)*"), a back reference, two unbounded repeats of the same characters that something
must still follow (".*a.*b", "\\w+\\d+x").
"""
from __future__ import annotations

import bisect
import codecs
import importlib
import re
import string
from typing import Any, NamedTuple, Optional

from .i18n import _

MATCH_TYPES = ("text", "regex", "hex")
DIRECTIONS = ("from_device", "to_device", "both")
RULES_MAX = 20             # rules of one mapping
NAME_MAX = 64              # characters of a rule's name
PATTERN_MAX = 256          # characters of a text or a regular expression
HEX_MAX = 64               # bytes of a hex pattern
HEX_TEXT_MAX = 5 * HEX_MAX  # ... and characters of its text ("0xFF " per byte)
SAMPLES = 10               # matches of a rule per look given with their time and excerpt
# the edit's probe (contentworker.Prober): a pattern's longest search of a probe text in
# seconds, for the warning when it comes near LIMIT_S (WARN_PART of it)
PROBED: dict[str, float] = {}
PROBED_MAX = 512
WARN_PART = 0.25
INTERVAL_DEFAULT_S = 60    # at most one notification of a rule per this many seconds ...
INTERVAL_RANGE_S = (1, 86400)
LINE_MAX = 4096            # a line growing past this is searched in parts (Lines)
STEP = LINE_MAX // 2       # ... and how much of a part the next one begins with
WINDOW = 1024              # characters one regex search reads at most (contentworker)
WINDOW_STEP = WINDOW // 2  # ... and how far apart the windows of a longer line are
IDLE_S = 1.0               # a device's line that got no new traffic this long is searched
TX_IDLE_S = 5.0            # ... and what is sent to a device (past a pause in typing)
LIMIT_S = 0.1              # processor time one regex search of a line (or window) may take
STRIKES = 3                # searches over it within STRIKE_WINDOW_S switch the rule off
STRIKE_WINDOW_S = 600.0
REASON_MAX = 300           # characters of why a rule was switched off (disabled_reason)
EXCERPT_CHARS = 200        # text: what an excerpt shows of the line at most
EXCERPT_CONTEXT = 16       # hex: bytes shown before and after the match
FROM_DEVICE, TO_DEVICE = 0, 1   # engine/bridge.py's directions
SIDES = {"from_device": (FROM_DEVICE,), "to_device": (TO_DEVICE,),
         "both": (FROM_DEVICE, TO_DEVICE)}
DIRECTION_NAMES = {FROM_DEVICE: "from_device", TO_DEVICE: "to_device"}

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


def pattern_problem(match: str, pattern: Any) -> Optional[str]:
    """Why `pattern` can't be a rule's pattern of the match type `match` (in the UI's
    language), None when it can."""
    if not isinstance(pattern, str) or not pattern:
        return _("it needs a pattern")
    if match == "hex":
        if len(pattern) > HEX_TEXT_MAX:
            return _("a hex pattern has at most {0} characters").format(HEX_TEXT_MAX)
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
        return regex_problem(pattern)
    return None


# ---------------------------------------------------------------- regular expressions
class _Refused(Exception):
    pass


def regex_problem(pattern: str) -> Optional[str]:
    """Why the regular expression `pattern` can't be a rule's (in the UI's language): it
    isn't valid, or it matches an empty text. None when it can. Told from the parsed
    expression: it is not compiled or searched here (see the module docstring)."""
    try:
        parser, constants = _sre()
    except ImportError:  # (the parser moved: the edit's probe, in its process, finds out)
        return None
    try:
        empty = _Empty(parser.parse(pattern), constants).matches()
    except (re.error, OverflowError, RecursionError, ValueError) as e:
        return _("not a valid regular expression: {0}").format(str(e))
    except Exception:  # (the parser's internals changed: as above)
        return None
    if empty:
        return _("it matches an empty text, so it would match every line")
    return None


class _Empty:
    """Whether a parsed regular expression matches an empty text, without running it; it
    also raises re.error for what only the compiler refuses (a lookbehind without a fixed
    width). A group is taken as set once it was passed on the way (a back reference to one
    that may not have been doesn't match: the rule is taken, and an empty match is never
    counted)."""

    def __init__(self, parsed: Any, constants: Any) -> None:
        self.parsed = parsed
        self.maxcode = int(getattr(constants, "MAXCODE", 1 << 32) or 1 << 32)
        self.groups: set[int] = set()

    def matches(self) -> bool:
        return self._all(self.parsed)

    def _all(self, sub: Any) -> bool:
        out = True
        for op, av in sub:   # (all of them looked at, for what is not valid)
            out = self._one(_name(op), av) and out
        return out

    def _one(self, name: str, av: Any) -> bool:
        if name in _REPEATS or name == "POSSESSIVE_REPEAT":
            body = self._all(av[2])
            return int(av[0]) == 0 or body
        if name == "SUBPATTERN":
            body = self._all(av[3])
            if body and av[0] is not None:
                self.groups.add(av[0])
            return body
        if name == "ATOMIC_GROUP":
            return self._all(av)
        if name == "BRANCH":
            return any([self._all(branch) for branch in av[1]])
        if name in ("ASSERT", "ASSERT_NOT"):
            if av[0] < 0:
                lo, hi = av[1].getwidth()
                if lo > self.maxcode:
                    raise re.error("looks too much behind")
                if lo != hi:
                    raise re.error("look-behind requires fixed-width pattern")
            return self._all(av[1]) is (name == "ASSERT")
        if name == "AT":
            at = _name(av)
            return not at.endswith("BOUNDARY") or (at == "AT_NON_BOUNDARY" and _EMPTY_NON_B)
        if name == "GROUPREF_EXISTS":
            yes, no = self._all(av[1]), av[2] is None or self._all(av[2])
            return yes if av[0] in self.groups else no
        if name.startswith("GROUPREF"):
            return (av[1] if isinstance(av, tuple) else av) in self.groups
        return False   # (a character, or a set of them)


# \B in an empty text: since Python 3.14
_EMPTY_NON_B = re.search(r"\B", "") is not None


def regex_warning(pattern: str) -> Optional[str]:
    """What an edit warns about the regular expression `pattern` (in the UI's language):
    a shape whose search can take time out of proportion to the line (see the module
    docstring), which the worker's time limit would switch off. None when there is none."""
    try:
        _Analysis(pattern).check()
    except _Refused as e:
        return str(e)
    except Exception:  # (it doesn't compile, or the parser's internals changed)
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
    """The items of a parsed regular expression, checked for the shapes regex_warning
    warns about."""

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
                raise _Refused(_("a back reference (\\1, (?P=name)) can make a search take "
                                 "very long"))
            else:  # (something new: as wide as it gets)
                out.append(_Item(_ALL, False, True))
        return out

    def _repeat(self, lo: int, hi: int, body: Any, icase: bool, in_repeat: bool) -> _Item:
        unbounded = self._unbounded(hi)
        inner = self._items(body, icase, in_repeat or unbounded)
        if unbounded and any(i.unbounded for i in inner):
            raise _Refused(_("a repeated group with a repeat inside, such as (a+)+ or "
                             "(\\w+\\s)*, can make a search take very long; write it as one "
                             "repeat, such as [\\w\\s]+"))
        if unbounded and not _takes(inner):
            raise _Refused(_("a repeat of something that can be empty, such as (a?)*, can "
                             "make a search take very long"))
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
                                     "such as (a|a)*, can make a search take very long"))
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
                                     "as .*a.*b or \\w+\\d+x, can make a search take very "
                                     "long; a rule matches anywhere in a line, so a leading "
                                     ".* is not needed"))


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


# ---------------------------------------------------------------- lines and segments
def printable(text: str) -> str:
    """`text` with each character that is not printable written as an escape (\\x1b,
    \\u200b), a tab as \\t: an excerpt must not hold control characters."""
    return "".join(ch if ch.isprintable() else "\\t" if ch == "\t" else
                   f"\\x{ord(ch):02x}" if ord(ch) < 256 else f"\\u{ord(ch):04x}"
                   for ch in text)


def _cut(text: str, limit: int = EXCERPT_CHARS) -> str:
    """At most `limit` characters of an excerpt already made printable ("…" at the end
    where it was cut)."""
    return text if len(text) <= limit else text[:limit - 1] + "…"


def text_excerpt(line: str, start: int, end: int, before: bool = False,
                 after: bool = False) -> str:
    """At most EXCERPT_CHARS (+ the "…" markers) of `line` around the match start..end,
    printable; "…" where the line goes on (`before` / `after`: it went on beyond `line`
    too, a window of a longer line)."""
    lo, hi = 0, len(line)
    if hi > EXCERPT_CHARS:
        lo = max(0, start - EXCERPT_CHARS // 5)
        hi = min(len(line), lo + EXCERPT_CHARS)
        lo = max(0, hi - EXCERPT_CHARS)
    shown = printable(line[lo:hi])
    pre, post = lo > 0 or before, hi < len(line) or after
    if len(shown) > EXCERPT_CHARS:   # (escapes made it longer: cut it, the match kept in it)
        at = len(printable(line[lo:start]))
        s0 = max(0, min(at - EXCERPT_CHARS // 5, len(shown) - EXCERPT_CHARS))
        pre, post = pre or s0 > 0, post or s0 + EXCERPT_CHARS < len(shown)
        shown = shown[s0:s0 + EXCERPT_CHARS]
    return ("…" if pre else "") + shown + ("…" if post else "")


def hex_excerpt(buf: bytes, start: int, end: int) -> str:
    """The matched bytes in brackets, with up to EXCERPT_CONTEXT bytes before and after
    them as far as they are known: "… 10 20 [01 03 02] 00 0A"."""
    lo, hi = max(0, start - EXCERPT_CONTEXT), min(len(buf), end + EXCERPT_CONTEXT)
    parts = [buf[lo:start].hex(" ").upper(), "[" + buf[start:end].hex(" ").upper() + "]",
             buf[end:hi].hex(" ").upper()]
    return _cut(("… " if lo else "") + " ".join(p for p in parts if p))


def normalize(text: str) -> str:
    """Every line end (CR LF, CR, LF) as LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


class Segment(NamedTuple):
    """Text of one direction that is searched now: complete lines (it ends with an LF), a
    line that stopped growing (idle: its end counts as the line's end), or the stable part
    of a line longer than LINE_MAX (`cut1`: it goes on). `cut0`: it begins inside a line
    whose beginning was searched before; a match ending at or before `skip` was found
    then. `marks`: (end offset, time ns[, monotonic ns]) of the reads it came from, in
    order. `defer`: a match ending in the last `defer` characters is left to the next
    segment, which begins with them and more (a part of a long line: what goes on may
    change such a match), so each match is counted once, by where it ends."""
    text: str
    cut0: bool
    cut1: bool
    skip: int
    marks: tuple[tuple[int, ...], ...]
    defer: int = 0
    base: int = 0      # where text[0] is in its direction's text (Lines.base)
    start0: int = -1   # where its first line began in that text (-1: at text[0])

    @property
    def last(self) -> int:
        """Where a match counted in this segment ends at the latest."""
        return len(self.text) - self.defer

    @property
    def paused(self) -> bool:
        """A line searched at a pause (Lines.idle): its end counts as the line's end, though
        the line may go on."""
        return not self.cut1 and not self.text.endswith("\n")

    def part(self, at: int, end: int) -> Segment:
        """text[at:end] as a segment of its own (split)."""
        if at == 0 and end == len(self.text):
            return self
        marks: list[tuple[int, ...]] = []
        for mark in self.marks:
            if mark[0] > at:
                marks.append((mark[0] - at, *mark[1:]))
                if mark[0] >= end:
                    break
        return Segment(self.text[at:end], self.cut0 and at == 0,
                       self.cut1 and end == len(self.text), max(0, self.skip - at),
                       tuple(marks), self.defer if end == len(self.text) else 0,
                       self.base + at, self.start0 if at == 0 else self.base + at)

    def line_start(self, pos: int) -> int:
        """Where (in the direction's text, as base) the line holding `pos` began."""
        lo = self.text.rfind("\n", 0, pos) + 1
        return self.start0 if lo == 0 and self.start0 >= 0 else self.base + lo

    def _mark(self, pos: int) -> tuple[int, ...]:
        at = bisect.bisect_right([mark[0] for mark in self.marks], pos)
        return self.marks[min(at, len(self.marks) - 1)] if self.marks else (0, 0)

    def time_at(self, pos: int) -> int:
        """When the traffic at `pos` came (time.time_ns() of its read)."""
        return self._mark(pos)[1]

    def mono_at(self, pos: int) -> int:
        """... on the monotonic clock (time.monotonic_ns(); its time_ns where none came)."""
        mark = self._mark(pos)
        return mark[2] if len(mark) > 2 else mark[1]

    def excerpt(self, start: int, end: int) -> str:
        """The match's line (or the part of it in this segment) around it."""
        lo = self.text.rfind("\n", 0, start) + 1
        hi = self.text.find("\n", end)
        hi = len(self.text) if hi < 0 else hi
        return text_excerpt(self.text[lo:hi], start - lo, end - lo,
                            before=self.cut0 and lo == 0,
                            after=self.cut1 and hi == len(self.text))


def split(segs: list[Segment], size: int) -> list[list[Segment]]:
    """`segs` in groups of at most `size` characters, cut at line ends (a longer line stays
    whole), each segment's parts with their own skip, defer, marks and base."""
    parts: list[Segment] = []
    for seg in segs:
        text, at = seg.text, 0
        while at < len(text):
            end = len(text)
            if end - at > size:
                cut = text.rfind("\n", at, at + size)
                end = cut + 1 if cut >= 0 else (text.find("\n", at + size) + 1 or len(text))
            parts.append(seg.part(at, end))
            at = end
    groups: list[list[Segment]] = []
    n = 0
    for part in parts:
        if not groups or n + len(part.text) > size:
            groups.append([])
            n = 0
        groups[-1].append(part)
        n += len(part.text)
    return groups


class Lines:
    """One direction of a mapping's decoded traffic, cut into segments for the text and
    regex rules (see the module docstring): a line is searched once it is complete (an
    LF came), while it grows past `window` in parts (all but the last window - STEP
    characters, which stay as the next part's beginning), and, with `idle_s`, once it got
    no new traffic for that long (idle(): a prompt). `base` counts the characters of the
    direction before `pending` (a Lines of its own starts far from any other's), so an
    offset taken in one look still names the same character in the next."""

    _bases = 0

    def __init__(self, window: int = LINE_MAX, idle_s: Optional[float] = IDLE_S) -> None:
        self.window = window
        self.idle_s = idle_s
        self.pending = ""            # the line so far (no LF in it)
        self.marks: list[tuple[int, ...]] = []
        self.cut = False             # its beginning was dropped (a part was searched)
        self.seen = 0                # characters of it searched already (idle, a part)
        self.mono = 0                # the last read (time.monotonic_ns())
        Lines._bases += 1
        self.base = Lines._bases << 48
        self.start = self.base       # where the line so far began (parts drop its start)

    def reset(self) -> None:
        """Start afresh (a gap): what comes next doesn't follow on from the line so far."""
        self.base += len(self.pending) + 1
        self.start = self.base
        self.pending, self.marks, self.cut, self.seen = "", [], False, 0

    @property
    def waiting(self) -> bool:
        """A line that will get a look once it got no new traffic (idle_s)."""
        return self.idle_s is not None and bool(self.pending) and \
            self.seen < len(self.pending)

    def _segment(self, n: int, cut1: bool, keep: int) -> Segment:
        """pending[:n] as a segment; what is kept of pending from then on: pending[n -
        keep:] (keep: the context a part of a long line leaves; the matches ending in its
        second half are the next part's)."""
        seg = Segment(self.pending[:n], self.cut, cut1, self.seen,
                      tuple(self.marks[:bisect.bisect_left([m[0] for m in self.marks], n)
                                       + 1]), keep // 2, self.base, self.start)
        drop = n - keep
        self.pending = self.pending[drop:]
        self.marks = [(m[0] - drop, *m[1:]) for m in self.marks if m[0] - drop > 0]
        self.base += drop
        if not cut1:
            self.start = self.base   # (a new line begins)
        return seg

    def feed(self, chunks: list[tuple[Any, ...]]) -> list[Segment]:
        """The segments the new text (normalized: normalize) gives: (text, time ns[,
        monotonic ns]) per read."""
        parts, size = [self.pending], len(self.pending)
        for chunk in chunks:   # (joined once: many small reads stay linear)
            text, ts = chunk[0], chunk[1]
            if text:
                parts.append(text)
                size += len(text)
                self.mono = chunk[2] if len(chunk) > 2 else ts
                self.marks.append((size, ts, self.mono))
        self.pending = "".join(parts)
        out = []
        k = self.pending.rfind("\n")
        if k >= 0:
            out.append(self._segment(k + 1, False, 0))
            self.cut, self.seen = False, 0
        if len(self.pending) > self.window:
            keep = self.window - STEP
            seen, drop = self.seen, len(self.pending) - keep
            out.append(self._segment(len(self.pending), True, keep))
            # (the next part counts what ends after this one's last, or after what a look at
            # a pause counted already)
            self.cut, self.seen = True, max(keep - keep // 2, seen - drop)
        return out

    def idle(self, now_ns: Optional[int] = None) -> Optional[Segment]:
        """The line so far, when it got no new traffic for idle_s by `now_ns`
        (time.monotonic_ns(), as the reads' own; None: at once, as before a gap) and not all
        of it was searched: its end counts as the line's end (a prompt). None else, and
        always for a Lines without idle_s unless `now_ns` is None."""
        if not self.pending or self.seen >= len(self.pending):
            return None
        if now_ns is not None and (self.idle_s is None or not self.marks or
                                   now_ns - self.mono < self.idle_s * 1e9):
            return None
        seg = Segment(self.pending, self.cut, False, self.seen, tuple(self.marks), 0,
                      self.base, self.start)
        self.seen = len(self.pending)
        return seg


class Found(NamedTuple):
    """What a rule found in one look: how many matches, and the first `samples` of them
    (time ns, excerpt), in order, with their reads' monotonic times (`monos`)."""
    total: int
    samples: list[tuple[int, str]]
    monos: tuple[int, ...] = ()


def find_text(segs: list[Segment], pattern: str, samples: int) -> Found:
    """A text rule in segments: str.count / str.find (C code: linear in the text for a
    pattern of at most PATTERN_MAX characters), each occurrence once (none overlap; one
    ending at or before a segment's `skip` was counted before, one ending after its `last`
    is the next segment's)."""
    count = 0
    out: list[tuple[int, str]] = []
    monos: list[int] = []
    n = len(pattern)
    for seg in segs:
        text, last = seg.text, seg.last
        new = text.count(pattern, 0, last)
        if seg.skip:
            new -= text.count(pattern, 0, seg.skip)
        if new <= 0:
            continue
        count += new
        i = text.find(pattern, max(0, seg.skip - n + 1), last)
        while i != -1 and len(out) < samples:
            if i + n > seg.skip:
                out.append((seg.time_at(i), seg.excerpt(i, i + n)))
                monos.append(seg.mono_at(i))
            i = text.find(pattern, i + n, last)
    return Found(count, out, tuple(monos))


class HexMatcher:
    """Hex bytes in the raw traffic of one direction, by bytes.count / bytes.find (C code,
    linear), also when they arrive split over reads (the last bytes are kept); each
    occurrence once (they don't overlap)."""

    def __init__(self, needle: bytes) -> None:
        self.needle = needle
        # it can overlap itself (00 00, AB AB): its last occurrence need not be the last one
        # counted
        self.overlaps = any(needle[:k] == needle[-k:] for k in range(1, len(needle)))
        self.reset()

    def reset(self) -> None:
        self.tail = b""
        self.free = 0      # where in tail a match may begin: after the last one

    def feed(self, chunks: list[tuple[Any, ...]], samples: int) -> Found:
        """(bytes, time ns[, monotonic ns]) per read."""
        data = b"".join(c[0] for c in chunks)
        if not data:
            return Found(0, [])
        n = len(self.needle)
        buf = self.tail + data
        marks, at = [], len(self.tail)
        for chunk in chunks:
            at += len(chunk[0])
            marks.append((at, chunk[1], chunk[2] if len(chunk) > 2 else chunk[1]))
        start = max(self.free, len(self.tail) - (n - 1))
        count = buf.count(self.needle, start)
        out: list[tuple[int, str]] = []
        monos: list[int] = []
        after = start
        i = buf.find(self.needle, start) if count else -1
        while i != -1 and len(out) < samples:
            mark = marks[min(bisect.bisect_right([m[0] for m in marks], i), len(marks) - 1)]
            out.append((mark[1], hex_excerpt(buf, i, i + n)))
            monos.append(mark[2])
            after = i + n
            i = buf.find(self.needle, after)
        if count > len(out):   # (the last occurrence's end: none may begin before it)
            after = buf.rfind(self.needle) + n
            if self.overlaps:
                # (count() takes them from the left without overlap: the last one it took
                # begins at most n - 1 before the last occurrence, and ends where the count
                # up to there is the whole count)
                lo, hi = after - n + 1, after
                while lo < hi:
                    mid = (lo + hi) // 2
                    if buf.count(self.needle, start, mid) < count:
                        lo = mid + 1
                    else:
                        hi = mid
                after = lo
        keep = buf[-max(n - 1, EXCERPT_CONTEXT):]
        cut = len(buf) - len(keep)
        self.tail, self.free = keep, max(0, after - cut)
        return Found(count, out, tuple(monos))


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
