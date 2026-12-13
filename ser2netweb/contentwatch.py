"""Notifications on traffic content: each enabled mapping's content rules
(MappingOptions.content_rules; what a rule matches: ser2netweb/contentrules.py) are run on
its traffic. A match is handed to the recorders (add_recorder: the traffic history), each
match with its own time and excerpt, at most HISTORY_MAX per rule per HISTORY_WINDOW_S
(the rest counted in the next one's `suppressed`); and, at most once per the rule's
min_interval_s, written to the mapping's log (and all.log) and sent as the notification
content_match (notify.Notifier.emit, when that event is ticked; the matches in between are
counted in more_matches).

The traffic is read the way the console's hex view reads it: a monitor on the mapping's
runner (runner.add_traffic_monitor; read only), attached in the event loop and attached
again, every CHECK_S, to a runner that replaced the one it watched or let go of it (a
restart, a stop, a live change of the mapping). Nothing of the serial engine changes: the
monitor's feed_traffic() only queues (at most TAP_BYTES per mapping; more is dropped,
counted and logged, and the rules start afresh after such a gap). This module's thread
takes what came at most every TICK_S, decodes it per read, cuts it into segments
(contentrules.Lines: complete lines, a line that stopped growing, the stable part of a long
one), runs the text and hex rules over a batch with str / bytes count and find (C code,
not a Python loop per line) and yields the GIL between mappings; it hands each mapping's
direction of segments, as one batch, to the process that runs the regular expressions
(contentworker.RegexWorker), where a search that takes long can't hold up anything else.
A regex search of a line (or window) that takes longer than contentrules.LIMIT_S is a
strike for its rule (logged); STRIKES of them within STRIKE_WINDOW_S switch it off: it is
written disabled, with the reason (ContentRule.disabled_reason), in the live configuration
and in its default (config.json), and that is logged, recorded and sent as the
notification content_rule_off. The rules are read from the live configuration
(state.config) every CHECK_S, so a change applies at once, a live one too; one that can't
be used (stored by hand, see config.content_rule_problem) is skipped with a line in the
mapping's log.

The Notifier's own repeat interval doesn't apply to content_match (the rule's interval
does); the content events have a budget of their own (notify.CONTENT_PER_MINUTE) and a
queue of their own, so they never hold up or use up the device and link events'."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime
import math
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, NamedTuple, Optional, Union

from . import contentrules, contentworker
from .config import ContentRule, MappingConfig, console_encoding, content_rule_problem
from .config import node_name as configured_name
from .contentrules import FROM_DEVICE, SAMPLES, TO_DEVICE, Found, HexMatcher, Lines, Segment

EVENT = "content_match"
EVENT_OFF = "content_rule_off"
CHECK_S = 1.0               # the rules read again, the monitors attached again
TICK_S = 0.1                # the thread takes what came at most this often
TAP_BYTES = 1024 * 1024     # what may wait for the thread per mapping
GAP_LOG_S = 60.0            # "bytes not looked at" at most once a minute per mapping
HISTORY_MAX = 10            # matches of a rule the recorders get per HISTORY_WINDOW_S at most
HISTORY_WINDOW_S = 10.0
STOP_WAIT_S = 2.0           # stop(): the thread, and the switch-offs being written, at most
_GAP = -1                   # a tap's item where bytes were left out (no match across it)


class ContentMatch(NamedTuple):
    """A match: what the recorders get for each one (`suppressed`: matches of the rule they
    did not get since the last one), and what a notification reports (`more_matches`:
    matches since the last notification that it doesn't show)."""
    mapping_id: str
    mapping: str            # the mapping's name
    kind: str               # the mapping's kind (net, serialbridge)
    rule_index: int         # its place in options.content_rules (0-based)
    rule: str               # the rule's name, or else its pattern (contentrules.label)
    match: str              # text | regex | hex
    pattern: str
    direction: str          # from_device | to_device
    time_ns: int            # when the traffic it was found in came (time.time_ns() of the read)
    excerpt: str            # printable text around the match, or hex bytes for a hex rule
    excerpt_format: str     # text | hex
    more_matches: int       # (notification) matches since the last one it doesn't show
    node: str               # this node's name (Settings -> Admin interface), else ""
    suppressed: int = 0     # (recorders) matches of the rule not recorded since the last

    def when(self) -> str:
        """time_ns as local time with milliseconds and the UTC offset (RFC 3339:
        2026-12-12T19:52:07.123+03:00)."""
        at = datetime.datetime.fromtimestamp(self.time_ns // 1_000_000 / 1000,
                                             datetime.timezone.utc).astimezone()
        return at.isoformat(timespec="milliseconds")

    def payload(self, excerpt: bool = True) -> dict[str, Any]:
        """What the generic JSON webhook gets besides its usual fields (`excerpt` false:
        without the excerpt, for notifications that leave out personal data)."""
        out = {"mapping_id": self.mapping_id, "rule": self.rule,
               "rule_index": self.rule_index, "match": self.match, "pattern": self.pattern,
               "direction": self.direction, "matched_at": self.when(),
               "excerpt": self.excerpt, "excerpt_format": self.excerpt_format,
               "more_matches": self.more_matches}
        if not excerpt:
            del out["excerpt"], out["excerpt_format"]
        return out

    def where(self) -> str:
        """The direction in words (English, as the notifications' details)."""
        if self.kind == "serialbridge":
            return "what port A sent" if self.direction == "from_device" else "what port B sent"
        return ("what the device sent" if self.direction == "from_device"
                else "what was sent to the device")

    def detail(self, excerpt: bool = True) -> str:
        """The notification's text (English, as the other events' details; `excerpt` false:
        without the excerpt)."""
        lt = time.localtime(self.time_ns / 1e9)
        when = time.strftime("%Y-%m-%d %H:%M:%S", lt) + f".{self.time_ns // 1_000_000 % 1000:03d}"
        text = f"rule {self.rule!r} ({self.match}) matched {self.where()} at {when}"
        text += f":\n{self.excerpt}" if excerpt else " (the excerpt is left out: personal data)"
        if self.more_matches:
            text += (f"\n({self.more_matches} more match{'' if self.more_matches == 1 else 'es'}"
                     " since the last notification)")
        return text


class ContentRuleOff(NamedTuple):
    """A rule switched off because its searches took too long (the recorders get it)."""
    mapping_id: str
    mapping: str
    rule_index: int
    rule: str
    match: str
    pattern: str
    direction: str          # the rule's: from_device | to_device | both
    time_ns: int
    reason: str
    node: str


Record = Union[ContentMatch, ContentRuleOff]
Recorder = Callable[[Record], None]


class _Tap:
    """The traffic monitor of one mapping (the runner calls feed_traffic and close in the
    event loop)."""

    def __init__(self, ready: threading.Event) -> None:
        self._ready = ready
        self._lock = threading.Lock()
        self._items: list[tuple[int, int, bytes]] = []
        self._bytes = 0
        self.dropped = 0            # bytes left out since the start (TAP_BYTES)
        self.runner: Any = None
        self.attached = False

    def feed_traffic(self, direction: int, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            if self._bytes + len(data) > TAP_BYTES:
                self.dropped += len(data)
                self._gap()
                return
            self._items.append((time.time_ns(), direction, bytes(data)))
            self._bytes += len(data)
        if not self._ready.is_set():
            self._ready.set()

    def _gap(self) -> None:
        """What comes next doesn't follow on from what came before (its lock held)."""
        if not self._items or self._items[-1][1] != _GAP:
            self._items.append((0, _GAP, b""))

    def close(self) -> None:
        """The runner stopped (and let go of its monitors): look for it again."""
        self.attached = False

    def take(self) -> tuple[list[tuple[int, int, bytes]], int]:
        """What came since the last take (time ns, direction, bytes), and how many bytes
        were left out since the start."""
        with self._lock:
            items, self._items, self._bytes = self._items, [], 0
            return items, self.dropped

    def attach(self, runner: Any) -> None:
        """Watch `runner` (None: the mapping has none)."""
        if runner is self.runner and self.attached:
            return
        self.detach()
        self.runner = runner
        if runner is not None:
            with self._lock:   # (a runner started afresh: its traffic starts afresh)
                self._gap()
            runner.add_traffic_monitor(self)
            self.attached = True

    def detach(self) -> None:
        runner, self.runner = self.runner, None
        if runner is not None and self.attached:
            with contextlib.suppress(Exception):
                runner.discard_traffic_monitor(self)
        self.attached = False


class _Rule:
    """A usable rule of a watched mapping: its rate limits, its strikes, and (hex) its
    matcher per direction."""

    def __init__(self, index: int, rule: ContentRule) -> None:
        self.index = index
        self.rule = rule
        self.kind = rule.match
        self.sides = contentrules.SIDES.get(rule.direction, ())
        self.hex = ({d: HexMatcher(contentrules.parse_hex(rule.pattern)) for d in self.sides}
                    if self.kind == "hex" else {})
        self.label = contentrules.label(rule.name, rule.pattern)
        self.key = (rule.match, rule.pattern, rule.direction)
        self.last = -math.inf       # the last notification (the clock)
        self.held = 0               # matches since then, not notified
        self.history_since = -math.inf   # the recorders' window (the clock) ...
        self.history_count = 0           # ... the matches recorded in it ...
        self.suppressed = 0              # ... and those not recorded since the last one
        self.strikes: collections.deque[float] = collections.deque()
        self.off = ""               # why it was switched off while running

    def carry(self, was: _Rule) -> None:
        """What the same rule (index and key) of an older build keeps."""
        self.last, self.held = was.last, was.held
        self.history_since, self.history_count = was.history_since, was.history_count
        self.suppressed, self.strikes, self.hex = was.suppressed, was.strikes, was.hex


class _Watched:
    """A mapping with usable rules: its monitor, its rules, its decoders and lines per
    direction."""

    def __init__(self, mapping: MappingConfig, rules: list[_Rule], sig: tuple,
                 ready: threading.Event) -> None:
        self.id = mapping.id
        self.name = mapping.name
        self.kind = mapping.kind
        self.sig = sig
        self.rules = rules
        self.encoding = console_encoding(mapping.options)
        self.text = any(r.kind != "hex" for r in rules)   # (decoded text needed)
        self.tap = _Tap(ready)
        self.lines = {d: Lines() for d in (FROM_DEVICE, TO_DEVICE)}
        self.decoders = {d: contentrules.decoder(self.encoding) for d in (FROM_DEVICE, TO_DEVICE)}
        self.dropped = 0            # the tap's dropped count the rules last saw
        self.gap_logged = -math.inf

    def reset(self) -> None:
        """The traffic is not continuous (a gap, another runner): start afresh."""
        for lines in self.lines.values():
            lines.reset()
        for r in self.rules:
            for matcher in r.hex.values():
                matcher.reset()
        self.decoders = {d: contentrules.decoder(self.encoding) for d in (FROM_DEVICE, TO_DEVICE)}

    @property
    def pending(self) -> bool:
        return any(lines.pending for lines in self.lines.values())


class ContentWatch:
    """See the module docstring. start() / stop() in the event loop (AppState.start_engine /
    stop_engine); check() runs every CHECK_S."""

    def __init__(self, state: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self.state = state
        self.clock = clock
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._watched: dict[str, _Watched] = {}
        self._view: tuple[_Watched, ...] = ()   # what the thread runs (replaced, never changed)
        self._ready = threading.Event()
        self._quit = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._thread_done = asyncio.Event()     # set (in the event loop) as the thread ends
        self._task: Optional[asyncio.Task] = None
        self._recorders: list[Recorder] = []
        self.reported = 0
        # the regular expressions' process (the thread's alone; started when a batch needs it)
        self.worker = contentworker.RegexWorker(lambda msg: self._call(self.state.log, msg))
        self._offs: set[asyncio.Task] = set()   # switch-offs being written

    # ------------------------------------------------------------------ the hook
    def add_recorder(self, fn: Recorder) -> Callable[[], None]:
        """Have fn(record) called, in the event loop, with each ContentMatch (every match of a
        rule, its own time and excerpt; at most HISTORY_MAX per rule per HISTORY_WINDOW_S,
        the next one counting those left out in `suppressed`) and each ContentRuleOff (a
        rule switched off). It must not block; what it raises is logged. The traffic
        history records a line's matches with it. Returns a function that takes it off."""
        self._recorders.append(fn)

        def remove() -> None:
            with contextlib.suppress(ValueError):
                self._recorders.remove(fn)
        return remove

    # ------------------------------------------------------------------ life
    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._quit.clear()
        try:
            self.check()
        except Exception as e:  # (never a reason for the start to fail: _checks tries again)
            self.state.log(f"content rules: {e!r}")
        self._task = asyncio.create_task(self._checks(), name="content-watch")

    async def stop(self) -> None:
        """Stop at once: the thread stops after the rule it is at, a regex search under way
        ends with its process (killed), the switch-offs being written get STOP_WAIT_S."""
        self._quit.set()
        self._ready.set()
        self.worker.abort()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for w in self._watched.values():
            w.tap.detach()
        self._watched.clear()
        self._view = ()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():   # (it ends the worker's process)
            # (its end is awaited here, not joined in the default executor, which the
            # requests use)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._thread_done.wait(), STOP_WAIT_S)
        if self._offs:
            await asyncio.wait(list(self._offs), timeout=STOP_WAIT_S)

    async def _checks(self) -> None:
        while True:
            await asyncio.sleep(CHECK_S)
            try:
                self.check()
            except Exception as e:  # never let it die
                self.state.log(f"content rules: {e!r}")

    def check(self) -> None:
        """Bring the watched mappings in line with the live configuration: the enabled
        mappings that have usable enabled rules, each monitor on its mapping's runner."""
        seen: set[str] = set()
        supervisor = self.state.supervisor
        for m in list(self.state.config.mappings):
            rules = [(i, r) for i, r in enumerate(m.options.content_rules)
                     if isinstance(r, ContentRule) and r.enabled is True]
            if not m.enabled or not rules:
                continue
            sig = (console_encoding(m.options), tuple(
                (i, r.name, r.match, r.pattern, r.direction, r.min_interval_s) for i, r in rules))
            w = self._watched.get(m.id)
            if w is None or w.sig != sig:
                w = self._build(m, rules, sig, w)
                self._watched[m.id] = w
            w.name = m.name
            seen.add(m.id)
            w.tap.attach(supervisor.get_runner(m.id))
        for mid in [mid for mid in self._watched if mid not in seen]:
            self._watched.pop(mid).tap.detach()
        self._view = tuple(self._watched.values())
        if self._view and (self._thread is None or not self._thread.is_alive()):
            self._quit.clear()
            self.worker.resume()
            self._thread_done = asyncio.Event()
            self._thread = threading.Thread(target=self._run, args=(self._thread_done,),
                                            name="content-rules", daemon=True)
            self._thread.start()

    def _build(self, m: MappingConfig, rules: list[tuple[int, ContentRule]], sig: tuple,
               old: Optional[_Watched]) -> _Watched:
        """The watched mapping for its rules now. A rule that did not change (the same place
        and key) keeps its rate limits, strikes and matcher; the lines, decoders and the
        monitor stay (what it queued is not lost)."""
        before = {(r.index, r.key): r for r in old.rules} if old is not None else {}
        usable: list[_Rule] = []
        log = self._logger(m.id, m.name)
        for i, rule in rules:
            if len(usable) >= contentrules.RULES_MAX:
                log(f"content rule {i + 1} and later are not used: a mapping has at most "
                    f"{contentrules.RULES_MAX}")
                break
            problem = content_rule_problem(rule)
            if problem:
                log(f"content rule {i + 1} ({contentrules.label(rule.name, str(rule.pattern))})"
                    f" is not used: {problem}")
                continue
            r = _Rule(i, rule)
            if (was := before.get((i, r.key))) is not None:
                r.carry(was)
            usable.append(r)
        w = _Watched(m, usable, sig, self._ready)
        if old is not None:
            w.tap, w.dropped, w.gap_logged = old.tap, old.dropped, old.gap_logged
            if old.encoding == w.encoding:
                w.lines, w.decoders = old.lines, old.decoders
        return w

    def _logger(self, mapping_id: str, name: str) -> Callable[[str], None]:
        maker = getattr(self.state, "make_mapping_logger", None)
        if maker is None:
            return lambda msg: self.state.log(f"[{name}] {msg}")
        return maker(SimpleNamespace(id=mapping_id, name=name))

    # ------------------------------------------------------------------ the thread
    def _run(self, done: asyncio.Event) -> None:
        try:
            while not self._quit.is_set():
                # (a line waiting to be searched once it stops growing: look again soon)
                self._ready.wait(2 * TICK_S if any(w.pending for w in self._view) else 1.0)
                if self._quit.is_set():
                    break
                self._ready.clear()
                view = self._view
                for w in view:
                    if self._quit.is_set():
                        break
                    try:
                        self._scan(w)
                    except Exception as e:  # (a bug must not end the thread)
                        self._call(self.state.log, f"content rules of {w.name!r}: {e!r}")
                    time.sleep(0)   # (the GIL to the event loop between mappings)
                if self.worker.running and not any(r.kind == "regex" for w in view
                                                   for r in w.rules):
                    self.worker.stop()   # (no regular expression to run any more)
                self._quit.wait(TICK_S)
        finally:
            self.worker.stop()
            self._call(done.set)

    def _scan(self, w: _Watched) -> None:
        items, dropped = w.tap.take()
        if dropped != w.dropped:
            lost, w.dropped = dropped - w.dropped, dropped
            now = self.clock()
            if now - w.gap_logged >= GAP_LOG_S:
                w.gap_logged = now
                self._call(self._log, w.id, w.name,
                           f"content rules: {lost} byte(s) of traffic were not looked at "
                           "(the rules could not keep up)")
        # each direction's reads in one batch, up to a gap, after which the rules start
        # afresh
        chunks: dict[int, list[tuple[bytes, int]]] = {FROM_DEVICE: [], TO_DEVICE: []}

        def flush() -> None:
            for side, parts in chunks.items():
                if parts:
                    self._batch(w, side, parts)
                    parts.clear()
        for ts, direction, data in items:
            if direction == _GAP:
                flush()
                w.reset()
            elif direction in chunks:
                chunks[direction].append((data, ts))
        flush()
        for side, lines in w.lines.items():   # (a line that stopped growing: a prompt)
            seg = lines.idle()
            if seg is not None and not self._quit.is_set():
                self._match(w, side, [seg], [])

    def _batch(self, w: _Watched, direction: int, chunks: list[tuple[bytes, int]]) -> None:
        segs: list[Segment] = []
        if w.text:
            decode = w.decoders[direction].decode
            segs = w.lines[direction].feed([(contentrules.normalize(decode(data)), ts)
                                            for data, ts in chunks])
        self._match(w, direction, segs, chunks)

    def _match(self, w: _Watched, direction: int, segs: list[Segment],
               chunks: list[tuple[bytes, int]]) -> None:
        regex: list[_Rule] = []
        for r in w.rules:
            if r.off or direction not in r.sides:
                continue
            if r.kind == "regex":
                regex.append(r)
                continue
            if r.kind == "hex":
                found = r.hex[direction].feed(chunks, SAMPLES) if chunks else Found(0, [])
            else:
                found = contentrules.find_text(segs, r.rule.pattern, SAMPLES) if segs \
                    else Found(0, [])
            if found.total:
                self._found(w, r, direction, found)
        if not regex or not segs or self._quit.is_set():
            return
        results = self.worker.run(segs, [contentworker.Rule(str(r.index), r.rule.pattern)
                                         for r in regex])
        skipped = set(self.worker.skipped)
        for r, res in zip(regex, results, strict=True):
            if res.found.total:
                self._found(w, r, direction, res.found)
            if res.strike:
                self._strike(w, r, res.strike)
            elif res.key in skipped:
                self._call(self._log, w.id, w.name,
                           f"content rule {r.index + 1} ({r.label}): the process for regular "
                           "expressions gave no answer twice (the machine may be busy); this "
                           "traffic was not searched for it")

    def _found(self, w: _Watched, r: _Rule, direction: int, found: Found) -> None:
        now = self.clock()
        where = contentrules.DIRECTION_NAMES[direction]
        fmt = "hex" if r.kind == "hex" else "text"

        def match(ts: int, excerpt: str, more: int, suppressed: int = 0) -> ContentMatch:
            return ContentMatch(w.id, w.name, w.kind, r.index, r.label, r.rule.match,
                                r.rule.pattern, where, ts, excerpt, fmt, more, self._node(),
                                suppressed)
        # the recorders: every match, at most HISTORY_MAX per rule per HISTORY_WINDOW_S
        if self._recorders:
            if now - r.history_since >= HISTORY_WINDOW_S:
                r.history_since, r.history_count = now, 0
            for ts, excerpt in found.samples:
                if r.history_count < HISTORY_MAX:
                    r.history_count += 1
                    self._call(self._record, match(ts, excerpt, 0, r.suppressed))
                    r.suppressed = 0
                else:
                    r.suppressed += 1
            r.suppressed += found.total - len(found.samples)
        # the notification: at most once per the rule's interval
        if now - r.last < r.rule.min_interval_s:
            r.held += found.total
            return
        more, r.held, r.last = r.held + found.total - 1, 0, now
        ts, excerpt = found.samples[0] if found.samples else (time.time_ns(), "")
        self._call(self.report, match(ts, excerpt, more))

    def _strike(self, w: _Watched, r: _Rule, reason: str) -> None:
        """A search of the rule took too long: a strike; STRIKES within STRIKE_WINDOW_S
        switch it off."""
        now = self.clock()
        r.strikes.append(now)
        while r.strikes and now - r.strikes[0] > contentrules.STRIKE_WINDOW_S:
            r.strikes.popleft()
        if len(r.strikes) >= contentrules.STRIKES:
            r.off = reason
            self._call(self.switched_off, w.id, w.name, r.index, r.key, r.label, reason)
            return
        self._call(self._log, w.id, w.name,
                   f"content rule {r.index + 1} ({r.label}): {reason} ({len(r.strikes)} of "
                   f"{contentrules.STRIKES} within {contentrules.STRIKE_WINDOW_S / 60:g} "
                   "minutes switch it off; the line was not searched for it)")

    def _node(self) -> str:
        try:
            return configured_name(self.state.config.admin_ui)
        except Exception:
            return ""

    def _call(self, fn: Callable[..., Any], *args: Any) -> None:
        loop = self.loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(fn, *args)
        except RuntimeError:   # the loop is closed: the application is ending
            pass

    # ------------------------------------------------------------------ in the event loop
    def _log(self, mapping_id: str, name: str, text: str) -> None:
        self._logger(mapping_id, name)(text)

    def _record(self, record: Record) -> None:
        for fn in list(self._recorders):
            try:
                fn(record)
            except Exception as e:
                self.state.log(f"content rules: a recorder failed: {e!r}")

    def switched_off(self, mapping_id: str, name: str, index: int,
                     key: tuple[str, str, str], label: str, why: str) -> None:
        """A rule whose searches took too long (STRIKES of them): logged, recorded, sent as
        content_rule_off, and written disabled with the reason (_write_off)."""
        match, pattern, direction = key
        text = (f"content rule {index + 1} ({label}) was switched off: {why} "
                f"({contentrules.STRIKES} times within "
                f"{contentrules.STRIKE_WINDOW_S / 60:g} minutes); it stays off until it is "
                "switched on again in the mapping's form")
        self._log(mapping_id, name, text)
        self._record(ContentRuleOff(mapping_id, name, index, label, match, pattern, direction,
                                    time.time_ns(), why, self._node()))
        notifier = getattr(self.state, "notifier", None)
        if notifier is not None:
            notifier.emit(EVENT_OFF, f"content-off:{mapping_id}:{index}", name,
                          f"rule {label!r} ({match}): {why} ({contentrules.STRIKES} times "
                          f"within {contentrules.STRIKE_WINDOW_S / 60:g} minutes). It stays "
                          "off until it is switched on again in the mapping's form.",
                          extra={"mapping_id": mapping_id, "rule": label, "rule_index": index,
                                 "match": match, "pattern": pattern, "direction": direction,
                                 "reason": why}, repeat_s=0)
        task = asyncio.ensure_future(self._write_off(mapping_id, index, key, why))
        self._offs.add(task)
        task.add_done_callback(self._offs.discard)

    async def _write_off(self, mapping_id: str, index: int, key: tuple[str, str, str],
                         why: str) -> None:
        """The rule disabled, with when and why, in the live configuration and in the
        mapping's default when that has the same rule (config.json: it stays off after a
        restart). A rule changed meanwhile is left alone. The watched rules are then built
        again at once: switched on again later, even before the next check, the rule runs
        afresh (no strikes, nothing held)."""
        reason = (time.strftime("%Y-%m-%d %H:%M ") + why)[:contentrules.REASON_MAX]

        def off(m: Optional[MappingConfig]) -> None:
            if m is None:
                return
            rules = m.options.content_rules
            same = [r for r in rules if (r.match, r.pattern, r.direction) == key
                    and r.enabled is True]
            at = [r for r in same if index < len(rules) and r is rules[index]]
            for r in at or same[:1]:
                r.enabled, r.disabled_reason = False, reason
        edit = getattr(self.state, "edit_config", None)
        try:
            if edit is None:   # (a test's stand-in: the live configuration only)
                off(self.state.config.get_mapping(mapping_id))
            else:
                async with edit(backup=False):
                    off(self.state.config.get_mapping(mapping_id))
                    layer = getattr(self.state, "saved", None)
                    off(layer.get_mapping(mapping_id) if layer is not None else None)
        except Exception as e:  # (config.json can't be written: it is off until a restart)
            off(self.state.config.get_mapping(mapping_id))
            self.state.log(f"content rules: rule {index + 1} could not be written as "
                           f"switched off: {e}; it is off until ser2netweb restarts")
        if self.loop is not None and not self._quit.is_set():
            try:
                self.check()
            except Exception as e:  # (the next check tries again)
                self.state.log(f"content rules: {e!r}")

    def report(self, match: ContentMatch) -> None:
        """A match to notify (at most once per the rule's interval): logged and sent as
        content_match."""
        self.reported += 1
        more = f" ({match.more_matches} more since the last report)" if match.more_matches else ""
        self._log(match.mapping_id, match.mapping,
                  f"content rule {match.rule!r} matched {match.where()}: {match.excerpt}{more}")
        notifier = getattr(self.state, "notifier", None)
        if notifier is not None:
            # with "leave out personal data" the excerpt (traffic) stays here: the rule, the
            # direction, the time and the mapping only
            settings = getattr(self.state.config, "notifications", None)
            shown = getattr(settings, "mask_personal_data", False) is not True
            notifier.emit(EVENT, f"content:{match.mapping_id}:{match.rule_index}",
                          match.mapping, match.detail(shown), extra=match.payload(shown),
                          repeat_s=0)
