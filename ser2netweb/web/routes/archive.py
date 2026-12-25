"""The archive destinations of the traffic history in the web layer (#197,
ser2netweb/history/archive/): Settings -> Traffic history -> Archive destinations (the page
/settings/archive and its forms), the calls the page's script makes (/api/history/archive,
the session and X-CSRF-Token), and the same calls in the REST API (/api/v1/history/archive).

Admins only. A destination sends the history off this host and holds credentials, so
everything that changes or uses one (add, change, delete, confirm an SFTP host key, the
backup passphrase, Test connection, Upload now, acknowledging the records dropped before
they were sent) is an admin's web session's only: in the
REST API those calls answer 403 to every token, an admin's own access token too (as the
history's sizes and deletions). Reading the destinations and their status (secrets
REDACTED) and the preview of a file name: an admin's session, or an admin token (the REST
API token with the admin role, an admin's own access token), never a scoped token. Every
change is audited (archive_add, archive_change, archive_delete, archive_host_key,
archive_passphrase, archive_upload, archive_missed_ack). A destination's secrets (password, private key and its
passphrase, S3 secret key) are never in a page or an answer: REDACTED where set, and an
edit that leaves them blank (or sends REDACTED back) keeps the stored ones; the backup
passphrase is never stored at all (only the key it gives)."""
from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable, Optional

from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute, Route

from ...config import (ARCHIVE_CAN_FORMATS, ARCHIVE_FORMATS, ARCHIVE_PROTOCOLS,
                       ARCHIVE_SCHEDULES, ARCHIVE_SECRETS, ROLE_RANK, ConfigError,
                       history_key_kind)
from ...history import export as hx
from ...history.archive import crypto, template
from ...history.archive.manager import destination_from, view
from ...history.archive.protocols import (FOLDER_GONE, FOLDER_READ_ONLY, NO_COMMON_HOST_KEY,
                                          NO_HOST_KEY_TYPE, PROTOCOLS, RSA_PIN_REFUSED,
                                          TYPE_GONE, default_port, describe, fingerprint,
                                          unavailable)
from ...i18n import _, ngettext
from .. import auth, proxy
from .common import Ctx, csrf_failed, current_user, read_form
from .history import Who, _error, format_title, quick_line, who_of_session, who_of_token

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...state import AppState

API_BASE = "/api/v1/history/archive"
UI_BASE = "/api/history/archive"
PAGE = "/settings/archive"
FLASH_TTL_S = 300.0
TESTS_PER_MINUTE = 6       # Test connection, per user


def protocols_view() -> list[dict[str, Any]]:
    """Each kind of destination: name, title, default port, and when its package is
    missing, why and what installs it."""
    out = []
    for name in ARCHIVE_PROTOCOLS:
        p = PROTOCOLS[name]
        problem = unavailable(name)
        out.append({"name": name, "title": p.title, "port": p.port,
                    "available": problem is None,
                    "problem": str(problem) if problem is not None else "",
                    "hint": problem.hint if problem is not None else "",
                    "dist": p.dist})
    return out


def _with(template: str, group: str, what: str = r"[^\s()]+") -> str:
    """A reason's pattern, its {0} (a key type, a fingerprint, a folder) as the named
    group."""
    return re.escape(template).replace(r"\{0\}", f"(?P<{group}>{what})")


# the reasons a page shows in its language (#294; the longer one first: the other begins it)
_SHOWN = re.compile("|".join([re.escape(NO_HOST_KEY_TYPE), re.escape(NO_COMMON_HOST_KEY),
                              _with(RSA_PIN_REFUSED, "fp"), _with(TYPE_GONE, "alg"),
                              _with(FOLDER_GONE, "gone", ".+?"),
                              _with(FOLDER_READ_ONLY, "ro", ".+?")]))


def shown_reason(text: Any) -> Any:
    """A destination's error (its status, a Test connection's detail) as the pages show it:
    the reasons that have a text in the page's language put in it, the rest (and what is no
    text: None) as it is. The status, the REST API, the logs and the notifications keep
    protocols.reason()'s English."""
    def one(m: re.Match[str]) -> str:
        if m.group("fp") is not None:
            return _("the server offers the confirmed RSA key only with SHA-1 signatures, which "
                     "are refused, and shows another host key ({0}): confirm it only if that "
                     "server was given this key; compare the fingerprint with the server's "
                     "own").format(m.group("fp"))
        if m.group("alg") is not None:
            return _("the server no longer shows a host key of the confirmed type ({0})").format(
                m.group("alg"))
        if m.group("gone") is not None:
            return _("the folder {0} that holds the archive is gone: is its disk or share "
                     "mounted? (to begin a new one there, make the folder again)").format(
                         m.group("gone"))
        if m.group("ro") is not None:
            return _("{0} is read-only for ser2netweb: its disk or share is mounted read-only, "
                     "or the systemd service may not write there (ReadWritePaths=)").format(
                         m.group("ro"))
        if m.group(0) == NO_HOST_KEY_TYPE:
            return _("no host key type in common with the server: an old server that signs "
                     "only with ssh-rsa (SHA-1) needs an update or an Ed25519 or ECDSA host key")
        return _("no host key type in common with the server")
    return _SHOWN.sub(one, text) if isinstance(text, str) else text


def formats_view() -> dict[str, list[dict[str, str]]]:
    """The formats a destination may take, titled in the page's language (English in the
    REST API's answers)."""
    return {"mapping": [{"name": f, "title": format_title(f)} for f in ARCHIVE_FORMATS],
            "can": [{"name": f, "title": format_title(f)} for f in ARCHIVE_CAN_FORMATS]}


def _status_view(state: AppState, dest: Any) -> dict[str, Any]:
    return state.archive.status(dest.id)


def destination_view(state: AppState, dest: Any) -> dict[str, Any]:
    return {**view(dest), "status": _status_view(state, dest)}


async def settings_view(state: AppState) -> dict[str, Any]:
    """What Settings -> Traffic history shows of the archive destinations."""
    dests = [destination_view(state, d) for d in state.config.history.archive.destinations]
    return {"destinations": dests,
            "passphrase": bool(state.config.history.archive.backup_secret)}


def _too_many_tests() -> Response:
    return _error(429, "too_many", _("at most {0} tests a minute").format(TESTS_PER_MINUTE))


class ArchiveCalls:
    """The calls of the page's script and of the REST API (see the module docstring)."""

    def __init__(self, state: AppState) -> None:
        self.state = state
        self._tests: dict[str, list[float]] = {}   # user -> the times of their tests

    def _test_allowed(self, who: Who) -> bool:
        """At most TESTS_PER_MINUTE tests a minute for each user (a test reaches out to a
        server an admin names)."""
        now = time.monotonic()
        recent = [t for t in self._tests.get(who.label, []) if now - t < 60]
        if len(recent) >= TESTS_PER_MINUTE:
            self._tests[who.label] = recent
            return False
        self._tests[who.label] = [*recent, now]
        return True

    def _audit_test(self, who: Who, dest: Any, saved: bool, result: dict[str, Any]) -> None:
        self.state.audit(who.ip, "archive_test",
                         f"{dest.name or '(not saved)'} ({dest.protocol}, {describe(dest)})"
                         + ("" if saved else " not saved") + ": "
                         + ("ok" if result.get("ok") else "failed"), user=who.label)

    @staticmethod
    def _shown(who: Who, result: dict[str, Any]) -> dict[str, Any]:
        """A test's result for the page's own call in its language (shown_reason); the
        REST API's stays English."""
        if who.rest or not isinstance(result.get("detail"), str):
            return result
        return {**result, "detail": shown_reason(result["detail"])}

    @property
    def archive(self) -> Any:
        return self.state.archive

    def _dest(self, request: Request) -> Any:
        return self.state.config.history.archive.get(str(request.path_params.get("id", "")))

    async def _body(self, request: Request) -> Any:
        try:
            return await request.json()
        except Exception:
            return None

    async def list(self, request: Request, who: Who) -> Response:
        a = self.state.config.history.archive
        return JSONResponse({
            "destinations": [destination_view(self.state, d) for d in a.destinations],
            "backup_passphrase": bool(a.backup_secret),
            "protocols": protocols_view(), "formats": formats_view(),
            "schedules": list(ARCHIVE_SCHEDULES), "fields": list(template.FIELDS),
            "default_template": template.DEFAULT})

    async def get(self, request: Request, who: Who) -> Response:
        dest = self._dest(request)
        if dest is None:
            return _error(404, "not_found")
        return JSONResponse(destination_view(self.state, dest))

    async def create(self, request: Request, who: Who) -> Response:
        body = await self._body(request)
        if isinstance(body, dict):
            body.pop("id", None)
        try:
            dest = await self.archive.save_destination(body, user=who.label, ip=who.ip)
        except ConfigError as e:
            return _error(400, "validation", str(e))
        return JSONResponse(destination_view(self.state, dest), status_code=201)

    async def change(self, request: Request, who: Who) -> Response:
        dest = self._dest(request)
        if dest is None:
            return _error(404, "not_found")
        body = await self._body(request)
        if isinstance(body, dict):
            body.pop("id", None)
        try:
            dest = await self.archive.save_destination(body, dest.id, user=who.label, ip=who.ip)
        except ConfigError as e:
            return _error(400, "validation", str(e))
        except KeyError:
            return _error(404, "not_found")
        return JSONResponse(destination_view(self.state, dest))

    async def delete(self, request: Request, who: Who) -> Response:
        dest = self._dest(request)
        if dest is None:
            return _error(404, "not_found")
        try:
            await self.archive.delete_destination(dest.id, user=who.label, ip=who.ip)
        except KeyError:
            return _error(404, "not_found")
        except ConfigError as e:
            return _error(400, "validation", str(e))
        return JSONResponse({"deleted": dest.id})

    async def test_saved(self, request: Request, who: Who) -> Response:
        dest = self._dest(request)
        if dest is None:
            return _error(404, "not_found")
        if not self._test_allowed(who):
            return _too_many_tests()
        result = await self.archive.test(dest)
        self._audit_test(who, dest, True, result)
        return JSONResponse(self._shown(who, result))

    async def test_new(self, request: Request, who: Who) -> Response:
        """Test a destination as an edit has it (not saved): `id` takes the stored one's
        secrets for those left blank — only while the server, port, account and folder are
        the stored one's (destination_from: else they have to be typed again)."""
        body = await self._body(request)
        if not isinstance(body, dict):
            return _error(400, "invalid_request", "a destination (JSON object)")
        base = self.state.config.history.archive.get(str(body.pop("id", "") or ""))
        try:
            dest = destination_from(body, base)
        except ConfigError as e:
            return _error(400, "validation", str(e))
        if problem := dest.problem():
            return JSONResponse({"ok": False, "detail": problem})
        if not self._test_allowed(who):
            return _too_many_tests()
        result = await self.archive.test(dest)
        self._audit_test(who, dest, False, result)
        return JSONResponse(self._shown(who, result))

    async def upload(self, request: Request, who: Who) -> Response:
        dest = self._dest(request)
        if dest is None:
            return _error(404, "not_found")
        if not dest.enabled:
            return _error(409, "conflict", "the destination is switched off")
        self.archive.upload_now(dest.id)
        self.state.audit(who.ip, ("api_" if who.rest else "") + "archive_upload", dest.name,
                         user=who.label)
        return JSONResponse({"started": True, "status": _status_view(self.state, dest)},
                            status_code=202)

    async def acknowledge(self, request: Request, who: Who) -> Response:
        dest = self._dest(request)
        if dest is None:
            return _error(404, "not_found")
        body = await self._body(request) if await request.body() else {}
        upto = body.get("missed") if isinstance(body, dict) else "x"
        if not isinstance(body, dict) or set(body) - {"missed"} or not (
                upto is None or isinstance(upto, int) and not isinstance(upto, bool)):
            return _error(400, "invalid_request", "body {} or {\"missed\": N}: the count "
                          "shown, acknowledged up to it")
        try:
            done = await self.archive.acknowledge_missed(dest.id, upto, user=who.label,
                                                         ip=who.ip)
        except KeyError:   # (deleted meanwhile)
            return _error(404, "not_found")
        return JSONResponse({"acknowledged": done, "status": _status_view(self.state, dest)})

    async def host_key(self, request: Request, who: Who) -> Response:
        dest = self._dest(request)
        if dest is None:
            return _error(404, "not_found")
        body = await self._body(request)
        if not isinstance(body, dict) or set(body) != {"host_key"}:
            return _error(400, "invalid_request", "body {\"host_key\": \"ssh-ed25519 AAAA...\"}")
        if dest.protocol != "sftp":
            return _error(400, "validation", "only an SFTP destination has a host key")
        try:
            dest = await self.archive.pin_host_key(dest.id, body["host_key"], user=who.label,
                                                   ip=who.ip)
        except ConfigError as e:
            return _error(400, "validation", str(e))
        return JSONResponse(destination_view(self.state, dest))

    async def preview(self, request: Request, who: Who) -> Response:
        q = request.query_params
        tmpl = q.get("template", template.DEFAULT)
        fmt = q.get("format", "text")
        if fmt not in hx.FORMATS:
            fmt = "text"
        out = self.archive.preview(tmpl, q.get("line", ""), fmt,
                                   q.get("gzip", "1") not in ("0", "false", ""),
                                   backup=q.get("backup") == "1")
        return JSONResponse(out)

    async def passphrase(self, request: Request, who: Who) -> Response:
        body = await self._body(request)
        if not isinstance(body, dict) or set(body) != {"passphrase"}:
            return _error(400, "invalid_request", "body {\"passphrase\": \"...\"} (null removes "
                          "it)")
        value = body["passphrase"]
        if value is not None and not isinstance(value, str):
            return _error(400, "validation", "the passphrase is text (null removes it)")
        try:
            await self.archive.set_passphrase(value, user=who.label, ip=who.ip)
        except ConfigError as e:
            return _error(400, "validation", str(e))
        return JSONResponse({"backup_passphrase": bool(
            self.state.config.history.archive.backup_secret)})


# (method, path under the base, ArchiveCalls method); the fixed paths before /{id}. Only
# READS are open to a token (an admin's); the others are an admin's web session's.
CALLS: tuple[tuple[str, str, str], ...] = (
    ("GET", "", "list"),
    ("POST", "", "create"),
    ("GET", "/preview", "preview"),
    ("POST", "/test", "test_new"),
    ("PUT", "/passphrase", "passphrase"),
    ("GET", "/{id}", "get"),
    ("PUT", "/{id}", "change"),
    ("DELETE", "/{id}", "delete"),
    ("POST", "/{id}/test", "test_saved"),
    ("POST", "/{id}/upload", "upload"),
    ("POST", "/{id}/acknowledge", "acknowledge"),
    ("PUT", "/{id}/host-key", "host_key"),
)
READS = frozenset({"list", "get", "preview"})
Handler = Callable[["Request", Who], Awaitable[Response]]


def _api_endpoint(handler: Handler, read: bool) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        who = who_of_token(request)
        if not read:
            return _error(403, "forbidden", "archive destinations send the traffic history off "
                          "this host and hold credentials: they are changed, tested and run by "
                          "an admin in the web UI (Settings → Traffic history → Archive "
                          "destinations); no API token does that, an admin's neither")
        if who.scope or who.rank < ROLE_RANK["admin"]:
            return _error(403, "forbidden", "the archive destinations are an admin's: an admin "
                          "token is needed (not a scoped one)")
        return await handler(request, who)
    return endpoint


def _ui_endpoint(ctx: Ctx, handler: Handler) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        who = who_of_session(request)
        if who is None:
            return _error(401, "unauthorized")
        return await handler(request, who)
    return endpoint


def api_routes(state: AppState) -> list[Route]:
    """The REST API's archive calls (build_api_routes takes them in, before the history's
    /history/{key})."""
    calls = ArchiveCalls(state)
    return [Route(API_BASE + path, _api_endpoint(getattr(calls, name), name in READS),
                  methods=[method]) for method, path, name in CALLS]


# ---------------------------------------------------------------------------- the page
class _Flash:
    """What the page says after a form's redirect (as Settings' flash): kept in memory for
    one browser (its CSRF cookie) and user, taken by its next page."""

    def __init__(self) -> None:
        self._items: dict[str, dict[str, Any]] = {}

    def put(self, browser: str, user: str, **what: Any) -> None:
        if not browser:
            return
        now = time.monotonic()
        for k in [k for k, v in self._items.items() if now - v["at"] > FLASH_TTL_S]:
            del self._items[k]
        while len(self._items) >= 100:
            self._items.pop(next(iter(self._items)))
        self._items[browser] = {"at": now, "user": user, **what}

    def take(self, browser: str, user: str) -> Optional[dict[str, Any]]:
        item = self._items.pop(browser, None) if browser else None
        if item is None or item["user"] != user or time.monotonic() - item["at"] > FLASH_TTL_S:
            return None
        return item


FOLDER_FIELDS = {"folder": "folder_local", "smb": "folder_smb", "s3": "folder_s3"}


def form_to_data(form: Any, lines_known: list[str]) -> dict[str, Any]:
    """The destination form's fields in the shape destination_from() takes (blank secrets
    keep the stored ones; "forget" removes them). "lines" is [] for "every line" and also
    when none is ticked under "these lines:", which the caller refuses (save())."""
    data: dict[str, Any] = {}
    for key in ("name", "protocol", "host", "bucket", "region", "s3_addressing", "ca_file",
                "format", "can_format", "schedule", "template", "host_key"):
        if key in form:
            data[key] = str(form.get(key) or "")
    proto = data.get("protocol", "")
    # (each kind has fields of its own for these, so that a form without its script sends
    # the right one)
    data["folder"] = str(form.get(FOLDER_FIELDS.get(proto, "folder_remote")) or "")
    data["url"] = str(form.get("url_" + proto) or "") if proto in ("webdav", "s3") else ""
    data["username"] = str(form.get("access_key" if proto == "s3" else "dest_username") or "")
    data["port"] = str(form.get("port") or "").strip() or 0
    for key in ("enabled", "plain_trusted", "gzip", "backups", "service_account"):
        data[key] = form.get(key) in ("1", "on", "true")
    if form.get("lines_mode") == "chosen":
        data["lines"] = [k for k in form.getlist("lines") if k in lines_known]
    else:
        data["lines"] = []
    creds: dict[str, Any] = {}
    if form.get("forget_secrets") in ("1", "on"):
        creds = {k: None for k in ARCHIVE_SECRETS}
    for k in ARCHIVE_SECRETS:   # (cred_<name>: no browser takes them for its sign-in)
        value = str(form.get("cred_" + k) or "")
        if value:
            creds[k] = value
    if creds:
        data["credentials"] = creds
    return data


def moved(data: dict[str, Any], base: Any) -> bool:
    """Does the form (form_to_data) name another server than the stored destination's: its
    kind, name or port, compared as destination_from() takes them?"""
    port = str(data.get("port") or 0)
    return (data.get("protocol", base.protocol), str(data.get("host", base.host)).strip(),
            int(port) if port.isascii() and port.isdigit() else port) != (
                base.protocol, base.host, base.port)


def page_routes(ctx: Ctx) -> list[BaseRoute]:
    state = ctx.state
    flash = _Flash()

    def browser(request: Request) -> str:
        return (getattr(request.state, "csrf_token", None)
                or auth.cookie(request, auth.CSRF_COOKIE) or "")

    def me(request: Request) -> str:
        u = current_user(request)
        return u.username if u is not None else ""

    async def lines_offered(chosen: Iterable[str]) -> list[dict[str, Any]]:
        """The lines the form offers: this node's, then those of `chosen` that are gone (a
        deleted mapping or bus: what its history holds is still sent), marked as deleted,
        so an edit neither drops one without a word nor leaves none ticked."""
        present = state.history.present()
        out = [{"key": k, "label": v[1], "kind": v[0], "deleted": False}
               for k, v in present.items()]
        for key in sorted(set(chosen) - set(present)):
            if (kind := history_key_kind(key)) is not None:
                line = await quick_line(state, key)
                out.append({"key": key, "label": line["label"] if line else kind[1],
                            "kind": kind[0], "deleted": True})
        return out

    async def render(request: Request, *, edit: Any = None, new: Optional[str] = None,
                     error: str = "", ok: str = "", status_code: int = 200,
                     submitted: Optional[dict[str, Any]] = None,
                     choices: Optional[dict[str, str]] = None) -> Response:
        """The page; with `edit` (a destination) or `new` (a kind) its form, as `submitted`
        has it when it is shown again (`choices`: what is no setting of a destination)."""
        if request.method == "GET" and (done := flash.take(browser(request), me(request))):
            ok, error = done.get("ok") or "", done.get("error") or ""
        a = state.config.history.archive
        form = None
        if edit is not None or new is not None:
            if edit is not None:
                form = destination_view(state, edit)
            else:
                from ...config import ArchiveDestination
                d = ArchiveDestination(protocol=new if new in ARCHIVE_PROTOCOLS else "folder",
                                       name="")
                form = {**view(d), "id": ""}
                form["port"] = 0
            stored = list(form["lines"])
            if submitted:
                form.update({k: v for k, v in submitted.items() if k != "credentials"})
                form["host_key_fingerprint"] = fingerprint(form["host_key"] or "")
            form.update({"lines_mode": "chosen" if form["lines"] else "all",
                         "host_key_confirmed": "", **(choices or {})})
            if edit is not None and edit.host_key:   # (whose key it is: archive.js)
                form["pinned"] = {"host": edit.host, "port": edit.port, "key": edit.host_key}
            offered = await lines_offered([*stored, *form["lines"]])
        else:
            offered = []
        return ctx.render(
            request, "archive.html", status_code=status_code, ok=ok, error=error,
            destinations=[destination_view(state, d) for d in a.destinations],
            passphrase=bool(a.backup_secret),
            # (its first look imports the package: not on the event loop)
            crypto_missing=await asyncio.to_thread(crypto.missing),
            protocols=protocols_view(), formats=formats_view(), schedules=ARCHIVE_SCHEDULES,
            fields=template.FIELDS, default_template=template.DEFAULT, form=form,
            lines=offered, default_ports={p: default_port(p) for p in ARCHIVE_PROTOCOLS},
            describe=describe, archive_reason=shown_reason, now=time.time(),
            passphrase_min=crypto.PASSPHRASE_MIN,
            page_url=PAGE)

    async def page(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        return await render(request)

    async def new_page(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        return await render(request, new=request.query_params.get("protocol", "folder"))

    async def edit_page(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        dest = state.config.history.archive.get(str(request.path_params["id"]))
        if dest is None:
            return Response(_("No such archive destination."), status_code=404,
                            media_type="text/plain; charset=utf-8")
        return await render(request, edit=dest)

    def done(request: Request, ok: str = "", error: str = "") -> Response:
        flash.put(browser(request), me(request), ok=ok, error=error)
        return proxy.redirect(request, PAGE)

    async def save(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        dest_id = str(form.get("id") or "")
        base = state.config.history.archive.get(dest_id) if dest_id else None
        if dest_id and base is None:
            return done(request, error=_("No such archive destination."))
        stored = set(base.lines) if base is not None else set()

        def lines_there() -> list[str]:   # (a line gone since: its history is one still)
            return [k for k in form.getlist("lines") if k in stored or state.history.exists(k)]
        data = form_to_data(form, await asyncio.to_thread(lines_there))
        choices = {"lines_mode": "chosen" if form.get("lines_mode") == "chosen" else "all",
                   "host_key_confirmed": "1" if form.get("host_key_confirmed") == "1" else ""}
        if base is not None and not moved(data, base):
            if not data.get("host_key"):   # (the same server: its key stays)
                data.pop("host_key", None)
        elif base is not None and data.get("host_key") == base.host_key and \
                not choices["host_key_confirmed"]:
            # (the key confirmed for the server it was before, sent back by the hidden
            # field: this server's is to be confirmed - unless it was, in the form)
            data["host_key"] = ""
        try:
            if choices["lines_mode"] == "chosen" and not data["lines"]:
                # (saved, an empty list would be every line)
                raise ConfigError(_("Tick at least one line, or choose “every line”."))
            dest = await state.archive.save_destination(
                data, dest_id, user=ctx.actor(request), ip=ctx.client_ip(request),
                key_confirmed=choices["host_key_confirmed"] == "1")
        except (ConfigError, KeyError) as e:
            typed = any(str(form.get("cred_" + k) or "") for k in ARCHIVE_SECRETS)
            text = str(e) + (" " + _("Passwords and keys you typed are not shown again: type "
                                     "them once more.") if typed else "")
            return await render(request, edit=base, new=None if base else data.get("protocol"),
                                error=text, status_code=400, submitted=data, choices=choices)
        return done(request, ok=(_("The archive destination {0} was saved.") if base else
                                 _("The archive destination {0} was added.")).format(dest.name))

    async def delete(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        try:
            dest = await state.archive.delete_destination(str(form.get("id") or ""),
                                                          user=ctx.actor(request),
                                                          ip=ctx.client_ip(request))
        except KeyError:
            return done(request, error=_("No such archive destination."))
        except ConfigError as e:
            return done(request, error=str(e))
        return done(request, ok=_("The archive destination {0} was deleted; what it received "
                                  "stays where it is.").format(dest.name))

    async def upload(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        dest = state.config.history.archive.get(str(form.get("id") or ""))
        if dest is None:
            return done(request, error=_("No such archive destination."))
        if not dest.enabled:
            return done(request, error=_("{0} is switched off.").format(dest.name))
        state.archive.upload_now(dest.id)
        ctx.audit(request, "archive_upload", dest.name)
        return done(request, ok=_("{0} sends what it has not got yet now; its status below "
                                  "says how it went (reload the page).").format(dest.name))

    async def acknowledge(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        dest = state.config.history.archive.get(str(form.get("id") or ""))
        if dest is None:
            return done(request, error=_("No such archive destination."))
        raw = str(form.get("missed") or "").strip()
        if raw and not (raw.isascii() and raw.isdigit()):   # (as the JSON call: never "all" for a count garbled)
            return PlainTextResponse(_("The count to acknowledge is a whole number."),
                                     status_code=400)
        try:
            n = await state.archive.acknowledge_missed(
                dest.id, int(raw) if raw else None, user=ctx.actor(request),
                ip=ctx.client_ip(request))
        except KeyError:   # (deleted meanwhile)
            return done(request, error=_("No such archive destination."))
        return done(request, ok=ngettext(
            "{1}: {0} record dropped before it was sent was acknowledged.",
            "{1}: {0} records dropped before they were sent were acknowledged.", n).format(
                n, dest.name))

    async def host_key(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        dest = state.config.history.archive.get(str(form.get("id") or ""))
        if dest is None:
            return done(request, error=_("No such archive destination."))
        try:
            dest = await state.archive.pin_host_key(dest.id, str(form.get("host_key") or ""),
                                                    user=ctx.actor(request),
                                                    ip=ctx.client_ip(request))
        except (ConfigError, KeyError) as e:
            return done(request, error=str(e))
        return done(request, ok=_("The host key of {0} was confirmed.").format(dest.name))

    async def passphrase(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        form = await read_form(request)
        if not auth.csrf_token_matches(request, form.get("_csrf")):
            return csrf_failed()
        try:
            if form.get("remove") == "1":
                await state.archive.set_passphrase(None, user=ctx.actor(request),
                                                   ip=ctx.client_ip(request))
                return done(request, ok=_("The backup passphrase was removed: no destination "
                                          "receives the configuration backups now."))
            value, again = str(form.get("passphrase") or ""), str(form.get("passphrase2") or "")
            if value != again:
                return done(request, error=_("The two passphrases differ."))
            await state.archive.set_passphrase(value, user=ctx.actor(request),
                                               ip=ctx.client_ip(request))
        except ConfigError as e:
            return done(request, error=str(e))
        return done(request, ok=_("The backup passphrase was set. Keep it safe, apart from "
                                  "the backups: it is all a backup is decrypted with, and "
                                  "nobody can decrypt one without it."))

    return [
        Route(PAGE, page),
        Route(PAGE + "/new", new_page),
        Route(PAGE + "/save", save, methods=["POST"]),
        Route(PAGE + "/delete", delete, methods=["POST"]),
        Route(PAGE + "/upload", upload, methods=["POST"]),
        Route(PAGE + "/acknowledge", acknowledge, methods=["POST"]),
        Route(PAGE + "/host-key", host_key, methods=["POST"]),
        Route(PAGE + "/passphrase", passphrase, methods=["POST"]),
        Route(PAGE + "/{id}", edit_page),
    ]


def routes(ctx: Ctx) -> list[BaseRoute]:
    """The page, its forms, and the page's calls (/api/history/archive/...), before the
    history's /api/history/{key}."""
    calls = ArchiveCalls(ctx.state)
    return [*page_routes(ctx),
            *(Route(UI_BASE + path, _ui_endpoint(ctx, getattr(calls, name)), methods=[method])
              for method, path, name in CALLS)]


# ---------------------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    secrets = {k: {"type": "string", "description": "write only: REDACTED (\"********\") in "
                   "answers when set; \"\" or REDACTED keeps it, null removes it"}
               for k in ARCHIVE_SECRETS}
    dest = {"type": "object", "description": "An archive destination of the traffic history "
            "(API 1.10.0, feature `history-archive`).", "properties": {
                "id": {"type": "string", "description": "16 hex digits"},
                "name": {"type": "string"},
                "protocol": {"type": "string", "enum": list(ARCHIVE_PROTOCOLS)},
                "enabled": {"type": "boolean"},
                "host": {"type": "string", "description": "sftp, ftps, ftp, smb"},
                "port": {"type": "integer", "description": "0: the protocol's own"},
                "url": {"type": "string", "description": "webdav: the folder's https:// URL; "
                        "s3: the endpoint"},
                "username": {"type": "string", "description": "s3: the access key id"},
                "folder": {"type": "string", "description": "folder: this computer's path; "
                           "smb: share/folder; s3: the key prefix; else the remote folder"},
                "bucket": {"type": "string"}, "region": {"type": "string"},
                "s3_addressing": {"type": "string", "enum": ["path", "virtual"]},
                "host_key": {"type": "string", "description": "sftp: the confirmed host key"},
                "host_key_fingerprint": {"type": "string", "readOnly": True},
                "ca_file": {"type": "string", "description": "a CA file of this computer "
                            "(ftps, webdav, s3)"},
                "plain_trusted": {"type": "boolean", "description": "I trust this network: "
                                  "plain FTP, unencrypted SMB, an http:// URL"},
                "credentials": {"type": "object", "properties": secrets},
                "format": {"type": "string", "enum": list(ARCHIVE_FORMATS)},
                "can_format": {"type": "string", "enum": list(ARCHIVE_CAN_FORMATS)},
                "gzip": {"type": "boolean"},
                "lines": {"type": "array", "items": {"type": "string"},
                          "description": "[] every line, else these line keys"},
                "schedule": {"type": "string", "enum": list(ARCHIVE_SCHEDULES)},
                "template": {"type": "string", "description": "the file name template: "
                             + " ".join("{" + f + "}" for f in template.FIELDS)
                             + ", {date:<strftime>}, free text, / for folders"},
                "backups": {"type": "boolean", "description": "the configuration backups too "
                            "(encrypted with the backup passphrase, which must be set)"},
                "where": {"type": "string", "readOnly": True},
                "status": {"type": "object", "readOnly": True, "additionalProperties": True,
                           "description": "state (idle, uploading, ok, waiting: a raw "
                                          "archive that has all but the segments being "
                                          "written, partial: some lines failed, see "
                                          "line_errors, failing, host-key, unavailable, "
                                          "off), last_ok, last_try, "
                                          "error, failures, next_try, next_due, files, bytes, "
                                          "missed (records dropped before they were sent, "
                                          "kept over a restart), missed_acknowledged (of "
                                          "them, what an admin acknowledged: the warning is "
                                          "the rest), restarts, last_file, unsent "
                                          "{line: bytes}, waiting [lines whose rest is in "
                                          "the segment being written], "
                                          "behind [lines], line_errors {line: why}, "
                                          "line_next_try {line: unix time: a failing line's "
                                          "own back-off}, lines {line: {no, seq, at}}, "
                                          "backup_at (when the last configuration backup "
                                          "went; null: none), host_key"}}}
    return {
        "ArchiveDestination": dest,
        "ArchiveDestinations": {"type": "object", "properties": {
            "destinations": {"type": "array",
                             "items": {"$ref": "#/components/schemas/ArchiveDestination"}},
            "backup_passphrase": {"type": "boolean"},
            "protocols": {"type": "array", "items": {"type": "object",
                                                     "additionalProperties": True}},
            "formats": {"type": "object", "additionalProperties": True},
            "schedules": {"type": "array", "items": {"type": "string"}},
            "fields": {"type": "array", "items": {"type": "string"}},
            "default_template": {"type": "string"}}},
        "ArchiveAcknowledged": {"type": "object", "properties": {
            "acknowledged": {"type": "integer", "description": "records newly acknowledged"},
            "status": {"type": "object", "additionalProperties": True}}},
        "ArchiveTest": {"type": "object", "properties": {
            "ok": {"type": "boolean"}, "detail": {"type": "string"},
            "host_key": {"type": "string", "description": "sftp: the key to confirm"},
            "fingerprint": {"type": "string"}, "changed": {"type": "boolean"}}},
        "ArchivePreview": {"type": "object", "properties": {
            "path": {"type": "string"}, "error": {"type": "string"},
            "changes": {"type": "boolean"}, "line": {"type": "string"}}},
    }


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    ident = {"name": "id", "in": "path", "required": True, "schema": {"type": "string"},
             "description": "the destination's id (16 hex digits)"}

    def body(schema: dict[str, Any]) -> dict[str, Any]:
        return {"required": True, "content": {"application/json": {"schema": schema}}}

    ref = {"$ref": "#/components/schemas/ArchiveDestination"}
    admin = " An admin token only (403 for others, scoped tokens too)."
    # (everything that changes or uses a destination: an admin's web session only)
    never = (" No API token makes this call (403 for every token, an admin's too): an admin "
             "does it in the web UI (Settings → Traffic history → Archive destinations), "
             "audited.")
    return {
        "/history/archive": {
            "get": op("The archive destinations, their status and what they can be",
                      ("200", "ArchiveDestinations", "the destinations"),
                      description="Secrets REDACTED." + admin, operator=True),
            "post": op("Add an archive destination", ("201", "ArchiveDestination", "added"),
                       "BadRequest", write=True, body=body(ref), description=never.strip())},
        "/history/archive/preview": {
            "get": op("The name a file would get now", ("200", "ArchivePreview", "the name"),
                      operator=True, description=admin, parameters=[
                          {"name": n, "in": "query", "required": False,
                           "schema": {"type": "string"}, "description": d}
                          for n, d in (("template", "the file name template"),
                                       ("line", "a line key (default: the first line)"),
                                       ("format", "the format (its extension)"),
                                       ("gzip", "1 / 0"),
                                       ("backup", "1: a configuration backup's name"))])},
        "/history/archive/test": {
            "post": op("Test a destination that is not saved", ("200", "ArchiveTest",
                                                                "the result"),
                       "BadRequest", write=True, body=body(ref),
                       description="Connects, signs in and checks (or makes) the folder; "
                                   "writes no file. `id`: take a saved one's secrets for "
                                   "those left blank — only while its server, port, account "
                                   "and folder stay the same (400: type them again). At most "
                                   "6 tests a minute for a user (429); each is audited "
                                   "(archive_test)." + never)},
        "/history/archive/passphrase": {
            "put": op("Set or remove the backup passphrase", ("200", "ArchiveDestinations",
                                                             "set"),
                      "BadRequest", write=True,
                      body=body({"type": "object", "properties": {
                          "passphrase": {"type": "string", "nullable": True}}}),
                      description="Only the public key and the authentication key it "
                                  "gives (scrypt, HKDF) are kept; a new passphrase gives both "
                                  "anew; null removes them and every destination's backups."
                                  + never)},
        "/history/archive/{id}": {
            "get": op("One archive destination", ("200", "ArchiveDestination", "it"),
                      "NotFound", operator=True, parameters=[ident], description=admin),
            "put": op("Change an archive destination", ("200", "ArchiveDestination",
                                                        "changed"),
                      "BadRequest", "NotFound", write=True, parameters=[ident], body=body(ref),
                      description="The fields given change; secrets left out, \"\" or "
                                  "REDACTED stay — only while the server, port, account and "
                                  "folder stay the same (else 400: type them again)." + never),
            "delete": op("Delete an archive destination", ("200", "ArchiveDestination",
                                                           "deleted"),
                         "NotFound", write=True, parameters=[ident],
                         description="What it received stays there." + never)},
        "/history/archive/{id}/test": {
            "post": op("Test connection", ("200", "ArchiveTest", "the result"), "NotFound",
                       write=True, parameters=[ident],
                       description="An SFTP server whose host key is not confirmed answers "
                                   "it with its fingerprint. At most 6 tests a minute for a "
                                   "user (429); each is audited (archive_test)." + never)},
        "/history/archive/{id}/upload": {
            "post": op("Upload now", ("202", "ArchiveDestination", "started"), "NotFound",
                       "Conflict", write=True, parameters=[ident], description=never.strip())},
        "/history/archive/{id}/acknowledge": {
            "post": op("Acknowledge the records dropped before they were sent",
                       ("200", "ArchiveAcknowledged", "acknowledged"), "BadRequest", "NotFound",
                       write=True, parameters=[ident],
                       body={"required": False, "content": {"application/json": {"schema": {
                           "type": "object", "properties": {"missed": {
                               "type": "integer", "description": "the count shown: "
                               "acknowledged up to it (default: all counted now)"}}}}}},
                       description="The destination's warning goes; the count stays in its "
                                   "status (missed, missed_acknowledged) and the metrics, and "
                                   "a new drop shows the warning again. Audited "
                                   "(archive_missed_ack, with the number acknowledged)."
                                   + never)},
        "/history/archive/{id}/host-key": {
            "put": op("Confirm an SFTP server's host key", ("200", "ArchiveDestination",
                                                            "pinned"),
                      "BadRequest", "NotFound", write=True, parameters=[ident],
                      body=body({"type": "object", "properties": {
                          "host_key": {"type": "string"}}}), description=never.strip())},
    }


__all__ = ["API_BASE", "UI_BASE", "CALLS", "ArchiveCalls", "api_routes", "routes",
           "settings_view", "openapi_schemas", "openapi_paths", "form_to_data"]
