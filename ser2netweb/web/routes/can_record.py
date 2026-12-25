"""The recordings of the CAN buses in the web layer: a bus's trace files (traces/can: list,
download, delete), the flight recorder (what the bus's ring buffer holds as a log file: a
download, or a file kept on the server), captures started and stopped by triggers,
replays of a log file into a bus (one of its recordings, or a file uploaded with the
request) or of a time range or session of its traffic history (.../replays/history), and
the serial + CAN timeline (not of one bus: /can/timelines). The engine is
ser2netweb/can/record.py, replay.py and timeline.py (CanManager.records).

Like routes/can.py's calls, each is written once and offered twice (CanCalls' helpers,
the same Caller): under /api/v1/can for the REST API (a bearer token, English) and under
/api/can for the web UI's pages (the session cookie and the CSRF header, the texts in the
page's language). Roles: a viewer lists and downloads a bus's files, exports its ring and
lists its captures and replays; an operator deletes files, keeps an export on the server,
starts captures and replays as the person who asks (the job, the hub's audit records and
locks name them) and works with timelines, which show what is sent to a serial device
too (a viewer does not see that in the console either); an admin changes the continuous
trace (PATCH /can/buses/{id} {"record": {...}}). A capture, replay or timeline is
stopped, paused or triggered by its owner or an admin.

What blocks (the file system, an export of the ring, a job's start) runs in a worker
thread. Downloads are streamed off the event loop with the size they had when they were
opened (as a mapping's trace files); an upload is streamed to disk, up to
REPLAY_UPLOAD_MAX."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import re
import tempfile
import time
from typing import TYPE_CHECKING, Any, AsyncIterator, BinaryIO, Optional

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route

from ...can.frame import CAN_ERR_FLAG, CAN_RTR_FLAG, parse_id
from ...i18n import _
from .can import CanCalls, Caller, _error, _json_body, _not_found, _object, _stopped
from .can_tools import _refusal_text
from .common import Ctx, current_user, has_role
from .mappings import DOWNLOAD_CHUNK, snapshot_response

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...can.config import CanBusConfig

# a log file uploaded for a replay, at most (streamed to disk, never held in memory)
REPLAY_UPLOAD_MAX = 256 << 20
# what an upload writes at a time, and how often it looks at the free space again
_UPLOAD_CHUNK = 1 << 20
_SPACE_EVERY = 32 << 20
# exports of a ring or a timeline made for a download at the same time, at most
EXPORTS_MAX = 2
# an export for a download is kept in memory up to this size, beyond it in a temporary file
_SPOOL_MEMORY = 4 << 20
# how long POST .../recordings waits for its export to end (it goes on after that: 202)
SAVE_WAIT_S = 30.0
# what a timeline's items call may answer at once, and its default
ITEMS_DEFAULT, ITEMS_MAX = 500, 5000
# signals a timeline's CAN row names at most in its short decoding
_DECODED_SIGNALS = 4
# the job kinds this module's calls are for (the Tools tab lists the others)
RECORDING_KINDS = ("capture", "export", "replay")
_TRUE, _FALSE = ("1", "true", "yes", "on"), ("0", "false", "no", "off")
# the extensions an upload keeps (its format is told by its content, else by them)
_LOG_EXTENSIONS = (".log", ".asc", ".csv", ".trc", ".pcapng", ".pcap", ".cap", ".blf")
_NAME_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")


# ---------------------------------------------------------------- reading a request
def _q_bool(q: Any, key: str) -> Optional[bool]:
    raw = q.get(key)
    if raw is None or raw == "":
        return None
    low = raw.strip().lower()
    if low in _TRUE:
        return True
    if low in _FALSE:
        return False
    raise ValueError(f"{key} must be true or false")


def _q_number(q: Any, key: str, whole: bool = False) -> Any:
    raw = q.get(key)
    if raw is None or raw.strip() == "":
        return None
    try:
        return int(raw) if whole else float(raw)
    except ValueError:
        raise ValueError(f"{key} must be a {'whole number' if whole else 'number'}") from None


def _query_spec(q: Any, texts: tuple[str, ...], numbers: tuple[str, ...],
                wholes: tuple[str, ...], flags: tuple[str, ...]) -> dict[str, Any]:
    """The parameters of a spec (ExportSpec, ReplaySpec) from a query string: those given,
    of their type (ValueError for a value that is not)."""
    out: dict[str, Any] = {}
    for key in texts:
        if q.get(key) is not None:
            out[key] = q.get(key)
    for key in numbers + wholes:
        value = _q_number(q, key, key in wholes)
        if value is not None:
            out[key] = value
    for key in flags:
        flag = _q_bool(q, key)
        if flag is not None:
            out[key] = flag
    return out


def export_query(q: Any) -> dict[str, Any]:
    """An ExportSpec as JSON from the query of GET .../ring: format, gzip, notes,
    python_can, label; the window start_ns, end_ns (ns since the epoch), last_s, or
    after_seq, until_seq; the filter ids, exclude, errors, rx, tx."""
    spec = _query_spec(q, ("format", "label", "start_ns", "end_ns"), ("last_s",),
                       ("after_seq", "until_seq"), ("gzip", "notes", "python_can"))
    filt = _query_spec(q, ("ids",), (), (), ("exclude", "errors", "rx", "tx"))
    if filt:
        spec["filter"] = filt
    return spec


def history_replay_query(q: Any) -> dict[str, Any]:
    """A HistoryReplaySpec as JSON from the query of GET .../replays/history/preview: from,
    to (ns or RFC 3339), session, direction, ids, exclude."""
    return _query_spec(q, ("from", "to", "ids", "direction"), (), ("session",), ("exclude",))


def replay_query(q: Any) -> dict[str, Any]:
    """A ReplaySpec as JSON from the query of an upload (POST .../replays with the file as
    the body); remap as "123=456, 7E0=7E8"."""
    spec = _query_spec(q, ("ids", "bus", "direction", "format"),
                       ("speed", "start_s", "end_s", "gap_ms", "loop_gap_ms", "late_ms"),
                       ("loops", "max_age_ms"), ("exclude", "step", "asap"))
    remap = q.get("remap")
    if remap:
        spec["remap"] = remap_pairs(remap)
    return spec


def remap_pairs(text: str) -> dict[str, str]:
    """"123=456, 18DAF110x=7E0" (also with ":" or "->") as {"123": "456", ...}."""
    out: dict[str, str] = {}
    for part in re.split(r"[\s,;]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"([0-9A-Fa-f]{1,8}[xX]?)(?:=|:|->)([0-9A-Fa-f]{1,8}[xX]?)", part)
        if m is None:
            raise ValueError(f"remap: {part!r} is not ID=ID")
        out[m.group(1)] = m.group(2)
    return out


def upload_name(raw: str) -> str:
    """The name an uploaded log file is kept under: its base name with letters, digits and
    "_.-" (others "_"), its log extension (and .gz) kept, at most 80 characters."""
    base = re.split(r"[\\/]", raw or "")[-1]
    gz = base.lower().endswith(".gz")
    stem = base[:-3] if gz else base
    root, ext = os.path.splitext(stem)
    ext = ext.lower() if ext.lower() in _LOG_EXTENSIONS else ""
    if not ext:
        root = stem
    root = _NAME_CHARS.sub("_", root).strip("._-")[:64].strip("._-") or "upload"
    return root + ext + (".gz" if gz else "")


# ---------------------------------------------------------------- answers
def _job_refused(c: Caller, e: Any) -> JSONResponse:
    """A JobError of a recording: 404 for something that is not there, 400 a bad request,
    403 a role, 413 too large, else 409 (reason: the code)."""
    status, error = {"not-found": (404, "not_found"), "bad-request": (400, "validation"),
                     "not-allowed": (403, "forbidden"),
                     "too-large": (413, "too_large")}.get(e.code, (409, "conflict"))
    return _error(status, error, e.detail if c.rest else _record_text(e.code, e.detail),
                  reason=e.code)


def _record_text(code: str, detail: str) -> str:
    """A recording's refusal in the page's language (the engine's own text, English, is
    kept where it names what is wrong)."""
    if code == "not-found":
        return _("Not found: {0}").format(detail)
    if code == "unavailable":
        return _("Not possible on this server: {0}").format(detail)
    if code == "low-space":
        return _("The disk is almost full: {0}").format(detail)
    return _refusal_text(code, detail)


def _disposition(filename: str) -> str:
    import urllib.parse
    quoted = urllib.parse.quote(filename)
    return (f'attachment; filename="{filename}"' if quoted == filename
            else f"attachment; filename*=utf-8''{quoted}")


def spooled_response(fh: BinaryIO, filename: str, media_type: str, *, head: bool = False,
                     headers: Optional[dict[str, str]] = None) -> StreamingResponse:
    """A download of what was written into `fh` (a temporary file, read from its start),
    read off the event loop in chunks; closes it."""
    size = fh.tell()
    fh.seek(0)

    async def body() -> AsyncIterator[bytes]:
        try:
            left = 0 if head else size
            while left > 0:
                data = await asyncio.to_thread(fh.read, min(DOWNLOAD_CHUNK, left))
                if not data:
                    break
                left -= len(data)
                yield data
        finally:
            fh.close()

    return StreamingResponse(body(), media_type=media_type, headers={
        "Content-Length": str(size), "Content-Disposition": _disposition(filename),
        **(headers or {})})


def _open_file(path: str) -> BinaryIO:
    """A trace file for a download: never through a link put in its place meanwhile."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    return os.fdopen(fd, "rb")


def _media_type(name: str) -> str:
    from ...can.formats import FORMATS
    from ...can.record import _format_of
    fmt, gz = _format_of(name)
    if gz:
        return "application/gzip"
    info = FORMATS.get(fmt)
    return info.media_type if info is not None else "application/octet-stream"


def _stem(bus: CanBusConfig) -> str:
    return _NAME_CHARS.sub("_", bus.label()).strip("._-") or bus.id


async def _small_json_body(request: Request) -> tuple[Any, Optional[JSONResponse]]:
    """_json_body() of a route whose own limit is a log file's: a body over the limit of
    the other calls is refused as theirs (413), before it is read into memory."""
    from ..server import MAX_BODY_BYTES  # (server.py imports this module)
    length = request.headers.get("content-length", "")
    if length.isdigit() and int(length) > MAX_BODY_BYTES:
        raise HTTPException(413, "Content Too Large")
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            raise HTTPException(413, "Content Too Large")
    try:
        return json.loads(raw), None
    except Exception:
        return None, _error(400, "invalid_json")


class CanRecordCalls(CanCalls):
    """The handlers of the recordings' calls (both route sets). Built without reading
    `state`."""

    _exports = 0       # exports for a download running now (all route sets together)

    def _records(self) -> Any:
        return self.state.can.records

    def _job_of(self, request: Request, bus: CanBusConfig, kind: str) -> Any:
        job = self.state.can.jobs.get(request.path_params["job"])
        if job is None or job.kind != kind or getattr(job.hub.bus, "id", "") != bus.id:
            return None
        return job

    def _no_job(self, c: Caller, kind: str) -> JSONResponse:
        texts = {"capture": ("no capture of this bus has this id",
                             _("No such capture (finished ones are kept for an hour).")),
                 "replay": ("no replay of this bus has this id",
                            _("No such replay (finished ones are kept for an hour).")),
                 "timeline": ("no timeline has this id",
                              _("No such timeline (it may have been removed)."))}[kind]
        return _error(404, "not_found", texts[0] if c.rest else texts[1])

    @staticmethod
    def _not_owner(c: Caller, job: Any) -> Optional[JSONResponse]:
        """403 unless the caller started the job or is an admin."""
        if job.user == c.user or c.role == "admin":
            return None
        return _error(403, "forbidden", f"it belongs to {job.user}: its owner or an admin "
                      "may change it" if c.rest else _(
                          "That belongs to {0}: only they or an admin may change it.").format(
                          job.user), reason="not-allowed")

    def _bus_jobs(self, bus: CanBusConfig, kind: str) -> list[dict[str, Any]]:
        jobs = [j for j in self.state.can.jobs.jobs(bus.id) if j.kind == kind]
        return sorted((j.status() for j in jobs), key=lambda s: -s["created"])

    # ------------------------------------------------------------ files
    def _files_view(self, bus: CanBusConfig) -> dict[str, Any]:
        """The bus's files and what decides about them (blocking)."""
        from ...can.config import RECORD_FORMATS
        from ...can.formats import FORMATS
        records = self._records()
        files = [{"name": f["name"], "size": f["size"], "time": f["mtime"],
                  "format": f["format"], "gzip": f["gzip"], "writing": f["writing"],
                  "replaying": f["replaying"]}
                 for f in records.files(bus.id)]
        status = self.state.can.status(bus.id) or {}
        formats = {}
        for fmt in RECORD_FORMATS:
            need = FORMATS[fmt].needs
            if need:
                import importlib.util
                try:
                    have = importlib.util.find_spec("can") is not None
                except (ImportError, ValueError):
                    have = False
            else:
                have = True
            formats[fmt] = have
        return {"id": bus.id, "files": files, "bytes": sum(f["size"] for f in files),
                "trace": status.get("trace"), "record": dataclasses.asdict(bus.record),
                "keep": {"max_age_days": records.max_age_s(bus) / 86400.0,
                         "max_mb": bus.record.keep_mb},
                "formats": formats, "upload_max": REPLAY_UPLOAD_MAX}

    async def files(self, request: Request, c: Caller) -> Response:
        """GET .../recordings: the bus's trace files (traces/can: the continuous trace,
        captures, exports), newest first, with `writing` for the ones being written; the
        continuous trace's state and settings, the retention, the formats this server
        writes."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        return JSONResponse(await asyncio.to_thread(self._files_view, bus))

    async def file_get(self, request: Request, c: Caller) -> Response:
        """GET .../recordings/{name}: one of the bus's files as it is now (a file being
        written: what it has so far). Only a name of the bus's own list."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        name = request.path_params["name"]
        path = await asyncio.to_thread(self._records().file_path, bus.id, name)
        fh: Optional[BinaryIO] = None
        if path is not None:
            try:
                fh = await asyncio.to_thread(_open_file, path)
            except OSError:   # deleted meanwhile, or not a plain file any more
                fh = None
        if fh is None:
            return _error(404, "not_found", "the bus has no file of this name" if c.rest
                          else _("Trace file not found"))
        self._audit(c, "can_recording_download", f"{bus.label()}/{name}")
        return snapshot_response(fh, name, _media_type(name), head=request.method == "HEAD")

    async def _delete(self, request: Request, c: Caller, one: bool) -> Response:
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        name = request.path_params.get("name") if one else None
        records = self._records()
        deleted, failed = await asyncio.to_thread(records.delete_files, bus.id,
                                                  [name] if name is not None else None)
        if one and failed and failed[0][1] == "Trace file not found":
            return _error(404, "not_found", "the bus has no file of this name" if c.rest
                          else _("Trace file not found"))
        if deleted:
            detail = f"{bus.label()}/{deleted[0]}" if one else \
                f"{bus.label()}: {len(deleted)} file(s): {', '.join(deleted)}"[:500]
            self._log(c, f"CAN trace file(s) deleted: {detail}")
            self._audit(c, "can_recording_delete", detail)

        def why(text: str) -> str:
            if c.rest:
                return text
            return {"being written": _("being written: stop its recording first"),
                    "being replayed": _("being replayed: stop the replay first")}.get(text, text)
        out: dict[str, Any] = {"id": bus.id, "deleted": deleted,
                               "failed": [{"name": n, "detail": why(w)} for n, w in failed]}
        # one file that could not be deleted (being written; Windows: open for a download)
        if one and failed:
            out = {"error": "conflict", "detail": why(failed[0][1]), **out}
            return JSONResponse(out, status_code=409)
        return JSONResponse(out)

    async def file_delete(self, request: Request, c: Caller) -> Response:
        """DELETE .../recordings/{name}: one of the bus's files (409: it is being
        written)."""
        return await self._delete(request, c, True)

    async def files_delete(self, request: Request, c: Caller) -> Response:
        """DELETE .../recordings: every file of the bus but those being written."""
        return await self._delete(request, c, False)

    # ------------------------------------------------------------ the flight recorder
    async def ring(self, request: Request, c: Caller) -> Response:
        """GET .../ring?format=&gzip=&start_ns=&end_ns=&last_s=&after_seq=&until_seq=&ids=
        &exclude=&errors=&rx=&tx=&python_can=&notes=: what the bus's ring buffer holds
        (that window, through that filter) as a log file to download. X-Frames, X-First-Seq,
        X-Last-Seq, X-Missing (frames that left the ring while it was read) say what it
        has."""
        from ...can.formats import FORMATS, FormatUnavailable
        from ...can.jobs import JobError
        from ...can.record import ExportSpec, bus_tag, export_ring
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        try:
            spec = ExportSpec.from_dict(export_query(request.query_params))
        except ValueError as e:
            return _error(400, "invalid_parameter", str(e) if c.rest else
                          _("Refused: {0}").format(e))
        except JobError as e:
            return _job_refused(c, e)
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        if CanRecordCalls._exports >= EXPORTS_MAX:
            return _error(409, "conflict", "other exports run now: try again in a moment"
                          if c.rest else _("Other exports run now: try again in a moment."),
                          reason="busy")
        spool: Any = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MEMORY)

        def work() -> dict[str, Any]:
            start_ns, end_ns = spec.start_ns, spec.end_ns
            if spec.last_s and not start_ns:
                start_ns = (end_ns or time.time_ns()) - int(spec.last_s * 1e9)
            return export_ring(hub, spool, spec.format, start_ns=start_ns, end_ns=end_ns,
                               after_seq=spec.after_seq, until_seq=spec.until_seq,
                               filt=spec.filter, gz=spec.gzip, tag=bus_tag(bus),
                               description=bus.label(), notes=spec.notes,
                               python_can=spec.python_can)

        CanRecordCalls._exports += 1
        try:
            result = await asyncio.to_thread(work)
        except FormatUnavailable as e:
            spool.close()
            return _job_refused(c, JobError("unavailable", str(e)))
        except (OSError, ValueError) as e:
            spool.close()
            return _error(500, "internal", f"the export failed: {e}" if c.rest else _(
                "The export failed: {0}").format(e))
        finally:
            CanRecordCalls._exports -= 1
        info = FORMATS[spec.format]
        name = (f"{_stem(bus)}-{spec.label}-{time.strftime('%Y%m%d-%H%M%S')}{info.extension}"
                + (".gz" if spec.gzip else ""))
        self._audit(c, "can_export", f"{bus.label()}: {spec.format}"
                    f"{' gzip' if spec.gzip else ''}, {result['frames']} frame(s)")
        return spooled_response(spool, name, "application/gzip" if spec.gzip else
                                info.media_type, head=request.method == "HEAD", headers={
                                    "X-Frames": str(result["frames"]),
                                    "X-First-Seq": str(result["first_seq"]),
                                    "X-Last-Seq": str(result["last_seq"]),
                                    "X-Missing": str(result["missing"])})

    async def save_export(self, request: Request, c: Caller) -> Response:
        """POST .../recordings {ExportSpec}: what the ring holds kept as a new file of the
        bus (an export job of the caller; the answer once it ended, 201, or after
        SAVE_WAIT_S while it goes on, 202)."""
        from ...can.jobs import JobError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        records = self._records()

        def start() -> Any:
            return records.export(bus.id, body, user=c.user, role=c.role, peer=c.ip)

        try:
            job = await asyncio.to_thread(start)
        except JobError as e:
            return _job_refused(c, e)
        done = await asyncio.to_thread(job.wait, SAVE_WAIT_S)
        status = await asyncio.to_thread(job.status)
        files = (status.get("result") or {}).get("files") or []
        self._log(c, f"CAN ring export on {bus.label()}: {', '.join(files) or job.id}")
        return JSONResponse(status, status_code=201 if done else 202)

    # ------------------------------------------------------------ captures
    async def captures(self, request: Request, c: Caller) -> Response:
        """GET .../captures: the bus's captures (armed, recording, and finished ones of
        the last hour), newest first."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        return JSONResponse({"id": bus.id, "captures": await asyncio.to_thread(
            self._bus_jobs, bus, "capture")})

    async def capture_start(self, request: Request, c: Caller) -> Response:
        """POST .../captures {CaptureSpec}: arms (or starts) a capture of the bus as the
        caller: its start and stop triggers, pre_s from the ring, post_s, limits, files."""
        from ...can.jobs import JobError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        records = self._records()

        def start() -> dict[str, Any]:
            job = records.capture(bus.id, body, user=c.user, role=c.role, peer=c.ip)
            return dict(job.status())

        try:
            status = await asyncio.to_thread(start)
        except JobError as e:
            return _job_refused(c, e)
        self._log(c, f"CAN capture {status['id']} on {bus.label()}: "
                     f"{(status.get('result') or {}).get('phase', '')}")
        return JSONResponse(status, status_code=201)

    async def capture_get(self, request: Request, c: Caller) -> Response:
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job = self._job_of(request, bus, "capture")
        if job is None:
            return self._no_job(c, "capture")
        return JSONResponse(await asyncio.to_thread(job.status))

    async def _capture_call(self, request: Request, c: Caller, what: str) -> Response:
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job = self._job_of(request, bus, "capture")
        if job is None:
            return self._no_job(c, "capture")
        if (deny := self._not_owner(c, job)) is not None:
            return deny
        detail: Any = ""
        if what == "fire" and await request.body():
            body, bad = await _json_body(request)
            if bad is not None or (bad := _object(body)) is not None:
                return bad
            detail = body.get("detail", "")
            if not isinstance(detail, str) or len(detail) > 200 or set(body) - {"detail"}:
                return _error(400, "validation", "{\"detail\": a text}" if c.rest
                              else _("A trigger takes a short text at most."))
        if job.finished:
            return JSONResponse(await asyncio.to_thread(job.status))
        if what == "fire":
            job.fire("external", detail, c.user)
            await asyncio.to_thread(job.wait, 0.5)
        else:
            job.stop(c.user)
            await asyncio.to_thread(job.wait, 5.0)
        self._log(c, f"CAN capture {job.id} on {bus.label()}: {what}")
        return JSONResponse(await asyncio.to_thread(job.status))

    async def capture_stop(self, request: Request, c: Caller) -> Response:
        """POST .../captures/{job}/stop: ends it now as done (what the ring has up to now is
        written first; its files stay)."""
        return await self._capture_call(request, c, "stop")

    async def capture_fire(self, request: Request, c: Caller) -> Response:
        """POST .../captures/{job}/fire {"detail"}: an external trigger: starts an armed
        capture, or ends a recording one that has a stop trigger (with its post time)."""
        return await self._capture_call(request, c, "fire")

    # ------------------------------------------------------------ replays
    async def replays(self, request: Request, c: Caller) -> Response:
        """GET .../replays: the bus's replays (running, and finished ones of the last
        hour), newest first."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        return JSONResponse({"id": bus.id, "replays": await asyncio.to_thread(
            self._bus_jobs, bus, "replay"), "upload_max": REPLAY_UPLOAD_MAX})

    async def replay_start(self, request: Request, c: Caller) -> Response:
        """POST .../replays: a replay into the bus as the caller, through its transmit
        policy. A JSON body {"file": a recording of the bus, ...ReplaySpec}, or any other
        body: the log file itself (?name=FILE, its extension tells the format with .gz,
        and the ReplaySpec as query parameters: speed, loops, start_s, end_s, ids, exclude,
        remap=123=456,..., bus, direction, gap_ms, loop_gap_ms, step, late_ms, format,
        max_age_ms), kept only while the replay runs."""
        from ... import storage
        from ...can.jobs import JobError
        from ...can.replay import ReplaySpec, discard_upload
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        records = self._records()
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype == "application/json":
            # (the route's limit is the log file's; a JSON body has every other call's)
            body, bad = await _small_json_body(request)
            if bad is not None or (bad := _object(body)) is not None:
                return bad
            name = body.pop("file", None)
            if not isinstance(name, str) or not name:
                return _error(400, "validation", "file: the name of one of the bus's "
                              "recordings (or send the log file itself as the body)" if c.rest
                              else _("Pick a recording of this bus, or a file of yours."))
            path = await asyncio.to_thread(records.file_path, bus.id, name)
            if path is None:
                return _error(404, "not_found", "the bus has no file of this name" if c.rest
                              else _("Trace file not found"))
            spec_d: dict[str, Any] = body
            shown, discard = name, False
        else:
            try:
                spec_d = replay_query(request.query_params)
            except ValueError as e:
                return _error(400, "invalid_parameter", str(e) if c.rest
                              else _("Refused: {0}").format(e))
            shown, discard = upload_name(request.query_params.get("name", "")), True
        try:
            spec = ReplaySpec.from_dict(spec_d)
        except JobError as e:
            return _job_refused(c, e)
        hub = self._hub(bus)
        if hub is None:       # (said before an upload is taken)
            return _stopped(c)
        if discard:
            length = request.headers.get("content-length", "")
            if length.isdigit() and int(length) > REPLAY_UPLOAD_MAX:
                return _error(413, "too_large", f"a log file is at most {REPLAY_UPLOAD_MAX >> 20} "
                              "MB" if c.rest else _("A log file is at most {0} MB.").format(
                                  REPLAY_UPLOAD_MAX >> 20))
            try:
                path = await asyncio.to_thread(records.upload_path, bus.id, shown)
            except OSError as e:
                return _error(500, "internal", f"the upload can't be kept: {e}" if c.rest
                              else _("The file can’t be kept on the server: {0}").format(e))
            try:
                size = await self._receive(request, path)
            except storage.LowSpace as e:
                await asyncio.to_thread(discard_upload, path)
                return _job_refused(c, JobError("low-space", str(e)))
            except BaseException:   # (over REPLAY_UPLOAD_MAX: 413; the client went away)
                await asyncio.to_thread(discard_upload, path)
                raise
            if not size:
                await asyncio.to_thread(discard_upload, path)
                return _error(400, "validation", "the log file is the body (or JSON with "
                              "\"file\")" if c.rest else _("Choose a log file first."))

        starter = self._starter(request, c)

        def start() -> dict[str, Any]:
            job = records.replay(bus.id, path, spec, user=c.user, role=c.role, peer=c.ip,
                                 name=shown, discard=discard)
            job.starter = starter
            return dict(job.status())

        try:
            status = await asyncio.to_thread(start)
        except JobError as e:
            return _job_refused(c, e)
        self._log(c, f"CAN replay {status['id']} on {bus.label()}: {shown}"
                     f"{' (uploaded)' if discard else ''}")
        return JSONResponse(status, status_code=201)

    @staticmethod
    async def _receive(request: Request, path: str) -> int:
        """The request's body streamed into a new file at `path` (in chunks, written in a
        worker thread; the free space looked at as it grows); its size."""
        from ... import storage
        folder = os.path.dirname(path)
        await asyncio.to_thread(storage.check_space, folder)
        fh = await asyncio.to_thread(open, path, "xb")
        size, since_check = 0, 0
        buf = bytearray()
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                buf += chunk
                if len(buf) >= _UPLOAD_CHUNK:
                    data, buf = bytes(buf), bytearray()
                    await asyncio.to_thread(fh.write, data)
                    size += len(data)
                    since_check += len(data)
                    if since_check >= _SPACE_EVERY:
                        since_check = 0
                        await asyncio.to_thread(storage.check_space, folder)
            if buf:
                await asyncio.to_thread(fh.write, bytes(buf))
                size += len(buf)
        finally:
            await asyncio.to_thread(fh.close)
        return size

    async def replay_history_start(self, request: Request, c: Caller) -> Response:
        """POST .../replays/history: a time range or a session of the bus's traffic history
        played into the bus as the caller (can/history_replay.py): the same job, transmit
        policy, locks and refusals as a file's replay, listed and controlled with them.
        JSON {"from", "to": ns since 1970 or RFC 3339, "session": a session of the history,
        ...the replay's settings but bus and format, "asap": as fast as the bus takes
        them}. Audited (can_history_replay) and noted in the history (replay-start)."""
        from ...can.history_replay import HistoryReplaySpec
        from ...can.jobs import JobError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        try:
            spec = HistoryReplaySpec.from_dict(body)
        except JobError as e:
            return _job_refused(c, e)
        if self._hub(bus) is None:
            return _stopped(c)
        records = self._records()

        starter = self._starter(request, c)

        def start() -> dict[str, Any]:
            job = records.history_replay(bus.id, spec, user=c.user, role=c.role, peer=c.ip)
            job.starter = starter
            return dict(job.status())

        from ...history import budget
        budget.follow()
        try:
            status = await asyncio.to_thread(start)
        except JobError as e:
            return _job_refused(c, e)
        shown = (status.get("result") or {}).get("file") or "history"
        self._log(c, f"CAN replay {status['id']} on {bus.label()}: {shown}")
        self._audit(c, "can_history_replay", f"{bus.label()}: {status['id']}, {shown}")
        return JSONResponse(status, status_code=201)

    async def replay_history_preview(self, request: Request, c: Caller) -> Response:
        """GET .../replays/history/preview?from=&to=&session=&direction=&ids=&exclude=: what
        a replay of that part of the bus's traffic history would send (frames, rx / tx,
        first and last time, duration, the most frequent identifiers), counted for at most
        a few seconds (complete: false when it stopped there)."""
        from ...can.history_replay import HistoryReplaySpec
        from ...can.jobs import JobError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        try:
            spec = HistoryReplaySpec.from_dict(history_replay_query(request.query_params))
        except ValueError as e:
            return _error(400, "invalid_parameter", str(e) if c.rest
                          else _("Refused: {0}").format(e))
        except JobError as e:
            return _job_refused(c, e)
        records = self._records()
        from ...history import budget
        budget.follow()
        try:
            found = await asyncio.to_thread(records.history_preview, bus.id, spec)
        except JobError as e:
            return _job_refused(c, e)
        return JSONResponse({"id": bus.id, **found})

    async def replay_get(self, request: Request, c: Caller) -> Response:
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job = self._job_of(request, bus, "replay")
        if job is None:
            return self._no_job(c, "replay")
        return JSONResponse(await asyncio.to_thread(job.status))

    async def _replay_call(self, request: Request, c: Caller, what: str) -> Response:
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job = self._job_of(request, bus, "replay")
        if job is None:
            return self._no_job(c, "replay")
        if (deny := self._not_owner(c, job)) is not None:
            return deny
        body: dict[str, Any] = {}
        if what in ("step", "step-mode") and await request.body():
            got, bad = await _json_body(request)
            if bad is not None or (bad := _object(got)) is not None:
                return bad
            body = got
        if what == "step":
            count = body.get("count", 1)
            if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10000 \
                    or set(body) - {"count"}:
                return _error(400, "validation", "{\"count\": 1 to 10000}" if c.rest
                              else _("Send 1 to 10000 frames at a step."))
        elif what == "step-mode":
            on = body.get("on")
            if not isinstance(on, bool) or set(body) - {"on"}:
                return _error(400, "validation", "{\"on\": true or false}" if c.rest
                              else _("Step mode is on or off."))
        if not job.finished:
            if what == "pause":
                job.pause()
            elif what == "resume":
                job.resume()
            elif what == "step":
                job.step(body.get("count", 1))
            elif what == "step-mode":
                job.set_step(bool(body["on"]))
            else:
                job.stop(c.user)
                await asyncio.to_thread(job.wait, 5.0)
            if what in ("pause", "stop"):
                self._log(c, f"CAN replay {job.id} on {bus.label()}: {what}")
        return JSONResponse(await asyncio.to_thread(job.status))

    async def replay_pause(self, request: Request, c: Caller) -> Response:
        """POST .../replays/{job}/pause: holds it (step sends frames while it is paused)."""
        return await self._replay_call(request, c, "pause")

    async def replay_resume(self, request: Request, c: Caller) -> Response:
        """POST .../replays/{job}/resume: goes on with the file's times from here."""
        return await self._replay_call(request, c, "resume")

    async def replay_step(self, request: Request, c: Caller) -> Response:
        """POST .../replays/{job}/step {"count": n}: the next n frames now (in step mode or
        while paused)."""
        return await self._replay_call(request, c, "step")

    async def replay_step_mode(self, request: Request, c: Caller) -> Response:
        """POST .../replays/{job}/step-mode {"on": bool}: frames only on step, or the file's
        times again from the next frame."""
        return await self._replay_call(request, c, "step-mode")

    async def replay_stop(self, request: Request, c: Caller) -> Response:
        """POST .../replays/{job}/stop: ends it (what is not sent yet is dropped)."""
        return await self._replay_call(request, c, "stop")

    # ------------------------------------------------------------ timelines
    def _timeline_of(self, request: Request) -> Any:
        job = self._records().job(request.path_params["job"])
        return job if job is not None and job.kind == "timeline" else None

    def _labels(self, status: dict[str, Any]) -> dict[str, str]:
        cfg = self.state.config
        out: dict[str, str] = {}
        for bid in status.get("buses") or []:
            bus = cfg.get_can_bus(bid)
            out[f"can:{bid}"] = bus.label() if bus is not None else bid
        for mid in status.get("mappings") or []:
            m = cfg.get_mapping(mid)
            out[f"serial:{mid}"] = m.name if m is not None else mid
        return out

    def _timeline_view(self, job: Any) -> dict[str, Any]:
        status = dict(job.status())
        status["labels"] = self._labels(status)
        return status

    def _sources(self) -> dict[str, Any]:
        cfg = self.state.config
        return {"buses": [{"id": b.id, "name": b.label(),
                           "running": self.state.can.hub(b.id) is not None}
                          for b in cfg.can_buses],
                "mappings": [{"id": m.id, "name": m.name, "enabled": m.enabled is True}
                             for m in cfg.mappings]}

    async def timelines(self, request: Request, c: Caller) -> Response:
        """GET /timelines: the timelines (running, and the last finished ones, whose items
        stay readable), newest first, and the buses and mappings a timeline can take."""
        records = self._records()

        def read() -> list[dict[str, Any]]:
            return sorted((self._timeline_view(j) for j in records.timeline_jobs()),
                          key=lambda s: -s["created"])

        return JSONResponse({"timelines": await asyncio.to_thread(read),
                             "sources": self._sources()})

    async def timeline_start(self, request: Request, c: Caller) -> Response:
        """POST /timelines {TimelineSpec}: CAN buses and serial mappings on one time line,
        with cross triggers (rules), as the caller."""
        from ...can.jobs import JobError
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        records = self._records()

        def start() -> dict[str, Any]:
            return self._timeline_view(records.timeline(body, user=c.user, role=c.role,
                                                         peer=c.ip))

        try:
            view = await asyncio.to_thread(start)
        except JobError as e:
            return _job_refused(c, e)
        detail = (f"{view['id']}: buses {', '.join(view['buses']) or '-'}, mappings "
                  f"{', '.join(view['mappings']) or '-'}, "
                  f"{len((view.get('params') or {}).get('rules') or [])} rule(s)")
        self._log(c, f"CAN timeline started: {detail}")
        self._audit(c, "can_timeline_start", detail)
        return JSONResponse(view, status_code=201)

    async def timeline_get(self, request: Request, c: Caller) -> Response:
        job = self._timeline_of(request)
        if job is None:
            return self._no_job(c, "timeline")
        return JSONResponse(await asyncio.to_thread(self._timeline_view, job))

    async def timeline_stop(self, request: Request, c: Caller) -> Response:
        """POST /timelines/{job}/stop: ends it (done); what it holds stays readable."""
        job = self._timeline_of(request)
        if job is None:
            return self._no_job(c, "timeline")
        if (deny := self._not_owner(c, job)) is not None:
            return deny
        if not job.finished:
            job.stop(c.user)
            await asyncio.to_thread(job.wait, 3.0)
            self._log(c, f"CAN timeline stopped: {job.id}")
            self._audit(c, "can_timeline_stop", job.id)
        return JSONResponse(await asyncio.to_thread(self._timeline_view, job))

    async def timeline_delete(self, request: Request, c: Caller) -> Response:
        """DELETE /timelines/{job}: ends it and lets go of what it holds."""
        from ...can.jobs import JobError
        job = self._timeline_of(request)
        if job is None:
            return self._no_job(c, "timeline")
        if (deny := self._not_owner(c, job)) is not None:
            return deny
        try:
            await asyncio.to_thread(self._records().forget_timeline, job.id, user=c.user,
                                    role=c.role)
        except JobError as e:
            return _job_refused(c, e)
        await asyncio.to_thread(job.wait, 3.0)
        self._audit(c, "can_timeline_delete", job.id)
        return JSONResponse({"deleted": job.id})

    def _decoder(self, bid: str) -> Any:
        extras = self.state.can.extras(bid)
        sig = getattr(extras, "signals", None)
        return sig if sig is not None and len(sig.index) else None

    def _decorate(self, items: list[dict[str, Any]]) -> None:
        """A CAN row of a bus with a database gets `decoded`: its message and the first of
        its signals' values, in a few words."""
        from ...can.signals import unpack
        from .can_tools import _choice, _json
        decoders: dict[str, Any] = {}
        for it in items:
            src = it.get("source", "")
            if it.get("kind") != "frame" or not src.startswith("can:") or it.get("err") \
                    or it.get("rtr"):
                continue
            bid = src[4:]
            if bid not in decoders:
                decoders[bid] = self._decoder(bid)
            sig = decoders[bid]
            if sig is None:
                continue
            try:
                can_id = parse_id(it.get("id", ""))
                data = bytes.fromhex(it.get("data", ""))
            except ValueError:
                continue
            msg = sig.index.find(can_id & ~CAN_RTR_FLAG & ~CAN_ERR_FLAG)
            if msg is None:
                continue
            parts = []
            for s, raw, value in unpack(msg, data)[:_DECODED_SIGNALS]:
                text = _choice(s, raw)
                shown = text if text is not None else _json(value)
                if isinstance(shown, float):
                    shown = f"{shown:g}"
                parts.append(f"{s.name}={shown}{(' ' + s.unit) if s.unit and text is None else ''}")
            it["decoded"] = msg.name + (": " + ", ".join(parts) if parts else "")

    async def timeline_items(self, request: Request, c: Caller) -> Response:
        """GET /timelines/{job}/items?after=SEQ&limit=N&sources=can:ID,serial:ID: its items
        after SEQ, oldest first (first_seq > after + 1: some went for its memory bound
        meanwhile); a CAN row of a bus with a database is decoded briefly (`decoded`)."""
        job = self._timeline_of(request)
        if job is None:
            return self._no_job(c, "timeline")
        q = request.query_params
        try:
            after = int(q.get("after", "0") or 0)
            limit = int(q.get("limit", str(ITEMS_DEFAULT)) or ITEMS_DEFAULT)
        except ValueError:
            after = limit = -1
        if after < 0 or not 1 <= limit <= ITEMS_MAX:
            return _error(400, "invalid_parameter", f"after: a sequence number (0 or more); "
                          f"limit: 1 to {ITEMS_MAX}" if c.rest else _(
                              "after must be a sequence number and limit 1 to {0}.").format(
                              ITEMS_MAX))
        sources = [s for s in q.get("sources", "").split(",") if s] or None

        def read() -> dict[str, Any]:
            out = dict(job.items(after, limit, sources))
            self._decorate(out["items"])
            out["state"] = job.state
            return out

        return JSONResponse({"id": job.id, **await asyncio.to_thread(read)})

    async def timeline_export(self, request: Request, c: Caller) -> Response:
        """GET /timelines/{job}/export?format=text|csv|json&start_ns=&end_ns=&sources=: a
        window of the time line as a file."""
        from ...can.jobs import JobError
        from ...can.timeline import EXPORT_FORMATS
        job = self._timeline_of(request)
        if job is None:
            return self._no_job(c, "timeline")
        q = request.query_params
        fmt = q.get("format", "text")
        try:
            start_ns = int(q.get("start_ns", "0") or 0)
            end_ns = int(q.get("end_ns", "0") or 0)
        except ValueError:
            start_ns = end_ns = -1
        if fmt not in EXPORT_FORMATS or start_ns < 0 or end_ns < 0:
            return _error(400, "invalid_parameter", "format: text, csv or json; start_ns, "
                          "end_ns: ns since the epoch" if c.rest else
                          _("Pick one of the formats offered."))
        sources = [s for s in q.get("sources", "").split(",") if s] or None
        if CanRecordCalls._exports >= EXPORTS_MAX:
            return _error(409, "conflict", "other exports run now: try again in a moment"
                          if c.rest else _("Other exports run now: try again in a moment."),
                          reason="busy")
        spool: Any = tempfile.SpooledTemporaryFile(max_size=_SPOOL_MEMORY)
        CanRecordCalls._exports += 1
        try:
            count = await asyncio.to_thread(job.export, spool, fmt, start_ns=start_ns,
                                            end_ns=end_ns, sources=sources)
        except JobError as e:
            spool.close()
            return _job_refused(c, e)
        finally:
            CanRecordCalls._exports -= 1
        ext, media = {"text": (".txt", "text/plain; charset=utf-8"),
                      "csv": (".csv", "text/csv; charset=utf-8"),
                      "json": (".json", "application/json")}[fmt]
        label = _NAME_CHARS.sub("_", job.spec.label).strip("._-") or "timeline"
        name = f"{label}-{job.id}-{time.strftime('%Y%m%d-%H%M%S')}{ext}"
        self._audit(c, "can_timeline_export", f"{job.id}: {fmt}, {count} item(s)")
        return spooled_response(spool, name, media, head=request.method == "HEAD",
                                headers={"X-Items": str(count)})


# ---------------------------------------------------------------- the routes
# (method, path under the base, the role it needs, CanRecordCalls method, body limit or 0
# for the application's): both route sets, after routes/can_tools.py's TOOL_CALLS
RECORD_CALLS: tuple[tuple[str, str, str, str, int], ...] = (
    ("GET", "/buses/{bid}/recordings", "viewer", "files", 0),
    ("POST", "/buses/{bid}/recordings", "operator", "save_export", 0),
    ("DELETE", "/buses/{bid}/recordings", "operator", "files_delete", 0),
    ("GET", "/buses/{bid}/recordings/{name}", "viewer", "file_get", 0),
    ("DELETE", "/buses/{bid}/recordings/{name}", "operator", "file_delete", 0),
    ("GET", "/buses/{bid}/ring", "viewer", "ring", 0),
    ("GET", "/buses/{bid}/captures", "viewer", "captures", 0),
    ("POST", "/buses/{bid}/captures", "operator", "capture_start", 0),
    ("GET", "/buses/{bid}/captures/{job}", "viewer", "capture_get", 0),
    ("POST", "/buses/{bid}/captures/{job}/stop", "operator", "capture_stop", 0),
    ("POST", "/buses/{bid}/captures/{job}/fire", "operator", "capture_fire", 0),
    ("GET", "/buses/{bid}/replays", "viewer", "replays", 0),
    ("POST", "/buses/{bid}/replays", "operator", "replay_start", REPLAY_UPLOAD_MAX),
    ("POST", "/buses/{bid}/replays/history", "operator", "replay_history_start", 0),
    ("GET", "/buses/{bid}/replays/history/preview", "operator", "replay_history_preview", 0),
    ("GET", "/buses/{bid}/replays/{job}", "viewer", "replay_get", 0),
    ("POST", "/buses/{bid}/replays/{job}/pause", "operator", "replay_pause", 0),
    ("POST", "/buses/{bid}/replays/{job}/resume", "operator", "replay_resume", 0),
    ("POST", "/buses/{bid}/replays/{job}/step", "operator", "replay_step", 0),
    ("POST", "/buses/{bid}/replays/{job}/step-mode", "operator", "replay_step_mode", 0),
    ("POST", "/buses/{bid}/replays/{job}/stop", "operator", "replay_stop", 0),
    ("GET", "/timelines", "operator", "timelines", 0),
    ("POST", "/timelines", "operator", "timeline_start", 0),
    ("GET", "/timelines/{job}", "operator", "timeline_get", 0),
    ("DELETE", "/timelines/{job}", "operator", "timeline_delete", 0),
    ("POST", "/timelines/{job}/stop", "operator", "timeline_stop", 0),
    ("GET", "/timelines/{job}/items", "operator", "timeline_items", 0),
    ("GET", "/timelines/{job}/export", "operator", "timeline_export", 0),
)


# ---------------------------------------------------------------- the timeline's page
def page_routes(ctx: Ctx) -> list[BaseRoute]:
    """GET /can/timeline: the serial + CAN timeline (operators: it shows what is sent to a
    serial device too). Before can_pages' /can/{bid}."""
    state = ctx.state

    async def timeline_page(request: Request) -> Response:
        if deny := ctx.require_role(request, "operator"):
            return deny
        from .can import caller_of_session
        caller = caller_of_session(request)
        return ctx.render(request, "can_timeline.html", buses=list(state.config.can_buses),
                          mappings=list(state.config.mappings),
                          me=caller.user if caller is not None else "",
                          is_admin=has_role(current_user(request), "admin"),
                          can_operate=True)

    return [Route("/can/timeline", timeline_page)]
