"""Importing mappings: parse an uploaded file, plan the change, apply it.

The web UI first shows a preview (plan_rows) and only then applies the import, in
one of two modes:
  * merge   — a mapping with the same id, else the same name, is updated in place
              (keeping the existing id, so its log and traces stay attached; a setting
              the file doesn't have — an export of an older version — keeps its current
              value); the others are added; mappings not in the file stay as they are;
  * replace — the file's mappings replace all current ones (the pre-v2.8 behaviour).
Either way the previous config.json is kept in data/backups/ by ConfigStore.save.

The CAN buses of a file (an export or a config.json that has can_buses) are imported the
same way, by an admin only: a merge updates the bus with the same id, else the same name,
and adds the others; a replace makes the file's buses all there are. A file without
can_buses leaves the CAN buses as they are in either mode.

A mapping's bootloader (3.9.0: its board and default environment, bootenv/transfer.py)
comes with it from an export, a config.json or a configuration backup, by the id the import
gives the mapping, applied by an admin only (an operator's import leaves it as it is, and
the preview says so); its secrets never come from a file. A file that speaks about
bootloaders (an export with a "bootenv" part, a config.json) is taken as it is — a mapping
it has none for gets none —; one that says nothing about them leaves each mapping's own.

A mapping from a ser2netweb export or config.json replaces the one it updates. One from a
classic ser2net file says only part of what a mapping has here, so a merge takes only
that part from it and keeps the rest (_overlay): TLS, the bind IP or the allowed clients
set after the first import, its USB identity, RS-485, MQTT, Modbus points. The preview
lists what an update changes and what it keeps, and how each mapping will be after the
import (enabled, TLS, which clients, read-only) with its own warnings.
"""
from __future__ import annotations

import contextvars
import copy
import dataclasses
import ipaddress
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Optional, TypeVar, Union

from . import changes as changesmod
from . import i18n
from .bootenv import board as boardmod
from .bootenv import section as bootsect
from .bootenv import transfer
from .can.config import CAN_BUSES_MAX, SERVICE_PORTS, CanBusConfig
from .config import (
    REDACTED, AppConfig, ConfigError, MappingConfig, ModbusPoint, PortPool, _new_id,
    canonical_device, check_mqtt_clashes, host_port, identity_text, migrate_boards, normalize_cidr,
    serial_conflict,
)
from .i18n import _
from .ser2net_import import Note, looks_yaml, parse_ser2net

MODES = ("merge", "replace")
# An import file is read whole and its mappings are previewed and validated at once:
# limits far above any real export or config.json (and the classic parser has its own).
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_MAPPINGS = 1000
# An export or config.json nests about 6 deep. Deeper files are refused right after
# parsing: how deep the parser itself goes depends on the Python version and the stack
# (3.14 takes far deeper files), and reading a mapping recurses into its values.
MAX_DEPTH = 64
# The secrets an answer of the REST API masks (REDACTED): (section, setting). A file made of
# such an answer has the mask in their place, which is never stored (_unmask).
MAPPING_SECRETS = (("mqtt", "password"), ("mqtt", "client_key_password"),
                   ("network", "tls_key_password"))
BUS_SECRETS = (("mqtt", "password"), ("mqtt", "client_key_password"))

Item = TypeVar("Item", MappingConfig, CanBusConfig)


class FileBuses(list[CanBusConfig]):
    """The CAN buses of a file, with the settings it doesn't have of each (`absent`, as
    ImportPlan.absent): a merge keeps their current values."""

    def __init__(self, buses: Sequence[CanBusConfig] = (),
                 absent: Sequence[list[str]] = ()) -> None:
        super().__init__(buses)
        self.absent = list(absent)


@dataclass
class ImportPlan:
    source: str                         # what the file was, for the preview
    mappings: list[MappingConfig]
    warnings: list[str] = field(default_factory=list)
    classic: bool = False               # a classic ser2net file: a merge overlays (_overlay)
    # the source and the warnings in English, for the log and the audit log (which stay
    # English: parse_for_preview); empty: as `source` / `warnings`
    log_source: str = ""
    log_warnings: list[str] = field(default_factory=list)
    # per mapping, the settings the file doesn't have (see absent_settings); a merge keeps
    # their current values. Of a classic ser2net configuration only "enabled": a connection
    # that comes in disabled although the file doesn't turn it off (ser2net_import.Parsed.held)
    absent: list[list[str]] = field(default_factory=list)
    # the port pools a classic ser2net file's rotators become (its mappings name them);
    # an import adds those whose name no pool has yet (merged_pools)
    pools: list[PortPool] = field(default_factory=list)
    # the CAN buses of the file (apply_can_import); None: it has none (can_buses absent),
    # so the CAN buses stay as they are
    can_buses: Optional[list[CanBusConfig]] = None
    # the bootloaders of its mappings (bootenv/transfer.py); None: it has none, so each
    # mapping keeps its own. `bootloader_left_out`: an operator's import leaves them out
    bootloader: Optional[transfer.FilePart] = None
    bootloader_left_out: bool = False

    def split_warnings(self) -> tuple[list[str], list[list[str]]]:
        """The warnings about the file as a whole, and those about each mapping (by its
        position in `mappings`; a classic file's ser2net_import.Note knows its mapping),
        which the preview shows in the mapping's row."""
        general: list[str] = []
        per: list[list[str]] = [[] for _m in self.mappings]
        for w in self.warnings:
            i = getattr(w, "mapping", None)
            (per[i] if i is not None and 0 <= i < len(per) else general).append(w)
        return general, per


def parse_for_preview(raw: bytes, filename: str = "", data_dir: str = "",
                      used: Optional[frozenset[str]] = None) -> ImportPlan:
    """parse_mappings_file, with the source and the warnings in English as well (log_*):
    applying the import logs them, and the log and the audit log stay English whatever
    the language of the page."""
    plan = parse_mappings_file(raw, filename, data_dir, used)
    if i18n.current() == i18n.DEFAULT:
        plan.log_source, plan.log_warnings = plan.source, list(plan.warnings)
    else:
        english = contextvars.copy_context().run(_in_english, raw, filename, data_dir, used)
        plan.log_source, plan.log_warnings = english.source, english.warnings
    return plan


def _deeper_than(doc, limit: int) -> bool:
    """Whether a parsed JSON document nests lists / objects more than ``limit`` deep.
    Without recursion, in memory for ``limit`` levels: one iterator per open level."""
    levels = [iter((doc,))]
    while levels:
        for value in levels[-1]:
            if isinstance(value, (dict, list)):
                if len(levels) > limit:
                    return True
                levels.append(iter(value.values() if isinstance(value, dict) else value))
                break
        else:
            levels.pop()
    return False


def _in_english(raw: bytes, filename: str, data_dir: str,
                used: Optional[frozenset[str]]) -> ImportPlan:
    i18n.set_language(i18n.DEFAULT)  # (in a copy of the context: for this call only)
    return parse_mappings_file(raw, filename, data_dir, used)


def parse_mappings_file(raw: bytes, filename: str = "", data_dir: str = "",
                        used: Optional[frozenset[str]] = None) -> ImportPlan:
    """A ser2netweb mappings export ({"mappings": [...]}), a whole config.json, or a
    classic ser2net configuration (ser2net.yaml of ser2net 4.x / ser2net.conf of 3.x).
    `data_dir`: this node's data folder, where a config.json written before 3.8.0 tells
    which mappings' bootloader was used (_bootloader); `used`: those mappings as the
    upgrade of this node's own backup says (changes._upgrade_of; None: the data folder).
    Raises ConfigError with a user-facing message."""
    if len(raw) > MAX_FILE_BYTES:
        raise ConfigError(_("The file is larger than {0} MB.").format(MAX_FILE_BYTES // 2**20))
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ConfigError(_("The file is not UTF-8 text.")) from None
    if not text.lstrip().startswith(("{", "[")):
        return _classic_ser2net(text, filename)
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError) as e:
        # where, not the parser's English words ("Expecting ',' delimiter: ...")
        where = (_("line {0}, column {1}").format(e.lineno, e.colno)
                 if isinstance(e, json.JSONDecodeError) else
                 _("nested too deeply") if isinstance(e, RecursionError) else str(e))
        raise ConfigError(_("The file is not valid JSON ({0}).").format(where)) from None
    if _deeper_than(doc, MAX_DEPTH):
        raise ConfigError(_("The file is not valid JSON ({0}).").format(
            _("nested too deeply")))
    if not isinstance(doc, dict) or not isinstance(doc.get("mappings"), list):
        raise ConfigError(_('Expected a ser2netweb export: a JSON object with a "mappings" list.'))
    if len(doc["mappings"]) > MAX_MAPPINGS:
        raise ConfigError(_("The file has {0} mappings; at most {1} can be imported at once.")
                          .format(len(doc["mappings"]), MAX_MAPPINGS))
    mappings: list[MappingConfig] = []
    warnings: list[str] = []
    absent: list[list[str]] = []
    for i, item in enumerate(doc["mappings"], 1):
        if not isinstance(item, dict):
            raise ConfigError(_("Mapping #{0} is not an object.").format(i))
        try:
            m = MappingConfig.from_dict(item)
            # TLS files of a data directory that moved are this one's (tls folder) before an
            # edit's rules ask whether they exist
            moved = AppConfig(mappings=[m]).find_moved_tls_files()
            m.validate_input()
        except (TypeError, ValueError, OverflowError) as e:  # ConfigError is a ValueError
            raise ConfigError(_("Mapping #{0} ({1}): {2}").format(
                i, _shown(str(item.get("name", "?"))), e)) from None
        if moved:
            warnings.append(_("Mapping #{0} ({1}): its TLS files are not where the file says; "
                              "the files of that name in this data directory's tls folder are "
                              "used.").format(i, m.name))
        warnings.extend(_tls_warning(i, m))
        try:  # files of another machine: the mapping is taken, its MQTT stays off
            m.check_mqtt_tls_files()
        except ConfigError as e:
            if not _for_the_mask(e, m.mqtt.client_key_password):
                warnings.append(_("Mapping #{0} ({1}): {2} It runs without MQTT until that is "
                                  "fixed.").format(i, m.name, e))
        warnings.extend(_("Mapping #{0} ({1}): {2}").format(i, m.name, w)
                        for w in m.input_warnings() + m.ignored_settings())
        if item.get("id") and item["id"] != m.id:
            warnings.append(_("Mapping #{0} ({1}): {2} is not a valid mapping id (1-64 letters, "
                              "digits or _), so it gets a new one.").format(
                i, m.name, repr(item["id"])[:80]))
        if masked := _masked(m, MAPPING_SECRETS):
            warnings.append(_("Mapping #{0} ({1}): {2}").format(i, m.name, masked))
        absent.append(absent_settings(item))
        # (the content rules and line actions: said in the row of a mapping that has some,
        # _merged)
        names = list(dict.fromkeys(re.sub(r"\[\d+\]", "[]", p) for p in absent[-1]
                                   if p not in (CONTENT_RULES, LINE_ACTIONS)))
        if names:
            warnings.append(_("Mapping #{0} ({1}): the file has no {2} (an export of an older "
                              "version?). Merged into a mapping of the same name, they keep "
                              "their current values; otherwise they take the defaults.").format(
                i, m.name, ", ".join(names[:8]) + (" …" if len(names) > 8 else "")))
        mappings.append(m)
    buses = _can_buses(doc, warnings)
    whole_config = "users" in doc or "admin_ui" in doc
    boot = _bootloader(doc, mappings, whole_config, data_dir, warnings, used)
    source = _("ser2netweb config.json") if whole_config else _("ser2netweb export")
    if whole_config and buses:
        warnings.append(_("Only the mappings and the CAN buses are imported from a "
                          "config.json; users, passwords and settings stay as they are."))
    elif whole_config:
        warnings.append(_("Only the mappings are imported from a config.json; users, "
                          "passwords and settings stay as they are."))
    # (a name of no setting can hold an unpaired surrogate: a warning must reach the page, a
    # JSON answer and the log)
    warnings = [w.encode("utf-8", "backslashreplace").decode("utf-8") for w in warnings]
    return ImportPlan(source=source, mappings=mappings, warnings=warnings, absent=absent,
                      can_buses=buses, bootloader=boot)


def _bootloader(doc: dict, mappings: list[MappingConfig], whole_config: bool, data_dir: str,
                warnings: list[str], used: Optional[frozenset[str]] = None
                ) -> Optional[transfer.FilePart]:
    """The bootloaders of a file's mappings (bootenv/transfer.py: read), from its
    "bootenv", when the file speaks about them: a config.json written by 3.8.0 or later
    (its section says how each mapping is: none when it has nothing for one), an export
    with a "bootenv" part about its mappings (3.9.0). A config.json written before 3.8.0
    (its boards still in its profiles) is read as such a start reads it
    (config.migrate_boards, with this node's data folder for the mappings whose bootloader
    was used): it speaks about the mappings that got a board or have a default environment.
    A backup of this node written before 3.8.0 whose upgrade is known (`used`: the mappings
    whose bootloader had been used then, as the change history reads the version:
    changes._upgrade_of) is read as that upgrade made it, and speaks about every mapping
    (as the change history's restore does). None: the file says nothing about
    bootloaders."""
    raw = doc.get("bootenv")
    ids, names = [m.id for m in mappings], [m.name for m in mappings]
    if whole_config and boardmod.due(doc.get("written_by")):
        notes: list[str] = []
        old = AppConfig(mappings=mappings, bootenv=bootsect.normalize(raw, notes))
        if migrate_boards(old, doc.get("written_by"), data_dir,
                          used=set(used) if used is not None else None):
            warnings.append(_("The file was written before 3.8.0: its mappings’ bootloader "
                              "settings are taken from their default environments’ profiles, "
                              "as the upgrade to 3.8.0 does."))
        says = set(ids) if used is not None else \
            {mid for mid in ids if mid in (old.bootenv.get("boards") or {})
             or mid in (old.bootenv.get("mappings") or {})}
        return transfer.read(old.bootenv, ids, names, warnings, says) if says else None
    if whole_config:
        return transfer.read({} if raw is None else raw, ids, names, warnings)
    if raw is None or (isinstance(raw, dict) and "boards" not in raw
                       and "mappings" not in raw):
        return None   # (an export of an older release, or of mappings without one)
    return transfer.read(raw, ids, names, warnings)


def without_bootloader(plan: ImportPlan) -> None:
    """Leave the bootloaders of the file's mappings out of the import (only an admin
    imports them), with a warning that says so; nothing when it has none."""
    if plan.bootloader is None or plan.bootloader_left_out:
        return
    plan.bootloader_left_out = True
    if not plan.bootloader.count():
        return   # (none of its mappings has one: nothing to say)
    plan.warnings.append(_("The file’s bootloader settings are left out: only an admin can "
                           "import them. Its mappings keep their own."))
    if plan.log_source:
        with i18n.english():
            plan.log_warnings.append(_("The file’s bootloader settings are left out: only an "
                                       "admin can import them. Its mappings keep their own."))


def _can_buses(doc: dict, warnings: list[str]) -> Optional[list[CanBusConfig]]:
    """The CAN buses of an export or a config.json, each checked as an edit is
    (CanBusConfig.validate_input); None when it has no can_buses. Raises ConfigError."""
    if "can_buses" not in doc:
        return None
    raw = doc["can_buses"]
    if not isinstance(raw, list):
        raise ConfigError(_("{0} must be a JSON list, not {1}.").format(
            "can_buses", _shown(repr(raw))))
    if len(raw) > CAN_BUSES_MAX:
        raise ConfigError(_("The file has {0} CAN buses; at most {1} can be set up.").format(
            len(raw), CAN_BUSES_MAX))
    buses = FileBuses()
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise ConfigError(_("CAN bus #{0} is not an object.").format(i))
        try:
            bus = CanBusConfig.from_dict(item)
            bus.validate_input()
        except (TypeError, ValueError, OverflowError) as e:  # ConfigError is a ValueError
            raise ConfigError(_("CAN bus #{0} ({1}): {2}").format(
                i, _shown(str(item.get("name", "?"))), e)) from None
        warnings.extend(_("CAN bus #{0} ({1}): {2}").format(i, bus.label(), w)
                        for w in bus.input_warnings())
        if masked := _masked(bus, BUS_SECRETS):
            warnings.append(_("CAN bus #{0} ({1}): {2}").format(i, bus.label(), masked))
        absent = absent_settings(item, _FULL_BUS)
        if absent:
            warnings.append(_("CAN bus #{0} ({1}): {2}").format(i, bus.label(), _(
                "the file has no {0} (an export of an older version?). Merged into a CAN bus "
                "that is here already, they keep their current values; otherwise they take "
                "the defaults.").format(", ".join(absent[:8]) + (" …" if len(absent) > 8 else ""))))
        buses.append(bus)
        buses.absent.append(absent)
    return buses


def without_can_buses(plan: ImportPlan) -> None:
    """Leave the file's CAN buses out of the import (only an admin imports them), with a
    warning that says so; nothing when it has none."""
    if not plan.can_buses:
        plan.can_buses = None
        return
    plan.can_buses = None
    plan.warnings.append(_("The file's CAN buses are left out: only an admin can import "
                           "CAN buses."))
    if plan.log_source:
        with i18n.english():
            plan.log_warnings.append(_("The file's CAN buses are left out: only an admin can "
                                       "import CAN buses."))


def _masked(item: Union[MappingConfig, CanBusConfig],
            secrets: tuple[tuple[str, str], ...]) -> str:
    """The warning about the secrets a file has only the mask of ("" when none)."""
    names = [f"{section}.{key}" for section, key in secrets
             if getattr(getattr(item, section), key) == REDACTED]
    return _("the file has only {0} for {1}, the mask of a password it doesn't show. What is "
             "here already keeps its own; what the import adds has none, so set it "
             "afterwards.").format(REDACTED, ", ".join(names)) if names else ""


CONTENT_RULES = "options.content_rules"
LINE_ACTIONS = "options.line_actions"
_FULL_MAPPING = MappingConfig().to_dict()
_FULL_MAPPING["options"]["content_rules"] = []   # (to_dict leaves an empty list out)
_FULL_MAPPING["options"]["line_actions"] = []    # (as well)
_FULL_BUS = CanBusConfig().to_dict()
_FULL_POINT = dataclasses.asdict(ModbusPoint())
_POINT = re.compile(r"modbus_poll\.points\[(\d+)\]")


def absent_settings(item: dict, full: dict = _FULL_MAPPING, path: str = "") -> list[str]:
    """The settings (paths like "options.trace_max_mb", "modbus_poll.points[2].writable")
    a mapping (with `full`, a CAN bus) of an import file doesn't have, e.g. because an older
    version wrote it."""
    out = []
    for key, default in full.items():
        if key == "id":
            continue
        if not isinstance(item, dict) or key not in item:
            out.append(path + key)
        elif key == "points" and isinstance(item[key], list):
            for i, point in enumerate(item[key]):
                if isinstance(point, dict):
                    out += [f"{path}points[{i}].{k}" for k in _FULL_POINT if k not in point]
        elif isinstance(default, dict) and key != "match":  # a section (match is a value)
            out += absent_settings(item[key], default, f"{path}{key}.")
    return out


def _with_kept(file: dict[str, Any], old: dict[str, Any], absent: list[str]) -> dict[str, Any]:
    """`file` (a mapping's or CAN bus's to_dict()) with `old`'s values for the settings
    `absent`; a Modbus point's by its name ("writable" only while it is a coil or holding
    register)."""
    d = copy.deepcopy(file)
    old_points = {p["name"]: p for p in old.get("modbus_poll", {}).get("points", ())}
    for path in absent:
        head, _dot, key = path.rpartition(".")
        if pm := _POINT.fullmatch(head):
            points, n = d["modbus_poll"]["points"], int(pm.group(1))
            if n < len(points) and (stored := old_points.get(points[n]["name"])) is not None \
                    and (key != "writable" or points[n]["fn"] in (1, 3)):
                points[n][key] = copy.deepcopy(stored[key])
            continue
        src, dst = old, d
        for part in head.split(".") if head else ():
            src, dst = src[part], dst[part]
        if key in src:   # (content_rules, line_actions: only when there are any)
            dst[key] = copy.deepcopy(src[key])
    return d


def _refusal(item: Union[MappingConfig, CanBusConfig]) -> str:
    """Why an edit would refuse `item` as it is (validate_input), "" when it wouldn't."""
    try:
        item.validate_input()
    except (TypeError, ValueError, OverflowError) as e:
        return str(e) or type(e).__name__
    return ""


def _keep_absent(item: Item, target: Item, absent: list[str],
                 read: Callable[[dict[str, Any]], Item]) -> tuple[Item, list[str]]:
    """(`item`, merged into `target`, with target's values for the settings the file didn't
    have, notes). Where one of these doesn't fit what the file says (dual_stack kept with a
    single bind IP), so that every later edit would be refused, that one takes the file's
    default instead, and a note says so."""
    if not absent:
        return item, []
    file, old = item.to_dict(), target.to_dict()
    result = read(_with_kept(file, old, absent))
    if result.to_dict() == {**old, "id": result.id} or not (why := _refusal(result)) \
            or _refusal(target):
        return result, []
    for path in absent:
        fewer = _with_kept(file, old, [p for p in absent if p != path])
        if fewer != _with_kept(file, old, absent) and not _refusal(tried := read(fewer)):
            return tried, [_("{0} takes its default: the value it has here does not fit the "
                             "file’s settings ({1})").format(path, why)]
    return result, []


def _classic_ser2net(text: str, filename: str) -> ImportPlan:
    """A configuration file of the classic C ser2net, converted (ser2netweb/ser2net_import).
    Nothing importable is an error, so a replace import cannot empty the mappings."""
    dicts, warnings, pools, held = parse_ser2net(text, filename)
    if not dicts:
        raise ConfigError(" ".join(warnings) or _("The file has no ser2net connections to import."))
    source = _("ser2net.yaml (ser2net 4.x)") if looks_yaml(text) else _("ser2net.conf (ser2net 3.x)")
    mappings = [MappingConfig.from_dict(d) for d in dicts]
    for i, m in enumerate(mappings, 1):
        m.validate_input()  # the converter skips URL devices already; this backs it up
        for w in _tls_warning(i, m):
            note = Note(w)
            note.mapping = i - 1   # (shown in its row of the preview)
            warnings.append(note)
    return ImportPlan(source=source, mappings=mappings, warnings=warnings, classic=True,
                      absent=[["enabled"] if h else [] for h in held],
                      pools=[PortPool(**p) for p in pools])


def merged_pools(current: list[PortPool], incoming: list[PortPool]) -> list[PortPool]:
    """The port pools after an import: the current ones as they are, then the file's whose
    name none of them has (a pool that exists keeps its port and address; the imported
    mappings that name it become its members)."""
    names = {p.name for p in current}
    return list(current) + [p for p in incoming if p.name not in names]


def _tls_warning(i: int, m: MappingConfig) -> list[str]:
    """A TLS mapping whose certificate and key don't load here (a key that needs its
    password, files of another machine) is imported all the same, with a warning: it can't
    start until that is fixed, and never runs without TLS."""
    try:
        m.check_tls_files()
    except ConfigError as e:
        if not _for_the_mask(e, m.network.tls_key_password):
            return [_("Mapping #{0} ({1}): {2} It can't start until that is fixed.").format(
                i, m.name, e)]
    return []


def _for_the_mask(e: ConfigError, password: str) -> bool:
    """Whether check_tls_files() / check_mqtt_tls_files() refused a certificate with its key
    while the file has only the mask of the key's password: that is no password to try, and
    the warning about the mask says what to do (_masked). A file that is not here is
    reported all the same."""
    return password == REDACTED and getattr(e.__context__, "kind", "") in (
        "unusable", "cert_unusable")


def _targets(current: Sequence[Item], incoming: Sequence[Item]) -> list[Optional[Item]]:
    """What each incoming mapping (CAN bus) updates in a merge: the current one with its id,
    else the first with its name that no other one of the file updates; None: it is added.
    The ids are matched first, so the file's order doesn't matter, and two of one name in
    the file never update the same one."""
    by_id = {e.id: e for e in reversed(current)}
    taken: set[int] = set()
    out: list[Optional[Item]] = []
    for m in incoming:
        found = by_id.get(m.id)
        if found is not None and id(found) in taken:
            found = None
        if found is not None:
            taken.add(id(found))
        out.append(found)
    by_name: dict[str, list[Item]] = {}
    for e in reversed(current):
        if id(e) not in taken:
            by_name.setdefault(e.name, []).append(e)
    for i, m in enumerate(incoming):
        if out[i] is None and (left := by_name.get(m.name)):
            out[i] = left.pop()
    return out


def _unmask(item: Union[MappingConfig, CanBusConfig],
            stored: Union[MappingConfig, CanBusConfig, None],
            secrets: tuple[tuple[str, str], ...]) -> None:
    """Put `stored`'s value (none: "") where `item` has only the mask of a secret."""
    for section, key in secrets:
        if getattr(getattr(item, section), key) == REDACTED:
            setattr(getattr(item, section), key,
                    getattr(getattr(stored, section), key) if stored is not None else "")


def _bind_reach(ip: str) -> int:
    """How far a bind IP reaches: 0 the loopback, 1 one address, 2 every interface."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return 1
    return 0 if a.is_loopback else 2 if a.is_unspecified else 1


def _listens(m: MappingConfig) -> bool:
    """It takes clients from the network: no serial bridge, no connect-out."""
    return m.kind == "net" and m.network.listens


def _reach(net) -> int:
    """How far a listener (NetworkSettings) reaches: _bind_reach, and 3 for every
    interface of both families (dual_stack on 0.0.0.0 / ::)."""
    return 3 if net.both_families else _bind_reach(net.bind_ip)


def _within(inner: list[str], outer: list[str]) -> bool:
    """The clients `inner` allows are all allowed by `outer` too (an empty list: any)."""
    if not outer:
        return True
    if not inner:
        return False
    try:
        nets_in, nets_out = ([ipaddress.ip_network(normalize_cidr(x), strict=False) for x in xs]
                             for xs in (inner, outer))
    except ValueError:
        return sorted(inner) == sorted(outer)
    return all(any(n.version == w.version and n.subnet_of(w) for w in nets_out)  # type: ignore[arg-type]
               for n in nets_in)


def _overlay(old: MappingConfig, new: MappingConfig, held: bool = False) -> MappingConfig:
    """`new`, from a classic ser2net file, merged into `old`, the mapping it updates. The
    file says only part of what a mapping has here (what ser2net_import writes), so only
    that is taken from it, and never so that the mapping gets more open: a disabled
    mapping stays disabled, the bind IP (with the families it takes, dual_stack), the
    allowed clients and read-only are not widened, TLS is not turned off and a TLS client
    CA is not dropped, a Modbus gateway stays one, and a mapping that was made a connect-out
    or a serial bridge here never listens again. `held`: `new` is disabled although the file
    doesn't turn it off (its TLS files are missing, another connection has its device): that
    doesn't disable `old`. A USB identity goes when the file names another device: it is the
    former one's and would win over the port. What the file leaves at ser2netweb's
    default (no banner, no timeout, ...) keeps the mapping's own value, the port locking
    (flock / uucplock) too; the serial framing is always the file's (ser2netweb ran with it,
    9600N81 by default)."""
    r = MappingConfig.from_dict(old.to_dict())
    plain = MappingConfig()

    def given(dst, src, default, *attrs):  # the values the file sets (not the default)
        for a in attrs:
            if getattr(src, a) != getattr(default, a):
                setattr(dst, a, getattr(src, a))
    r.name = new.name
    r.enabled = old.enabled and (new.enabled or held)
    s, ns = r.serial, new.serial
    if canonical_device(s.port) != canonical_device(ns.port):
        s.match = plain.serial.match
    s.port, s.baudrate, s.bytesize, s.parity, s.stopbits, s.flowcontrol = (
        ns.port, ns.baudrate, ns.bytesize, ns.parity, ns.stopbits, ns.flowcontrol)
    given(s, ns, plain.serial, "rts_on_open", "dtr_on_open", "exclusive")
    given(s.advanced, ns.advanced, plain.serial.advanced, "hangup_when_done", "nobreak",
          "tiocexcl", "respect_uucp_locks")
    if _listens(old):
        _overlay_listener(old, r, new)
    else:   # (its direction was set here: the file's listener is not taken)
        r.network.read_only = r.network.read_only or new.network.read_only
    o, no = r.options, new.options
    given(o, no, plain.options, "idle_timeout_s", "banner", "openstr", "closestr", "closeon",
          "rfc2217_signature")
    if no.pack_gap_ms:  # chardelay, as the file sets it
        o.pack_gap_ms, o.pack_delimiter, o.pack_max_bytes = (
            no.pack_gap_ms, no.pack_delimiter, no.pack_max_bytes)
    if no.trace_both:
        o.trace_both, o.trace_hexdump, o.trace_timestamp = (
            no.trace_both, no.trace_hexdump, no.trace_timestamp)
    return r


def _overlay_listener(old: MappingConfig, r: MappingConfig, new: MappingConfig) -> None:
    """The listener's part of _overlay: `new`'s network settings into `r`'s."""
    plain = MappingConfig().network
    n, nn = r.network, new.network
    n.mode, n.port = nn.mode, nn.port
    if old.network.protocol != "modbus" or nn.mode != "server":  # (a gateway is a TCP server)
        n.protocol = nn.protocol
    if _reach(nn) <= _reach(n):
        n.bind_ip, n.dual_stack = nn.bind_ip, nn.dual_stack
    if nn.allowed_client_ips and _within(nn.allowed_client_ips, n.allowed_client_ips):
        n.allowed_client_ips = list(nn.allowed_client_ips)
    n.read_only = n.read_only or nn.read_only
    if nn.tls:
        n.tls, n.tls_cert, n.tls_key = True, nn.tls_cert, nn.tls_key
        if nn.tls_client_ca:   # (clientauth with its CA file here; a CA the mapping has stays)
            n.tls_client_ca = nn.tls_client_ca
    for a in ("kick_old_user", "max_connections", "pool"):   # (the values the file sets)
        if getattr(nn, a) != getattr(plain, a):
            setattr(n, a, getattr(nn, a))
    if nn.udp_targets:  # a UDP connection's fixed remote addresses
        n.udp_targets, n.udp_broadcast = list(nn.udp_targets), n.udp_broadcast or nn.udp_broadcast
    if n.protocol == "rfc2217":
        n.max_connections = 1  # (RFC 2217 takes a single client here: the file's is 1 too)


@dataclass
class _Step:
    """What an import does with one mapping of the file: `target`, the mapping it updates
    (None: it is added), `result`, how it will be (a copy), and notes about it."""
    target: Optional[MappingConfig]
    result: MappingConfig
    notes: list[str] = field(default_factory=list)


def _merged(target: MappingConfig, m: MappingConfig, classic: bool,
            absent: list[str]) -> tuple[MappingConfig, list[str]]:
    """What `m` makes of the mapping `target` it updates (a copy), and notes: a classic
    ser2net file's mapping keeps what such a file can't say (_overlay), any other target's
    values for the settings its file didn't have (`absent`, _keep_absent)."""
    if not classic:
        result, notes = _keep_absent(m, target, absent, MappingConfig.from_dict)
        result.id = target.id
        if CONTENT_RULES in absent and (n := len(target.options.content_rules)):
            notes.append(_("the file has no content alerts: the mapping keeps its own ({0})")
                         .format(n))
        if LINE_ACTIONS in absent and (n := len(target.options.line_actions)):
            notes.append(_("the file has no DTR / RTS actions: the mapping keeps its own ({0})")
                         .format(n))
        return result, notes
    result, notes = _overlay(target, m, "enabled" in absent), []
    if target.kind == "serialbridge":
        notes.append(_("this mapping is a serial-to-serial bridge here and stays one: the "
                       "file’s listener is not taken over"))
    elif not _listens(target):
        notes.append(_("this mapping connects out here and goes on doing so: the file’s "
                       "listener is not taken over"))
    if target.serial.match and not result.serial.match:
        notes.append(_("the file names another serial port, so the mapping is no longer bound "
                       "to the USB device {0}").format(identity_text(target.serial.match)))
    return result, notes


def _steps(current: list[MappingConfig], incoming: list[MappingConfig], mode: str,
           classic: bool, absent: Optional[list[list[str]]]) -> list[_Step]:
    """What an import does with each of its mappings, for the preview (plan_rows) and the
    import itself (apply_import) alike. The inputs are not modified."""
    steps: list[_Step] = []
    stored = {m.id: m for m in current}
    targets = _targets(current, incoming) if mode == "merge" else [None] * len(incoming)
    for i, (m, target) in enumerate(zip(incoming, targets, strict=True)):
        m = MappingConfig.from_dict(m.to_dict())
        # (a replace: the one of this id it replaces, once)
        before = target if mode == "merge" else stored.pop(m.id, None)
        _unmask(m, before, MAPPING_SECRETS)
        notes: list[str] = []
        if target is not None:
            m, notes = _merged(target, m, classic,
                               absent[i] if absent and i < len(absent) else [])
        # (a timed capture's end: no setting a file brings)
        m.options.trace_until = before.options.trace_until if before is not None else 0.0
        steps.append(_Step(target, m, notes))
    if classic and mode == "merge" and absent:
        _one_per_device(current, steps, absent)
        for step, kept in zip(steps, absent, strict=False):
            # (next to the file's note, which says why it "is imported disabled")
            if step.target is not None and step.result.enabled and "enabled" in kept:
                step.notes.append(_("this mapping is enabled here and stays enabled: the file "
                                    "does not turn it off"))
    return steps


def _one_per_device(current: list[MappingConfig], steps: list[_Step],
                    absent: list[list[str]]) -> None:
    """A classic file's connection held disabled because another one has its device leaves
    the mapping here as it is: when that one is enabled, a mapping the import would add for
    the device comes in disabled instead; next to any other enabled one it is disabled."""
    touched = {id(s.target) for s in steps if s.target is not None}
    after = [m for m in current if id(m) not in touched] + [s.result for s in steps]
    for i, step in enumerate(steps):
        if step.target is None or not step.result.enabled or "enabled" not in absent[i]:
            continue
        for other in steps:
            if other.target is None and serial_conflict(other.result, [step.result]):
                other.result.enabled = False
                other.notes.append(_("disabled: {0} is used by '{1}' here").format(
                    other.result.serial.port, step.result.name))
        if serial_conflict(step.result, after):
            step.result.enabled = False


def apply_import(current: list[MappingConfig], incoming: list[MappingConfig],
                 mode: str, classic: bool = False, absent: list[list[str]] | None = None,
                 resolved: Optional[list[str]] = None,
                 ) -> tuple[list[MappingConfig], list[MappingConfig]]:
    """(new mapping list, mappings that were added or changed). Pure: the inputs
    are not modified. An update in merge mode keeps what the file doesn't say: `classic`
    (a classic ser2net file) what such a file can't say (_overlay); else `absent`, per
    incoming mapping the settings its file didn't have (ImportPlan.absent), keep their
    current values (_keep_absent). A timed capture's end (options.trace_until) is no
    setting a file brings: a mapping keeps its own, a new one has none. `resolved` (a
    list): gets the id each incoming mapping has after the import, in their order (an
    update's is the existing one's; a bootloader follows it: bootenv/transfer.py)."""
    if mode not in MODES:
        raise ConfigError(_("Import mode must be one of {0}.").format(", ".join(MODES)))
    steps = _steps(current, incoming, mode, classic, absent)
    result = [] if mode == "replace" else [MappingConfig.from_dict(m.to_dict()) for m in current]
    place = {id(m): i for i, m in enumerate(current)}
    used = {m.id for m in result}
    touched = []
    for step in steps:
        m, target = step.result, step.target
        if target is None:
            if m.id in used:
                m.id = _new_id()
            used.add(m.id)
            result.append(m)
        elif m.to_dict() == target.to_dict():
            continue  # identical: nothing to restart
        else:
            result[place[id(target)]] = m
        touched.append(m)
    if resolved is not None:
        resolved[:] = [step.result.id for step in steps]
    return result, touched


def _bus_steps(current: list[CanBusConfig], incoming: list[CanBusConfig], mode: str,
               ) -> list[tuple[Optional[CanBusConfig], CanBusConfig, list[str]]]:
    """What an import does with each of its CAN buses: (the bus it updates, None: it is
    added; how it will be, a copy; notes), for the preview and the import itself."""
    absent = getattr(incoming, "absent", [])
    stored = {b.id: b for b in current}
    targets = _targets(current, incoming) if mode == "merge" else [None] * len(incoming)
    out = []
    for i, (bus, target) in enumerate(zip(incoming, targets, strict=True)):
        bus = copy.deepcopy(bus)
        _unmask(bus, target if mode == "merge" else stored.pop(bus.id, None), BUS_SECRETS)
        notes: list[str] = []
        if target is not None:
            bus, notes = _keep_absent(bus, target, absent[i] if i < len(absent) else [],
                                      CanBusConfig.from_dict)
            bus.id = target.id
        out.append((target, bus, notes))
    return out


def apply_can_import(current: list[CanBusConfig], incoming: Optional[list[CanBusConfig]],
                     mode: str) -> tuple[list[CanBusConfig], list[CanBusConfig]]:
    """(the CAN buses after an import, the ones it added or changed). Pure: the inputs are
    not modified. `incoming` None (the file has no can_buses): the buses as they are. A
    merge replaces the bus with the same id, else the same name (it keeps its id, and its
    values for the settings the file didn't have: FileBuses.absent), and adds the others; a replace makes `incoming` all there are."""
    if mode not in MODES:
        raise ConfigError(_("Import mode must be one of {0}.").format(", ".join(MODES)))
    if incoming is None:
        return list(current), []
    before = {b.id: b.to_dict() for b in current}
    result = [] if mode == "replace" else [copy.deepcopy(b) for b in current]
    place = {b.id: i for i, b in enumerate(result)}
    used = set(place)
    touched = []
    for target, bus, _notes in _bus_steps(current, incoming, mode):
        if target is not None:
            result[place[target.id]] = bus
        else:
            if bus.id in used:
                bus.id = _new_id()
            used.add(bus.id)
            result.append(bus)
        if before.get(bus.id) != bus.to_dict():
            touched.append(bus)
    return result, touched


def _can_fields(bus: CanBusConfig) -> list[tuple[str, str]]:
    """What the preview compares of a CAN bus: (label, value as shown)."""
    b, on, off = bus.bus, _("on"), _("off")
    rate = f"{b.bitrate} bit/s" + (f" · CAN FD {b.data_bitrate} bit/s" if b.fd else "")
    services = [name for name in SERVICE_PORTS if getattr(bus.services, name).enabled is True]
    return [
        (_("State"), _("enabled") if bus.enabled else _("disabled")),
        (_("Adapter"), f"{bus.adapter.backend} {bus.adapter.channel}".strip()),
        (_("Bit rate"), rate),
        (_("Mode"), _("Listen only") if b.listen_only else _("Take part in the bus")),
        (_("Transmission"), on if bus.tx.enabled is True else off),
        (_("Network services"), ", ".join(services) or off),
    ]


def _can_looser(old: CanBusConfig, new: CanBusConfig) -> set[str]:
    """The fields (labels of _can_fields) in which `new` does more than `old`: started,
    taking part in the bus, transmitting, another network service."""
    out = set()
    if new.enabled and not old.enabled:
        out.add(_("State"))
    if old.bus.listen_only and not new.bus.listen_only:
        out.add(_("Mode"))
    if new.tx.enabled is True and old.tx.enabled is not True:
        out.add(_("Transmission"))
    if any(getattr(new.services, n).enabled is True and getattr(old.services, n).enabled
           is not True for n in SERVICE_PORTS):
        out.add(_("Network services"))
    if new.lend.enabled is True and old.lend.enabled is not True:
        out.add("lend.enabled")
    return out


def _can_shown() -> dict[str, str]:
    """The settings _can_fields shows: path -> its label."""
    return {"enabled": _("State"), "adapter.backend": _("Adapter"),
            "adapter.channel": _("Adapter"), "bus.bitrate": _("Bit rate"),
            "bus.data_bitrate": _("Bit rate"), "bus.fd": _("Bit rate"),
            "bus.listen_only": _("Mode"), "tx.enabled": _("Transmission"),
            **{f"services.{n}.enabled": _("Network services") for n in SERVICE_PORTS}}


def _can_kind(bus: CanBusConfig) -> str:
    adapter = bus.adapter.channel or bus.adapter.backend
    return f"{_('CAN bus')} · {adapter} · {bus.bus.bitrate} bit/s"


def can_rows(current: list[CanBusConfig], incoming: Optional[list[CanBusConfig]],
             mode: str) -> list[dict]:
    """Preview rows for the CAN buses of an import, shaped as plan_rows' (`after` None,
    `can` True): none when the file has none."""
    if incoming is None:
        return []
    rows = []
    for bus, (target, result, notes) in zip(incoming, _bus_steps(current, incoming, mode),
                                            strict=True):
        changes: list[dict] = []
        if target is None:
            action = "add"
        elif result.to_dict() == target.to_dict():
            action = "same"
        else:
            action = "update"
            looser = _can_looser(target, result)
            changes = [{"what": what, "before": b, "after": a, "kept": False,
                        "security": what in looser}
                       for (what, b), (_l, a) in zip(_can_fields(target), _can_fields(result),
                                                     strict=True) if b != a]
            changes += _others(target, result, _can_shown(), changes, looser)
        rows.append({"name": bus.name, "kind": _can_kind(result), "action": action,
                     "target": target.name if target is not None else "", "changes": changes,
                     "after": None, "can": True,
                     "notes": [{"text": n, "security": False} for n in notes]})
    if mode == "replace":
        rows += [{"name": e.name, "kind": _can_kind(e), "action": "remove", "target": "",
                  "changes": [], "after": None, "notes": [], "can": True} for e in current]
    return rows


def bootloader_plan(section: dict, plan: ImportPlan, resolved: list[str],
                    current: list[MappingConfig]) -> transfer.Plan:
    """What the import of `plan` does to the bootloaders (bootenv/transfer.py: plan) of the
    section as it is, its mappings getting the ids `resolved` (apply_import) among the
    `current` ones."""
    return transfer.plan(section, plan.bootloader, resolved, {m.id for m in current},
                         left_out=plan.bootloader_left_out)


def bootloaders_changed(rows: list[dict]) -> int:
    """How many of an applied import's mappings got another bootloader (bootloader_rows)."""
    return sum(1 for r in rows if (r.get("bootloader") or {}).get("changed"))


def bootloader_rows(rows: list[dict], planned: transfer.Plan) -> None:
    """Preview rows (plan_rows: the file's mappings first, in its order) with each
    mapping's bootloader after the import (`bootloader`: type, profile, from, the secrets
    to fill in), the notes about it, and what it changes of an existing mapping's: an
    update then, also where the mapping itself stays as it is."""
    for row, out in zip(rows, planned.outcomes, strict=False):
        row["bootloader"] = out.view()
        row["notes"] = row["notes"] + [{"text": n, "security": False} for n in out.notes]
        if out.changes and row["action"] in ("update", "same"):
            row["changes"] = row["changes"] + out.changes
            row["action"] = "update"


def mqtt_clash(mappings: list[MappingConfig], touched: list[MappingConfig]) -> Optional[str]:
    """Why an import that leaves ``mappings`` (adding or changing ``touched``) can't be
    applied over MQTT (see config.check_mqtt_clashes): a mapping it brings shares its MQTT
    client ID, Sparkplug B edge node or a command topic with another enabled mapping on
    the same broker. None when it doesn't."""
    for m in touched:
        try:
            check_mqtt_clashes(m, mappings)
        except ConfigError as e:
            return _("Mapping '{0}': {1}").format(m.name, e)
    return None


def plan_rows(current: list[MappingConfig], incoming: list[MappingConfig],
              mode: str, classic: bool = False,
              notes: Optional[list[list[str]]] = None,
              absent: list[list[str]] | None = None) -> list[dict]:
    """Preview rows: {name, kind, action: add|update|same|remove, target, changes, after,
    notes}. For an update, `changes` lists what it changes and what it keeps of the
    mapping (_diff); `after` is how the mapping will be (_after); `notes` are its
    warnings (ImportPlan.split_warnings, in the order of `incoming`), those about its
    protection first. `classic` / `absent`: as for apply_import."""
    rows: list[dict] = []
    steps = _steps(current, incoming, mode, classic, absent)
    for i, (m, step) in enumerate(zip(incoming, steps, strict=True)):
        target, result = step.target, step.result
        changes: list[dict] = []
        if target is None:
            action = "add"
        else:
            action = "same" if result.to_dict() == target.to_dict() else "update"
            changes = _diff(target, m if classic else result, result)
        own = [{"text": getattr(n, "detail", "") or n, "security": getattr(n, "security", False)}
               for n in (notes[i] if notes and i < len(notes) else []) + step.notes]
        rows.append({"name": m.name, "kind": _kind(result), "action": action,
                     "target": target.name if target is not None else "", "changes": changes,
                     "after": _after(result),
                     "notes": sorted(own, key=lambda n: not n["security"])})
    if mode == "replace":
        for e in current:
            rows.append({"name": e.name, "kind": _kind(e), "action": "remove", "target": "",
                         "changes": [], "after": None, "notes": []})
    return rows


def _after(m: MappingConfig) -> dict:
    """How a mapping will be after the import, for the preview (as the dashboard tags it):
    enabled, TLS, read-only, `clients` (entries of its allow-list; None: it doesn't
    listen) and `open` (enabled and taking any client beyond the loopback)."""
    n = m.network
    listens = _listens(m)
    return {"enabled": m.enabled, "tls": listens and n.tls, "read_only": n.read_only,
            "clients": len(n.allowed_client_ips) if listens else None,
            "open": listens and m.enabled and not n.allowed_client_ips
            and _reach(n) > 0}


_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]")


def log_lines(plan: ImportPlan) -> list[str]:
    """The import's warnings for all.log, in English, one line each: a line break or other
    control character from the file is written as its escape (it would start a log line
    of its own)."""
    warnings = plan.log_warnings if plan.log_source else plan.warnings
    return [_CONTROL.sub(lambda m: m.group().encode("unicode_escape").decode(), w)
            for w in warnings]


def audit_detail(plan: ImportPlan, most: int = 500, bootloaders: int = 0) -> str:
    """The audit record of an import: how many mappings from what (`bootloaders`: how many
    of them got another bootloader, bootloaders_changed), and its warnings (in English),
    cut to `most` characters."""
    source, warnings = ((plan.log_source, plan.log_warnings) if plan.log_source else
                        (plan.source, plan.warnings))
    counts = [f"{len(plan.mappings)} mappings"]
    if plan.can_buses:
        counts.append(f"{len(plan.can_buses)} CAN buses")
    if bootloaders:
        counts.append(f"{bootloaders} bootloaders")
    text = f"{', '.join(counts)} ({source})"
    if warnings:
        text += f"; {len(warnings)} warnings: " + "; ".join(warnings)
    return text if len(text) <= most else text[:most - 1] + "…"


def _shown(value: str, most: int = 60) -> str:
    """A string option in the preview: control characters escaped, cut at `most`, — for
    none."""
    v = value.encode("unicode_escape").decode("ascii") if not value.isprintable() else value
    return "—" if not v else v if len(v) <= most else v[:most - 1] + "…"


def _fields(m: MappingConfig) -> list[tuple[str, str]]:
    """What the preview compares of a mapping: (label, value as shown), in the order of
    the mapping form."""
    s, n, o = m.serial, m.network, m.options
    on, off = _("on"), _("off")
    listens = _listens(m)
    framing = s.compact() + (f" · {s.flowcontrol}" if s.flowcontrol != "none" else "")
    return [
        (_("State"), _("enabled") if m.enabled else _("disabled")),
        (_("Serial port"), s.port),
        (_("Serial"), framing),
        (_("RTS on open"), s.rts_on_open),
        (_("DTR on open"), s.dtr_on_open),
        (_("Type"), _("Serial ↔ Serial") if m.kind == "serialbridge" else _("Serial ↔ Network")),
        (_("Protocol"), "—" if m.kind == "serialbridge" else f"{n.mode}/{n.protocol}"),
        (_("Bind IP"), "—" if not listens else
         _("All interfaces (IPv4 + IPv6)") if n.both_families else n.bind_ip),
        (_("Listen port"), str(n.port) if listens else "—"),
        ("TLS", on if n.tls else off),
        (_("Client CA certificate file"), _shown(n.tls_client_ca)),
        (_("Allowed client IPs / CIDRs"), " ".join(n.allowed_client_ips) or _("any client")),
        (_("Read-only"), on if n.read_only else off),
        (_("Writer client IPs / CIDRs"), " ".join(n.writer_client_ips) or _("any client")),
        (_("MQTT writes to the device"), on if m.mqtt.tx_enabled else off),
        (_("Max connections"), str(n.max_connections)),
        (_("Kick old client"), on if n.kick_old_user else off),
        (_("Idle timeout (s)"), str(o.idle_timeout_s)),
        (_("Connect banner"), _shown(o.banner)),
        ("openstr", _shown(o.openstr)),
        ("closestr", _shown(o.closestr)),
        (_("Close-on string"), _shown(o.closeon)),
        (_("Trace file name"), _shown(o.trace_both)),
    ]


def _fields_shown() -> dict[str, str]:
    """The settings _fields shows: path -> its label."""
    out = {"enabled": _("State"), "kind": _("Type")}
    for section, labels in (
            ("serial", {"port": _("Serial port"), "rts_on_open": _("RTS on open"),
                        "dtr_on_open": _("DTR on open"),
                        **dict.fromkeys(("baudrate", "bytesize", "parity", "stopbits",
                                         "flowcontrol"), _("Serial"))}),
            ("network", {"mode": _("Protocol"), "protocol": _("Protocol"),
                         "bind_ip": _("Bind IP"), "dual_stack": _("Bind IP"),
                         "port": _("Listen port"), "tls": "TLS",
                         "tls_client_ca": _("Client CA certificate file"),
                         "allowed_client_ips": _("Allowed client IPs / CIDRs"),
                         "read_only": _("Read-only"),
                         "writer_client_ips": _("Writer client IPs / CIDRs"),
                         "max_connections": _("Max connections"),
                         "kick_old_user": _("Kick old client")}),
            ("mqtt", {"tx_enabled": _("MQTT writes to the device")}),
            ("options", {"idle_timeout_s": _("Idle timeout (s)"), "banner": _("Connect banner"),
                         "openstr": "openstr", "closestr": "closestr",
                         "closeon": _("Close-on string"), "trace_both": _("Trace file name")})):
        out.update({f"{section}.{key}": label for key, label in labels.items()})
    return out


def _value(value: Any) -> str:
    """A setting's value in the preview."""
    if value is changesmod.MISSING or value is None or value in ("", [], {}):
        return "—"
    if isinstance(value, bool):
        return _("on") if value else _("off")
    return _shown(value if isinstance(value, str) else
                  json.dumps(value, ensure_ascii=False, sort_keys=True))


def _others(old: Union[MappingConfig, CanBusConfig], new: Union[MappingConfig, CanBusConfig],
            shown: dict[str, str], listed: list[dict], looser: set[str]) -> list[dict]:
    """The other settings an update changes, by their path (as the change history names
    them, secrets masked): those `listed` doesn't show under the label `shown` has for them."""
    labels = {c["what"] for c in listed if not c["kept"]}
    return [{"what": f.path, "before": _value(f.old), "after": _value(f.new), "kept": False,
             "security": f.path in looser}
            for f in changesmod.fields(old.to_dict(), new.to_dict())
            if f.path not in ("id", "name", "options.trace_until")
            and shown.get(f.path) not in labels]


def _looser(old: MappingConfig, new: MappingConfig) -> set[str]:
    """The fields (labels of _fields) in which `new` is more open than `old`: started,
    listening, TLS or its client certificates off, a wider bind IP or allow-list, writable
    (by more clients, over MQTT)."""
    a, b = old.network, new.network
    out = set()
    if new.enabled and not old.enabled:
        out.add(_("State"))
    if _listens(new) and not _listens(old):
        out |= {_("Type"), _("Protocol"), _("Bind IP")}
    if a.tls and not b.tls:
        out.add("TLS")
    if a.tls and a.tls_client_ca and not b.tls_client_ca:
        out.add(_("Client CA certificate file"))
    if _reach(b) > _reach(a):
        out.add(_("Bind IP"))
    if not _within(b.allowed_client_ips, a.allowed_client_ips):
        out.add(_("Allowed client IPs / CIDRs"))
    if a.read_only and not b.read_only:
        out.add(_("Read-only"))
    if not _within(b.writer_client_ips, a.writer_client_ips):
        out.add(_("Writer client IPs / CIDRs"))
    if new.mqtt.tx_enabled and not old.mqtt.tx_enabled:
        out.add(_("MQTT writes to the device"))
    return out


def _diff(old: MappingConfig, file: MappingConfig, result: MappingConfig) -> list[dict]:
    """What an update does to the mapping `old`: each field it changes ({what, before,
    after}) and, for a classic file, each one the file has otherwise that the mapping
    keeps ({what, before, file, kept: True}); then the other settings it changes, by their
    path (_others). `security`: the change opens the mapping
    up, or the file would have."""
    before, given, after = _fields(old), _fields(file), _fields(result)
    looser, would = _looser(old, result), _looser(old, file)
    out = []
    for (what, b), (_l, f), (_m, a) in zip(before, given, after, strict=True):
        if b != a:
            out.append({"what": what, "before": b, "after": a, "kept": False,
                        "security": what in looser})
        elif f != a:
            out.append({"what": what, "before": b, "file": f, "kept": True,
                        "security": what in would})
    return out + _others(old, result, _fields_shown(), out, looser)


def _kind(m: MappingConfig) -> str:
    if m.kind == "serialbridge":
        return f"{m.serial.port} ↔ {m.serial_b.port}"
    net = m.network
    where = (f"→ {host_port(net.remote_host, net.remote_port)}" if net.mode == "client"
             else f"{net.bind_shown}:{net.port}")
    return f"{m.serial.port} · {net.mode}/{net.protocol} {where}"
