"""Change history: the configuration's versions, the differences between any two of them,
and one mapping or CAN bus restored from a version (issue #192).

**Versions.** Every write of config.json keeps the file it writes in backups/
(ConfigStore: the newest BACKUPS_KEPT, pruned by age with log_max_age_days, never the
newest BACKUPS_MIN_KEPT), so each backup is a version of the defaults, named for the UTC
time it was saved. Two more stand next to them:

    "live"     what runs now (state.config): the defaults plus the live changes of the
               mappings and CAN buses (ser2netweb/live.py), which write no file
    "default"  what config.json holds (state.disk_config()); normally the newest backup
               (a reload of config.json takes a backup of what it read: reload.py)

``await versions(state, role)`` lists them, live and default first, then the backups newest
first, each with what changed against the version before it (Summary: which mappings and
CAN buses were added, removed or changed, which settings sections changed) and who made it.

**Who.** Each write of config.json notes its author next to the backup it makes
(ConfigStore.authors): {"user", "via", "ip", "what", "time"}, `via` one of VIA_WEB (a
signed-in page; "what": the request), VIA_REST (a REST API token, its audit name as
"user"), VIA_CLUSTER (another cluster node, and who acted there when it says), VIA_CLI
(the command line), VIA_SIGNAL (a reload by SIGHUP), VIA_SYSTEM (ser2netweb itself: the
start, an account that expired, a timed job) and VIA_FILE (config.json edited outside
ser2netweb, kept before a save replaced it). The web layer sets it for every request
(set_author: GuardMiddleware), a handler that knows better narrows it (acting: a sign-in's
account, a cluster node's user), and AppState.write_config hands it to the store. A backup
written before 3.6.0 has none: its ``who`` falls back to the audit records written within
WHO_BEFORE_S / WHO_AFTER_S of its time, each given to the nearest backup. The live row
lists the audit records of its live changes ("(live)" at the end of their detail) since the
newest backup. A version is compared as AppConfig.from_dict reads it now (normalized), so a
backup an older release wrote differs from a newer one only where a setting does.

**Differences.** ``await compare(state, a, b, role, mapping=..., can_bus=...)`` -> Diff:
per mapping and CAN bus (by id: added, removed or changed, with each setting that differs;
a timed capture's end is capture state, not a setting) and per settings section (the other
top-level parts of config.json, its plain values together as "general"). An added or
removed item lists the settings in which it differs from a new one's defaults. A secret
(a field whose name says it holds a password, a secret, a key, a token or a hash:
secret_field) is never shown: REDACTED when it is set, "" when not. Who sees what
(section_visible): the mappings, the CAN buses and the port pools for every role (their
settings are what a viewer token's GET of them answers, secrets masked); the other
settings sections - accounts, tokens, sign-in, the cluster, notifications, updates - only
for admins, as only they see and change them (the others get their number, ``hidden``).

**Restore.** ``await restore(state, version, kind, item_id, ip=, user=, api=)`` puts one
mapping or CAN bus back as a backup has it. It is an edit like any other: live (the next
start runs the default again unless it is saved as default), held to what an edit of it is
(MappingConfig.validate / validate_input and its TLS files, ser2netweb's own ports, a
serial port another enabled mapping uses, MQTT clashes; a CAN bus's ports and the number
of buses), applied to what runs at once (reload.apply_changes) and audited
(``mapping_restore`` / ``can_bus_restore``, the REST API's with ``api_`` in front). One
deleted since comes back as new, after its neighbour in the version. Never restored this
way: accounts, tokens and secrets - an item keeps its current passwords (one restored as
new gets none: Restored.secrets_missing names the ones to fill in), and a timed capture's
end stays as it is. A CAN bus's database files no longer stored are left out (Restored.databases_left).
Who may: operators a mapping, admins a CAN bus (as their edits).
"""
from __future__ import annotations

import asyncio
import bisect
import calendar
import contextlib
import contextvars
import copy
import dataclasses
import json
import os
import time
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, Optional

from . import clock, live
from .config import (
    REDACTED, ROLE_RANK, AppConfig, ConfigError, MappingConfig, backup_time, valid_mapping_id,
)
from .i18n import _

if TYPE_CHECKING:
    from .can.config import CanBusConfig
    from .state import AppState

LIVE, DEFAULT = "live", "default"
BACKUP = "backup"
MAPPING, CAN_BUS = live.MAPPING, live.CAN_BUS
ADDED, REMOVED, CHANGED = live.ADDED, live.REMOVED, live.CHANGED
# the top-level plain values of config.json, as one settings section
GENERAL = "general"
# the settings sections every role sees (the rest: admins only)
OPEN_SECTIONS = frozenset({"pools"})
# an audit record belongs to a backup saved this long after it, or before it (the record of
# a change is written once config.json is: its time and the backup's name differ by a
# second or two at most)
WHO_BEFORE_S = 2.0
WHO_AFTER_S = 5.0
# the most audit records a version shows (the rest: their number)
WHO_SHOWN = 5
# a mapping's or a bus's secrets: never taken from a version by restore()
MAPPING_SECRETS = (("mqtt", "password"), ("mqtt", "client_key_password"),
                   ("network", "tls_key_password"))
CAN_SECRETS = (("mqtt", "password"), ("mqtt", "client_key_password"))
# what to_dict writes that is no setting of a version
_NOT_SETTINGS = ("version", "written_by")
# AppConfig fields that are no part of config.json
_INTERNAL = frozenset({"load_notes", "ids_created", "tolerated", "unknown_keys",
                       "newer_writer"})
# names and words of a field that holds a secret (secret_field)
_SECRET_NAMES = frozenset({"key", "previous_key", "sha256", "webhook_url"})
_SECRET_WORDS = frozenset({"password", "passwd", "secret", "passphrase", "hash",
                           "credentials"})


# how a version was written (its author's "via")
VIA_WEB, VIA_REST, VIA_CLUSTER, VIA_CLI = "web", "rest", "cluster", "cli"
VIA_SIGNAL, VIA_SYSTEM, VIA_FILE = "signal", "system", "file"
# who writes config.json now: set per request by the web layer (set_author), narrowed by
# a handler that knows better (acting); without one, ser2netweb itself
_AUTHOR: contextvars.ContextVar[Optional[dict[str, Any]]] = contextvars.ContextVar(
    "ser2netweb_config_author", default=None)


def set_author(user: str = "", via: str = VIA_SYSTEM, ip: str = "",
               what: str = "") -> contextvars.Token:
    """The author of what this request (task) writes to config.json; reset_author(token)
    ends it."""
    return _AUTHOR.set({"user": user, "via": via, "ip": ip, "what": what})


def reset_author(token: contextvars.Token) -> None:
    _AUTHOR.reset(token)


def current_author() -> dict[str, Any]:
    """Who writes config.json now ({"user", "via", "ip", "what"}): ser2netweb itself unless
    the request or the handler said otherwise."""
    return dict(_AUTHOR.get() or {"user": "", "via": VIA_SYSTEM, "ip": "", "what": ""})


def act_as(user: str) -> None:
    """For the rest of this request (its handler's own context), `user` writes config.json
    (a sign-in's account, a cluster node's user), the same way as before."""
    _AUTHOR.set({**current_author(), "user": user})


@contextlib.contextmanager
def acting(user: str, via: Optional[str] = None) -> Iterator[None]:
    """Within it, `user` (and `via`, when given) writes config.json: the account of a
    sign-in, a cluster node's user, the command line."""
    author = current_author()
    author["user"] = user
    if via is not None:
        author["via"] = via
    token = _AUTHOR.set(author)
    try:
        yield
    finally:
        _AUTHOR.reset(token)


class _Missing:
    """A setting one side of a difference doesn't have."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING: Any = _Missing()


class UnknownVersion(LookupError):
    """No version has this id (a backup deleted or pruned meanwhile, a wrong name)."""


class UnreadableVersion(ValueError):
    """A backup that is no configuration this version can read."""


class NotInVersion(LookupError):
    """The version has no mapping (CAN bus) of this id."""


# ------------------------------------------------------------------ secrets, roles
def secret_field(name: str) -> bool:
    """Whether a setting named `name` (the last part of its path) holds a secret: a
    password, a secret, a key (the cluster's), a token, a hash of one, a webhook URL (which
    carries the receiver's token). A file name (tls_key, client_key) is none."""
    n = name.lower()
    return (n in _SECRET_NAMES or n.endswith("token") or "password" in n
            or any(w in _SECRET_WORDS for w in n.split("_")))


def section_visible(section: str, role: str) -> bool:
    """Whether `role` sees the differences of a settings section (see the module doc)."""
    return section in OPEN_SECTIONS or ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"]


def _masked(name: str, value: Any) -> Any:
    if value is MISSING or not secret_field(name):
        return value
    return REDACTED if value else ""


# ------------------------------------------------------------------ what a version holds
def full(cfg: AppConfig) -> dict[str, Any]:
    """`cfg` as config.json has it, with the parts to_dict leaves out at their default
    (api_tokens, pools, updates, fleet, can_buses ...) put in at it, and without what is
    no setting (version, written_by): so a part one version writes and the other leaves
    out compares as the default it is."""
    d = cfg.to_dict()
    for key in _NOT_SETTINGS:
        d.pop(key, None)
    for f in dataclasses.fields(cfg):
        if f.name in d or f.name in _INTERNAL or f.name in _NOT_SETTINGS:
            continue
        value = getattr(cfg, f.name)
        if isinstance(value, list):
            d[f.name] = []
        elif hasattr(value, "to_dict"):
            d[f.name] = value.to_dict()
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            d[f.name] = dataclasses.asdict(value)
        elif value is None or isinstance(value, (bool, int, float, str, dict)):
            d[f.name] = copy.deepcopy(value)
    return d


def normalized(doc: Any) -> dict[str, Any]:
    """A backup's JSON as this version reads it (full(AppConfig.from_dict(doc))). What
    loading makes up for a file without it (secret_key, instance_id) is left out: it is
    no difference. Raises UnreadableVersion for anything else than a configuration."""
    if not isinstance(doc, dict):
        raise UnreadableVersion(_("it is not a ser2netweb configuration"))
    try:
        cfg = AppConfig.from_dict(doc)
    except (ConfigError, ValueError, TypeError, AttributeError) as e:
        raise UnreadableVersion(str(e)) from None
    out = full(cfg)
    for key in ("secret_key", "instance_id"):
        if not doc.get(key):
            out.pop(key, None)
    return out


def _read_backup(state: AppState, name: str) -> tuple[str, Any]:
    """(text, parsed JSON) of a backup. Blocking. UnknownVersion, UnreadableVersion."""
    try:
        text = state.store.read_backup(name)
    except ConfigError:
        raise UnknownVersion(name) from None
    except FileNotFoundError:
        raise UnknownVersion(name) from None
    except (OSError, UnicodeDecodeError) as e:
        raise UnreadableVersion(str(e)) from None
    try:
        return text, json.loads(text)
    except ValueError as e:
        raise UnreadableVersion(str(e)) from None


def _load(state: AppState, name: str) -> dict[str, Any]:
    """A backup, normalized. Blocking."""
    return normalized(_read_backup(state, name)[1])


def backup_epoch(name: str) -> Optional[float]:
    """The UTC time a backup's name says (None for another name)."""
    try:
        return float(calendar.timegm(time.strptime(backup_time(name), "%Y-%m-%d %H:%M:%S")))
    except ValueError:
        return None


# ------------------------------------------------------------------ differences
@dataclasses.dataclass
class Field:
    """One setting that differs: its path ("serial.baudrate", "users[alice].role",
    "modbus_poll.points[2].fn"), its value in each version (MISSING: that one has none;
    a secret: REDACTED or "")."""
    path: str
    old: Any
    new: Any
    secret: bool = False

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path}
        if self.old is not MISSING:
            out["from"] = self.old
        if self.new is not MISSING:
            out["to"] = self.new
        if self.secret:
            out["secret"] = True
        return out


@dataclasses.dataclass
class ItemDiff:
    """A mapping or a CAN bus that differs: "added" (only the newer version has it),
    "removed" (only the older one), "changed"."""
    kind: str
    id: str
    name: str
    change: str
    fields: list[Field] = dataclasses.field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "change": self.change,
                "fields": [f.to_json() for f in self.fields]}


@dataclasses.dataclass
class SectionDiff:
    """A settings section that differs (GENERAL: the top-level plain values)."""
    section: str
    change: str
    fields: list[Field] = dataclasses.field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"section": self.section, "change": self.change,
                "fields": [f.to_json() for f in self.fields]}


@dataclasses.dataclass
class Diff:
    """What differs between two versions, as a role may see it."""
    mappings: list[ItemDiff] = dataclasses.field(default_factory=list)
    can_buses: list[ItemDiff] = dataclasses.field(default_factory=list)
    settings: list[SectionDiff] = dataclasses.field(default_factory=list)
    hidden: int = 0    # settings sections that differ too, which the role does not see

    @property
    def same(self) -> bool:
        return not (self.mappings or self.can_buses or self.settings or self.hidden)

    def to_json(self) -> dict[str, Any]:
        return {"same": self.same,
                "mappings": [m.to_json() for m in self.mappings],
                "can_buses": [b.to_json() for b in self.can_buses],
                "settings": [s.to_json() for s in self.settings],
                "settings_hidden": self.hidden}


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _list_key(*lists: list[dict]) -> Optional[str]:
    """The field the items of two lists of objects are told apart by in a difference (id,
    username, name: the first every item has, distinct within each list), None: by their
    position."""
    for key in ("id", "username", "name"):
        for items in lists:
            values = [x.get(key) for x in items]
            if not all(isinstance(v, str) and v for v in values) or \
                    len(set(values)) != len(values):
                break
        else:
            return key
    return None


def _objects(value: Any) -> Optional[list[dict]]:
    """`value` as a list of objects (MISSING and [] as an empty one), None when it is
    something else."""
    if value is MISSING:
        return []
    if isinstance(value, list) and all(isinstance(x, dict) for x in value):
        return value
    return None


def _walk(old: Any, new: Any, path: str, name: str, out: list[Field]) -> None:
    """Append to `out` every setting in which `new` differs from `old` (either can be
    MISSING), in the order of the settings. An object is compared key by key (a USB
    identity, "match", as one value, as the forms show it); a list of objects item by
    item, matched by _list_key; anything else as one value. A secret, whatever its value is
    (an object of credentials too), as one masked value."""
    if old == new:
        return
    if name and secret_field(name):
        out.append(Field(path, _masked(name, old), _masked(name, new), True))
        return
    if (isinstance(old, dict) or old is MISSING) and (isinstance(new, dict) or new is MISSING) \
            and name != "match":
        a = old if isinstance(old, dict) else {}
        b = new if isinstance(new, dict) else {}
        for key in [*a, *(k for k in b if k not in a)]:
            _walk(a.get(key, MISSING), b.get(key, MISSING), _join(path, key), key, out)
        return
    a_list, b_list = _objects(old), _objects(new)
    if a_list is not None and b_list is not None and (a_list or b_list):
        key = _list_key(a_list, b_list)
        if key is None:
            for i in range(max(len(a_list), len(b_list))):
                _walk(a_list[i] if i < len(a_list) else MISSING,
                      b_list[i] if i < len(b_list) else MISSING, f"{path}[{i}]", name, out)
            return
        a_by = {x[key]: x for x in a_list}
        b_by = {x[key]: x for x in b_list}
        for k in [*b_by, *(k for k in a_by if k not in b_by)]:
            _walk(a_by.get(k, MISSING), b_by.get(k, MISSING), f"{path}[{k}]", name, out)
        return
    out.append(Field(path, old, new))


def fields(old: Any, new: Any, path: str = "") -> list[Field]:
    """The settings in which `new` differs from `old` (_walk)."""
    out: list[Field] = []
    _walk(old, new, path, path.rpartition(".")[2], out)
    return out


_BLANK: dict[str, dict[str, Any]] = {}


def _blank(kind: str) -> dict[str, Any]:
    """A new mapping's (CAN bus's) settings, without its id."""
    if kind not in _BLANK:
        from .can.config import CanBusConfig
        d = (MappingConfig() if kind == MAPPING else CanBusConfig()).to_dict()
        d.pop("id", None)
        _BLANK[kind] = d
    return _BLANK[kind]


def _item_name(kind: str, d: dict[str, Any]) -> str:
    return str(d.get("name") or d.get("id") or "")


def _item_fields(kind: str, old: Optional[dict], new: Optional[dict]) -> list[Field]:
    """The settings of an item that differ; of one only one side has, those in which it
    differs from a new one's (shown on its side)."""
    if old is not None and new is not None:
        a, b = dict(old), dict(new)
    else:
        a, b = _blank(kind), dict(old if old is not None else new or {})
    if kind == MAPPING:   # (a timed capture's end is capture state: live.content)
        for d in (a, b):
            opts = d.get("options")
            if isinstance(opts, dict) and "trace_until" in opts:
                d["options"] = {k: v for k, v in opts.items() if k != "trace_until"}
    out = [f for f in fields(a, b) if f.path != "id"]
    if old is None:
        return [Field(f.path, MISSING, f.new, f.secret) for f in out]
    if new is None:
        return [Field(f.path, f.new, MISSING, f.secret) for f in out]
    return out


def _items(kind: str, old: list, new: list, only: Optional[str]) -> list[ItemDiff]:
    """The items of one kind that differ, in the newer version's order, then those only
    the older one has (in its order). `only`: that id alone."""
    a = {d.get("id"): d for d in old if isinstance(d, dict)}
    b = {d.get("id"): d for d in new if isinstance(d, dict)}
    out = []
    for item_id in [*b, *(i for i in a if i not in b)]:
        if only is not None and item_id != only:
            continue
        x, y = a.get(item_id), b.get(item_id)
        change = ADDED if x is None else REMOVED if y is None else CHANGED
        diffs = _item_fields(kind, x, y)
        if change == CHANGED and not diffs:
            continue
        out.append(ItemDiff(kind, str(item_id), _item_name(kind, y or x or {}), change, diffs))
    return out


def _sections(d: dict[str, Any]) -> dict[str, Any]:
    """A version's settings by section: each object or list at the top level is one, the
    plain values together are GENERAL."""
    out: dict[str, Any] = {}
    general = {}
    for key, value in d.items():
        if key in ("mappings", "can_buses") or key in _NOT_SETTINGS:
            continue
        if isinstance(value, (dict, list)):
            out[key] = value
        else:
            general[key] = value
    return {GENERAL: general, **out}


def diff(old: dict[str, Any], new: dict[str, Any], role: str = "admin", *,
         mapping: Optional[str] = None, can_bus: Optional[str] = None) -> Diff:
    """What differs from version `old` to `new` (dicts as full() / normalized() give
    them), as `role` may see it. `mapping` / `can_bus`: that item alone (no settings)."""
    one = mapping is not None or can_bus is not None
    out = Diff()
    if not one or mapping is not None:
        out.mappings = _items(MAPPING, old.get("mappings") or [], new.get("mappings") or [],
                              mapping)
    if not one or can_bus is not None:
        out.can_buses = _items(CAN_BUS, old.get("can_buses") or [],
                               new.get("can_buses") or [], can_bus)
    if one:
        return out
    a, b = _sections(old), _sections(new)
    for section in [*b, *(s for s in a if s not in b)]:
        x, y = a.get(section, MISSING), b.get(section, MISSING)
        if x == y:
            continue
        if not section_visible(section, role):
            out.hidden += 1
            continue
        change = ADDED if x is MISSING else REMOVED if y is MISSING else CHANGED
        found = fields(x, y, "" if section == GENERAL else section)
        if found:
            out.settings.append(SectionDiff(section, change, found))
    return out


# ------------------------------------------------------------------ the versions
@dataclasses.dataclass
class Summary:
    """What changed from one version to the next: (id, name, change) of the mappings and
    the CAN buses, the settings sections."""
    mappings: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    can_buses: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    settings: list[str] = dataclasses.field(default_factory=list)

    @classmethod
    def of(cls, d: Diff) -> Summary:
        return cls([(m.id, m.name, m.change) for m in d.mappings],
                   [(b.id, b.name, b.change) for b in d.can_buses],
                   [s.section for s in d.settings])

    def names(self, kind: str, item_id: str) -> bool:
        """Whether it names that mapping (CAN bus)."""
        return any(i == item_id for i, _n, _c in
                   (self.mappings if kind == MAPPING else self.can_buses))

    def to_json(self, role: str) -> dict[str, Any]:
        shown = [s for s in self.settings if section_visible(s, role)]
        return {"mappings": [{"id": i, "name": n, "change": c} for i, n, c in self.mappings],
                "can_buses": [{"id": i, "name": n, "change": c}
                              for i, n, c in self.can_buses],
                "settings": shown, "settings_hidden": len(self.settings) - len(shown)}


@dataclasses.dataclass
class Version:
    """One version in the list (versions())."""
    id: str                       # LIVE, DEFAULT or a backup's file name
    kind: str                     # LIVE, DEFAULT or BACKUP
    time: Optional[float] = None  # a backup's: when it was saved (UTC epoch)
    written_by: Optional[str] = None
    current: bool = False         # a backup that is what config.json holds now
    readable: bool = True
    # against the version before it (None: there is none, or one of them can't be read)
    changes: Optional[Summary] = None
    # the audit records of the change that made it ({"time", "ip", "action", "detail",
    # "user"}), newest first, at most WHO_SHOWN; `more`: how many more there are
    who: list[dict[str, str]] = dataclasses.field(default_factory=list)
    more: int = 0
    previous: Optional[str] = None   # the id of the version before it
    # who wrote it, noted then (ConfigStore.authors); None: a backup from before 3.6.0 (its
    # `who` are the audit records near its time)
    author: Optional[dict[str, Any]] = None

    def time_text(self) -> str:
        return clock.utc_text(self.time) if self.time is not None else ""

    def to_json(self, role: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id, "kind": self.kind,
            "time": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.time))
                     if self.time is not None else None),
            "written_by": self.written_by, "current": self.current,
            "readable": self.readable, "previous": self.previous,
            "changes": self.changes.to_json(role) if self.changes is not None else None}
        if ROLE_RANK.get(role, 0) >= ROLE_RANK["operator"]:
            out["author"] = author_view(self.author, role) if self.author else None
            out["who"] = [who_view(r, role) for r in self.who]
            out["who_more"] = self.more
        return out


def who_view(record: dict[str, str], role: str) -> dict[str, str]:
    """An audit record of a version as `role` sees it: an operator the time, the user and
    the action; an admin, who reads the audit log, also the detail and the address."""
    keys = (("time", "user", "action", "detail", "ip")
            if ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"] else ("time", "user", "action"))
    return {k: record.get(k, "") for k in keys}


def author_view(author: dict[str, Any], role: str) -> dict[str, Any]:
    """A version's author as `role` sees it: an operator who, how and when; an admin also
    from where and the request."""
    when = author.get("time")
    out: dict[str, Any] = {
        "user": str(author.get("user") or ""), "via": str(author.get("via") or ""),
        "time": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
                 if isinstance(when, (int, float)) and when > 0 else None)}
    if ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"]:
        out["ip"] = str(author.get("ip") or "")
        out["what"] = str(author.get("what") or "")
    return out


_SUMMARIES: dict[str, dict[tuple, Optional[Summary]]] = {}


def _stamp(path: str) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


def _summaries(state: AppState, names: list[str]) -> list[Optional[Summary]]:
    """What changed into each backup (newest first) from the one before it; None for the
    oldest, and where one of the two can't be read. Kept by the two files' names, sizes and
    modification times (a backup is written once: remove_account gives the ones it rewrites
    a new modification time), so a listing parses only the backups new since the last one,
    at most two at a time. Blocking."""
    store = state.store
    known = _SUMMARIES.get(store.backup_dir, {})
    kept: dict[tuple, Optional[Summary]] = {}
    keys = [(n, _stamp(os.path.join(store.backup_dir, n))) for n in names]
    docs: dict[int, Optional[dict]] = {}

    def doc(i: int) -> Optional[dict]:
        if i not in docs:
            try:
                docs[i] = _load(state, names[i])
            except (UnknownVersion, UnreadableVersion):
                docs[i] = None
        return docs[i]

    out: list[Optional[Summary]] = []
    for i in range(len(names)):
        if i + 1 >= len(names):
            out.append(None)
            break
        pair = (keys[i], keys[i + 1])
        if pair in known:
            summary = known[pair]
        else:
            older, newer = doc(i + 1), doc(i)
            summary = Summary.of(diff(older, newer)) if older is not None and \
                newer is not None else None
        kept[pair] = summary
        out.append(summary)
        docs.pop(i, None)   # (the next pair takes i + 1 and i + 2)
    _SUMMARIES[store.backup_dir] = kept
    return out


def _local_dates(times: list[float]) -> set[str]:
    """The local dates ("YYYY-MM-DD") an audit record near these times can carry (a day
    either side: the zone the records were written in may not be this one)."""
    out = set()
    for t in times:
        for day in (-86400, 0, 86400):
            out.add(time.strftime("%Y-%m-%d", time.localtime(t + day)))
            out.add(time.strftime("%Y-%m-%d", time.gmtime(t + day)))
    return out


def _audit_lines(path: str) -> Iterator[str]:
    """The records of one audit file, oldest first (only a line feed ends one, as
    AppState.read_audit reads them)."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return
    yield from text.split("\n")


def audit_files(audit_path: str) -> list[str]:
    """audit.log and its older files, newest first (state.write_audit_record)."""
    from .state import AUDIT_FILES_KEPT
    return [audit_path] + [f"{audit_path}.{i}" for i in range(1, AUDIT_FILES_KEPT + 1)]


def _record(parts: list[str]) -> dict[str, str]:
    parts = parts + [""] * (5 - len(parts))
    return {"time": parts[0], "ip": parts[1], "action": parts[2], "detail": parts[3],
            "user": parts[4]}


def match_audit(audit_path: str, times: list[float],
                live_since: Optional[float] = None) -> tuple[list[list[dict]], list[dict]]:
    """The audit records near each of `times` (backups' times, newest first): each record
    written within WHO_BEFORE_S before to WHO_AFTER_S after one of them goes to the nearest
    (the newer of two as near: of a backup kept before a change and the one the change
    saved, in the same second, the change's), newest first. And with `live_since`, the
    records of live changes ("(live)" at the end of the detail) written after it, newest
    first. Reads the audit files newest first, as far back as the oldest time asks for.
    Blocking."""
    # (time, file: 0 the newest, line, record): newest first is by time, then file, then line
    found: list[list[tuple[float, int, int, dict]]] = [[] for _t in times]
    lives: list[tuple[float, int, int, dict]] = []
    order = sorted(range(len(times)), key=lambda i: times[i])
    sorted_times = [times[i] for i in order]
    oldest = min(([sorted_times[0] - WHO_BEFORE_S] if sorted_times else [])
                 + ([live_since] if live_since is not None else []), default=None)
    # (a cheap look at a record's date first: parsing the time of each one is not)
    dates = _local_dates(times)
    for n, path in enumerate(audit_files(audit_path)):
        first: Optional[float] = None
        for i, line in enumerate(_audit_lines(path)):
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            near = line[:10] in dates
            is_live = live_since is not None and len(parts) > 3 and \
                parts[3].endswith("(live)")
            if not (near or is_live or first is None):
                continue
            ts = clock.parse_stamp(line)
            if ts is None:
                continue
            if first is None:
                first = ts
            # (a record's time is the second it falls in)
            if is_live and live_since is not None and ts > live_since - 1:
                lives.append((ts, n, i, _record(parts)))
            if not near:
                continue
            best: Optional[tuple[float, int]] = None
            j = bisect.bisect_left(sorted_times, ts - WHO_AFTER_S)
            while j < len(sorted_times) and sorted_times[j] <= ts + WHO_BEFORE_S:
                # (newest first in `times`: the lower index is the newer backup)
                rank = (abs(ts - sorted_times[j]), order[j])
                if best is None or rank < best:
                    best = rank
                j += 1
            if best is not None:
                found[best[1]].append((ts, n, i, _record(parts)))
        if first is not None and (oldest is None or first < oldest):
            break   # (the older files hold only older records)
    def newest_first(records: list[tuple[float, int, int, dict]]) -> list[dict]:
        return [x[3] for x in sorted(records, key=lambda x: (-x[0], x[1], -x[2]))]
    return [newest_first(r) for r in found], newest_first(lives)


async def versions(state: AppState, role: str = "admin") -> list[Version]:
    """Live, default, then every backup newest first (see the module doc)."""
    infos = await asyncio.to_thread(state.store.backups)
    authors = await asyncio.to_thread(state.store.authors)
    names = [b["name"] for b in infos]
    summaries = await asyncio.to_thread(_summaries, state, names)
    disk = full(state.disk_config())
    out = [Version(LIVE, LIVE, time.time(), previous=DEFAULT),
           Version(DEFAULT, DEFAULT, previous=names[0] if names else None)]
    changes = live.live_changes(state)
    out[0].changes = Summary(
        [(i, changes.mapping_names[i], c) for i, c in changes.mappings.items()],
        [(i, changes.can_bus_names[i], c) for i, c in changes.can_buses.items()])
    if names:
        try:
            out[1].changes = await asyncio.to_thread(
                lambda: Summary.of(diff(_load(state, names[0]), disk)))
        except (UnknownVersion, UnreadableVersion):
            pass
        out[1].current = bool(infos[0].get("current"))
    times: list[float] = []
    for i, info in enumerate(infos):
        when = backup_epoch(info["name"])
        if info.get("file_time"):   # (named after a newer one: the clock was behind)
            when = float(calendar.timegm(time.strptime(info["file_time"],
                                                       "%Y-%m-%d %H:%M:%S")))
        v = Version(info["name"], BACKUP, when, info.get("written_by"),
                    bool(info.get("current")), info.get("mappings") is not None,
                    summaries[i] if i < len(summaries) else None,
                    previous=names[i + 1] if i + 1 < len(names) else None,
                    author=authors.get(info["name"]))
        out.append(v)
        times.append(when if when is not None else 0.0)
    if ROLE_RANK.get(role, 0) >= ROLE_RANK["operator"]:
        # the live changes' records: since this process started (a restart dropped the
        # ones before) and since the newest backup (what was saved as default before it is
        # no live change any more)
        since = max([state.started_at, *times[:1]])
        found, lives = await asyncio.to_thread(match_audit, state.audit_path, times, since)
        # (every backup takes part, so a record goes to its nearest; shown only for one
        # without its author noted)
        for v, records in zip(out[2:], found, strict=True):
            if v.author is None:
                v.who, v.more = records[:WHO_SHOWN], max(0, len(records) - WHO_SHOWN)
        if changes:
            out[0].who, out[0].more = lives[:WHO_SHOWN], max(0, len(lives) - WHO_SHOWN)
    return out


def touches(v: Version, kind: str, item_id: str) -> bool:
    """Whether version `v` changed that mapping (CAN bus), as the list filtered for one
    shows it: live and default always, a backup whose change names it, and the oldest
    one (nothing before it to tell)."""
    if v.kind != BACKUP or v.previous is None:
        return True
    return v.changes is None or v.changes.names(kind, item_id)


async def load(state: AppState, version: str) -> dict[str, Any]:
    """A version's settings (full / normalized). UnknownVersion, UnreadableVersion."""
    if version == LIVE:
        return full(state.config)
    if version == DEFAULT:
        return full(state.disk_config())
    if not isinstance(version, str) or backup_epoch(version) is None:
        raise UnknownVersion(str(version))
    return await asyncio.to_thread(_load, state, version)


async def compare(state: AppState, old: str, new: str, role: str = "admin", *,
                  mapping: Optional[str] = None, can_bus: Optional[str] = None) -> Diff:
    """What differs from version `old` to version `new` (ids as versions() gives them), as
    `role` sees it. UnknownVersion, UnreadableVersion."""
    a = await load(state, old)
    b = await load(state, new)
    return await asyncio.to_thread(diff, a, b, role, mapping=mapping, can_bus=can_bus)


def label(version: str) -> str:
    """A backup's name for the user: its UTC time."""
    return _("{0} UTC").format(backup_time(version))


# ------------------------------------------------------------------ restore
@dataclasses.dataclass
class Restored:
    """What restore() did."""
    kind: str
    id: str
    name: str
    version: str
    as_new: bool = False         # it did not exist live: it came back as a new one
    changed: bool = True         # False: live already had it as the version has it
    secrets_missing: list[str] = dataclasses.field(default_factory=list)
    databases_left: list[str] = dataclasses.field(default_factory=list)
    failed: list[str] = dataclasses.field(default_factory=list)   # "name: why not running"

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "id": self.id, "name": self.name,
                "version": self.version, "as_new": self.as_new, "changed": self.changed,
                "secrets_missing": self.secrets_missing, "databases_left": self.databases_left}


def _secrets(kind: str) -> tuple[tuple[str, str], ...]:
    return MAPPING_SECRETS if kind == MAPPING else CAN_SECRETS


def _keep_secrets(kind: str, item: Any, current: Any) -> None:
    """Give `item` (a version's) the secrets of `current` (the live one; None: none at
    all)."""
    for section, key in _secrets(kind):
        now = getattr(getattr(current, section), key) if current is not None else ""
        setattr(getattr(item, section), key, now)


def _secrets_missing(kind: str, version: Any, item: Any) -> list[str]:
    """The paths of the secrets `version` has set that `item` (restored from it) has not:
    empty now (the current one had none, or there was none), to be filled in."""
    return [f"{section}.{key}" for section, key in _secrets(kind)
            if getattr(getattr(version, section), key)
            and not getattr(getattr(item, section), key)]


def _stored_databases(state: AppState, bus: CanBusConfig) -> list[str]:
    """The database files `bus` attaches that are no longer stored (<data>/can/<id>/db).
    Blocking."""
    try:
        folder = os.path.join(state.can.data_path(bus.id), "db")
    except ValueError:
        return list(bus.signals.databases)
    return [n for n in bus.signals.databases if not os.path.isfile(os.path.join(folder, n))]


async def restore(state: AppState, version: str, kind: str, item_id: str, *,
                  ip: str = "local", user: str = "", api: bool = False) -> Restored:
    """Put mapping (kind MAPPING) or CAN bus (CAN_BUS) `item_id` back as backup `version`
    has it, live (see the module doc). Raises UnknownVersion, UnreadableVersion,
    NotInVersion, ConfigError (refused as an edit would be; nothing changed)."""
    from . import reload  # (it imports what imports this module)
    if kind not in (MAPPING, CAN_BUS):
        raise ValueError(kind)
    if backup_epoch(version) is None:
        raise UnknownVersion(str(version))
    if not valid_mapping_id(item_id):
        raise NotInVersion(str(item_id))
    _text, doc = await asyncio.to_thread(_read_backup, state, version)
    if not isinstance(doc, dict):
        raise UnreadableVersion(_("it is not a ser2netweb configuration"))
    try:
        cfg = AppConfig.from_dict(doc)
    except (ConfigError, ValueError, TypeError, AttributeError) as e:
        raise UnreadableVersion(str(e)) from None
    source: list = cfg.mappings if kind == MAPPING else cfg.can_buses
    found = next((x for x in source if x.id == item_id), None)
    if found is None:
        raise NotInVersion(item_id)
    item = copy.deepcopy(found)
    name = (item.name or item.id) if kind == MAPPING else item.label()
    out = Restored(kind, item_id, name, version)

    def current() -> Any:
        return (state.config.get_mapping(item_id) if kind == MAPPING
                else state.config.get_can_bus(item_id))

    # checked as an edit's settings are, before the configuration is (its TLS files with
    # the passwords it gets)
    _keep_secrets(kind, item, current())
    try:
        if kind == MAPPING:
            item.validate()
            item.validate_input()
            await asyncio.to_thread(item.check_tls_files)
            await asyncio.to_thread(item.check_mqtt_tls_files)
        else:
            item.validate_input()
            out.databases_left = await asyncio.to_thread(_stored_databases, state, item)
            if out.databases_left:
                item.signals.databases = [n for n in item.signals.databases
                                          if n not in out.databases_left]
    except ConfigError:
        raise
    except (ValueError, TypeError, AttributeError, OverflowError) as e:
        raise ConfigError(str(e)) from None
    before = None
    async with state.edit_config():
        existing = current()
        _keep_secrets(kind, item, existing)   # (as they are now)
        if kind == MAPPING:   # (a timed capture's end is capture state, not a setting)
            item.options.trace_until = existing.options.trace_until if existing else 0.0
        if existing is not None and existing.to_dict() == item.to_dict():
            out.changed = False
        else:
            before = reload.capture(state.config)
            live_list: list = (state.config.mappings if kind == MAPPING
                               else state.config.can_buses)
            if kind == CAN_BUS and (problem := state.config.can_bus_problem(item)):
                raise ConfigError(problem)
            if existing is not None:
                live_list[live_list.index(existing)] = item
            else:
                out.as_new = True
                live_list.insert(live._position(source, live_list, item_id), item)
            if kind == MAPPING and (problem := live._edit_problem(state.config, item)):
                raise ConfigError(problem)
    out.secrets_missing = _secrets_missing(kind, found, item)
    if before is None:
        return out
    # what runs follows, as a revert's (only this one changed: the others stay as they are)
    applied = await reload.apply_changes(state, before)
    mine = f"{name}: " if kind == MAPPING else f"CAN bus {name}: "
    out.failed = [f for f in applied.failed if f.startswith(mine)]
    what = "mapping" if kind == MAPPING else "CAN bus"
    when = backup_time(version)
    state.log(f"change history: {what} '{name}' restored from the version of {when} UTC"
              + (" as a new one" if out.as_new else "") + " (live)"
              + (f" (by {user})" if user else ""))
    state.audit(ip, f"{'api_' if api else ''}{kind}_restore",
                f"{name} from {when} UTC" + (" as new" if out.as_new else "") + " (live)",
                user=user)
    return out


def item_present(d: dict[str, Any], kind: str, item_id: str) -> bool:
    """Whether a version's settings (full / normalized) have that mapping (CAN bus)."""
    items = d.get("mappings" if kind == MAPPING else "can_buses") or []
    return any(isinstance(x, dict) and x.get("id") == item_id for x in items)

