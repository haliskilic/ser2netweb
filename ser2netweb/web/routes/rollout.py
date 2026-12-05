"""A fleet rollout in the REST API (ser2netweb/updates/rollout.py), an admin token's:

  GET  /api/v1/updates/rollout        the rollout under way, else the last one (rollout.json),
                                      or {"state": "none"}
  POST /api/v1/updates/rollout        start one: {"version", "nodes": [ids], "canary",
                                      "batch", "force"}; 202 with its status
  POST /api/v1/updates/rollout/stop   stop it (the nodes asked already are waited for)

The cluster panel's "Update nodes…" does the same (routes/cluster.py).
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ...updates.rollout import BATCH_MAX, NODE_STATES, ROLLOUT_STATES, RolloutRefused
from ..starlette_compat import Route
from .updates import _admin_token, _caller, _json_object

if TYPE_CHECKING:
    from ...state import AppState

PATH = "/updates/rollout"
STOP_PATH = PATH + "/stop"
_FIELDS = {"version", "nodes", "canary", "batch", "force"}
_ERRORS = {"cluster-off": "cluster_off", "busy": "busy", "not-found": "not_found",
           "not-eligible": "not_eligible"}


def _forbidden(what: str) -> JSONResponse:
    return JSONResponse({"error": "forbidden", "detail": f"{what} needs an admin token"},
                        status_code=403)


def api_routes(state: AppState) -> list[Route]:
    """GET / POST /api/v1/updates/rollout and POST .../stop (they read `state` only when
    called)."""
    from ..api import API_PREFIX
    from .common import client_ip

    async def get_rollout(request: Request) -> Response:
        if not _admin_token(request, state):
            return _forbidden("reading the fleet rollout")
        return JSONResponse(state.rollout.status())

    async def start_rollout(request: Request) -> Response:
        if not _admin_token(request, state):
            return _forbidden("starting a fleet rollout")
        body, bad = await _json_object(request, required=True)
        if bad is not None or body is None:
            return bad or JSONResponse({"error": "invalid_json"}, status_code=400)
        version, nodes = body.get("version"), body.get("nodes")
        canary, batch, force = body.get("canary"), body.get("batch", 1), body.get("force", False)
        unknown = sorted(set(body) - _FIELDS)
        if unknown or not isinstance(version, str) or not version.strip() \
                or not isinstance(nodes, list) or not nodes \
                or not all(isinstance(n, str) and n for n in nodes) \
                or not (canary is None or isinstance(canary, str)) \
                or not isinstance(batch, int) or isinstance(batch, bool) \
                or not 1 <= batch <= BATCH_MAX or not isinstance(force, bool):
            return JSONResponse({"error": "invalid_request", "detail": (
                f"unknown field(s): {', '.join(unknown)}" if unknown else
                "version: the release (text); nodes: the node ids (a list, not empty); "
                f"canary: a node id or null; batch: 1 to {BATCH_MAX}; force: true or false")},
                status_code=400)
        try:
            out = await state.rollout.start(version.strip(), nodes, canary=canary or None,
                                            batch=batch, force=force, by=_caller(request),
                                            ip=client_ip(request))
        except RolloutRefused as e:
            return JSONResponse({"error": _ERRORS.get(e.code, "not_eligible"), "detail": str(e),
                                 **({"nodes": e.nodes} if e.code == "not-eligible" else {})},
                                status_code=409)
        return JSONResponse(out, status_code=202)

    async def stop_rollout(request: Request) -> Response:
        if not _admin_token(request, state):
            return _forbidden("stopping a fleet rollout")
        _body, bad = await _json_object(request, required=False)
        if bad is not None:
            return bad
        return JSONResponse(await state.rollout.stop(_caller(request), client_ip(request)))

    return [Route(API_PREFIX + PATH, get_rollout, methods=["GET"]),
            Route(API_PREFIX + PATH, start_rollout, methods=["POST"]),
            Route(API_PREFIX + STOP_PATH, stop_rollout, methods=["POST"])]


def openapi_schemas() -> dict[str, Any]:
    node = {"type": "object", "properties": {
        "id": {"type": "string", "description": "the node's id (Settings → LAN cluster)"},
        "name": {"type": "string"}, "addr": {"type": "string", "description": "host:port"},
        "self": {"type": "boolean", "description": "the node that coordinates the rollout "
                                                   "(updated last)"},
        "canary": {"type": "boolean", "description": "the node updated first, alone"},
        "state": {"type": "string", "enum": list(NODE_STATES),
                  "description": "waiting: not asked yet; asked: it took the request; "
                                 "installing: it restarts with the new version; installed; "
                                 "failed / rolled-back: its update did not work (or it did "
                                 "not answer within 20 minutes); skipped: not asked, or it "
                                 "refused (`detail` says why: offline, busy for half an "
                                 "hour, not allowed, an approval needed …)"},
        "from": {"type": "string", "description": "the version it ran before"},
        "asked_at": {"type": "number", "nullable": True,
                     "description": "the node's own time when it took the request"},
        "detail": {"type": "string", "description": "why (English)"},
        "at": {"type": "number", "description": "epoch seconds of its last change"}}}
    return {"Rollout": {
        "type": "object",
        "description": "A fleet rollout this node coordinates (the last one is kept until "
                       "the next starts), or {\"state\": \"none\"}.",
        "properties": {
            "id": {"type": "string", "description": "16 hex digits"},
            "version": {"type": "string"},
            "by": {"type": "string", "description": "who started it"},
            "started_at": {"type": "number"},
            "state": {"type": "string", "enum": ["none", *ROLLOUT_STATES],
                      "description": "running; stopping: an admin stopped it, the nodes "
                                     "asked already are waited for; done: every node "
                                     "installed or skipped; stopped; failed: a node failed, "
                                     "was rolled back or did not answer (`detail`), no "
                                     "other node was asked"},
            "detail": {"type": "string"},
            "batch": {"type": "integer", "minimum": 1, "maximum": BATCH_MAX},
            "force": {"type": "boolean"},
            "ended_at": {"type": "number", "nullable": True},
            "nodes": {"type": "array", "items": node}}}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    """The paths, with api.openapi_spec's op()."""
    return {PATH: {
        "get": op("The fleet rollout under way, else the last one (an admin token)",
                  ("200", "Rollout", "the rollout, or {\"state\": \"none\"}"), operator=True,
                  description="403 for an operator or viewer token."),
        "post": op("Install a release on cluster nodes, one after another (an admin token)",
                   ("202", "Rollout", "the rollout has started"),
                   "BadRequest", "Conflict", write=True,
                   body={"required": True, "content": {"application/json": {"schema": {
                       "type": "object", "required": ["version", "nodes"], "properties": {
                           "version": {"type": "string",
                                       "description": "the release: one that this node's or "
                                                      "a cluster node's update check found"},
                           "nodes": {"type": "array", "items": {"type": "string"},
                                     "description": "the nodes' ids as the fleet view has "
                                                    "them (this node's own for itself)"},
                           "canary": {"type": "string", "nullable": True,
                                      "description": "the node updated first, alone (else "
                                                     "the first of `nodes` that is not this "
                                                     "node)"},
                           "batch": {"type": "integer", "minimum": 1, "maximum": BATCH_MAX,
                                     "default": 1,
                                     "description": "nodes asked at a time after the first"},
                           "force": {"type": "boolean", "default": False,
                                     "description": "also where an installation interrupts "
                                                    "something (a capture, a lent CAN "
                                                    "adapter …)"}}}}}},
                   description="The first node is asked and waited for (it runs the new "
                               "version, or its update failed), then the others `batch` at "
                               "a time, this node last. A node installs only what its own "
                               "update check offers and verified itself, and only while its "
                               "updates.allow_peer_install is on; one that refuses or does "
                               "not answer is skipped; one whose update fails stops the "
                               "rollout. 409 `cluster_off`, `busy` (one runs), `not_found` "
                               "(no node's check found that version), `not_eligible` "
                               "(`nodes`: id -> why it can't). 403 for an operator or "
                               "viewer token."),
    }, STOP_PATH: {
        "post": op("Stop the fleet rollout (an admin token)",
                   ("200", "Rollout", "the rollout, stopping (or as it was when none runs)"),
                   "BadRequest", write=True,
                   body={"required": False, "content": {"application/json": {
                       "schema": {"type": "object"}}}},
                   description="The nodes asked already are waited for; no other node is "
                               "asked. 403 for an operator or viewer token."),
    }}
