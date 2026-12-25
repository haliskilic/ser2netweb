"""What became of the requests on a Modbus gateway's line, per unit (RunnerStatus.bus "units",
/metrics, the Modbus tab of a mapping's History panel).

Fed once per request that was on the line (a read made twice to be sure of its answer counts
once; what was answered without the line, a broadcast and a request cut off by the port going
away do not count). The units are those on the line, after the unit map. One gets a row of its
own once it has answered; the others share one, so a scan over all ids makes one row, not 247.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

# the response times' histogram: the upper bounds of its buckets, in seconds
BUCKETS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 5.0)


@dataclass(eq=False)
class _Row:
    requests: int = 0
    ok: int = 0                 # a good reply
    exceptions: dict[int, int] = field(default_factory=dict)    # its exception replies, by code
    no_reply: int = 0
    damaged: int = 0            # a reply that was cut short, failed its CRC or did not match
    late: int = 0               # replies that came after the response timeout (dropped)
    last_s: Optional[float] = None      # response times: the last, the sum, how many, ...
    sum_s: float = 0.0
    timed: int = 0
    buckets: list[int] = field(default_factory=lambda: [0] * len(BUCKETS))  # ... (not summed up)

    def as_dict(self, unit: Optional[int]) -> dict:
        def ms(s: Optional[float]) -> Optional[float]:
            return None if s is None else round(s * 1000, 1)
        total, summed = 0, []
        for n in self.buckets:
            total += n
            summed.append(total)
        return {"unit": unit, "requests": self.requests, "ok": self.ok,
                "exceptions": {str(code): n for code, n in sorted(self.exceptions.items())},
                "no_reply": self.no_reply, "damaged": self.damaged, "late": self.late,
                "last_ms": ms(self.last_s),
                "mean_ms": ms(self.sum_s / self.timed) if self.timed else None,
                "times": {"count": self.timed, "sum_s": round(self.sum_s, 6),
                          "buckets": summed}}


class BusStats:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.since = time.time()
        self._units: dict[int, _Row] = {}
        self._silent = _Row()       # the units that have never answered

    def count(self, unit: int, reply: Optional[bytes], took_s: Optional[float] = None,
              damaged: bool = False) -> None:
        """A request to ``unit`` is over: its reply (a PDU) after ``took_s``, or None: none
        in time, or (``damaged``) one that could not be used."""
        row = self._units.setdefault(unit, _Row()) if reply is not None else self._row(unit)
        row.requests += 1
        if reply is None:
            if damaged:
                row.damaged += 1
            else:
                row.no_reply += 1
            return
        if reply and reply[0] & 0x80:
            code = reply[1] if len(reply) > 1 else 0
            row.exceptions[code] = row.exceptions.get(code, 0) + 1
        else:
            row.ok += 1
        if took_s is not None:
            took_s = max(0.0, took_s)
            row.last_s = took_s
            row.sum_s += took_s
            row.timed += 1
            for i, bound in enumerate(BUCKETS):
                if took_s <= bound:
                    row.buckets[i] += 1
                    break

    def late(self, unit: int) -> None:
        self._row(unit).late += 1

    def _row(self, unit: int) -> _Row:
        return self._units.get(unit, self._silent)

    def as_list(self) -> list[dict]:
        """A row per unit that has answered, by unit id, then (unit None) the others'."""
        rows = [row.as_dict(unit) for unit, row in sorted(self._units.items())]
        if self._silent.requests or self._silent.late:
            rows.append(self._silent.as_dict(None))
        return rows


def worst_first(rows: list[dict]) -> list[dict]:
    """The rows by how much goes wrong with them: the share of their requests without a good
    reply, then the slowest."""
    def bad(row: dict) -> tuple:
        failed = row["requests"] - row["ok"]
        return (-(failed / row["requests"]) if row["requests"] else 0.0, -row["late"],
                -(row["mean_ms"] or 0.0))
    return sorted(rows, key=bad)
