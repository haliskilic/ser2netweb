"""Notifications on traffic content: each enabled mapping's content rules
(MappingOptions.content_rules; what a rule matches: ser2netweb/contentrules.py) are run on
its traffic, and a match is written to the mapping's log (and all.log), sent as the
notification content_match (notify.Notifier.emit, when that event is ticked) and handed to
the recorders (add_recorder: the traffic history records it there).

The traffic is read the way the console's hex view reads it: a monitor on the mapping's
runner (runner.add_traffic_monitor; read only), attached in the event loop and attached
again, every CHECK_S, to a runner that replaced the one it watched or let go of it (a
restart, a stop, a live change of the mapping). Nothing of the serial engine changes: the
monitor's feed_traffic() only queues (at most TAP_BYTES per mapping; more is dropped,
counted and logged, and the rules start afresh after such a gap), and the rules run off
the event loop: this module's thread takes what came at most every TICK_S (a line that
grows read by read is searched at most that often) and runs the text and hex rules
(linear: str.find / bytes.find); it hands each mapping's direction of traffic, as one
batch, to the process that runs the regular expressions (contentworker.RegexWorker),
where a search that takes longer than contentrules.LIMIT_S can't hold up anything else.
Such a rule is switched off: it is written disabled, with the reason
(ContentRule.disabled_reason), in the live configuration and in its default (config.json),
and that is logged and sent as the notification content_rule_off. The rules are read from
the live configuration (state.config) every CHECK_S, so a change applies at once, a live
one too; one that can't be used (stored by hand, see config.content_rule_problem) is
skipped with a line in the mapping's log.

A rule reports at most once per its min_interval_s: the matches in between are counted
and the next report says how many there were (more_matches). The Notifier's own repeat
interval doesn't apply to content_match (the rule's interval does), its limit of
notify.MAX_PER_MINUTE messages a minute does."""
from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import math
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable, NamedTuple, Optional

from . import contentrules, contentworker
from .config import ContentRule, MappingConfig, console_encoding, content_rule_problem
from .config import node_name as configured_name
from .contentrules import FROM_DEVICE, TO_DEVICE

EVENT = "content_match"
EVENT_OFF = "content_rule_off"
CHECK_S = 1.0               # the rules read again, the monitors attached again
TICK_S = 0.1                # the thread takes what came at most this often
TAP_BYTES = 1024 * 1024     # what may wait for the thread per mapping
GAP_LOG_S = 60.0            # "bytes not looked at" at most once a minute per mapping
_GAP = -1                   # a tap's item where bytes were left out (no match across it)


class ContentMatch(NamedTuple):
    """A reported match (the log line, the notification and the recorders get it)."""
    mapping_id: str
    mapping: str            # the mapping's name
    kind: str               # the mapping's kind (net, serialbridge)
    rule_index: int         # its place in options.content_rules (0-based)
    rule: str               # the rule's name, or else its pattern (contentrules.label)
    match: str              # text | regex | hex
    pattern: str
    direction: str          # from_device | to_device
    time_ns: int            # when the traffic it was found in came (time.time_ns())
    excerpt: str            # printable text around the match, or hex bytes for a hex rule
    excerpt_format: str     # text | hex
    more_matches: int       # matches of the rule since the last report that this one omits
    node: str               # this node's name (Settings -> Admin interface), else ""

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


Recorder = Callable[[ContentMatch], None]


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
    """A usable rule of a watched mapping, with its matcher (text, hex: in this process; a
    regular expression: in contentworker's, under `wkey`) and its rate limit."""

    def __init__(self, mapping_id: str, index: int, rule: ContentRule) -> None:
        self.index = index
        self.rule = rule
        self.text = rule.match != "hex"
        self.regex = rule.match == "regex"
        self.matcher = (None if self.regex else
                        contentrules.matcher(rule.match, rule.pattern, rule.direction))
        self.sides = contentrules.SIDES.get(rule.direction, ())
        self.wkey = json.dumps([mapping_id, index, rule.pattern, rule.direction])
        self.label = contentrules.label(rule.name, rule.pattern)
        self.key = (rule.match, rule.pattern, rule.direction)
        self.last = -math.inf       # when it was last reported (the clock)
        self.held = 0               # matches since then, not reported
        self.off = ""               # why it was switched off while running


class _Watched:
    """A mapping with usable rules: its monitor, its rules, its decoders."""

    def __init__(self, mapping: MappingConfig, rules: list[_Rule], sig: tuple,
                 ready: threading.Event) -> None:
        self.id = mapping.id
        self.name = mapping.name
        self.kind = mapping.kind
        self.sig = sig
        self.rules = rules
        self.encoding = console_encoding(mapping.options)
        self.tap = _Tap(ready)
        self.decoders = {d: contentrules.decoder(self.encoding) for d in (FROM_DEVICE, TO_DEVICE)}
        self.dropped = 0            # the tap's dropped count the rules last saw
        self.gap_logged = -math.inf
        self.regex_reset = False    # the worker's lines of its rules start afresh

    def reset(self) -> None:
        """The traffic is not continuous (a gap, another runner): start afresh."""
        for r in self.rules:
            if r.matcher is not None:
                r.matcher.reset()
        self.regex_reset = True
        self.decoders = {d: contentrules.decoder(self.encoding) for d in (FROM_DEVICE, TO_DEVICE)}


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
        """Have fn(match) called with each reported ContentMatch, in the event loop, after
        its log line and with its notification queued (it must not block; what it raises
        is logged). The traffic history records the matches of a line with it. Returns a
        function that takes it off again."""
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
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._quit.set()
        self._ready.set()
        for w in self._watched.values():
            w.tap.detach()
        self._watched.clear()
        self._view = ()
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():   # (it ends the worker's process)
            # (its end is awaited here, not joined in the default executor, which the
            # requests use)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._thread_done.wait(),
                                       contentworker.KILL_S + 3 * contentworker.STOP_S)
        if self._offs:
            await asyncio.wait(list(self._offs), timeout=5.0)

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
            self._thread_done = asyncio.Event()
            self._thread = threading.Thread(target=self._run, args=(self._thread_done,),
                                            name="content-rules", daemon=True)
            self._thread.start()

    def _build(self, m: MappingConfig, rules: list[tuple[int, ContentRule]], sig: tuple,
               old: Optional[_Watched]) -> _Watched:
        """The watched mapping for its rules now; a rule that did not change keeps its
        rate limit and its line, and the monitor stays on its runner."""
        before = {r.key: r for r in old.rules} if old is not None else {}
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
            r = _Rule(m.id, i, rule)
            if (was := before.get(r.key)) is not None:
                r.last, r.held = was.last, was.held
                r.matcher = was.matcher if was.matcher is not None else r.matcher
            usable.append(r)
        w = _Watched(m, usable, sig, self._ready)
        if old is not None:   # (the same monitor: what it queued is not lost)
            w.tap = old.tap
            w.dropped = old.dropped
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
                self._ready.wait(1.0)
                if self._quit.is_set():
                    break
                self._ready.clear()
                view = self._view
                for w in view:
                    try:
                        self._scan(w)
                    except Exception as e:  # (a bug must not end the thread)
                        self._call(self.state.log, f"content rules of {w.name!r}: {e!r}")
                if self.worker.running and not any(r.regex for w in view for r in w.rules):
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
        if not items or not w.rules:
            return
        # each direction's bytes in one feed (a line that grew read by read is searched
        # once), up to a gap, after which the rules start afresh
        chunks: dict[int, list[bytes]] = {FROM_DEVICE: [], TO_DEVICE: []}
        last: dict[int, int] = {}

        def flush() -> None:
            for side, parts in chunks.items():
                if parts:
                    self._feed(w, side, b"".join(parts), last[side])
                    parts.clear()
        for ts, direction, data in items:
            if direction == _GAP:
                flush()
                w.reset()
            elif direction in chunks:
                chunks[direction].append(data)
                last[direction] = ts
        flush()

    def _feed(self, w: _Watched, direction: int, raw: bytes, ts: int) -> None:
        text = w.decoders[direction].decode(raw) if any(r.text for r in w.rules) else ""
        regex: list[_Rule] = []
        for r in w.rules:
            if r.off or direction not in r.sides:
                continue
            if r.regex or r.matcher is None:
                regex.append(r)
                continue
            hit = r.matcher.feed(direction, text if r.text else raw)
            if hit is not None:
                self._hit(w, r, direction, hit, ts)
        if not regex or not text:
            return
        results = self.worker.run(direction, text, [
            contentworker.Rule(r.wkey, r.rule.pattern, r.rule.direction) for r in regex],
            reset=w.regex_reset)
        w.regex_reset = False
        for r, res in zip(regex, results, strict=True):
            if res.off and not r.off:
                r.off = res.off
                self._call(self.switched_off, w.id, w.name, r.index, r.key, r.label, res.off)
            if res.hit is not None:
                self._hit(w, r, direction, res.hit, ts)

    def _hit(self, w: _Watched, r: _Rule, direction: int, hit: contentrules.Hit,
             ts: int) -> None:
        now = self.clock()
        if now - r.last < r.rule.min_interval_s:
            r.held += hit.matches
            return
        more, r.held, r.last = r.held + hit.matches - 1, 0, now
        match = ContentMatch(
            w.id, w.name, w.kind, r.index, r.label, r.rule.match, r.rule.pattern,
            contentrules.DIRECTION_NAMES[direction], ts, hit.excerpt,
            "hex" if r.rule.match == "hex" else "text", more, self._node())
        self._call(self.report, match)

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

    def switched_off(self, mapping_id: str, name: str, index: int,
                     key: tuple[str, str, str], label: str, why: str) -> None:
        """A rule the worker switched off (its search took too long): logged, sent as
        content_rule_off, and written disabled with the reason (_write_off)."""
        match, pattern, direction = key
        text = (f"content rule {index + 1} ({label}) was switched off: {why}; it stays off "
                "until it is switched on again in the mapping's form")
        self._log(mapping_id, name, text)
        notifier = getattr(self.state, "notifier", None)
        if notifier is not None:
            notifier.emit(EVENT_OFF, f"content-off:{mapping_id}:{index}", name,
                          f"rule {label!r} ({match}): {why}. It stays off until it is "
                          "switched on again in the mapping's form.",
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
        restart). A rule changed meanwhile is left alone."""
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
                return
            async with edit(backup=False):
                off(self.state.config.get_mapping(mapping_id))
                layer = getattr(self.state, "saved", None)
                off(layer.get_mapping(mapping_id) if layer is not None else None)
        except Exception as e:  # (config.json can't be written: it is off until a restart)
            self.state.log(f"content rules: rule {index + 1} could not be written as "
                           f"switched off: {e}")

    def report(self, match: ContentMatch) -> None:
        """A match: logged, notified (content_match), recorded."""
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
        for fn in list(self._recorders):
            try:
                fn(match)
            except Exception as e:
                self.state.log(f"content rules: a recorder failed: {e!r}")
