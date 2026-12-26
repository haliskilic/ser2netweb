"""REST calls that act on one mapping's serial line (3.13.0), under /api/v1/mappings/{mid}:

  GET  /lines     DTR and RTS as they stand (any token)
  POST /break     a serial BREAK of a chosen length, repeated, or with a Linux SysRq key
  POST /exchange  bytes to the device and its answer in one call (sequences/exchange.py)
  POST /lines     switch them, play a pulse, a named line action or a pattern
                  (linesteps.py), and with capture_s answer what the device sent then

Changes need an operator or admin token, or an assistant token whose line this is (routes/device.py
asks the desk; GuardMiddleware refuses a viewer's); they are
audited as api_mapping_... and recorded in the line's traffic history in the token's name.
A call whose client hangs up ends (while_connected). The console's own calls are in
routes/console.py."""
from __future__ import annotations

import asyncio
import base64
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from starlette.responses import JSONResponse, Response

from ... import asyncwait, aitokens, linesteps
from ...config import (BREAK_RANGE_MS, MappingConfig, console_encoding, line_action,
                       poll_bytes)
from ...desk import Action, Fate, Refused
from ...engine.bridge import LineRefused, MappingRunner
from ...linesteps import LineStep, Pulse
from ...sequences import exchange as ex
from ...sequences.engine import LinkError
from ...sequences.jobs import BREAK_REPEAT_MAX_S, JobRefused, is_sysrq
from ...sequences.model import LINE_ENDINGS, hex_bytes
from ...sequences.pieces import Pieces
from ...sequences.port import (PORT_OPEN_WAIT_S, Busy, Gone, frame_seconds,
                               unsupported_code)
from ...sequences.regexwork import POOL as REGEX_POOL
from ...sequences.regexwork import RegexInvalid, RegexTimeout, RegexUnavailable
from . import device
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
SENDING_MAX_S = 60.0    # what the bytes of an assistant token's exchange may take on the line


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
    def _steps(mapping: MappingConfig, body: dict[str, Any]
               ) -> tuple[list[LineStep] | Pulse, str]:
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
            return Pulse(line, ms), ""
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
            steps, action = self._steps(mapping, body)
        except KeyError as e:
            return _error(404, "no_action", f"the mapping has no line action {e}")
        except ValueError as e:
            return _error(400, "validation", str(e))
        if self.waiting >= CALLS_MAX:
            return _error(429, "limit", f"{CALLS_MAX} calls wait for a device already")
        who, line = who_of_token(request), f"m-{mapping.id}"
        pattern = f"pulse {steps.line} {steps.ms} ms" if isinstance(steps, Pulse) \
            else linesteps.to_text(steps)
        shown = action or pattern
        if no := await device.permit(request, self.state, line, Action(
                aitokens.CONTROL, f"switch DTR / RTS: {shown}", detail=pattern)):
            return no
        mapping, runner, bad = self._target(request)   # (a person may have been waited for)
        if bad is not None or mapping is None:
            return bad or _error(404, "not_found")
        encoding, name = console_encoding(mapping.options), mapping.name

        def on_switched() -> None:
            device.went(request)
            self._audit(request, "mapping_lines", f"{name}: {shown}")

        async def play() -> Response:
            async with tapped(runner, CAPTURE_MAX_BYTES if seconds else 0) as tap:
                try:
                    await runner.play_lines(
                        steps, f"REST API, {who.label}", user=acting_user(request),
                        action=action, on_switched=on_switched, before=device.still(request))
                except LineRefused as e:
                    held = runner.writer_hold
                    return busy(held) if e.code == "busy" and held is not None \
                        else _error(409, e.code, str(e))
                out: dict[str, Any] = {}
                if seconds:
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncwait.wait_for(tap.ended.wait(), seconds)
                    data = bytes(tap.data)
                    out["captured"] = {**reply_view(data, encoding),
                                       "bytes": len(data), "dropped": tap.dropped}
                return JSONResponse({**runner.lines(), "action": action or None, **out})
        try:
            with self._counted():
                return await while_connected(request, device.during(request, play()))
        except Hung:
            return _error(499, "client_closed")
        except Refused as e:   # (cut off, the lines are as the pattern leaves them: play_lines)
            device.cut(request)
            return device.ended(request, e)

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
        who, jobs, line = who_of_token(request), self.state.sequences, f"m-{mapping.id}"
        if aitokens.of_request(request) is not None:   # (as it is now: what is asked for)
            ms = ms or mapping.options.break_ms
        if no := await device.permit(request, self.state, line, Action(
                aitokens.CONTROL, f"send a serial BREAK ({ms or mapping.options.break_ms} ms)"
                + (f" every second for {repeat:g} s" if repeat else
                   f" and the SysRq key “{key}”" if key is not None else ""))):
            return no
        mapping, runner, bad = self._target(request)   # (a person may have been waited for)
        if bad is not None or mapping is None:
            return bad or _error(404, "not_found")
        try:
            if repeat:
                job = jobs.start_break(mapping.id, who, ms=ms, repeat_for_s=repeat)
                device.note_job(request, self.state, line, job.id)
                self._audit(request, "mapping_break",
                            f"{mapping.name} (repeated for {repeat:g} s, job {job.id})")
                return JSONResponse({"job": job.status()}, status_code=202)
            if key is not None:
                job = await jobs.start_sysrq(
                    mapping.id, key, who, ms=ms, on_break=lambda j: self._audit(
                        request, "mapping_break", f"{mapping.name} (SysRq {key}, job {j.id})"))
                device.note_job(request, self.state, line, job.id)
                ended = await device.during(request, jobs.wait(job, SYSRQ_WAIT_S))
                if ended and job.state != "done":
                    return _error(409, str(job.result.get("reason") or "failed"),
                                  str(job.result.get("detail") or ""), job=job.id)
                return JSONResponse({"job": job.status()}, status_code=200 if ended else 202)
        except JobRefused as e:
            return refusal(e)
        except Refused as e:
            return device.ended(request, e, job=job.id)
        if self.waiting >= CALLS_MAX:
            return _error(429, "limit", f"{CALLS_MAX} calls wait for a device already")

        async def send() -> Response:
            length, on_line = ms or mapping.options.break_ms, False

            def on_begin() -> None:
                nonlocal on_line
                on_line = True
                device.went(request)
                self._audit(request, "mapping_break", f"{mapping.name} ({length} ms)")
            async with tapped(runner):
                if not await runner.send_break(f"REST API, {who.label}",
                                               user=acting_user(request), ms=ms or None,
                                               on_begin=on_begin, before=device.still(request)):
                    if on_line:
                        device.cut(request)
                        return _error(409, "port", "the serial BREAK was cut short: the serial "
                                                   "port closed or the mapping stopped")
                    if (held := runner.writer_hold) is not None:
                        return busy(held)
                    return _error(409, "port", "no serial BREAK was sent: the serial port is not "
                                               "open, or it can't send one")
            return JSONResponse({"sent": True, "ms": length})
        try:
            with self._counted():
                return await device.during(request, send())
        except Refused as e:
            device.cut(request)
            return device.ended(request, e)

    # ---------------- a question and its answer
    @staticmethod
    def _question(body: dict[str, Any], encoding: str) -> tuple[bytes, ex.Until, float, int]:
        """(the bytes to send, what ends the answer, timeout, max_bytes); ValueError."""
        if unknown := sorted(set(body) - {"text", "hex", "base64", "eol", "until", "timeout_s",
                                          "max_bytes"}):
            raise ValueError(f"unknown fields: {', '.join(unknown)}")
        forms = [k for k in ("text", "hex", "base64") if body.get(k) is not None]
        if len(forms) != 1 or not isinstance(body[forms[0]], str):
            raise ValueError("give one of text, hex and base64 (a string)")
        eol = body.get("eol")
        if eol is not None and eol not in LINE_ENDINGS:
            raise ValueError(f"eol must be one of {', '.join(LINE_ENDINGS)}")
        given = body[forms[0]]
        if forms == ["text"]:
            try:
                data = given.encode(encoding)
            except UnicodeEncodeError as e:
                raise ValueError(f"text: {given[e.start:e.end]!r} can't be sent in the encoding "
                                 f"{encoding}") from None
            data += LINE_ENDINGS[eol or "cr"]
        else:
            try:
                data = (hex_bytes(given) if forms == ["hex"]
                        else base64.b64decode(given, validate=True))
            except ValueError as e:
                raise ValueError(f"{forms[0]}: {e}") from None
            data += LINE_ENDINGS[eol or "none"]
        if not 1 <= len(data) <= ex.SEND_MAX:
            raise ValueError(f"1 to {ex.SEND_MAX} bytes can be sent, not {len(data)}")
        until = body.get("until")
        if until is None:
            until = {"gap_ms": ex.GAP_DEFAULT_MS}
        if not isinstance(until, dict) or not until or set(until) - {
                "gap_ms", "delimiter", "length", "regex"}:
            raise ValueError("until takes one or more of gap_ms, delimiter, length and regex")
        max_bytes = int(number(body, "max_bytes", 1, ex.REPLY_MAX, ex.REPLY_MAX))
        delimiter, regex = until.get("delimiter"), until.get("regex")
        raw = b""
        if delimiter is not None:
            try:
                raw = poll_bytes(delimiter) if isinstance(delimiter, str) else b""
            except ValueError:
                raise ValueError(r"delimiter can have only \r \n \t \\ or \xHH after a "
                                 "backslash") from None
            if not 1 <= len(raw) <= ex.DELIMITER_MAX:
                raise ValueError(f"delimiter must be 1 to {ex.DELIMITER_MAX} bytes")
        if regex is not None and not (isinstance(regex, str)
                                      and 1 <= len(regex) <= ex.REGEX_MAX):
            raise ValueError(f"regex must be 1 to {ex.REGEX_MAX} characters")
        return data, ex.Until(
            gap_ms=number(until, "gap_ms", *ex.GAP_RANGE_MS, 0), delimiter=raw,
            length=int(number(until, "length", 1, max_bytes, 0)), regex=regex or ""
        ), number(body, "timeout_s", *ex.TIMEOUT_RANGE_S, ex.TIMEOUT_DEFAULT_S), max_bytes

    async def exchange_post(self, request: Request) -> Response:
        body, bad = await _json(request)
        if bad is not None:
            return bad
        mapping, runner, bad = self._target(request)
        if bad is not None or mapping is None:
            return bad or _error(404, "not_found")
        encoding = console_encoding(mapping.options)
        try:
            data, until, timeout, max_bytes = self._question(body, encoding)
            if until.regex:
                await REGEX_POOL.compile(until.regex)
        except ValueError as e:
            return _error(400, "validation", str(e))
        except (RegexInvalid, RegexTimeout) as e:
            return _error(400, "validation", f"regex: {e}")
        except RegexUnavailable as e:
            return _error(503, "unavailable", f"the regex worker {e}")
        if self.waiting >= CALLS_MAX:
            return _error(429, "limit", f"{CALLS_MAX} calls wait for a device already")
        who, line = who_of_token(request), f"m-{mapping.id}"
        token = aitokens.of_request(request)
        byte_s = frame_seconds(runner.serial_instance, mapping.serial)
        if token is not None and byte_s * len(data) > SENDING_MAX_S:
            return _error(400, "validation", f"these bytes take {byte_s * len(data):.0f} s on this "
                                             f"line, and a call sends for {SENDING_MAX_S:g} s at "
                                             "most: send them in parts")
        action = Action(aitokens.SEND,
                        f"send {device.plural(len(data), 'byte')} and read the answer", data)
        if no := device.unfinished(request, self.state, line, action, data):
            return no
        if no := await device.permit(request, self.state, line, action):
            return no
        mapping, runner, bad = self._target(request)   # (a person may have been waited for)
        if bad is not None or mapping is None:
            return bad or _error(404, "not_found")
        if no := device.unfinished(request, self.state, line, action, data):
            return no
        name = mapping.name
        # (an assistant token's can be stopped between two pieces of it)
        out = Pieces(data, byte_s if token is not None else 0.0)
        sent: dict[str, Any] = {}   # {"sent": True} from when the port has the bytes on

        def on_sent() -> None:
            # (who writes to the device: the first, then every EXCHANGE_REPEAT_S with a count)
            sent["sent"] = True
            if token is not None and not out.whole:
                sent["sent_bytes"] = out.sent
                self.state.desk.unfinished.left(line, token.audit_label, data[:out.sent],
                                                out.at, body.get("text") is None, out.writer)
            device.went(request, *(() if out.whole else (
                f"{out.said()} went out", Fate(out.sent, len(data), "byte"))))
            self.state.exchange_records.note(who.ip, who.label, "api_exchange", name,
                                             key=(who.label, who.ip, line))
        try:
            with self._counted():
                got = await while_connected(request, device.during(request, ex.exchange(
                    runner, data, until, timeout, max_bytes, who, encoding, on_sent,
                    device.still(request), out)))
        except Hung:
            return _error(499, "client_closed")
        except Refused as e:
            return device.ended(request, e, **{k: v for k, v in sent.items() if k != "sent"})
        except ex.NoTurn:
            return _error(409, "busy", "other exchanges kept this mapping's port busy for "
                                       f"{timeout:g} s")
        except Busy as e:
            held = runner.writer_hold
            return busy(held) if held is not None else _error(
                409, "busy", f"{e} holds the serial port")
        except (Gone, LinkError) as e:
            port = isinstance(e, LinkError) and e.reason in ("port", "busy")
            return _error(409, e.reason, str(e), **sent) if port and isinstance(e, LinkError) \
                else _error(409, "unsupported", str(e), reason="stopped", **sent)
        except (RegexTimeout, RegexInvalid) as e:
            return _error(422, "regex", "the bytes were sent, but the regex was too slow on the "
                                        f"device's answer ({e}): make it simpler", **sent)
        except RegexUnavailable as e:
            return _error(503, "unavailable", "the bytes were sent, but the answer could not be "
                                              f"looked through: the regex worker {e}", **sent)
        if not got.data:
            return _error(504, "no_reply", f"the device sent nothing within {timeout:g} s",
                          ms=got.ms, **sent)
        return JSONResponse({"reply": reply_view(got.data, encoding), "bytes": len(got.data),
                             "ended": got.ended, "ms": got.ms, "more": got.more})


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
    ("POST", "/exchange", "exchange_post"),
)


def api_routes(state: AppState) -> list[Route]:
    """The calls under /api/v1/mappings/{mid} (before its catch-all POST .../{action})."""
    from ..starlette_compat import Route as LimitedRoute
    calls = LineCalls(state)

    def recorded(handler: Callable[[Request], Awaitable[Response]]) -> Callable[..., Any]:
        async def endpoint(request: Request) -> Response:
            return await device.recorded(request, handler(request))
        return endpoint
    return [LimitedRoute("/api/v1/mappings/{mid}" + path, recorded(getattr(calls, name)),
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
        "Exchange": {"type": "object", "description": "text, hex or base64: what to send",
                     "properties": {
            "text": {"type": "string", "description": "in the mapping's console_encoding"},
            "hex": {"type": "string", "example": "02 30 31 03"},
            "base64": {"type": "string"},
            "eol": {"type": "string", "enum": list(LINE_ENDINGS),
                    "description": "sent after it (default: cr for text, else none)"},
            "until": {"type": "object", "description": "what ends the answer, whichever comes "
                                                       "first (default gap_ms 100)",
                      "properties": {
                "gap_ms": {"type": "number", "minimum": ex.GAP_RANGE_MS[0],
                           "maximum": ex.GAP_RANGE_MS[1],
                           "description": "the device quiet this long after its last byte"},
                "delimiter": {"type": "string", "example": "\\r\\n",
                              "description": "these bytes (\\r \\n \\t \\\\ \\xHH), part of "
                                             "the answer"},
                "length": {"type": "integer", "minimum": 1, "description": "bytes"},
                "regex": {"type": "string", "maxLength": ex.REGEX_MAX}}},
            "timeout_s": {"type": "number", "minimum": ex.TIMEOUT_RANGE_S[0],
                          "maximum": ex.TIMEOUT_RANGE_S[1], "default": ex.TIMEOUT_DEFAULT_S},
            "max_bytes": {"type": "integer", "minimum": 1, "maximum": ex.REPLY_MAX,
                          "default": ex.REPLY_MAX}}},
        "ExchangeReply": {"type": "object", "properties": {
            "reply": {"type": "object", "properties": {
                "hex": {"type": "string"}, "base64": {"type": "string"},
                "text": {"type": "string"}}},
            "bytes": {"type": "integer"},
            "ended": {"type": "string", "enum": ["delimiter", "length", "regex", "gap", "max",
                                                 "timeout"]},
            "ms": {"type": "integer", "description": "from sending to the end"},
            "more": {"type": "integer", "description": "bytes that came right after the end "
                                                       "(not in the reply)"}}},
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
    exchange = op("Send bytes to the device and get its answer",
                  ("200", "ExchangeReply", "what the device sent (ended timeout: it began and "
                                           "did not end in time)"),
                  "BadRequest", "NotFound", "Conflict", write=True, body=body("Exchange"),
                  description="The call holds the port alone while it waits (what other "
                              "clients send meanwhile is discarded); calls on one mapping take "
                              "turns. 409: unsupported (`reason`), busy (`job`), port; 429 "
                              "limit; 422 regex (too slow on the answer); 504 no_reply. "
                              "`sent` true in an error: the device got the bytes. API feature `exchange`.")
    exchange["responses"]["422"] = {"$ref": "#/components/responses/RegexTooSlow"}
    exchange["responses"]["504"] = {"$ref": "#/components/responses/NoReply"}
    paths = {
        "/mappings/{mid}/exchange": {"parameters": [mid], "post": exchange},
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
    for path in paths.values():
        path["post"]["responses"]["429"] = {"$ref": "#/components/responses/TooManyCalls"}
    return paths
