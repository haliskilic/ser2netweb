"""An exclusive-writer hold on a mapping's serial port (MappingRunner.hold_writers).

While a command sequence, a file transfer or a program (ser2netweb/sequences/) runs on a
mapping, it alone writes to the device. The other writers keep receiving what the device
sends, and what they send for it meanwhile is counted here by who sent it, for the job's
result:
  - bytes from TCP / UDP clients, web consoles and the poll string: discarded;
  - an MQTT write (<base_topic>/tx): refused with "error: ..." on .../tx/result;
  - a serial BREAK (telnet IAC BRK, the console's button, an RFC 2217 SET-CONTROL) and
    an RFC 2217 request that changes the line settings (baud rate, data size, parity,
    stop bits, flow control, DTR / RTS, a purge): not applied, answered as on a
    read-only mapping (with the setting as it is);
  - what a client's leaving puts back on the line (an RFC 2217 client's settings with
    rfc2217_restore_on_disconnect, a BREAK it left on) and the mapping's own close string
    (the last client left) and open string (the port was reopened): deferred until the
    hold ends (MappingRunner.unless_held: in the order they came, once the job's last
    bytes have left the port), so the job keeps the line as it began with it.
The hold's owner writes through MappingRunner.serial_write(..., hold=hold) and
send_break(..., hold=hold). ser2netweb/sequences/hold.py is the public way to take one.
"""
from __future__ import annotations

import time
from typing import Any

# the sources kept apart at most (the rest count under "others")
SOURCES_MAX = 64
# the sessions whose first refusal is noted in the traffic history, at most (first_time)
NOTED_MAX = 256
# what is counted besides bytes: serial BREAKs, line-setting requests, refused messages
COUNTS = ("breaks", "settings", "messages")


class WriterHold:
    """Who holds the port (`label`, for the log and the other writers' refusals; `job`:
    the id of the job, when one does) and what the others sent meanwhile, by source."""

    __slots__ = ("label", "job", "since", "discarded", "counts", "total", "written", "noted",
                 "quiet")

    def __init__(self, label: str, job: str = "", quiet: bool = False) -> None:
        self.label = label
        self.quiet = quiet      # (a hold of moments, many a minute: logged only when it
        #                          discarded something)
        self.job = job
        self.since = time.time()
        self.discarded: dict[str, int] = {}              # source -> bytes
        self.counts: dict[str, dict[str, int]] = {}      # source -> {breaks|settings|messages: n}
        self.total = 0                                   # bytes in all
        self.written = 0                                 # bytes the owner wrote
        self.noted: set = set()                          # (first_time)

    def _key(self, table: dict, source: str) -> str:
        source = source or "other"
        if source not in table and len(table) >= SOURCES_MAX:
            return "others"
        return source

    def discard(self, source: str, n: int) -> None:
        """`n` bytes from `source` (a client's address, "web console <user>", "MQTT", ...)
        were not written."""
        if n <= 0:
            return
        key = self._key(self.discarded, source)
        self.discarded[key] = self.discarded.get(key, 0) + n
        self.total += n

    def refuse(self, source: str, what: str) -> None:
        """One request of `source` was refused: `what` is one of COUNTS."""
        key = self._key(self.counts, source)
        row = self.counts.setdefault(key, {})
        row[what] = row.get(what, 0) + 1

    def refuse_break(self, source: str) -> None:
        self.refuse(source, "breaks")

    def first_time(self, key: object) -> bool:
        """Is this the first refusal of `key` (a traffic history session and what was
        refused) during the hold? Each is written to the line's history once, as a
        write-refused event; the totals by source go with the hold's end (report)."""
        if key in self.noted or len(self.noted) >= NOTED_MAX:
            return False
        self.noted.add(key)
        return True

    def report(self) -> dict:
        """What was discarded or refused, for a job's result: {"bytes": n, "sources":
        [{"source", "bytes", "breaks", "settings", "messages"}] (most bytes first)}."""
        rows: list[dict[str, Any]] = []
        for s in set(self.discarded) | set(self.counts):
            row: dict[str, Any] = {"source": s, "bytes": self.discarded.get(s, 0)}
            row.update({k: self.counts.get(s, {}).get(k, 0) for k in COUNTS})
            rows.append(row)
        rows.sort(key=lambda r: (-r["bytes"], -sum(r[k] for k in COUNTS), r["source"]))
        return {"bytes": self.total, "sources": rows}
