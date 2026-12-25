"""A mapping's bootloader in a mappings export and in an import (3.9.0).

**Export** (Settings → Mappings export / import): when an exported mapping has a
bootloader — a board other than type none with the built-in settings (board.is_plain), or
a default environment — the file gets a "bootenv" key shaped as config.json's section
(section.py), with those mappings only and the profiles their default environments name:

    "bootenv": {
      "boards":   {"<mapping id>": board},    # board.py; its credentials REDACTED when
                                              # set, else "": which secrets the board had,
                                              # never their values
      "mappings": {"<mapping id>": default},  # its default environment as stored
      "profiles": {"<name>": profile}}        # what an apply writes (proper): its type,
                                              # description, variables, parameters and
                                              # profile.PROFILE_ONLY options — not the
                                              # board settings and secrets a 3.7 profile kept

A file none of whose mappings has a bootloader has no such key, as before 3.9.0. Importers
before 3.9.0 read only "mappings" and "can_buses" of a file: they ignore it.

**Import** (importer.py: an export, a config.json, a configuration backup's "only its
mappings"). Whether a file speaks about bootloaders decides what a mapping it has nothing
for gets:

  * an export with a "bootenv" part about its mappings (3.9.0 or later), and a config.json
    written by 3.8.0 or later (whose section says how each of its mappings is) speak: each
    of their mappings gets its bootloader as the file has it — no board there: type none,
    no default environment there: none — as Change history's "Restore as it was" does;
  * a config.json written before 3.8.0 is read as such a start reads it
    (config.migrate_boards, the importer's part): it speaks about the mappings that got a
    board or have a default environment, and says nothing about the others;
  * a file without such a part (an export of an older release, or of mappings that have
    no bootloader; a classic ser2net file) says nothing: each mapping keeps its own.

read() takes the part of the file, each board checked as an admin's edit is (without its
secrets), each default environment's shape, each profile those name as an added one is; a
part that can't be used is noted in its mapping's row and left out — that part of the
mapping stays as it is stored, never wiped. plan() works out against the section as it is
what the import makes of it, by the id the import gives each mapping (an update keeps the
existing id):

  * credentials never come from a file: the board keeps the ones stored under that id (a
    mapping updated in place: its own; a new one: none). The secrets the file's board had
    set that are empty then are named (missing), and a webhook reset without its URLs is
    set to none, as a Copy's is (section.copy_entry);
  * a profile the file brings is added when none has its name and a default environment
    the import applies names it (at most PROFILES_MAX profiles: those beyond are not added,
    and the defaults that name them are left out); one of that name with the same content
    (proper) is left as it is; one with other content too, and the default environments
    use it — their rows say so;
  * a default environment that can't be used with the profile it then names (a value that
    is no parameter of it, the other bootloader type of the board the mapping ends up
    with), or whose profile is in neither, is left out, with why: the mapping keeps the one
    it has.

apply() writes what changes into the section (in place: AppState.edit_config, one save with
the import); an outcome that changes nothing stored is not counted as imported. Only an
admin's import applies it (the web layer; an operator's leaves the file's part out and
says so). Pure but for the texts (i18n).
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any, Optional

from ..i18n import _
from ..sequences.model import SequenceError
from . import board as boardmod
from . import section as sect
from .profile import (CREDENTIALS, NAME, PARAMS_MAX, PROFILE_ONLY, PROFILES_MAX,
                      check_webhook, parse_credentials, parse_profile)

# the parts of a stored profile an apply uses (proper); the rest is a 3.7 profile's board
_PROFILE_KEYS = ("type", "description", "vars", "text", "format", "params")
# the longest reason a preview note gives (a crafted file's list of unknown names: cut)
REASON_MAX = 300


def secret_labels() -> dict[str, str]:
    """The board's secret fields as the mapping form names them."""
    return {"stop_string": _("Autoboot stop string (AUTOBOOT_KEYED)"),
            "login_password": _("Linux login password (method C)"),
            "webhook_url": _("Reset webhook URL"),
            "webhook_off_url": _("Power-off webhook URL (two steps)"),
            "webhook_on_url": _("Power-on webhook URL (two steps)"),
            "webhook_header": _("Reset webhook header line")}


def kind_label(kind: str) -> str:
    return {"uboot": "U-Boot", "custom": _("other")}.get(kind, _("none"))


def short(text: Any, most: int = REASON_MAX) -> str:
    """A reason as a note shows it, at most about `most` characters: a long list of names
    (a crafted file's unknown fields or values) cut after a name, with how many more."""
    text = str(text)
    if len(text) <= most:
        return text
    head = text[:most]
    cut = head.rfind(", ")
    if cut > most // 2:
        more = text[cut + 2:].count(", ") + 1
        return head[:cut] + " " + _("and {0} more").format(more)
    return head[:most - 1] + "…"


class RowNote(str):
    """A warning about one mapping of the file: importer.ImportPlan.split_warnings shows it
    in that mapping's row (`mapping`: its position; `detail`: the text without its name),
    as the classic ser2net import's notes are."""
    mapping: Optional[int] = None
    detail: str = ""
    security: bool = False


def _row_note(i: int, full: str, detail: str) -> RowNote:
    note = RowNote(full)
    note.mapping, note.detail = i, detail
    return note


# ------------------------------------------------------------------ profiles
def _proper_raw(item: Any) -> dict[str, Any]:
    """What a stored profile says that an apply uses (its 3.7 board settings and secrets
    left out), as JSON a profile is read from."""
    if not isinstance(item, dict):
        return {}
    out = {k: copy.deepcopy(item[k]) for k in _PROFILE_KEYS if k in item}
    options = item.get("options")
    if isinstance(options, dict):
        out["options"] = {k: copy.deepcopy(v) for k, v in options.items() if k in PROFILE_ONLY}
    return out


def proper(item: dict[str, Any]) -> dict[str, Any]:
    """A stored profile's content that counts (what an apply writes): its type,
    description, variables, parameters and PROFILE_ONLY options, every option filled in;
    as far as it can be read when it can't be (section.problem)."""
    if sect.problem(item):
        return _proper_raw(item)
    full = sect.normalized(item)
    return {"type": full["type"], "description": full["description"], "vars": full["vars"],
            "params": full["params"],
            "options": {k: full["options"][k] for k in PROFILE_ONLY}}


def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Two profiles with the same content (proper; the variables' order counts)."""
    return json.dumps(proper(a), default=str) == json.dumps(proper(b), default=str)


# ------------------------------------------------------------------ export
def _plain(raw: Any) -> bool:
    """A stored board that is no bootloader: type none with every built-in setting, its
    secrets aside."""
    if not isinstance(raw, dict):
        return True
    return boardmod.is_plain({**raw, "credentials": {k: "" for k in CREDENTIALS}})


def export_part(section: dict[str, Any], mapping_ids: list[str]) -> Optional[dict[str, Any]]:
    """The "bootenv" key of an export of these mappings (module docstring); None when none
    of them has a bootloader."""
    boards: dict[str, Any] = {}
    defaults: dict[str, Any] = {}
    for mid in mapping_ids:
        raw = (section.get("boards") or {}).get(mid)
        if isinstance(raw, dict) and not _plain(raw):
            boards[mid] = boardmod.view(raw)   # (credentials: REDACTED when set)
        d = sect.default_of(section, mid)
        if d is not None:
            defaults[mid] = copy.deepcopy(d)
    if not boards and not defaults:
        return None
    names = list(dict.fromkeys(d["profile"] for d in defaults.values()))
    profiles = {n: proper(item) for n in names
                if isinstance(item := sect.profile(section, n), dict)}
    out: dict[str, Any] = {}
    if boards:
        out["boards"] = boards
    if defaults:
        out["mappings"] = defaults
    if profiles:
        out["profiles"] = profiles
    return out


# ------------------------------------------------------------------ the file's part
@dataclass
class Entry:
    """One mapping's bootloader in a file that speaks about it (no board: type none; no
    default environment: none)."""
    board: Optional[dict[str, Any]] = None    # parsed, its credentials all "" (None: none)
    secrets: list[str] = field(default_factory=list)   # the credentials it had set
    default: Optional[dict[str, Any]] = None  # its default environment as the file has it
    # the file's board / default environment can't be used here: that part stays as it is
    board_bad: bool = False
    default_bad: bool = False

    def says(self) -> bool:
        """Has the file a bootloader for it (a board, a default environment, one of them
        that can't be used)?"""
        return self.board is not None or self.default is not None or self.board_bad \
            or self.default_bad


@dataclass
class FilePart:
    """The bootloader part of an import file (read)."""
    # per mapping of the file: None — the file says nothing about its bootloader (it keeps
    # its own); an Entry — the file's, as it is
    entries: list[Optional[Entry]]
    # the profiles its default environments name: the stored form of the file's (None: the
    # file's can't be used here, or it has none of that name)
    profiles: dict[str, Optional[dict[str, Any]]] = field(default_factory=dict)

    def count(self) -> int:
        """The file's mappings it has a bootloader for."""
        return sum(1 for e in self.entries if e is not None and e.says())


def _read_board(raw: Any) -> tuple[Optional[dict[str, Any]], list[str]]:
    """A board of a file without its secrets (checked as an admin's edit is; a webhook
    reset's check of its URLs aside) and the secrets it had set. Raises SequenceError."""
    if not isinstance(raw, dict):
        raise SequenceError("bootloader", _("must be a JSON object"))
    creds = raw.get("credentials")
    secrets = [k for k in CREDENTIALS
               if isinstance(creds, dict) and isinstance(creds.get(k), str) and creds[k]]
    body = copy.deepcopy({k: v for k, v in raw.items() if k != "credentials"})
    options = body.get("options")
    reset = options.get("reset") if isinstance(options, dict) else None
    webhook = False
    if isinstance(reset, dict) and reset.get("method") == "webhook":
        reset["method"], webhook = "none", True   # (its URLs are secrets: checked when
        #                                            they are there)
    board = boardmod.parse_board(body, None, "bootloader")
    if webhook:
        board["options"]["reset"]["method"] = "webhook"
    if boardmod.is_plain(board):
        return None, []
    return board, secrets


def _default_shape(d: Any) -> bool:
    """A default environment of a file that can be read: an object naming a profile (a
    valid name), with at most PARAMS_MAX values (a profile has no more parameters)."""
    if not isinstance(d, dict) or not isinstance(d.get("profile"), str) \
            or not NAME.fullmatch(d["profile"]):
        return False
    values = d.get("values")
    return values is None or (isinstance(values, dict) and len(values) <= PARAMS_MAX)


def read(raw: Any, ids: list[str], names: list[str], warnings: list[str],
         says: Optional[set[str]] = None) -> Optional[FilePart]:
    """The bootloader part of a file that speaks about bootloaders (module docstring;
    `raw`: its "bootenv", {} for none at all; `ids` / `names`: its mappings' as they were
    read; `says`: the ids it speaks about, None for all). A part that can't be used gets a
    warning in its mapping's row and is left out. None when it speaks about none of them."""
    if not isinstance(raw, dict):
        warnings.append(_("The file’s bootloader settings (bootenv) can’t be read, so they "
                          "are left out: the mappings keep their own."))
        return None

    bad: set[str] = set()

    def part(key: str) -> dict[str, Any]:
        value = raw.get(key)
        if value is None or isinstance(value, dict):
            return value or {}
        bad.add(key)   # (no object: what it would say is unknown — nothing is wiped)
        warnings.append(_("The file’s bootloader settings can’t be read ({0} is not a JSON "
                          "object), so that part is left out: the mappings keep theirs.").format(
            f"bootenv.{key}"))
        return {}
    boards, defaults, profiles = part("boards"), part("mappings"), part("profiles")
    entries: list[Optional[Entry]] = []
    for i, (mid, name) in enumerate(zip(ids, names, strict=True), 1):
        if says is not None and mid not in says:
            entries.append(None)
            continue
        entry = Entry(board_bad="boards" in bad, default_bad="mappings" in bad)
        if mid in boards:
            try:
                entry.board, entry.secrets = _read_board(boards[mid])
            except SequenceError as e:
                entry.board_bad = True
                why = short(e)
                warnings.append(_row_note(
                    i - 1, _("Mapping #{0} ({1}): its bootloader settings in the file can’t "
                             "be used here ({2}); it keeps the ones it has.").format(i, name, why),
                    _("Its bootloader settings in the file can’t be used here ({0}); it keeps "
                      "the ones it has.").format(why)))
        if mid in defaults:
            d = defaults[mid]
            if _default_shape(d):
                entry.default = copy.deepcopy(d)
            else:
                entry.default_bad = True
                warnings.append(_row_note(
                    i - 1, _("Mapping #{0} ({1}): its default environment in the file can’t "
                             "be read; it keeps the one it has.").format(i, name),
                    _("Its default environment in the file can’t be read; it keeps the one "
                      "it has.")))
        entries.append(entry)
    if all(e is None for e in entries):
        return None
    out = FilePart(entries)
    for name in dict.fromkeys(e.default["profile"] for e in entries
                              if e is not None and e.default is not None):
        item = profiles.get(name)
        if item is None:
            out.profiles[name] = None
            continue
        try:
            out.profiles[name] = parse_profile(_proper_raw(item), None)[0]
        except SequenceError as e:
            out.profiles[name] = None
            warnings.append(_("Profile “{0}” of the file can’t be used here ({1}), so it "
                              "is left out.").format(name, short(e)))
    return out


# ------------------------------------------------------------------ the plan
@dataclass
class Outcome:
    """What an import does to one mapping's bootloader (plan)."""
    kind: str = "none"           # its type after the import
    profile: str = ""            # its default environment's profile after ("" none)
    # file: the file's (as it has it); kept: the file says nothing about bootloaders, the
    # stored one stays; left: the file's is left out (an operator's import); none: a new
    # mapping the file says nothing about
    source: str = "none"
    left_out: list[str] = field(default_factory=list)  # the file's parts that can't be used
    missing: list[str] = field(default_factory=list)   # secrets to fill in (credential keys)
    notes: list[str] = field(default_factory=list)
    changes: list[dict[str, Any]] = field(default_factory=list)   # (an existing mapping's)
    board: Optional[dict[str, Any]] = None    # to store (None: the stored one stays)
    default: Optional[dict[str, Any]] = None  # after the import (None: none)
    default_changed: bool = False             # ... another than the stored one (to store)
    changed: bool = False        # it changes the stored board or default environment

    def view(self) -> dict[str, Any]:
        """As a preview row (and the REST API's import answer) shows it."""
        return {"type": self.kind, "profile": self.profile, "from": self.source,
                "left_out": list(self.left_out), "changed": self.changed,
                "secrets_missing": list(self.missing)}


@dataclass
class Plan:
    outcomes: list[Outcome]                   # per mapping of the file
    rids: list[str]                           # the id each gets
    profiles_added: dict[str, dict[str, Any]] = field(default_factory=dict)
    # same name, other content: kept, and a default environment it applies names it
    profiles_kept: list[str] = field(default_factory=list)

    def changed(self) -> list[int]:
        """The positions of the mappings whose stored bootloader the import changes."""
        return [i for i, o in enumerate(self.outcomes) if o.changed]


def _secrets_of(stored: dict[str, Any]) -> dict[str, str]:
    """The secrets a board stored under a mapping's id keeps through an import: each that
    can be used (one that can't — a hand edit — is not kept, as board.readable does)."""
    given = stored.get("credentials")
    given = given if isinstance(given, dict) else {}
    out = {}
    for k in CREDENTIALS:
        value = given.get(k)
        one = {k: value if isinstance(value, str) else ""}
        try:
            out[k] = parse_credentials(one, one)[k]
        except SequenceError:
            out[k] = ""
    return out


def _stored(section: dict[str, Any], mid: str) -> tuple[str, str]:
    """(type, its default's profile) of the bootloader stored under a mapping id."""
    d = sect.default_of(section, mid)
    return boardmod.kind_of(boardmod.of(section, mid)), (d or {}).get("profile", "")


def _changes(section: dict[str, Any], mid: str, out: Outcome) -> list[dict[str, Any]]:
    """What the import changes of an existing mapping's bootloader, as a preview row lists
    a mapping's changes ({what, before, after})."""
    old_board = boardmod.of(section, mid)
    new_board = out.board if out.board is not None else old_board
    old_kind, old_profile = _stored(section, mid)
    rows = []
    if old_kind != out.kind:
        rows.append((_("Bootloader"), kind_label(old_kind), kind_label(out.kind)))
    elif {k: v for k, v in old_board.items() if k != "credentials"} != \
            {k: v for k, v in new_board.items() if k != "credentials"}:
        rows.append((_("Bootloader"), kind_label(old_kind),
                     _("{0}, the file’s settings").format(kind_label(out.kind))))
    old_default = _normal(section, sect.default_of(section, mid))
    if old_profile != out.profile:
        rows.append((_("Default environment"), old_profile or "—", out.profile or "—"))
    elif out.default is not None and old_default != out.default:
        rows.append((_("Default environment"), old_profile,
                     _("{0}, the file’s values").format(out.profile)))
    return [{"what": w, "before": b, "after": a, "kept": False, "security": False}
            for w, b, a in rows]


def _normal(section: dict[str, Any], d: Optional[dict[str, Any]]
            ) -> Optional[dict[str, Any]]:
    """A stored default environment as an edit of this version stores it (parse_default:
    "mode" filled in, an empty RAM address or identity left out), so one written by an
    older release or by hand compares equal to the same one from a file; as it is when it
    can't be read."""
    if d is None:
        return None
    try:
        return sect.parse_default(d, section)
    except SequenceError:
        return d


def _check_default(raw: dict[str, Any], profiles: dict[str, Any], kind: str
                   ) -> tuple[Optional[dict[str, Any]], str]:
    """A file's default environment as it would be stored, checked against these profiles
    and a board of type `kind` (an admin's PUT's checks), or None and why it can't be."""
    try:
        d = sect.parse_default(raw, {"profiles": profiles})
    except SequenceError as e:
        return None, e.message
    why = sect.type_problem(kind, profiles.get(raw["profile"]) or {})
    return (None, why) if why else (d, "")


def plan(section: dict[str, Any], part: Optional[FilePart], rids: list[str],
         existing: set[str], left_out: bool = False) -> Plan:
    """What importing `part` (None: the file says nothing about bootloaders) does to the
    bootloaders of the section as it is; `rids`: the id each of the file's mappings gets
    (importer.apply_import), `existing`: the ids of the mappings there are now (their
    changes are listed). `left_out`: the file's part is left out (an operator's import)."""
    stored_profiles = dict(section.get("profiles") or {})
    entries = [part.entries[i] if part is not None and i < len(part.entries) else None
               for i in range(len(rids))]
    labels = secret_labels()
    outs: list[Outcome] = []
    # 1. each mapping's board after the import
    for rid, entry in zip(rids, entries, strict=True):
        kind, profile = _stored(section, rid)
        stored_here = rid in existing or rid in (section.get("boards") or {}) \
            or rid in (section.get("mappings") or {})
        out = Outcome(kind=kind, profile=profile, source="kept" if stored_here else "none")
        outs.append(out)
        if entry is None:
            if rid in existing and (kind != "none" or profile):
                out.notes.append(_("The file says nothing about bootloaders: this mapping "
                                   "keeps its own."))
            continue
        if left_out:
            out.source = "left"
            continue
        out.source = "file"
        if entry.board_bad:
            out.left_out.append("board")   # (its row has the file's warning)
            continue
        board = copy.deepcopy(entry.board) if entry.board is not None \
            else boardmod.default_board("none")
        board["credentials"] = _secrets_of(boardmod.of(section, rid))
        try:
            check_webhook(board["options"], board["credentials"], "")
        except SequenceError:   # (a webhook reset without its URLs: as a Copy's)
            board["options"]["reset"]["method"] = "none"
            out.notes.append(_("Its reset is set to none: the file has no webhook URLs "
                               "(they are secret fields); an admin sets the webhook "
                               "reset again with them."))
        out.board = boardmod.parse_board(board, board)
        out.kind = out.board["type"]
        out.missing = [k for k in entry.secrets if not out.board["credentials"].get(k)]
        if out.missing:
            out.notes.append(_("Secret fields are never imported: an admin fills these "
                               "in at mapping → Edit → Bootloader: {0}.").format(
                ", ".join(labels[k] for k in out.missing)))
    # 2. the profiles it adds: those a default environment it applies names, within the
    # limit (in the order the mappings name them)
    new = {n: p for n, p in (part.profiles.items() if part is not None and not left_out
                             else ()) if p is not None and n not in stored_profiles}
    wanted: list[str] = []
    for out, entry in zip(outs, entries, strict=True):
        if out.source == "file" and entry is not None and entry.default is not None \
                and entry.default["profile"] in new and entry.default["profile"] not in wanted:
            d, _why = _check_default(entry.default, {**stored_profiles, **new}, out.kind)
            if d is not None:
                wanted.append(entry.default["profile"])
    room = max(0, PROFILES_MAX - len(stored_profiles))
    added = {n: new[n] for n in wanted[:room]}
    too_many = set(wanted[room:])
    profiles = {**stored_profiles, **added}
    other = {n for n, p in (part.profiles.items() if part is not None else ())
             if p is not None and n in stored_profiles and not _same(stored_profiles[n], p)}
    # 3. each default environment after the import, and what changes
    result = Plan(outcomes=outs, rids=list(rids), profiles_added=added)
    for rid, out, entry in zip(rids, outs, entries, strict=True):
        if out.source != "file" or entry is None:
            continue
        stored_default = sect.default_of(section, rid)
        if entry.default_bad:
            out.default = stored_default
            out.left_out.append("default")   # (its row has the file's warning)
        elif entry.default is not None:
            name = entry.default["profile"]
            if name in too_many:
                d, why = None, _("profile “{0}” is not added: at most {1} profiles can be "
                                 "kept").format(name, PROFILES_MAX)
            elif name in new and name not in added:   # (why it is not wanted)
                d, why = _check_default(entry.default, {**stored_profiles, **new}, out.kind)
            else:
                d, why = _check_default(entry.default, profiles, out.kind)
            if d is None:
                out.default = stored_default
                out.left_out.append("default")
                out.notes.append(_("The file’s default environment “{0}” can’t be used here "
                                   "({1}); it keeps the one it has.").format(name, short(why)))
            else:
                out.default = d
                if name in other:
                    out.notes.append(_("Profile “{0}” is here already, with other content "
                                       "than the file’s: it is kept as it is, and this "
                                       "mapping’s default environment names it.").format(name))
                    if name not in result.profiles_kept:
                        result.profiles_kept.append(name)
        else:
            out.default = None
        if "default" in out.left_out and out.default is not None:
            why = sect.type_problem(out.kind, profiles.get(out.default["profile"]) or {})
            if why:
                out.notes.append(_("Its default environment “{0}” stays as it is, but can’t "
                                   "be used with this bootloader: {1}").format(
                    out.default["profile"], why))
        out.profile = out.default["profile"] if out.default is not None else ""
        if out.board is not None and out.board == boardmod.of(section, rid):
            out.board = None   # (the same: nothing to write)
        out.default_changed = "default" not in out.left_out \
            and out.default != _normal(section, stored_default)
        out.changed = out.board is not None or out.default_changed
        if rid in existing and not entry.says() and (_stored(section, rid) != ("none", "")):
            out.notes.append(_("The file has bootloader settings, but none for this mapping: "
                               "it is set to none."))
        if rid in existing:
            out.changes = _changes(section, rid, out)
    used = {o.default["profile"] for o in outs if o.source == "file" and o.default is not None}
    result.profiles_added = {n: p for n, p in added.items() if n in used}
    return result


def apply(section: dict[str, Any], planned: Plan) -> None:
    """Put a plan into the section, in place (inside AppState.edit_config): only what it
    changes."""
    if planned.profiles_added:
        section.setdefault("profiles", {}).update(copy.deepcopy(planned.profiles_added))
    for rid, out in zip(planned.rids, planned.outcomes, strict=True):
        if out.source != "file" or not out.changed:
            continue
        if out.board is not None:
            section.setdefault("boards", {})[rid] = copy.deepcopy(out.board)
        if out.default_changed:
            if out.default is None:
                (section.get("mappings") or {}).pop(rid, None)
            else:
                section.setdefault("mappings", {})[rid] = copy.deepcopy(out.default)


def log_text(planned: Plan, names: list[str]) -> str:
    """An applied plan for all.log (English): the mappings whose bootloader it changed,
    the profiles it added and kept. "" when it changed nothing."""
    done = [names[i] for i in planned.changed() if i < len(names)]
    if not done and not planned.profiles_added:
        return ""
    shown = ", ".join(done[:20]) + (" …" if len(done) > 20 else "")
    parts = [f"bootloader settings imported for {len(done)} "
             f"{'mapping' if len(done) == 1 else 'mappings'}" + (f": {shown}" if done else "")]
    if planned.profiles_added:
        parts.append(f"profiles added: {', '.join(planned.profiles_added)}")
    if planned.profiles_kept:
        parts.append(f"profiles kept as they are (other content in the file): "
                     f"{', '.join(planned.profiles_kept)}")
    missing = sum(1 for i in planned.changed() if planned.outcomes[i].missing)
    if missing:
        parts.append(f"{missing} without secret fields the file's board had set")
    return "; ".join(parts)
