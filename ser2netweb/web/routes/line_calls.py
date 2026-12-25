"""REST calls that act on one mapping's serial line (3.13.0), under /api/v1/mappings/{mid}:

  GET  /lines     DTR and RTS as they stand (any token)
  POST /break     a serial BREAK of a chosen length, repeated, or with a Linux SysRq key
  POST /lines     switch them, play a pulse, a named line action or a pattern
                  (linesteps.py), and with capture_s answer what the device sent then

Changes need an operator or admin token (GuardMiddleware refuses a viewer's); they are
audited as api_mapping_... and recorded in the line's traffic history in the token's name.
A call whose client hangs up ends (while_connected). The console's own calls are in
routes/console.py."""
from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import AsyncIterator, Coroutine
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from starlette.responses import JSONResponse, Response

from ... import asyncwait, linesteps
from ...config import BREAK_RANGE_MS, MappingConfig, console_encoding, line_action
from ...engine.bridge import LineRefused, MappingRunner
from ...linesteps import LineStep
from ...sequences.jobs import BREAK_REPEAT_MAX_S, JobRefused, is_sysrq
from ...sequences.port import PORT_OPEN_WAIT_S, unsupported_code
from .common import acting_user
from .console_seq import _error, _json, who_of_token

if TYPE_CHECKING:
    from starlette.requests import Request
    from starlette.routing import Route

    from ...state import AppState

T = TypeVar("T")
BODY_MAX = 256 * 1024
CAPTURE_MAX_S = 30.0
CAPTURE_MAX_BYTES = 64 * 1024
CALLS_MAX = 32          # calls waiting on a device at once, all mappings together
SYSRQ_WAIT_S = 10.0     # for a BREAK and its SysRq key to go out
GONE_POLL_S = 0.25      # how often a waiting call looks whether its client hung up


class Hung(Exception):
    """The client went away (nobody reads the answer)."""


async def while_connected(request: Request, work: Coroutine[Any, Any, T]) -> T:
    """`work`, cancelled (and waited for) once the client hung up: raises Hung."""
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=GONE_POLL_S)
            if not task.done() and await request.is_disconnected():
                raise Hung
        return task.result()
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


class Tap:
    """What the device sends while it is open (runner.add_monitor: an open-on-connect port
    opens for it), at most `limit` bytes; more are counted (`dropped`)."""

    def __init__(self, limit: int = 0) -> None:
        self.limit, self.data, self.dropped = limit, bytearray(), 0
        self.ended = asyncio.Event()   # the mapping stopped

    def feed(self, data: bytes) -> None:
        room = self.limit - len(self.data)
        self.data += data[:max(0, room)]
        self.dropped += max(0, len(data) - max(0, room))

    def close(self) -> None:
        self.ended.set()


@contextlib.asynccontextmanager
async def tapped(runner: MappingRunner, limit: int = 0) -> AsyncIterator[Tap]:
    tap = Tap(limit)
    runner.add_monitor(tap)
    try:
        if runner.on_demand:   # (open on connect: opened for this call)
            await runner.port_open(PORT_OPEN_WAIT_S)
        yield tap
    finally:
        runner.discard_monitor(tap)


def reply_view(data: bytes, encoding: str) -> dict[str, str]:
    """Bytes of the device in the three forms the answers have."""
    return {"hex": data.hex(" "), "base64": base64.b64encode(data).decode("ascii"),
            "text": data.decode(encoding, "replace")}


def number(body: dict[str, Any], key: str, low: float, high: float, default: float) -> float:
    """body[key] from low to high; ValueError says what is wrong."""
    value = body.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f"{key} must be a number from {low:g} to {high:g}")
    return value


class LineCalls:
    def __init__(self, state: AppState) -> None:
        self.state = state
        self.waiting = 0

    def _target(self, request: Request
                ) -> tuple[Optional[MappingConfig], Any, Optional[Response]]:
        """(mapping, runner, None), or the refusal."""
        mid = request.path_params["mid"]
        mapping = self.state.config.get_mapping(mid)
        runner = self.state.supervisor.get_runner(mid)
        if mapping is None:
            return None, None, _error(404, "not_found")
        code, text = unsupported_code(mapping, runner)
        if code:
            return None, None, _error(409, "unsupported", text, reason=code)
        return mapping, runner, None

    def _audit(self, request: Request, what: str, detail: str) -> None:
        who = who_of_token(request)
        self.state.audit(who.ip, f"api_{what}", detail, user=who.label)

    @contextlib.contextmanager
    def _counted(self) -> Any:
        self.waiting += 1
        try:
            yield
        finally:
            self.waiting -= 1

    # ---------------- DTR / RTS
    async def lines_get(self, request: Request) -> Response:
        mid = request.path_params["mid"]
        mapping = self.state.config.get_mapping(mid)
        if mapping is None:
            return _error(404, "not_found")
        runner = self.state.supervisor.get_runner(mid)
        open_ = isinstance(runner, MappingRunner) and runner.serial_instance is not None
        lines = runner.lines() if isinstance(runner, MappingRunner) else {"dtr": None, "rts": None}
        return JSONResponse({**lines, "open": open_,
                             "actions": [a.name for a in mapping.options.line_actions]})

    @staticmethod
    def _steps(mapping: MappingConfig, body: dict[str, Any], now: dict[str, Optional[bool]]
               ) -> tuple[list[LineStep], str]:
        """What the body asks for: (steps, the action's name or ""). ValueError: what is
        wrong with it; KeyError: no such action."""
        ways = [k for k in ("action", "pulse", "steps") if body.get(k) is not None]
        if any(body.get(k) is not None for k in ("dtr", "rts")):
            ways.append("dtr / rts")
        if len(ways) != 1:
            raise ValueError("give dtr and / or rts (true or false), or one of pulse, action "
                             "and steps")
        unknown = sorted(set(body) - {"action", "pulse", "steps", "dtr", "rts", "ms",
                                      "capture_s"})
        if unknown:
            raise ValueError(f"unknown fields: {', '.join(unknown)}")
        if body.get("ms") is not None and ways != ["pulse"]:
            raise ValueError("ms goes with pulse")
        if ways == ["action"]:
            action = line_action(mapping.options, str(body["action"]))
            if action is None:
                raise KeyError(str(body["action"]))
            return linesteps.parse(action.steps), action.name
        if ways == ["steps"]:
            return linesteps.parse(body["steps"]), ""
        if ways == ["pulse"]:
            line = body["pulse"]
            if line not in ("dtr", "rts"):
                raise ValueError("pulse must be dtr or rts")
            ms = int(number(body, "ms", 1, linesteps.TOTAL_MAX_MS, linesteps.PULSE_MS))
            on = not now[line]   # (the other state for a while, then as it was)
            return [LineStep(**{line: on}, ms=ms), LineStep(**{line: not on})], ""
        for key in ("dtr", "rts"):
            if body.get(key) is not None and not isinstance(body[key], bool):
                raise ValueError(f"{key} must be true or false")
        return [LineStep(body.get("dtr"), body.get("rts"))], ""

    async def lines_post(self, request: Request) -> Response:
        body, bad = await _json(request)
        if bad is not None:
            return bad
        mapping, runner, bad = self._target(request)
        if bad is not None or mapping is None:
            return bad or _error(404, "not_found")
        try:
            seconds = number(body, "capture_s", 0, CAPTURE_MAX_S, 0)
        except ValueError as e:
            return _error(400, "validation", str(e))
        if self.waiting >= CALLS_MAX:
            return _error(429, "limit", f"{CALLS_MAX} calls wait for a device already")
        who = who_of_token(request)

        async def play() -> Response:
            async with tapped(runner, CAPTURE_MAX_BYTES if seconds else 0) as tap:
                try:
                    steps, action = self._steps(mapping, body, runner.lines())
                except KeyError as e:
                    return _error(404, "no_action", f"the mapping has no line action {e}")
                except ValueError as e:
                    return _error(400, "validation", str(e))
                try:
                    await runner.play_lines(steps, f"REST API, {who.label}",
                                            user=acting_user(request), action=action)
                except LineRefused as e:
                    held = runner.writer_hold
                    return busy(held) if e.code == "busy" and held is not None \
                        else _error(409, e.code, str(e))
                self._audit(request, "mapping_lines",
                            f"{mapping.name}: {action or linesteps.to_text(steps)}")
                out: dict[str, Any] = {}
                if seconds:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncwait.wait_for(tap.ended.wait(), seconds)
                    data = bytes(tap.data)
                    out["captured"] = {**reply_view(data, console_encoding(mapping.options)),
                                       "bytes": len(data), "dropped": tap.dropped}
                return JSONResponse({**runner.lines(), "action": action or None, **out})
        try:
            with self._counted():
                return await while_connected(request, play())
        except Hung:
            return _error(499, "client_closed")


    # ---------------- serial BREAK
    async def break_post(self, request: Request) -> Response:
        raw = await request.body()
        body: dict[str, Any] = {}
        if raw.strip():   # (no body: one BREAK of the mapping's length)
            body, bad = await _json(request)
            if bad is not None:
                return bad
        mapping, runner, bad = self._target(request)
        if bad is not None or mapping is None:
            return bad or _error(404, "not_found")
        try:
            if unknown := sorted(set(body) - {"ms", "repeat_for_s", "sysrq"}):
                raise ValueError(f"unknown fields: {', '.join(unknown)}")
            low, high = BREAK_RANGE_MS
            ms = int(number(body, "ms", low, high, 0))
            repeat = number(body, "repeat_for_s", 1, BREAK_REPEAT_MAX_S, 0)
            key = body.get("sysrq")
            if key is not None and not is_sysrq(key):
                raise ValueError("sysrq must be one lower-case letter or digit")
            if key is not None and repeat:
                raise ValueError("give repeat_for_s or sysrq, not both")
        except ValueError as e:
            return _error(400, "validation", str(e))
        who, jobs = who_of_token(request), self.state.sequences
        try:
            if repeat:
                job = jobs.start_break(mapping.id, who, ms=ms, repeat_for_s=repeat)
                self._audit(request, "mapping_break",
                            f"{mapping.name} (repeated for {repeat:g} s, job {job.id})")
                return JSONResponse({"job": job.status()}, status_code=202)
            if key is not None:
                job = await jobs.start_sysrq(mapping.id, key, who, ms=ms)
                self._audit(request, "mapping_break", f"{mapping.name} (SysRq {key}, job {job.id})")
                ended = await jobs.wait(job, SYSRQ_WAIT_S)
                if job.state == "failed":
                    return _error(409, str(job.result.get("reason") or "failed"),
                                  str(job.result.get("detail") or ""), job=job.id)
                return JSONResponse({"job": job.status()}, status_code=200 if ended else 202)
        except JobRefused as e:
            return refusal(e)
        if self.waiting >= CALLS_MAX:
            return _error(429, "limit", f"{CALLS_MAX} calls wait for a device already")

        async def send() -> Response:
            async with tapped(runner):
                if not await runner.send_break(f"REST API, {who.label}",
                                               user=acting_user(request), ms=ms or None):
                    if (held := runner.writer_hold) is not None:
                        return busy(held)
                    return _error(409, "port", "no serial BREAK was sent: the serial port is not "
                                               "open, or it can't send one")
            length = ms or mapping.options.break_ms
            self._audit(request, "mapping_break", f"{mapping.name} ({length} ms)")
            return JSONResponse({"sent": True, "ms": length})
        with self._counted():
            return await send()


def busy(held: Any) -> Response:
    """409 busy: the job that holds the port."""
    return _error(409, "busy", f"{held.label} holds the serial port",
                  **({"job": held.job} if held.job else {}))


def refusal(e: JobRefused) -> Response:
    """A job that was not started, as POST /console/run answers it."""
    status = {"not_found": 404, "invalid": 400, "limit": 429}.get(e.code, 409)
    return _error(status, e.code, str(e), **({"reason": e.why} if e.why else {}),
                  **({"job": e.job} if e.job else {}))


# ---------------------------------------------------------------- the routes
CALLS: tuple[tuple[str, str, str], ...] = (
    ("GET", "/lines", "lines_get"),
    ("POST", "/lines", "lines_post"),
    ("POST", "/break", "break_post"),
)


def api_routes(state: AppState) -> list[Route]:
    """The calls under /api/v1/mappings/{mid} (before its catch-all POST .../{action})."""
    from ..starlette_compat import Route as LimitedRoute
    calls = LineCalls(state)
    return [LimitedRoute("/api/v1/mappings/{mid}" + path, getattr(calls, name),
                         methods=[method], max_body_size=BODY_MAX if method == "POST" else None)
            for method, path, name in CALLS]


# ---------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    line = {"type": "boolean", "nullable": True,
            "description": "asserted (null: the port is closed or has no such line)"}
    data = {"type": "object", "properties": {
        "hex": {"type": "string"}, "base64": {"type": "string"},
        "text": {"type": "string", "description": "decoded with the mapping's "
                                                  "console_encoding"},
        "bytes": {"type": "integer"},
        "dropped": {"type": "integer", "description": "bytes past the first 64 KB"}}}
    return {
        "Break": {"type": "object", "properties": {
            "ms": {"type": "integer", "minimum": BREAK_RANGE_MS[0], "maximum": BREAK_RANGE_MS[1],
                   "description": "its length (default: the mapping's options.break_ms)"},
            "repeat_for_s": {"type": "number", "minimum": 1, "maximum": BREAK_REPEAT_MAX_S,
                             "description": "one every second (a longer one: with half a "
                                            "second between) for this long, as a job"},
            "sysrq": {"type": "string", "example": "s",
                      "description": "then this Linux SysRq key, nothing between them "
                                     "(not with repeat_for_s)"}}},
        "BreakSent": {"type": "object", "properties": {
            "sent": {"type": "boolean"}, "ms": {"type": "integer"},
            "job": {"$ref": "#/components/schemas/ConsoleJob"}},
            "description": "sent and ms; with repeat_for_s or sysrq: job"},
        "Lines": {"type": "object", "properties": {
            "dtr": line, "rts": line,
            "open": {"type": "boolean", "description": "GET: the serial port is open"},
            "actions": {"type": "array", "items": {"type": "string"},
                        "description": "GET: the mapping's line actions"},
            "action": {"type": "string", "nullable": True,
                       "description": "POST: the action played"},
            "captured": {**data, "description": "POST with capture_s: what the device sent "
                                                "from the first change on"}}},
        "LinesChange": {"type": "object", "description": "dtr and / or rts, or one of pulse, "
                                                         "action, steps", "properties": {
            "dtr": {"type": "boolean"}, "rts": {"type": "boolean"},
            "pulse": {"type": "string", "enum": ["dtr", "rts"],
                      "description": "the line's other state for ms, then back"},
            "ms": {"type": "integer", "minimum": 1, "maximum": linesteps.TOTAL_MAX_MS,
                   "default": linesteps.PULSE_MS},
            "action": {"type": "string", "description": "one of options.line_actions"},
            "steps": {"type": "string", "example": "dtr off, rts on, 100 ms, rts off",
                      "description": "a pattern, as in options.line_actions"},
            "capture_s": {"type": "number", "minimum": 0, "maximum": CAPTURE_MAX_S,
                          "description": "wait this long after the change and answer what "
                                         "the device sent"}}}}


def openapi_paths(op: Any) -> dict[str, Any]:
    mid = {"name": "mid", "in": "path", "required": True, "schema": {"type": "string"}}

    def body(schema: str) -> dict[str, Any]:
        return {"required": True, "content": {"application/json": {
            "schema": {"$ref": f"#/components/schemas/{schema}"}}}}
    return {
        "/mappings/{mid}/break": {
            "parameters": [mid],
            "post": op("Send a serial BREAK, also repeated or with a Linux SysRq key",
                       ("200", "BreakSent", "sent (202: the job of a repeated one runs; POST "
                                            "/console/jobs/{jid}/stop ends it)"),
                       "BadRequest", "NotFound", "Conflict", write=True,
                       body={**body("Break"), "required": False},
                       description="No body: one BREAK of the mapping's length. SysRq b, c, "
                                   "e, i and o restart, crash or empty the machine at once: "
                                   "nothing asks first. 409: unsupported (`reason`), busy "
                                   "(`job`), port (not open, or it can't send one); 429 "
                                   "limit. API feature `break`.")},
        "/mappings/{mid}/lines": {
            "parameters": [mid],
            "get": op("The serial port's DTR and RTS lines", ("200", "Lines", "as they stand"),
                      "NotFound", description="API feature `lines`."),
            "post": op("Switch DTR / RTS, or play a pulse or a reset pattern",
                       ("200", "Lines", "the lines after it"), "BadRequest", "NotFound",
                       "Conflict", write=True, body=body("LinesChange"),
                       description="Many boards reset when these lines change. 409: "
                                   "unsupported (`reason`: kind, modbus, read_only, "
                                   "stopped), busy (a job holds the port: `job`), port (not "
                                   "open), no_lines (the port has none, such as a PTY), "
                                   "in_use (flow control or RS-485 drives the line), rfc2217 "
                                   "(a connected RFC 2217 client sets them); 404 no_action. "
                                   "429 limit. API feature `lines`.")},
    }
