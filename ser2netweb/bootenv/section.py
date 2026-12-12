"""config.json's "bootenv" section (written only when it has something):

    "bootenv": {
      "profiles": {"<name>": profile, ...},            # profile.py
      "mappings": {"<mapping id>": {                    # a mapping's default environment
          "profile": "uboot-base", "values": {"ipaddr": "192.168.1.53"},
          "mode": "merge",                              # or exact: how it returns to it
          "ram_addr": "",                               # "" = the profile's
          "expect": {"serial#": "A1234"}}}}             # the board's identity, if given

Admins edit it (Settings-like: it is not part of the live / default layer of mappings,
ser2netweb/live.py): every change goes through AppState.edit_config and is written at
once. Loading only fixes the shape (normalize, with a load note each): a profile this
version can't read (a newer one's, a hand edit) is kept as it is, listed with `problem`
and never run; a mapping's default naming a profile that is gone stays and is reported
when it is used. The defaults of mappings that are gone from the live and the saved
configuration go in the same save (prune).
"""
from __future__ import annotations

import copy
import re
from typing import Any, Optional

from ..i18n import _
from ..sequences.model import SequenceError
from . import envtext
from .profile import NAME, parse_profile, ram_addr_ok, resolve_values

DEFAULT_MODES = ("merge", "exact")
IDENTITY_KEYS = ("serial#", "ethaddr", "board", "board_name")
_MAPPING_ID = re.compile(r"[A-Za-z0-9_]{1,64}")


def empty() -> dict[str, Any]:
    return {"profiles": {}, "mappings": {}}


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
    return out


def to_raw(section: dict[str, Any]) -> dict[str, Any]:
    """What config.json keeps ({} when there is nothing)."""
    out: dict[str, Any] = {}
    if section.get("profiles"):
        out["profiles"] = copy.deepcopy(section["profiles"])
    if section.get("mappings"):
        out["mappings"] = copy.deepcopy(section["mappings"])
    return out


def prune(section: dict[str, Any], mapping_ids: set[str]) -> None:
    """The defaults of mappings that are gone."""
    maps = section.get("mappings") or {}
    for mid in [m for m in maps if m not in mapping_ids]:
        del maps[mid]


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
