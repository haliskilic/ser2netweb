"""Change history: the configuration's versions, the differences between any two of them,
and one mapping or CAN bus restored from a version (issue #192).

**Versions.** Every write of config.json keeps the file it writes in backups/
(ConfigStore: the newest BACKUPS_KEPT, pruned by age with log_max_age_days, never the
newest BACKUPS_MIN_KEPT; besides them those an admin keeps: kept.py, Version.kept), so each
backup is a version of the defaults, named for the UTC time it was saved. Two more stand
next to them:

    "live"     what runs now (state.config): the defaults plus the live changes of the
               mappings and CAN buses (ser2netweb/live.py), which write no file
    "default"  what config.json holds (state.disk_config()); normally the newest backup
               (a reload of config.json takes a backup of what it read: reload.py)

``await versions(state, role)`` lists them, live and default first, then the backups newest
first, each with what changed against the version before it (Summary: which mappings and
CAN buses were added, removed or changed, which settings sections changed) and who made it.
Everything is read off the event loop. What changed into each backup is worked out once per
pair of files (kept by name, size and mtime), by one task per backups folder that concurrent
listings share (single flight); a listing waits for it at most SUMMARY_WAIT_S and shows the
rest as pending (Version.pending); each is read as a configuration, as compare() reads
it, so the list and a difference agree; the pass runs in a short-lived process of its own
(worker_main), so its parsing shares neither the GIL nor the cyclic GC with the event loop. A listing reads the backups' first bytes only
(version_infos), not each whole file; a backup that can't be read is shown so, it never
fails the list.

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
newest backup. Only records of configuration changes count (_NOT_CHANGES: no sign-in, read,
download, export or refusal). A version is compared as AppConfig.from_dict reads it now
(normalized), so a backup an older release wrote differs from a newer one only where a
setting does; a mapping or CAN bus without an id gets the id every reading of that file
derived from itself (config.fill_missing_ids: the start and a reload too), and this node's identity
and session key are never a difference.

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
A mapping's bootloader (its board and default environment: bootenv/versions.py, 3.9.0)
is part of the mapping ("bootloader.type", "bootloader.options.prompt",
"bootloader.credentials" as one masked value, "bootloader.default.profile", ...; one added
or removed: what differs from none); the settings section "bootenv" keeps the profiles
and the reset queue. Operators and admins see it (as its settings); a viewer nothing of it:
not its fields, and not a mapping as changed when only its bootloader changed
(Summary.bootloader_only). A version written before 3.8.0 is read with the boards its
upgrade made (read_config: config.migrate_boards; which mappings had used their
bootloader: what its upgrade's start-up save says, and the traces from before the first
version of 3.8.0 or later: upgrade_links), so they are no difference.

**Restore.** ``await restore(state, version, kind, item_id, ip=, user=, api=)`` puts one
mapping or CAN bus back as a backup has it. It is an edit like any other: live (the next
start runs the default again unless it is saved as default), held to what an edit of it is
(MappingConfig.validate / validate_input and its TLS files, ser2netweb's own ports, a
serial port another enabled mapping uses, MQTT clashes; a CAN bus's ports and the number
of buses), applied to what runs at once (reload.apply_changes) and audited
(``mapping_restore`` / ``can_bus_restore``, the REST API's with ``api_`` in front). One
deleted since comes back as new, after its neighbour in the version. Never restored this
way: accounts, tokens and secrets - an item keeps the current item's secrets (live, else
the default's) where the version uses the same endpoint (secret_plan; else they stay empty,
and Restored.secrets_missing names them and why); whether it runs and a timed capture's
end stay as they are live. A CAN bus's database files no longer stored are left out (Restored.databases_left).
Who may: operators a mapping, admins a CAN bus (as their edits). An admin's restore of a
mapping puts its bootloader back too (bootversions.plan: written to config.json at once in
the same edit, never its secrets; Restored.bootloader); an operator's leaves it, and says so.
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
import re
import subprocess
import sys
import tempfile
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, Optional

from . import clock, kept, live, workerproc
from .bootenv import board as boardmod
from .bootenv import versions as bootversions
from .config import (
    AUTHORS_FILE, REDACTED, ROLE_RANK, AppConfig, ConfigError, MappingConfig, backup_time,
    epoch_or_none, fill_missing_ids, migrate_boards, valid_mapping_id,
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
# the bootloader's section: its profiles and reset queue (the mappings' boards and default
# environments are the mappings': bootenv/versions.py)
BOOTENV = "bootenv"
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
# what to_dict writes that is no setting of a version: the file's format and writer, this
# node's identity and the key that signs its sessions (a version without them gets them made
# up at load: no difference)
_NOT_SETTINGS = ("version", "written_by", "secret_key", "instance_id")
# AppConfig fields that are no part of config.json
_INTERNAL = frozenset({"load_notes", "ids_created", "tolerated", "unknown_keys",
                       "newer_writer", "bootenv_migrated"})
# names and words of a field that holds a secret (secret_field); a name ending in "_key"
# holds one too, but for these, which name a file (tests/config/test_change_history.py fails on
# a field that looks like a secret and is in neither list)
_SECRET_NAMES = frozenset({"key", "previous_key", "sha256", "webhook_url"})
_SECRET_WORDS = frozenset({"password", "passwd", "secret", "passphrase", "hash",
                           "credentials"})
KEY_FILES = frozenset({"tls_key", "client_key"})
# how long a listing waits for the summaries it doesn't have yet (the rest come in the
# background: Version.pending)
SUMMARY_WAIT_S = 1.0
# the versions read for a comparison that are kept parsed (each can be megabytes)
PARSED_KEPT = 3
# the summaries' pass runs in a process of its own (worker_main): started with this argument
# by a frozen build (cli.main hands it over), else with the Python that runs this one
WORKER_ARG = "--change-history-worker"
# for tests: the pass waits this long after each version (a pass that takes its time)
PASS_DELAY_S = 0.0
# audit records that are no change of the configuration (the fallback `who` of a version
# leaves them out): sign-ins, reads, downloads, exports, refusals
_NOT_CHANGES = re.compile(r"^(login|logout|oidc_login|audit_|view|console)|_failed$|"
                          r"_refused$|_download$|_export$|_view$|^update_check$|^can_pcap$|"
                          r"^fleet_scan$|^(api_)?config_version_(keep|release)$")
# a secret of a mapping or a CAN bus belongs to its endpoint: kept by restore() only when
# the version's endpoint is the current item's (section, fields)
SECRET_ENDPOINTS = {
    ("mqtt", "password"): ("mqtt", ("host", "port", "username", "tls", "tls_check_hostname",
                                    "ca_file")),
    ("mqtt", "client_key_password"): ("mqtt", ("client_key", "client_cert")),
    ("network", "tls_key_password"): ("network", ("tls_key",)),
}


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


# what a read of one backup file by the summaries' pass found (_read_file)
_OK, _BAD, _AGAIN = "ok", "unreadable", "again"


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
    carries the receiver's token), any other "*_key". A file name (KEY_FILES: tls_key,
    client_key) is none."""
    n = name.lower()
    return (n in _SECRET_NAMES or n.endswith("token") or "password" in n
            or (n.endswith("_key") and n not in KEY_FILES)
            or any(w in _SECRET_WORDS for w in n.split("_")))


def by_name(path: str, name: str) -> bool:
    """Whether the setting at `path` holds a secret, as its name says (secret_field)."""
    return secret_field(name)


# the autoboot stop key of a board ("space", "enter", ...) and of a profile: no secret
_STOP_KEY = ".options.autoboot.key"


def bootloader_secret(path: str, name: str) -> bool:
    """Whether a setting of a bootloader (a mapping's board and default environment, the
    profiles) holds a secret: secret_field's, but the autoboot stop key
    ("bootloader.options.autoboot.key", a profile's "bootenv.profiles.<name>.options.
    autoboot.key") is none; any other setting named "key" (a variable, a value) is one."""
    if name == "key" and path.endswith(_STOP_KEY) and \
            path.startswith((bootversions.PATH + ".", BOOTENV + ".profiles.")):
        return False
    return secret_field(name)


def section_visible(section: str, role: str) -> bool:
    """Whether `role` sees the differences of a settings section (see the module doc)."""
    return section in OPEN_SECTIONS or ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"]


def bootloader_visible(role: str) -> bool:
    """Whether `role` sees a mapping's bootloader in the differences (operators and
    admins, as its settings: viewers see nothing of it)."""
    return ROLE_RANK.get(role, 0) >= ROLE_RANK["operator"]


def _is_set(value: Any) -> bool:
    """A secret's value is set: text, or an object (credentials) with any of its own."""
    if isinstance(value, dict):
        return any(_is_set(v) for v in value.values())
    if isinstance(value, list):
        return any(_is_set(v) for v in value)
    return bool(value)


def _hidden(value: Any) -> Any:
    """A secret's value as a difference shows it: REDACTED when set, "" when not."""
    if value is MISSING:
        return value
    return REDACTED if _is_set(value) else ""


def _masked(name: str, value: Any) -> Any:
    if value is MISSING or not secret_field(name):
        return value
    return _hidden(value)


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


# ------------------------------------------------------------------ versions before 3.8.0
# A version written before 3.8.0 is read with the boards its upgrade gave it
# (config.migrate_boards): a mapping with a default environment, its profile's; one
# without, U-Boot with the built-in settings where its bootloader had been used, else none.
# Which had been used (upgrade_links, _used_by_upgrade): with F the first backup after the
# version written by 3.8.0 or later - its upgrade's start-up save when the upgrade saved,
# else the first change after it -, those F gives the built-in U-Boot board when F is the
# start-up save (its authors note: ser2netweb itself, "start-up"; traces in the data folder
# don't last, it does), and those whose bootloader left a trace dated before F
# (board.used_before: a later use needs a board, and so the upgrade's save or an admin's
# change, which is F or before it). Without any F (none written yet), what the bootloader
# left in the data folder, as 3.8.0 reads it (board.used_on_disk). A kept version (kept.py)
# outlives its F (pruning takes the oldest first, a kept one never): what F said is noted
# with its mark when it is kept (kept.json's "upgrade_used": upgrade_used_now), and read
# from there whenever it is (_kept_used), so it reads the same after F is pruned.

class _NotNow(Exception):
    """A file that reading a version needs (a backup after it, authors.json) can't be
    read now (in use, a permission): tried again next time, nothing of it kept. Its
    argument: the file's name."""


# what was read of a backup file, by (what, path, size and mtime): its written_by, the
# mappings it gives the built-in U-Boot board; never what failed to read
_FACTS: OrderedDict[tuple, Any] = OrderedDict()
_FACTS_LOCK = threading.Lock()
FACTS_KEPT = 512
_HEAD = 4096
# the note of the start-up save in authors.json (runtime.prepare_config)
_START_UP = {"via": VIA_SYSTEM, "what": "start-up"}


def _fact(what: str, path: str, work: Callable[[str], Any]) -> Any:
    """work(path), kept by the file's size and modification time (a backup is written
    once). Raises _NotNow when the file can't be read now (nothing kept)."""
    stamp = _stamp(path)
    if stamp is None:
        raise _NotNow(os.path.basename(path))
    key = (what, path, stamp)
    with _FACTS_LOCK:
        if key in _FACTS:
            _FACTS.move_to_end(key)
            return _FACTS[key]
    try:
        value = work(path)
    except (OSError, MemoryError):
        raise _NotNow(os.path.basename(path)) from None
    with _FACTS_LOCK:
        _FACTS[key] = value
        while len(_FACTS) > FACTS_KEPT:
            _FACTS.popitem(last=False)
    return value


def _read_writer(path: str) -> Optional[str]:
    """The release that wrote a backup (its written_by; None: it names none): from its
    first bytes, where to_dict puts it; else from the whole file (one edited by hand)."""
    with open(path, "rb") as fh:
        head = fh.read(_HEAD)
        m = _WRITTEN_BY.search(head)
        if m:
            return m.group(1).decode("utf-8", "replace")
        data = head + fh.read()
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        return None
    writer = doc.get("written_by") if isinstance(doc, dict) else None
    return writer if isinstance(writer, str) else None


def _read_uboot(path: str) -> Optional[frozenset[str]]:
    """The mappings a backup gives U-Boot with the built-in settings (what an upgrade gives
    a mapping whose bootloader had been used: board.migrate), each board read as a load
    reads it (an option its writer didn't have: the built-in one); None: it is no
    configuration."""
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(doc, dict):
        return None
    section = doc.get("bootenv")
    boards = section.get("boards") if isinstance(section, dict) else None
    built_in = boardmod.default_board("uboot")

    def loaded(raw: Any) -> Any:
        return boardmod.parse_board(raw, raw) if isinstance(raw, dict) \
            and not boardmod.problem(raw) else raw
    return frozenset(mid for mid, raw in (boards if isinstance(boards, dict) else {}).items()
                     if isinstance(mid, str) and loaded(raw) == built_in)


def _read_authors(path: str) -> dict[str, Any]:
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        doc = json.loads(data)
    except (ValueError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _start_up_save(folder: str, name: str) -> bool:
    """Whether backup `name` is a start-up save (its note in authors.json: ser2netweb
    itself, "start-up"). Raises _NotNow."""
    path = os.path.join(folder, AUTHORS_FILE)
    if not os.path.exists(path):
        return False
    note = _fact("authors", path, _read_authors).get(name)
    return isinstance(note, dict) and all(note.get(k) == v for k, v in _START_UP.items())


def upgrade_links(folder: str, names: list[str]) -> dict[str, Any]:
    """For each backup in `folder` written before 3.8.0 (`names`: newest first): its F,
    the first one after it written by 3.8.0 or later (after a downgrade and another
    upgrade: that one's), {"name", "start": it is the upgrade's start-up save}; None when
    there is none; {"unread": a file's name} when that can't be told now (a backup after
    it, or authors.json, can't be read now: it may be its F). Blocking."""
    out: dict[str, Any] = {}
    nearest: Any = None
    for name in names:
        try:
            writer = _fact("writer", os.path.join(folder, name), _read_writer)
        except _NotNow:   # (it may be the F of the older ones: can't be told now)
            nearest = {"unread": name}
            continue
        if isinstance(writer, str) and not boardmod.due(writer):
            try:
                nearest = {"name": name, "start": _start_up_save(folder, name)}
            except _NotNow as e:
                nearest = {"unread": str(e)}
        else:
            out[name] = nearest
    return out


def _used_by_upgrade(folder: str, link: Any,
                     traces: Optional[dict[float, set[str]]] = None
                     ) -> Optional[frozenset[str]]:
    """The mappings whose bootloader had been used when the version of `link`
    (upgrade_links') was upgraded: those its start-up save gives the built-in U-Boot board,
    and those with a trace from before its F; None: there is no F (the data folder tells,
    as 3.8.0 reads it). `traces`: what was found before each time, kept by the caller (a
    pass). Raises _NotNow."""
    if not isinstance(link, dict):
        return None
    if "unread" in link:
        raise _NotNow(str(link["unread"]))
    name = str(link["name"])
    when = backup_epoch(name)
    if traces is not None and when in traces:
        used = set(traces[when])
    else:   # (the backups' folder is in the data folder: ConfigStore.backup_dir)
        used = boardmod.used_before(os.path.dirname(os.path.abspath(folder)), when)
        if traces is not None and when is not None:
            traces[when] = set(used)
    if link.get("start"):
        used |= _fact("uboot", os.path.join(folder, name), _read_uboot) or set()
    return frozenset(used)


def _not_now(e: _NotNow) -> UnreadableVersion:
    return UnreadableVersion(_("{0} can’t be read now, and it may tell how the upgrade to "
                               "3.8 set up the bootloaders of this version: try again")
                             .format(e))


def read_config(doc: dict[str, Any], data_dir: str = "",
                used: Optional[frozenset[str]] = None) -> AppConfig:
    """A version's configuration as this release reads it (AppConfig.from_dict), its
    mappings' boards too: one written before 3.8.0 gets those config.migrate_boards gives
    it, as its upgrade did (`used`: the mappings whose bootloader had been used, as the
    upgrade's own save says: _used_by_upgrade; None: by what the bootloader left in
    `data_dir`), so they are no difference. Reads only: no audit, nothing written. Raises
    what from_dict raises."""
    cfg = AppConfig.from_dict(doc)
    migrate_boards(cfg, doc.get("written_by"), data_dir,
                   used=set(used) if used is not None else None)
    return cfg


def normalized(doc: Any, text: Optional[str] = None, data_dir: str = "",
               used: Optional[frozenset[str]] = None) -> dict[str, Any]:
    """A backup's JSON (`doc`, read from `text`) as this version reads it
    (full(read_config(doc))). A mapping or CAN bus without an id gets the one every
    reading of it gives it (config.fill_missing_ids: derived from itself, as the start and a
    reload do); the boards of one written before 3.8.0 are what its upgrade made
    (read_config: `used`, else `data_dir`). Raises UnreadableVersion for anything else than
    a configuration."""
    if not isinstance(doc, dict):
        raise UnreadableVersion(_("it is not a ser2netweb configuration"))
    fill_missing_ids(doc)
    try:
        cfg = read_config(doc, data_dir, used)
        return full(cfg)
    except (ConfigError, ValueError, TypeError, AttributeError, RecursionError) as e:
        raise UnreadableVersion(str(e) or type(e).__name__) from None


def _kept_used(store: Any) -> dict[str, frozenset[str]]:
    """What the upgrade said of each kept version written before 3.8.0, noted with its mark
    (kept.json's "upgrade_used"; a mark without it: none here). Blocking."""
    return {name: frozenset(entry["upgrade_used"]) for name, entry in store.kept().items()
            if isinstance(entry.get("upgrade_used"), list)}


def _upgrade_of(state: AppState, name: str) -> tuple[bool, Optional[frozenset[str]]]:
    """(written before 3.8.0 by its first bytes, the mappings whose bootloader had been
    used when it was upgraded - None: no version after it is of 3.8.0 or later -) of a
    backup: _used_by_upgrade, or what its mark noted when it was kept (_kept_used). Raises
    UnreadableVersion when what that rests on can't be read now. Blocking."""
    return _store_upgrade_of(state.store, name)


def _store_upgrade_of(store: Any, name: str) -> tuple[bool, Optional[frozenset[str]]]:
    folder = store.backup_dir
    links = upgrade_links(folder, store.backup_names())
    if name not in links:
        return False, None
    noted = _kept_used(store).get(name)
    if noted is not None:
        return True, noted
    try:
        return True, _used_by_upgrade(folder, links[name])
    except _NotNow as e:
        raise _not_now(e) from None


def upgrade_used_now(store: Any, name: str) -> Optional[list[str]]:
    """What backup `name` of `store` (config.ConfigStore), written before 3.8.0, is read with
    now (_upgrade_of: the mappings whose bootloader had been used when it was upgraded), for
    its mark when it is kept (ConfigStore.keep); None for one written by 3.8.0 or later, or
    with no version of 3.8.0 or later after it yet (then the data folder tells, as for any).
    Raises UnreadableVersion when that can't be told now. Blocking."""
    early, used = _store_upgrade_of(store, name)
    return sorted(used) if early and used is not None else None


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
    except (ValueError, RecursionError) as e:   # (RecursionError: nested beyond reason)
        raise UnreadableVersion(str(e) or type(e).__name__) from None


# the last versions read, normalized, by (path, size, mtime): read them, never change them
_PARSED: OrderedDict[tuple, dict[str, Any]] = OrderedDict()
_PARSED_LOCK = threading.Lock()


def _load(state: AppState, name: str) -> dict[str, Any]:
    """A backup, normalized (the last PARSED_KEPT are kept, by file: a backup is written
    once; one written before 3.8.0 also by what its upgrade rests on: _upgrade_of). The
    backup itself is read before what it rests on (its own error first). Blocking."""
    path = os.path.join(state.store.backup_dir, name)
    key: Optional[tuple] = None
    early: bool = False
    used: Optional[frozenset[str]] = None
    with contextlib.suppress(UnreadableVersion):
        early, used = _upgrade_of(state, name)
        key = (path, _stamp(path), early, used)
        with _PARSED_LOCK:
            if key in _PARSED:
                _PARSED.move_to_end(key)
                return _PARSED[key]
    text, doc = _read_backup(state, name)
    if not isinstance(doc, dict):
        return normalized(doc, text)   # (UnreadableVersion: no configuration)
    early_by_doc = boardmod.due(doc.get("written_by"))
    if key is None or early_by_doc and not early:
        early, used = _upgrade_of(state, name)   # (again: what it rests on can't be read)
        key = (path, _stamp(path), early, used)
    out = normalized(doc, text, state.data_dir, used)
    if early_by_doc and not early:
        return out   # (its first bytes say otherwise: not kept)
    with _PARSED_LOCK:
        _PARSED[key] = out
        while len(_PARSED) > PARSED_KEPT:
            _PARSED.popitem(last=False)
    return out


def _stamp(path: str) -> Optional[tuple[int, int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_size, st.st_mtime_ns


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


def _walk(old: Any, new: Any, path: str, name: str, out: list[Field],
          secret: Callable[[str, str], bool] = by_name) -> None:
    """Append to `out` every setting in which `new` differs from `old` (either can be
    MISSING), in the order of the settings. An object is compared key by key (a USB
    identity, "match", as one value, as the forms show it); a list of objects item by
    item, matched by _list_key; anything else as one value. A secret (`secret` says by
    its path and name), whatever its value is (an object of credentials too: set when any
    of its own is), as one masked value."""
    if old == new:
        return
    if name and secret(path, name):
        out.append(Field(path, _hidden(old), _hidden(new), True))
        return
    if (isinstance(old, dict) or old is MISSING) and (isinstance(new, dict) or new is MISSING) \
            and name != "match":
        a = old if isinstance(old, dict) else {}
        b = new if isinstance(new, dict) else {}
        for key in [*a, *(k for k in b if k not in a)]:
            _walk(a.get(key, MISSING), b.get(key, MISSING), _join(path, key), key, out, secret)
        return
    a_list, b_list = _objects(old), _objects(new)
    if a_list is not None and b_list is not None and (a_list or b_list):
        key = _list_key(a_list, b_list)
        if key is None:
            for i in range(max(len(a_list), len(b_list))):
                _walk(a_list[i] if i < len(a_list) else MISSING,
                      b_list[i] if i < len(b_list) else MISSING, f"{path}[{i}]", name, out,
                      secret)
            return
        a_by = {x[key]: x for x in a_list}
        b_by = {x[key]: x for x in b_list}
        for k in [*b_by, *(k for k in a_by if k not in b_by)]:
            _walk(a_by.get(k, MISSING), b_by.get(k, MISSING), f"{path}[{k}]", name, out, secret)
        return
    out.append(Field(path, old, new))


def fields(old: Any, new: Any, path: str = "",
           secret: Callable[[str, str], bool] = by_name) -> list[Field]:
    """The settings in which `new` differs from `old` (_walk; `secret`: which settings, by
    path and name, hold a secret)."""
    out: list[Field] = []
    _walk(old, new, path, path.rpartition(".")[2], out, secret)
    return out


def is_bootloader(path: str) -> bool:
    """Whether a mapping's setting in a difference is its bootloader's
    (bootenv/versions.py)."""
    return path == bootversions.PATH or path.startswith(bootversions.PATH + ".")


_NONE_BOOT: list[dict[str, Any]] = []


def _no_bootloader() -> dict[str, Any]:
    """bootversions.none(), made once (only read)."""
    if not _NONE_BOOT:
        _NONE_BOOT.append(bootversions.none())
    return _NONE_BOOT[0]


def _bootloader_fields(change: str, old: Optional[dict[str, Any]],
                       new: Optional[dict[str, Any]]) -> list[Field]:
    """A mapping's bootloader settings that differ (`old` / `new`: its bootloader in each
    version, None: none); of one added or removed, those in which it differs from none
    (shown on its side)."""
    if change == ADDED:
        old = None
    elif change == REMOVED:
        new = None
    if old is None and new is None:
        return []
    none = _no_bootloader()
    found = fields(old if old is not None else none, new if new is not None else none,
                   bootversions.PATH, bootloader_secret)
    if change == ADDED:
        return [Field(f.path, MISSING, f.new, f.secret) for f in found]
    if change == REMOVED:
        return [Field(f.path, f.old, MISSING, f.secret) for f in found]
    return found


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


def _items(kind: str, old: list, new: list, only: Optional[str],
           boot: Optional[tuple[dict[str, dict], dict[str, dict]]] = None) -> list[ItemDiff]:
    """The items of one kind that differ, in the newer version's order, then those only
    the older one has (in its order). `only`: that id alone. `boot`: the mappings'
    bootloaders in each version (bootversions.of_version), their settings with the
    mapping's; a mapping neither version has whose bootloader differs (one that was only
    live then: its board is in config.json) comes last, changed, its id as its name."""
    a = {d.get("id"): d for d in old if isinstance(d, dict)}
    b = {d.get("id"): d for d in new if isinstance(d, dict)}
    ids = [*b, *(i for i in a if i not in b)]
    if boot is not None:
        ids += [i for i in dict.fromkeys([*boot[1], *boot[0]]) if i not in a and i not in b]
    out = []
    for item_id in ids:
        if only is not None and item_id != only:
            continue
        x, y = a.get(item_id), b.get(item_id)
        change = ADDED if x is None and y is not None else REMOVED if y is None and \
            x is not None else CHANGED
        diffs = _item_fields(kind, x, y) if x is not None or y is not None else []
        if boot is not None:
            key = str(item_id)
            diffs += _bootloader_fields(change, boot[0].get(key), boot[1].get(key))
        if change == CHANGED and not diffs:
            continue
        out.append(ItemDiff(kind, str(item_id), _item_name(kind, y or x or {}) or str(item_id),
                            change, diffs))
    return out


def _sections(d: dict[str, Any]) -> dict[str, Any]:
    """A version's settings by section: each object or list at the top level is one, the
    plain values together are GENERAL."""
    out: dict[str, Any] = {}
    general = {}
    for key, value in d.items():
        if key in ("mappings", "can_buses") or key in _NOT_SETTINGS:
            continue
        if key == BOOTENV:   # (the mappings' boards and defaults are theirs: _items)
            value = bootversions.rest(value)
        if isinstance(value, (dict, list)):
            out[key] = value
        else:
            general[key] = value
    return {GENERAL: general, **out}


def diff(old: dict[str, Any], new: dict[str, Any], role: str = "admin", *,
         mapping: Optional[str] = None, can_bus: Optional[str] = None) -> Diff:
    """What differs from version `old` to `new` (dicts as full() / normalized() give
    them), as `role` may see it. `mapping` / `can_bus`: that item alone (no settings). A
    mapping's bootloader is part of it ("bootloader.*": bootenv/versions.py); a viewer sees
    nothing of it, not even a mapping changed when only its bootloader did."""
    one = mapping is not None or can_bus is not None
    out = Diff()
    if not one or mapping is not None:
        boot = (bootversions.of_version(old), bootversions.of_version(new))
        out.mappings = _items(MAPPING, old.get("mappings") or [], new.get("mappings") or [],
                              mapping, boot)
        if not bootloader_visible(role):
            for m in out.mappings:
                m.fields = [f for f in m.fields if not is_bootloader(f.path)]
            out.mappings = [m for m in out.mappings if m.fields or m.change != CHANGED]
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
        found = fields(x, y, "" if section == GENERAL else section,
                       bootloader_secret if section == BOOTENV else by_name)
        if not found:   # (only a part that is empty on one side and missing on the other)
            continue
        if not section_visible(section, role):
            out.hidden += 1
            continue
        change = ADDED if x is MISSING else REMOVED if y is MISSING else CHANGED
        out.settings.append(SectionDiff(section, change, found))
    return out


# ------------------------------------------------------------------ the versions
@dataclasses.dataclass
class Summary:
    """What changed from one version to the next: (id, name, change) of the mappings and
    the CAN buses, the settings sections. `bootloader_only`: the ids of the mappings in
    `mappings` whose only change is their bootloader (last there; viewers don't see them:
    mappings_for)."""
    mappings: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    can_buses: list[tuple[str, str, str]] = dataclasses.field(default_factory=list)
    settings: list[str] = dataclasses.field(default_factory=list)
    bootloader_only: list[str] = dataclasses.field(default_factory=list)

    @classmethod
    def of(cls, d: Diff) -> Summary:
        ids = {m.id for m in d.mappings if m.change == CHANGED and m.fields
               and all(is_bootloader(f.path) for f in m.fields)}
        ordered = [m for m in d.mappings if m.id not in ids] + \
            [m for m in d.mappings if m.id in ids]
        return cls([(m.id, m.name, m.change) for m in ordered],
                   [(b.id, b.name, b.change) for b in d.can_buses],
                   [s.section for s in d.settings],
                   [m.id for m in d.mappings if m.id in ids])

    def raw(self) -> dict[str, Any]:
        """As JSON, to come back from the pass's process (from_raw). The mappings whose
        only change is their bootloader under a key of their own ("bootloader"): a server
        of 3.8.0 or older that reads it (its pass started from files updated meanwhile)
        leaves them out rather than show them to everyone."""
        only = set(self.bootloader_only)
        return {"mappings": [list(x) for x in self.mappings if x[0] not in only],
                "can_buses": [list(x) for x in self.can_buses], "settings": list(self.settings),
                "bootloader": [list(x) for x in self.mappings if x[0] in only]}

    @classmethod
    def from_raw(cls, d: dict[str, Any]) -> Summary:
        only = [(str(i), str(n), str(c)) for i, n, c in d.get("bootloader") or []]
        return cls([*((str(i), str(n), str(c)) for i, n, c in d.get("mappings") or []), *only],
                   [(str(i), str(n), str(c)) for i, n, c in d.get("can_buses") or []],
                   [str(x) for x in d.get("settings") or []], [i for i, _n, _c in only])

    def mappings_for(self, role: str) -> list[tuple[str, str, str]]:
        """The mappings `role` sees changed (a viewer: not those whose only change is their
        bootloader)."""
        if bootloader_visible(role) or not self.bootloader_only:
            return self.mappings
        only = set(self.bootloader_only)
        return [x for x in self.mappings if x[0] not in only]

    def names(self, kind: str, item_id: str, role: str = "admin") -> bool:
        """Whether it names that mapping (CAN bus), as `role` sees it."""
        return any(i == item_id for i, _n, _c in
                   (self.mappings_for(role) if kind == MAPPING else self.can_buses))

    def to_json(self, role: str) -> dict[str, Any]:
        shown = [s for s in self.settings if section_visible(s, role)]
        only = set(self.bootloader_only)
        return {"mappings": [{"id": i, "name": n, "change": c,
                              **({"only_bootloader": True} if i in only else {})}
                             for i, n, c in self.mappings_for(role)],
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
    # what changed is not worked out yet (a later listing has it)
    pending: bool = False
    # who wrote it, noted then (ConfigStore.authors); None: a backup from before 3.6.0 (its
    # `who` are the audit records near its time)
    author: Optional[dict[str, Any]] = None
    # a backup an admin keeps ({"note", "by", "time"}: ConfigStore.kept, kept.py); None: not
    kept: Optional[dict[str, Any]] = None

    def time_text(self) -> str:
        return clock.utc_text(self.time) if self.time is not None else ""

    def to_json(self, role: str) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id, "kind": self.kind,
            "time": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.time))
                     if self.time is not None else None),
            "written_by": self.written_by, "current": self.current,
            "readable": self.readable, "previous": self.previous,
            "changes": self.changes.to_json(role) if self.changes is not None else None,
            "pending": self.pending, "kept": kept.view(self.kept, role)}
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
    when = epoch_or_none(author.get("time"))   # (authors.json edited by hand: 1e20, inf)
    out: dict[str, Any] = {
        "user": str(author.get("user") or ""), "via": str(author.get("via") or ""),
        "time": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
                 if when is not None else None)}
    if ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"]:
        out["ip"] = str(author.get("ip") or "")
        out["what"] = str(author.get("what") or "")
    return out


# what changed into each backup from the one before it, by the pair's (name, size, mtime):
# a Summary, None (one of the two can't be read); a pair not there yet: pending
_SUMMARIES: dict[str, dict[tuple, Optional[Summary]]] = {}
# per backups folder: the one task that works out the summaries missing (single flight)
_FILLERS: dict[str, asyncio.Future] = {}
# per backups folder: the backups found unreadable ((name, size and mtime)): shown so
_UNREADABLE: dict[str, set[tuple]] = {}
# per backups folder: what each of its backups written before 3.8.0 is read with (the
# mappings whose bootloader had been used: _used_by_upgrade; None: the data folder tells;
# False: can't be told now), for the pass; and what it was when its summaries were worked
# out (another one now: they are worked out again)
_USED_MAPS: dict[str, dict[str, Any]] = {}
_USED_SEEN: dict[str, dict[str, Any]] = {}
# per backups folder: the backups the last pass was for (another list - one deleted - and a
# pass runs again, if only to tell what the versions before 3.8.0 rest on now)
_PASS_NAMES: dict[str, tuple[str, ...]] = {}
# the states shutting down: their summaries' pass stops at the next version
_STOPPED: weakref.WeakSet[Any] = weakref.WeakSet()


# per backups folder: the pass's process now (stop_background ends it)
_PROCS: dict[str, subprocess.Popen] = {}


def _read_file(path: str, used: Optional[dict[str, Any]] = None
               ) -> tuple[Optional[dict[str, Any]], str]:
    """A backup file read as a configuration for the pass: (its normalized settings, _OK);
    (None, _BAD) when its content is none (the same next time: kept so); (None, _AGAIN)
    when reading it failed for now - in use, a permission, memory, what one written before
    3.8.0 rests on can't be told now (`used`: by backup name, the mappings whose bootloader
    had been used, None: the data folder tells, False: can't be told now; a name not in it,
    too; `used` None: the data folder tells): tried again at the next pass."""
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except UnicodeDecodeError:
        return None, _BAD
    except Exception:   # (OSError, MemoryError ...)
        return None, _AGAIN
    folder = os.path.dirname(os.path.abspath(path))
    try:
        doc = json.loads(text)
        mine = None
        if used is not None and isinstance(doc, dict) and boardmod.due(doc.get("written_by")):
            mine = used.get(os.path.basename(path), False)
            if mine is False:
                return None, _AGAIN
        # (the backups' folder is in the data folder: ConfigStore.backup_dir)
        return normalized(doc, text, os.path.dirname(folder),
                          frozenset(mine) if mine is not None else None), _OK
    except (ValueError, RecursionError):   # (UnreadableVersion is a ValueError)
        return None, _BAD
    except Exception:
        return None, _AGAIN


def _pass(folder: str, jobs: list[tuple[str, str]], emit: Callable[[dict[str, Any]], None],
          stopped: Callable[[], bool] = lambda: False, delay: float = 0.0,
          used: Optional[dict[str, Any]] = None) -> None:
    """Work out what changed in each (older, newer) pair of backup files in `folder`, as
    compare() tells it (both read as configurations), handing each result to `emit`:
    {"older", "newer", "summary": Summary.raw() or None, "files": {name: _OK | _BAD |
    _AGAIN}}. Each file is read once for its two pairs (at most two are alive), one
    written before 3.8.0 with the boards its upgrade gave it (`used`: _read_file's, worked
    out by _summaries). In the pass's own process (worker_main), or in a worker thread when
    that can't be started."""
    read: dict[str, tuple[Optional[dict[str, Any]], str]] = {}
    for older, newer in jobs:
        if stopped():
            return
        for name in (older, newer):
            if name not in read:
                read[name] = _read_file(os.path.join(folder, name), used)
        (a, sa), (b, sb) = read[older], read[newer]
        summary = None
        if a is not None and b is not None:
            try:
                summary = Summary.of(diff(a, b)).raw()
            except Exception:   # (whatever a file holds: never the whole list's failure)
                sa = sb = _BAD
        emit({"older": older, "newer": newer, "summary": summary,
              "files": {older: sa, newer: sb}})
        for name in [n for n in read if n != older]:   # (the next pair takes `older`)
            del read[name]
        if delay:
            time.sleep(delay)


def worker_main() -> int:
    """The summaries' pass's own process: the request from stdin ({"folder", "jobs":
    [[older, newer], ...], "delay", "used": {backup name: [mapping ids] | null | false} or
    null: _read_file's}), one JSON line per pair to stdout (_pass). Its cyclic GC and its GIL are its own: the server's event
    loop doesn't wait for them."""
    workerproc.ignore_stop_signals()   # (the server stops it: workerproc.py)
    try:
        req = json.loads(sys.stdin.buffer.read())
        folder = str(req["folder"])
        jobs = [(str(a), str(b)) for a, b in req["jobs"]]
        delay = float(req.get("delay") or 0)
        used = req.get("used")
        if used is not None and not (isinstance(used, dict) and all(
                isinstance(k, str) and (v is None or v is False or isinstance(v, list) and all(
                    isinstance(x, str) for x in v)) for k, v in used.items())):
            return 2
    except (ValueError, KeyError, TypeError):
        return 2
    if not all(backup_epoch(n) is not None and os.path.basename(n) == n
               for job in jobs for n in job):
        return 2
    out = sys.stdout

    def emit(msg: dict[str, Any]) -> None:
        out.write(json.dumps(msg) + "\n")
        out.flush()
    _pass(folder, jobs, emit, delay=delay, used=used)
    return 0


def worker_command() -> list[str]:
    """The command line of the pass's process (workerproc.command: in a frozen build it
    runs from the server's own unpacked bundle)."""
    return workerproc.command(WORKER_ARG, "ser2netweb.changes:worker_main")


def _run_pass_process(state: AppState, folder: str, jobs: list[tuple[str, str]],
                      emit: Callable[[dict[str, Any]], None]) -> bool:
    """The pass in a process of its own, its results to `emit` as they come. False when
    that process could not be started or gave nothing back (the caller does the pass
    itself). Blocking."""
    err = None
    try:   # (a bare environment, the temp folder, a kill-on-close job on Windows)
        err = tempfile.TemporaryFile()   # (no temp folder can be used: an OSError too)
        proc = workerproc.popen(worker_command(), stderr=err)
    except OSError as e:
        if err is not None:
            err.close()
        state.log(f"change history: the summaries' process could not be started ({e}): "
                  "they are worked out in a thread")
        return False
    _PROCS[folder] = proc
    got = 0
    try:
        if proc.stdin is None or proc.stdout is None:   # (never: both are pipes)
            return False
        try:
            proc.stdin.write(json.dumps({"folder": folder, "jobs": jobs,
                                         "delay": PASS_DELAY_S,
                                         # (_summaries': what each rests on)
                                         "used": _USED_MAPS.get(folder)}).encode())
            proc.stdin.close()
        except OSError:
            pass   # (it is gone already: told below)
        for line in proc.stdout:
            if state in _STOPPED:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            emit(msg)
            got += 1
        code = proc.wait() if state not in _STOPPED else 0
        if code and not got:
            err.seek(0)
            tail = err.read()[-400:].decode("utf-8", "replace").strip()
            state.log(f"change history: the summaries' process stopped (exit status {code})"
                      f"{': ' + tail if tail else ''}: they are worked out in a thread")
            return False
    finally:
        _PROCS.pop(folder, None)
        if proc.poll() is None:
            workerproc.kill(proc)
        workerproc.close_pipes(proc)
        err.close()
    return True


def _pairs(state: AppState, names: list[str]) -> list[tuple]:
    store = state.store
    keys = [(n, _stamp(os.path.join(store.backup_dir, n))) for n in names]
    return [(keys[i], keys[i + 1]) for i in range(len(keys) - 1)]


def _summaries(state: AppState, names: list[str]) -> None:
    """Work out what changed into each backup (newest first) from the one before it, newest
    pair first, into _SUMMARIES (each as it is done, so a listing that waits no longer shows
    what is done), read as configurations as compare() reads them (so the list and a
    difference agree), in a process of its own (_run_pass_process: no GIL or GC shared with
    the event loop; else here); the pairs of backups gone since are dropped. Kept by the two
    files' names, sizes and modification times (a backup is written once: remove_account
    gives the ones it rewrites a new modification time). A file whose content is no
    configuration is kept as unreadable; one that failed to read for now is tried again at
    the next pass (and shown as unreadable meanwhile). A state shutting down stops it
    (stop_background). Blocking."""
    store = state.store
    folder = store.backup_dir
    known = _SUMMARIES.setdefault(folder, {})
    keys = {n: (n, _stamp(os.path.join(folder, n))) for n in names}
    pairs = [(keys[names[i]], keys[names[i + 1]]) for i in range(len(names) - 1)]
    # a version written before 3.8.0 is read with what its upgrade rests on: when that is
    # another now (its F deleted, traces from before it gone), its summaries are worked
    # out again; one that can't be told now changes nothing of what is known
    traces: dict[float, set[str]] = {}
    used: dict[str, Any] = {}
    noted = _kept_used(store)   # (a kept one: what its mark noted, also after its F)
    for v, link in upgrade_links(folder, names).items():
        if v in noted:
            used[v] = sorted(noted[v])
            continue
        try:
            found = _used_by_upgrade(folder, link, traces)
        except _NotNow:
            used[v] = False
            continue
        used[v] = sorted(found) if found is not None else None
    before = _USED_SEEN.get(folder, {})
    moved = {v for v, u in used.items() if u is not False and v in before and before[v] != u}
    if moved:
        for pair in [p for p in known if p[0][0] in moved or p[1][0] in moved]:
            del known[pair]
    _USED_SEEN[folder] = {**{v: u for v, u in before.items() if used.get(v) is False},
                          **{v: u for v, u in used.items() if u is not False}}
    _USED_MAPS[folder] = used
    _PASS_NAMES[folder] = tuple(names)
    jobs = [(names[i + 1], names[i]) for i, pair in enumerate(pairs) if pair not in known]
    unreadable = _UNREADABLE.setdefault(folder, set())

    def emit(msg: dict[str, Any]) -> None:
        files = msg.get("files") or {}
        for name, status in files.items():
            if name not in keys:
                continue
            if status == _OK:   # (read now: not unreadable, whatever it was before)
                for x in [x for x in unreadable if x[0] == name]:
                    unreadable.discard(x)
            else:
                unreadable.add(keys[name])
        if _AGAIN in files.values():
            return   # (tried again at the next pass)
        if msg.get("newer") in keys and msg.get("older") in keys:
            raw = msg.get("summary")
            known[(keys[msg["newer"]], keys[msg["older"]])] = (
                Summary.from_raw(raw) if isinstance(raw, dict) else None)
    if jobs and state not in _STOPPED and not _run_pass_process(state, folder, jobs, emit):
        _pass(folder, jobs, emit, stopped=lambda: state in _STOPPED, delay=PASS_DELAY_S,
              used=used)
    wanted = set(pairs)
    _SUMMARIES[folder] = {k: v for k, v in known.items() if k in wanted}
    there = set(names)
    _UNREADABLE[folder] = {x for x in unreadable if x[0] in there}


_WRITTEN_BY = re.compile(rb'"written_by"\s*:\s*"([^"\\]{0,40})"')


def version_infos(store: Any) -> list[dict[str, Any]]:
    """What the versions list needs of each backup, newest first, without reading them as
    configurations (ConfigStore.backups does, for its counts and accounts: for a big
    configuration, seconds): {"name", "written_by" (from the file's first bytes, where
    to_dict puts it), "current" (it is what config.json holds), "readable" (a JSON object,
    as far as its first byte tells), "file_time" (as ConfigStore.backups)}. Blocking."""
    import hashlib
    try:
        with open(store.path, "rb") as fh:
            current_data: Optional[bytes] = fh.read()
    except OSError:
        current_data = None
    current = hashlib.sha256(current_data).hexdigest() if current_data is not None else ""
    out = []
    for name in store.backup_names():
        path = os.path.join(store.backup_dir, name)
        info: dict[str, Any] = {"name": name, "written_by": None, "current": False,
                                "readable": False, "file_time": ""}
        try:
            st = os.stat(path)
            with open(path, "rb") as fh:
                head = fh.read(4096)
                # (the same size as config.json: is it the same file?)
                if current_data is not None and st.st_size == len(current_data):
                    info["current"] = hashlib.sha256(head + fh.read()).hexdigest() == current
        except OSError:
            out.append(info)
            continue
        info["readable"] = head.lstrip()[:1] == b"{"
        if m := _WRITTEN_BY.search(head):
            info["written_by"] = m.group(1).decode("utf-8", "replace")
        named = backup_epoch(name) or 0.0
        if named - st.st_mtime > 60:   # (as ConfigStore.backups: the clock was behind)
            info["file_time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(st.st_mtime))
        out.append(info)
    return out


async def _summaries_now(state: AppState, names: list[str]) -> list[tuple[Optional[Summary], bool]]:
    """(summary, pending) of each backup (newest first; the oldest: (None, False)). What is
    not known yet is worked out by one task per backups folder (a second listing meanwhile
    waits for the same one), waited for at most SUMMARY_WAIT_S; what it has not done by then
    is pending, and comes with a later listing."""
    key = state.store.backup_dir
    pairs = _pairs(state, names)
    for _round in range(2):   # (a task started for an older list: once more for the rest)
        known = _SUMMARIES.get(key, {})
        if all(p in known for p in pairs) and _PASS_NAMES.get(key) == tuple(names) \
                or state in _STOPPED:
            break
        task = _FILLERS.get(key)
        if task is None or task.done():
            task = asyncio.ensure_future(asyncio.to_thread(_summaries, state, list(names)))
            _FILLERS[key] = task
        try:
            await asyncio.wait_for(asyncio.shield(task), SUMMARY_WAIT_S)
        except asyncio.TimeoutError:
            break
    known = _SUMMARIES.get(key, {})
    out = [(known.get(p), p not in known) for p in pairs]
    return out + [(None, False)] if names else []


def halt_background(state: AppState) -> None:
    """At shutdown (AppState.stop_engine, first): the summaries' pass stops now (its process
    is ended); none starts again for this state."""
    _STOPPED.add(state)
    proc = _PROCS.get(state.store.backup_dir)
    if proc is not None and proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()


async def stop_background(state: AppState) -> None:
    """halt_background, then the pass's thread waited for (a few seconds at most)."""
    halt_background(state)
    task = _FILLERS.get(state.store.backup_dir)
    if task is not None and not task.done():
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.shield(task), 5)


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
    """The audit records of configuration changes near each of `times` (backups' times,
    newest first; no sign-in, read, download, export or refusal: _NOT_CHANGES, no live edit):
    each record written within WHO_BEFORE_S before to WHO_AFTER_S after one of them goes to
    the nearest (the newer of two as near: of a backup kept before a change and the one the
    change saved, in the same second, the change's), newest first. And with `live_since`, the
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
            if not near or len(parts) > 3 and parts[3].endswith("(live)") \
                    or _NOT_CHANGES.search(parts[2]):
                continue   # (a live edit writes no version; a sign-in, a read is no change)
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
    """Live, default, then every backup newest first (see the module doc). Reads and
    compares off the event loop; what changed into a backup that no listing has worked out
    yet comes later (Version.pending)."""
    infos = await asyncio.to_thread(version_infos, state.store)
    authors = await asyncio.to_thread(state.store.authors)
    marks = await asyncio.to_thread(state.store.kept)
    names = [b["name"] for b in infos]
    summaries = await _summaries_now(state, names)
    unreadable = _UNREADABLE.get(state.store.backup_dir, set())   # (found by the summaries)
    current = bool(infos) and bool(infos[0].get("current"))
    async with state.config_lock:   # (a consistent view of what runs, read in a thread)
        changes, disk = await asyncio.to_thread(
            lambda: (live.live_changes(state),
                     None if current or not names else full(state.disk_config())))
    out = [Version(LIVE, LIVE, time.time(), previous=DEFAULT),
           Version(DEFAULT, DEFAULT, previous=names[0] if names else None)]
    out[0].changes = Summary(
        [(i, changes.mapping_names[i], c) for i, c in changes.mappings.items()],
        [(i, changes.can_bus_names[i], c) for i, c in changes.can_buses.items()])
    if names:
        # (config.json is the newest backup: the defaults are that version)
        out[1].changes = Summary() if disk is None else None
        if disk is not None:
            try:
                out[1].changes = _named(state, await asyncio.to_thread(
                    lambda: Summary.of(diff(_load(state, names[0]), disk))))
            except (UnknownVersion, UnreadableVersion):
                pass
        out[1].current = current
    times: list[float] = []
    for i, info in enumerate(infos):
        when = backup_epoch(info["name"])
        if info.get("file_time"):   # (named after a newer one: the clock was behind)
            when = float(calendar.timegm(time.strptime(info["file_time"],
                                                       "%Y-%m-%d %H:%M:%S")))
        summary, pending = summaries[i] if i < len(summaries) else (None, False)
        summary = _named(state, summary)
        path = os.path.join(state.store.backup_dir, info["name"])
        v = Version(info["name"], BACKUP, when, info.get("written_by"),
                    bool(info.get("current")), bool(info.get("readable")) and (
                        info["name"], _stamp(path)) not in unreadable, summary,
                    previous=names[i + 1] if i + 1 < len(names) else None,
                    pending=pending, author=authors.get(info["name"]),
                    kept=marks.get(info["name"]))
        out.append(v)
        times.append(when if when is not None else 0.0)
    unauthored = [i for i, v in enumerate(out[2:]) if v.author is None]
    if ROLE_RANK.get(role, 0) >= ROLE_RANK["operator"] and (unauthored or changes):
        # the live changes' records: since this process started (a restart dropped the
        # ones before) and since the newest backup (what was saved as default before it is
        # no live change any more); a version without its author: the records near it
        since = max([state.started_at, *times[:1]]) if changes else None
        found, lives = await asyncio.to_thread(
            match_audit, state.audit_path, [times[i] for i in unauthored], since)
        for i, records in zip(unauthored, found, strict=True):
            v = out[2 + i]
            v.who, v.more = records[:WHO_SHOWN], max(0, len(records) - WHO_SHOWN)
        if changes:
            out[0].who, out[0].more = lives[:WHO_SHOWN], max(0, len(lives) - WHO_SHOWN)
    return out


def _mapping_name(state: AppState, item_id: str) -> str:
    """A mapping's name as it is live, else as the default has it (the id when neither
    has it)."""
    m = state.config.get_mapping(item_id) or live.saved_mapping(state, item_id)
    return (m.name or m.id) if m is not None else item_id


def _named(state: AppState, summary: Optional[Summary]) -> Optional[Summary]:
    """`summary` with the names of the mappings neither of its versions has (their
    bootloader changed: the id is their name there) as they are now; the cached one is
    never changed."""
    if summary is None or not summary.bootloader_only:
        return summary
    only = set(summary.bootloader_only)
    if not any(i == n and i in only for i, n, _c in summary.mappings):
        return summary
    return dataclasses.replace(summary, mappings=[
        (i, _mapping_name(state, i) if i == n and i in only else n, c)
        for i, n, c in summary.mappings])


def touches(v: Version, kind: str, item_id: str, role: str = "admin") -> bool:
    """Whether version `v` changed that mapping (CAN bus), as the list filtered for one
    shows it to `role`: live and default always, a backup whose change names it (a
    mapping's bootloader too, for operators and admins), and the oldest one (nothing
    before it to tell)."""
    if v.kind != BACKUP or v.previous is None:
        return True
    return v.changes is None or v.changes.names(kind, item_id, role)


async def load(state: AppState, version: str) -> dict[str, Any]:
    """A version's settings (full / normalized). UnknownVersion, UnreadableVersion."""
    if version in (LIVE, DEFAULT):
        async with state.config_lock:   # (a consistent view, read in a thread)
            return await asyncio.to_thread(
                full, state.config if version == LIVE else state.disk_config())
    if not isinstance(version, str) or backup_epoch(version) is None:
        raise UnknownVersion(str(version))
    return await asyncio.to_thread(_load, state, version)


async def compare(state: AppState, old: str, new: str, role: str = "admin", *,
                  mapping: Optional[str] = None, can_bus: Optional[str] = None) -> Diff:
    """What differs from version `old` to version `new` (ids as versions() gives them), as
    `role` sees it. UnknownVersion, UnreadableVersion."""
    a = await load(state, old)
    b = await load(state, new)
    out = await asyncio.to_thread(diff, a, b, role, mapping=mapping, can_bus=can_bus)
    for m in out.mappings:   # (one neither version has: its bootloader alone, _items)
        if m.name == m.id:
            m.name = _mapping_name(state, m.id)
    return out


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
    as_new: bool = False         # neither live nor the default has it: it came back as new
    changed: bool = True         # False: live already had it as the version has it
    # the secret fields the version has set that are empty now and must be filled in
    # ({"field", "reason": "none" | "endpoint", "differs": [paths]}: secret_plan)
    secrets_missing: list[dict[str, Any]] = dataclasses.field(default_factory=list)
    databases_left: list[str] = dataclasses.field(default_factory=list)
    # a CAN bus's sending that comes back off until someone starts it (transmit_plan)
    transmit_off: list[str] = dataclasses.field(default_factory=list)
    failed: list[str] = dataclasses.field(default_factory=list)   # "name: why not running"
    # a mapping's: what happened to its bootloader (bootenv/versions.py; `changed` is the
    # mapping's settings alone)
    bootloader: Optional[bootversions.Plan] = None

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "id": self.id, "name": self.name,
                "version": self.version, "as_new": self.as_new, "changed": self.changed,
                "secrets_missing": self.secrets_missing, "databases_left": self.databases_left,
                "transmit_off": self.transmit_off,
                **(self.bootloader.to_json() if self.bootloader is not None else {})}


def _secrets(kind: str) -> tuple[tuple[str, str], ...]:
    return MAPPING_SECRETS if kind == MAPPING else CAN_SECRETS


def secret_plan(kind: str, version: dict[str, Any], current: Optional[dict[str, Any]],
                ) -> tuple[dict[tuple[str, str], str], list[dict[str, Any]]]:
    """What a restore of a mapping (CAN bus) from its version (`version`, its JSON) gives
    each of its secret fields, and which stay empty though the version has them set. A
    secret is never taken from the version: it is the current item's (`current`: the live
    one, else the default's; None when neither has it) when the version has one set and
    its endpoint is the current item's (SECRET_ENDPOINTS: the same MQTT broker, user and
    TLS, the same client key, the same TLS key file); else it stays empty, and the version
    had one: {"field", "reason": "none" (there is no current one) or "endpoint" (the
    version uses another endpoint), "differs": the endpoint settings that differ}."""
    values: dict[tuple[str, str], str] = {}
    missing: list[dict[str, Any]] = []
    for section, key in _secrets(kind):
        had = (version.get(section) or {}).get(key)
        now = ((current or {}).get(section) or {}).get(key) or ""
        part, ends = SECRET_ENDPOINTS[(section, key)]
        differs = [f"{part}.{f}" for f in ends if current is not None and
                   (version.get(part) or {}).get(f) != (current.get(part) or {}).get(f)]
        values[(section, key)] = now if had and now and not differs else ""
        if had and not values[(section, key)]:
            missing.append({"field": f"{section}.{key}",
                            "reason": "endpoint" if now and differs else "none",
                            **({"differs": differs} if now and differs else {})})
    return values, missing


@dataclasses.dataclass
class Sending:
    """What a CAN bus sends now (sending_now), beside its live settings."""
    runs: bool = False        # its hub runs
    takes_part: bool = False  # it runs and the adapter takes part in the bus
    own: bool = False         # it sends its own periodic frames now (CanHub.sends_own_frames)
    jobs: dict[str, tuple] = dataclasses.field(default_factory=dict)   # the frames it sends
    restbus: bool = False     # the rest-bus simulation runs


def sending_now(state: AppState, bus_id: str) -> Sending:
    """What CAN bus `bus_id` sends now (nothing when it doesn't run)."""
    out = Sending()
    can = getattr(state, "can", None)
    if can is None:
        return out
    try:
        hub = can.hub(bus_id)
        if hub is None or hub.state != "running":
            return out
        out.runs = True
        out.own = bool(hub.sends_own_frames())
        out.takes_part = hub.takes_part()
        out.jobs = dict(hub.sched.owned_jobs())
        extras = can.extras(bus_id)
        restbus = getattr(extras, "restbus", None) if extras is not None else None
        out.restbus = bool(restbus is not None and restbus.running)
    except Exception:   # (a hub going away meanwhile: it sends nothing)
        return Sending()
    return out


def _job_label(job: dict[str, Any]) -> str:
    """A periodic frame in transmit_off: its id and identifier ("tx.periodic[p1] (0x123)")."""
    ident = str(job.get("can_id") or "").strip()
    return (f"tx.periodic[{job.get('id') or ident}]"
            + (f" (0x{ident.upper().removeprefix('0X')})" if ident else ""))


def _job_spec(job: dict[str, Any]) -> Optional[tuple]:
    """What the bus's scheduler would run for a periodic frame of a version (None: it can't
    be sent)."""
    from .can.config import PeriodicJob
    from .can.hub import periodic_spec
    try:
        return periodic_spec(PeriodicJob(
            str(job.get("id") or ""), str(job.get("can_id") or ""), str(job.get("data") or ""),
            job.get("fd") is True, job.get("brs") is True, float(job.get("period_ms") or 0)))
    except (ValueError, TypeError, ConfigError):
        return None


_FRAME_KEYS = ("can_id", "data", "fd", "brs", "period_ms")


def transmit_plan(version: dict[str, Any], live_now: Optional[dict[str, Any]],
                  sending: Optional[Sending] = None) -> list[str]:
    """What of a CAN bus's own sending a restore from its version (`version`, its JSON) keeps
    off, so that the bus never sends by itself anything it doesn't send now (`live_now`: the
    bus's live settings, None: it has none; `sending`: what it sends now, sending_now):
    - "bus.listen_only": the version takes part in the bus, the bus doesn't now (it only
      listens: it stays so);
    - "bus.loopback": loopback is on live and the version's is off (it stays on);
    - "tx.periodic[<id>] (<identifier>)": a periodic frame the version has on that the bus
      doesn't send now exactly so (the same id, identifier, data, FD, BRS and interval); when
      the bus sends no frames of its own now (it doesn't run, only listens, or transmission
      is off), one the live settings have on exactly so stays on (the restore changes
      nothing of it): one stopped by hand while the bus sends comes back off;
    - "signals.autostart": the version starts the rest-bus simulation with the bus, it
      doesn't run now, and the restore would start it (the version's signals settings
      differ from the live ones, or it isn't started with the bus live);
    - "tx.enabled": transmission is on in the version and off now (it stays off).
    A user starts them again (the bus page)."""
    now = live_now or {}
    sent = sending or Sending()
    off: list[str] = []
    ver_bus, now_bus = version.get("bus") or {}, now.get("bus") or {}
    if live_now is not None and not ver_bus.get("listen_only") and (
            not sent.takes_part if sent.runs else bool(now_bus.get("listen_only"))):
        off.append("bus.listen_only")
    if live_now is not None and now_bus.get("loopback") and not ver_bus.get("loopback"):
        off.append("bus.loopback")
    now_tx, ver_tx = now.get("tx") or {}, version.get("tx") or {}
    live_jobs = {job.get("id"): job for job in now_tx.get("periodic") or []
                 if isinstance(job, dict) and job.get("enabled") and job.get("id")}
    for job in ver_tx.get("periodic") or []:
        if not isinstance(job, dict) or not job.get("enabled"):
            continue
        if sent.own:   # (it sends: only what it sends now, exactly so)
            spec = _job_spec(job)
            keep = spec is not None and sent.jobs.get(str(job.get("id"))) == spec
        else:          # (it sends nothing of its own now: the live settings' own frames)
            mine = live_jobs.get(job.get("id"))
            keep = mine is not None and all(mine.get(k) == job.get(k) for k in _FRAME_KEYS)
        if not keep:
            off.append(_job_label(job))
    ver_sig, now_sig = version.get("signals") or {}, now.get("signals") or {}
    if ver_sig.get("autostart") and not sent.restbus and (live_now is None
                                                          or ver_sig != now_sig):
        off.append("signals.autostart")
    if ver_tx.get("enabled") and not now_tx.get("enabled"):
        off.append("tx.enabled")
    return off


def _transmit_off(bus: Any, off: list[str]) -> None:
    """Keep off on `bus` (a CanBusConfig) what transmit_plan named."""
    for job in bus.tx.periodic:
        if any(x.startswith(f"tx.periodic[{job.id or job.can_id}]") for x in off):
            job.enabled = False
    if "bus.listen_only" in off:
        bus.bus.listen_only = True
    if "bus.loopback" in off:
        bus.bus.loopback = True
    if "signals.autostart" in off:
        bus.signals.autostart = False
    if "tx.enabled" in off:
        bus.tx.enabled = False


def _current(state: AppState, kind: str, item_id: str) -> tuple[Any, Any]:
    """(the live item, the default's) of a mapping (CAN bus); None where there is none."""
    if kind == MAPPING:
        return state.config.get_mapping(item_id), live.saved_mapping(state, item_id)
    return state.config.get_can_bus(item_id), live.saved_can_bus(state, item_id)


def may_restore_bootloader(role: str) -> bool:
    """Whether a restore by `role` puts a mapping's bootloader back too: an admin's (as
    only admins change it: web/routes/bootenv.py)."""
    return role == "admin"


def preview(state: AppState, kind: str, version_item: dict[str, Any],
            bootenv: Any = None, role: str = "operator") -> dict[str, Any]:
    """What a restore of `version_item` (an item of a version's normalized JSON) would do
    now, for the page before it is asked: {"as_new": neither live nor the default has it,
    "secrets_missing": secret_plan's, "transmit_off": a CAN bus's transmit_plan,
    "bootloader": a mapping's bootloader, by `role`, from `bootenv` (the version's
    section): bootversions.plan (its regular expressions not tried yet), None for a CAN
    bus}."""
    item_id = str(version_item.get("id") or "")
    now, default = _current(state, kind, item_id)
    holder = now if now is not None else default
    _values, missing = secret_plan(kind, version_item,
                                   holder.to_dict() if holder is not None else None)
    return {"as_new": now is None and default is None, "secrets_missing": missing,
            "transmit_off": transmit_plan(
                version_item, now.to_dict() if now is not None else None,
                sending_now(state, item_id)) if kind == CAN_BUS else [],
            "bootloader": bootversions.plan(bootenv, state.config.bootenv, item_id,
                                            may_restore_bootloader(role))
            if kind == MAPPING else None}


def _stored_databases(state: AppState, bus: CanBusConfig) -> list[str]:
    """The database files `bus` attaches that are no longer stored (<data>/can/<id>/db).
    Blocking."""
    try:
        folder = os.path.join(state.can.data_path(bus.id), "db")
    except ValueError:
        return list(bus.signals.databases)
    return [n for n in bus.signals.databases if not os.path.isfile(os.path.join(folder, n))]


async def restore(state: AppState, version: str, kind: str, item_id: str, *,
                  ip: str = "local", user: str = "", api: bool = False,
                  actor: Any = None, role: str = "operator") -> Restored:
    """Put mapping (kind MAPPING) or CAN bus (CAN_BUS) `item_id` back as backup `version`
    has it, live (see the module doc). Its secrets: secret_plan's. Whether it runs stays as
    it is live (as a capture's end: a start or a stop is live too); one that is not live
    runs as the version has it. A CAN bus never starts sending by itself: transmit_plan.
    The line's traffic history gets a live-change event (via "change-history", the
    version) by `actor` (history.capture.Actor; default `user`), as every other live
    change. A mapping's bootloader (its board and default environment) comes back too
    when `role` is an admin's (may_restore_bootloader): written to config.json at once in
    the same edit, as every bootloader change, its secrets the current ones
    (bootenv/versions.py: Restored.bootloader says what it did, and an operator's that it
    was left). Raises UnknownVersion, UnreadableVersion, NotInVersion, ConfigError
    (refused as an edit would be; nothing changed)."""
    from . import reload  # (it imports what imports this module)
    if kind not in (MAPPING, CAN_BUS):
        raise ValueError(kind)
    if backup_epoch(version) is None:
        raise UnknownVersion(str(version))
    if not valid_mapping_id(item_id):
        raise NotInVersion(str(item_id))
    text, doc = await asyncio.to_thread(_read_backup, state, version)
    if not isinstance(doc, dict):
        raise UnreadableVersion(_("it is not a ser2netweb configuration"))
    fill_missing_ids(doc)   # (the ids the versions list and a reload gave it)
    # (one written before 3.8.0: the boards its upgrade made; its save can't be read now:
    # UnreadableVersion)
    used = (await asyncio.to_thread(_upgrade_of, state, version))[1] \
        if boardmod.due(doc.get("written_by")) else None
    try:
        cfg = await asyncio.to_thread(read_config, doc, state.data_dir, used)
    except (ConfigError, ValueError, TypeError, AttributeError) as e:
        raise UnreadableVersion(str(e)) from None
    source: list = cfg.mappings if kind == MAPPING else cfg.can_buses
    found = next((x for x in source if x.id == item_id), None)
    if found is None:
        raise NotInVersion(item_id)
    # TLS files of a data directory that moved since: this one's tls folder has them, as at
    # start-up, a reload and a whole restore
    moved = (await asyncio.to_thread(cfg.find_moved_tls_files, state.data_dir)
             if kind == MAPPING else [])
    version_d = found.to_dict()
    item = copy.deepcopy(found)
    name = (item.name or item.id) if kind == MAPPING else item.label()
    out = Restored(kind, item_id, name, version)

    def settle() -> Any:
        """`item`: the version's, with the secrets (and running state) of what there is
        now, made afresh each time (what changed live meanwhile counts); the live item."""
        nonlocal item
        item = copy.deepcopy(found)
        now, default = _current(state, kind, item_id)
        holder = now if now is not None else default
        values, out.secrets_missing = secret_plan(
            kind, version_d, holder.to_dict() if holder is not None else None)
        for (section, key), value in values.items():
            setattr(getattr(item, section), key, value)
        if now is not None:
            item.enabled = now.enabled
        if kind == CAN_BUS:   # (never sends by itself: what it would start stays off)
            out.transmit_off = transmit_plan(version_d, now.to_dict() if now is not None
                                             else None, sending_now(state, item_id))
            _transmit_off(item, out.transmit_off)
            if out.databases_left:
                item.signals.databases = [n for n in item.signals.databases
                                          if n not in out.databases_left]
        out.as_new = now is None and default is None
        return now

    admin = may_restore_bootloader(role)
    # a mapping's bootloader: the board's regular expressions tried first, as a PUT of it
    # does (what is wrong leaves it as it is: bootversions.plan) - for an operator's too,
    # who is told what an admin's would do when that changes nothing
    probe = ""
    if kind == MAPPING:
        first = bootversions.plan(cfg.bootenv, state.config.bootenv, item_id, True)
        board = first.board
        if first.status == bootversions.RESTORED and board is not None:
            from .bootenv.service import probe_board
            from .sequences.model import SequenceError
            try:
                await probe_board(board, bootversions.PATH)
            except SequenceError as e:
                probe = str(e)
    # checked as an edit's settings are, before the configuration is (its TLS files with
    # the passwords it gets)
    settle()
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
        existing = settle()   # (as they are now)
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
                live_list.insert(live._position(source, live_list, item_id), item)
            if kind == MAPPING and (problem := live._edit_problem(state.config, item)):
                raise ConfigError(problem)
        if kind == MAPPING:   # (its bootloader as it is now: written with this edit)
            out.bootloader = bootversions.plan(cfg.bootenv, state.config.bootenv, item_id,
                                               admin, probe)
            bootversions.apply(state.config.bootenv, item_id, out.bootloader)
    boot = out.bootloader is not None and out.bootloader.status == bootversions.RESTORED
    if before is None and not boot:
        return out
    if before is not None:
        await _record_restore(state, kind, item_id,
                              "added" if existing is None else "changed",
                              actor if actor is not None else user, version)
        # what runs follows, as a revert's (only this one changed: the others stay as
        # they are)
        applied = await reload.apply_changes(state, before)
        out.failed = applied.failed_of([(kind, item_id)])
        for note in moved:
            if note.startswith(f"mapping '{found.name}': "):
                state.log(note)
    what = "mapping" if kind == MAPPING else "CAN bus"
    when = backup_time(version)
    parts = [(" as a new one" if out.as_new else "") + " (live)"] if before is not None else []
    detail = [(" as new" if out.as_new else "") + " (live)"] if before is not None else []
    if boot and out.bootloader is not None:   # (written to config.json at once)
        text = bootversions.audit_text(out.bootloader)
        parts.append(f" and its bootloader ({text}, saved)" if parts
                     else f": its bootloader ({text}, saved)")
        detail.append(f", its bootloader too ({text}; saved)" if detail
                      else f": its bootloader ({text}; saved)")
    state.log(f"change history: {what} '{name}' restored from the version of {when} UTC"
              + "".join(parts) + (f" (by {user})" if user else ""))
    state.audit(ip, f"{'api_' if api else ''}{kind}_restore",
                f"{name} from {when} UTC" + "".join(detail), user=user)
    return out


async def _record_restore(state: AppState, kind: str, item_id: str, change: str, who: Any,
                          version: str) -> None:
    """restore()'s LINE_EVENT live-change in the restored line's traffic history (its line
    opened first when it is new there), as the form's and the REST API's changes write
    theirs (web/routes/ops.record_change, the CAN routes' _note). Never raises."""
    from .history.capture import bus_event, mapping_event
    from .history.manager import bus_key
    try:
        if kind == MAPPING:
            lines = getattr(state.supervisor, "history", None)
            if lines is not None:
                await lines.ready(item_id)
            mapping_event(state, item_id, "live-change", who, change=change,
                          via="change-history", version=version)
        else:
            history = getattr(state, "history", None)
            if history is not None:
                await history.ensure(bus_key(item_id))
            bus_event(state, item_id, "live-change", who, change=change,
                      via="change-history", version=version)
    except Exception as e:  # (the restore itself is done: the event is a record of it)
        state.log(f"change history: the restore was not recorded in the traffic history "
                  f"({type(e).__name__}: {e})")


def item_present(d: dict[str, Any], kind: str, item_id: str) -> bool:
    """Whether a version's settings (full / normalized) have that mapping (CAN bus)."""
    items = d.get("mappings" if kind == MAPPING else "can_buses") or []
    return any(isinstance(x, dict) and x.get("id") == item_id for x in items)

