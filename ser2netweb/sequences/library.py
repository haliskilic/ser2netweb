"""The console command library: saved commands and sequences at three levels, kept in
config.json's "console_library" (written only when it has something):

    "console_library": {
      "shared":   [item, ...],                 # every operator and admin; admins edit
      "mappings": {"<mapping id>": [item, ...]},   # that mapping's; operators edit
      "users":    {"<account name>": [item, ...]}  # one account's own (operators, admins)
    }

An item is a command or a sequence as model.py reads it, plus "id" (16 hex digits) and
"kind". Items are kept as they are stored: one this version can't use (written by a newer
one, edited by hand) stays, is listed with why it can't run (`problem`) and is written back
unchanged. Loading only fixes the shape (normalize: a part that is not a list or an object
is left out, an item without a usable id gets one), with a load note each.

Who may do what (the web layer checks it with `may_edit`):
  read and run   operators and admins (viewers can't type to a device, so they see none);
  shared         admins edit;
  mapping        operators and admins edit;
  personal       the account itself (an operator or admin; a personal access token acts
                 as its account; an admin-issued REST token and an open-access visitor
                 have none).
Every change goes through AppState.edit_config (state.write_config writes it).
"""
from __future__ import annotations

import copy
import re
import secrets
from typing import Any, Optional

from .model import ITEM_KINDS, SequenceError, parse_item

LEVELS = ("shared", "mapping", "personal")
ITEMS_PER_LIST_MAX = 200
_ID = re.compile(r"[0-9a-f]{16}")


def new_id() -> str:
    return secrets.token_hex(8)


def empty() -> dict[str, Any]:
    return {"shared": [], "mappings": {}, "users": {}}


def normalize(raw: Any, notes: list[str]) -> dict[str, Any]:
    """config.json's console_library in its shape (module docstring); what had to change
    goes to `notes`."""
    lib = empty()
    if raw is None:
        return lib
    if not isinstance(raw, dict):
        notes.append("console library: console_library is not an object, so it was ignored")
        return lib
    seen: set[str] = set()

    def items(value: Any, where: str) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            notes.append(f"console library: {where} is not a list, so it was left out")
            return []
        out = []
        for i, item in enumerate(value):
            if not isinstance(item, dict):
                notes.append(f"console library: {where}[{i}] is not an object, so it was "
                             "left out")
                continue
            item = dict(item)
            iid = item.get("id")
            if not (isinstance(iid, str) and _ID.fullmatch(iid)) or iid in seen:
                item["id"] = new_id()
                notes.append(f"console library: {where}[{i}] had no usable id: it is now "
                             f"{item['id']}")
            seen.add(item["id"])
            out.append(item)
        return out

    lib["shared"] = items(raw.get("shared", []), "shared")
    for key in ("mappings", "users"):
        part = raw.get(key, {})
        if not isinstance(part, dict):
            notes.append(f"console library: {key} is not an object, so it was left out")
            continue
        for name, value in part.items():
            if isinstance(name, str) and name:
                got = items(value, f"{key}[{name!r}]")
                if got:
                    lib[key][name] = got
    return lib


def to_raw(lib: dict[str, Any]) -> Optional[dict[str, Any]]:
    """What config.json gets (None: nothing to write): a copy (AppState.edit_config tells a
    change by comparing what it gets before and after)."""
    out: dict[str, Any] = {}
    if lib.get("shared"):
        out["shared"] = lib["shared"]
    for key in ("mappings", "users"):
        part = {k: v for k, v in (lib.get(key) or {}).items() if v}
        if part:
            out[key] = part
    return copy.deepcopy(out) if out else None


def prune(lib: dict[str, Any], mapping_ids: set[str], usernames: set[str]) -> bool:
    """Drop the lists of mappings and accounts that exist no more (a deleted account's
    commands must not reach an account made later under its name). Whether any went."""
    changed = False
    for key, alive in (("mappings", mapping_ids), ("users", usernames)):
        part = lib.get(key) or {}
        for name in [n for n in part if n not in alive]:
            del part[name]
            changed = True
    return changed


def copy_list(lib: dict[str, Any], source: str, target: str) -> int:
    """A copied mapping (the dashboard's Copy) gets the commands of the one it was copied
    from, as items of its own (new ids); the shared and personal lists are not touched.
    How many were copied."""
    items = (lib.get("mappings") or {}).get(source) or []
    if not items:
        return 0
    copies = []
    for item in items:
        dup = copy.deepcopy(item)
        dup["id"] = new_id()
        copies.append(dup)
    lib.setdefault("mappings", {})[target] = copies
    return len(copies)


def problem(item: dict[str, Any]) -> str:
    """Why `item` can't be used here ("" when it can)."""
    try:
        parse_item(item)
    except SequenceError as e:
        return str(e)
    return ""


def list_of(lib: dict[str, Any], level: str, key: str = "") -> list[dict[str, Any]]:
    """The items of a level (`key`: the mapping id or the account name), the stored list
    itself (changed in place by add / replace / remove)."""
    if level == "shared":
        return lib.setdefault("shared", [])
    part = lib.setdefault("mappings" if level == "mapping" else "users", {})
    return part.setdefault(key, [])


def find(lib: dict[str, Any], iid: str) -> Optional[tuple[str, str, dict[str, Any]]]:
    """(level, key, item) of the item with id `iid`, or None."""
    for item in lib.get("shared") or []:
        if item.get("id") == iid:
            return "shared", "", item
    for level, part in (("mapping", "mappings"), ("personal", "users")):
        for key, items in (lib.get(part) or {}).items():
            for item in items:
                if item.get("id") == iid:
                    return level, key, item
    return None


def may_edit(level: str, role_rank: int, account: str, key: str = "") -> bool:
    """May a caller of `role_rank` (config.ROLE_RANK) acting as `account` ("" for none)
    change the items of `level` (`key`: the account name of a personal list)?"""
    if level == "shared":
        return role_rank >= 3
    if level == "mapping":
        return role_rank >= 2
    return role_rank >= 2 and bool(account) and (not key or key == account)


def clean_item(raw: Any) -> dict[str, Any]:
    """An item from a request, checked (model.parse_item) and as stored: its JSON with
    "kind" (the "id" is the library's). Raises SequenceError."""
    parsed = parse_item(raw)
    out = parsed.to_dict()
    kind = raw.get("kind") if isinstance(raw, dict) else None
    out["kind"] = kind if kind in ITEM_KINDS else (
        "sequence" if "steps" in out else "command")
    return out


def view(item: dict[str, Any], level: str, key: str = "") -> dict[str, Any]:
    """An item as the API and the page show it: its JSON, its level (and the mapping's
    id), and `problem` when it can't be used."""
    out = dict(item)
    out["level"] = level
    if level == "mapping":
        out["mapping"] = key
    if why := problem(item):
        out["problem"] = why
    return out
