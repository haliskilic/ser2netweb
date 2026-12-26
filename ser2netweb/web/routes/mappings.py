"""The dashboard and the mapping endpoints behind it: the live table, the add/edit
form, save/delete/start/stop/restart/duplicate, and the per-mapping log and console
panels."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
import urllib.parse
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, BinaryIO

from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route

from .. import tlsupload
from ..starlette_compat import Route as LimitedRoute

from ... import capture, clock, live
from ...bootenv import section as bootenv_section
from ...config import (ConfigError, ConfigWriteError, MappingConfig, ModbusPoll, console_charset,
                       console_encoding, content_rule_warnings, mapping_revision)
from ...engine import netinfo, portlist
from ...engine.modbus_stats import worst_first
from ...i18n import _, ngettext
from ...notify import no_data_for
from ...history.capture import Session, line_of
from ...history.manager import bus_key, mapping_key
from ...sequences import library as console_library
from . import bootenv as bootenv_routes
from . import history, ops, updates
from .assistants import bar_wanted
from .common import (
    TRIGGER, Ctx, LiveTable, acting_user, action_done, bytesize, client_ip,
    console_interactive, desk_marks, has_role, lines_now, notice, person_acts, read_form, reason,
    sees_to_device,
    start_failed,
)
from .forms import _form_error, _parse_modbus_points, form_context

if TYPE_CHECKING:
    from starlette.requests import Request

    from .ops import ActionResult


def _port_taken(error: str) -> bool:
    """Does a mapping's start error say that its port is in use (EADDRINUSE: errno 98 on
    Linux, 48 on macOS, 10048 on Windows)?"""
    text = error.lower()
    return "address already in use" in text or any(f"[errno {n}]" in text
                                                   for n in (98, 48, 10048))


def _start_failure(error: str, retrying: bool) -> tuple[str, str]:
    """Why a mapping that was just saved or started did not start, for its notice:
    reason() (what it means in the page's language, the error for the tooltip), plus what
    to do when another program holds its port, and, while the supervisor tries the start
    again (a listener that could not bind), that it starts once it can listen there."""
    why, raw = reason(error)
    if _port_taken(error):
        why += " " + _("Another program — another ser2netweb instance? — listens on that port: "
                       "give the mapping a port of its own.")
    if retrying:
        why += " " + _("It is started as soon as it can listen there (its row shows when it "
                       "is tried again).")
    return why, raw


# what _mappings_body.html shows of a mapping's status (st.*), apart from the counters and
# the clients (tests/web/test_live_table.py checks the template uses no other field)
_SHOWN = ("state", "device", "last_error", "client_count", "dropped_clients", "bytes_dropped",
          # a connect-out link's state, a serial port's hint and warnings, the bind retry
          "link", "link_error", "hint", "warnings", "retrying", "next_retry_s",
          "trace_error",  # a trace that is not written now
          "waiting", "link_target",  # open on connect; the connect-out target in use
          # a Modbus gateway's polled units, its MQTT link (only what the row shows of them:
          # _shown_status)
          "units", "mqtt",
          "echo",  # the serial adapter echoes what is sent
          "safe")  # a gateway's points written to their safe value


def _shown_status(st: dict, key: str) -> object:
    """What the row shows of a status field: of a gateway's units, which ones stopped
    answering (their read counts change at every poll); of the MQTT link, its state, broker
    and error (not its count of dropped messages)."""
    value = st.get(key)
    if key == "units":
        return tuple((u.get("unit"), u.get("state") == "offline") for u in value or ()
                     if u.get("state") == "offline" or u.get("held_until"))
    if key == "mqtt":
        return tuple((value or {}).get(k) for k in ("state", "broker", "error"))
    if key == "safe":
        return tuple(p.get("name") for p in (value or {}).get("points") or () if p.get("written"))
    return value


def _steady(st: dict | None) -> tuple[tuple[object, ...], list[tuple[object, ...]]] | None:
    """What the table shows of a mapping's status, minus what changes all the time: the
    In / Out counters (patched on their own) and the clients' connection times (the
    browser counts them on from connected_at). Not what it doesn't show (the reconnect
    count of a mapping whose device is missing goes up every few seconds)."""
    if not st:
        return None
    return (tuple(_shown_status(st, k) for k in _SHOWN),
            [(c.get("peer"), c.get("priority"), c.get("connected_at")) for c in st.get("clients") or ()])


def _row_shape(m: MappingConfig, st: dict | None) -> tuple[str, object, int]:
    """What a mapping's row shows, for LiveTable: its settings, its status (_steady) and how
    long its device has been silent past its no-data alarm (notify.no_data_for: 0 while not;
    the seconds change at every look while it is)."""
    return repr(m), _steady(st), no_data_for(m, st)


def _can_summary(state: Any) -> dict[str, int]:
    """The dashboard's summary strip: how many CAN buses there are, how many run, and how
    many of their alert rules are raised now (CanManager.counts); none (no CAN count) when
    that fails, which must not take the mappings table with it."""
    global _can_summary_error
    try:
        return state.can.counts() if state.config.can_buses else {}
    except Exception as e:  # (a status, never the table's error)
        if str(e) != _can_summary_error:   # (once, not at every 2-second refresh)
            _can_summary_error = str(e)
            state.log(f"dashboard: no CAN summary: {e}")
        return {}


_can_summary_error = ""


def _in_out(st: dict | None) -> str:
    """The text of a row's In / Out cell, as _mappings_body.html renders it."""
    return f"{bytesize(st.get('bytes_in', 0) if st else 0)} / {bytesize(st.get('bytes_out', 0) if st else 0)}"


# what a download reads at a time (as Starlette's FileResponse)
DOWNLOAD_CHUNK = 64 * 1024


def snapshot_response(fh: BinaryIO, filename: str, media_type: str, head: bool = False,
                      chunk_size: int = DOWNLOAD_CHUNK) -> StreamingResponse:
    """A download of the open binary file `fh` as it is now: exactly the size it has
    (taken on the open handle, so a rotation can't put another file in its place
    meanwhile) with that Content-Length, read off the event loop. What the trace writer
    adds meanwhile is not sent: a FileResponse would send it past the Content-Length it
    declared, and the server would break the download off. A file cut meanwhile (by
    another program) ends the download early. Closes `fh`; `head`: headers only."""
    size = os.fstat(fh.fileno()).st_size

    async def body() -> AsyncIterator[bytes]:
        try:
            left = 0 if head else size
            while left > 0:
                data = await asyncio.to_thread(fh.read, min(chunk_size, left))
                if not data:
                    break
                left -= len(data)
                yield data
        finally:
            fh.close()

    quoted = urllib.parse.quote(filename)  # a trace name may be in any script
    disposition = (f'attachment; filename="{filename}"' if quoted == filename
                   else f"attachment; filename*=utf-8''{quoted}")
    return StreamingResponse(body(), media_type=media_type, headers={
        "Content-Length": str(size), "Content-Disposition": disposition})


def in_history(request: Request) -> bool:
    """A mapping's log or trace files asked for by a tab of its History panel (?in=history,
    _history_panel.html): shown without a heading of their own, and they refresh into
    that tab instead of #form-panel."""
    return request.query_params.get("in") == "history"


def _bulk_refused(refused: list[ActionResult], total: int) -> str:
    """Why some mappings of a bulk start / restart were not changed (the others were)."""
    reasons = list(dict.fromkeys(str(r.error) for r in refused))  # once each, in order
    return ngettext("{0} of {1} selected mapping not changed: {2}",
                    "{0} of {1} selected mappings not changed: {2}", total).format(
        len(refused), total, " ".join(reasons[:3]) + (" …" if len(reasons) > 3 else ""))


def routes(ctx: Ctx) -> list[BaseRoute]:
    state, render = ctx.state, ctx.render
    current_user, require_role, can_edit = ctx.current_user, ctx.require_role, ctx.can_edit

    def bootloader_form(request: Request, mid: str) -> dict | None:
        """The form's Bootloader part (3.8.0): an admin's only (routes/bootenv.form_view)."""
        return bootenv_routes.form_view(state, mid) if has_role(current_user(request),
                                                                "admin") else None

    async def dashboard(request: Request) -> Response:
        me = current_user(request)
        is_admin = me is not None and me.role == "admin"
        if is_admin and state.config.updates.active:
            await state.updates.refresh()  # (what this installation installs by itself)
        return render(
            request, "dashboard.html",
            mappings=state.config.mappings,
            statuses=state.supervisor.all_status(),
            admin=state.config.admin_ui,
            cluster_on=state.config.cluster.active,
            me=me, can_edit=can_edit(request),
            # a newer release and how the last installation ended, for admins
            # (routes/updates.py)
            update=updates.banner(state) if is_admin else None,
            update_result=updates.result_banner(state) if is_admin else None,
            # once after the upgrade: every line records its traffic (routes/history.py)
            history_notice=await history.upgrade_notice(state) if is_admin else None,
        )

    async def mapping_duplicate(request: Request) -> Response:
        if deny := require_role(request, "operator"):
            return deny
        mid = request.path_params["mid"]
        dup = None
        too_large = ""
        try:
            async with state.edit_config():
                m = state.config.get_mapping(mid)
                if m:  # disabled, on a free port, with an MQTT identity of its own
                    dup = ops.copy_of(state.config, m, state.disk_config())
                    state.config.mappings.append(dup)
                    # with the console commands of m (written at once: the library is no
                    # live setting; they go with the copy if it is not kept), unless the
                    # library would be too large with them
                    lib = state.config.console_library
                    too_large = console_library.copy_problem(lib, m.id)
                    if not too_large:
                        console_library.copy_list(lib, m.id, dup.id)
                    # its bootloader settings and default environment's profile (written
                    # at once too; not its values and identity, the other board's)
                    bootenv_section.copy_entry(state.config.bootenv, m.id, dup.id)
        except ConfigError as e:  # not saved, so not copied (config.json unwritable too)
            return PlainTextResponse(_("Duplicate failed: {0}").format(e), status_code=400)
        if dup is None:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        ctx.audit(request, "mapping_duplicate", f"{dup.name} (live)"
                  + (" without its console commands (library size)" if too_large else ""))
        await ops.record_change(state, dup.id, "added", acting_user(request))
        text = _("Copied as “{0}” (disabled: it uses the same serial port).").format(dup.name)
        if too_large:
            return Response("", headers={**TRIGGER, **notice(
                text + " " + _("Its console commands were not copied: {0}").format(too_large),
                "warn")})
        return Response("", headers={**TRIGGER, **notice(text)})

    table = LiveTable(ctx, "_mappings_body.html")

    async def api_status(request: Request) -> Response:
        # polled every 2 s: 204 while unchanged, only the In / Out counters when only they
        # changed, else the table rendered off the event loop (see LiveTable). On a
        # snapshot: an edit replaces a mapping object, a delete removes it from the list.
        mappings, statuses = list(state.config.mappings), state.supervisor.all_status()
        saved = list(state.saved.mappings)
        edit = can_edit(request)
        # the live changes (ser2netweb/live.py): a badge, a deleted one's row, the banner;
        # the CAN buses' count only (few: here)
        bus_changes, buses_removed = ops.can_bus_changes(state)
        live_view: dict = {"bus_count": len(bus_changes) + len(buses_removed)}
        # the bootloaders (3.8.0: operators and admins; viewers have no bootloader access):
        # every mapping's type and status at once, as GET /api/bootenv/rows gives them
        # (BootEnv.rows: kept in memory, a snapshot read again only when a newer one came),
        # once per refresh; a row of type none shows nothing of it
        boot = {mid: r for mid, r in (await state.bootenv.rows()).items()
                if r["type"] != "none"} if edit else {}
        # (3.10.0) the summary strip's CAN count: buses, running ones, raised alert rules
        can_view = _can_summary(state)
        # (3.14.0) the lines assistants have, ask about or are kept off (few, mostly none)
        ai = desk_marks(state, "m")

        def snapshot() -> tuple[object, dict[str, str]]:
            live_view["changes"], live_view["removed"] = ops.mapping_changes(mappings, saved)
            return ((edit, [_row_shape(m, statuses.get(m.id)) for m in mappings],
                     sorted(live_view["changes"].items()), live_view["removed"],
                     live_view["bus_count"],
                     sorted((k, v["type"], v["status"], v["dirty"]) for k, v in boot.items()),
                     sorted(can_view.items()), sorted((k, *v.values()) for k, v in ai.items())),
                    {f"m-{m.id}-bytes": _in_out(statuses.get(m.id)) for m in mappings})
        # the server's clock: the browser counts the clients' connection times on from it
        return await table.answer(request, snapshot, headers={"X-Server-Time": f"{time.time():.3f}"},
                                  mappings=mappings, statuses=statuses, can_edit=edit,
                                  live=live_view, boot=boot, can=can_view, ai=ai)

    async def mapping_bulk(request: Request) -> Response:
        """Start / stop / restart several mappings at once (the dashboard's selection)."""
        if deny := require_role(request, "operator"):
            return deny
        form = await read_form(request)
        action = form.get("action", "")
        if action not in ("start", "stop", "restart"):
            return PlainTextResponse(_("Unknown action"), status_code=400)
        ids = [i for i in form.getlist("ids") if i]
        if not ids or len(ids) > 500:
            return PlainTextResponse(_("Select one or more mappings."), status_code=400)
        results = await ops.apply_actions(state, ids, action,  # one save for all
                                          acting_user(request))
        done, refused, failed = [], [], []
        for mid, res in zip(dict.fromkeys(ids), results, strict=True):
            if res.error is not None:  # (this one can't be started; the others go on)
                refused.append(res)
                state.log(f"bulk {action}: {res.error}")
            elif res.found:
                done.append(res.name)
                ctx.audit(request, f"mapping_{action}", f"{res.name} (live)")
                if action != "stop" and start_failed(state, mid):
                    failed.append(res.name)
        state.log(f"bulk {action}: {len(done)} mapping(s)"
                  + (f", {len(refused)} refused" if refused else ""))
        total = len(results)
        if refused:  # not changed, with the reasons; the others are done
            return PlainTextResponse(_bulk_refused(refused, total), status_code=400,
                                     headers=TRIGGER)
        n = len(done) - len(failed)
        text = (ngettext("Started {0} of {1} selected mapping.", "Started {0} of {1} selected mappings.",
                         total) if action == "start" else
                ngettext("Stopped {0} of {1} selected mapping.", "Stopped {0} of {1} selected mappings.",
                         total) if action == "stop" else
                ngettext("Restarted {0} of {1} selected mapping.",
                         "Restarted {0} of {1} selected mappings.", total)).format(n, total)
        if failed:
            more = len(failed) - 5
            text += " " + _("Could not start: {0}.").format(
                ", ".join(failed[:5]) + (" " + _("(+{0} more)").format(more) if more > 0 else ""))
        return Response("", headers={**TRIGGER, **notice(text, "warn" if failed else "ok")})

    # ---------------- mapping form ----------------
    # The form is for editing (operator+), so viewers get 403 — the UI never offers it to
    # them. It shows every setting but the MQTT password, which it only says is stored.
    async def mapping_form_new(request: Request) -> Response:
        if deny := require_role(request, "operator"):
            return deny
        return await ctx.arender(request, "_mapping_form.html", **form_context(
            MappingConfig(name=""), await state.ports.current(), netinfo.list_ip_candidates(),
            is_new=True, live_settings=True), bootloader=bootloader_form(request, ""))

    async def mapping_form_edit(request: Request) -> Response:
        if deny := require_role(request, "operator"):
            return deny
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        ports = await state.ports.current()
        return await ctx.arender(request, "_mapping_form.html", **form_context(
            m, ports, netinfo.list_ip_candidates(), is_new=False,
            rev=mapping_revision(state.config.secret_key, m),
            links=portlist.links(portlist.visible(ports), (m.serial.port, m.serial_b.port)),
            mqtt_stored=m.mqtt.password, live_settings=True,
            live=ops.mapping_live_box(state, m.id)), bootloader=bootloader_form(request, m.id))

    async def mapping_tls_upload(request: Request) -> Response:
        """TLS files uploaded in the mapping form (admins; tlsupload.py): a certificate
        with its key, and / or a CA file for the field it stands next to. Checked and kept
        in the data folder's tls/; the answer names their paths (HX-Trigger: tlsUploaded),
        which the page puts into the form's path fields - saved with the form, like paths
        that were typed. `mid`: the mapping being edited, for its stored key password when
        none is typed."""
        if deny := require_role(request, "admin"):
            return deny
        form = await request.form(max_files=4)  # certificate, key, CA, client CA
        m = state.config.get_mapping(str(form.get("mid") or ""))
        password = str(form.get("network_tls_key_password") or "") or (
            m.network.tls_key_password if m is not None else "")
        admin = state.config.admin_ui
        try:
            paths = await asyncio.to_thread(
                tlsupload.store, state.data_dir,
                cert=await tlsupload.read_file(form, "cert"),
                key=await tlsupload.read_file(form, "key"), password=password,
                cas={"ca": await tlsupload.read_file(form, "ca"),
                     "client_ca": await tlsupload.read_file(form, "client_ca")},
                others=((admin.tls_cert, admin.tls_key),), reuse_message=_(
                    "This certificate and key are the admin UI's own. Give the mapping a "
                    "certificate and key of its own."))
        except tlsupload.UploadError as e:
            return PlainTextResponse(str(e), status_code=400)
        except OSError as e:
            return PlainTextResponse(_("The uploaded files could not be stored: {0}").format(
                e.strerror or e), status_code=500)
        names = ", ".join(os.path.basename(p) for p in paths.values())
        state.log(f"TLS files uploaded for mapping {m.name if m else '(new)'!r}: {names}")
        ctx.audit(request, "tls_upload", f"{m.name if m else '(new)'}: {names}")
        fields = {"network_tls_" + what: path for what, path in paths.items()}
        return Response(status_code=204, headers={
            "HX-Trigger": json.dumps({"tlsUploaded": fields}),  # (ASCII: \u escapes)
            **notice(_("Uploaded and checked. The paths are in the form: apply it to use "
                       "them."))})

    async def mapping_modbus_read(request: Request) -> Response:
        """The mapping form's test read: the points in the posted points JSON, as typed (not
        saved), read once now through the mapping's running gateway (its turn on the bus
        with the poll and the masters); nothing is published. A fragment for the form."""
        if deny := require_role(request, "operator"):
            return deny
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        form = await read_form(request)
        try:
            poll = ModbusPoll.from_dict(
                {"points": _parse_modbus_points(form.get("modbus_points", ""), strict=True)})
            poll.validate()
            poll.validate_input()
        except (ValueError, ConfigError) as e:
            return render(request, "_modbus_read.html", rows=[], error=str(e))
        runner = state.supervisor.get_runner(m.id)
        read_now = getattr(runner, "read_now", None)  # (a Modbus gateway's runner)
        if runner is None or read_now is None or runner.status.state in ("stopped", "error"):
            return render(request, "_modbus_read.html", rows=[], error=_(
                "Start this Modbus gateway to read the points: it reads them over its serial "
                "port."))
        if not poll.points:
            return render(request, "_modbus_read.html", rows=[], error=_("There are no points "
                                                                          "to read."))
        # (a session of the traffic history: who put these requests on the bus)
        session = Session(line_of(state, mapping_key(m.id)), "web", client_ip(request),
                          acting_user(request), getattr(current_user(request), "role", ""),
                          may_write=False, action="modbus-read", points=len(poll.points))
        try:
            await person_acts(state, acting_user(request), [mapping_key(m.id)],
                              "read points of the Modbus gateway", client_ip(request))
            rows = await read_now(poll.points, session=session)
        finally:
            session.close("done")
        return render(request, "_modbus_read.html", error=None, more=len(poll.points) > len(rows),
                      rows=[{"name": p.name, "unit": p.unit, "value": v, "error": e}
                            for p, v, e in rows])

    async def _modbus_stats(request: Request, reset: bool) -> Response:
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:   # (as the log: 286 stops the refresh)
            return render(request, "_modbus_stats.html", status_code=286, gone=True)
        runner = state.supervisor.get_runner(m.id)
        if reset and (reset_stats := getattr(runner, "reset_stats", None)) is not None:
            reset_stats()
            ctx.audit(request, "modbus_stats_reset", m.name)
        bus = runner.status.bus() if runner is not None and runner.status.bus else {}
        digest = hashlib.sha256(json.dumps(
            [getattr(request.state, "lang", ""), bus]).encode()).hexdigest()[:16]
        if not reset and request.headers.get("x-content-hash") == digest:
            return Response(status_code=204)
        return render(request, "_modbus_stats.html", mid=m.id, bus=bus, content_hash=digest,
                      rows=worst_first(bus["units"]) if bus else [],
                      since=clock.stamp(bus["since"]) if bus else "",
                      can_reset=can_edit(request))

    async def mapping_modbus_stats(request: Request) -> Response:
        """The Modbus tab of a gateway's History panel: its requests per unit."""
        return await _modbus_stats(request, False)

    async def mapping_modbus_stats_reset(request: Request) -> Response:
        """Its "Start counting afresh"."""
        if deny := require_role(request, "operator"):
            return deny
        return await _modbus_stats(request, True)

    async def mapping_log(request: Request) -> Response:
        """A mapping's log, newest first: the Log tab of its History panel (?in=history:
        it refreshes into that tab, _history_panel.html), else a panel of its own in
        #form-panel (as before 3.8.0)."""
        mid = request.path_params["mid"]
        in_tab = in_history(request)
        m = state.config.get_mapping(mid)
        if not m:
            # deleted meanwhile: 286 makes htmx stop the panel's 5-second refresh, and the
            # panel says why (a 404 would be polled - and reported - every 5 seconds)
            return render(request, "_mapping_log.html", status_code=286, gone=True,
                          in_tab=in_tab)
        lines = await asyncio.to_thread(state.read_mapping_log, mid)  # (the last 1000)
        # refreshed every 5 s: 204 while the browser shows these lines already (the hash
        # goes into the panel, which each refresh replaces)
        digest = hashlib.sha256(json.dumps([getattr(request.state, "lang", ""), m.name, lines,
                                            in_tab]).encode()).hexdigest()[:16]
        if request.headers.get("x-content-hash") == digest:
            return Response(status_code=204)
        return await ctx.arender(request, "_mapping_log.html", mid=mid, mapping_name=m.name,
                                 lines=lines, content_hash=digest, in_tab=in_tab)

    def _trace_files(mid: str) -> list[dict]:
        return [{**f, "size_text": bytesize(f["size"]), "time": clock.stamp(f["mtime"])}
                for f in state.trace_list(mid)]

    async def _traces_panel(request: Request, m: MappingConfig, ok: str = "",
                            error: str = "") -> Response:
        files = await asyncio.to_thread(_trace_files, m.id)
        o = m.options
        st = state.supervisor.status(m.id) or {}
        until = state.captures.until(m)
        return render(request, "_mapping_traces.html", status_code=400 if error else 200,
                      mid=m.id, mapping_name=m.name, files=files, in_tab=in_history(request),
                      tracing=bool(o.trace_file), current=f"{m.id}-{o.trace_file}",
                      max_mb="%g" % o.trace_max_mb, keep=o.trace_keep, hexdump=o.trace_hexdump,
                      trace_error=st.get("trace_error", ""), ok=ok, error=error,
                      trace_days=state.config.trace_max_age_days,
                      # a timed capture: offered while the trace is off, shown while one runs
                      permanent=bool(o.trace_both), capture_choices=capture.CHOICES_MIN,
                      capture_until=clock.stamp(until) if until and not o.trace_both else "",
                      running=st.get("state") in ("running", "reconnecting", "device-missing"))

    # Traces record both directions, what clients type to the device included (see
    # common.sees_to_device): listing, downloading and deleting them needs operator+.
    async def mapping_traces(request: Request) -> Response:
        if deny := require_role(request, "operator"):
            return deny
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        return await _traces_panel(request, m)

    async def mapping_traces_delete(request: Request) -> Response:
        """Delete one of a mapping's trace files (a name of its own list) or, without a
        name, all of them; audited. Answers the trace panel with what was done (400 when
        something was not deleted: htmx shows it too)."""
        if deny := require_role(request, "operator"):
            return deny
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        name = request.path_params.get("name")
        deleted, failed = await state.delete_trace_files(m.id, None if name is None else [name])
        if deleted:
            detail = f"{m.name}/{deleted[0]}" if name is not None else \
                f"{m.name}: {len(deleted)} file(s): {', '.join(deleted)}"
            state.log(f"trace file(s) deleted: {detail}")
            ctx.audit(request, "trace_delete", detail)
        ok = ngettext("Deleted {0} trace file.", "Deleted {0} trace files.",
                      len(deleted)).format(len(deleted)) if deleted else ""
        if ok and m.options.trace_file and f"{m.id}-{m.options.trace_file}" in deleted:
            ok += " " + _("Tracing is still on: new traffic begins a new file.")
        error = "; ".join(_("Could not delete {0}: {1}").format(n, why) for n, why in failed)
        if not deleted and not failed:
            ok = _("No trace files to delete.")
        return await _traces_panel(request, m, ok=ok, error=error)

    async def mapping_capture_start(request: Request) -> Response:
        """Trace the mapping for 15 minutes, 1 hour or 24 hours from now (capture.py);
        audited. Answers the trace panel."""
        if deny := require_role(request, "operator"):
            return deny
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        form = await read_form(request)
        try:
            minutes = int(form.get("minutes", ""))
        except ValueError:
            minutes = 0
        if minutes not in capture.CHOICES_MIN:
            return await _traces_panel(request, m, error=_(
                "Choose how long to record: 15 minutes, 1 hour or 24 hours."))
        try:
            until = await state.captures.begin(m.id, minutes * 60, acting_user(request))
        except capture.CaptureRefused:  # (traced already; deleted meanwhile)
            return await _traces_panel(request, m, error=_(
                "This mapping is traced already (its trace file name is set): there is "
                "nothing to time."))
        except ConfigError as e:
            return await _traces_panel(request, m, error=str(e))
        detail = f"{m.name}: {capture.describe(until, minutes * 60)}"
        state.log(f"timed capture started: {detail}")
        ctx.audit(request, "trace_capture_start", detail)
        return await _traces_panel(request, m, ok=_(
            "Recording until {0}; it then stops by itself.").format(clock.stamp(until)))

    async def mapping_capture_stop(request: Request) -> Response:
        """End the mapping's timed capture now; audited. Answers the trace panel."""
        if deny := require_role(request, "operator"):
            return deny
        m = state.config.get_mapping(request.path_params["mid"])
        if not m:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        error = ""
        try:
            ended = await state.captures.end(m.id, user=acting_user(request))
        except ConfigError as e:  # ended, but config.json could not keep it
            ended, error = True, str(e)
        if ended:
            state.log(f"timed capture stopped: {m.name}")
            ctx.audit(request, "trace_capture_stop", m.name)
        return await _traces_panel(request, m, error=error,
                                   ok=_("Recording stopped.") if ended and not error else "")

    async def mapping_trace_file(request: Request) -> Response:
        """Download one of a mapping's trace files — only a name from its own list."""
        if deny := require_role(request, "operator"):
            return deny
        mid, name = request.path_params["mid"], request.path_params["name"]
        m = state.config.get_mapping(mid)
        f = next((f for f in await asyncio.to_thread(_trace_files, mid) if f["name"] == name), None)
        if not m or f is None:
            return PlainTextResponse(_("Trace file not found"), status_code=404)
        try:  # the file it is now, as it is now: the trace may go on writing it
            fh = await asyncio.to_thread(open, f["path"], "rb")
        except OSError:  # rotated or deleted meanwhile
            return PlainTextResponse(_("Trace file not found"), status_code=404)
        ctx.audit(request, "trace_download", f"{m.name}/{name}")
        return snapshot_response(fh, name, "text/plain; charset=utf-8",
                                 head=request.method == "HEAD")

    async def console_view(request: Request) -> Response:
        mid = request.path_params["mid"]
        m = state.config.get_mapping(mid)
        if not m:
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        me = current_user(request)  # what the console WebSockets will allow this user
        interactive = console_interactive(me, m)
        return render(request, "_console.html", mid=mid, mapping_name=m.name,
                      assistants=bar_wanted(state, mapping_key(mid)),
                      lines=lines_now(state.supervisor.get_runner(mid)),
                      actions=m.options.line_actions,
                      may_mark=(has_role(me, "operator")
                                and state.history.limit(f"m-{mid}") is not None),
                      interactive=interactive, to_device=sees_to_device(me, m),
                      # the commands panel (routes/console_seq.py): whoever types here
                      commands=interactive, cmd_admin=has_role(me, "admin"),
                      # the bootloader pane (3.8.0: a mapping that has one, operators and
                      # admins; on a console that can't type, its stored data only); the
                      # row's Bootloader button opens it at once (?bootloader=1)
                      bootloader=(has_role(me, "operator")
                                  and state.bootenv.board_kind(m.id) != "none"),
                      bootloader_open=request.query_params.get("bootloader") == "1",
                      cmd_account=me is not None and me.source != "anonymous",
                      bridge=m.kind == "serialbridge",
                      # a Modbus gateway's text view is binary noise: its frames in hex
                      hex_first=m.kind == "net" and m.network.protocol == "modbus",
                      encoding=console_encoding(m.options),
                      charset=console_charset(console_encoding(m.options)))

    async def mapping_save(request: Request) -> Response:
        """The mapping form: Apply (live), or "Apply and save as default" (save_default=1:
        live.save_default of it after; when that is refused the change stays live, and
        the notice says so)."""
        if deny := require_role(request, "operator"):
            return deny
        form = await read_form(request)
        ok, msg, saved = await ops.save_mapping_from_form(state, form, acting_user(request))
        if not ok or saved is None:
            return await _form_error(ctx.arender, request, state, form, msg)
        state.log(f"mapping saved: {msg}")
        ctx.audit(request, "mapping_save", f"{msg} (live)")
        not_default = ""
        if form.get("save_default") == "1":
            not_default = await save_as_default(request, [saved.id])
        # the focus then: the mapping's Edit button (a new one's, once the table shows it)
        focus = f"m-{saved.id}-edit"
        stored = state.config.get_mapping(saved.id)
        # what the save itself changed (the poll points of a mapping that is no gateway any
        # more ...: forms._reset_unfitting), then warnings about the settings
        replaced = [n for n in stored.input_notes if n.kind == "replaced"] \
            if stored is not None else []
        if replaced:
            state.log(f"mapping '{msg}': " + "; ".join(n.text() for n in replaced))
        warnings = " ".join(filter(None, [
            not_default, *(n.warning for n in replaced),
            *(ops.pool_warnings(state, stored) if stored is not None else []),
            *(content_rule_warnings(stored.options.content_rules) if stored is not None
              else [])]))
        as_default = form.get("save_default") == "1" and not not_default
        done = (_("“{0}” applied and saved as default.") if as_default
                else _("“{0}” applied.")).format(msg)
        if saved.start_error:  # saved, but it didn't start: say why, and what to do
            why, raw = _start_failure(saved.start_error, saved.retrying)
            failed = (_("“{0}” applied and saved as default, but it could not start: {1}")
                      if as_default else _("“{0}” applied, but it could not start: {1}"))
            note = notice(" ".join(filter(None, [failed.format(msg, why), warnings])),
                          "warn", focus, raw)
        elif warnings:
            note = notice(done + " " + warnings, "warn", focus=focus)
        else:
            note = notice(done, focus=focus)
        # (the mapping's id: the form's Bootloader part is saved after it, a new one's too)
        return Response("", headers={**TRIGGER, **note, "X-Mapping-Id": saved.id})

    async def save_as_default(request: Request, mids: list[str]) -> str:
        """live.save_default of these mappings after the form applied them: "" when done,
        else why not (the change stays live)."""
        try:
            await live.save_default(state, mappings=mids, can_buses=(),
                                    ip=ctx.client_ip(request), user=ctx.actor(request),
                                    actor=acting_user(request))
        except (live.UnknownIds, ConfigError) as e:
            return _("It was applied live, but not saved as default: {0}").format(
                ops.live_refusal(e))
        return ""

    # ---------------- live and default settings (ser2netweb/live.py) ----------------
    def live_refused(e: Exception) -> Response:
        """Why a save as default or a revert was refused, as the REST API answers it: 404
        for an id neither live nor saved, 500 when config.json can't be written, 409 for a
        clash (its text names the other one)."""
        status = (404 if isinstance(e, live.UnknownIds) else
                  500 if isinstance(e, ConfigWriteError) else 409)
        return PlainTextResponse(ops.live_refusal(e), status_code=status)

    async def _mapping_live(request: Request, save: bool) -> Response:
        """A row's (or the form's) Save as default / Back to default, also of a mapping
        deleted live. The log lines and audit records are live.py's."""
        if deny := require_role(request, "operator"):
            return deny
        mid = request.path_params["mid"]
        op = live.save_default if save else live.revert
        try:
            if not save:   # (it runs again with other settings)
                await person_acts(state, acting_user(request), [mapping_key(mid)],
                                  "put the mapping back to default", client_ip(request))
            outcome = await op(state, mappings=[mid], can_buses=(),
                               ip=ctx.client_ip(request), user=ctx.actor(request),
                               actor=acting_user(request))
        except (live.UnknownIds, ConfigError) as e:
            return live_refused(e)
        done = outcome.mappings[0] if outcome.mappings else None
        name = done.name if done is not None else mid
        if done is None or done.change is None:
            note = notice(_("“{0}” has no live change.").format(name))
        elif save:
            note = notice(_("“{0}” deleted as default too.").format(name)
                          if done.change == live.REMOVED else
                          _("“{0}” saved as default.").format(name))
        else:
            text = (_("“{0}” is deleted: it existed live only.") if done.change == live.ADDED
                    else _("“{0}” is back to default.")).format(name)
            note = notice(" ".join([text, *outcome.failed]), "warn" if outcome.failed else "ok")
        # (a form open on it: emptied when it asked, hx-target #form-panel; what it shows
        # is no longer so)
        return Response("", headers={"HX-Trigger": "refreshMappings", **note})

    async def mapping_save_default(request: Request) -> Response:
        return await _mapping_live(request, save=True)

    async def mapping_revert(request: Request) -> Response:
        return await _mapping_live(request, save=False)

    async def live_all(request: Request, save: bool) -> Response:
        """The banners' "Save all as default" / "Back to default" (POST
        /api/live/save-default, /api/live/revert; kind=mappings: every mapping's live
        change; can_buses: every CAN bus's, admins only, as their edits)."""
        if deny := require_role(request, "operator"):
            return deny
        form = await read_form(request)
        kind = form.get("kind", "mappings")
        if kind not in ("mappings", "can_buses"):
            return PlainTextResponse(_("Unknown action"), status_code=400)
        if kind == "can_buses" and (deny := require_role(request, "admin")):
            return deny
        op = live.save_default if save else live.revert
        try:
            outcome = await op(state, mappings=None if kind == "mappings" else (),
                               can_buses=None if kind == "can_buses" else (),
                               ip=ctx.client_ip(request), user=ctx.actor(request),
                               actor=acting_user(request))
        except (live.UnknownIds, ConfigError) as e:
            return live_refused(e)
        n = len(outcome.changed)
        if not save:
            await person_acts(state, acting_user(request), [
                (mapping_key if d.kind == live.MAPPING else bus_key)(d.id)
                for d in outcome.changed], "put the line back to default", client_ip(request))
        if not n:
            text = _("There are no live changes.")
        elif save:
            text = ngettext("{0} live change saved as default.",
                            "{0} live changes saved as default.", n).format(n)
        else:
            text = ngettext("{0} live change put back to default.",
                            "{0} live changes put back to default.", n).format(n)
        note = notice(" ".join([text, *outcome.failed]), "warn" if outcome.failed else "ok")
        return Response("", headers={"HX-Trigger": "refreshMappings, refreshCan",
                                     **note})

    async def live_save_all(request: Request) -> Response:
        return await live_all(request, save=True)

    async def live_revert_all(request: Request) -> Response:
        return await live_all(request, save=False)

    async def mapping_delete(request: Request) -> Response:
        if deny := require_role(request, "operator"):
            return deny
        try:
            removed = await ops.delete_mapping(state, request.path_params["mid"],
                                               user=acting_user(request))
        except ConfigError as e:  # not deleted
            return PlainTextResponse(_("Not deleted: {0}").format(e), status_code=400)
        if removed is None:
            return Response("", headers=TRIGGER)
        state.log(f"mapping deleted: {removed.name}")
        ctx.audit(request, "mapping_delete", f"{removed.name} (live)")
        return Response("", headers={**TRIGGER, **notice(_("“{0}” deleted.").format(removed.name))})

    async def mapping_action(request: Request) -> Response:
        if deny := require_role(request, "operator"):
            return deny
        mid = request.path_params["mid"]
        action = request.path_params["action"]
        if action not in ("start", "stop", "restart"):
            return PlainTextResponse(_("Unknown action"), status_code=400)
        res = await ops.apply_action(state, mid, action, acting_user(request))
        if not res.found:  # (ops answers in English: the REST API and the cluster peers use it too)
            return PlainTextResponse(_("Mapping not found"), status_code=404)
        if res.error is not None:  # nothing changed (a serial port in use, config.json, ...)
            return PlainTextResponse(str(res.error), status_code=400)
        state.log(f"mapping {action}: {res.name}")
        ctx.audit(request, f"mapping_{action}", f"{res.name} (live)")
        if error := (start_failed(state, mid) if action != "stop" else ""):
            # as for a save: the reason, and the hints for a taken port and the bind retry
            retrying = bool((state.supervisor.status(mid) or {}).get("retrying"))
            why, raw = _start_failure(error, retrying)
            note = notice(_("“{0}” could not start: {1}").format(res.name, why), "warn", detail=raw)
        else:
            note = notice(action_done(action, res.name))
        return Response("", headers={**TRIGGER, **note})

    return [
        Route("/", dashboard),
        # before /api/mappings/{mid}/{action}: "duplicate" is not a start/stop action
        Route("/api/mappings/{mid}/duplicate", mapping_duplicate, methods=["POST"]),
        Route("/api/status", api_status),
        Route("/api/mappings/bulk", mapping_bulk, methods=["POST"]),
        LimitedRoute("/api/mappings/tls-upload", mapping_tls_upload, methods=["POST"],
                     max_body_size=tlsupload.MAX_BODY_BYTES),
        Route("/api/mappings/form", mapping_form_new),
        Route("/api/mappings/{mid}/form", mapping_form_edit),
        Route("/api/mappings/{mid}/modbus-read", mapping_modbus_read, methods=["POST"]),
        Route("/api/mappings/{mid}/modbus-stats", mapping_modbus_stats),
        Route("/api/mappings/{mid}/modbus-stats/reset", mapping_modbus_stats_reset,
              methods=["POST"]),
        Route("/api/mappings/{mid}/log", mapping_log),
        Route("/api/mappings/{mid}/console-view", console_view),
        Route("/api/mappings/{mid}/traces", mapping_traces),
        Route("/api/mappings/{mid}/traces", mapping_traces_delete, methods=["DELETE"]),
        Route("/api/mappings/{mid}/traces/{name}", mapping_trace_file),
        Route("/api/mappings/{mid}/traces/{name}", mapping_traces_delete, methods=["DELETE"]),
        # before /api/mappings/{mid}/{action}: "capture" is not a start/stop action
        Route("/api/mappings/{mid}/capture", mapping_capture_start, methods=["POST"]),
        Route("/api/mappings/{mid}/capture", mapping_capture_stop, methods=["DELETE"]),
        Route("/api/mappings/save", mapping_save, methods=["POST"]),
        # live and default settings (before /api/mappings/{mid}/{action})
        Route("/api/mappings/{mid}/save-default", mapping_save_default, methods=["POST"]),
        Route("/api/mappings/{mid}/revert", mapping_revert, methods=["POST"]),
        Route("/api/live/save-default", live_save_all, methods=["POST"]),
        Route("/api/live/revert", live_revert_all, methods=["POST"]),
        Route("/api/mappings/{mid}", mapping_delete, methods=["DELETE"]),
        Route("/api/mappings/{mid}/{action}", mapping_action, methods=["POST"]),
    ]
