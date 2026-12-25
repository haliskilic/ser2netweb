"""What runs beside a CAN bus's hub while it runs (manager.CanManager keeps one per running
hub, made after the hub started and stopped before it):

  signals   its databases and live signal values (signals.BusSignals; it reads nothing
            and opens no session while no database is attached),
  restbus   the rest-bus simulation of nodes of those databases (restbus.RestBus),
  alerts    its alert rules (alerts.AlertEngine), while bus.alerts is on,
  mqtt      its MQTT / Sparkplug B bridge (mqtt.CanMqttBridge), while bus.mqtt is on,
  trace     its continuous trace into traces/can (record.ContinuousTrace), while
            bus.record.trace is on,
  observer  a short history of its status for the trend rules of the diagnosis
            (diag.BusObserver), sampled about once a second by the manager.

A change of the bus's settings that the hub takes live reaches them through update(): the
signals and the simulation take it at once, the alerts keep the state of the rules that
did not change (what was reported as raised is kept over a new start of the bus too), a
changed MQTT section starts the bridge afresh, and changed trace settings end the trace's
file and go on in a new one. One part that fails to start is logged in the bus's log and
leaves the others (and the bus) running."""
from __future__ import annotations

import asyncio
import copy
import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable, Optional

from .config import CanBusConfig

if TYPE_CHECKING:
    from .alerts import AlertEngine
    from .diag import BusObserver
    from .mqtt import CanMqttBridge
    from .record import ContinuousTrace
    from .restbus import RestBus
    from .signals import BusSignals

Emit = Callable[[str, str, str, str], Any]   # Notifier.emit(event, key, name, detail)

# the parts of stopped buses still ending (the event loop itself keeps only weak references)
_ENDING: set[asyncio.Future[Any]] = set()
# the alerts reported as raised when a bus stopped (alerts.AlertEngine.hand_over), by the
# hub's folder: the bus's next start goes on with them, so that their end is reported (none
# is for a bus that is deleted, or switched off and never on again)
_RAISED: dict[str, list[Any]] = {}


class BusExtras:
    """The parts of one running bus beside its hub (see the module's text). start(),
    update() and stop() on the event loop; sample() blocks briefly (a worker thread)."""

    def __init__(self, hub: Any, bus: CanBusConfig, *, log: logging.Logger,
                 emit: Optional[Emit] = None, traces_dir: str = "",
                 busy_files: Optional[Callable[[], Iterable[str]]] = None) -> None:
        self.hub = hub
        self.bus = copy.deepcopy(bus)
        self.log = log
        self.emit = emit
        self.traces_dir = traces_dir   # traces/can ("": no continuous trace)
        # the paths in traces/can being written or replayed now (the trace's retention
        # leaves them alone: record.ContinuousTrace)
        self.busy_files = busy_files
        self.trace: Optional[ContinuousTrace] = None
        self.signals: Optional[BusSignals] = None
        self.restbus: Optional[RestBus] = None
        self.alerts: Optional[AlertEngine] = None
        self.mqtt: Optional[CanMqttBridge] = None
        self.observer: Optional[BusObserver] = None

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        from .diag import BusObserver
        self.observer = BusObserver()
        try:
            from .restbus import RestBus
            from .signals import BusSignals
            self.signals = BusSignals(self.hub, self.bus, log=self.log)
            self.signals.start()
            self.restbus = RestBus(self.signals)
        except Exception as e:
            self.log.exception(f"its signals could not be started: {e!r}")
        await self._sync_alerts()
        await self._sync_mqtt(None)
        await self._sync_trace(None)

    async def update(self, bus: CanBusConfig) -> None:
        """New settings that the hub took live."""
        old, self.bus = self.bus, copy.deepcopy(bus)
        try:
            if self.signals is not None:
                self.signals.configure(self.bus)
            if self.restbus is not None and old.signals != self.bus.signals:
                self.restbus.configure()
        except Exception as e:
            self.log.exception(f"its signals did not take the new settings: {e!r}")
        if old.alerts != self.bus.alerts:
            await self._sync_alerts()
        if old.mqtt != self.bus.mqtt or (self.bus.mqtt.enabled is True
                                         and old.name != self.bus.name):
            await self._sync_mqtt(old)
        if old.record != self.bus.record:
            await self._sync_trace(old)

    async def stop(self) -> None:
        """Ends every part (before the hub stops: they hold sessions of it), side by side: a
        slow one (a trace on a slow disk, a broker that doesn't answer) holds up none of the
        others. A caller that gives up waiting (CanManager has a time limit) cancels only its
        wait: the parts end all the same."""
        trace, self.trace = self.trace, None
        restbus, self.restbus = self.restbus, None
        alerts, self.alerts = self.alerts, None
        mqtt, self.mqtt = self.mqtt, None
        signals, self.signals = self.signals, None
        ends: list[Awaitable[Any]] = []
        if trace is not None:   # (it writes what is queued and closes its file)
            ends.append(asyncio.to_thread(trace.stop, 1.5))
        if restbus is not None:
            ends.append(asyncio.to_thread(restbus.close))
        if alerts is not None:
            raised = alerts.hand_over()
            if raised and self.hub.data_dir:
                _RAISED[self.hub.data_dir] = raised
            ends.append(alerts.stop())
        if mqtt is not None:
            ends.append(mqtt.stop())
        if signals is not None:
            ends.append(asyncio.to_thread(signals.stop, 1.0))
        if not ends:
            return
        ending = asyncio.gather(*ends, return_exceptions=True)
        _ENDING.add(ending)
        ending.add_done_callback(_ENDING.discard)
        await asyncio.shield(ending)

    async def _sync_trace(self, old: Optional[CanBusConfig]) -> None:
        """The continuous trace follows bus.record (on, off, other settings: a new file)."""
        wanted = self.bus.record.trace is True and bool(self.traces_dir)
        if old is not None and self.trace is not None and wanted and \
                old.record == self.bus.record:
            return
        trace, self.trace = self.trace, None
        if trace is not None:
            try:
                await asyncio.to_thread(trace.stop, 1.5)
            except Exception as e:
                self.log.warning(f"stopping its trace failed: {e!r}")
        if not wanted:
            return
        try:
            from .record import ContinuousTrace
            self.trace = ContinuousTrace(self.hub, self.bus, self.traces_dir, log=self.log,
                                         busy=self.busy_files)
            self.trace.start()
        except Exception as e:
            self.trace = None
            self.log.exception(f"its continuous trace could not be started: {e!r}")

    async def _sync_alerts(self) -> None:
        cfg = self.bus.alerts
        wanted = cfg.enabled is True and any(r.enabled for r in cfg.rules)
        if wanted and self.alerts is not None:
            self.alerts.configure(self.bus)
            return
        raised = _RAISED.pop(self.hub.data_dir, [])
        if not wanted and self.alerts is None and not raised:
            return
        try:
            from .alerts import AlertEngine
            if self.alerts is None:
                self.alerts = AlertEngine(self.hub, self.bus, signals=self.signals,
                                          emit=self.emit, log=self.log, raised=raised)
            if not wanted:
                alerts, self.alerts = self.alerts, None
                alerts.end_raised(self.bus)
                await alerts.stop()
                return
            self.alerts.start()
        except Exception as e:
            self.alerts = None
            self.log.exception(f"its alerts could not be started: {e!r}")

    async def _sync_mqtt(self, old: Optional[CanBusConfig]) -> None:
        bridge, self.mqtt = self.mqtt, None
        if bridge is not None:
            try:   # (the bus runs on: a command still waiting is told why it stopped)
                await bridge.stop("the MQTT bridge restarted (its settings changed)"
                                  if self.bus.mqtt.enabled is True
                                  else "MQTT was switched off for this CAN bus")
            except Exception as e:
                self.log.warning(f"stopping its MQTT bridge failed: {e!r}")
        if self.bus.mqtt.enabled is not True:
            return
        try:
            from .mqtt import CanMqttBridge
            bridge = CanMqttBridge(self.hub, self.bus, signals=self.signals, log=self.log)
            self.mqtt = bridge
            if not await bridge.start():
                self.log.warning(f"MQTT is off: {bridge.error or 'it could not start'}")
        except Exception as e:
            self.log.exception(f"its MQTT bridge could not be started: {e!r}")

    # ------------------------------------------------------------------ reading
    def sample(self) -> None:
        """One sample of the hub's status for the diagnosis's trends. Blocking (briefly)."""
        if self.observer is not None:
            self.observer.sample(self.hub.snapshot(), self.hub.ids(brief=True))

    def status_parts(self) -> dict[str, Any]:
        """What the bus's status (CanManager.status) says of these parts, JSON-ready:
        signals (databases attached, decoding, frames dropped), restbus (while it runs),
        alerts (while on: the active ones), mqtt (while on: the connection)."""
        out: dict[str, Any] = {}
        sig = self.signals
        if sig is not None and self.bus.signals.databases:
            out["signals"] = {"databases": list(self.bus.signals.databases),
                              "messages": len(sig.index), "decoding": sig._session is not None,
                              "dropped": sig.dropped}
        rb = self.restbus
        if rb is not None and rb.running:
            snap = rb.snapshot()
            out["restbus"] = {"running": True, "user": snap["user"], "nodes": snap["nodes"],
                              "since": snap["since"], "messages": len(snap["messages"])}
        elif rb is not None and rb.error:
            out["restbus"] = {"running": False, "error": rb.error}
        if self.alerts is not None:
            snap = self.alerts.snapshot()
            out["alerts"] = {"enabled": snap["enabled"], "rules": len(snap["rules"]),
                             "active": [{"id": r["id"], "name": r["name"] or r["describe"],
                                         "since": r["since"]}
                                        for r in snap["rules"] if r["active"]],
                             "held": snap["held"]}
        if self.mqtt is not None:
            out["mqtt"] = self.mqtt.status()
        if self.trace is not None:
            out["trace"] = self.trace.describe()
        return out
