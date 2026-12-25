"""Replay of a mapping's traffic history as a virtual device (#205; engine/replay.py).

REST API (feature `history-replay`): POST /api/v1/history/{key}/replay starts one (an
operator or admin token); the replays are under /api/v1/replays (GET the list or one;
POST /api/v1/replays/{jid}/stop stops one, the same call as the console's and the
bootloader environment's jobs and a CAN bus's replays).

For the web UI, a self-contained piece the History tab includes (hx-get, hx-trigger load):
  GET  /api/history/{key}/replay     the Replay box: the form (operators and admins; a
                                     ?session=N, ?from=&to= given fills it in) and the
                                     line's replays (running and recent, Stop)
  GET  /api/history/{key}/replays    the list alone (the box polls it every 2 s)
  POST /api/history/{key}/replay     start (the form), answered with the box
  POST /api/replays/{jid}/stop       stop, answered with the box of its line
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import BaseRoute

from ...engine.replay import (IDLE_DEFAULT_S, MODES, REPLAY_DEFAULT_S, REPLAY_MAX_S,
                              REPLAYS_MAX, ReplayRefused, ReplaySpec, parse_time)
from ...config import ROLE_RANK
from ...history import marks
from ...i18n import _
from .. import proxy
from ..starlette_compat import Route
from .common import Ctx, acting_user, client_ip, current_user, has_role, read_form

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...state import AppState

# the form's choices of a range back from now (minutes); "session" and "custom" besides
RANGES = (5, 15, 60, 360, 1440)
_STATUS = {"invalid": 400, "forbidden": 403, "not_found": 404}


def _status(e: ReplayRefused) -> int:
    return _STATUS.get(e.code, 409)


def _form_spec(key: str, form: Any) -> ReplaySpec:
    """A ReplaySpec from the box's form: range (minutes back from now, "session" or
    "custom" with from / to), mode, speed, loop, port, idle (minutes), hours."""
    given: dict[str, Any] = {"mode": form.get("mode"), "speed": form.get("speed"),
                             "loop": form.get("loop"), "port": form.get("port") or 0,
                             "bind": form.get("bind"), "allowed": form.get("allowed")}
    span = str(form.get("range") or "")
    if span == "session":
        given["session"] = form.get("session")
    elif span == "custom":
        given["from"], given["to"] = form.get("from"), form.get("to")
    else:
        try:
            minutes = int(span)
        except ValueError:
            raise ReplayRefused("invalid", _("Choose what to replay.")) from None
        if minutes not in RANGES:
            raise ReplayRefused("invalid", _("Choose what to replay."))
        given["from"] = time.time_ns() - minutes * 60 * 10**9
    for name, field, scale in (("idle", "idle_s", 60), ("hours", "max_s", 3600)):
        raw = form.get(name)
        if raw not in (None, ""):
            try:
                given[field] = float(raw) * scale
            except ValueError:
                raise ReplayRefused("invalid", _("{0} is not a number.").format(name)) \
                    from None
    return ReplaySpec.of(key, given)


async def _marks_to_times(request: Request, state: AppState, key: str,
                          body: dict[str, Any]) -> Optional[JSONResponse]:
    """from / to of a replay's body that name a mark or a record (history/marks.py) replaced
    by its time; the refusal when one can't be."""
    from . import history as hr
    if not _operator(request, state) or await hr.quick_line(state, key) is None:
        return None   # (ReplaySpec / the start refuses it)
    calls, who = hr.calls_of(state), hr.who_of_token(request)
    try:
        for k in ("from", "to"):
            if marks.is_reference(body.get(k)):
                body[k] = await calls.time_of(key, body[k], hr.acting(request, who))
    except hr.Busy:
        return JSONResponse(hr.busy_body(), status_code=429)
    except marks.NoMark as e:
        return JSONResponse({"error": "no_mark", "detail": str(e)}, status_code=404)
    except ValueError as e:
        return JSONResponse({"error": "invalid", "detail": str(e)}, status_code=400)
    except OSError as e:
        return JSONResponse({"error": "unavailable", "detail": type(e).__name__},
                            status_code=503)
    return None


def _token_role(request: Request, state: AppState) -> str:
    """The role of the calling REST API token (a named token's, else api_token_role)."""
    token = getattr(request.state, "api_token", None)
    return token.role if token is not None else state.config.api_token_role


def _operator(request: Request, state: AppState) -> bool:
    return ROLE_RANK.get(_token_role(request, state), 0) >= ROLE_RANK["operator"]


def sees(request: Request) -> bool:
    """Does the user see a replay's port and address, and may they start or stop one?
    (Operators and admins: the port gives the recorded traffic to whoever may connect.)"""
    return has_role(current_user(request), "operator")


def routes(ctx: Ctx) -> list[BaseRoute]:
    state = ctx.state

    def box(request: Request, key: str, error: str = "", done: str = "",
            status_code: int = 200, given: Any = None) -> Response:
        """The Replay box; `given`: the fields of a start that was refused, shown as they
        were typed."""
        if not key.startswith("m-") or state.config.get_mapping(key[2:]) is None and \
                not state.history.exists(key):
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        q = request.query_params if given is None else given
        return ctx.render(request, "_replay.html", status_code=status_code, key=key,
                          jobs=state.replays.list(key, content=sees(request)), now=time.time(),
                          error=error, done=done, can_start=sees(request),
                          is_admin=has_role(current_user(request), "admin"),
                          ranges=RANGES, modes=MODES, session=q.get("session", ""),
                          start=q.get("from", ""), end=q.get("to", ""), given=given,
                          idle_min=IDLE_DEFAULT_S // 60, hours=REPLAY_DEFAULT_S // 3600,
                          hours_max=REPLAY_MAX_S // 3600, replays_max=REPLAYS_MAX)

    async def replay_box(request: Request) -> Response:
        return box(request, request.path_params["key"])

    async def replay_list(request: Request) -> Response:
        key = request.path_params["key"]
        return ctx.render(request, "_replay_list.html", key=key, now=time.time(),
                          jobs=state.replays.list(key, content=sees(request)),
                          can_start=sees(request))

    async def replay_start(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        key = request.path_params["key"]
        form = await read_form(request)
        try:
            job = await state.replays.start(
                _form_spec(key, form), user=acting_user(request), ip=client_ip(request),
                admin=has_role(current_user(request), "admin"))
        except ReplayRefused as e:
            return box(request, key, error=str(e), given=form)
        return box(request, key, done=_("Replay started: connect to port {0}.").format(
            job.port))

    async def replay_stop(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        job = await state.replays.stop(request.path_params["jid"], user=acting_user(request),
                                       ip=client_ip(request))
        if job is None:
            return PlainTextResponse(_("No such replay."), status_code=404)
        return box(request, job.spec.key, done=_("Replay stopped."))

    return [
        Route("/api/history/{key}/replay", replay_box, methods=["GET"]),
        Route("/api/history/{key}/replays", replay_list, methods=["GET"]),
        Route("/api/history/{key}/replay", replay_start, methods=["POST"]),
        Route("/api/replays/{jid}/stop", replay_stop, methods=["POST"]),
    ]


def api_routes(state: AppState) -> list[Route]:
    from ..api import API_PREFIX

    async def start(request: Request) -> Response:
        key = request.path_params["key"]
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_json", "detail": "object expected"},
                                status_code=400)
        if any(marks.is_reference(body.get(k)) for k in ("from", "to")):
            if (bad := await _marks_to_times(request, state, key, body)) is not None:
                return bad
        try:
            job = await state.replays.start(ReplaySpec.of(key, body), user=acting_user(request),
                                            ip=client_ip(request),
                                            admin=_token_role(request, state) == "admin")
        except ReplayRefused as e:
            return JSONResponse({"error": e.code, "detail": str(e)}, status_code=_status(e))
        return JSONResponse(job.to_dict(), status_code=201,
                            headers={"Location": proxy.url(request,
                                                           f"{API_PREFIX}/replays/{job.id}")})

    async def replays(request: Request) -> Response:
        line = request.query_params.get("line")
        return JSONResponse({"replays": state.replays.list(line or None,
                                                           content=_operator(request, state))})

    async def replay(request: Request) -> Response:
        found = state.replays.get(request.path_params["jid"])
        if found is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(found.to_dict(_operator(request, state)))

    async def stop(request: Request) -> Response:
        found = await state.replays.stop(request.path_params["jid"], user=acting_user(request),
                                         ip=client_ip(request))
        if found is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse(found.to_dict())

    return [
        Route(f"{API_PREFIX}/history/{{key}}/replay", start, methods=["POST"],
              max_body_size=64 * 1024),
        Route(f"{API_PREFIX}/replays", replays, methods=["GET"]),
        Route(f"{API_PREFIX}/replays/{{jid}}", replay, methods=["GET"]),
        Route(f"{API_PREFIX}/replays/{{jid}}/stop", stop, methods=["POST"]),
    ]


def openapi_schemas() -> dict[str, Any]:
    replay = {
        "type": "object",
        "description": "A replay (feature `history-replay`) of a mapping's traffic history "
                       "as a virtual device (kind replay).",
        "properties": {
            "id": {"type": "string"}, "kind": {"type": "string", "enum": ["replay"]},
            "line": {"type": "string", "description": "m-<mapping id>"},
            "mapping_id": {"type": "string"}, "name": {"type": "string"},
            "state": {"type": "string", "enum": ["starting", "running", "ended"]},
            "why": {"type": "string", "description": "why it ended: stopped, idle, time "
                                                     "limit, shutdown, mapping deleted, "
                                                     "mapping changed, port taken by a "
                                                     "mapping, history trimmed (the range "
                                                     "it replays was dropped), history "
                                                     "cleared, history deleted"},
            "user": {"type": "string"},
            "mode": {"type": "string", "enum": list(MODES)},
            "speed": {"type": "number"}, "loop": {"type": "boolean"},
            "from": {"type": "integer", "nullable": True},
            "to": {"type": "integer", "nullable": True},
            "session": {"type": "integer", "nullable": True},
            "port": {"type": "integer", "nullable": True,
                     "description": "null for a viewer token"},
            "address": {"type": "string", "nullable": True},
            "local": {"type": "boolean", "description": "listens on 127.0.0.1 only"},
            "explicit": {"type": "boolean", "description": "an admin's bind address"},
            "deleted": {"type": "boolean", "description": "a deleted mapping's history"},
            "players": {"type": "array", "items": {"type": "object"},
                        "description": "timed: each client's progress"},
            "modbus_tcp": {"type": "boolean", "description": "reply mode on a Modbus "
                                                             "gateway's line: Modbus/TCP"},
            "started": {"type": "number"}, "ended": {"type": "number", "nullable": True},
            "closes_at": {"type": "number", "nullable": True},
            "idle_s": {"type": "number"}, "clients": {"type": "integer"},
            "served": {"type": "integer"}, "sent": {"type": "integer"},
            "answered": {"type": "integer"}, "unmatched": {"type": "integer"},
            "loops": {"type": "integer"},
            "recorded": {"type": "object"},
            "progress": {"type": "number", "nullable": True},
        }}
    return {"Replay": replay,
            "Replays": {"type": "object", "properties": {"replays": {
                "type": "array", "items": {"$ref": "#/components/schemas/Replay"}}}}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    key = {"name": "key", "in": "path", "required": True, "schema": {"type": "string"},
           "description": "the line: m-<mapping id>"}
    jid = {"name": "jid", "in": "path", "required": True, "schema": {"type": "string"}}
    body = {"required": True, "content": {"application/json": {"schema": {
        "type": "object", "properties": {
            "from": {"description": "RFC 3339, epoch ns, mark:<id> or no:<record number>"},
            "to": {"description": "RFC 3339 or epoch ns"},
            "session": {"type": "integer"},
            "mode": {"type": "string", "enum": list(MODES)},
            "speed": {"type": "number", "description": "timed: 1 as recorded, 0 as fast as "
                                                       "possible"},
            "loop": {"type": "boolean"},
            "port": {"type": "integer", "description": "0: any free port"},
            "idle_s": {"type": "number"}, "max_s": {"type": "number"},
            "bind": {"type": "string", "description": "admin only, with `allowed`: an IP "
                                                      "address to listen on instead"},
            "allowed": {"type": "array", "items": {"type": "string"},
                        "description": "admin only, with `bind`: the client IPs / "
                                       "networks it takes"}}}}}}
    return {
        "/history/{key}/replay": {"parameters": [key], "post": op(
            "Replay a range or a session of a mapping's history as a virtual device",
            ("201", "Replay", "the replay"), "BadRequest", "NotFound", "Conflict",
            write=True,
            body=body,
            description="A temporary TCP port (bound as the mapping's listener, its "
                        "allowed client IPs, at most 24 h, closed when idle) where "
                        "ser2netweb plays the recorded device side: timed, or reply "
                        "(request/response). Never to a real serial port. A mapping that "
                        "does not listen itself (connect-out, UDP with a reply address, a "
                        "serial pair) and a deleted mapping's history replay on 127.0.0.1 "
                        "only, unless an admin gives `bind` and `allowed`. 403 forbidden "
                        "(bind without an admin token); 409 busy, empty, port.")},
        "/replays": {"get": op(
            "The replays of the traffic history: running and the last 50 ended",
            ("200", "Replays", "the replays, newest first"),
            parameters=[{"name": "line", "in": "query", "required": False,
                         "schema": {"type": "string"}, "description": "m-<mapping id>"}])},
        "/replays/{jid}": {"parameters": [jid],
                           "get": op("A replay", ("200", "Replay", "the replay"), "NotFound")},
        "/replays/{jid}/stop": {"parameters": [jid], "post": op(
            "Stop a replay", ("200", "Replay", "the replay"), "NotFound", write=True)},
    }


__all__ = ["api_routes", "openapi_paths", "openapi_schemas", "parse_time", "routes"]
