"""The change history (ser2netweb/changes.py): its page and the REST API's twins.

  GET  /changes                    the versions (live, default, the configuration backups
                                   newest first: when, who, what changed), and with
                                   ?a=<version>&b=<version> the differences between two
                                   (b: live when left out); ?mapping=<id> / ?can_bus=<id>:
                                   that one alone. Every role: a viewer sees no audit
                                   records, only an admin the settings sections other than
                                   the port pools (changes.section_visible)
  POST /changes/restore            one mapping (operators) or CAN bus (admins) back as a
                                   version has it: a live change (changes.restore)
  POST /changes/keep, /release     keep a version with a note, or stop keeping it (admins:
                                   routes/kept.py)

  GET  /api/v1/config/versions     the versions as JSON (?mapping= / ?can_bus=: those that
                                   changed it)
  GET  /api/v1/config/diff         ?from=<version>&to=<version> (to: live when left out),
                                   ?mapping= / ?can_bus=
  POST /api/v1/config/restore      {"version", "mapping" | "can_bus"}: an operator token a
                                   mapping, an admin token a CAN bus
  PUT / DELETE /api/v1/config/versions/{version}/keep   keep a version (routes/kept.py)

A mapping's bootloader (its board settings and default environment) is part of the
mapping here: its fields under "bootloader." for operators and admins (viewers see nothing
of it), restored with it by an admin (bootenv/versions.py); the REST API's feature
`change-history-bootloader` (1.12.0).

The REST API's feature `change-history`. Linked from Settings, the mapping form and a CAN
bus's page.
"""
from __future__ import annotations

import asyncio
import json
import urllib.parse
from typing import TYPE_CHECKING, Any, Callable, Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ... import changes, clock, live
from ...bootenv import versions as bootversions
from ...config import (
    KEEP_NOTE_MAX, KEPT_MAX, REDACTED, ROLE_RANK, ConfigError, ConfigWriteError,
    valid_mapping_id,
)
from ...i18n import _
from .. import auth, proxy
from ..starlette_compat import Route
from . import kept as kept_routes
from .common import Ctx, acting_user, client_ip, csrf_failed, read_form
from .settings import _Flash

if TYPE_CHECKING:
    from starlette.routing import BaseRoute

    from ...config import User
    from ...state import AppState

PAGE = "/changes"
VERSIONS_PATH = "/config/versions"
DIFF_PATH = "/config/diff"
RESTORE_PATH = "/config/restore"
# the largest body of POST /config/restore: three short fields
RESTORE_BODY_MAX = 4096
_RESTORE_FIELDS = {"version", "mapping", "can_bus"}


def _role(user: Optional[User]) -> str:
    return user.role if user is not None else "viewer"


def section_label(section: str) -> str:
    """A settings section's name for the page (its key in config.json when it has none)."""
    labels = {changes.GENERAL: _("General"), "admin_ui": _("Admin interface"),
              "users": _("User accounts"), "api_tokens": _("REST API tokens"),
              "personal_tokens": _("Access tokens"), "assistant_tokens": _("Assistant tokens"),
              "assistants_kept_off": _("Assistants kept off"),
              "scoped_api_tokens": _("Tokens with a scope"), "pools": _("Port pools"),
              "ldap": "LDAP", "oidc": "OIDC", "cluster": _("LAN cluster"),
              "notifications": _("Notifications"), "syslog": _("Syslog"),
              "updates": _("Updates"),
              "history": _("Traffic history"),
              "fleet": _("Fleet updates"), "defaults": _("Serial defaults"),
              "console_library": _("Commands"), changes.BOOTENV: _("Bootloader profiles")}
    return labels.get(section, section)


def change_label(change: str) -> str:
    return {changes.ADDED: _("added"), changes.REMOVED: _("deleted"),
            changes.CHANGED: _("changed")}.get(change, change)


def via_label(via: str) -> str:
    """How a version was written (its author's "via"), for the page."""
    return {changes.VIA_WEB: _("web UI"), changes.VIA_REST: _("REST API"),
            changes.VIA_CLUSTER: _("another cluster node"),
            changes.VIA_CLI: _("command line"), changes.VIA_SIGNAL: "SIGHUP",
            changes.VIA_SYSTEM: _("ser2netweb itself"),
            changes.VIA_FILE: _("config.json edited outside ser2netweb")}.get(via, via)


def _author_row(author: Optional[dict[str, Any]], role: str) -> Optional[dict[str, Any]]:
    """A version's author as the page shows it to `role` (changes.author_view)."""
    if author is None or ROLE_RANK.get(role, 0) < ROLE_RANK["operator"]:
        return None
    view = changes.author_view(author, role)
    when = author.get("time")
    view["via_label"] = via_label(view["via"])
    view["time_text"] = (clock.utc_text(when) if isinstance(when, (int, float)) and when > 0
                         else "")
    return view


def _shown(value: Any, secret: bool) -> str:
    """A setting's value in a difference: JSON, "—" when that version has none; a secret
    only as set (REDACTED) or not."""
    if value is changes.MISSING or (secret and not value):
        return "—"
    if secret:
        return REDACTED
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _field_rows(fields: list[changes.Field], hide: bool = False) -> list[dict[str, Any]]:
    """The rows of a difference; `hide`: without the values (a viewer's page: the web UI
    shows a mapping's settings to operators, in its form)."""
    return [{"path": f.path, "old": "…" if hide else _shown(f.old, f.secret),
             "new": "…" if hide else _shown(f.new, f.secret), "secret": f.secret}
            for f in fields]


def missing_text(missing: list[dict[str, Any]]) -> str:
    """The secret fields a restore leaves empty (changes.secret_plan), and why."""
    return ", ".join(
        _("{0} (the version uses another endpoint: {1})").format(
            m["field"], ", ".join(m.get("differs") or []))
        if m.get("reason") == "endpoint" else _("{0} (none now)").format(m["field"])
        for m in missing)


def bootloader_lines(plan: Optional[bootversions.Plan], done: bool = False) -> list[str]:
    """What a restore does to a mapping's bootloader (changes.preview / Restored), for the
    page: before it (`done` False) or after it. Its board settings and its default
    environment each come back, or are left with why."""
    if plan is None:
        return []
    out = []
    board_left, default_left = bool(plan.problem), bool(plan.default_problem)
    if plan.status == bootversions.RESTORED and not (board_left or default_left):
        out.append(_("Its bootloader (board settings and default environment) is back as it "
                     "was too; that is saved at once, as every bootloader change.") if done
                   else _("Restored, its bootloader (board settings and default environment) "
                          "comes back as it was too, saved at once."))
    elif plan.status == bootversions.RESTORED and board_left:
        out.append(_("Its default environment is back as it was too, saved at once.") if done
                   else _("Restored, its default environment comes back as it was too, saved "
                          "at once."))
    elif plan.status == bootversions.RESTORED:
        out.append(_("Its board settings are back as they were too, saved at once.") if done
                   else _("Restored, its board settings come back as they were too, saved at "
                          "once."))
    elif plan.status == bootversions.LEFT and plan.reason == bootversions.ADMIN_ONLY:
        out.append(_("Its bootloader was left as it is: only admins restore it.") if done
                   else _("Restored, its bootloader stays as it is: only admins restore it."))
    elif plan.status == bootversions.SAME and (plan.reset_none or plan.secrets_missing):
        out.append(_("Its bootloader is already as the version has it, as far as it can be "
                     "without the version’s secrets."))
    if board_left:
        out.append((_("Its board settings were left as they are: the version’s can’t be used "
                      "here ({0}).") if done else
                    _("Restored, its board settings stay as they are: the version’s can’t be "
                      "used here ({0}).")).format(plan.problem))
    if default_left:
        out.append((_("Its default environment was left as it is: the version’s can’t be used "
                      "now ({0}).") if done else
                    _("Restored, its default environment stays as it is: the version’s can’t "
                      "be used now ({0}).")).format(plan.default_problem))
    if plan.secrets_missing:
        out.append((_("Restored, these bootloader secrets stay empty and must be filled in: "
                      "{0}.") if not done else
                    _("Bootloader secrets are never taken from a version; these are empty now "
                      "and must be filled in: {0}.")).format(", ".join(plan.secrets_missing)))
    if plan.reset_none:
        out.append(_("Its webhook reset is none until its URLs are filled in."))
    if plan.profile_missing:
        out.append(_("Its default environment names the profile “{0}”, which no longer "
                     "exists: it is kept as it is, and a job that uses it says so.").format(
            plan.profile_missing))
    return out


def _item_view(x: changes.ItemDiff, hide: bool,
               preview: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """An item of a difference for the page; `preview`: what restoring it from the version
    on the left would do (changes.preview; None: that version doesn't have it)."""
    return {"id": x.id, "name": x.name, "change": x.change, "label": change_label(x.change),
            "rows": _field_rows(x.fields, hide),
            "in_left": preview is not None,
            "as_new": bool(preview and preview["as_new"]),
            "missing": missing_text(preview["secrets_missing"]) if preview else "",
            "transmit_off": ", ".join(preview["transmit_off"]) if preview else "",
            "bootloader": bootloader_lines(preview.get("bootloader")) if preview else []}


def _summary_lines(summary: Optional[changes.Summary], role: str) -> list[str]:
    """What a version changed, a line per mapping, CAN bus and settings section the role
    sees, and one for those it doesn't."""
    if summary is None:
        return []
    only = set(summary.bootloader_only)
    out = [(_("Mapping “{0}”: its bootloader changed") if i in only
            else _("Mapping “{0}”: {1}")).format(n, change_label(c))
           for i, n, c in summary.mappings_for(role)]
    out += [_("CAN bus “{0}”: {1}").format(n, change_label(c))
            for _i, n, c in summary.can_buses]
    shown = [s for s in summary.settings if changes.section_visible(s, role)]
    out += [_("Settings: {0}").format(section_label(s)) for s in shown]
    if hidden := len(summary.settings) - len(shown):
        out.append(_("Settings sections only admins see: {0}").format(hidden))
    return out


def _version_label(version: str) -> str:
    if version == changes.LIVE:
        return _("Live")
    if version == changes.DEFAULT:
        return _("Default")
    return changes.label(version)


def _item_param(params: Any) -> tuple[Optional[str], Optional[str]]:
    """(kind, id) of the one mapping or CAN bus a request asks about, (None, None) for
    all; an id that is no mapping id at all counts as none."""
    for kind, key in ((changes.MAPPING, "mapping"), (changes.CAN_BUS, "can_bus")):
        value = params.get(key)
        if value:
            return (kind, value) if valid_mapping_id(value) else (kind, "")
    return None, None


def _item_name(state: AppState, kind: str, item_id: str) -> str:
    """The name of a mapping or CAN bus as it is live, else as the default has it (the id
    when neither has it)."""
    if kind == changes.MAPPING:
        m = state.config.get_mapping(item_id) or live.saved_mapping(state, item_id)
        return (m.name or m.id) if m is not None else item_id
    b = state.config.get_can_bus(item_id) or live.saved_can_bus(state, item_id)
    return b.label() if b is not None else item_id


def routes(ctx: Ctx) -> list[BaseRoute]:
    state, require_role = ctx.state, ctx.require_role
    current_user = ctx.current_user
    # what a restore said, for the page its redirect leads to (Post/Redirect/Get, as
    # Settings does), by the browser's CSRF token and the account
    flash = _Flash()

    def _browser(request: Request) -> str:
        return getattr(request.state, "csrf_token", None) or ""

    def _who(request: Request) -> str:
        u = current_user(request)
        return u.username if u is not None else ""

    def _query(params: dict[str, str]) -> str:
        kept = {k: v for k, v in params.items() if v}
        return PAGE + ("?" + urllib.parse.urlencode(kept) if kept else "")

    async def _page(request: Request, params: dict[str, str], ok: Optional[str] = None,
                    error: Optional[str] = None, status_code: int = 200) -> Response:
        me = current_user(request)
        role = _role(me)
        kind, item_id = _item_param(params)
        listed = await changes.versions(state, role)
        kept_count = sum(1 for v in listed if v.kept)
        # (a kept.json that can't be read stops pruning: admins are told)
        kept_problem = (await asyncio.to_thread(state.store.kept_problem)
                        if ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"] else None)
        if kind is not None and item_id:
            listed = [v for v in listed if changes.touches(v, kind, item_id, role)]
        a, b = params.get("a") or "", params.get("b") or changes.LIVE
        diff = None
        hide = ROLE_RANK.get(role, 0) < ROLE_RANK["operator"]
        if a:
            try:
                found = await changes.compare(
                    state, a, b, role, mapping=item_id if kind == changes.MAPPING else None,
                    can_bus=item_id if kind == changes.CAN_BUS else None)
                restorable = a not in (changes.LIVE, changes.DEFAULT) and not hide
                # what a restore from the version on the left would do (as new? which
                # secrets stay empty?), told before it is asked
                left = await changes.load(state, a) if restorable else {}

                def views() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                    # (in a worker thread: hundreds of items' previews and rows)
                    by_id = {kind_: {d.get("id"): d for d in left.get(key) or []
                                     if isinstance(d, dict)}
                             for kind_, key in ((changes.MAPPING, "mappings"),
                                                (changes.CAN_BUS, "can_buses"))}

                    def view(x: changes.ItemDiff) -> dict[str, Any]:
                        mine = by_id[x.kind].get(x.id)
                        return _item_view(x, hide, changes.preview(
                            state, x.kind, mine, left.get(changes.BOOTENV), role)
                            if mine is not None else None)
                    return ([view(x) for x in found.mappings],
                            [view(x) for x in found.can_buses])
                async with state.config_lock:   # (a consistent view of what runs)
                    mapping_views, bus_views = await asyncio.to_thread(views)
                diff = {"a": a, "b": b, "a_label": _version_label(a),
                        "b_label": _version_label(b), "same": found.same,
                        "hidden": found.hidden, "restorable": restorable,
                        "mappings": mapping_views, "can_buses": bus_views,
                        "settings": [{"section": s.section, "title": section_label(s.section),
                                      "label": change_label(s.change),
                                      "rows": _field_rows(s.fields, hide)}
                                     for s in found.settings]}
            except changes.UnknownVersion:
                error = error or _("No such version: it may have been deleted meanwhile.")
            except changes.UnreadableVersion as e:
                error = error or _("This version can’t be read: {0}").format(e)
        rows = [{"id": v.id, "kind": v.kind, "label": _version_label(v.id),
                 "time": v.time_text(), "written_by": v.written_by, "current": v.current,
                 "readable": v.readable, "previous": v.previous,
                 "who": [changes.who_view(r, role) for r in v.who],
                 "author": _author_row(v.author, role),
                 "more": v.more, "lines": _summary_lines(v.changes, role),
                 "summary": v.changes, "pending": v.pending,
                 "kept": kept_routes.row(v.kept, role)} for v in listed]
        # (rendered in a worker thread: a difference of hundreds of items is a big page)
        return await ctx.arender(
            request, "changes.html", status_code=status_code, ok=ok, error=error,
            versions=rows, diff=diff, params=params,
            item={"kind": kind, "id": item_id, "name": _item_name(state, kind, item_id)}
            if kind and item_id else None,
            sees_who=ROLE_RANK.get(role, 0) >= ROLE_RANK["operator"],
            sees_values=not hide,
            sees_detail=ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"],
            may_restore_mapping=ROLE_RANK.get(role, 0) >= ROLE_RANK["operator"],
            may_restore_bus=ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"],
            may_keep=ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"], kept_count=kept_count,
            kept_max=KEPT_MAX, note_max=KEEP_NOTE_MAX, kept_problem=kept_problem,
            choices=[(v.id, _version_label(v.id)) for v in listed
                     if v.kind != changes.BACKUP or v.readable],
            page_url=None if request.method == "GET" else _query(params),
            me=me)

    def _params(source: Any) -> dict[str, str]:
        return {k: str(source.get(k) or "")[:80] for k in ("a", "b", "mapping", "can_bus")}

    async def page(request: Request) -> Response:
        ok = error = None
        if done := flash.take(_browser(request), _who(request)):
            ok, error = done.get("ok"), done.get("error")
        return await _page(request, _params(request.query_params), ok, error)

    async def restore_post(request: Request) -> Response:
        if deny := require_role(request, "operator"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        params = _params(form)
        kind = form.get("kind") or ""
        if kind == changes.CAN_BUS and (deny := require_role(request, "admin")):
            return deny
        if kind not in (changes.MAPPING, changes.CAN_BUS):
            return await _page(request, params, error=_("Nothing to restore."),
                               status_code=400)
        version, item_id = form.get("version") or "", form.get("id") or ""
        try:
            done = await changes.restore(state, version, kind, item_id,
                                         ip=client_ip(request), user=ctx.actor(request),
                                         actor=acting_user(request),
                                         role=_role(current_user(request)))
        except changes.UnknownVersion:
            error = _("No such version: it may have been deleted meanwhile.")
        except changes.UnreadableVersion as e:
            error = _("This version can’t be read: {0}").format(e)
        except changes.NotInVersion:
            error = (_("This version has no such mapping.") if kind == changes.MAPPING
                     else _("This version has no such CAN bus."))
        except ConfigError as e:
            error = _("Not restored: {0}").format(e)
        else:
            flash.put(_browser(request), _who(request), ok=restored_text(done))
            return proxy.redirect(request, _query(params))
        return await _page(request, params, error=error, status_code=400)

    async def kept_post(request: Request, release: bool) -> Response:
        """Keep a version, or stop keeping it (routes/kept.py)."""
        if deny := require_role(request, "admin"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        params = _params(form)
        ok, error = await kept_routes.form_post(state, form, release, ip=client_ip(request),
                                                user=ctx.actor(request))
        if error is None:
            flash.put(_browser(request), _who(request), ok=ok)
            return proxy.redirect(request, _query(params))
        return await _page(request, params, error=error, status_code=400)

    async def keep_post(request: Request) -> Response:
        return await kept_post(request, release=False)

    async def release_post(request: Request) -> Response:
        return await kept_post(request, release=True)

    return [
        Route(PAGE, page, methods=["GET"]),
        Route(PAGE + "/restore", restore_post, methods=["POST"]),
        Route(PAGE + "/keep", keep_post, methods=["POST"]),
        Route(PAGE + "/release", release_post, methods=["POST"]),
    ]


def restored_text(done: changes.Restored) -> str:
    """What the page says after a restore."""
    when = changes.label(done.version)
    boot = done.bootloader
    if not done.changed and boot is not None and boot.status == bootversions.RESTORED:
        return " ".join([_("Mapping “{0}” was already as it was in the version of {1}.").format(
            done.name, when), *bootloader_lines(boot, done=True)])
    if not done.changed:
        text = (_("Mapping “{0}” is already as it was in the version of {1}: nothing changed.")
                if done.kind == changes.MAPPING else
                _("CAN bus “{0}” is already as it was in the version of {1}: nothing changed."))
        return " ".join([text.format(done.name, when), *bootloader_lines(boot, done=True)])
    if done.kind == changes.MAPPING:
        text = (_("Mapping “{0}” is back as it was in the version of {1}, as a new mapping.")
                if done.as_new else _("Mapping “{0}” is back as it was in the version of {1}."))
    else:
        text = (_("CAN bus “{0}” is back as it was in the version of {1}, as a new bus.")
                if done.as_new else _("CAN bus “{0}” is back as it was in the version of {1}."))
    parts = [text.format(done.name, when),
             _("This is a live change: Save as default keeps it after ser2netweb restarts.")]
    if done.secrets_missing:
        parts.append(_("Secrets are never taken from a version; these are empty now and must "
                       "be filled in: {0}.").format(missing_text(done.secrets_missing)))
    if done.transmit_off:
        parts.append(_("It sends nothing by itself: these come back off until someone starts "
                       "them on its page: {0}.").format(", ".join(done.transmit_off)))
    if done.databases_left:
        parts.append(_("Database files it attached are no longer stored, attach them again: "
                       "{0}.").format(", ".join(done.databases_left)))
    parts += bootloader_lines(boot, done=True)
    if done.failed:
        parts.append(_("Not running: {0}").format("; ".join(done.failed)))
    return " ".join(parts)


# ---------------------------------------------------------------- the REST API
def _token_role(request: Request, state: AppState) -> str:
    """The calling token's role (a named token's, else api_token_role)."""
    token = getattr(request.state, "api_token", None)
    return token.role if token is not None else state.config.api_token_role


def _caller(request: Request) -> str:
    token = getattr(request.state, "api_token", None)
    return token.audit_label if token is not None else "api-token"


def _error(status: int, code: str, detail: str = "") -> JSONResponse:
    return JSONResponse({"error": code, **({"detail": detail} if detail else {})},
                        status_code=status)


def api_routes(state: AppState) -> list[Route]:
    """GET /config/versions, GET /config/diff, POST /config/restore (they read `state`
    only when called)."""
    from ..api import API_PREFIX

    def item(request: Request) -> tuple[Optional[str], Optional[str], Optional[Response]]:
        kind, item_id = _item_param(request.query_params)
        if kind is not None and not item_id:
            return None, None, _error(400, "invalid_request", "mapping / can_bus: an id")
        return kind, item_id, None

    async def get_versions(request: Request) -> Response:
        role = _token_role(request, state)
        kind, item_id, bad = item(request)
        if bad is not None:
            return bad
        listed = await changes.versions(state, role)
        if kind is not None and item_id:
            listed = [v for v in listed if changes.touches(v, kind, item_id, role)]
        # (kept.json can't be read: no `kept` is shown, nothing is pruned)
        unreadable = await asyncio.to_thread(state.store.kept_problem) is not None
        return JSONResponse({"versions": [v.to_json(role) for v in listed],
                             "kept_unreadable": unreadable})

    async def get_diff(request: Request) -> Response:
        role = _token_role(request, state)
        kind, item_id, bad = item(request)
        if bad is not None:
            return bad
        old = request.query_params.get("from") or ""
        new = request.query_params.get("to") or changes.LIVE
        if not old:
            return _error(400, "invalid_request", "from: a version's id (GET /config/versions)")
        try:
            found = await changes.compare(
                state, old, new, role, mapping=item_id if kind == changes.MAPPING else None,
                can_bus=item_id if kind == changes.CAN_BUS else None)
        except changes.UnknownVersion as e:
            return _error(404, "not_found", f"no version {e}")
        except changes.UnreadableVersion as e:
            return _error(409, "unreadable", f"the version can't be read: {e}")
        return JSONResponse({"from": old, "to": new, **found.to_json()})

    async def post_restore(request: Request) -> Response:
        from .updates import _json_object
        body, bad = await _json_object(request, required=True)
        if bad is not None or body is None:
            return bad or _error(400, "invalid_json")
        version, mapping, bus = body.get("version"), body.get("mapping"), body.get("can_bus")
        unknown = sorted(set(body) - _RESTORE_FIELDS)
        if unknown or not isinstance(version, str) or not version \
                or (mapping is None) == (bus is None) \
                or not isinstance(mapping if mapping is not None else bus, str):
            return _error(400, "invalid_request", (
                f"unknown field(s): {', '.join(unknown)}" if unknown else
                "version: a backup's id (GET /config/versions); and mapping or can_bus: "
                "an id (one of them)"))
        kind = changes.MAPPING if mapping is not None else changes.CAN_BUS
        item_id = str(mapping if mapping is not None else bus)
        role = _token_role(request, state)
        if kind == changes.CAN_BUS and ROLE_RANK.get(role, 0) < ROLE_RANK["admin"]:
            return _error(403, "forbidden", "restoring a CAN bus needs an admin token")
        try:
            done = await changes.restore(state, version, kind, item_id, ip=client_ip(request),
                                         user=_caller(request), api=True,
                                         actor=acting_user(request), role=role)
        except changes.UnknownVersion:
            return _error(404, "not_found", f"no version {version}")
        except changes.NotInVersion:
            return _error(404, "not_found", f"the version has no {kind} {item_id}")
        except changes.UnreadableVersion as e:
            return _error(409, "unreadable", f"the version can't be read: {e}")
        except ConfigWriteError as e:
            return _error(500, "save_failed", str(e))
        except ConfigError as e:
            return _error(400, "validation", str(e))
        change = (live.mapping_change(state, item_id) if kind == changes.MAPPING
                  else live.can_bus_change(state, item_id))
        out = {**done.to_json(), "saved": False, "live_change": change}
        if done.failed:
            out["warnings"] = done.failed
        return JSONResponse(out)

    return [
        Route(API_PREFIX + VERSIONS_PATH, get_versions, methods=["GET"]),
        Route(API_PREFIX + DIFF_PATH, get_diff, methods=["GET"]),
        Route(API_PREFIX + RESTORE_PATH, post_restore, methods=["POST"],
              max_body_size=RESTORE_BODY_MAX),
        *kept_routes.api_routes(state),   # (PUT / DELETE .../versions/{version}/keep)
    ]


def openapi_schemas() -> dict[str, Any]:
    change = {"type": "string", "enum": [changes.ADDED, changes.REMOVED, changes.CHANGED],
              "description": "added: only the newer version has it; removed: only the "
                             "older one; changed"}
    named_props: dict[str, Any] = {"id": {"type": "string"}, "name": {"type": "string"},
                                   "change": change}
    named = {"type": "object", "properties": named_props}
    mapping_named = {"type": "object", "properties": {
        **named_props,
        "only_bootloader": {"type": "boolean",
                            "description": "present (true) when the mapping's only change is "
                                           "its bootloader (feature "
                                           "`change-history-bootloader`): operator and admin "
                                           "tokens; a viewer token does not get such an "
                                           "entry"}}}
    field = {"type": "object", "required": ["path"], "properties": {
        "path": {"type": "string",
                 "description": "the setting: \"serial.baudrate\", \"users[alice].role\", "
                                "\"modbus_poll.points[2].fn\" (a list of objects by their "
                                "id, username or name when each has a distinct one, else "
                                "by position). A mapping's bootloader (feature "
                                "`change-history-bootloader`; operator and admin tokens) "
                                "is under \"bootloader.\": \"bootloader.type\", "
                                "\"bootloader.options.<option>\" (e.g. "
                                "\"bootloader.options.reset.method\"), "
                                "\"bootloader.custom.<template>\", "
                                "\"bootloader.credentials\" (its secrets, one masked "
                                "value), \"bootloader.default.profile\", "
                                "\"bootloader.default.mode\", \"bootloader.default.ram_addr\", "
                                "\"bootloader.default.values.<name>\", "
                                "\"bootloader.default.expect.<name>\""},
        "from": {"description": "its value in `from` (left out: that version has no such "
                                "setting); a secret: \"********\" when set, \"\" when not"},
        "to": {"description": "its value in `to`, the same way"},
        "secret": {"type": "boolean",
                   "description": "a password, secret, key, token or hash: never shown"}}}
    item = {"type": "object", "properties": {
        "id": {"type": "string"}, "name": {"type": "string"}, "change": change,
        "fields": {"type": "array", "items": field,
                   "description": "the settings that differ; of an item only one version "
                                  "has, those in which it differs from a new one's (a "
                                  "mapping's bootloader: from none)"}}}
    return {
        "ConfigVersion": {"type": "object", "properties": {
            "id": {"type": "string",
                   "description": "\"live\" (what runs now), \"default\" (what config.json "
                                  "holds) or a configuration backup's file name "
                                  "(config-<UTC time>.json)"},
            "kind": {"type": "string", "enum": [changes.LIVE, changes.DEFAULT,
                                                changes.BACKUP]},
            "time": {"type": "string", "nullable": True,
                     "description": "a backup's: when it was saved (UTC, RFC 3339); live: now"},
            "written_by": {"type": "string", "nullable": True,
                           "description": "the release that wrote the backup (null: 2.8.1 "
                                          "or older)"},
            "current": {"type": "boolean", "description": "the backup config.json holds now"},
            "readable": {"type": "boolean"},
            "pending": {"type": "boolean",
                        "description": "what changed is not worked out yet (`changes` "
                                       "null): a later listing has it"},
            "previous": {"type": "string", "nullable": True,
                         "description": "the id of the version before it"},
            "changes": {"type": "object", "nullable": True,
                        "description": "what changed from `previous` to it (null: no "
                                       "previous, or one of them can't be read); live: its "
                                       "live changes",
                        "properties": {
                            "mappings": {"type": "array", "items": mapping_named},
                            "can_buses": {"type": "array", "items": named},
                            "settings": {"type": "array", "items": {"type": "string"},
                                         "description": "the settings sections (\"general\": "
                                                        "the top-level values); an admin "
                                                        "token's, the others' only "
                                                        "\"pools\""},
                            "settings_hidden": {"type": "integer"}}},
            "author": {"type": "object", "nullable": True,
                       "description": "operator and admin tokens: who wrote the version, "
                                      "noted when it was written (null: a backup from "
                                      "before 3.6.0, see `who`); ip and what for an admin "
                                      "token",
                       "properties": {
                           "user": {"type": "string",
                                    "description": "the account, the token's audit name, "
                                                   "or a cluster node's user"},
                           "via": {"type": "string",
                                   "enum": [changes.VIA_WEB, changes.VIA_REST,
                                            changes.VIA_CLUSTER, changes.VIA_CLI,
                                            changes.VIA_SIGNAL, changes.VIA_SYSTEM,
                                            changes.VIA_FILE],
                                   "description": "web: the web UI; rest: a REST API token; "
                                                  "cluster: another cluster node; cli: the "
                                                  "command line; signal: a reload by SIGHUP; "
                                                  "system: ser2netweb itself (the start, a "
                                                  "timed job); file: config.json edited "
                                                  "outside ser2netweb, kept before a save "
                                                  "replaced it"},
                           "time": {"type": "string", "nullable": True},
                           "ip": {"type": "string"},
                           "what": {"type": "string",
                                    "description": "the request (method and path)"}}},
            "who": {"type": "array", "description": "operator and admin tokens, for a "
                                                    "version without its author: the audit "
                                                    "records written within seconds of it "
                                                    "(live: those of its live changes), "
                                                    "newest first, at most 5; detail and ip "
                                                    "for an admin token",
                    "items": {"type": "object", "properties": {
                        "time": {"type": "string"}, "user": {"type": "string"},
                        "action": {"type": "string"}, "detail": {"type": "string"},
                        "ip": {"type": "string"}}}},
            "who_more": {"type": "integer"},
            "kept": kept_routes.mark_schema()}},
        "ConfigVersions": {"type": "object", "properties": {
            "versions": {"type": "array", "items": {"$ref": "#/components/schemas/"
                                                            "ConfigVersion"}},
            "kept_unreadable": {"type": "boolean",
                                "description": "backups/kept.json can't be read: no version "
                                               "shows `kept`, and no backup is pruned or "
                                               "deleted (the backups grow) until it is fixed "
                                               "or removed (`config-keep`)"}}},
        "ConfigDiff": {"type": "object", "properties": {
            "from": {"type": "string"}, "to": {"type": "string"},
            "same": {"type": "boolean"},
            "mappings": {"type": "array", "items": item},
            "can_buses": {"type": "array", "items": item},
            "settings": {"type": "array", "items": {"type": "object", "properties": {
                "section": {"type": "string"}, "change": change,
                "fields": {"type": "array", "items": field}}},
                "description": "an admin token's; the others' only \"pools\""},
            "settings_hidden": {"type": "integer",
                                "description": "settings sections that differ too, which "
                                               "the token's role does not see"}}},
        "ConfigRestored": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": [changes.MAPPING, changes.CAN_BUS]},
            "id": {"type": "string"}, "name": {"type": "string"},
            "version": {"type": "string"},
            "as_new": {"type": "boolean",
                       "description": "neither live nor the default had it: it came back "
                                      "as a new one"},
            "changed": {"type": "boolean",
                        "description": "false: it was as the version has it already"},
            "secrets_missing": {
                "type": "array",
                "description": "the secret fields (passwords, keys) the version has set that "
                               "are empty now and must be filled in. Secrets are never taken "
                               "from a version: the current item's (live, else the default's) "
                               "is kept when the version uses the same endpoint (the MQTT "
                               "broker's host, port, user and TLS; the client key; the TLS "
                               "key file)",
                "items": {"type": "object", "properties": {
                    "field": {"type": "string", "description": "e.g. mqtt.password"},
                    "reason": {"type": "string", "enum": ["none", "endpoint"],
                               "description": "none: there is no current one (the item is "
                                              "new, or has none); endpoint: the version "
                                              "uses another endpoint"},
                    "differs": {"type": "array", "items": {"type": "string"},
                                "description": "endpoint: the settings that differ"}}}},
            "databases_left": {"type": "array", "items": {"type": "string"},
                               "description": "a CAN bus's database files that are no "
                                              "longer stored (left out)"},
            "transmit_off": {"type": "array", "items": {"type": "string"},
                             "description": "a restored CAN bus never sends by itself what "
                                            "it does not send now: what the version has on "
                                            "and the bus does not send now (exactly so) "
                                            "comes back off until someone starts it "
                                            "(bus.listen_only, bus.loopback, "
                                            "tx.periodic[<id>] (0x<identifier>), "
                                            "signals.autostart, tx.enabled)"},
            "bootloader": {"type": "string",
                           "enum": [bootversions.RESTORED, bootversions.SAME,
                                    bootversions.LEFT, bootversions.NONE],
                           "description": "a mapping's (feature `change-history-bootloader`): "
                                          "what happened to its bootloader, its board "
                                          "settings and default environment. restored: put "
                                          "back as the version has them (an admin token; "
                                          "written to config.json at once, not a live "
                                          "change; `changed` is the mapping's settings "
                                          "alone); same: already so; left: not touched "
                                          "(bootloader_left_reason); none: neither the "
                                          "version nor the mapping now has a bootloader. "
                                          "An operator token gets same or left: invalid "
                                          "when an admin's restore would change nothing"},
            "bootloader_left_reason": {
                "type": "string", "enum": [bootversions.ADMIN_ONLY, bootversions.INVALID],
                "description": "with bootloader left: admin_only (an operator token's "
                               "restore leaves the bootloader as it is when an admin's would "
                               "change it: only admins change it), invalid (what the version "
                               "has can't be used now: bootloader_problem, "
                               "bootloader_default_problem)"},
            "bootloader_problem": {"type": "string",
                                   "description": "the version's board settings were left "
                                                  "(the current ones stay): why they can't "
                                                  "be used here"},
            "bootloader_default_problem": {
                "type": "string",
                "description": "the version's default environment was left (the current one "
                               "stays): why it can't be used now, checked as its PUT checks "
                               "it (its values, its profile's type against the board the "
                               "mapping has after the restore). The board settings and the "
                               "default environment come back each on its own"},
            "bootloader_secrets_missing": {
                "type": "array", "items": {"type": "string"},
                "description": "the bootloader's secrets the version has set that are empty "
                               "now (credentials.stop_string, credentials.login_password, "
                               "credentials.webhook_url, ...): they are never taken from a "
                               "version, the current ones stay; told when its board settings "
                               "come back or are so already; left out when none"},
            "bootloader_reset_none": {"type": "boolean",
                                      "description": "present (true) when the version's "
                                                     "webhook reset came back as none: its "
                                                     "URLs are not set now"},
            "bootloader_profile_missing": {"type": "string",
                                           "description": "the profile the restored default "
                                                          "environment names, which no longer "
                                                          "exists (the default comes back as "
                                                          "it is; a job that uses it says "
                                                          "so)"},
            "saved": {"type": "boolean", "description": "false: a live change"},
            "live_change": {"type": "string", "nullable": True},
            "warnings": {"type": "array", "items": {"type": "string"},
                         "description": "why it does not run"}}},
        **kept_routes.openapi_schemas(),
    }


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    """The paths, with api.openapi_spec's op()."""
    item = [{"name": "mapping", "in": "query", "required": False,
             "schema": {"type": "string"}, "description": "that mapping alone"},
            {"name": "can_bus", "in": "query", "required": False,
             "schema": {"type": "string"}, "description": "that CAN bus alone"}]
    return {
        VERSIONS_PATH: {"get": op(
            "The configuration's versions (change history)",
            ("200", "ConfigVersions", "live, default, then the backups newest first"),
            "BadRequest", parameters=item,
            description="Every change saved to config.json keeps it as a configuration "
                        "backup (the newest 50; older ones go with log_max_age_days, never "
                        "the newest 5): each is a version, with what changed from the one "
                        "before it and who wrote it (`author`, noted then; for a backup from "
                        "before 3.6.0 the audit records written within seconds of it: "
                        "operator and admin tokens). With `mapping` or "
                        "`can_bus`: the versions that changed it (and live, default, the "
                        "oldest); a mapping's bootloader is part of it (feature "
                        "`change-history-bootloader`): a version that changed only its board "
                        "settings or default environment counts, for operator and admin "
                        "tokens (`only_bootloader`), not for a viewer token.")},
        DIFF_PATH: {"get": op(
            "The differences between two versions",
            ("200", "ConfigDiff", "per mapping, CAN bus and settings section"),
            "BadRequest", "NotFound", "Conflict",
            parameters=[{"name": "from", "in": "query", "required": True,
                         "schema": {"type": "string"}, "description": "a version's id"},
                        {"name": "to", "in": "query", "required": False,
                         "schema": {"type": "string", "default": changes.LIVE},
                         "description": "a version's id"}, *item],
            description="Secrets are never shown. A viewer or operator token gets the "
                        "mappings, the CAN buses and the port pools (their values as a GET of "
                        "them gives a viewer token, also those of items deleted since and of "
                        "earlier versions); the other settings "
                        "sections (accounts, tokens, sign-in, the cluster, notifications, "
                        "updates) only an admin token (settings_hidden: how many differ). "
                        "A mapping's bootloader (its board settings and default "
                        "environment, feature `change-history-bootloader`) is part of the "
                        "mapping (paths \"bootloader.*\") for operator and admin tokens; a "
                        "viewer token gets nothing of it, nor a mapping whose only change it "
                        "is; the settings section \"bootenv\" holds the profiles and the "
                        "reset queue (admin tokens). A version written before 3.8.0 is read "
                        "with the board settings its upgrade made. "
                        "404 for an unknown version, 409 `unreadable` for a backup this "
                        "version can't read.")},
        RESTORE_PATH: {"post": op(
            "Restore one mapping or CAN bus from a version",
            ("200", "ConfigRestored", "restored (live)"),
            "BadRequest", "NotFound", "Conflict", "TooLarge", "SaveFailed", write=True,
            body={"required": True, "content": {"application/json": {"schema": {
                "type": "object", "required": ["version"], "properties": {
                    "version": {"type": "string",
                                "description": "a configuration backup's id"},
                    "mapping": {"type": "string", "description": "a mapping's id"},
                    "can_bus": {"type": "string",
                                "description": "a CAN bus's id (instead of mapping)"}}}}}},
            description="An edit like any other: live (`saved`: false; POST "
                        ".../save-default keeps it after a restart), checked as an edit is "
                        "(400 validation), applied at once and audited (mapping_restore, "
                        "can_bus_restore with api_ in front). A mapping or bus deleted "
                        "since comes back as new. Secrets, accounts and tokens are never "
                        "restored this way: the item keeps its current secrets, and "
                        "`secrets_missing` names those that are empty and must be filled "
                        "in (all of the version's for one restored as new). A "
                        "mapping takes an operator token, a CAN bus an admin token (403). "
                        "An admin token's restore of a mapping also puts its bootloader "
                        "back (board settings and default environment, feature "
                        "`change-history-bootloader`): written to config.json at once in the "
                        "same change (500 save_failed: nothing changed), audited with it, "
                        "never with the version's secrets (bootloader_secrets_missing); an "
                        "operator token's leaves it (bootloader: left, "
                        "bootloader_left_reason: admin_only) when an admin's would change "
                        "it, else it answers what an admin's would (same; left, invalid). "
                        "404 for an unknown version or an id the version doesn't have.")},
        **kept_routes.openapi_paths(op),
    }
