"""Every web route and WebSocket the app registers, checked against one access matrix.

ROUTES classifies each (method, path) — who may use it, and what refuses a request
made from another site:

  access   public       no session needed (sign-in pages, health, UI language, static files)
           setup        first-run setup; once an account exists the gate sends it to /
           viewer       any session, open-access visitors included
           account      a signed-in account (an open-access visitor is refused by the handler)
           operator     operator or admin (an open-access visitor with that role too)
           peer         a signed-in operator or admin: acts on other cluster nodes
           admin        admin only
           cluster-key  other cluster nodes, with the shared cluster key; never a session
           token-public, token-read, token-write, token-operator, token-admin,
           token-admin-read, token-none
                        the REST API: no token / any token / an operator or admin token
                        (token-operator: a GET only they may make, refused by its
                        handler) / an admin token (a change an operator token is refused
                        by its handler; token-admin-read: a GET only an admin token may
                        make, refused by its handler) / no token at all (token-none: a
                        change only an admin's web session makes, under /api/...: the
                        traffic history's sizes and deletions, its archive destinations'
                        changes, tests and uploads, a token's scopes; refused by its
                        handler for every token, an admin's too); never a session cookie
           token-mcp    POST /mcp (ser2netweb/web/mcp.py), outside /api/v1 but behind the
                        same token check: any token, a viewer's too (it changes nothing;
                        which tools a token has: test_mcp); off by default (404)
           token-credentials
                        the REST API without a token: an admin's user name and password in
                        the body instead (POST /api/v1/fleet/enroll), with the sign-in's
                        limits; refused without them
  csrf     form    the _csrf form field, checked by the handler
           header  the X-CSRF-Token header, checked by GuardMiddleware for /api/
           origin  a WebSocket: a browser's Origin must be this server
           origin-or-token  a WebSocket that also takes a REST API token (Authorization:
                   Bearer, which no browser sends): with a session, the Origin rule
           none    nothing to forge (GET, or authenticated by a key or token)
         Besides, GuardMiddleware refuses every state-changing request that the browser
         says a page of another site made (Sec-Fetch-Site / Origin), before the token is
         looked at; the cluster peer routes and the REST API are not browser routes.

The test fails when
  * the app registers a route ROUTES doesn't classify, or ROUTES names one that is gone
    (like test_i18n with a string) — a new route has to be given its access class;
  * the public path sets of the session gate change, or don't match the matrix;
  * a running server answers a role differently from the matrix. Every request a role
    may not make must be refused for the expected reason — sign in first (303 /login or
    401), "requires the X role", a peer action from an open-access visitor, no or a wrong
    cluster key, no or a read-only API token, a cross-site WebSocket — and a role that may
    use a route must get past the access checks: a form POST without its CSRF token is
    then refused for exactly that, a GET answers whatever its handler answers.
Probes name mappings, users and files that don't exist (or post empty forms), and the
forms a role may post go without their CSRF token, so a missing check can't change the
server.

Also checked here: who sees what in the console and the hex view (the to-device
direction is for operators), see test_traffic_feed.

Run: python3 tests/web/test_route_access.py
"""
from __future__ import annotations

import asyncio
import http.client
import http.cookiejar
import json
import re
import time
import types
import urllib.parse
import urllib.request

import os
import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from tests._server import Browser, Server, _NoRedirect, free_port, ui_cookie

from ser2netweb.web import server as web_server
from ser2netweb.web.auth import hash_password, hash_token

PUBLIC, SETUP, VIEWER, ACCOUNT = "public", "setup", "viewer", "account"
OPERATOR, PEER, ADMIN = "operator", "peer", "admin"
CLUSTER_KEY = "cluster-key"
TOKEN_PUBLIC, TOKEN_READ, TOKEN_WRITE = "token-public", "token-read", "token-write"
TOKEN_OPERATOR, TOKEN_ADMIN = "token-operator", "token-admin"
TOKEN_ADMIN_READ = "token-admin-read"
TOKEN_CREDENTIALS = "token-credentials"
TOKEN_NONE = "token-none"
TOKEN_MCP = "token-mcp"
TOKEN_CLASSES = (TOKEN_PUBLIC, TOKEN_READ, TOKEN_WRITE, TOKEN_OPERATOR, TOKEN_ADMIN,
                 TOKEN_ADMIN_READ, TOKEN_CREDENTIALS, TOKEN_NONE, TOKEN_MCP)
FORM, HEADER, ORIGIN, NONE = "form", "header", "origin", "none"
ORIGIN_OR_TOKEN = "origin-or-token"

ROUTES = {
    # ---- routes/login.py ----
    ("GET", "/login"): (PUBLIC, NONE),
    ("POST", "/login"): (PUBLIC, FORM),
    ("POST", "/logout"): (VIEWER, FORM),
    ("GET", "/auth/oidc/login"): (PUBLIC, NONE),
    ("GET", "/auth/oidc/callback"): (PUBLIC, NONE),
    ("GET", "/setup"): (SETUP, NONE),
    ("POST", "/setup"): (SETUP, FORM),
    # ---- routes/totp.py (the code step: a signed cookie from /login, not a session) ----
    ("GET", "/auth/totp"): (PUBLIC, NONE),
    ("POST", "/auth/totp"): (PUBLIC, FORM),
    ("GET", "/settings/totp"): (ACCOUNT, NONE),
    ("POST", "/settings/totp/enable"): (ACCOUNT, FORM),
    ("POST", "/settings/totp/disable"): (ACCOUNT, FORM),
    # ---- routes/settings.py ----
    ("GET", "/settings"): (VIEWER, NONE),  # the admin sections only for admins
    ("POST", "/settings/password"): (ACCOUNT, FORM),
    ("POST", "/settings/sessions/signout-others"): (ACCOUNT, FORM),
    ("POST", "/settings/tls"): (ADMIN, FORM),
    ("POST", "/settings/tls/generate"): (ADMIN, FORM),
    ("POST", "/settings/tls/upload"): (ADMIN, FORM),
    ("POST", "/settings/access"): (ADMIN, FORM),
    ("POST", "/settings/proxy"): (ADMIN, FORM),
    ("POST", "/settings/node-name"): (ADMIN, FORM),
    ("POST", "/settings/request-log"): (ADMIN, FORM),
    ("POST", "/settings/mcp"): (ADMIN, FORM),   # the MCP endpoint on or off
    ("POST", "/settings/login-notice"): (ADMIN, FORM),
    ("POST", "/settings/sessions/revoke-all"): (ADMIN, FORM),
    ("POST", "/settings/api-token"): (ADMIN, FORM),
    ("POST", "/settings/api-token/role"): (ADMIN, FORM),
    ("POST", "/settings/api-token/revoke"): (ADMIN, FORM),
    ("POST", "/settings/api-tokens"): (ADMIN, FORM),
    ("POST", "/settings/api-tokens/revoke"): (ADMIN, FORM),
    ("POST", "/settings/api-tokens/scopes"): (ADMIN, FORM),  # a token's scopes (3.6.0)
    # an account's own access tokens (an admin also revokes the others')
    ("POST", "/settings/access-tokens"): (ACCOUNT, FORM),
    ("POST", "/settings/access-tokens/revoke"): (ACCOUNT, FORM),
    ("POST", "/settings/access-tokens/enabled"): (ADMIN, FORM),  # every account's: on / off
    # assistant tokens (3.14.0): operators and admins make their own
    ("GET", "/settings/assistant-tokens/new"): (OPERATOR, NONE),
    ("POST", "/settings/assistant-tokens/new"): (OPERATOR, FORM),
    ("POST", "/settings/assistant-tokens/options"): (ADMIN, FORM),
    ("GET", "/settings/assistant-tokens/{tid}"): (OPERATOR, NONE),
    ("POST", "/settings/assistant-tokens/{tid}"): (OPERATOR, FORM),
    ("POST", "/settings/assistant-tokens/{tid}/pause"): (OPERATOR, FORM),
    ("POST", "/settings/assistant-tokens/{tid}/revoke"): (OPERATOR, FORM),
    ("POST", "/settings/users"): (ADMIN, FORM),
    ("POST", "/settings/users/password"): (ADMIN, FORM),
    ("POST", "/settings/users/role"): (ADMIN, FORM),  # the user name in a form field
    ("POST", "/settings/users/delete"): (ADMIN, FORM),
    ("POST", "/settings/users/signout"): (ADMIN, FORM),
    ("POST", "/settings/users/forget-identity"): (ADMIN, FORM),
    ("POST", "/settings/users/expiry"): (ADMIN, FORM),
    ("POST", "/settings/users/totp-reset"): (ADMIN, FORM),
    ("POST", "/settings/retention"): (ADMIN, FORM),
    # Settings -> Traffic history (routes/history.py's data) and the dashboard's notice
    ("POST", "/settings/history"): (ADMIN, FORM),
    ("POST", "/settings/history/line"): (ADMIN, FORM),
    ("POST", "/settings/history/delete"): (ADMIN, FORM),
    ("POST", "/settings/history/notice"): (ADMIN, FORM),
    # Settings -> Traffic history -> Archive destinations (routes/archive.py)
    ("GET", "/settings/archive"): (ADMIN, NONE),
    ("GET", "/settings/archive/new"): (ADMIN, NONE),
    ("GET", "/settings/archive/{id}"): (ADMIN, NONE),
    ("POST", "/settings/archive/save"): (ADMIN, FORM),
    ("POST", "/settings/archive/delete"): (ADMIN, FORM),
    ("POST", "/settings/archive/upload"): (ADMIN, FORM),
    ("POST", "/settings/archive/acknowledge"): (ADMIN, FORM),
    ("POST", "/settings/archive/host-key"): (ADMIN, FORM),
    ("POST", "/settings/archive/passphrase"): (ADMIN, FORM),
    ("POST", "/settings/users/{username}/role"): (ADMIN, FORM),  # the same, by path
    ("POST", "/settings/users/{username}/delete"): (ADMIN, FORM),
    ("POST", "/settings/users/{username}/signout"): (ADMIN, FORM),
    ("POST", "/settings/ldap"): (ADMIN, FORM),
    ("POST", "/settings/oidc"): (ADMIN, FORM),
    ("POST", "/settings/cluster"): (ADMIN, FORM),
    ("POST", "/settings/cluster/identity"): (ADMIN, FORM),
    ("GET", "/settings/config/export"): (OPERATOR, NONE),  # mappings carry the MQTT password; CAN buses: admins only
    ("POST", "/settings/config/import"): (OPERATOR, FORM),
    ("POST", "/settings/pools"): (OPERATOR, FORM),  # as the mappings they hand clients to
    ("POST", "/settings/config/import/apply"): (OPERATOR, FORM),
    ("POST", "/settings/notifications"): (ADMIN, FORM),
    ("POST", "/settings/syslog"): (ADMIN, FORM),
    ("POST", "/settings/updates"): (ADMIN, FORM),
    ("POST", "/settings/updates/check"): (ADMIN, FORM),  # asks the update sources
    ("POST", "/settings/updates/install"): (ADMIN, FORM),  # installs the release found
    ("POST", "/settings/updates/approve"): (ADMIN, FORM),  # the mode auto's approval
    # the installation's progress, which Settings -> Updates asks for while one runs
    ("GET", "/api/updates/install"): (ADMIN, NONE),
    ("GET", "/settings/audit"): (ADMIN, NONE),
    ("GET", "/settings/audit.csv"): (ADMIN, NONE),
    ("POST", "/settings/backups/restore"): (ADMIN, FORM),
    ("POST", "/settings/backups/restore-mappings"): (ADMIN, FORM),
    ("POST", "/settings/backups/delete"): (ADMIN, FORM),
    ("POST", "/settings/backups/remove-account"): (ADMIN, FORM),
    ("POST", "/settings/config/reload"): (ADMIN, FORM),
    ("GET", "/settings/backups/{name}"): (ADMIN, NONE),
    # ---- mcp.py: the MCP endpoint for AI assistants (the REST API's tokens and gate) ----
    ("POST", "/mcp"): (TOKEN_MCP, NONE),
    # ---- api.py: the REST API (bearer token, checked in GuardMiddleware) ----
    ("GET", "/api/v1/health"): (TOKEN_PUBLIC, NONE),
    ("GET", "/api/v1/openapi.json"): (TOKEN_PUBLIC, NONE),
    ("GET", "/api/v1/status"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/metrics"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/import"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/info"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/ports"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/pools"): (TOKEN_READ, NONE),
    ("PUT", "/api/v1/pools"): (TOKEN_WRITE, NONE),
    # live and default settings (ser2netweb/live.py): as the edits; CAN buses in the
    # save / revert of several need an admin token (refused by the handler)
    ("GET", "/api/v1/live-changes"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/live-changes/save-default"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/live-changes/revert"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/mappings"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/mappings"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/mappings/{mid}"): (TOKEN_READ, NONE),
    ("PUT", "/api/v1/mappings/{mid}"): (TOKEN_WRITE, NONE),
    ("PATCH", "/api/v1/mappings/{mid}"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/mappings/{mid}"): (TOKEN_WRITE, NONE),
    # traces hold what is sent to the device: not for a viewer token (nor in the web UI)
    ("GET", "/api/v1/mappings/{mid}/traces"): (TOKEN_OPERATOR, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/traces"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/mappings/{mid}/traces/{name}"): (TOKEN_OPERATOR, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/traces/{name}"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/mappings/{mid}/capture"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/capture"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/mappings/{mid}/default"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/mappings/{mid}/save-default"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/mappings/{mid}/revert"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/mappings/{mid}/{action}"): (TOKEN_WRITE, NONE),
    # ---- routes/line_calls.py: the serial line ----
    ("GET", "/api/v1/mappings/{mid}/lines"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/mappings/{mid}/lines"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/mappings/{mid}/break"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/mappings/{mid}/exchange"): (TOKEN_WRITE, NONE),
    # ---- routes/updates.py: the update check (a check asks the sources: admins) and the
    # installation of the release it found ----
    ("GET", "/api/v1/updates"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/updates"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/updates/install"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/updates/approve"): (TOKEN_ADMIN, NONE),
    # ---- routes/rollout.py: a fleet rollout of an update (it acts on other nodes: admins;
    # its status names them and who started it) ----
    ("GET", "/api/v1/updates/rollout"): (TOKEN_ADMIN_READ, NONE),
    ("POST", "/api/v1/updates/rollout"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/updates/rollout/stop"): (TOKEN_ADMIN, NONE),
    # ---- routes/fleet.py: the Fleet updates page's REST API (it acts on other nodes with
    #      the tokens kept here: admins), and the enrolment of another node's page (no
    #      token: an admin's user name and password, the sign-in's limits)
    ("GET", "/api/v1/fleet/nodes"): (TOKEN_ADMIN_READ, NONE),
    ("POST", "/api/v1/fleet/nodes"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/fleet/nodes/{nid}"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/fleet/nodes/{nid}/certificate"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/fleet/actions"): (TOKEN_ADMIN_READ, NONE),
    ("POST", "/api/v1/fleet/actions"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/fleet/enroll"): (TOKEN_CREDENTIALS, NONE),
    # (a personal token of an operator: its own account's, tests/web/test_assistant_token_admin.py)
    ("GET", "/api/v1/assistant-tokens"): (TOKEN_ADMIN_READ, NONE),
    ("POST", "/api/v1/assistant-tokens"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/assistant-tokens/{tid}"): (TOKEN_ADMIN_READ, NONE),
    ("PATCH", "/api/v1/assistant-tokens/{tid}"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/assistant-tokens/{tid}"): (TOKEN_ADMIN, NONE),
    # ---- routes/replay.py: a mapping's traffic history replayed as a virtual device, and
    #      the replays (an operator token starts and stops one; any token lists them)
    ("POST", "/api/v1/history/{key}/replay"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/replays"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/replays/{jid}"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/replays/{jid}/stop"): (TOKEN_WRITE, NONE),
    # this node's tokens with scopes, their scopes changed in place (an admin's token)
    ("GET", "/api/v1/scoped-tokens"): (TOKEN_ADMIN_READ, NONE),
    ("PATCH", "/api/v1/scoped-tokens/{tid}"): (TOKEN_NONE, NONE),   # (credentials: a session)
    # ---- routes/history_nodes.py: the traffic history of every node through this one
    #      (each node's rules and the token's role decide what of it, by the handler)
    ("GET", "/api/v1/history/overview"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/search"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/nodes/{node}"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/nodes/{node}/{key}"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/nodes/{node}/{key}/sessions"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/nodes/{node}/{key}/events"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/nodes/{node}/{key}/export"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/nodes/{node}/{key}/verify"): (TOKEN_READ, NONE),
    # ---- routes/history.py: the traffic history in the REST API (the traffic itself for
    #      operator and admin tokens and the scope History: read, by the handler); its
    #      sizes and deletions: an admin's web session only, no token
    ("GET", "/api/v1/history"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/settings"): (TOKEN_READ, NONE),
    ("PUT", "/api/v1/history/settings"): (TOKEN_NONE, NONE),
    ("GET", "/api/v1/history/{key}"): (TOKEN_READ, NONE),
    ("DELETE", "/api/v1/history/{key}"): (TOKEN_NONE, NONE),
    ("GET", "/api/v1/history/{key}/sessions"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/{key}/events"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/{key}/export"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/{key}/verify"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/history/{key}/marks"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/history/{key}/marks"): (TOKEN_WRITE, NONE),
    ("PUT", "/api/v1/history/{key}/settings"): (TOKEN_NONE, NONE),
    # ---- routes/archive.py: the traffic history's archive destinations: reading them for an
    #      admin token; changing, testing or running one an admin's web session only (no
    #      token at all, refused by the handler)
    ("GET", "/api/v1/history/archive"): (TOKEN_ADMIN_READ, NONE),
    ("POST", "/api/v1/history/archive"): (TOKEN_NONE, NONE),
    ("GET", "/api/v1/history/archive/preview"): (TOKEN_ADMIN_READ, NONE),
    ("POST", "/api/v1/history/archive/test"): (TOKEN_NONE, NONE),
    ("PUT", "/api/v1/history/archive/passphrase"): (TOKEN_NONE, NONE),
    ("GET", "/api/v1/history/archive/{id}"): (TOKEN_ADMIN_READ, NONE),
    ("PUT", "/api/v1/history/archive/{id}"): (TOKEN_NONE, NONE),
    ("DELETE", "/api/v1/history/archive/{id}"): (TOKEN_NONE, NONE),
    ("POST", "/api/v1/history/archive/{id}/test"): (TOKEN_NONE, NONE),
    ("POST", "/api/v1/history/archive/{id}/upload"): (TOKEN_NONE, NONE),
    ("POST", "/api/v1/history/archive/{id}/acknowledge"): (TOKEN_NONE, NONE),
    ("PUT", "/api/v1/history/archive/{id}/host-key"): (TOKEN_NONE, NONE),
    # ---- routes/console_seq.py: the console's command library, jobs and file transfers
    #      (operators and admins only, reading too; the shared library: admins, refused by
    #      the handler) ----
    ("GET", "/api/v1/console/library"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/console/library"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/console/library/{iid}"): (TOKEN_OPERATOR, NONE),
    ("PUT", "/api/v1/console/library/{iid}"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/console/library/{iid}"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/console/preview"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/console/targets"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/console/run"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/console/jobs"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/console/jobs/{jid}"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/console/jobs/{jid}/transcript"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/console/jobs/{jid}/stop"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/console/bulks/{bid}"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/console/bulks/{bid}/stop"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/console/mappings"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/console/mappings/{mid}/writers"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/console/transfers"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/console/transfers/{jid}"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/console/transfers/{jid}/cancel"): (TOKEN_WRITE, NONE),
    # ---- routes/assistants.py: the desk (an assistant token: only its own reservation,
    # test_assistants; any other token's reservation is refused with 400)
    ("GET", "/api/v1/assistants"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/assistants/pause"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/assistants/resume"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/assistants/approvals/{aid}"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/assistants/reservations/{line}"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/assistants/reservations/{line}"): (TOKEN_WRITE, NONE),
    ("PUT", "/api/v1/assistants/kept-off/{line}"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/assistants/kept-off/{line}"): (TOKEN_WRITE, NONE),
    # ---- routes/changes.py: the change history (a CAN bus's restore: an admin token, as its
    # edits; its handler refuses an operator's) ----
    ("GET", "/api/v1/config/versions"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/config/diff"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/config/restore"): (TOKEN_WRITE, NONE),
    # (keeping a version: an admin token, routes/kept.py; its handler refuses an operator's)
    ("PUT", "/api/v1/config/versions/{version}/keep"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/config/versions/{version}/keep"): (TOKEN_ADMIN, NONE),
    # ---- routes/bootenv.py: a board's bootloader environment (operators; the admin ones refused
    # by the handler; a token with the scope bootenv-apply: test_bootenv_rest)
    ("GET", "/api/v1/bootenv/profiles"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/bootenv/profiles"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/bootenv/profiles/{name}"): (TOKEN_OPERATOR, NONE),
    ("PUT", "/api/v1/bootenv/profiles/{name}"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/bootenv/profiles/{name}"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/bootenv/preview"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/bootenv/snapshots"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/bootenv/snapshots/{sid}"): (TOKEN_OPERATOR, NONE),
    ("DELETE", "/api/v1/bootenv/snapshots/{sid}"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/bootenv/diff"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/bootenv/defaults"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/bootenv/rows"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/bootenv/settings"): (TOKEN_OPERATOR, NONE),
    ("PUT", "/api/v1/bootenv/settings"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/bootenv/power-on/unreadable"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/mappings/{mid}/bootenv/power-on"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/bootenv/power-on"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/bootenv/mappings"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/bootenv/apply-bulk"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/bootenv/jobs"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/bootenv/jobs/{jid}"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/bootenv/jobs/{jid}/transcript"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/bootenv/jobs/{jid}/stop"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/bootenv/bulks/{bid}"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/bootenv/bulks/{bid}/stop"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/mappings/{mid}/bootenv/pull"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/mappings/{mid}/bootenv/default"): (TOKEN_OPERATOR, NONE),
    ("PUT", "/api/v1/mappings/{mid}/bootenv/default"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/bootenv/default"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/mappings/{mid}/bootloader"): (TOKEN_OPERATOR, NONE),
    ("PUT", "/api/v1/mappings/{mid}/bootloader"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/mappings/{mid}/bootenv/apply"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/mappings/{mid}/bootenv/factory"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/mappings/{mid}/bootenv/vars/{name:path}/read"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/bootenv/dirty"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/mappings/{mid}/bootenv/vars/{name:path}"): (TOKEN_OPERATOR, NONE),
    ("PUT", "/api/v1/mappings/{mid}/bootenv/vars/{name:path}"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/bootenv/vars/{name:path}"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/mappings/{mid}/bootenv"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/mappings/{mid}/bootenv/{name}"): (TOKEN_OPERATOR, NONE),
    ("PUT", "/api/v1/mappings/{mid}/bootenv/{name}"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/mappings/{mid}/bootenv/{name}"): (TOKEN_WRITE, NONE),
    # ---- routes/can.py: the CAN buses in the REST API ----
    ("GET", "/api/v1/can/adapters"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/can/buses/{bid}"): (TOKEN_READ, NONE),
    ("PUT", "/api/v1/can/buses/{bid}"): (TOKEN_ADMIN, NONE),
    ("PATCH", "/api/v1/can/buses/{bid}"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}"): (TOKEN_ADMIN, NONE),
    ("POST", "/api/v1/can/buses/{bid}/start"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/stop"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/restart"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/default"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/save-default"): (TOKEN_ADMIN, NONE),  # as its edits
    ("POST", "/api/v1/can/buses/{bid}/revert"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/can/buses/{bid}/status"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/ids"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/frames"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/pcap"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/send"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/send/{batch}"): (TOKEN_OPERATOR, NONE),  # as the send
    ("DELETE", "/api/v1/can/buses/{bid}/send/{batch}"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/periodic"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/periodic"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}/periodic/{job}"): (TOKEN_WRITE, NONE),
    # (operators where the bus lets them: its handler decides)
    ("PUT", "/api/v1/can/buses/{bid}/settings"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/flush"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/busrestart"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/identify"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/lock"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}/lock"): (TOKEN_WRITE, NONE),
    # ---- routes/can_tools.py: a bus's tools in the REST API (diagnosis, bit timing, jobs,
    # databases, signals, rest-bus simulation); a database is an admin's setting ----
    ("GET", "/api/v1/can/health"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/bittiming"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/bittiming/controllers"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/bittiming/registers"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/frames-from-log"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/diagnosis"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/jobs"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/jobs"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/jobs/{job}"): (TOKEN_READ, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}/jobs/{job}"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/jobs/{job}/result"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/databases"): (TOKEN_READ, NONE),
    ("PUT", "/api/v1/can/buses/{bid}/databases/{name}"): (TOKEN_ADMIN, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}/databases/{name}"): (TOKEN_ADMIN, NONE),
    ("GET", "/api/v1/can/buses/{bid}/signals"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/signals/messages"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/signals/history"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/signals/decode"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/signals/send"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/restbus"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/restbus/start"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/restbus/stop"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/restbus/reset"): (TOKEN_WRITE, NONE),
    ("PUT", "/api/v1/can/buses/{bid}/restbus/values"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/restbus/send"): (TOKEN_WRITE, NONE),
    # ---- routes/can_record.py: a bus's recordings, captures, replays; the timelines
    # (operator tokens only, also for reading: they show what is sent to a serial device) ----
    ("GET", "/api/v1/can/buses/{bid}/recordings"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/recordings"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}/recordings"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/recordings/{name}"): (TOKEN_READ, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}/recordings/{name}"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/ring"): (TOKEN_READ, NONE),
    ("GET", "/api/v1/can/buses/{bid}/captures"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/captures"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/captures/{job}"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/captures/{job}/stop"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/captures/{job}/fire"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/replays"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/replays"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/replays/history"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/buses/{bid}/replays/history/preview"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/can/buses/{bid}/replays/{job}"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/replays/{job}/pause"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/replays/{job}/resume"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/replays/{job}/step"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/replays/{job}/step-mode"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/buses/{bid}/replays/{job}/stop"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/timelines"): (TOKEN_OPERATOR, NONE),
    ("POST", "/api/v1/can/timelines"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/timelines/{job}"): (TOKEN_OPERATOR, NONE),
    ("DELETE", "/api/v1/can/timelines/{job}"): (TOKEN_WRITE, NONE),
    ("POST", "/api/v1/can/timelines/{job}/stop"): (TOKEN_WRITE, NONE),
    ("GET", "/api/v1/can/timelines/{job}/items"): (TOKEN_OPERATOR, NONE),
    ("GET", "/api/v1/can/timelines/{job}/export"): (TOKEN_OPERATOR, NONE),
    # ---- routes/can_lend.py: lending a CAN bus's USB adapter (REST API) ----
    ("GET", "/api/v1/can/buses/{bid}/lend"): (TOKEN_READ, NONE),
    ("POST", "/api/v1/can/buses/{bid}/lend"): (TOKEN_WRITE, NONE),
    ("DELETE", "/api/v1/can/buses/{bid}/lend"): (TOKEN_WRITE, NONE),
    # the stream: a session (the Origin rule) or a token
    ("WS", "/api/v1/can/buses/{bid}/stream"): (VIEWER, ORIGIN_OR_TOKEN),
    # ---- routes/can.py: the same calls for the web UI's pages ----
    ("GET", "/api/can/adapters"): (VIEWER, NONE),
    ("GET", "/api/can/buses"): (VIEWER, NONE),
    ("POST", "/api/can/buses"): (ADMIN, HEADER),
    ("GET", "/api/can/buses/{bid}"): (VIEWER, NONE),
    ("PUT", "/api/can/buses/{bid}"): (ADMIN, HEADER),
    ("PATCH", "/api/can/buses/{bid}"): (ADMIN, HEADER),
    ("DELETE", "/api/can/buses/{bid}"): (ADMIN, HEADER),
    ("POST", "/api/can/buses/{bid}/start"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/stop"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/restart"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/default"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/save-default"): (ADMIN, HEADER),  # as its edits
    ("POST", "/api/can/buses/{bid}/revert"): (ADMIN, HEADER),
    ("GET", "/api/can/buses/{bid}/status"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/ids"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/frames"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/pcap"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/send"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/send/{batch}"): (OPERATOR, NONE),  # as the send
    ("DELETE", "/api/can/buses/{bid}/send/{batch}"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/periodic"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/periodic"): (OPERATOR, HEADER),
    ("DELETE", "/api/can/buses/{bid}/periodic/{job}"): (OPERATOR, HEADER),
    ("PUT", "/api/can/buses/{bid}/settings"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/flush"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/busrestart"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/identify"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/lock"): (OPERATOR, HEADER),
    ("DELETE", "/api/can/buses/{bid}/lock"): (OPERATOR, HEADER),
    # ---- routes/can_tools.py: the same tools for the pages ----
    ("GET", "/api/can/health"): (VIEWER, NONE),
    ("GET", "/api/can/bittiming"): (VIEWER, NONE),
    ("GET", "/api/can/bittiming/controllers"): (VIEWER, NONE),
    ("GET", "/api/can/bittiming/registers"): (VIEWER, NONE),
    ("POST", "/api/can/frames-from-log"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/diagnosis"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/jobs"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/jobs"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/jobs/{job}"): (VIEWER, NONE),
    ("DELETE", "/api/can/buses/{bid}/jobs/{job}"): (OPERATOR, HEADER),  # its owner, or an admin
    ("GET", "/api/can/buses/{bid}/jobs/{job}/result"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/databases"): (VIEWER, NONE),
    ("PUT", "/api/can/buses/{bid}/databases/{name}"): (ADMIN, HEADER),
    ("DELETE", "/api/can/buses/{bid}/databases/{name}"): (ADMIN, HEADER),
    ("GET", "/api/can/buses/{bid}/signals"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/signals/messages"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/signals/history"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/signals/decode"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/signals/send"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/restbus"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/restbus/start"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/restbus/stop"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/restbus/reset"): (OPERATOR, HEADER),
    ("PUT", "/api/can/buses/{bid}/restbus/values"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/restbus/send"): (OPERATOR, HEADER),
    # ---- routes/can_record.py: the same for the pages (the timelines: operators) ----
    ("GET", "/api/can/buses/{bid}/recordings"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/recordings"): (OPERATOR, HEADER),
    ("DELETE", "/api/can/buses/{bid}/recordings"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/recordings/{name}"): (VIEWER, NONE),
    ("DELETE", "/api/can/buses/{bid}/recordings/{name}"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/ring"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/captures"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/captures"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/captures/{job}"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/captures/{job}/stop"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/captures/{job}/fire"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/replays"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/replays"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/replays/history"): (OPERATOR, HEADER),
    ("GET", "/api/can/buses/{bid}/replays/history/preview"): (OPERATOR, NONE),
    ("GET", "/api/can/buses/{bid}/replays/{job}"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/replays/{job}/pause"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/replays/{job}/resume"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/replays/{job}/step"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/replays/{job}/step-mode"): (OPERATOR, HEADER),
    ("POST", "/api/can/buses/{bid}/replays/{job}/stop"): (OPERATOR, HEADER),
    ("GET", "/api/can/timelines"): (OPERATOR, NONE),
    ("POST", "/api/can/timelines"): (OPERATOR, HEADER),
    ("GET", "/api/can/timelines/{job}"): (OPERATOR, NONE),
    ("DELETE", "/api/can/timelines/{job}"): (OPERATOR, HEADER),
    ("POST", "/api/can/timelines/{job}/stop"): (OPERATOR, HEADER),
    ("GET", "/api/can/timelines/{job}/items"): (OPERATOR, NONE),
    ("GET", "/api/can/timelines/{job}/export"): (OPERATOR, NONE),
    # ---- routes/can_lend.py: lending a bus's USB adapter, from its page ----
    ("GET", "/api/can/buses/{bid}/lend"): (VIEWER, NONE),
    ("POST", "/api/can/buses/{bid}/lend"): (OPERATOR, HEADER),
    ("DELETE", "/api/can/buses/{bid}/lend"): (OPERATOR, HEADER),  # its holder, or an admin
    # ---- routes/can_pages.py: the CAN buses' pages and the fragments they poll ----
    ("GET", "/can"): (VIEWER, NONE),
    ("GET", "/can/new"): (ADMIN, NONE),
    ("GET", "/can/bittiming"): (VIEWER, NONE),  # the bit-timing calculator, without a bus
    ("GET", "/can/timeline"): (OPERATOR, NONE),  # the serial + CAN timeline (routes/can_record.py)
    ("GET", "/can/{bid}"): (VIEWER, NONE),
    ("GET", "/can/{bid}/edit"): (ADMIN, NONE),
    ("GET", "/api/can/table"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/header"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/clients"): (VIEWER, NONE),
    ("GET", "/api/can/buses/{bid}/log"): (VIEWER, NONE),  # its Log tab, as a mapping's log
    ("GET", "/api/can/buses/{bid}/export"): (VIEWER, NONE),  # the ring buffer as a log file
    # ---- routes/mappings.py ----
    ("GET", "/"): (VIEWER, NONE),
    ("POST", "/api/mappings/{mid}/duplicate"): (OPERATOR, HEADER),
    ("GET", "/api/status"): (VIEWER, NONE),
    ("POST", "/api/mappings/bulk"): (OPERATOR, HEADER),
    ("POST", "/api/mappings/tls-upload"): (ADMIN, HEADER),  # TLS files for a mapping
    ("GET", "/api/mappings/form"): (OPERATOR, NONE),  # the form renders stored secrets
    ("GET", "/api/mappings/{mid}/form"): (OPERATOR, NONE),
    ("POST", "/api/mappings/{mid}/modbus-read"): (OPERATOR, HEADER),  # a test read on the bus
    ("GET", "/api/mappings/{mid}/modbus-stats"): (VIEWER, NONE),  # History's Modbus tab
    ("POST", "/api/mappings/{mid}/modbus-stats/reset"): (OPERATOR, HEADER),
    ("GET", "/api/mappings/{mid}/log"): (VIEWER, NONE),  # (?in=history: History's Log tab)
    ("GET", "/api/mappings/{mid}/console-view"): (VIEWER, NONE),
    ("GET", "/api/mappings/{mid}/traces"): (OPERATOR, NONE),  # traces hold what is sent to the device
    ("GET", "/api/mappings/{mid}/traces/{name}"): (OPERATOR, NONE),
    ("DELETE", "/api/mappings/{mid}/traces"): (OPERATOR, HEADER),
    ("DELETE", "/api/mappings/{mid}/traces/{name}"): (OPERATOR, HEADER),
    ("POST", "/api/mappings/{mid}/capture"): (OPERATOR, HEADER),  # a timed capture
    ("DELETE", "/api/mappings/{mid}/capture"): (OPERATOR, HEADER),
    ("POST", "/api/mappings/save"): (OPERATOR, HEADER),
    # live and default settings: a row's, and the banners' (kind=can_buses: admins only,
    # refused by the handler)
    ("POST", "/api/mappings/{mid}/save-default"): (OPERATOR, HEADER),
    ("POST", "/api/mappings/{mid}/revert"): (OPERATOR, HEADER),
    ("POST", "/api/live/save-default"): (OPERATOR, HEADER),
    ("POST", "/api/live/revert"): (OPERATOR, HEADER),
    ("DELETE", "/api/mappings/{mid}"): (OPERATOR, HEADER),
    ("POST", "/api/mappings/{mid}/{action}"): (OPERATOR, HEADER),
    # ---- routes/console_seq.py: the console's commands panel (as the REST calls) ----
    ("GET", "/api/console/library"): (OPERATOR, NONE),
    ("POST", "/api/console/library"): (OPERATOR, HEADER),
    ("GET", "/api/console/library/{iid}"): (OPERATOR, NONE),
    ("PUT", "/api/console/library/{iid}"): (OPERATOR, HEADER),
    ("DELETE", "/api/console/library/{iid}"): (OPERATOR, HEADER),
    ("POST", "/api/console/preview"): (OPERATOR, HEADER),
    ("POST", "/api/console/targets"): (OPERATOR, HEADER),
    ("POST", "/api/console/run"): (OPERATOR, HEADER),
    ("GET", "/api/console/jobs"): (OPERATOR, NONE),
    ("GET", "/api/console/jobs/{jid}"): (OPERATOR, NONE),
    ("GET", "/api/console/jobs/{jid}/transcript"): (OPERATOR, NONE),
    ("POST", "/api/console/jobs/{jid}/stop"): (OPERATOR, HEADER),
    ("GET", "/api/console/bulks/{bid}"): (OPERATOR, NONE),
    ("POST", "/api/console/bulks/{bid}/stop"): (OPERATOR, HEADER),
    ("GET", "/api/console/mappings"): (OPERATOR, NONE),
    ("GET", "/api/console/mappings/{mid}/writers"): (OPERATOR, NONE),
    ("POST", "/api/console/transfers"): (OPERATOR, HEADER),
    ("GET", "/api/console/transfers/{jid}"): (OPERATOR, NONE),
    ("POST", "/api/console/transfers/{jid}/cancel"): (OPERATOR, HEADER),
    # ---- routes/bootenv.py: the Bootloader page's old address and its calls (as the REST
    # calls); 3.8.0: /bootenv leads to Settings → Bootloader profiles (only operators and
    # admins get that section) ----
    ("GET", "/bootenv"): (VIEWER, NONE),
    ("GET", "/api/bootenv/profiles"): (OPERATOR, NONE),
    ("POST", "/api/bootenv/profiles"): (ADMIN, HEADER),
    ("GET", "/api/bootenv/profiles/{name}"): (OPERATOR, NONE),
    ("PUT", "/api/bootenv/profiles/{name}"): (ADMIN, HEADER),
    ("DELETE", "/api/bootenv/profiles/{name}"): (ADMIN, HEADER),
    ("POST", "/api/bootenv/preview"): (OPERATOR, HEADER),
    ("GET", "/api/bootenv/snapshots"): (OPERATOR, NONE),
    ("GET", "/api/bootenv/snapshots/{sid}"): (OPERATOR, NONE),
    ("DELETE", "/api/bootenv/snapshots/{sid}"): (ADMIN, HEADER),
    ("POST", "/api/bootenv/diff"): (OPERATOR, HEADER),
    ("GET", "/api/bootenv/defaults"): (OPERATOR, NONE),
    ("GET", "/api/bootenv/rows"): (OPERATOR, NONE),
    ("GET", "/api/bootenv/settings"): (OPERATOR, NONE),
    ("PUT", "/api/bootenv/settings"): (ADMIN, HEADER),
    ("DELETE", "/api/bootenv/power-on/unreadable"): (ADMIN, HEADER),
    ("POST", "/api/mappings/{mid}/bootenv/power-on"): (ADMIN, HEADER),
    ("DELETE", "/api/mappings/{mid}/bootenv/power-on"): (ADMIN, HEADER),
    ("GET", "/api/bootenv/mappings"): (OPERATOR, NONE),
    ("POST", "/api/bootenv/apply-bulk"): (OPERATOR, HEADER),
    ("GET", "/api/bootenv/jobs"): (OPERATOR, NONE),
    ("GET", "/api/bootenv/jobs/{jid}"): (OPERATOR, NONE),
    ("GET", "/api/bootenv/jobs/{jid}/transcript"): (OPERATOR, NONE),
    ("POST", "/api/bootenv/jobs/{jid}/stop"): (OPERATOR, HEADER),
    ("GET", "/api/bootenv/bulks/{bid}"): (OPERATOR, NONE),
    ("POST", "/api/bootenv/bulks/{bid}/stop"): (OPERATOR, HEADER),
    ("POST", "/api/mappings/{mid}/bootenv/pull"): (OPERATOR, HEADER),
    ("GET", "/api/mappings/{mid}/bootenv/default"): (OPERATOR, NONE),
    ("PUT", "/api/mappings/{mid}/bootenv/default"): (ADMIN, HEADER),
    ("DELETE", "/api/mappings/{mid}/bootenv/default"): (ADMIN, HEADER),
    ("GET", "/api/mappings/{mid}/bootloader"): (OPERATOR, NONE),
    ("PUT", "/api/mappings/{mid}/bootloader"): (ADMIN, HEADER),
    ("POST", "/api/mappings/{mid}/bootenv/apply"): (OPERATOR, HEADER),
    ("POST", "/api/mappings/{mid}/bootenv/factory"): (ADMIN, HEADER),
    ("POST", "/api/mappings/{mid}/bootenv/vars/{name:path}/read"): (OPERATOR, HEADER),
    ("DELETE", "/api/mappings/{mid}/bootenv/dirty"): (ADMIN, HEADER),
    ("PUT", "/api/mappings/{mid}/bootenv/vars/{name:path}"): (OPERATOR, HEADER),
    ("DELETE", "/api/mappings/{mid}/bootenv/vars/{name:path}"): (OPERATOR, HEADER),
    # ---- routes/console.py (the to-device direction: see test_traffic_feed) ----
    ("WS", "/api/mappings/{mid}/console"): (VIEWER, ORIGIN),
    ("WS", "/api/mappings/{mid}/traffic"): (VIEWER, ORIGIN),
    ("GET", "/api/mappings/{mid}/lines"): (OPERATOR, NONE),  # the console's DTR / RTS menu
    ("POST", "/api/mappings/{mid}/lines"): (OPERATOR, HEADER),
    ("GET", "/api/mappings/{mid}/break"): (OPERATOR, NONE),  # its menu
    ("POST", "/api/mappings/{mid}/break"): (OPERATOR, HEADER),  # the console's serial BREAK
    # ---- routes/cluster.py ----
    ("GET", "/api/cluster/status"): (VIEWER, NONE),  # open-access visitors: this node only
    ("GET", "/api/cluster/local"): (CLUSTER_KEY, NONE),
    ("POST", "/api/cluster/control"): (CLUSTER_KEY, NONE),
    ("POST", "/api/cluster/control-peer"): (PEER, HEADER),
    ("GET", "/api/cluster/mapping-data"): (CLUSTER_KEY, NONE),
    ("POST", "/api/cluster/mapping-save"): (CLUSTER_KEY, NONE),
    ("POST", "/api/cluster/mapping-save-default"): (CLUSTER_KEY, NONE),
    ("POST", "/api/cluster/mapping-revert"): (CLUSTER_KEY, NONE),
    ("GET", "/api/cluster/peer-form"): (PEER, NONE),
    ("POST", "/api/cluster/peer-save"): (PEER, HEADER),
    ("POST", "/api/cluster/live-peer"): (PEER, HEADER),
    # the update relay (updates/relay.py): other nodes only, never a session or a token
    ("GET", "/api/cluster/update"): (CLUSTER_KEY, NONE),
    ("GET", "/api/cluster/update/file/{version}/{name}"): (CLUSTER_KEY, NONE),
    # a fleet rollout (updates/rollout.py): the install request other nodes send (signed
    # only), and an admin's panel of it
    ("POST", "/api/cluster/update/install"): (CLUSTER_KEY, NONE),
    # a Fleet updates page's Check now and Approve (3.5.0; signed only, the same way)
    ("POST", "/api/cluster/update/check"): (CLUSTER_KEY, NONE),
    ("POST", "/api/cluster/update/approve"): (CLUSTER_KEY, NONE),
    # the traffic history read through another node (3.6.0; signed only)
    ("POST", "/api/cluster/history"): (CLUSTER_KEY, NONE),
    # ---- routes/history_nodes.py: every node's history through this one, the overview and
    #      the session search (open-access visitors: this node only, by the handler)
    ("GET", "/history"): (VIEWER, NONE),
    ("GET", "/history/nodes/{node}/{key}"): (VIEWER, NONE),
    ("GET", "/api/history/overview"): (VIEWER, NONE),
    ("GET", "/api/history/search"): (VIEWER, NONE),
    ("GET", "/api/history/nodes/{node}"): (VIEWER, NONE),
    ("GET", "/api/history/nodes/{node}/{key}"): (VIEWER, NONE),
    ("GET", "/api/history/nodes/{node}/{key}/sessions"): (VIEWER, NONE),
    ("GET", "/api/history/nodes/{node}/{key}/events"): (VIEWER, NONE),
    ("GET", "/api/history/nodes/{node}/{key}/export"): (VIEWER, NONE),
    ("GET", "/api/history/nodes/{node}/{key}/verify"): (VIEWER, NONE),
    # ---- routes/history.py: a line's History tab (the traffic itself for operators and
    #      admins, by the handler), its own page, a mapping's panel; sizes and deletions
    #      for admins
    ("GET", "/api/history"): (VIEWER, NONE),
    ("GET", "/api/history/settings"): (VIEWER, NONE),
    ("PUT", "/api/history/settings"): (ADMIN, HEADER),
    ("GET", "/api/history/{key}"): (VIEWER, NONE),
    ("DELETE", "/api/history/{key}"): (ADMIN, HEADER),
    ("GET", "/api/history/{key}/sessions"): (VIEWER, NONE),
    ("GET", "/api/history/{key}/events"): (VIEWER, NONE),
    ("GET", "/api/history/{key}/export"): (VIEWER, NONE),
    ("GET", "/api/history/{key}/verify"): (VIEWER, NONE),
    ("GET", "/api/history/{key}/marks"): (VIEWER, NONE),
    ("POST", "/api/history/{key}/marks"): (OPERATOR, HEADER),
    ("PUT", "/api/history/{key}/settings"): (ADMIN, HEADER),
    # ---- routes/archive.py: the archive destinations page's calls (admins)
    ("GET", "/api/history/archive"): (ADMIN, NONE),
    ("POST", "/api/history/archive"): (ADMIN, HEADER),
    ("GET", "/api/history/archive/preview"): (ADMIN, NONE),
    ("POST", "/api/history/archive/test"): (ADMIN, HEADER),
    ("PUT", "/api/history/archive/passphrase"): (ADMIN, HEADER),
    ("GET", "/api/history/archive/{id}"): (ADMIN, NONE),
    ("PUT", "/api/history/archive/{id}"): (ADMIN, HEADER),
    ("DELETE", "/api/history/archive/{id}"): (ADMIN, HEADER),
    ("POST", "/api/history/archive/{id}/test"): (ADMIN, HEADER),
    ("POST", "/api/history/archive/{id}/upload"): (ADMIN, HEADER),
    ("POST", "/api/history/archive/{id}/acknowledge"): (ADMIN, HEADER),
    ("PUT", "/api/history/archive/{id}/host-key"): (ADMIN, HEADER),
    ("GET", "/history/{key}"): (VIEWER, NONE),
    ("GET", "/api/mappings/{mid}/history"): (VIEWER, NONE),
    # ---- routes/fleet.py: the Fleet updates page (admins: it acts on other nodes; its
    #      GETs that ask the nodes check the CSRF header in their handler)
    ("GET", "/fleet"): (ADMIN, NONE),
    ("GET", "/api/fleet/table"): (ADMIN, NONE),
    ("GET", "/api/fleet/results"): (ADMIN, NONE),
    ("GET", "/api/fleet/add-form"): (ADMIN, NONE),
    ("GET", "/api/fleet/scan-form"): (ADMIN, NONE),
    ("GET", "/api/fleet/scan"): (ADMIN, NONE),
    ("POST", "/api/fleet/action"): (ADMIN, HEADER),
    ("POST", "/api/fleet/add"): (ADMIN, HEADER),
    ("POST", "/api/fleet/remove"): (ADMIN, HEADER),
    ("POST", "/api/fleet/confirm"): (ADMIN, HEADER),
    ("POST", "/api/fleet/scan"): (ADMIN, HEADER),
    ("PATCH", "/api/scoped-tokens/{tid}"): (ADMIN, HEADER),   # a token's scopes (3.6.0)
    ("GET", "/api/cluster/rollout"): (ADMIN, NONE),        # (its handler checks the CSRF header)
    ("GET", "/api/cluster/rollout-form"): (ADMIN, NONE),   # (the same: it asks every peer)
    ("POST", "/api/cluster/rollout"): (ADMIN, HEADER),
    ("POST", "/api/cluster/rollout/stop"): (ADMIN, HEADER),
    # ---- routes/replay.py: the History tab's Replay box (the form and Stop: operators)
    ("GET", "/api/history/{key}/replay"): (VIEWER, NONE),
    ("GET", "/api/history/{key}/replays"): (VIEWER, NONE),
    ("POST", "/api/history/{key}/replay"): (OPERATOR, HEADER),
    ("POST", "/api/replays/{jid}/stop"): (OPERATOR, HEADER),
    # ---- routes/assistants.py: the desk: what assistant tokens do and ask (the bar over a
    # console: who has the line; what was sent and the buttons only for operators) ----
    ("GET", "/assistants"): (OPERATOR, NONE),
    ("GET", "/assistants/saved/{iid}"): (OPERATOR, NONE),   # (a personal item: its account)
    ("GET", "/api/assistants/panel"): (OPERATOR, NONE),
    ("GET", "/api/assistants/banner"): (OPERATOR, NONE),
    ("POST", "/api/assistants/pause"): (OPERATOR, HEADER),
    ("POST", "/api/assistants/resume"): (OPERATOR, HEADER),
    ("POST", "/api/assistants/approvals/{aid}"): (OPERATOR, HEADER),
    ("GET", "/api/assistants/lines/{line}/bar"): (VIEWER, NONE),
    ("POST", "/api/assistants/lines/{line}/{what}"): (OPERATOR, HEADER),
    # ---- routes/changes.py: the change history (what each role sees: its handler; a CAN
    # bus's restore needs an admin, as its edits) ----
    ("GET", "/changes"): (VIEWER, NONE),
    ("POST", "/changes/restore"): (OPERATOR, FORM),
    ("POST", "/changes/keep"): (ADMIN, FORM),      # keep a version (routes/kept.py)
    ("POST", "/changes/release"): (ADMIN, FORM),
    # ---- routes/system.py ----
    ("GET", "/lang/{code}"): (PUBLIC, NONE),
    ("GET", "/healthz"): (PUBLIC, NONE),
    ("GET", "/licenses"): (VIEWER, NONE),  # the licence texts name the bundled versions
    ("GET", "/metrics"): (VIEWER, NONE),
    ("GET", "/api/ports.json"): (VIEWER, NONE),
    ("GET", "/api/ports/select"): (OPERATOR, NONE),
    ("GET", "/api/ports/table"): (VIEWER, NONE),
    ("MOUNT", "/static"): (PUBLIC, NONE),
}

# what the handler of an "account" route answers an open-access visitor (a form: 400, no
# change; the page itself: 200, with the reason)
ACCOUNT_REFUSALS = {
    "/settings/password": "Sign in to change your password.",
    "/settings/sessions/signout-others": "Sign in to manage your sessions.",
    "/settings/totp": "Sign in to set up two-factor sign-in.",
    "/settings/totp/enable": "Sign in to set up two-factor sign-in.",
    "/settings/totp/disable": "Sign in to set up two-factor sign-in.",
    "/settings/access-tokens": "Sign in to manage your access tokens.",
    "/settings/access-tokens/revoke": "Sign in to manage your access tokens.",
}

# the session gate's public paths, pinned: widening them opens routes without a session
PUBLIC_PREFIXES = ("/static", "/auth/", "/lang/")
CLUSTER_PEER_PATHS = {"/api/cluster/local", "/api/cluster/control",
                      "/api/cluster/mapping-data", "/api/cluster/mapping-save",
                      "/api/cluster/mapping-save-default", "/api/cluster/mapping-revert",
                      "/api/cluster/update", "/api/cluster/update/install",
                      "/api/cluster/update/check", "/api/cluster/update/approve",
                      "/api/cluster/history"}
CLUSTER_PEER_PREFIXES = ("/api/cluster/update/file/",)   # (the relayed files: GET only)
PUBLIC_PATHS = {"/login", "/setup", "/healthz", "/favicon.ico"} | CLUSTER_PEER_PATHS


def cluster_peer(path: str) -> bool:
    return path in CLUSTER_PEER_PATHS or path.startswith(CLUSTER_PEER_PREFIXES)

RANK = {VIEWER: 1, ACCOUNT: 1, OPERATOR: 2, PEER: 2, ADMIN: 3}
SESSION_CLASSES = set(RANK)
WRITE_METHODS = ("POST", "PUT", "DELETE", "PATCH")

ROLE_DENIED = "Forbidden: requires the {0} role."
CSRF_DENIED = "CSRF validation failed. Reload the page."
CROSS_SITE_DENIED = ("Refused: this request was sent by a page of another web site. If you used "
                     "ser2netweb’s own page, its address must reach ser2netweb unchanged (behind a "
                     "reverse proxy: as Host or X-Forwarded-Host).")
PEER_DENIED = "Sign in to manage other cluster nodes."
DENIALS = {ROLE_DENIED.format("operator"), ROLE_DENIED.format("admin"), CSRF_DENIED, PEER_DENIED}


def registered_routes(app) -> set:
    """(method, path) of every route of `app`: HTTP methods (HEAD comes with GET),
    "WS" for a WebSocket, "MOUNT" for a mounted app (a mounted router's own routes)."""
    out: set = set()

    def walk(routes, prefix: str) -> None:
        from starlette.routing import Mount, Route, WebSocketRoute

        for r in routes:
            if isinstance(r, Route):
                for method in sorted(r.methods - {"HEAD"}):
                    key = (method, prefix + r.path)
                    assert key not in out, f"{key} is registered twice: the second one never runs"
                    out.add(key)
            elif isinstance(r, WebSocketRoute):
                out.add(("WS", prefix + r.path))
            elif isinstance(r, Mount) and r.routes:
                walk(r.routes, prefix + r.path)
            elif isinstance(r, Mount):
                out.add(("MOUNT", prefix + r.path))
            else:
                raise AssertionError(f"a route of an unknown kind: {r!r}")

    walk(app.routes, "")
    return out


def gate_public(path: str) -> bool:
    """Does GuardMiddleware let `path` through without a session? (its own condition)"""
    return path in web_server.PUBLIC_PATHS or any(path.startswith(p) for p in web_server.PUBLIC_PREFIXES) \
        or web_server._cluster_peer(path)


def test_inventory():
    app = web_server.build_app(types.SimpleNamespace())  # building the routes reads no state
    routes = registered_routes(app)
    unclassified = sorted(routes - set(ROUTES))
    stale = sorted(set(ROUTES) - routes)
    assert not unclassified, ("routes without an access class; add them to ROUTES in "
                              "tests/web/test_route_access.py:\n  " + "\n  ".join(map(str, unclassified)))
    assert not stale, "ROUTES names routes the app no longer has:\n  " + "\n  ".join(map(str, stale))
    assert web_server.PUBLIC_PREFIXES == PUBLIC_PREFIXES, web_server.PUBLIC_PREFIXES
    assert web_server._CLUSTER_PEER_PREFIXES == CLUSTER_PEER_PREFIXES, \
        web_server._CLUSTER_PEER_PREFIXES
    assert web_server._CLUSTER_PEER_PATHS == CLUSTER_PEER_PATHS, web_server._CLUSTER_PEER_PATHS
    assert web_server.PUBLIC_PATHS == PUBLIC_PATHS, web_server.PUBLIC_PATHS
    assert set(ACCOUNT_REFUSALS) == {p for (_m, p), (a, _c) in ROUTES.items() if a == ACCOUNT}

    for (method, path), (access, csrf) in ROUTES.items():
        where = f"{method} {path} ({access}, {csrf})"
        if method == "WS":  # the middleware doesn't run for WebSockets: the handler checks
            assert access in SESSION_CLASSES and csrf in (ORIGIN, ORIGIN_OR_TOKEN), where
            assert (csrf == ORIGIN_OR_TOKEN) == path.startswith("/api/v1"), where
            continue
        if path.startswith("/api/v1"):  # token auth in the middleware, no cookies, no CSRF
            assert access in TOKEN_CLASSES and csrf == NONE, where
            assert (access in (TOKEN_WRITE, TOKEN_ADMIN, TOKEN_CREDENTIALS, TOKEN_NONE)) == (
                method in WRITE_METHODS), where
            continue
        if access == TOKEN_MCP:
            assert (method, path, csrf) == ("POST", "/mcp", NONE), where
            continue
        assert access not in TOKEN_CLASSES, where
        assert gate_public(path) == (access in (PUBLIC, SETUP, CLUSTER_KEY)), \
            f"{where}: the session gate {'skips' if gate_public(path) else 'guards'} it"
        assert cluster_peer(path) == (access == CLUSTER_KEY), where
        if path.startswith(CLUSTER_PEER_PREFIXES):
            assert method == "GET", f"{where}: a peer prefix is for files to fetch"
        if access == CLUSTER_KEY:
            assert csrf == NONE, where  # no cookie from another node: the key is the check
        elif method in WRITE_METHODS and path.startswith("/api/"):
            assert csrf == HEADER, f"{where}: GuardMiddleware checks X-CSRF-Token here"
        elif method in WRITE_METHODS:
            assert csrf == FORM, f"{where}: a form post outside /api/ must check _csrf"
        else:
            assert csrf == NONE, where
    print(f"inventory: all {len(routes)} routes and WebSockets classified; public path sets "
          "pinned and consistent with the matrix  OK")


def test_traffic_feed():
    """Who sees what in the console and the hex view (routes/common.py, console.py)."""
    from ser2netweb.config import MappingConfig, User
    from ser2netweb.engine.bridge import FROM_DEVICE, TO_DEVICE
    from ser2netweb.web.routes.common import console_interactive, sees_to_device
    from ser2netweb.web.routes.console import _TrafficMonitor

    net = MappingConfig.from_dict({"name": "net", "kind": "net"})
    read_only = MappingConfig.from_dict({"name": "ro", "kind": "net", "network": {"read_only": True}})
    bridge = MappingConfig.from_dict({"name": "pair", "kind": "serialbridge"})
    gateway = MappingConfig.from_dict({"name": "gw", "kind": "net", "network": {"protocol": "modbus"}})
    viewer, operator, admin = (User(username=r, role=r) for r in ("viewer", "operator", "admin"))
    visitors = [User(username="(no login)", role=r, source="anonymous") for r in ("viewer", "operator")]
    for u in (viewer, visitors[0]):
        assert not sees_to_device(u, net) and not console_interactive(u, net), u
        assert sees_to_device(u, bridge), "a serial↔serial bridge: devices on both ports"
    for u in (operator, admin, visitors[1]):
        assert sees_to_device(u, net) and console_interactive(u, net), u
        assert not console_interactive(u, read_only) and not console_interactive(u, bridge), u
        assert not console_interactive(u, gateway), "a Modbus gateway only watches its bus"

    def fed(mon):
        mon.feed_traffic(TO_DEVICE, b"typed-secret")
        mon.feed_traffic(FROM_DEVICE, b"Password: ")
        mon.close()
        return [item[::2] for item in asyncio.run(mon.take())[0]]

    assert fed(_TrafficMonitor(to_device=False)) == [(FROM_DEVICE, b"Password: ")]
    assert fed(_TrafficMonitor(to_device=True)) == [(TO_DEVICE, b"typed-secret"),
                                                    (FROM_DEVICE, b"Password: ")]
    print("hex view feed: what is sent to the device only for operators/admins (and both "
          "ports of a serial bridge); typing only for operators/admins  OK")


# ---------------------------------------------------------------- the live matrix
PW = "route-pass-1"
MID = "aaaaaaaaaaa1"   # an existing mapping: the WebSockets need one
BID = "bbbbbbbbbbb1"   # an existing CAN bus (simulated): its stream needs one
VIEWER_TOKEN = "s2n_route-access-viewer-token"
CLUSTER_KEY_VALUE = "route-access-cluster-key"
PARAMS = {"mid": "nosuchmapping", "name": "no-such-file", "username": "no-such-user",
          "action": "start", "code": "en", "bid": "nosuchbus", "job": "nosuchjob",
          "version": "9.9.9", "nid": "0000000000000000", "key": "m-nosuchmapping",
          "jid": "0000000000000000", "id": "00000000000000ff", "iid": "0000000000000000",
          "sid": "000000000000", "node": "0000000000000000", "tid": "0000000000000000",
          "batch": "0000000000000000", "line": "m-nosuchmapping", "aid": "000000000000",
          "what": "take-over"}


def probe_path(method: str, path: str) -> str:
    if method == "MOUNT":
        return path + "/app.css"
    return re.sub(r"\{(\w+)\}", lambda m: PARAMS[m.group(1)], path)


class _OneWriteConnection(http.client.HTTPConnection):
    """Sends the request head and a body in one write, as a browser sends a small form.

    Many probes are refused from the headers alone (no session, no token, no CSRF header),
    and the server then closes the connection, as urllib asks it to. A body sent in a
    second write can arrive after that close; Windows then resets the connection and the
    client loses the answer it hasn't read yet."""

    def _send_output(self, message_body=None, encode_chunked=False):
        if isinstance(message_body, bytes) and not encode_chunked:
            self._buffer.extend((b"", message_body))
            msg = b"\r\n".join(self._buffer)
            del self._buffer[:]
            self.send(msg)
            return
        super()._send_output(message_body, encode_chunked)


class _OneWriteHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_OneWriteConnection, req)


# a request or WebSocket that takes this long is named when it ends (a run that comes near
# run_all's time limit says where its time went; run_all's children write unbuffered)
SLOW_S = 2.0


# the time each route took since the last progress() line (by method and path pattern)
_SPENT: dict[str, float] = {}
_STARTED = [0.0]


def note_slow(began: float, what: str, route: str = "") -> None:
    took = time.monotonic() - began
    if route:
        _SPENT[route] = _SPENT.get(route, 0.0) + took
    if took >= SLOW_S:
        print(f"slow: {what} took {took:.1f} s", flush=True)


def progress(srv, step: str) -> None:
    """Where the time went (a run near run_all's time limit shows it): the seconds since
    the live part began, the server's threads and CPU time, and the routes that took a
    second or more in all since the last such line."""
    import psutil

    try:
        proc = psutil.Process(srv.proc.pid)
        cpu = proc.cpu_times()
        server = f"server {proc.num_threads()} threads, {cpu.user + cpu.system:.1f} s CPU"
    except (psutil.Error, OSError) as e:
        server = f"server: {e!r}"
    top = sorted(((t, r) for r, t in _SPENT.items() if t >= 1.0), reverse=True)[:5]
    _SPENT.clear()
    print(f"time: {step} at {time.monotonic() - _STARTED[0]:.1f} s; {server}"
          + "".join(f"; {r} {t:.1f} s" for t, r in top), flush=True)


class Client(Browser):
    """A browser (cookies, no redirects) that can leave out the CSRF token."""

    def __init__(self, base: str, name: str, rank: int = 0, account: bool = False):
        super().__init__(base)
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar),
                                              _NoRedirect(), _OneWriteHandler())
        self.name, self.rank, self.account = name, rank, account

    def send(self, method: str, path: str, csrf: bool = True, fields=None, headers=None,
             body: bytes | None = None):
        fields, headers = dict(fields or {}), dict(headers or {})
        if csrf:
            fields["_csrf"] = headers["X-CSRF-Token"] = self.csrf()
        if body is None and method != "GET":
            body = urllib.parse.urlencode(fields).encode()
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        began = time.monotonic()
        st, h, raw = self._open(urllib.request.Request(self.base + path, data=body,
                                                       headers=headers, method=method))
        note_slow(began, f"{self.name}: {method} {path} -> {st}",
                  f"{method} {re.sub(r'/[0-9a-f]{12,16}|nosuch[a-z]+|no-such-[a-z]+', '/*', path)}")
        return st, h, raw.decode("utf-8", "replace")


def to_login(h) -> bool:
    """A redirect to the sign-in page (a page request carries ?next=: where it leads back)."""
    loc = h.get("Location") or ""
    return loc == "/login" or loc.startswith("/login?next=")


def gated(path, st, h, body) -> bool:
    """The session gate: sign in first (a client that is not a browser asking for what
    monitoring reads gets 401, not the sign-in page)."""
    if path.startswith("/api/"):
        return st == 401 and json.loads(body) == {"error": "unauthorized"}
    if path in web_server.MONITORING_PATHS:
        return st == 401 and body.startswith("unauthorized: sign in to the web UI") and \
            h.get("WWW-Authenticate", "").startswith("Bearer")
    return st == 303 and to_login(h)


def passed(st, h, body) -> bool:
    """Got past every access check (whatever the handler answers then)."""
    return not (st == 401 or (st == 303 and to_login(h))
                or (st == 403 and body.strip() in DENIALS) or st >= 500)


def expectation(access: str, who: Client) -> str:
    if who.rank == 0:
        return "gate"
    if access == PEER and not who.account:
        return "peer"
    if who.rank < RANK[access]:
        return "operator" if RANK[access] == 2 else "admin"
    if access == ACCOUNT and not who.account:
        return "account"
    return "allowed"


def check_session_route(who: Client, method: str, path: str, access: str, csrf: str) -> None:
    probe = probe_path(method, path)
    want = expectation(access, who)
    if want == "allowed":
        if csrf in (FORM, HEADER):  # may use it: refused for the missing CSRF token only
            st, h, body = who.send(method, probe, csrf=False)
            ok = st == 403 and body.strip() == CSRF_DENIED
            if ok and csrf == HEADER:  # the middleware's check: now with the token
                st, h, body = who.send(method, probe)
                ok = passed(st, h, body)
        else:
            st, h, body = who.send(method, probe)
            ok = passed(st, h, body)
    else:  # with a valid CSRF token, so only the access rule can refuse it
        st, h, body = who.send(method, probe)
        if want == "gate":
            ok = gated(probe, st, h, body)
        elif want == "peer":
            ok = st == 403 and body.strip() == PEER_DENIED
        elif want == "account":
            ok = st == (200 if method == "GET" else 400) and ACCOUNT_REFUSALS[path] in body
        else:
            ok = st == 403 and body.strip() == ROLE_DENIED.format(want)
    if want != "allowed":
        should = f"be refused ({want})"
    elif csrf in (FORM, HEADER):
        should = "get past the access checks, and be refused without its CSRF token"
    else:
        should = "get past the access checks"
    assert ok, (f"{who.name}: {method} {probe} ({access}) should {should}; got {st} "
                f"{h.get('Location') or ''} {body[:160]!r}")


def ws_status(base: str, path: str, cookie: str | None = None, origin: str | None = None,
              token: str | None = None) -> int:
    """101 when the WebSocket is accepted, else the HTTP status of the refused handshake."""
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    name = ui_cookie("ser2net_session", urllib.parse.urlsplit(base).port)
    headers = {"Cookie": f"{name}={cookie}"} if cookie else {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    began = time.monotonic()
    try:
        with connect("ws" + base[len("http"):] + path, additional_headers=headers,
                     origin=origin, open_timeout=10):
            note_slow(began, f"WebSocket {path}: its opening handshake")
            began = time.monotonic()
        note_slow(began, f"WebSocket {path}: its closing handshake")
        return 101
    except InvalidStatus as e:
        note_slow(began, f"WebSocket {path}: its refusal ({e.response.status_code})")
        return e.response.status_code


def session_routes():
    return [(m, p, a, c) for (m, p), (a, c) in ROUTES.items() if a in SESSION_CLASSES and m != "WS"]


def websocket_paths(tokens: bool = False):
    """The WebSockets (tokens: those that take a REST API token too)."""
    return [p.replace("{mid}", MID).replace("{bid}", BID) for (m, p), (_a, c) in ROUTES.items()
            if m == "WS" and (not tokens or c == ORIGIN_OR_TOKEN)]


def check_websockets(srv, who: Client, accepted: bool) -> None:
    session = who.cookie("ser2net_session")
    for path in websocket_paths():
        st = ws_status(srv.base, path, session.value if session else None)
        assert (st == 101) == accepted, f"{who.name}: WebSocket {path} -> {st}"


def test_live():
    users = [{"username": u, "password_hash": hash_password(PW), "role": r, "pwd_version": 1}
             for u, r in (("admin", "admin"), ("op", "operator"), ("view", "viewer"))]
    config = {
        "users": users, "admin_ui": {"mcp": True},
        "api_token_hash": hash_token(VIEWER_TOKEN), "api_token_role": "viewer",
        "cluster": {"enabled": True, "key": CLUSTER_KEY_VALUE, "discovery_port": free_port()},
        "mappings": [{"id": MID, "name": "route-access", "enabled": True, "kind": "net",
                      "serial": {"port": "/dev/ser2net-route-access"},
                      "network": {"mode": "server", "protocol": "raw", "bind_ip": "127.0.0.1",
                                  "port": free_port()}}],
        "can_buses": [{"id": BID, "name": "route-access-can",
                       "adapter": {"backend": "sim", "channel": "route-access"}}],
    }
    with Server(config) as srv:
        try:
            _live(srv)
        except BaseException:
            print("--- server log (tail) ---\n" + srv.output()[-3000:])
            raise


def _live(srv) -> None:
    _STARTED[0] = time.monotonic()
    base = srv.base
    anon = Client(base, "no session (login required)")
    admin = Client(base, "admin", 3, True)
    operator = Client(base, "operator", 2, True)
    viewer = Client(base, "viewer", 1, True)
    for c, u in ((admin, "admin"), (operator, "op"), (viewer, "view")):
        c.login(u, PW)
    signed_in = (viewer, operator, admin)
    routes = session_routes()

    # ---- sessions: no session, viewer, operator, admin ----
    for who in (anon, *signed_in):
        for route in routes:
            check_session_route(who, *route)
    forged = Client(base, "a forged session cookie")
    forged.jar.set_cookie(http.cookiejar.Cookie(
        0, ui_cookie("ser2net_session", srv.port), "eyJ1IjoiYWRtaW4ifQ.forged", None, False,
        "127.0.0.1", False, False, "/", True, False, None, False, None, None, {}))
    assert gated("/", *forged.send("GET", "/"))
    assert gated("/api/status", *forged.send("GET", "/api/status"))
    st, _, body = admin.send("POST", "/api/mappings/save", headers={"X-CSRF-Token": "not-the-cookie"},
                             csrf=False)
    assert st == 403 and body.strip() == CSRF_DENIED, "a CSRF header must match the cookie"
    print(f"sessions: {len(routes)} routes x (no session, viewer, operator, admin) answer as the "
          "matrix says; a form a role may post is refused without its CSRF token  OK")
    progress(srv, "sessions")

    # ---- a page of another site: every state-changing browser route refuses it ----
    writes = [(m, p) for (m, p), (a, _c) in ROUTES.items() if m in WRITE_METHODS
              and a not in (CLUSTER_KEY, *TOKEN_CLASSES)]
    for method, path in writes:
        for who in (anon, admin):
            for headers in ({"Origin": "http://attacker.example"},
                            {"Origin": base.replace(str(srv.port), str(srv.port + 1))},
                            {"Sec-Fetch-Site": "cross-site", "Origin": base}):
                st, _, body = who.send(method, probe_path(method, path), headers=headers)
                assert st == 403 and body.strip() == CROSS_SITE_DENIED, \
                    f"{who.name}: {method} {path} {headers} -> {st} {body[:120]!r}"
    print(f"cross-site: all {len(writes)} state-changing browser routes refuse a request a page "
          "of another site made, with a valid CSRF token too  OK")
    progress(srv, "cross-site")

    # ---- public routes and first-run setup (the gate's side: test_inventory) ----
    for (method, path), (access, csrf) in ROUTES.items():
        if access == PUBLIC:  # a handler may still send to /login itself (SSO switched off)
            st, h, body = anon.send(method, probe_path(method, path), csrf=csrf != FORM)
            ok = ((st == 403 and body.strip() == CSRF_DENIED) if csrf == FORM
                  else (st != 401 and st < 500))
            assert ok, f"public {method} {path} -> {st} {body[:120]!r}"
        elif access == SETUP:
            st, h, _ = anon.send(method, path)
            assert st == 303 and h.get("Location") == "/", f"{method} {path} after setup -> {st}"
    print("public routes answer without a session; setup is closed once an admin exists  OK")
    progress(srv, "public")

    # ---- cluster-key routes: never by a session, only with the key ----
    for (method, path), (access, _c) in ROUTES.items():
        if access != CLUSTER_KEY:
            continue
        probe = probe_path(method, path) + ("?mid=" + PARAMS["mid"] if method == "GET" else "")
        for who, headers in ((anon, {}), (anon, {"X-Cluster-Key": "not-the-key"}),
                             (viewer, {}), (admin, {})):
            st, _, body = who.send(method, probe, csrf=False, headers=headers)
            assert st == 403 and body.strip() != CSRF_DENIED, f"{who.name} {method} {path} {headers} -> {st}"
    print("cluster peer routes: refused without the cluster key, sessions don't count  OK")
    progress(srv, "cluster peer")

    # ---- REST API: bearer token only ----
    def api(method, path, token=None, cookie_client=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        body = b"not json" if method in ("POST", "PUT") else None
        if body is not None:
            headers["Content-Type"] = "application/json"
        st, h, text = (cookie_client or anon).send(method, path, csrf=False, headers=headers, body=body)
        return st, text

    def check_token(token, may_write, admin_token=False):
        for (method, path), (access, _c) in ROUTES.items():
            if access not in TOKEN_CLASSES:
                continue
            probe = probe_path(method, path)
            if access == TOKEN_PUBLIC:
                assert api(method, probe)[0] == 200, path
                continue
            if access == TOKEN_CREDENTIALS:   # (no user name and password: refused, a
                for bad in (None, token):     # token or not)
                    st, text = api(method, probe, bad)
                    assert st in (400, 401, 415) and json.loads(text)["error"] in (
                        "invalid_json", "invalid_request", "unauthorized"), \
                        f"{method} {probe} -> {st} {text[:80]}"
                continue
            for bad, who in ((None, None), ("s2n_wrong", None), (None, admin)):
                st, text = api(method, probe, bad, who)
                assert st == 401 and json.loads(text)["error"] == "unauthorized", \
                    f"{method} {probe} token={bad} cookie={who and who.name} -> {st}"
            st, text = api(method, probe, token)
            if (access in (TOKEN_WRITE, TOKEN_OPERATOR) and not may_write) or (
                    access in (TOKEN_ADMIN, TOKEN_ADMIN_READ) and not admin_token) or (
                    access == TOKEN_NONE):
                assert st == 403 and json.loads(text)["error"] == "forbidden", f"{method} {probe} -> {st}"
            else:  # past the token check: the handler answers (404, 400 for the bad body)
                assert st not in (401, 403) and st < 500, f"{method} {probe} -> {st} {text[:80]}"

    check_token(VIEWER_TOKEN, may_write=False)
    progress(srv, "viewer token")
    tokens = {}
    for role in ("operator", "admin"):
        st, h, _ = admin.send("POST", "/settings/api-token", fields={"api_token_role": role})
        assert st == 303 and h.get("Location") == "/settings#api-token", st   # the page shows it
        page = admin.get("/settings")[2]
        tokens[role] = re.search(r"s2n_[A-Za-z0-9_\-]+", page).group(0)
        check_token(tokens[role], may_write=True, admin_token=role == "admin")
        progress(srv, f"{role} token")
    print("REST API: no / a wrong token or a session cookie -> 401, a viewer token can't write, "
          "an operator token can, but not what is an admin token's  OK")

    # ---- WebSockets: a session (or open access), same origin ----
    check_websockets(srv, anon, accepted=False)
    for who in signed_in:
        check_websockets(srv, who, accepted=True)
    for path in websocket_paths():
        cookie = admin.cookie("ser2net_session").value
        assert ws_status(base, path, cookie, origin="http://attacker.example") == 403, path
        assert ws_status(base, path, cookie, origin=base) == 101, path
    for path in websocket_paths(tokens=True):  # a REST API token instead of a session
        token = tokens["admin"]   # (a viewer token's stream: test_can_ws)
        assert ws_status(base, path, token=token) == 101, path
        # (not a browser's: another site's page can't send the header)
        assert ws_status(base, path, token=token, origin="http://attacker.example") == 101
        assert ws_status(base, path, token="s2n_wrong") == 401, path
        assert ws_status(base, path, token="s2n_wrong", cookie=cookie) == 401, \
            "a token that is sent is the one that counts"
    print("WebSockets: need a session (or, the CAN stream, a REST API token); a page of "
          "another site is refused  OK")
    progress(srv, "WebSockets")

    # ---- open access: visitors without a session get a role ----
    for role, rank in (("viewer", 1), ("operator", 2)):
        st, _, _ = admin.send("POST", "/settings/access", fields={"anonymous_role": role})
        assert st == 303 and "Open access enabled" in admin.get("/settings")[2], st
        visitor = Client(base, f"open-access visitor ({role})", rank, False)
        for route in routes:
            check_session_route(visitor, *route)
        check_websockets(srv, visitor, accepted=True)
    st, _, _ = admin.send("POST", "/settings/access", fields={"require_login": "on",
                                                             "anonymous_role": "viewer"})
    assert st == 303 and srv.saved_config()["admin_ui"]["require_login"] is True
    check_websockets(srv, Client(base, "no session (login required again)"), accepted=False)
    print(f"open access: visitors as viewer and as operator over all {len(routes)} routes; no "
          "peer actions, no account pages, nothing above their role  OK")
    progress(srv, "open access")


def main():
    test_inventory()
    test_traffic_feed()
    test_live()
    print("\nPASS: every route and WebSocket answers as the access matrix says")


if __name__ == "__main__":
    main()
