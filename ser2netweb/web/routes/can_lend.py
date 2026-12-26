"""REST API of exclusive mode: lending a CAN bus's USB adapter to one developer PC over
USB/IP (ser2netweb/can/lend.py). Under /api/v1, bearer token as the rest of the API:

  GET    /api/v1/can/buses/{bid}/lend   the bus's lending and its lease (any token)
  POST   /api/v1/can/buses/{bid}/lend   take a lease (operator), or extend one's own:
                                        {"minutes": N, "client": "ip"} (both optional)
                                        -> the lease and the command lines that attach it
  DELETE /api/v1/can/buses/{bid}/lend   give it back (its holder, or an admin token)

The holder is the token (its audit label; a personal access token: its account); the
lease is for the address the request came from, unless the body names another. A lease
taken with a personal access token ends once that token no longer works, and never runs
past its expiry (lend.holder_problem). The
routes and their OpenAPI part are built here and included by ser2netweb/web/api.py.
The web UI's bus page has the same three at /api/can/buses/{bid}/lend (ui_routes).
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ...can.lend import LendError, commands
from ...config import WILDCARDS, valid_mapping_id
from ...history.manager import bus_key
from ..starlette_compat import Route
from .common import Ctx, acting_user, client_ip, person_acts

if TYPE_CHECKING:
    from ...state import AppState

PREFIX = "/api/v1"
PATH = "/can/buses/{bid}/lend"
_STATUS = {"not_found": 404, "conflict": 409, "forbidden": 403, "invalid_parameter": 400}


def _caller(request: Request) -> str:
    """Who holds a lease: the token's audit label, a personal access token's account
    (as the CAN locks: routes/can.Caller.user)."""
    from ...config import PersonalToken

    token = getattr(request.state, "api_token", None)
    if isinstance(token, PersonalToken):
        return token.user
    return token.audit_label if token is not None else "api-token"


def _personal(request: Request) -> Any:
    """The personal access token the request came with (None for another)."""
    from ...config import PersonalToken

    token = getattr(request.state, "api_token", None)
    return token if isinstance(token, PersonalToken) else None


def _label(request: Request) -> str:
    """Who calls, for the audit log (a personal token: its account and its name)."""
    token = getattr(request.state, "api_token", None)
    return token.audit_label if token is not None else "api-token"


def _admin(request: Request, state: AppState) -> bool:
    token = getattr(request.state, "api_token", None)
    role = token.role if token is not None else state.config.api_token_role
    return role == "admin"


def _error(e: LendError) -> JSONResponse:
    return JSONResponse({"error": e.code, "detail": e.detail},
                        status_code=_STATUS.get(e.code, 409))


def _host(request: Request, bind_ip: str) -> str:
    """The address a developer PC reaches the USB/IP listener at: its own bind address,
    else the host name this request came to. An IPv6 one without brackets: usbip's -r takes
    the bare address only."""
    if bind_ip not in WILDCARDS:
        return bind_ip
    return request.url.hostname or "<this server>"


def api_routes(state: AppState) -> list[Route]:
    """The lending routes (they read `state` only when called)."""

    def bus_of(request: Request) -> Any:
        bid = request.path_params["bid"]
        return state.config.get_can_bus(bid) if valid_mapping_id(bid) else None

    async def get_lend(request: Request) -> JSONResponse:
        bus = bus_of(request)
        if bus is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        await state.can.lend.check(bus)
        return JSONResponse(state.can.lend.view(bus, _caller(request)))

    async def take_lend(request: Request) -> Response:
        bus = bus_of(request)
        if bus is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        body: Any = {}
        raw = await request.body()
        if raw.strip():
            try:
                body = await request.json()
            except HTTPException:
                raise
            except Exception:
                return JSONResponse({"error": "invalid_json"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_json", "detail": "object expected"},
                                status_code=400)
        minutes, client = body.get("minutes"), body.get("client")
        if client is not None and not isinstance(client, str):
            return JSONResponse({"error": "invalid_parameter",
                                 "detail": "client must be an IP address"}, status_code=400)
        ip = client_ip(request)
        try:
            lease, new = await state.can.lend.take(bus.id, user=_caller(request),
                                                   client=client or ip, minutes=minutes,
                                                   token=_personal(request))
        except LendError as e:
            return _error(e)
        if new:
            state.audit(ip, "api_can_lend_take", f"{bus.label()}: {lease.text()}",
                        user=_label(request))
        port = bus.lend.port
        return JSONResponse({"lease": lease.view(secret=True), "created": new,
                             "commands": commands(lease, _host(request, bus.lend.bind_ip),
                                                  port)},
                            status_code=201 if new else 200)

    async def give_lend(request: Request) -> JSONResponse:
        bus = bus_of(request)
        if bus is None:
            return JSONResponse({"error": "not_found"}, status_code=404)
        try:
            lease = await state.can.lend.give_back(bus.id, user=_caller(request),
                                                   admin=_admin(request, state))
        except LendError as e:
            return _error(e)
        if lease is not None:
            state.audit(client_ip(request), "api_can_lend_return",
                        f"{bus.label()}: {lease.text()}", user=_label(request))
        return JSONResponse({"changed": lease is not None,
                             "ended": lease.view() if lease is not None else None})

    path = PREFIX + PATH
    return [Route(path, get_lend, methods=["GET"]),
            Route(path, take_lend, methods=["POST"]),
            Route(path, give_lend, methods=["DELETE"])]


UI_PATH = "/api/can/buses/{bid}/lend"


def ui_routes(ctx: Ctx) -> list[Route]:
    """The same for the web UI's bus page (the session cookie, X-CSRF-Token on a change):
    the holder is the signed-in account (an open-access visitor: per address, as the
    CAN locks), the lease is for the address the browser came from; texts in the page's
    language around the lending's own English sentence. The holder also gets the command
    lines with GET (the page shows them again after a reload); `server_time` lets the
    page count the lease down by the server's clock."""
    from ...i18n import _
    from .can import caller_of_session

    state = ctx.state

    def bus_of(request: Request) -> Any:
        bid = request.path_params["bid"]
        return state.config.get_can_bus(bid) if valid_mapping_id(bid) else None

    def refused(e: LendError, lead: str) -> JSONResponse:
        return JSONResponse({"error": e.code, "detail": lead.format(e.detail)},
                            status_code=_STATUS.get(e.code, 409))

    def missing() -> JSONResponse:
        return JSONResponse({"error": "not_found",
                             "detail": _("No such CAN bus (it may have been deleted).")},
                            status_code=404)

    def answer(request: Request, bus: Any, user: str, **extra: Any) -> JSONResponse:
        out = {**state.can.lend.view(bus, user), "server_time": time.time(), **extra}
        if out.get("problem"):
            out["problem"] = _("The adapter can’t be lent: {0}").format(out["problem"])
        lease = state.can.lend.lease(bus.id)
        if lease is not None and lease.user == user and "commands" not in out:
            out["commands"] = commands(lease, _host(request, bus.lend.bind_ip),
                                       bus.lend.port)
        return JSONResponse(out, status_code=201 if extra.get("created") else 200)

    async def get_lend(request: Request) -> Response:
        if deny := ctx.require_role(request, "viewer"):
            return deny
        c = caller_of_session(request)
        bus = bus_of(request)
        if bus is None or c is None:
            return missing()
        await state.can.lend.check(bus)
        return answer(request, bus, c.user)

    async def take_lend(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        c = caller_of_session(request)
        bus = bus_of(request)
        if bus is None or c is None:
            return missing()
        try:
            body = await request.json()
        except HTTPException:
            raise
        except Exception:
            body = {}
        minutes = body.get("minutes") if isinstance(body, dict) else None
        me = ctx.current_user(request)
        await person_acts(state, acting_user(request), [bus_key(bus.id)],
                          "asked to borrow the bus's adapter", c.ip)
        try:
            lease, new = await state.can.lend.take(
                bus.id, user=c.user, client=c.ip, minutes=minutes,
                account=me is not None and me.source != "anonymous")
        except LendError as e:
            return refused(e, _("The adapter can’t be lent: {0}"))
        if new:
            ctx.audit(request, "can_lend_take", f"{bus.label()}: {lease.text()}")
        return answer(request, bus, c.user, created=new)

    async def give_lend(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        c = caller_of_session(request)
        bus = bus_of(request)
        if bus is None or c is None:
            return missing()
        await person_acts(state, acting_user(request), [bus_key(bus.id)],
                          "gave the bus's adapter back", c.ip)
        try:
            lease = await state.can.lend.give_back(bus.id, user=c.user,
                                                   admin=c.role == "admin")
        except LendError as e:
            return refused(e, _("The lease can’t be given back: {0}"))
        if lease is not None:
            ctx.audit(request, "can_lend_return", f"{bus.label()}: {lease.text()}")
        return answer(request, bus, c.user, changed=lease is not None)

    return [Route(UI_PATH, get_lend, methods=["GET"]),
            Route(UI_PATH, take_lend, methods=["POST"]),
            Route(UI_PATH, give_lend, methods=["DELETE"])]


def openapi_schemas() -> dict[str, Any]:
    lease = {"type": "object", "additionalProperties": True, "properties": {
        "id": {"type": "string"},
        "user": {"type": "string", "description": "who holds it (the token's name)"},
        "client": {"type": "string", "description": "the address the PC attaches from"},
        "since": {"type": "number"}, "until": {"type": "number",
                                               "description": "the end (seconds since 1970)"},
        "until_text": {"type": "string", "description": "the end as HH:MM (server time)"},
        "state": {"type": "string", "enum": ["reserved", "attaching", "attached", "detached"]},
        "attached_since": {"type": "number", "nullable": True},
        "detached_at": {"type": "number", "nullable": True},
        "peer": {"type": "string"}, "attaches": {"type": "integer"},
        "text": {"type": "string", "description": "lent to <user> from <ip> until HH:MM"},
        "device": {"type": "object", "additionalProperties": True},
        "implicit": {"type": "boolean"},
        "attach_busid": {"type": "string",
                         "description": "the bus id to attach (for the holder only): the "
                                        "device's and a random part"}}}
    return {
        "CanLease": lease,
        "CanLendState": {"type": "object", "additionalProperties": True, "properties": {
            "bus": {"type": "string"}, "enabled": {"type": "boolean"},
            "available": {"type": "boolean"},
            "problem": {"type": "string", "description": "why it can't be lent now: the "
                        "bus's settings, the listener, what the server shows (usbip-host "
                        "not loaded, an interface with no USB device behind it), or what "
                        "the helper said a minute ago at most"},
            "retry": {"type": "boolean", "description": "the problem is what the helper "
                      "said a while ago: taking a lease asks it again"},
            "listen": {"type": "string"}, "max_minutes": {"type": "integer"},
            "lease": {"allOf": [{"$ref": "#/components/schemas/CanLease"}],
                      "nullable": True}}},
        "CanLendRequest": {"type": "object", "properties": {
            "minutes": {"type": "integer", "minimum": 1,
                        "description": "how long (default 60, at most lend.max_minutes)"},
            "client": {"type": "string", "description": "the PC's address (default: the "
                                                        "request's)"}}},
        "CanLendTaken": {"type": "object", "additionalProperties": True, "properties": {
            "lease": {"$ref": "#/components/schemas/CanLease"},
            "created": {"type": "boolean"},
            "commands": {"type": "object", "additionalProperties": {
                "type": "array", "items": {"type": "string"}},
                "description": "linux, linux_detach, windows (usbip-win2), windows_detach"}}},
        "CanLendEnded": {"type": "object", "properties": {
            "changed": {"type": "boolean"},
            "ended": {"allOf": [{"$ref": "#/components/schemas/CanLease"}],
                      "nullable": True}}},
    }


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    """The paths, with api.openapi_spec's op()."""
    bid = {"name": "bid", "in": "path", "required": True, "schema": {"type": "string"}}
    return {PATH: {
        "parameters": [bid],
        "get": op("A CAN bus's lending over USB/IP (exclusive mode) and its lease",
                  ("200", "CanLendState", "the lending"), "NotFound"),
        "post": op("Take a lease of a CAN bus's USB adapter (or extend one's own)",
                   ("201", "CanLendTaken", "taken (200: extended); the command lines that "
                                           "attach it"),
                   "BadRequest", "NotFound", "Conflict", write=True,
                   body={"required": False, "content": {"application/json": {
                       "schema": {"$ref": "#/components/schemas/CanLendRequest"}}}},
                   description="Linux hosts with the ser2netweb helper. The bus's hub stops "
                               "while it is lent. Attach it with the answer's command lines "
                               "(Linux `usbip attach`, Windows usbip-win2) from the lease's "
                               "address within its time; it ends when given back, at its "
                               "end, or when the client went away and did not attach again "
                               "within lend.reattach_seconds. 409 when it is lent to "
                               "someone else or can't be lent now (the detail says why), "
                               "403 for an address not in lend.allowed_client_ips."),
        "delete": op("Give a lease back", ("200", "CanLendEnded", "ended (changed: false "
                                                                  "when there was none)"),
                     "NotFound", write=True,
                     description="Its holder, or an admin token (403 for others)."),
    }}
