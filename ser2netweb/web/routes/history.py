"""The traffic history in the web layer (#191, ser2netweb/history/): the calls of the REST
API under /api/v1/history, the same calls for the web UI's History tab under /api/history,
the History tab's pages and the dashboard's one-time notice.

Each call is written once (a handler of the request and the Who) and offered twice, as
the CAN buses' calls are (routes/can.py):
  /api/v1/history/...  the REST API: a bearer token (GuardMiddleware checks it); a token
                       acts with its role (viewer, operator), the scope "History: read"
                       (auth.SCOPE_ROUTES) as an operator would for these calls only.
                       Tokens never act as an admin here: the limits, the default size and
                       deletions answer 403 to every token;
  /api/history/...     the web UI: the session (an open-access visitor too) and, for a
                       change, the X-CSRF-Token header; the limits, the default size and
                       deletions for an admin's session.

Who sees what (the spec's permission table): everybody who may see a line sees its
sessions, line events, size, coverage and chain status; the traffic itself (bytes, CAN
frames: an event's hex, text, Modbus fields, CAN id), a search in it and the downloads
that hold it are for operators, admins and "History: read" tokens. A viewer's events have
no content fields and only the session list can be downloaded. Every download is
audited (history_export / api_history_export: the line, the format, the range and the
filters), and so are the settings and deletions (HistoryManager).

A search in the traffic (text, hex or CAN id) reads at most SCAN_BUDGET_S seconds per page
(the answer says where to go on: "next", "complete": false); each user has one running at
a time (a new one ends the one before) and one whose client went away ends too.
Everything that reads the files runs in a worker thread, never on the event loop."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Iterator, Optional

from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route

from ...config import (CONSOLE_ENCODINGS, HISTORY_MB_MAX, ROLE_RANK, ConfigError,
                       history_key_kind)
from ...history import export as hx
from ...history import records as R
from ...history.manager import bus_key, mapping_key
from ...history.modbus import ModbusDecoder
from ...history.reader import PAGE_MAX, SCAN_BUDGET_S, _Scan
from ...history.segment import read_manifest
from ...i18n import _
from ... import storage
from .common import Ctx, client_ip, current_user

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...state import AppState

API_BASE = "/api/v1/history"
UI_BASE = "/api/history"
EVENTS_DEFAULT = 500      # events in one page by default (the History tab's page)
EVENTS_MAX = 5000         # ... and at most
SESSIONS_DEFAULT = 100
ADMIN_SESSION = "admin-session"   # the role of the calls only an admin's web session makes
NOTICE_FILE = "notice.json"       # data/history/notice.json: the upgrade notice was read
VERIFY_FRESH_S = 5.0      # a verify this recent is answered again instead of being redone
_BOOL = {"1": True, "true": True, "yes": True, "on": True, "0": False, "false": False,
         "no": False, "off": False, "": False}


# ---------------------------------------------------------------------------- who calls
@dataclass(frozen=True)
class Who:
    """Who calls: `user` (an account, a token's audit name), `role`, `label` (the audit
    log's name for the call), `ip`, `rest` (the REST API, else the web UI), `scope` (a
    token's scope, "" for none)."""
    user: str
    role: str
    label: str
    ip: str
    rest: bool
    scope: str = ""

    @property
    def rank(self) -> int:
        return ROLE_RANK.get(self.role, 0)

    @property
    def content(self) -> bool:
        """May it see the traffic itself (and search it, and download it)?"""
        return self.rank >= ROLE_RANK["operator"] or self.scope == "history-read"

    @property
    def admin_session(self) -> bool:
        return not self.rest and self.rank >= ROLE_RANK["admin"]


def who_of_token(request: Request) -> Who:
    from ...config import PersonalToken
    from .. import auth

    token = getattr(request.state, "api_token", None)
    ip = client_ip(request)
    if token is None:   # (no token: the gate let nothing through)
        return Who("api-token", "viewer", "api-token", ip, True)
    user = token.user if isinstance(token, PersonalToken) else token.audit_label
    return Who(user, token.role, token.audit_label, ip, True, auth.token_scope(token))


def who_of_session(request: Request) -> Optional[Who]:
    u = current_user(request)
    if u is None:
        return None
    name = u.username if u.source != "anonymous" else f"(no login) {client_ip(request)}"
    label = u.username if u.source != "anonymous" else "(no login)"
    return Who(name, u.role, label, client_ip(request), False)


def _error(status: int, error: str, detail: str = "") -> JSONResponse:
    return JSONResponse({"error": error, **({"detail": detail} if detail else {})},
                        status_code=status)


def _forbidden_content(who: Who) -> JSONResponse:
    return _error(403, "forbidden", "the traffic itself (bytes, frames, a search in them, a "
                  "download that holds them) is for operators and admins" + (
                      " and tokens with the scope History: read" if who.rest else ""))


# ---------------------------------------------------------------------------- query values
def _flag(request: Request, name: str, default: bool = False) -> bool:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    value = _BOOL.get(raw.strip().lower())
    if value is None:
        raise ValueError(f"{name} is true or false, not {raw!r}")
    return value


def _int(request: Request, name: str, default: Optional[int] = None, lo: int = 0,
         hi: int = 1 << 62) -> Optional[int]:
    raw = request.query_params.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(f"{name} is a whole number, not {raw!r}") from None
    if not lo <= value <= hi:
        raise ValueError(f"{name} is from {lo} to {hi}")
    return value


def _hex_int(raw: str, name: str) -> int:
    try:
        return int(raw.strip(), 16)
    except ValueError:
        raise ValueError(f"{name} is a hexadecimal number, not {raw!r}") from None


def filters_of(request: Request) -> tuple[Optional[int], Optional[int], dict[str, Any]]:
    """(from, to, the reader's filters) of a request's query (from, to, session, dir, type,
    q, qhex, can_id, can_mask). Raises ValueError."""
    q = request.query_params
    start, end = hx.parse_time(q.get("from")), hx.parse_time(q.get("to"))
    flt: dict[str, Any] = {}
    if (sid := _int(request, "session")) is not None:
        flt["session"] = sid
    if q.get("dir"):
        flt["direction"] = q["dir"]
    if q.get("type"):
        flt["types"] = [t for t in q["type"].split(",") if t.strip()]
    if q.get("q"):
        flt["text"] = q["q"]
    if q.get("qhex"):
        flt["hex"] = q["qhex"]
    if q.get("can_id"):
        from ...can.frame import parse_id
        flt["can_id"] = parse_id(q["can_id"])
    if q.get("can_mask"):
        flt["can_mask"] = _hex_int(q["can_mask"], "can_mask")
    return start, end, flt


def _searches_content(flt: dict[str, Any]) -> bool:
    return any(flt.get(k) not in (None, "") for k in ("text", "hex", "can_id"))


class _Searches:
    """One running search in the traffic per user: a new one ends the one before."""

    def __init__(self) -> None:
        self._running: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def begin(self, user: str) -> threading.Event:
        cancel = threading.Event()
        with self._lock:
            old = self._running.get(user)
            self._running[user] = cancel
        if old is not None:
            old.set()
        return cancel

    def end(self, user: str, cancel: threading.Event) -> None:
        with self._lock:
            if self._running.get(user) is cancel:
                del self._running[user]

    def running(self, user: str) -> bool:
        with self._lock:
            return user in self._running


def page_of(reader: Any, start: Optional[int], end: Optional[int], flt: dict[str, Any],
            cursor: Optional[str], limit: int, order: str, budget_s: float,
            cancel: Optional[threading.Event] = None) -> dict[str, Any]:
    """reader.events(), with a way to end it early (`cancel`): blocking."""
    scan = _Scan()
    out: list = []
    full = cancelled = False
    it = reader.iter_events(start, end, cursor=cursor, order=order, scan=scan,
                            deadline=time.monotonic() + budget_s, **flt)
    try:
        for ev in it:
            out.append(ev)
            if len(out) >= limit:
                full = True
                break
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
    finally:
        it.close()
    if full or (cancelled and out):
        nxt: Optional[str] = str(out[-1].no)
    elif (scan.stopped or cancelled) and scan.last is not None:
        nxt = str(scan.last)
    elif scan.stopped or cancelled:
        nxt = cursor
    else:
        nxt = None
    return {"events": out, "next": nxt, "complete": not (full or scan.stopped or cancelled),
            "last": scan.last, "cancelled": cancelled}


class _Pull:
    """A blocking iterator pulled from the event loop piece by piece (asyncio.to_thread),
    closed in its thread when the download ends early (a client that went away)."""

    def __init__(self, it: Iterator[bytes]) -> None:
        self.it = it
        self.lock = threading.Lock()
        self.stopped = False

    def next(self) -> Optional[bytes]:
        with self.lock:
            if self.stopped:
                return None
            try:
                return next(self.it)
            except StopIteration:
                return None

    def stop(self) -> None:
        self.stopped = True
        if self.lock.acquire(blocking=False):
            try:
                _close(self.it)
            finally:
                self.lock.release()
        else:   # (a piece is being made in a worker thread: closed once it is done)
            threading.Thread(target=self._close_later, daemon=True).start()

    def _close_later(self) -> None:
        with self.lock:
            _close(self.it)


def _close(it: Any) -> None:
    close = getattr(it, "close", None)
    if close is not None:
        try:
            close()
        except Exception:  # (a download that ends either way)
            pass


async def _stream(it: Iterator[bytes]) -> AsyncIterator[bytes]:
    pull = _Pull(it)
    try:
        while True:
            piece = await asyncio.to_thread(pull.next)
            if piece is None:
                break
            yield piece
    finally:
        pull.stop()


def _disposition(filename: str) -> str:
    import urllib.parse
    quoted = urllib.parse.quote(filename)
    return (f'attachment; filename="{filename}"' if quoted == filename
            else f"attachment; filename*=utf-8''{quoted}")


# ---------------------------------------------------------------------------- the line
def mapping_of(state: AppState, key: str) -> Any:
    kind = history_key_kind(key)
    if kind is None or kind[0] != "mapping":
        return None
    return state.config.get_mapping(kind[1])


def modbus_mode(state: AppState, key: str) -> str:
    """How the History tab decodes Modbus on the line: "always" (a Modbus gateway),
    "option" (another mapping with a serial port: by a tick), "" (a CAN bus)."""
    m = mapping_of(state, key)
    if m is None:
        return "option" if key.startswith("m-") else ""
    if m.kind == "net" and m.network.protocol == "modbus":
        return "always"
    return "option"


def encoding_of(state: AppState, key: str) -> str:
    m = mapping_of(state, key)
    value = getattr(getattr(m, "options", None), "console_encoding", "utf-8")
    return value if value in CONSOLE_ENCODINGS else "utf-8"


def line_view(item: dict[str, Any], state: AppState) -> dict[str, Any]:
    """A line of HistoryManager.lines() as the REST API and the History tab show it."""
    view = dict(item)
    oldest, newest = item.get("oldest"), item.get("newest")
    view["coverage_s"] = (round((newest - oldest) / 1e9, 3)
                          if oldest is not None and newest is not None else None)
    view["oldest_time"] = hx.iso_utc(oldest) or None
    view["newest_time"] = hx.iso_utc(newest) or None
    if item.get("kind") == "mapping":
        view["encoding"] = encoding_of(state, item["key"])
    view["modbus"] = modbus_mode(state, item["key"])
    return view


async def find_line(state: AppState, key: str) -> Optional[dict[str, Any]]:
    """The line `key` as lines() has it, None when there is no such line or folder."""
    if history_key_kind(key) is None:
        return None
    for item in await state.history.lines():
        if item["key"] == key:
            return line_view(item, state)
    return None


async def quick_line(state: AppState, key: str) -> Optional[dict[str, Any]]:
    """What the reading calls need of the line `key` (kind, label, encoding, modbus),
    without reading every line's usage as lines() does; None when there is no such line
    or folder."""
    kind = history_key_kind(key)
    if kind is None:
        return None
    present = state.history.present().get(key)
    if present is not None:
        label = present[1]
    else:
        folder = os.path.join(state.history.folder, key)
        if not await asyncio.to_thread(os.path.isdir, folder):
            return None
        man = await asyncio.to_thread(read_manifest, folder) or {}
        label = str(man.get("label") or kind[1])
    out = {"key": key, "kind": kind[0], "label": label, "deleted": present is None,
           "modbus": modbus_mode(state, key)}
    if kind[0] == "mapping":
        out["encoding"] = encoding_of(state, key)
    return out


def _modbus_on(state: AppState, request: Request, key: str) -> bool:
    mode = modbus_mode(state, key)
    if mode == "always":
        return _flag(request, "modbus", True)
    return mode == "option" and _flag(request, "modbus", False)


def _session_brief(s: dict[str, Any]) -> dict[str, Any]:
    return {k: s.get(k) for k in ("kind", "user", "peer", "role", "open") if k in s}


def session_view(s: dict[str, Any]) -> dict[str, Any]:
    out = dict(s)
    opened, closed = s.get("opened"), s.get("closed")
    out["duration_s"] = (round((closed - opened) / 1e9, 3)
                         if opened is not None and closed is not None else None)
    return out


# ---------------------------------------------------------------------------- the calls
class HistoryCalls:
    """The calls of the REST API and the web UI (see the module docstring)."""

    def __init__(self, state: AppState) -> None:
        self.state = state
        self.searches = _Searches()
        self._verify_locks: dict[str, asyncio.Lock] = {}
        self._verified: dict[str, tuple[float, dict[str, Any]]] = {}

    @property
    def history(self) -> Any:
        return self.state.history

    async def _line_or_404(self, request: Request, full: bool = False
                           ) -> tuple[str, Optional[dict[str, Any]]]:
        key = str(request.path_params.get("key", ""))
        line = await (find_line if full else quick_line)(self.state, key)
        return key, line

    def _audit(self, who: Who, action: str, detail: str) -> None:
        self.state.audit(who.ip, ("api_" if who.rest else "") + action, detail, user=who.label)

    # ------------------------------------------------------------ lines
    async def lines(self, request: Request, who: Who) -> Response:
        items = await self.history.lines()
        return JSONResponse({"lines": [line_view(i, self.state) for i in items]})

    async def line(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request, full=True)
        if line is None:
            return _error(404, "not_found")
        st = self.history.store(key)
        if st is not None:
            u = st.usage()
            line["records"] = u.get("records")
            line["open_sessions"] = u.get("open_sessions")
        line["content"] = who.content
        return JSONResponse(line)

    # ------------------------------------------------------------ settings
    async def get_settings(self, request: Request, who: Who) -> Response:
        hs = self.state.config.history
        return JSONResponse({"default_mb": hs.default_mb, "max_mb": HISTORY_MB_MAX,
                             "lines": {k: dict(v) for k, v in sorted(hs.lines.items())},
                             "totals": await self.history.totals()})

    async def _body(self, request: Request) -> Any:
        try:
            return await request.json()
        except Exception:
            return None

    async def put_settings(self, request: Request, who: Who) -> Response:
        body = await self._body(request)
        if not isinstance(body, dict) or set(body) != {"default_mb"}:
            return _error(400, "invalid_request", "body {\"default_mb\": N}")
        try:
            await self.history.set_default(body["default_mb"], user=who.label, ip=who.ip)
        except ConfigError as e:
            return _error(400, "validation", str(e))
        return await self.get_settings(request, who)

    async def put_line_settings(self, request: Request, who: Who) -> Response:
        key = str(request.path_params.get("key", ""))
        body = await self._body(request)
        if not isinstance(body, dict):
            return _error(400, "invalid_request",
                          "body {\"mb\": N}, {\"off\": true} or {} (the default size)")
        try:
            await self.history.set_line(key, body, user=who.label, ip=who.ip)
        except ConfigError as e:
            status = 404 if history_key_kind(key) is None or not await asyncio.to_thread(
                self.history.exists, key) else 400
            return _error(status, "not_found" if status == 404 else "validation", str(e))
        line = await find_line(self.state, key)
        return JSONResponse(line or {"key": key})

    async def delete(self, request: Request, who: Who) -> Response:
        key = str(request.path_params.get("key", ""))
        try:
            done = await self.history.delete(key, user=who.label, ip=who.ip)
        except ConfigError as e:
            return _error(404, "not_found", str(e))
        except OSError as e:
            return _error(409, "conflict", f"its files can't be deleted now: {e}")
        return JSONResponse({"key": key, "done": done})

    # ------------------------------------------------------------ sessions, events
    async def sessions(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        try:
            start, end = (hx.parse_time(request.query_params.get("from")),
                          hx.parse_time(request.query_params.get("to")))
            limit = _int(request, "limit", SESSIONS_DEFAULT, 1, PAGE_MAX) or SESSIONS_DEFAULT
            cursor = request.query_params.get("cursor") or None
            if cursor is not None:
                int(cursor)
        except ValueError as e:
            return _error(400, "validation", str(e))
        reader = self.history.reader(key)
        page = await asyncio.to_thread(reader.sessions, start, end, cursor, limit)
        return JSONResponse({"sessions": [session_view(s) for s in page["sessions"]],
                             "next": page["next"]})

    async def events(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        try:
            start, end, flt = filters_of(request)
            limit = _int(request, "limit", EVENTS_DEFAULT, 1, EVENTS_MAX) or EVENTS_DEFAULT
            order = request.query_params.get("order") or "asc"
            if order not in ("asc", "desc"):
                raise ValueError("order is asc or desc")
            cursor = request.query_params.get("cursor") or None
            if cursor is not None:
                int(cursor)
            text = _flag(request, "text") and who.content
            modbus = _modbus_on(self.state, request, key) and who.content
        except ValueError as e:
            return _error(400, "validation", str(e))
        searching = _searches_content(flt)
        if searching and not who.content:
            return _forbidden_content(who)
        reader = self.history.reader(key)
        try:
            await asyncio.to_thread(reader._filter, flt.get("session"), flt.get("direction"),
                                    flt.get("types"), flt.get("text"), flt.get("hex"),
                                    flt.get("can_id"), flt.get("can_mask"))
        except ValueError as e:
            return _error(400, "validation", str(e))
        st = self.history.store(key)
        if st is not None and order == "desc" and cursor is None:
            # (the newest page: what was collected in the last second too)
            await asyncio.wrap_future(st.flush())
        cancel = self.searches.begin(who.user) if searching else threading.Event()
        try:
            task = asyncio.ensure_future(asyncio.to_thread(
                page_of, reader, start, end, flt, cursor, limit, order, SCAN_BUDGET_S, cancel))
            while not task.done():
                await asyncio.wait({task}, timeout=0.25)
                if not task.done() and await request.is_disconnected():
                    cancel.set()   # (the client went away: the search ends)
            page = task.result()
        finally:
            if searching:
                self.searches.end(who.user, cancel)
        evs = page["events"]
        decoded: dict[int, list[dict[str, Any]]] = {}
        if modbus and evs:
            dec = ModbusDecoder(tcp=True)
            for ev in sorted(evs, key=lambda e: e.no):
                dec.feed(ev)
            decoded = dec.decoded
        encoding = line.get("encoding", "utf-8")
        table = await asyncio.to_thread(reader.session_table) if evs else {}
        out = []
        for ev in evs:
            d = ev.to_dict(content=who.content)
            if text and ev.type in R.DATA_TYPES and ev.type not in R.CAN_TYPES:
                d["text"] = hx.text_of(ev.data, encoding)
            if ev.no in decoded:
                d["modbus"] = decoded[ev.no]
            out.append(d)
        sessions = {str(sid): _session_brief(table[sid]) for sid in
                    sorted({ev.sid for ev in evs if ev.sid and ev.sid in table})}
        return JSONResponse({"events": out, "next": page["next"], "complete": page["complete"],
                             "last": page["last"], "cancelled": page["cancelled"],
                             "content": who.content, "sessions": sessions})

    # ------------------------------------------------------------ downloads, verify
    async def export(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        fmt = request.query_params.get("format") or "text"
        try:
            info = hx.check(fmt, line["kind"])
            start, end, flt = filters_of(request)
            gzip = _flag(request, "gzip")
            utc = _flag(request, "utc")
            modbus = _modbus_on(self.state, request, key)
            content = request.query_params.get("content") or "hex"
            if content not in hx.CONTENT_MODES:
                raise ValueError(f"content is one of {', '.join(hx.CONTENT_MODES)}")
        except hx.FormatUnavailable as e:
            return _error(501, "unavailable", str(e))
        except ValueError as e:
            return _error(400, "validation", str(e))
        if (info.content or _searches_content(flt)) and not who.content:
            return _forbidden_content(who)
        reader = self.history.reader(key)
        st = self.history.store(key)
        head = None
        if st is not None:   # (what was collected in the last second too)
            await asyncio.wrap_future(st.flush())
            if fmt == "raw":
                head = await asyncio.wrap_future(st.chain_head())
        from ...config import node_label
        try:
            pieces = hx.iter_export(reader, fmt, start, end, flt, gzip, key=key,
                                    label=line["label"], encoding=line.get("encoding", "utf-8"),
                                    modbus=modbus, content=content, utc=utc, head=head,
                                    node=node_label(self.state.config.admin_ui))
        except hx.FormatUnavailable as e:
            return _error(501, "unavailable", str(e))
        except ValueError as e:
            return _error(400, "validation", str(e))
        span = (f"{hx.iso_utc(start) or '…'} .. {hx.iso_utc(end) or '…'}")
        shown = ", ".join(f"{k}={v}" for k, v in sorted(flt.items()))
        self._audit(who, "history_export",
                    f"{key} ({line['label']}): {fmt}{' gz' if gzip else ''} {span}"
                    + (f" [{shown}]" if shown else ""))
        name = hx.filename(line["label"], fmt, start, end, gzip)
        return StreamingResponse(_stream(pieces), media_type=hx.media_type(fmt, gzip),
                                 headers={"Content-Disposition": _disposition(name),
                                          "X-Content-Type-Options": "nosniff"})

    async def verify(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        lock = self._verify_locks.setdefault(key, asyncio.Lock())
        async with lock:
            last = self._verified.get(key)
            if last is not None and time.monotonic() - last[0] < VERIFY_FRESH_S:
                result = last[1]
            else:
                result = await self.history.verify(key)
                self._verified[key] = (time.monotonic(), result)
                if result.get("status") == "broken":
                    note_broken(self.state, key, line.get("label", key), result)
        return JSONResponse(result)


def note_broken(state: AppState, key: str, label: str, result: dict[str, Any]) -> None:
    """A chain found broken: the log, and the notification history_broken."""
    text = (f"history {key} ({label}): the hash chain is broken at segment "
            f"{result.get('broken_at')}: {result.get('problem', '')}")
    state.log(f"WARNING: {text}")
    notifier = getattr(state, "notifier", None)
    if notifier is not None:
        notifier.emit("history_broken", key, label, text)


# ---------------------------------------------------------------------------- the routes
# (method, path under the base, the role it needs, HistoryCalls method)
CALLS: tuple[tuple[str, str, str, str], ...] = (
    ("GET", "", "viewer", "lines"),
    ("GET", "/settings", "viewer", "get_settings"),
    ("PUT", "/settings", ADMIN_SESSION, "put_settings"),
    ("GET", "/{key}", "viewer", "line"),
    ("DELETE", "/{key}", ADMIN_SESSION, "delete"),
    ("GET", "/{key}/sessions", "viewer", "sessions"),
    ("GET", "/{key}/events", "viewer", "events"),
    ("GET", "/{key}/export", "viewer", "export"),
    ("GET", "/{key}/verify", "viewer", "verify"),
    ("PUT", "/{key}/settings", ADMIN_SESSION, "put_line_settings"),
)
Handler = Callable[["Request", Who], Awaitable[Response]]


def _api_endpoint(handler: Handler, role: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        who = who_of_token(request)
        if role == ADMIN_SESSION:
            return _error(403, "forbidden", "the traffic history's sizes and deletions are "
                          "changed by an admin in the web UI (Settings → Traffic history, a "
                          "line's History tab): no API token changes them")
        if who.rank < ROLE_RANK[role] and not who.scope:
            return _error(403, "forbidden", f"an {role} or admin token is needed")
        return await handler(request, who)
    return endpoint


def _ui_endpoint(ctx: Ctx, handler: Handler, role: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        if deny := ctx.require_role(request, "admin" if role == ADMIN_SESSION else role):
            return deny
        who = who_of_session(request)
        if who is None:
            return _error(401, "unauthorized")
        return await handler(request, who)
    return endpoint


def api_routes(state: AppState) -> list[Route]:
    """The REST API's history calls (build_api_routes takes them in)."""
    calls = HistoryCalls(state)
    return [Route(API_BASE + path, _api_endpoint(getattr(calls, name), role),
                  methods=[method]) for method, path, role, name in CALLS]


# ---------------------------------------------------------------------------- the pages
def history_context(state: AppState, request: Request, key: str, label: str) -> dict[str, Any]:
    """What _history.html needs to show the History tab of a line (no I/O: the tab asks
    /api/history/<key> for the rest)."""
    u = current_user(request)
    rank = ROLE_RANK.get(getattr(u, "role", ""), 0)
    kind = "can" if key.startswith("c-") else "mapping"
    content = rank >= ROLE_RANK["operator"]
    return {"key": key, "label": label, "kind": kind, "content": content,
            "is_admin": rank >= ROLE_RANK["admin"], "modbus": modbus_mode(state, key),
            "encoding": encoding_of(state, key),
            "formats": [{"name": f.name, "title": f.title} for f in hx.formats_for(kind, content)],
            "default_mb": state.config.history.default_mb, "max_mb": HISTORY_MB_MAX,
            "page": EVENTS_DEFAULT}


def ui_routes(ctx: Ctx) -> list[BaseRoute]:
    """The web UI's history calls (/api/history/...) and the History pages."""
    state = ctx.state
    calls = HistoryCalls(state)

    async def history_page(request: Request) -> Response:
        """GET /history/<key>: a line's History tab on a page of its own (a deleted line's
        too, from Settings → Traffic history)."""
        if deny := ctx.require_role(request, "viewer"):
            return deny
        key = str(request.path_params["key"])
        line = await find_line(state, key)
        if line is None:
            return HTMLResponse(_("There is no traffic history of that mapping or CAN bus."),
                                status_code=404)
        return ctx.render(request, "history.html", line=line,
                          history=history_context(state, request, key, line["label"]))

    async def mapping_panel(request: Request) -> Response:
        """GET /api/mappings/<mid>/history: the History tab of a mapping, for the
        dashboard's panel."""
        if deny := ctx.require_role(request, "viewer"):
            return deny
        m = state.config.get_mapping(str(request.path_params["mid"]))
        if m is None:
            return HTMLResponse(_("Mapping not found"), status_code=404)
        key = mapping_key(m.id)
        return await ctx.arender(request, "_history_panel.html", mapping_name=m.name,
                                 history=history_context(state, request, key, m.name))

    return [
        *(Route(UI_BASE + path, _ui_endpoint(ctx, getattr(calls, name), role),
                methods=[method]) for method, path, role, name in CALLS),
        Route("/history/{key}", history_page),
        Route("/api/mappings/{mid}/history", mapping_panel),
    ]


def routes(ctx: Ctx) -> list[BaseRoute]:
    return ui_routes(ctx)


# ---------------------------------------------------------------------------- the notice
def _notice_path(state: AppState) -> str:
    return os.path.join(state.data_dir, "history", NOTICE_FILE)


async def upgrade_notice(state: AppState) -> Optional[dict[str, Any]]:
    """The dashboard's one-time notice for admins that every line records its traffic:
    {"lines", "reserved" (bytes the limits add up to), "text"}; None once an admin read
    it (data/history/notice.json) or while there is no line."""
    if await asyncio.to_thread(os.path.exists, _notice_path(state)):
        return None
    hs = state.config.history
    keys = [mapping_key(m.id) for m in state.config.mappings] + \
        [bus_key(b.id) for b in state.config.can_buses]
    limits = [mb for k in keys if (mb := hs.limit_mb(k)) is not None]
    if not limits:
        return None
    reserved = sum(limits) * 1024 * 1024
    return {"lines": len(limits), "reserved": reserved,
            "reserved_text": storage.size_text(reserved)}


async def dismiss_notice(state: AppState, user: str) -> None:
    def write() -> None:
        path = _notice_path(state)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)   # (private)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"read_by": user, "at": time.time()}, fh)
        os.replace(tmp, path)
    await asyncio.to_thread(write)


async def settings_view(state: AppState) -> dict[str, Any]:
    """Settings → Traffic history: the default size, each line (used, limit, coverage,
    chain), the deleted lines, the disk."""
    items = [line_view(i, state) for i in await state.history.lines()]
    return {"default_mb": state.config.history.default_mb, "max_mb": HISTORY_MB_MAX,
            "lines": [i for i in items if not i["deleted"]],
            "deleted": [i for i in items if i["deleted"]],
            "totals": await state.history.totals()}


# ---------------------------------------------------------------------------- OpenAPI
def openapi_schemas() -> dict[str, Any]:
    line = {"type": "object", "description": "A line's traffic history (API 1.10.0, feature "
                                             "`traffic-history`).", "properties": {
        "key": {"type": "string", "description": "m-<mapping id> or c-<CAN bus id>"},
        "kind": {"type": "string", "enum": ["mapping", "can"]},
        "id": {"type": "string"}, "label": {"type": "string"},
        "deleted": {"type": "boolean", "description": "the mapping or bus is gone; its "
                                                      "history is kept until an admin "
                                                      "deletes it"},
        "off": {"type": "boolean", "description": "its history is switched off (what it "
                                                  "has stays)"},
        "limit": {"type": "integer", "nullable": True, "description": "bytes it keeps"},
        "limit_mb": {"type": "integer", "nullable": True},
        "own_limit": {"type": "boolean", "description": "a size of its own (else the "
                                                        "default)"},
        "used": {"type": "integer", "description": "bytes its files take"},
        "oldest": {"type": "integer", "nullable": True, "description": "ns of its oldest "
                                                                       "record"},
        "newest": {"type": "integer", "nullable": True},
        "oldest_time": {"type": "string", "nullable": True},
        "newest_time": {"type": "string", "nullable": True},
        "coverage_s": {"type": "number", "nullable": True,
                       "description": "seconds from the oldest to the newest record"},
        "recording": {"type": "boolean"},
        "paused": {"type": "string", "description": "why it does not write now "
                                                    "(disk-low, write-error; \"\": it does)"},
        "error": {"type": "string"},
        "chain": {"type": "string", "nullable": True,
                  "description": "the last check of its hash chain: verified, broken, empty; "
                                 "null: not checked since the start"},
        "broken_at": {"type": "integer", "nullable": True},
        "anchor": {"type": "object", "nullable": True,
                   "description": "its newest chain head in the audit log"},
        "encoding": {"type": "string", "description": "a mapping's console encoding (the "
                                                      "text of its bytes)"},
        "modbus": {"type": "string", "enum": ["always", "option", ""],
                   "description": "Modbus decoding: always (a Modbus gateway), option "
                                  "(?modbus=1), none (a CAN bus)"}}}
    event = {"type": "object", "description": "One record: no (record number: the cursor), "
                                              "ts (ns), type, sid (session; 0 the device "
                                              "side); a data record's dir and len, and for a "
                                              "token that sees the traffic its hex (a CAN "
                                              "record's can_id and can_flags; ?text=1: text, "
                                              "?modbus=1: modbus); a JSON record's attrs; "
                                              "meta (the Modbus gateway's unit / transaction "
                                              "of a reply).",
             "additionalProperties": True, "properties": {
                 "no": {"type": "integer"}, "ts": {"type": "integer"},
                 "type": {"type": "string", "enum": [n for n in R.NAMES.values()
                                                     if n != "meta"]},
                 "sid": {"type": "integer"}, "dir": {"type": "string"},
                 "len": {"type": "integer"}, "hex": {"type": "string"},
                 "text": {"type": "string"}, "can_id": {"type": "integer"},
                 "can_flags": {"type": "integer"},
                 "result": {"type": "string", "description": "can_tx: ok, refused, expired, "
                                                             "failed"},
                 "attrs": {"type": "object"}, "meta": {"type": "object"},
                 "modbus": {"type": "array", "items": {"type": "object"},
                            "description": "the Modbus frames it holds: proto (rtu, tcp), "
                                           "unit, fc, function, kind (request, response, "
                                           "exception), address, count, values, "
                                           "exception, crc (ok, bad), tid, summary; a pair's "
                                           "request_no / response_no and rtt_ms"}}}
    return {
        "HistoryLine": line,
        "HistoryLines": {"type": "object", "properties": {"lines": {
            "type": "array", "items": {"$ref": "#/components/schemas/HistoryLine"}}}},
        "HistorySessions": {"type": "object", "properties": {
            "sessions": {"type": "array", "items": {
                "type": "object", "additionalProperties": True,
                "description": "sid, kind, peer, user, role, tls_subject, may_write, "
                               "opened / closed (ns), duration_s, open, reason, bytes_in, "
                               "bytes_out (frames for CAN)"}},
            "next": {"type": "string", "nullable": True, "description": "the cursor of the "
                                                                        "next page"}}},
        "HistoryEvents": {"type": "object", "properties": {
            "events": {"type": "array", "items": {"$ref": "#/components/schemas/"
                                                          "HistoryEvent"}},
            "next": {"type": "string", "nullable": True,
                     "description": "the cursor that goes on in the same order"},
            "complete": {"type": "boolean", "description": "false: the page was cut short "
                                                           "(limit, the scan's time budget, "
                                                           "a newer search of the same "
                                                           "user): go on with next"},
            "last": {"type": "integer", "nullable": True,
                     "description": "the record number the scan got to (a tail goes on "
                                    "after it with order=asc)"},
            "cancelled": {"type": "boolean"}, "content": {"type": "boolean"},
            "sessions": {"type": "object", "description": "the page's sessions: sid -> "
                                                          "kind, user, peer, role, open"}}},
        "HistoryEvent": event,
        "HistoryVerify": {"type": "object", "additionalProperties": True, "properties": {
            "ok": {"type": "boolean"},
            "status": {"type": "string", "enum": ["verified", "broken", "empty"]},
            "broken_at": {"type": "integer", "nullable": True},
            "problem": {"type": "string"}, "segments": {"type": "integer"},
            "anchor": {"type": "string", "nullable": True,
                       "enum": ["matched", "gone", None]}}},
        "HistorySettings": {"type": "object", "properties": {
            "default_mb": {"type": "integer"}, "max_mb": {"type": "integer"},
            "lines": {"type": "object", "description": "key -> {mb: N} | {off: true}"},
            "totals": {"type": "object", "description": "used, planned (the limits added "
                                                        "up), free, total, floor, fits, "
                                                        "short (bytes)"}}},
        "HistoryDeleted": {"type": "object", "properties": {
            "key": {"type": "string"},
            "done": {"type": "string", "enum": ["cleared", "deleted"]}}},
    }


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    key = {"name": "key", "in": "path", "required": True, "schema": {"type": "string"},
           "description": "m-<mapping id> or c-<CAN bus id>"}

    def q(name: str, description: str, kind: str = "string") -> dict[str, Any]:
        return {"name": name, "in": "query", "required": False, "schema": {"type": kind},
                "description": description}

    times = [q("from", "records from this time: RFC 3339 or epoch ns"),
             q("to", "records up to this time")]
    filters = [q("session", "one session's records and the device side's of its time",
                 "integer"),
               q("dir", "data records of this direction only: to, from, A>B, B>A"),
               q("type", "record types, comma-separated (session_open, session_close, "
                         "to_device, from_device, pair, can_rx, can_tx, line_event, gap, "
                         "clock, mark, snapshot)"),
               q("q", "data (or a JSON record) containing this text (ASCII letter case "
                      "aside): operators, admins, History: read"),
               q("qhex", "data containing these bytes (\"01 03\")"),
               q("can_id", "CAN identifier (hex; a 29-bit one ends in x)"),
               q("can_mask", "the bits of can_id compared (hex; default the id and its "
                             "29-bit flag)")]
    never = (" No API token changes it (403 for every token): an admin's session in the "
             "web UI (Settings → Traffic history, a line's History tab) does, audited.")
    roles = (" A viewer token gets no traffic (no hex, text, modbus, can_id; a search in "
             "the traffic is 403); operator and admin tokens and the scope History: read "
             "(a token that reaches the history calls only) do.")
    return {
        "/history": {"get": op("Every line's traffic history: size, limit, coverage, chain",
                               ("200", "HistoryLines", "the lines"),
                               description="The mappings' and CAN buses', and those of "
                                           "lines that are gone (deleted: true).")},
        "/history/settings": {
            "get": op("The traffic history's sizes and the disk",
                      ("200", "HistorySettings", "default size, per-line entries, disk")),
            "put": op("Set the default size of a line's history",
                      ("200", "HistorySettings", "set"), "BadRequest", write=True,
                      body={"required": True, "content": {"application/json": {"schema": {
                          "type": "object", "properties": {
                              "default_mb": {"type": "integer"}}}}}},
                      description="Body {\"default_mb\": 1..100000}." + never)},
        "/history/{key}": {
            "get": op("One line's traffic history", ("200", "HistoryLine", "the line"),
                      "NotFound", parameters=[key]),
            "delete": op("Delete a line's history", ("200", "HistoryDeleted", "done"),
                         "NotFound", "Conflict", write=True, parameters=[key],
                         description="A line that records is cleared (it goes on); a gone "
                                     "line's (or one switched off) folder is deleted." + never)},
        "/history/{key}/settings": {
            "put": op("A line's own size, or off", ("200", "HistoryLine", "set"),
                      "BadRequest", "NotFound", write=True, parameters=[key],
                      body={"required": True, "content": {"application/json": {"schema": {
                          "type": "object"}}}},
                      description="Body {\"mb\": N}, {\"off\": true} or {} (the default "
                                  "size). Lowering it drops the oldest segments." + never)},
        "/history/{key}/sessions": {
            "get": op("The sessions of a line (who, from where, when, how much)",
                      ("200", "HistorySessions", "newest first"), "BadRequest", "NotFound",
                      parameters=[key, *times, q("cursor", "a next of the page before"),
                                  q("limit", "1..10000 (100)", "integer")])},
        "/history/{key}/events": {
            "get": op("The events of a line, filtered, a page at a time",
                      ("200", "HistoryEvents", "a page"), "BadRequest", "NotFound",
                      operator=True,
                      parameters=[key, *times, *filters,
                                  q("cursor", "a next (or last) of a page before"),
                                  q("limit", "1..5000 (500)", "integer"),
                                  q("order", "asc (oldest first) or desc"),
                                  q("text", "1: a mapping's bytes as text too (its console "
                                            "encoding)", "boolean"),
                                  q("modbus", "1: Modbus decoded (a Modbus gateway: on "
                                              "unless 0)", "boolean")],
                      description="A search in the traffic (q, qhex, can_id) reads for at "
                                  "most 3 s per page: complete false and next say where to "
                                  "go on. One search per user at a time." + roles)},
        "/history/{key}/export": {
            "get": {**op("Download a line's history (filtered range, streamed)",
                         ("200", "HistoryLines", "the file"), "BadRequest", "NotFound",
                         operator=True,
                         parameters=[key, q("format", "text, csv, jsonl, pcapng, candump, "
                                                      "asc, trc, blf (CAN buses), raw (the "
                                                      "segments as a .zip), sessions-csv, "
                                                      "sessions-json"),
                                     *times, *filters,
                                     q("gzip", "1: gzip-compressed", "boolean"),
                                     q("utc", "1: times in UTC (text)", "boolean"),
                                     q("content", "text: hex, text or both"),
                                     q("modbus", "1: Modbus decoded (text, csv, jsonl)",
                                       "boolean")],
                         description="Audited (api_history_export). The session lists are "
                                     "for every token; the others hold the traffic." + roles
                                     + " 501 unavailable: BLF without python-can."),
                    "responses": {"200": {"description": "the file", "content": {
                        "application/octet-stream": {"schema": {"type": "string",
                                                                "format": "binary"}}}},
                        "400": {"$ref": "#/components/responses/BadRequest"},
                        "401": {"$ref": "#/components/responses/Unauthorized"},
                        "403": {"$ref": "#/components/responses/Forbidden"},
                        "404": {"$ref": "#/components/responses/NotFound"},
                        "503": {"$ref": "#/components/responses/SetupIncomplete"}}}},
        "/history/{key}/verify": {
            "get": op("Check a line's hash chain", ("200", "HistoryVerify", "the result"),
                      "NotFound", parameters=[key],
                      description="Recomputes the chain from the manifest's anchor through "
                                  "every segment and checks the newest chain head in the "
                                  "audit log: edits and removals, also of the newest "
                                  "segments, are found. It is no protection against root.")},
    }


__all__ = ["API_BASE", "UI_BASE", "CALLS", "HistoryCalls", "Who", "api_routes",
           "dismiss_notice", "history_context", "line_view", "note_broken", "routes",
           "settings_view", "upgrade_notice"]
