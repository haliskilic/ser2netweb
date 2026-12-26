"""Serial and CAN traffic on one time line, and triggers from one side to the other.

A Timeline merges the frames of one or more CAN buses with the traffic of one or more
serial mappings into one stream in time order, each item tagged with its source
("can:<bus id>", "serial:<mapping id>"), in bounded memory (the oldest items go first,
counted). The serial side is read the way the console's hex view reads it: a traffic
monitor on the mapping's runner (runner.add_traffic_monitor; read only, attached in the
event loop, attached again when the mapping's runner is replaced). Nothing of the serial
engine changes: a monitor only receives what the runner hands to every monitor, and its
feed_traffic() only queues (the text matching runs in this module's threads, never in the
event loop).

Cross triggers (Rule): a text or regular expression in what a mapping receives or sends
("ASSERT", "HardFault") puts a mark on the time line and can start a capture of a bus with
the pre-trigger history from the bus's ring (the moment of the match is the trigger time);
a CAN condition (record.Trigger: frame, error, state) puts a mark on the serial side, and
with `annotate` a "!!" note into the mapping's own trace file (bridge.Tracer.annotate, as
the clock-step note does). Without a timeline, a capture's "serial" trigger uses a
SerialTrigger of its own.

An item is placed hold_ms after it was seen (sources reach this thread with different
delays); one that comes later than that is put at the end, counted as `late`. A window of
the time line is exported as text, CSV or JSON (export())."""
from __future__ import annotations

import codecs
import csv
import itertools
import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, NamedTuple, Optional

from ..config import valid_mapping_id
from .errors import STATES, reported_state
from .frame import CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_FD, F_TX, Frame, fmt_id
from .hub import ROLE_RANK
from .jobs import FINISHED, HubPort, JobError
from .record import CaptureSpec, Trigger, _bool, _known_keys, _number, _plain_text, _text
from .textregex import WORKER, RegexTimeout, RegexUnavailable
from .textregex import check as check_regex

if TYPE_CHECKING:
    from .record import RecordManager

FROM_DEVICE, TO_DEVICE = 0, 1     # bridge.FROM_DEVICE / TO_DEVICE
_timeline_ids = itertools.count(1)
EXPORT_FORMATS = ("text", "csv", "json")
PATTERN_MAX = 500
RULES_MAX = 32
SOURCES_MAX = 16
CAPTURES_KEPT = 20        # captures a rule names (the newest)


def _call_in_loop(loop: Any, fn: Callable[..., Any], *args: Any) -> None:
    try:
        loop.call_soon_threadsafe(fn, *args)
    except RuntimeError:      # the loop is closed: the application is ending
        pass


class SerialTap:
    """A read-only observer of one mapping's traffic, as the console's hex view: what the
    device sends (FROM_DEVICE, "rx") and what is sent to it (TO_DEVICE, "tx"), with the
    time it was seen (time.time_ns()). It attaches itself in the event loop
    (supervisor.get_runner(id).add_traffic_monitor) and, every CHECK_S, again to a runner
    that replaced the one it watched or that closed it (a stopped mapping). At most
    MAX_BYTES wait to be taken; more is dropped and counted (`dropped`, bytes)."""

    CHECK_S = 1.0
    MAX_BYTES = 4 * 1024 * 1024

    def __init__(self, supervisor: Any, loop: Any, mapping_id: str) -> None:
        self.supervisor = supervisor
        self.loop = loop
        self.mapping_id = mapping_id
        self._lock = threading.Lock()
        self._items: deque[tuple[int, int, bytes]] = deque()
        self._bytes = 0
        self.dropped = 0
        self.ready = threading.Event()
        self.attaches = 0
        self._runner: Any = None
        self._attached = False
        self._handle: Any = None
        self._stopped = False

    # the traffic monitor protocol (called by the runner, in the event loop)
    def feed_traffic(self, direction: int, data: bytes) -> None:
        if not data or self._stopped:
            return
        n = len(data)
        with self._lock:
            if self._bytes + n > self.MAX_BYTES:
                self.dropped += n
                return
            self._items.append((time.time_ns(), direction, bytes(data)))
            self._bytes += n
        self.ready.set()

    def close(self) -> None:
        """The runner stopped (and let go of its monitors): look for it again."""
        self._attached = False

    # life
    def start(self) -> SerialTap:
        _call_in_loop(self.loop, self._check)
        return self

    def stop(self) -> None:
        self._stopped = True
        _call_in_loop(self.loop, self._detach)

    @property
    def attached(self) -> bool:
        return self._attached

    def _check(self) -> None:
        if self._stopped:
            return
        try:
            runner = self.supervisor.get_runner(self.mapping_id)
            if runner is not self._runner or not self._attached:
                old = self._runner
                if old is not None and self._attached and old is not runner:
                    old.discard_traffic_monitor(self)
                self._runner, self._attached = runner, False
                if runner is not None:
                    runner.add_traffic_monitor(self)
                    self._attached = True
                    self.attaches += 1
        finally:
            if not self._stopped:
                self._handle = self.loop.call_later(self.CHECK_S, self._check)

    def _detach(self) -> None:
        if self._handle is not None:
            self._handle.cancel()
            self._handle = None
        runner, self._runner = self._runner, None
        if runner is not None and self._attached:
            try:
                runner.discard_traffic_monitor(self)
            except Exception:
                pass
        self._attached = False

    def take(self) -> list[tuple[int, int, bytes]]:
        """What came since the last take: (ts ns, direction, bytes)."""
        with self._lock:
            items = list(self._items)
            self._items.clear()
            self._bytes = 0
            self.ready.clear()
        return items


class TextMatcher:
    """A text or regular expression in a serial stream: matched in each line as it grows
    (lines end with CR LF, CR or LF: Enter on a terminal sends CR alone; a line longer than
    MAX_LINE keeps its last MAX_LINE characters), once per line and direction. UTF-8,
    undecodable bytes replaced.

    A regular expression is searched in a worker process (textregex.py; from open(), or the
    first feed(), to close()). A line on which it takes too long is passed over; after SLOW_MAX of
    them it is not looked for any more. notice() says such things once."""

    MAX_LINE = 4096
    SLOW_MAX = 3

    def __init__(self, pattern: str, *, regex: bool = False, direction: str = "rx",
                 ignore_case: bool = False) -> None:
        if not pattern or len(pattern) > PATTERN_MAX:
            raise ValueError(f"a pattern of 1 to {PATTERN_MAX} characters")
        self.pattern = pattern
        self.regex = regex
        self._search = ("(?i)" if ignore_case else "") + pattern
        self._plain = re.compile(re.escape(pattern), re.IGNORECASE if ignore_case else 0)
        if regex:
            check_regex(self._search)
        self.slow = 0              # lines it took too long on
        self.off = False           # ... too many of them: not looked for any more
        self._held = False         # the worker process is kept for it
        self._unavailable = False  # (said once per streak)
        self._notices: list[str] = []
        self.directions = {"rx": (FROM_DEVICE,), "tx": (TO_DEVICE,),
                           "both": (FROM_DEVICE, TO_DEVICE)}[direction]
        self._decoders = {d: codecs.getincrementaldecoder("utf-8")("replace")
                          for d in (FROM_DEVICE, TO_DEVICE)}
        self._line = {FROM_DEVICE: "", TO_DEVICE: ""}
        self._hit = {FROM_DEVICE: False, TO_DEVICE: False}
        self._cr = {FROM_DEVICE: False, TO_DEVICE: False}   # the text so far ended with CR

    def open(self) -> None:
        """Has the worker process running (blocking: starting it takes a moment), so that
        the first text is not looked at late. What fails here is said at the first text."""
        if not self.regex:
            return
        if not self._held:
            self._held = True
            WORKER.__enter__()
        try:
            WORKER.search(self._search, "")
        except (RegexTimeout, RegexUnavailable, ValueError):
            pass

    def close(self) -> None:
        """Lets go of the worker process."""
        if self._held:
            self._held = False
            WORKER.__exit__()

    def notice(self) -> str:
        """What there is to say about the expression since the last call ("" nothing)."""
        notices, self._notices = self._notices, []
        return "; ".join(notices)

    def describe(self, mapping_id: str, direction: int, line: str) -> str:
        """A match as text for those who may not see what is sent to a device (viewers, the
        bus's log): what the device sent is quoted, what was sent to it (a password typed at
        a prompt) is not, only the pattern that was found."""
        if direction == TO_DEVICE:
            return (f"{mapping_id}: {'regex' if self.regex else 'text'} {self.pattern!r} in "
                    "what was sent to it")
        return f"{mapping_id}: {line}"

    def _found(self, line: str) -> Optional[bool]:
        """None: passed over (it took too long)."""
        if not self.regex:
            return self._plain.search(line) is not None
        if self.off:
            return False
        if not self._held:
            self._held = True
            WORKER.__enter__()
        try:
            found = WORKER.search(self._search, line)
        except RegexTimeout:
            self.slow += 1
            if self.slow >= self.SLOW_MAX:
                self.off = True
                self._notices.append(f"the regular expression {self.pattern!r} took too long "
                                     f"on {self.slow} lines: it is not looked for any more")
            return None
        except RegexUnavailable as e:
            if not self._unavailable:
                self._unavailable = True
                self._notices.append(f"the regular expression {self.pattern!r} can't be "
                                     f"looked for now: {e}")
            return False
        except ValueError:
            return False
        self._unavailable = False
        return found

    def feed(self, direction: int, data: bytes) -> list[str]:
        """The lines (as far as they came) in which the pattern was found now."""
        return [line for _n, line in self.matches(direction, data)]

    def matches(self, direction: int, data: bytes) -> list[tuple[int, str]]:
        """feed(), each line with its place among the lines of `data` (the same place in
        every matcher that is fed the same stream)."""
        if direction not in self.directions:
            return []
        text = self._decoders[direction].decode(data)
        if not text:
            return []
        ended_cr, self._cr[direction] = self._cr[direction], text.endswith("\r")
        if ended_cr and text[0] == "\n":     # (the LF of a CR LF cut between two reads)
            text = text[1:]
            if not text:
                return []
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        parts = (self._line[direction] + text).split("\n")
        out = []
        for i, line in enumerate(parts):
            if not self._hit[direction]:
                found = self._found(line)
                if found:
                    out.append((i, line[-200:]))
                self._hit[direction] = found is not False
            if i < len(parts) - 1:
                self._hit[direction] = False
        rest = parts[-1]
        self._line[direction] = rest[-self.MAX_LINE:]
        return out


class SerialTrigger:
    """A capture's "serial" trigger (record.Trigger kind serial): a SerialTap and a
    TextMatcher with a thread of their own; on_match(text, ts) for each match (at most one
    per holdoff_s; TextMatcher.describe: nothing of what was sent to the device; ts: when
    the text came); on_notice(text) for what there is to say about its regular expression.
    `joins`: another trigger on the same mapping whose tap and thread this one uses (it
    starts and stops with that one): the matches of the two come in the order of the
    stream, that one's first within a line."""

    def __init__(self, supervisor: Any, loop: Any, trigger: Trigger,
                 on_match: Callable[[str, int], None], holdoff_s: float = 1.0,
                 on_notice: Optional[Callable[[str], None]] = None,
                 joins: Optional[SerialTrigger] = None) -> None:
        try:
            self.matcher = TextMatcher(trigger.pattern, regex=trigger.regex,
                                       direction=trigger.direction)
        except ValueError as e:
            raise JobError("bad-request", f"serial trigger: {e}") from None
        except RegexUnavailable as e:
            raise JobError("unavailable", f"serial trigger: {e}") from None
        self.on_match = on_match
        self.on_notice = on_notice
        self.holdoff_s = holdoff_s
        self.matches = 0
        self._last = -1e9
        self._joined = joins is not None
        self._all: list[SerialTrigger] = [self]     # the triggers its thread serves
        self.tap: SerialTap
        self._quit: threading.Event
        self._thread: threading.Thread
        if joins is not None:
            self.tap, self._quit, self._thread = joins.tap, joins._quit, joins._thread
            joins._all.append(self)
            return
        self.tap = SerialTap(supervisor, loop, trigger.mapping)
        self._quit = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"can-serial-trigger-{trigger.mapping}")

    def start(self) -> SerialTrigger:
        if self._joined:
            return self
        self.tap.start()
        self._thread.start()
        return self

    def stop(self) -> None:
        self._quit.set()
        self.tap.ready.set()
        self.tap.stop()

    def _run(self) -> None:
        try:
            for t in self._all:    # (the tap collects meanwhile, each text with its time)
                t.matcher.open()
            self._watch()
        finally:
            for t in self._all:
                t.matcher.close()

    def _watch(self) -> None:
        while not self._quit.is_set():
            if not self.tap.ready.wait(0.5):
                continue
            for ts, direction, data in self.tap.take():
                if self._quit.is_set():
                    return
                found = []
                for k, t in enumerate(self._all):
                    found += [(n, k, line) for n, line in t.matcher.matches(direction, data)]
                    notice = t.matcher.notice()
                    if notice and t.on_notice is not None:
                        t.on_notice(notice)
                for _n, k, line in sorted(found):
                    self._all[k]._matched(ts, direction, line)

    def _matched(self, ts: int, direction: int, line: str) -> None:
        now = time.monotonic()
        if now - self._last < self.holdoff_s:
            return
        self._last = now
        self.matches += 1
        try:
            self.on_match(self.matcher.describe(self.tap.mapping_id, direction, line), ts)
        except Exception:
            pass


# ---------------------------------------------------------------------------- the time line
class Item(NamedTuple):
    ts: int
    source: str          # can:<bus id> | serial:<mapping id>
    kind: str            # frame | data | mark | lost
    direction: str       # rx | tx (frame, data), "" else
    frame: Optional[Frame]
    data: bytes
    text: str


def item_json(seq: int, it: Item, late: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"seq": seq, "ts": str(it.ts), "source": it.source,
                           "kind": it.kind}
    if it.direction:
        out["dir"] = it.direction
    f = it.frame
    if f is not None:
        out.update({"id": fmt_id(f.can_id) if not f.can_id & CAN_ERR_FLAG else
                    f"{f.can_id & 0x1FFFFFFF:08X}", "err": bool(f.can_id & CAN_ERR_FLAG),
                    "rtr": bool(f.can_id & CAN_RTR_FLAG and not f.can_id & CAN_ERR_FLAG),
                    "fd": bool(f.flags & F_FD), "brs": bool(f.flags & F_BRS),
                    "len": f.length, "data": f.data.hex(), "bus_seq": f.seq})
    elif it.kind == "data":
        out["data"] = it.data.hex()
        out["text"] = it.text
    else:
        out["text"] = it.text
    if late:
        out["late"] = True
    return out


def _item_text(it: Item) -> str:
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(it.ts / 1e9)) + \
        f".{it.ts % 1_000_000_000 // 1000:06d}"
    f = it.frame
    if f is not None:
        if f.can_id & CAN_ERR_FLAG:
            body = f"ERROR {f.data.hex(' ').upper()}"
        else:
            body = f"{fmt_id(f.can_id):>9} [{f.length}]"
            body += " remote" if f.can_id & CAN_RTR_FLAG else \
                (" " + f.data.hex(" ").upper() if f.data else "")
        return f"{when} {it.source} {it.direction.upper() or '--'} {body}"
    if it.kind == "data":
        return f"{when} {it.source} {it.direction.upper()} {it.text!r}"
    return f"{when} {it.source} !! {it.text}"


CSV_COLUMNS = ("seq", "time", "source", "kind", "dir", "id", "len", "data", "text")


@dataclass
class Rule:
    """A cross trigger of a timeline. kind "serial": `pattern` (regex with `regex`) in
    what `mapping` receives (direction rx), sends (tx) or both; kind "can": `trigger` (a
    record.Trigger of kind frame, error or state) on bus `bus`. When it fires: a mark on
    the time line (`mark`: the sources it goes to; [] the other side's sources), with
    `annotate` a note in the serial mappings' trace files, and with `capture` (a
    CaptureSpec as JSON; start forced to the rule) a capture of `capture_bus` ("" every
    bus of the timeline) whose trigger time is the moment of the match. At most once per
    holdoff_ms."""
    kind: str = "serial"
    label: str = ""
    mapping: str = ""
    pattern: str = ""
    regex: bool = False
    direction: str = "rx"
    bus: str = ""
    trigger: Optional[Trigger] = None
    mark: list[str] = field(default_factory=list)
    annotate: bool = False
    capture: Optional[dict[str, Any]] = None
    capture_bus: str = ""
    holdoff_ms: float = 1000.0
    id: str = ""
    fired: int = 0
    last_fired: str = ""
    captures: list[str] = field(default_factory=list)   # the newest CAPTURES_KEPT job ids
    refused: dict[str, int] = field(default_factory=dict)   # "<bus>: <code>" -> how often

    KEYS = ("kind", "label", "mapping", "pattern", "regex", "direction", "bus", "trigger",
            "mark", "annotate", "capture", "capture_bus", "holdoff_ms")

    @classmethod
    def from_dict(cls, d: Any, what: str = "rule") -> Rule:
        d = _known_keys(d, cls.KEYS, what)
        kind = _text(d, "kind", "serial", what)
        if kind not in ("serial", "can"):
            raise JobError("bad-request", f"{what}.kind must be serial or can.")
        mark = d.get("mark") or []
        if not isinstance(mark, list) or not all(isinstance(x, str) for x in mark):
            raise JobError("bad-request", f"{what}.mark must be a list of sources.")
        for source in mark:
            _plain_text(source, f"{what}.mark")
        capture = d.get("capture")
        if capture is not None:
            if not isinstance(capture, dict):
                raise JobError("bad-request", f"{what}.capture must be an object.")
            capture = {k: v for k, v in capture.items() if k not in ("start",)}
            CaptureSpec.from_dict(capture)   # (checked now)
        rule = cls(kind=kind, label=_text(d, "label", "", what, 64),
                   mapping=_text(d, "mapping", "", what), pattern=_text(d, "pattern", "", what,
                                                                        PATTERN_MAX),
                   regex=_bool(d, "regex", False, what),
                   direction=_text(d, "direction", "rx", what), bus=_text(d, "bus", "", what),
                   mark=list(mark), annotate=_bool(d, "annotate", False, what),
                   capture=capture, capture_bus=_text(d, "capture_bus", "", what),
                   holdoff_ms=_number(d, "holdoff_ms", 1000.0, what, 0, 3_600_000) or 0.0)
        if kind == "serial":
            Trigger(kind="serial", mapping=rule.mapping, pattern=rule.pattern,
                    regex=rule.regex, direction=rule.direction).check(what)
        else:
            if not valid_mapping_id(rule.bus):
                raise JobError("bad-request", f"{what}.bus must be a CAN bus id.")
            rule.trigger = Trigger.from_dict(d.get("trigger"), f"{what}.trigger")
            if rule.trigger.kind not in ("frame", "error", "state"):
                raise JobError("bad-request", f"{what}.trigger.kind must be frame, error or "
                               "state.")
        return rule

    def to_dict(self) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in self.KEYS}
        d["trigger"] = self.trigger.to_dict() if self.trigger is not None else None
        d["mark"] = list(self.mark)
        d.update({"id": self.id, "fired": self.fired, "last_fired": self.last_fired,
                  "captures": self.captures + [k + (f" × {n}" if n > 1 else "")
                                               for k, n in list(self.refused.items())]})
        return d


class _Utf8Writer:
    """Text written as UTF-8 into a binary file (io.TextIOWrapper wants readable() and
    seekable(), which tempfile.SpooledTemporaryFile has only since Python 3.11)."""

    def __init__(self, f: Any) -> None:
        self.f = f

    def write(self, text: str) -> int:
        self.f.write(text.encode("utf-8"))
        return len(text)


@dataclass
class TimelineSpec:
    buses: list[str] = field(default_factory=list)
    mappings: list[str] = field(default_factory=list)
    max_items: int = 100_000
    max_mb: float = 16.0
    hold_ms: float = 250.0
    max_s: float = 86400.0          # it ends by itself after this long (0: never)
    rules: list[Rule] = field(default_factory=list)
    label: str = "timeline"

    KEYS = ("buses", "mappings", "max_items", "max_mb", "hold_ms", "max_s", "rules", "label")

    @classmethod
    def from_dict(cls, d: Any) -> TimelineSpec:
        d = _known_keys(d, cls.KEYS, "timeline")
        w = "timeline"
        lists = {}
        for key in ("buses", "mappings"):
            value = d.get(key) or []
            if not isinstance(value, list) or not all(valid_mapping_id(x) for x in value):
                raise JobError("bad-request", f"{w}.{key} must be a list of ids.")
            lists[key] = list(dict.fromkeys(value))
        if not lists["buses"] and not lists["mappings"]:
            raise JobError("bad-request", "A timeline needs a CAN bus or a mapping.")
        if len(lists["buses"]) + len(lists["mappings"]) > SOURCES_MAX:
            raise JobError("bad-request", f"A timeline has at most {SOURCES_MAX} sources.")
        rules = d.get("rules") or []
        with WORKER:       # (one process for all their expressions)
            return cls._read(d, w, lists, rules)

    @classmethod
    def _read(cls, d: dict[str, Any], w: str, lists: dict[str, list[str]],
              rules: Any) -> TimelineSpec:
        if not isinstance(rules, list) or len(rules) > RULES_MAX:
            raise JobError("bad-request", f"{w}.rules must be a list of at most {RULES_MAX}.")
        max_items = d.get("max_items", 100_000)
        if isinstance(max_items, bool) or not isinstance(max_items, int) or \
                not 100 <= max_items <= 2_000_000:
            raise JobError("bad-request", f"{w}.max_items must be 100 to 2000000.")
        spec = cls(buses=lists["buses"], mappings=lists["mappings"], max_items=max_items,
                   max_mb=_number(d, "max_mb", 16.0, w, 0.1, 512) or 16.0,
                   hold_ms=_number(d, "hold_ms", 250.0, w, 0, 10_000) or 0.0,
                   max_s=_number(d, "max_s", 86400.0, w, 0, 30 * 86400.0) or 0.0,
                   rules=[Rule.from_dict(r, f"timeline.rules[{i}]") for i, r in enumerate(rules)],
                   label=_text(d, "label", "timeline", w, 64))
        for i, rule in enumerate(spec.rules):
            rule.id = f"r{i + 1}"
            if rule.kind == "serial" and rule.mapping not in spec.mappings:
                raise JobError("bad-request", f"timeline.rules[{i}].mapping is not a source "
                               "of the timeline.")
            if rule.kind == "can" and rule.bus not in spec.buses:
                raise JobError("bad-request", f"timeline.rules[{i}].bus is not a source of "
                               "the timeline.")
            if rule.capture is not None and rule.capture_bus and \
                    rule.capture_bus not in spec.buses:
                raise JobError("bad-request", f"timeline.rules[{i}].capture_bus is not a "
                               "source of the timeline.")
        return spec

    def to_dict(self) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in self.KEYS}
        d["rules"] = [r.to_dict() for r in self.rules]
        return d


class Timeline:
    """See the module docstring. Not a job of one bus (it spans buses and mappings), with
    the same face as jobs.Job: id, kind, user, state (starting, running, done, cancelled,
    error), status(), stop() (done), cancel() (cancelled), wait(). Reading: items(after,
    limit) -> {items, first_seq, last_seq, dropped}; window(); export(out, fmt, ...). The
    data stay readable after it ended."""

    kind = "timeline"
    TICK_S = 0.05
    ITEM_BYTES = 550         # what an item costs besides its data, roughly (measured: 582
    #                          bytes for a CAN frame of 8 bytes)
    PORT_FRAMES = 200_000    # frames a bus's port holds for the thread

    def __init__(self, spec: TimelineSpec, hubs: dict[str, Any], supervisor: Any, loop: Any,
                 *, user: str, role: str = "viewer", peer: str = "",
                 records: Optional[RecordManager] = None,
                 resolve: Optional[Callable[[str], Any]] = None) -> None:
        self.id = f"l{next(_timeline_ids)}"
        self.user = user
        self.role = role if role in ROLE_RANK else "viewer"
        self.peer = peer
        self.spec = spec
        self.hubs = dict(hubs)
        self.supervisor = supervisor
        self.loop = loop
        self.records = records
        self.resolve = resolve or (records.can.hub if records is not None else None)
        self.state = "starting"
        self.error: Optional[dict[str, str]] = None
        self.created = time.time()
        self.started = 0.0
        self.ended = 0.0
        self.end_reason = ""
        self.stopped_by = ""
        self._done = threading.Event()
        self._ports: dict[str, HubPort] = {}               # bus id -> its port (while open)
        self._port_lost: dict[str, int] = {}
        self.taps: dict[str, SerialTap] = {}
        self._tap_dropped: dict[str, int] = {}
        self._matchers: dict[str, TextMatcher] = {}
        self._link: dict[str, str] = {}
        self._tests: dict[str, Callable[[Frame], Optional[str]]] = {}
        self._fired_at: dict[str, float] = {}
        self._pending: list[Item] = []
        self._lock = threading.Lock()
        self._final: deque[tuple[int, Item, bool]] = deque()
        self._bytes = 0
        self._seq = 0
        self._last_ts = 0
        self.dropped = 0               # items that went for the bound
        self.late = 0
        self.lost: dict[str, int] = {}  # per source: frames / bytes its port had to drop
        self.counts: dict[str, int] = {}
        self._quit = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._started_mono = 0.0
        self._next_check = 0.0
        self._cancelled = False

    # ------------------------------------------------------------------ the job's face
    @property
    def finished(self) -> bool:
        return self.state in FINISHED

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._done.wait(timeout)

    def status(self) -> dict[str, Any]:
        """As jobs.Job.status(): id, kind, bus ("" : it has several), user, state, times,
        params (the spec), result (sources, counts, what it holds), summary, error."""
        end = self.ended or time.time()
        return {"id": self.id, "kind": self.kind, "bus": "", "buses": list(self.spec.buses),
                "mappings": list(self.spec.mappings), "user": self.user, "role": self.role,
                "peer": self.peer, "state": self.state, "verdict": None,
                "created": self.created, "started": self.started or None,
                "ended": self.ended or None,
                "elapsed_s": round(end - self.started, 3) if self.started else 0.0,
                "progress": {"done": self._seq, "total": None, "percent": None},
                "params": self.spec.to_dict(), "result": self._details(),
                "summary": "", "error": dict(self.error) if self.error else None}

    def _set_state(self, state: str, error: Optional[dict[str, str]] = None) -> None:
        self.state = state
        if error is not None:
            self.error = error
        if state in FINISHED:
            self.ended = time.time()
            self._done.set()

    # ------------------------------------------------------------------ life
    def start(self) -> Timeline:
        for rule in self.spec.rules:
            if rule.kind == "serial":
                try:
                    self._matchers[rule.id] = TextMatcher(rule.pattern, regex=rule.regex,
                                                          direction=rule.direction)
                except ValueError as e:
                    raise JobError("bad-request", f"rule {rule.id}: {e}") from None
                except RegexUnavailable as e:
                    raise JobError("unavailable", f"rule {rule.id}: {e}") from None
            elif rule.trigger is not None:
                test = rule.trigger.frame_test(rule.bus)
                if test is not None:
                    self._tests[rule.id] = test
        for bid, hub in self.hubs.items():
            self._attach(bid, hub)
        for mid in self.spec.mappings:
            self.taps[mid] = SerialTap(self.supervisor, self.loop, mid).start()
        self._started_mono = time.monotonic()
        self.started = time.time()
        self._set_state("running")
        self._thread = threading.Thread(target=self._run, name=f"can-timeline-{self.id}",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self, user: str = "") -> None:
        """Ends it (done); what it holds stays readable."""
        if user:
            self.stopped_by = user
        self.end_reason = self.end_reason or (f"stopped by {user}" if user else "stopped")
        self._quit.set()

    def cancel(self, user: str = "") -> None:
        self._cancelled = True
        self.stop(user)

    def _attach(self, bid: str, hub: Any) -> None:
        self._ports[bid] = HubPort(hub, user=self.user, role=self.role, peer=self.peer,
                                   kind="job", may_tx=False, want_own=True, want_errors=True,
                                   max_frames=self.PORT_FRAMES)
        self._port_lost[bid] = 0
        link = getattr(hub, "link", None)
        state = getattr(link(), "state", "") if link is not None else ""
        self._link[bid] = state if state in STATES else ""

    def _detach_all(self) -> None:
        for port in list(self._ports.values()):
            try:
                port.close()
            except Exception:
                pass
        self._ports.clear()
        for tap in self.taps.values():
            tap.stop()

    # ------------------------------------------------------------------ the thread
    def _run(self) -> None:
        error = None
        try:
            for matcher in self._matchers.values():
                matcher.open()
            while not self._quit.wait(self.TICK_S):
                self._step()
                if self.spec.max_s and time.monotonic() - self._started_mono >= self.spec.max_s:
                    self.end_reason = "max_s reached"
                    break
            self._step(final=True)
        except Exception as e:
            error = {"code": "internal", "detail": str(e) or type(e).__name__}
        finally:
            self._detach_all()
            for matcher in self._matchers.values():
                matcher.close()
            self.hubs = {}      # (a hub that stopped meanwhile goes, with its ring)
        if error is not None:
            self._set_state("error", error)
        else:
            self._set_state("cancelled" if self._cancelled else "done")

    def _step(self, final: bool = False) -> None:
        new: list[Item] = []
        for bid, port in list(self._ports.items()):
            source = f"can:{bid}"
            for entry in port.take(0):
                if entry[0] == "frames":
                    if entry[1]:
                        self._can_frames(bid, source, entry[1], new)
                elif entry[1] == "closed":
                    new.append(Item(time.time_ns(), source, "mark", "", None, b"",
                                    "the CAN bus stopped"))
                    self._ports.pop(bid, None)
                elif entry[1] == "state":
                    state = (entry[2].get("link") or {}).get("state") or ""
                    if state in STATES:
                        self._state_seen(bid, state, time.time_ns(), new)
            dropped = port.lost - self._port_lost.get(bid, 0)
            if dropped:
                self._port_lost[bid] = port.lost
                self.lost[source] = self.lost.get(source, 0) + dropped
                new.append(Item(time.time_ns(), source, "lost", "", None, b"",
                                f"{dropped} frame(s) not taken (the timeline could not keep "
                                "up)"))
        for mid, tap in self.taps.items():
            source = f"serial:{mid}"
            for ts, direction, data in tap.take():
                d = "rx" if direction == FROM_DEVICE else "tx"
                new.append(Item(ts, source, "data", d, None, data,
                                data.decode("utf-8", "replace")))
                self.counts[source] = self.counts.get(source, 0) + 1
                for rule in self.spec.rules:
                    if rule.kind == "serial" and rule.mapping == mid:
                        matcher = self._matchers[rule.id]
                        for line in matcher.feed(direction, data):
                            self._fire(rule, ts, f"{mid}: {line}", new,
                                       matcher.describe(mid, direction, line))
                        notice = matcher.notice()
                        if notice:
                            new.append(Item(ts, source, "mark", "", None, b"",
                                            f"{rule.label or rule.id}: {notice}"))
            dropped = tap.dropped - self._tap_dropped.get(mid, 0)
            if dropped:
                self._tap_dropped[mid] = tap.dropped
                self.lost[source] = self.lost.get(source, 0) + dropped
                new.append(Item(time.time_ns(), source, "lost", "", None, b"",
                                f"{dropped} byte(s) not taken (the timeline could not keep up)"))
        self._check_hubs()
        self._place(new, final)

    def _can_frames(self, bid: str, source: str, frames: list[Frame], new: list[Item]) -> None:
        self.counts[source] = self.counts.get(source, 0) + len(frames)
        rules = [r for r in self.spec.rules if r.kind == "can" and r.bus == bid]
        for f in frames:
            new.append(Item(f.ts, source, "frame", "tx" if f.flags & F_TX else "rx", f, b"",
                            ""))
            if f.can_id & CAN_ERR_FLAG:
                state = reported_state(f.can_id, f.data)
                if state:
                    self._state_seen(bid, state, f.ts, new)
            for rule in rules:
                test = self._tests.get(rule.id)
                hit = test(f) if test is not None else None
                if hit:
                    self._fire(rule, f.ts, hit, new)

    def _state_seen(self, bid: str, state: str, ts: int, new: list[Item]) -> None:
        before = self._link.get(bid, "")
        self._link[bid] = state
        if state == before:
            return
        for rule in self.spec.rules:
            t = rule.trigger
            if rule.kind != "can" or rule.bus != bid or t is None or t.kind != "state":
                continue
            if (not before and not t.states) or (t.states and state not in t.states):
                continue
            self._fire(rule, ts, f"bus state {state}", new)

    def _fire(self, rule: Rule, ts: int, detail: str, new: list[Item],
              public: Optional[str] = None) -> None:
        """`public`: the detail as a capture may show it (its bus's viewers, the log; the
        timeline and the trace files are not for viewers)."""
        now = time.monotonic()
        if now - self._fired_at.get(rule.id, -1e9) < rule.holdoff_ms / 1000:
            return
        self._fired_at[rule.id] = now
        rule.fired += 1
        rule.last_fired = str(ts)
        text = f"{rule.label or rule.id}: {detail}"
        if rule.mark:
            targets = rule.mark
        elif rule.kind == "serial":
            targets = [f"can:{b}" for b in self.spec.buses] or [f"serial:{rule.mapping}"]
        else:
            targets = [f"serial:{m}" for m in self.spec.mappings] or [f"can:{rule.bus}"]
        for target in targets:
            new.append(Item(ts, target, "mark", "", None, b"", text))
        if rule.annotate:
            for target in targets:
                if target.startswith("serial:"):
                    self._annotate(target[len("serial:"):], f"CAN timeline mark: {text}")
        if rule.capture is not None:
            self._start_captures(rule, ts, text if public is None else
                                 f"{rule.label or rule.id}: {public}")

    def _annotate(self, mapping_id: str, text: str) -> None:
        def note() -> None:
            runner = self.supervisor.get_runner(mapping_id) if self.supervisor else None
            tracer = getattr(runner, "tracer", None)
            if tracer is not None and getattr(tracer, "active", False):
                tracer.annotate(text)
        if self.loop is not None:
            _call_in_loop(self.loop, note)

    def _start_captures(self, rule: Rule, ts: int, text: str) -> None:
        records = self.records
        if records is None or rule.capture is None:
            return
        buses = [rule.capture_bus] if rule.capture_bus else list(self.spec.buses)
        for bid in buses:
            spec = dict(rule.capture)
            spec["start"] = {"kind": "external", "note": text[:200]}
            try:
                job = records.capture(bid, spec, user=self.user, role=self.role,
                                      peer=self.peer, wait=False)   # (its own thread)
            except JobError as e:
                why = f"{bid}: {e.code}"
                rule.refused[why] = rule.refused.get(why, 0) + 1
                continue
            job.fire("timeline", text, ts=ts)
            rule.captures = [*rule.captures[1 - CAPTURES_KEPT:], job.id]

    def _check_hubs(self) -> None:
        """A bus whose hub started afresh: take its frames again."""
        now = time.monotonic()
        if now < self._next_check or self.resolve is None:
            return
        self._next_check = now + 1.0
        for bid in self.spec.buses:
            hub = self.resolve(bid)
            held = self._ports.get(bid)
            if hub is None or getattr(hub, "state", "") == "stopped" or \
                    (held is not None and held.hub is hub):
                continue
            if held is not None:
                try:
                    held.close()
                except Exception:
                    pass
            self._attach(bid, hub)
            self.hubs[bid] = hub

    def _place(self, new: list[Item], final: bool) -> None:
        """New items into the pending ones; those older than hold_ms go to the time line."""
        if new:
            new.sort(key=lambda it: it.ts)
            pending = self._pending + new
            pending.sort(key=lambda it: it.ts)
            self._pending = pending
        if not self._pending:
            return
        cut = time.time_ns() - int(self.spec.hold_ms * 1e6)
        pending = self._pending
        n = len(pending) if final else next((i for i, it in enumerate(pending) if it.ts > cut),
                                             len(pending))
        if not n:
            return
        out, self._pending = pending[:n], pending[n:]
        limit_bytes = int(self.spec.max_mb * 1024 * 1024)
        with self._lock:
            for it in out:
                late = it.ts < self._last_ts
                if late:
                    self.late += 1
                else:
                    self._last_ts = it.ts
                self._seq += 1
                self._final.append((self._seq, it, late))
                self._bytes += self.ITEM_BYTES + len(it.data) + len(it.text)
            while self._final and (len(self._final) > self.spec.max_items
                                   or self._bytes > limit_bytes):
                _s, old, _l = self._final.popleft()
                self._bytes -= self.ITEM_BYTES + len(old.data) + len(old.text)
                self.dropped += 1

    # ------------------------------------------------------------------ reading
    def items(self, after: int = 0, limit: int = 1000,
              sources: Optional[list[str]] = None) -> dict[str, Any]:
        """Items with seq > after (oldest first, at most limit) as JSON, and the bounds of
        what the time line holds: first_seq > after + 1 means some were dropped since."""
        limit = max(0, min(int(limit), 10_000))
        with self._lock:
            final = self._final
            first = final[0][0] if final else self._seq + 1
            start = max(0, after - first + 1)
            # (islice: a deque's item by its index is a walk from an end each time)
            rest = itertools.islice(final, start, None)
            found = list(itertools.islice(
                rest if sources is None else (e for e in rest if e[1].source in sources),
                limit))
            last, dropped = self._seq, self.dropped
        return {"items": [item_json(seq, it, late) for seq, it, late in found],
                "first_seq": first, "last_seq": last, "dropped": dropped}

    def window(self, start_ns: int = 0, end_ns: int = 0,
               sources: Optional[list[str]] = None) -> list[tuple[int, Item, bool]]:
        with self._lock:
            return [(seq, it, late) for seq, it, late in self._final
                    if (not start_ns or it.ts >= start_ns) and (not end_ns or it.ts <= end_ns)
                    and (sources is None or it.source in sources)]

    def export(self, out: Any, fmt: str = "text", *, start_ns: int = 0, end_ns: int = 0,
               sources: Optional[list[str]] = None) -> int:
        """A window of the time line into `out` (a path, or a binary file left open) as
        text (one line per item), CSV (CSV_COLUMNS) or JSON (an array of items()'s
        objects). Returns how many items. Blocking (a worker thread)."""
        if fmt not in EXPORT_FORMATS:
            raise JobError("bad-request", f"format must be one of {', '.join(EXPORT_FORMATS)}.")
        rows = self.window(start_ns, end_ns, sources)
        own = isinstance(out, (str, os.PathLike))
        f: Any = open(out, "wb") if own else out
        try:
            text = _Utf8Writer(f)
            if fmt == "text":
                for _seq, it, _late in rows:
                    text.write(_item_text(it) + "\n")
            elif fmt == "csv":
                w = csv.writer(text, lineterminator="\n")
                w.writerow(CSV_COLUMNS)
                for seq, it, _late in rows:
                    j = item_json(seq, it)
                    cell = j.get("text", "")
                    if cell[:1] in ("=", "+", "-", "@"):
                        cell = "'" + cell
                    w.writerow([seq, j["ts"], it.source, it.kind, j.get("dir", ""),
                                j.get("id", ""), j.get("len", ""), j.get("data", ""), cell])
            else:
                text.write("[\n")
                for i, (seq, it, late) in enumerate(rows):
                    text.write((",\n" if i else "") + json.dumps(item_json(seq, it, late),
                                                                ensure_ascii=False))
                text.write("\n]\n")
        finally:
            if own:
                f.close()
        return len(rows)

    def _details(self) -> dict[str, Any]:
        with self._lock:
            held = {"items": len(self._final), "first_seq": self._final[0][0]
                    if self._final else self._seq + 1, "last_seq": self._seq,
                    "bytes": self._bytes, "dropped": self.dropped, "late": self.late}
        sources = [{"source": f"can:{b}", "attached": b in self._ports}
                   for b in self.spec.buses]
        sources += [{"source": f"serial:{m}", "attached": t.attached, "attaches": t.attaches}
                    for m, t in self.taps.items()]
        return {"sources": sources, "counts": dict(self.counts), "lost": dict(self.lost),
                "end_reason": self.end_reason, "stopped_by": self.stopped_by, **held}
