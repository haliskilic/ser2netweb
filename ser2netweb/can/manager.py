"""The CAN buses of the configuration while ser2netweb runs: one hub (hub.CanHub) per enabled
bus, started and stopped with the application (AppState.start_engine / stop_engine) and
brought in line with the configuration after every change of it — an edit, a reload of
config.json, a backup restore, an import — by CanManager.apply: a bus whose adapter, bus or
record settings changed starts afresh, any other change is handed to its running hub
(CanHub.update), a bus that is gone or switched off stops. The network services of a bus
(services.ServiceSet) follow its settings the same way, without a restart of the bus; a
bus that starts afresh keeps their listeners.

The files of a bus: <data>/can/<bus id>/ (the hub's own), logs/can/<bus id>.log (its log;
all.log has every line too, with the bus's name in front) and traces/can/ (traces of it are
named <bus id>-<name>, or are in a folder <bus id>). The start-up removes those of buses that
no longer exist (prune_files), as it does for the mappings; the pruning of the mappings'
logs and traces never looks into these folders.

A bus whose adapter is lent out over USB/IP (exclusive mode, lend.py: CanManager.lend) has
no hub while it is lent: its status says "lent" (and to whom, until when); when the lease
ends the hub starts again and sets the adapter up with the bus's settings.

Beside each running hub run its signals, rest-bus simulation, alerts and MQTT bridge
(extras.BusExtras: made after the hub, stopped before it, a live change handed on); a
BusObserver of each is sampled about once a second for the diagnosis (diagnosis()). The
jobs of the buses (the driver test tools and the bit-rate scan, jobs.JobRegistry: jobs)
are cancelled when their bus stops or starts afresh. At start-up the CAN side of the
computer is checked once (diag.health_report) and what it found is logged.

Nothing runs while no CAN bus is set up: no thread, no task, no file and no log line."""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import importlib
import logging
import os
import shutil
import sys
import threading
import time
from contextlib import nullcontext, suppress
from typing import TYPE_CHECKING, Any, Callable, Optional

from ..config import lock_down_dir, mapping_file, valid_mapping_id
from .backend import BackendError, CanBackend, make_backend
from .config import CanBusConfig, bus_settings
from .lend import LendError, LendService
from .sim import MODES as SIM_MODES

if TYPE_CHECKING:
    from ..state import AppState

# stop_all: how long every hub together may take to stop (side by side). The engine stop
# has SHUTDOWN_ENGINE_TIMEOUT_S (20 s, runtime.py), the mappings up to 15 s of it.
STOP_TIMEOUT_S = 3.0
# the file in <data>/can that says ser2netweb made the folder (prune_files deletes in it)
CAN_DIR_MARK = ".ser2netweb"
# how often a hub whose adapter is missing is asked to open it again (CanHub.reopen)
WATCH_S = 2.0
# how often the diagnosis's history of every running bus is sampled (BusObserver)
OBSERVE_S = 1.0
# how long a health report (diag.health_report) is reused before it is made again
HEALTH_TTL_S = 300.0
# the parts of a bus's settings that its hub can't take while it runs: a change to one of
# them starts the hub afresh; a change to the others is applied live (CanHub.update)
RESTART_KEYS = ("adapter", "bus", "record")
# (of `record` only the ring's size: the continuous trace follows the rest live, BusExtras)
RECORD_RESTART_KEYS = ("ring_frames",)
# the simulated bus every computer offers (sim.py): to try ser2netweb out without an adapter
SIM_ADAPTER: dict[str, Any] = {
    "backend": "sim", "channel": "sim0", "name": "Simulated CAN bus",
    "hardware": "simulated bus inside ser2netweb (no adapter needed)", "driver": "", "serial": "",
    "usb_path": "", "caps": sorted(SIM_MODES), "modes": sorted(SIM_MODES), "available": True}

HubFactory = Callable[..., Any]   # CanHub(bus, *, backend_factory, log, audit, data_dir)


@dataclasses.dataclass
class CanApplied:
    """What apply() did, by bus name (for the log line of a reload)."""
    started: list[str] = dataclasses.field(default_factory=list)
    restarted: list[str] = dataclasses.field(default_factory=list)  # adapter / bus / record
    updated: list[str] = dataclasses.field(default_factory=list)    # applied live
    stopped: list[str] = dataclasses.field(default_factory=list)    # gone or switched off
    failed: list[str] = dataclasses.field(default_factory=list)     # "name: why"


class _LevelText(logging.Filter):
    """A warning or an error of a bus's log says so in its text, as the mappings' lines do
    (all.log and the bus's log show no level)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            msg = record.getMessage()
            if not msg.startswith(record.levelname):
                record.msg, record.args = f"{record.levelname}: {msg}", None
        return True


class _BusLogFile(logging.FileHandler):
    """A bus's log file, opened with its first line. One that can't be opened (it belongs to
    another account) costs its lines, told once, never the thread that logs."""

    def __init__(self, path: str, failed: Callable[[OSError], None]) -> None:
        super().__init__(path, encoding="utf-8", delay=True)
        self._failed, self._told = failed, False

    def emit(self, record: logging.LogRecord) -> None:
        # (opened here: a newer Python's FileHandler.emit() gives an error of the opening to
        # handleError, a traceback on stderr per line, instead of raising it)
        if self.stream is None:
            try:
                self.stream = self._open()
            except OSError as e:
                if not self._told:
                    self._told = True
                    self._failed(e)
                return
        self._told = False
        super().emit(record)


class _ToAllLog(logging.Handler):
    """all.log's copy of a bus's log lines, with the bus's name in front (as a mapping's)."""

    def __init__(self, write: Callable[[str], None], name: str) -> None:
        super().__init__()
        self.write = write
        self.label = name

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.write(f"[{self.label}] {record.getMessage()}")
        except Exception:
            self.handleError(record)


def _restart_needed(was: dict, now: dict) -> bool:
    for key in RESTART_KEYS:
        a, b = was.get(key), now.get(key)
        if key == "record" and isinstance(a, dict) and isinstance(b, dict):
            if any(a.get(k) != b.get(k) for k in RECORD_RESTART_KEYS):
                return True
        elif a != b:
            return True
    return False


def _running_loop() -> Optional[asyncio.AbstractEventLoop]:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _default_hub_factory() -> HubFactory:
    from .hub import CanHub  # (imported only once a bus is to run)
    return CanHub


def _adapter_entry(backend: str, item: Any) -> Optional[dict]:
    """An adapter a backend module listed, as adapters() gives it: its own keys, and those
    every entry has."""
    if dataclasses.is_dataclass(item) and not isinstance(item, type):
        item = dataclasses.asdict(item)
    elif hasattr(item, "_asdict"):
        item = item._asdict()
    if not isinstance(item, dict):
        return None
    entry: dict[str, Any] = {"backend": backend, "channel": "", "name": "", "hardware": "",
                             "driver": "", "serial": "", "usb_path": "", "caps": [],
                             "available": True}
    entry.update(item)
    if isinstance(entry.get("caps"), (set, frozenset, tuple)):
        entry["caps"] = sorted(entry["caps"])
    return entry


def placeholder_snapshot(bus: CanBusConfig, state: str = "stopped", error: str = "") -> dict:
    """The status of a bus without a running hub, in the shape of CanHub.snapshot()."""
    return {
        "id": bus.id, "name": bus.name, "state": state, "error": error,
        "adapter": {"name": bus.adapter.channel, "hardware": "", "caps": []},
        "link": {"state": "unknown", "up": False, "tec": None, "rec": None, "restarts": None,
                 "bus_errors": None},
        "settings": {"wanted": dataclasses.asdict(bus_settings(bus.bus)), "actual": None,
                     "differs": False},
        "rates": {"rx_fps": 0.0, "tx_fps": 0.0, "err_fps": 0.0, "load_percent": 0.0},
        "totals": {"rx": 0, "tx": 0, "errors": 0, "dropped": 0},
        "tx": {"enabled": bus.tx.enabled is True, "queued": 0, "in_flight": 0, "stuck": False,
               "stuck_since": None, "stuck_frame": None, "window": bus.tx.window},
        "sessions": [], "locks": [], "periodic": [],
        "ring": {"frames": 0, "first_seq": 0, "last_seq": 0}, "since": None,
    }


class CanManager:
    """The hubs of the configured CAN buses (AppState.can).

    apply(), start_all() and stop_all() are coroutines of the event loop, one at a time;
    what blocks (a hub's start and stop) runs in worker threads. hub(), snapshot() and
    status() only read and may be called from the loop at any time; adapters() and
    delete_files() block (asyncio.to_thread)."""

    def __init__(self, state: AppState, log: Optional[Callable[[str], None]] = None, *,
                 hub_factory: Optional[HubFactory] = None,
                 backend_factory: Optional[Callable[[CanBusConfig, logging.Logger],
                                                    CanBackend]] = None) -> None:
        self.state = state
        self._log = log
        # CanHub(bus, *, backend_factory, log, audit, data_dir); None: ser2netweb.can.hub's,
        # imported when the first bus starts
        self.hub_factory = hub_factory
        # (bus, the bus's logger) -> its backend; None: backend.make_backend
        self.backend_factory = backend_factory
        self._hubs: dict[str, Any] = {}
        self._given: dict[str, dict] = {}    # bus id -> the settings its hub runs (to_dict)
        self._names: dict[str, str] = {}     # bus id -> its name, for the audit records
        self._errors: dict[str, str] = {}    # bus id -> why its hub could not be started
        self._services: dict[str, Any] = {}  # bus id -> its services.ServiceSet
        self._extras: dict[str, Any] = {}    # bus id -> its extras.BusExtras (running hubs)
        # bus id -> its hub's locks (kind -> hub.Lock), kept over a restart, a stop and a lease
        self._locks: dict[str, dict[str, Any]] = {}
        self._ending: set[asyncio.Task[None]] = set()   # extras still stopping (_stop)
        self._jobs: Any = None               # jobs.JobRegistry, made with the first job
        self._records: Any = None            # record.RecordManager, made when first asked for
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._health: dict[str, tuple[float, dict]] = {}   # language -> (time, report)
        self._health_task: Optional[asyncio.Task] = None
        self._observe_task: Optional[asyncio.Task] = None
        self.loggers: dict[str, logging.Logger] = {}
        self._lock = asyncio.Lock()
        self._closed = False                 # stop_all() ran: no hub starts until start_all()
        self._watch_task: Optional[asyncio.Task] = None
        self._dir_ready = False
        # the leases of the buses' adapters over USB/IP (exclusive mode)
        self.lend = LendService(self)

    # ---------------------------------------------------------------- where its files are
    @property
    def can_dir(self) -> str:
        """<data>/can: a folder per bus (the hub's files)."""
        return os.path.join(self.state.data_dir, "can")

    def _own_can_dir(self) -> None:
        """Locks <data>/can down (the buses' traffic may be in it: the owner's only) and
        marks it as ser2netweb's: prune_files deletes in it only then, never in a can/
        folder that was there before (a data folder chosen with --config). Blocking."""
        lock_down_dir(self.can_dir)
        with suppress(OSError):
            with open(os.path.join(self.can_dir, CAN_DIR_MARK), "a", encoding="utf-8"):
                pass
        self._dir_ready = True

    @property
    def logs_dir(self) -> str:
        return os.path.join(self.state.logs_dir, "can")

    @property
    def traces_dir(self) -> str:
        return os.path.join(self.state.traces_dir, "can")

    def log_path(self, bus_id: str) -> str:
        """logs/can/<bus id>.log. Raises ValueError for anything but a valid id."""
        return mapping_file(self.logs_dir, bus_id, ".log")

    def data_path(self, bus_id: str) -> str:
        """<data>/can/<bus id>. Raises ValueError for anything but a valid id."""
        return mapping_file(self.can_dir, bus_id)

    def log(self, msg: str) -> None:
        (self._log or self.state.log)(msg)

    # ---------------------------------------------------------------- logs
    def bus_logger(self, bus: CanBusConfig) -> logging.Logger:
        """The logger of a bus (ser2net.can.<id>): logs/can/<id>.log, and all.log with the
        bus's name in front. Made once per bus; the name follows a rename."""
        lg = self.loggers.get(bus.id)
        if lg is not None:
            for h in lg.handlers:
                if isinstance(h, _ToAllLog):
                    h.label = bus.label()
            return lg
        from ..state import LineFormatter  # (state.py imports this module)
        lg = logging.getLogger(f"ser2net.can.{bus.id}")
        lg.setLevel(logging.INFO)
        lg.propagate = False
        for h in list(lg.handlers):  # (a logger of an earlier AppState in this process)
            with suppress(Exception):
                h.close()
            lg.removeHandler(h)
        for f in list(lg.filters):
            lg.removeFilter(f)
        lg.addFilter(_LevelText())
        try:
            path = self.log_path(bus.id)
            os.makedirs(self.logs_dir, exist_ok=True)
            fh = _BusLogFile(path, lambda e: self.log(
                f"could not open the log of CAN bus {bus.id!r}: {e}"))
            fh.setFormatter(LineFormatter())
            lg.addHandler(fh)
        except (OSError, ValueError) as e:
            self.log(f"could not open the log of CAN bus {bus.id!r}: {e}")
        lg.addHandler(_ToAllLog(self.log, bus.label()))
        self.loggers[bus.id] = lg
        return lg

    def _forget_logger(self, bus_id: str) -> None:
        lg = self.loggers.pop(bus_id, None)
        if lg is not None:
            for h in list(lg.handlers):
                with suppress(Exception):
                    h.close()
                lg.removeHandler(h)

    def _audit(self, bus_id: str) -> Callable[[str, str, str, str], None]:
        """The hub's audit(user, action, detail, peer): a record in audit.log, the bus's
        name in front of the detail."""
        def audit(user: str, action: str, detail: str, peer: str) -> None:
            name = self._names.get(bus_id, bus_id)
            self.state.audit(peer or "local", action, f"{name}: {detail}" if detail else name,
                             user=user)
        return audit

    # ---------------------------------------------------------------- the running set
    def hub(self, bus_id: str) -> Any:
        """The running hub of a bus, None when it has none (no such bus, switched off, or
        it could not be started)."""
        return self._hubs.get(bus_id)

    def senders(self, bus_id: str) -> list[str]:
        """Whose periodic frames or simulation a bus sends now (without its own list)."""
        if (hub := self._hubs.get(bus_id)) is None or not (sids := hub.sched.senders()):
            return []
        return sorted({s.user for s in hub.sessions() if s.id in sids})

    def status(self, bus_id: str) -> Optional[dict]:
        """The status of one configured bus (snapshot()'s entry), None when there is none."""
        bus = self.state.config.get_can_bus(bus_id)
        return None if bus is None else self._status(bus)

    def snapshot(self) -> list[dict]:
        """The status of every configured bus, in the order of the configuration: its hub's
        snapshot(), or one in that shape with the state "stopped" (switched off) or "error"
        (its hub could not be started: `error` says why)."""
        return [self._status(bus) for bus in self.state.config.can_buses]

    def summary(self) -> list[dict]:
        """A short row per bus (the LAN cluster's node payload): id, name, enabled, state,
        link state, bit rate, frames per second, load, clients."""
        rows = []
        for bus, snap in zip(self.state.config.can_buses, self.snapshot(), strict=True):
            rates = snap.get("rates") or {}
            rows.append({"id": bus.id, "name": bus.name, "enabled": bus.enabled is True,
                         "state": snap.get("state", "stopped"),
                         "link": (snap.get("link") or {}).get("state", "unknown"),
                         "bitrate": ((snap.get("settings") or {}).get("wanted") or {}).get(
                             "bitrate", 0),
                         "rx_fps": rates.get("rx_fps", 0.0),
                         "load_percent": rates.get("load_percent", 0.0),
                         "sessions": len(snap.get("sessions") or [])})
        return rows

    def counts(self) -> dict[str, int]:
        """The dashboard's summary of the CAN buses (3.10.0), without their whole status:
        how many there are, how many run, how many of their alert rules are raised."""
        buses = list(self.state.config.can_buses)
        running = alerts = 0
        for bus in buses:
            hub = self._hubs.get(bus.id)
            if hub is not None and hub.state == "running":
                running += 1
            engine = getattr(self._extras.get(bus.id), "alerts", None)
            if engine is not None:
                alerts += engine.active_count()
        return {"total": len(buses), "running": running, "alerts": alerts}

    def running_text(self) -> str:
        """", N of M CAN bus(es) running" for a status line (sd_notify), "" while no CAN
        bus is set up."""
        buses = self.state.config.can_buses
        if not buses:
            return ""
        running = sum(1 for s in self.snapshot() if s.get("state") == "running")
        return f", {running} of {len(buses)} CAN bus(es) running"

    def _status(self, bus: CanBusConfig) -> dict:
        snap = self._hub_status(bus)
        from .services import services_snapshot
        snap["services"] = services_snapshot(bus, self._services.get(bus.id))
        lend = self.lend.snapshot_part(bus)
        if lend is not None:
            snap["lend"] = lend
        extras = self._extras.get(bus.id)
        if extras is not None:
            try:
                snap.update(extras.status_parts())
            except Exception as e:  # (a part's status never takes the bus's with it)
                snap["extras_error"] = str(e) or type(e).__name__
        if self._jobs is not None:
            running = [j for j in self._jobs.jobs(bus.id) if not j.finished]
            if running:
                snap["jobs"] = [{"id": j.id, "kind": j.kind, "user": j.user, "state": j.state}
                                for j in running]
        return snap

    def _hub_status(self, bus: CanBusConfig) -> dict:
        hub = self._hubs.get(bus.id)
        if hub is not None:
            try:
                return hub.snapshot()
            except Exception as e:
                return placeholder_snapshot(bus, "error", f"no status: {e}")
        lease = self.lend.lease(bus.id)
        if lease is not None:
            return placeholder_snapshot(bus, "lent", "")
        error = self._errors.get(bus.id, "") if bus.enabled else ""
        return placeholder_snapshot(bus, "error" if error else "stopped", error)

    async def start_all(self) -> None:
        """At start-up: a hub for every enabled bus."""
        self._loop = asyncio.get_running_loop()
        async with self._lock:
            self._closed = False
            if self.state.config.can_buses:
                # (first what the helper still has lent out: those buses get no hub yet)
                await self.lend.recover(list(self.state.config.can_buses))
                await self._apply(list(self.state.config.can_buses))
                task = self._health_task
                if task is None or task.done():
                    self._health_task = asyncio.get_running_loop().create_task(
                        self._log_health(), name="can-health")

    async def apply(self, buses: list[CanBusConfig]) -> CanApplied:
        """Bring the hubs in line with `buses` (the configuration's can_buses after a
        change): a hub stops for a bus that is gone or switched off, and starts afresh for
        one whose adapter, bus or record settings changed; another change is applied live
        (CanHub.update; one it can't take starts the hub afresh too); a hub starts for an
        enabled bus that has none. Nothing after stop_all() until start_all()."""
        self._loop = asyncio.get_running_loop()
        async with self._lock:
            if self._closed:
                return CanApplied()
            return await self._apply(list(buses))

    async def restart(self, bus_id: str, before: Callable[[], None] = lambda: None) -> str:
        """Start the hub of an enabled bus afresh. "" when it was, else why not. `before`: called
        once nothing has to be waited for any more, right before the hub is stopped; what it
        raises ends the call and leaves the bus as it runs."""
        async with self._lock:
            bus = self.state.config.get_can_bus(bus_id)
            if self._closed or bus is None or not bus.enabled:
                return "the CAN bus is not running"
            if self.lend.is_lent(bus_id):
                return "the CAN bus's adapter is lent out"
            before()
            hub = self._hubs.pop(bus_id, None)
            if hub is not None:
                await self._stop([(bus_id, hub)], STOP_TIMEOUT_S)
            why = await self._start(bus)
            if not why:
                self.bus_logger(bus).info("restarted")
            await self._sync_services(list(self.state.config.can_buses))
            return why

    async def settings_taken(self, bus: CanBusConfig, hub: Any) -> bool:
        """`hub`, the running hub of `bus`, runs the adapter settings of the bus's `bus`
        section already: they were set live (CanHub.settings_set) and then written into the
        live configuration (live.can_settings_live). The next apply() takes that section as
        the hub's, instead of starting the hub afresh for it; a later change of the section
        (a revert to the saved settings, an edit) does start it afresh. False when `hub` no
        longer runs the bus (it was started afresh meanwhile, from the configuration)."""
        async with self._lock:
            given = self._given.get(bus.id)
            running = self._hubs.get(bus.id)
            if running is None or running is not hub or given is None:
                return False
            given["bus"] = bus.to_dict()["bus"]
            section = copy.deepcopy(bus.bus)
            hub_lock = getattr(running, "_lock", None)   # (as CanHub.update sets its bus)
            with hub_lock if hub_lock is not None else nullcontext():
                running.bus.bus = section  # (what CanHub.update compares)
            return True

    async def _apply(self, buses: list[CanBusConfig]) -> CanApplied:
        done = CanApplied()
        wanted = {b.id: b for b in buses}
        # the USB/IP listeners; a bus that no longer lends ends its lease (and so starts)
        try:
            await self.lend.apply(buses)
        except Exception as e:
            self.log(f"CAN lending: applying the settings failed: {e!r}")
        stop: list[tuple[str, Any]] = []
        restart: list[CanBusConfig] = []
        for bid, hub in list(self._hubs.items()):
            bus = wanted.get(bid)
            if bus is None or not bus.enabled or self.lend.is_lent(bid):
                stop.append((bid, hub))
            elif _restart_needed(self._given[bid], bus.to_dict()):
                stop.append((bid, hub))
                restart.append(bus)
        for bid, _hub in stop:
            del self._hubs[bid]
        # first every hub that stops, so an adapter or a port one gave up is free
        if stop:
            await self._stop(stop, STOP_TIMEOUT_S)
        for bid, _hub in stop:
            bus = wanted.get(bid)
            if bus is None or not bus.enabled:
                done.stopped.append(self._names.get(bid, bid))
                if bus is not None:
                    self.bus_logger(bus).info("stopped")
        for bid, hub in list(self._hubs.items()):
            bus = wanted[bid]
            now = bus.to_dict()
            if now == self._given[bid]:
                continue
            try:
                taken = hub.update(copy.deepcopy(bus))
            except Exception as e:
                self.bus_logger(bus).warning(f"the new settings could not be applied live "
                                             f"({e}): it starts afresh")
                taken = False
            if taken:
                self._given[bid], self._names[bid] = now, bus.label()
                self.bus_logger(bus)  # (its name in all.log)
                done.updated.append(bus.label())
                extras = self._extras.get(bid)
                if extras is not None:
                    try:
                        await extras.update(bus)
                    except Exception as e:
                        self.bus_logger(bus).exception(f"the new settings did not reach its "
                                                       f"signals, alerts or MQTT: {e!r}")
                continue
            del self._hubs[bid]
            await self._stop([(bid, hub)], STOP_TIMEOUT_S)
            restart.append(bus)
        restarting = {b.id for b in restart}
        for bus in buses:
            if not bus.enabled or bus.id in self._hubs or self.lend.is_lent(bus.id):
                if not bus.enabled:
                    self._errors.pop(bus.id, None)
                continue
            why = await self._start(bus)
            if why:
                done.failed.append(f"{bus.label()}: {why}")
            elif bus.id in restarting:
                done.restarted.append(bus.label())
                self.bus_logger(bus).info("started afresh: its adapter, bus or record "
                                          "settings changed")
            else:
                done.started.append(bus.label())
        for bid in [b for b in self.loggers if b not in wanted]:
            self._forget_logger(bid)
        for bid in [b for b in self._errors if b not in wanted]:
            del self._errors[bid]
        for bid in [b for b in self._locks if b not in wanted]:
            del self._locks[bid]
        for bid in [b for b in self._names if b not in wanted and b not in self._hubs]:
            del self._names[bid]
        await self._sync_services(buses)
        self._watch()
        return done

    async def _sync_services(self, buses: list[CanBusConfig]) -> None:
        """The network services of every running bus as its settings say; those of a bus
        that does not run stop."""
        wanted = {b.id: b for b in buses if b.enabled and b.id in self._hubs}
        for bid in [b for b in self._services if b not in wanted]:
            try:
                await self._services.pop(bid).stop()
            except Exception as e:
                self.log(f"[{self._names.get(bid, bid)}] ERROR: stopping its network services "
                         f"failed: {e!r}")
        for bid, bus in wanted.items():
            sset = self._services.get(bid)
            if sset is None:
                from .services import ServiceSet, any_wanted
                if not any_wanted(bus):
                    continue
                sset = self._services[bid] = ServiceSet(bid, self.bus_logger(bus))
            try:
                await sset.apply(copy.deepcopy(bus), self._hubs[bid])
            except Exception as e:  # (one bus's services never stop the others)
                self.bus_logger(bus).exception(f"its network services failed: {e!r}")
            if not sset.services:
                del self._services[bid]

    async def _start(self, bus: CanBusConfig) -> str:
        """Make and start the hub of `bus` ("" when it started, else why not, which its
        status then says). Its traffic history's store is opened first (a new bus: now,
        not at the history's next look at the configuration), so the hub's start is in it."""
        line = await self._history_line(bus.id)
        try:
            hub = await asyncio.to_thread(self._make_hub, bus, line)
        except Exception as e:  # its module missing, a backend this computer has none of
            why = str(e) or type(e).__name__
            self._errors[bus.id] = why
            self.bus_logger(bus).error(f"could not be started: {why}")
            return why
        self._hubs[bus.id] = hub
        self._given[bus.id], self._names[bus.id] = bus.to_dict(), bus.label()
        self._errors.pop(bus.id, None)
        await self._start_extras(bus, hub)
        return ""

    async def _start_extras(self, bus: CanBusConfig, hub: Any) -> None:
        """The signals, simulation, alerts and MQTT of a hub that started (none for a
        stand-in without sessions)."""
        if not hasattr(hub, "open_session"):
            return
        from .extras import BusExtras
        notifier = getattr(self.state, "notifier", None)
        extras = BusExtras(hub, bus, log=self.bus_logger(bus),
                           emit=getattr(notifier, "emit", None), traces_dir=self.traces_dir,
                           busy_files=self.busy_trace_files)
        try:
            await extras.start()
        except Exception as e:  # (the bus runs without them)
            self.bus_logger(bus).exception(f"its signals, alerts or MQTT could not be "
                                           f"started: {e!r}")
        self._extras[bus.id] = extras

    async def _history_line(self, bus_id: str) -> Any:
        """The bus's line of the traffic history (its store opened when the history is on),
        None without a history (a stand-in state of the tests)."""
        history = getattr(self.state, "history", None)
        if history is None:
            return None
        from ..history.manager import bus_key
        key = bus_key(bus_id)
        try:
            await history.ensure(key)
        except Exception as e:  # (the bus runs without; the history says why in the log)
            self.log(f"CAN bus {bus_id}: its traffic history could not be opened: {e!r}")
        return history.line(key)

    def _make_hub(self, bus: CanBusConfig, line: Any = None) -> Any:
        """A started hub for `bus`, recording into the traffic history `line` (None: none).
        Blocking (a worker thread)."""
        factory = self.hub_factory or _default_hub_factory()
        lg = self.bus_logger(bus)
        path = self.data_path(bus.id)
        os.makedirs(path, exist_ok=True)
        if not self._dir_ready:
            self._own_can_dir()
        made = self.backend_factory

        def backend_factory(b: CanBusConfig) -> CanBackend:
            return made(b, lg) if made is not None else make_backend(b, lg.info)

        # (a copy: what the hub runs changes only through update())
        hub = factory(copy.deepcopy(bus), backend_factory=backend_factory, log=lg,
                      audit=self._audit(bus.id), data_dir=path)
        if line is not None:
            from .history import attach
            attach(hub, line, lg)
        share_locks = getattr(hub, "share_locks", None)
        if share_locks is not None:
            share_locks(self._locks.setdefault(bus.id, {}))
        hub.start()
        return hub

    async def _stop(self, hubs: list[tuple[str, Any]], timeout: float,
                    budget: Optional[float] = None) -> None:
        """Stop `hubs` for at most `timeout` seconds (_stop_hubs); `budget`: the time the
        log line names (the whole of stop_all's), else `timeout`. Their buses' services
        let their clients go first (the listeners stay until _sync_services)."""
        deadline = time.monotonic() + timeout
        for bid, _hub in hubs:
            sset = self._services.get(bid)
            if sset is not None:
                sset.detach()
            if self._jobs is not None:
                self._jobs.cancel_bus(bid)
        extras = [x for x in (self._extras.pop(bid, None) for bid, _hub in hubs)
                  if x is not None]
        if extras:  # (they hold sessions of the hubs: first; at most a third of the time)
            tasks = {asyncio.create_task(self._stop_extras(x), name="can-extras-stop")
                     for x in extras}
            # one that takes longer goes on beside the hub's stop: cancelled, the parts after
            # the one it waits for (threads, an MQTT client) would stay, and the hub with them
            self._ending |= tasks
            for t in tasks:
                t.add_done_callback(self._ending.discard)
            await asyncio.wait(tasks, timeout=max(0.1, timeout / 3))
            timeout = max(0.1, deadline - time.monotonic())
        late = await asyncio.to_thread(self._stop_hubs, hubs, timeout)
        if late:
            names = ", ".join(sorted(self._names.get(bid, bid) for bid in late))
            self.log(f"stopping: {len(late)} CAN bus(es) did not stop within "
                     f"{budget or timeout:g} s, left to finish on their own: {names}")

    @staticmethod
    async def _stop_extras(extras: Any) -> None:
        with suppress(Exception):
            await extras.stop()

    def _stop_hubs(self, hubs: list[tuple[str, Any]], timeout: float) -> list[str]:
        """Stop the hubs side by side, for at most `timeout` seconds in all; the ids of those
        still stopping then (their threads end on their own). Blocking."""
        deadline = time.monotonic() + timeout

        def stop(bid: str, hub: Any) -> None:
            try:
                hub.stop(timeout)
            except Exception as e:
                self.log(f"[{self._names.get(bid, bid)}] ERROR: stopping it failed: {e!r}")

        threads = []
        for bid, hub in hubs:
            t = threading.Thread(target=stop, args=(bid, hub), name=f"can-stop-{bid}",
                                 daemon=True)
            t.start()
            threads.append((bid, t))
        late = []
        for bid, t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
            if t.is_alive():
                late.append(bid)
        return late

    async def stop_all(self, timeout: float = STOP_TIMEOUT_S) -> None:
        """At shutdown: stop every hub, side by side, for at most `timeout` seconds in all
        (a hub still stopping then is logged and left to end on its own). No hub starts
        afterwards until start_all()."""
        self._closed = True
        deadline = time.monotonic() + timeout
        for name in ("_watch_task", "_observe_task", "_health_task"):
            task = getattr(self, name)
            setattr(self, name, None)
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
        locked = False
        with suppress(asyncio.TimeoutError):  # an apply() under way ends within its bounds
            await asyncio.wait_for(self._lock.acquire(), max(0.1, deadline - time.monotonic()))
            locked = True
        try:
            services, self._services = list(self._services.values()), {}
            if services:  # (at most half the time: the hubs need theirs)
                with suppress(Exception):
                    await asyncio.wait_for(asyncio.gather(*(s.stop() for s in services)),
                                           max(0.1, (deadline - time.monotonic()) / 2))
            with suppress(Exception):
                await asyncio.wait_for(self.lend.stop(), max(0.1, deadline - time.monotonic()))
            if self._records is not None:  # (its timelines: the jobs end with their buses)
                with suppress(Exception):
                    await asyncio.to_thread(self._records.stop_all,
                                            min(0.5, max(0.1, deadline - time.monotonic()) / 4))
            hubs = list(self._hubs.items())
            self._hubs.clear()
            if hubs:
                await self._stop(hubs, max(0.1, deadline - time.monotonic()), timeout)
        finally:
            if locked:
                self._lock.release()

    # ---------------------------------------------------------------- a lent adapter
    async def begin_lend(self, bus_id: str) -> None:
        """The bus's adapter is lent out (lend.py): its hub stops and none starts until
        end_lend(). LendError when the lease ended while this waited for its turn (a change
        that switched lending off): the hub runs on."""
        async with self._lock:
            if not self.lend.is_lent(bus_id):
                raise LendError("conflict", "The lease ended before it began: lending was "
                                            "switched off for the bus.")
            hub = self._hubs.pop(bus_id, None)
            if hub is not None:
                await self._stop([(bus_id, hub)], STOP_TIMEOUT_S)
                bus = self.state.config.get_can_bus(bus_id)
                if bus is not None:
                    self.bus_logger(bus).info("stopped: its adapter is lent out")
            self._watch()

    async def end_lend(self, bus_id: str) -> None:
        """The lease is over: the hub of an enabled bus starts again (it opens the adapter
        when the device is back and sets it up with the bus's settings)."""
        async with self._lock:
            bus = self.state.config.get_can_bus(bus_id)
            if self._closed or bus is None or not bus.enabled or bus_id in self._hubs or \
                    self.lend.is_lent(bus_id):
                return
            why = await self._start(bus)
            if not why:   # (the hub says "adapter … open" once the adapter is there)
                self.bus_logger(bus).info("started again: the lease is over")
            await self._sync_services(list(self.state.config.can_buses))
            self._watch()

    # ---------------------------------------------------------------- a missing adapter
    def _watch(self) -> None:
        """While hubs run: every WATCH_S, one whose adapter is missing is asked to open it
        again (CanHub.reopen, when the hub has it)."""
        task = self._watch_task
        running = task is not None and not task.done()
        if self._hubs and not running:
            self._watch_task = asyncio.get_running_loop().create_task(self._watch_loop(),
                                                                      name="can-watch")
        elif not self._hubs and task is not None:
            task.cancel()
            self._watch_task = None
        task = self._observe_task
        running = task is not None and not task.done()
        if self._extras and not running:
            self._observe_task = asyncio.get_running_loop().create_task(
                self._observe_loop(), name="can-observe")
        elif not self._extras and task is not None:
            task.cancel()
            self._observe_task = None

    async def _watch_loop(self) -> None:
        while True:
            await asyncio.sleep(WATCH_S)
            try:
                self._watch_starters()
            except Exception as e:  # never ends the watch
                self.log(f"ERROR: looking at who started the CAN jobs failed: {e!r}")
            for bid, hub in list(self._hubs.items()):
                reopen = getattr(hub, "reopen", None)
                if reopen is None:
                    continue
                try:
                    if hub.snapshot().get("state") == "adapter-missing":
                        await asyncio.to_thread(reopen)
                except Exception as e:  # never ends the watch
                    self.log(f"[{self._names.get(bid, bid)}] ERROR: opening its adapter "
                             f"again failed: {e!r}")

    def _watch_starters(self) -> None:
        """A job that sends frames ends once whoever started it may not any more (the token
        revoked, the account deleted or below operator), as the console's jobs do."""
        lock = getattr(self.state, "config_lock", None)
        if lock is not None and lock.locked():   # (a change that may still be rolled back)
            return
        for job in self.jobs.jobs():
            who = job.starter
            if who is None or job.finished or not job.transmits or \
                    self.state.sequences.may_still_write(who):
                continue
            job.revoke(f"{who.label} may not transmit any more.")
            self.log(f"[{self._names.get(job.hub.bus.id, job.hub.bus.id)}] CAN job {job.id} "
                     f"({job.kind}) ended: {who.label} may not transmit any more")

    async def _observe_loop(self) -> None:
        while True:
            await asyncio.sleep(OBSERVE_S)
            extras = list(self._extras.items())
            if extras:
                await asyncio.to_thread(self._sample, extras)

    def _sample(self, extras: list[tuple[str, Any]]) -> None:
        for bid, x in extras:
            try:
                x.sample()
            except Exception as e:  # never ends the sampling
                self.log(f"[{self._names.get(bid, bid)}] ERROR: sampling its status for the "
                         f"diagnosis failed: {e!r}")

    # ---------------------------------------------------------------- what runs beside a hub
    def extras(self, bus_id: str) -> Any:
        """The signals, simulation, alerts and MQTT of a running bus (extras.BusExtras),
        None when it has no running hub."""
        return self._extras.get(bus_id)

    @property
    def jobs(self) -> Any:
        """The jobs of the buses (jobs.JobRegistry; made when first asked for)."""
        if self._jobs is None:
            from .jobs import JobRegistry
            self._jobs = JobRegistry()
        return self._jobs

    @property
    def records(self) -> Any:
        """The recordings of the buses (record.RecordManager: captures, exports, replays,
        timelines, the files in traces/can; made when first asked for)."""
        if self._records is None:
            from .record import RecordManager  # (imported only when recordings are used)
            self._records = RecordManager(self)
        if self._records.loop is None:
            self._records.loop = self._loop or _running_loop()
        return self._records

    def busy_trace_files(self) -> set[str]:
        """The paths in traces/can being written or replayed now (RecordManager.busy_files;
        none while no recording was asked for): what a continuous trace's retention leaves
        alone. Called from the trace's thread; does not make the RecordManager."""
        records = self._records
        return records.busy_files() if records is not None else set()

    async def run_trace_maintenance(self) -> int:
        """The hourly retention of the CAN trace files (RecordManager.maintenance; it
        looks for traces/can first and makes no folder). Returns how many files went."""
        if not self.state.config.can_buses:
            return 0
        return await asyncio.to_thread(self.records.maintenance)

    def job_audit(self, bus_id: str) -> Callable[[str, str, str, str], None]:
        """The audit callback of a job of a bus (its records name the bus)."""
        return self._audit(bus_id)

    def db_folder(self, bus_id: str) -> str:
        """<data>/can/<bus id>/db, the bus's database files (made when missing). Raises
        ValueError for anything but a valid id. Blocking."""
        path = os.path.join(self.data_path(bus_id), "db")
        os.makedirs(path, exist_ok=True)
        if not self._dir_ready:
            self._own_can_dir()
        return path

    # ---------------------------------------------------------------- diagnosis
    def health(self, refresh: bool = False) -> dict:
        """The health report of this computer's CAN side (diag.health_report) in the
        language of the caller, made again after HEALTH_TTL_S or with `refresh`.
        Blocking (a worker thread)."""
        from .. import i18n
        from .diag import health_report, open_adapters
        lang = i18n.current()
        try:
            hubs = list(self._hubs.values())
        except RuntimeError:  # (changed meanwhile on the event loop: the next one has them)
            hubs = []
        links = []
        for hub in hubs:
            with suppress(Exception):
                links.append(hub.link())
        cached = self._health.get(lang)
        if cached is not None and not refresh and time.monotonic() - cached[0] < HEALTH_TTL_S:
            # (what the system says is kept; the open adapters are always the ones now)
            return {**cached[1], "adapters_open": open_adapters(links)}
        report = health_report(links=links)
        self._health[lang] = (time.monotonic(), report)
        return report

    def diagnosis(self, bus_id: str) -> list[dict]:
        """The diagnosis of a bus (diag.diagnose: findings worst first, in the caller's
        language), with the health report's findings. Blocking (a worker thread)."""
        from .diag import DiagInput, analyse, diagnose
        try:
            health: Optional[dict] = self.health()
        except Exception as e:
            self.log(f"CAN: the health report failed: {e!r}")
            health = None
        health = _health_for(health, next((b for b in self.state.config.can_buses
                                            if b.id == bus_id), None))
        hub = self._hubs.get(bus_id)
        extras = self._extras.get(bus_id)
        if hub is None or not hasattr(hub, "recent"):
            snap = self.status(bus_id) or {}
            return analyse(DiagInput(snap, health=health, now=time.time()))
        return diagnose(hub, extras.observer if extras is not None else None, health=health)

    async def _log_health(self) -> None:
        """At start-up (with CAN buses): the health report's lines in the log."""
        from .diag import health_lines
        try:
            report = await asyncio.to_thread(self.health, True)
        except Exception as e:
            self.log(f"CAN: the health report failed: {e!r}")
            return
        for line in health_lines(report):
            self.log(line)

    # ---------------------------------------------------------------- adapters
    def adapters(self) -> list[dict]:
        """What a bus's adapter can be (the form's choice): the CAN interfaces of this
        computer (Linux, socketcan.list_adapters), what python-can finds
        (pythoncan.list_adapters), and always the simulated bus. A backend this computer
        doesn't have, or one whose module is missing, adds none. Blocking: it asks the
        system (asyncio.to_thread)."""
        out: list[dict] = []
        if sys.platform.startswith("linux"):
            out += self._listed("socketcan")
        out += self._listed("pythoncan")
        out.append(dict(SIM_ADAPTER, caps=list(SIM_ADAPTER["caps"]),
                        modes=list(SIM_ADAPTER["modes"])))
        return out

    def _listed(self, backend: str) -> list[dict]:
        try:
            module = importlib.import_module(f"{__package__}.{backend}")
        except ImportError:
            return []
        lister = getattr(module, "list_adapters", None)
        if lister is None:
            return []
        try:
            found = lister()
        except (ImportError, BackendError):  # (python-can not installed, not this OS)
            return []
        except Exception as e:
            self.log(f"CAN: listing the {backend} adapters failed: {e!r}")
            return []
        return [e for e in (_adapter_entry(backend, item) for item in found or ())
                if e is not None]

    # ---------------------------------------------------------------- files
    def delete_files(self, bus_id: str) -> None:
        """Delete a bus's files: its folder, its log and its traces (a bus deleted).
        Blocking."""
        self._forget_logger(bus_id)
        self._delete(bus_id)

    def _delete(self, bus_id: str, can_folder: bool = True) -> int:
        """Delete what belongs to `bus_id` in the CAN folders (in <data>/can too unless
        `can_folder` is False); how many entries went."""
        if not valid_mapping_id(bus_id):
            return 0
        gone = 0
        folders = ((self.can_dir,) if can_folder else ()) + (self.traces_dir,)
        for path in (os.path.join(folder, bus_id) for folder in folders):
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
                gone += not os.path.exists(path)
        with suppress(OSError):
            os.remove(self.log_path(bus_id))
            gone += 1
        try:
            names = os.listdir(self.traces_dir)
        except OSError:
            names = []
        for fn in names:
            if fn.startswith(f"{bus_id}-"):
                with suppress(OSError):
                    os.remove(os.path.join(self.traces_dir, fn))
                    gone += 1
        return gone

    def prune_files(self) -> None:
        """At start-up: delete the files of CAN buses that no longer exist (left by a
        deleted config.json, a backup restore, a replace import, a hand edit): the folders
        in <data>/can, the logs in logs/can and the traces in traces/can that no configured
        bus's id names. Logged when it deleted something. <data>/can only when ser2netweb
        made it (CAN_DIR_MARK): a can/ folder of the user's own is never touched."""
        valid = {b.id for b in self.state.config.can_buses}
        ids: set[str] = set()
        own = os.path.isfile(os.path.join(self.can_dir, CAN_DIR_MARK))
        for directory in ((self.can_dir, self.traces_dir) if own else (self.traces_dir,)):
            with suppress(OSError):
                for fn in os.listdir(directory):
                    path = os.path.join(directory, fn)
                    if os.path.isdir(path):
                        ids.add(fn)
                    elif directory == self.traces_dir and "-" in fn:
                        ids.add(fn.partition("-")[0])
        with suppress(OSError):
            ids |= {fn[:-4] for fn in os.listdir(self.logs_dir) if fn.endswith(".log")}
        gone = [bid for bid in sorted(ids - valid) if self._delete(bid, own)]
        if gone:
            self.log(f"removed the files of {len(gone)} CAN bus(es) that no longer exist")


# the health report's findings that concern a bus of the backend: the computer's SocketCAN
# side means nothing to a simulated bus, python-can's nothing to a SocketCAN one
_PYTHON_CAN_FINDINGS = {"python-can-missing"}


def _health_for(health: Optional[dict], bus: Any) -> Optional[dict]:
    if health is None or bus is None:
        return health
    from .backend import default_backend
    kind = bus.adapter.backend if bus.adapter.backend != "auto" else default_backend()
    findings = list(health.get("findings") or [])
    if kind == "sim":
        findings = []
    elif kind == "pythoncan":
        findings = [f for f in findings if f.get("code") in _PYTHON_CAN_FINDINGS]
    else:
        findings = [f for f in findings if f.get("code") not in _PYTHON_CAN_FINDINGS]
    return {**health, "findings": findings}
