"""Updates in the web UI and the REST API (ser2netweb/updates/):

  the dashboard's banner for admins   a newer release (its version, notes, how to update
                                      this kind of installation), or one that was refused
  Settings -> Updates                 the view of it (banner(), view()); its forms are in
                                      settings.py (/settings/updates, .../check)
  GET  /api/v1/updates                the status (any token: no folder path or URL in it)
  POST /api/v1/updates                check now (an admin token), the status after it
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ... import __version__
from ...updates import REPO
from ...updates import howto as _howto
from ...updates.check import problem_text
from ...updates.service import MANUAL_MIN_S, recheck
from ..starlette_compat import Route

if TYPE_CHECKING:
    from ...config import UpdateSettings
    from ...state import AppState

PATH = "/updates"


def _when(t: Any) -> str:
    """An epoch time for the page: "YYYY-MM-DD HH:MM UTC" ("" for none)."""
    if not isinstance(t, (int, float)) or isinstance(t, bool) or t <= 0:
        return ""
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))


def release_page(version: str) -> str:
    """The release's page on GitHub."""
    return f"https://github.com/{REPO}/releases/tag/v{version}"


def _how(state: AppState, version: str) -> dict[str, Any]:
    return _howto.howto(version, service_name=getattr(state, "service_name", "")).view()


def banner(state: AppState) -> Optional[dict[str, Any]]:
    """What the dashboard tells an admin about a newer release (None: nothing), in the
    page's language."""
    r = state.updates.offered()
    if r is None:
        return None
    latest = r.get("latest") or {}
    version = str(latest.get("version") or "")
    return {"state": r["state"], "version": version, "kind": latest.get("kind") or "",
            # (the release's page on GitHub, not a link a folder's manifest names)
            "date": latest.get("date") or "", "notes_url": release_page(version),
            "current": __version__,
            "source": (r.get("source") or {}).get("kind", ""),
            "problems": [problem_text(p["code"], p["args"]) for p in r.get("problems") or []],
            "how": _how(state, version) if r["state"] != "rejected" else None}


def form_values(s: UpdateSettings) -> dict[str, Any]:
    """Settings -> Updates' form filled in from UpdateSettings `s` (a refused form is filled
    in from what it sent: settings.py)."""
    return {"mode": s.mode, "sources": "\n".join(x.label() for x in s.sources),
            "check_every_h": s.check_every_h, "require_github_match": s.require_github_match,
            "days": list(s.window.days), "start": s.window.start,
            "length_min": s.window.length_min}


def view(state: AppState) -> dict[str, Any]:
    """Settings -> Updates: the settings, what the last check found and when the next one
    comes, how this installation is updated (admins only: it names the folders and URLs)."""
    checker = state.updates
    s = checker.settings
    r = recheck(checker.result) if s.active and checker.result else {}
    latest = r.get("latest") or {}
    version = str(latest.get("version") or "")
    return {"form": form_values(s),
            "state": r.get("state", "pending") if s.active else "off",
            "checked": _when(r.get("checked_at")), "next": _when(checker.next_at),
            "latest": latest, "version": version, "current": __version__,
            "source": r.get("source") or {},
            "verification": r.get("verification") or {},
            "problems": [problem_text(p["code"], p["args"]) for p in r.get("problems") or []],
            "sources": r.get("sources") or [],
            "how": _how(state, version or __version__),
            "kind": _howto.install_kind(), "manual_min_s": int(MANUAL_MIN_S)}


def _admin_token(request: Request, state: AppState) -> bool:
    token = getattr(request.state, "api_token", None)
    role = token.role if token is not None else state.config.api_token_role
    return role == "admin"


def _caller(request: Request) -> str:
    token = getattr(request.state, "api_token", None)
    return token.audit_label if token is not None else "api-token"


def api_routes(state: AppState) -> list[Route]:
    """GET / POST /api/v1/updates (they read `state` only when called)."""
    from ..api import API_PREFIX
    from .common import client_ip

    async def get_updates(request: Request) -> JSONResponse:
        out = state.updates.status()
        if out["state"] not in ("off",):
            offered = state.updates.offered()
            if offered is not None and offered.get("state") != "rejected":
                version = str((offered.get("latest") or {}).get("version") or "")
                out["how"] = _howto.howto(version, service_name=getattr(
                    state, "service_name", "")).view()
        return JSONResponse(out)

    async def check_updates(request: Request) -> Response:
        if not _admin_token(request, state):
            return JSONResponse({"error": "forbidden",
                                 "detail": "checking for updates needs an admin token"},
                                status_code=403)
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
        if not state.config.updates.active:
            return JSONResponse({"error": "updates_off",
                                 "detail": "updates.mode is off: nothing is checked"},
                                status_code=409)
        out, asked = await state.updates.check_now()
        if asked:
            state.audit(client_ip(request), "update_check", out.get("state", ""),
                        user=_caller(request))
        return JSONResponse({**out, "checked": asked})

    return [Route(API_PREFIX + PATH, get_updates, methods=["GET"]),
            Route(API_PREFIX + PATH, check_updates, methods=["POST"])]


def openapi_schemas() -> dict[str, Any]:
    problem = {"type": "object", "properties": {
        "code": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}},
        "text": {"type": "string", "description": "the problem in words (English)"}}}
    return {"UpdateStatus": {
        "type": "object",
        "description": "What this node's update check found (Settings → Updates).",
        "properties": {
            "mode": {"type": "string", "enum": ["off", "notify", "download", "auto"]},
            "current": {"type": "string", "description": "the version this node runs"},
            "state": {"type": "string", "enum": ["off", "pending", "current", "available",
                                                 "unverified", "rejected", "failed"],
                      "description": "pending: not checked yet; current: no newer release; "
                                     "available: a newer release, verified; unverified: "
                                     "one that could not be verified completely (problems "
                                     "says why); rejected: one whose files don't match "
                                     "(not offered); failed: no source answered"},
            "checked_at": {"type": "number", "nullable": True,
                           "description": "epoch seconds of the last check"},
            "next_check_at": {"type": "number", "nullable": True},
            "latest": {"type": "object", "nullable": True, "properties": {
                "version": {"type": "string"}, "date": {"type": "string"},
                "notes_url": {"type": "string"}, "min_from": {"type": "string"},
                "kind": {"type": "string", "enum": ["patch", "minor", "major"],
                         "nullable": True}}},
            "source": {"type": "string", "nullable": True,
                       "description": "the source that answered: github, folder, url"},
            "verification": {"type": "object", "additionalProperties": {"type": "string"},
                             "description": "sums: ok / failed; attestation (GitHub): ok, "
                                            "other, missing, listed, unknown; github (a "
                                            "folder or URL): match, mismatch, missing, "
                                            "unreachable, skipped"},
            "problems": {"type": "array", "items": problem},
            "sources": {"type": "array", "items": {"type": "object", "properties": {
                "kind": {"type": "string"},
                "state": {"type": "string", "enum": ["answered", "failed", "not-yet"]}}}},
            "how": {"type": "object", "description": "how this installation is updated to "
                                                     "the release found",
                    "properties": {"kind": {"type": "string"}, "label": {"type": "string"},
                                   "steps": {"type": "array", "items": {"type": "string"}},
                                   "commands": {"type": "array",
                                                "items": {"type": "string"}},
                                   "guide": {"type": "string"}}},
            "checked": {"type": "boolean", "description": "POST: whether the sources were "
                                                          "asked (not within a minute of "
                                                          "the last check)"},
        }}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    """The paths, with api.openapi_spec's op()."""
    return {PATH: {
        "get": op("This node's update check: the release found, how to update",
                  ("200", "UpdateStatus", "the status"),
                  description="Nothing is checked while updates.mode is off (state off)."),
        "post": op("Check for a newer release now (an admin token)",
                   ("200", "UpdateStatus", "the status after the check"),
                   "BadRequest", "Conflict", write=True,
                   body={"required": False, "content": {"application/json": {
                       "schema": {"type": "object"}}}},
                   description="Asks the sources of updates.sources (at most once a minute: "
                               "sooner, the last status, `checked`: false). 409 updates_off "
                               "while updates.mode is off, 403 for an operator or viewer "
                               "token."),
    }}
