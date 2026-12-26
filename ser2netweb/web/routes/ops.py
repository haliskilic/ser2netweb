"""Mapping operations shared by several entry points (web UI, cluster peers, REST API):
validate + persist + apply, without any HTTP concerns.

A change of a mapping or a CAN bus is live (ser2netweb/live.py): it changes what runs and
the live configuration, not config.json, until it is saved as default (save_default) or
put back to default (revert); the other settings are saved at once.

Each operation on a mapping is a LINE_EVENT in its traffic history, by `user` (the caller's
history.capture user: an account, a REST API token, "ali (via A)" for a cluster call):
live-change (change: added | changed | removed), start, stop, restart."""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import json
from collections.abc import Callable, Iterable, Iterator
from typing import TYPE_CHECKING, NamedTuple, Optional

from ... import contentrules, contentworker, i18n, importer, live
from ...bootenv import transfer
from ...bootenv.service import probe_board, probe_profile
from ...config import (
    ConfigError, ContentRule, MappingConfig, _ip_overlaps, content_rule_text, mapping_clashes,
    mapping_revision, mqtt_clashes, sparkplug_identity, valid_mapping_id,
)
from ...history.capture import Later, bus_event, mapping_event
from ...history.manager import mapping_key
from ...sequences.model import SequenceError
from ...i18n import _
from .common import person_acts
from .forms import apply_usb_match as apply_usb_match  # where it was before 2.9.0
from .forms import mapping_from_form

if TYPE_CHECKING:
    from ...can.config import CanBusConfig
    from ...config import AppConfig, PortPool
    from ...state import AppState, ConfigEdit
    from .forms import Form


def _gone() -> str:
    return _("This mapping no longer exists (it may have been deleted in the meantime). The "
             "form shows your values as a new mapping: create it to add the mapping again, or "
             "Cancel.")


def _changed() -> str:
    return _("This mapping was changed after this form was opened (by someone else, in another "
             "tab, or by a start or stop). The form shows your values: apply again to replace "
             "the changes, or Cancel to keep them.")


class StaleRevision(Exception):
    """The mapping is no longer at the revision the change was made for."""


class Saved(NamedTuple):
    """A mapping a form saved: its id, why it did not start ("" when it runs or is
    disabled) and whether the supervisor tries the start again (a listener that could not
    bind: it starts once the address can be used)."""
    id: str
    start_error: str
    retrying: bool = False


async def save_mapping_from_form(state: AppState, form: Form, user: str = ""
                                 ) -> tuple[bool, str, Saved | None]:
    """Parse a mapping form, validate, persist and (re)apply. Returns (True, name,
    Saved) on success or (False, error, None). Shared by the local UI save and the
    cluster remote-edit save (which runs the same form on the target node). A saved
    mapping that doesn't start (its port taken by another program, ...) is still saved:
    Saved says why.

    The server owns mapping ids: a form without an id creates a mapping with a new
    one, a form with an id edits that mapping and is refused when there is none. A form
    with the revision it was opened at ("rev", see config.mapping_revision; forms of
    nodes before 2.9.0 have none) is refused when the mapping changed since: checked
    first, so any other refusal means it hadn't."""
    posted_id = form.get("id") or ""
    posted_rev = form.get("rev") or ""

    def stale(m: MappingConfig) -> bool:
        return bool(posted_rev) and posted_rev != mapping_revision(state.config.secret_key, m)

    try:
        # The form doesn't expose (or always post) every field; when editing, carry
        # those over so a save never silently wipes them (get_mapping is a sync
        # read — safe outside the config lock).
        existing = state.config.get_mapping(posted_id) if valid_mapping_id(posted_id) else None
        if posted_id and existing is None:
            return False, _gone(), None
        if existing is not None and stale(existing):
            return False, _changed(), None
        mapping = mapping_from_form(form, existing, await state.ports.current())
        mapping.validate()
        mapping.validate_input()
        await asyncio.to_thread(mapping.check_tls_files)  # (reads the files)
        await asyncio.to_thread(mapping.check_mqtt_tls_files)
        await check_content_rules(mapping, existing)
    # ConfigError is a ValueError; values of the wrong type are read as the right one
    # (config._read_fields), so the others only guard a check that still trips over one
    except (ValueError, TypeError, AttributeError, OverflowError) as e:
        return False, str(e), None
    # Hold the lock only to mutate + persist config; release it BEFORE the
    # (potentially slow) supervisor call so other admin requests aren't blocked
    # while a serial port is being (re)opened.
    try:
        async with state.edit_config():
            if posted_id:
                existing = state.config.get_mapping(mapping.id)
                if existing is None:  # deleted while this request was being checked
                    raise ConfigError(_gone())
                if stale(existing):   # ... or changed
                    raise ConfigError(_changed())
                # (a timed capture started or stopped meanwhile is no setting of the form's)
                mapping.options.trace_until = existing.options.trace_until
                state.config.mappings[state.config.mappings.index(existing)] = mapping
            else:
                state.config.mappings.append(mapping)
            # next to the config as it is saved: ser2netweb's own ports, a serial port another
            # mapping uses, the admin UI's TLS key
            if conflict := edit_conflict(state.config, mapping):
                raise ConfigError(conflict)
    except ConfigError as e:  # not saved, nothing changed (config.json unwritable too)
        return False, str(e), None
    if existing is None or existing.to_dict() != mapping.to_dict():  # (not a save of the same)
        await person_acts(state, user, [mapping_key(mapping.id)], "changed the mapping")
        await record_change(state, mapping.id, "changed" if posted_id else "added", user)
    started, why = await state.supervisor.apply_mapping(mapping)
    retrying = not started and bool((state.supervisor.status(mapping.id) or {}).get("retrying"))
    return True, mapping.name, Saved(mapping.id, "" if started else why, retrying)


async def record_change(state: AppState, mapping_id: str, change: str,
                        user: str = "") -> None:
    """The LINE_EVENT live-change of a mapping created, changed or deleted (live); a new
    mapping's line is opened for it first."""
    lines = getattr(state.supervisor, "history", None)
    if lines is not None:
        await lines.ready(mapping_id)
    mapping_event(state, mapping_id, "live-change", user, change=change)


def unprobed_rules(m: MappingConfig, stored: Optional[MappingConfig] = None,
                   tested: Iterable[str] = ()) -> list[tuple[int, ContentRule]]:
    """The rules of `m` an edit's probe tests: the enabled regular expressions whose pattern
    `stored` (the mapping as it is, when one is edited) has not as an enabled regular
    expression rule, nor `tested` (probed by this request already)."""
    had = {r.pattern for r in (stored.options.content_rules if stored is not None else [])
           if isinstance(r, ContentRule) and r.match == "regex" and r.enabled is True}
    had.update(tested)
    return [(i, r) for i, r in enumerate(m.options.content_rules)
            if isinstance(r, ContentRule) and r.match == "regex" and r.enabled is True
            and isinstance(r.pattern, str) and r.pattern not in had
            and contentrules.regex_problem(r.pattern) is None]


async def check_content_rules(m: MappingConfig,
                              stored: Optional[MappingConfig] = None) -> set[str]:
    """An edit's test of the mapping's new regular expression rules (unprobed_rules;
    contentworker.PROBE), never under the config lock (it may take seconds: every other
    change would wait), at most contentworker.PROBE_S. One whose search of a test text takes
    many times the worker's limit (contentworker.REFUSE_S, twice) is refused with
    ConfigError (it would be switched off at once), as is one the test could not get to in
    time, or at all (its process could not be started); a rule already stored never holds
    up an edit. One near the limit or over it, and
    the shapes that may take long, are warned about (MappingConfig.input_warnings). The
    patterns it tested (and passed). The form, a cluster peer's save, the REST API (POST,
    PUT, PATCH)."""
    rules = unprobed_rules(m, stored)
    try:
        slow, untested = await contentworker.PROBE.probe([r.pattern for _i, r in rules])
    except contentworker.ProbeUnavailable:   # (not taken untested)
        i, r = rules[0]
        raise ConfigError(content_rule_text(i, r, _(
            "its regular expression could not be tested: the process that tests regular "
            "expressions could not be started; try again in a moment"))) from None
    for i, r in rules:
        if r.pattern in slow:
            raise ConfigError(content_rule_text(i, r, _(
                "one search of a test text took longer than {0} s on this machine (a search "
                "may take {1} ms), so the rule would be switched off at once; make the "
                "regular expression simpler").format(
                    f"{contentworker.REFUSE_S:g}", f"{contentrules.LIMIT_S * 1000:g}")))
    for i, r in rules:
        if r.pattern in untested:
            raise ConfigError(content_rule_text(i, r, _(
                "its regular expression could not be tested within {0} s (the test of an "
                "edit's new regular expressions may take that long); save fewer new ones at "
                "a time, or make them simpler").format(f"{contentworker.PROBE_S:g}")))
    return {r.pattern for _i, r in rules}


def edit_conflict(config: AppConfig, m: MappingConfig) -> str:
    """Why mapping `m`, created or changed, can't be saved in `config` ("" when it can):
    it would listen on one of ser2netweb's own ports (AppConfig.own_port_conflict), share a
    serial port with another enabled mapping (serial_conflict), use the admin UI's TLS
    key (admin_key_reuse) or share its MQTT client ID, Sparkplug B edge node or a command
    topic with another enabled mapping on its broker (mqtt_conflict). Edit-time checks,
    never validate()'s (a stored clash keeps loading and saving). The form, a cluster
    peer's save, the REST API (POST, PUT, PATCH)."""
    return (config.own_port_conflict(m) or config.serial_conflict(m)
            or config.admin_key_reuse(m) or mqtt_conflict(config, m))


def mqtt_conflict(config: AppConfig, m: MappingConfig) -> str:
    """What `m` would share on its MQTT broker with another enabled mapping of `config`
    that the edits refuse (config.check_mqtt_clashes), "" when nothing."""
    return next((c.text() for c in mqtt_clashes(m, config.mappings) if c.refused), "")


def copy_of(config: AppConfig, m: MappingConfig,
            defaults: Optional[AppConfig] = None) -> MappingConfig:
    """The dashboard's Copy: ``m``'s settings under a new id, disabled, and nothing in it
    that clashes with ``m`` (or another mapping) when it is enabled next to it, once its
    serial port is changed: the name "<name> (copy)" ("(copy 2)", … when taken), the next
    free listening port for its transport and address that is not one of ser2netweb's own
    (AppConfig.own_port_conflict; searched down from ``m``'s once 65535 is reached), no
    MQTT client ID (a broker keeps one connection per ID), the base
    topic "<topic>-copy" ("-copy-2", …) so a /set is not written by both, and a Sparkplug
    B edge node ID made from the new name; not ``m``'s timed capture. ``defaults``: what
    config.json holds (AppState.disk_config()), whose mappings count as well, so the copy
    can be saved as default next to them. Raises ConfigError when no port is free."""
    others = config.mappings + (defaults.mappings if defaults is not None else [])
    d = m.to_dict()
    d.pop("id", None)
    d["enabled"] = False  # don't auto-start a duplicate
    dup = MappingConfig.from_dict(d)
    dup.options.trace_until = 0.0  # (a timed capture of m is m's own)
    names = {x.name for x in others}
    dup.name, k = f"{m.name} (copy)", 1
    while dup.name in names:
        k += 1
        dup.name = f"{m.name} (copy {k})"
    mq = dup.mqtt
    mq.client_id = ""
    base = str(mq.base_topic).rstrip("/")
    if base:
        topics = {str(x.mqtt.base_topic).rstrip("/") for x in others}
        mq.base_topic, k = f"{base}-copy", 1
        while mq.base_topic in topics:
            k += 1
            mq.base_topic = f"{base}-copy-{k}"
    mq.sparkplug_node_id = ""  # made from the name, unless another mapping has that one
    if mq.payload_format == "sparkplug_b":
        nodes = {sparkplug_identity(x) for x in others
                 if x.mqtt.payload_format == "sparkplug_b"}
        group, node = sparkplug_identity(dup)
        k = 1
        while (group, mq.sparkplug_node_id or node) in nodes:
            k += 1
            mq.sparkplug_node_id = f"{node}_{k}"
    net = dup.network
    if dup.kind == "net" and net.listens:
        proto = "udp" if net.mode == "udp" else "tcp"
        taken = {x.network.port for x in others
                 if x.kind == "net" and x.network.listens
                 and ("udp" if x.network.mode == "udp" else "tcp") == proto
                 and _ip_overlaps(x.network.bind_ip, net.bind_ip, x.network.both_families,
                                  net.both_families)}

        def free(port: int) -> bool:  # (not ser2netweb's own ports either: own_port_conflict)
            net.port = port
            return port not in taken and not config.own_port_conflict(dup) and not (
                defaults is not None and defaults.own_port_conflict(dup))

        start = net.port
        if not free(start):
            port = next((p for p in itertools.chain(range(max(start + 1, 1), 65536),
                                                    range(min(start - 1, 65535), 0, -1))
                         if free(p)), None)
            if port is None:
                raise ConfigError(_("No free {0} port is left on {1} for the copy.").format(
                    proto.upper(), net.bind_ip))
            net.port = port
    return dup


class ActionResult(NamedTuple):
    """What apply_action did with one mapping."""
    found: bool                          # a mapping has this id
    name: str = ""
    error: Optional[ConfigError] = None  # not done: its change can't be made
    changed: bool = False               # False: it ran (or was stopped) already


async def apply_action(state: AppState, mid: str, action: str, user: str = "", *,
                       switched_on: bool = False,
                       before: Callable[[], None] = lambda: None) -> ActionResult:
    """Start/stop/restart a local mapping by id. Shared by the UI action endpoint, the
    cluster remote-control endpoint and the REST API: apply_actions for one mapping."""
    return (await apply_actions(state, [mid], action, user, switched_on=switched_on,
                                before=before))[0]


async def apply_actions(state: AppState, ids: Iterable[str], action: str, user: str = "", *,
                        switched_on: bool = False,
                        before: Callable[[], None] = lambda: None) -> list[ActionResult]:
    """Start/stop/restart the mappings with these ids (once each, in this order; the
    dashboard's bulk action) in one change.

    The enabled flags are changed first (when one changes; live, ser2netweb/live.py: a
    restart of ser2netweb runs the default's), then the supervisor brings each runner in
    line (it reads the config when the mapping's turn comes). Start and stop are idempotent: a
    start leaves a mapping that runs with its settings as it is, clients and serial port
    included (changed=False); restart always restarts. A start or restart that can't be
    made (e.g. the mapping shares a serial port with a running one) leaves that mapping as
    it was and gives `error`; the others go on. The change writes nothing to config.json,
    so none is lost for want of a write (until 3.3, a stop stayed in memory then, with a
    warning). `switched_on`: a restart of mappings that are switched on only (an assistant token's:
    it doesn't start what a person stopped); another one gives an `error`. `before`: called right
    before a mapping is restarted, once everything it had to wait for is there; what it raises
    ends the call and leaves the mapping as it runs."""
    stop = action == "stop"
    ids = list(dict.fromkeys(ids))
    found: dict[str, MappingConfig] = {}
    refused: dict[str, ConfigError] = {}
    try:
        async with state.edit_config(backup=False):
            found = {mid: m for mid in ids if (m := state.config.get_mapping(mid)) is not None}
            if switched_on and any(not m.enabled for m in found.values()):
                raise ConfigError("the mapping is stopped: a person has to start it")
            flipped = [m for m in found.values() if m.enabled == stop]
            for m in flipped:
                m.enabled = not stop
            if flipped and not stop:  # starting can make a clash: find who can't
                refused = _refuse_clashes(state.config, flipped)
    except ConfigError as e:  # (refused as a whole: nothing changed)
        return [ActionResult(mid in found, found[mid].name if mid in found else "", error=e)
                for mid in ids]
    results = []
    for mid in ids:
        m = found.get(mid)
        if m is None:
            results.append(ActionResult(False))
            continue
        if mid in refused:
            results.append(ActionResult(True, m.name, error=refused[mid]))
            continue
        await person_acts(state, user, [mapping_key(mid)], {
            "stop": "stopped the mapping", "restart": "restarted the mapping"}.get(
                action, "started the mapping"))
        # (in the traffic history before what a stop or restart closes, a start after it)
        if stop:
            if (state.supervisor.status(mid) or {}).get("state", "stopped") != "stopped":
                mapping_event(state, mid, "stop", user)
            changed = await state.supervisor.stop_mapping(mid)
        elif action == "restart":
            def begin(mid: str = mid) -> None:
                before()
                mapping_event(state, mid, "restart", user)
            await state.supervisor.restart_mapping(m, begin)
            changed = True
        else:  # start
            _ok, _msg, changed = await state.supervisor.ensure_running(m)
            if changed:
                mapping_event(state, mid, "start", user)
        results.append(ActionResult(True, m.name, changed=changed))
    return results


def _start_clash(config: AppConfig, m: MappingConfig) -> str:
    """What a mapping just switched on would share with another enabled one: a serial port
    (AppConfig.serial_conflict, in any spelling of the port and by USB identity), or on its
    MQTT broker a client ID, Sparkplug B edge node or command topic (mqtt_conflict)."""
    return config.serial_conflict(m) or mqtt_conflict(config, m)


def _refuse_clashes(config: AppConfig, started: list[MappingConfig]) -> dict[str, ConfigError]:
    """Mappings just switched on whose start would share a serial port or what an MQTT
    broker tells clients apart by with another enabled one (_start_clash), or that the
    save would refuse: each is switched off again, by id with the reason. One check when
    none is refused; otherwise they are switched on again one by one, in order, so the
    first of two that share a port starts. (ser2netweb's own ports and the admin UI's TLS key
    are checked when a mapping is created or changed, not at a start: a stored clash must
    not stop one; nor does a clash between mappings enabled already.)"""
    def refusal(m: MappingConfig) -> Optional[ConfigError]:
        if clash := _start_clash(config, m):
            return ConfigError(clash)
        try:
            config.validate_for_save()
        except ConfigError as e:
            return e
        return None

    if not any(_start_clash(config, m) for m in started):
        try:
            config.validate_for_save()
            return {}
        except ConfigError:
            pass
    for m in started:
        m.enabled = False
    refused = {}
    for m in started:
        m.enabled = True
        if (error := refusal(m)) is not None:
            m.enabled = False
            refused[m.id] = error
    return refused


async def delete_mapping(state: AppState, mid: str,
                         expected: Callable[[MappingConfig], bool] | None = None,
                         user: str = "") -> MappingConfig | None:
    """Remove a mapping from the (live) config and stop it. Its log and traces stay until
    the deletion is saved as default (live.save_default; a revert finds them), or the next
    start prunes them; those of a mapping config.json doesn't have (made live, never saved
    as default) go at once, as nothing can bring it back. Returns the removed MappingConfig, or None when no mapping has that
    id. Raises ConfigError when the deletion can't be made (then nothing is deleted),
    StaleRevision when `expected` (a test of the mapping, e.g. its revision) fails."""
    removed = None
    later = Later(state)  # (its line's store taken now, while it is open; written once kept)
    async with state.edit_config():
        m = state.config.get_mapping(mid)
        if m and expected is not None and not expected(m):
            raise StaleRevision(mid)
        if m:
            state.config.mappings.remove(m)
            removed = m
            later.add(f"m-{m.id}", "live-change", user, change="removed")
    later.emit()  # (its history stays: the manifest says deleted)
    if removed is not None:  # by the stored id, never the id from the request
        await state.forget_mappings([removed.id])  # (its runner and open log file)
        if state.saved.get_mapping(removed.id) is None:
            state.delete_mapping_log(removed.id)
            state.delete_mapping_traces(removed.id)
    return removed


async def import_preview(state: AppState, plan: importer.ImportPlan,
                         mode: str) -> tuple[list[dict], str | None]:
    """What importing `plan` (importer.ImportPlan) in `mode` would do, without changing
    anything: the preview rows (importer.plan_rows, with each mapping's own warnings) and
    why the result could not be saved (None when it could; the bootloaders' regular
    expressions are tried as the import tries them: probe_bootloaders). Shared by the
    import form's preview and the REST API's dry run. A classic ser2net file updates a
    mapping through importer._overlay (plan.classic), as the import itself does."""
    # (the plans and checks grow with the mappings: in a worker thread, from the lists as
    # they are now, so no bridge waits for them)
    config = dataclasses.replace(state.config, mappings=list(state.config.mappings),
                                 can_buses=list(state.config.can_buses),
                                 pools=list(state.config.pools))
    disk = state.disk_config()
    disk = dataclasses.replace(disk, mappings=list(disk.mappings), can_buses=list(disk.can_buses))
    rows, resolved, candidate, touched = await asyncio.to_thread(_preview_plan, config, plan,
                                                                 mode)
    planned = importer.bootloader_plan(config.bootenv, plan, resolved, config.mappings)
    importer.bootloader_rows(rows, planned)
    rows += importer.can_rows(config.can_buses, plan.can_buses, mode)
    try:
        await probe_bootloaders(plan, planned)
    except ConfigError as e:
        return rows, str(e)
    return rows, await asyncio.to_thread(_preview_problem, config, disk, plan, mode, candidate,
                                         touched)


def _preview_plan(config: AppConfig, plan: importer.ImportPlan, mode: str
                  ) -> tuple[list[dict], list[str], list[MappingConfig], list[MappingConfig]]:
    """The mappings' preview rows, the id each incoming mapping gets, the mappings after
    the import and the new and changed ones among them (blocking)."""
    current = config.mappings
    _general, notes = plan.split_warnings()
    rows = importer.plan_rows(current, plan.mappings, mode, classic=plan.classic, notes=notes,
                              absent=plan.absent)
    resolved: list[str] = []
    candidate, touched = importer.apply_import(current, plan.mappings, mode,
                                               classic=plan.classic, absent=plan.absent,
                                               resolved=resolved)
    return rows, resolved, candidate, touched


def _preview_problem(config: AppConfig, disk: AppConfig, plan: importer.ImportPlan, mode: str,
                     candidate: list[MappingConfig], touched: list[MappingConfig]) -> str | None:
    """Why `config` with the import's mappings (`candidate`) and CAN buses could not be
    saved, None when it could (blocking)."""
    buses, touched_buses = importer.apply_can_import(config.can_buses, plan.can_buses, mode)
    result = dataclasses.replace(config, mappings=candidate, can_buses=buses)
    try:
        result.validate_for_save()
    except ConfigError as e:
        return str(e)
    return (import_conflict(result, touched, candidate)
            or _pools_conflict(result, plan) or _pools_conflict(disk, plan)
            or _can_conflict(result, touched_buses) or None)


def _can_conflict(result: AppConfig, buses: list[CanBusConfig]) -> str:
    """Why a CAN bus an import adds or changes can't be in ``result``, the configuration
    after the import (AppConfig.can_bus_problem; "" when they all can)."""
    return next((p for b in buses if (p := result.can_bus_problem(b))), "")


def _pools_conflict(result: AppConfig, plan: importer.ImportPlan) -> str:
    """Why the port pools an import brings (a classic ser2net file's rotators) can't be
    added to ``result``, the configuration with the import's mappings ("" when they can,
    or it brings none)."""
    if not plan.pools:
        return ""
    return result.pools_problem(importer.merged_pools(result.pools, plan.pools))


async def import_mappings(state: AppState, plan: importer.ImportPlan, mode: str,
                          user: str = "") -> tuple[list[dict], list[MappingConfig], ConfigEdit]:
    """Import `plan` in `mode` as one change: its mappings and CAN buses are live
    (ser2netweb/live.py: saved as default by live.save_default), the port pools it brings
    are saved (one backup of the configuration they replace); then the mappings it added or
    changed are (re)started; replace restarts them all. A mapping a merge updates keeps what
    its file doesn't say (importer.apply_import). Returns (the preview rows, the new mapping
    list, the ConfigEdit: whether config.json was written and the configuration it replaced
    is in backups/). The bootloaders of its mappings (an admin's import: plan.bootloader,
    bootenv/transfer.py) are written in the same save, by the ids the mappings get; their
    regular expressions are tried first. Raises ConfigError when the result can't be kept,
    and nothing has changed then. Shared by the import form and the REST API."""
    # the regular expressions of what it would write now, tried before the lock (the
    # regex worker); the plan made under the lock may write nothing else
    resolved: list[str] = []
    await asyncio.to_thread(importer.apply_import, list(state.config.mappings), plan.mappings,
                            mode, classic=plan.classic, absent=plan.absent, resolved=resolved)
    probed = await probe_bootloaders(plan, importer.bootloader_plan(
        state.config.bootenv, plan, resolved, state.config.mappings))
    async with state.edit_config() as edit:
        before = {m.id for m in state.config.mappings}
        buses_before = {b.id: b.to_dict() for b in state.config.can_buses}
        # (planned in a worker thread; the lock keeps the configuration as it is meanwhile)
        rows, resolved, new_maps, touched = await asyncio.to_thread(_preview_plan, state.config,
                                                                    plan, mode)
        planned = importer.bootloader_plan(state.config.bootenv, plan, resolved,
                                           state.config.mappings)
        if not _probe_keys(planned) <= probed:
            raise ConfigError(_("The bootloader settings changed meanwhile: preview the "
                                "import again."))
        importer.bootloader_rows(rows, planned)
        rows += importer.can_rows(state.config.can_buses, plan.can_buses, mode)
        buses, touched_buses = importer.apply_can_import(state.config.can_buses,
                                                         plan.can_buses, mode)
        # the UI's port, a serial port ..., next to the CAN buses as they are after it
        if conflict := await asyncio.to_thread(
                import_conflict, dataclasses.replace(state.config, can_buses=buses), touched,
                new_maps):
            raise ConfigError(conflict)
        state.config.mappings = new_maps
        state.config.can_buses = buses
        # (the pools it brings are saved: next to the default mappings too)
        if conflict := (_pools_conflict(state.config, plan)
                        or _pools_conflict(state.disk_config(), plan)
                        or _can_conflict(state.config, touched_buses)):
            raise ConfigError(conflict)
        state.config.pools[:] = importer.merged_pools(state.config.pools, plan.pools)
        # (the bootloaders: no live setting, so written with this save)
        transfer.apply(state.config.bootenv, planned)
    if text := transfer.log_text(planned, [m.name for m in plan.mappings]):
        state.log(text)
    # the traffic history: the lines it takes away first (still open), then the others
    gone = before - {m.id for m in new_maps}
    for mid in sorted(gone):
        mapping_event(state, mid, "live-change", user, change="removed", via="import")
    for m in touched:
        await record_change(state, m.id, "changed" if m.id in before else "added", user)
    if plan.can_buses is not None:  # (the CAN buses: side by side with the mappings)
        await _record_buses(state, buses_before, user)
        await state.can.apply(state.config.can_buses)
    if mode == "replace":
        await state.supervisor.stop_all()
        await state.forget_mappings(before - {m.id for m in new_maps})
        await state.supervisor.start_all(state.config)  # (the pools too)
    else:
        for m in touched:
            await state.supervisor.apply_mapping(m)
        await state.supervisor.apply_pools(state.config.pools)
    return rows, new_maps, edit


async def _record_buses(state: AppState, before: dict[str, dict], user: str) -> None:
    """The LINE_EVENT live-change of each CAN bus an import added, changed or removed, as
    the bus's own calls record it (a new one's line is opened for it first)."""
    now = {b.id: b.to_dict() for b in state.config.can_buses}
    history = getattr(state, "history", None)
    for bid in sorted(before.keys() | now.keys()):
        was, is_now = before.get(bid), now.get(bid)
        if was == is_now:
            continue
        details: dict = {"change": "added" if was is None else
                         "removed" if is_now is None else "changed"}
        if was is not None and is_now is not None:
            details["sections"] = sorted(k for k in was.keys() | is_now.keys()
                                         if was.get(k) != is_now.get(k))
        elif was is None and history is not None:
            with contextlib.suppress(Exception):   # (bus_event() records nothing then)
                await history.ensure(f"c-{bid}")
        bus_event(state, bid, "live-change", user, **details, via="import")


def _probe_keys(planned: transfer.Plan) -> set[str]:
    """What of a plan probe_bootloaders tries: the regular expressions of each board it
    writes, each profile it adds."""
    keys = {json.dumps(["board", out.board["options"]["autoboot"].get("regex") or "",
                        out.board["custom"].get("read_regex") or ""])
            for out in planned.outcomes if out.board is not None}
    return keys | {json.dumps(["profile", item], sort_keys=True, default=str)
                   for item in planned.profiles_added.values()}


async def probe_bootloaders(plan: importer.ImportPlan, planned: transfer.Plan) -> set[str]:
    """The regular expressions of what an admin's import writes (`planned`:
    importer.bootloader_plan): the boards and the profiles it adds — not a profile it
    keeps, nor one no applied default names —, tried in the regex worker as an edit's are
    (bootenv.service.probe_board / probe_profile). Returns what was tried (_probe_keys).
    Raises ConfigError (nothing changed)."""
    for i, out in enumerate(planned.outcomes):
        if out.board is not None:
            try:
                await probe_board(out.board, "bootloader")
            except SequenceError as e:
                raise ConfigError(_("Mapping #{0} ({1}): {2}").format(
                    i + 1, plan.mappings[i].name, e)) from None
    for name, item in planned.profiles_added.items():
        try:
            await probe_profile(item)
        except SequenceError as e:
            raise ConfigError(_("Bootloader profile “{0}”: {1}").format(name, e)) from None
    return _probe_keys(planned)


def import_conflict(config: AppConfig, mappings: list[MappingConfig],
                    result: list[MappingConfig]) -> str:
    """The first of ``mappings`` (an import's new and changed ones) that can't be saved in
    ``config`` (with the CAN buses as the import leaves them) as an edit of it could not
    (edit_conflict): it can't listen next to ser2netweb's own listeners (AppConfig.own_port_conflict)
    or has the admin UI's TLS key (admin_key_reuse), else the first that would share a serial
    port with another enabled one of ``result`` (the mappings after the import), or its MQTT
    client ID, Sparkplug B edge node or a command topic (config.mapping_clashes); "" when
    none. Blocking (TLS files)."""
    return (next((c for m in mappings
                  if (c := config.own_port_conflict(m) or config.admin_key_reuse(m))), "")
            or mapping_clashes(mappings, result))


def import_counts(rows: list[dict]) -> dict[str, int]:
    """How many preview rows add, update, leave unchanged and remove a mapping."""
    return {a: sum(1 for r in rows if r["action"] == a) for a in ("add", "update", "same", "remove")}


async def save_pools(state: AppState, pools: list[PortPool]) -> list[str]:
    """Replace the port pools (config.PortPool) and run them as they are now: the Settings
    form and the REST API. Raises ConfigError when they can't be saved (AppConfig.
    pools_problem next to the mappings that run and to the default ones config.json holds,
    a failed write): nothing changed then. Returns the warnings about them
    (AppConfig.pool_exposures), which are logged too."""
    async with state.edit_config():
        if problem := (state.config.pools_problem(pools)
                       or state.disk_config().pools_problem(pools)):
            raise ConfigError(problem)
        state.config.pools[:] = pools
    await state.supervisor.apply_pools(state.config.pools)
    return pool_warnings(state)


def pool_warnings(state: AppState, member: MappingConfig | None = None) -> list[str]:
    """AppConfig.pool_exposures (of `member` only, when given), in the page's language;
    each is also a WARNING in all.log (in English)."""
    with i18n.english():
        for w in state.config.pool_exposures(member):
            state.log(f"WARNING: {w}")
    return state.config.pool_exposures(member)


def pool_rows(state: AppState) -> list[dict]:
    """Every configured port pool with what it does now (engine.pool.PoolListener.status;
    a pool that is off or not started yet: state "stopped", its members from the config)."""
    running = state.supervisor.pools.status()
    rows = []
    for pool in state.config.pools:
        row = running.get(pool.name)
        if row is None:
            members = state.config.pool_members(pool.name)
            row = {**dataclasses.asdict(pool), "state": "stopped", "last_error": "",
                   "members": [{"id": m.id, "name": m.name, "state": "stopped", "clients": 0,
                                "max_connections": m.network.max_connections}
                               for m in members],
                   "busy": 0, "handed": 0, "refused": 0, "last_refused": 0}
        rows.append(row)
    return rows


# ---------------- live and default settings (ser2netweb/live.py) ----------------
def live_changes(state: AppState) -> live.LiveChanges:
    """The live changes of the mappings and CAN buses (live.live_changes)."""
    return live.live_changes(state)


async def save_default(state: AppState, mappings: live.Ids = (), can_buses: live.Ids = (),
                       *, ip: str = "local", user: str = "", api: bool = False) -> live.Outcome:
    """Save live changes as default (live.save_default: its arguments, result and
    errors; None, passed explicitly, takes every one of that kind)."""
    return await live.save_default(state, mappings, can_buses, ip=ip, user=user, api=api)


async def revert(state: AppState, mappings: live.Ids = (), can_buses: live.Ids = (),
                 *, ip: str = "local", user: str = "", api: bool = False) -> live.Outcome:
    """Put live changes back to default (live.revert: its arguments, result and errors;
    None, passed explicitly, takes every one of that kind)."""
    return await live.revert(state, mappings, can_buses, ip=ip, user=user, api=api)


# what the differences from the default never show the value of (the forms don't either)
SECRET_FIELDS = frozenset({"mqtt.password", "mqtt.client_key_password",
                           "network.tls_key_password"})
# the most differences a form lists (the rest: "and N more")
DIFFERENCES_SHOWN = 40


def _leaves(d: object, path: str = "") -> Iterator[tuple[str, object]]:
    """(path, value) of every setting of a mapping's or a CAN bus's JSON: "serial.baudrate",
    "modbus_poll.points[2].fn"; a USB identity (match) and a list of values are one value
    each."""
    if not isinstance(d, dict):
        return
    for k, v in d.items():
        p = path + str(k)
        if isinstance(v, dict) and k != "match":
            yield from _leaves(v, p + ".")
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            for i, x in enumerate(v):
                yield from _leaves(x, f"{p}[{i}].")
        else:
            yield p, v


def _shown(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def differences(default: object, current: object) -> list[dict[str, str]]:
    """The settings in which `current` (a mapping's or a CAN bus's live JSON) differs from
    `default` (its saved JSON), in the order of the settings: [{"field", "default",
    "live"}], a value as JSON ("—": that side has no such setting; a secret: only whether
    it is set, "secret": "1"). A timed capture's end is no setting (live.content)."""
    old, new = dict(_leaves(default)), dict(_leaves(current))
    out = []
    for path in [*old, *(p for p in new if p not in old)]:
        if path == "options.trace_until" or old.get(path, ...) == new.get(path, ...):
            continue
        if path in SECRET_FIELDS:
            out.append({"field": path, "default": _("(set)") if old.get(path) else "—",
                        "live": _("(changed)") if new.get(path) else "—", "secret": "1"})
            continue
        out.append({"field": path, "default": _shown(old[path]) if path in old else "—",
                    "live": _shown(new[path]) if path in new else "—"})
    return out


def live_box(change: Optional[str], default: object, current: object) -> Optional[dict]:
    """What a form or a CAN bus's page shows of an item's live change (None: it has none):
    the change ("changed", "added") and its differences from the default, at most
    DIFFERENCES_SHOWN of them ("more": how many are left out)."""
    if change is None:
        return None
    rows = differences(default, current) if default is not None else []
    return {"change": change, "rows": rows[:DIFFERENCES_SHOWN],
            "more": max(0, len(rows) - DIFFERENCES_SHOWN)}


def mapping_live_box(state: AppState, mapping_id: str) -> Optional[dict]:
    """live_box of a mapping of this node (the mapping form's)."""
    m = state.config.get_mapping(mapping_id)
    saved = live.saved_mapping(state, mapping_id)
    return live_box(live.mapping_change(state, mapping_id),
                    saved.to_dict() if saved is not None else None,
                    m.to_dict() if m is not None else None)


def can_bus_live_box(state: AppState, bus_id: str) -> Optional[dict]:
    """live_box of a CAN bus of this node (its form's and its page's)."""
    b = state.config.get_can_bus(bus_id)
    saved = live.saved_can_bus(state, bus_id)
    return live_box(live.can_bus_change(state, bus_id),
                    saved.to_dict() if saved is not None else None,
                    b.to_dict() if b is not None else None)


def mapping_changes(current: list[MappingConfig], saved: list[MappingConfig],
                    ) -> tuple[dict[str, str], list[dict[str, str]]]:
    """The live changes of the mappings `current` against `saved`, as live.live_changes
    tells them, from copies of the two lists (so in a worker thread too, where the
    dashboard's table is rendered): ({id: "changed" | "added"}, [{"id", "name"} of each
    one deleted live, in saved order])."""
    by_id = {m.id: m for m in saved}
    changes: dict[str, str] = {}
    for m in current:
        s = by_id.pop(m.id, None)
        if s is None:
            changes[m.id] = live.ADDED
        # (the same repr: no change - the usual case, and cheaper than to_dict twice)
        elif repr(m) != repr(s) and live.content(m) != live.content(s):
            changes[m.id] = live.CHANGED
    return changes, [{"id": s.id, "name": s.name or s.id} for s in by_id.values()]


def can_bus_changes(state: AppState) -> tuple[dict[str, str], list[dict[str, str]]]:
    """mapping_changes of the CAN buses (few: on the event loop)."""
    changes = {b.id: c for b in state.config.can_buses
               if (c := live.can_bus_change(state, b.id)) is not None}
    live_ids = {b.id for b in state.config.can_buses}
    return changes, [{"id": b.id, "name": b.label()} for b in state.saved.can_buses
                     if b.id not in live_ids]


def live_refusal(e: Exception) -> str:
    """Why a save as default or a revert was refused, in the page's language (UnknownIds:
    the item is gone; a ConfigError says why itself)."""
    if isinstance(e, live.UnknownIds):
        return _("It no longer exists, as a live setting or as a default (it may have been "
                 "saved or put back to default meanwhile).")
    return str(e)
