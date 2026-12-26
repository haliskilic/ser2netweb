"""CAN buses in the web layer: the calls of the REST API under /api/v1/can, the same calls
for the web UI's pages under /api/can, and the native stream (can_stream.py).

Each call is written once (a handler of the request and the Caller) and offered twice:
  /api/v1/can/...  the REST API: a bearer token, which GuardMiddleware checks (a viewer
                   token may only read); English, audited as api_can_*;
  /api/can/...     the web UI: the session cookie (an open-access visitor too) and, for a
                   change, the X-CSRF-Token header, as the UI's other /api routes; the
                   texts in the page's language, audited as can_*.
Both answer JSON, errors as {"error": code, "detail": text} (and "reason": the CAN hub's
own code where it has one); a role a call needs is checked first (REST: 403 forbidden,
web UI: the "Forbidden: requires the X role." text of the other UI routes).

What blocks — the adapter's settings, a flush, a bus restart, the adapter list — runs in a
worker thread, never on the event loop. A send waits for its frames' results on the event
loop and holds no thread (SendBatch: a TxResultSink of the hub wakes it).

Who acts on a bus (Caller.user: the transmit and settings locks are by it, the hub's audit
records name it) is the account; an open-access visitor is "(no login) <address>"; an
admin-issued REST token is its audit name (api-token:NAME); a personal access token is
its account (config.PersonalToken), the token's name in the audit records of the calls.
Locks, leases and jobs belong to that name, so the names of visitors and tokens are kept
from accounts: local names hold neither ':' nor parentheses, and an LDAP/OIDC sign-in under
such a name (or 'api-token', the old single token's) is refused
(config.external_name_problem)."""
from __future__ import annotations

import asyncio
import dataclasses
import json
import math
import re
import secrets
import threading
import time
from array import array
from dataclasses import dataclass
from typing import (TYPE_CHECKING, Any, AsyncGenerator, AsyncIterator, Awaitable, Callable,
                    Optional)

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route

from ...can.backend import FD_ONLY
from ...can.config import (PERIODIC_MAX, CanBusConfig, PeriodicJob, allow_ids_ranges,
                           bus_settings, hex_bytes, id_allowed, job_problem)
from ...can.frame import (CAN_ERR_FLAG, CAN_RTR_FLAG, F_BRS, F_ESI, F_FD, F_RAW_DLC_SHIFT, F_TX,
                          Frame, TxRequest, dlc_of, fmt_id, parse_id)
from ...config import (REDACTED, ROLE_RANK, ConfigError, ConfigWriteError, _coerce, _new_id,
                       valid_mapping_id)
from ... import aitokens, live
from ...changes import secret_field
from ...desk import Action, Fate, Refused
from ...history.manager import bus_key
from ...i18n import _
from .. import proxy
from . import device
from .common import Ctx, acting_user, client_ip, current_user, person_acts

if TYPE_CHECKING:
    from starlette.requests import HTTPConnection, Request
    from starlette.types import Receive, Scope, Send

    from ...can.hub import CanHub, Session, TxResultSink
    from ...state import AppState

API_BASE = "/api/v1/can"
UI_BASE = "/api/can"
# how long POST .../send waits for the echoes of what it sent: by default, at most (?wait=)
SEND_WAIT_S, SEND_WAIT_MAX_S = 1.0, 30.0
# a frame's max_age_ms in POST .../send: at most this (the bus's tx.max_age_ms has the same
# bound)
SEND_MAX_AGE_MS = 600_000
# a send's batch ends this long after its longest max_age (what its frames still have in the
# adapter then is failed session-closed); a batch that ended is kept this long, at most
# SEND_BATCHES_MAX per bus and SEND_RUNNING_MAX running ones of one sender on a bus
# (GET / DELETE .../send/{batch})
SEND_LINGER_S = 2.0
SEND_KEEP_S, SEND_BATCHES_MAX, SEND_RUNNING_MAX = 600.0, 64, 16
# an ended batch's GET answer with its results is made once and kept this long after it was
# last asked for (every waiter and poll of it gets the same; about 90 bytes a frame)
SEND_BODY_KEEP_S = 30.0
# ?wait= of POST and GET .../send: seconds as digits (ASCII), a fraction after a dot
_WAIT_TEXT = re.compile(r"[0-9]+(?:\.[0-9]+)?")
# the most frames one POST .../send takes (as one SEND message of the stream)
SEND_MAX = 4096
# GET .../frames: frames in one answer, by default and at most
FRAMES_DEFAULT, FRAMES_MAX = 1000, 10000
# what a frame of POST .../send may have
_FRAME_KEYS = {"id", "data", "len", "dlc", "rtr", "fd", "brs", "ref", "gap_us", "max_age_ms"}
_U32 = 0xFFFFFFFF
# what of a bus's name may be in a file name (the rest becomes "_")
_FILE_STEM = re.compile(r"[^A-Za-z0-9._-]+")
# the CAN hub's refusal codes (HubError.code) as answers: (status, error)
_HUB_STATUS = {"not-allowed": (403, "forbidden"), "bad-request": (400, "validation")}
# what a bad value in a request can make reading it raise besides ConfigError (a
# ValueError itself): a check that trips over a value of another type
_BAD_INPUT = (ValueError, TypeError, AttributeError, OverflowError)
# a bus's stored secrets: never in an answer (REDACTED when set); a PUT or PATCH that
# sends them blank or as REDACTED keeps the stored one, null removes it
SECRETS = (("mqtt", "password"), ("mqtt", "client_key_password"))


def masked(view: dict[str, Any]) -> dict[str, Any]:
    """A bus's JSON with its secrets replaced by REDACTED (when set), those among its
    python-can arguments too (a token, a password: by their names, as in the change
    history)."""
    for section, key in SECRETS:
        part = view.get(section)
        if isinstance(part, dict) and part.get(key):
            part[key] = REDACTED
    pythoncan = (view.get("adapter") or {}).get("pythoncan") or {}
    if args := pythoncan.get("args"):
        pythoncan["args"] = {k: REDACTED if v and secret_field(str(k)) else v
                             for k, v in args.items()}
    return view


def _secrets_cleared(body: dict[str, Any]) -> set[tuple[str, str]]:
    """The secrets a request body removes: those it sets to null, by themselves or with
    their whole section. Its nulls for single ones are taken out of `body` (from_dict would
    note a wrong type)."""
    out = set()
    for section, key in SECRETS:
        part = body.get(section, {})
        if part is None:
            out.add((section, key))
        elif isinstance(part, dict) and key in part and part[key] is None:
            out.add((section, key))
            del part[key]
    return out


def _keep_secrets(bus: CanBusConfig, stored: Optional[CanBusConfig],
                  cleared: set[tuple[str, str]]) -> None:
    """A secret of the edited bus that is blank or REDACTED keeps the stored one (none for
    a new bus); one the request set to null is removed. A python-can argument sent as
    REDACTED keeps the stored one too (without one it is left out)."""
    for section, key in SECRETS:
        part = getattr(bus, section)
        value = getattr(part, key)
        if (section, key) in cleared:
            setattr(part, key, "")
        elif value in ("", REDACTED, None):
            setattr(part, key, getattr(getattr(stored, section), key) if stored is not None
                    else "")
    args = bus.adapter.pythoncan.args
    kept = stored.adapter.pythoncan.args if stored is not None else {}
    for name in [k for k, v in args.items() if v == REDACTED and secret_field(str(k))]:
        if name in kept:
            args[name] = kept[name]
        else:
            del args[name]


@dataclass(frozen=True)
class Caller:
    """Who calls: `user` acts on the bus (sessions, locks, the hub's audit records),
    `label` is the audit log's name for the call, `rest` tells the REST API from the web
    UI, `kind` is the hub session kind ("api", "web", "native")."""
    user: str
    role: str
    label: str
    ip: str
    rest: bool
    kind: str

    @property
    def rank(self) -> int:
        return ROLE_RANK.get(self.role, 0)


def caller_of_token(token: Any, ip: str, kind: str = "api") -> Caller:
    """The Caller of a REST token (GuardMiddleware put it on the request; auth.acting_token:
    a personal one with its account's role)."""
    from ...config import PersonalToken

    if token is None:   # (no token: the gate let nothing through; never acts)
        return Caller("api-token", "viewer", "api-token", ip, True, kind)
    user = token.user if isinstance(token, PersonalToken) else token.audit_label
    return Caller(user, token.role, token.audit_label, ip, True, kind)


def caller_of_session(conn: HTTPConnection, kind: str = "web") -> Optional[Caller]:
    """The Caller of a web UI request or WebSocket (its session's user, an open-access
    visitor: per address); None without one."""
    u = current_user(conn)
    if u is None:
        return None
    ip = client_ip(conn)
    if u.source == "anonymous":
        return Caller(f"(no login) {ip}", u.role, "(no login)", ip, False, kind)
    return Caller(u.username, u.role, u.username, ip, False, kind)


# ---------------------------------------------------------------- frames as JSON
def frame_json(f: Frame) -> dict[str, Any]:
    """A frame as the REST API and the pages show it (CAN_SPEC 7): times as text (ns do not
    fit a JSON number), the identifier as fmt_id writes it, the data in hex; an error
    frame also names its classes."""
    out: dict[str, Any] = {
        "seq": f.seq, "ts": str(f.ts), "hw": str(f.hw), "id": fmt_id(f.can_id),
        "rtr": bool(f.can_id & CAN_RTR_FLAG), "fd": bool(f.flags & F_FD),
        "brs": bool(f.flags & F_BRS), "esi": bool(f.flags & F_ESI),
        "err": bool(f.can_id & CAN_ERR_FLAG), "tx": bool(f.flags & F_TX),
        "origin": f.origin, "len": f.length, "dlc": dlc_of(f.flags, f.length),
        "data": bytes(f.data[:f.length]).hex()}
    if f.can_id & CAN_ERR_FLAG:
        from ...can.errors import class_names
        out["classes"] = class_names(f.can_id)
    return out


def _bool(d: dict[str, Any], key: str) -> bool:
    value = d.get(key, False)
    if not isinstance(value, bool):
        raise ValueError(_("{0} must be true or false.").format(key))
    return value


def _uint(d: dict[str, Any], key: str, high: int = _U32) -> int:
    value = d.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
        raise ValueError(_("{0} must be a whole number from 0 to {1}.").format(key, high))
    return value


def tx_request(d: Any, ref: int) -> tuple[TxRequest, int]:
    """A frame of POST .../send as (the TxRequest, with `ref` as its reference; the
    client's own ref). {"id": "123" | "18DAF110x", "data": "0102..", "len": n (a remote
    request's DLC; else the data's length), "dlc": 9..15 (a classic frame of 8 bytes that
    carries that DLC: the bus must run cc-len8-dlc; 0..8 or a CAN FD frame's code: the one
    its length has), "rtr", "fd", "brs": booleans, "ref", "gap_us", "max_age_ms": numbers}.
    Raises ValueError with what is wrong."""
    if not isinstance(d, dict):
        raise ValueError(_("A frame is a JSON object."))
    if unknown := sorted(set(d) - _FRAME_KEYS):
        raise ValueError(_("Not a part of a frame: {0}.").format(", ".join(unknown)))
    raw_id = d.get("id")
    if not isinstance(raw_id, str):
        raise ValueError(_("A frame needs its identifier as text: \"123\", or \"18DAF110x\" "
                           "for a 29-bit one."))
    can_id = parse_id(raw_id)
    data_text = d.get("data", "")
    if not isinstance(data_text, str):
        raise ValueError(_("The data of a frame is hex text."))
    data = hex_bytes(data_text)
    rtr, fd, brs = _bool(d, "rtr"), _bool(d, "fd"), _bool(d, "brs")
    length = len(data)
    if "len" in d:
        length = _uint(d, "len", 64)
        if not rtr and length != len(data):
            raise ValueError(_("len is {0}, but the data has {1} bytes.").format(length,
                                                                                len(data)))
    if rtr:
        if data:
            raise ValueError(_("A remote request carries no data."))
        can_id |= CAN_RTR_FLAG
    flags = (F_FD if fd else 0) | (F_BRS if brs else 0)
    if "dlc" in d:
        dlc = _uint(d, "dlc", 15)
        if dlc > 8 and not fd:
            if rtr or length != 8:
                raise ValueError(_("A DLC of 9 to 15 is for a classic frame with 8 data "
                                   "bytes."))
            flags |= dlc << F_RAW_DLC_SHIFT
        elif dlc != dlc_of(flags, length):
            raise ValueError(_("dlc is {0}, but a frame of {1} bytes has DLC {2} (9 to 15: "
                               "a classic frame with 8 data bytes).").format(
                dlc, length, dlc_of(flags, length)))
    gap_us, max_age_ms = _uint(d, "gap_us"), _uint(d, "max_age_ms")
    return (TxRequest(ref, can_id, flags, length, data, gap_us * 1000, max_age_ms * 1_000_000),
            _uint(d, "ref"))


def send_request(d: Any, ref: int) -> tuple[TxRequest, int]:
    """A frame of POST .../send as tx_request() reads it, a max_age_ms above
    SEND_MAX_AGE_MS taken as SEND_MAX_AGE_MS."""
    req, client_ref = tx_request(d, ref)
    if req.max_age_ns > SEND_MAX_AGE_MS * 1_000_000:
        req = req._replace(max_age_ns=SEND_MAX_AGE_MS * 1_000_000)
    return req, client_ref


# what a refused frame's result code means (the REST answer gives it next to the code)
TX_REFUSALS = {
    "stopped": "The bus is not running.",
    "listen-only": "The adapter only listens on this bus: it can't send.",
    "tx-disabled": "Transmission is switched off for this bus.",
    "not-allowed": "This account may not transmit on this bus.",
    "locked": "Somebody else holds the transmit lock of this bus.",
    "id-not-allowed": "The identifier is not in the bus's list of allowed ones.",
    "fd-on-classic-bus": "A CAN FD frame, but the bus runs classic CAN.",
    "raw-dlc-off": "A DLC of 9..15, but the bus does not run cc-len8-dlc.",
    "bad-frame": "Not a valid CAN frame.",
    "bad-length": "A length CAN does not have.",
    "rate-limit": "The bus's rate limit refused the frame.",
    "queue-full": "The transmit queue is full.",
}


def _tx_result(data: dict[str, Any], client_ref: int) -> dict[str, Any]:
    out = {"ref": client_ref, "result": data.get("result", ""),
           "seq": data.get("seq") or 0, "ts": str(data.get("ts") or 0),
           "hw": str(data.get("hw") or 0)}
    if data.get("error"):
        out["error"] = data["error"]
    elif out["result"] in TX_REFUSALS:
        out["error"] = TX_REFUSALS[str(out["result"])]
    return out


# ---------------------------------------------------------------- send batches
class SendBatch:
    """The frames of one POST .../send and what became of each (GET / DELETE
    .../send/{batch}). Its session waits on the event loop, in no thread, for their results
    (a TxResultSink) until every frame has one, the session closes (the bus stops, restarts
    or is deleted) or SEND_LINGER_S after the longest max_age; then it ends: the session
    closes and a frame without a result (still queued, or already in the adapter, which may
    have gone out all the same) is failed session-closed, and its answer no longer changes
    (body()). Every method runs on the event loop."""

    def __init__(self, bus_id: str, owner: str, refs: list[int], hub: CanHub,
                 session: Session, sink: TxResultSink, linger_s: float) -> None:
        self.id = secrets.token_hex(8)
        self.bus_id = bus_id
        self.owner = owner                   # Caller.user: who may see it (and admins)
        self.refs = array("q", refs)         # the client's refs, in order
        self.sink = sink
        self.created = time.time()
        self.finished: Optional[float] = None    # (time.time(): reported)
        self.ended: Optional[float] = None       # (time.monotonic(): for keeping it)
        self._hub: Optional[CanHub] = hub
        self._session: Optional[Session] = session
        self._body: Optional[bytes] = None       # (body(): the ended batch's answer)
        self._forget: Optional[asyncio.TimerHandle] = None
        # an assistant token's: what records what became of it (told()), once it ends
        self.tell: Optional[Callable[[str, bool, Optional[Fate]], None]] = None
        self._timer = asyncio.get_running_loop().call_later(linger_s, self.finish)
        sink.done.add_done_callback(lambda _f: self.finish())

    def finish(self) -> None:
        """Ends the batch (once): its session closes, frames without a result fail. A
        session that fails to close goes to the event loop's error log: the batch ends all
        the same, and the call that ended it answers."""
        if self.finished is not None:
            return
        self._timer.cancel()
        hub, session, self._hub, self._session = self._hub, self._session, None, None
        try:
            if hub is not None and session is not None:
                hub.close_session(session)
        except Exception as e:
            asyncio.get_running_loop().call_exception_handler({
                "message": "closing the session of a CAN send failed", "exception": e})
        finally:
            self.sink.close("failed", "session-closed")
            self.finished, self.ended = time.time(), time.monotonic()
        if self.tell is not None:
            self.tell(*self.told())

    def told(self) -> tuple[str, bool, Optional[Fate]]:
        """What became of its frames, in words, whether any went out, or may have (a failed one:
        it was in the adapter, unless it was dropped from the queue), and how many if not all."""
        rows = [row or ("failed", "", 0, 0, 0) for row in self.sink.rows()]
        sent = sum(row[0] == "sent" for row in rows)
        if sent == len(rows):
            return device.plural(sent, "frame") + " went out", True, None
        why = next(row[1] or row[0] for row in rows if row[0] != "sent")
        if not any(row[0] in ("sent", "failed") and row[1] != "cancelled" for row in rows):
            return f"{device.NOTHING} ({why})", False, None
        return (f"{sent} of {device.plural(len(rows), 'frame')} went out ({why})", True,
                Fate(sent, len(rows), "frame", unsure=not sent))

    def settle(self) -> None:
        """Ends it now when every frame has its result (the loop may not have run the
        sink's wake-up yet)."""
        if self.finished is None and self.sink.complete:
            self.finish()

    def cancel(self) -> int:
        """Drops its frames still queued (failed cancelled); how many. Those in the adapter
        already can't be taken back: they go out (or fail) and report as before, or the
        batch ends at its time."""
        hub, session = self._hub, self._session
        if self.finished is not None or hub is None or session is None:
            return 0
        # (the session's queue in the scheduler goes, the session itself stays open for the
        # results of the frames in the adapter; the hub reports the dropped ones, to the
        # sink and the traffic history, as it reports every other result)
        dropped, _in_flight = hub.sched.close_session(session.id)
        if dropped:
            hub.tx_outcomes([p.outcome("failed", "cancelled") for p in dropped])
        return len(dropped)

    def view(self, bus_id: str, *, results: bool = True,
             answer: bool = False) -> dict[str, Any]:
        """The batch as JSON: `answer`, POST .../send's answer (id, batch, done, results,
        summary); else GET .../send/{batch}'s (id, batch, state, created, finished,
        summary, results unless `results` is false: then O(1) in the frames). A frame
        without its result yet is queued."""
        rows: list[dict[str, Any]] = []
        if results or answer:   # (the summary of the same rows: one look at the sink)
            rows, counts = self._rows()
        else:
            counts = self.sink.summary()
        if answer:
            return {"id": bus_id, "batch": self.id, "done": self.finished is not None,
                    "results": rows, "summary": counts}
        view: dict[str, Any] = {
            "id": bus_id, "batch": self.id,
            "state": "running" if self.finished is None else "done",
            "created": self.created, "finished": self.finished, "summary": counts}
        if results:
            view["results"] = rows
        return view

    def body(self, bus_id: str, results: bool) -> bytes:
        """GET's (and DELETE's) answer, view() as JSON. Once the batch has ended, the one
        with the results is made once and kept while it is asked for (SEND_BODY_KEEP_S
        after the last time): any number of waiters and polls cost one build."""
        if not results or self.finished is None:
            return _json_bytes(self.view(bus_id, results=results))
        if self._body is None:
            self._body = _json_bytes(self.view(bus_id))
        if self._forget is not None:
            self._forget.cancel()
        self._forget = asyncio.get_running_loop().call_later(SEND_BODY_KEEP_S,
                                                             self._drop_body)
        return self._body

    def _drop_body(self) -> None:
        self._body = self._forget = None

    def _rows(self) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Each frame's result as the answers give it, in ref order, and their summary."""
        rows: list[dict[str, Any]] = []
        counts: dict[str, int] = {}
        for row, ref in zip(self.sink.rows(), self.refs, strict=True):
            if row is None:
                out: dict[str, Any] = {"ref": ref, "result": "queued"}
            else:
                result, error, seq, ts, hw = row
                out = _tx_result({"result": result, "error": error, "seq": seq, "ts": ts,
                                  "hw": hw}, ref)
            counts[out["result"]] = counts.get(out["result"], 0) + 1
            rows.append(out)
        return rows, counts


class SendBatches:
    """The send batches of each bus, in memory, for GET / DELETE .../send/{batch}: one that
    ended is kept SEND_KEEP_S, at most SEND_BATCHES_MAX per bus (the oldest that ended goes
    first) and SEND_RUNNING_MAX running ones of one sender on a bus. A send beyond that
    (every place of the bus taken by running ones, or its sender's running ones at their
    most) works as before but is not kept: its answer's batch is null. Used on the event
    loop only."""

    def __init__(self) -> None:
        self._by_bus: dict[str, dict[str, SendBatch]] = {}

    def _prune(self) -> None:
        now = time.monotonic()
        for bus_id, batches in list(self._by_bus.items()):
            for key, b in list(batches.items()):
                if b.ended is not None and now - b.ended > SEND_KEEP_S:
                    del batches[key]
            if not batches:
                del self._by_bus[bus_id]

    def add(self, batch: SendBatch) -> bool:
        """Keeps `batch`; False when the bus's places are taken by running batches, or its
        sender has SEND_RUNNING_MAX running there."""
        self._prune()
        batches = self._by_bus.setdefault(batch.bus_id, {})
        if sum(1 for b in batches.values()
               if b.owner == batch.owner and b.finished is None) >= SEND_RUNNING_MAX:
            return False
        if len(batches) >= SEND_BATCHES_MAX:
            oldest = next((key for key, b in batches.items() if b.finished is not None), None)
            if oldest is None:
                return False
            del batches[oldest]
        batches[batch.id] = batch
        return True

    def get(self, bus_id: str, batch_id: str) -> Optional[SendBatch]:
        self._prune()
        return self._by_bus.get(bus_id, {}).get(batch_id)


_BATCHES_LOCK = threading.Lock()


def batches_of(state: AppState) -> SendBatches:
    """The one SendBatches of `state` (kept on it): the REST API and the web UI share it."""
    with _BATCHES_LOCK:
        found = getattr(state, "_can_send_batches", None)
        if found is None:
            found = SendBatches()
            state._can_send_batches = found  # type: ignore[attr-defined]
        return found


# ---------------------------------------------------------------- answers
async def _done_within(done: asyncio.Future[None], seconds: float) -> None:
    await asyncio.wait({done}, timeout=seconds)


def _json_bytes(content: Any) -> bytes:
    """`content` as JSONResponse writes it."""
    return json.dumps(content, ensure_ascii=False, allow_nan=False, indent=None,
                      separators=(",", ":")).encode("utf-8")


def _error(status: int, code: str, detail: str = "", **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, **({"detail": detail} if detail else {}), **extra},
                        status_code=status)


def _not_found(c: Caller) -> JSONResponse:
    return _error(404, "not_found", "no CAN bus has this id" if c.rest
                  else _("No such CAN bus (it may have been deleted)."))


def _not_saved(e: ConfigError) -> JSONResponse:
    if isinstance(e, ConfigWriteError):
        return _error(500, "save_failed", str(e))
    return _error(400, "validation", str(e))


def _hub_text(code: str, detail: str) -> str:
    """A CAN hub's refusal in the page's language (its own text is English)."""
    texts = {
        "not-allowed": _("Your role may not do that on this CAN bus."),
        "locked": _("Somebody else holds the lock of this CAN bus (its status says who)."),
        "stopped": _("The CAN bus is not running."),
        "not-managed": _("This CAN bus leaves its adapter’s settings as they are."),
        "not-permitted": _("The adapter’s settings can’t be changed from here: {0}"),
        "not-supported": _("The adapter can’t do that: {0}"),
        "failed": _("The adapter failed: {0}"),
        "not-bus-off": _("The adapter is not in bus-off: there is nothing to restart."),
    }
    text = texts.get(code)
    return text.format(detail) if text is not None else detail


def _hub_refused(c: Caller, e: Any) -> JSONResponse:
    """The answer for a HubError: 403 for a role, 400 for a bad request, else 409."""
    status, error = _HUB_STATUS.get(e.code, (409, "conflict"))
    return _error(status, error, e.detail if c.rest else _hub_text(e.code, e.detail),
                  reason=e.code)


def _stopped(c: Caller) -> JSONResponse:
    return _error(409, "conflict", "the CAN bus is not running" if c.rest
                  else _("The CAN bus is not running."), reason="stopped")


async def _json_body(request: Request) -> tuple[Any, Optional[JSONResponse]]:
    try:
        return await request.json(), None
    except HTTPException:  # a body over the size limit: 413
        raise
    except Exception:
        return None, _error(400, "invalid_json")


def _object(body: Any) -> Optional[JSONResponse]:
    if not isinstance(body, dict):
        return _error(400, "invalid_json", "object expected")
    return None


def _wait_param(request: Request, default: float) -> Optional[float]:
    """?wait= of POST and GET .../send in seconds (`default` when absent): digits, a
    fraction after a dot, 0 to SEND_WAIT_MAX_S; None for anything else."""
    text = request.query_params.get("wait")
    if text is None:
        return default
    if not _WAIT_TEXT.fullmatch(text):
        return None
    value = float(text)
    return value if math.isfinite(value) and value <= SEND_WAIT_MAX_S else None


def _results_param(request: Request) -> Optional[bool]:
    """?results= of GET / DELETE .../send/{batch}: true (when absent) or false, also 1 or 0
    (any case); None for anything else."""
    return {"true": True, "1": True, "false": False, "0": False}.get(
        request.query_params.get("results", "true").lower())


async def _nothing() -> AsyncIterator[bytes]:
    """The body of an answer to HEAD."""
    return
    yield b""


class _PcapStream(StreamingResponse):
    """A live pcapng answer that calls `ended` once it is over, however it ends: also when
    its body never started (the request's own body is over the limit: 413 in its place, a
    client that went away)."""

    def __init__(self, content: AsyncGenerator[bytes, None], ended: Callable[[], None],
                 **kw: Any) -> None:
        super().__init__(content, **kw)
        self._content, self._ended = content, ended

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self._content.aclose()
            finally:
                self._ended()


# ---------------------------------------------------------------- the calls
Handler = Callable[["Request", Caller], Awaitable[Response]]


class CanCalls:
    """The handlers of the CAN calls, for both route sets (api_routes, ui_routes). Built
    without reading `state` (route builders are called with a SimpleNamespace)."""

    def __init__(self, state: AppState) -> None:
        self.state = state

    # ------------------------------------------------------------ helpers
    def _bus(self, request: Request) -> Optional[CanBusConfig]:
        bid = request.path_params["bid"]
        return self.state.config.get_can_bus(bid) if valid_mapping_id(bid) else None

    def _hub(self, bus: CanBusConfig) -> Optional[CanHub]:
        return self.state.can.hub(bus.id)

    def _view(self, bus: CanBusConfig) -> dict[str, Any]:
        """A bus's config (its secrets masked), as `status` its hub's snapshot
        (CanManager.status) and its live change (live.can_bus_change: null, "changed",
        "added")."""
        return {**masked(bus.to_dict()), "status": self.state.can.status(bus.id),
                "live_change": live.can_bus_change(self.state, bus.id)}

    def _audit(self, c: Caller, action: str, detail: str) -> None:
        self.state.audit(c.ip, f"api_{action}" if c.rest else action, detail, user=c.label)

    def _log(self, c: Caller, text: str) -> None:
        self.state.log(f"{'api' if c.rest else 'web'}: {text} (by {c.label})")

    @staticmethod
    def _who(c: Caller) -> dict[str, Any]:
        """The user of a LINE_EVENT by the caller: as the bus's sessions and locks name it
        (an account, api-token:<name>), and the token it came with when that says more
        (a personal access token's audit name, "ali (token:laptop)")."""
        return {"user": c.user, **({"token": c.label} if c.label != c.user else {})}

    async def _note(self, bus_id: str, what: str, c: Caller, **details: Any) -> None:
        """A LINE_EVENT by the caller in the bus's traffic history, its store opened first
        when the history is on (a new bus): live-change (change: added, changed, removed),
        start, stop, restart, as the mappings' (history/capture.py)."""
        await self._history_open(bus_id)
        self._event(bus_id, what, c, **details)

    async def _history_open(self, bus_id: str) -> None:
        history = getattr(self.state, "history", None)
        if history is not None:
            from ...history.manager import bus_key
            try:
                await history.ensure(bus_key(bus_id))
            except Exception:  # (bus_event() records nothing when there is no store)
                pass

    def _event(self, bus_id: str, what: str, c: Caller, **details: Any) -> None:
        from ...can.history import bus_event
        bus_event(self.state, bus_id, what, **self._who(c), **details)

    def _session(self, hub: CanHub, c: Caller, sink: Any = None) -> Session:
        """A session for one call (closed by the caller): it takes no frames, only the
        events of what it does."""
        return hub.open_session(c.kind, c.user, c.role, c.ip, c.rank >= ROLE_RANK["operator"],
                                sink, want_errors=False, want_frames=False)

    @staticmethod
    def _starter(request: Request, c: Caller) -> Any:
        """Who starts a job, as the console's jobs keep it (Job.starter)."""
        from .console_seq import who_of_session, who_of_token
        return who_of_token(request) if c.rest else who_of_session(request)

    async def _apply(self) -> list[str]:
        """Bring the hubs in line with the configuration; what failed to start."""
        done = await self.state.can.apply(self.state.config.can_buses)
        return done.failed

    @staticmethod
    def _read_bus(d: dict[str, Any]) -> CanBusConfig:
        bus = CanBusConfig.from_dict(d)
        bus.validate_input()
        return bus

    # ------------------------------------------------------------ adapters, buses
    async def adapters(self, request: Request, c: Caller) -> Response:
        """The adapters a bus can use (CanManager.adapters: it asks the system), and the
        buses that use each one."""
        found = await asyncio.to_thread(self.state.can.adapters)
        lend = self.state.can.lend

        def uses(b: CanBusConfig, a: dict[str, Any]) -> bool:
            if b.adapter.backend not in (a.get("backend"), "auto"):
                return False
            if a.get("backend") == "pythoncan":   # (its interface and channel, or a serial)
                pa = b.adapter.pythoncan
                if pa.interface != a.get("interface"):
                    return False
                serial = ((a.get("adapter") or {}).get("match") or {}).get("serial") or ""
                if b.adapter.match.serial and serial:
                    return b.adapter.match.serial.strip().rpartition("-")[2] == serial
                return str(pa.channel or "0") == str(a.get("channel"))
            # (a lent adapter's copy through USB/IP on this computer may take its name: it is
            # no adapter of the bus that lent it)
            return b.adapter.channel == a.get("channel") and not (
                a.get("via_usbip") and lend.is_lent(b.id))

        for a in found:
            a["used_by"] = [b.label() for b in self.state.config.can_buses if uses(b, a)]
        return JSONResponse({"adapters": found})

    async def list_buses(self, request: Request, c: Caller) -> Response:
        return JSONResponse({"buses": [self._view(b) for b in self.state.config.can_buses]})

    async def get_bus(self, request: Request, c: Caller) -> Response:
        bus = self._bus(request)
        return JSONResponse(self._view(bus)) if bus is not None else _not_found(c)

    def _edited(self, bus: CanBusConfig, failed: list[str], status: int = 200,
                **extra: Any) -> JSONResponse:
        view = self._view(bus)
        if warnings := bus.input_warnings() + [f for f in failed if f.startswith(
                f"{bus.label()}:")]:
            view["warnings"] = warnings
        view["saved"] = False   # (live: .../save-default keeps it)
        view.update(extra)
        return JSONResponse(view, status_code=status)

    async def create_bus(self, request: Request, c: Caller) -> Response:
        """POST /buses: a new bus from the body (CanBusConfig's JSON; the server gives the
        id). Started when it is enabled."""
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        body.pop("id", None)
        for key in ("status", "live_change", "saved"):   # (what an answer has besides)
            body.pop(key, None)
        cleared = _secrets_cleared(body)
        try:
            bus = self._read_bus(body)
        except _BAD_INPUT as e:
            return _error(400, "validation", str(e))
        _keep_secrets(bus, None, cleared)
        cfg = self.state.config
        try:
            async with self.state.edit_config():
                if problem := cfg.can_bus_problem(bus):
                    raise ConfigError(problem)
                cfg.can_buses.append(bus)
        except ConfigError as e:
            return _not_saved(e)
        failed = await self._apply()
        self._log(c, f"CAN bus created: {bus.label()}")
        self._audit(c, "can_bus_create", f"{bus.label()} (live)")
        await self._note(bus.id, "live-change", c, change="added", name=bus.label())
        resp = self._edited(bus, failed, 201)
        resp.headers["Location"] = proxy.url(request, f"{API_BASE if c.rest else UI_BASE}"
                                                      f"/buses/{bus.id}")
        return resp

    async def _replace(self, request: Request, c: Caller, patch: bool) -> Response:
        bid = request.path_params["bid"]
        if self._bus(request) is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        for key in ("status", "live_change", "saved"):   # (what an answer has besides)
            body.pop(key, None)
        cleared = _secrets_cleared(body)
        cfg = self.state.config
        try:
            async with self.state.edit_config():
                existing = cfg.get_can_bus(bid)
                if existing is None:
                    return _not_found(c)
                if patch:
                    from ..api import merge_patch  # (api.py imports this module)
                    changes = body.get("bus")
                    before = existing.to_dict()
                    body = merge_patch(before, body)
                    if isinstance(changes, dict) and isinstance(body.get("bus"), dict):
                        unused_settings_off(changes, body["bus"], before["bus"])
                body["id"] = bid
                try:
                    bus = self._read_bus(body)
                except _BAD_INPUT as e:
                    return _error(400, "validation", str(e))
                _keep_secrets(bus, existing, cleared)
                was, now = existing.to_dict(), bus.to_dict()
                same = was == now
                if not same:
                    if problem := cfg.can_bus_problem(bus):
                        raise ConfigError(problem)
                    cfg.can_buses[cfg.can_buses.index(existing)] = bus
        except ConfigError as e:
            return _not_saved(e)
        if not same:   # (before the hub follows: it may start afresh)
            await self._note(bid, "live-change", c, change="changed", sections=sorted(
                k for k in set(was) | set(now) if was.get(k) != now.get(k)))
        failed = [] if same else await self._apply()
        if not same:
            self._log(c, f"CAN bus {'patched' if patch else 'updated'}: {bus.label()}")
            self._audit(c, "can_bus_update", f"{bus.label()} (live)")
        return self._edited(bus, failed, changed=not same)

    async def update_bus(self, request: Request, c: Caller) -> Response:
        """PUT /buses/{bid}: the body replaces the bus (what it leaves out: the defaults)."""
        return await self._replace(request, c, patch=False)

    async def patch_bus(self, request: Request, c: Caller) -> Response:
        """PATCH /buses/{bid}: an RFC 7396 JSON merge patch on the stored bus."""
        return await self._replace(request, c, patch=True)

    async def delete_bus(self, request: Request, c: Caller) -> Response:
        bid = request.path_params["bid"]
        cfg = self.state.config
        gone: Optional[CanBusConfig] = None
        from ...can.history import bus_event
        try:
            async with self.state.edit_config():
                gone = cfg.get_can_bus(bid) if valid_mapping_id(bid) else None
                if gone is not None:
                    cfg.can_buses.remove(gone)
                    # (now, while its line is open: its history stays, the manifest says
                    # deleted)
                    bus_event(self.state, bid, "live-change", **self._who(c),
                              change="removed")
        except ConfigError as e:
            return _not_saved(e)
        if gone is None:
            return _not_found(c)
        # (live, ser2netweb/live.py: its files stay until the deletion is saved as default,
        # or the next start prunes them; those of a bus config.json doesn't have go now)
        await self._apply()
        if live.saved_can_bus(self.state, bid) is None:
            await asyncio.to_thread(self.state.can.delete_files, bid)
        self._log(c, f"CAN bus deleted: {gone.label()}")
        self._audit(c, "can_bus_delete", f"{gone.label()} (live)")
        return JSONResponse({"deleted": bid, "saved": False,
                             "live_change": live.can_bus_change(self.state, bid)})

    async def _lifecycle(self, request: Request, c: Caller, action: str) -> Response:
        """start / stop (the bus's `enabled`, live as a mapping's: ser2netweb/live.py) and
        restart."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        if action == "restart" and not bus.enabled and aitokens.of_request(request):
            return _stopped(c)
        if no := await device.permit(request, self.state, f"c-{bus.id}", Action(
                aitokens.RESTART, f"{action} the CAN bus")):
            return no
        was_running = self._hub(bus) is not None
        if action == "restart":
            still, bid = device.still(request), bus.id

            def begin() -> None:   # (nothing is waited for any more)
                still()
                self._event(bid, "restart", c)
                device.went(request)   # (also when it doesn't start again)
            await self._history_open(bid)
            try:
                why = await self.state.can.restart(bid, begin)
            except Refused as e:
                return device.ended(request, e)
            if why:
                if not c.rest:   # (the same reason in the page's language)
                    why = (_("The CAN bus is not running: start it first.") if not bus.enabled
                           else _("CAN bus “{0}”: its adapter is lent out over USB/IP.").format(
                               bus.label()) if self.state.can.lend.is_lent(bus.id)
                           else _("“{0}” could not start: {1}").format(bus.label(), why))
                return _error(409, "conflict", why, reason="stopped")
            changed = True
        else:
            stop = action == "stop"
            flipped = False
            try:
                async with self.state.edit_config(backup=False):
                    stored = self.state.config.get_can_bus(bus.id)
                    if stored is None:
                        return _not_found(c)
                    bus = stored
                    if bus.enabled == stop:
                        bus.enabled = not stop
                        flipped = True
            except ConfigError as e:  # (refused: nothing changed; nothing is written)
                return _not_saved(e)
            if flipped:   # (before the hub follows: its stop / start come after)
                await self._note(bus.id, action, c)
            await self._apply()
            changed = flipped or was_running == stop
        self._log(c, f"CAN bus {action}: {bus.label()}")
        # (a restart changes no setting)
        self._audit(c, f"can_bus_{action}", bus.label() + (" (live)" if action != "restart"
                                                           else ""))
        out: dict[str, Any] = {"id": bus.id, "action": action,
                               "status": self.state.can.status(bus.id), "changed": changed,
                               "saved": False,
                               "live_change": live.can_bus_change(self.state, bus.id)}
        return JSONResponse(out)

    async def start_bus(self, request: Request, c: Caller) -> Response:
        return await self._lifecycle(request, c, "start")

    # ------------------------------------------------------------ live and default settings
    async def bus_default(self, request: Request, c: Caller) -> Response:
        """GET .../default: the bus as config.json has it (what the next start runs), its
        secrets masked; 404 for a bus that exists live only."""
        bid = request.path_params["bid"]
        saved = live.saved_can_bus(self.state, bid) if valid_mapping_id(bid) else None
        if saved is None:
            return _not_found(c)
        return JSONResponse({**masked(saved.to_dict()),
                             "live_change": live.can_bus_change(self.state, bid)})

    async def _bus_live(self, request: Request, c: Caller, save: bool) -> Response:
        """POST .../save-default, .../revert (live.py): of one bus, also one deleted live.
        The log lines and audit records are live.py's."""
        bid = request.path_params["bid"]
        if not valid_mapping_id(bid):
            return _not_found(c)
        op = live.save_default if save else live.revert
        try:
            outcome = await op(self.state, mappings=(), can_buses=[bid], ip=c.ip,
                               user=c.label, api=c.rest, actor=acting_user(request))
        except live.UnknownIds:
            return _not_found(c)
        except ConfigError as e:
            if isinstance(e, ConfigWriteError):
                return _error(500, "save_failed", str(e))
            return _error(409, "conflict", str(e))
        from ..api import live_answer  # (api.py imports this module)
        return JSONResponse(live_answer(live.CAN_BUS, bid, outcome,
                                        live.can_bus_change(self.state, bid)))

    async def bus_save_default(self, request: Request, c: Caller) -> Response:
        return await self._bus_live(request, c, save=True)

    async def bus_revert(self, request: Request, c: Caller) -> Response:
        return await self._bus_live(request, c, save=False)

    async def stop_bus(self, request: Request, c: Caller) -> Response:
        return await self._lifecycle(request, c, "stop")

    async def restart_bus(self, request: Request, c: Caller) -> Response:
        return await self._lifecycle(request, c, "restart")

    # ------------------------------------------------------------ what the bus carries
    async def status(self, request: Request, c: Caller) -> Response:
        bus = self._bus(request)
        return JSONResponse(self.state.can.status(bus.id)) if bus is not None \
            else _not_found(c)

    async def ids(self, request: Request, c: Caller) -> Response:
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        hub = self._hub(bus)
        rows = await asyncio.to_thread(hub.ids) if hub is not None else []
        return JSONResponse({"id": bus.id, "ids": rows})

    async def frames(self, request: Request, c: Caller) -> Response:
        """GET .../frames?after=SEQ&limit=N: the ring buffer's frames after SEQ, oldest
        first; `missed`: frames after SEQ the ring no longer has; `next`: the SEQ to ask
        for next. A SEQ past the bus's last frame is of a count before the bus started anew
        (it numbers from 1 again): answered as SEQ 0, `last_seq` below SEQ tells. `since`
        (when this run of the bus started, as in its status) tells a new start also when it
        has passed SEQ already."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        try:
            after = int(request.query_params.get("after", "0"))
            limit = int(request.query_params.get("limit", str(FRAMES_DEFAULT)))
        except ValueError:
            after = limit = -1
        if after < 0 or not 1 <= limit <= FRAMES_MAX:
            return _error(400, "invalid_parameter", f"after: a sequence number (0 or more); "
                          f"limit: 1 to {FRAMES_MAX}" if c.rest else _(
                              "after must be a sequence number and limit 1 to {0}.").format(
                              FRAMES_MAX))
        hub = self._hub(bus)

        def read(after: int = after) -> dict[str, Any]:
            if hub is not None and after > hub.last_seq():
                after = 0
            got = hub.recent(after, limit) if hub is not None else []
            snap = hub.snapshot() if hub is not None else {}
            ring = snap.get("ring") or {"first_seq": 0, "last_seq": 0}
            since = snap.get("since")
            first = ring["first_seq"]
            missed = max(0, first - after - 1) if first and after < first else 0
            return {"id": bus.id, "since": since, "frames": [frame_json(f) for f in got],
                    "first_seq": first, "last_seq": ring["last_seq"], "missed": missed,
                    "next": got[-1].seq if got else max(after, first - 1 if first else 0)}

        return JSONResponse(await asyncio.to_thread(read))

    async def pcap(self, request: Request, c: Caller) -> Response:
        """GET .../pcap: the bus's frames from now on as a live pcapng stream (both
        directions, error frames too), read only, until the bus stops or the client goes:
        `curl -sN -H "Authorization: Bearer TOKEN" URL | wireshark -k -i -`. A session of
        the bus for as long as it runs (kind pcap); as many at a time as native streams
        (can_stream.PCAP_STREAMS, counted apart from them)."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        from ...can.services.pcap import MEDIA_TYPE, pcapng_stream
        from .. import auth
        from .can_stream import ACCESS_RECHECK_S, PCAP_STREAMS, access_holds
        stem = _FILE_STEM.sub("_", bus.label()).strip("._") or bus.id
        head = {"Content-Disposition": f'inline; filename="{stem}.pcapng"',
                "Cache-Control": "no-store"}
        if request.method == "HEAD":   # (the head alone: a stream would never end)
            return StreamingResponse(_nothing(), media_type=MEDIA_TYPE, headers=head)
        if why := PCAP_STREAMS.admit(c.user, bus.id):
            return _error(409, "conflict", why if c.rest else _(
                "Too many pcapng streams of this CAN bus are open."), reason="busy")
        self._audit(c, "can_pcap", f"{bus.label()}: live pcapng stream")
        # (as the native stream: it ends once the token or the session no longer lets in)
        check = (("token", auth.bearer_token(request)) if c.rest else
                 ("session", auth.cookie(request, auth.SESSION_COOKIE)))
        headers = request.headers

        async def body() -> AsyncGenerator[bytes, None]:
            frames = pcapng_stream(hub, user=c.user, role=c.role, peer=c.ip, kind="pcap",
                                   bus_name=bus.label(), recheck_s=ACCESS_RECHECK_S,
                                   still=lambda: access_holds(self.state, c, check, headers))
            try:
                async for chunk in frames:
                    yield chunk
            finally:
                await frames.aclose()

        return _PcapStream(body(), lambda: PCAP_STREAMS.leave(c.user, bus.id),
                           media_type=MEDIA_TYPE, headers=head)

    # ------------------------------------------------------------ transmission
    def _submit(self, hub: CanHub, bus: CanBusConfig, c: Caller, reqs: list[TxRequest],
                refs: list[int]) -> SendBatch:
        """Queues the caller's frames (their refs 1..n, `refs` the client's own) in a
        session of their own: the batch that goes on until each has its result."""
        from ...can.hub import TxResultSink
        sink = TxResultSink(asyncio.get_running_loop(), len(reqs))
        session = self._session(hub, c, sink)
        longest = max(r.max_age_ns / 1e9 if r.max_age_ns else max(1, bus.tx.max_age_ms) / 1000
                      for r in reqs)
        batch = SendBatch(bus.id, c.user, refs, hub, session, sink, longest + SEND_LINGER_S)
        try:
            hub.submit(session, reqs)
        except BaseException:
            batch.finish()
            raise
        return batch

    async def send(self, request: Request, c: Caller) -> Response:
        """POST .../send?wait=SECONDS: one frame (an object) or a list of them ({"frames":
        [...]} too); the result of each, in their order, once its echo came (waiting up to
        `wait` seconds, SEND_WAIT_S by default, at most SEND_WAIT_MAX_S): sent (seq, ts,
        hw), a refusal code, expired, failed, or queued (not out yet: it may still go, or
        expire). `batch` names the call's frames for GET / DELETE .../send/{batch} (null
        when the bus has SEND_BATCHES_MAX running already), `done` says every frame has its
        result. The wait runs on the event loop; the batch goes on after the answer."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        wait = _wait_param(request, SEND_WAIT_S)
        if wait is None:
            return self._bad_wait(c)
        body, bad = await _json_body(request)
        if bad is not None:
            return bad
        if isinstance(body, dict) and isinstance(body.get("frames"), list):
            body = body["frames"]
        items = body if isinstance(body, list) else [body]
        if not items or len(items) > SEND_MAX:
            return _error(400, "validation", f"1 to {SEND_MAX} frames" if c.rest else _(
                "Send 1 to {0} frames at a time.").format(SEND_MAX))
        reqs: list[TxRequest] = []
        refs: list[int] = []
        for i, item in enumerate(items):
            try:
                req, ref = send_request(item, i + 1)
            except _BAD_INPUT as e:
                return _error(400, "validation", f"frame {i + 1}: {e}" if c.rest else _(
                    "Frame {0}: {1}").format(i + 1, e))
            reqs.append(req)
            refs.append(ref)
        if self._hub(bus) is None:
            return _stopped(c)
        if aitokens.of_request(request) is not None:   # (none waits long in the queue)
            most = min(max(1, bus.tx.max_age_ms), device.CAN_MAX_AGE_MS) * 1_000_000
            reqs = [r._replace(max_age_ns=min(r.max_age_ns or most,
                                              device.CAN_MAX_AGE_MS * 1_000_000)) for r in reqs]
        if no := await device.permit(request, self.state, f"c-{bus.id}",
                                     device.can_frames(reqs)):
            return no
        bus = self._bus(request)   # (a person may have been waited for)
        if bus is None:
            return _not_found(c)
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        batch = self._submit(hub, bus, c, reqs, refs)
        batch.tell = device.later(request)
        kept = batches_of(self.state).add(batch)
        why: Optional[Refused] = None
        if not batch.sink.complete:
            # (whoever takes the bus from an assistant token: what it still has queued never goes)
            device.lasting(request, batch.sink.done, batch.cancel)
            if wait > 0:
                try:
                    await device.during(request, _done_within(batch.sink.done, wait))
                except Refused as e:
                    why = e
        batch.settle()
        answer = batch.view(bus.id, answer=True)
        if not kept:
            answer["batch"] = None
        if why is not None:
            return device.refused(why, **answer, sent=batch.told()[1])
        return JSONResponse(answer)

    def _batch(self, request: Request, c: Caller,
               bus: CanBusConfig) -> Optional[SendBatch]:
        """The send batch the request names when the caller may see it (its sender, an
        admin)."""
        found = batches_of(self.state).get(bus.id, request.path_params["batch"])
        if found is None or (found.owner != c.user and c.role != "admin"):
            return None
        return found

    @staticmethod
    def _bad_wait(c: Caller) -> JSONResponse:
        return _error(400, "invalid_parameter", f"wait: 0 to {SEND_WAIT_MAX_S:g} seconds"
                      if c.rest else _("wait must be 0 to {0} seconds.").format(
                          f"{SEND_WAIT_MAX_S:g}"))

    @staticmethod
    def _no_batch(c: Caller) -> JSONResponse:
        minutes = f"{SEND_KEEP_S / 60:g}"
        return _error(404, "not_found", f"no send of yours has this batch id (one that ended "
                      f"is kept {minutes} minutes)" if c.rest else _(
                          "No such batch of frames (one that ended is kept {0} minutes)."
                      ).format(minutes))

    async def send_batch(self, request: Request, c: Caller) -> Response:
        """GET .../send/{batch}?wait=SECONDS&results=false: what became of the frames of a
        send (state running or done, summary, each frame's result unless results=false),
        once it is done or after `wait` seconds (0 by default, at most SEND_WAIT_MAX_S; the
        wait runs on the event loop)."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        wait, results = _wait_param(request, 0.0), _results_param(request)
        if wait is None:
            return self._bad_wait(c)
        if results is None:
            return self._bad_results(c)
        batch = self._batch(request, c, bus)
        if batch is None:
            return self._no_batch(c)
        if wait > 0 and batch.finished is None and not batch.sink.complete:
            try:
                await device.reading(request, self.state, _done_within(batch.sink.done, wait))
            except Refused as e:
                return device.refused(e)
        batch.settle()
        return Response(batch.body(bus.id, results), media_type="application/json")

    @staticmethod
    def _bad_results(c: Caller) -> JSONResponse:
        return _error(400, "invalid_parameter", "results: true or false" if c.rest
                      else _("results must be true or false."))

    async def send_cancel(self, request: Request, c: Caller) -> Response:
        """DELETE .../send/{batch}: drops the frames of a send that are still queued (failed
        cancelled) and answers as GET does, once the frames in the adapter are done too
        (waiting up to SEND_WAIT_S; those can't be taken back: they go out, fail, or the
        batch ends at its time); a batch that ended stays as it is."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        results = _results_param(request)
        if results is None:
            return self._bad_results(c)
        batch = self._batch(request, c, bus)
        if batch is None:
            return self._no_batch(c)
        dropped = batch.cancel()
        if dropped:
            self._audit(c, "can_send_cancel", f"{bus.label()}: batch {batch.id}, {dropped} "
                        "queued frame(s) dropped")
        if batch.finished is None and not batch.sink.complete:
            await asyncio.wait({batch.sink.done}, timeout=SEND_WAIT_S)
        batch.settle()
        return Response(batch.body(bus.id, results), media_type="application/json")

    # ------------------------------------------------------------ periodic list
    def _jobs_view(self, bus: CanBusConfig) -> dict[str, Any]:
        hub = self._hub(bus)
        running = {j["id"]: j for j in (hub.periodic_list() if hub is not None else [])}
        jobs = []
        for job in bus.tx.periodic:
            row = dataclasses.asdict(job)
            live = running.get(job.id) if running.get(job.id, {}).get("owned") else None
            row["running"] = live is not None
            for key in ("sent", "skipped", "failed", "measured_period_ms"):
                row[key] = live.get(key) if live is not None else None
            jobs.append(row)
        streams = [j for j in running.values() if not j.get("owned")]
        return {"id": bus.id, "periodic": jobs, "session_jobs": streams}

    async def periodic_list(self, request: Request, c: Caller) -> Response:
        """The bus's periodic list (tx.periodic, sent while transmission is allowed), and
        the periodic frames that clients of the stream added for as long as they stay."""
        bus = self._bus(request)
        return JSONResponse(self._jobs_view(bus)) if bus is not None else _not_found(c)

    async def periodic_add(self, request: Request, c: Caller) -> Response:
        """POST .../periodic: a frame for the periodic list ({"can_id", "data", "fd",
        "brs", "period_ms", "enabled", "note"}); saved in the bus's tx.periodic."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        body.pop("id", None)
        try:
            job = _read_job(body)
            job_problem(job, bus.bus.fd)
            if not id_allowed(allow_ids_ranges(bus.tx.allow_ids),
                              parse_id(job.can_id) & ~CAN_RTR_FLAG):
                raise ConfigError(_("The identifier {0} is not one this bus may send "
                                    "(tx.allow_ids).").format(job.can_id))
        except _BAD_INPUT as e:
            return _error(400, "validation", str(e))
        hub = self._hub(bus)
        holder = hub.lock_holder("tx") if hub is not None else None
        if holder is not None and holder != c.user:
            return _error(409, "conflict", f"{holder} holds the transmit lock" if c.rest
                          else _hub_text("locked", ""), reason="locked")
        job.id = _new_id()
        try:
            async with self.state.edit_config():
                stored = self.state.config.get_can_bus(bus.id)
                if stored is None:
                    return _not_found(c)
                if len(stored.tx.periodic) >= PERIODIC_MAX:
                    raise ConfigError(_("At most {0} periodic frames.").format(PERIODIC_MAX))
                stored.tx.periodic.append(job)
        except ConfigError as e:
            return _not_saved(e)
        await self._note(bus.id, "live-change", c, change="changed", sections=["tx"],
                         periodic="add", can_id=job.can_id, period_ms=job.period_ms)
        failed = await self._apply()
        detail = f"{bus.label()}: {job.can_id} every {job.period_ms:g} ms"
        self._log(c, f"CAN periodic frame added: {detail}")
        self._audit(c, "can_periodic_add", f"{detail} (live)")
        view = {**self._jobs_view(bus), "job": dataclasses.asdict(job)}
        warnings = [w for w in failed if w.startswith(f"{bus.label()}:")]
        if not bus.tx.enabled or bus.bus.listen_only:
            warnings.append("it is sent once the bus takes part and transmission is on" if
                            c.rest else _("It is sent once the adapter takes part in the bus and "
                                          "transmission is on."))
        if warnings:
            view["warnings"] = warnings
        return JSONResponse(view, status_code=201)

    async def periodic_remove(self, request: Request, c: Caller) -> Response:
        """DELETE .../periodic/{job}: a frame of the periodic list; an admin also ends a
        periodic frame a client of the stream added."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        job_id = request.path_params["job"]
        gone: Optional[PeriodicJob] = None
        try:
            async with self.state.edit_config():
                stored = self.state.config.get_can_bus(bus.id)
                gone = next((j for j in stored.tx.periodic if j.id == job_id),
                            None) if stored is not None else None
                if stored is not None and gone is not None:
                    stored.tx.periodic.remove(gone)
        except ConfigError as e:
            return _not_saved(e)
        if gone is not None:
            await self._note(bus.id, "live-change", c, change="changed", sections=["tx"],
                             periodic="remove", can_id=gone.can_id, period_ms=gone.period_ms)
            await self._apply()
            detail = f"{bus.label()}: {gone.can_id} every {gone.period_ms:g} ms"
            self._log(c, f"CAN periodic frame removed: {detail}")
            self._audit(c, "can_periodic_remove", f"{detail} (live)")
            return JSONResponse({**self._jobs_view(bus), "deleted": job_id})
        hub = self._hub(bus)
        if hub is None or job_id not in {j["id"] for j in hub.periodic_list()}:
            return _error(404, "not_found", "no periodic frame has this id" if c.rest
                          else _("No such periodic frame."))
        if c.role != "admin":
            return _error(403, "forbidden", "a periodic frame of a stream client: an admin "
                          "may end it" if c.rest else _(
                              "That periodic frame belongs to a client of the bus: only an "
                              "admin may end it."))
        from ...can.hub import HubError
        session = self._session(hub, c)
        try:
            hub.periodic_remove(session, job_id)
        except HubError as e:
            return _hub_refused(c, e)
        finally:
            hub.close_session(session)
        self._audit(c, "can_periodic_remove", f"{bus.label()}: {job_id} (a client's)")
        return JSONResponse({**self._jobs_view(bus), "deleted": job_id})

    # ------------------------------------------------------------ settings, flush, restart
    async def _blocking(self, request: Request, c: Caller,
                        call: Callable[[CanHub, Session], Any]) -> Response:
        """`call(hub, session)` in a worker thread with a session of the caller."""
        from ...can.hub import HubError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        session = self._session(hub, c)
        try:
            result = await asyncio.to_thread(call, hub, session)
        except HubError as e:
            return _hub_refused(c, e)
        finally:
            hub.close_session(session)
        return JSONResponse({"id": bus.id, **(result or {"ok": True})})

    async def settings(self, request: Request, c: Caller) -> Response:
        """PUT .../settings: the adapter's bit timing and modes (BusSettings' fields; those
        left out stay as wanted now), applied now (its status: settings.wanted) and written
        into the live bus's `bus` section without a restart of the hub (live.py
        can_settings_live): a live change of the bus, which save-default keeps and revert
        undoes. Admins; operators where the bus allows it (tx.operators_may_configure) and
        nobody else holds its settings lock."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        from ...can.backend import BusSettings
        names = {f.name for f in dataclasses.fields(BusSettings)}
        if unknown := sorted(set(body) - names):
            return _error(400, "validation", (f"not a bus setting: {', '.join(unknown)}"
                                              if c.rest else _("Not a bus setting: {0}.").format(
                                                  ", ".join(unknown))))
        status = self.state.can.status(bus.id) or {}
        wanted = (status.get("settings") or {}).get("wanted") or dataclasses.asdict(
            bus_settings(bus.bus))
        merged = {k: v for k, v in wanted.items() if k in names}
        merged.update(body)
        unused_settings_off(body, merged, wanted)
        try:
            settings = _read_settings(merged)
        except _BAD_INPUT as e:
            return _error(400, "validation", str(e))
        took: list[tuple[Any, dict[str, Any]]] = []   # (the hub, what it took)

        def set_them(hub: Any, s: Any) -> dict[str, Any]:
            result = hub.settings_set(s, settings)
            took.append((hub, result))
            return {"settings": result}

        resp = await self._blocking(request, c, set_them)
        for hub, result in took:
            await live.can_settings_live(self.state, bus.id, hub, result.get("wanted"))
        return resp

    async def flush(self, request: Request, c: Caller) -> Response:
        """POST .../flush: drop what is not on the wire yet (the adapter's queue and every
        client's queued frames: `flushed`)."""
        return await self._blocking(request, c, lambda hub, s: hub.flush(s))

    async def busrestart(self, request: Request, c: Caller) -> Response:
        """POST .../busrestart: leave bus-off now."""
        return await self._blocking(request, c, lambda hub, s: hub.bus_restart(s))

    async def identify(self, request: Request, c: Caller) -> Response:
        """POST .../identify {"seconds": 1..60 (default 5)} (the body is optional): blink
        the adapter's LED, to find it among others (its status' adapter.caps has
        "identify"; on Linux through the ser2netweb helper)."""
        from ...can.hub import IDENTIFY_MAX_S, IDENTIFY_S
        seconds: Any = IDENTIFY_S
        if (await request.body()).strip():
            body, bad = await _json_body(request)
            if bad is not None or (bad := _object(body)) is not None:
                return bad
            seconds = body.get("seconds", IDENTIFY_S)
        if isinstance(seconds, bool) or not isinstance(seconds, int) or \
                not 1 <= seconds <= IDENTIFY_MAX_S:
            return _error(400, "validation", f"seconds: 1 to {IDENTIFY_MAX_S}" if c.rest else _(
                "The LED blinks for 1 to {0} seconds.").format(IDENTIFY_MAX_S))
        from ...can.hub import HubError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        session = self._session(hub, c)
        try:
            result = await asyncio.to_thread(hub.identify, session, seconds)
        except HubError as e:
            if e.code == "not-permitted" and not c.rest:  # (not about the bus's settings)
                return _error(409, "conflict", _("The adapter’s LED can’t be blinked from "
                                                 "here: {0}").format(e.detail), reason=e.code)
            return _hub_refused(c, e)
        finally:
            hub.close_session(session)
        return JSONResponse({"id": bus.id, **result})

    # ------------------------------------------------------------ locks
    async def lock_take(self, request: Request, c: Caller) -> Response:
        """POST .../lock {"kinds": ["tx", "config"] (or one; default tx), "seconds", "note",
        "force" (an admin breaks another's)}: while it is held, only its holder's sessions
        transmit (tx) or change the bus settings (config)."""
        from ...can.hub import HubError
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        body, bad = await _json_body(request)
        if bad is not None or (bad := _object(body)) is not None:
            return bad
        kinds = body.get("kinds", ["tx"])
        kinds = [kinds] if isinstance(kinds, str) else kinds
        note, force = body.get("note", ""), body.get("force", False)
        try:
            from .can_stream import _lock_seconds
            seconds = _lock_seconds(body)
        except ValueError:
            seconds = -1.0
        if (not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds)
                or seconds <= 0 or not isinstance(note, str) or not isinstance(force, bool)):
            return _error(400, "validation", "kinds: tx and/or config; minutes or seconds: a "
                          "number above 0; note: text; force: true or false" if c.rest else _(
                              "A lock has kinds (tx, config), minutes, a note and force."))
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        try:
            lock = hub.lock_take(c.user, kinds, seconds, note, role=c.role, peer=c.ip,
                                 force=force)
        except HubError as e:
            return _hub_refused(c, e)
        return JSONResponse({"id": bus.id, "lock": lock.describe(),
                             "locks": [x.describe() for x in hub.locks()]})

    async def lock_release(self, request: Request, c: Caller) -> Response:
        """DELETE .../lock?kinds=tx,config&force=true: release the caller's locks (an admin
        with force: anybody's)."""
        bus = self._bus(request)
        if bus is None:
            return _not_found(c)
        kinds = [k.strip() for k in request.query_params.get("kinds", "tx,config").split(",")
                 if k.strip()]
        force = request.query_params.get("force", "false").strip().lower() in ("true", "1",
                                                                                "yes")
        hub = self._hub(bus)
        if hub is None:
            return _stopped(c)
        released = hub.lock_release(c.user, kinds, role=c.role, peer=c.ip, force=force)
        return JSONResponse({"id": bus.id, "released": released,
                             "locks": [x.describe() for x in hub.locks()]})


def _read_job(d: dict[str, Any]) -> PeriodicJob:
    """A frame of the periodic list from a request (PeriodicJob's fields; a value that is
    not of its type is refused)."""
    from ...can.config import _read_fields
    from ...config import FieldNote

    notes: list[FieldNote] = []
    names = {f.name for f in dataclasses.fields(PeriodicJob)} - {"id"}
    if unknown := sorted(set(d) - names):
        raise ValueError(_("Not a part of a periodic frame: {0}.").format(", ".join(unknown)))
    job = PeriodicJob(**_read_fields(PeriodicJob, d, notes, "", skip=("id",)))
    for note in notes:
        if note.kind in ("invalid", "switch_text"):
            raise ConfigError(note.error())
    return job


# the time segments of a phase, which decide over its bit rate and sample point
_SEGMENTS = ("tq", "prop_seg", "phase_seg1", "phase_seg2")


def unused_settings_off(changes: dict[str, Any], merged: dict[str, Any],
                        before: dict[str, Any]) -> None:
    """Bus settings a change (`changes`: what it names) leaves without use go back to not
    asked for in `merged` (the change on top of what was there), unless it names them
    itself: they would contradict it. CAN FD switched off (fd as the config reader takes
    it: false, "false", 0 ...) takes what only CAN FD has (fd_non_iso, the TDC settings);
    a TDC mode the values it can't have (tdcv, tdco and tdcf without TDC, tdcv in auto mode,
    where the controller measures it); a bit rate or sample point other than `before`'s the
    time segments of the old one. The pages leave out the fields they hide, so a TDC mode
    changed there comes without them; the client's merged_settings does the same."""
    for phase in ("", "data_"):
        segments = [phase + key for key in _SEGMENTS]
        if any(key in changes and changes[key] != before.get(key)
               for key in (phase + "bitrate", phase + "sample_point")) and not any(
                key in changes for key in segments):
            merged.update({key: 0 for key in segments if merged.get(key)})
    if "fd" in changes and _coerce(changes["fd"], bool) == (True, False):
        for key, value in FD_ONLY.items():
            if key not in changes:
                merged[key] = value
    if "tdc_mode" in changes:
        _ok, mode = _coerce(changes["tdc_mode"], str)
        unused = (("tdcv", "tdco", "tdcf") if mode in ("", "off") else
                  ("tdcv",) if mode == "auto" else ())
        for key in unused:
            if key not in changes:
                merged[key] = 0


def _read_settings(d: dict[str, Any]) -> Any:
    """BusSettings from a request, checked as a bus's settings are (CanBusConfig
    .validate_input: bit rates, sample points, segments)."""
    trial = CanBusConfig.from_dict({"name": "settings", "bus": d,
                                    "adapter": {"backend": "sim", "channel": "settings"}})
    trial.validate_input()
    return bus_settings(trial.bus)


# ---------------------------------------------------------------- the routes
# (method, path under the base, the role it needs, CanCalls method): both route sets
CALLS: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "/adapters", "viewer", "adapters"),
    ("GET", "/buses", "viewer", "list_buses"),
    ("POST", "/buses", "admin", "create_bus"),
    ("GET", "/buses/{bid}", "viewer", "get_bus"),
    ("PUT", "/buses/{bid}", "admin", "update_bus"),
    ("PATCH", "/buses/{bid}", "admin", "patch_bus"),
    ("DELETE", "/buses/{bid}", "admin", "delete_bus"),
    ("POST", "/buses/{bid}/start", "operator", "start_bus"),
    ("POST", "/buses/{bid}/stop", "operator", "stop_bus"),
    ("POST", "/buses/{bid}/restart", "operator", "restart_bus"),
    # live and default settings (ser2netweb/live.py): as an edit of the bus
    ("GET", "/buses/{bid}/default", "viewer", "bus_default"),
    ("POST", "/buses/{bid}/save-default", "admin", "bus_save_default"),
    ("POST", "/buses/{bid}/revert", "admin", "bus_revert"),
    ("GET", "/buses/{bid}/status", "viewer", "status"),
    ("GET", "/buses/{bid}/ids", "viewer", "ids"),
    ("GET", "/buses/{bid}/frames", "viewer", "frames"),
    ("GET", "/buses/{bid}/pcap", "viewer", "pcap"),
    ("POST", "/buses/{bid}/send", "operator", "send"),
    # a send's batch: its sender's (and admins'), others get 404
    ("GET", "/buses/{bid}/send/{batch}", "operator", "send_batch"),
    ("DELETE", "/buses/{bid}/send/{batch}", "operator", "send_cancel"),
    ("GET", "/buses/{bid}/periodic", "viewer", "periodic_list"),
    ("POST", "/buses/{bid}/periodic", "operator", "periodic_add"),
    ("DELETE", "/buses/{bid}/periodic/{job}", "operator", "periodic_remove"),
    ("PUT", "/buses/{bid}/settings", "operator", "settings"),
    ("POST", "/buses/{bid}/flush", "operator", "flush"),
    ("POST", "/buses/{bid}/busrestart", "operator", "busrestart"),
    ("POST", "/buses/{bid}/identify", "operator", "identify"),
    ("POST", "/buses/{bid}/lock", "operator", "lock_take"),
    ("DELETE", "/buses/{bid}/lock", "operator", "lock_release"),
)
# the calls that act on the bus (the handler's name, also of can_tools and can_record: what a
# person did, for the desk, which takes the bus from an assistant then: before it is done, so what
# may be refused is only what they asked for)
ON_THE_BUS = {
    "update_bus": "changed the bus", "patch_bus": "changed the bus",
    "delete_bus": "deleted the bus", "start_bus": "started the bus",
    "stop_bus": "stopped the bus", "restart_bus": "restarted the bus",
    "bus_revert": "put the bus back to default", "send": "asked to send frames",
    "periodic_add": "asked to send periodic frames", "periodic_remove": "stopped periodic frames",
    "settings": "changed the bus settings", "flush": "flushed the transmit path",
    "busrestart": "restarted the adapter after bus-off", "lock_take": "locked the bus",
    "job_start": "started a job", "job_cancel": "stopped a job", "signal_send": "asked to send signals",
    "restbus_start": "started the simulation", "restbus_stop": "stopped the simulation",
    "restbus_reset": "reset the simulation", "restbus_values": "changed the simulation",
    "restbus_send": "asked to send frames of the simulation", "replay_start": "started a replay",
    "replay_history_start": "started a replay", "replay_resume": "went on with a replay",
    "replay_step": "stepped a replay", "replay_pause": "paused a replay",
    "replay_stop": "stopped a replay"}
STREAM_PATH = f"{API_BASE}/buses/{{bid}}/stream"


def _api_endpoint(handler: Handler, role: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        c = caller_of_token(getattr(request.state, "api_token", None), client_ip(request))
        if aitokens.of_request(request) is not None:
            c = dataclasses.replace(c, role=aitokens.role_for(request))
        if c.rank < ROLE_RANK[role]:
            return _error(403, "forbidden", f"an {role} token is needed" if role == "admin"
                          else f"an {role} or admin token is needed")
        return await device.recorded(request, handler(request, c))
    return endpoint


def _ui_endpoint(ctx: Ctx, handler: Handler, role: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        if deny := ctx.require_role(request, role):
            return deny
        c = caller_of_session(request)
        if c is None:  # (the session gate let nothing else in)
            return _error(401, "unauthorized")
        if (how := ON_THE_BUS.get(handler.__name__)) and (bid := request.path_params.get("bid")):
            await person_acts(ctx.state, acting_user(request), [bus_key(bid)], how, c.ip)
        return await handler(request, c)
    return endpoint


def _tool_routes(base: str, state: AppState,
                 wrap: Callable[[Handler, str], Callable[..., Any]]) -> list[Route]:
    """The tools' calls (routes/can_tools.py) and the recordings' (routes/can_record.py),
    with their own body limits."""
    from ..starlette_compat import Route as LimitedRoute
    from .can_record import RECORD_CALLS, CanRecordCalls
    from .can_tools import TOOL_CALLS, CanToolCalls
    tools, records = CanToolCalls(state), CanRecordCalls(state)
    return [*(LimitedRoute(base + path, wrap(getattr(tools, name), role), methods=[method],
                           max_body_size=limit or None)
              for method, path, role, name, limit in TOOL_CALLS),
            *(LimitedRoute(base + path, wrap(getattr(records, name), role), methods=[method],
                           max_body_size=limit or None)
              for method, path, role, name, limit in RECORD_CALLS)]


def api_routes(state: AppState) -> list[Route]:
    """The REST API's CAN calls (build_api_routes takes them in)."""
    calls = CanCalls(state)
    return [*(Route(API_BASE + path, _api_endpoint(getattr(calls, name), role),
                    methods=[method]) for method, path, role, name in CALLS),
            *_tool_routes(API_BASE, state, _api_endpoint)]


def ui_routes(ctx: Ctx) -> list[Route]:
    """The web UI's CAN calls, for the pages."""
    calls = CanCalls(ctx.state)
    return [*(Route(UI_BASE + path, _ui_endpoint(ctx, getattr(calls, name), role),
                    methods=[method]) for method, path, role, name in CALLS),
            *_tool_routes(UI_BASE, ctx.state,
                          lambda handler, role: _ui_endpoint(ctx, handler, role))]


def routes(ctx: Ctx) -> list[BaseRoute]:
    """The web UI's CAN calls and the stream (REST API and web UI both)."""
    from .can_stream import stream_route
    return [*ui_routes(ctx), stream_route(ctx)]
