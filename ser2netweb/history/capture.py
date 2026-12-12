"""The capture points' side of the traffic history: what the serial and network lines
record, and the helpers other features call to record into a line's history.

Every call here only queues (HistoryStore's API): from the event loop or any thread,
never blocking. A line without a store (history off, the line gone, not opened yet) takes
the calls and does nothing.

For other features (content alerts, command sequences, jobs ...):

  record_event(state, key, what, user="", sid=0, **details)
        a LINE_EVENT in the line `key` ("m-<mapping id>" | "c-<bus id>"): `what` happened,
        by `user` (an account, "api-token:<name>", "ali (via A)" for a cluster call;
        "" for ser2netweb itself), in session `sid` when a session did it, with JSON
        `details`. mapping_event(state, mapping_id, ...) / bus_event(state, bus_id, ...)
        take the id instead of the key.
  Session(line_of(state, key), kind, peer, user, role, **attrs)
        a party that talks on the line for a while (the web console, a REST call that
        sends, a sequence): .to_device(data) records what it sent (and counts it),
        .received(n) counts what it got, .event(what, **details) a LINE_EVENT in its name,
        .close(reason) closes it with its counters. Session kinds: raw, telnet, rfc2217,
        tls, connect-out, udp, console, web, api, modbus-tcp, mqtt, sparkplug, cluster,
        job.
  peer_user(actor)
        the history's name of a cluster peer's acting user: the audit log's
        "cluster-peer:A/ali" reads "ali (via A)".

What `what` names (serial and network lines): port-open, port-close, port-error,
serial-setting (an RFC 2217 client, sid = its session), serial-settings-restored, break,
kick, refused, write-refused, live-change, start, stop, restart, save-default, revert,
capture-start, capture-end, replay-start, replay-client, replay-end. The engine writes
history-limit, history-off, history-on, history-cleared itself.

For the engine: NULL_LINE (what a runner records into when it has no line), RepeatGate (at
most one record per key and interval: refusals a scan or a poller in a loop causes), and
MappingLines (the supervisor's way to a mapping's line, opened before its runner starts).
"""
from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Optional

READY_S = 5.0   # how long a runner's start waits for its line's store to open


class NullLine:
    """A line that records nothing (a runner built without a history, a test)."""

    __slots__ = ()
    key = ""
    recording = False

    def open_session(self, *_a: Any, **_kw: Any) -> int:
        return 0

    def _nothing(self, *_a: Any, **_kw: Any) -> None:
        return None

    close_session = to_device = from_device = pair = event = lost = set_settings = _nothing
    can_rx = can_tx = _nothing


NULL_LINE = NullLine()


def line_of(state: Any, key: str) -> Any:
    """The Line handle of `key` in the AppState's history (NULL_LINE without one)."""
    history = getattr(state, "history", None)
    return history.line(key) if history is not None else NULL_LINE


def record_event(state: Any, key: str, what: str, user: str = "", sid: int = 0,
                 **details: Any) -> None:
    """A LINE_EVENT in the history of the line `key` (see the module docstring)."""
    line_of(state, key).event(what, user, sid, **details)


def mapping_event(state: Any, mapping_id: str, what: str, user: str = "", sid: int = 0,
                  **details: Any) -> None:
    """record_event() of the mapping with this id."""
    record_event(state, f"m-{mapping_id}", what, user, sid, **details)


def bus_event(state: Any, bus_id: str, what: str, user: str = "", sid: int = 0,
              **details: Any) -> None:
    """record_event() of the CAN bus with this id."""
    record_event(state, f"c-{bus_id}", what, user, sid, **details)


_PEER_ACTOR = re.compile(r"cluster-peer:([^/]*)/(.+)", re.S)


def peer_user(actor: str) -> str:
    """The history's user of a cluster peer's call: "cluster-peer:NODE/USER" (the audit
    log's, web/routes/cluster._peer_actor) as "USER (via NODE)"; anything else as it is."""
    m = _PEER_ACTOR.fullmatch(actor or "")
    return f"{m.group(2)} (via {m.group(1) or '?'})" if m else (actor or "")


class Session:
    """A party talking on a line for a while (see the module docstring). Counters:
    bytes_in what it sent towards the device, bytes_out what it got from it."""

    __slots__ = ("line", "sid", "bytes_in", "bytes_out", "closed")

    def __init__(self, line: Any, kind: str, peer: str = "", user: str = "",
                 role: str = "", **attrs: Any) -> None:
        self.line = line
        self.sid = line.open_session(kind, peer, user, role, **attrs)
        self.bytes_in = 0
        self.bytes_out = 0
        self.closed = False

    def to_device(self, data: bytes, **meta: Any) -> None:
        """What the session sent to the device (once the device has it)."""
        self.bytes_in += len(data)
        self.line.to_device(self.sid, data, **meta)

    def received(self, n: int) -> None:
        self.bytes_out += n

    def event(self, what: str, user: str = "", **details: Any) -> None:
        self.line.event(what, user, self.sid, **details)

    def close(self, reason: str = "") -> None:
        if not self.closed:
            self.closed = True
            self.line.close_session(self.sid, reason, bytes_in=self.bytes_in,
                                    bytes_out=self.bytes_out)


class RepeatGate:
    """At most one record per key and `every_s` seconds: __call__(key) is None to hold
    this one back, else how many were held back since the last one let through (0..). At
    most `keys` keys are kept (past that, the oldest is forgotten)."""

    def __init__(self, every_s: float = 60.0, keys: int = 256) -> None:
        self._every = every_s
        self._max = keys
        self._seen: dict[Any, list] = {}   # key -> [time let through, held back since]

    def __call__(self, key: Any) -> Optional[int]:
        now = time.monotonic()
        entry = self._seen.get(key)
        if entry is not None and now - entry[0] < self._every:
            entry[1] += 1
            return None
        held = entry[1] if entry is not None else 0
        if entry is None and len(self._seen) >= self._max:
            self._seen.pop(next(iter(self._seen)))
        self._seen[key] = [now, 0]
        return held


class MappingLines:
    """The supervisor's view of the mappings' lines (engine/supervisor.py): line(mapping
    id) is the runner's Line handle (HistoryManager.line: the same for the life of the
    AppState, so it survives a runner being replaced), and ready(mapping id) opens the
    line's store before the runner starts (it is otherwise opened within SYNC_S, and what
    the start records would be lost)."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager

    def line(self, mapping_id: str) -> Any:
        return self.manager.line(f"m-{mapping_id}")

    async def ready(self, mapping_id: str) -> None:
        key = f"m-{mapping_id}"
        if self.manager.store(key) is not None:
            return
        # (shielded: a store half opened must not be left behind by a timeout)
        try:
            await asyncio.wait_for(asyncio.shield(self.manager.ensure(key)), READY_S)
        except Exception:  # (slow disk, history off: the runner starts all the same)
            pass


__all__ = ["NULL_LINE", "MappingLines", "NullLine", "RepeatGate", "Session", "bus_event",
           "line_of", "mapping_event", "peer_user", "record_event"]
