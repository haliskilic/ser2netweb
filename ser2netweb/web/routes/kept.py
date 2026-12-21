"""Keep a version of the configuration (ser2netweb/kept.py): what the change history's page
(routes/changes.py) and the REST API do with it.

  POST /changes/keep                  {version, note, edit}: keep a configuration backup
                                      with a note (admins); a kept one gets the new note
                                      (edit: its Edit note…)
  POST /changes/release               {version}: stop keeping it (admins)

  PUT    /api/v1/config/versions/{version}/keep   {"note"} (optional): an admin token
  DELETE /api/v1/config/versions/{version}/keep   an admin token

The REST API's feature `config-keep`. GET /api/v1/config/versions shows the mark (`kept`)
to every token, who kept it and when to operator and admin tokens (kept.view).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ... import clock, kept
from ...config import (
    KEEP_NOTE_MAX, KEPT_MAX, ROLE_RANK, ConfigError, KeepNotNow, KeptLimit, KeptUnreadable,
    NoSuchBackup, NotKept, backup_time, epoch_or_none,
)
from ...i18n import _
from ..starlette_compat import Route

if TYPE_CHECKING:
    from starlette.datastructures import ImmutableMultiDict

    from ...state import AppState

KEEP_PATH = "/config/versions/{version}/keep"
# the largest body of PUT .../keep: a note of KEEP_NOTE_MAX characters, escaped
KEEP_BODY_MAX = 4096


def row(entry: Optional[dict[str, Any]], role: str) -> Optional[dict[str, Any]]:
    """A version's mark as the page shows it to `role` (kept.view, and when as text)."""
    shown = kept.view(entry, role)
    if shown is None or entry is None:
        return None
    when = epoch_or_none(entry.get("time"))
    if "by" in shown:
        shown["time_text"] = clock.utc_text(when) if when is not None else ""
    return shown


async def form_post(state: AppState, form: ImmutableMultiDict[str, str], release: bool, *,
                    ip: str, user: str) -> tuple[Optional[str], Optional[str]]:
    """What a POST /changes/keep or /changes/release asks (form: version, note): done, and
    what the page says - (ok, None) or (None, error)."""
    name = str(form.get("version") or "")
    when = backup_time(name) if name.startswith("config-") else name
    try:
        if release:
            if await kept.release(state, name, ip=ip, user=user):
                return _("The version of {0} UTC is no longer kept: it goes as any other "
                         "version does (by the limit of 50, by Retention).").format(when), None
            return _("The version of {0} UTC was not kept: nothing changed.").format(when), None
        entry, changed = await kept.keep(state, name, str(form.get("note") or ""),
                                         ip=ip, user=user, edit=bool(form.get("edit")))
    except NoSuchBackup:
        return None, _("No such version: it may have been deleted meanwhile.")
    except (KeptUnreadable, NotKept) as e:
        return None, str(e)
    except ConfigError as e:   # (the note, KEPT_MAX)
        return None, _("Not kept: {0}").format(e)
    except OSError as e:
        return None, _("Could not change the kept versions: {0}").format(e)
    if not changed:
        return _("The version of {0} UTC is kept already.").format(when), None
    if form.get("edit"):
        return _("The note of the kept version of {0} UTC is saved.").format(when), None
    return _("The version of {0} UTC is kept: neither the limit of 50 versions nor Retention "
             "deletes it until it is no longer kept.").format(when), None


# ---------------------------------------------------------------- the REST API
def _error(status: int, code: str, detail: str = "") -> JSONResponse:
    return JSONResponse({"error": code, **({"detail": detail} if detail else {})},
                        status_code=status)


def api_routes(state: AppState) -> list[Route]:
    """PUT and DELETE /config/versions/{version}/keep (they read `state` only when
    called)."""
    from ..api import API_PREFIX, _caller, _token_role
    from .common import client_ip

    async def answer(request: Request, name: str, entry: Optional[dict[str, Any]],
                     changed: bool) -> Response:
        return JSONResponse({"version": name,
                             "kept": kept.view(entry, _token_role(request, state)),
                             "changed": changed, "kept_count": await kept.count(state),
                             "kept_max": KEPT_MAX})

    async def put_keep(request: Request) -> Response:
        from .updates import _json_object
        if ROLE_RANK.get(_token_role(request, state), 0) < ROLE_RANK["admin"]:
            return _error(403, "forbidden", "keeping a version needs an admin token")
        body, bad = await _json_object(request, required=False)
        if bad is not None or body is None:
            return bad or _error(400, "invalid_json")
        unknown = sorted(set(body) - {"note"})
        note = body.get("note", "")
        if unknown or not isinstance(note, str):
            return _error(400, "invalid_request",
                          f"unknown field(s): {', '.join(unknown)}" if unknown else
                          f"note: text of at most {KEEP_NOTE_MAX} characters")
        name = request.path_params["version"]
        try:
            entry, changed = await kept.keep(state, name, note, ip=client_ip(request),
                                             user=_caller(request), api=True)
        except NoSuchBackup:
            return _error(404, "not_found", f"no configuration backup {name}")
        except KeptLimit as e:
            return _error(409, "kept_limit", str(e))
        except KeptUnreadable as e:
            return _error(409, "kept_unreadable", str(e))
        except KeepNotNow as e:   # (a version before 3.8.0: its upgrade's save can't be read)
            return _error(409, "unreadable", str(e))
        except ConfigError as e:
            return _error(400, "validation", str(e))
        except OSError as e:
            return _error(500, "save_failed", str(e))
        return await answer(request, name, entry, changed)

    async def delete_keep(request: Request) -> Response:
        if ROLE_RANK.get(_token_role(request, state), 0) < ROLE_RANK["admin"]:
            return _error(403, "forbidden", "releasing a kept version needs an admin token")
        name = request.path_params["version"]
        try:
            changed = await kept.release(state, name, ip=client_ip(request),
                                         user=_caller(request), api=True)
        except NoSuchBackup:
            return _error(404, "not_found", f"no configuration backup {name}")
        except KeptUnreadable as e:
            return _error(409, "kept_unreadable", str(e))
        except OSError as e:
            return _error(500, "save_failed", str(e))
        return await answer(request, name, None, changed)

    return [Route(API_PREFIX + KEEP_PATH, put_keep, methods=["PUT"],
                  max_body_size=KEEP_BODY_MAX),
            Route(API_PREFIX + KEEP_PATH, delete_keep, methods=["DELETE"])]


def mark_schema() -> dict[str, Any]:
    """A version's `kept` in GET /config/versions and in the answers here."""
    return {"type": "object", "nullable": True,
            "description": "a configuration backup an admin keeps: never deleted by the "
                           "limit of 50 versions or by age (log_max_age_days), nor from "
                           "Settings until it is released (null: not kept); every token sees "
                           "the note, operator and admin tokens also who kept it and when",
            "properties": {
                "note": {"type": "string", "description": f"at most {KEEP_NOTE_MAX} "
                                                          "characters, one line; may be empty"},
                "by": {"type": "string",
                       "description": "who kept it: an account, a REST API token's audit "
                                      "name (\"\" once that account was removed from the "
                                      "backups)"},
                "time": {"type": "string", "nullable": True,
                         "description": "when (UTC, RFC 3339)"}}}


def openapi_schemas() -> dict[str, Any]:
    return {"ConfigKept": {"type": "object", "properties": {
        "version": {"type": "string", "description": "the configuration backup's id"},
        "kept": mark_schema(),
        "changed": {"type": "boolean",
                    "description": "false: it was kept with that note already (PUT), or "
                                   "was not kept (DELETE)"},
        "kept_count": {"type": "integer", "description": "how many versions are kept now"},
        "kept_max": {"type": "integer", "description": f"at most {KEPT_MAX}"}}}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    """The paths, with api.openapi_spec's op()."""
    version = [{"name": "version", "in": "path", "required": True,
                "schema": {"type": "string"},
                "description": "a configuration backup's id (GET /config/versions)"}]
    return {KEEP_PATH: {
        "put": op(
            "Keep a version of the configuration",
            ("200", "ConfigKept", "kept (or kept already with that note)"),
            "BadRequest", "NotFound", "Conflict", "TooLarge", "SaveFailed", write=True,
            parameters=version,
            body={"required": False, "content": {"application/json": {"schema": {
                "type": "object", "properties": {
                    "note": {"type": "string",
                             "description": f"why it is kept: plain text on one line, at "
                                            f"most {KEEP_NOTE_MAX} characters (left out: "
                                            "none)"}}}}}},
            description="A kept configuration backup is never deleted by the limit of 50 "
                        "versions or by log_max_age_days, and doesn't count toward them; "
                        "Settings refuses to delete it until it is released. At most "
                        f"{KEPT_MAX} (409 `kept_limit`). A kept one gets the new note. 409 "
                        "`kept_unreadable` while backups/kept.json can't be read (nothing is "
                        "pruned then either): fix or remove it; 409 `unreadable` for a version "
                        "written before 3.8.0 while what its upgrade said can't be read now "
                        "(try again). An "
                        "admin token only (403); audited as api_config_version_keep. 404 for "
                        "an id that is no configuration backup (live and default are none). "
                        "A release before 3.9.0 ignores the mark."),
        "delete": op(
            "Stop keeping a version of the configuration",
            ("200", "ConfigKept", "not kept (any more)"),
            "NotFound", "Conflict", "SaveFailed", write=True, parameters=version,
            description="It goes again as any other version does: by the limit of 50 "
                        "versions, by log_max_age_days. An admin token only (403); audited as "
                        "api_config_version_release when it was kept. 409 `kept_unreadable` "
                        "while backups/kept.json can't be read."),
    }}
