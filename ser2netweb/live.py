"""Live and default settings of the mappings and CAN buses (issue #175).

What runs is ``state.config``, the **live** layer: every change of a mapping or a CAN bus
(the mapping form, a cluster peer's edit, the REST API's POST / PUT / PATCH / DELETE, start,
stop and restart, Copy, an import, the CAN bus form and its periodic frames and databases,
the adapter settings of a running bus) changes it and what runs, and writes nothing.
config.json holds the **defaults**, what the next start runs: ``state.saved``
(SavedLayer), deep copies of the mappings and CAN buses config.json has. A restart drops
the live changes (at shutdown one log line and an audit record ``live_changes_dropped``
say which: note_dropped). Everything else in config.json (accounts, tokens, the settings
sections, port pools, ...) is written at once, as before: AppState.disk_config() is what
config.json holds (the live configuration with the saved mappings and CAN buses), and
every write of config.json writes it (AppState.write_config). config.json's format does
not change.

A **live change** of an id: its live and saved versions differ in to_dict(), the options'
trace_until aside (a timed capture is capture state, not a setting: capture.py keeps it in
both layers) — "changed"; it exists live only — "added"; saved only (deleted live) —
"removed". `enabled` counts: a start or a stop is a live change. A live delete keeps the
files of what it deletes (logs, traces, a CAN bus's folder): they go when the delete is
saved as default, or at the next start's prune when it never is.

A reload of config.json (SIGHUP, ``--reload``, Settings) and a backup restore set the
defaults (rebase): the saved layer becomes theirs, an id without a live change follows it
live, and one with a live change keeps its live version (a change against the new
default now).

The API the REST API, the web UI and the cluster calls build on:

``live_changes(state) -> LiveChanges``
    What differs now: ``.mappings`` / ``.can_buses`` ({id: "changed" | "added" |
    "removed"}, live order, then the removed ones in saved order), ``.mapping_names`` /
    ``.can_bus_names`` ({id: name}; a removed one's from the saved layer), ``.count``,
    ``.to_json()`` ({"count", "mappings": [{"id", "name", "change"}], "can_buses": [...]}).
``mapping_change(state, mid)`` / ``can_bus_change(state, bid)``
    One id's live change: None, "changed", "added" or "removed".
``saved_mapping(state, mid)`` / ``saved_can_bus(state, bid)``
    The default (the saved layer's object: read it, never change it), None when the id
    exists live only.
``await save_default(state, mappings=(), can_buses=(), *, ip="local", user="",
api=False) -> Outcome``
    The live version of each id becomes its default: changed -> saved := a deep copy of
    live; added -> inserted into the saved layer at its live position; removed -> taken out
    of it, and its files deleted once config.json is written. A database file of a CAN bus
    that neither layer attaches any more goes too. Writes config.json (with a backup).
``await revert(state, mappings=(), can_buses=(), *, ip="local", user="",
api=False) -> Outcome``
    Each id goes back to its default: changed -> live := a deep copy of saved; removed ->
    put back live at its saved position; added -> taken out live, its files deleted (it is
    gone for good), as does a CAN bus's database file neither layer attaches any more.
    Then what runs follows (reload.apply_changes: the supervisor, the CAN hubs). A CAN bus
    whose adapter settings were set live starts afresh with the saved ones. Writes
    nothing.

    For both: ``mappings`` / ``can_buses`` ``()`` (the default) = none, an iterable (or
    one id as a str) = those ids, each of which must exist live or saved (else UnknownIds,
    before anything changes), None (passed explicitly) = every id of that kind with a live
    change; an id without a live change is left alone. All or nothing, under config_lock.
    The options' trace_until of what they write is the live one (a capture under way goes
    on). What they write is held to what an edit of it is (ser2netweb's own ports, a port
    pool's, a serial port another enabled mapping uses, the admin UI's TLS key, an MQTT
    broker's client IDs and topics; a CAN bus's ports and the number of buses): checked
    in the layer it goes into (save_default: config.json, revert: the live configuration).
    Raises ConfigError when the result can't be kept: config.json can't be written
    (ConfigWriteError), one of those checks refuses it, or it clashes with another id's
    version that is not part of the call — then the text names that mapping or CAN bus and
    says to take it too, or all:

      "<the clash, as validation says it> Save mapping 'B' as default too, or save all
      live changes as default."
      "<the clash> Put mapping 'B' back to default too, or put all live changes back to
      default."

    ``ip`` / ``user`` / ``api`` are for the audit records: one per id that changed
    (``mapping_save_default``, ``can_bus_save_default``, ``mapping_revert``,
    ``can_bus_revert``), or one for a call with both kinds None (``live_save_all``,
    ``live_revert_all``); ``api=True`` prefixes them with ``api_`` as the REST API's
    records are. Nothing changed: no record.
``rebase(state, mappings, can_buses) -> dropped``
    The new defaults of a reload or a backup restore (config_lock held; a backup restore
    inside edit_config, which writes them). Raises ConfigError, and changes nothing, when
    a live change kept would clash with them. Returns the ids deleted live that the new
    defaults don't have either: gone for good, their files go (``await
    delete_dropped(state, dropped)``, once the change is kept). ``rebased`` and
    ``rebase_check`` (the refusal, and what start-up accepted while broken that the live
    configuration still has) check a rebase before it is made (a reload).
``await can_settings_live(state, bus_id, hub, wanted)``
    After CanHub.settings_set: its wanted settings go into the live bus's `bus` section,
    without starting the hub afresh (or, when that hub was started afresh meanwhile, the
    bus starts afresh with them).
``note_dropped(state)``
    At shutdown: the log line and the audit record of the live changes a stop drops.
"""
from __future__ import annotations

import asyncio
import copy
import dataclasses
import time
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Optional, Union

from .config import AppConfig, ConfigError, MappingConfig, mqtt_clashes
from .history.capture import Later, record_event
from .i18n import _

if TYPE_CHECKING:
    from .can.config import CanBusConfig
    from .state import AppState

CHANGED, ADDED, REMOVED = "changed", "added", "removed"
MAPPING, CAN_BUS = "mapping", "can_bus"
# a CAN bus's database files that go: how long the bus's signals may still be reading them,
# and how long a file another handle has open is tried again (Windows: a sharing violation)
DB_LOAD_WAIT_S = 10.0
DB_BUSY_RETRY_S = 2.0

Item = Union[MappingConfig, "CanBusConfig"]
Ids = Optional[Union[str, Iterable[str]]]


@dataclasses.dataclass
class SavedLayer:
    """The mappings and CAN buses config.json holds (the defaults), as deep copies of their
    own: never an object the live configuration or a runner holds."""
    mappings: list[MappingConfig] = dataclasses.field(default_factory=list)
    can_buses: list[CanBusConfig] = dataclasses.field(default_factory=list)

    @classmethod
    def of(cls, config: AppConfig) -> SavedLayer:
        return cls(copy.deepcopy(config.mappings), copy.deepcopy(config.can_buses))

    def get_mapping(self, mapping_id: str) -> Optional[MappingConfig]:
        return next((m for m in self.mappings if m.id == mapping_id), None)

    def get_can_bus(self, bus_id: str) -> Optional[CanBusConfig]:
        return next((b for b in self.can_buses if b.id == bus_id), None)


@dataclasses.dataclass
class LiveChanges:
    """What the live layer has that the saved one doesn't (live_changes)."""
    mappings: dict[str, str] = dataclasses.field(default_factory=dict)    # id -> change
    can_buses: dict[str, str] = dataclasses.field(default_factory=dict)
    mapping_names: dict[str, str] = dataclasses.field(default_factory=dict)
    can_bus_names: dict[str, str] = dataclasses.field(default_factory=dict)

    @property
    def count(self) -> int:
        return len(self.mappings) + len(self.can_buses)

    def __bool__(self) -> bool:
        return bool(self.mappings or self.can_buses)

    def describe(self) -> str:
        """"mapping 'A' (changed), CAN bus 'B' (added)" (English: the log, the audit log)."""
        return ", ".join(
            [f"mapping '{self.mapping_names[i]}' ({c})" for i, c in self.mappings.items()]
            + [f"CAN bus '{self.can_bus_names[i]}' ({c})" for i, c in self.can_buses.items()])

    def to_json(self) -> dict[str, Any]:
        return {"count": self.count,
                "mappings": [{"id": i, "name": self.mapping_names[i], "change": c}
                             for i, c in self.mappings.items()],
                "can_buses": [{"id": i, "name": self.can_bus_names[i], "change": c}
                              for i, c in self.can_buses.items()]}


@dataclasses.dataclass
class Done:
    """One id of a save_default or revert call: the live change it had (None: none, so
    nothing was done with it)."""
    kind: str             # MAPPING or CAN_BUS
    id: str
    name: str
    change: Optional[str]

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "change": self.change}


@dataclasses.dataclass
class Outcome:
    """What save_default or revert did."""
    done: list[Done] = dataclasses.field(default_factory=list)   # in the order asked
    saved: bool = False       # config.json was written (save_default with a change)
    backed_up: bool = True    # what config.json held before is in backups/
    failed: list[str] = dataclasses.field(default_factory=list)  # revert: "name: why not running"

    @property
    def mappings(self) -> list[Done]:
        return [d for d in self.done if d.kind == MAPPING]

    @property
    def can_buses(self) -> list[Done]:
        return [d for d in self.done if d.kind == CAN_BUS]

    @property
    def changed(self) -> list[Done]:
        """The ids it did something with."""
        return [d for d in self.done if d.change]

    def to_json(self) -> dict[str, Any]:
        return {"saved": self.saved,
                "mappings": [d.to_json() for d in self.mappings],
                "can_buses": [d.to_json() for d in self.can_buses]}


class UnknownIds(LookupError):
    """Ids of a save_default / revert call that are neither live nor saved."""

    def __init__(self, mappings: list[str], can_buses: list[str]) -> None:
        super().__init__(", ".join(mappings + can_buses))
        self.mappings = mappings
        self.can_buses = can_buses


# ------------------------------------------------------------------ what differs
def content(item: Item) -> dict[str, Any]:
    """What tells a live change: to_dict() without the options' trace_until (as
    config.mapping_revision)."""
    d = item.to_dict()
    opts = d.get("options")
    if isinstance(opts, dict):
        opts.pop("trace_until", None)
    return d


def _name(item: Item) -> str:
    if isinstance(item, MappingConfig):
        return item.name or item.id
    return item.label()


def _diff(live: list, saved: list, changes: dict[str, str], names: dict[str, str]) -> None:
    by_id = {x.id: x for x in saved}
    seen = set()
    for x in live:
        seen.add(x.id)
        s = by_id.get(x.id)
        if s is None:
            changes[x.id] = ADDED
        elif content(x) != content(s):
            changes[x.id] = CHANGED
        else:
            continue
        names[x.id] = _name(x)
    for s in saved:
        if s.id not in seen:
            changes[s.id], names[s.id] = REMOVED, _name(s)


def live_changes(state: AppState) -> LiveChanges:
    """Every live change now (see the module docstring)."""
    out = LiveChanges()
    _diff(state.config.mappings, state.saved.mappings, out.mappings, out.mapping_names)
    _diff(state.config.can_buses, state.saved.can_buses, out.can_buses, out.can_bus_names)
    return out


def _change(live: Optional[Item], saved: Optional[Item]) -> Optional[str]:
    if live is None:
        return REMOVED if saved is not None else None
    if saved is None:
        return ADDED
    return CHANGED if content(live) != content(saved) else None


def mapping_change(state: AppState, mapping_id: str) -> Optional[str]:
    """The live change of one mapping (None: none, or no such mapping)."""
    return _change(state.config.get_mapping(mapping_id), state.saved.get_mapping(mapping_id))


def can_bus_change(state: AppState, bus_id: str) -> Optional[str]:
    """The live change of one CAN bus (None: none, or no such bus)."""
    return _change(state.config.get_can_bus(bus_id), state.saved.get_can_bus(bus_id))


def saved_mapping(state: AppState, mapping_id: str) -> Optional[MappingConfig]:
    """The mapping's default (None when it exists live only, or not at all)."""
    return state.saved.get_mapping(mapping_id)


def saved_can_bus(state: AppState, bus_id: str) -> Optional[CanBusConfig]:
    """The CAN bus's default (None when it exists live only, or not at all)."""
    return state.saved.get_can_bus(bus_id)


# ------------------------------------------------------------------ the operations
def _wanted(ids: Ids, changes: dict[str, str], live: list, saved: list,
            unknown: list[str]) -> list[str]:
    """The ids a call asks for (None: every one with a live change); those neither live
    nor saved go to `unknown`."""
    if ids is None:
        return list(changes)
    asked = list(dict.fromkeys([ids] if isinstance(ids, str) else ids))
    known = {x.id for x in live} | {x.id for x in saved}
    unknown += [i for i in asked if i not in known]
    return asked


def _position(src: list, dst: list, item_id: str) -> int:
    """Where `item_id` of `src` goes into `dst`: after the nearest item before it in `src`
    that `dst` has too (at the front when none)."""
    src_ids = [x.id for x in src]
    dst_ids = [x.id for x in dst]
    for prev in reversed(src_ids[:src_ids.index(item_id)]):
        if prev in dst_ids:
            return dst_ids.index(prev) + 1
    return 0


def _take(dst: list, src: list, ids: Iterable[str], keep_trace: bool = False) -> None:
    """Make each of `ids` in `dst` what it is in `src` (a deep copy; gone when `src` has
    none), in place. keep_trace: an item `dst` has keeps its options' trace_until."""
    order = {x.id: i for i, x in enumerate(src)}
    for item_id in sorted(ids, key=lambda i: order.get(i, -1)):
        new = next((x for x in src if x.id == item_id), None)
        old = next((x for x in dst if x.id == item_id), None)
        if new is None:
            if old is not None:
                dst.remove(old)
            continue
        new = copy.deepcopy(new)
        if old is None:
            dst.insert(_position(src, dst, item_id), new)
            continue
        if keep_trace and isinstance(new, MappingConfig):
            new.options.trace_until = old.options.trace_until
        dst[dst.index(old)] = new


def _ref(kind: str, name: str) -> str:
    return (_("mapping '{0}'") if kind == MAPPING else _("CAN bus '{0}'")).format(name)


def _partners(config: AppConfig, chosen: set[str], changes: LiveChanges) -> list[str]:
    """The ids with a live change, not among `chosen`, that a clash of `config` names (a
    clash's key has the ids of both sides), as "mapping 'B'" / "CAN bus 'C'"."""
    try:
        clashes = config._clashes()
    except Exception:  # (parts too broken to compare: validation said so)
        return []
    found: list[str] = []
    for key, _error in clashes:
        if key in config.tolerated:
            continue
        for token in key.split():
            if token in chosen:
                continue
            if token in changes.mappings:
                ref = _ref(MAPPING, changes.mapping_names[token])
            elif token in changes.can_buses:
                ref = _ref(CAN_BUS, changes.can_bus_names[token])
            else:
                continue
            if ref not in found:
                found.append(ref)
    return found


def _check(config: AppConfig, chosen: set[str], changes: LiveChanges, save: bool) -> None:
    """validate_for_save of `config` (the disk view for a save, the live config for a
    revert); a clash with an id left out is raised naming it."""
    try:
        config.validate_for_save()
    except ConfigError as e:
        others = _partners(config, chosen, changes)
        if not others:
            raise
        refs = ", ".join(others)
        raise ConfigError((_("{0} Save {1} as default too, or save all live changes as "
                             "default.") if save else
                           _("{0} Put {1} back to default too, or put all live changes back "
                             "to default.")).format(e, refs)) from None


def _edit_problem(config: AppConfig, item: Item) -> str:
    """What an edit of `item` in `config` is refused for besides validate() ("" when
    nothing): for a mapping what ops.edit_conflict checks (ser2netweb's own ports, a port
    pool's or a CAN bus service's, a serial port another enabled mapping uses, the admin
    UI's TLS key, what it would share on its MQTT broker), for a CAN bus
    AppConfig.can_bus_problem."""
    if isinstance(item, MappingConfig):
        return (config.own_port_conflict(item) or config.serial_conflict(item)
                or config.admin_key_reuse(item)
                or next((c.text() for c in mqtt_clashes(item, config.mappings) if c.refused),
                        ""))
    return config.can_bus_problem(item)


def _edit_check(config: AppConfig, items: list) -> None:
    """_edit_problem of each of `items` (in `config`), raised as ConfigError."""
    for item in items:
        if item is not None and (problem := _edit_problem(config, item)):
            raise ConfigError(problem)


def _databases(state: AppState, bus_id: str) -> set[str]:
    """The database files the live or the saved version of a CAN bus attaches."""
    out: set[str] = set()
    for bus in (state.config.get_can_bus(bus_id), state.saved.get_can_bus(bus_id)):
        if bus is not None:
            out |= set(bus.signals.databases)
    return out


def remove_database_file(signals: Any, store: Any, name: str) -> bool:
    """Deletes a database file of a CAN bus (blocking: a worker thread) through the running
    bus's signals (BusSignals), else its `store` (DatabaseStore); a file another handle
    still has open (Windows: PermissionError, a sharing violation) is tried again for
    DB_BUSY_RETRY_S, then the error goes on. Whether it was there. (delete_database_files
    waits for a reading of it first.)"""
    end = time.monotonic() + DB_BUSY_RETRY_S
    while True:
        try:
            if signals is not None:
                return bool(signals.remove_database(name))
            return bool(store.remove(name))
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(0.05)


def _signals(state: AppState, bus_id: str) -> Any:
    return getattr(state.can.extras(bus_id), "signals", None)


async def delete_database_files(state: AppState, bus_id: str,
                                names: set[str]) -> dict[str, Optional[bool]]:
    """Deletes these database files of a CAN bus, as a DELETE of one and a live change that
    leaves neither layer attaching them do. The bus's signals may still be reading one (a
    reload after it was attached, by an upload or a PATCH, in a parser process): that is
    waited for first (at most DB_LOAD_WAIT_S); a file either layer attaches by then (again:
    a PATCH or a save as default meanwhile) stays. Then remove_database_file (a file still
    held open tried again). Per name: whether it was there, None for one that stays. Raises
    OSError when one can't be deleted (ValueError: a bus id that is none)."""
    signals = _signals(state, bus_id)
    if signals is not None:
        await asyncio.to_thread(signals.wait_loaded, DB_LOAD_WAIT_S)
        signals = _signals(state, bus_id)   # (the bus's now: it may have started afresh)
    attached = _databases(state, bus_id)
    out: dict[str, Optional[bool]] = dict.fromkeys(names & attached)
    todo = sorted(names - attached)

    def remove() -> None:
        from .can.signals import DatabaseStore
        store = None if signals is not None else DatabaseStore(state.can.db_folder(bus_id))
        for name in todo:
            out[name] = remove_database_file(signals, store, name)

    if todo:
        await asyncio.to_thread(remove)
    return out


async def _delete_databases(state: AppState, bus_id: str, names: set[str]) -> None:
    """Delete these database files of a CAN bus (neither layer attaches them any more), as
    a DELETE of them does (delete_database_files: a reading under way waited for, one
    attached again by then kept, a file still held open tried again). Logged when one
    can't be deleted."""
    if not names:
        return
    try:
        await delete_database_files(state, bus_id, names)
    except (OSError, ValueError) as e:
        state.log(f"[{bus_id}] database files {', '.join(sorted(names))} not deleted: {e}")


def _done(state: AppState, mids: list[str], bids: list[str],
          changes: LiveChanges) -> list[Done]:
    out = []
    for mid in mids:
        m = state.config.get_mapping(mid) or state.saved.get_mapping(mid)
        out.append(Done(MAPPING, mid, changes.mapping_names.get(mid)
                        or (_name(m) if m is not None else mid), changes.mappings.get(mid)))
    for bid in bids:
        b = state.config.get_can_bus(bid) or state.saved.get_can_bus(bid)
        out.append(Done(CAN_BUS, bid, changes.can_bus_names.get(bid)
                        or (_name(b) if b is not None else bid), changes.can_buses.get(bid)))
    return out


def _record(state: AppState, op: str, outcome: Outcome, everything: bool, ip: str,
            user: str, api: bool) -> None:
    """The log line and the audit record(s) of a save_default / revert that changed
    something."""
    did = outcome.changed
    if not did:
        return
    prefix = "api_" if api else ""
    names = ", ".join(("mapping" if d.kind == MAPPING else "CAN bus")
                      + f" '{d.name}' ({d.change})" for d in did)
    what = "saved as default" if op == "save_default" else "put back to default"
    state.log(f"live settings: {what}: {names}" + (f" (by {user})" if user else ""))
    if everything:
        action = "live_save_all" if op == "save_default" else "live_revert_all"
        state.audit(ip, prefix + action, f"{len(did)}: {names}", user=user)
        return
    for d in did:
        state.audit(ip, f"{prefix}{d.kind}_{op}", f"{d.name} ({d.change})", user=user)


def _line_events(state: AppState, op: str, done: list[Done], user: str,
                 everything: bool, events: Later) -> list[Done]:
    """The LINE_EVENT (save-default / revert, by `user`) in the traffic history of each
    mapping and CAN bus done that has an open line now, into `events` (called under
    config_lock, its store taken before a revert takes away a line that existed live only;
    written once the change is kept); the others are returned, for _later_events once their
    line is open (a revert that brings a deleted one back)."""
    what = "save-default" if op == "save_default" else "revert"
    history = getattr(state, "history", None)
    if history is None:   # (a stand-in state without one)
        return []
    later = []
    for d in done:
        key = ("m-" if d.kind == MAPPING else "c-") + d.id
        if history.store(key) is None:
            later.append(d)
        else:
            events.add(key, what, user, change=d.change, all=everything)
    return later


async def _later_events(state: AppState, op: str, done: list[Done], user: str,
                        everything: bool) -> None:
    for d in done:
        key = ("m-" if d.kind == MAPPING else "c-") + d.id
        if await asyncio.to_thread(state.history.exists, key):
            await state.history.ensure(key)
    later = Later(state)
    _line_events(state, op, done, user, everything, later)
    later.emit()


async def save_default(state: AppState, mappings: Ids = (), can_buses: Ids = (), *,
                       ip: str = "local", user: str = "", api: bool = False,
                       actor: Any = None) -> Outcome:
    """Make the live version of these ids their default (see the module docstring).
    `actor`: who did it in the traffic history (history.capture.Actor; `user` when None)."""
    actor = user if actor is None else actor
    events = Later(state)   # (written once config.json has the change)
    outcome = Outcome()
    gone_maps: list[str] = []
    gone_buses: list[str] = []
    dbs: dict[str, set[str]] = {}
    async with state.edit_config() as edit:
        changes = live_changes(state)
        unknown_maps: list[str] = []
        unknown_buses: list[str] = []
        mids = _wanted(mappings, changes.mappings, state.config.mappings,
                       state.saved.mappings, unknown_maps)
        bids = _wanted(can_buses, changes.can_buses, state.config.can_buses,
                       state.saved.can_buses, unknown_buses)
        if unknown_maps or unknown_buses:
            raise UnknownIds(unknown_maps, unknown_buses)
        outcome.done = _done(state, mids, bids, changes)
        todo_maps = [i for i in mids if i in changes.mappings]
        todo_buses = [i for i in bids if i in changes.can_buses]
        if todo_maps or todo_buses:
            dbs = {bid: _databases(state, bid) for bid in todo_buses}
            _take(state.saved.mappings, state.config.mappings, todo_maps)
            _take(state.saved.can_buses, state.config.can_buses, todo_buses)
            # (edit_config's write checks it again: here a clash is told with its other side)
            disk = state.disk_config()
            _check(disk, set(todo_maps) | set(todo_buses), changes, save=True)
            # and what an edit is held to, next to the rest of config.json
            _edit_check(disk, [state.saved.get_mapping(i) for i in todo_maps]
                        + [state.saved.get_can_bus(i) for i in todo_buses])
            # (a deletion made for good has no open line any more: nothing recorded there)
            _line_events(state, "save_default", outcome.changed, actor,
                         mappings is None and can_buses is None, events)
        gone_maps = [i for i in todo_maps if changes.mappings[i] == REMOVED]
        gone_buses = [i for i in todo_buses if changes.can_buses[i] == REMOVED]
    outcome.saved, outcome.backed_up = edit.saved, edit.backed_up
    events.emit()
    # deleted for good now: their files go, as a delete's did before
    for mid in gone_maps:
        state.delete_mapping_log(mid)
        state.delete_mapping_traces(mid)
    for bid in gone_buses:
        await _delete_bus_files(state, bid)
    for bid, names in dbs.items():
        if bid not in gone_buses:
            await _delete_databases(state, bid, names - _databases(state, bid))
    _record(state, "save_default", outcome, mappings is None and can_buses is None, ip, user,
            api)
    return outcome


async def revert(state: AppState, mappings: Ids = (), can_buses: Ids = (), *,
                 ip: str = "local", user: str = "", api: bool = False,
                 actor: Any = None) -> Outcome:
    """Put these ids back to their default (see the module docstring). `actor`: as for
    save_default."""
    actor = user if actor is None else actor
    events = Later(state)   # (written once the change is kept)
    from . import reload  # (it imports what imports this module)
    outcome = Outcome()
    added_maps: list[str] = []
    added_buses: list[str] = []
    dbs: dict[str, set[str]] = {}
    before = None
    later: list[Done] = []   # the lines a revert brings back: recorded once they are open
    async with state.edit_config():
        changes = live_changes(state)
        unknown_maps: list[str] = []
        unknown_buses: list[str] = []
        mids = _wanted(mappings, changes.mappings, state.config.mappings,
                       state.saved.mappings, unknown_maps)
        bids = _wanted(can_buses, changes.can_buses, state.config.can_buses,
                       state.saved.can_buses, unknown_buses)
        if unknown_maps or unknown_buses:
            raise UnknownIds(unknown_maps, unknown_buses)
        outcome.done = _done(state, mids, bids, changes)
        todo_maps = [i for i in mids if i in changes.mappings]
        todo_buses = [i for i in bids if i in changes.can_buses]
        if todo_maps or todo_buses:
            before = reload.capture(state.config)
            dbs = {bid: _databases(state, bid) for bid in todo_buses}
            _take(state.config.mappings, state.saved.mappings, todo_maps, keep_trace=True)
            _take(state.config.can_buses, state.saved.can_buses, todo_buses)
            _check(state.config, set(todo_maps) | set(todo_buses), changes, save=False)
            # and what an edit is held to, next to the rest of what runs
            _edit_check(state.config, [state.config.get_mapping(i) for i in todo_maps]
                        + [state.config.get_can_bus(i) for i in todo_buses])
            later = _line_events(state, "revert", outcome.changed, actor,
                                 mappings is None and can_buses is None, events)
        added_maps = [i for i in todo_maps if changes.mappings[i] == ADDED]
        added_buses = [i for i in todo_buses if changes.can_buses[i] == ADDED]
    events.emit()
    if before is not None:
        # as a reload: what changed restarts, what is back starts, what is gone stops (and
        # a CAN bus whose adapter settings were set live starts afresh with the saved ones)
        applied = await reload.apply_changes(state, before)
        outcome.failed = applied.failed_of([(d.kind, d.id) for d in outcome.changed])
    if later:
        await _later_events(state, "revert", later, actor,
                            mappings is None and can_buses is None)
    # what existed live only is gone for good: its files go, as a delete's did before
    for mid in added_maps:
        state.delete_mapping_log(mid)
        state.delete_mapping_traces(mid)
    for bid in added_buses:
        await _delete_bus_files(state, bid)
    for bid, names in dbs.items():
        if bid not in added_buses:
            await _delete_databases(state, bid, names - _databases(state, bid))
    _record(state, "revert", outcome, mappings is None and can_buses is None, ip, user, api)
    return outcome


async def _delete_bus_files(state: AppState, bus_id: str) -> None:
    await asyncio.to_thread(state.can.delete_files, bus_id)


# ------------------------------------------------------------------ new defaults
def keep_captures(state: AppState, mappings: list[MappingConfig]) -> None:
    """Give new defaults (a file read again, a backup) the ends of the timed captures as they
    are now, in place: capture state, not a setting of theirs, so neither a file written
    before a capture began nor a backup made during one restarts a mapping, ends its
    capture or begins an old one again. A mapping that is not here yet has none."""
    for m in mappings:
        now = state.config.get_mapping(m.id) or state.saved.get_mapping(m.id)
        m.options.trace_until = now.options.trace_until if now is not None else 0.0


def rebased(state: AppState, mappings: list[MappingConfig],
            can_buses: list[CanBusConfig]) -> tuple[list[MappingConfig], list[CanBusConfig]]:
    """The live lists a rebase onto these defaults gives, without changing the state: an id
    without a live change follows them (an unchanged one keeps its live object, its
    runner's), one with a live change keeps its live version (one deleted live stays
    deleted). The defaults get the timed captures' ends (keep_captures)."""
    keep_captures(state, mappings)
    changes = live_changes(state)
    return (_rebased(state.config.mappings, mappings, changes.mappings),
            _rebased(state.config.can_buses, can_buses, changes.can_buses))


def _rebased(live: list, new: list, changes: dict[str, str]) -> list:
    by_id = {x.id: x for x in live}
    out = []
    for x in new:
        change = changes.get(x.id)
        old = by_id.get(x.id)
        if change is None:
            out.append(old if old is not None and old.to_dict() == x.to_dict() else x)
        elif old is not None:   # (deleted live: stays deleted)
            out.append(old)
    placed = {x.id for x in out}
    for x in live:   # kept live changes the new defaults don't have: after their neighbour
        if x.id in placed or x.id not in changes:
            continue
        out.insert(_position(live, out, x.id), x)
        placed.add(x.id)
    return out


def rebase_check(state: AppState, config: AppConfig) -> tuple[str, dict[str, Any]]:
    """Why `config`, a configuration with the live lists of a rebase (rebased), can't run
    ("" when it can): its validation's refusal, naming the live changes kept (which only
    a save as default or a revert of them resolves); and what start-up accepted while
    broken that it still has (AppConfig.validate_for_save: part of AppConfig.tolerated
    after the rebase)."""
    try:
        still = config.validate_for_save()
    except ConfigError as e:
        kept = _partners(config, set(), live_changes(state))
        if not kept:   # (the new defaults clash among themselves)
            return str(e), {}
        return _("{0} (the live change of {1} is kept: save it as default or put it back to "
                 "default first)").format(e, ", ".join(kept)), {}
    return "", still


def rebase_problem(state: AppState, config: AppConfig) -> str:
    """rebase_check's refusal ("" when `config` can run)."""
    return rebase_check(state, config)[0]


def rebase(state: AppState, mappings: list[MappingConfig],
           can_buses: list[CanBusConfig], *, check: bool = True,
           events: Optional[Later] = None, actor: Any = "",
           via: str = "") -> list[tuple[str, str]]:
    """New defaults (a reload, a backup restore; config_lock held): the saved layer becomes
    deep copies of these lists, and the live lists are rebased onto them (rebased). Raises
    ConfigError (rebase_problem) and changes nothing when the live configuration would not
    validate then (check=False: the caller checked that already). Returns (MAPPING or
    CAN_BUS, id) of each one deleted live that the new defaults don't have either: gone for
    good, its files are for delete_dropped once the change is kept. `events`: gets a
    LINE_EVENT live-change (by `actor`, via: reload | restore) for each mapping and CAN bus
    whose live version this changes (a CAN bus: with its `sections`), adds or removes
    (written by the caller once it is kept)."""
    changes = live_changes(state)
    live_maps, live_buses = rebased(state, mappings, can_buses)
    if check:
        trial = dataclasses.replace(state.config, mappings=live_maps, can_buses=live_buses)
        if problem := rebase_problem(state, trial):
            raise ConfigError(problem)
    new_maps, new_buses = {m.id for m in mappings}, {b.id for b in can_buses}
    dropped = ([(MAPPING, i) for i, c in changes.mappings.items()
                if c == REMOVED and i not in new_maps]
               + [(CAN_BUS, i) for i, c in changes.can_buses.items()
                  if c == REMOVED and i not in new_buses])
    state.saved.mappings[:] = copy.deepcopy(mappings)
    state.saved.can_buses[:] = copy.deepcopy(can_buses)
    if events is not None:
        for kind, before, after in ((MAPPING, state.config.mappings, live_maps),
                                    (CAN_BUS, state.config.can_buses, live_buses)):
            was = {x.id: x.to_dict() for x in before}
            now = {x.id: x.to_dict() for x in after}
            for item_id in sorted(set(was) | set(now)):
                a, b = was.get(item_id), now.get(item_id)
                if a == b:
                    continue
                details: dict[str, Any] = {"change": ADDED if a is None else REMOVED
                                           if b is None else CHANGED}
                if kind == CAN_BUS and a is not None and b is not None:
                    details["sections"] = sorted(k for k in a.keys() | b.keys()
                                                 if a.get(k) != b.get(k))
                events.add(("m-" if kind == MAPPING else "c-") + item_id, "live-change",
                           actor, **details, via=via)
    state.config.mappings[:] = live_maps
    state.config.can_buses[:] = live_buses
    return dropped


class RebaseEvents(Later):
    """rebase()'s events, written with write(): a mapping or CAN bus it adds has no traffic
    history yet, so its line's store is opened first."""

    def __init__(self, state: AppState) -> None:
        super().__init__(state)
        self.added: list[tuple[str, str, Any, dict[str, Any]]] = []

    def add(self, key: str, what: str, user: str = "", **details: Any) -> None:
        if details.get("change") == ADDED:
            self.added.append((key, what, user, details))
        else:
            super().add(key, what, user, **details)

    async def write(self) -> None:
        self.emit()
        added, self.added = self.added, []
        history = getattr(self.state, "history", None)
        for key, what, user, details in added:
            if history is not None:
                try:
                    await history.ensure(key)
                except Exception:   # (record_event() records nothing without a store)
                    pass
            record_event(self.state, key, what, user, **details)


async def delete_dropped(state: AppState, dropped: list[tuple[str, str]]) -> None:
    """The files of what a rebase dropped for good (rebase's result), unless the id is back
    in a layer meanwhile: as a saved deletion's."""
    for kind, item_id in dropped:
        if kind == MAPPING and state.config.get_mapping(item_id) is None \
                and state.saved.get_mapping(item_id) is None:
            state.delete_mapping_log(item_id)
            state.delete_mapping_traces(item_id)
        elif kind == CAN_BUS and state.config.get_can_bus(item_id) is None \
                and state.saved.get_can_bus(item_id) is None:
            await _delete_bus_files(state, item_id)


# ------------------------------------------------------------------ CAN adapter settings
async def can_settings_live(state: AppState, bus_id: str, hub: Any,
                            wanted: Optional[dict[str, Any]]) -> bool:
    """After `hub` (the CAN bus's running hub) took adapter settings (CanHub.settings_set):
    its wanted settings go into the live bus's `bus` section, without starting the hub
    afresh (CanManager.settings_taken). So the bus shows a live change, save_default keeps
    the settings, revert puts the saved ones back (the hub then starts afresh with them).
    Returns whether the live configuration changed. Best effort: a change that can't be
    kept is logged, and the hub keeps running the settings."""
    if not isinstance(wanted, dict):
        return False
    from .can.backend import BusSettings
    names = {f.name for f in dataclasses.fields(BusSettings)}
    new: Optional[CanBusConfig] = None
    try:
        async with state.edit_config():
            bus = state.config.get_can_bus(bus_id)
            if bus is None:
                return False
            changed = copy.deepcopy(bus)
            for key, value in wanted.items():
                if key in names:
                    setattr(changed.bus, key, value)
            if changed.to_dict() == bus.to_dict():
                return False
            state.config.can_buses[state.config.can_buses.index(bus)] = changed
            new = changed
    except ConfigError as e:
        state.log(f"[{bus_id}] the adapter settings set live are not kept in the live "
                  f"configuration ({e}): the bus runs them until it starts afresh")
        return False
    if new is None:
        return False
    if not await state.can.settings_taken(new, hub):
        # (its hub started afresh meanwhile, with the section as it was: it takes the new
        # one as any change of it, starting afresh again)
        await state.can.apply(state.config.can_buses)
    return True


# ------------------------------------------------------------------ shutdown
def note_dropped(state: AppState) -> int:
    """At shutdown: when live changes exist, one log line and an audit record
    (live_changes_dropped) with their number and names. Returns their number."""
    try:
        changes = live_changes(state)
    except Exception as e:  # (never stops a shutdown)
        state.log(f"live settings: the live changes could not be listed: {e!r}")
        return 0
    if not changes:
        return 0
    names = changes.describe()
    state.log(f"WARNING: shutting down with {changes.count} live change(s) not saved as "
              f"default, which are dropped: {names}")
    state.audit("local", "live_changes_dropped", f"{changes.count}: {names}")
    return changes.count
