"""Patterns on a serial port's output lines: DTR, RTS and the break condition, switched and
held for a time, e.g. a board's reset (MappingOptions.line_actions, the REST API's
/mappings/{id}/lines, a sequence's "line" step; engine/bridge.py plays them).

A pattern is text, the same everywhere it is written:

    dtr off, rts on, 100 ms, dtr on, rts off, 50 ms, dtr off

What stands before a time is switched together, then held that long. "on" is the line
asserted (pyserial's True), which is the low level at the pin of a TTL adapter. At most
STEPS_MAX steps and TOTAL_MAX_MS in all; a break has to be switched off again.

    steps = parse(text)       # ValueError with the reason, in the UI's language
    text = to_text(steps)     # the same pattern in its usual form
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .i18n import _

STEPS_MAX = 32
TOTAL_MAX_MS = 10_000
TEXT_MAX = 1000         # characters of a pattern
ACTIONS_MAX = 16        # named patterns of a mapping
NAME_MAX = 64
PULSE_MS = 100          # a pulse whose length is not given

_SWITCH = re.compile(r"(dtr|rts|break)\s*[= ]\s*(on|off|1|0)", re.IGNORECASE)
_HOLD = re.compile(r"([0-9]{1,6})\s*ms", re.IGNORECASE)

# (name, pattern) for the mapping form: known circuits. ESP32: the two transistors of
# Espressif's development boards (RTS -> EN, DTR -> IO0); Arduino: DTR (RTS on some) through
# a capacitor; STM32: a TTL adapter with DTR -> NRST and RTS -> BOOT0
PRESETS: tuple[tuple[str, str], ...] = (
    ("ESP32 reset", "dtr off, rts on, 100 ms, rts off"),
    ("ESP32 bootloader", "dtr off, rts on, 100 ms, dtr on, rts off, 50 ms, dtr off"),
    ("Arduino reset", "dtr off, rts off, 250 ms, dtr on, rts on"),
    ("STM32 BOOT0", "dtr on, rts off, 100 ms, dtr off, 500 ms, rts on"),
)


@dataclass(frozen=True)
class LineStep:
    """Lines switched together (None: left as it is), then held for `ms`."""
    dtr: Optional[bool] = None
    rts: Optional[bool] = None
    brk: Optional[bool] = None
    ms: int = 0


@dataclass(frozen=True)
class Pulse:
    """One line's other state for `ms`, then as it was (resolved when it is its turn)."""
    line: str
    ms: int = PULSE_MS

    def steps(self, now: Optional[bool]) -> list[LineStep]:
        """Its steps, for the line standing at `now` (None: not known, taken for off)."""
        on = not now
        return [LineStep(**{self.line: on}, ms=self.ms), LineStep(**{self.line: not on})]


def parse(text: object) -> list[LineStep]:
    """The steps of a pattern. Raises ValueError (why, in the UI's language)."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError(_("it is empty: write what to switch and how long, such as "
                           "dtr off, rts on, 100 ms, rts off"))
    if len(text) > TEXT_MAX:
        raise ValueError(_("it is longer than {0} characters").format(TEXT_MAX))
    steps: list[LineStep] = []
    now: dict[str, bool] = {}
    ms = 0
    parts = [p.strip() for p in text.strip().removesuffix(",").split(",")]
    for part in [*parts, None]:   # (None: the end)
        if part is None:
            if now or ms:
                steps.append(LineStep(now.get("dtr"), now.get("rts"), now.get("break"), ms))
            break
        switch, hold = _SWITCH.fullmatch(part), _HOLD.fullmatch(part)
        if not switch and not hold:
            raise ValueError(_("{0} is not dtr, rts or break with on or off, nor a time "
                               "such as 100 ms").format(repr(part[:40])))
        if hold:
            ms += int(hold.group(1))
            continue
        if ms:   # (a time ends what was switched before it)
            steps.append(LineStep(now.get("dtr"), now.get("rts"), now.get("break"), ms))
            now, ms = {}, 0
        if switch:
            name = switch.group(1).lower()
            if name in now:
                raise ValueError(_("{0} is switched twice without a time between").format(
                    name.upper()))
            now[name] = switch.group(2).lower() in ("on", "1")
    if len(steps) > STEPS_MAX:
        raise ValueError(_("it has more than {0} steps").format(STEPS_MAX))
    if sum(s.ms for s in steps) > TOTAL_MAX_MS:
        raise ValueError(_("it takes longer than {0} seconds").format(TOTAL_MAX_MS // 1000))
    if all(s.dtr is None and s.rts is None and s.brk is None for s in steps):
        raise ValueError(_("it switches no line"))
    if final(steps).brk:
        raise ValueError(_("it leaves the break condition on: end it with break off"))
    return steps


def to_text(steps: list[LineStep]) -> str:
    out = []
    for s in steps:
        out += [f"{name} {'on' if value else 'off'}" for name, value in (
            ("dtr", s.dtr), ("rts", s.rts), ("break", s.brk)) if value is not None]
        if s.ms:
            out.append(f"{s.ms} ms")
    return ", ".join(out)


def final(steps: list[LineStep]) -> LineStep:
    """How the lines stand after the pattern."""
    def last(name: str) -> Optional[bool]:
        return next((v for s in reversed(steps) if (v := getattr(s, name)) is not None), None)
    return LineStep(last("dtr"), last("rts"), last("brk"))
