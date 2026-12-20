"""config.json's "bootenv" section (written only when it has something):

    "bootenv": {
      "profiles": {"<name>": profile, ...},            # profile.py
      "mappings": {"<mapping id>": {                    # a mapping's default environment
          "profile": "uboot-base", "values": {"ipaddr": "192.168.1.53"},
          "mode": "merge",                              # or exact: how it returns to it
          "ram_addr": "",                               # "" = the profile's
          "expect": {"serial#": "A1234"}},              # the board's identity, if given
      "boards": {"<mapping id>": {...}},                # its board (board.py, 3.8.0)
      "reset_queue": {"in_flight": 1, "gap_s": 1,       # the webhook resets' queue per
                      "wait_max_s": 300}}               # PDU (resetq.py; when not default)

"mappings" has 3.7's shape (a default environment only: an entry always names a
profile), so a release before 3.8.0 reads and edits it as before. A mapping's board is in
"boards" (board.py: why there), no entry meaning type none; a board of type none with
every built-in setting is written as {"type": "none"} (to_raw) — an admin's choice, which
a migration run again (board.migrate: after a downgrade, or by a build that still says
3.7) leaves alone.

Admins edit it (Settings-like: it is not part of the live / default layer of mappings,
ser2netweb/live.py): every change goes through AppState.edit_config and is written at
once. Loading only fixes the shape (normalize, with a load note each): a profile this
version can't read (a newer one's, a hand edit) is kept as it is, listed with `problem`
and never run; so is a board (the mapping's jobs are refused with why; its parts that are
no objects get the built-in ones: board.sanitized); a mapping's default naming a profile
that is gone stays and is reported when it is used. The defaults and boards of mappings
that are gone from the live and the saved configuration go in the same save (prune).
"""
from __future__ import annotations

import copy
import re
from typing import Any, Optional

from ..i18n import _
from ..sequences.model import SequenceError
from . import board as boardmod
from . import envtext
from .profile import NAME, parse_profile, ram_addr_ok, resolve_values
from .resetq import QUEUE_DEFAULTS, QUEUE_LIMITS, settings_of

DEFAULT_MODES = ("merge", "exact")
IDENTITY_KEYS = ("serial#", "ethaddr", "board", "board_name")
_MAPPING_ID = re.compile(r"[A-Za-z0-9_]{1,64}")


def empty() -> dict[str, Any]:
    return {"profiles": {}, "mappings": {}, "boards": {}}


def normalize(raw: Any, notes: list[str]) -> dict[str, Any]:
    """The section in its shape (module docstring); what had to change goes to `notes`."""
    out = empty()
    if raw is None:
        return out
    if not isinstance(raw, dict):
        notes.append("bootloader environment: bootenv is not an object, so it was ignored")
        return out
    profiles = raw.get("profiles", {})
    if isinstance(profiles, dict):
        for name, item in profiles.items():
            if not (isinstance(name, str) and NAME.fullmatch(name)) or not isinstance(item, dict):
                notes.append(f"bootloader environment: profile {str(name)[:40]!r} is not a "
                             "named object, so it was left out")
                continue
            out["profiles"][name] = copy.deepcopy(item)
    else:
        notes.append("bootloader environment: bootenv.profiles is not an object, so it "
                     "was left out")
    mappings = raw.get("mappings", {})
    if isinstance(mappings, dict):
        for mid, item in mappings.items():
            if not (isinstance(mid, str) and _MAPPING_ID.fullmatch(mid)) \
                    or not isinstance(item, dict) or not isinstance(item.get("profile"), str):
                notes.append(f"bootloader environment: the default environment of mapping "
                             f"{str(mid)[:40]!r} is not usable, so it was left out")
                continue
            out["mappings"][mid] = copy.deepcopy(item)
    else:
        notes.append("bootloader environment: bootenv.mappings is not an object, so it "
                     "was left out")
    boards = raw.get("boards", {})
    if isinstance(boards, dict):
        for mid, item in boards.items():
            if not (isinstance(mid, str) and _MAPPING_ID.fullmatch(mid)):
                notes.append(f"bootloader environment: board settings for {str(mid)[:40]!r} "
                             "(no mapping id) were left out")
                continue
            board = boardmod.sanitized(copy.deepcopy(item), mid, notes)
            if board is None:
                continue
            why = boardmod.problem(board)
            if why:
                notes.append(f"bootloader environment: the board settings of mapping "
                             f"{mid!r} can't be used here ({why}): they are kept as they "
                             "are, and no job runs on it")
                out["boards"][mid] = board
            else:   # (the defaults filled in, as an admin's change stores them)
                out["boards"][mid] = boardmod.parse_board(board, board)
    else:
        notes.append("bootloader environment: bootenv.boards is not an object, so it was "
                     "left out")
    queue = raw.get("reset_queue")
    if queue is not None:
        try:
            out["reset_queue"] = parse_reset_queue(queue)
        except SequenceError as e:
            out["reset_queue"] = settings_of(queue)
            notes.append(f"bootloader environment: bootenv.reset_queue: {e}; the default "
                         "is used there")
    return out


def reset_queue(section: dict[str, Any]) -> dict[str, float]:
    """The webhook resets' queue settings (resetq.py), the defaults filled in."""
    return settings_of(section.get("reset_queue"))


def parse_reset_queue(raw: Any, path: str = "reset_queue") -> dict[str, float]:
    """An admin's queue settings from JSON (a key left out: its default). Raises
    SequenceError."""
    if not isinstance(raw, dict):
        raise SequenceError(path, _("must be a JSON object"))
    unknown = sorted(set(raw) - set(QUEUE_DEFAULTS))
    if unknown:
        raise SequenceError(path, _("unknown fields: {0}").format(", ".join(unknown)))
    out = dict(QUEUE_DEFAULTS)
    for key, (low, high) in QUEUE_LIMITS.items():
        value = raw.get(key, QUEUE_DEFAULTS[key])
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or value != value or not low <= value <= high \
                or (key == "in_flight" and value != int(value)):
            raise SequenceError(f"{path}.{key}", _("must be a number from {0} to {1}").format(
                f"{low:g}", f"{high:g}"))
        out[key] = int(value) if key == "in_flight" else float(value)
    return out


def to_raw(section: dict[str, Any]) -> dict[str, Any]:
    """What config.json keeps ({} when there is nothing)."""
    out: dict[str, Any] = {}
    if section.get("profiles"):
        out["profiles"] = copy.deepcopy(section["profiles"])
    if section.get("mappings"):
        out["mappings"] = copy.deepcopy(section["mappings"])
    if section.get("boards"):   # (type none, all built in: so; the defaults filled at load)
        out["boards"] = {mid: ({"type": "none"} if boardmod.is_plain(b) else copy.deepcopy(b))
                         for mid, b in section["boards"].items()}
    if section.get("reset_queue") and reset_queue(section) != settings_of(None):
        out["reset_queue"] = dict(reset_queue(section))
    return out


def copy_entry(section: dict[str, Any], source: str, target: str) -> bool:
    """A copy of a mapping (its duplicate) gets its board (secrets included: they never
    leave the server) and its default environment's profile, mode and RAM address — not
    its values and identity, which are the other board's, nor the outlet of a reset
    webhook (its URLs and header line: the copy's job would switch the original board's
    power), so a webhook reset of a copy is none until an admin gives it its own outlet.
    Whether there was any."""
    copied = False
    entry = (section.get("mappings") or {}).get(source)
    if entry and entry.get("profile"):
        new: dict[str, Any] = {"profile": entry["profile"], "values": {},
                               "mode": entry.get("mode") or "merge"}
        if entry.get("ram_addr"):
            new["ram_addr"] = entry["ram_addr"]
        section.setdefault("mappings", {})[target] = new
        copied = True
    board = (section.get("boards") or {}).get(source)
    if isinstance(board, dict) and not boardmod.is_plain(board):
        board = copy.deepcopy(board)
        credentials = board.get("credentials")
        if isinstance(credentials, dict):
            for key in boardmod.OUTLET_SECRETS:
                if key in credentials:
                    credentials[key] = ""
        reset = board["options"].get("reset") if isinstance(board.get("options"), dict) \
            else None
        if isinstance(reset, dict) and reset.get("method") == "webhook":
            reset["method"] = "none"
        section.setdefault("boards", {})[target] = board
        copied = True
    return copied


def prune(section: dict[str, Any], mapping_ids: set[str]) -> None:
    """The defaults and boards of mappings that are gone."""
    for key in ("mappings", "boards"):
        part = section.get(key) or {}
        for mid in [m for m in part if m not in mapping_ids]:
            del part[mid]


def problem(item: dict[str, Any]) -> str:
    """Why a stored profile can't run here ("" when it can)."""
    try:
        parse_profile(item, item)
    except SequenceError as e:
        return str(e)
    return ""


def profile(section: dict[str, Any], name: str) -> Optional[dict[str, Any]]:
    return (section.get("profiles") or {}).get(name)


def normalized(item: dict[str, Any]) -> dict[str, Any]:
    """A stored profile with every option filled in (a hand-written one may leave some
    out), its secrets kept; as it is when it can't be read (problem() says why)."""
    try:
        return parse_profile(item, item)[0]
    except SequenceError:
        return item


def default_of(section: dict[str, Any], mid: str) -> Optional[dict[str, Any]]:
    """A mapping's default environment, None when it has none."""
    entry = (section.get("mappings") or {}).get(mid)
    if not entry or not entry.get("profile"):
        return None
    return entry


def type_problem(kind: str, item: dict[str, Any]) -> str:
    """Why the profile `item` can't run on a board of type `kind` ("" when it can): a
    profile of the other type (a custom one on a U-Boot board); on type none any can be
    named."""
    have = item.get("type") or "uboot"
    if kind == "none" or have == kind:
        return ""
    profiles = {"uboot": _("a U-Boot profile"),
                "custom": _("a profile for another bootloader")}
    boards = {"uboot": "U-Boot", "custom": _("another bootloader")}
    return _("this is {0}, and the bootloader of this mapping is {1}: use a profile of "
             "its type").format(profiles.get(have, have), boards.get(kind, kind))


def users_of(section: dict[str, Any], name: str) -> list[str]:
    """The mappings whose default environment is this profile."""
    return [mid for mid, d in (section.get("mappings") or {}).items()
            if d.get("profile") == name]


def parse_default(raw: Any, section: dict[str, Any], path: str = "") -> dict[str, Any]:
    """A mapping's default environment from its JSON (module docstring). Raises
    SequenceError."""
    if not isinstance(raw, dict):
        raise SequenceError(path or "default", _("must be a JSON object"))
    p = f"{path}." if path else ""
    unknown = sorted(set(raw) - {"profile", "values", "mode", "ram_addr", "expect"})
    if unknown:
        raise SequenceError(path or "default", _("unknown fields: {0}").format(
            ", ".join(unknown)))
    name = raw.get("profile")
    item = profile(section, name) if isinstance(name, str) else None
    if item is None:
        raise SequenceError(f"{p}profile", _("no profile has this name"))
    if problem(item):
        raise SequenceError(f"{p}profile", _("this profile can't be used here: {0}").format(
            problem(item)))
    values = resolve_values(item, raw.get("values"), f"{p}values")
    mode = raw.get("mode") or "merge"
    if mode not in DEFAULT_MODES:
        raise SequenceError(f"{p}mode", _("must be one of {0}").format(", ".join(DEFAULT_MODES)))
    ram = raw.get("ram_addr") or ""
    if not isinstance(ram, str) or (ram and not ram_addr_ok(ram.strip())):
        raise SequenceError(f"{p}ram_addr", _("must be a hex address (such as 0x82000000) or "
                                              "a variable (such as ${loadaddr})"))
    expect = raw.get("expect") or {}
    if not isinstance(expect, dict) or set(expect) - set(IDENTITY_KEYS) or not all(
            isinstance(v, str) and 0 < len(v) <= 128 and not envtext.has_control(v)
            for v in expect.values()):
        raise SequenceError(f"{p}expect", _("must be an object of {0} values").format(
            ", ".join(IDENTITY_KEYS)))
    given = {k: v for k, v in (raw.get("values") or {}).items() if v not in (None, "")} \
        if isinstance(raw.get("values"), dict) else {}
    out: dict[str, Any] = {"profile": name, "values": {k: values[k] for k in given},
                           "mode": mode}
    if ram.strip():
        out["ram_addr"] = ram.strip()
    if expect:
        out["expect"] = dict(expect)
    return out
