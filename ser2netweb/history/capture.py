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
serial-setting (an RFC 2217 client, sid = its session; a job's DTR / RTS),
serial-settings-restored, break, kick, refused, write-refused (also why "held": discarded
while a job holds the port), live-change (also via "change-history": changes.restore),
start, stop, restart, save-default, revert, capture-start, capture-end, replay-start,
replay-client, replay-end, job-start, job-end, hold-start, hold-end (sequences/port.py,
sequences/jobs.py), content-match, content-rule-off (ContentRecorder). The engine writes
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

from . import records as R

READY_S = 5.0   # how long a runner's start waits for its line's store to open


class NullLine:
    """A line that records nothing (a runner built without a history, a test)."""

    __slots__ = ()
    key = ""
    recording = False
    store = None

    def open_session(self, *_a: Any, **_kw: Any) -> int:
        return 0

    def _nothing(self, *_a: Any, **_kw: Any) -> None:
        return None

    close_session = to_device = from_device = pair = event = lost = set_settings = _nothing
    can_rx = can_tx = _nothing


NULL_LINE = NullLine()

# the traffic records a Recorder hands over (records.py's numbers)
_TO_DEVICE, _FROM_DEVICE, _PAIR = R.TO_DEVICE, R.FROM_DEVICE, R.PAIR


class Recorder:
    """A line's traffic as the capture points on the event loop give it: each chunk is one
    append of (type, wall-clock ns, session, bytes) to a list, nothing more (no lock, no
    copy, no encoding, no wake-up of a writer thread); the list goes to the line's store in
    one hand-over once TICK_S after its first chunk, or as soon as it holds BATCH_BYTES.
    Session opens and closes, line events and gaps hand the traffic collected before them
    over first, so the records keep their order. The time of each chunk is taken when it
    is given, so the batching moves no timestamp.

    What is collected belongs to the store the line had when it was collected (its session
    ids are that store's): it is handed to that store, also when the line has another one by
    then (the history turned off and on), and never to another; while the line has no store
    nothing is collected (its history is not on). The history manager has it handed over
    before it acts on the store (Line.settle: a clear, a new size, history off, a close),
    so those come after the traffic before them.

    Only the event loop's thread collects: a call from another thread (or without a running
    loop) goes to the line at once. Has the Line API (it can stand where a Line does)."""

    TICK_S = 0.25
    BATCH_BYTES = 128 * 1024

    __slots__ = ("line", "_buf", "_size", "_timer", "_loop", "_store")

    def __init__(self, line: Any) -> None:
        self.line = line
        self._buf: list[tuple] = []
        self._size = 0
        self._timer: Optional[asyncio.TimerHandle] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._store: Any = None             # the store what is collected belongs to

    @property
    def key(self) -> str:
        return self.line.key

    @property
    def store(self) -> Any:
        return self.line.store

    @property
    def recording(self) -> bool:
        return self.line.recording

    # ---- traffic (collected)
    def _add(self, rtype: int, sid: int, data: bytes, meta: Optional[dict]) -> None:
        store = self.line.store
        if store is None:   # (no history on the line now: nothing to collect)
            return
        loop = asyncio_running_loop()
        if loop is None:  # (a thread without a loop: at once)
            hand_over(store, [(rtype, time.time_ns(), sid, data, meta)])
            return
        if loop is not self._loop:  # (the first chunk, or a new loop: a test's next run)
            self._buf, self._size, self._timer = [], 0, None
            self._loop = loop
        elif store is not self._store and self._buf:
            self.flush()    # (what was collected for the store before goes to that one)
        self._store = store
        self._buf.append((rtype, time.time_ns(), sid, data, meta))
        self._size += len(data)
        if self._size >= self.BATCH_BYTES:
            self.flush()
        elif self._timer is None:
            self._timer = loop.call_later(self.TICK_S, self.flush)

    def to_device(self, sid: int, data: bytes, **meta: Any) -> None:
        if data:
            self._add(_TO_DEVICE, sid, data, meta or None)

    def from_device(self, data: bytes, sid: int = 0, **meta: Any) -> None:
        if data:
            self._add(_FROM_DEVICE, sid, data, meta or None)

    def pair(self, tag: str, data: bytes) -> None:
        if data:
            self._add(_PAIR, 0, R.pair_payload(tag, data), None)

    def flush(self) -> None:
        """Hand what was collected to the store it belongs to now (on the loop's thread;
        from another one nothing: the loop's tick does it)."""
        if self._loop is None or asyncio_running_loop() is not self._loop:
            return
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        if self._buf:
            buf, self._buf, self._size = self._buf, [], 0
            hand_over(self._store, buf)

    # ---- the rest: at once, after the traffic collected before it
    def open_session(self, kind: str, peer: str = "", user: str = "", role: str = "",
                     **attrs: Any) -> int:
        self.flush()
        return self.line.open_session(kind, peer, user, role, **actor_fields(user), **attrs)

    def close_session(self, sid: int, reason: str = "", **counters: Any) -> None:
        self.flush()
        self.line.close_session(sid, reason, **counters)

    def event(self, what: str, user: str = "", sid: int = 0, **details: Any) -> None:
        self.flush()
        self.line.event(what, user, sid, **actor_fields(user), **details)

    def lost(self, count: int, unit: str = "bytes", why: str = "", sid: int = 0) -> None:
        self.flush()
        self.line.lost(count, unit, why, sid)

    def set_settings(self, settings: dict[str, Any]) -> None:
        self.line.set_settings(settings)

    def can_rx(self, frames: Any) -> None:
        self.flush()
        self.line.can_rx(frames)

    def can_tx(self, sid: int, frame: Any, result: str) -> None:
        self.flush()
        self.line.can_tx(sid, frame, result)


def asyncio_running_loop() -> Optional[asyncio.AbstractEventLoop]:
    """The event loop running in this thread, None when none is."""
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def hand_over(store: Any, records: list[tuple]) -> None:
    """Give a store traffic records collected elsewhere, in order: (type, ts ns, sid,
    payload, meta or None), keeping their times: HistoryStore.data_batch() (one memory
    reservation, one queue item and one wake-up of the writer per batch). A store without
    it (a stand-in) gets them record by record through its public API (each record then
    takes the time of the hand-over)."""
    if store is None or not records:
        return
    batch = getattr(store, "data_batch", None)
    if batch is not None:
        batch(records)
        return
    for rtype, _ts, sid, payload, meta in records:
        if rtype == _TO_DEVICE:
            store.to_device(sid, payload, **(meta or {}))
        elif rtype == _FROM_DEVICE:
            store.from_device(payload, sid, **(meta or {}))
        elif rtype == _PAIR:
            store.pair(R.PAIR_TAGS[payload[0]] if payload[0] < 2 else "A>B", payload[1:])


def line_of(state: Any, key: str) -> Any:
    """The handle to record into the line `key` of the AppState's history: a mapping's
    Recorder (shared with its runner, so the records keep their order), else the Line
    (NULL_LINE without a history)."""
    lines = getattr(getattr(state, "supervisor", None), "history", None)
    if key.startswith("m-") and isinstance(lines, MappingLines):
        return lines.line(key[2:])
    history = getattr(state, "history", None)
    return history.line(key) if history is not None else NULL_LINE


def record_event(state: Any, key: str, what: str, user: str = "", sid: int = 0,
                 **details: Any) -> None:
    """A LINE_EVENT in the history of the line `key` (see the module docstring)."""
    line = line_of(state, key)
    if not isinstance(line, Recorder):   # (a Recorder adds them itself)
        details = {**actor_fields(user), **details}
    line.event(what, user, sid, **details)


class Later:
    """LINE_EVENTs decided inside a change of the configuration, written once the change
    is kept (emit(); not at all when it fails): each line's store is taken when the event
    is added, so a line the change takes away (a deletion) still gets its event."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self.items: list[tuple] = []

    def add(self, key: str, what: str, user: str = "", **details: Any) -> None:
        line = line_of(self.state, key)
        self.items.append((line, getattr(line, "store", None), what, user, details))

    def emit(self) -> None:
        items, self.items = self.items, []
        for line, store, what, user, details in items:
            if store is None or getattr(line, "store", None) is store:
                if not isinstance(line, Recorder):   # (a Recorder adds them itself)
                    details = {**actor_fields(user), **details}
                line.event(what, user, **details)
            else:  # (the line was closed meanwhile: into the store it had)
                flush = getattr(line, "flush", None)
                if flush is not None:
                    flush()
                store.event(what, user, 0, **actor_fields(user), **details)


def mapping_event(state: Any, mapping_id: str, what: str, user: str = "", sid: int = 0,
                  **details: Any) -> None:
    """record_event() of the mapping with this id."""
    record_event(state, f"m-{mapping_id}", what, user, sid, **details)


def bus_event(state: Any, bus_id: str, what: str, user: str = "", sid: int = 0,
              **details: Any) -> None:
    """record_event() of the CAN bus with this id."""
    record_event(state, f"c-{bus_id}", what, user, sid, **details)


class Actor(str):
    """A user as the history records it: the name (the str itself, as it is shown) and how
    it acts, recorded next to it as `auth` (local, ldap, oidc, anonymous, token, cluster)
    and, for a cluster peer's call, `via` (the node). So an account whose name reads like a
    cluster call ("ali (via hub)") is told apart from one by its auth. `assistant` (3.14.0): the
    name of the assistant token that acts, for an AI assistant or a test rig (auth: token, as a
    reader before 3.14.0 knows it)."""

    auth: str
    via: str
    assistant: str

    def __new__(cls, name: str, auth: str = "", via: str = "", assistant: str = "") -> "Actor":
        actor = super().__new__(cls, name)
        actor.auth, actor.via, actor.assistant = auth, via, assistant
        return actor


def actor_fields(user: Any) -> dict[str, str]:
    """The structured fields of a user that is an Actor ({} for a plain name)."""
    if not isinstance(user, Actor) or not user.auth:
        return {}
    return {"auth": user.auth, **({"via": user.via} if user.via else {}),
            **({"assistant": user.assistant} if user.assistant else {})}


_TOKEN_LABEL = re.compile(r"(?:[^()]+ \()?assistant-token:([^()]{1,64})\)?")


def token_actor(user: str) -> str:
    """`user` as an Actor when it is the audit label of an assistant token
    (AssistantToken.audit_label: no account's name reads like one), else as it is: for the CAN
    buses, whose sessions are named by text."""
    if not isinstance(user, Actor) and (m := _TOKEN_LABEL.fullmatch(user or "")):
        return Actor(user, "token", assistant=m.group(1))
    return user


_PEER_ACTOR = re.compile(r"cluster-peer:([^/]*)/(.+)", re.S)


def peer_user(actor: str) -> Actor:
    """The history's user of a cluster peer's call (only for what cluster._peer_actor
    gives): "cluster-peer:NODE/USER" as "USER (via NODE)", auth cluster, via NODE; the
    bare "cluster-peer" (a node that names nobody) as it is."""
    m = _PEER_ACTOR.fullmatch(actor or "")
    if m:
        return Actor(f"{m.group(2)} (via {m.group(1) or '?'})", "cluster", m.group(1) or "?")
    return Actor(actor or "cluster-peer", "cluster")


class Session:
    """A party talking on a line for a while (see the module docstring). Counters:
    bytes_in what it sent towards the device, bytes_out what it got from it.

    Its session id is that of the line's store at hand: opened when the party comes if the
    line has a store then, else (no store yet: the history turned on later, a slow start;
    or the store was replaced since: the history off and on again) with the first record
    it is asked for (`sid`, also for what it only received: a watcher), with its
    attributes and resumed=true. So what a party sends is never recorded as session 0,
    ser2netweb's own. The close of a resumed session has `resumed_at` (wall-clock ns): its
    counters count from the connection's start, its records from then."""

    __slots__ = ("line", "kind", "peer", "user", "role", "attrs", "bytes_in", "bytes_out",
                 "closed", "_sid", "_store", "_tries", "_resumed_at")

    def __init__(self, line: Any, kind: str, peer: str = "", user: str = "",
                 role: str = "", **attrs: Any) -> None:
        self.line = line
        self.kind, self.peer, self.user, self.role, self.attrs = kind, peer, user, role, attrs
        self.bytes_in = 0
        self.bytes_out = 0
        self.closed = False
        self._sid = 0
        self._store: Any = None
        self._tries = 0
        self._resumed_at = 0
        self._open()

    def _open(self) -> None:
        store = getattr(self.line, "store", None)
        self._store = store
        if store is None:
            self._sid = 0
        else:
            extra: dict[str, Any] = {"resumed": True} if self._tries else {}
            self._resumed_at = time.time_ns() if self._tries else 0
            if not isinstance(self.line, Recorder):   # (a Recorder adds them itself)
                extra.update(actor_fields(self.user))
            self._sid = self.line.open_session(self.kind, self.peer, self.user, self.role,
                                               **self.attrs, **extra)
        self._tries += 1

    @property
    def sid(self) -> int:
        """Its id in the line's store now (0 while the line has none)."""
        if not self.closed and getattr(self.line, "store", None) is not self._store:
            self._open()
        return self._sid

    def to_device(self, data: bytes, **meta: Any) -> None:
        """What the session sent to the device (once the device has it)."""
        self.bytes_in += len(data)
        self.line.to_device(self.sid, data, **meta)

    def received(self, n: int) -> None:
        """What the session got (counted; a watcher's session is opened in a store that
        came since, as a sender's is)."""
        self.bytes_out += n
        if not self.closed and getattr(self.line, "store", None) is not self._store:
            self._open()

    def event(self, what: str, user: str = "", **details: Any) -> None:
        self.line.event(what, user, self.sid, **details)

    def close(self, reason: str = "", **counters: Any) -> None:
        """Close it with `counters` (bytes_in, bytes_out, ...; its own when none are
        given), in the store it was opened in, if that is still the line's."""
        if self.closed:
            return
        self.closed = True
        if self._sid and getattr(self.line, "store", None) is self._store:
            given = dict(counters or {"bytes_in": self.bytes_in, "bytes_out": self.bytes_out})
            if self._resumed_at:
                given["resumed_at"] = self._resumed_at
            self.line.close_session(self._sid, reason, **given)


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

    def take_held(self) -> list[tuple[Any, int]]:
        """The keys held back since they were last let through, with how many (most
        first); counted as said."""
        out = [(k, e[1]) for k, e in self._seen.items() if e[1]]
        for k, _n in out:
            self._seen[k][1] = 0
        return sorted(out, key=lambda kn: -kn[1])


class RefusalLimiter:
    """The refusals of one line (connections, datagrams, writes turned away), as LINE_EVENTs:
    at most one a minute per key (address and reason: RepeatGate), and at most PER_MINUTE a
    minute in all. Past that they are only counted, and the next one recorded says how many
    were held back meanwhile and from how many addresses, so senders that are not let in
    (a scan, spoofed datagrams from many addresses) can't fill the line's history.
    __call__(key) is None to hold this one back, else the details to record with it
    (repeated: held back for its key; held / addresses: held back by the line's cap).

    `summary(details)`: called when the minute in which some were held back is over and no
    refusal has said so since (a scan that stopped; one address that stopped retrying):
    what to record then (held, addresses: by the line's cap; repeated: by the per-address
    gate in all, repeats: the REPEATS_SHOWN keys held most, "ip why" -> count; on the event
    loop of the refusals, when they came on one)."""

    PER_MINUTE = 20
    EVERY_S = 60.0
    ADDRESSES_MAX = 4096    # distinct addresses counted while held back
    REPEATS_SHOWN = 10

    def __init__(self, per_minute: Optional[int] = None, every_s: Optional[float] = None,
                 summary: Optional[Any] = None) -> None:
        per_minute = self.PER_MINUTE if per_minute is None else per_minute
        every_s = self.EVERY_S if every_s is None else every_s
        self.gate = RepeatGate(every_s)
        self._limit, self._every = per_minute, every_s
        self._window = -every_s
        self._used = 0
        self._held = 0
        self._addresses: set = set()
        self._summary = summary
        self._timer: Optional[asyncio.TimerHandle] = None

    def __call__(self, key: Any) -> Optional[dict[str, int]]:
        now = time.monotonic()
        if now - self._window >= self._every:
            self._window, self._used = now, 0
        if self._used >= self._limit:
            self._held += 1
            if len(self._addresses) < self.ADDRESSES_MAX:
                self._addresses.add(key[0] if isinstance(key, tuple) else key)
            self._arm(now)
            return None
        repeated = self.gate(key)
        if repeated is None:
            self._arm(now)
            return None
        self._used += 1
        out: dict[str, int] = {"repeated": repeated} if repeated else {}
        if self._held:
            out.update(self._take_held())
        return out

    def _take_held(self) -> dict[str, int]:
        out = {"held": self._held, "addresses": len(self._addresses)}
        self._held = 0
        self._addresses.clear()
        return out

    def _arm(self, now: float) -> None:
        if self._summary is not None and self._timer is None:
            loop = asyncio_running_loop()
            if loop is not None:
                self._timer = loop.call_later(
                    max(0.0, self._window + self._every - now) + 0.01, self._say)

    def _say(self) -> None:
        """The minute is over: what was held back since the last record is recorded."""
        self._timer = None
        if self._summary is None:
            return
        details: dict[str, Any] = self._take_held() if self._held else {}
        repeats = self.gate.take_held()
        if repeats:
            details["repeated"] = sum(n for _k, n in repeats)
            details["repeats"] = {
                " ".join(str(p) for p in k) if isinstance(k, tuple) else str(k): n
                for k, n in repeats[:self.REPEATS_SHOWN]}
        if details:
            try:
                self._summary(details)
            except Exception:  # (a line that is gone: nothing to record into)
                pass

    def cancel(self) -> None:
        """No summary any more (the runner stops)."""
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()


class ContentRecorder:
    """The content rules' matches in the mapping's traffic history (#227): the recorder
    ContentWatch.add_recorder (contentwatch.py) hands every match to, in the event loop,
    at most contentwatch.HISTORY_MAX per rule per HISTORY_WINDOW_S of traffic time.

      content-match     a match, at the time of the traffic it was found in: rule (its
                        name, else its pattern shortened, as the notifications name it),
                        rule_index (its place in the mapping's rules, from 0), match (text |
                        regex | hex), direction (from_device | to_device; on a serial-to-
                        serial bridge from_device is what port A sent). No excerpt: viewers
                        see the line events.
                        why "held back", held: the matches of the rule over that limit in
                        its window (direction: the rule's, also both), or (no rule) the
                        line's over PER_MINUTE
      content-rule-off  a rule switched off, with its reason

    The line's content events: at most PER_MINUTE a minute; past that they are counted and
    one content-match "held back" says how many when the minute is over."""

    PER_MINUTE = 60
    EVERY_S = 60.0

    def __init__(self, state: Any) -> None:
        self.state = state
        # mapping id -> [window start (monotonic), recorded in it, held back, timer]
        self._lines: dict[str, list] = {}

    def __call__(self, rec: Any) -> None:
        details: dict[str, Any] = {"rule": rec.rule, "rule_index": rec.rule_index,
                                   "match": rec.match, "direction": rec.direction}
        if hasattr(rec, "reason"):   # (ContentRuleOff: once per switch-off, never held)
            self._record(rec.mapping_id, "content-rule-off", rec.time_ns,
                         reason=rec.reason, **details)
            return
        held = getattr(rec, "suppressed", None)   # (ContentSuppressed)
        if not self._take(rec.mapping_id, 1 if held is None else held):
            return
        if held is None:
            self._record(rec.mapping_id, "content-match", rec.time_ns, **details)
        else:
            self._record(rec.mapping_id, "content-match", rec.until_ns, why="held back",
                         held=held, **details)

    def _take(self, mapping_id: str, count: int) -> bool:
        """May one more be recorded on the line (else `count` more are held back)?"""
        now = time.monotonic()
        entry = self._lines.get(mapping_id)
        if entry is None or now - entry[0] >= self.EVERY_S:
            if entry is not None:
                if entry[3] is not None:
                    entry[3].cancel()
                self._say(mapping_id, entry)
            entry = self._lines[mapping_id] = [now, 0, 0, None]
            if len(self._lines) > 1:   # (lines whose minute is over: forgotten)
                for k in [k for k, e in self._lines.items()
                          if now - e[0] >= self.EVERY_S and e[3] is None]:
                    self._say(k, self._lines.pop(k))
        if entry[1] < self.PER_MINUTE:
            entry[1] += 1
            return True
        entry[2] += count
        if entry[3] is None:
            loop = asyncio_running_loop()
            if loop is not None:
                entry[3] = loop.call_later(max(0.0, entry[0] + self.EVERY_S - now) + 0.01,
                                           self._said, mapping_id, entry)
        return False

    def _said(self, mapping_id: str, entry: list) -> None:
        entry[3] = None
        self._say(mapping_id, entry)

    def _say(self, mapping_id: str, entry: list) -> None:
        """What the line's cap held back, recorded (once)."""
        held, entry[2] = entry[2], 0
        if held:
            self._record(mapping_id, "content-match", None, why="held back", held=held)

    def _record(self, mapping_id: str, what: str, ts: Optional[int], **details: Any) -> None:
        try:
            record_event(self.state, f"m-{mapping_id}", what, ts=ts, **details)
        except Exception as e:  # (never a reason for the content rules to fail)
            log = getattr(self.state, "log", None)
            if log is not None:
                log(f"history: a content match was not recorded: {e!r}")


class MappingLines:
    """The supervisor's view of the mappings' lines (engine/supervisor.py): line(mapping
    id) is the runner's Line handle (HistoryManager.line: the same for the life of the
    AppState, so it survives a runner being replaced), and ready(mapping id) opens the
    line's store before the runner starts (it is otherwise opened within SYNC_S, and what
    the start records would be lost)."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager
        self._recorders: dict[str, Recorder] = {}

    def line(self, mapping_id: str) -> Recorder:
        """The mapping's Recorder (one per mapping for the life of the AppState: its
        runners, its consoles and the operations on it record through it)."""
        rec = self._recorders.get(mapping_id)
        if rec is None:
            line = self.manager.line(f"m-{mapping_id}")
            rec = self._recorders[mapping_id] = Recorder(line)
            if hasattr(line, "settle"):  # (the manager has it hand over before it acts)
                line.settle = rec.flush
        return rec

    async def ready(self, mapping_id: str) -> None:
        key = f"m-{mapping_id}"
        if self.manager.store(key) is not None:
            return
        # (shielded: a store half opened must not be left behind by a timeout)
        try:
            await asyncio.wait_for(asyncio.shield(self.manager.ensure(key)), READY_S)
        except Exception:  # (slow disk, history off: the runner starts all the same)
            pass


__all__ = ["NULL_LINE", "Actor", "ContentRecorder", "MappingLines", "NullLine", "Recorder", "RefusalLimiter",
           "RepeatGate", "Session", "actor_fields", "bus_event", "hand_over", "line_of",
           "mapping_event", "peer_user", "record_event"]
