"""Environment text: what U-Boot's printenv, Linux's fw_printenv and `env export -t` print,
what `env import -t` and `fw_setenv -s` read, and the differences of two environments.

    env = parse(text)                    # EnvText: vars (in order), size, multiline, notes
    data = import_text(vars, "utf-8")    # bytes for `env import -t <addr> <size>`
    crc32(data)                          # what U-Boot's `crc32 <addr> <size>` prints
    diff(board, wanted)                  # [{"name", "change", "a", "b"}]

fw_printenv prints "name=value" a line each, the value as it is (fmt="printenv": a value
that holds a line break goes on over the next lines: such a variable is in `multiline`,
and is never written back by an apply). U-Boot's printenv of the whole list escapes as
`env export -t` does — a backslash as \\\\, a line break as a backslash and a line break
(fmt="export": a value's later line can't pass for a variable) — and ends with
"Environment size: <used>/<limit> bytes" (`size`); `printenv <name>` prints one value as
it is. `env import -t` reads that escaping, so import_text writes it. An empty value
("name=") deletes the variable in `env import`, as `setenv name` does.

Everything here is pure (no I/O).
"""
from __future__ import annotations

import re
import zlib
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

# a variable's name as read from a board: U-Boot takes anything but '=' and white space
# (valid_name); only a strict subset is ever written or named on a command line
# (safe_name: letters, digits and _ . : / + @ % , # -, not starting with - or #, which
# setenv would read as a flag and env import as a comment)
NAME_MAX = 128
VALUE_MAX = 64 * 1024
TEXT_MAX_BYTES = 1024 * 1024        # an environment's text (a file, a pull)
VARS_MAX = 4096
NOTES_MAX = 50                      # what a parse notes line by line (then a count)
UNDECODED = "\ufffd"                 # a byte the console's encoding could not decode
_NAME = re.compile(r"[^=\s\x00-\x1f\x7f]{1,%d}" % NAME_MAX)
_SAFE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/+@%%,#-]{0,%d}" % (NAME_MAX - 1))
_SIZE = re.compile(r"^\s*Environment size:\s*(\d+)\s*/\s*(\d+)\s*bytes\s*$", re.I)
_CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f]")          # (all but a tab)
_CONTROL_TAB = re.compile(r"[\x00-\x1f\x7f]")


def valid_name(name: Any) -> bool:
    """A name as a board may print it (never written back unless safe_name)."""
    return isinstance(name, str) and bool(_NAME.fullmatch(name))


def safe_name(name: Any) -> bool:
    """A name that may be written to a board or named on its command line."""
    return isinstance(name, str) and bool(_SAFE_NAME.fullmatch(name))


def has_control(value: str, tab: bool = True) -> bool:
    """A control character in a value (a line break, Ctrl-C, Esc, ...); `tab`: a tab is
    allowed (False: it counts too)."""
    return bool((_CONTROL if tab else _CONTROL_TAB).search(value))


@dataclass
class EnvText:
    vars: dict[str, str] = field(default_factory=dict)   # in the order printed
    size: Optional[tuple[int, int]] = None              # (used, limit) bytes, U-Boot's
    multiline: set[str] = field(default_factory=set)    # values that spanned lines
    # names that can't be written back (a name safe_name refuses, a value with a control
    # character or a byte the console's encoding can't decode): kept as read, never written,
    # left out of a profile made from it
    unsafe: set[str] = field(default_factory=set)
    notes: list[str] = field(default_factory=list)      # lines left out, names doubled
    default_shown: bool = False   # fw_printenv: "Bad CRC, using default environment"

    @property
    def unwritable(self) -> set[str]:
        return self.multiline | self.unsafe


def normalize_text(text: str) -> str:
    """CRLF and CR as LF, a byte-order mark dropped."""
    return text.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")


def guess_format(text: str) -> str:
    """"export" for a text that ends with U-Boot's "Environment size" line (its printenv,
    escaped as env export -t), else "printenv" (fw_printenv's: values as they are)."""
    lines = [ln for ln in normalize_text(text).split("\n") if ln.strip()]
    return "export" if lines and _SIZE.match(lines[-1]) else "printenv"


def parse(text: str, fmt: str = "printenv") -> EnvText:
    """An environment from printenv / fw_printenv output (fmt "printenv": values as
    printed) or `env export -t` text (fmt "export": backslash escapes). "Environment size"
    lines, blank lines and "#" comment lines are left out."""
    out = EnvText()
    left = 0                 # (notes over NOTES_MAX: counted)
    more: list[str] = []     # (the lines a value goes on over, joined once)

    def note(what: str) -> None:
        nonlocal left
        if len(out.notes) < NOTES_MAX:
            out.notes.append(what)
        else:
            left += 1

    def finish() -> None:
        if last is not None and more:
            out.vars[last] = "\n".join([out.vars[last], *more])
        more.clear()
    lines = normalize_text(text).split("\n")
    # U-Boot prints the size once, after every variable: only a last such line counts (one
    # inside a value of several lines is part of that value)
    size_at = next((n for n in range(len(lines) - 1, -1, -1) if lines[n].strip()), -1)
    m = _SIZE.match(lines[size_at]) if size_at >= 0 else None
    if m:
        out.size = (int(m.group(1)), int(m.group(2)))
        lines = lines[:size_at]
    last: Optional[str] = None
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not line.strip() or line.startswith("#"):
            finish()
            last = None
            continue
        name, eq, value = line.partition("=")
        if eq and valid_name(name):
            finish()
            last = None
            if fmt == "export":
                value, i = _unescaped(value, lines, i)
                if "\n" in value:
                    out.multiline.add(name)
            if name in out.vars:
                note(f"{name} is given twice: the later value is used")
                out.vars.pop(name)
            if len(out.vars) >= VARS_MAX:
                out.notes.append(f"more than {VARS_MAX} variables: the rest left out")
                break
            out.vars[name] = value
            if not safe_name(name) or has_control(value):
                out.unsafe.add(name)
            elif UNDECODED in value:
                out.unsafe.add(name)
                note(f"{name} holds bytes the mapping's console encoding can't decode: it "
                     "is never written back")
            last = name
        elif last is not None and fmt != "export":
            # a value with a line break goes on here (printenv prints it as it is)
            more.append(line)
            out.multiline.add(last)
        else:
            note(f"left out: {line[:80]!r}")
    finish()
    if left:
        out.notes.append(f"and {left} more notes of this kind")
    return out


def _unescaped(value: str, lines: list[str], i: int) -> tuple[str, int]:
    """`env export -t` escaping undone: \\x is x, a backslash at the end of a line joins
    the next line (a line break in the value)."""
    out = []
    while True:
        j = 0
        while j < len(value):
            c = value[j]
            if c == "\\" and j + 1 < len(value):
                out.append(value[j + 1])
                j += 2
                continue
            if c == "\\" and j + 1 == len(value) and i < len(lines):
                out.append("\n")
                value = lines[i]
                i += 1
                break
            out.append(c)
            j += 1
        else:
            return "".join(out), i


def size_fits(text: str, used: int, encoding: str = "utf-8", exact: bool = True) -> bool:
    """Is U-Boot's printenv `text` as long as its "Environment size" line says (`used`), so
    that no character was lost on the way? U-Boot counts the list as it prints it (the
    escapes included, a byte per line end) and a NUL; versions before the hash table (about
    2010) don't count the NUL (`exact` False: allowed). A character that could not be
    decoded stands for one to four bytes."""
    lines = normalize_text(text).split("\n")
    while lines and not _SIZE.match(lines[-1]):
        lines.pop()
    lines = lines[:-1]
    if lines and lines[-1] == "":   # (the empty line before "Environment size")
        lines.pop()
    lost = sum(line.count(UNDECODED) for line in lines)
    low = sum(len(line.replace(UNDECODED, "?").encode(encoding, "replace")) + 1
              for line in lines)
    return low + (1 if exact else 0) <= used <= low + 3 * lost + 1


def env_bytes(vars: dict[str, str], encoding: str = "utf-8") -> int:
    """How many bytes the variables take in U-Boot's environment ("name=value\\0" each;
    printenv's "Environment size" also counts the escapes it prints: size_fits)."""
    return sum(len(k.encode(encoding, "replace")) + len(v.encode(encoding, "replace")) + 2
               for k, v in vars.items())


def import_text(vars: dict[str, str], encoding: str = "utf-8") -> bytes:
    """The text `env import -t` reads: "name=value\\n" each, a backslash in a value
    written \\\\ (import reads escapes); an empty value deletes the variable."""
    return "".join(f"{k}={v.replace(chr(92), chr(92) * 2)}\n"
                   for k, v in vars.items()).encode(encoding)


def fw_script(sets: dict[str, str], deletes: Iterable[str] = (), equals: bool = False) -> str:
    """The script `fw_setenv -s <file>` reads: "name value" a line each (the value is the
    rest of the line after the first blank), a name alone deletes it. `equals`: for a tool
    whose lines are name=value (libubootenv), an empty value deletes it."""
    if equals:
        return "".join(f"{k}={v}\n" for k, v in {**sets, **dict.fromkeys(deletes, "")}.items())
    return "".join(f"{k} {v}\n" if v != "" else f"{k}\n" for k, v in sets.items()) + \
        "".join(f"{k}\n" for k in deletes)


def crc32(data: bytes) -> int:
    """CRC-32 as U-Boot's `crc32` command prints it (zlib's)."""
    return zlib.crc32(data) & 0xFFFFFFFF


def _cksum_table() -> list[int]:
    table = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ 0x04C11DB7) if c & 0x80000000 else (c << 1)
        table.append(c & 0xFFFFFFFF)
    return table


_CKSUM = _cksum_table()


def posix_cksum(data: bytes) -> int:
    """The CRC POSIX `cksum` prints (BusyBox's too): the file, then its length."""
    crc = 0
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CKSUM[(crc >> 24) ^ b]
    n = len(data)
    while n:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CKSUM[(crc >> 24) ^ (n & 0xFF)]
        n >>= 8
    return (~crc) & 0xFFFFFFFF


def diff(a: dict[str, str], b: dict[str, str], names: Optional[Iterable[str]] = None,
         ignore: Iterable[str] = ()) -> list[dict[str, Any]]:
    """What differs from `a` (the board, the older) to `b` (what is wanted, the newer):
    {"name", "change": added | removed | changed, "a", "b"} in b's order, then a's;
    `names`: only these; `ignore`: names (fnmatch patterns) left out. An empty value in
    `b` deletes the variable: one `a` doesn't have either is no difference."""
    skip = list(ignore)
    keys = list(b) + [k for k in a if k not in b]
    if names is not None:
        wanted = set(names)
        keys = [k for k in keys if k in wanted]
    out: list[dict[str, Any]] = []
    for k in keys:
        if skip and matches(k, skip):
            continue
        if k in a and k in b:
            if a[k] != b[k]:
                out.append({"name": k, "change": "changed", "a": a[k], "b": b[k]})
        elif k in b:
            if b[k] != "":
                out.append({"name": k, "change": "added", "a": None, "b": b[k]})
        else:
            out.append({"name": k, "change": "removed", "a": a[k], "b": None})
    return out


def matches(name: str, patterns: Iterable[str]) -> bool:
    """Does `name` match one of the patterns (fnmatch: eth*addr; case-sensitive)?"""
    from fnmatch import fnmatchcase
    return any(fnmatchcase(name, p) for p in patterns)
