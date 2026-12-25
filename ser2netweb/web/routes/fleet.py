"""The Fleet updates page (3.5.0; ser2netweb/updates/fleet.py) and its REST API.

The page, signed-in admins only (it acts on other nodes):
  GET  /fleet                    the page: this node, the cluster's nodes, the remote nodes
  GET  /api/fleet/table          its table (with the X-CSRF-Token header: it asks the
                                 nodes)
  POST /api/fleet/action         refresh, check, approve, install or roll out the nodes
                                 ticked; the results (or the rollout's progress)
  GET  /api/fleet/results        the last action's results (asked again while it runs)
  GET  /api/fleet/add-form       "Add a node…": its address first
  POST /api/fleet/add            step 1 (the address: what it answers, its certificate),
                                 step 2 (the token: pasted, or made on the node with its
                                 admin's user name and password, which are not kept)
  POST /api/fleet/remove         remove a remote node
  POST /api/fleet/confirm        confirm the certificate a remote node presents now
  GET  /api/fleet/scan-form      "Scan the network…"
  POST /api/fleet/scan           start a scan; GET /api/fleet/scan: its progress

The REST API (an admin's token; no scope reaches these):
  GET    /api/v1/fleet/nodes                   every node of the page (no token in it)
  POST   /api/v1/fleet/nodes                   add a remote node
  DELETE /api/v1/fleet/nodes/{id}              remove one
  POST   /api/v1/fleet/nodes/{id}/certificate  confirm its certificate now
  POST   /api/v1/fleet/actions                 {action, nodes, ...}: as the page's buttons
  GET    /api/v1/fleet/actions                 the last action's results
and, on the node a page adds, with its admin's user name and password instead of a token
(the sign-in's limits, two-factor code, audit; the credentials are not kept):
  POST   /api/v1/fleet/enroll                  a token with one or more scopes, made now
and this node's own tokens with scopes (3.6.0):
  GET    /api/v1/scoped-tokens                 every one, for an admin's token (never a
                                               token or its hash)
  PATCH  /api/v1/scoped-tokens/{tid}           403 for every token: a token's scopes are
                                               credentials, changed by an admin's session
  PATCH  /api/scoped-tokens/{tid}              (an admin's web session, X-CSRF-Token)
                                               {"scopes": [...]}: its scopes changed, the
                                               token itself stays (nothing has to be given
                                               another one); also Settings -> REST API token
"""
from __future__ import annotations

import ipaddress
import json
import re
import secrets
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from ... import changes, notify
from ...config import (API_TOKEN_NAME, API_TOKEN_SCOPES, API_TOKENS_MAX, FLEET_NODES_MAX,
                       FLEET_SCOPES, ConfigError, ScopedToken, fleet_url_problem, new_api_token_id)
from ...i18n import _
from ...updates import fleet as _fleet
from ...updates import fleetnet
from ...updates import rollout as _rollout
from ...updates.fleet import FleetRefused
from ...updates.rollout import RolloutRefused
from .. import auth, totp
from ..starlette_compat import Route
from .common import Ctx, client_ip, csrf_failed, domid, read_form
from .updates import _admin_role, _caller, _json_object

if TYPE_CHECKING:
    from starlette.routing import BaseRoute

    from ...state import AppState

PAGE = "/fleet"
ENROLL_MAX_BODY = 16 * 1024      # the enrolment's body: a few short fields
FORM_LIMITS = {"max_fields": 600, "max_part_size": 16 * 1024}
_ACTIONS = (*_fleet.ACTIONS, "rollout")


# ---------------------------------------------------------------------------- texts
def status_text(code: str) -> str:
    """A node's state on the page (fleet.STATUSES), in its language."""
    return {"ok": _("reachable"), "unreachable": _("unreachable"),
            "token-refused": _("token refused"),
            "tls-changed": _("certificate changed"),
            "tls-unconfirmed": _("certificate not confirmed"),
            "plain-http": _("plain HTTP not allowed"),
            "not-ser2netweb": _("not a ser2netweb answer"),
            "error": _("error")}.get(code, code)


def why_text(code: str) -> str:
    """Why an action does not take a node (fleet._can's codes), in the page's language."""
    return {"offline": _("it does not answer"),
            "monitor-only": _("added monitor only"),
            "no-token": _("its token may not check, approve or install updates"),
            "no-manage": _("it does not take update requests from other nodes (Settings → "
                           "Updates there: let other cluster nodes install updates; 3.5.0 "
                           "or later for Check now and Approve)"),
            "off": _("its updates are off"),
            "not-auto": _("approvals are for the mode Automatic"),
            "nothing": _("its update check offers nothing for this"),
            "by-hand": _("it does not install an update by itself: run its command"),
            }.get(code, code)


def refusal_text(e: FleetRefused) -> str:
    """Why adding a node, an action or a scan was refused, in the page's language."""
    return {"plain-http": _("An http:// address is used only with “I trust this network”: "
                            "the token crosses the network in clear. Use https:// if you "
                            "can."),
            "tls-unconfirmed": _("Confirm the node’s certificate fingerprint first."),
            "tls-mismatch": _("The node presents another certificate than the one "
                              "confirmed: compare its fingerprint again (Settings → Admin "
                              "TLS on that node)."),
            "exists": _("This address is a remote node already."),
            "full": _("There are as many remote nodes as there can be: remove one first."),
            "busy": _("An action on the fleet is under way: wait for its end."),
            "token-refused": _("The node refused the token: check it, or make a new one "
                               "there."),
            "credentials": _("The node refused the user name, the password or the "
                             "two-factor code (an admin’s local account is needed)."),
            "too-many": _("The node refused more attempts for now: wait a few minutes."),
            "forbidden": _("The node does not let this account make a token: an admin’s "
                           "local account is needed."),
            "https-only": _("A user name and password are sent only over https://: for an "
                            "http:// address, paste a token made on the node."),
            "old": _("This node runs a version before 3.5.0, which can’t make a token this "
                     "way: make one in its Settings → REST API token and paste it."),
            "old-scopes": _("This node runs a version before 3.6.0, which makes tokens with "
                            "a fleet scope only: reading its traffic history needs 3.6.0 "
                            "there."),
            "not-found": _("The node is not on this page any more: refresh the table."),
            }.get(e.code, "") or _("Not done: {0}").format(str(e))


def scan_refusal_text(english: str) -> str:
    """Why a scan was not started (fleetnet.ScanRefused's English text), in the page's
    language; the text itself when it is not one of these."""
    for pattern, text in (
            (r"(.*) is not an address range such as 192\.168\.1\.0/24",
             _("{0} is not an address range such as 192.168.1.0/24")),
            (r"(\S+) has (\d+) addresses: a scan covers at most (\d+) \(a /24\)",
             _("{0} has {1} addresses: a scan covers at most {2} (a /24)")),
            (r"(\S+) stands for IPv4 addresses .*",
             _("{0} stands for IPv4 addresses (IPv4-mapped, 6to4, Teredo, NAT64): scan the "
               "IPv4 range itself")),
            (r"(\S+) is an IPv6 link-local range: .*",
             _("{0} is an IPv6 link-local range, which a scan can’t reach (its addresses "
               "need a network interface): scan a range of the nodes’ other addresses "
               "(IPv4, or IPv6 of fd00::/8)")),
            (r"(\S+) is not a private, link-local(?: \(IPv4\))? or loopback range: .*",
             _("{0} is not a private, link-local or loopback range: a scan covers this "
               "site’s own network only")),
            (r"1 to (\d+) ports of 1\.\.65535", _("1 to {0} ports of 1..65535"))):
        if m := re.fullmatch(pattern, english, re.S):
            return text.format(*m.groups())
    return english


def scope_text(token: Optional[dict[str, Any]]) -> str:
    """What a remote node's token may do there, for the page."""
    if not token:
        return ""
    scopes = token.get("scopes") or ([token["scope"]] if token.get("scope") else [])
    if scopes:
        from .common import scope_text as names
        return names(scopes)
    if token.get("full"):
        return _("a full admin token: it grants more than this page needs")
    if token.get("role") == "operator":
        return _("an operator token: monitor only")
    return _("a {0} token: monitor only").format(token.get("role") or "viewer")


def default_range(state: AppState) -> str:
    """The scan form's range: the /24 of the address this node advertises (a private
    one), else ""."""
    ip = state.cluster.advertised()[0]
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    if addr.version != 4 or addr.is_global or addr.is_unspecified or addr.is_loopback:
        return ""
    return str(ipaddress.ip_network(f"{addr}/24", strict=False))


def node_view(row: dict[str, Any]) -> dict[str, Any]:
    """A node as GET /api/v1/fleet/nodes answers it: what the page shows, never a
    token."""
    token = row.get("token") or {}
    return {
        "key": row.get("key", ""), "kind": row.get("kind", ""), "name": row.get("name", ""),
        "addr": row.get("addr", ""), "url": row.get("url") or "",
        "id": row.get("instance") or (row.get("id") if not row.get("remote") else ""),
        "version": row.get("version", ""), "online": bool(row.get("online")),
        "status": row.get("status", ""), "detail": row.get("detail", ""),
        "seen_at": row.get("seen_at"), "install_kind": row.get("install_kind", ""),
        "self_update": bool(row.get("self_update")), "restarts": bool(row.get("restarts")),
        "how": row.get("how"), "may_install": bool(row.get("may_install", True)),
        "manage": bool(row.get("manage")),
        "updates": {k: v for k, v in (row.get("updates") or {}).items()
                    if k not in ("how",)},
        "ring": row.get("ring", ""), "ring_wait_days": row.get("ring_wait_days", -1),
        "can": row.get("can") or {},
        **({"token": {"role": token.get("role", ""), "scope": token.get("scope", ""),
                      "scopes": list(token.get("scopes") or []),
                      "history": bool(token.get("history")),
                      "full": bool(token.get("full"))}} if row.get("kind") == "remote"
           else {}),
        **({"tls": row.get("tls", ""), "fingerprint": row.get("fingerprint", ""),
            "pinned": row.get("pinned", ""), "plain_http": bool(row.get("plain_http"))}
           if row.get("kind") == "remote" else {}),
        **({"same_as": row["same_as"]} if row.get("same_as") else {})}


# ---------------------------------------------------------------------------- the page
def routes(ctx: Ctx) -> list[BaseRoute]:
    state, render = ctx.state, ctx.render

    def denied(request: Request) -> Optional[Response]:
        """A signed-in admin only: the page acts on other nodes with tokens kept here."""
        if deny := ctx.require_role(request, "admin"):
            return deny
        if ctx.is_anonymous(request):
            return PlainTextResponse(_("Sign in to manage other nodes."), status_code=403)
        return None

    def get_denied(request: Request) -> Optional[Response]:
        """denied(), and for a GET that asks the nodes: the X-CSRF-Token header (htmx sends
        it, a link from another site can't)."""
        if deny := denied(request):
            return deny
        if not auth.csrf_token_matches(request, request.headers.get("x-csrf-token")):
            return csrf_failed()
        return None

    async def table(request: Request, *, fresh: bool = False, chosen: Optional[set] = None,
                    headers: Optional[dict[str, str]] = None) -> Response:
        rows = await state.fleet.survey(fresh=fresh)
        versions = _rollout.candidates(rows)
        for r in rows:
            r["dom"] = domid(r["key"] or r["addr"])
            r["status_text"] = status_text(r.get("status", ""))
            r["scope_text"] = scope_text(r.get("token"))
            r["why"] = {a: why_text(c) for a, c in (r.get("can") or {}).items() if c}
        return await ctx.arender(request, "_fleet_table.html", headers=headers, rows=rows,
                                 versions=versions, chosen=chosen or set(),
                                 batch_max=_rollout.BATCH_MAX,
                                 cluster_on=state.config.cluster.active)

    async def page(request: Request) -> Response:
        if deny := denied(request):
            return deny
        return render(request, "fleet.html", cluster_on=state.config.cluster.active,
                      count=len(state.config.fleet.nodes))

    async def fleet_table(request: Request) -> Response:
        if deny := get_denied(request):
            return deny
        return await table(request, fresh=request.query_params.get("fresh") == "1")

    def results_panel(request: Request, headers: Optional[dict[str, str]] = None,
                      status_code: int = 200, error: str = "") -> Response:
        r = state.fleet.status()
        return render(request, "_fleet_results.html", headers=headers, status_code=status_code,
                      r=r if r.get("state") != "none" else None,
                      running=r.get("state") == "running", error=error)

    async def fleet_results(request: Request) -> Response:
        if deny := get_denied(request):
            return deny
        r = state.fleet.status()
        # (the poll that sees the end has the table asked again)
        ended = request.query_params.get("running") == "1" and r.get("state") == "done"
        return results_panel(request, headers={"HX-Trigger": "refreshFleet"} if ended else None)

    def rollout_panel(request: Request, headers: Optional[dict[str, str]] = None) -> Response:
        r = state.rollout.status()
        return render(request, "_rollout.html", headers=headers,
                      r=r if r.get("state") != "none" else None,
                      running=r.get("state") in _rollout.ACTIVE, counts=_rollout.counts(r))

    async def fleet_action(request: Request) -> Response:
        if deny := denied(request):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        action = form.get("action", "")
        keys = form.getlist("node")
        version = form.get("version", "").strip()
        force = form.get("force") in ("1", "on")
        by, ip = ctx.actor(request), client_ip(request)
        if action not in _ACTIONS:
            return results_panel(request, status_code=400, error=_("Unknown action"))
        if not keys:
            return results_panel(request, status_code=400,
                                 error=_("Tick one or more nodes first."))
        if action == "rollout":
            try:
                batch = int(form.get("batch", "1"))
            except ValueError:
                batch = 0
            rows = await state.fleet.survey(fresh=False)
            version = version or _rollout.default_version(rows)
            if not 1 <= batch <= _rollout.BATCH_MAX or not version:
                return results_panel(request, status_code=400, error=_(
                    "Choose the release to roll out, and 1 to {0} nodes at a time.").format(
                        _rollout.BATCH_MAX))
            from .cluster import rollout_refusal_text, too_many_nodes_text, why_not_text

            if too_many := too_many_nodes_text(keys):
                return results_panel(request, status_code=400, error=too_many)
            try:
                await state.rollout.start(version, keys, canary=form.get("canary") or None,
                                          batch=batch, force=force, by=by, ip=ip)
            except RolloutRefused as e:
                why = "; ".join(f"{_name(rows, k)}: {why_not_text(_code(w))}"
                                for k, w in list(e.nodes.items())[:10])
                return results_panel(request, status_code=400, error=(
                    rollout_refusal_text(e, version) + (f" {why}" if why else "")))
            return rollout_panel(request)
        try:
            await state.fleet.act(action, keys, version=version, force=force, by=by, ip=ip)
        except FleetRefused as e:
            return results_panel(request, status_code=400, error=refusal_text(e))
        return results_panel(request)

    # ---- adding a node ----
    def add_form(request: Request, status_code: int = 200, **values: Any) -> Response:
        v = {"step": 1, "label": "", "url": "", "plain_http_trusted": False,
             "may_install": True, "history": False, "how": "paste", "user": "",
             "fingerprint": "", "ca_valid": False, "error": "", "scope_hint": "", **values}
        return render(request, "_fleet_add.html", status_code=status_code, **v)

    async def fleet_add_form(request: Request) -> Response:
        if deny := get_denied(request):
            return deny
        url = request.query_params.get("url", "")[:512]
        return add_form(request, url=url, label=request.query_params.get("name", "")[:64])

    async def fleet_add(request: Request) -> Response:
        if deny := denied(request):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        step = form.get("step", "1")
        values: dict[str, Any] = {
            "label": form.get("name", "").strip()[:64], "url": form.get("url", "").strip()[:512],
            "plain_http_trusted": form.get("plain_http_trusted") in ("1", "on"),
            "may_install": form.get("may_install") in ("1", "on"),
            # (3.6.0: the token made there may read the traffic history too)
            "history": form.get("history") in ("1", "on"),
            "how": "create" if form.get("how") == "create" else "paste",
            "user": form.get("user", "").strip()[:256]}
        if problem := fleet_url_problem(values["url"]):
            return add_form(request, 400, **values, error=_("Not done: {0}").format(problem))
        try:
            probe = await state.fleet.probe(values["url"],
                                            plain_http_trusted=values["plain_http_trusted"])
        except FleetRefused as e:
            return add_form(request, 400, **values, error=refusal_text(e))
        values.update(url=probe["url"], fingerprint=probe["fingerprint"],
                      ca_valid=probe["ca_valid"], https=probe["https"])
        if step != "2":
            return add_form(request, **values, step=2)
        pinned = form.get("tls_sha256", "")
        if probe["https"] and (form.get("confirm") not in ("1", "on") or pinned != probe[
                "fingerprint"]):
            return add_form(request, 400, **values, step=2, error=_(
                "Tick that the fingerprint is the node’s (compare it with Settings → Admin "
                "TLS on that node)."))
        token = form.get("token", "").strip()
        by, ip = ctx.actor(request), client_ip(request)
        made = ""   # (the name of a token the node made for this page, until it is added)
        note = ""   # (the token has fewer scopes than ticked: a node before 3.6.0)
        if values["how"] == "create" and not probe["https"]:
            return add_form(request, 400, **values, step=2, error=refusal_text(
                FleetRefused("https-only", "https:// only")))
        if values["how"] == "create":
            # (Fleet.add checks these too, but only once the node has made a token)
            for code, known in (("exists", probe["url"] in state.fleet.known_urls()),
                                ("full", len(state.fleet.nodes) >= FLEET_NODES_MAX)):
                if known:
                    return add_form(request, 400, **values, step=2, error=refusal_text(
                        FleetRefused(code, code)))
            # the scopes ticked: the fleet one by "may install updates", History: read
            scopes = ["fleet-update" if values["may_install"] else "fleet-monitor"]
            if values["history"]:
                scopes.append("history-read")
            label = _label_for(state)
            try:
                token, got = await state.fleet.enroll_scopes(
                    url=probe["url"], tls_sha256=probe["fingerprint"],
                    plain_http_trusted=values["plain_http_trusted"], user=values["user"],
                    password=form.get("password", ""), totp=form.get("totp", "").strip(),
                    scopes=scopes, label=label)
            except FleetRefused as e:
                state.log(f"fleet: {by} could not have a token made on {probe['url']}: "
                          f"{e.code}: {e}")
                return add_form(request, 400, **values, step=2, error=refusal_text(e))
            made = label
            if "history-read" in scopes and "history-read" not in got:
                note = refusal_text(FleetRefused("old-scopes", ""))
        elif problem := _fleet.token_problem(token):
            state.log(f"fleet: the node at {probe['url']} was not added: {problem}")
            return add_form(request, 400, **values, step=2, error=_(
                "Enter the node’s REST API token (printable characters, no spaces)."))
        try:
            node = await state.fleet.add(
                name=values["label"], url=probe["url"], token=token,
                may_install=values["may_install"],
                plain_http_trusted=values["plain_http_trusted"],
                tls_sha256=probe["fingerprint"], by=by, ip=ip)
        except FleetRefused as e:
            if e.code in ("tls-mismatch", "tls-unconfirmed") and e.fingerprint:
                values.update(fingerprint=e.fingerprint, ca_valid=e.ca_valid)
            error = refusal_text(e)
            if made:   # (the node made a token that nothing here keeps: it is to be revoked)
                state.log(f"fleet: {probe['url']} made the token {made!r} for this node's "
                          f"page, but the node was not added ({e.code}): revoke the token "
                          "there (Settings -> REST API token)")
                ctx.audit(request, "fleet_node_add_failed",
                          f"{probe['url']}: {e.code}; the token {made} it made is not kept")
                error += " " + _("The node made the token “{0}” for this page, which is "
                                 "not kept here: revoke it there (Settings → REST API "
                                 "token).").format(made)
            return add_form(request, 400, **values, step=2, error=error)
        return render(request, "_fleet_added.html", node=node, note=note,
                      headers={"HX-Trigger": "refreshFleet"})

    async def fleet_remove(request: Request) -> Response:
        if deny := denied(request):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        try:
            await state.fleet.remove(form.get("id", ""), by=ctx.actor(request),
                                     ip=client_ip(request))
        except FleetRefused as e:
            return PlainTextResponse(refusal_text(e), status_code=(
                500 if e.code == "save-failed" else 404))
        return Response("", headers={"HX-Trigger": "refreshFleet"})

    async def fleet_confirm(request: Request) -> Response:
        if deny := denied(request):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        try:
            await state.fleet.confirm(form.get("id", ""), form.get("fingerprint", ""),
                                      by=ctx.actor(request), ip=client_ip(request))
        except FleetRefused as e:
            return PlainTextResponse(refusal_text(e), status_code=(
                500 if e.code == "save-failed" else 409))
        return Response("", headers={"HX-Trigger": "refreshFleet"})

    # ---- a token's scopes, changed in place (3.6.0): an admin's session, as the Settings
    # form (X-CSRF-Token: GuardMiddleware); no API token changes them
    async def scoped_tokens_patch(request: Request) -> Response:
        if deny := denied(request):
            return deny
        return await patch_token_scopes(state, request, ctx.actor(request),
                                        client_ip(request))

    # ---- the scan ----
    def scan_panel(request: Request, status_code: int = 200, error: str = "",
                   cidr: str = "", ports: str = "") -> Response:
        s = state.fleet.scan_status()
        return render(request, "_fleet_scan.html", status_code=status_code,
                      s=s if s.get("state") != "none" else None,
                      running=s.get("state") == "running", error=error,
                      cidr=cidr or s.get("cidr") or default_range(state),
                      ports=ports or ", ".join(str(p) for p in (
                          s.get("ports") or fleetnet.SCAN_PORTS_DEFAULT)),
                      max_addresses=fleetnet.SCAN_ADDRESSES_MAX)

    async def fleet_scan_form(request: Request) -> Response:
        if deny := get_denied(request):
            return deny
        return scan_panel(request)

    async def fleet_scan_start(request: Request) -> Response:
        if deny := denied(request):
            return deny
        form = await read_form(request, **FORM_LIMITS)
        cidr, raw = form.get("cidr", "").strip()[:64], form.get("ports", "")[:200]
        try:
            ports = [int(p) for p in raw.replace(",", " ").split()]
        except ValueError:
            ports = []
        try:
            await state.fleet.scan_start(cidr, ports, by=ctx.actor(request),
                                         ip=client_ip(request))
        except FleetRefused as e:
            text = _("A scan is under way already.") if e.code == "busy" else _(
                "The scan was not started: {0}").format(scan_refusal_text(str(e)))
            return scan_panel(request, 400, text, cidr, raw)
        return scan_panel(request)

    async def fleet_scan(request: Request) -> Response:
        if deny := get_denied(request):
            return deny
        return scan_panel(request)

    return [
        Route(PAGE, page),
        Route("/api/fleet/table", fleet_table),
        Route("/api/fleet/action", fleet_action, methods=["POST"]),
        Route("/api/fleet/results", fleet_results),
        Route("/api/fleet/add-form", fleet_add_form),
        Route("/api/fleet/add", fleet_add, methods=["POST"]),
        Route("/api/fleet/remove", fleet_remove, methods=["POST"]),
        Route("/api/fleet/confirm", fleet_confirm, methods=["POST"]),
        Route("/api/fleet/scan-form", fleet_scan_form),
        Route("/api/fleet/scan", fleet_scan_start, methods=["POST"]),
        Route("/api/fleet/scan", fleet_scan),
        Route("/api/scoped-tokens/{tid}", scoped_tokens_patch, methods=["PATCH"]),
    ]


def _name(rows: list[dict[str, Any]], key: str) -> str:
    return next((r["name"] for r in rows if r["key"] == key), key)


def _code(english: str) -> str:
    """A rollout refusal's English text back to its code (rollout.WHY_NOT; "gone": a node
    that is not there any more)."""
    if english == "not a node of this cluster":
        return "gone"
    return next((c for c, t in _rollout.WHY_NOT.items() if t == english), english)


def _label_for(state: AppState) -> str:
    """The name of a token a node makes for this one's page: fleet-<this node's
    name>-<6 hex digits>."""
    from ...config import node_label

    raw = "fleet-" + "".join(c if c.isalnum() and c.isascii() or c in "._-" else "-"
                             for c in node_label(state.config.admin_ui))
    # (a short random end: adding the node again after removing it makes another token)
    return (raw[:56].rstrip("-.") or "fleet") + "-" + secrets.token_hex(3)


def _enroll_failed(state: AppState, ip: str, user: str, why: str) -> None:
    """A refused enrolment: logged, recorded (bounded, as a failed sign-in) and notified
    as one."""
    name = user if any(u.username.casefold() == user.casefold() for u in state.config.users) \
        else auth.UNKNOWN_USER
    state.log(f"fleet enrolment refused for {name!r} from {ip}: {why}")
    state.failed_logins.add(ip, name, "fleet_enroll_failed", why)
    state.notifier.emit("login_failed", ip, "", notify.sign_in_detail(
        state.config.notifications, name, ip, "", f"fleet enrolment: {why}"))


# ---------------------------------------------------------------------------- REST
def api_routes(state: AppState) -> list[Route]:
    from ..api import API_PREFIX

    def forbidden(what: str) -> JSONResponse:
        return JSONResponse({"error": "forbidden", "detail": f"{what} needs an admin token"},
                            status_code=403)

    def refused(e: FleetRefused, status: int = 409) -> JSONResponse:
        error = e.code.replace("-", "_")
        if e.code == "save-failed":   # (as every other route's failed save)
            status = 500
        if e.code in ("unreachable",):
            status = 502
        if e.code in ("invalid", "scan"):
            status = 400
        if e.code == "not-found":
            status = 404
        return JSONResponse({"error": error, "detail": str(e),
                             **({"tls_sha256": e.fingerprint, "ca_valid": e.ca_valid}
                                if e.fingerprint else {})}, status_code=status)

    async def list_nodes(request: Request) -> Response:
        if not _admin_role(request, state):
            return forbidden("reading the fleet")
        fresh = request.query_params.get("fresh") in ("1", "true")
        rows = await state.fleet.survey(fresh=fresh)
        return JSONResponse({"nodes": [node_view(r) for r in rows]})

    async def add_node(request: Request) -> Response:
        if not _admin_role(request, state):
            return forbidden("adding a node")
        body, bad = await _json_object(request, required=True)
        if bad is not None or body is None:
            return bad or JSONResponse({"error": "invalid_json"}, status_code=400)
        fields = {"name", "url", "token", "may_install", "plain_http_trusted", "tls_sha256"}
        unknown = sorted(set(body) - fields)
        url, token = body.get("url"), body.get("token")
        flags = {k: body.get(k, d) for k, d in (("may_install", True),
                                                ("plain_http_trusted", False))}
        if unknown or not isinstance(url, str) or not isinstance(token, str) \
                or not isinstance(body.get("name", ""), str) \
                or not isinstance(body.get("tls_sha256", ""), str) \
                or not all(isinstance(v, bool) for v in flags.values()):
            return JSONResponse({"error": "invalid_request", "detail": (
                f"unknown field(s): {', '.join(unknown)}" if unknown else
                "url and token (text) are needed; name, tls_sha256: text; may_install, "
                "plain_http_trusted: true or false")}, status_code=400)
        try:
            node = await state.fleet.add(name=body.get("name", ""), url=url, token=token,
                                         tls_sha256=body.get("tls_sha256", ""),
                                         by=_caller(request), ip=client_ip(request), **flags)
        except FleetRefused as e:
            return refused(e)
        rows = await state.fleet.survey()
        row = next((r for r in rows if r.get("remote") == node.id), None)
        return JSONResponse(node_view(row) if row else {"key": _rollout.REMOTE + node.id},
                            status_code=201)

    async def delete_node(request: Request) -> Response:
        if not _admin_role(request, state):
            return forbidden("removing a node")
        nid = str(request.path_params["nid"])
        nid = nid[len(_rollout.REMOTE):] if nid.startswith(_rollout.REMOTE) else nid
        try:
            gone = await state.fleet.remove(nid, by=_caller(request), ip=client_ip(request))
        except FleetRefused as e:
            return refused(e)
        return JSONResponse({"deleted": _rollout.REMOTE + gone.id})

    async def confirm_certificate(request: Request) -> Response:
        if not _admin_role(request, state):
            return forbidden("confirming a certificate")
        body, bad = await _json_object(request, required=True)
        if bad is not None or body is None:
            return bad or JSONResponse({"error": "invalid_json"}, status_code=400)
        fp = body.get("tls_sha256")
        if not isinstance(fp, str) or set(body) - {"tls_sha256"}:
            return JSONResponse({"error": "invalid_request",
                                 "detail": "tls_sha256: the fingerprint the node presents"},
                                status_code=400)
        nid = str(request.path_params["nid"])
        nid = nid[len(_rollout.REMOTE):] if nid.startswith(_rollout.REMOTE) else nid
        try:
            await state.fleet.confirm(nid, fp, by=_caller(request), ip=client_ip(request))
        except FleetRefused as e:
            return refused(e)
        return JSONResponse({"key": _rollout.REMOTE + nid, "tls_sha256": fp.lower()})

    async def get_actions(request: Request) -> Response:
        if not _admin_role(request, state):
            return forbidden("reading the fleet's actions")
        return JSONResponse({"action": state.fleet.status(), "rollout": state.rollout.status()})

    async def post_actions(request: Request) -> Response:
        if not _admin_role(request, state):
            return forbidden("acting on the fleet")
        body, bad = await _json_object(request, required=True)
        if bad is not None or body is None:
            return bad or JSONResponse({"error": "invalid_json"}, status_code=400)
        action, nodes = body.get("action"), body.get("nodes")
        version, force = body.get("version", ""), body.get("force", False)
        batch, canary = body.get("batch", 1), body.get("canary")
        unknown = sorted(set(body) - {"action", "nodes", "version", "force", "batch",
                                      "canary"})
        if unknown or action not in _ACTIONS or not isinstance(nodes, list) or not nodes \
                or not all(isinstance(n, str) and n for n in nodes) \
                or not isinstance(version, str) or not isinstance(force, bool) \
                or not isinstance(batch, int) or isinstance(batch, bool) \
                or not 1 <= batch <= _rollout.BATCH_MAX \
                or not (canary is None or isinstance(canary, str)):
            return JSONResponse({"error": "invalid_request", "detail": (
                f"unknown field(s): {', '.join(unknown)}" if unknown else
                f"action: one of {', '.join(_ACTIONS)}; nodes: the keys of GET "
                "/fleet/nodes (a list, not empty); version: text; force: true or false; "
                f"batch (rollout): 1 to {_rollout.BATCH_MAX}; canary (rollout): a key")},
                status_code=400)
        by, ip = _caller(request), client_ip(request)
        if action == "rollout":
            if not version:
                return JSONResponse({"error": "invalid_request",
                                     "detail": "version: the release to roll out"},
                                    status_code=400)
            try:
                out = await state.rollout.start(version.strip(), nodes, canary=canary or None,
                                                batch=batch, force=force, by=by, ip=ip)
            except RolloutRefused as e:
                return JSONResponse({"error": e.code.replace("-", "_"), "detail": str(e),
                                     **({"nodes": e.nodes} if e.nodes else {})},
                                    status_code=409)
            return JSONResponse({"rollout": out}, status_code=202)
        try:
            out = await state.fleet.act(action, nodes, version=version.strip(), force=force,
                                        by=by, ip=ip)
        except FleetRefused as e:
            return refused(e, 404 if e.code == "not-found" else 409)
        return JSONResponse({"action": out}, status_code=202)

    async def enroll(request: Request) -> Response:
        return await _enroll(state, request)

    # ---- the tokens with scopes of this node (3.6.0): their scopes changed in place
    async def list_scoped(request: Request) -> Response:
        if not _admin_role(request, state):
            return forbidden("reading the tokens with scopes")
        used = state.api_token_used
        return JSONResponse({"tokens": [scoped_token_view(t, used.get(t.id))
                                        for t in state.config.scoped_api_tokens]})

    async def patch_scoped(request: Request) -> Response:
        # (a token's scopes are credentials: changed by an admin's web session only - the
        # Settings form, PATCH /api/scoped-tokens/{tid} -, as the history's sizes)
        return JSONResponse({"error": "forbidden", "detail": (
            "a token's scopes are changed by an admin in the web UI (Settings -> REST API "
            "token -> Scopes...): no API token changes them")}, status_code=403)

    return [
        Route(API_PREFIX + "/fleet/enroll", enroll, methods=["POST"],
              max_body_size=ENROLL_MAX_BODY),
        Route(API_PREFIX + "/scoped-tokens", list_scoped, methods=["GET"]),
        Route(API_PREFIX + "/scoped-tokens/{tid}", patch_scoped, methods=["PATCH"]),
        Route(API_PREFIX + "/fleet/nodes", list_nodes, methods=["GET"]),
        Route(API_PREFIX + "/fleet/nodes", add_node, methods=["POST"]),
        Route(API_PREFIX + "/fleet/nodes/{nid}", delete_node, methods=["DELETE"]),
        Route(API_PREFIX + "/fleet/nodes/{nid}/certificate", confirm_certificate,
              methods=["POST"]),
        Route(API_PREFIX + "/fleet/actions", get_actions, methods=["GET"]),
        Route(API_PREFIX + "/fleet/actions", post_actions, methods=["POST"]),
    ]


async def _enroll(state: AppState, request: Request) -> Response:
    """POST /api/v1/fleet/enroll: another node's Fleet updates page has this node make a
    token for it, with an admin's user name and password (and two-factor code) of a local
    account here. The sign-in's limits hold (per address and per user name, the password
    checks a few at a time, the two-factor codes per account); a refused try is recorded
    and notified as a failed sign-in (fleet_enroll_failed), a token made is in the audit
    log (api_token_enroll). The credentials are checked and forgotten: nothing of them is
    kept. A directory (LDAP) or SSO account can't (it has no password here, and a token
    must not outlive what the directory says of it): refused as a wrong password is."""
    cfg = state.config
    ip = client_ip(request)
    if not cfg.password_set:
        return JSONResponse({"error": "setup_incomplete"}, status_code=503)
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/json":   # (a page of another site can't send this one)
        return JSONResponse({"error": "unsupported_media_type",
                             "detail": "a JSON body (Content-Type: application/json)"},
                            status_code=415)
    try:
        body = json.loads(await request.body())
    except HTTPException:
        raise
    except (ValueError, UnicodeDecodeError, RecursionError):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    user, password = body.get("user") if isinstance(body, dict) else None, \
        body.get("password") if isinstance(body, dict) else None
    code = body.get("totp") if isinstance(body, dict) else None
    label = body.get("label") if isinstance(body, dict) else None
    # the token's scopes: "scope", one (3.5.0), or "scopes", one or more (3.6.0)
    scopes = _enroll_scopes(body) if isinstance(body, dict) else ()
    if not isinstance(body, dict) or set(body) - {"user", "password", "totp", "scope",
                                                  "scopes", "label"} \
            or not isinstance(user, str) or not user.strip() \
            or len(user) > auth.LOGIN_NAME_MAX or not isinstance(password, str) \
            or not (code is None or isinstance(code, str)) or not scopes \
            or not isinstance(label, str) or not API_TOKEN_NAME.fullmatch(label.strip()):
        return JSONResponse({"error": "invalid_request", "detail": (
            "user, password (text), scope (one of " + ", ".join(ENROLL_SCOPES) + ") or "
            "scopes (a list of them, not both), label (1-64 letters, digits, '.', '_' or "
            "'-') and totp (the two-factor code, when the account has two-factor sign-in) "
            "are needed")}, status_code=400)
    user, label = user.strip(), label.strip()
    scope = ",".join(scopes)   # (as the log and the audit record name them)
    if state.rate_limiter.blocked(ip) or state.name_limiter.blocked(user):
        return JSONResponse({"error": "too_many_attempts",
                             "detail": "too many attempts: wait a few minutes"},
                            status_code=429)
    work = state.password_work
    if work.busy():
        return JSONResponse({"error": "busy", "detail": "too many sign-ins at the same "
                             "time: try again in a moment"}, status_code=429)
    # counted before the password is checked, as a sign-in does (no await before this)
    state.rate_limiter.record_failure(ip)
    state.name_limiter.record_failure(user)
    account = cfg.get_user(user)
    local = account is not None and account.source == "local" and bool(account.password_hash)
    checked, version = (account.password_hash, account.pwd_version) \
        if local and account is not None else (auth.DUMMY_HASH, 0)
    ok = await work.run(auth.verify_password, password, checked)
    if ok and local and account is not None:   # (another password set meanwhile: a wrong one)
        account = auth.unchanged(cfg.get_user(user), account, checked, version)
    if not (ok and local) or account is None:
        _enroll_failed(state, ip, user, "wrong user name or password, or not a local account")
        return JSONResponse({"error": "unauthorized", "detail": (
            "wrong user name or password, or not a local account (a directory or SSO "
            "account can't make a token here)")}, status_code=401)
    if account.totp_on:
        if not code:
            return JSONResponse({"error": "totp_required",
                                 "detail": "the account's two-factor code is needed"},
                                status_code=401)
        if state.totp_limiter.blocked(account.username):
            return JSONResponse({"error": "too_many_attempts",
                                 "detail": "too many wrong codes: wait a few minutes"},
                                status_code=429)
        step = totp.verify(account.totp_secret, code,
                           state.totp_steps.get(account.username, -1))
        if step is None:
            state.totp_limiter.record_failure(account.username)
            _enroll_failed(state, ip, account.username, "wrong two-factor code")
            return JSONResponse({"error": "unauthorized",
                                 "detail": "wrong two-factor code"}, status_code=401)
        state.totp_steps[account.username] = step
        state.totp_limiter.reset(account.username)
    state.rate_limiter.reset(ip)
    state.name_limiter.reset(account.username)
    if account.role != "admin":
        state.log(f"fleet enrolment refused for {account.username!r} from {ip}: not an admin")
        state.audit(ip, "fleet_enroll_refused", f"{label}:{scope}: not an admin",
                    user=account.username)
        return JSONResponse({"error": "forbidden",
                             "detail": "only an admin account can make a token"},
                            status_code=403)
    raw = auth.new_api_token()
    now = time.time()
    changes.act_as(account.username)   # (the change history's author of what is saved)
    try:
        async with state.edit_config():
            now_is = auth.unchanged(state.config.get_user(account.username), account,
                                    account.password_hash, version)
            if now_is is None or now_is.role != "admin":
                raise ConfigError("the account changed meanwhile: try again")
            taken = [*state.config.api_tokens, *state.config.scoped_api_tokens]
            if any(t.name.casefold() == label.casefold() for t in taken):
                raise ConfigError(f"there is a token named {label!r} already")
            if len(taken) >= API_TOKENS_MAX:
                raise ConfigError(f"there are {API_TOKENS_MAX} tokens already, the most "
                                  "there can be")
            made = ScopedToken(id=new_api_token_id(), name=label, sha256=auth.hash_token(raw),
                               role="viewer", created=now, expires=0.0, scopes=scopes)
            state.config.scoped_api_tokens.append(made)
    except ConfigError as e:
        return JSONResponse({"error": "conflict", "detail": str(e)}, status_code=409)
    state.log(f"REST API token {label!r} ({auth.scope_label(made.scopes)}) made for another "
              f"node's Fleet updates page by {account.username} from {ip}")
    state.audit(ip, "api_token_enroll", f"{label}:{','.join(made.scopes)}",
                user=account.username)
    return JSONResponse({"token": raw, "name": label, "scope": made.scope,
                         "scopes": list(made.scopes), "created": now}, status_code=201)


# the scopes an enrolment may ask for: what another node's Fleet updates page and its
# History overview use (never bootenv-apply: a provisioning script's token is made in
# Settings -> REST API token)
ENROLL_SCOPES = (*FLEET_SCOPES, "history-read")


def _enroll_scopes(body: dict[str, Any]) -> tuple[str, ...]:
    """The scopes an enrolment asks for: "scope" (one, as 3.5.0 sends it) or "scopes" (a
    list of one or more, 3.6.0), not both; () when that is none or not one of
    ENROLL_SCOPES."""
    from ...config import normalize_scopes

    if "scope" in body and "scopes" in body:
        return ()
    raw = body.get("scopes") if "scopes" in body else [body.get("scope")]
    if not isinstance(raw, list) or not raw or len(raw) > 16 or not all(
            isinstance(s, str) and s in ENROLL_SCOPES for s in raw):
        return ()
    return normalize_scopes(raw)


async def patch_token_scopes(state: AppState, request: Request, by: str,
                             ip: str) -> Response:
    """PATCH /api/scoped-tokens/{tid} {"scopes": [...]} (an admin's web session): the
    token's scopes changed, the token itself kept; audited (api_token_scopes)."""
    from .common import set_token_scopes

    body, bad = await _json_object(request, required=True)
    if bad is not None or body is None:
        return bad or JSONResponse({"error": "invalid_json"}, status_code=400)
    scopes = body.get("scopes")
    if set(body) != {"scopes"} or not isinstance(scopes, list) or not scopes \
            or not all(isinstance(s, str) and s in API_TOKEN_SCOPES for s in scopes):
        return JSONResponse({"error": "invalid_request", "detail": (
            "body {\"scopes\": [one or more of " + ", ".join(API_TOKEN_SCOPES) + "]}")},
            status_code=400)
    tid = str(request.path_params["tid"])
    try:
        t, before = await set_token_scopes(state, tid, scopes)
    except ConfigError as e:
        known = any(t.id == tid for t in state.config.scoped_api_tokens)
        return JSONResponse({"error": "invalid_request" if known else "not_found",
                             "detail": str(e)}, status_code=400 if known else 404)
    state.log(f"REST API token {t.name!r}: scopes {','.join(before)} -> "
              f"{','.join(t.scopes)} (by {by})")
    state.audit(ip, "api_token_scopes", f"{t.name}:{','.join(t.scopes)} (was "
                f"{','.join(before)})", user=by)
    return JSONResponse(scoped_token_view(t, state.api_token_used.get(t.id)))


def scoped_token_view(t: Any, used: Optional[float] = None) -> dict[str, Any]:
    """A token with scopes as GET /api/v1/scoped-tokens answers it (never its hash)."""
    return {"id": t.id, "name": t.name, "scope": t.scope, "scopes": list(t.scopes),
            "created": t.created, "expires": t.expires, "expired": t.expired(),
            "last_used": used}


def openapi_schemas() -> dict[str, Any]:
    node = {
        "type": "object",
        "description": "A node of the Fleet updates page (API 1.9.0, feature `fleet`): this "
                       "node (kind self), a LAN cluster node (peer) or a remote node "
                       "(remote). Never a token.",
        "properties": {
            "key": {"type": "string", "description": "what POST /fleet/actions names it by: "
                                                     "a node id, `fleet:<id>` for a remote "
                                                     "node"},
            "kind": {"type": "string", "enum": ["self", "peer", "remote"]},
            "name": {"type": "string"}, "addr": {"type": "string"},
            "url": {"type": "string", "description": "a remote node's address"},
            "id": {"type": "string", "description": "its node id (instance_id)"},
            "version": {"type": "string"}, "online": {"type": "boolean"},
            "status": {"type": "string", "enum": list(_fleet.STATUSES),
                       "description": "ok; unreachable; token-refused; tls-changed (another "
                                      "certificate than the one confirmed: POST "
                                      ".../certificate); tls-unconfirmed; plain-http (an "
                                      "http:// address without plain_http_trusted); "
                                      "not-ser2netweb; error"},
            "detail": {"type": "string"},
            "seen_at": {"type": "number", "nullable": True,
                        "description": "when it last answered (epoch seconds)"},
            "install_kind": {"type": "string"},
            "self_update": {"type": "boolean",
                            "description": "its installer installs a release itself"},
            "restarts": {"type": "boolean", "description": "... and restarts ser2netweb"},
            "how": {"type": "object", "nullable": True,
                    "description": "how it is updated by hand (`commands`), when it can't"},
            "may_install": {"type": "boolean",
                            "description": "false: added monitor only"},
            "manage": {"type": "boolean",
                       "description": "this node may check, approve and install there"},
            "updates": {"type": "object", "description": "what its update check found "
                                                         "(mode, state, latest, kind, "
                                                         "install, auto, approval, last, "
                                                         "ring)"},
            "ring": {"type": "string"},
            "ring_wait_days": {"type": "integer", "description": "-1: not told"},
            "can": {"type": "object", "additionalProperties": {"type": "string"},
                    "description": "action -> \"\" when it takes it, else why not"},
            "token": {"type": "object", "description": "a remote node: what its token may "
                                                       "do there (role, scope, scopes: all "
                                                       "of them, history: it may read the "
                                                       "traffic history there, full: an "
                                                       "admin's token)"},
            "tls": {"type": "string", "enum": ["pinned", "ca", ""]},
            "fingerprint": {"type": "string", "description": "the certificate it presented"},
            "pinned": {"type": "string", "description": "the one confirmed"},
            "plain_http": {"type": "boolean"},
            "same_as": {"type": "string", "description": "a remote node that is this node "
                                                         "or a cluster node"}}}
    result = {"type": "object", "properties": {
        "id": {"type": "string"}, "action": {"type": "string",
                                             "enum": list(_fleet.ACTIONS)},
        "version": {"type": "string"}, "force": {"type": "boolean"},
        "by": {"type": "string"}, "started_at": {"type": "number"},
        "ended_at": {"type": "number", "nullable": True},
        "state": {"type": "string", "enum": ["none", "running", "done"]},
        "nodes": {"type": "array", "items": {"type": "object", "properties": {
            "key": {"type": "string"}, "name": {"type": "string"},
            "addr": {"type": "string"},
            "state": {"type": "string", "enum": list(_fleet.RESULT_STATES)},
            "detail": {"type": "string", "description": "in words (English)"}}}}}}
    return {"FleetNode": node, "FleetNodes": {"type": "object", "properties": {
        "nodes": {"type": "array", "items": {"$ref": "#/components/schemas/FleetNode"}}}},
        "FleetAction": result,
        "FleetActions": {"type": "object", "properties": {
            "action": {"$ref": "#/components/schemas/FleetAction"},
            "rollout": {"type": "object", "description": "as GET /updates/rollout"}}},
        "FleetToken": {"type": "object", "properties": {
            "token": {"type": "string", "description": "the token (shown once)"},
            "name": {"type": "string"},
            "scope": {"type": "string", "enum": list(ENROLL_SCOPES),
                      "description": "the scope a release before 3.6.0 goes by (with "
                                     "several: the narrowest fleet one)"},
            "scopes": {"type": "array", "items": {"type": "string",
                                                  "enum": list(ENROLL_SCOPES)},
                       "description": "every scope of the token (1.10.0)"},
            "created": {"type": "number"}}},
        "ScopedToken": {"type": "object", "description": "A token with scopes of this node "
                                                         "(API 1.10.0, feature "
                                                         "`history-fleet`): never the token "
                                                         "or its hash.", "properties": {
            "id": {"type": "string"}, "name": {"type": "string"},
            "scope": {"type": "string", "description": "the one a release before 3.6.0 "
                                                       "reads"},
            "scopes": {"type": "array", "items": {"type": "string",
                                                  "enum": list(API_TOKEN_SCOPES)}},
            "created": {"type": "number"}, "expires": {"type": "number",
                                                       "description": "0: never"},
            "expired": {"type": "boolean"},
            "last_used": {"type": "number", "nullable": True,
                          "description": "since this node started"}}},
        "ScopedTokens": {"type": "object", "properties": {"tokens": {
            "type": "array", "items": {"$ref": "#/components/schemas/ScopedToken"}}}}}


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    admin = " An admin's token (no scope reaches it)."
    json_body = {"required": True, "content": {"application/json": {"schema": {
        "type": "object"}}}}
    nid = {"name": "nid", "in": "path", "required": True, "schema": {"type": "string"},
           "description": "the remote node's id (or its key fleet:<id>)"}
    return {
        "/fleet/enroll": {"post": {
            "summary": "Make a token for another node's Fleet updates page (no token: an "
                       "admin's user name and password)",
            "security": [],
            "description": "Body {\"user\", \"password\", \"totp\" (the two-factor code, "
                           "when the account has it), \"scope\" (fleet-monitor: GET /info, "
                           "/status, /health, /updates; fleet-update: also POST /updates, "
                           "/updates/install, /updates/approve; history-read: the traffic "
                           "history's reading calls) or \"scopes\" (1.10.0: a list of one "
                           "or more of them, not both; the token reaches what any of them "
                           "reaches), \"label\" (the token's name)}, as application/json "
                           "only. A local admin account only "
                           "(a directory or SSO account is refused as a wrong password "
                           "is). The sign-in's limits hold: 429 too_many_attempts; a "
                           "refused try is recorded as a failed sign-in "
                           "(fleet_enroll_failed), a token made in the audit log "
                           "(api_token_enroll). The credentials are not kept. 201 the "
                           "token (shown once); 400 invalid_request; 401 unauthorized, "
                           "totp_required; 403 forbidden (not an admin); 409 conflict "
                           "(the name is taken); 415 not JSON.",
            "requestBody": json_body,
            "responses": {"201": {"description": "the token", "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/FleetToken"}}}},
                **{code: {"$ref": f"#/components/responses/{name}"} for code, name in (
                    ("400", "BadRequest"), ("401", "Unauthorized"), ("403", "Forbidden"),
                    ("409", "Conflict"), ("415", "UnsupportedMediaType"),
                    ("429", "TooManyRequests"), ("503", "SetupIncomplete"))}}}},
        "/scoped-tokens": {
            "get": op("This node's tokens with scopes (never a token or its hash)",
                      ("200", "ScopedTokens", "the tokens"), operator=True,
                      description="Made in Settings -> REST API token or by POST "
                                  "/fleet/enroll (feature `history-fleet`)." + admin)},
        "/scoped-tokens/{tid}": {
            "patch": op("Change the scopes of a token with scopes",
                        ("200", "ScopedToken", "its scopes now"), "BadRequest", "NotFound",
                        write=True, body=json_body,
                        parameters=[{"name": "tid", "in": "path", "required": True,
                                     "schema": {"type": "string"},
                                     "description": "its id (GET /scoped-tokens)"}],
                        description="403 for every token, an admin's too: a token's scopes "
                                    "are credentials, changed by an admin in the web UI "
                                    "(Settings -> REST API token -> Scopes..., or PATCH "
                                    "/api/scoped-tokens/{tid} with an admin's session and "
                                    "its X-CSRF-Token: body {\"scopes\": [one or more of "
                                    + ", ".join(API_TOKEN_SCOPES) + "]}; the same token "
                                    "reaches what they reach from now on, audited as "
                                    "api_token_scopes; feature `history-fleet`).")},
        "/fleet/nodes": {
            "get": op("This node, the cluster's nodes and the remote nodes (Fleet updates)",
                      ("200", "FleetNodes", "the nodes"), operator=True,
                      parameters=[{"name": "fresh", "in": "query", "required": False,
                                   "schema": {"type": "boolean"},
                                   "description": "ask every node now"}],
                      description="What the Fleet updates page shows; no token is in it."
                                  + admin),
            "post": op("Add a remote node", ("201", "FleetNode", "the node added"),
                       "BadRequest", "Conflict", write=True, body=json_body,
                       description="Body {\"url\" (https://host:port), \"token\" (a token "
                                   "made there, best with the scope Fleet: monitor and "
                                   "update), \"name\", \"may_install\" (default true; false: "
                                   "monitor only), \"plain_http_trusted\" (an http:// "
                                   "address only with it: the token crosses the network in "
                                   "clear), \"tls_sha256\" (the fingerprint of its "
                                   "certificate as confirmed; not needed for one a CA this "
                                   "system trusts issued for its name)}. The node must "
                                   "answer GET /info with the token. 409 tls_unconfirmed / "
                                   "tls_mismatch (with `tls_sha256`: the certificate it "
                                   "presents), token_refused, not_ser2netweb, plain_http, "
                                   "exists, full; 502 unreachable." + admin)},
        "/fleet/nodes/{nid}": {
            "delete": op("Remove a remote node (and its token)",
                         ("200", "Deleted", "removed"), "NotFound", write=True,
                         parameters=[nid], description=admin.strip())},
        "/fleet/nodes/{nid}/certificate": {
            "post": op("Confirm the certificate a remote node presents now",
                       ("200", "Deleted", "pinned"), "BadRequest", "NotFound", "Conflict",
                       write=True, parameters=[nid], body=json_body,
                       description="Body {\"tls_sha256\"}: the fingerprint it presents now "
                                   "(409 tls_mismatch when it presents another)." + admin)},
        "/fleet/actions": {
            "get": op("The last action on the fleet and the rollout",
                      ("200", "FleetActions", "each node's result"), operator=True,
                      description=admin.strip()),
            "post": op("Refresh, check, approve, install or roll out nodes",
                       ("202", "FleetActions", "started: GET /fleet/actions has the results"),
                       "BadRequest", "NotFound", "Conflict", write=True, body=json_body,
                       description="Body {\"action\": refresh | check | approve | install | "
                                   "rollout, \"nodes\": [keys of GET /fleet/nodes], "
                                   "\"version\" (install / approve: only where a node "
                                   "offers it, else each node's own; rollout: needed), "
                                   "\"force\", \"batch\" and \"canary\" (rollout)}. A "
                                   "rollout is POST /updates/rollout's, with remote nodes "
                                   "too. 409 busy (an action runs), 404 not_found (a key)."
                                   + admin)},
    }
