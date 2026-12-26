"""A mapping's bootloader in the change history (ser2netweb/changes.py, 3.9.0): its board
(config.json's bootenv.boards.<mapping id>, board.py) and its default environment
(bootenv.mappings.<mapping id>, section.py) are part of the mapping there, as they are on
its form.

**In a difference** they are the mapping's settings under "bootloader" (of_version gives
each mapping's, by id):

    bootloader.type                       none | uboot | custom
    bootloader.options.<option>           board.BOARD_OPTIONS: prompt, reset.method, ...
    bootloader.custom.<template>          the custom templates
    bootloader.credentials                the secrets (stop string, Linux password, the
                                          webhooks' URLs and header): one masked value
    bootloader.default.profile, .mode, .ram_addr, .values.<name>, .expect.<name>
                                          the default environment (none: left out)

A mapping without a board has type none with the built-in settings (a board of type none
written as {"type": "none"} too: section.to_raw), as one added or removed is compared
with. The rest of the section (the profiles, the reset queue: rest()) is the settings
section "bootenv", "Bootloader profiles".

**Restore** (plan, apply): an admin's restore of a mapping puts its board and default
environment back as the version has them (type none and no default included). The
secrets are never the version's: the current board's stay as they are, and the ones the
version had set that are empty now are named (Plan.secrets_missing); a webhook reset whose
URLs are not set now comes back as none (Plan.reset_none: it could not run, as
section.copy_entry leaves a copy's) - both only of board settings that come back or are
the same already. Each part on its own: the version's board settings
that can't be used here (board.problem: a newer release's, a hand edit; their regular
expressions refused) stay as they are now (Plan.problem); its default environment is
checked as its PUT checks it (section.parse_default, its profile's type against the
board the mapping has after the restore) and stays as it is now when that fails
(Plan.default_problem) - but one whose profile is gone is restored as it is (as loading
keeps it: a job that uses it says why; Plan.profile_missing). An operator's restore
leaves the bootloader as it is (Plan.reason admin_only) when an admin's would change it;
else it tells what an admin's would (the same already, or left). Pure: the caller checks
the board's regular expressions (service.probe_board), writes the section (AppState.
edit_config) and audits.
"""
from __future__ import annotations

import copy
import dataclasses
from typing import Any, Optional

from ..sequences.model import SequenceError
from . import board as boardmod
from . import section as sect
from .profile import CREDENTIALS

# the part of a mapping's settings in the change history
PATH = "bootloader"
# the parts of the bootenv section that are the mappings' (by id): not the section's own
MAPPING_PARTS = ("boards", "mappings")
# what a restore does to the bootloader (Plan.status)
RESTORED, SAME, LEFT, NONE = "restored", "same", "left", "none"
# why it is left (Plan.reason)
ADMIN_ONLY, INVALID = "admin_only", "invalid"


def _part(section: Any, key: str) -> dict[str, Any]:
    part = section.get(key) if isinstance(section, dict) else None
    return part if isinstance(part, dict) else {}


def filled(raw: Any) -> dict[str, Any]:
    """A stored board with every setting, as the change history compares it: none (no
    board) is type none with the built-in settings; one written as {"type": "none"}
    (section.to_raw) is that too; one this version can't read stays as it is."""
    if not isinstance(raw, dict):
        return boardmod.default_board("none")
    if all(k in raw for k in boardmod.FIELDS) or boardmod.problem(raw):
        return raw
    return boardmod.parse_board(raw, raw)


def _default(section: Any, mid: str) -> Optional[dict[str, Any]]:
    entry = _part(section, "mappings").get(mid)
    return entry if isinstance(entry, dict) and isinstance(entry.get("profile"), str) \
        and entry.get("profile") else None


def of_section(section: Any, mid: str) -> dict[str, Any]:
    """A mapping's bootloader in a bootenv section: its board's fields (filled), with
    "default" when it has a default environment. Read it, never change it."""
    out = dict(filled(_part(section, "boards").get(mid)))
    default = _default(section, mid)
    if default is not None:
        out["default"] = default
    return out


def of_version(d: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each mapping's bootloader in a version's settings (changes.full / normalized), by
    the ids its boards and default environments have (whether or not its mappings do: a
    mapping that was only live has its board in config.json already)."""
    section = d.get("bootenv")
    ids = [*_part(section, "boards"), *_part(section, "mappings")]
    return {mid: of_section(section, mid) for mid in dict.fromkeys(ids)
            if isinstance(mid, str)}


def none() -> dict[str, Any]:
    """The bootloader of a mapping without one (an added or removed mapping is compared
    with it)."""
    return boardmod.default_board("none")


def rest(section: Any) -> Any:
    """The bootenv section without its mappings' parts (the settings section "bootenv":
    the profiles, the reset queue)."""
    if not isinstance(section, dict):
        return section
    return {k: v for k, v in section.items() if k not in MAPPING_PARTS}


# ------------------------------------------------------------------ restore
@dataclasses.dataclass
class Plan:
    """What a restore of a mapping from a version does to its bootloader (plan()). Its
    two parts, the board settings and the default environment, each come back, stay as
    they are (the same already) or are left (`problem`, `default_problem`: why the
    version's can't be used now)."""
    status: str                          # RESTORED | SAME | LEFT | NONE
    reason: str = ""                     # LEFT: ADMIN_ONLY | INVALID (every part left so)
    problem: str = ""                    # the board settings left: why the version's can't
    default_problem: str = ""            # the default environment left: why     (be used)
    board: Optional[dict[str, Any]] = None    # bootenv.boards.<id> after it (None: none)
    default: Optional[dict[str, Any]] = None  # bootenv.mappings.<id> after it (None: none)
    # "credentials.<name>": set in the version, empty now (never taken from the version)
    secrets_missing: list[str] = dataclasses.field(default_factory=list)
    reset_none: bool = False             # its webhook reset has no URLs now: none
    profile_missing: str = ""            # the restored default environment's profile, gone

    def to_json(self) -> dict[str, Any]:
        """The REST API's fields (POST /config/restore): "bootloader" and, when they say
        something, the others."""
        out: dict[str, Any] = {"bootloader": self.status}
        if self.status == LEFT:
            out["bootloader_left_reason"] = self.reason
        if self.problem:
            out["bootloader_problem"] = self.problem
        if self.default_problem:
            out["bootloader_default_problem"] = self.default_problem
        if self.secrets_missing:
            out["bootloader_secrets_missing"] = list(self.secrets_missing)
        if self.reset_none:
            out["bootloader_reset_none"] = True
        if self.profile_missing:
            out["bootloader_profile_missing"] = self.profile_missing
        return out


def _bare(board: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in board.items() if k != "credentials"}


def _is_none(board: dict[str, Any], default: Optional[dict[str, Any]]) -> bool:
    """No bootloader: type none, the built-in settings, no default environment (secrets
    don't count)."""
    return default is None and _bare(board) == _bare(none())


def _stored(board: dict[str, Any]) -> Optional[dict[str, Any]]:
    """What bootenv.boards keeps for a board: none for type none with every built-in
    setting and no secret (as no board)."""
    return None if boardmod.is_plain(board) else board


def plan(version: Any, current: Any, mid: str, admin: bool,
         problem: str = "") -> Plan:
    """What a restore of mapping `mid` does to its bootloader: `version` the version's
    bootenv section, `current` the one there is now, `admin` whether the caller may
    change it (a real admin), `problem` why the version's board can't be saved (its
    regular expressions: service.probe_board, checked by the caller). An operator gets
    what an admin's restore would do when that changes nothing (same, or left because the
    version's can't be used), else left (admin_only). See the module doc."""
    v_board = filled(_part(version, "boards").get(mid))
    v_default = _default(version, mid)
    now_raw = _part(current, "boards").get(mid)
    c_board = filled(now_raw)
    c_default = _default(current, mid)
    if _is_none(v_board, v_default) and _is_none(c_board, c_default):
        return Plan(NONE)
    out = _admin_plan(v_board, v_default, now_raw, c_board, c_default, current, problem)
    if not admin and out.status == RESTORED:
        return Plan(LEFT, ADMIN_ONLY)
    return out


def _admin_plan(v_board: dict[str, Any], v_default: Optional[dict[str, Any]], now_raw: Any,
                c_board: dict[str, Any], c_default: Optional[dict[str, Any]], current: Any,
                problem: str) -> Plan:
    """plan()'s for an admin: the board settings, then the default environment checked
    against the board the mapping has after it (as its PUT checks it)."""
    stored = c_board.get("credentials")
    creds = {k: v for k, v in (stored if isinstance(stored, dict) else {}).items()
             if k in CREDENTIALS and isinstance(v, str)}
    had = v_board.get("credentials")
    had = had if isinstance(had, dict) else {}
    before = _stored(c_board) if isinstance(now_raw, dict) else None
    out = Plan(SAME, board=before, default=c_default)
    out.secrets_missing = [f"credentials.{k}" for k in CREDENTIALS
                           if had.get(k) and not creds.get(k)]
    kind = boardmod.kind_of(c_board)   # (the board's type after it)
    if _bare(v_board) != _bare(c_board):
        why = problem or boardmod.problem(v_board)
        board = None
        if not why:
            body = {"type": v_board.get("type"),
                    "options": copy.deepcopy(v_board.get("options")),
                    "custom": copy.deepcopy(v_board.get("custom")),
                    "credentials": {k: creds.get(k, "") for k in CREDENTIALS}}
            reset = body["options"].get("reset") if isinstance(body["options"], dict) \
                else None
            if isinstance(reset, dict) and reset.get("method") == "webhook":
                needed = (("webhook_off_url", "webhook_on_url")
                          if reset.get("webhook_mode") == "two_step" else ("webhook_url",))
                if not all(creds.get(k) for k in needed):
                    reset["method"] = "none"
                    out.reset_none = True
            try:
                board = boardmod.parse_board(body, body, PATH)   # (the secrets: stored ones)
            except SequenceError as e:
                why = str(e)
        if why or board is None:   # (left: what it would lack is no matter now)
            out.problem = why
            out.secrets_missing, out.reset_none = [], False
        else:
            out.board, kind = _stored(board), board["type"]
    if v_default != c_default:
        profiles = _part(current, "profiles")
        if v_default is None:
            out.default = None
        elif v_default["profile"] not in profiles:   # (kept as it is: reported when used)
            out.default = copy.deepcopy(v_default)
            out.profile_missing = v_default["profile"]
        else:   # (as its PUT checks it, against the board it has after this)
            try:
                default = sect.parse_default(v_default, current if isinstance(current, dict)
                                             else {})
                why = sect.type_problem(kind, profiles[v_default["profile"]])
                if why:
                    raise SequenceError("profile", why)
                out.default = default
            except SequenceError as e:
                out.default_problem = str(e)
    if out.board != before or out.default != c_default:
        out.status = RESTORED
    elif out.problem or out.default_problem:
        out.status, out.reason = LEFT, INVALID
    return out


def apply(section: dict[str, Any], mid: str, p: Plan) -> None:
    """Write a plan's board and default environment into the bootenv section (under
    AppState.edit_config: config.json is saved at once)."""
    if p.status != RESTORED:
        return
    boards = section.setdefault("boards", {})
    defaults = section.setdefault("mappings", {})
    if p.board is None:
        boards.pop(mid, None)
    else:
        boards[mid] = copy.deepcopy(p.board)
    if p.default is None:
        defaults.pop(mid, None)
    else:
        defaults[mid] = copy.deepcopy(p.default)


def audit_text(p: Plan) -> str:
    """The restore's audit detail of the bootloader (English, as the audit log is)."""
    board = p.board or none()
    text = f"{board.get('type')}"
    reset = (board.get("options") or {}).get("reset") if isinstance(board, dict) else None
    if isinstance(reset, dict):
        text += f", reset {reset.get('method')}"
    if p.default is not None:
        text += f", default “{p.default.get('profile')}”"
    return text
