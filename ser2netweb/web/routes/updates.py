"""Updates in the web UI and the REST API (ser2netweb/updates/):

  the dashboard's banner for admins   a newer release (its version, notes, "Install", or how
                                      to update this kind of installation), one that was
                                      refused, and how the last installation ended
  Settings -> Updates                 the view of it (banner(), view(), install_view(),
                                      confirm()); its forms are in settings.py
                                      (/settings/updates, .../check, .../install)
  GET  /api/v1/updates                the status (any token: no folder path or URL in it)
  POST /api/v1/updates                check now (an admin token), the status after it
  POST /api/v1/updates/install        install the release found (an admin token)
  POST /api/v1/updates/approve        approve the release found for the maintenance
                                      window, or withdraw that (the mode auto; an admin
                                      token)
"""
from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ... import __version__
from ...config import FLEET_SCOPES, unstorable_text
from ...i18n import _, ngettext
from ...updates import REPO
from ...updates import guards as _guards
from ...updates import howto as _howto
from ...updates import install as _install
from ...updates import policy as _policy
from ...updates.check import problem_text
from ...updates.service import MANUAL_MIN_S, InstallRefused, recheck
from .. import auth
from ..starlette_compat import Route

if TYPE_CHECKING:
    from ...config import UpdateSettings
    from ...state import AppState

PATH = "/updates"
INSTALL_PATH = PATH + "/install"
APPROVE_PATH = PATH + "/approve"
RESULT_SHOWN_S = 86400.0   # how long the dashboard tells how the last installation ended
# the installation's states in which something is under way (the pages poll then)
RUNNING = ("downloading", "installing", "waiting-restart")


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


def install_view(state: AppState) -> dict[str, Any]:
    """What the pages show of installing: the checker's install status (whole: admins
    only), and
      offer          the version "Install" is offered for ("": none, or one is under way)
      unverified     that release could not be verified completely (an approval is asked)
      failed_before  why installing that version failed before ("": it did not)
      running        an installation is under way or waits for a restart
      last_when      when the last installation ended"""
    checker = state.updates
    st = checker.install_status(public=False)
    offered = checker.offered()
    version = str(((offered or {}).get("latest") or {}).get("version") or "")
    can = (offered is not None and offered.get("state") in ("available", "unverified")
           and st["available"] and st["state"] not in RUNNING
           and not any(p["code"] == "min-from" for p in offered.get("problems") or []))
    failed = checker.failed_before(version) if version else None
    return {**st, "offer": version if can else "",
            "unverified": offered is not None and offered.get("state") == "unverified",
            "failed_before": str(failed.get("reason") or "") if failed else "",
            "running": st["state"] in RUNNING,
            "last_when": _when((st["last"] or {}).get("at")),
            "auto": auto_view(state), "ring": ring_view(state)}


def reason_text(reason: str, source: dict[str, Any]) -> str:
    """Why a release waits for an admin's approval (policy.REASONS), for the page."""
    if reason == "minor":
        return _("a minor release")
    if reason == "major":
        return _("a major release")
    if reason == "relay":
        return _("verified only by the cluster node {0}").format(source.get("where") or "?")
    if reason == "unchecked":
        return _("not compared with GitHub")
    return _("not verified")


def _local(t: Any) -> str:
    """An epoch time as the server's local time (the maintenance window's), for the page."""
    if not isinstance(t, (int, float)) or isinstance(t, bool) or t <= 0:
        return ""
    return _policy.local_text(t)


def auto_view(state: AppState) -> Optional[dict[str, Any]]:
    """What the pages show of the mode auto (None in another mode): the checker's
    auto_status (whole: admins only) with the release it is about ("version"), the reasons
    an approval is needed for in words ("reason_texts"), the live changes its restart
    would drop ("live": a sentence, "" when none), and its times as the server's local time
    ("next_try", "next_window", "node_window": from when this node installs in the window,
    "ends") or UTC ("approved_when")."""
    checker = state.updates
    a = checker.auto_status(public=False)
    if a is None:
        return None
    offered = checker.offered()
    version = str(((offered or {}).get("latest") or {}).get("version") or "")
    source = (offered or {}).get("source") or {}
    approved = a.get("approved") or None
    return {**a, "version": version,
            "reason_texts": [reason_text(r, source) for r in a.get("reasons") or []],
            # (what it waits for, in the page's language)
            "busy": _guards.busy(state, live=False) if a["state"] == "waiting-busy" else [],
            # (the live changes its restart drops: they don't hold it up)
            "live": _guards.live_changes_text(state),
            "next_try": _local(a.get("next_try_at")),
            "next_window": _local((a.get("window") or {}).get("next_at")),
            "node_window": _local((a.get("window") or {}).get("node_at")),
            "ends": _local((a.get("window") or {}).get("ends_at")),
            "approved_when": _when((approved or {}).get("at"))}


def early_text(e: dict[str, Any]) -> str:
    """An early-ring node and what it shows of the release, for the page: "A: yes",
    "B: not yet (runs 3.4.0)" ... (policy.EARLY_STATES)."""
    name, state = str(e.get("node") or "?"), e.get("state")
    if state == "healthy":
        return _("{0}: yes").format(name)
    if state == "checking":
        return _("{0}: not yet (just started, or checking itself)").format(name)
    if state == "shared":
        return _("{0}: not taken (another node uses its node ID too)").format(name)
    if state == "installing":
        return _("{0}: not yet (installing)").format(name)
    if state == "failed":
        return _("{0}: its installation failed").format(name)
    if state == "rolled-back":
        return _("{0}: rolled back").format(name)
    if state == "silent":
        return _("{0}: not heard from since {1}").format(name, _local(e.get("heard_at")))
    return _("{0}: not yet (runs {1})").format(name, e.get("version") or "?")


def ring_view(state: AppState) -> Optional[dict[str, Any]]:
    """What the pages show of the update ring (None while updates are off): the checker's
    ring_status() with "used" (the ring changes something here: this node in the early
    ring, a wait, an early-ring node, a release held), "auto" (the mode auto installs the
    release by itself here), "approval" (... once an admin approved it), "early_texts"
    (each early-ring node, early_text()),
    "silent_since" (the held_by node's last answer, for a hold by silence) and, the
    server's local time, "ready" (the main ring's wait ends) and "install_on" (the mode
    auto: when this node installs it, the wait's end or its own start in the window after
    it)."""
    checker = state.updates
    r = checker.ring_status()
    if r is None:
        return None
    s = checker.settings
    auto = checker.auto_status(public=False)
    by_itself = auto is not None and auto["state"] not in ("off", "nothing", "manual")
    install_on = ""
    if by_itself and r["gate"] == "waiting" and r["ready_at"]:
        at = float(r["ready_at"])
        node = str(getattr(state.config, "instance_id", "") or "")
        # (it runs through the windows until then: no catching up)
        install_on = _local(max(at, _policy.node_from(s.window, at, node, at,
                                                      checker.started_at)))
    held = next((e for e in r["early"] if e["node"] == r["held_by"]), None)
    return {**r, "used": r["ring"] == "early" or r["wait_days"] > 0 or bool(r["early"])
            or r["gate"] != "open",
            "auto": by_itself,
            # (it waits for an admin's approval first: installed by itself once approved)
            "approval": auto is not None and auto["state"] == "approval-needed",
            "early_texts": [early_text(e) for e in r["early"]],
            "silent_since": _local((held or {}).get("heard_at") or r.get("held_at")),
            "ready": _local(r["ready_at"]), "install_on": install_on}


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
            "how": _how(state, version) if r["state"] != "rejected" else None,
            "install": install_view(state)}


def result_banner(state: AppState, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """What the dashboard tells an admin about the last installation, for a day after it
    ended: {"state": installed / rolled-back / failed, "version", "old" (the version it
    replaced, or was to), "detail", "when"}; None when there is nothing (recent) to tell."""
    last = state.updates.last()
    at = (last or {}).get("at")
    if last is None or not isinstance(at, (int, float)) or \
            (time.time() if now is None else now) - at > RESULT_SHOWN_S:
        return None
    return {"state": last.get("state", ""), "version": last["to"],
            "old": last.get("from", ""), "detail": str(last.get("detail") or ""),
            "when": _when(at)}


def form_values(s: UpdateSettings) -> dict[str, Any]:
    """Settings -> Updates' form filled in from UpdateSettings `s` (a refused form is filled
    in from what it sent: settings.py)."""
    return {"mode": s.mode, "sources": "\n".join(x.label() for x in s.sources),
            "check_every_h": s.check_every_h, "require_github_match": s.require_github_match,
            "days": list(s.window.days), "start": s.window.start,
            "length_min": s.window.length_min, "missed": s.window.missed,
            "allow_peer_install": s.allow_peer_install is True, "ring": s.ring,
            "ring_wait_days": s.ring_wait_days}


def _source_label(entry: dict[str, Any]) -> str:
    """A source root's installer trusts, as Settings -> Updates writes a source."""
    where = str(entry.get("path") or entry.get("url") or "")
    return f"{entry.get('kind')} {where}".strip()


def _same_place(a: str, b: str) -> bool:
    return a.rstrip("/\\") == b.rstrip("/\\") or (
        os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b)))


def untrusted_sources(s: UpdateSettings, trusted: list[dict[str, str]]) -> list[str]:
    """The configured sources (GitHub, folders, web servers) root's installer does not
    accept, as their lines in Settings -> Updates."""
    out = []
    for source in s.sources:
        if source.kind not in ("github", "folder", "url"):
            continue
        if not any(t.get("kind") == source.kind and _same_place(
                str(t.get("path") or t.get("url") or ""), source.where()) for t in trusted):
            out.append(source.label())
    return out


def view(state: AppState) -> dict[str, Any]:
    """Settings -> Updates: the settings, what the last check found and when the next one
    comes, how this installation is updated and what it installs by itself (admins only:
    it names the folders and URLs)."""
    checker = state.updates
    s = checker.settings
    r = recheck(checker.result) if s.active and checker.result else {}
    latest = r.get("latest") or {}
    version = str(latest.get("version") or "")
    trusted = checker.trusted
    return {"form": form_values(s),
            "state": r.get("state", "pending") if s.active else "off",
            "checked": _when(r.get("checked_at")), "next": _when(checker.next_at),
            "latest": latest, "version": version, "current": __version__,
            "source": r.get("source") or {},
            "verification": r.get("verification") or {},
            "problems": [problem_text(p["code"], p["args"]) for p in r.get("problems") or []],
            "sources": r.get("sources") or [],
            "how": _how(state, version or __version__),
            "kind": _howto.install_kind(), "manual_min_s": int(MANUAL_MIN_S),
            "install": install_view(state),
            # the Linux binary under systemd: what root's installer accepts
            "trusted": [_source_label(t) for t in trusted] if trusted is not None else None,
            "untrusted": untrusted_sources(s, trusted) if trusted is not None else [],
            # (root's installer trusts no cluster node: a release from one is installed
            # only when a source it trusts has the same)
            "peers_untrusted": [x.label() for x in s.sources if x.kind == "peer"]
            if trusted is not None else [],
            # folders of another system kept in config.json, not used here
            "elsewhere": [_source_label(e) for e in s.elsewhere]}


def confirm(state: AppState, version: str) -> dict[str, Any]:
    """The step before an installation (Settings -> Updates, ?install=<version>): whether
    `version` is what can be installed now, what installing it interrupts, the clients it
    disconnects, and whether the release needs an approval."""
    iv = install_view(state)
    counts = _guards.counts(state)
    clients = counts["clients"] + counts["can_clients"]
    return {"version": version, "valid": bool(version) and iv["offer"] == version,
            "busy": _guards.busy(state), "clients": clients,
            "clients_text": ngettext("{0} connected client will be disconnected.",
                                     "{0} connected clients will be disconnected.",
                                     clients).format(clients) if clients else "",
            "unverified": iv["unverified"], "restarts": iv["restarts"], "kind": iv["kind"]}


def refusal_text(e: InstallRefused, version: str) -> str:
    """Why an installation was not started, for the page (its language)."""
    if e.code == "off":
        return _("Updates are off: nothing is installed.")
    if e.code == "busy" and e.busy:
        return _("Installing now would interrupt what is listed below: tick “Install anyway” "
                 "to go on.")
    if e.code == "busy":
        return _("An update is being downloaded or installed already, or waits for a "
                 "restart of ser2netweb.")
    if e.code == "not-found":
        return _("ser2netweb {0} is not the release the update check offers now: see the "
                 "status below.").format(version)
    if e.code == "approval-needed":
        return _("ser2netweb {0} could not be verified completely: tick the approval to "
                 "install it.").format(version)
    return _("This installation can’t install the update by itself: {0}").format(e)


def approval_refusal_text(e: InstallRefused, version: str) -> str:
    """Why an approval (or its withdrawal) was refused, for the page (its language)."""
    if e.code == "off":
        return _("Updates are off: nothing is approved.")
    if e.code == "not-auto":
        return _("Approvals are for the mode Automatic: in this mode an admin installs a "
                 "release with Install.")
    if e.code == "not-needed":
        return _("ser2netweb {0} needs no approval: it is installed in the maintenance "
                 "window by itself.").format(version)
    return _("ser2netweb {0} is not the release the update check offers now: see the "
             "status below.").format(version)


def _admin_token(request: Request, state: AppState) -> bool:
    """An admin token, or one with the scope fleet-update (3.5.0: another node's Fleet
    updates page; its scope lets it reach these routes and nothing else)."""
    token = getattr(request.state, "api_token", None)
    role = token.role if token is not None else state.config.api_token_role
    return role == "admin" or auth.scope_may_install(token)


def _admin_role(request: Request, state: AppState) -> bool:
    """An admin token, by its role alone (no scope gives what only an admin may do)."""
    token = getattr(request.state, "api_token", None)
    role = token.role if token is not None else state.config.api_token_role
    return role == "admin" and not auth.token_scope(token)


def _caller(request: Request) -> str:
    token = getattr(request.state, "api_token", None)
    return token.audit_label if token is not None else "api-token"


async def _json_object(request: Request,
                       required: bool) -> tuple[Optional[dict], Optional[Response]]:
    """(the request's JSON object, None), or (None, the 400 answer): a body that is no
    JSON object, or has text that can't be written as UTF-8 (an unpaired surrogate escape:
    neither an answer nor config.json could hold it); an empty one is {} unless `required`."""
    raw = await request.body()
    if not raw.strip() and not required:
        return {}, None
    try:
        body = await request.json()
        spot = unstorable_text(body)   # (raises RecursionError for one nested too deeply)
    except HTTPException:
        raise
    except Exception:
        return None, JSONResponse({"error": "invalid_json"}, status_code=400)
    if spot is not None:
        return None, JSONResponse({"error": "invalid_json", "detail": (
            f"{spot}: an unpaired surrogate escape (\\ud800 to \\udfff)")}, status_code=400)
    if not isinstance(body, dict):
        return None, JSONResponse({"error": "invalid_json", "detail": "object expected"},
                                  status_code=400)
    return body, None


def api_routes(state: AppState) -> list[Route]:
    """GET / POST /api/v1/updates, POST .../install and POST .../approve (they read
    `state` only when called)."""
    from ..api import API_PREFIX
    from .common import client_ip

    def answer(out: dict[str, Any], whole: bool = True) -> dict[str, Any]:
        """The status with how this installation is updated to the release found (`whole`:
        with its folder, for an admin's calls and another node's Fleet updates page)."""
        if out["state"] != "off":
            offered = state.updates.offered()
            if offered is not None and offered.get("state") != "rejected":
                version = str((offered.get("latest") or {}).get("version") or "")
                how = _howto.howto(version, service_name=getattr(state, "service_name", ""))
                out["how"] = how.view() if whole else how.without_paths()
        return out

    async def get_updates(request: Request) -> JSONResponse:
        if state.config.updates.active:
            await state.updates.refresh()
        token = getattr(request.state, "api_token", None)
        return JSONResponse(answer(state.updates.status(), whole=(
            _admin_token(request, state)
            or any(s in FLEET_SCOPES for s in auth.token_scopes(token)))))

    async def check_updates(request: Request) -> Response:
        if not _admin_token(request, state):
            return JSONResponse({"error": "forbidden",
                                 "detail": "checking for updates needs an admin token"},
                                status_code=403)
        _body, bad = await _json_object(request, required=False)
        if bad is not None:
            return bad
        if not state.config.updates.active:
            return JSONResponse({"error": "updates_off",
                                 "detail": "updates.mode is off: nothing is checked"},
                                status_code=409)
        out, asked = await state.updates.check_now()
        if asked:
            state.audit(client_ip(request), "update_check", out.get("state", ""),
                        user=_caller(request))
        return JSONResponse({**answer(out), "checked": asked})

    async def approve_update(request: Request) -> Response:
        if not _admin_token(request, state):
            return JSONResponse({"error": "forbidden",
                                 "detail": "approving an update needs an admin token"},
                                status_code=403)
        body, bad = await _json_object(request, required=True)
        if bad is not None or body is None:
            return bad or JSONResponse({"error": "invalid_json"}, status_code=400)
        version = body.get("version")
        approve = body.get("approve", True)
        unknown = sorted(set(body) - {"version", "approve"})
        if not isinstance(version, str) or not version.strip() or unknown \
                or not isinstance(approve, bool):
            return JSONResponse({"error": "invalid_request", "detail": (
                f"unknown field(s): {', '.join(unknown)}" if unknown else
                "version: the release to approve (text); approve: true (the default) or "
                "false (withdraw the approval)")}, status_code=400)
        try:
            # (a token with a scope approves only what this node verified itself)
            await state.updates.approve(
                version.strip()[:64], by=_caller(request), ip=client_ip(request),
                approve=approve,
                verified_only=bool(auth.token_scope(getattr(request.state, "api_token", None))))
        except InstallRefused as e:
            error = {"off": "updates_off", "not-auto": "not_auto", "not-found": "not_found",
                     "not-needed": "not_needed",
                     "not-verified": "not_verified"}.get(e.code, "not_found")
            return JSONResponse({"error": error, "detail": str(e)}, status_code=409)
        return JSONResponse(answer(state.updates.status(public=False)))

    async def install_update(request: Request) -> Response:
        if not _admin_token(request, state):
            return JSONResponse({"error": "forbidden",
                                 "detail": "installing an update needs an admin token"},
                                status_code=403)
        body, bad = await _json_object(request, required=True)
        if bad is not None or body is None:
            return bad or JSONResponse({"error": "invalid_json"}, status_code=400)
        version = body.get("version")
        flags = {k: body.get(k, False) for k in ("force", "approve_unverified", "drop_live")}
        unknown = sorted(set(body) - {"version", *flags})
        if not isinstance(version, str) or not version.strip() or unknown \
                or not all(isinstance(v, bool) for v in flags.values()):
            return JSONResponse({"error": "invalid_request", "detail": (
                f"unknown field(s): {', '.join(unknown)}" if unknown else
                "version: the release to install (text); force, approve_unverified, "
                "drop_live: true or false")}, status_code=400)
        # a token with a scope (another node's Fleet updates page) installs only a release
        # this node verified itself: approve_unverified is an admin token's
        scoped = bool(auth.token_scope(getattr(request.state, "api_token", None)))
        if scoped and flags["approve_unverified"]:
            return JSONResponse({"error": "forbidden", "detail": (
                "a token with a scope installs only a release this node verified itself: "
                "approve_unverified needs an admin token")}, status_code=403)
        if scoped:
            await state.updates.refresh()
            mine, why = state.updates.verified_here(version.strip())
            offered = state.updates.offered() or {}
            if not mine and (offered.get("latest") or {}).get("version") == version.strip():
                return JSONResponse({"error": "not_verified", "detail": (
                    f"ser2netweb {version.strip()} is not verified by this node itself "
                    f"({why}): only an admin token installs it")}, status_code=409)
        try:
            await state.updates.install(version.strip(), by=_caller(request),
                                        ip=client_ip(request), verified_only=scoped, **flags)
        except InstallRefused as e:
            error = {"off": "updates_off", "busy": "busy", "not-found": "not_found",
                     "approval-needed": "approval_needed"}.get(e.code, "not_installable")
            return JSONResponse({"error": error, "detail": str(e),
                                 **({"busy": e.busy} if e.busy else {})}, status_code=409)
        return JSONResponse(answer(state.updates.status(public=False)), status_code=202)

    return [Route(API_PREFIX + PATH, get_updates, methods=["GET"]),
            Route(API_PREFIX + PATH, check_updates, methods=["POST"]),
            Route(API_PREFIX + INSTALL_PATH, install_update, methods=["POST"]),
            Route(API_PREFIX + APPROVE_PATH, approve_update, methods=["POST"])]


def openapi_schemas() -> dict[str, Any]:
    problem = {"type": "object", "properties": {
        "code": {"type": "string"}, "args": {"type": "array", "items": {"type": "string"}},
        "text": {"type": "string", "description": "the problem in words (English)"}}}
    ring = {
        "type": "object",
        "description": "The update ring (API 1.8.0, feature `update-rings`): a node in the "
                       "early ring takes a release as it comes; one in the main ring (the "
                       "default) installs the release found by itself only while its gate "
                       "is open: every early-ring node of the LAN cluster heard from in the "
                       "last 24 hours runs it (or a newer one) and its check of itself "
                       "passed, none failed it or was rolled back from it, one was seen "
                       "running it at all (silence opens nothing), and `wait_days` have "
                       "passed since then (with no early-ring node, or all of them silent "
                       "for 7 days: since this node found it). An admin's install and a "
                       "fleet rollout don't wait for it.",
        "properties": {
            "ring": {"type": "string", "enum": list(_policy.RINGS)},
            "wait_days": {"type": "integer", "minimum": 0, "maximum": 60},
            "gate": {"type": "string", "enum": list(_policy.GATES),
                     "description": "open: the ring holds nothing up; waiting: for the "
                                    "early-ring nodes `waiting_for`, or until `ready_at`; "
                                    "held: `held_by` failed it, was rolled back from it, or "
                                    "was installing it when it went silent (`hold`)"},
            "version": {"type": "string", "description": "the release the gate is about "
                                                         "(empty: none is offered)"},
            "why": {"type": "string", "description": "in words (English)"},
            "ready_at": {"type": "number", "nullable": True,
                         "description": "when the main ring's wait ends or ended (epoch "
                                        "seconds); null while the early ring does not run "
                                        "it yet, or it is held"},
            "waiting_for": {"type": "array", "items": {"type": "string"},
                            "description": "the early-ring nodes (names) that don't run it "
                                           "well yet"},
            "early": {"type": "array", "description": "each early-ring node this node "
                                                      "heard from",
                      "items": {"type": "object", "properties": {
                          "id": {"type": "string"}, "node": {"type": "string"},
                          "version": {"type": "string"},
                          "state": {"type": "string", "enum": list(_policy.EARLY_STATES),
                                    "description": "what it shows of `version`: healthy "
                                                   "(runs it or a newer one, its check of "
                                                   "itself passed, up 30 minutes), "
                                                   "checking, installing, behind (an older "
                                                   "version), failed, rolled-back, shared "
                                                   "(another node uses its node ID: not "
                                                   "taken), silent (not heard from for 24 "
                                                   "hours: not waited for; forgotten after "
                                                   "7 days)"},
                          "heard_at": {"type": "number"}}}},
            "held_by": {"type": "string", "nullable": True},
            "hold": {"type": "string", "enum": ["", "failed", "rolled-back", "silent"]},
            "held_at": {"type": "number", "nullable": True,
                        "description": "a hold by silence: when `held_by` was last heard "
                                       "from (it stays held after the node is forgotten: "
                                       "only its own later installation of the release "
                                       "that holds lifts it)"}}}
    auto = {
        "type": "object", "nullable": True,
        "description": "The mode auto (null in another mode): what it does with the release "
                       "found. Only a patch release this node verified itself is installed "
                       "without an admin, in the maintenance window; a minor or major "
                       "release, and one this node did not verify itself, waits for an "
                       "admin's approval (POST /updates/approve).",
        "properties": {
            "state": {"type": "string", "enum": list(_policy.AUTO_STATES),
                      "description": "off: not the mode auto; nothing: no release to "
                                     "install; manual: an admin installs it (`why`); "
                                     "approval-needed: an admin approves it first "
                                     "(`reasons`); waiting-download: it is downloaded and "
                                     "verified first; waiting-window: outside the "
                                     "maintenance window (`next_try_at`); waiting-busy: "
                                     "something runs that it would interrupt; install: it "
                                     "is installed now; installing: an installation runs; "
                                     "waiting-ring (API 1.8.0): this node is in the main "
                                     "ring, whose gate is not open (`ring`)"},
            "why": {"type": "string", "description": "in words (English)"},
            "reasons": {"type": "array", "items": {"type": "string",
                                                   "enum": list(_policy.REASONS)},
                        "description": "why an approval is needed: minor / major release, "
                                       "relay (verified only by the cluster node that "
                                       "relays it), unverified, unchecked (not compared "
                                       "with GitHub)"},
            "approved": {"type": "object", "nullable": True,
                         "description": "the admin's approval of the release found",
                         "properties": {"by": {"type": "string"},
                                        "at": {"type": "number"}}},
            "window": {"type": "object", "properties": {
                "in": {"type": "boolean", "description": "now is inside a maintenance "
                                                         "window"},
                "next_at": {"type": "number", "description": "when the next window "
                                                             "begins (epoch seconds)"},
                "ends_at": {"type": "number", "nullable": True,
                            "description": "when the window it is in ends"},
                "missed": {"type": "string", "enum": ["wait", "at-start"]},
                "catching_up": {"type": "boolean",
                                "description": "it was off during its last window and "
                                               "catches up (missed: at-start)"},
                "node_at": {"type": "number",
                            "description": "from when this node installs a release by "
                                           "itself (epoch seconds): its own start in the "
                                           "window it is in or the next one (the window's "
                                           "start plus a spread of up to half the window, "
                                           "at most 30 minutes, the same for its node ID), "
                                           "or when it catches up; a time that has passed "
                                           "while it may install now"}}},
            "next_try_at": {"type": "number", "nullable": True,
                            "description": "when it decides again (the window's start "
                                           "for this node, a retry)"},
            "ring": ring}}
    install = {
        "type": "object",
        "description": "Installing the release found by this installation itself "
                       "(Settings → Updates → Install).",
        "properties": {
            "available": {"type": "boolean", "description": "this installation can install "
                                                            "an update by itself"},
            "why": {"type": "string", "description": "why not (empty when it can)"},
            "kind": {"type": "string", "enum": ["", *_install.KINDS],
                     "description": "how it installs: the Windows service's or the Linux "
                                    "service's installer, the program file replaced in "
                                    "place (windows-exe, linux-exe), pip; empty: this kind "
                                    "of installation is updated with its own tool (`how`)"},
            "restarts": {"type": "boolean", "description": "the installer restarts "
                                                           "ser2netweb itself; false: it has "
                                                           "to be restarted afterwards"},
            "state": {"type": "string",
                      "enum": ["idle", "downloading", "staged", "installing",
                               "waiting-restart", "installed", "failed", "rolled-back"],
                      "description": "downloading: the release's file is fetched and "
                                     "verified; staged: it waits to be installed; "
                                     "installing: handed over to the installer, or the new "
                                     "version checks itself; waiting-restart: restart "
                                     "ser2netweb to finish; installed / failed / "
                                     "rolled-back: how the installation of `version` ended"},
            "version": {"type": "string", "description": "the version `state` is about"},
            "detail": {"type": "string",
                       "description": "why it failed; with idle: why the download of "
                                      "`version` did not work (English)"},
            "progress": {"type": "integer", "nullable": True,
                         "description": "per cent of the download (while downloading)"},
            "staged": {"type": "object", "nullable": True, "properties": {
                "version": {"type": "string"},
                "state": {"type": "string", "enum": ["available", "unverified"]},
                "source": {"type": "string"},
                "approved": {"type": "boolean", "description": "an admin approved this "
                                                               "unverified release"},
                "staged_at": {"type": "number"}}},
            "last": {"type": "object", "nullable": True,
                     "description": "the last installation",
                     "properties": {
                         "version": {"type": "string"}, "from": {"type": "string"},
                         "state": {"type": "string",
                                   "enum": ["installed", "failed", "rolled-back"]},
                         "detail": {"type": "string"}, "at": {"type": "number"}}},
            "auto": auto}}
    return {"UpdateStatus": {
        "type": "object",
        "description": "What this node's update check found (Settings → Updates). A folder, "
                       "an address or any other path is never named in the answer to a "
                       "GET, which any token may read: … stands in its place (but the "
                       "commands of `how` are whole for an admin token and one with a "
                       "Fleet scope).",
        "properties": {
            "mode": {"type": "string", "enum": ["off", "notify", "download", "auto"]},
            "current": {"type": "string", "description": "the version this node runs"},
            "ring": {"type": "string", "enum": list(_policy.RINGS),
                     "description": "this node's update ring (API 1.9.0, in every mode, "
                                    "also off; `install.auto.ring` says more in the mode "
                                    "auto)"},
            "ring_wait_days": {"type": "integer", "minimum": 0, "maximum": 60,
                               "description": "how many days the main ring waits (API "
                                              "1.9.0)"},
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
                       "description": "the source that answered: github, folder, url, "
                                      "peer"},
            "verification": {"type": "object", "additionalProperties": {"type": "string"},
                             "description": "sums: ok / failed; attestation (GitHub): ok, "
                                            "other, missing, listed, unknown; github (a "
                                            "folder, URL or cluster node): match, mismatch, "
                                            "missing, unreachable, skipped; relay (a "
                                            "cluster node): vouched (it compared the "
                                            "release with GitHub), none"},
            "problems": {"type": "array", "items": problem},
            "sources": {"type": "array", "items": {"type": "object", "properties": {
                "kind": {"type": "string"},
                "state": {"type": "string", "enum": ["answered", "failed"]}}}},
            "install": install,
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
    }, INSTALL_PATH: {
        "post": op("Install the release the update check found (an admin token)",
                   ("202", "UpdateStatus", "the installation has started: `install.state` "
                                           "says how far it is"),
                   "BadRequest", "Conflict", write=True,
                   body={"required": True, "content": {"application/json": {"schema": {
                       "type": "object", "required": ["version"], "properties": {
                           "version": {"type": "string",
                                       "description": "the release to install: the one the "
                                                      "check offers (`latest.version`)"},
                           "force": {"type": "boolean", "default": False,
                                     "description": "also when it interrupts something "
                                                    "(409 busy lists what)"},
                           "drop_live": {"type": "boolean", "default": False,
                                         "description": "live changes not saved as default "
                                                        "don't hold it up: its restart "
                                                        "drops them (what a rollout sends; "
                                                        "3.12.1)"},
                           "approve_unverified": {
                               "type": "boolean", "default": False,
                               "description": "the admin's approval of this version when "
                                              "its state is unverified (kept in the audit "
                                              "log)"}}}}}},
                   description="Downloads and verifies this installation's file of the "
                               "release (unless it is staged already), keeps config.json in "
                               "backups/ and hands over to the installer; `install` of "
                               "GET /updates then tells the progress and, after the "
                               "restart, how it ended (installed, failed, rolled-back). "
                               "Only where `install.available` is true. 409 `busy`: one is "
                               "under way, or it would interrupt what `busy` lists (a lent "
                               "CAN adapter, a capture, a replay, an import that waits) and "
                               "`force` is not set; `not_found`: not the release that is "
                               "offered (never an older or the same version, a pre-release "
                               "or a refused release); `not_installable`: this installation "
                               "or release can't (`detail` says why); `approval_needed`: an "
                               "unverified release without `approve_unverified`; "
                               "`updates_off`; `not_verified` (API 1.9.0): a token with "
                               "a scope (Fleet: monitor and update) installs only a release "
                               "this node verified itself. 403 for an operator or viewer "
                               "token, and for `approve_unverified` with a token with a "
                               "scope."),
    }, APPROVE_PATH: {
        "post": op("Approve the release found for the maintenance window (an admin token)",
                   ("200", "UpdateStatus", "the status: `install.auto` says what happens"),
                   "BadRequest", "Conflict", write=True,
                   body={"required": True, "content": {"application/json": {"schema": {
                       "type": "object", "required": ["version"], "properties": {
                           "version": {"type": "string",
                                       "description": "the release the check offers "
                                                      "(`latest.version`)"},
                           "approve": {"type": "boolean", "default": True,
                                       "description": "false: withdraw the approval"}}}}}},
                   description="The mode auto installs by itself only a patch release "
                               "this node verified itself; a minor or major release, and "
                               "one this node did not verify itself (`install.auto."
                               "reasons`), is installed in the next maintenance window "
                               "once an admin approved it (kept in update-state.json and "
                               "the audit log: update_approve / update_unapprove; dropped "
                               "when it is installed or another release is offered). "
                               "`approve`: false withdraws it. 409 `not_auto` (another "
                               "mode: install it with POST /updates/install), `not_found` "
                               "(not the release that is offered), `not_needed` (it needs "
                               "no approval), `updates_off`, `not_verified` (API 1.9.0: "
                               "a token with a scope approves only a release this node "
                               "verified itself, a minor or major one). 403 for an operator "
                               "or viewer token."),
    }}
