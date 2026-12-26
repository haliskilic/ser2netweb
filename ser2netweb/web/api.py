"""JSON REST API (``/api/v1``) for automation: Ansible, scripts, CI, fleet tools.

Separate from the HTMX endpoints under ``/api`` (which return HTML fragments for
the browser UI). Authentication is a bearer token enforced in GuardMiddleware
(``Authorization: Bearer <token>``); these handlers assume the request is already
authenticated. Every response is JSON, except ``/api/v1/metrics`` (the Prometheus text
format). The OpenAPI 3.0 description is served at ``/api/v1/openapi.json`` and
``/api/v1/health`` is unauthenticated for probes.
"""
from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import re
import types
import typing
from typing import TYPE_CHECKING, Any, Optional

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from .. import __version__, capture, config, aitokens, importer, live
from ..config import (REDACTED, ROLE_RANK, ConfigError, ConfigWriteError, MappingConfig,
                      mapping_revision, valid_mapping_id)
from ..desk import Action, Refused
from . import auth, can_openapi, proxy
from .starlette_compat import Route
from .routes import can as can_routes
from .routes import can_lend, device, ops
from .routes import bootenv as bootenv_routes
from .routes import console_seq as console_routes
from .routes import changes as changes_routes
from .routes import assistant_tokens as assistant_token_routes
from .routes import fleet as fleet_routes
from .routes import line_calls
from .routes import replay as replay_routes
from .routes import archive as archive_routes
from .routes import assistants as assistants_routes
from .routes import history as history_routes
from .routes import history_nodes as history_nodes_routes
from .routes import rollout as rollout_routes
from .routes import updates as updates_routes
from .routes.common import acting_user
from .routes.common import client_ip as _client_ip
from .routes.mappings import snapshot_response
from .routes.system import METRICS_TYPE, metrics_text

if TYPE_CHECKING:
    from ..config import AdminUI
    from ..state import AppState

API_PREFIX = "/api/v1"
# the largest body of POST /live-changes/...: two lists of ids
LIVE_BODY_MAX = 256 * 1024
# a JSON body larger than this is checked (ApiRequest) in a worker thread: going through a
# list of tens of thousands of frames takes as long as parsing it
BODY_CHECK_INLINE = 64 * 1024
# openapi.json is kept for this many base paths: "/" and the public URL's, which an admin
# may change now and then
SPECS_KEPT = 4
# the values a true/false query parameter may have
_BOOLEANS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}

# The REST API's own version (OpenAPI info.version, GET /info) and what it offers beyond
# 1.0.0, so a client can tell what it may use without parsing the software version.
API_VERSION = "1.15.0"
API_FEATURES = ("warnings", "changed", "if-match", "traces", "capture", "pools", "can",
                "can-lend", "can-record", "updates", "update-install",
                "update-auto", "update-rollout", "live-settings", "update-rings",
                "fleet", "history-replay", "traffic-history", "history-archive",
                "history-fleet", "console-sequences", "change-history", "content-alerts",
                "bootloader-env", "bootloader-board", "change-history-bootloader",
                "import-bootloader", "config-keep", "can-send-batch",
                # (1.14.0)
                "exchange", "lines", "break", "console-replay", "history-marks", "mcp",
                "mqtt-ha-discovery", "local-echo", "modbus-holdoff", "modbus-urgent",
                "modbus-rtu-clients", "modbus-cache", "modbus-stats",
                # (1.15.0)
                "assistant-tokens", "assistants", "mcp-act")
# (features that are a preview: they work and are tested, and may still change)
API_PREVIEW = ("bootloader-env", "bootloader-board")

def _caller(request: Request) -> str:
    """Who calls, for the audit log: the token's name (api-token:<name>), 'api-token' for
    the token of api_token_hash."""
    token = getattr(request.state, "api_token", None)
    return token.audit_label if token is not None else "api-token"


def _token_role(request: Request, state: AppState) -> str:
    """The role of the calling token (a named token's, else api_token_role)."""
    token = getattr(request.state, "api_token", None)
    return token.role if token is not None else state.config.api_token_role


def _operator_token(request: Request, state: AppState) -> bool:
    """Is the calling token an operator's or an admin's? (GuardMiddleware refuses a viewer
    token's POST, PUT, PATCH and DELETE itself; a GET that only they may make asks here.)"""
    return ROLE_RANK.get(_token_role(request, state), 0) >= ROLE_RANK["operator"]


# ---------------------------------------------------------------- the JSON bodies
class RefusedBody(HTTPException):
    """A JSON body no call takes (ApiRequest.json): 400 with this error code and detail. An
    HTTPException, because the handlers let those through (a body over the limit: 413)."""

    def __init__(self, error: str, detail: str) -> None:
        super().__init__(400, detail)
        self.error = error


# what half a surrogate pair in a body looks like: an escape such as \ud83d (in most bodies
# with its other half next to it), its bytes in UTF-8, which json.loads takes, or any body
# in UTF-16 or UTF-32
_SURROGATE = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]|\x00")


def _check_body(raw: bytes, doc: Any) -> None:
    """Raises RefusedBody for a JSON body (`raw`, parsed: `doc`) that is nested too deeply
    or has text UTF-8 can't carry (ApiRequest)."""
    if importer._deeper_than(doc, importer.MAX_DEPTH):
        raise RefusedBody("invalid_json", f"nested more than {importer.MAX_DEPTH} levels deep")
    if _SURROGATE.search(raw) and (spot := config.unstorable_text(doc)) is not None:
        # (as an edit says it: MappingConfig.validate_input)
        raise RefusedBody("validation", f"{spot} has a character that can't be stored: an "
                          "unpaired surrogate escape (\\ud800 to \\udfff).")


class ApiRequest(Request):
    """The request every handler of the REST API gets (_api_route). Its json() refuses, before
    anything is changed, what no handler can finish its work with (RefusedBody):
      * a body nested more than importer.MAX_DEPTH levels deep: what merges, reads or copies
        a mapping recurses into its values;
      * half a surrogate pair (text cut in the middle of an emoji), also in a key: neither
        config.json, the audit log nor an answer that repeats it can carry it.
    A body that is no JSON raises ValueError, as Starlette's json() does."""

    async def json(self) -> Any:
        try:
            return await self._json()
        except RefusedBody as e:
            self.refused = e
            raise

    refused: Optional[RefusedBody] = None   # (json()'s refusal, also when a handler swallows it)

    async def _json(self) -> Any:
        if not hasattr(self, "_checked"):
            raw = await self.body()
            try:
                doc = json.loads(raw)
            except RecursionError:   # (deeper than the parser goes)
                raise RefusedBody("invalid_json", "nested more than "
                                  f"{importer.MAX_DEPTH} levels deep") from None
            if len(raw) > BODY_CHECK_INLINE:
                await asyncio.to_thread(_check_body, raw, doc)
            else:
                _check_body(raw, doc)
            self._checked = doc
        return self._checked


def _api_route(route: Route) -> Route:
    """`route` as the REST API serves it: its handler gets an ApiRequest, and a body that one
    refuses is answered here, whatever the handler does with a bad one. Its body limit
    stays."""
    handler = route.endpoint

    @functools.wraps(handler)
    async def endpoint(request: Request) -> Response:
        asked = ApiRequest(request.scope, request.receive)
        try:
            response = await handler(asked)
        except RefusedBody:
            response = None
        # (a handler that takes any exception of json() for no JSON answered 400 itself)
        if (e := asked.refused) is not None and (response is None
                                                 or response.status_code == 400):
            return JSONResponse({"error": e.error, "detail": e.detail}, status_code=400)
        assert response is not None  # noqa: S101 (only a RefusedBody leaves none)
        return response

    return Route(route.path, endpoint, methods=route.methods,
                 max_body_size=getattr(route.app, "max_body_size", None))


def _sendable(text: str) -> str:
    """`text` with half a surrogate pair written as its escape (\\ud83d), which UTF-8 can't
    carry: for what names a key or a text of an imported file."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "backslashreplace").decode("utf-8")
    return text


_NOT_FOUND = {"error": "not_found"}
# a viewer token's GET of trace files, which the web UI shows operators only too
_TRACES_FORBIDDEN = {"error": "forbidden", "detail": "trace files hold what is sent to the "
                     "device: an operator or admin token is needed"}


def _settings_view(mapping: MappingConfig, state: AppState,
                   request: Optional[Request] = None) -> dict:
    """A mapping's config as the calling token may see it. A read-only (viewer) token
    doesn't get stored secrets (the MQTT password and client key password, the TLS key
    password) — the same rule as the web UI, where viewers can't open the edit form or
    the export. Operator/admin tokens see the real value, so a GET -> PUT round trip
    keeps working for them (a PUT that sends the mask back keeps the stored TLS key
    password). The role is the calling token's (GuardMiddleware puts it on the request)."""
    return _masked(mapping.to_dict(), state.config.api_token_role if request is None
                   else _token_role(request, state))


def _masked(view: dict, role: str) -> dict:
    """A mapping's to_dict() as a token with `role` may see it (_settings_view)."""
    if ROLE_RANK.get(role, 0) < ROLE_RANK["operator"]:
        for section, secret in (("mqtt", "password"), ("mqtt", "client_key_password"),
                                ("network", "tls_key_password")):
            if view[section].get(secret):
                view[section][secret] = REDACTED
    return view


def _mapping_view(mapping: MappingConfig, state: AppState,
                  request: Optional[Request] = None) -> dict:
    """A mapping's full config (_settings_view) plus its live runtime status and its live
    change (live.mapping_change: null, "changed" or "added"; 1.7.0)."""
    view = _settings_view(mapping, state, request)
    view["status"] = state.supervisor.status(mapping.id)
    view["live_change"] = live.mapping_change(state, mapping.id)
    return view


async def _check_tls_files(mapping: MappingConfig) -> None:
    """MappingConfig.check_tls_files and check_mqtt_tls_files, off the event loop (they
    read the files)."""
    await asyncio.to_thread(mapping.check_tls_files)
    await asyncio.to_thread(mapping.check_mqtt_tls_files)


@typing.overload
def merge_patch(target: object, patch: dict) -> dict: ...
@typing.overload
def merge_patch(target: object, patch: object) -> object: ...
def merge_patch(target: object, patch: object) -> object:
    """RFC 7396 JSON merge patch: `patch` applied to `target` (neither is changed). An
    object in the patch is merged key by key into the target's (a missing or non-object
    target counts as empty), null removes a key, anything else replaces the value."""
    if not isinstance(patch, dict):
        return patch
    out = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            out.pop(key, None)
        else:
            out[key] = merge_patch(out.get(key), value)
    return out


def _edit_view(mapping: MappingConfig, state: AppState,
               request: Optional[Request] = None) -> dict:
    """The response to a create / update: the mapping as stored (_mapping_view), and when
    there are any, the `warnings` about what was sent (keys that are no setting, a setting
    replaced by a supported one) and about settings it has that do nothing
    (MappingConfig.ignored_settings)."""
    view = _mapping_view(mapping, state, request)
    warnings = (mapping.input_warnings() + mapping.ignored_settings()
                + ops.pool_warnings(state, mapping))
    if warnings:
        view["warnings"] = warnings
    view["saved"] = False   # (a change is live: POST .../save-default keeps it, 1.7.0)
    return view


# what a mapping in a request can make from_dict / validate raise besides ConfigError:
# values of the wrong type are read as the right one (config._read_fields), so these only
# guard against a check that still trips over one
_BAD_INPUT = (ValueError, TypeError, AttributeError, OverflowError)


def _etag(state: AppState, mapping: MappingConfig) -> str:
    """A mapping's ETag: its revision (config.mapping_revision), as a strong entity tag."""
    return f'"{mapping_revision(state.config.secret_key, mapping)}"'


def _if_match(request: Request, state: AppState, mapping: MappingConfig) -> bool:
    """True unless the request has an If-Match header that names neither the mapping's
    current ETag nor "*" (RFC 9110: strong comparison, so a weak tag never matches). A
    client that sends no If-Match changes the mapping whatever its revision, as before."""
    header = request.headers.get("if-match")
    if header is None:
        return True
    tags = [t.strip() for t in header.split(",")]
    return "*" in tags or _etag(state, mapping) in tags


_STALE = {"error": "precondition_failed",
          "detail": "the mapping changed since it was read: GET it again (If-Match)"}


def _not_saved(e: ConfigError) -> JSONResponse:
    """A change that was refused when saved, and so not made: 400 when the config would
    not validate (it shares a port or a serial device with another mapping, ...), 500 when
    config.json can't be written."""
    if isinstance(e, ConfigWriteError):
        return JSONResponse({"error": "save_failed", "detail": str(e)}, status_code=500)
    return JSONResponse({"error": "validation", "detail": str(e)}, status_code=400)


def _live_refused(e: Exception) -> JSONResponse:
    """A save as default or a revert that was refused, and so not made (live.py): 404 for
    an id neither live nor saved, 500 when config.json can't be written, 409 when the
    result would clash with another mapping's or CAN bus's version that the call leaves
    out (the detail names it)."""
    if isinstance(e, live.UnknownIds):
        return JSONResponse({"error": "not_found", "detail": "no mapping or CAN bus has "
                             f"this id, live or saved: {e}"}, status_code=404)
    if isinstance(e, ConfigWriteError):
        return JSONResponse({"error": "save_failed", "detail": str(e)}, status_code=500)
    return JSONResponse({"error": "conflict", "detail": str(e)}, status_code=409)


def live_answer(kind: str, item_id: str, outcome: live.Outcome, change_now: Optional[str],
                ) -> dict:
    """The answer of a save as default or a revert of one mapping or CAN bus (1.7.0): its
    id and name, the live change it had ("change"; null: none, nothing done), whether
    config.json was written ("saved"), its live change now ("live_change"), and
    "warnings" when what was put back did not start."""
    done = next((d for d in outcome.done if d.kind == kind and d.id == item_id), None)
    out: dict[str, Any] = {"id": item_id, "name": done.name if done else item_id,
                           "change": done.change if done else None, "saved": outcome.saved,
                           "live_change": change_now}
    if outcome.failed:
        out["warnings"] = list(outcome.failed)
    return out


def live_ids(body: Any, key: str) -> Optional[tuple[str, ...]] | str:
    """The ids `key` ("mappings", "can_buses") of a body of POST /live-changes/...: a list
    of ids -> those, null -> every one with a live change (None), left out -> none (()).
    A string: what is wrong with it."""
    if key not in body:
        return ()
    value = body[key]
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
        return f"{key}: a list of ids (or null: all) is expected"
    return tuple(value)


def build_api_routes(state: AppState) -> list[Route]:
    async def list_mappings(request: Request) -> Response:
        """GET /mappings: each mapping's _mapping_view. On copies of the lists, off the event
        loop, as the dashboard's table (common.LiveTable): with 100 mappings it takes 40 ms
        and more, and every bridge would wait at each poll."""
        mappings, saved = list(state.config.mappings), list(state.saved.mappings)
        statuses, role = state.supervisor.all_status(), _token_role(request, state)

        def answer() -> Response:
            defaults = {m.id: m for m in saved}
            # (equal: no live change, the usual case, which needs no to_dict() of the default)
            changes, _gone = ops.mapping_changes(
                [m for m in mappings if m != defaults.get(m.id)], saved)
            # one mapping at a time: the JSON encoder keeps the interpreter to itself until
            # it is done, and all of them would hold up the event loop from here too
            rows = [JSONResponse({**_masked(m.to_dict(), role), "status": statuses.get(m.id),
                                  "live_change": changes.get(m.id)}).body for m in mappings]
            return Response(b'{"mappings":[' + b",".join(rows) + b"]}",
                            media_type="application/json")
        return await asyncio.to_thread(answer)

    async def get_mapping(request: Request) -> JSONResponse:
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(_mapping_view(m, state, request), headers={"ETag": _etag(state, m)})

    async def create_mapping(request: Request) -> Response:
        try:
            body = await request.json()
        except HTTPException:  # a body over the size limit: 413
            raise
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_json", "detail": "object expected"}, status_code=400)
        body.pop("id", None)         # the server assigns the id
        try:
            mapping = MappingConfig.from_dict(body)
            mapping.options.trace_until = 0.0  # (no setting: POST .../capture begins one)
            mapping.validate()
            mapping.validate_input()
            await _check_tls_files(mapping)
            await ops.check_content_rules(mapping)
        except _BAD_INPUT as e:  # ConfigError is a ValueError
            return JSONResponse({"error": "validation", "detail": str(e)}, status_code=400)
        try:
            async with state.edit_config():
                state.config.mappings.append(mapping)
                # next to the config as it is saved: ser2netweb's own ports, a serial port
                # another mapping uses, the admin UI's TLS key
                if conflict := ops.edit_conflict(state.config, mapping):
                    raise ConfigError(conflict)
        except ConfigError as e:  # not saved: not created either
            return _not_saved(e)
        await ops.record_change(state, mapping.id, "added", acting_user(request))
        await state.supervisor.apply_mapping(mapping)
        state.log(f"api: mapping created: {mapping.name}")
        state.audit(_client_ip(request), "api_mapping_create", f"{mapping.name} (live)",
                    user=_caller(request))
        return JSONResponse(_edit_view(mapping, state, request), status_code=201,
                            headers={"Location": proxy.url(request,
                                                           f"{API_PREFIX}/mappings/{mapping.id}"),
                                     "ETag": _etag(state, mapping)})

    async def update_mapping(request: Request) -> Response:
        mid = request.path_params["mid"]
        if not valid_mapping_id(mid):  # no mapping can have it (ids are checked on load)
            return JSONResponse({"error": "not_found"}, status_code=404)
        try:
            body = await request.json()
        except HTTPException:  # a body over the size limit: 413
            raise
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_json", "detail": "object expected"}, status_code=400)
        body["id"] = mid             # PUT replaces the mapping with this id
        try:
            mapping = MappingConfig.from_dict(body)
            stored = state.config.get_mapping(mid)
            if mapping.network.tls_key_password == REDACTED and stored is not None:
                mapping.network.tls_key_password = stored.network.tls_key_password
            if mapping.mqtt.client_key_password == REDACTED and stored is not None:
                mapping.mqtt.client_key_password = stored.mqtt.client_key_password
            mapping.validate()
            mapping.validate_input()
            await _check_tls_files(mapping)
            await ops.check_content_rules(mapping, stored)
        except _BAD_INPUT as e:  # ConfigError is a ValueError
            return JSONResponse({"error": "validation", "detail": str(e)}, status_code=400)
        existing = None
        try:
            async with state.edit_config():
                existing = state.config.get_mapping(mid)
                if existing and not _if_match(request, state, existing):
                    raise ops.StaleRevision(mid)
                if existing and mapping.mqtt.password == REDACTED:  # what a viewer token reads
                    mapping.mqtt.password = existing.mqtt.password
                if existing:  # a timed capture's end is no setting: .../capture changes it
                    mapping.options.trace_until = existing.options.trace_until
                # the same settings again: nothing to save, its runner stays as it is
                if existing and existing.to_dict() != mapping.to_dict():
                    state.config.mappings[state.config.mappings.index(existing)] = mapping
                    if conflict := ops.edit_conflict(state.config, mapping):
                        raise ConfigError(conflict)
        except ConfigError as e:  # not saved: not changed either
            return _not_saved(e)
        except ops.StaleRevision:
            return JSONResponse(_STALE, status_code=412)
        if not existing:
            return JSONResponse({"error": "not_found"}, status_code=404)
        same = existing.to_dict() == mapping.to_dict()
        if not same:
            await ops.record_change(state, mid, "changed", acting_user(request))
        _ok, _msg, restarted = await state.supervisor.ensure_running(existing if same else mapping)
        state.log(f"api: mapping updated: {mapping.name}")
        state.audit(_client_ip(request), "api_mapping_update", f"{mapping.name} (live)",
                    user=_caller(request))
        view = _edit_view(mapping, state, request)
        view["changed"] = not same or restarted  # False: the same settings, still running
        return JSONResponse(view, headers={"ETag": _etag(state, mapping)})

    async def patch_mapping(request: Request) -> Response:
        """PATCH: an RFC 7396 JSON merge patch on the stored mapping. Only what the body
        names changes (an object is merged into the one it replaces, a list or a value
        replaces it, null resets a field to its default), unlike PUT, which replaces the
        whole mapping with the body. Merged and checked under the config lock, so a
        concurrent change to another field is not lost. A patch that changes nothing
        leaves the mapping running as it is (`changed`: false), as a PUT of its settings."""
        mid = request.path_params["mid"]
        if not valid_mapping_id(mid):  # no mapping can have it (ids are checked on load)
            return JSONResponse({"error": "not_found"}, status_code=404)
        try:
            body = await request.json()
        except HTTPException:  # a body over the size limit: 413
            raise
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_json", "detail": "object expected"}, status_code=400)
        body.pop("id", None)         # the path names the mapping
        body.pop("status", None)     # read-only fields
        body.pop("live_change", None)
        body.pop("saved", None)
        # the probe of the new regular expressions before the lock (it may take seconds:
        # every other change would wait); under it, a rule still untested means the mapping
        # changed meanwhile (412: send it again)
        tested: set[str] = set()
        before = state.config.get_mapping(mid)
        if before is not None:
            try:
                ahead = MappingConfig.from_dict({**merge_patch(before.to_dict(), body),
                                                 "id": mid})
            except _BAD_INPUT:
                ahead = None   # (refused under the lock, with the reason)
            if ahead is not None:
                try:
                    tested = await ops.check_content_rules(ahead, before)
                except ConfigError as e:
                    return JSONResponse({"error": "validation", "detail": str(e)},
                                        status_code=400)
        try:
            async with state.edit_config():
                existing = state.config.get_mapping(mid)
                if not existing:
                    return JSONResponse({"error": "not_found"}, status_code=404)
                if not _if_match(request, state, existing):   # (1.7.0)
                    raise ops.StaleRevision(mid)
                merged = merge_patch(existing.to_dict(), body)
                merged["id"] = mid
                try:
                    mapping = MappingConfig.from_dict(merged)
                    # the mask a viewer token reads, sent back: the stored secret stays
                    if mapping.mqtt.password == REDACTED:
                        mapping.mqtt.password = existing.mqtt.password
                    if mapping.network.tls_key_password == REDACTED:
                        mapping.network.tls_key_password = existing.network.tls_key_password
                    if mapping.mqtt.client_key_password == REDACTED:
                        mapping.mqtt.client_key_password = existing.mqtt.client_key_password
                    # a timed capture's end is no setting: .../capture changes it
                    mapping.options.trace_until = existing.options.trace_until
                    mapping.validate()
                    mapping.validate_input()
                    await _check_tls_files(mapping)
                except _BAD_INPUT as e:  # ConfigError is a ValueError
                    return JSONResponse({"error": "validation", "detail": str(e)}, status_code=400)
                if ops.unprobed_rules(mapping, existing, tested):
                    raise ops.StaleRevision(mid)
                same = existing.to_dict() == mapping.to_dict()
                if not same:
                    state.config.mappings[state.config.mappings.index(existing)] = mapping
                    # next to the config as it is saved: ser2netweb's own ports, a serial port
                    # another mapping uses, the admin UI's TLS key
                    if conflict := ops.edit_conflict(state.config, mapping):
                        raise ConfigError(conflict)
        except ConfigError as e:  # not saved: not changed either
            return _not_saved(e)
        except ops.StaleRevision:
            return JSONResponse(_STALE, status_code=412)
        if not same:
            await ops.record_change(state, mid, "changed", acting_user(request))
        _ok, _msg, restarted = await state.supervisor.ensure_running(existing if same else mapping)
        state.log(f"api: mapping patched: {mapping.name}")
        state.audit(_client_ip(request), "api_mapping_patch", f"{mapping.name} (live)",
                    user=_caller(request))
        view = _edit_view(mapping, state, request)
        view["changed"] = not same or restarted
        return JSONResponse(view, headers={"ETag": _etag(state, mapping)})

    async def delete_mapping(request: Request) -> Response:
        mid = request.path_params["mid"]
        try:
            removed = await ops.delete_mapping(
                state, mid, expected=lambda m: _if_match(request, state, m),
                user=acting_user(request))
        except ConfigError as e:  # not deleted
            return _not_saved(e)
        except ops.StaleRevision:
            return JSONResponse(_STALE, status_code=412)
        if removed is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        state.log(f"api: mapping deleted: {removed.name}")
        state.audit(_client_ip(request), "api_mapping_delete", f"{removed.name} (live)",
                    user=_caller(request))
        return JSONResponse({"deleted": mid, "saved": False,
                             "live_change": live.mapping_change(state, mid)})

    # ---------------- live and default settings (ser2netweb/live.py; 1.7.0) ----------------
    async def live_changes(request: Request) -> JSONResponse:
        """GET /live-changes: what differs from the defaults now (live.LiveChanges). Compared
        on copies of the lists, off the event loop, as list_mappings()."""
        now: Any = types.SimpleNamespace(
            config=live.SavedLayer(list(state.config.mappings), list(state.config.can_buses)),
            saved=live.SavedLayer(list(state.saved.mappings), list(state.saved.can_buses)))
        return JSONResponse((await asyncio.to_thread(live.live_changes, now)).to_json())

    async def mapping_default(request: Request) -> JSONResponse:
        """GET .../default: the mapping as config.json has it (what the next start runs),
        its secrets masked as GET masks them; 404 for a mapping that exists live only."""
        mid = request.path_params["mid"]
        saved = live.saved_mapping(state, mid) if valid_mapping_id(mid) else None
        if saved is None:
            return JSONResponse(_NOT_FOUND, status_code=404)
        return JSONResponse({**_settings_view(saved, state, request),
                             "live_change": live.mapping_change(state, mid)})

    async def _mapping_live(request: Request, save: bool) -> JSONResponse:
        """POST .../save-default, .../revert: of one mapping, also one deleted live (in
        the saved layer only). The log lines and audit records are live.py's."""
        mid = request.path_params["mid"]
        op = live.save_default if save else live.revert
        try:
            outcome = await op(state, mappings=[mid], can_buses=(), ip=_client_ip(request),
                               user=_caller(request), api=True, actor=acting_user(request))
        except (live.UnknownIds, ConfigError) as e:
            return _live_refused(e)
        return JSONResponse(live_answer(live.MAPPING, mid, outcome,
                                        live.mapping_change(state, mid)))

    async def mapping_save_default(request: Request) -> JSONResponse:
        return await _mapping_live(request, save=True)

    async def mapping_revert(request: Request) -> JSONResponse:
        return await _mapping_live(request, save=False)

    async def _all_live(request: Request, save: bool) -> JSONResponse:
        """POST /live-changes/save-default, /live-changes/revert: the body {"mappings":
        [ids], "can_buses": [ids]} names what (a kind left out: none of it, null: all of
        it; another key: 400); no body (or {}): every live change. CAN buses need an admin
        token, as their edits do: another token's call takes no CAN bus at all, also not one
        whose live change comes about while the call waits for the configuration lock."""
        raw = await request.body()   # (over the route's size limit: 413)
        mids: Optional[tuple[str, ...]] = None
        bids: Optional[tuple[str, ...]] = None
        if raw.strip():
            try:
                body = await request.json()
            except ValueError:
                return JSONResponse({"error": "invalid_json"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"error": "invalid_json", "detail": "object expected"},
                                    status_code=400)
            if unknown := sorted(set(body) - {"mappings", "can_buses"}):
                return JSONResponse({"error": "validation", "detail": "not a part of the "
                                     "body: " + ", ".join(unknown) + " (mappings, can_buses)"},
                                    status_code=400)
            if body:
                m_ids, b_ids = live_ids(body, "mappings"), live_ids(body, "can_buses")
                if isinstance(m_ids, str) or isinstance(b_ids, str):
                    return JSONResponse({"error": "validation", "detail": m_ids if isinstance(
                        m_ids, str) else b_ids}, status_code=400)
                mids, bids = m_ids, b_ids
        if _token_role(request, state) != "admin":
            if bids if bids is not None else live.live_changes(state).can_buses:
                return JSONResponse({"error": "forbidden", "detail": "CAN buses have live "
                                     "changes: an admin token is needed for them (or name "
                                     "the mappings only: {\"mappings\": null})"},
                                    status_code=403)
            # ("all" is decided under the configuration lock: a CAN bus's live change made
            # meanwhile is not this token's to save or drop)
            bids = ()
        op = live.save_default if save else live.revert
        try:
            outcome = await op(state, mappings=mids, can_buses=bids, ip=_client_ip(request),
                               user=_caller(request), api=True, actor=acting_user(request))
        except (live.UnknownIds, ConfigError) as e:
            return _live_refused(e)
        out: dict[str, Any] = {**outcome.to_json(), "count": len(outcome.changed),
                               "live_changes": live.live_changes(state).count}
        if outcome.failed:
            out["warnings"] = list(outcome.failed)
        return JSONResponse(out)

    async def save_all_default(request: Request) -> JSONResponse:
        return await _all_live(request, save=True)

    async def revert_all(request: Request) -> JSONResponse:
        return await _all_live(request, save=False)

    async def mapping_action(request: Request) -> Response:
        return await device.recorded(request, act_on_mapping(request))

    async def act_on_mapping(request: Request) -> Response:
        mid = request.path_params["mid"]
        action = request.path_params["action"]
        if action not in ("start", "stop", "restart"):
            return JSONResponse({"error": "unknown_action"}, status_code=400)
        token = aitokens.of_request(request)
        if token is not None and action == "restart" \
                and (m := state.config.get_mapping(mid)) is not None:
            if not m.enabled:
                return JSONResponse({"error": "stopped", "detail": "this mapping is stopped: a "
                                     "person has to start it"}, status_code=409)
            if no := await device.permit(request, state, f"m-{mid}", Action(
                    aitokens.RESTART, "restart the mapping (its clients are disconnected)")):
                return no
        try:
            res = await ops.apply_action(state, mid, action, acting_user(request),
                                         switched_on=token is not None,
                                         before=device.still(request))
        except Refused as e:   # (while it waited for its turn: the mapping runs on as it did)
            return device.ended(request, e)
        if not res.found:
            return JSONResponse({"error": "not_found"}, status_code=404)
        if res.error is not None:  # nothing changed
            return _not_saved(res.error)
        state.log(f"api: mapping {action}: {res.name}")
        state.audit(_client_ip(request), f"api_mapping_{action}", f"{res.name} (live)",
                    user=_caller(request))
        out = {"id": mid, "action": action, "status": state.supervisor.status(mid),
               "changed": res.changed, "saved": False,
               "live_change": live.mapping_change(state, mid)}
        return JSONResponse(out)

    # ---------------- trace files, timed capture ----------------
    async def _trace_view(m: MappingConfig) -> dict:
        """A mapping's trace files and whether it is traced now: what GET .../traces
        answers (and the capture calls, with the capture as it is then)."""
        files = await asyncio.to_thread(state.trace_list, m.id)
        o = m.options
        return {"id": m.id, "tracing": bool(o.trace_file),
                "file": f"{m.id}-{o.trace_file}" if o.trace_file else None,
                "capture_until": state.captures.until(m),
                "traces": [{"name": f["name"], "size": f["size"], "time": f["mtime"]}
                           for f in files]}

    async def list_traces(request: Request) -> JSONResponse:
        """A mapping's trace files. Operator and admin tokens only, as the web UI's Trace
        panel: listing, downloading and deleting traces is for operators and up."""
        if not _operator_token(request, state):
            return JSONResponse(_TRACES_FORBIDDEN, status_code=403)
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return JSONResponse(_NOT_FOUND, status_code=404)
        return JSONResponse(await _trace_view(m))

    async def get_trace(request: Request) -> Response:
        """Download one trace file, as it is now. Traces hold what is sent to the device
        too (what a viewer does not see in the web UI either): operator and admin tokens
        only. Audited."""
        if not _operator_token(request, state):
            return JSONResponse(_TRACES_FORBIDDEN, status_code=403)
        mid, name = request.path_params["mid"], request.path_params["name"]
        m = state.config.get_mapping(mid)
        f = next((f for f in await asyncio.to_thread(state.trace_list, mid)
                  if f["name"] == name), None) if m else None
        if m is None or f is None:
            return JSONResponse(_NOT_FOUND, status_code=404)
        try:  # the file it is now, as it is now: the trace may go on writing it
            fh = await asyncio.to_thread(open, f["path"], "rb")
        except OSError:  # rotated or deleted meanwhile
            return JSONResponse(_NOT_FOUND, status_code=404)
        state.audit(_client_ip(request), "api_trace_download", f"{m.name}/{name}",
                    user=_caller(request))
        return snapshot_response(fh, name, "text/plain; charset=utf-8",
                                 head=request.method == "HEAD")

    async def delete_traces(request: Request) -> JSONResponse:
        """DELETE .../traces: all of the mapping's trace files; .../traces/{name}: that
        one (404 when the mapping has none of that name). A trace that is on goes on in a
        new file. Audited."""
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return JSONResponse(_NOT_FOUND, status_code=404)
        name = request.path_params.get("name")
        if name is not None and name not in {
                f["name"] for f in await asyncio.to_thread(state.trace_list, m.id)}:
            return JSONResponse(_NOT_FOUND, status_code=404)
        deleted, failed = await state.delete_trace_files(m.id, None if name is None else [name])
        if deleted:
            detail = f"{m.name}/{deleted[0]}" if name is not None else \
                f"{m.name}: {len(deleted)} file(s): {', '.join(deleted)}"
            state.log(f"api: trace file(s) deleted: {detail}")
            state.audit(_client_ip(request), "api_trace_delete", detail, user=_caller(request))
        answer = {"id": m.id, "deleted": deleted,
                  "failed": [{"name": n, "detail": why} for n, why in failed]}
        if name is None or not failed:
            return JSONResponse(answer)
        # one file that could not be deleted (Windows: it is open for a download)
        return JSONResponse({"error": "conflict", "detail": f"{name} can't be deleted now: "
                             f"{failed[0][1]}", **answer}, status_code=409)

    async def start_capture(request: Request) -> Response:
        """POST .../capture {"minutes": n}: trace the mapping for that long from now (a
        capture under way gets the new end), then stop by itself."""
        mid = request.path_params["mid"]
        try:
            body = await request.json()
        except HTTPException:  # a body over the size limit: 413
            raise
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        minutes = body.get("minutes") if isinstance(body, dict) else None
        if isinstance(minutes, bool) or not isinstance(minutes, (int, float)):
            return JSONResponse({"error": "validation", "detail": "minutes: a number from 1 to "
                                 f"{config.CAPTURE_MAX_S // 60} is expected"}, status_code=400)
        try:
            until = await state.captures.begin(mid, minutes * 60, acting_user(request))
        except capture.CaptureRefused as e:
            if e.code == "not_found":
                return JSONResponse(_NOT_FOUND, status_code=404)
            if e.code == "tracing":
                return JSONResponse({"error": "conflict", "detail": "the mapping is traced "
                                     "already (options.trace_both): nothing to time"},
                                    status_code=409)
            return JSONResponse({"error": "validation", "detail": "minutes must be 1 to "
                                 f"{config.CAPTURE_MAX_S // 60}"}, status_code=400)
        except ConfigError as e:
            return _not_saved(e)
        m = state.config.get_mapping(mid)
        name = m.name if m is not None else mid
        detail = f"{name}: {capture.describe(until, minutes * 60)}"
        state.log(f"api: timed capture started: {detail}")
        state.audit(_client_ip(request), "api_trace_capture_start", detail, user=_caller(request))
        return JSONResponse(await _trace_view(m) if m is not None else _NOT_FOUND)

    async def stop_capture(request: Request) -> JSONResponse:
        """DELETE .../capture: end the mapping's timed capture now (`changed`: false when
        it had none). A trace that is on by options.trace_both is not touched."""
        mid = request.path_params["mid"]
        m = state.config.get_mapping(mid)
        if not m:
            return JSONResponse(_NOT_FOUND, status_code=404)
        warning = ""
        try:
            ended = await state.captures.end(mid, user=acting_user(request))
        except ConfigError as e:  # ended, but config.json could not keep it
            ended, warning = True, str(e)
        if ended:
            state.log(f"api: timed capture stopped: {m.name}")
            state.audit(_client_ip(request), "api_trace_capture_stop", m.name,
                        user=_caller(request))
        view = await _trace_view(m)
        view["changed"] = ended
        if warning:
            view["warning"] = warning
        return JSONResponse(view)

    async def import_mappings(request: Request) -> JSONResponse:
        """POST /import: many mappings in one change. The body is a mappings export
        ({"mappings": [...]}, which is also what GET /mappings answers), a whole
        config.json (only its mappings are used) or a classic ser2net.yaml / ser2net.conf.
        ?mode=merge (the default: a mapping with the same id, else the same name, is
        updated, the others added) or replace (the body's mappings replace all of them);
        ?dry_run=true answers what it would do, and why it would be refused, without
        changing anything. A real run is one save: one backup, all or nothing."""
        mode = request.query_params.get("mode", "merge")
        if mode not in importer.MODES:
            return JSONResponse({"error": "invalid_parameter",
                                 "detail": "mode must be merge or replace"}, status_code=400)
        dry = request.query_params.get("dry_run", "false").strip().lower()
        if dry not in _BOOLEANS:
            return JSONResponse({"error": "invalid_parameter",
                                 "detail": "dry_run must be true or false"}, status_code=400)
        raw = await request.body()  # over the route's size limit: 413
        try:
            # parsing is bounded, but a big file takes a moment: not on the event loop
            plan = await asyncio.to_thread(importer.parse_mappings_file, raw, "",
                                           state.data_dir)
        except ConfigError as e:
            return JSONResponse({"error": "invalid_import", "detail": _sendable(str(e))},
                                status_code=400)
        # (they name keys and texts of the file as they are: for the answer and the logs)
        plan.warnings = [_sendable(w) for w in plan.warnings]
        if _token_role(request, state) != "admin":  # (as creating a CAN bus)
            importer.without_can_buses(plan)
            importer.without_bootloader(plan)  # (as a mapping's bootloader settings)
        answer = {"mode": mode, "dry_run": _BOOLEANS[dry], "source": plan.source,
                  "count": len(plan.mappings), "warnings": plan.warnings}
        if plan.can_buses is not None:
            answer["can_buses"] = len(plan.can_buses)
        if plan.bootloader is not None:
            answer["bootloaders"] = plan.bootloader.count()
            answer["bootloaders_left_out"] = plan.bootloader_left_out
        if plan.pools:  # a classic ser2net file's rotators (added unless the name exists)
            answer["pools"] = [dataclasses.asdict(p) for p in plan.pools]
        if _BOOLEANS[dry]:
            rows, problem = await ops.import_preview(state, plan, mode)
            return JSONResponse({**answer, "rows": rows, "summary": ops.import_counts(rows),
                                 "valid": problem is None, "problem": problem, "applied": False})
        try:
            rows, _new, _edit = await ops.import_mappings(state, plan, mode, acting_user(request))
        except ConfigError as e:
            unwritten = isinstance(e, ConfigWriteError)   # (not the body's fault: _not_saved)
            return JSONResponse({**answer, "error": "save_failed" if unwritten else "validation",
                                 "detail": str(e), "applied": False},
                                status_code=500 if unwritten else 400)
        count = ops.import_counts(rows)
        # as the import form logs it (the REST API is English): the warnings stay on record
        warnings = importer.log_lines(plan)
        state.log(f"api: mappings imported ({mode}) from {plan.source}: {count['add']} added, "
                  f"{count['update']} updated, {count['same']} unchanged, {count['remove']} "
                  f"removed, {len(warnings)} warnings")
        for w in warnings:
            state.log(f"api: import warning: {w}")
        state.audit(_client_ip(request), f"api_config_import_{mode}",
                    importer.audit_detail(plan, bootloaders=importer.bootloaders_changed(rows)),
                    user=_caller(request))
        return JSONResponse({**answer, "rows": rows, "summary": count, "valid": True,
                             "problem": None, "applied": True})

    async def list_pools(request: Request) -> JSONResponse:
        return JSONResponse({"pools": ops.pool_rows(state)})

    async def put_pools(request: Request) -> Response:
        """PUT /pools: the body's pools ({"pools": [{"name", "port", "bind_ip",
        "enabled", "rotate"}, ...]}) replace all of them; they listen (or stop) at once."""
        try:
            body = await request.json()
        except HTTPException:  # a body over the size limit: 413
            raise
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_json", "detail": "object expected"},
                                status_code=400)
        try:
            pools = config.pools_from_json(body.get("pools"))
        except _BAD_INPUT as e:
            return JSONResponse({"error": "validation", "detail": str(e)}, status_code=400)
        try:
            warnings = await ops.save_pools(state, pools)
        except ConfigError as e:
            return _not_saved(e)
        shown = ", ".join(f"{p.name} {config.host_port(p.bind_ip, p.port)}"
                          + ("" if p.enabled else " (off)") for p in pools) or "none"
        state.log(f"api: port pools: {shown}")
        state.audit(_client_ip(request), "api_pools", shown, user=_caller(request))
        return JSONResponse({"pools": ops.pool_rows(state),
                             **({"warnings": warnings} if warnings else {})})

    async def metrics(request: Request) -> PlainTextResponse:
        return PlainTextResponse(await metrics_text(state), media_type=METRICS_TYPE)

    async def status(request: Request) -> JSONResponse:
        certificates = [c.view() for c in await state.certwatch.current()]
        return JSONResponse({"mappings": state.supervisor.all_status(),
                             "pools": state.supervisor.pools.status(),
                             "certificates": certificates,
                             "clock_steps": state.clockwatch.steps})

    async def ports(request: Request) -> JSONResponse:
        return JSONResponse({"ports": await state.ports.current()})

    async def health(request: Request) -> JSONResponse:
        out: dict[str, Any] = {"status": "ok", "mappings": len(state.config.mappings)}
        if state.config.can_buses:  # (only with some: the answer of 3.1 otherwise)
            out["can_buses"] = len(state.config.can_buses)
        return JSONResponse(out)

    async def info(request: Request) -> JSONResponse:
        # (1.9.0: this node's name and id, and what the calling token is - its role and
        # scope - which another node's Fleet updates page shows; 1.10.0: "scopes", all of
        # them, where "scope" stays the one a release before 3.6.0 goes by)
        token = getattr(request.state, "api_token", None)
        device = aitokens.of_request(request)   # (3.14.0: its lines and rights, by name)
        return JSONResponse({"version": __version__, "api": API_VERSION,
                             "features": list(API_FEATURES),
                             "preview": list(API_PREVIEW),
                             "name": config.node_label(state.config.admin_ui),
                             "id": state.config.instance_id,
                             "caller": {"role": _token_role(request, state),
                                        "scope": auth.token_scope(token),
                                        "scopes": list(auth.token_scopes(token))
                                        if device is None else [],
                                        **({"assistant_token": aitokens.view(state.config, device)}
                                           if device is not None else {})}})

    specs: dict[str, bytes] = {}   # openapi.json's bytes by the base path it was asked under
    making_spec = asyncio.Lock()

    async def openapi(request: Request) -> Response:
        """GET /openapi.json, for which nobody needs a token. Nothing but the base path
        changes the document, so it is made once for each, in a worker thread (it takes 40 ms
        and more, for which every bridge on the event loop would wait), and kept."""
        base = proxy.base(request)
        if base not in specs:
            async with making_spec:   # (several ask at once: the first makes it for all)
                if base not in specs:
                    made = await asyncio.to_thread(
                        lambda: JSONResponse(openapi_spec(None, base)).body)
                    if len(specs) >= SPECS_KEPT:
                        specs.clear()
                    specs[base] = bytes(made)
        return Response(specs[base], media_type="application/json")

    routes = [
        Route(f"{API_PREFIX}/health", health, methods=["GET"]),
        Route(f"{API_PREFIX}/openapi.json", openapi, methods=["GET"]),
        Route(f"{API_PREFIX}/info", info, methods=["GET"]),
        Route(f"{API_PREFIX}/status", status, methods=["GET"]),
        Route(f"{API_PREFIX}/metrics", metrics, methods=["GET"]),
        Route(f"{API_PREFIX}/import", import_mappings, methods=["POST"],
              max_body_size=importer.MAX_FILE_BYTES),
        Route(f"{API_PREFIX}/ports", ports, methods=["GET"]),
        Route(f"{API_PREFIX}/pools", list_pools, methods=["GET"]),
        Route(f"{API_PREFIX}/pools", put_pools, methods=["PUT"]),
        Route(f"{API_PREFIX}/live-changes", live_changes, methods=["GET"]),
        Route(f"{API_PREFIX}/live-changes/save-default", save_all_default, methods=["POST"],
              max_body_size=LIVE_BODY_MAX),
        Route(f"{API_PREFIX}/live-changes/revert", revert_all, methods=["POST"],
              max_body_size=LIVE_BODY_MAX),
        Route(f"{API_PREFIX}/mappings", list_mappings, methods=["GET"]),
        Route(f"{API_PREFIX}/mappings", create_mapping, methods=["POST"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}", get_mapping, methods=["GET"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}", update_mapping, methods=["PUT"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}", patch_mapping, methods=["PATCH"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}", delete_mapping, methods=["DELETE"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/traces", list_traces, methods=["GET"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/traces", delete_traces, methods=["DELETE"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/traces/{{name}}", get_trace, methods=["GET"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/traces/{{name}}", delete_traces,
              methods=["DELETE"]),
        # (before {action}: "capture", "save-default" and "revert" are not one)
        Route(f"{API_PREFIX}/mappings/{{mid}}/capture", start_capture, methods=["POST"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/capture", stop_capture, methods=["DELETE"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/default", mapping_default, methods=["GET"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/save-default", mapping_save_default,
              methods=["POST"]),
        Route(f"{API_PREFIX}/mappings/{{mid}}/revert", mapping_revert, methods=["POST"]),
        # the desk: what assistant tokens do, and a person's answers (routes/assistants.py)
        *assistants_routes.api_routes(state),
        # the serial line's calls: DTR / RTS, ... (routes/line_calls.py)
        *line_calls.api_routes(state),
        Route(f"{API_PREFIX}/mappings/{{mid}}/{{action}}", mapping_action, methods=["POST"]),
        # the CAN buses (routes/can.py; their stream is a WebSocket of routes/can_stream.py)
        *can_routes.api_routes(state),
        # lending a CAN bus's USB adapter over USB/IP (exclusive mode)
        *can_lend.api_routes(state),
        # the update check (routes/updates.py)
        *updates_routes.api_routes(state),
        # a fleet rollout of an update (routes/rollout.py)
        *rollout_routes.api_routes(state),
        # the Fleet updates page's REST API, and the enrolment of another node's page
        *fleet_routes.api_routes(state),
        # assistant tokens: made and looked after
        *assistant_token_routes.api_routes(state),
        # a mapping's traffic history replayed as a virtual device, /replays (routes/replay.py)
        *replay_routes.api_routes(state),
        # the traffic history's archive destinations (routes/archive.py; before the
        # history's /history/{key})
        *archive_routes.api_routes(state),
        # the traffic history (routes/history.py)
        # (the other nodes' history first: /history/{key} would take /history/overview)
        *history_nodes_routes.api_routes(state),
        *history_routes.api_routes(state),
        # the console's command library, sequences, jobs and file transfers
        *console_routes.api_routes(state),
        # the change history: the configuration's versions, differences, a restore
        *changes_routes.api_routes(state),
        # a board's bootloader environment (profiles, pull, apply, variables, bulk)
        *bootenv_routes.api_routes(state),
    ]
    return [_api_route(r) for r in routes]


# ---------------------------------------------------------------------------
# OpenAPI description
# ---------------------------------------------------------------------------
# The config classes a mapping is made of, by their schema name in the spec
_MAPPING_CLASSES = {
    "Mapping": config.MappingConfig, "SerialSettings": config.SerialSettings,
    "SerialAdvanced": config.SerialAdvanced, "NetworkSettings": config.NetworkSettings,
    "MappingOptions": config.MappingOptions, "MqttSettings": config.MqttSettings,
    "ModbusPoll": config.ModbusPoll, "ModbusPoint": config.ModbusPoint,
    "ContentRule": config.ContentRule,
    "LineAction": config.LineAction,
}
# the values a field may have (what validate() accepts)
_ENUMS = {
    ("MappingConfig", "kind"): config.MAPPING_KINDS,
    ("SerialSettings", "bytesize"): config.BYTESIZES,
    ("SerialSettings", "parity"): config.PARITIES,
    ("SerialSettings", "stopbits"): config.STOPBITS,
    ("SerialSettings", "flowcontrol"): config.FLOWCONTROLS,
    ("SerialSettings", "rts_on_open"): config.LINE_STATES,
    ("SerialSettings", "dtr_on_open"): config.LINE_STATES,
    ("SerialAdvanced", "local_echo"): config.LOCAL_ECHO,
    ("NetworkSettings", "mode"): config.NET_MODES,
    ("NetworkSettings", "protocol"): config.PROTOCOLS,
    ("MappingOptions", "modbus_client_framing"): config.MODBUS_FRAMINGS,
    ("MappingOptions", "modbus_urgent"): config.MODBUS_URGENT,
    ("MqttSettings", "qos"): (0, 1, 2),
    ("MqttSettings", "payload_format"): config.MQTT_FORMATS,
    ("MqttSettings", "line_end"): config.MQTT_LINE_ENDS,
    ("MqttSettings", "value_format"): config.MQTT_VALUE_FORMATS,
    ("MqttSettings", "protocol"): config.MQTT_PROTOCOLS,
    ("ModbusPoint", "fn"): (1, 2, 3, 4),
    ("ModbusPoint", "dtype"): config.MODBUS_DTYPES,
    ("ModbusPoint", "word_order"): config.MODBUS_WORD_ORDERS,
    ("ModbusPoint", "state_class"): ("", *config.HA_STATE_CLASSES),
    ("ContentRule", "match"): config.CONTENT_MATCH_TYPES,
    ("ContentRule", "direction"): config.CONTENT_DIRECTIONS,
}
_NOTES = {
    ("MappingConfig", "id"): "Assigned by the server (1-64 letters, digits or _); "
                             "ignored in a request body.",
    ("MappingConfig", "enabled"): "Run the mapping. Left out of a POST or PUT: true.",
    ("MappingOptions", "trace_until"): "When a timed capture ends (Unix time; 0 = none). "
                                       "Read-only: POST and DELETE /mappings/{mid}/capture "
                                       "change it; a value in a POST, PUT or PATCH body is "
                                       "ignored (the stored one stays).",
    ("MappingConfig", "serial_b"): "The second serial port of a serialbridge mapping.",
    ("MappingConfig", "network"): "The network side of a net mapping.",
    ("SerialSettings", "port"): "The serial device (COM3, /dev/ttyUSB0, ...); required. "
                                "URLs (socket://, rfc2217://, ...) are refused.",
    ("SerialSettings", "match"): "The USB identity (vid, pid, serial_number) the device is "
                                 "found by when its name changes; {} for none.",
    ("SerialAdvanced", "local_echo"): "An RS-485 adapter that returns every byte it sends: "
                                      "auto (a Modbus gateway notices it by itself, any "
                                      "other mapping passes the echo on), on (one copy of "
                                      "what is sent is taken out) or off (there is no echo).",
    ("NetworkSettings", "bind_ip"): "The address a server or udp mapping listens on; "
                                    "0.0.0.0 = every interface.",
    ("NetworkSettings", "allowed_client_ips"): "The clients (IP or CIDR) that may connect; "
                                               "empty = any client.",
    ("NetworkSettings", "read_only"): "Clients only read: nothing they send reaches the device.",
    ("NetworkSettings", "writer_client_ips"): "server / udp: with entries, only clients from "
                                              "these IPs or CIDRs send to the device; the "
                                              "others only receive. Empty = every client.",
    ("NetworkSettings", "open_on_connect"): "server: open the serial port only while a client "
                                            "is connected, and close it port_linger_s seconds "
                                            "after the last one left.",
    ("NetworkSettings", "pool"): "server (no TLS): the name of the port pool (GET /pools) that "
                                 "hands clients to this mapping; \"\" = none.",
    ("NetworkSettings", "remote_targets"): "client: more targets (host:port, [IPv6]:port) "
                                           "tried in order when remote_host:remote_port "
                                           "can't be reached; at most 8.",
    ("NetworkSettings", "failover_return_s"): "client: while the link is on one of "
                                              "remote_targets, try the first target again "
                                              "every this many seconds (5-86400) and move "
                                              "back once it answers; 0 = off.",
    ("MappingOptions", "modbus_holdoff_s"): "Modbus gateway: once a unit gave no reply to "
                                            "three requests in a row, masters' requests for "
                                            "it get exception 0x0B at once for this many "
                                            "seconds (1-600), then the next one asks it "
                                            "again; 0 = off.",
    ("MappingOptions", "modbus_cache_ms"): "Modbus gateway: a master's read (FC1-4) of what "
                                           "was read within this many milliseconds (50-60000) "
                                           "is answered from memory, without the serial line; "
                                           "a write to the unit drops its answers. 0 = off.",
    ("MappingOptions", "modbus_client_framing"): "Modbus gateway: what its masters speak: tcp "
                                                 "(Modbus/TCP), rtu (RTU over TCP: RTU "
                                                 "frames with their CRC) or auto (told for "
                                                 "each connection by its first request).",
    ("MappingOptions", "modbus_urgent"): "Modbus gateway: the requests that go ahead of the "
                                         "others waiting for the line: writes (whatever is "
                                         "not a read, MQTT's too), priority-masters (from "
                                         "priority_client_ips), both; \"\" = none.",
    ("MappingOptions", "pack_gap_ms"): "raw: forward the device's output as one frame once "
                                       "it has sent nothing for this many milliseconds (one "
                                       "datagram per frame over UDP); 0 = off.",
    ("MappingOptions", "pack_delimiter"): "raw: a frame ends with these bytes (\\r \\n \\t "
                                          "\\\\ \\xHH for those bytes); \"\" = none.",
    ("MappingOptions", "pack_max_bytes"): "raw: a frame is sent once it has this many bytes; "
                                          "0 = 4096 while packing is on.",
    ("MappingOptions", "console_replay_kb"): "The web console opens with this many KB of what "
                                             "the device sent last (0-256, 0 = off; API "
                                             "feature console-replay). Not on a Modbus "
                                             "gateway.",
    ("MappingOptions", "break_ms"): "How long a serial BREAK lasts (50-3000): a telnet "
                                    "client's, the console's, a sequence's, POST "
                                    "/mappings/{mid}/break's (API feature break).",
    ("MappingOptions", "line_actions"): "Named patterns on DTR / RTS, such as a board's "
                                        "reset (at most 16, API feature lines): POST "
                                        "/mappings/{mid}/lines plays one. Left out of an "
                                        "answer when there are none.",
    ("LineAction", "name"): "At most 64 characters, no colon; letter case doesn't tell two "
                            "apart.",
    ("LineAction", "steps"): "What is switched, and how long it is held: dtr, rts or break "
                             "with on or off, and times in ms, separated by commas, e.g. "
                             "\"dtr off, rts on, 100 ms, rts off\". Lines before the same time "
                             "switch together; at most 32 steps and 10 s.",
    ("LineAction", "confirm"): "The web console asks before it plays it (REST doesn't).",
    ("MqttSettings", "password"): "Masked as ******** for a viewer token; sent back so in a PUT "
                                  "or PATCH, the stored one stays.",
    ("MqttSettings", "client_key_password"): "The password of an encrypted client_key. "
                                             "Masked as ******** for a viewer token; sent back "
                                             "so in a PUT or PATCH, the stored one stays.",
    ("MqttSettings", "protocol"): "The MQTT version of the broker connection.",
    ("MqttSettings", "clean_start"): "MQTT 5: begin a new session at every connect. false "
                                     "needs a client_id; Sparkplug B always starts clean.",
    ("MqttSettings", "session_expiry_s"): "MQTT 5: seconds the broker keeps the session "
                                          "after the connection ends (0: not at all).",
    ("MqttSettings", "message_expiry_s"): "MQTT 5: seconds after which the broker stops "
                                          "handing out retained data (0: never).",
    ("MqttSettings", "ha_discovery"): "Plain format: retained messages for Home Assistant's "
                                      "MQTT discovery describe the mapping, its Modbus units "
                                      "and points; the units' states are published too.",
    ("MqttSettings", "ha_prefix"): "Home Assistant's discovery prefix.",
    ("ModbusPoint", "unit_of_measurement"): "Home Assistant discovery: the unit shown (°C); "
                                            "\"\": none.",
    ("ModbusPoint", "device_class"): "Home Assistant discovery: the entity's device class "
                                     "(temperature); \"\": none.",
    ("ModbusPoint", "state_class"): "Home Assistant discovery: a sensor's state class, for "
                                    "long-term statistics; \"\": none.",
    ("ModbusPoint", "pulse_ms"): "A writable coil: a write of true from MQTT is followed by "
                                 "a write of false this many milliseconds later (50-600000); "
                                 "null: none.",
    ("ModbusPoint", "safe_value"): "With safe_after_s: the value (true / false for a coil, a "
                                   "number for a register) written to a writable point once "
                                   "the broker, or the Sparkplug primary host, has been away "
                                   "that long; null: none.",
    ("ModbusPoint", "safe_after_s"): "Seconds (1-86400) without the broker, or the Sparkplug "
                                     "primary host, after which safe_value is written; "
                                     "null: none.",
    ("NetworkSettings", "tls_key_password"): "The password of an encrypted tls_key. Masked as "
                                             "******** for a viewer token; sent back so in a "
                                             "PUT or PATCH, the stored one stays.",
    ("MappingOptions", "content_rules"): "Content alerts (at most 20, API feature "
                                         "content-alerts): a match is written to the "
                                         "mapping's log and sent as the notification "
                                         "content_match. Left out of an answer when there "
                                         "are none.",
    ("ContentRule", "name"): "What the notification calls the rule (at most 64 characters); "
                             "\"\" = its pattern.",
    ("ContentRule", "match"): "text: the text as it is; regex: a regular expression (Python "
                              "syntax; refused when it doesn't compile, matches an empty text "
                              "or, new or changed, one search of a test text takes more than "
                              "1 s on this node, twice, or its test can't be finished within "
                              "the 5 s an edit's test may take; a shape that can take very long, such "
                              "as (a+)+, or one whose test search took more than 25 ms gets a "
                              "`warnings` entry; it runs in a process of its own, one search "
                              "reads at most 1024 characters, and a rule with a search over "
                              "100 ms of processor time in three batches within 10 minutes is "
                              "switched off); hex: bytes such as \"02 FF 10\". Text and regex "
                              "are matched line by line (CR or LF ends a line; a line once it "
                              "is complete, and after a pause without new traffic: 1 s for "
                              "what the device sends, such as a prompt, 5 s for what is sent "
                              "to it) in the mapping's console_encoding, hex in the raw bytes.",
    ("ContentRule", "disabled_reason"): "Why and when ser2netweb switched the rule off "
                                        "(enabled false; notification content_rule_off). "
                                        "Cleared when the rule is enabled again.",
    ("ContentRule", "pattern"): "At most 256 characters (hex: at most 64 bytes, written in "
                                "at most 320 characters).",
    ("ContentRule", "direction"): "from_device: what the device sends; to_device: what is "
                                  "sent to it (a serialbridge mapping: what port A / port B "
                                  "sends); both.",
    ("ContentRule", "min_interval_s"): "At most one notification of the rule per this many "
                                       "seconds (1-86400); the matches in between are counted "
                                       "in the next one (more_matches).",
}
# what the save-default and revert calls do (a mapping's; the CAN bus's alike)
LIVE_SAVE_TEXT = (
    "The live settings become the default (config.json, with a backup): a restart runs them. "
    "Also for an id deleted live (it is then deleted from config.json, and its log and "
    "trace files with it) and one added live. 409 when the default would clash with "
    "another one's default that is not saved (e.g. a port the other one's default still "
    "uses): save that one too, or all (POST /live-changes/save-default).")
LIVE_REVERT_TEXT = (
    "The default (config.json) becomes the live settings again, and what runs follows at "
    "once; one deleted live comes back, one added live is deleted (with its files). "
    "config.json is not written. 409 when the default would clash with another one's live "
    "settings: put that one back too, or all (POST /live-changes/revert).")
_ENUMS.update(can_openapi.ENUMS)
_NOTES.update(can_openapi.NOTES)
# fields the server sets: what a request body has for them is ignored
_READ_ONLY = {("MappingOptions", "trace_until")}
_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean"}


def _field_schema(cls: type, f: dataclasses.Field, hint: Any) -> dict:
    """The schema of one config dataclass field: a $ref for a nested config class, else
    its JSON type with the default, the allowed values and a note where there are any."""
    if dataclasses.is_dataclass(hint):
        return {"$ref": f"#/components/schemas/{_schema_name(hint)}"}
    nullable = hint is typing.Any  # (a point's safe_value: true / false or a number)
    options = typing.get_args(hint)
    if type(None) in options and len(options) == 2:  # Optional[...]: null = not set
        hint = next(o for o in options if o is not type(None))
        nullable = True
    origin = typing.get_origin(hint)
    if nullable:
        out: dict = ({} if hint is typing.Any else {"type": "array", "items": {}}
                     if hint is list else {"type": _JSON_TYPES.get(hint, "string")})
        out["nullable"] = True
    elif origin is list:
        (item,) = typing.get_args(hint)
        items = ({"$ref": f"#/components/schemas/{_schema_name(item)}"}
                 if dataclasses.is_dataclass(item) else {"type": _JSON_TYPES.get(item, "string")})
        out = {"type": "array", "items": items}
    elif origin is dict or hint is dict:
        out = {"type": "object", "additionalProperties": True}
    else:
        out = {"type": _JSON_TYPES.get(hint, "string")}
    if f.default is not dataclasses.MISSING:
        out["default"] = f.default
    elif f.default_factory is not dataclasses.MISSING:
        out["default"] = f.default_factory()
    if (cls.__name__, f.name) in _ENUMS:
        out["enum"] = list(_ENUMS[cls.__name__, f.name])
    if (cls.__name__, f.name) in _NOTES:
        out["description"] = _NOTES[cls.__name__, f.name]
    if (cls.__name__, f.name) in _READ_ONLY:
        out["readOnly"] = True
    return out


def _schema_name(cls: object) -> str:
    return next(name for name, c in {**_MAPPING_CLASSES, **can_openapi.CAN_CLASSES}.items()
                if c is cls)


def mapping_schemas() -> dict:
    """The schemas of a mapping and its parts, made from the config dataclasses, so the
    spec names every field with its type and default. Open (additionalProperties): a
    field added later must not break a client generated from an older spec."""
    out = {}
    for name, cls in _MAPPING_CLASSES.items():
        hints = typing.get_type_hints(cls)
        # id: below; input_notes: what reading it noted, never part of the JSON (to_dict)
        props = {f.name: _field_schema(cls, f, hints[f.name]) for f in dataclasses.fields(cls)
                 if not (cls is config.MappingConfig and f.name in ("id", "input_notes"))}
        if cls is config.MappingConfig:
            props["id"] = {"type": "string", "readOnly": True,
                           "description": _NOTES["MappingConfig", "id"]}
            props["warnings"] = {"type": "array", "items": {"type": "string"}, "readOnly": True,
                                 "description": "In the answer to a create / update, when "
                                                "there are any: keys that are no setting "
                                                "(ignored) and settings that do nothing."}
            props["status"] = {"allOf": [{"$ref": "#/components/schemas/MappingStatus"}],
                               "readOnly": True, "nullable": True,
                               "description": "Live state (null: the mapping has no runner)."}
            props["live_change"] = LIVE_CHANGE_FIELD
            props["saved"] = SAVED_FIELD
        out[name] = {"type": "object", "properties": props, "additionalProperties": True}
    out["Mapping"]["description"] = (
        "A serial<->network (kind net) or serial<->serial (kind serialbridge) mapping. In a "
        "POST or PUT, every field left out gets the default shown here (PUT replaces the "
        "whole mapping); PATCH changes only the fields it names. A value may be sent as text "
        "(\"9600\", \"false\"); one that is not of the setting's type is refused (400). "
        "The MQTT topics and payloads, the Modbus point keys and the Sparkplug B model: "
        "docs/MODBUS-MQTT.md in the source tree.")
    out["MqttSettings"]["description"] = (
        "A mapping's MQTT connection: what it publishes and takes on which topic, and the "
        "Sparkplug B model, in docs/MODBUS-MQTT.md.")
    out["ModbusPoint"]["description"] = (
        "A Modbus point polled (and written) by a gateway mapping: address 0-based, the "
        "types, word orders and limits in docs/MODBUS-MQTT.md.")
    return out


# the fields every mapping and CAN bus answer has since 1.7.0 (ser2netweb/live.py)
LIVE_CHANGE_FIELD = {
    "type": "string", "nullable": True, "enum": ["changed", "added", None], "readOnly": True,
    "description": "How the live settings differ from the default (config.json, what the next "
                   "start runs): null - not at all; changed; added - it exists live only "
                   "(\"removed\": deleted live, in GET /live-changes and the answer of a "
                   "DELETE). A change through the API is live until POST .../save-default."}
SAVED_FIELD = {"type": "boolean", "readOnly": True,
               "description": "In the answer to a change: whether it was saved as default "
                              "(config.json). false: it is live, and a restart of ser2netweb "
                              "drops it unless POST .../save-default keeps it."}
_LIVE_ROW = {"type": "object", "properties": {
    "id": {"type": "string"}, "name": {"type": "string"},
    "change": {"type": "string", "nullable": True, "enum": ["changed", "added", "removed", None],
               "description": "live: the live change (changed, added, removed); a save or "
                              "revert: the one it had (null: none, nothing done)"}}}


def live_schemas() -> dict:
    """The schemas of the live and default settings' calls (1.7.0)."""
    return {
        "LiveChanges": {"type": "object", "properties": {
            "count": {"type": "integer", "description": "mappings and CAN buses whose live "
                                                       "settings differ from the default"},
            "mappings": {"type": "array", "items": _LIVE_ROW},
            "can_buses": {"type": "array", "items": _LIVE_ROW}}},
        "LiveResult": {"type": "object", "properties": {
            "id": {"type": "string"}, "name": {"type": "string"},
            "change": {"type": "string", "nullable": True,
                       "enum": ["changed", "added", "removed", None],
                       "description": "the live change it had (null: none, nothing done)"},
            "saved": {"type": "boolean", "description": "config.json was written"},
            "live_change": {"type": "string", "nullable": True,
                            "description": "its live change now (null after a save or a "
                                           "revert)"},
            "warnings": {"type": "array", "items": {"type": "string"},
                         "description": "a revert: what was put back but did not start"}}},
        "LiveOutcome": {"type": "object", "properties": {
            "saved": {"type": "boolean", "description": "config.json was written"},
            "count": {"type": "integer", "description": "mappings and CAN buses done"},
            "live_changes": {"type": "integer", "description": "live changes left"},
            "mappings": {"type": "array", "items": _LIVE_ROW},
            "can_buses": {"type": "array", "items": _LIVE_ROW},
            "warnings": {"type": "array", "items": {"type": "string"}}}},
        "LiveIds": {"type": "object", "properties": {
            "mappings": {"type": "array", "nullable": True, "items": {"type": "string"},
                         "description": "these mappings (null: every one with a live "
                                        "change; left out: none)"},
            "can_buses": {"type": "array", "nullable": True, "items": {"type": "string"},
                          "description": "these CAN buses (null: every one with a live "
                                         "change; left out: none). An admin token only."}},
            "description": "No body (or {}): every live change. Another key: 400. A "
                           "token other than an admin's never takes a CAN bus: 403 when one "
                           "has a live change and the body does not leave them out."},
    }


def _json(schema_ref: str, description: str) -> dict:
    return {"description": description, "content": {"application/json": {
        "schema": {"$ref": f"#/components/schemas/{schema_ref}"}}}}


def openapi_spec(admin: AdminUI | None, base: str = "") -> dict:
    """The OpenAPI 3.0 description of the REST API, written by hand (Starlette has no
    auto-generation) except for the mapping schemas (mapping_schemas). Every route in
    build_api_routes is in it (tests/web/test_rest_patch.py checks). `base`: the path prefix
    the request came under (ser2netweb/web/proxy.py), the only thing it may depend on: GET
    /openapi.json makes it once for each."""
    schemas = mapping_schemas()
    schemas.update(can_openapi.schemas(_field_schema))
    schemas.update(can_lend.openapi_schemas())
    schemas.update(updates_routes.openapi_schemas())
    schemas.update(rollout_routes.openapi_schemas())
    schemas.update(fleet_routes.openapi_schemas())
    schemas.update(assistant_token_routes.openapi_schemas())
    schemas.update(replay_routes.openapi_schemas())
    schemas.update(history_routes.openapi_schemas())
    schemas.update(archive_routes.openapi_schemas())
    schemas.update(console_routes.openapi_schemas())
    schemas.update(assistants_routes.openapi_schemas())
    schemas.update(line_calls.openapi_schemas())
    schemas.update(changes_routes.openapi_schemas())
    schemas.update(bootenv_routes.openapi_schemas())
    schemas.update(history_nodes_routes.openapi_schemas())
    schemas.update(live_schemas())
    schemas.update({
        "MappingStatus": {"type": "object", "additionalProperties": True, "properties": {
            "state": {"type": "string",
                      "description": "stopped, running, reconnecting, device-missing or error"},
            "waiting": {"type": "boolean",
                        "description": "open_on_connect: the serial port is closed until a "
                                       "client connects; the state is running, or "
                                       "device-missing / reconnecting (with last_error) "
                                       "when the last open failed"},
            "link_target": {"type": "string",
                            "description": "connect-out: the target the link is on, or the "
                                           "one being tried (host:port)"},
            "device": {"type": "string"},
            "client_count": {"type": "integer"},
            "clients": {"type": "array", "items": {"type": "object", "properties": {
                "peer": {"type": "string"},
                "duration": {"type": "string", "description": "connected for (text)"},
                "connected_s": {"type": "integer", "description": "connected for (seconds)"},
                "priority": {"type": "boolean"},
                "listen_only": {"type": "boolean",
                                "description": "not one of writer_client_ips: what it sends "
                                               "is dropped"}}}},
            "bytes_in": {"type": "integer", "description": "read from the serial device"},
            "echo": {"type": "boolean", "nullable": True,
                     "description": "the serial adapter returns what is sent, and that echo is "
                                    "left out (serial.advanced.local_echo; a Modbus gateway "
                                    "also notices it by itself). null: not known"},
            "bytes_out": {"type": "integer", "description": "written to the serial device"},
            "bytes_dropped": {"type": "integer"},
            "reconnects": {"type": "integer"},
            "dropped_clients": {"type": "integer"},
            "queue_overflows": {"type": "integer"},
            "last_error": {"type": "string"},
            "trace_error": {"type": "string",
                            "description": "why the trace is not written now (\"\": it is)"},
            "last_rx": {"type": "number", "nullable": True,
                        "description": "when the device last sent something (Unix time)"},
            "rx_idle_s": {"type": "number", "nullable": True,
                          "description": "how long the device has sent nothing"},
            "reply_wait_s": {"type": "number", "nullable": True,
                             "description": "how long what was sent to it has had no answer"},
            "mqtt": {"type": "object", "additionalProperties": True, "description": (
                "The MQTT connection while the mapping runs ({}: MQTT off): state "
                "(connecting, connected, down, off), broker, since, error, dropped, "
                "protocol (3.1.1 or 5); with MQTT 5 also reason_code (the broker's reason "
                "code for refusing or ending the connection, else null) and rejected "
                "(publications the broker refused).")},
            "units": {"type": "array", "items": {"type": "object",
                                                 "additionalProperties": True},
                      "description": (
                "A Modbus gateway's polled units: unit, state (unknown, online, offline), "
                "cause (no reply or port down), since (Unix time), errors (failed point "
                "reads). With modbus_holdoff_s also held_until (Unix time while the unit's "
                "requests are answered 0x0B at once, else null) and held_requests (how many "
                "were), and the units that only masters ask and that have answered once, with "
                "polled false and the state online or held-off.")},
            "bus": {"type": "object", "additionalProperties": True, "description": (
                "A Modbus gateway's line while it runs ({}: another mapping): since (Unix "
                "time of the first count), busy_percent (of the last minute), busy_s (in "
                "all), units: per unit on the line that has answered (unit null: the others "
                "together) requests, ok, exceptions (code -> how many), no_reply, damaged, "
                "late, last_ms, mean_ms and times (count, sum_s and buckets: how many took at "
                "most 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1 and 5 s); wait_ms and "
                "wait_max_ms, how long requests waited for their turn in the last minute "
                "(the median and the longest; null: there were none); with "
                "modbus_cache_ms also from_memory, how many reads were answered from "
                "memory.")},
            "safe": {"type": "object", "additionalProperties": True, "description": (
                "A Modbus gateway whose points have a safe value ({}: none): state (ok, "
                "waiting: the broker or the Sparkplug primary host is away, applied: every "
                "safe value is written), watching (broker or primary host), since, and "
                "points: name, value, after_s, written (Unix time, null: not yet), "
                "error.")}}},
        "MappingList": {"type": "object", "properties": {
            "mappings": {"type": "array", "items": {"$ref": "#/components/schemas/Mapping"}}}},
        "StatusMap": {"type": "object", "properties": {
            "mappings": {
                "type": "object", "description": "mapping id -> its live state",
                "additionalProperties": {"$ref": "#/components/schemas/MappingStatus"}},
            "pools": {
                "type": "object", "description": "name -> state of each port pool that runs",
                "additionalProperties": {"$ref": "#/components/schemas/PortPoolStatus"}},
            "clock_steps": {"type": "integer",
                            "description": "steps of the system clock of 1 s or more seen "
                                           "since the start"},
            "certificates": {
                "type": "array", "description": "the TLS certificates in use: the admin UI's "
                                                "and each enabled TLS mapping's (read at "
                                                "most every 5 minutes)",
                "items": {"type": "object", "properties": {
                    "use": {"type": "string", "enum": ["admin", "mapping"]},
                    "id": {"type": "string", "description": "the mapping (use mapping)"},
                    "mapping": {"type": "string", "description": "its name"},
                    "path": {"type": "string"},
                    "subject": {"type": "string"},
                    "not_after": {"type": "number", "description": "its end (Unix time)"},
                    "days_left": {"type": "integer",
                                  "description": "whole days left (negative: ended)"},
                    "state": {"type": "string", "enum": [
                        "valid", "expiring", "expired", "not_yet_valid", "unreadable"]},
                    "detail": {"type": "string",
                               "description": "why it is unreadable"}}}}}},
        "PortPool": {"type": "object", "required": ["name", "port"], "properties": {
            "name": {"type": "string", "description": "1-64 letters, digits, '-', '_' or '.'; "
                                                      "mappings join with network.pool"},
            "bind_ip": {"type": "string", "default": "0.0.0.0",
                        "description": "the address it listens on"},
            "port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "enabled": {"type": "boolean", "default": True},
            "rotate": {"type": "boolean", "default": False,
                       "description": "begin after the mapping that got the last client "
                                      "(classic ser2net's rotator) instead of at the first"}}},
        "PortPoolStatus": {"allOf": [{"$ref": "#/components/schemas/PortPool"}, {
            "type": "object", "properties": {
                "state": {"type": "string", "description": "listening, error (its address "
                                                           "can't be taken; tried again) or "
                                                           "stopped"},
                "last_error": {"type": "string"},
                "members": {"type": "array", "description": "its mappings, in the order "
                                                            "clients are handed to them",
                            "items": {"type": "object", "properties": {
                                "id": {"type": "string"}, "name": {"type": "string"},
                                "state": {"type": "string"}, "clients": {"type": "integer"},
                                "max_connections": {"type": "integer"}}}},
                "busy": {"type": "integer", "description": "members that take no client now"},
                "handed": {"type": "integer", "description": "clients handed to a member"},
                "refused": {"type": "integer",
                            "description": "clients turned away: no member was free"},
                "last_refused": {"type": "integer",
                                 "description": "Unix time of the last refusal (0: none)"}}}]},
        "PortPoolList": {"type": "object", "properties": {
            "pools": {"type": "array", "items": {"$ref": "#/components/schemas/PortPoolStatus"}},
            "warnings": {"type": "array", "items": {"type": "string"}, "description": (
                "PUT only, when there are any: a pool that listens more widely than a "
                "member mapping's own port (clients reach that mapping through the pool "
                "from where it otherwise takes none); saved all the same")}}},
        "PortPoolsBody": {"type": "object", "required": ["pools"], "properties": {"pools": {
            "type": "array", "items": {"$ref": "#/components/schemas/PortPool"}}}},
        "PortList": {"type": "object", "properties": {"ports": {
            "type": "array", "items": {"type": "object", "additionalProperties": True}}}},
        "Health": {"type": "object", "properties": {"status": {"type": "string"},
                                                    "mappings": {"type": "integer"}}},
        "ActionResult": {"type": "object", "properties": {
            "id": {"type": "string"}, "action": {"type": "string"},
            "status": {"allOf": [{"$ref": "#/components/schemas/MappingStatus"}],
                       "nullable": True},
            "changed": {"type": "boolean",
                        "description": "false: it ran (or was stopped) already"},
            "saved": SAVED_FIELD,
            "live_change": LIVE_CHANGE_FIELD,
            "warning": {"type": "string",
                        "description": "not sent since 3.4.0, where a start or stop is live "
                                       "and writes nothing to config.json (before: a stop "
                                       "that config.json could not keep)"}}},
        "Info": {"type": "object", "properties": {
            "version": {"type": "string", "description": "ser2netweb's version"},
            "api": {"type": "string", "description": "this API's version (info.version)"},
            "features": {"type": "array", "items": {"type": "string"},
                         "description": "what it offers beyond 1.0.0"},
            "preview": {"type": "array", "items": {"type": "string"},
                        "description": "those of the features that are a preview: they work "
                                       "and are tested, and may still change (1.10.0)"},
            "name": {"type": "string", "description": "this node's name (API 1.9.0)"},
            "id": {"type": "string", "description": "this node's id (instance_id; 1.9.0)"},
            "caller": {"type": "object", "description": "the calling token (1.9.0): its "
                                                        "role and scope (\"\" for none)",
                       "properties": {"role": {"type": "string"},
                                      "scope": {"type": "string"},
                                      "assistant_token": {
                                          "type": "object", "additionalProperties": True,
                                          "description": "only for an assistant token (3.14.0): "
                                                         "its name, lines, rights and end "
                                                         "times"}}}}},
        "Deleted": {"type": "object", "properties": {
            "deleted": {"type": "string"}, "saved": SAVED_FIELD,
            "live_change": {**LIVE_CHANGE_FIELD, "enum": ["removed", None],
                            "description": "removed: config.json still has it (a restart "
                                           "brings it back unless POST "
                                           ".../save-default deletes it there too); null: "
                                           "it existed live only"}}},
        "TraceList": {"type": "object", "properties": {
            "id": {"type": "string", "description": "the mapping"},
            "tracing": {"type": "boolean", "description": "its traffic is traced now"},
            "file": {"type": "string", "nullable": True,
                     "description": "the trace file written now (null: none)"},
            "capture_until": {"type": "number", "nullable": True,
                              "description": "when its timed capture ends (Unix time; null: "
                                             "no timed capture)"},
            "changed": {"type": "boolean",
                        "description": "DELETE .../capture: a capture was ended"},
            "warning": {"type": "string",
                        "description": "DELETE .../capture: ended, but config.json could "
                                       "not keep it"},
            "traces": {"type": "array", "description": "newest first", "items": {
                "type": "object", "properties": {
                    "name": {"type": "string"},
                    "size": {"type": "integer", "description": "bytes"},
                    "time": {"type": "number",
                             "description": "last written (Unix time)"}}}}}},
        "TracesDeleted": {"type": "object", "properties": {
            "id": {"type": "string"},
            "deleted": {"type": "array", "items": {"type": "string"}},
            "failed": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "detail": {"type": "string"}}}}}},
        "Capture": {"type": "object", "required": ["minutes"], "properties": {
            "minutes": {"type": "number", "minimum": 1, "maximum": config.CAPTURE_MAX_S // 60,
                        "description": "how long from now (15, 60 and 1440 are what the "
                                       "web UI offers)"}}},
        "ImportResult": {"type": "object", "additionalProperties": True, "properties": {
            "mode": {"type": "string", "enum": list(importer.MODES)},
            "dry_run": {"type": "boolean"},
            "source": {"type": "string", "description": "what the body was"},
            "count": {"type": "integer", "description": "mappings in the body"},
            "can_buses": {"type": "integer", "description": "CAN buses in the body (only "
                          "when it has can_buses; an admin token's import only)"},
            "bootloaders": {"type": "integer", "description": "(1.12.0) mappings of the body "
                            "with a bootloader — a board or a default environment in its "
                            "`bootenv` (only when the body speaks about bootloaders)"},
            "bootloaders_left_out": {"type": "boolean", "description": "(1.12.0) the body "
                                     "speaks about bootloaders, and they are left out: only "
                                     "an admin token imports them (a warning says so when "
                                     "the body has a board or a default environment for one "
                                     "of its mappings; with none at all there is nothing "
                                     "to say)"},
            "warnings": {"type": "array", "items": {"type": "string"}},
            "pools": {"type": "array", "items": {"$ref": "#/components/schemas/PortPool"},
                      "description": "the port pools a classic ser2net file's rotators "
                                     "become (only when it has some): added unless a pool "
                                     "of that name exists"},
            "rows": {"type": "array", "items": {"type": "object", "properties": {
                "name": {"type": "string"}, "kind": {"type": "string"},
                "action": {"type": "string", "enum": ["add", "update", "same", "remove"]},
                "target": {"type": "string", "description": "the mapping it updates"},
                "can": {"type": "boolean", "description": "the row is a CAN bus's"},
                "bootloader": {"type": "object", "description": (
                    "(1.12.0) a mapping of the body: its bootloader after the import (not "
                    "in a removed mapping's or a CAN bus's row)"), "properties": {
                    "type": {"type": "string", "enum": ["none", "uboot", "custom"]},
                    "profile": {"type": "string",
                                "description": "its default environment's profile, \"\" "
                                               "for none"},
                    "from": {"type": "string", "enum": ["file", "kept", "left", "none"],
                             "description": "file: the body's, as it has it (no board "
                                            "there: none; no default environment there: "
                                            "none); kept: the body says nothing about "
                                            "bootloaders, the mapping's own stays; left: "
                                            "the body's is left out (not an admin token); "
                                            "none: a new mapping the body says nothing "
                                            "about"},
                    "left_out": {"type": "array", "items": {"type": "string",
                                                            "enum": ["board", "default"]},
                                 "description": "the body's parts for this mapping that "
                                                "can't be used here (a note says why): "
                                                "that part stays as it is stored"},
                    "changed": {"type": "boolean",
                                "description": "the import changes the stored board or "
                                               "default environment"},
                    "secrets_missing": {"type": "array", "items": {"type": "string"},
                                        "description": "the board's secret fields "
                                                       "(credentials) the body's had set "
                                                       "and that stay empty: secrets are "
                                                       "never imported"}}}}}},
            "summary": {"type": "object", "additionalProperties": {"type": "integer"}},
            "valid": {"type": "boolean", "description": "the result can be saved"},
            "problem": {"type": "string", "nullable": True,
                        "description": "why the result can't be saved"},
            "applied": {"type": "boolean"}}},
        "MergePatch": {"type": "object", "additionalProperties": True, "description": (
            "An RFC 7396 JSON merge patch on a Mapping: an object merges into the stored "
            "one, a list or a value replaces it, null resets the field to its default.")},
        "Error": {"type": "object", "required": ["error"], "properties": {
            "error": {"type": "string", "description": "a machine-readable code"},
            "detail": {"type": "string", "description": "what is wrong (English)"},
            "holder": {"type": "string", "description": "an assistant token's call (3.14.0): who "
                                                        "has the line"},
            "retry_s": {"type": "number", "description": "... when to try again"},
            "approval": {"type": "string", "description": "... the id of what a person is "
                                                          "asked (waiting)"},
            "left_s": {"type": "number", "description": "... how long they still have to "
                                                        "answer"},
            "sent": {"type": "boolean", "description": "true: something went out before the "
                                                       "call failed or was ended"}}},
    })
    responses = {
        "BadRequest": _json("Error", "The request is not valid: a body that is not a JSON "
                                     "object or is nested more than "
                                     f"{importer.MAX_DEPTH} levels deep (invalid_json), a "
                                     "mapping or an import result that is not valid, text "
                                     "with half a surrogate pair (\\ud83d without its other "
                                     "half, also in a key) or a mapping that can't be "
                                     "started, e.g. on a serial port another one uses "
                                     "(validation), "
                                     "an unknown action "
                                     "(unknown_action) or query value (invalid_parameter), a "
                                     "body that is nothing importable (invalid_import). An "
                                     "assistant token's action (3.14.0) that a person has to look "
                                     "at first and that is too long for that (too_long)."),
        "Unauthorized": _json("Error", "No token, a wrong or expired one (unauthorized), or no API "
                                       "token configured (api_token_not_configured)."),
        "Forbidden": _json("Error", "The token's role may only read (forbidden); trace files "
                                    "and the CAN timelines are for operator and admin tokens "
                                    "only; a CAN job, capture, replay or timeline is changed "
                                    "by its owner's or an admin token. An assistant token "
                                    "(3.14.0): a line or call that isn't its own (forbidden), "
                                    "paused, no_right, act_ended, denied (a person said no) or "
                                    "revoked."),
        "Conflict": _json("Error", "Not possible as things are (conflict): a timed capture "
                                   "of a mapping that is traced already; a trace file that "
                                   "can't be deleted now; a CAN bus that is not running, "
                                   "a lock somebody else holds, an adapter that can't do "
                                   "it (`reason`: the CAN code); a CAN bus's adapter that "
                                   "is lent to someone else or can't be lent now. A device "
                                   "token's action (3.14.0): a person is asked and hasn't "
                                   "answered yet (waiting: the same call again goes on "
                                   "waiting), a person took the line over (taken_over), "
                                   "keeps the assistants off it (kept_off), somebody else "
                                   "has it (reserved, in_use) or it is connected to "
                                   "something else now (changed), or half a command that was "
                                   "cut off stands at the device's prompt (unfinished: said "
                                   "once, `detail` has how to clear it). A call under way that is "
                                   "ended for one of these, or because its token may no "
                                   "longer (403), is answered the same way: `sent` is true "
                                   "when something went out before (`sent_bytes`: how much, "
                                   "when an exchange was cut off in the middle), and what the "
                                   "device said is left out."),
        "NotFound": _json("Error", "No mapping (or CAN bus, or periodic frame) has this id "
                                   "(not_found)."),
        "UnsupportedMediaType": _json("Error", "The body is not application/json "
                                               "(unsupported_media_type)."),
        "TooManyRequests": _json("Error", "Too many failed attempts from this address or for "
                                          "this user name, or too many at the same time "
                                          "(too_many_attempts, busy): wait a few minutes."),
        "HistoryBusy": {**_json("Error", "Too many traffic history reads or downloads run "
                                         "now, the caller's own or everybody's (busy): try "
                                         "again after Retry-After seconds."),
                        "headers": {"Retry-After": {"description": "seconds to wait",
                                                    "schema": {"type": "integer"}}}},
        "InsufficientStorage": _json("Error", "No room on the data disk for what the call "
                                              "makes (insufficient_storage): a traffic "
                                              "history download in BLF."),
        "TooLarge": {"description": "The request body is larger than the server accepts.",
                     "content": {"text/plain": {"schema": {"type": "string"}}}},
        "ReplyTooLarge": _json("Error", "The other node's answer is larger than this node "
                                        "takes (too_large): ask for less (limit)."),
        "Unavailable": _json("Error", "What the call needs is not there (unavailable: a "
                                      "traffic history download in BLF without python-can; "
                                      "old_node: the node runs a version before 3.6.0, "
                                      "\"history needs 3.6 on <node>\")."),
        "BadGateway": _json("Error", "The node the call is passed on to does not answer, or "
                                     "its answer can't be used (unreachable)."),
        "SetupIncomplete": _json("Error", "The first-run setup is not done yet "
                                          "(setup_incomplete)."),
        "PreconditionFailed": _json("Error", "If-Match names another revision of the mapping "
                                             "or assistant token (precondition_failed): GET it "
                                             "again."),
        "RegexTooSlow": _json("Error", "The regex took too long on the device's answer "
                                       "(regex); the bytes were sent (`sent`)."),
        "NoReply": _json("Error", "The device sent nothing in time (no_reply)."),
        "TooManyCalls": _json("Error", "Too many calls wait for a device now (limit)."),
        "LiveConflict": _json("Error", "The live settings can't be saved as default, or put "
                                       "back to default, alone (conflict): the result would "
                                       "clash with another mapping's or CAN bus's version "
                                       "that the call leaves out (the detail names it): take "
                                       "it too, or all."),
        "SaveFailed": _json("Error", "config.json could not be written (save_failed): "
                                     "nothing changed."),
    }

    def ref(name: str) -> dict:
        return {"$ref": f"#/components/responses/{name}"}

    def op(summary: str, ok: tuple[str, str, str], *errors: str, write: bool = False,
           body: dict | None = None, description: str = "", parameters: list[dict] | None = None,
           operator: bool = False) -> dict:
        """One operation: its 2xx answer, the errors it can give, and the token errors
        every authenticated call can (403 for a call that changes something, or
        `operator`: one only operator and admin tokens may make)."""
        resp = {ok[0]: _json(ok[1], ok[2])}
        for name in errors:
            code = {"BadRequest": "400", "NotFound": "404", "Conflict": "409",
                    "LiveConflict": "409", "PreconditionFailed": "412",
                    "TooLarge": "413", "SaveFailed": "500"}[name]
            resp[code] = ref(name)
        resp["401"] = ref("Unauthorized")
        if write or operator:
            resp["403"] = ref("Forbidden")
        resp["503"] = ref("SetupIncomplete")
        out = {"summary": summary, "security": bearer, "responses": resp}
        if description:
            out["description"] = description
        if body is not None:
            out["requestBody"] = body
        if parameters:
            out["parameters"] = parameters
        return out

    def mapping_body(schema: str = "Mapping", types: tuple[str, ...] = ("application/json",),
                     ) -> dict:
        return {"required": True, "content": {
            t: {"schema": {"$ref": f"#/components/schemas/{schema}"}} for t in types}}

    bearer: list[dict[str, list[str]]] = [{"bearerAuth": []}]
    mid = {"name": "mid", "in": "path", "required": True, "schema": {"type": "string"}}
    if_match = {"name": "If-Match", "in": "header", "required": False,
                "schema": {"type": "string"},
                "description": "The ETag a GET returned (or *): change the mapping only if it "
                               "is still at that revision, else 412."}
    return {
        "openapi": "3.0.3",
        "info": {
            "title": "ser2netweb REST API",
            "version": API_VERSION,
            "description": "Manage serial<->network mappings, CAN buses, status and ports. "
                           "Authenticate with `Authorization: Bearer <token>` "
                           "(generate the token in Settings). A token with the viewer role "
                           "may only read; operator and admin tokens may also change. "
                           "An assistant token (3.14.0) reaches only its own lines, and there "
                           "only what its rights allow: the lines' configuration (secrets "
                           "masked) and status, their traffic history, sending "
                           "(exchange, CAN frames), DTR / RTS and BREAK, the saved commands "
                           "and sequences with the jobs it started, restart; and POST /mcp. "
                           "GET /info says which (`caller.assistant_token`). Everything else "
                           "answers 403. "
                           "Messages are in English.",
        },
        "servers": [{"url": base + API_PREFIX}],
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"},
            },
            "schemas": schemas,
            "responses": responses,
        },
        "security": bearer,
        "paths": {
            "/health": {"get": {"summary": "Liveness probe (no auth)", "security": [],
                                "responses": {"200": _json("Health", "ok")}}},
            "/openapi.json": {"get": {"summary": "This description (no auth)", "security": [],
                                      "responses": {"200": {
                                          "description": "the OpenAPI 3.0 document",
                                          "content": {"application/json": {
                                              "schema": {"type": "object"}}}}}}},
            "/info": {"get": op("Software and API version, API features",
                                ("200", "Info", "version, api, features"),
                                description="`version`: ser2netweb's version; `api`: this API's "
                                            "version (info.version here); `features`: what it "
                                            "offers beyond 1.0.0 (`warnings` and `changed` in "
                                            "create / update / action answers, `if-match` on "
                                            "PUT / DELETE, `traces`: the trace file calls, "
                                            "`capture`: timed capture, `pools`: the port "
                                            "pool calls, `can-lend`: lending a CAN bus's "
                                            "USB adapter over USB/IP, `can-record`: a CAN "
                                            "bus's recordings, captures, replays and the "
                                            "serial + CAN timelines, `updates`: the update "
                                            "check, GET / POST /updates, `update-install`: "
                                            "`install` in GET /updates and "
                                            "POST /updates/install, `update-auto`: "
                                            "`install.auto` in GET /updates and "
                                            "POST /updates/approve, `update-rollout`: "
                                            "GET / POST /updates/rollout and "
                                            "POST /updates/rollout/stop, `live-settings`: "
                                            "the changes of mappings and CAN buses are live "
                                            "until saved as default: `live_change` and "
                                            "`saved` in their answers, /live-changes, "
                                            ".../default, .../save-default, .../revert, "
                                            "`If-Match` on PATCH, `update-rings`: "
                                            "`install.auto.ring` in GET /updates, the auto "
                                            "state waiting-ring, `fleet` (1.9.0): the Fleet "
                                            "updates page's /fleet/... calls, tokens with a "
                                            "scope, `ring` in GET /updates in every mode, "
                                            "`name`, `id` and `caller` here, "
                                            "`history-replay` (1.10.0): POST "
                                            "/history/{key}/replay and /replays, "
                                            "`traffic-history` (1.10.0): the /history/... "
                                            "calls and the token scope History: read, "
                                            "`history-archive` (1.10.0): the "
                                            "/history/archive/... calls, "
                                            "`history-fleet` (1.10.0): the history of the "
                                            "cluster's and the remote nodes through this one "
                                            "(/history/overview, /history/search, "
                                            "/history/nodes/...), tokens with several scopes "
                                            "(`caller.scopes` here, `scopes` in POST "
                                            "/fleet/enroll, /scoped-tokens), "
                                            "`console-sequences` (1.10.0): the console's "
                                            "command library, sequences, jobs and "
                                            "XMODEM/YMODEM transfers under /console/..., "
                                            "`change-history` (1.10.0): /config/versions, "
                                            "/config/diff, /config/restore, "
                                            "`content-alerts` (1.10.0): a mapping's "
                                            "`options.content_rules`, "
                                            "`bootloader-env` (1.10.0): a board's bootloader "
                                            "environment under /bootenv/... and "
                                            "/mappings/{id}/bootenv..., the token scope "
                                            "bootenv-apply, "
                                            "`bootloader-board` (1.11.0): each mapping's "
                                            "board settings, GET / PUT /mappings/{id}/"
                                            "bootloader, GET /bootenv/rows, `bootloader` "
                                            "in /bootenv/mappings and /bootenv/defaults, "
                                            "`legacy_board` in a profile, "
                                            "`change-history-bootloader` (1.12.0): a "
                                            "mapping's bootloader in /config/versions "
                                            "(`only_bootloader`) and /config/diff "
                                            "(\"bootloader.*\" fields), restored with it by "
                                            "an admin token's POST /config/restore "
                                            "(`bootloader`, `bootloader_*`); "
                                            "`import-bootloader` (1.12.0): POST /import "
                                            "takes the mappings' bootloaders of the body "
                                            "(`bootenv`) with an admin token, rows' "
                                            "`bootloader`); "
                                            "`config-keep` (1.12.0): PUT / DELETE "
                                            "/config/versions/{version}/keep, `kept` in "
                                            "/config/versions; "
                                            "`can-send-batch` (1.13.0): `batch` and `done` in "
                                            "POST /can/buses/{id}/send's answer, its "
                                            "`?wait=`, GET / DELETE "
                                            "/can/buses/{id}/send/{batch}).")},
            "/status": {"get": op("Live status of all mappings", ("200", "StatusMap", "status map"))},
            "/ports": {"get": op("Detected serial ports", ("200", "PortList", "port list"))},
            "/pools": {
                "get": op("Port pools (config + state)", ("200", "PortPoolList", "pools"),
                          description="A port pool is one listening TCP port that hands "
                                      "each new client to the first of its mappings (those "
                                      "whose network.pool is its name) with a free "
                                      "connection; when none is free the client is refused."),
                "put": op("Replace the port pools", ("200", "PortPoolList", "saved; they "
                                                     "listen (or stopped) already"),
                          "BadRequest", "TooLarge", "SaveFailed", write=True,
                          body={"required": True, "content": {"application/json": {
                              "schema": {"$ref": "#/components/schemas/PortPoolsBody"}}}},
                          description="The body's pools replace all of them ([]: none). "
                                      "Refused as a whole (400, nothing changed) when one is "
                                      "not valid, a name or address is used twice, or a port "
                                      "is a TCP server mapping's or the admin UI's."),
            },
            "/metrics": {"get": {
                "summary": "Prometheus metrics (the same as /metrics in a web UI session)",
                "security": bearer,
                "responses": {"200": {"description": "text exposition format 0.0.4",
                                      "content": {"text/plain": {"schema": {"type": "string"}}}},
                              "401": ref("Unauthorized"), "503": ref("SetupIncomplete")}}},
            "/import": {"post": op(
                "Import many mappings in one change", ("200", "ImportResult", "imported, or "
                                                       "what a dry run would do"),
                "BadRequest", "TooLarge", "SaveFailed", write=True,
                description="The body: a mappings export ({\"mappings\": [...]}, also what "
                            "GET /mappings answers), a whole config.json (only its mappings) "
                            "or a classic ser2net.yaml / ser2net.conf. One save and one "
                            "backup; refused as a whole (400, nothing changed) when the "
                            "result is not valid. In merge mode, a mapping updated keeps the "
                            "settings the body doesn't have. The body's can_buses (an export "
                            "or a config.json that has CAN buses) are imported with an admin "
                            "token only, else left out with a warning; a body without them "
                            "leaves the CAN buses as they are. (1.12.0) So are the mappings' "
                            "bootloaders of a body that speaks about them (an export with a "
                            "`bootenv` part, a config.json): each of its mappings gets its "
                            "board and default environment as the body has them (none where "
                            "it has none), by the id the import gives it, with the secret "
                            "fields stored for that id (never the body's); the profiles "
                            "those name are added unless one of that name is there (it is "
                            "kept); a part that can't be used leaves that part as it is. A "
                            "body without such a part leaves the bootloaders as they are. "
                            "Each row's `bootloader` and `notes` say what happens.",
                body={"required": True, "content": {
                    "application/json": {"schema": {"type": "object"}},
                    "text/plain": {"schema": {"type": "string"}}}},
                parameters=[
                    {"name": "mode", "in": "query", "schema": {
                        "type": "string", "enum": list(importer.MODES), "default": "merge"},
                     "description": "merge: a mapping with the same id, else the same name, is "
                                    "updated, the others are added; replace: the body's "
                                    "mappings replace all of them"},
                    {"name": "dry_run", "in": "query",
                     "schema": {"type": "boolean", "default": False},
                     "description": "true: answer what it would do; change nothing"}])},
            "/mappings": {
                "get": op("List mappings (config + status)", ("200", "MappingList", "mappings")),
                "post": op("Create a mapping", ("201", "Mapping", "created (Location: its URL; "
                                                                "see `warnings`; ETag header)"),
                           "BadRequest", "TooLarge", "SaveFailed", write=True, body=mapping_body(),
                           description="Fields left out get their defaults; the server "
                                       "assigns the id."),
            },
            "/mappings/{mid}": {
                "parameters": [mid],
                "get": op("Get a mapping", ("200", "Mapping", "mapping (ETag header)"), "NotFound",
                          description="The `ETag` header is the mapping's revision: send it "
                                      "back in `If-Match` with a PUT or DELETE to change it "
                                      "only if nobody changed it since."),
                "put": op("Replace a mapping", ("200", "Mapping", "updated (see `warnings`; "
                                                              "ETag header)"), "BadRequest",
                          "NotFound", "PreconditionFailed", "TooLarge", "SaveFailed", write=True,
                          body=mapping_body(), parameters=[if_match],
                          description="Replaces the whole mapping: every field the body "
                                      "leaves out gets its default (listen on 0.0.0.0, no "
                                      "allow-list, not read-only, enabled, TLS/MQTT/trace "
                                      "off, no USB match, kind net). GET it first and send "
                                      "it all back changed, or use PATCH. The same settings "
                                      "again change nothing: the mapping keeps running as it "
                                      "is (`changed`: false). Without `If-Match` the mapping "
                                      "is replaced whatever its revision."),
                "patch": op("Change some fields of a mapping (JSON merge patch, RFC 7396)",
                            ("200", "Mapping", "updated (see `warnings`; ETag header)"),
                            "BadRequest", "NotFound", "PreconditionFailed", "TooLarge",
                            "SaveFailed", write=True,
                            body=mapping_body("MergePatch", ("application/merge-patch+json",
                                                             "application/json")),
                            parameters=[if_match],
                            description="Only the fields the body names change; null resets "
                                        "one to its default. A patch that makes the mapping "
                                        "invalid changes nothing. With `If-Match` (1.7.0) "
                                        "only a mapping still at that revision."),
                "delete": op("Delete a mapping", ("200", "Deleted", "deleted"), "NotFound",
                             "PreconditionFailed", "SaveFailed", write=True,
                             parameters=[if_match]),
            },
            "/mappings/{mid}/traces": {
                "parameters": [mid],
                "get": op("List a mapping's trace files (operator and admin tokens)",
                          ("200", "TraceList", "its trace files, newest first, and whether "
                                               "it is traced now"), "NotFound",
                          operator=True, description="A viewer token gets 403, as a viewer "
                                                     "gets no Trace files tab in the web UI."),
                "delete": op("Delete all trace files of a mapping",
                             ("200", "TracesDeleted", "what was deleted, and what could not "
                                                      "be"), "NotFound", write=True,
                             description="A trace that is on goes on in a new file."),
            },
            "/mappings/{mid}/traces/{name}": {
                "parameters": [mid, {"name": "name", "in": "path", "required": True,
                                     "schema": {"type": "string"},
                                     "description": "a name of the mapping's own list"}],
                "get": {
                    "summary": "Download a trace file (operator and admin tokens)",
                    "description": "The file as it is now. Trace files hold the traffic in "
                                   "both directions, what is sent to the device included: a "
                                   "viewer token gets 403. Recorded in the audit log.",
                    "security": bearer,
                    "responses": {"200": {"description": "the trace file",
                                          "content": {"text/plain": {
                                              "schema": {"type": "string"}}}},
                                  "401": ref("Unauthorized"), "403": ref("Forbidden"),
                                  "404": ref("NotFound"), "503": ref("SetupIncomplete")}},
                "delete": op("Delete a trace file", ("200", "TracesDeleted", "deleted"),
                             "NotFound", "Conflict", write=True),
            },
            "/mappings/{mid}/capture": {
                "parameters": [mid],
                "post": op("Trace a mapping for a while (timed capture)",
                           ("200", "TraceList", "the capture runs (capture_until)"),
                           "BadRequest", "NotFound", "Conflict", "SaveFailed", write=True,
                           body={"required": True, "content": {"application/json": {
                               "schema": {"$ref": "#/components/schemas/Capture"}}}},
                           description="The mapping's traffic is traced to "
                                       "traces/<id>-capture.log from now for that long, then "
                                       "the trace turns itself off; clients stay connected. "
                                       "The end time is stored (options.trace_until): a "
                                       "restart does not lose it. Again while one runs: the "
                                       "new end replaces the old. 409 for a mapping that is "
                                       "traced already (options.trace_both)."),
                "delete": op("End a mapping's timed capture now",
                             ("200", "TraceList", "ended (`changed`: false when it had none)"),
                             "NotFound", write=True,
                             description="Never turns off a trace that is on by "
                                         "options.trace_both."),
            },
            "/mappings/{mid}/default": {
                "parameters": [mid],
                "get": op("A mapping's default (what config.json has)",
                          ("200", "Mapping", "the default; `live_change`: how the live "
                                             "mapping differs from it"), "NotFound",
                          description="What the next start of ser2netweb runs. The "
                                      "secrets are masked for a viewer token, as GET "
                                      "/mappings/{mid} masks them. 404 for a mapping that "
                                      "exists live only (added and not saved yet)."),
            },
            "/mappings/{mid}/save-default": {
                "parameters": [mid],
                "post": op("Save a mapping's live settings as its default",
                           ("200", "LiveResult", "saved (`change`: null when it had no live "
                                                 "change: nothing done)"),
                           "NotFound", "LiveConflict", "SaveFailed", write=True,
                           description=LIVE_SAVE_TEXT),
            },
            "/mappings/{mid}/revert": {
                "parameters": [mid],
                "post": op("Put a mapping back to its default",
                           ("200", "LiveResult", "put back (`change`: null when it had no "
                                                 "live change: nothing done)"),
                           "NotFound", "LiveConflict", write=True,
                           description=LIVE_REVERT_TEXT),
            },
            "/live-changes": {
                "get": op("The live changes not saved as default",
                          ("200", "LiveChanges", "the mappings and CAN buses whose live "
                                                 "settings differ from the default"),
                          description="A change of a mapping or a CAN bus (POST, PUT, "
                                      "PATCH, DELETE, start, stop) is live: it runs at "
                                      "once, and a restart of ser2netweb drops it, unless "
                                      "it is saved as default (POST .../save-default)."),
            },
            "/live-changes/save-default": {
                "post": op("Save live changes as default", ("200", "LiveOutcome", "saved"),
                           "BadRequest", "NotFound", "LiveConflict", "TooLarge", "SaveFailed",
                           write=True, body={"required": False, "content": {
                               "application/json": {"schema": {
                                   "$ref": "#/components/schemas/LiveIds"}}}},
                           description="All or nothing, one write of config.json (with a "
                                       "backup). CAN buses need an admin token (403 when "
                                       "they are part of it, also as the live changes of "
                                       "\"all\")."),
            },
            "/live-changes/revert": {
                "post": op("Put live changes back to default", ("200", "LiveOutcome",
                                                                  "put back"),
                           "BadRequest", "NotFound", "LiveConflict", "TooLarge", write=True,
                           body={"required": False, "content": {
                               "application/json": {"schema": {
                                   "$ref": "#/components/schemas/LiveIds"}}}},
                           description="All or nothing; what runs follows at once. CAN "
                                       "buses need an admin token (403 when they are part "
                                       "of it, also as the live changes of \"all\")."),
            },
            "/mappings/{mid}/{action}": {
                "parameters": [
                    mid,
                    {"name": "action", "in": "path", "required": True,
                     "schema": {"type": "string", "enum": ["start", "stop", "restart"]}},
                ],
                "post": op("Start/stop/restart a mapping", ("200", "ActionResult", "action applied"),
                           "BadRequest", "NotFound", "SaveFailed", write=True,
                           description="start and stop are idempotent: a start of a mapping "
                                       "that runs with its settings, or a stop of a stopped "
                                       "one, changes nothing (`changed`: false); restart "
                                       "always restarts. A start or restart that can't be "
                                       "saved changes nothing (400 validation: e.g. its "
                                       "serial port is in use by another mapping; 500 "
                                       "save_failed: config.json can't be written). A stop "
                                       "always stops; when config.json can't be written, "
                                       "`warning` says it starts again at the next start of "
                                       "ser2netweb."),
            },
            **can_openapi.paths(op, mapping_body, LIVE_SAVE_TEXT, LIVE_REVERT_TEXT),
            **can_lend.openapi_paths(op),
            **updates_routes.openapi_paths(op),
            **rollout_routes.openapi_paths(op),
            **fleet_routes.openapi_paths(op),
            **assistant_token_routes.openapi_paths(op),
            **replay_routes.openapi_paths(op),
            **history_routes.openapi_paths(op),
            **archive_routes.openapi_paths(op),
            **console_routes.openapi_paths(op),
            **assistants_routes.openapi_paths(op),
            **line_calls.openapi_paths(op),
            **changes_routes.openapi_paths(op),
            **bootenv_routes.openapi_paths(op),
            **history_nodes_routes.openapi_paths(op),
        },
    }
