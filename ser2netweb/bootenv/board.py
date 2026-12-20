"""A mapping's board (3.8.0, #251): which bootloader it has, how it is reached and how it
talks — the connection settings that were a profile's up to 3.7. Kept in the mapping's
entry of config.json's "bootenv" section (section.py), beside its default environment:

    "bootenv": {"mappings": {"<mapping id>": {
        "profile": "uboot-base",                # its default environment ("": none)
        "values": {...}, "mode": "merge", ...,  # (section.py; only with a profile)
        "board": {
          "type": "none" | "uboot" | "custom",  # custom: another bootloader, a device CLI
          "options": {...},                     # profile.BOARD_OPTIONS, defaults filled in
          "custom": {...},                      # profile.CUSTOM: the templates (type custom)
          "credentials": {...}}}}}              # profile.CREDENTIALS: secret (REDACTED)

Type none: the mapping has no bootloader — no job runs on it (service.BootEnv.board_of)
and no page shows it; the settings it had are kept, so switching back keeps them. An
entry without "board", or no entry, is type none. Only admins change a board (web layer),
at once (no live / default layer: AppState.edit_config).

Why inside the mapping's entry: 3.7.2's section.normalize keeps a mapping's entry whose
"profile" is text as a whole, so after a downgrade the board stays in config.json (and is
found again by the next upgrade); an entry without a default environment has the profile
"", which 3.7.2 runs with the built-in settings, as it ran a mapping without a default.
A profile keeps its own (legacy) board fields for the same reason; nothing here reads
them but the migration.

What a job uses (merged): the board's options, templates and credentials with the
profile-only options (profile.PROFILE_ONLY: method, RAM address, protected and volatile
variables, saveenv, the reboot check) of the profile it applies — a pull or a single
variable: the profile named, else the default environment's, else the built-in ones.

The checks are profile.py's (the same limits and messages): parse_board raises
SequenceError(path, message).

Migration (migrate; config.migrate_boards runs it when config.json was written before
3.8.0, at start, a reload or a restore): a mapping with a default environment gets the
board settings of that profile (its type too; a profile that is gone or can't be read:
U-Boot with the built-in settings); one without, whose bootloader was used (snapshots or
a dirty mark in data/bootenv/<id>/, a kept power-on request, a bootloader job kept in
data/jobs/: used_on_disk) gets U-Boot with the built-in settings, as its pulls had; the
others none. A mapping that has a board already is left alone.
"""
from __future__ import annotations

import contextlib
import copy
import json
import os
import re
from typing import Any, Optional

from ..sequences.model import SequenceError
from .profile import (BOARD_OPTIONS, CREDENTIALS, CUSTOM, PROFILE_ONLY, REDACTED, _choice,
                      _keys, _obj, check_webhook, default_options, parse_credentials,
                      parse_custom, parse_options, parse_profile)

TYPES = ("none", "uboot", "custom")
FIELDS = ("type", "options", "custom", "credentials")
MIGRATE_BEFORE = (3, 8, 0)   # config.json written by an older release (or not saying)
SNAP_DIR = "bootenv"         # (service.SNAP_DIR, snapshots.py: data/bootenv/<mapping id>/)
POWER_FILE = "power-on.json"  # (service.POWER_FILE: the kept power-on requests)
JOBS_DIR = "jobs"            # (sequences.jobs.JOBS_DIR: the console's finished jobs)
_JOB_FILE = re.compile(r"\d{13}-[0-9a-f]{16}\.json")


def default_board(kind: str = "none") -> dict[str, Any]:
    """A board of this type with every built-in setting and no secret."""
    options = default_options()
    return {"type": kind, "options": {k: options[k] for k in BOARD_OPTIONS},
            "custom": copy.deepcopy(CUSTOM), "credentials": {k: "" for k in CREDENTIALS}}


def parse_board(raw: Any, old: Optional[dict[str, Any]] = None,
                path: str = "board") -> dict[str, Any]:
    """A board from its JSON (module docstring): a key left out takes its default;
    `old` the stored board it replaces (a secret sent as REDACTED, or left out, keeps the
    stored one; "" clears it). Raises SequenceError."""
    d = _obj(raw if raw is not None else {}, path)
    p = f"{path}."
    _keys(d, set(FIELDS), path)
    kind = _choice(d, "type", p, "none", TYPES)
    given = _obj(d.get("options") if d.get("options") is not None else {}, f"{p}options")
    _keys(given, set(BOARD_OPTIONS), f"{p}options")
    full = parse_options(given, f"{p}options")
    options = {k: full[k] for k in BOARD_OPTIONS}
    credentials = parse_credentials(d.get("credentials"), (old or {}).get("credentials"),
                                    f"{p}credentials")
    check_webhook(options, credentials, p)
    return {"type": kind, "options": options,
            "custom": parse_custom(d.get("custom"), f"{p}custom"),
            "credentials": credentials}


def problem(raw: Any) -> str:
    """Why a stored board can't be used here ("" when it can)."""
    try:
        parse_board(raw, raw if isinstance(raw, dict) else None)
    except SequenceError as e:
        return str(e)
    return ""


def of_entry(entry: Optional[dict[str, Any]]) -> dict[str, Any]:
    """A mapping's board as stored in its entry (type none when there is none)."""
    raw = (entry or {}).get("board")
    return raw if isinstance(raw, dict) else default_board("none")


def kind_of(entry: Optional[dict[str, Any]]) -> str:
    """The board's type: none, uboot or custom (a stored type this version doesn't know:
    none — its board can't be used here)."""
    kind = of_entry(entry).get("type")
    return kind if kind in TYPES else "none"


def view(board: dict[str, Any]) -> dict[str, Any]:
    """The board as pages and the REST API show it: the credentials REDACTED when set."""
    out = copy.deepcopy(board)
    out["credentials"] = {k: (REDACTED if v else "")
                          for k, v in (board.get("credentials") or {}).items()}
    return out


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
    maps = section.setdefault("mappings", {})
    profiles = section.get("profiles") or {}
    for mid, name in mappings:
        entry = maps.get(mid)
        if entry is not None and "board" in entry:
            continue
        if entry is not None and entry.get("profile"):
            pname = entry["profile"]
            item = profiles.get(pname)
            try:
                if not isinstance(item, dict):
                    raise SequenceError("profile", "it is gone")
                entry["board"] = from_profile(item)
                notes.append(f"bootloader: mapping {name!r}: board settings taken from "
                             f"profile {pname!r}")
            except SequenceError as e:
                entry["board"] = default_board("uboot")
                notes.append(f"bootloader: mapping {name!r}: its default environment's "
                             f"profile {pname!r} can't be read ({e}): U-Boot with the "
                             "built-in settings")
            counts["from_profile"] += 1
        elif mid in used:
            if entry is None:
                maps[mid] = {"profile": "", "board": default_board("uboot")}
            else:   # (an entry without a default environment: as written by hand)
                entry["board"] = default_board("uboot")
            notes.append(f"bootloader: mapping {name!r}: its bootloader was used before: "
                         "U-Boot with the built-in settings")
            counts["used"] += 1
        else:
            counts["none"] += 1
    return counts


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
