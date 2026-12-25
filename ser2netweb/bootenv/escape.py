"""A value on a `setenv` line, for the parser the board's U-Boot uses, and the quoting
rules of a custom profile.

U-Boot has two command parsers (the probe tells them apart, device.py):
  hush    (CONFIG_HUSH_PARSER, most boards): a single-quoted word keeps $, ; and blanks,
          so `setenv name '<value>'` sets <value> — but U-Boot's hush still reads a
          backslash inside single quotes (`'a\\b'` sets "ab", `'x\\;y'` sets "x;y"), and a
          single quote can't be written inside one: a value with a backslash or a single
          quote needs method A (env import).
  simple  (the old parser): single quotes keep ; and $ from being read, but they are
          removed before the line is split at blanks, so runs of blanks, tabs and
          leading or trailing blanks are lost, a backslash escapes the next character
          (the closing quote too), and a line has at most CONFIG_SYS_MAXARGS (16) words.
A parser the probe could not tell is handled as simple: its rules are the stricter ones,
and a line written for them works with hush too.

A custom profile's quoting (`quote`) is for the command line its templates drive:
  single     'value' (POSIX shells, U-Boot): no single quote or backslash in a value;
  double     "value" with \\ " $ and ` backslash-escaped (POSIX shells); a value with !
             is refused (an interactive bash expands it inside double quotes);
  backslash  every blank, quote and shell character backslash-escaped;
  none       letters, digits, blanks and _ . : / + @ % , = - only, and no word of it
             starts with "-" (each word is an argument of its own).
In every mode a value never starts with "-" (the template's command would read it as an
option, as fw_setenv's getopt does — it takes options anywhere among its arguments) and
never holds a control character.

    line = setenv_line("bootargs", "console=ttyS0 root=/dev/mmcblk0p2", "hush")
    # "setenv bootargs 'console=ttyS0 root=/dev/mmcblk0p2'"
    setenv_line("x", "it's", "hush")   # raises Unescapable("a single quote ...")

A line longer than the console's line buffer (CONFIG_SYS_CBSIZE, `line_max`) is refused
too: U-Boot stops taking characters at its end (the echo check would catch it).
"""
from __future__ import annotations

import re

from . import envtext

PARSERS = ("hush", "simple", "unknown")
QUOTES = ("none", "single", "double", "backslash")
LINE_MAX_DEFAULT = 256      # CONFIG_SYS_CBSIZE of older boards (newer ones: 1024 or more)
MAX_ARGS_DEFAULT = 16       # CONFIG_SYS_MAXARGS
# what the "none" quoting of a custom profile passes as it is (anything else is refused:
# a device's command line might read it)
_PLAIN_VALUE = re.compile(r"[A-Za-z0-9_.:/+@%,=\- ]*")


class Unescapable(ValueError):
    """The value (or name) can't be written on a setenv line for this parser (why)."""


def _quoted_single(value: str) -> str:
    if "'" in value:
        raise Unescapable("it holds a single quote, which a setenv line can't carry: "
                          "method A (env import) writes it")
    if "\\" in value:
        raise Unescapable("it holds a backslash, which U-Boot's parsers read even inside "
                          "single quotes: method A (env import) writes it")
    return f"'{value}'"


def setenv_line(name: str, value: str, parser: str, *, force: bool = False,
                line_max: int = LINE_MAX_DEFAULT, max_args: int = MAX_ARGS_DEFAULT,
                command: str = "setenv", encoding: str = "utf-8") -> str:
    """The command that sets `name` to `value` (an empty value deletes it) for `parser`
    (PARSERS). Raises Unescapable."""
    if not envtext.safe_name(name):
        raise Unescapable("the name holds characters a command line would read (only "
                          "letters, digits and _ . # : / + @ % , - are written, and not a "
                          "- or # first)")
    # (the name quoted too, for both parsers: never a word U-Boot could read otherwise)
    head = f"{command} -f '{name}'" if force else f"{command} '{name}'"
    if envtext.has_control(value):
        raise Unescapable("the value holds a control character (a line break, Ctrl-C, Esc, "
                          "...), which is never sent to a board")
    if value == "":
        line = head
    elif parser == "hush":
        line = f"{head} {_quoted_single(value)}"
    else:
        if "\t" in value or value != value.strip(" ") or "  " in value:
            raise Unescapable("it has tabs, leading or trailing blanks or blanks in a row, "
                              "which the simple parser loses: method A writes it")
        words = len(value.split(" "))
        if words + len(head.split()) > max_args:
            raise Unescapable(f"it has {words} words; the simple parser takes at most "
                              f"{max_args} on a line (CONFIG_SYS_MAXARGS): method A "
                              "writes it")
        line = f"{head} {_quoted_single(value)}"
    size = len(line.encode(encoding, "replace"))
    if size > line_max - 1:
        raise Unescapable(f"the line is {size} characters, more than the console takes "
                          f"({line_max - 1}; the profile's line limit): method A writes it")
    return line


def custom_value(value: str, quote: str) -> str:
    """A value for a custom profile's set template (QUOTES, module docstring): as it is,
    in single quotes, in double quotes (\\ " $ ` escaped, no !) or with blanks, quotes
    and shell characters backslash-escaped. Raises Unescapable."""
    if envtext.has_control(value, tab=False):
        raise Unescapable("the value holds a control character, which is never sent to a "
                          "board")
    if value.startswith("-"):
        raise Unescapable("it starts with “-”, which the template's command would read as "
                          "an option")
    if quote == "single":
        return _quoted_single(value)
    if quote == "double":
        if "!" in value:
            raise Unescapable("it holds “!”, which a shell expands inside double quotes: "
                              "the profile's single quoting writes it")
        return '"' + re.sub(r'([\\"$`])', r"\\\1", value) + '"'
    if quote == "backslash":
        return re.sub(r"([\\\s'\"$;&|<>()`{}#*?~!\[\]^])", r"\\\1", value)
    if not _PLAIN_VALUE.fullmatch(value):
        raise Unescapable("the profile passes values unquoted, so only letters, digits, "
                          "blanks and _ . : / + @ % , = - are written")
    if re.search(r"\s-", value):
        raise Unescapable("the profile passes values unquoted, and a word of it starts with "
                          "“-”, which the template's command would read as an option")
    return value
