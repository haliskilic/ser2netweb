"""What runs beside a CAN bus's hub (ser2netweb/can/extras.py: BusExtras): its signals and
rest-bus simulation, alerts, MQTT bridge, continuous trace and status observer, each part
replaced by a stand-in that records what it is told (and fails where a test wants it to).

Checked: start() starts the parts the bus's settings ask for (alerts only with an enabled
rule, MQTT and the trace only when on, the trace only with a traces folder), a part that
fails to start is logged and leaves the others running (signals, alerts, MQTT that does
not connect or raises, the trace); status_parts() says what each running part reports;
sample() feeds the hub's snapshot to the observer; update() hands live changes on: the
signals and the simulation take them (a failure there is logged, the rest still updated),
changed alert rules reconfigure the running engine (not a new one), alerts turned off stop
it, a changed MQTT section or a renamed bus restarts the bridge (an old bridge that fails to
stop is logged; it is told why it stops - restarted, switched off, the bus's stop - for the
commands still waiting), changed trace settings start a new trace (an old one that fails to stop is
logged), the trace turned off ends it; stop() ends every part even when each one's stop
fails, and also when its caller gives up waiting (a slow part holds up none of the others). Pure Python, no sockets. Run: python3 tests/can/test_can_extras.py
"""
import asyncio
import contextlib
import copy
import logging
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from ser2netweb.can import alerts, diag, mqtt, record, restbus, signals
from ser2netweb.can.config import AlertRule, CanBusConfig
from ser2netweb.can.extras import BusExtras


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelname, record.getMessage()))

    def has(self, level, words):
        return any(lv == level and words in text for lv, text in self.lines)


EVENTS = []           # (part, what) of every stand-in, in order
FAIL = set()          # "<part>.<what>" that raise


def _maybe_fail(part, what):
    EVENTS.append((part, what))
    if f"{part}.{what}" in FAIL:
        raise RuntimeError(f"{part} {what} failed")


class FakeSignals:
    def __init__(self, hub, bus, log=None):
        _maybe_fail("signals", "init")
        self.hub, self.bus = hub, bus
        self.index = {"0x100": 1, "0x200": 2}
        self._session = object()
        self.dropped = 3

    def start(self):
        _maybe_fail("signals", "start")

    def configure(self, bus):
        _maybe_fail("signals", "configure")
        self.bus = bus

    def stop(self, timeout):
        _maybe_fail("signals", "stop")


class FakeRestBus:
    def __init__(self, sig):
        self.signals = sig
        self.running = False
        self.error = ""

    def configure(self):
        _maybe_fail("restbus", "configure")

    def summary(self):
        return {"running": self.running, "user": "restbus", "nodes": ["ECU1"], "since": 12.5,
                "messages": 2}

    def close(self):
        _maybe_fail("restbus", "close")


class FakeAlerts:
    reported = []        # what an engine that stops hands over

    def __init__(self, hub, bus, signals=None, emit=None, log=None, raised=()):
        self.raised = list(raised)
        _maybe_fail("alerts", "init")
        self.bus, self.signals, self.emit = bus, signals, emit

    def start(self):
        _maybe_fail("alerts", "start")

    def configure(self, bus):
        _maybe_fail("alerts", "configure")
        self.bus = bus

    def snapshot(self):
        return {"enabled": True, "held": 1, "rules": [
            {"id": r.id, "name": r.name, "describe": f"{r.kind} rule", "since": 7.0,
             "active": r.kind == "bus_off"} for r in self.bus.alerts.rules]}

    def hand_over(self):
        return FakeAlerts.reported

    def end_raised(self, bus):
        _maybe_fail("alerts", "end_raised")

    async def stop(self):
        _maybe_fail("alerts", "stop")


class FakeBridge:
    connects = True
    error = ""
    whys = []            # why each bridge was stopped ("": the bus's stop)

    def __init__(self, hub, bus, signals=None, log=None):
        _maybe_fail("mqtt", "init")
        self.bus, self.signals = bus, signals
        self.error = FakeBridge.error

    async def start(self):
        _maybe_fail("mqtt", "start")
        return FakeBridge.connects

    async def stop(self, why=""):
        FakeBridge.whys.append(why)
        _maybe_fail("mqtt", "stop")

    def status(self):
        return {"connected": FakeBridge.connects, "name": self.bus.name}


class FakeTrace:
    def __init__(self, hub, bus, folder, log=None, busy=None):
        _maybe_fail("trace", "init")
        self.bus, self.folder, self.busy = bus, folder, busy
        self.before = None

    def follow(self, before):
        self.before = before

    def start(self):
        _maybe_fail("trace", "start")

    def stop(self, timeout):
        _maybe_fail("trace", "stop")

    def describe(self):
        return {"file": f"{self.bus.id}-trace.log", "format": self.bus.record.format}


class FakeObserver:
    def __init__(self):
        self.samples = []

    def sample(self, snapshot, ids):
        self.samples.append((snapshot, ids))


class FakeHub:
    data_dir = "/srv/can/bus000000001"

    def __init__(self):
        self.snaps = 0

    def snapshot(self):
        self.snaps += 1
        return {"n": self.snaps}

    def ids(self, brief=False):
        return {0x100: {"count": 1}}


@contextlib.contextmanager
def stand_ins():
    """The parts' classes replaced where extras.py imports them from."""
    swaps = ((signals, "BusSignals", FakeSignals), (restbus, "RestBus", FakeRestBus),
             (alerts, "AlertEngine", FakeAlerts), (mqtt, "CanMqttBridge", FakeBridge),
             (record, "ContinuousTrace", FakeTrace), (diag, "BusObserver", FakeObserver))
    saved = [(mod, name, getattr(mod, name)) for mod, name, _new in swaps]
    for mod, name, new in swaps:
        setattr(mod, name, new)
    EVENTS.clear()
    FAIL.clear()
    FakeBridge.connects, FakeBridge.error = True, ""
    try:
        yield
    finally:
        for mod, name, old in saved:
            setattr(mod, name, old)
        FAIL.clear()


def full_bus():
    bus = CanBusConfig(id="bus000000001", name="lab")
    bus.signals.databases = ["engine.dbc"]
    bus.alerts.enabled = True
    bus.alerts.rules = [AlertRule(id="r1", name="", kind="bus_off"),
                        AlertRule(id="r2", name="quiet", kind="silent", enabled=False)]
    bus.mqtt.enabled = True
    bus.mqtt.host = "broker.example"
    bus.record.trace = True
    return bus


def extras(bus, traces_dir="/srv/traces/can"):
    log = logging.getLogger(f"test_can_extras.{len(EVENTS)}")
    log.propagate = False
    rec = Records()
    log.handlers[:] = [rec]
    log.setLevel(logging.DEBUG)
    emitted = []
    ex = BusExtras(FakeHub(), bus, log=log, emit=lambda *a: emitted.append(a),
                   traces_dir=traces_dir, busy_files=lambda: ["busy.log"])
    return ex, rec


def started(part):
    return (part, "start") in EVENTS


# ---------------------------------------------------------------------------- tests
def test_start_status_stop():
    with stand_ins():
        bus = full_bus()
        ex, rec = extras(bus)
        asyncio.run(ex.start())
        assert all(started(p) for p in ("signals", "alerts", "mqtt", "trace")), EVENTS
        assert ex.bus == bus and ex.bus is not bus          # (a copy of its own)
        assert ex.alerts.signals is ex.signals and ex.mqtt.signals is ex.signals
        assert ex.restbus.signals is ex.signals and ex.trace.folder == "/srv/traces/can"
        assert ex.trace.busy() == ["busy.log"]
        assert not rec.lines, rec.lines
        # what each part reports
        ex.restbus.running = True
        parts = ex.status_parts()
        assert parts["signals"] == {"databases": ["engine.dbc"], "messages": 2,
                                    "decoding": True, "dropped": 3}, parts
        assert parts["restbus"] == {"running": True, "user": "restbus", "nodes": ["ECU1"],
                                    "since": 12.5, "messages": 2}, parts
        assert parts["alerts"] == {"enabled": True, "rules": 2, "held": 1, "active": [
            {"id": "r1", "name": "bus_off rule", "since": 7.0}]}, parts
        assert parts["mqtt"] == {"connected": True, "name": "lab"}, parts
        assert parts["trace"] == {"file": "bus000000001-trace.log", "format": "candump"}
        ex.restbus.running, ex.restbus.error = False, "no database plays ECU9"
        assert ex.status_parts()["restbus"] == {"running": False,
                                                "error": "no database plays ECU9"}
        ex.restbus.error = ""
        assert "restbus" not in ex.status_parts()
        # the observer gets the hub's status
        ex.sample()
        ex.sample()
        assert ex.observer.samples == [({"n": 1}, {0x100: {"count": 1}}),
                                       ({"n": 2}, {0x100: {"count": 1}})]
        # stop: every part, also when each one's stop fails
        FAIL.update({"trace.stop", "restbus.close", "alerts.stop", "mqtt.stop", "signals.stop"})
        EVENTS.clear()
        asyncio.run(ex.stop())
        assert sorted(EVENTS) == [("alerts", "stop"), ("mqtt", "stop"), ("restbus", "close"),
                                  ("signals", "stop"), ("trace", "stop")], EVENTS
        assert FakeBridge.whys[-1] == "", FakeBridge.whys   # (the bus's stop)
        assert (ex.trace, ex.restbus, ex.alerts, ex.mqtt, ex.signals) == (None,) * 5
        assert ex.status_parts() == {}
        EVENTS.clear()
        asyncio.run(ex.stop())                              # (twice: nothing left to stop)
        assert EVENTS == []
    print("extras: parts started as the settings ask, their status, samples, stop of each "
          "even when it fails  OK")


def test_stop_given_up():
    """CanManager waits for stop() for a bounded time only: every part ends all the same."""
    async def run():
        ex, _rec = extras(full_bus())
        await ex.start()
        gate, ended = threading.Event(), []
        broker = asyncio.Event()

        def slow_trace(timeout):
            gate.wait(20)
            ended.append("trace")

        async def slow_mqtt(why=""):
            await broker.wait()
            ended.append("mqtt")
        ex.trace.stop, ex.mqtt.stop = slow_trace, slow_mqtt
        EVENTS.clear()
        try:
            await asyncio.wait_for(ex.stop(), 0.3)
        except asyncio.TimeoutError:
            pass
        else:
            raise AssertionError("stop() did not wait for the trace and MQTT")
        for _ in range(500):    # (a thread each)
            if len(EVENTS) == 3:
                break
            await asyncio.sleep(0.01)
        assert sorted(EVENTS) == [("alerts", "stop"), ("restbus", "close"),
                                  ("signals", "stop")], ("held up by the slow ones", EVENTS)
        assert ended == [], ended
        broker.set()
        gate.set()
        for _ in range(500):
            if len(ended) == 2:
                break
            await asyncio.sleep(0.01)
        assert sorted(ended) == ["mqtt", "trace"], ("cut off with the caller's wait", ended)
    with stand_ins():
        asyncio.run(run())
    print("extras: a stop() given up after a time limit still ends every part; a slow one "
          "holds up no other  OK")


def test_nothing_asked():
    with stand_ins():
        bus = CanBusConfig(id="bus000000002", name="plain")
        bus.alerts.enabled = True             # (on, but no rule enabled)
        bus.alerts.rules = [AlertRule(id="r1", enabled=False)]
        bus.record.trace = True               # (but no traces folder)
        ex, rec = extras(bus, traces_dir="")
        asyncio.run(ex.start())
        assert started("signals") and not any(started(p) for p in ("alerts", "mqtt", "trace"))
        assert ex.status_parts() == {}, ex.status_parts()   # (no database: no signals part)
        asyncio.run(ex.stop())
        ex.sample()                            # (the observer stays: sampling still works)
        assert len(ex.observer.samples) == 1
    print("extras: only what is asked for (alerts without a rule, trace without a folder)  OK")


def test_start_failures():
    with stand_ins():
        FAIL.update({"signals.init", "alerts.start", "trace.start"})
        FakeBridge.connects, FakeBridge.error = False, "the broker refused the login"
        ex, rec = extras(full_bus())
        asyncio.run(ex.start())
        assert ex.signals is None and ex.restbus is None and ex.alerts is None, vars(ex)
        assert ex.trace is None and ex.mqtt is not None and ex.mqtt.signals is None
        assert rec.has("ERROR", "its signals could not be started: RuntimeError('signals init "
                                "failed')"), rec.lines
        assert rec.has("ERROR", "its alerts could not be started"), rec.lines
        assert rec.has("ERROR", "its continuous trace could not be started"), rec.lines
        assert rec.has("WARNING", "MQTT is off: the broker refused the login"), rec.lines
        assert ex.status_parts() == {"mqtt": {"connected": False, "name": "lab"}}
        asyncio.run(ex.stop())
    with stand_ins():
        FakeBridge.connects = False
        ex, rec = extras(full_bus())
        asyncio.run(ex.start())
        assert rec.has("WARNING", "MQTT is off: it could not start"), rec.lines
        asyncio.run(ex.stop())
    with stand_ins():
        FAIL.add("mqtt.start")
        ex, rec = extras(full_bus())
        asyncio.run(ex.start())
        assert rec.has("ERROR", "its MQTT bridge could not be started: RuntimeError('mqtt "
                                "start failed')"), rec.lines
        assert started("signals") and started("alerts") and started("trace"), EVENTS
        asyncio.run(ex.stop())
    print("extras: a part that fails to start is logged, the others run  OK")


def test_raised_alerts_over_a_restart():
    """What was reported as raised goes to the engine of the bus's next start, or is
    reported as over there when the alerts are off by then."""
    with stand_ins():
        ex, _rec = extras(full_bus())
        asyncio.run(ex.start())
        assert ex.alerts.raised == []
        FakeAlerts.reported = ["r1's state"]
        try:
            asyncio.run(ex.stop())
            ex, _rec = extras(full_bus())
            asyncio.run(ex.start())
            assert ex.alerts.raised == ["r1's state"], "lost with the engine before"
            asyncio.run(ex.stop())
        finally:
            FakeAlerts.reported = []
        off = full_bus()
        off.alerts.enabled = False
        EVENTS.clear()
        ex, _rec = extras(off)
        asyncio.run(ex.start())
        assert ex.alerts is None and [w for p, w in EVENTS if p == "alerts"] == [
            "init", "end_raised", "stop"], EVENTS
        asyncio.run(ex.stop())
        EVENTS.clear()                      # (told once)
        ex, _rec = extras(off)
        asyncio.run(ex.start())
        assert not [w for p, w in EVENTS if p == "alerts"], EVENTS
        asyncio.run(ex.stop())
    print("extras: alerts reported as raised go on over a new start of the bus  OK")


def test_update():
    with stand_ins():
        bus = full_bus()
        ex, rec = extras(bus)
        asyncio.run(ex.start())
        engine, bridge, trace, sig = ex.alerts, ex.mqtt, ex.trace, ex.signals
        # the signals fail to take the change: logged; the alert rules still reconfigured
        new = copy.deepcopy(bus)
        new.signals.databases = ["engine.dbc", "body.dbc"]
        new.alerts.rules[1].enabled = True
        FAIL.add("signals.configure")
        EVENTS.clear()
        asyncio.run(ex.update(new))
        assert rec.has("ERROR", "its signals did not take the new settings"), rec.lines
        assert ("alerts", "configure") in EVENTS and ex.alerts is engine, EVENTS
        assert engine.bus == new and ("restbus", "configure") not in EVENTS
        assert ex.mqtt is bridge and ex.trace is trace, "untouched parts were restarted"
        FAIL.clear()
        # the signals take it, the simulation too
        new = copy.deepcopy(new)
        new.signals.simulate = ["ECU1"]
        EVENTS.clear()
        asyncio.run(ex.update(new))
        assert EVENTS == [("signals", "configure"), ("restbus", "configure")], EVENTS
        assert sig.bus == new and ex.signals is sig
        # a renamed bus with MQTT on: the bridge starts afresh; the old one fails to stop
        new = copy.deepcopy(new)
        new.name = "lab-2"
        FAIL.add("mqtt.stop")
        EVENTS.clear()
        asyncio.run(ex.update(new))
        assert rec.has("WARNING", "stopping its MQTT bridge failed: RuntimeError('mqtt stop "
                                  "failed')"), rec.lines
        assert ex.mqtt is not bridge and ex.mqtt.bus.name == "lab-2", ex.mqtt
        assert EVENTS[-3:] == [("mqtt", "stop"), ("mqtt", "init"), ("mqtt", "start")], EVENTS
        assert FakeBridge.whys[-1] == "the MQTT bridge restarted (its settings changed)", \
            FakeBridge.whys
        FAIL.clear()
        # new trace settings: a new trace; the old one fails to stop
        new = copy.deepcopy(new)
        new.record.format = "asc"
        FAIL.add("trace.stop")
        EVENTS.clear()
        asyncio.run(ex.update(new))
        assert rec.has("WARNING", "stopping its trace failed"), rec.lines
        assert ex.trace is not trace and ex.trace.describe()["format"] == "asc"
        assert EVENTS == [("signals", "configure"), ("trace", "stop"), ("trace", "init"),
                          ("trace", "start")], EVENTS
        FAIL.clear()
        # the alerts, MQTT and the trace turned off: each one ends
        new = copy.deepcopy(new)
        new.alerts.enabled = False
        new.mqtt.enabled = False
        new.record.trace = False
        EVENTS.clear()
        asyncio.run(ex.update(new))
        assert (ex.alerts, ex.mqtt, ex.trace) == (None, None, None), vars(ex)
        assert EVENTS == [("signals", "configure"), ("alerts", "end_raised"),
                          ("alerts", "stop"), ("mqtt", "stop"), ("trace", "stop")], EVENTS
        assert FakeBridge.whys[-1] == "MQTT was switched off for this CAN bus", FakeBridge.whys
        # ... and on again: started anew
        again = copy.deepcopy(bus)
        EVENTS.clear()
        asyncio.run(ex.update(again))
        assert started("alerts") and started("mqtt") and started("trace"), EVENTS
        # nothing changed: nothing restarted
        EVENTS.clear()
        asyncio.run(ex.update(copy.deepcopy(again)))
        assert EVENTS == [("signals", "configure")], EVENTS
        asyncio.run(ex.stop())
    print("extras: live changes handed on (signals, simulation, alert rules in place, MQTT "
          "and trace anew), failures logged  OK")


def main():
    test_start_status_stop()
    test_stop_given_up()
    test_nothing_asked()
    test_start_failures()
    test_raised_alerts_over_a_restart()
    test_update()
    print("\nPASS: CAN bus extras")


if __name__ == "__main__":
    main()
