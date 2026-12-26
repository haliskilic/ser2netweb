"""Notifications on traffic content: each enabled mapping's content rules
(MappingOptions.content_rules; what a rule matches: ser2netweb/contentrules.py) are run on
its traffic. A match is handed to the recorders (add_recorder: the traffic history), each
match with its own time and excerpt, at most HISTORY_MAX per rule per HISTORY_WINDOW_S of
traffic time (a ContentSuppressed record says how many more there were when the window
closes); and, at most once per the rule's min_interval_s, written to the mapping's log (and
all.log) and sent as the notification content_match (notify.Notifier.emit, when that event
is ticked; the matches in between are counted in more_matches).

The content notifications share a budget (NOTIFY_PER_MINUTE for the node), fairly: the
rules that notified within RARE_S share REPEAT_SHARE of the budget, each at most its part
of it (and RULE_PER_MINUTE), and a rule that didn't (a rare alert) may use all of it. A
notification the budget holds back waits (the match is logged at once): the content thread
tries the waiting ones every tick, the rule whose last notification is the oldest first, and
its matches since are counted in it. A rare alert therefore goes out as soon as a minute's budget has room for
it, within a minute (later only when more rare alerts than the budget came in that minute).
One the notifier could not queue waits the same way. The switch-off notice
(content_rule_off) is not part of that budget.

The traffic is read the way the console's hex view reads it: a monitor on the mapping's
runner (runner.add_traffic_monitor; read only), attached in the event loop and attached
again to a runner that replaced the one it watched or let go of it (a restart, a stop, a
live change of the mapping): within REATTACH_TICK_S of the new one's coming when that takes
less than REATTACH_S, so what a board prints as its port opens is searched, else every
CHECK_S. Nothing of the serial engine changes: the
monitor's feed_traffic() only queues (at most TAP_BYTES per mapping; more is dropped,
counted and logged, and the rules start afresh after such a gap, the line in progress
searched first). This module's content thread takes what came at most every TICK_S,
decodes it per read, cuts it into segments (contentrules.Lines: complete lines, a device's
line that got no new traffic for contentrules.IDLE_S, the stable part of a long one), runs
the text and hex rules over a batch with str / bytes count and find (C code, not a Python
loop per line) and yields the GIL between mappings. The regular expressions run in a
process of their own (contentworker.RegexWorker), fed by a regex thread of their own from
per-mapping queues of pieces taken in turn: a slow expression on one mapping's backlog
holds up neither the text and hex rules nor, beyond a piece, another mapping's regular
expressions (a mapping's queue holds at most REGEX_BACKLOG characters; more is not
searched by its regular expressions, counted and logged). A regex search of a line (or
window) that takes longer than contentrules.LIMIT_S makes a strike for its rule (logged);
STRIKES of them within STRIKE_WINDOW_S switch it off: it is written disabled, with the
reason (ContentRule.disabled_reason), in the live configuration and in its default
(config.json), and that is logged, recorded and sent as the notification content_rule_off.
The rules are read from the live configuration (state.config) every CHECK_S, so a change
applies at once, a live one too; one that can't be used (stored by hand, see
config.content_rule_problem) is skipped with a line in the mapping's log.

The Notifier's own repeat interval doesn't apply to content_match (the rule's interval
does); content_match has a queue and a sender of its own there, so it never holds up the
device and link events."""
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
from .asyncwait import wait_for
from .contentrules import FROM_DEVICE, SAMPLES, TO_DEVICE, Found, HexMatcher, Lines, Segment

EVENT = "content_match"
EVENT_OFF = "content_rule_off"
CHECK_S = 1.0               # the rules read again, the monitors attached again
REATTACH_S = 10.0           # a runner let go of the monitor: how long the next is looked for
REATTACH_TICK_S = 0.005     # ... every this long
TICK_S = 0.1                # the thread takes what came at most this often
TAP_BYTES = 1024 * 1024     # what may wait for the thread per mapping
REGEX_BACKLOG = 1024 * 1024  # characters waiting for a mapping's regular expressions at most
GAP_LOG_S = 60.0            # "bytes not looked at" at most once a minute per mapping
HISTORY_MAX = 10            # matches of a rule the recorders get per HISTORY_WINDOW_S at most
HISTORY_WINDOW_S = 10.0
NOTIFY_PER_MINUTE = 10      # content notifications of the node a minute at most ...
RULE_PER_MINUTE = 3         # ... of one rule ...
REPEAT_SHARE = 6            # ... and of the rules that notified within RARE_S together
RARE_S = 600.0
STOP_WAIT_S = 2.0           # stop(): the threads, and the switch-offs being written, at most
_GAP = -1                   # a tap's item where bytes were left out (no match across it)


def wall_ns() -> int:
    """The time a read came (tests put a clock of their own here)."""
    return time.time_ns()


def mono_ns() -> int:
    """... on the monotonic clock, for the pauses and the history windows (a step of the
    system clock changes nothing)."""
    return time.monotonic_ns()


class ContentMatch(NamedTuple):
    """A match: what the recorders get for each one, and what a notification reports
    (`more_matches`: matches since the last notification that it doesn't show; 0 in a
    record)."""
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


class ContentSuppressed(NamedTuple):
    """How many matches of a rule the recorders did not get (over HISTORY_MAX in the window
    from since_ns to until_ns, traffic time), given when the window closes."""
    mapping_id: str
    mapping: str
    rule_index: int
    rule: str
    match: str
    pattern: str
    direction: str          # the rule's: from_device | to_device | both
    since_ns: int
    until_ns: int
    suppressed: int
    node: str


Record = Union[ContentMatch, ContentRuleOff, ContentSuppressed]
Recorder = Callable[[Record], None]



class _Tap:
    """The traffic monitor of one mapping (the runner calls feed_traffic and close in the
    event loop)."""

    def __init__(self, ready: threading.Event, lost: Callable[[], None] = lambda: None
                 ) -> None:
        self._ready = ready
        self._lost = lost           # the runner let go of it (in the event loop)
        self._lock = threading.Lock()
        self._items: list[tuple[int, int, bytes, int]] = []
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
            self._items.append((wall_ns(), direction, bytes(data), mono_ns()))
            self._bytes += len(data)
        if not self._ready.is_set():
            self._ready.set()

    def _gap(self) -> None:
        """What comes next doesn't follow on from what came before (its lock held)."""
        if not self._items or self._items[-1][1] != _GAP:
            self._items.append((0, _GAP, b"", 0))

    def close(self) -> None:
        """The runner stopped (and let go of its monitors): look for it again."""
        self.attached = False
        self._lost()

    def take(self) -> tuple[list[tuple[Any, ...]], int]:
        """What came since the last take (time ns, direction, bytes, monotonic ns), and how
        many bytes were left out since the start."""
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
    """A usable rule of a watched mapping: its notification interval and share of the
    budget, its history window, its strikes, (hex) its matcher and (regex) up to where the
    line that may still go on is settled for it (contentworker.Rule), per direction. What
    the threads change of it, they change under ContentWatch._lock."""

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
        self.sent: collections.deque[float] = collections.deque()   # notified, RARE_S
        # a notification due but waiting for the budget: since when (the clock), its first
        # match (time ns, excerpt, direction), and whether that was logged
        self.waiting: Optional[float] = None
        self.sample: Optional[tuple[int, str, str]] = None
        self.noted = False
        self.history_since = -1     # the recorders' window: where it began (monotonic ns) ...
        self.history_wall = 0       # ... (time ns) ...
        self.history_count = 0      # ... the matches recorded in it ...
        self.suppressed = 0         # ... and those left out
        self.strikes: collections.deque[float] = collections.deque()
        self.strike_line = {FROM_DEVICE: -1, TO_DEVICE: -1}   # (a line strikes once)
        self.off = ""               # why it was switched off while running
        self.touch = {FROM_DEVICE: -1, TO_DEVICE: -1}
        self.skip_logged = -math.inf

    def carry(self, was: _Rule) -> None:
        """What the same rule (index and key) of an older build keeps."""
        self.last, self.held, self.sent = was.last, was.held, was.sent
        self.waiting, self.sample, self.noted = was.waiting, was.sample, was.noted
        self.history_since, self.history_count = was.history_since, was.history_count
        self.history_wall = was.history_wall
        self.suppressed, self.strikes, self.hex = was.suppressed, was.strikes, was.hex
        self.touch, self.strike_line = was.touch, was.strike_line


class _Watched:
    """A mapping with usable rules: its monitor, its rules, its decoders and lines per
    direction (what is sent to a device gets its look at a pause only after TX_IDLE_S, past
    a pause in typing; a serial-to-serial bridge's port B is a device)."""

    def __init__(self, mapping: MappingConfig, rules: list[_Rule], sig: tuple,
                 ready: threading.Event, lost: Callable[[], None] = lambda: None) -> None:
        self.id = mapping.id
        self.name = mapping.name
        self.kind = mapping.kind
        self.sig = sig
        self.rules = rules
        self.encoding = console_encoding(mapping.options)
        self.text = any(r.kind != "hex" for r in rules)   # (decoded text needed)
        self.regex = any(r.kind == "regex" for r in rules)
        self.tap = _Tap(ready, lost)
        self.lines = {FROM_DEVICE: Lines(),
                      TO_DEVICE: Lines(idle_s=contentrules.IDLE_S
                                       if mapping.kind == "serialbridge"
                                       else contentrules.TX_IDLE_S)}
        self.decoders = {d: contentrules.decoder(self.encoding) for d in (FROM_DEVICE, TO_DEVICE)}
        self.dropped = 0            # the tap's dropped count the rules last saw
        self.gap_logged = -math.inf
        self.backlog = 0            # characters waiting for the regular expressions
        self.backlog_dropped = 0
        self.backlog_logged = -math.inf

    def reset(self) -> None:
        """The traffic is not continuous (a gap, another runner): start afresh."""
        for lines in self.lines.values():
            lines.reset()
        for r in self.rules:
            for matcher in r.hex.values():
                matcher.reset()
        self.decoders = {d: contentrules.decoder(self.encoding) for d in (FROM_DEVICE, TO_DEVICE)}

    @property
    def waiting(self) -> bool:
        """A line waits for its look at a pause."""
        return any(lines.waiting for lines in self.lines.values())


class ContentWatch:
    """See the module docstring. start() / stop() in the event loop (AppState.start_engine /
    stop_engine); check() runs every CHECK_S."""

    def __init__(self, state: Any, clock: Callable[[], float] = time.monotonic) -> None:
        self.state = state
        self.clock = clock
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self._watched: dict[str, _Watched] = {}
        self._view: tuple[_Watched, ...] = ()   # what the threads run (replaced, never changed)
        self._ready = threading.Event()
        self._quit = threading.Event()
        self._lock = threading.Lock()           # the rules' state (both threads)
        self._thread: Optional[threading.Thread] = None
        self._thread_done = asyncio.Event()     # set (in the event loop) as the thread ends
        self._regex_thread: Optional[threading.Thread] = None
        self._regex_done = asyncio.Event()
        self._jobs: dict[str, collections.deque] = {}   # mapping id -> (w, direction, segs)
        self._jobs_cond = threading.Condition()
        self._turn: collections.deque[str] = collections.deque()   # whose job is next
        self._task: Optional[asyncio.Task] = None
        self._recorders: list[Recorder] = []
        self._sent: collections.deque[float] = collections.deque()  # notified, last minute
        self._given_back: collections.deque[tuple] = collections.deque()
        self._unqueued_logged: dict[tuple, float] = {}
        self.reported = 0
        # the regular expressions' process (the regex thread's alone)
        self.worker = contentworker.RegexWorker(lambda msg: self._call(self.state.log, msg))
        self._offs: set[asyncio.Task] = set()   # switch-offs being written
        self._lost = asyncio.Event()            # a runner let go of its monitor
        self._broken: dict[str, str] = {}       # mapping id -> why its rules failed (logged)

    # ------------------------------------------------------------------ the hook
    def add_recorder(self, fn: Recorder) -> Callable[[], None]:
        """Have fn(record) called, in the event loop, with each ContentMatch (every match of a
        rule, its own time and excerpt; at most HISTORY_MAX per rule per HISTORY_WINDOW_S of
        traffic time), each ContentSuppressed (how many it did not get, when such a window
        closes) and each ContentRuleOff (a rule switched off). Records of one look come in
        the order of their times. It must not block; what it raises is logged. The traffic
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
        """Stop at once: the threads stop after the rule they are at, a regex search under
        way ends with its process (killed), the switch-offs being written get STOP_WAIT_S."""
        self._quit.set()
        self._ready.set()
        with self._jobs_cond:
            self._jobs_cond.notify_all()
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
        waits = []
        for attr, done in (("_thread", self._thread_done), ("_regex_thread", self._regex_done)):
            thread = getattr(self, attr)
            setattr(self, attr, None)
            if thread is not None and thread.is_alive():
                waits.append(done.wait())
        if waits:   # (awaited here, not joined in the default executor, which requests use)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.gather(*waits), STOP_WAIT_S)
        with self._jobs_cond:
            self._jobs.clear()
            self._turn.clear()
        if self._offs:
            await asyncio.wait(list(self._offs), timeout=STOP_WAIT_S)

    async def _checks(self) -> None:
        fast_until = -math.inf   # (a runner stopped: the next one is looked for more often)
        while True:
            due = time.monotonic() + CHECK_S
            while (now := time.monotonic()) < due:
                fast = now < fast_until and any(not w.tap.attached for w in self._view)
                with contextlib.suppress(asyncio.TimeoutError):
                    await wait_for(self._lost.wait(),
                                   min(due - now, REATTACH_TICK_S) if fast else due - now)
                if self._lost.is_set():
                    self._lost.clear()
                    fast_until = time.monotonic() + REATTACH_S
                if self._replaced():
                    break
            try:
                self.check()
            except Exception as e:  # never let it die
                self.state.log(f"content rules: {e!r}")

    def _replaced(self) -> bool:
        """A watched mapping whose runner let go of the monitor has another one."""
        try:
            get = self.state.supervisor.get_runner
            return any(not w.tap.attached and (runner := get(w.id)) is not None
                       and runner is not w.tap.runner for w in self._view)
        except Exception:   # (check() meets it too, and logs it)
            return False

    def check(self) -> None:
        """Bring the watched mappings in line with the live configuration: the enabled
        mappings that have usable enabled rules, each monitor on its mapping's runner."""
        seen: set[str] = set()
        supervisor = self.state.supervisor
        for m in list(self.state.config.mappings):
            try:
                watched = self._check_mapping(m, supervisor)
            except Exception as e:   # (never the other mappings' rules with it)
                watched = m.id in self._watched
                if self._broken.get(m.id) != repr(e):
                    self._broken[m.id] = repr(e)
                    self.state.log(f"content rules of {m.name!r}: {e!r}")
            else:
                self._broken.pop(m.id, None)
            if watched:
                seen.add(m.id)
        for mid in [mid for mid in self._watched if mid not in seen]:
            self._watched.pop(mid).tap.detach()
            with self._jobs_cond:   # (its queued pieces go too: no match of a rule gone)
                self._jobs.pop(mid, None)
        self._view = tuple(self._watched.values())
        if not self._view:
            return
        if self._thread is None or not self._thread.is_alive():
            self._quit.clear()
            self._thread_done = asyncio.Event()
            self._thread = threading.Thread(target=self._run, args=(self._thread_done,),
                                            name="content-rules", daemon=True)
            self._thread.start()
        if self._regex_thread is None or not self._regex_thread.is_alive():
            self.worker.resume()
            self._regex_done = asyncio.Event()
            self._regex_thread = threading.Thread(target=self._run_regex,
                                                  args=(self._regex_done,),
                                                  name="content-regex", daemon=True)
            self._regex_thread.start()

    def _check_mapping(self, m: MappingConfig, supervisor: Any) -> bool:
        """One mapping's rules and monitor as they should be now; whether it is watched."""
        rules = [(i, r) for i, r in enumerate(m.options.content_rules)
                 if isinstance(r, ContentRule) and r.enabled is True]
        if not m.enabled or not rules:
            return False
        sig = (console_encoding(m.options), m.kind, tuple(
            (i, r.name, r.match, r.pattern, r.direction, r.min_interval_s) for i, r in rules))
        w = self._watched.get(m.id)
        if w is None or w.sig != sig:
            w = self._build(m, rules, sig, w)
            self._watched[m.id] = w
        w.name = m.name
        w.tap.attach(supervisor.get_runner(m.id))
        return True

    def _build(self, m: MappingConfig, rules: list[tuple[int, ContentRule]], sig: tuple,
               old: Optional[_Watched]) -> _Watched:
        """The watched mapping for its rules now. A rule that did not change (the same place
        and key) keeps its state (interval, history, strikes, matcher); the lines, decoders
        and the monitor stay (what it queued is not lost)."""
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
                with self._lock:
                    r.carry(was)
            usable.append(r)
        w = _Watched(m, usable, sig, self._ready, self._lost.set)
        if old is not None:
            w.tap, w.dropped, w.gap_logged = old.tap, old.dropped, old.gap_logged
            if old.encoding == w.encoding and old.kind == w.kind:
                w.lines, w.decoders = old.lines, old.decoders
        return w

    def _logger(self, mapping_id: str, name: str) -> Callable[[str], None]:
        maker = getattr(self.state, "make_mapping_logger", None)
        if maker is None:
            return lambda msg: self.state.log(f"[{name}] {msg}")
        return maker(SimpleNamespace(id=mapping_id, name=name))

    # ------------------------------------------------------------------ the content thread
    def _run(self, done: asyncio.Event) -> None:
        try:
            while not self._quit.is_set():
                # (a device's line waiting to be searched once it got no new traffic)
                self._ready.wait(2 * TICK_S if any(w.waiting for w in self._view) else 1.0)
                if self._quit.is_set():
                    break
                self._ready.clear()
                self._take_back()
                view = self._view
                for w in view:
                    if self._quit.is_set():
                        break
                    try:
                        self._scan(w)
                    except Exception as e:  # (a bug must not end the thread)
                        self._call(self.state.log, f"content rules of {w.name!r}: {e!r}")
                    time.sleep(0)   # (the GIL to the event loop between mappings)
                self._close_windows(view)
                with self._lock:   # (the notifications waiting for the budget)
                    self._serve(self.clock())
                self._quit.wait(TICK_S)
        finally:
            self._call(done.set)

    def _scan(self, w: _Watched) -> None:
        now = mono_ns()   # (before: what comes from here on is still in the tap, no pause)
        items, dropped = w.tap.take()
        if dropped != w.dropped:
            lost, w.dropped = dropped - w.dropped, dropped
            clock = self.clock()
            if clock - w.gap_logged >= GAP_LOG_S:
                w.gap_logged = clock
                self._call(self._log, w.id, w.name,
                           f"content rules: {lost} byte(s) of traffic were not looked at "
                           "(the rules could not keep up)")
        # each direction's reads in one batch, up to a gap: the lines in progress are
        # searched as they are (their end counts as the line's end), then the rules start
        # afresh
        chunks: dict[int, list[tuple[bytes, int, int]]] = {FROM_DEVICE: [], TO_DEVICE: []}
        records: list = []

        def flush() -> None:
            for side, parts in chunks.items():
                if parts:
                    records.extend(self._batch(w, side, parts))
                    parts.clear()
        for item in items:
            ts, direction, data = item[0], item[1], item[2]
            if direction == _GAP:
                flush()
                for side, lines in w.lines.items():
                    if (seg := lines.idle()) is not None:
                        records.extend(self._match(w, side, [seg], []))
                w.reset()
            elif direction in chunks:
                chunks[direction].append((data, ts, item[3] if len(item) > 3 else ts))
        flush()
        for side, lines in w.lines.items():   # (a line that got no new traffic)
            seg = lines.idle(now)
            if seg is not None and not self._quit.is_set():
                records.extend(self._match(w, side, [seg], []))
        self._emit(records)

    def _batch(self, w: _Watched, direction: int,
               chunks: list[tuple[bytes, int, int]]) -> list:
        segs: list[Segment] = []
        if w.text:
            decode = w.decoders[direction].decode
            segs = w.lines[direction].feed([(contentrules.normalize(decode(data)), ts, mono)
                                            for data, ts, mono in chunks])
        return self._match(w, direction, segs, chunks)

    def _match(self, w: _Watched, direction: int, segs: list[Segment],
               chunks: list[tuple[bytes, int, int]]) -> list:
        """The text and hex rules here; the segments queued for the regular expressions.
        The records for the recorders."""
        records: list = []
        regex = False
        for r in w.rules:
            if r.off or direction not in r.sides:
                continue
            if r.kind == "regex":
                regex = True
                continue
            if r.kind == "hex":
                found = r.hex[direction].feed(chunks, SAMPLES) if chunks else Found(0, [])
            else:
                found = contentrules.find_text(segs, r.rule.pattern, SAMPLES) if segs \
                    else Found(0, [])
            if found.total:
                records.extend(self._found(w, r, direction, found))
        if regex and segs:
            self._queue_regex(w, direction, segs)
        return records

    # ------------------------------------------------------------------ the regex thread
    def _queue_regex(self, w: _Watched, direction: int, segs: list[Segment]) -> None:
        """Queue the segments for w's regular expressions, in pieces (more than
        REGEX_BACKLOG waiting: not searched by them, counted, logged)."""
        dropped = 0
        with self._jobs_cond:
            jobs = self._jobs.setdefault(w.id, collections.deque())
            for piece in contentrules.split(segs, contentworker.PIECE):
                size = sum(len(s.text) for s in piece)
                if w.backlog + size > REGEX_BACKLOG:
                    dropped += size
                    continue
                w.backlog += size
                jobs.append((w, direction, piece, size))
            if w.id not in self._turn:
                self._turn.append(w.id)
            self._jobs_cond.notify()
        if dropped:
            w.backlog_dropped += dropped
            now = self.clock()
            if now - w.backlog_logged >= GAP_LOG_S:
                w.backlog_logged = now
                self._call(self._log, w.id, w.name,
                           f"content rules: {w.backlog_dropped} character(s) were not searched "
                           "by the regular expression rules (they could not keep up)")
                w.backlog_dropped = 0

    def _next_job(self) -> Optional[tuple]:
        """The next piece, the mappings taking turns; None after a second without any."""
        with self._jobs_cond:
            for _ in range(2):
                for _ in range(len(self._turn)):
                    mid = self._turn[0]
                    self._turn.rotate(-1)
                    jobs = self._jobs.get(mid)
                    if jobs:
                        return jobs.popleft()
                    self._jobs.pop(mid, None)
                    self._turn.remove(mid)
                if self._quit.is_set():
                    return None
                self._jobs_cond.wait(1.0)
            return None

    def _run_regex(self, done: asyncio.Event) -> None:
        try:
            while not self._quit.is_set():
                job = self._next_job()
                if job is None:
                    if self.worker.running and not any(w.regex for w in self._view):
                        self.worker.stop()   # (no regular expression to run any more)
                    continue
                w, direction, segs, size = job
                try:
                    self._regex_job(w, direction, segs)
                except Exception as e:  # (a bug must not end the thread)
                    self._call(self.state.log, f"content rules of {w.name!r}: {e!r}")
                finally:
                    with self._jobs_cond:
                        w.backlog -= size
                time.sleep(0)
        finally:
            self.worker.stop()
            self._call(done.set)

    def _regex_job(self, w: _Watched, direction: int, segs: list[Segment]) -> None:
        """A piece of w's traffic for the regular expressions the mapping has now (a rule
        changed, switched off or gone, or the mapping gone, since it was queued: not the old
        ones)."""
        current = self._watched.get(w.id)
        if current is None:
            return
        w = current
        rules = [r for r in w.rules
                 if r.kind == "regex" and not r.off and direction in r.sides]
        if not rules or self._quit.is_set():
            return
        results = self.worker.run(segs, [contentworker.Rule(str(r.index), r.rule.pattern,
                                                            r.touch[direction])
                                         for r in rules])
        skipped = dict(self.worker.skipped)
        records: list = []
        for r, res in zip(rules, results, strict=True):
            r.touch[direction] = res.touch
            if res.found.total:
                records.extend(self._found(w, r, direction, res.found))
            if res.strike and (res.slow_line < 0 or res.slow_line != r.strike_line[direction]):
                r.strike_line[direction] = res.slow_line   # (a line searched again: no more)
                self._strike(w, r, res.strike, res.unsearched)
            elif res.key in skipped:
                now = self.clock()
                if now - r.skip_logged >= GAP_LOG_S:   # (at most once a minute)
                    r.skip_logged = now
                    self._call(self._log, w.id, w.name,
                               f"content rule {r.index + 1} ({r.label}): {skipped[res.key]}; "
                               f"{res.unsearched} character(s) of traffic were not searched "
                               "for it")
        self._emit(records)

    # ------------------------------------------------------------------ matches (both threads)
    def _found(self, w: _Watched, r: _Rule, direction: int, found: Found) -> list:
        """A rule's matches of one look: the records for the recorders (returned), and a
        notification when the rule's interval lets it (it may wait for the budget:
        _serve)."""
        now = self.clock()
        where = contentrules.DIRECTION_NAMES[direction]
        records: list = []
        window = int(HISTORY_WINDOW_S * 1e9)
        with self._lock:
            # the recorders: every match, at most HISTORY_MAX per rule per window of traffic
            # time (monotonic)
            if self._recorders:
                for k, (ts, excerpt) in enumerate(found.samples):
                    at = found.monos[k] if k < len(found.monos) else ts
                    if r.history_since < 0 or not 0 <= at - r.history_since < window:
                        records.extend(self._suppressed(w, r))
                        r.history_since, r.history_wall, r.history_count = at, ts, 0
                    if r.history_count < HISTORY_MAX:
                        r.history_count += 1
                        records.append(self._match_of(w, r, where, ts, excerpt, 0))
                    else:
                        r.suppressed += 1
                r.suppressed += found.total - len(found.samples)
            # the notification: at most once per the rule's interval; due, it waits for the
            # budget with those due before it
            r.held += found.total
            if r.waiting is None:
                if now - r.last < r.rule.min_interval_s:
                    return records
                r.waiting = now
                ts, excerpt = found.samples[0] if found.samples else (wall_ns(), "")
                r.sample, r.noted = (ts, excerpt, where), False
            self._serve(now)
        return records

    def _match_of(self, w: _Watched, r: _Rule, where: str, ts: int, excerpt: str,
                  more: int) -> ContentMatch:
        return ContentMatch(w.id, w.name, w.kind, r.index, r.label, r.rule.match,
                            r.rule.pattern, where, ts, excerpt,
                            "hex" if r.kind == "hex" else "text", more, self._node())

    def _serve(self, now: float) -> None:
        """The notifications due, each when the rule's interval and the budget let it, the
        rule that waited longest since its last notification first (a rule that never
        notified before all; then the one waiting longest), so a chatty rule that is always
        waiting can't take every slot (its lock held). One the budget holds back has its
        match logged at once (once while it waits)."""
        notifying = self._notifying()
        waiting = sorted(((r.last, r.waiting, w.id, r.index, w, r) for w in self._view
                          for r in w.rules if r.waiting is not None and r.sample is not None),
                         key=lambda t: t[:4])
        for _last, _since, _mid, _index, w, r in waiting:
            ts, excerpt, where = r.sample or (wall_ns(), "", "from_device")
            if now - r.last < r.rule.min_interval_s:
                continue
            if notifying and not self._may_notify(r, now):
                if not r.noted:
                    r.noted = True
                    match = self._match_of(w, r, where, ts, excerpt, 0)
                    self._call(self._log, w.id, w.name,
                               f"content rule {r.label!r} matched {match.where()}: {excerpt} "
                               f"(its notification waits for room in the content "
                               f"notifications' limit, {NOTIFY_PER_MINUTE} a minute; the "
                               "matches meanwhile are counted in it)")
                continue
            token = (w.id, r.index, r.key, now, r.held, r.sample)
            match = self._match_of(w, r, where, ts, excerpt, r.held - 1)
            logged = r.noted
            r.held, r.waiting, r.sample, r.noted, r.last = 0, None, None, False, now
            self._call(self.report, match, token, logged)

    def _queue_full(self) -> bool:
        """The notifier's queue for content notifications has no room now."""
        queue = getattr(getattr(self.state, "notifier", None), "_content_queue", None)
        return queue is not None and queue.full()

    def _notifying(self) -> bool:
        """content_match goes anywhere (else only the rule's interval limits the log)."""
        s = getattr(self.state.config, "notifications", None)
        return bool(getattr(s, "enabled", False)) and EVENT in getattr(s, "events", ())

    def _may_notify(self, r: _Rule, now: float) -> bool:
        """The budget's fair share (see the module docstring); taken when it lets (its lock
        held)."""
        while self._sent and now - self._sent[0] >= 60.0:
            self._sent.popleft()
        while r.sent and now - r.sent[0] >= RARE_S:
            r.sent.popleft()
        if r.sent:   # (a regular rule: its share of REPEAT_SHARE among the regular ones)
            regular = sum(1 for w in self._view for other in w.rules
                          if other.sent and now - other.sent[-1] < RARE_S)
            cap = max(1, min(RULE_PER_MINUTE, REPEAT_SHARE // max(1, regular)))
            if sum(1 for t in r.sent if now - t < 60.0) >= cap or \
                    len(self._sent) >= REPEAT_SHARE:
                return False
        elif len(self._sent) >= NOTIFY_PER_MINUTE:
            return False
        self._sent.append(now)
        r.sent.append(now)
        return True

    def _take_back(self) -> None:
        """The notifications the notifier could not queue, once it has room again (each try
        is also a Syslog alert): the rule's interval and its share of the budget given back;
        it waits again (_serve), its matches counted in it."""
        while self._given_back and not self._queue_full():
            mapping_id, index, key, at, count, sample = self._given_back.popleft()
            w = self._watched.get(mapping_id)
            r = next((r for r in w.rules if (r.index, r.key) == (index, key)), None) \
                if w is not None else None
            if r is None:
                continue
            with self._lock:
                if r.last == at:
                    r.last = -math.inf
                r.held += count
                if r.waiting is None:
                    r.waiting, r.sample, r.noted = at, sample, True
                for sent in (self._sent, r.sent):
                    with contextlib.suppress(ValueError):
                        sent.remove(at)

    def _suppressed(self, w: _Watched, r: _Rule) -> list:
        """The record of what r's closed window left out (its lock held)."""
        if not r.suppressed:
            return []
        out = [ContentSuppressed(w.id, w.name, r.index, r.label, r.rule.match, r.rule.pattern,
                                 r.rule.direction, r.history_wall,
                                 r.history_wall + int(HISTORY_WINDOW_S * 1e9), r.suppressed,
                                 self._node())]
        r.suppressed = 0
        return out

    def _close_windows(self, view: tuple[_Watched, ...]) -> None:
        """The windows that closed with matches left out: their records (a regex rule's
        once the regular expressions have searched what is queued: a later match of that
        window would otherwise make a second record of it)."""
        now, window = mono_ns(), int(HISTORY_WINDOW_S * 1e9)
        records: list = []
        with self._lock:
            for w in view:
                for r in w.rules:
                    if r.suppressed and now - r.history_since >= window and \
                            (r.kind != "regex" or w.backlog <= 0):
                        records.extend(self._suppressed(w, r))
                        r.history_since = -1
        self._emit(records)

    def _emit(self, records: list) -> None:
        if records and self._recorders:
            records.sort(key=lambda rec: rec.until_ns if isinstance(rec, ContentSuppressed)
                         else rec.time_ns)
            self._call(self._record, records)

    def _strike(self, w: _Watched, r: _Rule, reason: str, unsearched: int = 0) -> None:
        """A search of the rule took too long: a strike; STRIKES within STRIKE_WINDOW_S
        switch it off."""
        now = self.clock()
        with self._lock:
            r.strikes.append(now)
            while r.strikes and now - r.strikes[0] > contentrules.STRIKE_WINDOW_S:
                r.strikes.popleft()
            strikes = len(r.strikes)
            if strikes >= contentrules.STRIKES:
                r.off = reason
        if strikes >= contentrules.STRIKES:
            self._call(self.switched_off, w.id, w.name, r.index, r.key, r.label, reason)
            return
        rest = (f"the rest of this batch ({unsearched} characters) was not searched for it"
                if unsearched else "its other lines were searched")
        self._call(self._log, w.id, w.name,
                   f"content rule {r.index + 1} ({r.label}): {reason} ({strikes} of "
                   f"{contentrules.STRIKES} within {contentrules.STRIKE_WINDOW_S / 60:g} "
                   f"minutes switch it off; {rest})")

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

    def _record(self, records: list) -> None:
        for record in records:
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
        self._record([ContentRuleOff(mapping_id, name, index, label, match, pattern, direction,
                                     time.time_ns(), why, self._node())])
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

    def report(self, match: ContentMatch, token: Optional[tuple] = None,
               logged: bool = False) -> None:
        """A match to notify (at most once per the rule's interval): logged (unless it was
        when it began to wait: `logged`) and sent as content_match. One the notifier could
        not queue gives the rule's interval back and waits again (`token`: _take_back)."""
        self.reported += 1
        more = f" ({match.more_matches} more since the last report)" if match.more_matches else ""
        if not logged:
            self._log(match.mapping_id, match.mapping,
                      f"content rule {match.rule!r} matched {match.where()}: "
                      f"{match.excerpt}{more}")
        notifier = getattr(self.state, "notifier", None)
        if notifier is not None:
            # with "leave out personal data" the excerpt (traffic) stays here: the rule, the
            # direction, the time and the mapping only
            settings = getattr(self.state.config, "notifications", None)
            shown = getattr(settings, "mask_personal_data", False) is not True
            queued = notifier.emit(EVENT, f"content:{match.mapping_id}:{match.rule_index}",
                                   match.mapping, match.detail(shown),
                                   extra=match.payload(shown), repeat_s=0)
            if not queued and token is not None and self._notifying():
                self._given_back.append(token)
                now, key = time.monotonic(), (match.mapping_id, match.rule_index)
                if now - self._unqueued_logged.get(key, -math.inf) >= GAP_LOG_S:
                    self._unqueued_logged[key] = now
                    self.state.log(f"notifications: not queued: content_match "
                                   f"{match.mapping} rule {match.rule!r} (it is tried again)")
