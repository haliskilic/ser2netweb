"""A board's bootloader environment (ser2netweb/bootenv/) in the web layer: the REST API
under /api/v1/bootenv and /api/v1/mappings/{mid}/bootenv..., the same calls for the pages
under /api/bootenv and /api/mappings/{mid}/bootenv..., and /bootenv, the Bootloader page
until 3.8.0: it leads to Settings → Bootloader profiles now (settings.html; a board's
snapshots and jobs are on its console's bootloader pane).

Each call is written once (a handler of the request and the Who) and offered twice, as
the console's are (routes/console_seq.py): the REST API with a bearer token (English),
the pages with the session cookie and the X-CSRF-Token header (the page's language).

Who may do what (BOOTENV_SPEC, decision 7a):
  viewers                    nothing (they can't write to a port, so they see none of it);
  operators                  profiles, snapshots and the mappings' board settings (no
                             secrets), pull, diff, apply a saved profile in merge mode,
                             single variables, the mapping's default environment in the
                             mode the admin chose, bulk of those;
  admins                     also exact and factory modes, force, an environment that is no
                             saved profile (a file, a text), the RAM address, profiles, the
                             mappings' default environments and board settings (an admin
                             account or token: "config"), deleting snapshots;
  token scope bootenv-apply  ("Bootloader: apply", made by an admin): reaches only these
                             endpoints (web/auth.py SCOPE_PATTERNS) and acts there as an
                             admin applies, in every mode; it doesn't edit profiles,
                             defaults or board settings, delete snapshots or save a file as
                             a profile.

A mapping's board (3.8.0, bootenv/board.py: its bootloader's type and connection
settings) is GET / PUT /mappings/{mid}/bootloader (outside .../bootenv/: there a name is a
variable's, the REST API's .../bootenv/board too); every job on a mapping whose board
is of type none is refused (409 no_bootloader). GET /bootenv/rows gives every mapping's
type, status against its default environment and unsaved-changes mark at once (the
dashboard: BootEnv.rows keeps the statuses, a snapshot is read again only when a newer
one came).
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Optional

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from ...bootenv import board as boardmod
from ...bootenv import envtext
from ...bootenv import power as powermod
from ...bootenv import section as sect
from ...bootenv.escape import QUOTES
from ...bootenv.profile import (BOARD_OPTIONS, DEFAULT_VOLATILE, METHODS, MODES, NAME,
                                PROFILES_MAX, RESETS, STOP_KEYS, WEBHOOK_METHODS,
                                WEBHOOK_MODES, literal, parse_profile, parse_vars,
                                resolve_values, resolved_vars, view)
from ...bootenv.service import (KIND, NO_BOOTLOADER, Source, Target, bool_field,
                                check_patterns, parse_rows_csv, probe_board, probe_profile)
from ...config import ROLE_RANK, ConfigError
from ...history.manager import mapping_key
from ...i18n import _
from ...sequences.jobs import WAIT_MAX_S, JobRefused, Who, mapping_refs
from ...sequences.model import SequenceError
from .. import auth, proxy
from .common import Ctx, acting_user, client_ip, person_acts
from .console_seq import (_cut_text, _error, _invalid, _json, _not_saved, _transcript_count,
                          _wait_s, who_of_session)

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.routing import Route

    from ...state import AppState

SCOPE = "bootenv-apply"
API = "/api/v1"
UI = "/api"
JSON_MAX = 2 * 1024 * 1024
PARSE_INLINE_MAX = 64 * 1024   # an environment's text longer than this: parsed in a thread
TEXT_MAX = envtext.TEXT_MAX_BYTES + 64 * 1024
# names of other calls under .../bootenv/: a variable called so is .../bootenv/vars/{name}
RESERVED = ("apply", "factory", "pull", "default", "dirty", "power-on", "vars")
# the fields an apply of the mapping's default environment uses; one that carries others
# (a misspelt "vars", a form's file part of another name) meant something else (_unused)
DEFAULT_FIELDS = frozenset({
    "method", "verify", "reboot_verify", "save", "reset", "reset_first", "ack_unsaved",
    "new_board", "force", "ram_addr", "expect",
    "default"})   # ("default": true, as a bulk's body asks for it)
# ... known ones that say nothing when they are empty
SOURCE_FIELDS = frozenset({"profile", "text", "vars", "values", "mode", "format", "name",
                           "save_as_profile"})
BULK_FIELDS = frozenset({"mappings", "targets", "csv"})

Handler = Callable[["Request", Who], Awaitable[Response]]


def who_of_token(request: Request) -> Who:
    """The Who of a REST token; a token with the scope bootenv-apply gets that as its role
    (it acts as an admin here: _rank)."""
    from .console_seq import who_of_token as console_who
    token = getattr(request.state, "api_token", None)
    if token is not None and auth.has_scope(token, SCOPE):
        return Who(token.audit_label, SCOPE, token.audit_label, client_ip(request), True,
                   actor=acting_user(request))
    return console_who(request)


def _rank(who: Who) -> int:
    return ROLE_RANK["admin"] if who.role == SCOPE else ROLE_RANK.get(who.role, 0)


def _admin(who: Who) -> bool:
    return _rank(who) >= ROLE_RANK["admin"]


def _real_admin(who: Who) -> bool:
    """An admin account (or an admin's token): profiles, defaults, deletes."""
    return who.role == "admin"


def _status_url(request: Request, who: Who, path: str) -> str:
    """Where a job or bulk run is polled, under the public URL's path."""
    return proxy.url(request, f"{API if who.rest else UI}/bootenv/{path}")


def _unused(fields: dict[str, Any], mode: str = "") -> list[str]:
    """The names of an apply's fields that applying the default environment would leave
    unused, silently (`mode`: the one the default environment is applied in)."""
    out = []
    for name, value in fields.items():
        if name in DEFAULT_FIELDS and not (name == "verify" and value not in (
                "reboot", None, "", False, "false")):
            continue
        if name in SOURCE_FIELDS and (value in (None, "", {}) or (name == "mode"
                                                                   and value == mode)):
            continue
        out.append(name)
    return sorted(out)


class _FilePart(str):
    """The file name of a form's file part that is not the environment ("file")."""


def _refuse_stray(fields: dict[str, Any]) -> Optional[JSONResponse]:
    """What was sent as an environment and would not be read although a profile is named (a
    form's file part of another name, its field `text`, a `text` that is none)."""
    names = [k for k, v in fields.items()
             if isinstance(v, _FilePart) or (k == "text" and v not in (None, ""))]
    if not names:
        return None
    return _error(400, "validation", _(
        "{0} is not read here: give the environment as text or vars (JSON), as text/plain, or "
        "as a form’s file part named “file”.").format(", ".join(n[:80] for n in names[:5])),
        path=names[0][:80])


def _refuse_unused(names: list[str]) -> JSONResponse:
    shown = ", ".join(n[:80] for n in names[:5])
    return _error(400, "validation", _(
        "Without a profile or a text there is no use for: {0}. Name a profile, or give the "
        "environment as text, vars or a form’s file part named “file”.").format(shown),
        path=names[0][:80])


def _values(raw: Any, path: str) -> dict[str, Any]:
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, dict):
        raise SequenceError(path, _("must be an object of parameter values"))
    return dict(raw)


def _text_of(content: bytes) -> tuple[str, Optional[Response]]:
    """An uploaded environment as text. One that is not UTF-8 is refused: its characters
    would reach the board as replacement characters."""
    try:
        return content.decode("utf-8"), None
    except UnicodeDecodeError as e:
        line = content.count(b"\n", 0, e.start) + 1
        return "", _error(400, "validation", _(
            "The text is not UTF-8 (line {0}): save it as UTF-8 first.").format(line),
            path="text")


def _too_long(text: str) -> Optional[JSONResponse]:
    if len(text) <= envtext.TEXT_MAX_BYTES // 4 or \
            len(text.encode("utf-8", "replace")) <= envtext.TEXT_MAX_BYTES:
        return None
    return _error(413, "too_large", f"at most {envtext.TEXT_MAX_BYTES} bytes")


async def _parsed(text: str, fmt: Any = None) -> envtext.EnvText:
    """An environment's text parsed, a long one off the event loop. Without a format:
    U-Boot's printenv, export-escaped, when the text ends with its "Environment size" line,
    else fw_printenv's."""
    def parse() -> envtext.EnvText:
        return envtext.parse(text, fmt if fmt in ("export", "printenv")
                             else envtext.guess_format(text))
    return parse() if len(text) < PARSE_INLINE_MAX else await asyncio.to_thread(parse)


def _options_of(item: Any) -> dict[str, Any]:
    """A stored profile's options ({} when they are no object: a hand edit)."""
    options = item.get("options") if isinstance(item, dict) else None
    return options if isinstance(options, dict) else {}


def _param_view(x: Any) -> Optional[dict[str, Any]]:
    """A profile's parameter as the form shows it (None: not one it can show)."""
    if not isinstance(x, dict) or not isinstance(x.get("name"), str) or not x["name"]:
        return None
    out: dict[str, Any] = {"name": x["name"]}
    for key in ("label", "kind", "default"):
        if isinstance(x.get(key), str):
            out[key] = x[key]
    if isinstance(x.get("choices"), list):
        out["choices"] = [c for c in x["choices"] if isinstance(c, str)]
    return out


def _profile_choice(name: str, item: Any) -> dict[str, Any]:
    """A stored profile as the form's choice of a default environment: its type,
    parameters and RAM address, and why it can't be chosen ("problem": one that can't be
    read is listed, not offered)."""
    why = sect.problem(item) if isinstance(item, dict) else "not a JSON object"
    norm: dict[str, Any] = (item if why else sect.normalized(item)) \
        if isinstance(item, dict) else {}
    options: dict[str, Any] = norm["options"] if isinstance(norm.get("options"), dict) else {}
    params: list[Any] = norm["params"] if isinstance(norm.get("params"), list) else []
    ram = options.get("ram_addr")
    return {"name": name, "type": norm.get("type") if norm.get("type") in ("uboot", "custom")
            else "uboot", "params": [v for v in map(_param_view, params) if v is not None],
            "ram_addr": ram if isinstance(ram, str) else "", "problem": why}


def form_view(state: AppState, mid: str = "") -> dict[str, Any]:
    """What the mapping form's Bootloader part starts from (3.8.0, #251: an admin's;
    _mapping_form.html, static/bootenv.js): the mapping's board as GET .../bootloader
    shows it (secrets REDACTED: never one in the page) — one this version can't read with
    the settings it can (board.readable: a save replaces it) — its revision, its default
    environment, the profiles it may name (their type, parameters and RAM address; one
    that can't be read with its problem) and the choices of the board's fields. `mid` "":
    a new mapping (type none, the built-in settings). The form saves them through PUT
    .../bootloader and .../bootenv/default after the mapping."""
    section = state.config.bootenv
    raw = boardmod.of(section, mid) if mid else boardmod.default_board("none")
    profiles = [_profile_choice(str(name), item)
                for name, item in (section.get("profiles") or {}).items()]
    return {"mapping": mid, "board": boardmod.view(boardmod.readable(raw)),
            "problem": boardmod.problem(raw),
            "rev": boardmod.revision(state.config.secret_key, raw) if mid else "",
            "default": state.bootenv.default_of(mid) if mid else None,
            "profiles": profiles,
            "choices": {"reset": list(RESETS), "key": list(STOP_KEYS),
                        "webhook_mode": list(WEBHOOK_MODES),
                        "webhook_method": list(WEBHOOK_METHODS), "quote": list(QUOTES),
                        "mode": list(sect.DEFAULT_MODES)}}


class _Changed(Exception):
    """A board PUT's revision is not the stored board's (board_put)."""


class _Taken(ConfigError):
    """A new profile's name is another profile's (409)."""


class BootenvCalls:
    """The handlers for both route sets (built without reading `state`: the route
    builders are called with a stand-in by tests/web/test_route_access.py)."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    # ---------------- texts
    def _forbidden(self, who: Who, what: str = "") -> JSONResponse:
        if who.rest:
            text = {"admin": "an admin token (or the scope bootenv-apply) is needed for this",
                    "config": "profiles, default environments and board settings are edited "
                              "with an admin's token"}.get(what,
                                                           "an operator or admin token is needed")
        else:
            text = {"admin": _("Only admins may do this (exact or factory mode, forcing, an "
                               "environment that is no saved profile, the RAM address)."),
                    "config": _("Only admins edit profiles, default environments and the "
                                "mappings' bootloader settings.")}.get(
                what, _("Forbidden: requires the {0} role.").format("operator"))
        return _error(403, "forbidden", text)

    def _no(self, who: Who, what: str) -> JSONResponse:
        rest = {"mapping": "no mapping has this id", "profile": "no profile has this name",
                "snapshot": "no snapshot has this id", "job": "no bootloader job has this id",
                "default": "this mapping has no default environment",
                "power-on request": "this mapping has no kept power-on request",
                "alarm": "the power-on store was read (nothing to acknowledge)"}
        ui = {"mapping": _("No such mapping (it may have been deleted)."),
              "profile": _("No such profile (it may have been deleted)."),
              "snapshot": _("No such snapshot (it may have been deleted)."),
              "job": _("No such job (finished jobs are kept for a while)."),
              "default": _("This mapping has no default environment: an admin assigns one at "
                           "mapping → Edit → Bootloader."),
              "power-on request": _("This mapping has no power-on request waiting (it may "
                                    "have been answered meanwhile)."),
              "alarm": _("There is nothing to acknowledge: the power-on store was read.")}
        return _error(404, "not_found", rest[what] if who.rest else ui[what])

    def _refused(self, who: Who, e: JobRefused) -> JSONResponse:
        status = {"not_found": 404, "unsupported": 409, "busy": 409, "invalid": 400,
                  "limit": 429, "no_bootloader": 409}.get(e.code, 409)
        text = str(e)
        if not who.rest:
            text = {"not_found": _("No such mapping (it may have been deleted)."),
                    "busy": _("Another job holds the serial port: {0}").format(e),
                    "limit": _("Too many jobs are running; try again when some have ended."),
                    "unsupported": _("Jobs can’t run on this mapping now: {0}").format(e),
                    "no_bootloader": _("This mapping has no bootloader configured: an admin "
                                       "sets one (mapping → Edit → Bootloader).")}.get(
                e.code, text)
        extra: dict[str, Any] = {}
        if e.why:
            extra["reason"] = e.why
        if e.rows:
            extra["rows"] = e.rows
        if e.job:
            extra["job"] = e.job
        return _error(status, e.code, text, **extra)

    def _audit(self, who: Who, action: str, detail: str) -> None:
        self.state.audit(who.ip, ("api_" if who.rest else "") + action, detail, user=who.label)

    def _section(self) -> dict[str, Any]:
        return self.state.config.bootenv

    def _mapping(self, request: Request) -> Optional[Any]:
        return self.state.config.get_mapping(request.path_params["mid"])

    def _no_bootloader(self, who: Who, mid: str) -> Optional[Response]:
        """409 no_bootloader before anything else of a call that talks to the board, when
        the mapping's board is of type none."""
        if self.state.bootenv.board_kind(mid) != "none":
            return None
        return self._refused(who, JobRefused("no_bootloader", NO_BOOTLOADER))

    async def _job_answer(self, request: Request, who: Who, job: Any) -> Response:
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        ended = await self.state.sequences.wait(job, wait) if wait else not job.running
        status = await self.state.sequences.status_of(job.id) or job.status()
        url = _status_url(request, who, f"jobs/{job.id}")
        return JSONResponse({"job": job.id, "status_url": url, "status": status},
                            status_code=200 if ended else 202)

    # ---------------- profiles
    def _profile_view(self, name: str, item: dict[str, Any]) -> dict[str, Any]:
        out = view(sect.normalized(item), name)
        problem = sect.problem(item)
        if problem:
            out["problem"] = problem
        # (board settings of 3.7 the profile still carries: kept for a downgrade, not used)
        out["legacy_board"] = boardmod.legacy_board(item)
        out["used_by"] = sect.users_of(self._section(), name)
        # (their names, for the page; a mapping that is gone keeps its id)
        out["used_by_names"] = [m.name if (m := self.state.config.get_mapping(mid)) else mid
                                for mid in out["used_by"]]
        return out

    async def profiles_list(self, request: Request, who: Who) -> Response:
        items = self._section().get("profiles") or {}
        return JSONResponse({"profiles": [self._profile_view(n, p) for n, p in items.items()],
                             "may_edit": _real_admin(who), "admin": _admin(who)})

    async def profile_get(self, request: Request, who: Who) -> Response:
        name = request.path_params["name"]
        item = sect.profile(self._section(), name)
        if item is None:
            return self._no(who, "profile")
        return JSONResponse(self._profile_view(name, item))

    async def _profile_body(self, request: Request, who: Who, old: Optional[dict[str, Any]]
                            ) -> tuple[Optional[dict[str, Any]], list[str], Optional[Response]]:
        body, bad = await _json(request)
        if bad is not None:
            return None, [], bad
        body.pop("name", None)
        body.pop("problem", None)
        body.pop("used_by", None)
        body.pop("used_by_names", None)
        body.pop("legacy_board", None)
        if old is not None:
            self._keep_legacy(body, old)
        sid = body.pop("from_snapshot", None)
        if sid is not None:
            snap = await self._snapshot(str(sid))
            if snap is None:
                return None, [], self._no(who, "snapshot")
            # (what can't be written back stays out: values over several lines or with a
            # control character, names a command line would read, U-Boot's runtime ones)
            skip = set(snap.get("multiline") or []) | set(snap.get("unsafe") or [])
            volatile = _options_of(old).get("volatile") or DEFAULT_VOLATILE
            # (the values exactly: a brace in them is no parameter, profile.literal)
            body["vars"] = {k: literal(v) for k, v in (snap.get("vars") or {}).items()
                            if k not in skip and envtext.safe_name(k)
                            and not envtext.has_control(v)
                            and not envtext.matches(k, volatile)}
        try:
            item, warnings = parse_profile(body, old)
            await probe_profile(item)
        except SequenceError as e:
            return None, [], _invalid(e)
        return item, warnings, None

    @staticmethod
    def _keep_legacy(body: dict[str, Any], old: dict[str, Any]) -> None:
        """A profile's change keeps the (legacy) board settings the body leaves out: 3.8.0
        uses none of them, and a release before reads them after a downgrade. (Its
        credentials: profile.parse_credentials keeps what is left out. A stored profile
        that can't be read is replaced as it was before 3.8.0.)"""
        if sect.problem(old):
            return
        stored = sect.normalized(old)
        options = body.get("options")
        if options is None or isinstance(options, dict):
            kept = {k: v for k, v in (stored.get("options") or {}).items()
                    if k in BOARD_OPTIONS}
            body["options"] = {**kept, **(options or {})}
        if "custom" not in body and stored.get("custom") \
                and (body.get("type") or "uboot") == "custom":
            body["custom"] = stored["custom"]

    async def profile_add(self, request: Request, who: Who) -> Response:
        body_name = ""
        try:
            raw = await request.json()
            body_name = raw.get("name", "") if isinstance(raw, dict) else ""
        except HTTPException:
            raise
        except Exception:
            pass
        if not isinstance(body_name, str) or not NAME.fullmatch(body_name):
            return _error(400, "validation", "name: 1-64 letters, digits, '.', '_' or '-' "
                          "(a letter or digit first)" if who.rest else
                          _("A profile name is 1-64 letters, digits, '.', '_' or '-', starting "
                            "with a letter or digit."), path="name")
        item, warnings, bad = await self._profile_body(request, who, None)
        if bad is not None or item is None:
            return bad or _error(400, "validation")
        try:
            async with self.state.edit_config():
                profiles = self._section().setdefault("profiles", {})
                if body_name in profiles:
                    raise _Taken(_("There is a profile named “{0}” already.").format(body_name))
                if len(profiles) >= PROFILES_MAX:
                    raise ConfigError(_("At most {0} profiles can be kept.").format(PROFILES_MAX))
                profiles[body_name] = item
        except _Taken as e:
            return _error(409, "conflict", str(e))
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "bootenv_profile_add", f"“{body_name}” ({item['type']}, "
                                                f"{len(item['vars'])} variables)")
        return JSONResponse({**self._profile_view(body_name, item), "warnings": warnings},
                            status_code=201)

    async def profile_put(self, request: Request, who: Who) -> Response:
        name = request.path_params["name"]
        old = sect.profile(self._section(), name)
        if old is None:
            return self._no(who, "profile")
        item, warnings, bad = await self._profile_body(request, who, old)
        if bad is not None or item is None:
            return bad or _error(400, "validation")
        try:
            async with self.state.edit_config():
                profiles = self._section().setdefault("profiles", {})
                if name not in profiles:
                    raise ConfigError(_("The profile was deleted meanwhile."))
                profiles[name] = item
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "bootenv_profile_update", f"“{name}” ({item['type']}, "
                                                   f"{len(item['vars'])} variables)")
        return JSONResponse({**self._profile_view(name, item), "warnings": warnings})

    async def profile_delete(self, request: Request, who: Who) -> Response:
        name = request.path_params["name"]
        if sect.profile(self._section(), name) is None:
            return self._no(who, "profile")
        users = sect.users_of(self._section(), name)
        if users:
            names = ", ".join(self._name(m) for m in users)
            return _error(409, "in_use", f"the default environment of {names}" if who.rest
                          else _("It is the default environment of {0}: assign another one "
                                 "first.").format(names), mappings=users)
        try:
            async with self.state.edit_config():
                (self._section().get("profiles") or {}).pop(name, None)
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "bootenv_profile_delete", f"“{name}”")
        return JSONResponse({"deleted": name})

    def _name(self, mid: str) -> str:
        m = self.state.config.get_mapping(mid)
        return m.name if m else mid

    # ---------------- snapshots and differences
    async def _snapshot(self, sid: str) -> Optional[dict[str, Any]]:
        store = self.state.bootenv.snapshots
        if store is None:
            return None
        return await asyncio.to_thread(store.get, sid)

    async def snapshots_list(self, request: Request, who: Who) -> Response:
        store = self.state.bootenv.snapshots
        mid = request.query_params.get("mapping", "")
        if mid and self.state.config.get_mapping(mid) is None:
            return self._no(who, "mapping")
        try:
            items = await asyncio.to_thread(store.listing, mid) if store is not None else []
        except ValueError:
            items = []
        return JSONResponse({"snapshots": items})

    async def snapshot_get(self, request: Request, who: Who) -> Response:
        snap = await self._snapshot(request.path_params["sid"])
        if snap is None:
            return self._no(who, "snapshot")
        return JSONResponse(snap)

    async def snapshot_delete(self, request: Request, who: Who) -> Response:
        sid = request.path_params["sid"]
        store = self.state.bootenv.snapshots
        snap = await self._snapshot(sid)
        if snap is None or store is None:
            return self._no(who, "snapshot")
        if not await asyncio.to_thread(store.delete, sid):
            if await self._snapshot(sid) is None:   # (another request deleted it meanwhile)
                return self._no(who, "snapshot")
            return _error(500, "save_failed", _("The snapshot could not be deleted: its file "
                                                "can’t be removed (permissions, or it is in "
                                                "use)."))
        self._audit(who, "bootenv_snapshot_delete", f"{snap.get('mapping_name')}: "
                                                    f"{snap.get('kind')} {sid}")
        return JSONResponse({"deleted": sid})

    async def _side(self, who: Who, ref: Any, values: Any, path: str
                    ) -> tuple[Optional[dict[str, str]], str, Optional[Response]]:
        """One side of a difference: {"snapshot": id} | {"latest": mapping} | {"profile":
        name} | {"default": mapping} | {"vars": {...}} | {"text": "..."}."""
        if not isinstance(ref, dict) or len(ref) != 1:
            return None, "", _error(400, "validation", f"{path}: one of snapshot, latest, "
                                    "profile, default, vars, text", path=path)
        (kind, arg), = ref.items()
        try:
            if kind == "snapshot":
                snap = await self._snapshot(str(arg))
                if snap is None:
                    return None, "", self._no(who, "snapshot")
                return snap.get("vars") or {}, f"snapshot {arg}", None
            if kind == "latest":
                store = self.state.bootenv.snapshots
                snap = await asyncio.to_thread(store.latest, str(arg)) if store else None
                if snap is None:
                    return None, "", self._no(who, "snapshot")
                return snap.get("vars") or {}, f"snapshot {snap['id']}", None
            if kind in ("profile", "default"):
                if kind == "default" and self.state.bootenv.default_of(str(arg)) is None:
                    return None, "", self._no(who, "default")
                src = Source("default") if kind == "default" else Source("profile", str(arg))
                mid = str(arg) if kind == "default" else ""
                item, vals, wanted, _x = self.state.bootenv.resolve(mid, src, values,
                                                                    partial=True)
                return wanted, f"{kind} {arg}", None
            if kind == "vars":
                return parse_vars(arg, path), "variables", None
            if kind == "text" and isinstance(arg, str):
                if (big := _too_long(arg)) is not None:
                    return None, "", big
                return (await _parsed(arg)).vars, "text", None
        except SequenceError as e:
            return None, "", _invalid(e)
        except LookupError:
            return None, "", self._no(who, "profile")
        except ValueError:
            return None, "", self._no(who, "mapping")
        return None, "", _error(400, "validation", f"{path}: unknown kind {kind!r}", path=path)

    async def diff(self, request: Request, who: Who) -> Response:
        body, bad = await _json(request)
        if bad is not None:
            return bad
        a, la, bad = await self._side(who, body.get("a"), body.get("values"), "a")
        if bad is not None or a is None:
            return bad or _error(400, "validation")
        b, lb, bad = await self._side(who, body.get("b"), body.get("values"), "b")
        if bad is not None or b is None:
            return bad or _error(400, "validation")
        only = None
        if body.get("only_b"):   # (a merge profile: only its variables count)
            only = list(b)
        ignore = DEFAULT_VOLATILE if body.get("ignore_volatile", True) else []
        return JSONResponse({"a": la, "b": lb,
                             "diff": envtext.diff(a, b, names=only, ignore=ignore)})

    # ---------------- default environments
    async def _bootloader(self, mid: str, dumps: dict[str, str]) -> dict[str, str]:
        """{"type", "status"} of a mapping's bootloader (BootEnv.status_of)."""
        return {"type": self.state.bootenv.board_kind(mid),
                "status": await self.state.bootenv.status_of(mid, dumps)}

    async def defaults_list(self, request: Request, who: Who) -> Response:
        out = []
        dumps: dict[str, str] = {}
        for m in list(self.state.config.mappings):
            d = self.state.bootenv.default_of(m.id)
            out.append({"mapping": m.id, "name": m.name, "default": d,
                        "problem": self.state.bootenv.default_problem(m.id),
                        "bootloader": await self._bootloader(m.id, dumps)})
        return JSONResponse({"mappings": out, "may_edit": _real_admin(who)})

    async def default_get(self, request: Request, who: Who) -> Response:
        """The mapping's default environment, its latest snapshot and their difference."""
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        d = self.state.bootenv.default_of(m.id)
        store = self.state.bootenv.snapshots
        latest = await asyncio.to_thread(store.latest, m.id) if store is not None else None
        out: dict[str, Any] = {"mapping": m.id, "name": m.name, "default": d, "latest": None,
                               "diff": None,
                               "problem": self.state.bootenv.default_problem(m.id),
                               "dirty": self.state.bootenv.dirty_of(m.id),
                               "power_on_pending": self.state.bootenv.power_pending(
                                   m.id, _real_admin(who))}
        if latest is not None:
            out["latest"] = {k: v for k, v in latest.items() if k != "vars"}
        if d is not None and latest is not None and not out["problem"]:
            diff, why = self.state.bootenv.default_diff(m.id, latest.get("vars") or {})
            out["diff"] = diff
            out["problem"] = why
        return JSONResponse(out)

    async def default_put(self, request: Request, who: Who) -> Response:
        """An admin assigns the mapping's default environment (its board stays: section
        "boards")."""
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        body, bad = await _json(request)
        if bad is not None:
            return bad
        try:
            d = sect.parse_default(body, self._section())
            item = sect.profile(self._section(), d["profile"]) or {}
            why = self.state.bootenv.type_problem(m.id, item)
            if why:
                raise SequenceError("profile", why)
            # (as an apply checks them: a value it would refuse is not kept)
            await check_patterns(item, resolve_values(item, d["values"]))
        except SequenceError as e:
            return _invalid(e)
        try:
            async with self.state.edit_config():
                self._section().setdefault("mappings", {})[m.id] = d
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "bootenv_default_set", f"{m.name}: “{d['profile']}” ({d['mode']})")
        return JSONResponse({"mapping": m.id, "default": d})

    async def dirty_clear(self, request: Request, who: Who) -> Response:
        """An admin says the board was reset (or its RAM environment is as stored): the
        mapping's dirty mark goes, and saveenv may run on it again."""
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        done = await self.state.bootenv.clear_dirty(m.id, "an admin cleared the mark", who)
        return JSONResponse({"mapping": m.id, "dirty": None, "cleared": done})

    async def default_delete(self, request: Request, who: Who) -> Response:
        """The mapping's default environment goes (its board stays: section "boards")."""
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        if self.state.bootenv.default_of(m.id) is None:
            return self._no(who, "default")
        try:
            async with self.state.edit_config():
                (self._section().get("mappings") or {}).pop(m.id, None)
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "bootenv_default_clear", m.name)
        return JSONResponse({"mapping": m.id, "default": None})

    # ---------------- the mapping's board (bootenv/board.py)
    def _board_view(self, who: Who, m: Any) -> dict[str, Any]:
        raw = boardmod.of(self._section(), m.id)
        problem = boardmod.problem(raw)
        board = raw if problem else boardmod.parse_board(raw, raw)
        return {"mapping": m.id, "name": m.name, "board": boardmod.view(board),
                "problem": problem, "may_edit": _real_admin(who),
                # (what a PUT may bring back: refused when the board changed since)
                "rev": boardmod.revision(self.state.config.secret_key, raw)}

    async def board_get(self, request: Request, who: Who) -> Response:
        """The mapping's board: its bootloader's type and connection settings (secrets
        REDACTED)."""
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        return JSONResponse(self._board_view(who, m))

    async def board_put(self, request: Request, who: Who) -> Response:
        """An admin sets the mapping's board (a key left out: its default; a secret sent
        as REDACTED or left out: kept, "": cleared). Written at once; type none is kept as
        the admin's choice (section.to_raw). "rev" (optional: the GET's): refused (409
        changed) when the board changed since."""
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        body, bad = await _json(request)
        if bad is not None:
            return bad
        rev = body.pop("rev", None)
        if rev is not None and not isinstance(rev, str):
            return _invalid(SequenceError("board.rev", _("must be text")))

        def merged(stored: Any) -> dict[str, Any]:
            return boardmod.parse_board(body, stored if isinstance(stored, dict) else None)
        try:   # (checked, its regexes tried: before the lock)
            board = merged((self._section().get("boards") or {}).get(m.id))
            await probe_board(board)
        except SequenceError as e:
            return _invalid(e)
        try:
            async with self.state.edit_config():
                # (the secrets kept are the stored ones now: another change may have come
                # meanwhile)
                boards = self._section().setdefault("boards", {})
                key = self.state.config.secret_key
                if rev and rev != boardmod.revision(key, boardmod.of(self._section(), m.id)):
                    raise _Changed
                board = boards[m.id] = merged(boards.get(m.id))
        except _Changed:
            text = ("the board settings changed since that revision: GET them again" if who.rest
                    else _("The bootloader settings of this mapping were changed meanwhile "
                           "(another admin, tab or REST client): saving again replaces "
                           "those changes."))
            return _error(409, "changed", text, rev=boardmod.revision(
                self.state.config.secret_key, boardmod.of(self._section(), m.id)))
        except SequenceError as e:
            return _invalid(e)
        except ConfigError as e:
            return _not_saved(e)
        o = board["options"]
        secrets_set = [k for k, v in board["credentials"].items() if v]
        self._audit(who, "bootenv_board_set",
                    f"{m.name}: {board['type']}, reset {o['reset']['method']}"
                    + (f" ({o['reset']['webhook_mode']})" if o["reset"]["method"] == "webhook"
                       else "")
                    + f", autoboot stop {o['autoboot']['key']}"
                    + (f", secrets set: {', '.join(secrets_set)}" if secrets_set else ""))
        return JSONResponse(self._board_view(who, m))

    async def rows(self, request: Request, who: Who) -> Response:
        """Every mapping's {type, status, dirty} (the dashboard, once per refresh)."""
        return JSONResponse(await self.state.bootenv.rows())

    # ---------------- jobs on a board
    async def pull(self, request: Request, who: Who) -> Response:
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        if (none := self._no_bootloader(who, m.id)) is not None:
            return none
        # (?wait= checked before the job starts, as every other job's call does: a request
        # refused for it starts nothing)
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        q = request.query_params
        try:
            reset = bool_field(q.get("reset"))
            ack = bool(bool_field(q.get("ack_unsaved")))
        except ValueError:
            return _error(400, "validation", "reset and ack_unsaved: true or false")
        bad = self._profile_param(who, m.id, q.get("profile", ""))
        if bad is not None:
            return bad
        try:   # (a read resets the board only when asked to)
            job = self.state.bootenv.start_pull(m.id, who, profile=q.get("profile", ""),
                                                reset=bool(reset), ack_unsaved=ack)
        except JobRefused as e:
            return self._refused(who, e)
        return await self._job_answer(request, who, job)

    def _profile_param(self, who: Who, mid: str, name: str) -> Optional[Response]:
        """?profile= (whose profile-only options — method, protected variables, ... — a
        read or a single variable uses; the connection settings are the mapping's board's):
        an admin names any profile, an operator only the mapping's default environment's."""
        if not name or _admin(who):
            return None
        d = self.state.bootenv.default_of(mid)
        if d is None or d.get("profile") != name:
            return _error(403, "forbidden", "an operator uses the mapping's default "
                          "environment's profile only" if who.rest else
                          _("Operators use the profile of the mapping's default environment "
                            "only."))
        return None

    async def _apply_request(self, request: Request
                             ) -> tuple[dict[str, Any], Optional[str], Optional[Response]]:
        """The apply's fields and, for a file or a text, the environment's text."""
        ctype = request.headers.get("content-type", "")
        q = dict(request.query_params)
        q.pop("wait", None)
        if ctype.startswith("multipart/form-data"):
            form = await request.form(max_files=1, max_part_size=envtext.TEXT_MAX_BYTES)
            try:
                fields: dict[str, Any] = dict(q)
                text = None
                for key, part in form.multi_items():
                    if isinstance(part, str):
                        fields[key] = part
                    elif key == "file":
                        text, bad = _text_of(await part.read())
                        if bad is not None:
                            return {}, None, bad
                        fields.setdefault("name", part.filename or "file")
                    else:   # (not read: _unused or _refuse_stray names it)
                        fields[key] = _FilePart(part.filename or "file")
            finally:
                await form.close()
            for key in ("values", "expect"):
                if isinstance(fields.get(key), str) and fields[key].strip():
                    try:
                        fields[key] = json.loads(fields[key])
                    except ValueError:
                        fields[key] = False
                    if not isinstance(fields[key], (dict, type(None))) or _cut_text(fields[key]):
                        return {}, None, _error(400, "validation", f"{key}: a JSON object",
                                                path=key)
            vals = {k[7:]: v for k, v in fields.items() if k.startswith("values.")}
            fields = {k: v for k, v in fields.items() if not k.startswith("values.")}
            if vals:
                fields["values"] = {**(fields.get("values") or {}), **vals}
            return fields, text, None
        vals = {k[7:]: v for k, v in q.items() if k.startswith("values.")}
        fields = {k: v for k, v in q.items() if not k.startswith("values.")}
        if vals:
            fields["values"] = vals
        if ctype.startswith("text/plain"):
            text, bad = _text_of(await request.body())
            return fields, None if bad is not None else text, bad
        raw = await request.body()
        if not raw.strip():
            return fields, None, None
        data, bad = await _json(request)
        if bad is not None:
            return {}, None, bad
        text = data.pop("text", None) if isinstance(data.get("text"), str) else None
        if vals and data.get("values") in (None, ""):
            data["values"] = vals
        elif vals and isinstance(data["values"], dict):
            data["values"] = {**vals, **data["values"]}
        return {**fields, **data}, text, None

    async def _source(self, who: Who, mid: str, fields: dict[str, Any], text: Optional[str]
                      ) -> tuple[Optional[Source], Optional[Response]]:
        if text is not None or isinstance(fields.get("vars"), dict):
            if text and not _admin(who):   # (_opts says so too: before a long one is parsed)
                return None, self._forbidden(who, "admin")
            if text is not None:
                if (big := _too_long(text)) is not None:
                    return None, big
                env = await _parsed(text, fields.get("format"))
                if env.multiline:
                    return None, _error(400, "validation", "a value spans several lines: "
                                        + ", ".join(sorted(env.multiline)[:5]), path="text")
                vars_ = env.vars
            else:
                vars_ = fields["vars"]
            if not vars_:
                return None, _error(400, "validation", "the text has no name=value lines"
                                    if who.rest else _("The text has no name=value lines."),
                                    path="text")
            return Source("file", vars=vars_, base=str(fields.get("profile") or ""),
                          text_name=str(fields.get("name") or "text")), None
        if fields.get("profile"):
            return Source("profile", str(fields["profile"])), None
        return Source("default"), None

    def _opts(self, who: Who, fields: dict[str, Any], source: Source
              ) -> tuple[dict[str, Any], Optional[Response]]:
        """The apply's options checked, and who may ask for them."""
        try:
            mode = str(fields.get("mode") or "merge")
            method = str(fields.get("method") or "auto")
            force = bool(bool_field(fields.get("force")))
            save = bool_field(fields.get("save"))
            reset = bool_field(fields.get("reset"))
            verify = fields.get("verify")
            reboot = True if verify in ("reboot",) else bool_field(fields.get("reboot_verify"))
        except ValueError:
            return {}, _error(400, "validation", "force, save, reset and reboot_verify are "
                              "true or false")
        if mode not in MODES:
            return {}, _error(400, "validation", f"mode: one of {', '.join(MODES)}", path="mode")
        if method not in METHODS:
            return {}, _error(400, "validation", f"method: one of {', '.join(METHODS)}",
                              path="method")
        ram = str(fields.get("ram_addr") or "")
        expect = fields.get("expect") or None
        if expect is not None and (not isinstance(expect, dict) or not all(
                isinstance(v, str) for v in expect.values())
                or set(expect) - set(sect.IDENTITY_KEYS)):
            return {}, _error(400, "validation", "expect: an object of "
                              + ", ".join(sect.IDENTITY_KEYS) + " values", path="expect")
        try:
            reset_first = bool(bool_field(fields.get("reset_first")))
            ack_unsaved = bool(bool_field(fields.get("ack_unsaved")))
            new_board = bool(bool_field(fields.get("new_board")))
        except ValueError:
            return {}, _error(400, "validation", "reset_first, ack_unsaved and new_board: true "
                                                 "or false")
        needs_admin = force or new_board or bool(ram) or source.kind == "file" or (
            source.kind != "default" and mode != "merge")
        if needs_admin and not _admin(who):
            return {}, self._forbidden(who, "admin")
        return {"mode": mode, "method": method, "force": force, "save": save,
                "reset": reset, "reboot_verify": reboot, "ram_addr": ram,
                "expect": expect, "reset_first": reset_first, "ack_unsaved": ack_unsaved,
                "new_board": new_board}, None

    async def apply(self, request: Request, who: Who) -> Response:
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        if (none := self._no_bootloader(who, m.id)) is not None:
            return none
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        fields, text, bad = await self._apply_request(request)
        if bad is not None:
            return bad
        return await self._start_apply(request, who, m, fields, text)

    async def factory(self, request: Request, who: Who) -> Response:
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        if (none := self._no_bootloader(who, m.id)) is not None:
            return none
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        fields, text, bad = await self._apply_request(request)
        if bad is not None:
            return bad
        fields["mode"] = "factory"
        if text is None and not fields.get("profile") and not isinstance(fields.get("vars"),
                                                                         dict):
            if unused := _unused({**fields, "mode": ""}):
                return _refuse_unused(unused)
            fields["vars"] = {}
            src = Source("file", vars={}, base="", text_name="nothing on top")
            opts, bad = self._opts(who, fields, Source("profile", ""))
            if bad is not None:
                return bad
            return await self._run_apply(request, who, m, src, fields, opts)
        return await self._start_apply(request, who, m, fields, text)

    async def _start_apply(self, request: Request, who: Who, m: Any, fields: dict[str, Any],
                           text: Optional[str]) -> Response:
        src, bad = await self._source(who, m.id, fields, text)
        if bad is not None or src is None:
            return bad or _error(400, "validation")
        if src.kind == "default":
            default = self.state.bootenv.default_of(m.id)
            if unused := _unused(fields, (default or {}).get("mode") or "merge"):
                return _refuse_unused(unused)
            if default is None:
                return self._no(who, "default")
        elif (stray := _refuse_stray(fields)) is not None:
            return stray
        opts, bad = self._opts(who, fields, src)
        if bad is not None:
            return bad
        save_as = fields.get("save_as_profile")
        if save_as:
            if not _real_admin(who):
                return self._forbidden(who, "config")
            if src.kind != "file":
                return _error(400, "validation", _(
                    "save_as_profile keeps an environment sent as a text, a file or vars: a "
                    "saved profile is one already."), path="save_as_profile")
            bad2 = await self._save_as(who, str(save_as), src, m.id)
            if bad2 is not None:
                return bad2
        return await self._run_apply(request, who, m, src, fields, opts)

    async def _run_apply(self, request: Request, who: Who, m: Any, src: Source,
                         fields: dict[str, Any], opts: dict[str, Any]) -> Response:
        try:
            job = await self.state.bootenv.start_apply(m.id, who, src,
                                                       values=fields.get("values"), **opts)
        except SequenceError as e:
            return _invalid(e)
        except LookupError as e:
            # (the mapping has no default environment any more; anything else that is
            # missing — a profile, also one whose name has "default" in it — says so)
            if src.kind == "default" and self.state.bootenv.default_of(m.id) is None:
                return self._no(who, "default")
            return _error(404, "not_found", str(e))
        except JobRefused as e:
            return self._refused(who, e)
        return await self._job_answer(request, who, job)

    async def _save_as(self, who: Who, name: str, src: Source, mid: str
                       ) -> Optional[Response]:
        """A text kept as a profile (an admin's save_as_profile): of the mapping's board's
        type, the profile-only options of the profile named (or the default
        environment's, or the built-in ones: BootEnv.profile_part)."""
        if not NAME.fullmatch(name):
            return _error(400, "validation", "save_as_profile: 1-64 letters, digits, '.', "
                          "'_' or '-'", path="save_as_profile")
        try:
            base, _n = self.state.bootenv.profile_part(mid, src.base)
        except LookupError as e:
            return _error(404, "not_found", str(e))
        except SequenceError as e:   # (one that can't be read, or of the other type)
            return _invalid(e)
        try:
            # (the text's values exactly: a brace is no parameter in it)
            item, _w = parse_profile({**view(base, name), "params": [],
                                      "vars": {k: literal(v) for k, v in src.vars.items()}},
                                     base)
            async with self.state.edit_config():
                profiles = self._section().setdefault("profiles", {})
                if name in profiles:
                    raise _Taken(_("There is a profile named “{0}” already.").format(name))
                if len(profiles) >= PROFILES_MAX:
                    raise ConfigError(_("At most {0} profiles can be kept.").format(PROFILES_MAX))
                profiles[name] = item
        except SequenceError as e:
            return _invalid(e)
        except _Taken as e:
            return _error(409, "conflict", str(e))
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "bootenv_profile_add", f"“{name}” from {src.text_name}")
        return None

    async def var_get(self, request: Request, who: Who) -> Response:
        return await self._var(request, who, "get")

    async def var_read(self, request: Request, who: Who) -> Response:
        """The pages read a variable with a POST (a job is started: no side-effecting GET a
        page of another site could make)."""
        return await self._var(request, who, "get")

    async def var_put(self, request: Request, who: Who) -> Response:
        return await self._var(request, who, "set")

    async def var_delete(self, request: Request, who: Who) -> Response:
        return await self._var(request, who, "delete")

    async def _var(self, request: Request, who: Who, op: str) -> Response:
        m = self._mapping(request)
        if m is None:
            return self._no(who, "mapping")
        if (none := self._no_bootloader(who, m.id)) is not None:
            return none
        name = request.path_params["name"]
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        body: dict[str, Any] = {}
        if op == "set":
            body, bad = await _json(request)
            if bad is not None:
                return bad
            if not isinstance(body.get("value"), str):
                return _error(400, "validation", "value: text", path="value")
        elif request.method == "POST" or op == "delete":
            raw = await request.body()
            if raw.strip():
                body, bad = await _json(request)
                if bad is not None:
                    return bad
        q = request.query_params
        try:
            save = bool_field(body.get("save", q.get("save")))
            force = bool(bool_field(body.get("force", q.get("force"))))
            reset = bool_field(body.get("reset", q.get("reset")))
            ack = bool(bool_field(body.get("ack_unsaved", q.get("ack_unsaved"))))
        except ValueError:
            return _error(400, "validation", "save, force, reset and ack_unsaved are true or "
                                             "false")
        if force and not _admin(who):
            return self._forbidden(who, "admin")
        profile = str(body.get("profile", q.get("profile", "")) or "")
        bad = self._profile_param(who, m.id, profile)
        if bad is not None:
            return bad
        try:
            job = self.state.bootenv.start_var(m.id, who, name, body.get("value"), op=op,
                                               save=save is not False, force=force,
                                               profile=profile, reset=reset,
                                               ack_unsaved=ack)
        except JobRefused as e:
            return self._refused(who, e)
        return await self._job_answer(request, who, job)

    # ---------------- bulk
    async def bulk(self, request: Request, who: Who) -> Response:
        body, bad = await _json(request)
        if bad is not None:
            return bad
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        text = body.pop("text", None) if isinstance(body.get("text"), str) else None
        if body.get("default"):
            src: Optional[Source] = Source("default")
        else:
            src, bad = await self._source(who, "", body, text)
            if bad is not None:
                return bad
            if src is not None and src.kind != "default" and \
                    (stray := _refuse_stray(body)) is not None:
                return stray
            if src is not None and src.kind == "default":
                unused = _unused({k: v for k, v in body.items() if k not in BULK_FIELDS}, "merge")
                targets_ = body.get("targets")
                if any(isinstance(t, dict) and t.get("values") for t in (
                        targets_ if isinstance(targets_, list) else [])):
                    unused.append("targets.values")
                if unused:
                    return _refuse_unused(unused)
        if src is None:
            return _error(400, "validation")
        opts, bad = self._opts(who, body, src)
        if bad is not None:
            return bad
        try:
            targets = await asyncio.to_thread(self._targets, body, src)   # (a CSV: off the loop)
        except SequenceError as e:
            return _invalid(e)
        await person_acts(self.state, who.actor, (mapping_key(t.mapping) for t in targets),
                          "wrote the bootloader environment", who.ip)
        try:
            group = await self.state.bootenv.start_bulk(who, src, targets, **opts)
        except SequenceError as e:
            return _invalid(e)
        except LookupError as e:
            return _error(404, "not_found", str(e))
        except JobRefused as e:
            return self._refused(who, e)
        if wait:
            await asyncio.gather(*(self.state.sequences.wait(j, wait)
                                   for j in group.running_jobs()))
        status = group.status()
        url = _status_url(request, who, f"bulks/{group.id}")
        return JSONResponse({"bulk": status, "status_url": url},
                            status_code=200 if status["state"] == "done" else 202)

    def _targets(self, body: dict[str, Any], src: Source) -> list[Target]:
        names: set[str] = set()
        if src.kind == "profile":
            item = sect.profile(self._section(), src.name)
            names = {p.get("name") for p in (item or {}).get("params") or []}
        mappings = body.get("mappings")
        if mappings is not None and (not isinstance(mappings, list) or not all(
                isinstance(x, str) for x in mappings)):
            raise SequenceError("mappings", "must be a list of mapping ids")
        if isinstance(body.get("csv"), str):
            targets, key = parse_rows_csv(body["csv"], names,
                                          mapping_refs(self.state.config.mappings))
            if key == "serial#":
                if not mappings:
                    raise SequenceError("mappings", "a CSV by serial# needs the mappings to "
                                                    "run on")
                rows = targets[0].by_serial
                return [Target(mid, by_serial=rows) for mid in mappings]
            return targets
        if isinstance(body.get("targets"), list):
            out = []
            for i, t in enumerate(body["targets"]):
                if not isinstance(t, dict) or not isinstance(t.get("mapping"), str):
                    raise SequenceError(f"targets[{i}]", "must be {\"mapping\": id, "
                                                         "\"values\": {...}}")
                out.append(Target(t["mapping"], _values(t.get("values"),
                                                        f"targets[{i}].values")))
            return out
        if mappings:
            values = _values(body.get("values"), "values")
            return [Target(mid, dict(values)) for mid in mappings]
        raise SequenceError("targets", "give targets, csv or mappings")

    # ---------------- jobs
    async def jobs_list(self, request: Request, who: Who) -> Response:
        return JSONResponse({"jobs": self.state.bootenv.listing(
            request.query_params.get("mapping", ""))})

    async def _bootenv_job(self, jid: str, transcript: int = 0) -> Optional[dict[str, Any]]:
        status = await self.state.sequences.status_of(jid, transcript=transcript)
        return status if status is not None and status.get("kind") == KIND else None

    async def job_get(self, request: Request, who: Who) -> Response:
        jid = request.path_params["jid"]
        wait = _wait_s(request)
        if isinstance(wait, Response):
            return wait
        job = self.state.sequences.get(jid)
        if job is not None and job.kind == KIND and wait:
            await self.state.sequences.wait(job, wait)
        status = await self._bootenv_job(jid, _transcript_count(request, who))
        if status is None:
            return self._no(who, "job")
        return JSONResponse(status, status_code=200 if status.get("ended") else 202
                            if wait else 200)

    async def job_transcript(self, request: Request, who: Who) -> Response:
        jid = request.path_params["jid"]
        if await self._bootenv_job(jid) is None:
            return self._no(who, "job")
        text = await self.state.sequences.transcript_text(jid) or ""
        return Response(text.encode("utf-8"), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="bootenv-{jid}.txt"'})

    async def job_stop(self, request: Request, who: Who) -> Response:
        jid = request.path_params["jid"]
        if await self._bootenv_job(jid) is None:
            return self._no(who, "job")
        if (job := self.state.sequences.get(jid)) is not None and job.running:
            await person_acts(self.state, who.actor, [mapping_key(job.mapping_id)],
                              "stopped a job", who.ip)
        return JSONResponse(self.state.sequences.stop(jid, who) or {})

    async def bulk_get(self, request: Request, who: Who) -> Response:
        group = self.state.bootenv.get_bulk(request.path_params["bid"])
        if group is None:
            return self._no(who, "job")
        return JSONResponse(group.status())

    async def bulk_stop(self, request: Request, who: Who) -> Response:
        group = self.state.bootenv.stop_bulk(request.path_params["bid"], who)
        if group is None:
            return self._no(who, "job")
        return JSONResponse(group.status())

    async def mappings(self, request: Request, who: Who) -> Response:
        """The mappings, whether a job can run on each now, its default environment and
        its bootloader's type and status (the bulk dialog, the page)."""
        from ...sequences.port import unsupported_code
        out = []
        dumps: dict[str, str] = {}
        for m in list(self.state.config.mappings):
            code, _t = unsupported_code(m, self.state.supervisor.get_runner(m.id))
            d = self.state.bootenv.default_of(m.id)
            out.append({"id": m.id, "name": m.name, "supported": not code, "reason": code,
                        "default": d.get("profile") if d else None,
                        "default_mode": d.get("mode") if d else None,
                        "bootloader": await self._bootloader(m.id, dumps)})
        return JSONResponse({"mappings": out})

    async def settings_get(self, request: Request, who: Who) -> Response:
        """The bootloader environment's settings (the webhook resets' queue per PDU), the
        requests under way per target (admins see the targets) and the mappings whose
        power-on request is still pending."""
        env = self.state.bootenv
        out: dict[str, Any] = {"reset_queue": sect.reset_queue(self._section()),
                               "power_on_pending": env.power.all_pending(_real_admin(who)),
                               "power_store_unreadable": env.power.store.unreadable}
        if _real_admin(who):
            out["queue"] = env.resetq.waiting()
        return JSONResponse(out)

    async def settings_put(self, request: Request, who: Who) -> Response:
        """An admin's settings: {"reset_queue": {"in_flight", "gap_s", "wait_max_s"}}."""
        body, bad = await _json(request)
        if bad is not None:
            return bad
        unknown = sorted(set(body) - {"reset_queue"})
        if unknown:
            return _error(400, "validation", f"unknown fields: {', '.join(unknown)}")
        try:   # (only a missing key means the defaults; anything but an object is refused)
            queue = sect.parse_reset_queue(body.get("reset_queue", {}))
        except SequenceError as e:
            return _invalid(e)
        try:
            async with self.state.edit_config():
                self._section()["reset_queue"] = queue
        except ConfigError as e:
            return _not_saved(e)
        self._audit(who, "bootenv_settings_set",
                    "reset queue: {in_flight} at a time per PDU, {gap_s:g} s apart, at most "
                    "{wait_max_s:g} s waiting".format(**queue))
        return JSONResponse({"reset_queue": queue})

    def _power_key(self, request: Request) -> tuple[str, str]:
        """The record's key (a mapping id — also of a mapping deleted since) and a name."""
        mid = str(request.path_params.get("mid") or "")
        m = self.state.config.get_mapping(mid)
        record = self.state.bootenv.power.store.get(mid) or {}
        return mid, (m.name if m else record.get("mapping_name") or mid)

    async def power_on_retry(self, request: Request, who: Who) -> Response:
        """An admin: a kept power-on request sent again now (its pinned request), or —
        {"use_current": true} — the profile's current request used instead (old and new
        target in the answer and the audit); the answer of that try (at most 60 s waited
        for). Refused (409) while its reset's job still sends it."""
        mid, name = self._power_key(request)
        power = self.state.bootenv.power
        if power.store.get(mid) is None:
            return self._no(who, "power-on request")
        body: dict[str, Any] = {}
        if (await request.body()).strip():
            body, bad = await _json(request)
            if bad is not None:
                return bad
        use = body.get("use_current", False)
        if not isinstance(use, bool):
            return _error(400, "validation", "use_current: true or false", path="use_current")
        if use and not (isinstance(body.get("token"), str) and isinstance(body.get("expect"),
                                                                          str)):
            return _error(400, "validation", "use_current needs the token and the expect "
                                             "digest the page showed (GET …/bootenv/default "
                                             "or /bootenv/settings, as an admin)")
        outcome: dict[str, Any] = {"mapping": mid}
        try:
            if use:
                old, new = await power.adopt(mid, body["token"], body["expect"])
                outcome.update({"retargeted": {"from": old, "to": new}})
                self._audit(who, "bootenv_power_on_retarget",
                            f"{name}: the profile's current power-on request is used: {old} "
                            f"→ {new}")
            status = await asyncio.wait_for(power.retry(mid, {"ip": who.ip,
                                                              "user": who.label}), 60)
            outcome.update({"sent": True, "status": status})
        except powermod.PowerOnBusy as e:
            return _error(409, "busy", str(e))
        except powermod.PowerOnStale as e:   # (what is there now, to confirm again)
            return _error(409, "changed", str(e),
                          power_on_pending=self.state.bootenv.power_pending(mid, True))
        except (powermod.PowerOnFailed, KeyError) as e:
            outcome.update({"sent": False, "error": str(e)})
        except asyncio.TimeoutError:
            outcome.update({"sent": False, "error": "no answer within 60 s: it is retried in "
                                                    "the background"})
        except OSError as e:   # (after the timeout, which is one since Python 3.11)
            return _error(500, "not_saved", f"the power-on store could not be written: {e}")
        self._audit(who, "bootenv_power_on_retry", f"{name}: " + (
            f"answered HTTP {outcome['status']}" if outcome.get("sent") else
            f"not answered ({outcome.get('error', '')})"))
        outcome["power_on_pending"] = self.state.bootenv.power_pending(mid, True)
        return JSONResponse(outcome)

    async def power_on_cancel(self, request: Request, who: Who) -> Response:
        """An admin checked the board's power: its kept power-on request is dropped (the
        mapping is no longer blocked). Refused (409) while its reset's job still sends it,
        or when ?token= is not the record's (a newer one came meanwhile)."""
        mid, name = self._power_key(request)
        token = request.query_params.get("token", "")
        if self.state.bootenv.power.store.get(mid) is None:
            return self._no(who, "power-on request")
        if not token:
            return _error(400, "validation", "token: the record's token as the page showed it "
                                             "(GET …/bootenv/default or /bootenv/settings)",
                          path="token")
        try:
            done = await self.state.bootenv.power.cancel(mid, token)
        except powermod.PowerOnBusy as e:
            return _error(409, "busy", str(e))
        except powermod.PowerOnStale as e:
            return _error(409, "changed", str(e))
        except OSError as e:
            return _error(500, "not_saved", f"the power-on store could not be written: {e}")
        if not done:
            return self._no(who, "power-on request")
        self._audit(who, "bootenv_power_on_cancel", f"{name}: an admin checked the board's "
                                                    "power")
        return JSONResponse({"mapping": mid, "power_on_pending": None, "cancelled": True})

    async def power_unreadable_ack(self, request: Request, who: Who) -> Response:
        """An admin checked the boards' power after power-on.json could not be parsed: the
        bad files are marked acknowledged (the alarm goes, also for the next start); the
        records read from them stay listed until each is sent or cancelled. A file that
        can't be read at all is not acknowledged here: it is read again until it can be."""
        store = self.state.bootenv.power.store
        if not store.unreadable:
            return self._no(who, "alarm")
        if store.transient:
            return _error(409, "busy", "power-on.json can't be read at all (permissions, an "
                                       "I/O error): it is read again every 30 s; fix the "
                                       "file's access first")
        why = store.unreadable
        files = await asyncio.to_thread(store.acknowledge)
        self._audit(who, "bootenv_power_unreadable_ack", f"{why} (acknowledged: "
                                                         f"{', '.join(files) or '-'})")
        return JSONResponse({"power_store_unreadable": store.unreadable, "acknowledged": files})

    async def preview(self, request: Request, who: Who) -> Response:
        """The variables a profile writes with these values (nothing is sent)."""
        body, bad = await _json(request)
        if bad is not None:
            return bad
        name = body.get("profile")
        item = sect.profile(self._section(), name) if isinstance(name, str) else None
        if item is None:
            return self._no(who, "profile")
        try:
            vals = resolve_values(item, body.get("values"), partial=True)
            # (only what was given: the form shows the preview while it is filled in)
            await check_patterns(item, {k: v for k, v in vals.items()
                                        if (body.get("values") or {}).get(k)})
        except SequenceError as e:
            return _invalid(e)
        return JSONResponse({"profile": name, "values": vals,
                             "vars": resolved_vars(item, vals),
                             "params": item.get("params") or []})


# ---------------------------------------------------------------- the routes
# (method, path, who: operator | admin | config, BootenvCalls method, body limit); a
# path starting with /mappings is under the mappings', the others under /bootenv
CALLS: tuple[tuple[str, str, str, str, int], ...] = (
    ("GET", "/bootenv/profiles", "operator", "profiles_list", 0),
    ("POST", "/bootenv/profiles", "config", "profile_add", JSON_MAX),
    ("GET", "/bootenv/profiles/{name}", "operator", "profile_get", 0),
    ("PUT", "/bootenv/profiles/{name}", "config", "profile_put", JSON_MAX),
    ("DELETE", "/bootenv/profiles/{name}", "config", "profile_delete", 0),
    ("POST", "/bootenv/preview", "operator", "preview", JSON_MAX),
    ("GET", "/bootenv/snapshots", "operator", "snapshots_list", 0),
    ("GET", "/bootenv/snapshots/{sid}", "operator", "snapshot_get", 0),
    ("DELETE", "/bootenv/snapshots/{sid}", "config", "snapshot_delete", 0),
    ("POST", "/bootenv/diff", "operator", "diff", JSON_MAX),
    ("GET", "/bootenv/defaults", "operator", "defaults_list", 0),
    ("GET", "/bootenv/rows", "operator", "rows", 0),
    ("GET", "/bootenv/settings", "operator", "settings_get", 0),
    ("PUT", "/bootenv/settings", "config", "settings_put", JSON_MAX),
    ("DELETE", "/bootenv/power-on/unreadable", "config", "power_unreadable_ack", 0),
    ("GET", "/bootenv/mappings", "operator", "mappings", 0),
    ("POST", "/bootenv/apply-bulk", "operator", "bulk", JSON_MAX),
    ("GET", "/bootenv/jobs", "operator", "jobs_list", 0),
    ("GET", "/bootenv/jobs/{jid}", "operator", "job_get", 0),
    ("GET", "/bootenv/jobs/{jid}/transcript", "operator", "job_transcript", 0),
    ("POST", "/bootenv/jobs/{jid}/stop", "operator", "job_stop", 0),
    ("GET", "/bootenv/bulks/{bid}", "operator", "bulk_get", 0),
    ("POST", "/bootenv/bulks/{bid}/stop", "operator", "bulk_stop", 0),
    ("POST", "/mappings/{mid}/bootenv/pull", "operator", "pull", 0),
    ("GET", "/mappings/{mid}/bootenv/default", "operator", "default_get", 0),
    ("PUT", "/mappings/{mid}/bootenv/default", "config", "default_put", JSON_MAX),
    ("DELETE", "/mappings/{mid}/bootenv/default", "config", "default_delete", 0),
    ("GET", "/mappings/{mid}/bootloader", "operator", "board_get", 0),
    ("PUT", "/mappings/{mid}/bootloader", "config", "board_put", JSON_MAX),
    ("DELETE", "/mappings/{mid}/bootenv/dirty", "config", "dirty_clear", 0),
    ("POST", "/mappings/{mid}/bootenv/power-on", "config", "power_on_retry", JSON_MAX),
    ("DELETE", "/mappings/{mid}/bootenv/power-on", "config", "power_on_cancel", 0),
    ("POST", "/mappings/{mid}/bootenv/apply", "operator", "apply", TEXT_MAX),
    ("POST", "/mappings/{mid}/bootenv/factory", "admin", "factory", TEXT_MAX),
    ("POST", "/mappings/{mid}/bootenv/vars/{name:path}/read", "operator", "var_read",
     JSON_MAX),
    ("PUT", "/mappings/{mid}/bootenv/vars/{name:path}", "operator", "var_put", JSON_MAX),
    ("DELETE", "/mappings/{mid}/bootenv/vars/{name:path}", "operator", "var_delete", JSON_MAX),
)
# the REST API's own (the spec's shapes): GET .../bootenv starts a pull (with a bearer
# token: no cross-site request can make it), .../bootenv/{name} a variable
API_ONLY: tuple[tuple[str, str, str, str, int], ...] = (
    ("GET", "/mappings/{mid}/bootenv", "operator", "pull", 0),
    ("GET", "/mappings/{mid}/bootenv/vars/{name:path}", "operator", "var_get", 0),
    ("GET", "/mappings/{mid}/bootenv/{name}", "operator", "var_get", 0),
    ("PUT", "/mappings/{mid}/bootenv/{name}", "operator", "var_put", JSON_MAX),
    ("DELETE", "/mappings/{mid}/bootenv/{name}", "operator", "var_delete", JSON_MAX),
)


def scope_routes() -> list[tuple[str, str]]:
    """(method, /api/v1 path template) a token with the scope bootenv-apply reaches: these
    calls, but not the admins' profile, default and snapshot edits (auth.SCOPE_PATTERNS)."""
    return [(method, API + path.replace(":path}", "}"))
            for method, path, need, _n, _l in CALLS + API_ONLY if need != "config"]


def _allowed(who: Who, need: str) -> bool:
    if need == "config":
        return _real_admin(who)
    return _rank(who) >= ROLE_RANK["admin" if need == "admin" else "operator"]


def _api_endpoint(calls: BootenvCalls, handler: Handler, need: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        who = who_of_token(request)
        if not _allowed(who, need):
            return calls._forbidden(who, need if need != "operator" else "")
        return await handler(request, who)
    return endpoint


def _ui_endpoint(ctx: Ctx, handler: Handler, need: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator" if need == "operator" else "admin"):
            return deny
        who = who_of_session(request)
        if who is None:
            return _error(401, "unauthorized")
        if (how := _ON_THE_BOARD.get(handler.__name__)) and (
                mid := request.path_params.get("mid")):
            await person_acts(ctx.state, who.actor, [mapping_key(mid)], how, who.ip)
        return await handler(request, who)
    return endpoint


# the calls that talk to the board (BootenvCalls method: what a person did, for the desk)
_ON_THE_BOARD = {
    "pull": "read the bootloader environment", "apply": "wrote the bootloader environment",
    "factory": "wrote the bootloader environment", "var_read": "read a bootloader variable",
    "var_put": "wrote a bootloader variable", "var_delete": "deleted a bootloader variable"}


def _route(base: str, calls: BootenvCalls, row: tuple[str, str, str, str, int],
           wrap: Callable[[Handler, str], Callable[..., Any]]) -> Route:
    from ..starlette_compat import Route as LimitedRoute
    method, path, need, name, limit = row
    return LimitedRoute(base + path, wrap(getattr(calls, name), need), methods=[method],
                        max_body_size=limit or None)


def api_routes(state: AppState) -> list[Route]:
    """The REST API's calls (build_api_routes takes them in, before the mappings' generic
    POST /mappings/{mid}/{action})."""
    calls = BootenvCalls(state)

    def wrap(h: Handler, need: str) -> Callable[..., Any]:
        return _api_endpoint(calls, h, need)
    return [_route(API, calls, row, wrap) for row in CALLS + API_ONLY]


def routes(ctx: Ctx) -> list[Route]:
    """The pages' calls (/api/...) and /bootenv, the Bootloader page's old address."""
    from starlette.routing import Route as PlainRoute

    calls = BootenvCalls(ctx.state)

    def wrap(h: Handler, need: str) -> Callable[..., Any]:
        return _ui_endpoint(ctx, h, need)

    async def page(request: Request) -> Response:
        """3.8.0: the Bootloader page is gone; a bookmark of it leads to its profiles and
        reset queue in Settings (whose section only operators and admins get)."""
        return proxy.redirect(request, "/settings#bootloader-profiles")

    return [*(_route(UI, calls, row, wrap) for row in CALLS),
            PlainRoute("/bootenv", page, methods=["GET"])]


# ---------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    def obj(doc: str, **props: Any) -> dict[str, Any]:
        return {"type": "object", "description": doc, "properties": props}
    s, a, o, b = ({"type": "string"}, {"type": "array"}, {"type": "object"},
                  {"type": "boolean"})
    return {
        "BootenvProfile": obj(
            "A bootloader environment profile: what an apply writes. `type` (uboot | custom: "
            "it runs only on a mapping whose board is of that type), `vars` (name: value; "
            "\"\" deletes; {param} filled in, ${var} is U-Boot's), `params` (as a console "
            "sequence's), `options`: method auto|A|B|C, ram_addr, protected, volatile, save, "
            "reboot_verify. Since 3.8.0 the connection settings are each mapping's "
            "(BootenvBoard: GET / PUT /mappings/{mid}/bootloader): a profile may still "
            "be given and keeps the options prompt, char_delay_ms, line_delay_ms, echo, "
            "line_max, max_args, timeout_s, autoboot, reset and linux, `custom` and "
            "`credentials` (REDACTED when set; sending REDACTED keeps one, \"\" clears "
            "it) — as 3.7 had them, kept for a downgrade but not used; a PUT that leaves "
            "them out keeps the stored ones. "
            "On POST also `text` (an environment's text instead of vars) or `from_snapshot`. "
            "Read only: `problem`, `used_by` (the ids of the mappings whose default "
            "environment it is), `used_by_names` (their names, in the same order) and "
            "`legacy_board` (true: it carries such 3.7 settings other than the built-in "
            "ones).",
            name=s, type={"type": "string", "enum": ["uboot", "custom"]}, description=s,
            vars=o, params=a, options=o, custom=o, credentials=o, problem=s, used_by=a,
            used_by_names=a, legacy_board=b),
        "BootenvDefaultView": obj(
            "A mapping's default environment and how its board differs: default "
            "(BootenvDefault, null: none), latest (its newest snapshot without vars, null: "
            "none), diff (from the board to the default, as BootenvDiff's; null: not known), "
            "dirty (the unsaved-changes mark, null: none), power_on_pending (a kept power-on "
            "request, null: none), problem (why the default can't be used)",
            mapping=s, name=s,
            default={"allOf": [{"$ref": "#/components/schemas/BootenvDefault"}],
                     "nullable": True},
            latest={"type": "object", "nullable": True},
            diff={"type": "array", "nullable": True, "items": o},
            dirty={"type": "object", "nullable": True},
            power_on_pending={"type": "object", "nullable": True}, problem=s),
        "BootenvDefaultSet": obj(
            "A mapping's default environment as it is now (null: removed)", mapping=s,
            default={"allOf": [{"$ref": "#/components/schemas/BootenvDefault"}],
                     "nullable": True}),
        "BootenvDefaults": obj(
            "Every mapping's default environment",
            mappings={"type": "array", "items": obj(
                "One mapping", mapping=s, name=s,
                default={"allOf": [{"$ref": "#/components/schemas/BootenvDefault"}],
                         "nullable": True}, problem=s, bootloader=o)}, may_edit=b),
        "BootenvBoard": obj(
            "A mapping's board: its bootloader's `type` (none: no bootloader — every job on "
            "the mapping is refused, 409 no_bootloader; uboot; custom: another bootloader or "
            "a device CLI) and how it is reached and talks. `options`: prompt, "
            "char_delay_ms, line_delay_ms, echo, line_max, max_args, timeout_s, autoboot "
            "{regex, key: space|enter|ctrl-c|text, timeout_s}, reset {method: none|command|"
            "dtr|rts|webhook, command, active, pulse_ms, webhook_mode, webhook_method, "
            "webhook_body, off_method, off_body, on_method, on_body, off_s, settle_s}, linux "
            "{user, shell_prompt, sudo, fw_printenv, fw_setenv, tmp_dir}; `custom` (the "
            "templates of type custom: set, delete, save, read, read_regex, factory, quote, "
            "errors; kept for every type); `credentials` (stop_string, login_password, "
            "webhook_url, webhook_off_url, webhook_on_url, webhook_header: REDACTED when "
            "set). A webhook reset is one request (webhook_mode single: webhook_url, "
            "webhook_method, webhook_body) or two (two_step: webhook_off_url, off_method, "
            "off_body, then off_s seconds — 0–300, default 5 —, then webhook_on_url, "
            "on_method, on_body), with the default environment's values as parameters, "
            "each through the reset queue per PDU (GET /bootenv/settings); the power-on "
            "request is sent once the board's own power-off request has ended, ahead in "
            "the queue and never timed out there, whatever happens after the off went out, "
            "and retried in the background until it is answered or an admin cancels it "
            "(POST / DELETE .../bootenv/power-on). PUT: a key left out takes its default; a "
            "secret sent as REDACTED (or left out) keeps the stored one, \"\" clears it.",
            type={"type": "string", "enum": ["none", "uboot", "custom"]}, options=o,
            custom=o, credentials=o),
        "BootenvBoardView": obj(
            "A mapping's board as shown: `board` (BootenvBoard, secrets REDACTED), "
            "`problem` (settings this version can't read: kept, and no job runs), "
            "`may_edit` (an admin account or token)",
            mapping=s, name=s, board={"$ref": "#/components/schemas/BootenvBoard"},
            problem=s, may_edit=b,
            rev={"type": "string", "description": "the board's revision (API 1.11.0): a "
                 "PUT that sends it back is refused (409 changed) when the board changed "
                 "since"}),
        "BootenvRows": {
            "type": "object", "description": (
                "Every mapping's bootloader by its id: {type: none|uboot|custom, status, "
                "dirty}. status: \"\" (type none), no_default, unread (a default "
                "environment, no snapshot yet), same / differs (the newest snapshot against "
                "the default environment, as GET .../bootenv/default's diff), problem (the "
                "default environment can't be used: its profile is gone, unreadable or of "
                "the other type); dirty: the mapping has an unsaved-changes mark."),
            "additionalProperties": obj("A mapping's bootloader", type=s, status=s,
                                        dirty=b)},
        "BootenvProfiles": obj("The profiles", profiles={"type": "array", "items": {
            "$ref": "#/components/schemas/BootenvProfile"}}, may_edit=b, admin=b),
        "BootenvSnapshot": obj(
            "An environment read from a board: kind pull | backup (before an apply) | "
            "after; identity {serial#, ethaddr, board, board_name, version}; vars; size "
            "[used, limit]; multiline (values over several lines, never written back)",
            id=s, mapping=s, mapping_name=s, kind=s, taken={"type": "number"}, by=s, job=s,
            identity=o, vars=o, size=a, multiline=a, notes=a),
        "BootenvSnapshots": obj("Snapshots (without vars; `count`)", snapshots=a),
        "BootenvDiff": obj("The difference from a to b: [{name, change: added|removed|"
                           "changed, a, b}]", a=s, b=s, diff=a),
        "BootenvDefault": obj("A mapping's default environment", profile=s, values=o,
                              mode={"type": "string", "enum": ["merge", "exact"]},
                              ram_addr=s, expect=o),
        "BootenvJobStarted": obj(
            "A job started: its id, where to poll it, its status (a ConsoleJob of kind "
            "bootenv; result.bootenv has op, mode, method, plan, probe, backup and after "
            "snapshot ids, verify {ok, mismatch}, reboot, persistent, warnings, diff; a "
            "pull: snapshot, identity, vars; a variable: name, value; after a failure: "
            "rollback (reset | restored | failed), dirty, storage (unknown), note)",
            job=s, status_url=s, status={"$ref": "#/components/schemas/ConsoleJob"}),
        "BootenvDirty": obj("The unsaved-changes mark of a mapping, cleared: whether there "
                            "was one", mapping=s, dirty={"type": "object", "nullable": True},
                            cleared={"type": "boolean"}),
        "BootenvSettings": obj(
            "The bootloader environment's settings: the webhook resets' queue per PDU "
            "(target: scheme, host, port) — in_flight requests at a time to a target (1–16, "
            "default 1), gap_s seconds between requests to it (0–60, default 1), wait_max_s "
            "a request may wait before its reset fails (5–3600, default 300); GET also has "
            "power_on_pending (mapping: {since, job, target, tries, error}: a two-step "
            "reset's power-on request not answered yet) and, for admins, queue (target: "
            "{running, waiting})",
            reset_queue=obj("The queue's settings", in_flight={"type": "integer"},
                            gap_s={"type": "number"}, wait_max_s={"type": "number"}),
            power_on_pending=o, queue=o),
    }


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    json_body = {"required": True, "content": {"application/json": {"schema": o()}}}
    who = (" An operator or admin token, or one with the scope bootenv-apply (feature "
           "`bootloader-env`, API 1.10.0).")
    adm = (" An admin token or one with the scope bootenv-apply (feature `bootloader-env`).")
    cfg = " An admin's token (feature `bootloader-env`)."

    def p(name: str) -> dict[str, Any]:
        return {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
    wait_q = {"name": "wait", "in": "query", "required": False,
              "schema": {"type": "number", "minimum": 0, "maximum": WAIT_MAX_S},
              "description": f"wait up to this many seconds (at most {WAIT_MAX_S:g}) for the "
                             "job to end: 200 when it did, 202 while it runs"}
    profile_q = {"name": "profile", "in": "query", "required": False,
                 "schema": {"type": "string"},
                 "description": "the profile whose profile-only options (method, protected "
                                "variables, ...) are used, of the board's type; default: "
                                "the mapping's default environment's. The connection "
                                "settings (prompt, reset, autoboot, login) are the "
                                "mapping's board's"}
    started = ("202", "BootenvJobStarted", "{job, status_url, status} (200 with ?wait= when "
                                          "it ended)")
    apply_text = (
        "Apply to the board. JSON {\"profile\": name, \"values\": {param: value}, \"mode\": "
        "merge|exact|factory, \"method\": auto|A|B|C, \"verify\": \"reboot\" (also reset and "
        "read it again; needs a reset in the mapping's board settings), \"save\": false (no "
        "saveenv), \"reset\": true | false (a reset is made only with the reset an admin "
        "set in the mapping's board settings — none by default; absent: only a board whose "
        "prompt answers but is not "
        "the bootloader's, when nobody is connected and nobody used the console for 60 s; "
        "true: also a board that does not answer, on the same conditions), \"reset_first\": "
        "true (reset before anything: clears an unsaved-changes mark of this board), "
        "\"ack_unsaved\": true (a reset may lose a RAM copy a failed or unanswered saveenv "
        "left: without it no reset is made then), \"new_board\": true (an admin: a "
        "never-saved board's \"bad CRC, using default environment\" is no reason to stop), "
        "\"force\": true (env default -f, setenv -f on protected variables), \"ram_addr\", "
        "\"expect\": {\"serial#\": ...}}; or the environment itself: {\"text\" | \"vars\"} in JSON, a "
        "multipart form with `file` (and the fields), or a text/plain body (the fields as "
        "query parameters): name=value lines as fw_printenv prints them, or as U-Boot's "
        "printenv and `env export -t` do (format=export), written exactly as they are (a "
        "text has no parameters: values are refused); "
        "\"profile\" then names the profile whose profile-only options are used, "
        "\"save_as_profile\" (an admin) keeps it as a profile. With no profile and no text "
        "the mapping's default environment is applied in the mode an admin chose (an "
        "operator may run it); a field that has no use then (a misspelt name, values, another "
        "mode) is refused (400). A profile of the other type than the mapping's board is "
        "refused (400, path profile). Operators: saved profiles in merge mode; exact, "
        "factory, force, ram_addr and a text need an admin or the scope bootenv-apply. 404 "
        "no such mapping / profile / default environment; 409 busy, unsupported mapping or "
        "no_bootloader (the mapping's board is of type none)." + who)
    return {
        "/bootenv/profiles": {
            "get": op("Bootloader environment profiles (credentials REDACTED)",
                      ("200", "BootenvProfiles", "the profiles"), operator=True,
                      description=who.strip()),
            "post": op("Add a profile", ("201", "BootenvProfile", "the profile and warnings"),
                       "BadRequest", "Conflict", write=True, body=json_body,
                       description="Body: BootenvProfile with `name`; or {\"name\", \"text\"} "
                                   "(an environment's text) or {\"name\", \"from_snapshot\": "
                                   "id} (save a snapshot as a profile)." + cfg)},
        "/bootenv/profiles/{name}": {
            "get": op("A profile", ("200", "BootenvProfile", "the profile"), "NotFound",
                      operator=True, parameters=[p("name")], description=who.strip()),
            "put": op("Replace a profile", ("200", "BootenvProfile", "the profile"),
                      "BadRequest", "NotFound", write=True, parameters=[p("name")],
                      body=json_body, description="REDACTED credentials keep the stored "
                                                  "ones." + cfg),
            "delete": op("Delete a profile", ("200", "Deleted", "deleted"), "NotFound",
                         "Conflict", write=True, parameters=[p("name")],
                         description="409 in_use while it is a mapping's default "
                                     "environment." + cfg)},
        "/bootenv/preview": {
            "post": op("The variables a profile writes with these values",
                       ("200", "BootenvProfile", "profile, values, vars, params"),
                       "BadRequest", "NotFound", write=True, body=json_body,
                       description="Body {\"profile\", \"values\"}; nothing is sent." + who)},
        "/bootenv/snapshots": {
            "get": op("Snapshots of the boards' environments", ("200", "BootenvSnapshots",
                                                                "newest first"),
                      operator=True, parameters=[{"name": "mapping", "in": "query",
                                                  "required": False,
                                                  "schema": {"type": "string"}}],
                      description="The last 100 of each mapping are kept." + who)},
        "/bootenv/snapshots/{sid}": {
            "get": op("A snapshot", ("200", "BootenvSnapshot", "the snapshot"), "NotFound",
                      operator=True, parameters=[p("sid")], description=who.strip()),
            "delete": op("Delete a snapshot", ("200", "Deleted", "deleted"), "NotFound",
                         write=True, parameters=[p("sid")], description=cfg.strip())},
        "/bootenv/diff": {
            "post": op("The difference of two environments", ("200", "BootenvDiff", "a, b, "
                                                              "diff"),
                       "BadRequest", "NotFound", write=True, body=json_body,
                       description="Body {\"a\": side, \"b\": side, \"values\": {...}, "
                                   "\"only_b\": true (only b's variables)}; a side is "
                                   "{\"snapshot\": id} | {\"latest\": mapping} | {\"profile\": "
                                   "name} | {\"default\": mapping} | {\"vars\": {...}} | "
                                   "{\"text\": \"...\"}. U-Boot's runtime variables (ver, "
                                   "stdout, filesize, ...) are left out." + who)},
        "/bootenv/settings": {
            "get": op("The bootloader environment's settings (the reset queue)",
                      ("200", "BootenvSettings", "{reset_queue, power_on_pending, queue}"),
                      operator=True, description=who.strip()),
            "put": op("Change the bootloader environment's settings",
                      ("200", "BootenvSettings", "{reset_queue}"), "BadRequest", write=True,
                      body=json_body, description="Body {\"reset_queue\": {\"in_flight\", "
                                                  "\"gap_s\", \"wait_max_s\"}} (a key left "
                                                  "out: its default)." + cfg)},
        "/bootenv/power-on/unreadable": {
            "delete": op("Acknowledge an unreadable power-on store",
                         ("200", "BootenvSettings", "{power_store_unreadable: \"\"}"),
                         "NotFound", write=True,
                         description="power-on.json (the kept power-on requests of two-step "
                                     "resets) could not be read: it was moved aside and every "
                                     "bootloader environment job is refused until an admin has "
                                     "checked the boards' power and says so here." + cfg)},
        "/bootenv/defaults": {
            "get": op("The mappings' default environments", ("200", "BootenvDefaults",
                                                            "{mappings: [{mapping, name, "
                                                            "default, problem, bootloader}]}"),
                      operator=True, description="bootloader: {type, status} as in GET "
                                                 "/bootenv/rows." + who)},
        "/bootenv/rows": {
            "get": op("Every mapping's bootloader type, status and unsaved-changes mark",
                      ("200", "BootenvRows", "{mapping id: {type, status, dirty}}"),
                      operator=True,
                      description="Cheap to ask often (the dashboard, once per refresh): "
                                  "a snapshot is read again only when a newer one came or "
                                  "the default environment, its profile or the board's type "
                                  "changed." + who)},
        "/bootenv/mappings": {
            "get": op("The mappings, whether a job can run on each and its default",
                      ("200", "ConsoleMappings", "{mappings: [{id, name, supported, reason, "
                       "default, default_mode, bootloader}]}"), operator=True,
                      description="bootloader: {type, status} as in GET /bootenv/rows." +
                                  who)},
        "/bootenv/apply-bulk": {
            "post": op("Apply to many boards", ("202", "ConsoleRun", "{bulk, status_url}"),
                       "BadRequest", write=True, body=json_body, parameters=[wait_q],
                       description="Body as an apply's ({\"profile\" | \"default\": true | "
                                   "\"text\" | \"vars\"}, mode, method, ...) and the boards: "
                                   "{\"targets\": [{\"mapping\", \"values\"}]}, {\"mappings\": "
                                   "[ids]} (the same values / their defaults), or {\"csv\": "
                                   "text} with a header row of `mapping` (id or name) or "
                                   "`serial#` (with \"mappings\": each board picks its row "
                                   "by the serial# it reports; a board without a row stops "
                                   "at its identity) and the parameters. Every target is "
                                   "checked first (400 with `rows`)." + who)},
        "/bootenv/jobs": {
            "get": op("Bootloader environment jobs", ("200", "ConsoleJobs", "running, then "
                                                                            "finished"),
                      operator=True, parameters=[{"name": "mapping", "in": "query",
                                                  "required": False,
                                                  "schema": {"type": "string"}}],
                      description=who.strip())},
        "/bootenv/jobs/{jid}": {
            "get": op("A bootloader job's status, steps and result", ("200", "ConsoleJob",
                                                                      "the job"),
                      "NotFound", operator=True,
                      parameters=[p("jid"), wait_q, {"name": "transcript", "in": "query",
                                                     "required": False,
                                                     "schema": {"type": "integer"}}],
                      description="result.bootenv.verify has the read-back's differences." +
                                  who)},
        "/bootenv/jobs/{jid}/transcript": {
            "get": {"summary": "A bootloader job's transcript as a text file",
                    "security": [{"bearerAuth": []}], "parameters": [p("jid")],
                    "description": "What was sent and received (the stop string and the Linux "
                                   "password as ******)." + who,
                    "responses": {"200": {"description": "text/plain", "content": {
                        "text/plain": {"schema": {"type": "string"}}}},
                        **{code: {"$ref": f"#/components/responses/{name}"} for code, name in (
                            ("401", "Unauthorized"), ("403", "Forbidden"),
                            ("404", "NotFound"), ("503", "SetupIncomplete"))}}}},
        "/bootenv/jobs/{jid}/stop": {
            "post": op("Stop a bootloader job (a change to the RAM environment is rolled back)",
                       ("200", "ConsoleJob", "the job"), "NotFound", write=True,
                       parameters=[p("jid")], description=who.strip())},
        "/bootenv/bulks/{bid}": {
            "get": op("A bulk run", ("200", "ConsoleBulk", "its jobs"), "NotFound",
                      operator=True, parameters=[p("bid")], description=who.strip())},
        "/bootenv/bulks/{bid}/stop": {
            "post": op("Stop a bulk run", ("200", "ConsoleBulk", "its jobs"), "NotFound",
                       write=True, parameters=[p("bid")], description=who.strip())},
        "/mappings/{mid}/bootenv": {
            "get": op("Read the board's environment (a job; a snapshot)", started, "NotFound",
                      "Conflict", operator=True, parameters=[p("mid"), wait_q, profile_q],
                      description="The same as POST .../bootenv/pull. reset=true: reset "
                                  "a board that does not answer — with the profile's reset "
                                  "(none by default), when nobody is connected and nobody "
                                  "used the console for 60 s, and not after a saveenv whose "
                                  "outcome is unknown unless ack_unsaved=true (default: "
                                  "never)." + who)},
        "/mappings/{mid}/bootenv/pull": {
            "post": op("Read the board's environment (a job; a snapshot)", started,
                       "NotFound", "Conflict", write=True,
                       parameters=[p("mid"), wait_q, profile_q], description=who.strip())},
        "/mappings/{mid}/bootenv/default": {
            "get": op("The mapping's default environment and how its board differs",
                      ("200", "BootenvDefaultView", "{default, latest (snapshot), diff, dirty, "
                                                "power_on_pending}"),
                      "NotFound", operator=True, parameters=[p("mid")],
                      description=who.strip()),
            "put": op("Assign the mapping's default environment", ("200", "BootenvDefaultSet",
                                                                   "{mapping, default}"),
                      "BadRequest", "NotFound", write=True, parameters=[p("mid")],
                      body=json_body, description="Body BootenvDefault (mode merge or "
                                                  "exact); a profile of the other type than "
                                                  "the mapping's board is refused (400, path "
                                                  "profile). The board stays." + cfg),
            "delete": op("Remove the mapping's default environment", ("200", "BootenvDefaultSet",
                                                                      "{mapping, default}"),
                         "NotFound", write=True, parameters=[p("mid")],
                         description="The board stays." + cfg)},
        "/mappings/{mid}/bootloader": {
            "get": op("The mapping's board: its bootloader's type and connection settings",
                      ("200", "BootenvBoardView", "{mapping, name, board, problem, "
                                                  "may_edit}"),
                      "NotFound", operator=True, parameters=[p("mid")],
                      description="Secrets REDACTED. A mapping without board settings is "
                                  "of type none." + who),
            "put": op("Set the mapping's board", ("200", "BootenvBoardView",
                                                  "{mapping, name, board, problem, "
                                                  "may_edit}"),
                      "BadRequest", "NotFound", "Conflict", write=True,
                      parameters=[p("mid")], body=json_body,
                      description="Body BootenvBoard, and optionally `rev` (the GET's: a "
                                  "board changed since is refused, 409 changed, with the "
                                  "current `rev`): a key left out takes its default (also "
                                  "the type: none); REDACTED or a secret left out keeps the "
                                  "stored one, \"\" clears it; an unknown field or type is "
                                  "refused (400). Written at once (no live / default layer); "
                                  "type none keeps the other settings for later." + cfg)},
        "/mappings/{mid}/bootenv/power-on": {
            "post": op("Send a kept power-on request again now",
                       ("200", "BootenvSettings", "{mapping, sent, status | error, "
                                                  "power_on_pending}"),
                       "NotFound", write=True, parameters=[p("mid")],
                       body={"required": False,
                             "content": {"application/json": {"schema": o()}}},
                       description="A two-step reset's power-on request not answered yet is "
                                   "sent again at once — the request pinned when the board "
                                   "was switched off (a header-only change of the profile, a "
                                   "rotated token, is used by itself — not a Host or "
                                   "Forwarded line). {\"use_current\": true, \"token\": the "
                                   "record's token, \"expect\": its current_digest} — both as "
                                   "an admin's GET showed them, which has current_digest, "
                                   "request_shown and current_shown (method, the PDU's "
                                   "address with a fingerprint of the URL — never its path or "
                                   "query —, body) only while the profile resolves to another "
                                   "request: the profile's current request is used instead "
                                   "(answer and audit: the old and the new target; a try of "
                                   "the older request under way never removes it); 409 "
                                   "\"changed\" when either changed since, with "
                                   "power_on_pending as it is now, to confirm again. The "
                                   "answer of that try, at most 60 s (it is retried in the "
                                   "background anyway); 409 while the reset's own job still "
                                   "sends it. A mapping deleted since still has its id "
                                   "here." + cfg),
            "delete": op("Cancel a kept power-on request", ("200", "BootenvSettings",
                                                           "{mapping, power_on_pending: null, "
                                                           "cancelled}"),
                         "NotFound", write=True, parameters=[p("mid")],
                         description="After checking the board's power: the request is "
                                     "dropped and the mapping no longer blocked. ?token= "
                                     "(needed) the record's token as shown (409 when a newer "
                                     "one came); "
                                     "409 while the reset's own job still sends it (stopping "
                                     "that job sends it too)." + cfg)},
        "/mappings/{mid}/bootenv/apply": {
            "post": {**op("Apply a profile, a text or the default environment", started,
                          "BadRequest", "NotFound", "Conflict", write=True,
                          parameters=[p("mid"), wait_q], description=apply_text),
                     "requestBody": {"required": False, "content": {
                         "application/json": {"schema": o()},
                         "multipart/form-data": {"schema": {"type": "object", "properties": {
                             "file": {"type": "string", "format": "binary"}}}},
                         "text/plain": {"schema": {"type": "string"}}}}}},
        "/mappings/{mid}/bootenv/factory": {
            "post": op("Factory reset (env default -a), optionally a profile on top", started,
                       "BadRequest", "NotFound", "Conflict", write=True,
                       parameters=[p("mid"), wait_q], body={"required": False, "content": {
                           "application/json": {"schema": o()}}},
                       description="The protected variables (ethaddr, serial#, ...) are read "
                                   "before and written back. Body as an apply's; \"force\": "
                                   "env default -f." + adm)},
        "/mappings/{mid}/bootenv/{name}": {
            "get": op("Read one variable (a job)", started, "BadRequest", "NotFound",
                      "Conflict", operator=True,
                      parameters=[p("mid"), p("name"), wait_q, profile_q],
                      description="result.bootenv.value (null: not set). A variable named "
                                  + ", ".join(RESERVED) + ", or one with a / in its name: "
                                  ".../bootenv/vars/{name}. Names are 1-128 letters, digits "
                                  "or _ . : / + @ % , # - not starting with - or # (else 400, "
                                  "no job)." + who),
            "put": op("Set one variable (a job: setenv, read back, saveenv)", started,
                      "BadRequest", "NotFound", "Conflict", write=True,
                      parameters=[p("mid"), p("name"), wait_q, profile_q], body=json_body,
                      description="Body {\"value\", \"save\": true, \"force\": false}. A "
                                  "protected variable needs force (admin)." + who),
            "delete": op("Delete one variable (a job)", started, "NotFound", "Conflict",
                         write=True, parameters=[p("mid"), p("name"), wait_q, profile_q],
                         description=who.strip())},
        "/mappings/{mid}/bootenv/dirty": {
            "delete": op("Clear the mapping's unsaved-changes mark (after a reset)",
                         ("200", "BootenvDirty", "{mapping, dirty: null, cleared}"),
                         "NotFound", write=True, parameters=[p("mid")],
                         description="A job that could not roll its RAM changes back marks "
                                     "the mapping: no job runs saveenv there until the board "
                                     "was reset. Clear it once the board was reset by hand."
                                     + cfg)},
        "/mappings/{mid}/bootenv/vars/{name}/read": {
            "post": op("Read one variable (a job; the pages' call)", started, "BadRequest",
                       "NotFound", "Conflict", write=True,
                       parameters=[p("mid"), p("name"), wait_q, profile_q],
                       body={"required": False, "content": {"application/json": {
                           "schema": o()}}},
                       description="The same as GET .../bootenv/vars/{name}." + who)},
        "/mappings/{mid}/bootenv/vars/{name}": {
            "get": op("Read one variable (also apply, default, dirty, ...)", started, "BadRequest",
                      "NotFound", operator=True,
                      parameters=[p("mid"), p("name"), wait_q, profile_q],
                      description=who.strip()),
            "put": op("Set one variable (also apply, default, dirty, ...)",
                      started, "BadRequest", "NotFound",
                      write=True, parameters=[p("mid"), p("name"), wait_q, profile_q],
                      body=json_body, description=who.strip()),
            "delete": op("Delete one variable (also apply, default, dirty, ...)",
                         started, "BadRequest", "NotFound", write=True,
                         parameters=[p("mid"), p("name"), wait_q, profile_q],
                         description=who.strip())},
    }


def o() -> dict[str, Any]:
    return {"type": "object"}
