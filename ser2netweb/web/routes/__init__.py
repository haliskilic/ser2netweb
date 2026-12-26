"""HTTP routes: pages (login/setup/dashboard/settings) + HTMX/JSON API.

Interaction model (HTMX, no SPA):
  - the mappings panel polls GET /api/status every 2s and also refreshes when a
    response sets the `HX-Trigger: refreshMappings` header,
  - add/edit load a server-rendered form fragment into #form-panel,
  - save/delete/start/stop return an empty body + the refresh trigger.

One module per area; each exposes ``routes(ctx)``:
  login      sign-in, logout, first-run setup, OIDC SSO
  totp       two-factor sign-in: the code step, setting it up in Settings
  settings   the Settings page and its forms, mappings export/import
  mappings   dashboard, mapping table/form/actions, log and console panels
  console    the console and hex-view WebSockets, the console's serial BREAK
  console_seq the console's command library, sequences, jobs, file transfers (and REST)
  bootenv    a board's bootloader environment: its calls (and REST); /bootenv leads to Settings
  cluster    LAN cluster view, remote control and remote edit
  fleet      the Fleet updates page: the updates of this node, the cluster's and remote ones
  system     /healthz, /metrics, serial port list
  can        the CAN buses' calls for the pages (/api/can/...) and their stream (can_stream)
  can_pages  the CAN buses' pages (/can, /can/{id}) and the fragments they poll
  can_record the CAN recordings' calls (with can.py's) and the timeline's page
  history    the traffic history: the History tab's calls (/api/history/...), its pages
  archive    its archive destinations: Settings -> Traffic history -> Archive destinations
  history_nodes  the traffic history of the other nodes through this one, the overview
  assistants the desk: what assistant tokens (AI assistants, test rigs) do and ask (and REST)
  assistant_tokens  Settings → Assistant tokens and /api/v1/assistant-tokens (what their calls
             pass before they act: device)
  changes    the change history: the configuration's versions, their differences, a restore
Shared helpers live in common (Ctx), forms (form parsing) and ops (mapping operations).
"""
from __future__ import annotations

from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from starlette.routing import BaseRoute, Mount
from starlette.staticfiles import StaticFiles

from . import (archive, assistant_tokens, assistants, bootenv, can, can_pages, can_record, changes,
               cluster, console, console_seq, fleet, history, history_nodes, login, mappings, replay,
               settings, system, totp)
from .common import Ctx
from .forms import _build_mapping_dict, _preserve_unmanaged_fields

if TYPE_CHECKING:
    from starlette.responses import Response
    from starlette.templating import Jinja2Templates
    from starlette.types import Scope

    from ...state import AppState

__all__ = ["build_routes", "_build_mapping_dict", "_preserve_unmanaged_fields"]

# a year: the longest lifetime HTTP caches honour
_IMMUTABLE = "public, max-age=31536000, immutable"


class StaticAssets(StaticFiles):
    """/static. The pages link every asset with ?v=<a hash of the static files>
    (server.asset_version()), so a request carrying the current one may be cached for good:
    the URL changes whenever an asset does. Others are revalidated as before."""

    def __init__(self, directory: str, version: str) -> None:
        super().__init__(directory=directory)
        self.version = version

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        if response.status_code in (200, 304) and query.get("v") == [self.version]:
            response.headers["Cache-Control"] = _IMMUTABLE
        return response


def build_routes(templates: Jinja2Templates, state: AppState,
                 static_dir: str) -> list[BaseRoute]:
    from .. import mcp   # (here, both: they import .routes, no import cycle)
    from ..api import build_api_routes

    ctx = Ctx(templates, state)
    return [
        *login.routes(ctx),
        *totp.routes(ctx),
        *settings.routes(ctx),
        # Settings → Assistant tokens: its forms (after the settings: ctx.settings_done)
        *assistant_tokens.routes(ctx),
        # the traffic history's archive destinations (/settings/archive, /api/history/archive:
        # before the history's /api/history/{key})
        *archive.routes(ctx),
        # JSON REST API (bearer-token auth, enforced in GuardMiddleware)
        *build_api_routes(state),
        # the MCP endpoint, /mcp, for AI assistants (the same tokens, the same gate)
        *mcp.routes(state),
        # before mappings: its POST /api/mappings/{mid}/{action} would take .../break
        *console.routes(ctx),
        # the traffic history's calls for the History tab (/api/history), its pages
        # (the other nodes' history and the overview first: /api/history/{key} would take
        # /api/history/overview)
        *history_nodes.routes(ctx),
        *history.routes(ctx),
        # the console's commands panel: library, runs, jobs, file transfers (/api/console)
        *console_seq.routes(ctx),
        # a board's bootloader environment: its calls (/api/bootenv,
        # /api/mappings/{mid}/bootenv/...) and /bootenv, the old page's address
        *bootenv.routes(ctx),
        *mappings.routes(ctx),
        # the CAN buses' calls for the pages (/api/can) and their stream
        *can.routes(ctx),
        # the serial + CAN timeline's page (before /can/{bid})
        *can_record.page_routes(ctx),
        # the CAN buses' pages (/can) and the fragments they poll
        *can_pages.routes(ctx),
        *cluster.routes(ctx),
        # the Fleet updates page (/fleet) and its fragments
        *fleet.routes(ctx),
        # a mapping's traffic history replayed as a virtual device (the History tab's box)
        *replay.routes(ctx),
        # the desk (/assistants): who works on a line, people's answers to assistants
        *assistants.routes(ctx),
        # the change history (/changes)
        *changes.routes(ctx),
        *system.routes(ctx),
        Mount("/static", app=StaticAssets(static_dir, str(templates.env.globals["asset_version"])),
              name="static"),
    ]
