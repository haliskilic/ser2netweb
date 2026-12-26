"""The CAN buses' pages of the web UI, and the fragments they refresh themselves with.

  /can                  the buses (a table the page polls: /api/can/table)
  /can/new              the form of a new bus (admins)
  /can/bittiming        the bit-timing calculator, without a bus
  /can/{bid}            one bus: its header (polled: .../header, with the diagnosis's worst
                        finding), the live trace (the stream of can_stream.py), identifiers,
                        signals, transmission, the rest-bus simulation, the tools (jobs),
                        the diagnosis and health report, bit timing, live settings, clients
                        (polled: .../clients), the traffic history, the log (polled:
                        .../log), lending
  /can/{bid}/edit       the form of a bus (admins)

The pages call the bus's JSON calls (routes/can.py, /api/can/...) from static/can.js and
static/can-trace.js; here are only what the server renders: the pages, the polled
fragments (204 while unchanged, as the dashboard's), and a download of the frames the
bus's ring buffer holds, in one of the CAN log formats (ser2netweb/can/formats)."""
from __future__ import annotations

import asyncio
import dataclasses
import io
import re
import time
from typing import TYPE_CHECKING, Any, Optional, TypedDict

from starlette.responses import PlainTextResponse, Response
from starlette.routing import BaseRoute, Route

from ...can.backend import TEST_MODES
from ...can.config import CAN_BUSES_MAX, RING_MAX, SERVICE_PORTS, CanBusConfig, bus_settings
from ...config import WILDCARDS, valid_mapping_id
from ...history.manager import bus_key
from ...i18n import _
from . import ops
from .assistants import bar_wanted
from .common import Ctx, current_user, desk_marks, has_role, unchanged_or

if TYPE_CHECKING:
    from jinja2 import Environment
    from starlette.requests import Request

    from ...state import AppState

# what the trace's download offers (formats.FORMATS: the ones written without python-can)
EXPORT_FORMATS = ("candump", "asc", "csv", "trc", "pcapng")
# the bit rates the form offers (others: "Custom…")
BITRATES = (10000, 20000, 50000, 83333, 100000, 125000, 250000, 500000, 800000, 1000000)
DATA_BITRATES = (1000000, 2000000, 4000000, 5000000, 8000000)
_FILE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_SHELL_WORD = re.compile(r"[A-Za-z0-9._-]+")


class Roles(TypedDict):
    """What the pages show by the user's role (templates: can_operate, is_admin)."""
    can_operate: bool
    is_admin: bool


def may_configure(request: Request, bus: CanBusConfig) -> bool:
    """Whether the session's user may change the bus's bit timing and modes live (the
    hub's rule, CAN_SPEC 4.5: admins; operators where the bus lets them). A settings lock
    held by somebody else is the hub's to refuse."""
    user = current_user(request)
    return has_role(user, "admin") or (has_role(user, "operator")
                                       and bus.tx.operators_may_configure is True)


def service_host(request: Request, bind_ip: str) -> str:
    """The address a PC reaches a service of this server at: its own bind address, else
    the host name the page came to."""
    if bind_ip not in WILDCARDS:
        return f"[{bind_ip}]" if ":" in bind_ip else bind_ip
    host = request.url.hostname or "localhost"
    return f"[{host}]" if ":" in host else host


def form_choices() -> dict[str, Any]:
    """The choices of the bus form's alert and checksum rules, in the page's language."""
    from ...can.config import CHECKSUM_METHODS
    return {
        "checksum_methods": CHECKSUM_METHODS,
        "alert_kinds": [("bus_off", _("the adapter goes bus-off")),
                        ("error_passive", _("the adapter goes error passive")),
                        ("silent", _("nothing comes for a while")),
                        ("id_missing", _("an identifier stops coming")),
                        ("signal", _("a signal’s value")),
                        ("error_rate", _("error frames come often"))],
        "signal_ops": [("above", _("is above")), ("below", _("is below")),
                       ("outside", _("is outside")), ("inside", _("is inside")),
                       ("change", _("changes")), ("equal", _("equals"))],
    }


def _status(state: AppState, bus: CanBusConfig) -> dict[str, Any]:
    return state.can.status(bus.id) or {}


# why an adapter is not there, as the backends word it (English) -> the page's text
def _adapter_texts() -> tuple[tuple[str, str], ...]:
    return (
        (r"There is no network interface (\S+) \(the adapter is unplugged, or its driver is not "
         r"loaded\)\.", _("There is no network interface {0} (the adapter is unplugged, or its "
                          "driver is not loaded).")),
        (r"No CAN adapter with serial number (\S+) is plugged in\.",
         _("No CAN adapter with serial number {0} is plugged in.")),
        (r"No Kvaser adapter with serial number (\S+) is plugged in\.",
         _("No CAN adapter with serial number {0} is plugged in.")),
        (r"No CAN adapter with USB port (\S+) is plugged in\.",
         _("No CAN adapter is plugged in at USB port {0}.")),
        (r"The network interface (\S+) is gone\.", _("The network interface {0} is gone.")),
        (r"The (?:network )?interface (\S+) (?:went|is) down\.",
         _("The network interface {0} is down.")),
        (r"The gs_usb adapter is no longer plugged in\.", _("The adapter is no longer plugged in.")),
    )


def page_status(state: AppState, bus: CanBusConfig) -> dict[str, Any]:
    """The bus's status as its pages show it: `error_text`, the usual reasons an adapter is
    away in the page's language (else the backend's own text), `down`, whether the interface
    is there but down, and the lease's text."""
    st = _status(state, bus)
    error = str(st.get("error") or "")
    text = error
    for pattern, shown in _adapter_texts():
        if m := re.fullmatch(pattern, error):
            text = shown.format(*m.groups())
            break
    out = {**st, "error_text": text,
           "down": re.fullmatch(r"The .*interface \S+ (went|is) down\.", error) is not None}
    lend = st.get("lend") or {}
    if lend.get("text") and (lease := lend.get("lease")):
        out["lend"] = {**lend, "text": _("Lent to {0} from {1} until {2}").format(
            lease.get("user"), lease.get("client"), lease.get("until_text"))}
    return out


# the modes the forms grey out where the adapter lacks them (LinkInfo.caps' names)
FORM_MODES = ("one-shot", *(mode for _attr, mode in TEST_MODES), "tdc-auto", "tdc-manual")


def modes_offered(st: dict[str, Any], bus: CanBusConfig) -> dict[str, bool]:
    """For each of FORM_MODES whether the bus's adapter offers it, as far as it says: the
    modes its driver has (the status' link.detail.ctrlmode_supported: Linux 6.0 and later,
    the simulated bus); True where nothing is known, but TDC on a SocketCAN interface
    that reports no TDC limits (link.detail.tdc_const: Linux 5.16 and later, a driver
    with TDC). Through python-can: a Kvaser channel's caps (CANlib's modes; before it
    opened, the ones CANlib may have), none for the other interfaces."""
    from ...can.backend import default_backend
    kind = default_backend() if bus.adapter.backend == "auto" else bus.adapter.backend
    if kind == "pythoncan":
        from ...can.pythoncan import KVASER_MODES
        if (bus.adapter.pythoncan.interface or "kvaser").strip().lower() != "kvaser":
            return {mode: False for mode in FORM_MODES}
        caps = (st.get("adapter") or {}).get("caps")
        known = caps if isinstance(caps, list) and caps else KVASER_MODES
        return {mode: mode in known for mode in FORM_MODES}
    detail = (st.get("link") or {}).get("detail") or {}
    modes = detail.get("ctrlmode_supported")
    if isinstance(modes, list):
        return {mode: mode in modes for mode in FORM_MODES}
    offered = {mode: True for mode in FORM_MODES}
    if kind == "socketcan" and detail.get("kind") and "tdc_const" not in detail:
        offered["tdc-auto"] = offered["tdc-manual"] = False
    return offered


def form_context(bus: CanBusConfig, is_new: bool, offered: dict[str, bool],
                 live_box: dict | None = None, with_defaults: bool = True,
                 env: Environment | None = None) -> dict[str, Any]:
    """What can_form.html is rendered with, but the user's roles: `offered`, the modes the
    adapter has (modes_offered); `live_box`, the bus's live change (ops.can_bus_live_box);
    `with_defaults`, with a new bus's field values (can_form_defaults, from the templates
    of `env`), for the sections' "N changed"."""
    from ...can.backend import default_backend
    return {"bus": bus, "is_new": is_new, "live_box": live_box, "auto_is": default_backend(),
            "offered": offered, "bitrates": BITRATES, "data_bitrates": DATA_BITRATES,
            "service_names": tuple(SERVICE_PORTS), **form_choices(),
            "form_defaults": can_form_defaults(env) if with_defaults else {}}


_FORM_DEFAULTS: dict[str, str] | None = None


def can_form_defaults(env: Environment | None = None) -> dict[str, str]:
    """(3.11.0) Each field of a new bus's form, by name (a field's name is its place in the
    bus's JSON, its data-k), and its value as the browser starts with it (forms.FormValues):
    what static/app.js counts the changed settings of the form's folded sections against,
    as forms.form_defaults() for a mapping's. Rendered (the page's main block alone) and
    read once per process: the values depend neither on the language nor on the adapters
    here (those only decide what is shown or greyed out). `env`: the server's templates,
    which have the page compiled anyway (a fresh environment would compile it again, on the
    event loop); None: a fresh one (the tests)."""
    global _FORM_DEFAULTS
    if _FORM_DEFAULTS is None:
        from .forms import FormValues
        if env is None:
            from ..server import make_templates
            env = make_templates().env
        bus = CanBusConfig()
        template = env.get_template("can_form.html")
        context = template.new_context({"request": None, "can_operate": True, "is_admin": True,
                                         **form_context(bus, True, modes_offered({}, bus),
                                                        with_defaults=False)})
        parser = FormValues()
        parser.feed("".join(template.blocks["main"](context)))
        parser.close()
        _FORM_DEFAULTS = parser.values
    return _FORM_DEFAULTS


def routes(ctx: Ctx) -> list[BaseRoute]:
    """The pages and their fragments (they read `state` only when called)."""
    state = ctx.state

    def bus_of(request: Request) -> Optional[CanBusConfig]:
        bid = request.path_params["bid"]
        return state.config.get_can_bus(bid) if valid_mapping_id(bid) else None

    def roles(request: Request) -> Roles:
        user = current_user(request)
        return Roles(can_operate=has_role(user, "operator"), is_admin=has_role(user, "admin"))

    def gone(request: Request) -> Response:
        return ctx.render(request, "can_missing.html", status_code=404)

    async def can_page(request: Request) -> Response:
        return ctx.render(request, "can.html", **roles(request),
                          room=len(state.config.can_buses) < CAN_BUSES_MAX)

    async def can_table(request: Request) -> Response:
        # polled every 2 s: 204 while the table the browser has is the same
        buses = list(state.config.can_buses)
        statuses = {b.id: page_status(state, b) for b in buses}
        changes, removed = ops.can_bus_changes(state)   # (live.py: badges, deleted rows)
        resp = await ctx.arender(request, "_can_buses_body.html", buses=buses,
                                 statuses=statuses, live={"changes": changes,
                                                          "removed": removed},
                                 ai=desk_marks(state, "c"), **roles(request))
        return unchanged_or(request, resp)

    async def form(request: Request, bus: CanBusConfig, is_new: bool) -> Response:
        offered = modes_offered({} if is_new else _status(state, bus), bus)
        return await ctx.arender(request, "can_form.html", **form_context(
            bus, is_new, offered,
            live_box=None if is_new else ops.can_bus_live_box(state, bus.id),
            env=ctx.templates.env), **roles(request))

    async def bittiming_page(request: Request) -> Response:
        from ...can.bittiming import CONTROLLERS
        return ctx.render(request, "can_bittiming.html", controllers=list(CONTROLLERS.values()),
                          may_configure=False, **roles(request))

    async def new_page(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        if len(state.config.can_buses) >= CAN_BUSES_MAX:
            return PlainTextResponse(_("At most {0} CAN buses can be set up.").format(
                CAN_BUSES_MAX), status_code=409)
        return await form(request, CanBusConfig(), True)

    async def edit_page(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin"):
            return deny
        bus = bus_of(request)
        return await form(request, bus, False) if bus is not None else gone(request)

    async def bus_page(request: Request) -> Response:
        bus = bus_of(request)
        if bus is None:
            return gone(request)
        st = page_status(state, bus)
        wanted = (st.get("settings") or {}).get("wanted") or {}
        live = {**dataclasses.asdict(bus_settings(bus.bus)), **wanted}
        services = [(name, getattr(bus.services, name)) for name in SERVICE_PORTS]
        # what the command lines name the bus by: its name when a shell takes it as it
        # is, else its id (the client finds a bus by either)
        shell_name = bus.name if _SHELL_WORD.fullmatch(bus.name or "") else bus.id
        from ...can.bittiming import CONTROLLERS
        from .can import caller_of_session
        from .can_toolspec import choice_labels, tool_forms
        from .history import history_context
        caller = caller_of_session(request)
        return ctx.render(
            request, "can_bus.html", bus=bus, st=st, live=live, shell_name=shell_name,
            assistants=bar_wanted(state, bus_key(bus.id)),
            offered=modes_offered(st, bus),
            server_url=str(request.base_url).rstrip("/"),
            may_configure=may_configure(request, bus), services=services,
            service_host=lambda ip: service_host(request, ip),
            bitrates=BITRATES, data_bitrates=DATA_BITRATES, export_formats=EXPORT_FORMATS,
            controllers=list(CONTROLLERS.values()), tools=tool_forms(),
            scan=tool_forms(("bitrate-scan",)), choice_labels=choice_labels(),
            me=caller.user if caller is not None else "",
            personal_tokens_off=state.config.personal_tokens_enabled is not True,
            mappings=list(state.config.mappings), live_box=ops.can_bus_live_box(state, bus.id),
            history=history_context(state, request, bus_key(bus.id), bus.label()),
            **roles(request))

    async def header(request: Request) -> Response:
        bus = bus_of(request)
        if bus is None:
            return gone_fragment()
        st = page_status(state, bus)
        findings: list[dict[str, Any]] = []
        if st.get("state") == "running":   # (the others' banners say it already)
            try:
                findings = [f for f in await asyncio.to_thread(state.can.diagnosis, bus.id)
                            if f.get("severity") in ("error", "warning")]
            except Exception as e:  # (the header shows the state without it)
                state.log(f"[{bus.label()}] ERROR: the diagnosis failed: {e!r}")
        resp = await ctx.arender(request, "_can_header.html", bus=bus, st=st,
                                 findings=findings, live_box=ops.can_bus_live_box(state, bus.id),
                                 **roles(request))
        return unchanged_or(request, resp)

    async def clients(request: Request) -> Response:
        bus = bus_of(request)
        if bus is None:
            return gone_fragment()
        resp = await ctx.arender(request, "_can_clients.html", bus=bus,
                                 st=_status(state, bus), **roles(request))
        return unchanged_or(request, resp)

    async def log(request: Request) -> Response:
        """The bus's Log tab: its log (logs/can/<id>.log), the last lines newest first, as a
        mapping's Log tab shows its own (state.read_can_log: at most the last 1000 lines,
        read from the file's last 512 KB). Polled every 5 s while the tab is shown."""
        bus = bus_of(request)
        if bus is None:
            return gone_fragment()
        lines = await asyncio.to_thread(state.read_can_log, bus.id)
        resp = await ctx.arender(request, "_can_log.html", bus=bus, lines=lines)
        return unchanged_or(request, resp)

    def gone_fragment() -> Response:
        return PlainTextResponse(_("No such CAN bus (it may have been deleted)."),
                                 status_code=404)

    async def export(request: Request) -> Response:
        """A file of the frames the bus's ring buffer holds (after=SEQ: newer than that;
        limit=N: at most that many, the oldest of them), in one of EXPORT_FORMATS."""
        bus = bus_of(request)
        if bus is None:
            return gone_fragment()
        fmt = request.query_params.get("format", "candump")
        try:
            after = int(request.query_params.get("after", "0"))
            limit = int(request.query_params.get("limit", str(RING_MAX)))
        except ValueError:
            after = limit = -1
        if fmt not in EXPORT_FORMATS or after < 0 or not 1 <= limit <= RING_MAX:
            return PlainTextResponse(_("Pick one of the formats offered."), status_code=400)
        hub = state.can.hub(bus.id)
        if hub is None:
            return PlainTextResponse(_("The CAN bus is not running."), status_code=409)
        from ...can import formats

        name = "".join(c for c in bus.label() if not c.isspace()) or bus.id

        def work() -> bytes:
            frames = hub.recent(after, limit)
            out = io.BytesIO()
            with formats.open_writer(fmt, out, buses=[name]) as w:
                w.write(frames, name)
            return out.getvalue()

        body = await asyncio.to_thread(work)
        info = formats.FORMATS[fmt]
        stem = _FILE_NAME.sub("_", bus.label()).strip("._") or bus.id
        stamp = time.strftime("%Y%m%d-%H%M%S")
        ctx.audit(request, "can_export", f"{bus.label()}: {fmt}")
        return Response(body, media_type=info.media_type, headers={
            "Content-Disposition": f'attachment; filename="{stem}-{stamp}{info.extension}"'})

    from .can_lend import ui_routes as lend_routes
    return [
        Route("/can", can_page),
        Route("/can/new", new_page),
        Route("/can/bittiming", bittiming_page),
        Route("/can/{bid}", bus_page),
        Route("/can/{bid}/edit", edit_page),
        Route("/api/can/table", can_table),
        Route("/api/can/buses/{bid}/header", header),
        Route("/api/can/buses/{bid}/clients", clients),
        Route("/api/can/buses/{bid}/log", log),
        Route("/api/can/buses/{bid}/export", export),
        *lend_routes(ctx),
    ]
