"""Alerts of a CAN bus (ser2netweb/can/alerts.py).

Checked, with a stand-in hub and clock (exact times):
  * bus-off and error passive from the link state (delay_s before raising, clear_s before
    clearing, nothing while the state is unknown), a silent bus, an identifier missing for
    N periods (measured, or configured: also one that never came), the error frame rate
    with hysteresis;
  * signal rules judged on every decoded frame: above with hysteresis (a one-frame spike
    counts), outside a range, equal, a change (held at least a second), delay_s; below
    with hysteresis and inside a range (their texts); a signal the message lacks and an
    identifier with no period known are never judged; a notification channel or a step
    that fails is logged and the engine goes on;
  * rate limits: a rule reports at most once per repeat_s, a flap in between is summed up
    in the next report (and a cleared alert is never left unreported), at most
    max_per_minute reports per bus (the rest wait);
    a report that waits is counted once (`held`);
  * off by default; a rule that did not change keeps its state over a settings change;
  * a reported alert ends with a report too: its rule edited while it is raised (one
    "over" once the new limits say so, no second "raised"), removed, switched off or
    watching something else (over, with that reason), the bus started afresh
    (hand_over()), the alerts switched off (end_raised());
  * a raised "silent" stays raised when the adapter comes back, until a frame comes; the
    error frame rate is over the rule's whole time from the start (a storm still raises
    it early);
  * delivery: logged in the bus's log, handed to Notifier.emit as can_alert /
    can_alert_cleared with one key per rule and the bus's name; the events are opt-in
    notification events with a title and a Settings label;
and on the simulated bus: a bit-rate mismatch drives the adapter bus-off and the running
engine (an asyncio task) reports it.

No sockets. Run: python3 tests/can/test_can_alerts.py
"""
import asyncio
import copy
import logging
import os
import re
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._can_db import RATE, load_db, make_hub, wait

from ser2netweb import notify
from ser2netweb.can import signals as sg
from ser2netweb.can.alerts import EVENT_CLEARED, EVENT_RAISED, AlertEngine
from ser2netweb.can.config import CanBusConfig, ConfigError
from ser2netweb.can.decode import dbc
from ser2netweb.can.frame import Frame, TxRequest
from ser2netweb.can.hub import CollectSink
from ser2netweb.can.sim import SimBus, SimNode
from ser2netweb.config import NOTIFY_DEFAULT_EVENTS, NOTIFY_EVENTS, NotificationSettings

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeHub:
    """What the engine and BusSignals use of a hub."""

    def __init__(self, rules, **alerts):
        self.bus = CanBusConfig.from_dict({"id": "busabc123456", "name": "lab-can",
                                           "alerts": {"enabled": True, "rules": rules,
                                                      **alerts}})
        self.log = logging.getLogger("test_can_alerts")
        self.data_dir = ""
        self.snap = {"state": "running", "link": {"state": "error-active", "tec": 0, "rec": 0},
                     "totals": {"rx": 0, "errors": 0}}
        self.id_table = {}

    def snapshot(self):
        return self.snap

    def ids(self, only=None):
        return [dict(e, can_id=i) for i, e in self.id_table.items()
                if only is None or i in only]

    def open_session(self, *a, **kw):
        return SimpleNamespace(closed=False, kind="signals", id=1)

    def close_session(self, s, reason=""):
        s.closed = True

    def set_link(self, state, tec=0, rec=0):
        self.snap = dict(self.snap, link={"state": state, "tec": tec, "rec": rec})


def _engine(rules, **alerts):
    hub = FakeHub(rules, **alerts)
    clock = Clock()
    sent = []
    eng = AlertEngine(hub, emit=lambda *a: sent.append(a), clock=clock)
    return hub, clock, eng, sent


def _run(eng, clock, seconds, step=0.5):
    out = []
    end = clock.t + seconds
    while clock.t < end:
        clock.t = round(clock.t + step, 6)
        events = eng.step()
        eng.deliver(events)
        out += events
    return out


def test_bus_state_rules():
    rules = [{"id": "busoff000001", "kind": "bus_off", "delay_s": 1, "clear_s": 2,
              "repeat_s": 0},
             {"id": "passive00001", "kind": "error_passive", "repeat_s": 0},
             {"id": "silent000001", "kind": "silent", "seconds": 5, "repeat_s": 0},
             {"id": "missing00001", "kind": "id_missing", "can_id": "100", "periods": 3,
              "repeat_s": 0},
             {"id": "never0000001", "kind": "id_missing", "can_id": "18DAF110x",
              "period_ms": 1000, "periods": 2, "repeat_s": 0},
             {"id": "errrate00001", "kind": "error_rate", "rate": 2, "seconds": 2,
              "hysteresis": 1, "repeat_s": 0}]
    hub, clock, eng, sent = _engine(rules, max_per_minute=600)

    def run(seconds):
        return [(e.event, e.rule) for e in _run(eng, clock, seconds)]

    hub.snap["totals"] = {"rx": 1, "errors": 0}
    hub.id_table = {0x100: {"age_ms": 10.0, "period_avg_ms": 100.0}}
    assert run(1.5) == []
    # the identifier that never came (configured period 1 s, 2 periods): after 2 s
    assert run(1.5) == [(EVENT_RAISED, "never0000001")]
    assert "18DAF110x has not come since the bus runs" in sent[-1][3], sent[-1]
    # bus-off: raised after delay_s (1 s); error passive at once (bus-off counts)
    hub.set_link("bus-off", 256, 0)
    assert run(0.5) == [(EVENT_RAISED, "passive00001")]
    assert run(1.0) == [(EVENT_RAISED, "busoff000001")]
    assert "bus-off (TEC 256, REC 0)" in sent[-1][3] and sent[-1][2] == "lab-can"
    assert sent[-1][1] == "can:busabc123456:busoff000001"
    # unknown (the adapter missing): nothing changes
    hub.snap = dict(hub.snap, state="adapter-missing")
    assert run(3) == []
    hub.snap = dict(hub.snap, state="running", totals={"rx": 2, "errors": 0})
    hub.set_link("error-active")
    assert run(1.0) == [(EVENT_CLEARED, "passive00001")], "clear_s holds the bus-off"
    assert run(1.5) == [(EVENT_CLEARED, "busoff000001")]
    assert "over" in sent[-1][3]
    # error passive by a counter at 128
    hub.set_link("error-warning", 130, 0)
    assert run(0.5) == [(EVENT_RAISED, "passive00001")]
    hub.set_link("error-active")
    assert run(0.5) == [(EVENT_CLEARED, "passive00001")]
    # 100 missing: age above 3 periods of the measured 100 ms
    hub.id_table[0x100] = {"age_ms": 350.0, "period_avg_ms": 100.0}
    assert run(0.5) == [(EVENT_RAISED, "missing00001")]
    assert "100 last came 350 ms ago (period 100 ms, 3 missed)" in sent[-1][3], sent[-1]
    hub.id_table[0x100] = {"age_ms": 20.0, "period_avg_ms": 100.0}
    assert run(0.5) == [(EVENT_CLEARED, "missing00001")]
    # silent: no new frame for 5 s
    hub.snap = dict(hub.snap, totals={"rx": 3, "errors": 0})
    assert run(4.0) == [], eng.snapshot()
    assert run(1.5) == [(EVENT_RAISED, "silent000001")]
    assert "no frame from the bus for 5 s" in sent[-1][3], sent[-1]
    hub.snap = dict(hub.snap, totals={"rx": 10, "errors": 0})
    got = run(0.5)
    assert got == [(EVENT_CLEARED, "silent000001")], got
    # error frames: 3/s raises (above 2), 1.5/s keeps it (hysteresis 1), 0.5/s clears
    errors, got = 0.0, []
    for rate, steps in ((3.0, 8), (1.5, 8), (0.5, 12)):
        for _ in range(steps):
            errors += rate * 0.5
            hub.snap = dict(hub.snap, totals={"rx": hub.snap["totals"]["rx"] + 1,
                                              "errors": int(errors)})
            got.append((rate, run(0.5)))
    events = [(rate, e) for rate, es in got for e in es]
    assert events == [(3.0, (EVENT_RAISED, "errrate00001")),
                      (0.5, (EVENT_CLEARED, "errrate00001"))], events
    snap = eng.snapshot()
    assert snap["enabled"] and {r["id"] for r in snap["rules"]} == {r["id"] for r in rules}
    print("bus state: bus-off, error passive, silent, missing identifiers, error rate; "
          "delay and clear times  OK")


def test_short_bus_offs():
    """A bus-off the adapter left by itself between two looks is reported all the same."""
    hub, clock, eng, sent = _engine([
        {"id": "busoff000001", "kind": "bus_off", "repeat_s": 0},
        {"id": "longoff00001", "kind": "bus_off", "delay_s": 1, "repeat_s": 0}])

    def seen(n):
        hub.snap = dict(hub.snap, totals={"rx": 1, "errors": n, "error_classes": {"bus-off": n}})
        sent.clear()
        _run(eng, clock, 1.0)
        return [(e[0], e[1].rsplit(":", 1)[1]) for e in sent]
    assert seen(3) == [], "those before the engine started"
    for n in (4, 6):
        assert seen(n) == [(EVENT_RAISED, "busoff000001"), (EVENT_CLEARED, "busoff000001")], sent
        assert "restarted by itself (error-active now" in sent[0][3], sent[0]
    assert seen(0) == [], "the bus started afresh"
    assert seen(1) == [(EVENT_RAISED, "busoff000001"), (EVENT_CLEARED, "busoff000001")], sent
    print("bus-off: one that is over before the next look is reported (not with delay_s)  OK")


def _feed(sig, msg, values, ts=None):
    db = load_db()
    data = dbc.encode(db, msg, values, strict=False)
    m = db.message(msg)
    sig.feed([Frame(1, ts or time.time_ns(), 0, m.can_id, 0, len(data), data, 0)])


def test_signal_rules():
    rules = [{"id": "speedhigh001", "kind": "signal", "message": "Fast", "signal": "Speed",
              "op": "above", "value": 100, "hysteresis": 5, "repeat_s": 0},
             {"id": "levelrange01", "kind": "signal", "message": "Medium", "signal": "Level",
              "op": "outside", "low": 10, "high": 90, "repeat_s": 0, "name": "tank level"},
             {"id": "modechange01", "kind": "signal", "message": "Fast", "signal": "Mode",
              "op": "change", "repeat_s": 0},
             {"id": "flagequal001", "kind": "signal", "message": "Slow", "signal": "Flag",
              "op": "equal", "value": 1, "delay_s": 2, "repeat_s": 0}]
    hub, clock, eng, sent = _engine(rules, max_per_minute=600)
    sig = sg.BusSignals(hub)
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    eng.signals = sig
    sig.add_listener(eng._on_updates)

    def fired():
        return [(e[0], e[1].rsplit(":", 1)[1]) for e in sent]

    fast = {"Counter": 0, "Speed": 50, "Mode": 1, "Crc": 0}
    _feed(sig, "Fast", fast)
    _run(eng, clock, 0.5)
    assert fired() == []
    # a one-frame spike above 100 is caught
    _feed(sig, "Fast", dict(fast, Speed=130))
    _feed(sig, "Fast", dict(fast, Speed=50))
    _run(eng, clock, 1.0)
    assert fired() == [(EVENT_RAISED, "speedhigh001"), (EVENT_CLEARED, "speedhigh001")], \
        fired()
    assert sent[0][3] == "Fast.Speed above 100: Fast.Speed = 130 km/h", sent[0]
    assert sent[1][3] == "Fast.Speed above 100: over (Fast.Speed = 50 km/h)", sent[1]
    # hysteresis: 97 keeps it raised (100 - 5), 94 clears it
    _feed(sig, "Fast", dict(fast, Speed=101))
    _run(eng, clock, 0.5)
    _feed(sig, "Fast", dict(fast, Speed=97))
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_RAISED, "speedhigh001")
    _feed(sig, "Fast", dict(fast, Speed=94))
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_CLEARED, "speedhigh001")
    # outside a range, with its name in the detail
    _feed(sig, "Medium", {"Temp": 20, "Level": 95, "Seq": 0, "Sum": 0})
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_RAISED, "levelrange01")
    assert sent[-1][3].startswith("tank level: Medium.Level = 95 %"), sent[-1]
    _feed(sig, "Medium", {"Temp": 20, "Level": 50, "Seq": 0, "Sum": 0})
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_CLEARED, "levelrange01")
    # a change: raised, held a second, cleared
    n = len(sent)
    _feed(sig, "Fast", dict(fast, Mode=2))
    _run(eng, clock, 0.5)
    assert fired()[n:] == [(EVENT_RAISED, "modechange01")], fired()[n:]
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_RAISED, "modechange01")
    _run(eng, clock, 1.0)
    assert fired()[-1] == (EVENT_CLEARED, "modechange01")
    # equal, after delay_s 2 (judged on the last value while no frame comes)
    _feed(sig, "Slow", {"Flag": 1, "Value": 0})
    _run(eng, clock, 1.5)
    assert (EVENT_RAISED, "flagequal001") not in fired()
    _run(eng, clock, 1.0)
    assert fired()[-1] == (EVENT_RAISED, "flagequal001")
    sig.stop()
    print("signals: above with hysteresis (a spike counts), outside, change, equal after "
          "its delay  OK")


def test_rate_limits():
    hub, clock, eng, sent = _engine([{"id": "flappy000001", "kind": "bus_off",
                                      "repeat_s": 10}], max_per_minute=600)
    hub.set_link("bus-off", 256)
    _run(eng, clock, 0.5)
    assert [e[0] for e in sent] == [EVENT_RAISED]
    for _ in range(6):                          # flaps within the repeat interval
        hub.set_link("error-active")
        _run(eng, clock, 0.5)
        hub.set_link("bus-off", 256)
        _run(eng, clock, 0.5)
    assert len(sent) == 1, "one report while it flaps"
    hub.set_link("error-active")
    _run(eng, clock, 10)
    assert [e[0] for e in sent] == [EVENT_RAISED, EVENT_CLEARED], sent
    assert sent[-1][3].endswith("(12 more change(s) since the last report)"), sent[-1]
    snap = eng.snapshot()["rules"][0]
    assert snap["transitions"] == 14 and snap["sent"] == 2, snap
    # at most max_per_minute reports per bus: the others wait for the next minute
    rules = [{"id": f"rule{i:08d}", "kind": "bus_off", "repeat_s": 0} for i in range(5)]
    hub, clock, eng, sent = _engine(rules, max_per_minute=3)
    hub.set_link("bus-off", 256)
    _run(eng, clock, 5)
    assert len(sent) == 3 and eng.snapshot()["held"] > 0, sent
    _run(eng, clock, 60)
    assert len(sent) == 5 and all(e[0] == EVENT_RAISED for e in sent), sent
    print("rate limits: once per repeat_s with the flaps summed up, max per minute  OK")


def _events(sent):
    return [(e[0], e[1].rsplit(":", 1)[1]) for e in sent]


def test_held_counts_reports():
    rules = [{"id": f"rule{i:08d}", "kind": "bus_off", "repeat_s": 0} for i in range(3)]
    hub, clock, eng, sent = _engine(rules, max_per_minute=1)
    hub.set_link("bus-off", 256)
    _run(eng, clock, 30)
    assert len(sent) == 1 and eng.snapshot()["held"] == 2, (len(sent), eng.snapshot()["held"])
    _run(eng, clock, 120)
    assert len(sent) == 3 and eng.snapshot()["held"] == 2, (len(sent), eng.snapshot()["held"])
    # (another round of the same: they count again)
    hub.set_link("error-active")
    _run(eng, clock, 0.5)
    assert eng.snapshot()["held"] >= 4, eng.snapshot()["held"]
    print("held: each report that waits for the minute counted once  OK")


def test_silent_after_a_missing_adapter():
    hub, clock, eng, sent = _engine([{"id": "silent000001", "kind": "silent", "seconds": 5,
                                      "repeat_s": 0}])
    hub.snap = dict(hub.snap, totals={"rx": 7, "errors": 0})
    _run(eng, clock, 7)
    assert _events(sent) == [(EVENT_RAISED, "silent000001")], sent
    hub.snap = dict(hub.snap, state="adapter-missing")
    _run(eng, clock, 5)
    hub.snap = dict(hub.snap, state="running")
    _run(eng, clock, 20)
    assert len(sent) == 1, ("reported over without a frame", sent[1:])
    hub.snap = dict(hub.snap, totals={"rx": 8, "errors": 0})
    _run(eng, clock, 1)
    assert _events(sent)[1:] == [(EVENT_CLEARED, "silent000001")], sent
    print("silent: a raised one stays when the adapter comes back, until a frame comes  OK")


def test_error_rate_at_the_start():
    rule = {"id": "errrate00001", "kind": "error_rate", "rate": 1, "seconds": 10,
            "repeat_s": 0}
    hub, clock, eng, sent = _engine([rule])
    _run(eng, clock, 0.5)
    hub.snap = dict(hub.snap, totals={"rx": 1, "errors": 2})     # (two, then none)
    _run(eng, clock, 20)
    assert not sent, ("0.2 error frames/s over the rule's 10 s", sent)
    # a storm is above the rate long before the 10 s are over
    hub, clock, eng, sent = _engine([rule])
    _run(eng, clock, 0.5)
    hub.snap = dict(hub.snap, totals={"rx": 1, "errors": 50})
    _run(eng, clock, 1.5)
    assert _events(sent) == [(EVENT_RAISED, "errrate00001")], sent
    print("error rate: over the rule's whole time from the start, a storm reported early  OK")


def test_end_of_a_reported_alert():
    rules = [{"id": "silent000001", "kind": "silent", "seconds": 5, "repeat_s": 0},
             {"id": "busoff000001", "kind": "bus_off", "repeat_s": 0},
             {"id": "speedhigh001", "kind": "signal", "message": "Fast", "signal": "Speed",
              "op": "above", "value": 100, "repeat_s": 0},
             {"id": "passive00001", "kind": "error_passive", "repeat_s": 0}]

    def raised():
        hub, clock, eng, sent = _engine(rules, max_per_minute=600)
        sig = sg.BusSignals(hub)
        sig.attach_models([("bus.dbc", load_db())])
        assert sig.wait_loaded(10)
        sig.add_listener(eng._on_updates)
        _feed(sig, "Fast", {"Counter": 0, "Speed": 130, "Mode": 1, "Crc": 0})
        hub.set_link("bus-off", 256)
        _run(eng, clock, 6)
        assert {k for _e, k in _events(sent)} == {r["id"] for r in rules}, sent
        sent.clear()
        return hub, clock, eng, sent, sig

    def config(hub, change):
        d = copy.deepcopy(hub.bus.to_dict())
        change(d["alerts"])
        return CanBusConfig.from_dict(d)

    # edited while raised: no second "raised", one "over" when it ends by the new limits
    hub, clock, eng, sent, sig = raised()

    def edit(alerts):
        alerts["rules"][0]["seconds"] = 4
        alerts["rules"][2]["value"] = 90
        alerts["rules"][3]["name"] = "wiring"
    eng.configure(config(hub, edit))
    _run(eng, clock, 5)
    assert sent == [], ("reported again after the edit", sent)
    hub.snap = dict(hub.snap, totals={"rx": 5, "errors": 0})
    hub.set_link("error-active")
    _feed(sig, "Fast", {"Counter": 0, "Speed": 50, "Mode": 1, "Crc": 0})
    _run(eng, clock, 1)
    assert sorted(_events(sent)) == sorted((EVENT_CLEARED, r["id"]) for r in rules), sent
    sig.stop()
    # removed, switched off, watching another signal: over, with the reason
    hub, clock, eng, sent, sig = raised()

    def drop(alerts):
        alerts["rules"][1]["enabled"] = False
        alerts["rules"][2]["signal"] = "Counter"
        del alerts["rules"][0]
    eng.configure(config(hub, drop))
    _run(eng, clock, 1)
    assert sorted((e[1].rsplit(":", 1)[1], e[3]) for e in sent) == [
        ("busoff000001", "bus-off: over (the rule was removed or switched off)"),
        ("silent000001", "bus silent for 5 s: over (the rule was removed or switched off)"),
        ("speedhigh001", "Fast.Speed above 100: over (the rule was changed)")], sent
    assert all(e[0] == EVENT_CLEARED for e in sent), sent
    sig.stop()
    # the bus starts afresh: its next engine goes on
    hub, clock, eng, sent, sig = raised()
    eng2 = AlertEngine(hub, emit=lambda *a: sent.append(a), clock=clock,
                       raised=eng.hand_over())
    hub.snap = dict(hub.snap, totals={"rx": 0, "errors": 0})
    _run(eng2, clock, 10)
    assert sent == [], ("nothing changed on the bus", sent)
    hub.snap = dict(hub.snap, totals={"rx": 3, "errors": 0})
    hub.set_link("error-active")
    _run(eng2, clock, 1)
    assert sorted(_events(sent)) == [(EVENT_CLEARED, "busoff000001"),
                                     (EVENT_CLEARED, "passive00001"),
                                     (EVENT_CLEARED, "silent000001")], sent
    # the alerts switched off: what is still raised is over
    sent.clear()

    def off(alerts):
        alerts["enabled"] = False
    eng2.end_raised(config(hub, off))
    assert [e[3] for e in sent] == [
        "Fast.Speed above 100: over (the alerts were switched off)"], sent
    assert eng2.step() == [] and not eng2.enabled
    sig.stop()
    print("a reported alert ends with a report: its rule edited, removed or off, the bus "
          "started afresh, the alerts switched off  OK")


def test_settings():
    off = CanBusConfig.from_dict({"name": "x", "alerts": {"rules": [{"kind": "bus_off"}]}})
    assert not off.alerts.enabled
    hub = FakeHub([])
    hub.bus = off
    eng = AlertEngine(hub, clock=Clock())
    assert not eng.enabled and eng.step() == [], "off by default"
    rules = [{"id": "keep00000001", "kind": "bus_off", "repeat_s": 0},
             {"id": "drop00000001", "kind": "silent", "seconds": 5}]
    hub, clock, eng, sent = _engine(rules)
    hub.set_link("bus-off")
    _run(eng, clock, 0.5)
    changed = dict(hub.bus.to_dict())
    changed["alerts"]["rules"][1]["seconds"] = 9
    eng.configure(CanBusConfig.from_dict(changed))
    assert eng._rules["keep00000001"].active and eng._rules["keep00000001"].notified
    assert eng._rules["drop00000001"].rule.seconds == 9
    base = {"name": "x", "adapter": {"backend": "sim", "channel": "s"}}
    for rule, fragment in (({"kind": "loud"}, "kind"), ({"kind": "silent", "seconds": 0},
                                                        "0.5 s"),
                           ({"kind": "id_missing", "can_id": "800"}, "CAN identifier"),
                           ({"kind": "signal", "message": "M"}, "message and its signal"),
                           ({"kind": "signal", "message": "M", "signal": "S", "op": "near"},
                            "test"),
                           ({"kind": "signal", "message": "M", "signal": "S",
                             "op": "inside", "low": 5, "high": 1}, "low end"),
                           ({"kind": "bus_off", "repeat_s": -1}, "0 or more"),
                           ({"kind": "error_rate", "rate": 0}, "above 0")):
        try:
            CanBusConfig.from_dict(dict(base, alerts={"rules": [rule]})).validate_input()
        except ConfigError as e:
            assert fragment in str(e), (rule, str(e))
        else:
            raise AssertionError(rule)
    print("settings: off by default, a rule that did not change keeps its state, edits "
          "checked  OK")


def test_notification_path():
    assert {"can_alert", "can_alert_cleared"} <= set(NOTIFY_EVENTS)
    assert not {"can_alert", "can_alert_cleared"} & set(NOTIFY_DEFAULT_EVENTS), "opt-in"
    for e in ("can_alert", "can_alert_cleared"):
        assert notify.title(e) != e
    with open(os.path.join(ROOT, "ser2netweb", "web", "templates", "settings.html"),
              encoding="utf-8") as f:
        page = f.read()
    assert re.search(r"'can_alert': _\(", page) and re.search(r"'can_alert_cleared': _\(", page)

    async def run():
        said = []
        state = SimpleNamespace(log=said.append, config=SimpleNamespace(
            notifications=NotificationSettings(enabled=True, events=["can_alert"],
                                               webhook_url="https://example.invalid/x")))
        n = notify.Notifier(state)
        rules = [{"id": "busoff000001", "kind": "bus_off", "repeat_s": 0}]
        hub, clock, eng, _sent = _engine(rules)
        eng.emit = n.emit
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        hub.log.addHandler(handler)
        hub.log.setLevel(logging.INFO)
        hub.log.propagate = False
        try:
            hub.set_link("bus-off", 256)
            _run(eng, clock, 0.5)
            hub.set_link("error-active")
            _run(eng, clock, 0.5)
        finally:
            hub.log.removeHandler(handler)
            hub.log.setLevel(logging.NOTSET)
            hub.log.propagate = True
        queued = []
        while not n._queue.empty():
            queued.append(n._queue.get_nowait())
        assert queued == [("can_alert", "lab-can", "bus-off: bus-off (TEC 256, REC 0)")], queued
        assert not said, said
        texts = [r.getMessage() for r in records]
        assert texts == ["CAN bus lab-can: alert raised: bus-off: bus-off (TEC 256, REC 0)",
                         "CAN bus lab-can: alert cleared: bus-off: over (error-active "
                         "(TEC 0, REC 0))"], texts
        head, _text = notify.message("can_alert", "lab-can", "bus-off", name="node1")
        assert head == "ser2netweb node1: lab-can — CAN bus alert", head
    asyncio.run(run())
    print("notifications: can_alert / can_alert_cleared through Notifier.emit (opt-in, "
          "titled, in Settings), logged in the bus's log  OK")


def test_more_rules_and_failures():
    rules = [{"id": "speedlow0001", "kind": "signal", "message": "Fast", "signal": "Speed",
              "op": "below", "value": 20, "hysteresis": 2, "repeat_s": 0},
             {"id": "tempband0001", "kind": "signal", "message": "Medium", "signal": "Temp",
              "op": "inside", "low": 0, "high": 10, "repeat_s": 0},
             {"id": "ghostsig0001", "kind": "signal", "message": "Fast", "signal": "Ghost",
              "op": "above", "value": 1, "repeat_s": 0},
             {"id": "unmeasured01", "kind": "id_missing", "can_id": "321", "periods": 3,
              "repeat_s": 0}]
    hub, clock, eng, sent = _engine(rules, max_per_minute=600)
    sig = sg.BusSignals(hub)
    sig.attach_models([("bus.dbc", load_db())])
    assert sig.wait_loaded(10)
    sig.add_listener(eng._on_updates)

    def fired():
        return [(e[0], e[1].rsplit(":", 1)[1]) for e in sent]

    fast = {"Counter": 0, "Speed": 50, "Mode": 1, "Crc": 0}
    medium = {"Temp": 20, "Level": 50, "Seq": 0, "Sum": 0}
    _feed(sig, "Fast", fast)
    _feed(sig, "Medium", medium)
    _feed(sig, "Slow", {"Flag": 1, "Value": 0})     # (no rule watches Slow)
    _run(eng, clock, 0.5)
    assert fired() == [], fired()
    # below, with hysteresis: 21 keeps it raised (20 + 2), 23 clears it
    _feed(sig, "Fast", dict(fast, Speed=15))
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_RAISED, "speedlow0001")
    assert sent[-1][3] == "Fast.Speed below 20: Fast.Speed = 15 km/h", sent[-1]
    _feed(sig, "Fast", dict(fast, Speed=21))
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_RAISED, "speedlow0001")
    _feed(sig, "Fast", dict(fast, Speed=23))
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_CLEARED, "speedlow0001")
    # inside a range
    _feed(sig, "Medium", dict(medium, Temp=5))
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_RAISED, "tempband0001")
    assert sent[-1][3] == "Medium.Temp inside 0..10: Medium.Temp = 5 degC", sent[-1]
    _feed(sig, "Medium", dict(medium, Temp=30))
    _run(eng, clock, 0.5)
    assert fired()[-1] == (EVENT_CLEARED, "tempband0001")
    # a signal the message does not have, an identifier with no period known: never judged
    snap = {r["id"]: r for r in eng.snapshot()["rules"]}
    assert not snap["ghostsig0001"]["active"] and not snap["unmeasured01"]["active"]
    assert "ghostsig0001" not in {k for _e, k in fired()}
    _run(eng, clock, 10)
    assert "unmeasured01" not in {k for _e, k in fired()}
    sig.stop()
    # no signal rule at all: decoded frames are not even looked at
    hub2, _clock2, eng2, sent2 = _engine([{"id": "busoff000001", "kind": "bus_off"}])
    eng2._on_updates([object()])
    assert sent2 == [] and not eng2._by_message
    # a notification channel that fails, and a step that fails: logged, the engine goes on
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    hub.log.addHandler(handler)
    try:
        def broken_emit(*_a):
            raise RuntimeError("the webhook queue is gone")

        eng.emit = broken_emit
        _feed(sig, "Fast", dict(fast, Speed=1))
        hub.set_link("error-active")
        eng.deliver(eng.step())
        assert any("could not be handed to the notifications" in r.getMessage()
                   for r in records), [r.getMessage() for r in records]
        steps = []
        real_step = eng.step

        def flaky():
            steps.append(1)
            if len(steps) == 1:
                raise ValueError("a bug in a rule")
            return real_step()

        eng.step = flaky

        async def run():
            task = asyncio.get_running_loop().create_task(eng.run(interval=0.01))
            deadline = time.monotonic() + 5
            while len(steps) < 3 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        asyncio.run(run())
        assert len(steps) >= 3, "steps after the failing one"
        assert any("judging the alerts failed" in r.getMessage() for r in records)
    finally:
        hub.log.removeHandler(handler)
    print("more rules: below and inside (hysteresis, texts), a signal the message lacks and "
          "an identifier with no period never judged; a failing notification and a failing "
          "step are logged  OK")


def test_on_the_simulated_bus():
    name = "alert-busoff"
    SimNode(name, "peer", RATE * 2)                      # another bit rate: every frame destroyed
    rules = [{"id": "busoff000001", "kind": "bus_off", "repeat_s": 0},
             {"id": "silent000001", "kind": "silent", "seconds": 1, "repeat_s": 0}]
    hub = make_hub(name, bus={"restart_ms": 0}, alerts={"enabled": True, "rules": rules})
    sent = []

    async def run():
        eng = AlertEngine(hub, emit=lambda *a: sent.append(a))
        eng.start()
        s = hub.open_session("api", "alice", "operator", "", True, CollectSink())
        hub.submit(s, [TxRequest(0, 0x123, 0, 1, b"\x01", 0, 0)])
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and len({e[1] for e in sent}) < 2:
            await asyncio.sleep(0.1)
        await eng.stop()
        return eng
    eng = asyncio.run(run())
    keys = {e[1].rsplit(":", 1)[1] for e in sent if e[0] == EVENT_RAISED}
    assert keys == {"busoff000001", "silent000001"}, (sent, hub.snapshot()["link"])
    assert eng.snapshot()["rules"][0]["active"]
    hub.stop()
    SimBus.discard(name)
    assert wait(lambda: True)
    print("simulated bus: a bit-rate mismatch drives the adapter bus-off; the engine's task "
          "reports it, and the silent bus  OK")


def main():
    logging.basicConfig(level=logging.ERROR)
    test_bus_state_rules()
    test_short_bus_offs()
    test_signal_rules()
    test_rate_limits()
    test_held_counts_reports()
    test_silent_after_a_missing_adapter()
    test_error_rate_at_the_start()
    test_end_of_a_reported_alert()
    test_settings()
    test_notification_path()
    test_more_rules_and_failures()
    test_on_the_simulated_bus()
    print("\nPASS: CAN alerts")


if __name__ == "__main__":
    main()
