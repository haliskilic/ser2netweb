"""The last answers to a Modbus gateway's reads (options.modbus_cache_ms), so that a master that
asks for what was read a moment ago gets it without the line.

Whole good replies of FC1-4 are kept, by unit and function. A request is answered from one kept
reply that covers it, never put together from several: a 32-bit value is not made of two reads.
Kept is what is younger than the age asked for, at most KEPT_PER_RANGE replies per unit and
function; exceptions and missing replies never are. A write drops its unit's.
"""
from __future__ import annotations

import time
from typing import NamedTuple, Optional

from . import modbus

KEPT_PER_RANGE = 64
_BITS = (modbus.READ_COILS, modbus.READ_DISCRETE_INPUTS)


class _Kept(NamedTuple):
    start: int
    many: int
    data: bytes     # the reply's data bytes
    at: float       # time.monotonic() when it came


class AnswerStore:
    def __init__(self, max_age_s: float) -> None:
        self.max_age_s = max_age_s
        self._kept: dict[tuple[int, int], list[_Kept]] = {}     # oldest first

    def keep(self, unit: int, request: bytes, reply: bytes) -> None:
        """``reply``: what ``unit`` just answered to ``request`` (PDUs)."""
        asked = _asked(request)
        if asked is None or not reply or reply[0] != request[0]:
            return
        function, start, count = asked
        size = (count + 7) // 8 if function in _BITS else 2 * count
        data = bytes(reply[2:])
        if len(data) != size or reply[1] != size:
            return
        now = time.monotonic()
        kept = [k for k in self._kept.get((unit, function), ())
                if now - k.at <= self.max_age_s and (k.start, k.many) != (start, count)]
        kept.append(_Kept(start, count, data, now))
        self._kept[unit, function] = kept[-KEPT_PER_RANGE:]

    def answer(self, unit: int, request: bytes) -> Optional[bytes]:
        """The reply to ``request`` from the youngest kept one that covers it, or None."""
        asked = _asked(request)
        if asked is None:
            return None
        function, start, count = asked
        now = time.monotonic()
        for k in reversed(self._kept.get((unit, function), ())):
            if now - k.at > self.max_age_s:
                break       # (the others are older still)
            if k.start <= start and start + count <= k.start + k.many:
                first = start - k.start
                if function in _BITS:
                    bits = int.from_bytes(k.data, "little") >> first & (1 << count) - 1
                    data = bits.to_bytes((count + 7) // 8, "little")
                else:
                    data = k.data[2 * first:2 * (first + count)]
                return bytes([function, len(data)]) + data
        return None

    def drop(self, unit: int) -> None:
        """``unit`` may have changed (unit 0, a broadcast: every unit)."""
        if unit == modbus.BROADCAST:
            self._kept.clear()
            return
        for key in [k for k in self._kept if k[0] == unit]:
            del self._kept[key]


def _asked(request: bytes) -> Optional[tuple[int, int, int]]:
    """(function, first address, how many) of a valid FC1-4 request, else None."""
    if len(request) != 5 or request[0] not in (1, 2, 3, 4):
        return None
    start, count = int.from_bytes(request[1:3], "big"), int.from_bytes(request[3:5], "big")
    most = modbus.MAX_READ_BITS if request[0] in _BITS else modbus.MAX_READ_REGISTERS
    return (request[0], start, count) if 1 <= count <= most else None
