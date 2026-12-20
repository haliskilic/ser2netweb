"""A mapping's bootloader settings for the tests (3.8.0, #251: ser2netweb/bootenv/board.py).

Since 3.8.0 a mapping without them has no bootloader (every job on it is refused), and
the connection settings — prompt, reset, autoboot stop, pacing, Linux login, the custom
templates and the secrets — are the mapping's board's, not the applied profile's:

    cfg["bootenv"] = {"profiles": {...}, "mappings": entries(["m1", "m2"], options=FAST)}
    set_board(state, "m1", options={"reset": {"method": "dtr"}})   # a running state

`split` turns a profile written as 3.7 had it (board settings inside) into the profile
and the board settings it held.
"""
from __future__ import annotations

import copy
from typing import Any, Optional

from ser2netweb.bootenv import board as boardmod
from ser2netweb.bootenv.profile import BOARD_OPTIONS


def board(kind: str = "uboot", options: Optional[dict] = None,
          credentials: Optional[dict] = None, custom: Optional[dict] = None) -> dict:
    """A board's settings, checked and filled in (board.parse_board)."""
    return boardmod.parse_board({"type": kind, "options": copy.deepcopy(options or {}),
                                 "credentials": dict(credentials or {}),
                                 "custom": copy.deepcopy(custom or {})})


def entries(mids, kind: str = "uboot", **kw: Any) -> dict:
    """config.json's bootenv.mappings: each mapping a board of `kind`, no default."""
    return {mid: {"profile": "", "board": board(kind, **kw)} for mid in mids}


def set_board(state: Any, mid: str, kind: str = "uboot", **kw: Any) -> dict:
    """Give the mapping `mid` of a running state its board (in memory, as an admin's PUT
    leaves it); its default environment stays."""
    maps = state.config.bootenv.setdefault("mappings", {})
    entry = maps.setdefault(mid, {"profile": ""})
    entry["board"] = board(kind, **kw)
    return entry["board"]


def split(raw: dict) -> tuple[dict, dict]:
    """A profile as 3.7 wrote it -> (the profile without its board settings, those
    settings as a board of the profile's type)."""
    prof = copy.deepcopy(raw)
    options = prof.get("options") or {}
    brd = {"type": prof.get("type") or "uboot",
           "options": {k: options.pop(k) for k in list(options) if k in BOARD_OPTIONS},
           "credentials": prof.pop("credentials", None) or {},
           "custom": prof.pop("custom", None) or {}}
    if prof.get("type") == "custom" and brd["custom"]:
        prof["custom"] = {}
    return prof, brd


def board_of(raw: dict) -> dict:
    """The board a 3.7 profile's settings describe, checked (split's second half)."""
    _prof, brd = split(raw)
    return board(brd["type"], brd["options"], brd["credentials"], brd["custom"])
