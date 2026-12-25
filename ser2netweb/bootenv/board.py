"""A mapping's board (3.8.0, #251): which bootloader it has, how it is reached and how it
talks — the connection settings that were a profile's up to 3.7. Kept in config.json's
"bootenv" section (section.py) under "boards", by mapping id, beside the mappings' default
environments (which keep 3.7's shape):

    "bootenv": {"boards": {"<mapping id>": {
        "type": "none" | "uboot" | "custom",  # custom: another bootloader, a device CLI
        "options": {...},                     # profile.BOARD_OPTIONS, defaults filled in
        "custom": {...},                      # profile.CUSTOM: the templates (type custom)
        "credentials": {...}}}}               # profile.CREDENTIALS: secret (REDACTED)

Type none: the mapping has no bootloader — no job runs on it (service.BootEnv.board_or_why)
and no page shows it; the settings it had are kept, so switching back keeps them. No
entry is type none too; a board of type none with every built-in setting is written as
{"type": "none"} (an admin's choice: a migration leaves it alone). Only admins change a
board (web layer), at once (no live / default layer: AppState.edit_config).

Why a section key of its own: a release before 3.8.0 drops the bootenv keys it doesn't
know, so after a downgrade it never shows or serves a board — its secrets included — and
runs from the profiles' own (legacy) board fields as before: 3.8.0 keeps those in every
profile (nothing here reads them but the migration). The price: once that release saved
config.json the boards are gone (and "written_by" is older again), so the next 3.8.0 start
makes them again from the profiles — a board's change made in 3.8.0 is not carried back,
nor kept across such a round trip.

What a job uses (merged): the board's options, templates and credentials with the
profile-only options (profile.PROFILE_ONLY: method, RAM address, protected and volatile
variables, saveenv, the reboot check) of the profile it applies — a pull or a single
variable: the profile named, else the default environment's, else the built-in ones.

The checks are profile.py's (the same limits and messages): parse_board raises
SequenceError(path, message). A stored board whose parts are no JSON objects is given
the built-in ones at load (sanitized, with a note), so it can be shown and replaced.

Migration (migrate; config.migrate_boards runs it when config.json was written before
3.8.0, at start, a reload, a restore and an account change from the command line): a
mapping with a default environment gets the board settings of that profile (its type
too; a profile that is gone or can't be read: U-Boot with the built-in settings); one
without, whose bootloader was used (snapshots or a dirty mark in data/bootenv/<id>/, a
kept power-on request, a bootloader job kept in data/jobs/: used_on_disk) gets U-Boot
with the built-in settings, as its pulls had; the others none. A mapping that has a
board already is left alone. Whoever saves the result audits it (audit_text). The change
history reads an older version as its upgrade did: "used" is what the upgrade's start-up
save gave the built-in U-Boot board and what was used before the first version written by
3.8.0 or later (used_before; changes.upgrade_links).
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import hmac
import json
import os
import re
from typing import Any, Optional

from ..sequences.model import SequenceError
from .profile import (BOARD_OPTIONS, CREDENTIALS, CUSTOM, PROFILE_ONLY, REDACTED, _choice,
                      _keys, _obj, check_webhook, default_options, parse_credentials,
                      parse_custom, parse_options, parse_profile)

TYPES = ("none", "uboot", "custom")
# the secrets that name a reset webhook's outlet (section.copy_entry leaves them out)
OUTLET_SECRETS = ("webhook_url", "webhook_off_url", "webhook_on_url", "webhook_header")
FIELDS = ("type", "options", "custom", "credentials")
MIGRATE_BEFORE = (3, 8, 0)   # config.json written by an older release (or not saying)
SNAP_DIR = "bootenv"         # (service.SNAP_DIR, snapshots.py: data/bootenv/<mapping id>/)
POWER_FILE = "power-on.json"  # (service.POWER_FILE: the kept power-on requests)
JOBS_DIR = "jobs"            # (sequences.jobs.JOBS_DIR: the console's finished jobs)
_JOB_FILE = re.compile(r"\d{13}-[0-9a-f]{16}\.json")
# a snapshot's file (snapshots.py: its time in ms, its id) and a mapping's folder name
_SNAP_FILE = re.compile(r"(\d+)-[0-9a-f]{12}\.json")
_MAPPING_DIR = re.compile(r"[A-Za-z0-9_]{1,64}")


def default_board(kind: str = "none") -> dict[str, Any]:
    """A board of this type with every built-in setting and no secret."""
    options = default_options()
    return {"type": kind, "options": {k: options[k] for k in BOARD_OPTIONS},
            "custom": copy.deepcopy(CUSTOM), "credentials": {k: "" for k in CREDENTIALS}}


def parse_board(raw: Any, old: Optional[dict[str, Any]] = None,
                path: str = "board") -> dict[str, Any]:
    """A board from its JSON (module docstring): a key left out takes its default;
    `old` the stored board it replaces (a secret sent as REDACTED, or left out, keeps the
    stored one — one that is no text: cleared —; "" clears it). Raises SequenceError."""
    d = _obj(raw if raw is not None else {}, path)
    p = f"{path}."
    _keys(d, set(FIELDS), path)
    kind = _choice(d, "type", p, "none", TYPES)
    given = _obj(d.get("options") if d.get("options") is not None else {}, f"{p}options")
    _keys(given, set(BOARD_OPTIONS), f"{p}options")
    full = parse_options(given, f"{p}options")
    options = {k: full[k] for k in BOARD_OPTIONS}
    stored = (old or {}).get("credentials") if isinstance(old, dict) else None
    # (a stored secret that is no text — a hand edit — is kept by nothing: REDACTED or a
    # secret left out clears it, as a page shows it "not set")
    credentials = parse_credentials(d.get("credentials"),
                                    {k: v for k, v in stored.items() if isinstance(v, str)}
                                    if isinstance(stored, dict) else None,
                                    f"{p}credentials")
    check_webhook(options, credentials, p)
    return {"type": kind, "options": options,
            "custom": parse_custom(d.get("custom"), f"{p}custom"),
            "credentials": credentials}


def sanitized(raw: Any, mid: str, notes: list[str]) -> Optional[dict[str, Any]]:
    """A stored board as loaded: None (with a note) when it is no object; a part that is
    no object (a hand edit) left out, with a note, so it takes its built-in settings."""
    if not isinstance(raw, dict):
        notes.append(f"bootloader environment: the board settings of mapping {mid!r} are "
                     "not an object, so they were left out (type none)")
        return None
    out = dict(raw)
    for key in ("options", "custom", "credentials"):
        if key in out and not isinstance(out[key], dict):
            del out[key]
            notes.append(f"bootloader environment: the board settings of mapping {mid!r}: "
                         f"{key} is not an object, so it was left out (the built-in ones "
                         "are used)")
    return out


def problem(raw: Any) -> str:
    """Why a stored board can't be used here ("" when it can)."""
    try:
        parse_board(raw, raw if isinstance(raw, dict) else None)
    except SequenceError as e:
        return str(e)
    return ""


def of(section: dict[str, Any], mid: str) -> dict[str, Any]:
    """A mapping's board as stored (type none when it has none)."""
    raw = (section.get("boards") or {}).get(mid)
    return raw if isinstance(raw, dict) else default_board("none")


def kind_of(raw: Optional[dict[str, Any]]) -> str:
    """A stored board's type: none, uboot or custom (a type this version doesn't know:
    none — its board can't be used here)."""
    kind = (raw or {}).get("type") if isinstance(raw, dict) else None
    return kind if kind in TYPES else "none"


def view(board: dict[str, Any]) -> dict[str, Any]:
    """The board as pages and the REST API show it: the credentials REDACTED when set."""
    out = copy.deepcopy(board)
    creds = board.get("credentials")
    out["credentials"] = {k: (REDACTED if v else "")
                          for k, v in (creds if isinstance(creds, dict) else {}).items()}
    return out


def revision(secret_key: str, raw: Any) -> str:
    """An opaque revision of a mapping's stored board (never stored): what a form or a
    REST client saw, so a PUT that brings it back is refused when the board changed since
    (another admin, tab or client). An HMAC with this node's secret key: it tells nothing
    about the secrets in it (config.mapping_revision does the same for a mapping)."""
    key = hmac.new(secret_key.encode(), b"ser2net board revision", hashlib.sha256).digest()
    body = json.dumps(raw, sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()[:24]


def readable(raw: Any) -> dict[str, Any]:
    """A stored board this version can't use as it is (problem(): a hand edit, a field of
    another version) as a form shows it: its type, every known setting whose stored value
    can be read, the built-in one for the others (an unknown field left out) and its
    secrets as stored; saving it replaces the stored board. A board that can be read: as
    parse_board reads it."""
    raw = raw if isinstance(raw, dict) else {}
    if not problem(raw):
        return parse_board(raw, raw)
    out = default_board(kind_of(raw))
    stored = raw.get("credentials") if isinstance(raw.get("credentials"), dict) else {}
    secrets = {k: v if isinstance(v := stored.get(k, ""), str) else "" for k in CREDENTIALS}
    # (the checks see only the secrets that can be read: a webhook reset keeps its method
    # where its URLs are there)
    usable = {}
    for k in CREDENTIALS:
        try:
            parse_credentials({**{c: "" for c in CREDENTIALS}, k: secrets[k]}, secrets)
            usable[k] = secrets[k]
        except SequenceError:
            usable[k] = ""

    def fits(candidate: dict[str, Any]) -> bool:
        try:
            parse_board({**candidate, "credentials": usable}, {"credentials": usable})
        except SequenceError:
            return False
        return True
    def place(board: dict[str, Any], where: tuple[str, ...]) -> dict[str, Any]:
        for key in where:
            board = board[key]
        return board

    def taken(where: tuple[str, ...], given: dict[str, Any]) -> None:
        """`given`'s known keys into out at `where`: all at once when they fit, else each
        that fits (twice over: one may fit once another is in)."""
        nonlocal out
        known = {k: v for k, v in given.items() if k in place(out, where)}
        trial = copy.deepcopy(out)
        place(trial, where).update(copy.deepcopy(known))
        if fits(trial):
            out = trial
            return
        for _round in range(2):
            for k, v in known.items():
                trial = copy.deepcopy(out)
                place(trial, where)[k] = copy.deepcopy(v)
                if fits(trial):
                    out = trial
    options = raw.get("options") if isinstance(raw.get("options"), dict) else {}
    taken(("options",), {k: v for k, v in options.items()
                         if k in BOARD_OPTIONS and not isinstance(out["options"][k], dict)})
    for key in BOARD_OPTIONS:
        if isinstance(out["options"][key], dict) and isinstance(options.get(key), dict):
            taken(("options", key), options[key])
    taken(("custom",), raw.get("custom") if isinstance(raw.get("custom"), dict) else {})
    board = parse_board({**out, "credentials": usable}, {"credentials": usable})
    board["credentials"] = secrets   # (as stored: a page sees only whether one is set)
    return board


def is_plain(board: Any) -> bool:
    """Type none with every built-in setting and no secret: the same as no board."""
    return board == default_board("none")


def merged(item: dict[str, Any], board: dict[str, Any]) -> dict[str, Any]:
    """What a job runs with: the profile `item` (normalized: its variables, parameters
    and profile-only options) with the board's connection settings, templates, secrets
    and type."""
    out = copy.deepcopy(item)
    options = default_options()
    given = item.get("options") or {}
    for key in PROFILE_ONLY:
        if key in given:
            options[key] = copy.deepcopy(given[key])
    for key in BOARD_OPTIONS:
        options[key] = copy.deepcopy(board["options"][key])
    out["options"] = options
    out["type"] = board["type"]
    out["credentials"] = dict(board.get("credentials") or {})
    if board["type"] == "custom":
        out["custom"] = copy.deepcopy(board["custom"])
    else:
        out.pop("custom", None)
    return out


def from_profile(item: dict[str, Any]) -> dict[str, Any]:
    """The board a profile's (legacy) settings describe: its type, BOARD_OPTIONS, custom
    templates and credentials. Raises SequenceError (a profile this version can't read)."""
    full, _w = parse_profile(item, item)
    return parse_board({"type": full["type"],
                        "options": {k: full["options"][k] for k in BOARD_OPTIONS},
                        "custom": full.get("custom") or {},
                        "credentials": full["credentials"]}, full)


def legacy_board(item: dict[str, Any]) -> bool:
    """Does a stored profile carry board settings other than the built-in ones (a 3.7
    profile's reset, autoboot, prompt, secrets, ...: kept, no longer used)?"""
    try:
        full, _w = parse_profile(item, item)
    except SequenceError:
        return False
    plain = default_board(full["type"])
    return ({k: full["options"][k] for k in BOARD_OPTIONS} != plain["options"]
            or any(full["credentials"].values())
            or (full["type"] == "custom" and full.get("custom") != plain["custom"]))


# ------------------------------------------------------------------ migration
def due(writer: Any) -> bool:
    """Does a config.json written by `writer` (its "written_by") need the migration: an
    older release than 3.8.0, or none named."""
    m = re.match(r"(\d+)\.(\d+)(?:\.(\d+))?", writer.strip()) if isinstance(writer, str) \
        else None
    if m is None:
        return True
    return tuple(int(x or 0) for x in m.groups()) < MIGRATE_BEFORE


def migrate(section: dict[str, Any], mappings: list[tuple[str, str]], used: set[str],
            notes: list[str]) -> dict[str, int]:
    """Give each mapping (id, name) without a board one (module docstring), in place; a
    load note per mapping that got one. The counts: from_profile, used, none."""
    counts = {"from_profile": 0, "used": 0, "none": 0}
    boards = section.setdefault("boards", {})
    maps = section.get("mappings") or {}
    profiles = section.get("profiles") or {}
    for mid, name in mappings:
        if mid in boards:
            continue
        entry = maps.get(mid)
        if entry is not None and entry.get("profile"):
            pname = entry["profile"]
            item = profiles.get(pname)
            try:
                if not isinstance(item, dict):
                    raise SequenceError("profile", "it is gone")
                boards[mid] = from_profile(item)
                notes.append(f"bootloader: mapping {name!r}: board settings taken from "
                             f"profile {pname!r}")
            except SequenceError as e:
                boards[mid] = default_board("uboot")
                notes.append(f"bootloader: mapping {name!r}: its default environment's "
                             f"profile {pname!r} can't be read ({e}): U-Boot with the "
                             "built-in settings")
            counts["from_profile"] += 1
        elif mid in used:
            boards[mid] = default_board("uboot")
            notes.append(f"bootloader: mapping {name!r}: its bootloader was used before: "
                         "U-Boot with the built-in settings")
            counts["used"] += 1
        else:
            counts["none"] += 1
    return counts


def audit_text(counts: dict[str, int]) -> str:
    """The audit record of a migration that was saved (bootenv_board_migrated)."""
    return (f"bootloader settings moved from the profiles to the mappings: "
            f"{counts.get('from_profile', 0)} from their default environment's profile, "
            f"{counts.get('used', 0)} used before (U-Boot, built-in settings), "
            f"{counts.get('none', 0)} without a bootloader")


def used_before(data_dir: str, before: Optional[float] = None) -> set[str]:
    """Every mapping whose bootloader was used before the time `before` (epoch seconds;
    None: whenever), by the traces used_on_disk reads in the data folder, each counted by
    its own time: a snapshot and a bootloader job by the time their file names start with,
    a kept power-on request by its "since", anything else in a mapping's snapshot folder
    (a dirty mark) by its modification time (the change history: a version written before
    3.8.0 without its upgrade's start-up save, changes.upgrade_links). File I/O; what
    can't be read counts as nothing."""
    limit = None if before is None else before * 1000.0

    def early(ms: float) -> bool:
        return limit is None or ms < limit
    found: set[str] = set()
    folder = os.path.join(data_dir, SNAP_DIR)
    try:
        mids = [m for m in os.listdir(folder) if _MAPPING_DIR.fullmatch(m)]
    except OSError:
        mids = []
    for mid in mids:
        sub = os.path.join(folder, mid)
        try:
            names = os.listdir(sub)
        except OSError:
            continue
        for name in names:
            m = _SNAP_FILE.fullmatch(name)
            with contextlib.suppress(OSError, ValueError, OverflowError):
                if early(float(m.group(1)) if m else os.stat(os.path.join(sub, name)).st_mtime
                         * 1000.0):
                    found.add(mid)
                    break
    with contextlib.suppress(OSError, ValueError):
        with open(os.path.join(folder, POWER_FILE), encoding="utf-8") as fh:
            records = json.load(fh)
        if isinstance(records, dict):
            for mid, record in records.items():
                since = record.get("since") if isinstance(record, dict) else None
                if isinstance(mid, str) and (limit is None or (
                        isinstance(since, (int, float)) and not isinstance(since, bool)
                        and early(since * 1000.0))):
                    found.add(mid)
    jobs = os.path.join(data_dir, JOBS_DIR)
    try:
        names = [n for n in os.listdir(jobs) if _JOB_FILE.fullmatch(n) and early(int(n[:13]))]
    except OSError:
        names = []
    for name in names:   # (only those from before: their names say when)
        with contextlib.suppress(OSError, ValueError):
            with open(os.path.join(jobs, name), encoding="utf-8") as fh:
                status = json.load(fh)
            if isinstance(status, dict) and status.get("kind") == "bootenv" \
                    and isinstance(status.get("mapping"), str):
                found.add(status["mapping"])
    return found


def used_on_disk(data_dir: str, mapping_ids: set[str]) -> set[str]:
    """The mappings whose bootloader was used, by what it left in the data folder: their
    snapshot folder holds something (data/bootenv/<id>/: snapshots, a dirty mark), a
    power-on request is kept for them (data/bootenv/power-on.json), a bootloader job of
    theirs is kept (data/jobs/). File I/O; what can't be read counts as nothing."""
    found: set[str] = set()
    folder = os.path.join(data_dir, SNAP_DIR)
    for mid in mapping_ids:
        with contextlib.suppress(OSError, ValueError):
            if os.listdir(os.path.join(folder, mid)):
                found.add(mid)
    with contextlib.suppress(OSError, ValueError):
        with open(os.path.join(folder, POWER_FILE), encoding="utf-8") as fh:
            records = json.load(fh)
        if isinstance(records, dict):
            found |= {k for k in records if k in mapping_ids}
    jobs = os.path.join(data_dir, JOBS_DIR)
    try:
        names = [n for n in os.listdir(jobs) if _JOB_FILE.fullmatch(n)]
    except OSError:
        names = []
    for name in names:
        if found >= mapping_ids:
            break
        with contextlib.suppress(OSError, ValueError):
            with open(os.path.join(jobs, name), encoding="utf-8") as fh:
                status = json.load(fh)
            if isinstance(status, dict) and status.get("kind") == "bootenv" \
                    and status.get("mapping") in mapping_ids:
                found.add(status["mapping"])
    return found
