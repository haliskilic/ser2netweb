"""Health, Prometheus metrics and the serial port list."""
from __future__ import annotations

import asyncio
import platform
import sys
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from ... import __version__, i18n, licences, storage
from ...notify import no_data_for
from ...engine import netguard, portlist
from ...engine.modbus_stats import BUCKETS
from ...i18n import _
from .. import auth, proxy
from .common import Ctx, local_path, unchanged_or

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...config import MappingConfig
    from ...state import AppState

# the serial sides of a mapping form (GET /api/ports/select?prefix=)
_PORT_FIELDS = ("serial_", "serial_b_")


def routes(ctx: Ctx) -> list[BaseRoute]:
    state, render = ctx.state, ctx.render

    async def healthz(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    async def licenses_page(request: Request) -> Response:
        """The licence texts this copy carries (ser2netweb/licences.py), for any signed-in role."""
        texts = await asyncio.to_thread(licences.texts)
        return render(request, "licenses.html", texts=texts)

    async def metrics(request: Request) -> PlainTextResponse:
        return PlainTextResponse(await metrics_text(state), media_type=METRICS_TYPE)

    async def api_ports_json(request: Request) -> JSONResponse:
        return JSONResponse(await state.ports.current())

    async def api_ports_select(request: Request) -> Response:
        """An open mapping form's Device field again, with the serial ports there are now
        (its ↻ button): ?prefix=serial_|serial_b_&selected=<what the form has chosen>. For
        operators, as the form is."""
        if deny := ctx.require_role(request, "operator"):
            return deny
        prefix = request.query_params.get("prefix", "")
        if prefix not in _PORT_FIELDS:
            return PlainTextResponse(_("Unknown serial port field."), status_code=400)
        selected = request.query_params.get("selected", "")[:1024]
        ports = portlist.visible(await state.ports.current())
        return render(request, "_serial_port_select.html", fragment=True, prefix=prefix,
                      selected=selected, ports=ports, links=portlist.links(ports, (selected,)))

    async def api_ports_table(request: Request) -> Response:
        ports = await state.ports.current()
        show_all = request.query_params.get("all") == "1"
        shown = portlist.visible(ports, show_all)
        # refreshed every 5 s: 204 while the ports are what the browser shows already
        # (rendered off the event loop: see Ctx.arender)
        return unchanged_or(request, await ctx.arender(
            request, "_ports_table.html", ports=shown, show_all=show_all,
            hidden=len(ports) - len(portlist.visible(ports)),
            in_use=portlist.used(shown, state.supervisor.devices_in_use())))

    async def set_language(request: Request) -> RedirectResponse:
        """/lang/tr?next=/settings: remember the visitor's UI language (a cookie), then
        go back. Only a local path is followed (no open redirect), under the path prefix
        the request came under (`next` is the page's path without it)."""
        code = request.path_params["code"]
        resp = proxy.redirect(request, local_path(request.query_params.get("next")))
        if code in i18n.LANGUAGES:
            auth.set_cookie(resp, request, state.config, i18n.COOKIE, code, max_age=365 * 86400)
        return resp

    return [
        Route("/lang/{code}", set_language),
        Route("/healthz", healthz),
        Route("/licenses", licenses_page),
        Route("/metrics", metrics),
        Route("/api/ports.json", api_ports_json),
        Route("/api/ports/select", api_ports_select),
        Route("/api/ports/table", api_ports_table),
    ]


# the exposition format /metrics and /api/v1/metrics answer in
METRICS_TYPE = "text/plain; version=0.0.4"


async def metrics_text(state: AppState) -> str:
    """The Prometheus metrics (text exposition format: exposition()): served at /metrics to
    a web UI session and at /api/v1/metrics to an API token."""
    statuses = state.supervisor.all_status()
    lines = [
        "# ser2netweb metrics",
        "ser2net_up 1",
        *process_metrics(state),
        f"ser2net_mappings_total {len(state.config.mappings)}",
    ]
    # the process's open files and their limit (POSIX: what serial ports, sockets and
    # files share; not reported on Windows)
    fds, fd_limit = netguard.open_fds(), netguard.fd_limit()
    if fds is not None:
        lines.append(f"ser2net_open_fds {fds}")
    if fd_limit is not None:
        lines.append(f"ser2net_fd_limit {fd_limit}")
    # the data folder's disk (traces pause below storage.floor()) and what traces and
    # logs take there
    data_dir = getattr(state, "data_dir", None)
    if data_dir is not None:
        disk = await asyncio.to_thread(storage.usage, data_dir)
        if disk["free"] is not None:
            lines.append(f"ser2net_data_free_bytes {disk['free']}")
            lines.append(f"ser2net_data_size_bytes {disk['total']}")
        lines.append(f"ser2net_traces_bytes {disk['traces']}")
        lines.append(f"ser2net_logs_bytes {disk['logs']}")
    guard = getattr(state, "admin_guard", None)
    if guard is not None:
        lines.append(f"ser2net_admin_connections {len(guard.connections)}")
    # when the TLS certificates in use end (the admin UI's, each enabled TLS mapping's)
    watch = getattr(state, "certwatch", None)
    for c in (await watch.current() if watch is not None else ()):
        if c.info is not None:
            who = (f'use="mapping",mapping="{_metric_label(c.mapping)}",'
                   f'id="{_metric_label(c.key)}"' if c.mapping else 'use="admin"')
            lines.append(f"ser2net_tls_certificate_expiry_seconds{{{who}}} "
                         f"{int(c.info.not_after)}")
    budget = netguard.BUDGET
    lines.append(f"ser2net_tls_handshakes_in_progress {len(budget.handshakes)}")
    lines.append(f"ser2net_tls_handshakes_waiting {len(budget.waiting)}")  # for a slot
    # connections refused right after accept: near the open-file limit or (Windows) the
    # event loop's socket limit, too many TLS handshakes, the admin UI's own limits
    for why in netguard.REFUSAL_REASONS:
        lines.append(f'ser2net_connections_refused_total{{reason="{why}"}} '
                     f"{budget.refused.get(why, 0)}")
    for m in state.config.mappings:
        st = statuses.get(m.id) or {}
        lbl = f'mapping="{_metric_label(m.name)}",id="{_metric_label(m.id)}"'
        running = 1 if st.get("state") == "running" else 0
        lines += [
            *mapping_state_metrics(m, st, lbl),
            *device_traffic_metrics(m, st, lbl),
            f"ser2net_mapping_running{{{lbl}}} {running}",
            f"ser2net_mapping_clients{{{lbl}}} {st.get('client_count', 0)}",
            # bytes read from / written to the serial device, counted once at the device;
            # dropped: sent for the device but not written (see RunnerStatus)
            f"ser2net_mapping_bytes_in_total{{{lbl}}} {st.get('bytes_in', 0)}",
            f"ser2net_mapping_bytes_out_total{{{lbl}}} {st.get('bytes_out', 0)}",
            f"ser2net_mapping_bytes_dropped_total{{{lbl}}} {st.get('bytes_dropped', 0)}",
            f"ser2net_mapping_reconnects_total{{{lbl}}} {st.get('reconnects', 0)}",
            # of those: failed opens of the serial port, and losses of the open port
            f"ser2net_mapping_open_failures_total{{{lbl}}} {st.get('open_failures', 0)}",
            f"ser2net_mapping_device_lost_total{{{lbl}}} {st.get('device_lost', 0)}",
            f"ser2net_mapping_dropped_clients_total{{{lbl}}} {st.get('dropped_clients', 0)}",
        ]
        if m.kind == "net" and m.network.mode == "client":
            # the connection out to the remote server (ser2net_mapping_running is the
            # serial side's)
            up = 1 if st.get("link") == "up" else 0
            lines += [
                f"ser2net_mapping_link_up{{{lbl}}} {up}",
                f"ser2net_mapping_connect_failures_total{{{lbl}}} "
                f"{st.get('connect_failures', 0)}",
            ]
    # Modbus gateways in edge mode: each polled unit, up = it answers (left out until it
    # has been polled), and its failed point reads
    units = [(m, u) for m in state.config.mappings
             for u in (statuses.get(m.id) or {}).get("units") or []]
    for m, u in units:
        if u.get("state") in ("online", "offline") and u.get("polled", True):
            lines.append(f"ser2net_modbus_unit_up{{{_unit_label(m, u)}}} "
                         f"{1 if u['state'] == 'online' else 0}")
    for m, u in units:
        if u.get("polled", True):
            lines.append(f"ser2net_modbus_unit_poll_errors_total{{{_unit_label(m, u)}}} "
                         f"{u.get('errors', 0)}")
    # ... with a pause for units that don't answer (modbus_holdoff_s), masters' units too
    paused = [(m, u) for m, u in units if "held_requests" in u]
    for m, u in paused:
        lines.append(f"ser2net_modbus_unit_held_off{{{_unit_label(m, u)}}} "
                     f"{1 if u.get('held_until') else 0}")
    for m, u in paused:
        lines.append(f"ser2net_modbus_unit_held_requests_total{{{_unit_label(m, u)}}} "
                     f"{u['held_requests']}")
    for m in state.config.mappings:
        lines += _modbus_bus_metrics(m, (statuses.get(m.id) or {}).get("bus") or {})
    # mappings that publish to MQTT (while they run): connected to the broker, and the
    # messages not handed to it (see MqttPublisher.state)
    brokers = [(m, mq) for m in state.config.mappings
               if (mq := (statuses.get(m.id) or {}).get("mqtt"))]
    for m, mq in brokers:
        lines.append(f"ser2net_mqtt_connected{{{_label(m)}}} "
                     f"{1 if mq.get('state') == 'connected' else 0}")
    for m, mq in brokers:
        lines.append(f"ser2net_mqtt_messages_dropped_total{{{_label(m)}}} "
                     f"{mq.get('dropped', 0)}")
    lines += can_metrics(state)
    lines += await history_metrics(state)
    lines += archive_metrics(state)
    lines += syslog_metrics(state)
    return exposition(lines)


def _modbus_bus_metrics(m: MappingConfig, bus: dict) -> list[str]:
    """A running Modbus gateway's line (RunnerStatus.bus); {}: none."""
    if not bus:
        return []
    lines = [f"ser2net_modbus_bus_busy_seconds_total{{{_label(m)}}} {bus['busy_s']}"]
    if "from_memory" in bus:    # (with modbus_cache_ms)
        lines.append(f"ser2net_modbus_from_memory_total{{{_label(m)}}} {bus['from_memory']}")
    for u in bus["units"]:
        who = _unit_label(m, {"unit": "never-answered" if u["unit"] is None else u["unit"]})
        for result, n in (("ok", u["ok"]), ("exception", sum(u["exceptions"].values())),
                          ("no-reply", u["no_reply"]), ("damaged", u["damaged"])):
            lines.append(f'ser2net_modbus_requests_total{{{who},result="{result}"}} {n}')
        lines += [f'ser2net_modbus_exceptions_total{{{who},code="{code}"}} {n}'
                  for code, n in u["exceptions"].items()]
        lines.append(f"ser2net_modbus_late_replies_total{{{who}}} {u['late']}")
        if u["unit"] is None:
            continue
        times = u["times"]
        lines += [f'ser2net_modbus_response_seconds_bucket{{{who},le="{le:g}"}} {n}'
                  for le, n in zip(BUCKETS, times["buckets"], strict=True)]
        lines += [f'ser2net_modbus_response_seconds_bucket{{{who},le="+Inf"}} {times["count"]}',
                  f"ser2net_modbus_response_seconds_sum{{{who}}} {times['sum_s']}",
                  f"ser2net_modbus_response_seconds_count{{{who}}} {times['count']}"]
    return lines


async def history_metrics(state: AppState) -> list[str]:
    """The traffic history of every line (ser2netweb/history/): what it takes and may take,
    how far back it reaches, whether it records, and since the start what it wrote and
    what its gap records said was not recorded; its hash chain once it was checked."""
    history = getattr(state, "history", None)
    if history is None:
        return []
    try:
        items = await history.lines()
    except Exception as e:  # (the other metrics are served all the same)
        state.log(f"metrics: the traffic history's lines can't be read: {e!r}")
        return []
    lines: list[str] = []
    for i in items:
        lbl = (f'line="{_metric_label(i["key"])}",kind="{_metric_label(i["kind"])}",'
               f'name="{_metric_label(str(i["label"]))}"')
        oldest, newest = i.get("oldest"), i.get("newest")
        coverage = (newest - oldest) / 1e9 if oldest is not None and newest is not None else 0
        lines += [f"ser2net_history_bytes{{{lbl}}} {i['used']}",
                  f"ser2net_history_coverage_seconds{{{lbl}}} {coverage:.3f}",
                  f"ser2net_history_recording{{{lbl}}} {1 if i['recording'] else 0}",
                  f"ser2net_history_paused{{{lbl}}} {1 if i['paused'] else 0}"]
        if i.get("limit") is not None:
            lines.append(f"ser2net_history_limit_bytes{{{lbl}}} {i['limit']}")
        if i.get("chain") in ("verified", "broken", "empty"):
            lines.append(f"ser2net_history_chain_ok{{{lbl}}} {0 if i['chain'] == 'broken' else 1}")
        st = history.store(i["key"])
        totals = (st.usage().get("totals") or {}) if st is not None else {}
        if totals:
            lines.append(f"ser2net_history_written_bytes_total{{{lbl}}} {totals.get('written', 0)}")
            lines.append(f"ser2net_history_gaps_total{{{lbl}}} {totals.get('gaps', 0)}")
            for unit in ("bytes", "frames", "records"):
                lines.append(f'ser2net_history_dropped_total{{{lbl},unit="{unit}"}} '
                             f"{totals.get(unit, 0)}")
    return lines


def archive_metrics(state: AppState) -> list[str]:
    """The archive destinations of the traffic history (ser2netweb/history/archive/): whether
    the last round went, failures in a row, the last success, what went since the start,
    and per line what a destination has not got yet and whether it is about to be lost."""
    archive = getattr(state, "archive", None)
    if archive is None:
        return []
    lines: list[str] = []
    for dest in state.config.history.archive.destinations:
        st = archive.status(dest.id)
        lbl = (f'destination="{_metric_label(dest.id)}",name="{_metric_label(dest.name)}",'
               f'protocol="{_metric_label(dest.protocol)}"')
        lines += [f"ser2net_archive_up{{{lbl}}} {0 if st['state'] in ('failing', 'host-key', 'unavailable') else 1}",
                  f"ser2net_archive_failures{{{lbl}}} {int(st.get('failures') or 0)}",
                  f"ser2net_archive_files_total{{{lbl}}} {int(st.get('files') or 0)}",
                  f"ser2net_archive_uploaded_bytes_total{{{lbl}}} {int(st.get('bytes') or 0)}",
                  f"ser2net_archive_missed_records_total{{{lbl}}} {int(st.get('missed') or 0)}"]
        if st.get("last_ok"):
            lines.append(f"ser2net_archive_last_success_timestamp_seconds{{{lbl}}} "
                         f"{float(st['last_ok']):.3f}")
        behind = set(st.get("behind") or [])
        for key, unsent in sorted((st.get("unsent") or {}).items()):
            ll = f'{lbl},line="{_metric_label(key)}"'
            lines.append(f"ser2net_archive_unsent_bytes{{{ll}}} {int(unsent)}")
            lines.append(f"ser2net_archive_behind{{{ll}}} {1 if key in behind else 0}")
    return lines


def syslog_metrics(state: AppState) -> list[str]:
    """Centralized RFC 5424 Syslog forwarding (ser2netweb/syslog_out.py): only while enabled."""
    syslog = getattr(state, "syslog", None)
    cfg = getattr(getattr(state, "config", None), "syslog", None)
    if syslog is None or cfg is None or not cfg.enabled:
        return []
    st = syslog.status()
    lbl = f'transport="{_metric_label(str(st.get("transport") or cfg.transport))}"'
    return [
        f"ser2net_syslog_up{{{lbl}}} {1 if st.get('up') else 0}",
        f"ser2net_syslog_sent_total{{{lbl}}} {int(st.get('sent_total') or 0)}",
        f"ser2net_syslog_failed_total{{{lbl}}} {int(st.get('failed_total') or 0)}",
        f"ser2net_syslog_dropped_total{{{lbl}}} {int(st.get('dropped_total') or 0)}",
    ]


# The states of a CAN bus's engine (CanHub.state) and of its link (LinkInfo.state):
# ser2net_can_bus_state and ser2net_can_link_state have one series for each
CAN_BUS_STATES = ("running", "starting", "adapter-missing", "lent", "error", "stopped")
CAN_LINK_STATES = ("error-active", "error-warning", "error-passive", "bus-off", "stopped",
                   "unknown")


def can_metrics(state: AppState) -> list[str]:
    """The CAN buses' series (none while no CAN bus is set up). Their counters start at 0
    when a bus's engine starts (a restart is a counter reset)."""
    buses = getattr(getattr(state, "config", None), "can_buses", None)
    if not buses:
        return []
    lines = [f"ser2net_can_buses {len(buses)}"]
    for snap in state.can.snapshot():
        name, bid = _metric_label(str(snap.get("name", ""))), _metric_label(str(snap.get("id", "")))
        lbl = f'bus="{name}",id="{bid}"'
        now = snap.get("state", "stopped")
        lines += [f'ser2net_can_bus_state{{{lbl},state="{s}"}} {1 if s == now else 0}'
                  for s in CAN_BUS_STATES]
        link = snap.get("link") or {}
        lines += [f'ser2net_can_link_state{{{lbl},state="{s}"}} '
                  f'{1 if s == link.get("state", "unknown") else 0}' for s in CAN_LINK_STATES]
        totals, rates = snap.get("totals") or {}, snap.get("rates") or {}
        lines += [
            f"ser2net_can_frames_rx_total{{{lbl}}} {totals.get('rx', 0)}",
            f"ser2net_can_frames_tx_total{{{lbl}}} {totals.get('tx', 0)}",
            f"ser2net_can_error_frames_total{{{lbl}}} {totals.get('errors', 0)}",
            # lost below the engine: the kernel's socket buffer, the adapter's overruns
            f"ser2net_can_frames_dropped_total{{{lbl}}} {totals.get('dropped', 0)}",
            f"ser2net_can_bus_load_percent{{{lbl}}} {rates.get('load_percent', 0.0)}",
            f"ser2net_can_sessions{{{lbl}}} {len(snap.get('sessions') or [])}",
        ]
        # the error counters, when the adapter tells them
        if isinstance(link.get("tec"), int):
            lines.append(f"ser2net_can_tec{{{lbl}}} {link['tec']}")
        if isinstance(link.get("rec"), int):
            lines.append(f"ser2net_can_rec{{{lbl}}} {link['rec']}")
    return lines


# The # HELP and # TYPE of each series /metrics answers (text exposition format 0.0.4).
# The names stay as they are, ser2net_mappings_total too (a gauge despite its suffix).
METRIC_INFO = {
    "ser2net_up": ("gauge", "1 while ser2netweb answers"),
    "ser2net_build_info": ("gauge", "The version that runs (labels), always 1"),
    "ser2net_start_time_seconds": ("gauge", "When this ser2netweb process started (Unix time)"),
    "ser2net_event_loop_lag_seconds": ("gauge", "How late the event loop's last heartbeat "
                                                "was (a loop that is held up)"),
    "ser2net_event_loop_stalls_total": ("counter", "Heartbeats of the event loop 2 s or more "
                                                   "late"),
    "ser2net_clock_steps_total": ("counter", "Steps of the system clock of 1 s or more seen "
                                             "since the start"),
    "ser2net_mappings_total": ("gauge", "Mappings configured"),
    "ser2net_open_fds": ("gauge", "Files the process has open (POSIX)"),
    "ser2net_fd_limit": ("gauge", "The process's open-file limit (POSIX)"),
    "ser2net_data_free_bytes": ("gauge", "Free space on the data folder's disk"),
    "ser2net_data_size_bytes": ("gauge", "Size of the data folder's disk"),
    "ser2net_traces_bytes": ("gauge", "What the trace files take in the data folder"),
    "ser2net_logs_bytes": ("gauge", "What the logs take in the data folder"),
    "ser2net_admin_connections": ("gauge", "Connections to the admin UI"),
    "ser2net_tls_certificate_expiry_seconds": ("gauge", "When a TLS certificate in use ends "
                                                        "(Unix time): the admin UI's, an "
                                                        "enabled TLS mapping's"),
    "ser2net_tls_handshakes_in_progress": ("gauge", "TLS handshakes under way"),
    "ser2net_tls_handshakes_waiting": ("gauge", "Connections waiting for a TLS handshake slot"),
    "ser2net_connections_refused_total": ("counter", "Connections refused right after accept, "
                                                     "by reason"),
    "ser2net_mapping_enabled": ("gauge", "1 when the mapping is enabled, 0 when it was "
                                         "stopped (or is off)"),
    "ser2net_mapping_state": ("gauge", "1 for the mapping's state now (label state), 0 for "
                                       "the others"),
    "ser2net_mapping_running": ("gauge", "1 while the mapping runs"),
    "ser2net_mapping_last_rx_timestamp_seconds": ("gauge", "When the serial device last sent "
                                                           "something (Unix time; 0: not since "
                                                           "the start)"),
    "ser2net_mapping_no_data": ("gauge", "1 while the device is past the mapping's no-data "
                                         "alarm"),
    "ser2net_mapping_clients": ("gauge", "Clients connected to the mapping"),
    "ser2net_mapping_bytes_in_total": ("counter", "Bytes read from the serial device"),
    "ser2net_mapping_bytes_out_total": ("counter", "Bytes written to the serial device"),
    "ser2net_mapping_bytes_dropped_total": ("counter", "Bytes for the serial device that "
                                                       "were not written"),
    "ser2net_mapping_reconnects_total": ("counter", "Reconnects after the serial port failed "
                                                    "or went away"),
    "ser2net_mapping_open_failures_total": ("counter", "Failed opens of the serial port"),
    "ser2net_mapping_device_lost_total": ("counter", "Losses of the open serial port"),
    "ser2net_mapping_dropped_clients_total": ("counter", "Clients dropped for not reading "
                                                         "fast enough"),
    "ser2net_mapping_link_up": ("gauge", "1 while a connect-out mapping is connected"),
    "ser2net_mapping_connect_failures_total": ("counter", "Failed connect-out attempts"),
    "ser2net_modbus_unit_up": ("gauge", "1 while a polled Modbus unit answers"),
    "ser2net_modbus_unit_poll_errors_total": ("counter", "Failed point reads of a Modbus unit"),
    "ser2net_modbus_unit_held_off": ("gauge", "1 while masters' requests for a Modbus unit "
                                              "that doesn't answer are answered at once"),
    "ser2net_modbus_unit_held_requests_total": ("counter", "Requests answered 0x0B at once, "
                                                           "without the bus"),
    "ser2net_modbus_requests_total": ("counter", "Requests on a Modbus gateway's line by unit "
                                                 "and result (ok, exception, no-reply, damaged)"),
    "ser2net_modbus_exceptions_total": ("counter", "Exception replies of a Modbus unit by code"),
    "ser2net_modbus_late_replies_total": ("counter", "Replies of a Modbus unit after the "
                                                     "response timeout"),
    "ser2net_modbus_response_seconds": ("histogram", "Response times of a Modbus unit"),
    "ser2net_modbus_bus_busy_seconds_total": ("counter", "Time a Modbus gateway's line was in "
                                                         "use"),
    "ser2net_modbus_from_memory_total": ("counter", "Reads of Modbus masters answered from "
                                                    "memory, without the serial line"),
    "ser2net_mqtt_connected": ("gauge", "1 while the mapping is connected to its MQTT broker"),
    "ser2net_mqtt_messages_dropped_total": ("counter", "MQTT messages not handed to the "
                                                       "broker"),
    "ser2net_can_buses": ("gauge", "CAN buses configured (only while there are any)"),
    "ser2net_can_bus_state": ("gauge", "1 for the CAN bus engine's state now (label state), "
                                       "0 for the others"),
    "ser2net_can_link_state": ("gauge", "1 for the CAN link's state now (label state: "
                                        "error-active ... bus-off), 0 for the others"),
    "ser2net_can_frames_rx_total": ("counter", "Frames received on the CAN bus"),
    "ser2net_can_frames_tx_total": ("counter", "Frames sent through the bus's adapter (its "
                                               "echoes)"),
    "ser2net_can_error_frames_total": ("counter", "Error frames on the CAN bus"),
    "ser2net_can_frames_dropped_total": ("counter", "CAN frames lost below the engine "
                                                    "(socket buffer, adapter overrun)"),
    "ser2net_can_bus_load_percent": ("gauge", "The CAN bus's load over the last second (%)"),
    "ser2net_can_tec": ("gauge", "The adapter's transmit error counter"),
    "ser2net_can_rec": ("gauge", "The adapter's receive error counter"),
    "ser2net_can_sessions": ("gauge", "Clients of the CAN bus (pages, streams, services)"),
    "ser2net_history_bytes": ("gauge", "Bytes the line's traffic history takes on the disk"),
    "ser2net_history_limit_bytes": ("gauge", "Bytes the line's traffic history may take "
                                             "(left out while it is off)"),
    "ser2net_history_coverage_seconds": ("gauge", "Seconds from the oldest to the newest "
                                                  "record of the line's traffic history"),
    "ser2net_history_recording": ("gauge", "1 while the line's traffic history records"),
    "ser2net_history_paused": ("gauge", "1 while the line's traffic history can't be written "
                                        "(disk full, write error)"),
    "ser2net_history_chain_ok": ("gauge", "1 when the last check of the line's hash chain "
                                          "found it intact, 0 broken (left out until checked)"),
    "ser2net_history_written_bytes_total": ("counter", "Bytes written to the line's traffic "
                                                       "history since ser2netweb started"),
    "ser2net_history_gaps_total": ("counter", "Gap records of the line's traffic history "
                                              "since ser2netweb started"),
    "ser2net_history_dropped_total": ("counter", "Traffic the line's history could not "
                                                 "record since ser2netweb started (label unit: "
                                                 "bytes, frames, records)"),
    "ser2net_archive_up": ("gauge", "1 while the archive destination takes the traffic history "
                                    "(0: its last round failed, an SFTP host key waits, its "
                                    "package is missing)"),
    "ser2net_archive_failures": ("gauge", "Failed rounds of the archive destination in a row"),
    "ser2net_archive_files_total": ("counter", "Files sent to the archive destination since "
                                               "ser2netweb started"),
    "ser2net_archive_uploaded_bytes_total": ("counter", "Bytes sent to the archive destination "
                                                        "since ser2netweb started"),
    "ser2net_archive_missed_records_total": ("counter", "Records lines dropped before the "
                                                        "archive destination got them, since "
                                                        "ser2netweb started"),
    "ser2net_archive_last_success_timestamp_seconds": ("gauge", "When the archive destination's "
                                                                "last round went (unix time)"),
    "ser2net_archive_unsent_bytes": ("gauge", "Stored traffic history of the line the archive "
                                              "destination has not got yet (bytes)"),
    "ser2net_archive_behind": ("gauge", "1 while the line is about to drop traffic history the "
                                        "archive destination has not got yet"),
    "ser2net_syslog_up": ("gauge", "1 while RFC 5424 Syslog forwarding has no active delivery "
                                   "error (only while enabled)"),
    "ser2net_syslog_sent_total": ("counter", "RFC 5424 Syslog messages delivered since "
                                             "ser2netweb started"),
    "ser2net_syslog_failed_total": ("counter", "RFC 5424 Syslog delivery attempts that failed "
                                               "since ser2netweb started"),
    "ser2net_syslog_dropped_total": ("counter", "RFC 5424 Syslog messages dropped because the "
                                                "send queue was full since ser2netweb started"),
}

# The states a mapping's runner has (RunnerStatus.state): ser2net_mapping_state has one
# series for each
MAPPING_STATES = ("running", "reconnecting", "device-missing", "error", "stopped")


def process_metrics(state: AppState) -> list[str]:
    """The version that runs, when it started and how its event loop keeps up."""
    labels = (f'version="{_metric_label(__version__)}",'
              f'python="{_metric_label(platform.python_version())}",'
              f'platform="{_metric_label(sys.platform)}"')
    lines = [f"ser2net_build_info{{{labels}}} 1"]
    started = getattr(state, "started_at", None)
    if started is not None:
        lines.append(f"ser2net_start_time_seconds {started:.3f}")
    dog = getattr(state, "loop_watchdog", None)  # (ser2netweb/watchdog.py)
    if dog is not None:
        lines.append(f"ser2net_event_loop_lag_seconds {dog.lag:.3f}")
        lines.append(f"ser2net_event_loop_stalls_total {dog.slow_beats}")
    watch = getattr(state, "clockwatch", None)  # (ser2netweb/clockwatch.py)
    if watch is not None:
        lines.append(f"ser2net_clock_steps_total {watch.steps}")
    return lines


def mapping_state_metrics(mapping: MappingConfig, status: dict, lbl: str) -> list[str]:
    """Whether the mapping is enabled (a mapping stopped on purpose is not; one that
    failed is) and its state, one-hot."""
    now = status.get("state") or "stopped"
    states = MAPPING_STATES if now in MAPPING_STATES else (*MAPPING_STATES, now)
    return [f"ser2net_mapping_enabled{{{lbl}}} {1 if mapping.enabled else 0}"] + [
        f'ser2net_mapping_state{{{lbl},state="{_metric_label(s)}"}} {1 if s == now else 0}'
        for s in states]


def device_traffic_metrics(mapping: MappingConfig, status: dict, lbl: str) -> list[str]:
    """When the device last sent something, and, with its no-data alarm on, whether it is
    past it (notify.no_data_for)."""
    lines = [f"ser2net_mapping_last_rx_timestamp_seconds{{{lbl}}} "
             f"{float(status.get('last_rx') or 0):.3f}"]
    if mapping.options.no_data_alarm_s:
        lines.append(f"ser2net_mapping_no_data{{{lbl}}} {1 if no_data_for(mapping, status) else 0}")
    return lines


def _series(line: str) -> str:
    """The series name of a sample line (a histogram's, of its _bucket, _sum and _count)."""
    name = line.split("{", 1)[0].split(" ", 1)[0]
    family = name.rsplit("_", 1)[0]
    if name.endswith(("_bucket", "_sum", "_count")) and \
            METRIC_INFO.get(family, ("", ""))[0] == "histogram":
        return family
    return name


def exposition(lines: list[str]) -> str:
    """The metrics text from its sample lines: the samples of each series together (in
    the order the series first appear), behind its # HELP and # TYPE lines (METRIC_INFO;
    a series without an entry gets none), comment lines first."""
    comments = [ln for ln in lines if ln.startswith("#")]
    groups: dict[str, list[str]] = {}
    for ln in lines:
        if not ln.startswith("#"):
            groups.setdefault(_series(ln), []).append(ln)
    out = list(comments)
    for name, samples in groups.items():
        if name in METRIC_INFO:
            kind, text = METRIC_INFO[name]
            out += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
        out += samples
    return "\n".join(out) + "\n"


def _label(mapping: MappingConfig) -> str:
    return f'mapping="{_metric_label(mapping.name)}",id="{_metric_label(mapping.id)}"'


def _unit_label(mapping: MappingConfig, unit: dict) -> str:
    return (f'mapping="{_metric_label(mapping.name)}",id="{_metric_label(mapping.id)}",'
            f'unit="{unit.get("unit")}"')


def _metric_label(name: str) -> str:
    """Escape a mapping name (or id) for a Prometheus label value."""
    return name.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")

