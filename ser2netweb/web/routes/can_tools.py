"""The tools of the CAN buses in the web layer: the diagnosis and the health report, the
bit-timing calculator, the jobs (the driver test tools and the bit-rate scan), the
databases and the decoded signals, sending by signal names, and the rest-bus simulation.

Like routes/can.py's calls, each is written once and offered twice (CanCalls' helpers,
the same Caller): under /api/v1/can for the REST API (a bearer token, English) and under
/api/can for the web UI's pages (the session cookie and the CSRF header, the texts in the
page's language). Roles: a viewer reads (and uses the calculator, which needs no bus); an
operator runs what transmits (a job, a frame by signal names, the simulation), as the
person who asked (the hub's audit records and locks name them); an admin changes the
bus's settings (its databases too).

Everything that blocks (the hub's tables, a database's parser process, the health
report's probes, a job's start) runs in a worker thread, never on the event loop."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import math
from typing import TYPE_CHECKING, Any, Optional

from starlette.responses import JSONResponse, Response

from ... import live
from ...can.config import DATABASES_MAX, DB_EXTENSIONS, valid_db_name
from ...can.frame import CAN_RTR_FLAG, F_FD, fmt_id, parse_id
from ...i18n import _
from .can import (_BAD_INPUT, CanCalls, Caller, _error, _hub_text, _json_body, _not_found,
                  _object, _stopped)

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...can.config import CanBusConfig
    from ...state import AppState

# a database file in one request at most (signals.DB_FILE_MAX: what the store takes)
DB_UPLOAD_MAX = 16 << 20
# a log file whose frames become an expectation check's frames, at most
LOG_UPLOAD_MAX = 16 << 20
LOG_FRAMES_MAX = 10_000
# how long POST .../signals/send waits for the echo of its frame
SEND_WAIT_S = 1.0
# what the CSV download of a job's result has as its tables, by job kind
RESULT_TABLES: dict[str, tuple[str, ...]] = {
    "canfdtest": ("problems.items",), "sequence": ("problems.items",),
    "id-sweep": ("rows",), "generator": (), "timing-matrix": ("steps",),
    "latency": ("histogram_us",), "expect": ("missing", "different", "extra", "timing"),
    "responder": ("rules",), "bitrate-scan": ("steps", "found"),
}
# query parameters of GET .../bittiming/registers that are no register
_REG_PARAMS = {"controller", "clock", "data", "bus"}


def _refusal(c: Caller, code: str, detail: str) -> JSONResponse:
    """A job's, the simulation's or the signals' refusal: 400 for a bad request, 403 for
    a role, 413 for a file too large, else 409 (reason: the code)."""
    status, error = {"bad-request": (400, "validation"), "bad-value": (400, "validation"),
                     "bad-name": (400, "validation"), "bad-database": (400, "validation"),
                     "unknown-message": (400, "validation"),
                     "unknown-signal": (400, "validation"),
                     "unknown-node": (400, "validation"),
                     "not-allowed": (403, "forbidden"),
                     "save-failed": (500, "save_failed"),
                     "too-large": (413, "too_large")}.get(code, (409, "conflict"))
    return _error(status, error, detail if c.rest else _refusal_text(code, detail),
                  reason=code)


def _refusal_text(code: str, detail: str) -> str:
    """A refusal in the page's language (the engine's own text, English, is kept where
    it names what is wrong)."""
    texts = {
        "busy": _("Too many jobs run on this CAN bus now: wait for one to end, or cancel "
                  "one."),
        "listen-only": _("The adapter only listens on this bus: it can’t send."),
        "tx-disabled": _("Transmission is off for this CAN bus."),
        "running": _("The rest-bus simulation runs already: stop it first."),
        "no-database": _("This CAN bus has no database attached."),
        "nothing-to-send": _("The chosen nodes send nothing this bus can carry."),
        "closed": _("The CAN bus stopped meanwhile."),
        "too-many": _("A CAN bus has at most {0} database files.").format(DATABASES_MAX),
        "too-large": _("A database file is at most {0} MB.").format(DB_UPLOAD_MAX >> 20),
        "id-not-allowed": _("An identifier is not one this bus may send (tx.allow_ids)."),
        "fd-on-classic-bus": _("A CAN FD frame on a bus without CAN FD."),
        "raw-dlc-off": _("A DLC of 9 to 15 on a bus without cc-len8-dlc."),
    }
    if code in texts:
        return texts[code]
    if code in ("bad-request", "bad-value", "bad-name", "bad-database", "unknown-message",
                "unknown-signal", "unknown-node", "tx-failed", "internal"):
        return _("Refused: {0}").format(detail)
    return _hub_text(code, detail)


def _number(q: Any, key: str, default: float = 0.0, *, low: float = 0.0,
            high: float = math.inf) -> float:
    raw = q.get(key, "")
    if raw in ("", None):
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{key} must be a number") from None
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{key} must be between {low:g} and {high:g}")
    return value


def _flat(prefix: str, value: Any, out: list[tuple[str, Any]]) -> None:
    """The scalar values of a nested result as (dotted key, value); a list is one JSON
    cell (the tables have the rows)."""
    if isinstance(value, dict):
        for k, v in value.items():
            _flat(f"{prefix}.{k}" if prefix else str(k), v, out)
    elif isinstance(value, list):
        out.append((prefix, json.dumps(value, separators=(",", ":"))[:2000]))
    else:
        out.append((prefix, value))


def _cell(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    return "" if value is None else value


def _dig(data: dict[str, Any], path: str) -> Any:
    for part in path.split("."):
        if not isinstance(data, dict):
            return None
        data = data.get(part)  # type: ignore[assignment]
    return data


def result_csv(status: dict[str, Any]) -> str:
    """A job's status as CSV: its fields and result values (field, value), then each of
    its kind's tables (RESULT_TABLES) under a line with its name."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["field", "value"])
    rows: list[tuple[str, Any]] = []
    for key in ("id", "kind", "bus", "user", "state", "verdict", "summary", "created",
                "started", "ended", "elapsed_s"):
        rows.append((key, status.get(key)))
    _flat("params", status.get("params") or {}, rows)
    _flat("result", status.get("result") or {}, rows)
    if status.get("error"):
        _flat("error", status["error"], rows)
    for k, v in rows:
        w.writerow([k, _cell(v)])
    result = status.get("result") or {}
    for path in RESULT_TABLES.get(str(status.get("kind")), ()):
        table = _dig(result, path)
        if not isinstance(table, list) or not table:
            continue
        w.writerow([])
        w.writerow([f"# {path}"])
        if all(isinstance(r, dict) for r in table):
            cols: list[str] = []
            for r in table:
                cols += [k for k in r if k not in cols]
            w.writerow(cols)
            for r in table:
                w.writerow([_cell(r.get(k)) for k in cols])
        else:
            w.writerow(["value"])
            for r in table:
                w.writerow([_cell(r)])
    return buf.getvalue()


class CanToolCalls(CanCalls):
    """The handlers of the tools' calls (both route sets). Built without reading
    `state`."""

    def __init__(self, state: AppState) -> None:
        super().__init__(state)
        self._calculating = asyncio.Semaphore(1)

    def _extras(self, bus: CanBusConfig) -> Any:
        return self.state.can.extras(bus.id)

    async def _settled(self, bus: CanBusConfig, wait: bool = True) -> Any:
        """The bus's extras (None while it does not run), with `wait` once a reading of
        its databases that is under way has ended (BusSignals.loaded: at most
        signals.LOAD_WAIT_S, then with what there is). They are read after the request
        that asked for it was answered (an upload, an attach or detach, the bus's start):
        a call that needs what they define (the simulation's start, values, sends and
        nodes, the messages, a decode, a send by signal values, the database list) waits
        for them, and is refused as before only when no database is attached or its
        reading failed; one that does not (the simulation's stop and reset, a plot's
        history) goes on at once. Looked up again after the wait: the bus may have been
        started afresh meanwhile."""
        extras = self._extras(bus)
        sig = getattr(extras, "signals", None)
        if not wait or sig is None:
            return extras
        await sig.loaded()   # (past LOAD_WAIT_S: answered with what there is)
        return self._extras(bus)

    # ------------------------------------------------------------ diagnosis, health
    async def diagnosis(self, request: Request, c: Caller) -> Response:
        """GET .../diagnosis: what is most likely wrong on the bus, worst first, each with
        its explanation, evidence and suggestions (diag.diagnose), the health report's
        findings at the end."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        findings = await asyncio.to_thread(self.state.can.diagnosis, bus.id)
        state = (self.state.can.status(bus.id) or {}).get("state", "stopped")
        return JSONResponse({"id": bus.id, "state": state, "findings": findings})

    async def health(self, request: Request, c: Caller) -> Response:
        """GET /health(?refresh=1): this computer's CAN side (diag.health_report)."""
        refresh = request.query_params.get("refresh", "") in ("1", "true", "yes")
        report = await asyncio.to_thread(self.state.can.health, refresh)
        return JSONResponse(report)

    # ------------------------------------------------------------ bit timing
    def _adapter_controller(self, request: Request, c: Caller) -> tuple[Any, Optional[Response]]:
        """The controller an adapter of a bus (?bus=) reports its limits for."""
        from ...can.bittiming import controller_from_link
        bid = request.query_params.get("bus", "")
        bus = self.state.config.get_can_bus(bid) if bid else None
        if bus is None:
            return None, _not_found(c)
        hub = self._hub(bus)
        if hub is None:
            return None, _stopped(c)
        link = hub.link()
        ctrl = controller_from_link(link.detail or {}, link.clock)
        if ctrl is None:
            return None, _error(409, "conflict", "the adapter reports no bit timing limits"
                                if c.rest else _("The adapter reports no bit timing limits: "
                                                 "pick its controller."),
                                reason="not-supported")
        return ctrl, None

    async def bittiming_controllers(self, request: Request, c: Caller) -> Response:
        """GET /bittiming/controllers(?bus=): the controllers the calculator knows, and
        the one a bus's adapter reports (Linux), first, when it does."""
        from ...can.bittiming import CONTROLLERS
        out = [ctrl.to_dict() for ctrl in CONTROLLERS.values()]
        if request.query_params.get("bus"):
            ctrl, _bad = self._adapter_controller(request, c)
            if ctrl is not None:
                out.insert(0, ctrl.to_dict())
        return JSONResponse({"controllers": out})

    async def bittiming(self, request: Request, c: Caller) -> Response:
        """GET /bittiming?controller=&clock=&bitrate=&sample_point=&sjw=&data_bitrate=
        &data_sample_point=&max_error=&limit=(&bus= with controller=adapter): every valid
        setting for the bit rate, best first, and the CAN FD data phase's (bittiming
        .calculate), computed in a worker thread, one question at a time. No bus needed."""
        from ...can.bittiming import calculate, controller
        q = request.query_params
        try:
            name = q.get("controller", "")
            if name == "adapter":
                ctrl, bad = self._adapter_controller(request, c)
                if bad is not None:
                    return bad
            else:
                ctrl = controller(name)
            bitrate = _number(q, "bitrate", 0.0, low=1, high=1_000_000)
            if not bitrate:
                raise ValueError("bitrate is needed")
            wanted: dict[str, Any] = dict(
                clock=int(_number(q, "clock", 0, high=1e9)) or None,
                sample_point=_number(q, "sample_point", 0, high=0.95) or None,
                sjw=int(_number(q, "sjw", 0, high=256)) or None,
                data_bitrate=_number(q, "data_bitrate", 0, high=15_000_000),
                data_sample_point=_number(q, "data_sample_point", 0, high=0.95) or None,
                max_error=_number(q, "max_error", 0.005, high=0.05),
                limit=int(_number(q, "limit", 200, low=1, high=2000)))
            # (it tries every prescaler and segment: up to seconds of computing)
            async with self._calculating:
                out = await asyncio.to_thread(calculate, ctrl, bitrate, **wanted)
        except _BAD_INPUT as e:
            return _error(400, "invalid_parameter", str(e) if c.rest else _(
                "The calculator can’t take that: {0}").format(e))
        return JSONResponse(out)

    async def bittiming_registers(self, request: Request, c: Caller) -> Response:
        """GET /bittiming/registers?controller=&clock=&data=&<register>=<value>: the bit
        rate and sample point register values stand for (bittiming.from_registers)."""
        from ...can.bittiming import controller, from_registers
        q = request.query_params
        regs = {k: v for k, v in q.items() if k not in _REG_PARAMS}
        try:
            if q.get("controller", "") == "adapter":
                ctrl, bad = self._adapter_controller(request, c)
                if bad is not None:
                    return bad
            else:
                ctrl = controller(q.get("controller", ""))
            if not regs:
                raise ValueError("give the register values (or brp, tseg1, tseg2, sjw)")
            out = from_registers(ctrl, regs, clock=int(_number(q, "clock", 0, high=1e9))
                                 or None, data=q.get("data", "") in ("1", "true"))
        except _BAD_INPUT as e:
            return _error(400, "invalid_parameter", str(e) if c.rest else _(
                "These register values can’t be read: {0}").format(e))
        return JSONResponse(out)

    # ------------------------------------------------------------ jobs
    def _job_of(self, request: Request, bus: CanBusConfig) -> Any:
        job = self.state.can.jobs.get(request.path_params["job"])
        if job is None or getattr(job.hub.bus, "id", "") != bus.id:
            return None
        return job

    def _no_job(self, c: Caller) -> JSONResponse:
        return _error(404, "not_found", "no job of this bus has this id" if c.rest
                      else _("No such job (finished jobs are kept for an hour)."))

    async def jobs_list(self, request: Request, c: Caller) -> Response:
        """GET .../jobs: the bus's jobs (running, and finished ones of the last hour),
        newest first, and the kinds of job with their parameters' defaults."""
        from ...can.jobs import job_kinds, params_dict
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        registry = self.state.can.jobs

        def read() -> list[dict[str, Any]]:
            return sorted(registry.status(bus.id), key=lambda j: -j["created"])

        kinds = [{"kind": k, "transmits": cls.transmits, "configures": cls.configures,
                  "params": params_dict(cls.Params()) if cls.Params is not None else {}}
                 for k, cls in job_kinds().items()]
        return JSONResponse({"id": bus.id, "jobs": await asyncio.to_thread(read),
                             "kinds": kinds})

    async def job_start(self, request: Request, c: Caller) -> Response:
        """POST .../jobs {"kind", "params"}: starts a job on the bus as the caller (its
        frames go through the bus's transmit policy and locks under the caller's name)."""
        from ...can.jobs import JobError, make_job
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        kind, params = body.get("kind"), body.get("params", {})
        if not isinstance(kind, str) or not isinstance(params, dict) or set(body) - {
                "kind", "params"}:
            return _error(400, "validation", "a job is {\"kind\": ..., \"params\": {...}}"
                          if c.rest else _("A job needs its kind and its parameters."))
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        registry = self.state.can.jobs
        starter = self._starter(request, c)

        def start() -> dict[str, Any]:
            job = make_job(kind, hub, params, user=c.user, role=c.role, peer=c.ip,
                           audit=self.state.can.job_audit(bus.id))
            job.starter = starter
            return registry.add(job).status()

        try:
            status = await asyncio.to_thread(start)
        except JobError as e:
            return _refusal(c, e.code, e.detail)
        self._log(c, f"CAN job started on {bus.label()}: {kind} {status['id']}")
        return JSONResponse(status, status_code=201)

    async def job_get(self, request: Request, c: Caller) -> Response:
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job = self._job_of(request, bus)
        if job is None:
            return self._no_job(c)
        return JSONResponse(await asyncio.to_thread(job.status))

    async def job_cancel(self, request: Request, c: Caller) -> Response:
        """DELETE .../jobs/{job}: cancels a job (one's own; an admin any); it ends soon
        after with its partial result."""
        from ...can.jobs import JobError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job = self._job_of(request, bus)
        if job is None:
            return self._no_job(c)
        try:
            self.state.can.jobs.cancel(job.id, c.user, c.role)
        except JobError as e:
            return _error(403, "forbidden", e.detail if c.rest else _(
                "That job belongs to somebody else: only an admin may cancel it."),
                reason=e.code)
        await asyncio.to_thread(job.wait, 2.0)
        self._log(c, f"CAN job cancelled on {bus.label()}: {job.kind} {job.id}")
        return JSONResponse(await asyncio.to_thread(job.status))

    async def job_result(self, request: Request, c: Caller) -> Response:
        """GET .../jobs/{job}/result?format=json|csv: the job's status and result as a
        file."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job = self._job_of(request, bus)
        if job is None:
            return self._no_job(c)
        fmt = request.query_params.get("format", "json")
        if fmt not in ("json", "csv"):
            return _error(400, "invalid_parameter", "format: json or csv" if c.rest
                          else _("Pick one of the formats offered."))
        status = await asyncio.to_thread(job.status)
        name = f"{bus.id}-{job.kind}-{job.id}.{fmt}"
        if fmt == "csv":
            return Response(result_csv(status), media_type="text/csv; charset=utf-8",
                            headers={"Content-Disposition": f'attachment; filename="{name}"'})
        return Response(json.dumps(status, indent=1, ensure_ascii=False),
                        media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    async def frames_from_log(self, request: Request, c: Caller) -> Response:
        """POST /frames-from-log?name=FILE&timing=1 (the file as the body): the frames of a
        CAN log file (candump, ASC, CSV, TRC, pcapng, pcap, BLF) as an expectation check's
        expected frames, with their times after the first one (drivertest.read_expected:
        error frames left out, no more of the file read than LOG_FRAMES_MAX needs)."""
        from ...can.drivertest import read_expected
        from ...can.formats import FormatError, FormatUnavailable
        data = await request.body()     # (over the route's own limit: 413)
        if not data:
            return _error(400, "validation", "the log file is the body" if c.rest
                          else _("Choose a log file first."))
        name = request.query_params.get("name", "frames.log")[:200]
        timing = request.query_params.get("timing", "1") not in ("0", "false", "no")
        unreadable: dict[str, Any] = {}
        try:
            frames, truncated = await asyncio.to_thread(
                read_expected, _NamedBytes(data, name), timing=timing, limit=LOG_FRAMES_MAX,
                unreadable=unreadable)
        except (FormatError, FormatUnavailable, *_BAD_INPUT) as e:
            return _error(400, "validation", str(e) if c.rest else _(
                "That file can’t be read as a CAN log: {0}").format(e))
        return JSONResponse({"frames": frames, "count": len(frames), "truncated": truncated,
                             "unreadable": unreadable["count"],
                             "unreadable_first": unreadable["first"]})

    # ------------------------------------------------------------ databases
    def _store(self, bus: CanBusConfig) -> Any:
        from ...can.signals import DatabaseStore
        return DatabaseStore(self.state.can.db_folder(bus.id))

    def _db_list(self, bus: CanBusConfig) -> list[dict[str, Any]]:
        """The bus's database files (blocking): from its running signals, else the store
        (not parsed: `loaded` false)."""
        extras = self._extras(bus)
        if extras is not None and extras.signals is not None:
            return list(extras.signals.databases())
        store = self._store(bus)
        names = list(bus.signals.databases) + [n for n in store.names()
                                               if n not in bus.signals.databases]
        out = []
        for name in names:
            info = store.info(name) or {}
            out.append({"name": name, "attached": name in bus.signals.databases,
                        "loaded": False, "size": info.get("size"),
                        "modified": info.get("modified"),
                        "error": "" if info else "the file is not there"})
        return out

    async def _db_view(self, bus: CanBusConfig) -> dict[str, Any]:
        """The answer of the database calls: the files as they are once a reading under
        way has ended (an upload's answer says its file is loaded)."""
        await self._settled(bus)
        dbs = await asyncio.to_thread(self._db_list, bus)
        return {"id": bus.id, "databases": dbs, "max_bytes": DB_UPLOAD_MAX,
                "max_files": DATABASES_MAX, "extensions": list(DB_EXTENSIONS)}

    async def databases(self, request: Request, c: Caller) -> Response:
        """GET .../databases: the bus's database files, attached or not."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        return JSONResponse(await self._db_view(bus))

    async def database_put(self, request: Request, c: Caller) -> Response:
        """PUT .../databases/{name}(?attach=false): stores a database file (the body; DBC,
        and ARXML, KCD, SYM with cantools), parsed first in a separate process: a file
        that is no database is refused and nothing is written. Attached to the bus (its
        signals.databases) unless attach=false; one that replaces an attached file is
        decoded with at once."""
        from ...can.signals import SignalsError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        name = request.path_params["name"]
        if not valid_db_name(name):
            return _refusal(c, "bad-name", f"not a database file name: {name!r} (letters, "
                            "digits, '._ -'; .dbc, .arxml, .xml, .kcd or .sym)")
        data = await request.body()     # (over the route's own limit: 413)
        if not data:
            return _refusal(c, "bad-database", "the database file is the body")
        attach = request.query_params.get("attach", "true") not in ("0", "false", "no")
        extras = self._extras(bus)
        signals = extras.signals if extras is not None else None
        store = await asyncio.to_thread(self._store, bus)
        new = name not in await asyncio.to_thread(store.names)
        attached = name in bus.signals.databases

        def put() -> dict[str, Any]:
            if signals is not None:
                return signals.put_database(name, data)
            db = store.put(name, data, most=DATABASES_MAX)
            return {"name": name, "attached": attached, "loaded": True,
                    "format": db.format, "version": db.version, "nodes": list(db.nodes),
                    "messages": len(db.messages),
                    "signals": sum(len(m.signals) for m in db.messages)}

        try:
            desc = await asyncio.to_thread(put)
        except SignalsError as e:
            return _refusal(c, e.code, e.detail)
        if attach and name not in bus.signals.databases:
            from ...config import ConfigError
            try:
                async with self.state.edit_config():
                    stored = self.state.config.get_can_bus(bus.id)
                    if stored is None:
                        return _not_found(c)
                    if name not in stored.signals.databases:
                        if len(stored.signals.databases) >= DATABASES_MAX:
                            raise ConfigError(_("At most {0} databases per CAN bus.").format(
                                DATABASES_MAX))
                        stored.signals.databases.append(name)
            except ConfigError as e:
                from .can import _not_saved
                return _not_saved(e)
            await self._note(bus.id, "live-change", c, change="changed",
                             sections=["signals"], database=name, attached=True)
            await self._apply()
            bus = self.state.config.get_can_bus(bus.id) or bus
        detail = f"{bus.label()}: {name} ({len(data)} bytes)"
        self._log(c, f"CAN database stored: {detail}")
        self._audit(c, "can_database_put", f"{detail} (live)")
        view = await self._db_view(bus)
        view["database"] = dict(desc, attached=name in bus.signals.databases)
        return JSONResponse(view, status_code=201 if new else 200)

    async def database_delete(self, request: Request, c: Caller) -> Response:
        """DELETE .../databases/{name}: detaches a database file from the bus and deletes
        it. The detach is live (ser2netweb/live.py): while the bus's default (config.json)
        still attaches the file, it stays (the answer says `kept`), and it is deleted once
        neither attaches it (live.save_default). A reading of it under way (right after
        an attach) is waited for before the file goes, and a layer that attaches it again
        by then keeps it (live.delete_database_files); one that can't be deleted (held
        open past the retries) answers 500 save_failed, detached all the same."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        name = request.path_params["name"]
        if not valid_db_name(name):
            return _error(404, "not_found", "no such database file" if c.rest
                          else _("No such database file."))
        attached = name in bus.signals.databases
        if attached:
            from ...config import ConfigError
            try:
                async with self.state.edit_config():
                    stored = self.state.config.get_can_bus(bus.id)
                    if stored is not None and name in stored.signals.databases:
                        stored.signals.databases.remove(name)
            except ConfigError as e:
                from .can import _not_saved
                return _not_saved(e)
            await self._note(bus.id, "live-change", c, change="changed",
                             sections=["signals"], database=name, attached=False)
            await self._apply()
            bus = self.state.config.get_can_bus(bus.id) or bus
        default = self.state.saved.get_can_bus(bus.id)
        if default is not None and name in default.signals.databases:
            # (a revert puts it back: the file stays while the default attaches it)
            return await self._db_kept(c, bus, name, "detached",
                                       "detached live; the file stays for the default")
        # (a reading of the file under way, after its attach by an upload or a PATCH, is
        # waited for first, and a layer that attaches it again by then keeps it; a file
        # still held open is tried again: as a live change that leaves neither layer
        # attaching it deletes it)
        try:
            gone = (await live.delete_database_files(self.state, bus.id, {name}))[name]
        except (OSError, ValueError) as e:
            self._log(c, f"CAN database not deleted: {bus.label()}: {name}: {e}")
            return _error(500, "save_failed", (
                f"{name} is detached but could not be deleted: {e} (DELETE it again)"
                if c.rest else _("The database file {0} is detached but could not be "
                                 "deleted: {1}. Try again in a moment.").format(name, e)))
        bus = self.state.config.get_can_bus(bus.id) or bus
        if gone is None:
            return await self._db_kept(c, bus, name, "kept",
                                       "attached again meanwhile: the file stays")
        if not gone and not attached:
            return _error(404, "not_found", "no such database file" if c.rest
                          else _("No such database file."))
        detail = f"{bus.label()}: {name}"
        self._log(c, f"CAN database removed: {detail}")
        self._audit(c, "can_database_delete", f"{detail} (live)")
        view = await self._db_view(bus)
        view["deleted"] = name
        return JSONResponse(view)

    async def _db_kept(self, c: Caller, bus: CanBusConfig, name: str, what: str,
                       why: str) -> Response:
        """A DELETE's answer when the file stays (a layer attaches it): `kept`."""
        detail = f"{bus.label()}: {name} ({why})"
        self._log(c, f"CAN database {what}: {detail}")
        self._audit(c, "can_database_delete", detail)
        view = await self._db_view(bus)
        view["deleted"], view["kept"] = name, True
        return JSONResponse(view)

    # ------------------------------------------------------------ signals
    async def _signals(self, bus: CanBusConfig, wait: bool = True) -> Any:
        """The bus's signals (BusSignals; None while it does not run), read (_settled)."""
        extras = await self._settled(bus, wait)
        return extras.signals if extras is not None else None

    async def signals(self, request: Request, c: Caller) -> Response:
        """GET .../signals(?messages=A,B): the decoded signals' latest values, per message
        seen (or just those named), with the databases and the decoder's counters."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        sig = await self._signals(bus)
        if sig is None:
            dbs = await asyncio.to_thread(self._db_list, bus)
            return JSONResponse({"id": bus.id, "databases": dbs, "messages": [],
                                 "dropped": 0, "decoded": 0, "unknown": 0, "unknown_ids": [],
                                 "e2e": [], "warnings": [], "decoding": False,
                                 "running": False})
        wanted = [m for m in request.query_params.get("messages", "").split(",") if m] or None
        out = await asyncio.to_thread(sig.snapshot, wanted)
        return JSONResponse({"id": bus.id, **out, "running": True})

    async def signal_messages(self, request: Request, c: Caller) -> Response:
        """GET .../signals/messages: the messages of the attached databases with their
        signals (unit, range, value names, start value), for the send form and the plot."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        sig = await self._signals(bus)
        if sig is None:
            return JSONResponse({"id": bus.id, "messages": [], "nodes": [], "running": False})
        return JSONResponse({"id": bus.id, **await asyncio.to_thread(_messages, sig),
                             "running": True})

    async def signal_history(self, request: Request, c: Caller) -> Response:
        """GET .../signals/history?message=&signal=&since=NS: a signal's recent values for
        a plot (times in ms since the epoch)."""
        from ...can.signals import SignalsError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        sig = await self._signals(bus, wait=False)   # (a plot's: polled, no new index)
        if sig is None:
            return _stopped(c)
        q = request.query_params
        try:
            since = int(q.get("since", "0") or 0)
            out = await asyncio.to_thread(sig.history, q.get("message", ""),
                                          q.get("signal", ""), max(0, since))
        except ValueError:
            return _error(400, "invalid_parameter", "since: ns since the epoch" if c.rest
                          else _("since must be a time in ns."))
        except SignalsError as e:
            return _refusal(c, e.code, e.detail)
        return JSONResponse({"id": bus.id, **out})

    async def signal_decode(self, request: Request, c: Caller) -> Response:
        """GET .../signals/decode?id=123&data=0102..: a frame's signals by the attached
        databases (message null when none defines it)."""
        from ...can.signals import unpack
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        q = request.query_params
        try:
            can_id = parse_id(q.get("id", ""))
            data = bytes.fromhex(q.get("data", ""))
        except ValueError:
            return _error(400, "invalid_parameter", "id: \"123\" or \"18DAF110x\"; data: hex"
                          if c.rest else _("A frame is its identifier and its data in hex."))
        sig = await self._signals(bus)
        msg = sig.index.find(can_id) if sig is not None else None
        if msg is None or can_id & CAN_RTR_FLAG:
            return JSONResponse({"id": bus.id, "frame_id": fmt_id(can_id), "message": None,
                                 "signals": []})
        values = [{"name": s.name, "value": _json(v), "raw": _json(raw),
                   "text": _choice(s, raw), "unit": s.unit}
                  for s, raw, v in unpack(msg, data)]
        e2e = sig.e2e.describe()
        rule = next((r for r in e2e if r["message"] == msg.name), None)
        return JSONResponse({"id": bus.id, "frame_id": fmt_id(can_id), "message": msg.name,
                             "database": sig.index.origin.get(msg.name, ""),
                             "signals": values, "e2e": rule})

    async def signal_send(self, request: Request, c: Caller) -> Response:
        """POST .../signals/send {"message", "values": {signal: value}, "base": "start" |
        "last", "e2e": true}: one frame of a message from signal values (the others at
        their start values, or as the bus last carried them), its counter and checksum
        filled in; the result once its echo came (up to a second, waited for on the event
        loop: a bus that stops ends the wait; queued when there is none by then: it may
        still go out until its max_age, as a frame of POST .../send)."""
        from ...can.signals import SignalsError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        message, values = body.get("message"), body.get("values", {})
        base, e2e = body.get("base", "start"), body.get("e2e", True)
        if (not isinstance(message, str) or not isinstance(values, dict)
                or base not in ("start", "last") or not isinstance(e2e, bool)
                or set(body) - {"message", "values", "base", "e2e"}):
            return _error(400, "validation", "{\"message\": name, \"values\": {signal: value},"
                          " \"base\": \"start\" | \"last\", \"e2e\": true}" if c.rest
                          else _("Name the message and give the signals’ values."))
        sig = await self._signals(bus)
        hub = self._hub(bus)
        if hub is None or sig is None:
            return _stopped(c)
        try:
            req = sig.encode(message, values, base=base, e2e=e2e, ref=1)
        except SignalsError as e:
            return _refusal(c, e.code, e.detail)
        batch = self._submit(hub, bus, c, [req], [1])   # (req's ref is 1)
        if not batch.sink.complete:
            await asyncio.wait({batch.sink.done}, timeout=SEND_WAIT_S)
        batch.settle()
        row = batch.sink.rows()[0]
        result, error, seq, ts = row[:4] if row is not None else ("queued", "", 0, 0)
        out = {"id": bus.id, "message": message, "can_id": fmt_id(req.can_id),
               "data": req.data.hex(), "result": result, "seq": seq, "ts": str(ts)}
        if error:
            out["error"] = error
        return JSONResponse(out)

    # ------------------------------------------------------------ rest-bus simulation
    async def _restbus(self, bus: CanBusConfig, wait: bool = True) -> Any:
        """The bus's rest-bus simulation (None while it does not run), its databases read
        (_settled)."""
        extras = await self._settled(bus, wait)
        return extras.restbus if extras is not None else None

    async def restbus(self, request: Request, c: Caller) -> Response:
        """GET .../restbus: the simulation (running, who, which nodes, per message what it
        sends and its signals' values) and the nodes that can be played."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        rb = await self._restbus(bus)
        if rb is None:
            return JSONResponse({"id": bus.id, "running": False, "user": "", "nodes": [],
                                 "messages": [], "skipped": [], "error": "", "error_code": "",
                                 "autostart": bool(bus.signals.autostart), "available": [],
                                 "bus_running": False})
        snap = await asyncio.to_thread(rb.snapshot)
        if not c.rest and snap["error"]:
            snap["error"] = _refusal_text(snap["error_code"], snap["error"])
        return JSONResponse({"id": bus.id, **snap, "bus_running": True})

    async def _restbus_call(self, request: Request, c: Caller, what: str) -> Response:
        from ...can.hub import HubError
        from ...can.signals import SignalsError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body: Any = {}
        if what in ("start", "values", "send"):
            body, bad = await _json_body(request)
            if bad is not None or (bad := _object(body)) is not None:
                return bad
        # (start, values and send need what the databases define; stop and reset don't:
        # stopping a simulation that sends is never held up by a reading)
        rb = await self._restbus(bus, wait=what in ("start", "values", "send"))
        if rb is None:
            return _stopped(c)
        extra: dict[str, Any] = {}

        def call() -> None:
            if what == "start":
                nodes = body.get("nodes")
                if nodes is not None and (not isinstance(nodes, list) or not all(
                        isinstance(n, str) for n in nodes)):
                    raise HubError("bad-request", "nodes: a list of node names")
                rb.start(c.user, c.role, peer=c.ip, nodes=nodes)
            elif what == "stop":
                extra["stopped"] = rb.stop(c.user, peer=c.ip)
            elif what == "reset":
                rb.reset_values()
            elif what == "values":
                items = body.get("values") if "values" in body else [body]
                if not isinstance(items, list) or not items:
                    raise HubError("bad-request", "{message, signal, value} or "
                                                  "{values: [...]}")
                for item in items:
                    if not isinstance(item, dict) or not isinstance(item.get("message"), str) \
                            or not isinstance(item.get("signal"), str) or "value" not in item:
                        raise HubError("bad-request", "a value is {message, signal, value}")
                rb.set_values([(x["message"], x["signal"], x["value"]) for x in items])
            elif what == "send":
                message = body.get("message")
                if not isinstance(message, str):
                    raise HubError("bad-request", "name the message to send")
                extra["result"] = rb.send(message)

        try:
            await asyncio.to_thread(call)
        except HubError as e:
            return _refusal(c, e.code, e.detail)
        except SignalsError as e:
            return _refusal(c, e.code, e.detail)
        if what in ("start", "stop") and (what == "start" or extra.get("stopped")):
            self._log(c, f"CAN rest-bus simulation {what}: {bus.label()}")
        return JSONResponse({"id": bus.id, **await asyncio.to_thread(rb.snapshot),
                             "bus_running": True, **extra})

    async def restbus_start(self, request: Request, c: Caller) -> Response:
        """POST .../restbus/start {"nodes": [...]} (default: signals.simulate): plays the
        nodes' messages at their cycle times, as the caller."""
        return await self._restbus_call(request, c, "start")

    async def restbus_stop(self, request: Request, c: Caller) -> Response:
        return await self._restbus_call(request, c, "stop")

    async def restbus_reset(self, request: Request, c: Caller) -> Response:
        """POST .../restbus/reset: every signal back to its start value."""
        return await self._restbus_call(request, c, "reset")

    async def restbus_values(self, request: Request, c: Caller) -> Response:
        """PUT .../restbus/values {"message", "signal", "value"} (or {"values": [...]}):
        signals of simulated messages, carried by their next frames."""
        return await self._restbus_call(request, c, "values")

    async def restbus_send(self, request: Request, c: Caller) -> Response:
        """POST .../restbus/send {"message"}: a simulated message once now (an event
        message)."""
        return await self._restbus_call(request, c, "send")


class _NamedBytes(io.BytesIO):
    """An uploaded file in memory, with its name (its extension tells the format)."""

    def __init__(self, data: bytes, name: str) -> None:
        super().__init__(data)
        self.name = name


def _json(v: Any) -> Any:
    from ...can.signals import json_number
    return json_number(v) if isinstance(v, (int, float)) else v


def _choice(sig: Any, raw: Any) -> Optional[str]:
    if not sig.choices or sig.is_float:
        return None
    try:
        return sig.choices.get(int(raw))
    except (ValueError, OverflowError):
        return None


def _messages(sig: Any) -> dict[str, Any]:
    """The messages of a bus's signals (BusSignals) with their signals, for the pages."""
    from ...can.decode.dbc import to_physical
    index = sig.index
    rules = {r.message: r for r in sig.cfg.e2e}
    out = []
    for m in index.messages():
        starts = sig.start_raws(m)
        rule = rules.get(m.name)
        signals = []
        for s in m.signals:
            role = ("counter" if rule is not None and rule.counter == s.name else
                    "checksum" if rule is not None and rule.checksum == s.name else "")
            signals.append({
                "name": s.name, "unit": s.unit, "minimum": _json(s.minimum),
                "maximum": _json(s.maximum), "scale": s.scale, "offset": s.offset,
                "length": s.length, "signed": s.signed, "float": s.is_float,
                "choices": {str(k): v for k, v in s.choices.items()},
                "start": _json(to_physical(s, starts.get(s.name, 0), False)),
                "comment": s.comment[:200], "multiplexer": s.is_multiplexer,
                "multiplexed": s.multiplexer_signal is not None,
                # (which multiplexer's raw values, as [from, to] pairs, the signal comes with)
                "selected_by": s.multiplexer_signal,
                "selected_when": ([list(r) for r in s.multiplexer_ids]
                                  if s.multiplexer_ids is not None else None), "e2e": role})
        out.append({"name": m.name, "id": fmt_id(m.can_id), "len": m.length,
                    "fd": bool(sig.flags_of(m) & F_FD),   # (as it is sent: also a long one)
                    "senders": list(m.senders), "cycle_ms": m.cycle_time,
                    "database": index.origin.get(m.name, ""), "comment": m.comment[:200],
                    "signals": signals})
    return {"messages": out, "nodes": list(index.nodes)}


# ---------------------------------------------------------------- the routes
# (method, path under the base, the role it needs, CanToolCalls method, body limit or 0
# for the application's): both route sets, after routes/can.py's CALLS
TOOL_CALLS: tuple[tuple[str, str, str, str, int], ...] = (
    ("GET", "/health", "viewer", "health", 0),
    ("GET", "/bittiming", "viewer", "bittiming", 0),
    ("GET", "/bittiming/controllers", "viewer", "bittiming_controllers", 0),
    ("GET", "/bittiming/registers", "viewer", "bittiming_registers", 0),
    ("POST", "/frames-from-log", "operator", "frames_from_log", LOG_UPLOAD_MAX),
    ("GET", "/buses/{bid}/diagnosis", "viewer", "diagnosis", 0),
    ("GET", "/buses/{bid}/jobs", "viewer", "jobs_list", 0),
    ("POST", "/buses/{bid}/jobs", "operator", "job_start", 0),
    ("GET", "/buses/{bid}/jobs/{job}", "viewer", "job_get", 0),
    ("DELETE", "/buses/{bid}/jobs/{job}", "operator", "job_cancel", 0),
    ("GET", "/buses/{bid}/jobs/{job}/result", "viewer", "job_result", 0),
    ("GET", "/buses/{bid}/databases", "viewer", "databases", 0),
    ("PUT", "/buses/{bid}/databases/{name}", "admin", "database_put", DB_UPLOAD_MAX),
    ("DELETE", "/buses/{bid}/databases/{name}", "admin", "database_delete", 0),
    ("GET", "/buses/{bid}/signals", "viewer", "signals", 0),
    ("GET", "/buses/{bid}/signals/messages", "viewer", "signal_messages", 0),
    ("GET", "/buses/{bid}/signals/history", "viewer", "signal_history", 0),
    ("GET", "/buses/{bid}/signals/decode", "viewer", "signal_decode", 0),
    ("POST", "/buses/{bid}/signals/send", "operator", "signal_send", 0),
    ("GET", "/buses/{bid}/restbus", "viewer", "restbus", 0),
    ("POST", "/buses/{bid}/restbus/start", "operator", "restbus_start", 0),
    ("POST", "/buses/{bid}/restbus/stop", "operator", "restbus_stop", 0),
    ("POST", "/buses/{bid}/restbus/reset", "operator", "restbus_reset", 0),
    ("PUT", "/buses/{bid}/restbus/values", "operator", "restbus_values", 0),
    ("POST", "/buses/{bid}/restbus/send", "operator", "restbus_send", 0),
)
