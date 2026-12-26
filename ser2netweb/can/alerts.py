"""Alerts of a CAN bus: rules on its state and its decoded signals, raised and cleared with
hysteresis, logged in the bus's log and sent through the notifications (notify.Notifier.emit,
the path the mappings' alarms take: events "can_alert" and "can_alert_cleared", one key per
rule, so the Notifier's repeat interval and per-minute limit hold for them too).

Rules (config: alerts.rules, all off while alerts.enabled is not true):
  * bus_off        - the adapter is bus-off, or was since the step before (it restarts by
                     itself after bus.restart_ms; with a delay_s only one that lasts);
  * error_passive  - it is error passive (or bus-off), or a counter is at 128 or more;
  * silent         - no frame from another node for `seconds` while the bus runs;
  * id_missing     - an identifier has not come for `periods` times its period
                     (`period_ms`, else as measured; with period_ms also one that never came);
  * signal         - a decoded signal is above / below `value`, outside / inside low..high,
                     equal to `value`, or changes (by more than `value`); `hysteresis`: how
                     far it must come back before the alert clears;
  * error_rate     - error frames per second, over the last `seconds`, above `rate`.
A rule is raised when its condition has held for `delay_s` and cleared when it has been
gone for `clear_s` (a change: when nothing changed for clear_s, at least 1 s). Signals are
judged on every decoded frame (a one-frame spike counts), the bus state every STEP_S.

Rate limits: a rule says what it is at most once per `repeat_s`; what happens in between
is summed up in the next report (the state then, and how many changes there were), so a
rule that flaps reports at that pace and never leaves a cleared alert unreported. In all
at most alerts.max_per_minute reports per bus a minute; more wait for the next minute.

A raised alert that was reported stays raised until its end is reported too: over a change
of its rule (as long as it still watches the same thing), and over a new start of the bus
(hand_over(): the bus's next engine goes on with it; a bus that is switched off or deleted
reports no end by that). A rule that is removed, switched off
or watches something else now, and the alerts switched off (end_raised()), report theirs as
over, with that reason."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import threading
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Callable, Iterable, NamedTuple, Optional

from .config import AlertRule, CanAlerts, CanBusConfig
from .frame import fmt_id, parse_id

if TYPE_CHECKING:
    from .hub import CanHub
    from .signals import BusSignals, SignalUpdate

EVENT_RAISED = "can_alert"
EVENT_CLEARED = "can_alert_cleared"
STEP_S = 0.5
CHANGE_HOLD_S = 1.0     # a change alert stays raised at least this long
_HUB_KINDS = ("bus_off", "error_passive", "silent", "id_missing", "error_rate")

Emit = Callable[[str, str, str, str], Any]   # Notifier.emit(event, key, name, detail)


class AlertEvent(NamedTuple):
    event: str          # EVENT_RAISED | EVENT_CLEARED
    key: str            # "can:<bus id>:<rule id>"
    bus: str            # the bus's name
    detail: str
    rule: str           # the rule's id


class _State:
    """What the engine keeps about one rule."""

    def __init__(self, rule: AlertRule) -> None:
        self.rule = rule
        self.active = False
        self.since = 0.0                 # when it was raised (time.time())
        self.holding: Optional[float] = None   # the condition holds since (clock)
        self.gone: Optional[float] = None      # ... is gone since
        self.cond: Optional[bool] = None       # what it was last judged (None: unknown)
        self.notified = False            # the state last reported
        self.last_sent = -math.inf       # clock
        self.changes = 0                 # raised + cleared since the last report
        self.transitions = 0
        self.sent = 0
        self.text = ""                   # the detail of the last judgement
        self.raised_text = ""            # ... when it was raised last
        self.latched = False             # raised since the last report (a spike counts)
        self.value: Any = None           # what was measured last
        self.prev: Optional[float] = None    # change: the value before
        self.last_change: Optional[float] = None
        self.samples: deque[tuple[float, int]] = deque()   # error_rate: (clock, errors)
        self.bus_offs: Optional[int] = None    # bus_off: those the hub had counted last
        self.can_id: Optional[int] = None
        self.waiting = False             # a report of it waits for the minute (counted once)
        if rule.kind == "id_missing":
            with contextlib.suppress(ValueError):
                self.can_id = parse_id(rule.can_id)

    def carried(self, rule: AlertRule) -> _State:
        """The state of `rule`, its settings changed or its bus started afresh, with what
        was reported of it; what was measured starts anew."""
        st = _State(rule)
        for name in ("active", "since", "notified", "last_sent", "changes", "transitions",
                     "sent", "text", "raised_text", "latched", "last_change"):
            setattr(st, name, getattr(self, name))
        return st


def _same_subject(a: AlertRule, b: AlertRule) -> bool:
    """Whether two versions of a rule watch the same thing (their limits may differ)."""
    return (a.kind, a.can_id if a.kind == "id_missing" else "",
            (a.message, a.signal, a.op) if a.kind == "signal" else ()) == \
        (b.kind, b.can_id if b.kind == "id_missing" else "",
         (b.message, b.signal, b.op) if b.kind == "signal" else ())


class AlertEngine:
    """The alerts of one bus. `emit`: Notifier.emit (on the event loop; None: logged
    only); `signals`: the bus's BusSignals for signal rules; `clock`: monotonic seconds
    (tests); `raised`: what the bus's engine before it handed over (hand_over())."""

    def __init__(self, hub: CanHub, bus: Optional[CanBusConfig] = None, *,
                 signals: Optional[BusSignals] = None, emit: Optional[Emit] = None,
                 log: Optional[logging.Logger] = None,
                 clock: Callable[[], float] = time.monotonic,
                 raised: Iterable[_State] = ()) -> None:
        self.hub = hub
        self.signals = signals
        self.emit = emit
        self.log = log or hub.log
        self.clock = clock
        self._lock = threading.Lock()
        self._rules: dict[str, _State] = {st.rule.id: st.carried(st.rule) for st in raised}
        # reported as raised, their rules gone: (the state, why) of the "over" to report
        self._ended: list[tuple[_State, str]] = []
        self._by_message: dict[str, list[_State]] = {}
        self._cfg = CanAlerts()
        self._sent: deque[float] = deque()      # report times, for max_per_minute
        self._held = 0                          # reports that waited for the minute
        self._rx: Optional[int] = None
        self._rx_changed = clock()
        self._rx_seen = False                   # a frame came since the bus runs (again)
        self._running_since: Optional[float] = None
        self._task: Optional[asyncio.Task[None]] = None
        self.configure(bus or hub.bus)
        if signals is not None:
            signals.add_listener(self._on_updates)

    # ------------------------------------------------------------------ settings
    def configure(self, bus: CanBusConfig) -> None:
        """New settings: a rule that did not change keeps its state, a changed one what was
        reported of it; one that is gone reports its end."""
        cfg = bus.alerts
        with self._lock:
            self._cfg = cfg
            old = self._rules
            rules: dict[str, _State] = {}
            ended: dict[str, str] = {}
            if cfg.enabled is True:
                for rule in cfg.rules:
                    if not rule.enabled:
                        continue
                    st = old.get(rule.id)
                    if st is None:
                        st = _State(rule)
                    elif st.rule != rule:
                        if st.notified and _same_subject(st.rule, rule):
                            st = st.carried(rule)
                        else:
                            ended[rule.id] = "the rule was changed"
                            st = _State(rule)
                    rules[rule.id] = st
            off = "the rule was removed or switched off" if cfg.enabled is True \
                else "the alerts were switched off"
            self._ended += [(st, ended.get(rid, off)) for rid, st in old.items()
                            if st.notified and (rid in ended or rid not in rules)]
            self._rules = rules
            by_message: dict[str, list[_State]] = {}
            for st in rules.values():
                if st.rule.kind == "signal":
                    by_message.setdefault(st.rule.message, []).append(st)
            self._by_message = by_message

    @property
    def enabled(self) -> bool:
        return bool(self._rules)

    # ------------------------------------------------------------------ judging
    def _advance(self, st: _State, cond: Optional[bool], now: float) -> None:
        """The rule's state after the condition was judged `cond` at `now`."""
        st.cond = cond
        if cond is None:
            return
        r = st.rule
        if cond:
            st.gone = None
            if not st.active:
                if st.holding is None:
                    st.holding = now
                if now - st.holding >= r.delay_s or r.op == "change" and r.kind == "signal":
                    st.active, st.since = True, time.time()
                    st.latched, st.raised_text = True, st.text
                    st.changes += 1
                    st.transitions += 1
        else:
            st.holding = None
            if st.active:
                if st.gone is None:
                    st.gone = now
                hold = max(r.clear_s, CHANGE_HOLD_S) if (r.kind == "signal"
                                                          and r.op == "change") else r.clear_s
                if now - st.gone >= hold:
                    st.active = False
                    st.changes += 1
                    st.transitions += 1

    def _signal_cond(self, st: _State, v: float, now: float) -> bool:
        r = st.rule
        h = r.hysteresis if st.active else 0.0
        if r.op == "above":
            return v > r.value - h
        if r.op == "below":
            return v < r.value + h
        if r.op == "outside":
            return v < r.low + h or v > r.high - h
        if r.op == "inside":
            return r.low - h <= v <= r.high + h
        if r.op == "equal":
            return abs(v - r.value) <= max(h, 1e-9 * max(1.0, abs(r.value)))
        # change
        prev, st.prev = st.prev, v
        if prev is not None and abs(v - prev) > r.value and v != prev:
            st.last_change = now
            return True
        return False

    def _on_updates(self, updates: list[SignalUpdate]) -> None:
        """The decoder's thread: every decoded frame of a message a rule watches."""
        by_message = self._by_message
        if not by_message:
            return
        now = self.clock()
        with self._lock:
            for u in updates:
                states = by_message.get(u.message.name)
                if not states:
                    continue
                for st in states:
                    found = next(((sig, value) for sig, _raw, value in u.values
                                  if sig.name == st.rule.signal), None)
                    if found is None:
                        continue
                    sig, value = found
                    v = float(value)
                    if not math.isfinite(v):
                        continue
                    st.value = value
                    cond = self._signal_cond(st, v, now)
                    unit = f" {sig.unit}" if sig.unit else ""
                    st.text = f"{st.rule.message}.{st.rule.signal} = {v:g}{unit}"
                    self._advance(st, cond, now)

    def step(self, now: Optional[float] = None) -> list[AlertEvent]:
        """Judges the rules on the bus's state, moves the time-based ones on, and returns
        the reports that are due (rate limits applied); deliver() sends them."""
        now = self.clock() if now is None else now
        with self._lock:
            rules = list(self._rules.values())
        if not rules:
            return self._due([], now) if self._ended else []
        snap: Optional[dict[str, Any]] = None
        if any(st.rule.kind in _HUB_KINDS for st in rules):
            snap = self.hub.snapshot()
        ids: dict[int, dict[str, Any]] = {}
        wanted = [st.can_id for st in rules if st.can_id is not None]
        if wanted:
            ids = {e["can_id"]: e for e in self.hub.ids(only=wanted)}
        running = snap is not None and snap.get("state") == "running"
        if snap is not None:
            if running and self._running_since is None:
                self._running_since, self._rx_seen = now, False
            elif not running:
                self._running_since = None
            rx = int((snap.get("totals") or {}).get("rx") or 0)
            if running and rx != (self._rx or 0):
                self._rx_seen = True
            if rx != self._rx or not running:
                self._rx, self._rx_changed = rx, now
        with self._lock:
            for st in rules:
                kind = st.rule.kind
                if kind == "signal":
                    if st.rule.op == "change":
                        self._advance(st, False if st.last_change is not None else None, now)
                    else:
                        self._advance(st, st.cond, now)
                elif snap is not None:
                    self._advance(st, self._hub_cond(st, snap, ids, running, now), now)
            return self._due(rules, now)

    def _hub_cond(self, st: _State, snap: dict[str, Any], ids: dict[int, dict[str, Any]],
                  running: bool, now: float) -> Optional[bool]:
        r = st.rule
        link = snap.get("link") or {}
        state, tec, rec = link.get("state"), link.get("tec"), link.get("rec")
        if r.kind in ("bus_off", "error_passive"):
            short = 0      # bus-offs since the step before, over already
            if running and r.kind == "bus_off":
                n = int(((snap.get("totals") or {}).get("error_classes") or {}).get(
                    "bus-off") or 0)
                if st.bus_offs is not None and state != "bus-off" and not r.delay_s:
                    short = n - st.bus_offs
                st.bus_offs = n
            if not running or state in (None, "unknown", "stopped") and short <= 0:
                return None
            counts = f"TEC {tec}, REC {rec}" if tec is not None else "no error counters"
            st.value = state
            st.text = f"{state} ({counts})"
            if r.kind == "bus_off":
                if short > 0:
                    st.value = "bus-off"
                    st.text = f"bus-off, restarted by itself ({state} now, {counts})"
                return state == "bus-off" or short > 0
            high = any(isinstance(c, int) and c >= 128 for c in (tec, rec))
            return state in ("error-passive", "bus-off") or high
        if r.kind == "silent":
            if not running:
                return None
            quiet = now - self._rx_changed
            if st.active and quiet < r.seconds and not self._rx_seen:
                return None    # (the bus runs again: a raised one stays until a frame comes)
            st.value = round(quiet, 1)
            st.text = (f"no frame from the bus for {quiet:.0f} s" if quiet >= r.seconds
                       else "frames from the bus")
            return quiet >= r.seconds
        if r.kind == "id_missing":
            if not running or st.can_id is None:
                return None
            e = ids.get(st.can_id)
            period = r.period_ms or (e.get("period_avg_ms") if e else None)
            if not period:
                return None
            limit = r.periods * period
            if e is None:
                age = (now - (self._running_since or now)) * 1000.0
                if st.active and age <= limit:
                    return None    # (the bus runs again: a raised one stays until it comes)
                st.text = f"{fmt_id(st.can_id)} has not come since the bus runs"
            else:
                age = float(e.get("age_ms") or 0.0)
                st.text = f"{fmt_id(st.can_id)} last came {age:.0f} ms ago"
            st.value = round(age, 1)
            st.text += f" (period {period:g} ms, {r.periods:g} missed)"
            return age > limit
        if r.kind == "error_rate":
            errors = int((snap.get("totals") or {}).get("errors") or 0)
            st.samples.append((now, errors))
            window = max(0.5, r.seconds)
            while len(st.samples) > 2 and now - st.samples[1][0] >= window:
                st.samples.popleft()
            t0, e0 = st.samples[0]
            if now - t0 < min(1.0, window) or not running:
                return None
            # (over the whole of the rule's time, also before it has passed: a few error
            # frames right after the start are no rate yet, a storm is above it soon)
            span = max(now - t0, window)
            rate = (errors - e0) / span
            above = rate > r.rate - (r.hysteresis if st.active else 0.0)
            if st.active and not above and now - t0 < window:
                return None    # (measured anew: a raised one stays until the time is over)
            st.value = round(rate, 2)
            st.text = f"{rate:.1f} error frames/s over {span:.0f} s"
            return above
        return None

    # ------------------------------------------------------------------ reporting
    def _due(self, rules: list[_State], now: float) -> list[AlertEvent]:
        out = []
        limit = max(1, int(self._cfg.max_per_minute or 1))
        while self._sent and now - self._sent[0] >= 60.0:
            self._sent.popleft()
        bus = self.hub.bus
        while self._ended and len(self._sent) < limit:
            self._sent.append(now)
            out.append(self._over(*self._ended.pop(0)))
        for st, _why in self._ended:
            self._hold(st)
        for st in rules:
            # (raised and over again since the last report: the raise is reported first)
            target = True if st.latched and not st.notified else st.active
            if target == st.notified:
                st.waiting = False
                continue
            if now - st.last_sent < st.rule.repeat_s:
                continue
            if len(self._sent) >= limit:
                self._hold(st)
                continue
            self._sent.append(now)
            st.last_sent, st.notified, st.latched = now, target, False
            st.waiting = False
            st.sent += 1
            more = st.changes - 1 if target == st.active else st.changes - 2
            st.changes = 0 if target == st.active else 1
            out.append(AlertEvent(EVENT_RAISED if target else EVENT_CLEARED,
                                  f"can:{bus.id}:{st.rule.id}", bus.label(),
                                  self._detail(st, target, more), st.rule.id))
        return out

    def _hold(self, st: _State) -> None:
        """A report that waits for the minute: counted once."""
        if not st.waiting:
            st.waiting = True
            self._held += 1

    def _over(self, st: _State, why: str) -> AlertEvent:
        """The end of a raised alert whose rule is gone."""
        bus = self.hub.bus
        return AlertEvent(EVENT_CLEARED, f"can:{bus.id}:{st.rule.id}", bus.label(),
                          f"{st.rule.name.strip() or _describe(st.rule)}: over ({why})",
                          st.rule.id)

    def end_raised(self, bus: CanBusConfig) -> None:
        """The alerts are switched off (`bus`: the settings that say so): what was reported
        as raised is reported as over, now."""
        self.configure(bus)
        with self._lock:
            ended, self._ended = self._ended, []
        self.deliver([self._over(st, why) for st, why in ended])

    def hand_over(self) -> list[_State]:
        """The bus stops: ends the judging at once and returns what was reported as raised,
        for the engine of the bus's next start."""
        if self._task is not None:
            self._task.cancel()
        with self._lock:
            return [st for st in self._rules.values() if st.notified] + \
                [st for st, _why in self._ended]

    def _detail(self, st: _State, raised: bool, more: int) -> str:
        r = st.rule
        what = r.name.strip() or _describe(r)
        shown = st.raised_text if raised else st.text
        text = f"{what}: {shown}" if shown else what
        if not raised:
            text = f"{what}: over" + (f" ({shown})" if shown else "")
        if more > 0:
            text += f" ({more} more change(s) since the last report)"
        return text

    def deliver(self, events: list[AlertEvent]) -> None:
        """Logs the reports in the bus's log and hands them to the notifications."""
        for e in events:
            if e.event == EVENT_RAISED:
                self.log.warning("CAN bus %s: alert raised: %s", e.bus, e.detail)
            else:
                self.log.info("CAN bus %s: alert cleared: %s", e.bus, e.detail)
            if self.emit is not None:
                try:
                    self.emit(e.event, e.key, e.bus, e.detail)
                except Exception:
                    self.log.exception("CAN bus %s: an alert could not be handed to the "
                                       "notifications", e.bus)

    # ------------------------------------------------------------------ running
    async def run(self, interval: float = STEP_S) -> None:
        """Judges and reports every `interval` seconds (on the event loop: emit needs it)."""
        while True:
            try:
                self.deliver(self.step())
            except Exception:
                self.log.exception("CAN bus %s: judging the alerts failed",
                                   self.hub.bus.label())
            await asyncio.sleep(interval)

    def start(self) -> None:
        """Starts run() as a task of the running event loop."""
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(
                self.run(), name=f"can-alerts-{self.hub.bus.id}")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self.signals is not None:
            self.signals.remove_listener(self._on_updates)

    def active_count(self) -> int:
        """How many of the rules are raised now (the dashboard's summary, 3.10.0)."""
        with self._lock:
            return sum(1 for st in self._rules.values() if st.active)

    def snapshot(self) -> dict[str, Any]:
        """JSON-ready: per rule its state (active, since, what was measured last, the
        reports sent)."""
        with self._lock:
            rules = [{"id": st.rule.id, "name": st.rule.name, "kind": st.rule.kind,
                      "describe": _describe(st.rule), "active": st.active,
                      "since": st.since if st.active else None, "value": st.value,
                      "text": st.text, "known": st.cond is not None,
                      "transitions": st.transitions, "sent": st.sent}
                     for st in self._rules.values()]
            return {"enabled": bool(self._cfg.enabled is True), "rules": rules,
                    "held": self._held}


def _describe(r: AlertRule) -> str:
    """A rule in a few words (English, as the notifications' details)."""
    if r.kind == "bus_off":
        return "bus-off"
    if r.kind == "error_passive":
        return "error passive"
    if r.kind == "silent":
        return f"bus silent for {r.seconds:g} s"
    if r.kind == "id_missing":
        return f"{r.can_id} missing for {r.periods:g} periods"
    if r.kind == "error_rate":
        return f"more than {r.rate:g} error frames/s"
    what = f"{r.message}.{r.signal}"
    if r.op in ("above", "below"):
        return f"{what} {r.op} {r.value:g}"
    if r.op in ("outside", "inside"):
        return f"{what} {r.op} {r.low:g}..{r.high:g}"
    if r.op == "equal":
        return f"{what} = {r.value:g}"
    return f"{what} changes" + (f" by more than {r.value:g}" if r.value else "")
