"""Rest-bus simulation: the server plays some nodes of a CAN database, so that the device
under test sees the rest of its bus.

Every message a chosen node sends (its senders in the database) goes out at its cycle time
(GenMsgCycleTime), with its signals at their start values (signals.start_values, else
GenSigStartValue, else 0), changed live with set_value(), its rolling counter and checksum
filled in (signals.e2e). A message without a cycle time is an event message: it goes out
when send() asks. The frames are periodic jobs of the hub's scheduler (absolute deadlines,
no drift; held back while the bus load is above tx.max_load_percent, those beats skipped
and counted), whose data is made at each beat from the values of that moment.

The simulation is one job of one user: start() opens a session of kind "job" for that
user (operator or admin), stop() closes it and the frames stop with it. It is refused
while the bus may not transmit (HubError with the hub's refusal code: stopped,
listen-only, tx-disabled, not-allowed, locked) and when the chosen nodes send nothing; a
message the bus can't send (an identifier tx.allow_ids does not allow, CAN FD on a classic
bus, a length no frame has) is left out, and the status says why. One audit record when it
starts and one when it stops.

When the databases are read again (a file replaced), a running simulation starts again
with the new definitions, for the same user and nodes; values set live are kept for the
signals that are still there. With signals.autostart the nodes of signals.simulate are
played (as user "restbus") whenever the bus can transmit, unless a user stopped it: while
it can't, one thread looks again every RETRY_S, as not every reason that ends (transmission
switched on, a lock released or run out) is told. A change of signals.simulate starts an
automatic simulation again with the new nodes; new start values reach every running
simulation, except for the signals set live."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from .decode.dbc import EncodeError, MessageDef, to_physical
from .frame import TxRequest, fmt_id
from .hub import ROLE_RANK, HubError, Session
from .scheduler import frame_problem
from .signals import BusSignals, SignalIndex, SignalsError, raw_value

AUTOSTART_USER = "restbus"
_SESSION_KIND = "job"
_GENERAL = ("stopped", "listen-only", "tx-disabled", "not-allowed", "locked")
RETRY_S = 1.0       # how often an automatic start looks whether the bus can transmit


@dataclass(eq=False)
class _SimMessage:
    msg: MessageDef
    flags: int
    raws: dict[str, Any]
    base: bytes = b""          # pack(raws): what each beat starts from
    job: str = ""              # its periodic job ("" = an event message)
    sent_once: int = 0         # send() calls that went out
    edited: set[str] = field(default_factory=set)


class RestBus:
    """The rest-bus simulation of one bus (see the module's text)."""

    def __init__(self, signals: BusSignals) -> None:
        self.signals = signals
        self.hub = signals.hub
        self._lock = threading.Lock()   # never held while calling into the hub
        self._session: Optional[Session] = None
        self._user = ""
        self._role = ""
        self._peer = ""
        self._nodes: list[str] = []
        self._since = 0.0
        self._msgs: dict[str, _SimMessage] = {}
        self._skipped: list[dict[str, str]] = []
        self._edits: dict[str, dict[str, Any]] = {}     # message -> signal -> raw
        self.error = ""                 # why the last start (an automatic one) failed
        self.error_code = ""            # ... the refusal's code
        self._user_stopped = False      # autostart waits for the next config change
        self._starting = threading.Lock()   # held for each start and stop as a whole
        self._start_values = signals.cfg.start_values   # what the running one started with
        self._waiting = False           # the automatic start's thread is there ...
        self._look = threading.Event()  # ... and is to look now
        self._closed = False
        signals.add_index_listener(self._index_changed)
        signals.add_state_listener(self._state_changed)

    # ------------------------------------------------------------------ what can be played
    def nodes(self) -> list[dict[str, Any]]:
        """The nodes of the databases and what they send: [{name, messages, cyclic}]."""
        index = self.signals.index
        count = {node: [0, 0] for node in index.nodes}
        for m in index.messages():
            for node in set(m.senders):
                if node in count:
                    count[node][0] += 1
                    count[node][1] += bool(m.cycle_time)
        return [{"name": node, "messages": count[node][0], "cyclic": count[node][1]}
                for node in index.nodes]

    @property
    def running(self) -> bool:
        s = self._session
        return s is not None and not s.closed

    # ------------------------------------------------------------------ start / stop
    def start(self, user: str, role: str = "operator", *, peer: str = "",
              nodes: Optional[list[str]] = None) -> dict[str, Any]:
        """Plays `nodes` (default signals.simulate) for `user`; the status (snapshot()).
        Raises HubError: not-allowed (a viewer), running (already: stop it first),
        no-database, unknown-node, nothing-to-send, or the hub's refusal code."""
        if ROLE_RANK.get(role, 0) < 1:
            raise HubError("not-allowed", "The rest-bus simulation needs the operator role.")
        with self._starting:
            if self.running:
                raise HubError("running", f"The rest-bus simulation runs already (started "
                               f"by {self._user}).")
            out = self._start(user, role, peer, list(nodes if nodes is not None
                                                     else self.signals.cfg.simulate))
            self._user_stopped = False
            return out

    def _start(self, user: str, role: str, peer: str, nodes: list[str]) -> dict[str, Any]:
        index = self.signals.index
        if not len(index):
            raise HubError("no-database", "This bus has no database to simulate nodes of.")
        if not nodes:
            raise HubError("unknown-node", "Choose the nodes to simulate.")
        unknown = [n for n in nodes if n not in index.nodes]
        if unknown:
            raise HubError("unknown-node", f"No node {', '.join(unknown)} in the databases.")
        messages = [m for m in index.messages() if set(m.senders) & set(nodes)]
        if not messages:
            raise HubError("nothing-to-send", f"{', '.join(nodes)} send no messages.")
        code = self._refusal(user)      # (asked before the session: the history lists those)
        if code is not None:
            raise HubError(code, f"The bus can't transmit now: {code}.")
        s = self.hub.open_session(_SESSION_KIND, user, role, peer, True, None)
        try:
            code = self.hub.tx_refusal(s, messages[0].can_id, 0, True)
            if code in _GENERAL:
                raise HubError(code, f"The bus can't transmit now: {code}.")
            start_values = self.signals.cfg.start_values
            sims, skipped = self._make(messages)
            for sim in sims.values():
                if not sim.msg.cycle_time:
                    code = (self.hub.tx_refusal(s, sim.msg.can_id, sim.flags, True)
                            or frame_problem(sim.msg.can_id, sim.flags, len(sim.base), sim.base))
                    if code in _GENERAL:
                        raise HubError(code, f"The bus can't transmit now: {code}.")
                    if code is not None:
                        skipped.append({"message": sim.msg.name, "id": fmt_id(sim.msg.can_id),
                                        "why": code})
                    continue
                req = TxRequest(0, sim.msg.can_id, sim.flags, len(sim.base), sim.base, 0, 0)
                try:
                    sim.job = self.hub.periodic_add(
                        s, req, int(sim.msg.cycle_time) * 1_000_000, source=self._source(sim),
                        note=f"rest-bus {sim.msg.name}", audit=False)
                except HubError as e:
                    if e.code in _GENERAL:
                        raise
                    skipped.append({"message": sim.msg.name, "id": fmt_id(sim.msg.can_id),
                                    "why": e.code})
            left_out = {k["message"] for k in skipped}
            playing = {n: x for n, x in sims.items() if n not in left_out}
            if not playing:
                raise HubError("nothing-to-send", "None of the messages of "
                               f"{', '.join(nodes)} can be sent on this bus.")
        except BaseException:
            self.hub.close_session(s)
            raise
        with self._lock:   # (the error of an earlier attempt goes as it starts running)
            self.error = self.error_code = ""
            self._session, self._user, self._role, self._peer = s, user, role, peer
            self._nodes, self._since = list(nodes), time.time()
            self._msgs, self._skipped = playing, skipped
            self._start_values = start_values
            self._take_start_values()    # (changed while this start was under way)
        cyclic = sum(1 for x in playing.values() if x.job)
        self.hub.record_audit(user, "can_restbus_start",
                              f"rest-bus simulation of {', '.join(nodes)}: {cyclic} cyclic, "
                              f"{len(playing) - cyclic} event message(s)"
                              + (f", {len(skipped)} left out" if skipped else ""), peer)
        for k in skipped:
            self.hub.log.warning("CAN bus %s: rest-bus simulation: %s (%s) left out: %s",
                                 self.hub.bus.label(), k["message"], k["id"], k["why"])
        return self.snapshot()

    def _refusal(self, user: str) -> Optional[str]:
        """Why the bus as a whole can't transmit for `user` now (one of _GENERAL), or None."""
        hub = self.hub
        if hub.state != "running":
            return "stopped"
        if not hub.takes_part():
            return "listen-only"
        if not hub.bus.tx.enabled:
            return "tx-disabled"
        return "locked" if hub.lock_holder("tx") not in (None, user) else None

    def _make(self, messages: list[MessageDef]) -> tuple[dict[str, _SimMessage],
                                                         list[dict[str, str]]]:
        sims: dict[str, _SimMessage] = {}
        skipped: list[dict[str, str]] = []
        for m in messages:
            raws = self.signals.start_raws(m)
            edited = set()
            for sname, raw in self._edits.get(m.name, {}).items():
                if sname in raws:
                    raws[sname] = raw
                    edited.add(sname)
            sim = _SimMessage(m, self.signals.flags_of(m), raws, edited=edited)
            sim.base = self.signals.frame_data(m, raws, e2e=False)
            sims[m.name] = sim
        return sims, skipped

    def _source(self, sim: _SimMessage) -> Any:
        """The data of each beat (the scheduler's thread, its lock held: no hub calls)."""
        signals = self.signals

        def source() -> bytes:
            data = bytearray(sim.base)
            signals.e2e.apply(sim.msg, data)
            return bytes(data)
        return source

    def stop(self, user: str = "", *, peer: str = "", reason: str = "") -> bool:
        """Ends the simulation (False: none ran). Waits for a start under way, which it then
        ends too. Stopped by a `user`, the values set live are gone (somebody else's start
        begins with the start values), and an automatic start that waits for the bus gives
        up."""
        with self._starting:
            if user:
                with self._lock:
                    self._edits.clear()
                if self._waiting:
                    self._user_stopped = True
                    self._look.set()
            return self._stop(user, peer, reason)

    def _stop(self, user: str = "", peer: str = "", reason: str = "") -> bool:
        with self._lock:
            s, self._session = self._session, None
            who, peer = self._user, peer or self._peer
            self._msgs, self._skipped = {}, []
        if s is None:
            return False
        self.hub.close_session(s)
        if user:
            self._user_stopped = True
        self.hub.record_audit(user or who, "can_restbus_stop",
                              "rest-bus simulation stopped" + (f": {reason}" if reason else ""),
                              peer)
        return True

    # ------------------------------------------------------------------ live
    def set_value(self, message: str, signal: str, value: Any) -> Any:
        """Sets a signal of a simulated message (a physical value, or a value table's name);
        the next frame carries it. The raw value. SignalsError: not simulated, no such
        signal, a value out of its range."""
        return self.set_values([(message, signal, value)])[0]

    def set_values(self, values: list[tuple[str, str, Any]]) -> list[Any]:
        """set_value() for several (message, signal, value): all of them, those of one
        message in one frame, or none when one is refused (SignalsError). The raw values."""
        out: list[Any] = []
        new: dict[str, dict[str, Any]] = {}
        with self._lock:
            for message, signal, value in values:
                sim = self._msgs.get(message)
                if sim is None:
                    raise SignalsError("unknown-message", f"{message!r} is not simulated")
                sig = next((x for x in sim.msg.signals if x.name == signal), None)
                if sig is None:
                    raise SignalsError("unknown-signal", f"message {message} has no signal "
                                       f"{signal!r}")
                try:
                    raw = raw_value(sig, value)
                except EncodeError as e:
                    raise SignalsError("bad-value", str(e)) from None
                new.setdefault(message, {})[signal] = raw
                out.append(raw)
            made = [(self._msgs[message], raws, self.signals.frame_data(
                self._msgs[message].msg, {**self._msgs[message].raws, **raws}, e2e=False))
                for message, raws in new.items()]
            for sim, raws, base in made:
                sim.base = base
                sim.raws = {**sim.raws, **raws}
                sim.edited.update(raws)
                self._edits.setdefault(sim.msg.name, {}).update(raws)   # (existing signals)
        return out

    def reset_values(self) -> None:
        """Back to the start values (the next frames)."""
        with self._lock:
            self._edits.clear()
            for sim in self._msgs.values():
                sim.raws = self.signals.start_raws(sim.msg)
                sim.base = self.signals.frame_data(sim.msg, sim.raws, e2e=False)
                sim.edited.clear()

    def _take_start_values(self) -> None:
        """New start values in the messages that run (_lock held); a signal set live keeps
        its value."""
        values = self.signals.cfg.start_values
        if values == self._start_values:
            return
        self._start_values = values
        for sim in self._msgs.values():
            raws = self.signals.start_raws(sim.msg)
            raws.update({name: sim.raws[name] for name in sim.edited})
            sim.base = self.signals.frame_data(sim.msg, raws, e2e=False)
            sim.raws = raws

    def send(self, message: str, *, ref: int = 0) -> str:
        """Sends a simulated message once now (an event message, or a cyclic one once
        more): "queued" or the refusal code. SignalsError when it is not simulated."""
        with self._lock:
            s = self._session
            sim = self._msgs.get(message)
            if s is None or sim is None:
                raise SignalsError("unknown-message", f"{message!r} is not simulated")
            data = bytearray(sim.base)
        self.signals.e2e.apply(sim.msg, data)
        req = TxRequest(ref, sim.msg.can_id, sim.flags, len(data), bytes(data), 0, 0)
        code = self.hub.submit(s, [req])[0]
        if code == "queued":
            sim.sent_once += 1
        return code

    # ------------------------------------------------------------------ status
    def summary(self) -> dict[str, Any]:
        """The little of snapshot() that the bus's status has: running, user, since, nodes and
        the number of messages. Cheap (every page that shows the bus asks for it)."""
        with self._lock:
            s = self._session
            return {"running": s is not None and not s.closed, "user": self._user,
                    "nodes": list(self._nodes), "since": self._since,
                    "messages": len(self._msgs)}

    def snapshot(self) -> dict[str, Any]:
        """JSON-ready: running, user, since, nodes, and per message its id, cycle, job
        counters (sent, skipped, failed, measured period) and signal values (raw and
        physical); `skipped`: the messages left out and why; `error`: why the last
        automatic start failed, `error_code` the refusal's code."""
        with self._lock:
            s = self._session
            msgs = list(self._msgs.values())
            skipped = list(self._skipped)
            head = {"running": s is not None and not s.closed, "user": self._user,
                    "role": self._role, "since": self._since, "nodes": list(self._nodes)}
        jobs = {j["id"]: j for j in self.hub.periodic_list(s)} if s is not None else {}
        out = []
        for sim in msgs:
            job = jobs.get(sim.job, {})
            values = {}
            for sig in sim.msg.signals:
                raw = sim.raws.get(sig.name, 0)
                values[sig.name] = {"raw": raw, "value": to_physical(sig, raw, False),
                                    "unit": sig.unit, "edited": sig.name in sim.edited}
            out.append({"name": sim.msg.name, "id": fmt_id(sim.msg.can_id),
                        "cycle_ms": sim.msg.cycle_time, "job": sim.job,
                        "sent": job.get("sent", sim.sent_once),
                        "skipped": job.get("skipped", 0), "failed": job.get("failed", 0),
                        "measured_period_ms": job.get("measured_period_ms"),
                        "data": job.get("data", sim.base.hex()), "signals": values})
        return {**head, "messages": out, "skipped": skipped, "error": self.error,
                "error_code": self.error_code,
                "autostart": bool(self.signals.cfg.autostart),
                "available": self.nodes()}

    # ------------------------------------------------------------------ automatic
    def configure(self) -> None:
        """After a config change (call it after BusSignals.configure()): new start values are
        in the next frames, and autostart may try again (also with other nodes)."""
        self._user_stopped = False
        with self._lock:
            self._take_start_values()
        self.maybe_autostart()

    def _other_nodes(self) -> bool:
        """Whether the automatic simulation that runs plays other nodes than configured."""
        cfg = self.signals.cfg
        with self._lock:
            return (self.running and self._user == AUTOSTART_USER and cfg.autostart
                    and bool(cfg.simulate) and set(self._nodes) != set(cfg.simulate))

    def maybe_autostart(self) -> None:
        """With signals.autostart: plays signals.simulate unless it runs, a user stopped
        it, or the bus can't transmit (why: `error`; tried again until it can). In a thread
        of its own, one at a time."""
        cfg = self.signals.cfg
        if (self._closed or not cfg.autostart or not cfg.simulate or self._user_stopped
                or not len(self.signals.index) or self.running and not self._other_nodes()):
            return
        with self._lock:
            self._look.set()
            if self._waiting:
                return
            self._waiting = True
        threading.Thread(target=self._autostart, name="can-restbus-start",
                         daemon=True).start()

    def _autostart(self) -> None:
        while True:
            self._look.clear()
            again = False
            try:
                again = self._try_autostart()
            except Exception:
                self.hub.log.exception("CAN bus %s: the rest-bus simulation could not be "
                                       "started", self.hub.bus.label())
            if again:
                self._look.wait(RETRY_S)
                continue
            with self._lock:
                if not self._look.is_set():   # (a change that came meanwhile is tried too)
                    self._waiting = False
                    return

    def _try_autostart(self) -> bool:
        """One attempt; whether to try again in a while."""
        with self._starting:    # (waits for a start in progress, then looks again)
            cfg = self.signals.cfg
            if self._closed or self._user_stopped or not cfg.autostart or not cfg.simulate:
                return False
            if self.running:
                if not self._other_nodes():
                    return False
                self._stop(reason="other nodes were chosen")
            try:
                self._start(AUTOSTART_USER, "admin", "", list(cfg.simulate))
            except HubError as e:
                if e.detail != self.error:
                    self.hub.log.info("CAN bus %s: rest-bus simulation not started: %s",
                                      self.hub.bus.label(), e.detail)
                self.error, self.error_code = e.detail, e.code
                return e.code in _GENERAL
            return False

    def _index_changed(self, index: SignalIndex) -> None:
        """The databases were read again: a running simulation starts afresh with them."""
        with self._starting:    # (a start or a stop under way is over first)
            if self._closed:
                return
            with self._lock:
                user, role, peer, nodes = self._user, self._role, self._peer, list(self._nodes)
            if self.running and self._stop(reason="the databases changed"):
                try:
                    self._start(user, role, peer, nodes)
                except HubError as e:
                    self.error, self.error_code = e.detail, e.code
                    self.hub.log.warning("CAN bus %s: rest-bus simulation not started again: "
                                         "%s", self.hub.bus.label(), e.detail)
                    if user == AUTOSTART_USER:   # (it is tried again)
                        self.maybe_autostart()
                return
        self.maybe_autostart()

    def _state_changed(self, summary: dict[str, Any]) -> None:
        if summary.get("state") == "running":
            self.maybe_autostart()

    def close(self) -> None:
        """Stops it and lets go of the signals (the bus stops)."""
        self.signals.remove_index_listener(self._index_changed)
        self.signals.remove_state_listener(self._state_changed)
        with self._starting:   # (an automatic start under way ends first; none after)
            self._closed = True
        self._look.set()
        self.stop(reason="the bus stopped")
