"""A saved command or sequence as text for a person who decides whether it runs (routes/device.py
SavedRun, 3.14.0), or who looks it up: its values, then each step with what goes out, what is
waited for and how long.

One step is one line, whatever is in it: a text stands in double quotes as JSON writes it ("a\\n"),
so no value a token gives can look like another step or another line ending."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Optional

from ..config import line_action
from .model import (BREAK_KEY, KEYS, Command, Pattern, Sequence, Step, hex_bytes, placeholders,
                    substitute)

if TYPE_CHECKING:
    from ..config import MappingOptions

PATTERN_SHOWN = 60       # characters of each error pattern
ERRORS_SHOWN = 6         # of them, in the text for who decides
CUT_LEAST = 500          # characters of steps there must be room for, for a text to be cut
MORE_LEN = 80            # ... besides what says how much more there is
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def quoted(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)


def _regex(text: str) -> str:
    return "/" + _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text) + "/"


def _ending(eol: str) -> str:
    return "" if eol == "none" else f" {eol.upper()}"


def _send(step: Step, seq: Sequence, text: str, options: Optional[MappingOptions]) -> str:
    if step.key == BREAK_KEY:
        ms = step.ms or (options.break_ms if options is not None else 0)
        return "send a serial BREAK" + (f" of {ms} ms" if ms else "")
    if step.key:
        return f"send the key {step.key} (hex {KEYS[step.key].hex()})"
    if step.hex:
        try:
            text = hex_bytes(text).hex(" ")
        except ValueError:   # (a {name} in it: as it is written)
            text = quoted(text)
        return f"send hex {text}"
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out = "send " + " ".join(quoted(line) + _ending(step.eol or seq.eol) for line in lines)
    echo = seq.echo if step.echo is None else step.echo
    return out + (f", its echo is checked (up to {seq.echo_timeout_s:g} s)" if echo else "")


def _step(step: Step, seq: Sequence, values: Optional[dict[str, str]],
          options: Optional[MappingOptions]) -> str:
    def filled(text: str, regex: bool = False) -> str:
        if values is None:
            return text
        return substitute(text, values, quote=re.escape if regex else None,
                          missing=lambda name: "{" + name + "}")
    if step.type == "send":
        return _send(step, seq, filled(step.hex or step.text), options)
    if step.type in ("wait", "verify"):
        limit = step.timeout_s if step.timeout_s is not None else seq.timeout_s
        what = _regex(filled(step.regex, True)) if step.regex else quoted(filled(step.text))
        return f"wait up to {limit:g} s for {what}" if step.type == "wait" else \
            f"check that the answer has {what} (up to {limit:g} s)"
    if step.type == "line":
        if not step.action:
            return f"switch DTR / RTS: {quoted(step.set)}"
        named = line_action(options, step.action) if options is not None else None
        return f"switch DTR / RTS as {quoted(step.action)}" + (
            f": {quoted(named.steps)}" if named is not None else "")
    return f"pause {step.seconds:g} s"


def _error(p: Pattern) -> str:
    text = _regex(p.regex) if p.regex else quoted(p.text)
    return text if len(text) <= PATTERN_SHOWN else text[:PATTERN_SHOWN] + "…"


def steps_of(what: Command | Sequence, values: Optional[dict[str, str]] = None,
             options: Optional[MappingOptions] = None) -> list[str]:
    """Each step in a line, with its values filled in (None: as it is written). `options`: of the
    mapping it runs on (its line actions, how long its BREAK is)."""
    seq = what.as_sequence() if isinstance(what, Command) else what
    return [f"{n}. {_step(s, seq, values, options)}" for n, s in enumerate(seq.steps, 1)]


def limits_of(what: Command | Sequence) -> list[str]:
    """What holds for all of its steps, in lines."""
    if isinstance(what, Command):
        return []
    slow = [f"{ms:g} ms after each {unit}" for ms, unit in (
        (what.char_delay_ms, "character"), (what.line_delay_ms, "line")) if ms]
    out = ["pauses: " + ", ".join(slow)] if slow else []
    if what.errors:
        more = len(what.errors) - ERRORS_SHOWN
        out.append("stops when the device prints "
                   + " or ".join(map(_error, what.errors[:ERRORS_SHOWN]))
                   + (f" (or one of {more} more)" if more > 0 else ""))
    return out


def params_of(what: Command | Sequence) -> list[str]:
    """The parameters it asks for, in lines (those that a step uses, or not)."""
    if isinstance(what, Command):
        return []
    used = {name for s in what.steps for name in placeholders(" ".join((s.text, s.hex, s.regex)))}
    return [p.name + (f" = {quoted(p.default)} unless given" if p.default else " must be given")
            + ("" if p.name in used else " (no step uses it)") for p in what.params]


def cut(head: list[str], steps: list[str], limit: int) -> str:
    """`head` and the steps as one text of at most `limit` characters: the first steps and how
    many more there are, when they are too long. What stands in `head` is never cut: a text that
    has no room for the steps comes back whole, and too long."""
    whole = "\n".join([*head, *steps])
    room = limit - sum(len(line) + 1 for line in head) - MORE_LEN
    if len(whole) <= limit or room < CUT_LEAST:
        return whole
    shown: list[str] = []
    for step in steps:
        if len(step) + 1 > room:
            break
        shown.append(step)
        room -= len(step) + 1
    left = len(steps) - len(shown)
    if not shown:   # (the first alone is too long: how it begins)
        rest = len(steps[0]) - room
        shown, left = [f"{steps[0][:room]}… ({rest} more characters)"], left - 1
    if left:
        shown.append(f"… and {left} more step{'' if left == 1 else 's'}")
    return "\n".join([*head, *shown])
