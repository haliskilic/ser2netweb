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

What bounds the work (Work, one per AppState for both): an events page reads at most
SCAN_BUDGET_S seconds and holds and answers about PAGE_BYTES at most (the answer says where to
go on: "next", "complete": false; a viewer's page keeps no payload); a user's newer events page
of a line ends the older one, and a page whose client went away ends too. Reads and downloads
run in the history's own few threads (never on the event loop, never in the default pool), at
most USER_READS / USER_DOWNLOADS per user and ALL_READS / ALL_DOWNLOADS for everybody (else
429), DOWNLOADS_RESERVED of the downloads' places for operators and admins only, a viewer's
session lists in places of their own (USER_LISTS / ALL_LISTS), all the calls of one History:
read token together TOKEN_USERS times one user's places, under half of everybody's (acting()).
Reading never seals the block a line is collecting; a download does at most once in
FLUSH_EVERY_S. A download that can't be made whole breaks off (GuardMiddleware lets the error
end the connection), so does one whose client takes less than SLOW_RATE for SLOW_WINDOW_S, and
one whose client went away stops at the next block."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import functools
import inspect
import json
import os
import re
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
from dataclasses import dataclass
from typing import (TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Coroutine, Iterator,
                    NamedTuple, Optional)

from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import BaseRoute, Route

from ...config import (CONSOLE_ENCODINGS, HISTORY_MB_MAX, ROLE_RANK, ConfigError,
                       history_key_kind)
from ...desk import Refused
from ...history import budget, marks
from ...history import export as hx
from ...history import records as R
from ...history.capture import record_event
from ...history.manager import bus_key, mapping_key
from ...history.modbus import ModbusDecoder
from ...history.reader import PAGE_MAX, SCAN_BUDGET_S, _Scan
from ...history.segment import read_manifest
from ...i18n import _
from ... import asyncwait, storage
from . import device
from .common import Ctx, acting_user, client_ip, current_user, has_role, plain_text

if TYPE_CHECKING:
    from starlette.requests import Request

    from ...state import AppState

API_BASE = "/api/v1/history"
UI_BASE = "/api/history"
MARKS_PER_MIN = 60        # marks set on a line in a minute, at most
MARKS_REMEMBERED = 256    # references whose record number is kept
MARK_WAIT_S = 5.0         # for a mark to be written
CLOCK_BACK_NS = 10**9     # a clock this far behind the last mark was set back
EVENTS_DEFAULT = 500      # events in one page by default (the History tab's page)
EVENTS_MAX = 5000         # ... and at most
SESSIONS_DEFAULT = 100
ADMIN_SESSION = "admin-session"   # the role of the calls only an admin's web session makes
NOTICE_FILE = "notice.json"       # data/history/notice.json: the upgrade notice was read
VERIFY_FRESH_S = 5.0      # a verify this recent is answered again instead of being redone
HISTORY_THREADS = 4       # the history's own worker threads: for reads, and for downloads
USER_READS = 2            # events / sessions pages and chain checks a user runs at a time
ALL_READS = 8             # ... all users together
USER_DOWNLOADS = 2        # downloads a user makes at a time
ALL_DOWNLOADS = 4         # ... all users together (a download thread each)
DOWNLOADS_RESERVED = 1    # ... of them only for operators and admins (not History: read)
USER_LISTS = 1            # session-list downloads of a viewer at a time (their own places:
ALL_LISTS = 2             # ... never the operators'), all viewers together
PEER_READS = 6            # requests for cluster nodes' history at a time, USER_READS of them for
#                           one caller (routes/history_nodes.py): fewer than engine/cluster.py
#                           has threads for all peer requests (HTTP_WORKERS), so the cluster
#                           panel and a remote start or stop never wait behind them
SLOW_RATE = 1024          # a download whose client takes less than this (bytes/s) ...
SLOW_WINDOW_S = 60.0      # ... for this long (the time spent waiting on it) is broken off
SLOT_WAIT_S = 3.0         # how long a call waits for a place before it answers 429
PAGE_BYTES = 8 * 1024 * 1024   # an events page's answer at most, about (then cut: "next")
FLUSH_EVERY_S = 5.0       # a download writes the block its line collects at most this often
# (3.6.0) who reads through another node that holds a token for this one (its History
# overview, routes/history_nodes.py): "<node>/<user>", percent-encoded - that node's claim,
# recorded with a download as such (the token is what this node checks)
ACTING_HEADER = "X-Ser2net-Acting-User"
ACTING_MAX = 160
_BOOL = {"1": True, "true": True, "yes": True, "on": True, "0": False, "false": False,
         "no": False, "off": False, "": False}


# ---------------------------------------------------------------------------- who calls
@dataclass(frozen=True)
class Who:
    """Who calls: `user` (an account, a token's audit name), `role`, `label` (the audit
    log's name for the call), `ip`, `rest` (the REST API, else the web UI), `scope` (a
    token's scope, "" for none), `scopes` (all of a token's scopes, 3.6.0)."""
    user: str
    role: str
    label: str
    ip: str
    rest: bool
    scope: str = ""
    scopes: tuple[str, ...] = ()

    @property
    def rank(self) -> int:
        return ROLE_RANK.get(self.role, 0)

    @property
    def content(self) -> bool:
        """May it see the traffic itself (and search it, and download it)? (An assistant token:
        yes, of the lines it may read, which are the only ones it reaches: aitokens.gate.)"""
        from .. import auth
        return self.rank >= ROLE_RANK["operator"] or self.scope == "history-read" \
            or "history-read" in self.scopes or auth.DEVICE_SCOPE in self.scopes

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
    return Who(user, token.role, token.audit_label, ip, True, auth.token_scope(token),
               auth.token_scopes(token))


def who_of_session(request: Request) -> Optional[Who]:
    u = current_user(request)
    if u is None:
        return None
    name = u.username if u.source != "anonymous" else f"(no login) {client_ip(request)}"
    label = u.username if u.source != "anonymous" else "(no login)"
    return Who(name, u.role, label, client_ip(request), False)


def claimed_actor(request: Request, who: Who) -> str:
    """The user another node says it reads for (ACTING_HEADER), made safe for the audit log
    (plain_text: no control or format characters, at most ACTING_MAX); "" when it names none
    or the caller is not another node's history token (a REST call with the scope History:
    read, the only kind another node reads this history with)."""
    if not (who.rest and ("history-read" in who.scopes or who.scope == "history-read")):
        return ""
    raw = urllib.parse.unquote((request.headers.get(ACTING_HEADER) or "")[:600],
                               errors="replace")
    return plain_text(raw, ACTING_MAX)


TOKEN_USERS = 2   # a History: read token's calls: their places, in one user's (Work)


class Place(NamedTuple):
    """Whose call it is, for the history's places and running pages (Work, acting())."""
    user: str
    group: str = ""           # a History: read token: all of its calls together (Work._take)
    privileged: bool = False  # an operator's or admin's: may take the download place kept
    #                           for them (DOWNLOADS_RESERVED)


def acting(request: Request, who: Who) -> Place:
    """Whose call it is, for the history's places and running pages (Work). A History: read
    token (the kind another node reads with, or a collector) is one group: all of its calls
    together have at most TOKEN_USERS times one user's places, and never half of
    everybody's or more. When another node reads with it for its users (claimed_actor),
    each of them has a user's places and pages of their own ("<token>|<user>") within that
    - the name is a claim, so it never adds up to more. An operator or admin (a session,
    or a token without scopes) may take the download place kept for them, which no such
    token takes."""
    privileged = who.rank >= ROLE_RANK["operator"] and not who.scope and not who.scopes
    if not (who.rest and ("history-read" in who.scopes or who.scope == "history-read")):
        return Place(who.user, "", privileged)
    claimed = claimed_actor(request, who)
    return Place(f"{who.user}|{claimed}" if claimed else who.user, who.user, privileged)


def cpu_kind(kind: str, request: Request, who: Who) -> str:
    """The CPU budget's kind of a call (history/budget.py): "relay" for another node's
    (a cluster node's user, a node reading with a History: read token for its user), else
    "search" for a read, "export" for a download."""
    if who.user.startswith("cluster-peer") or claimed_actor(request, who):
        return "relay"
    return "search" if kind == "read" else "export"


class Busy(Exception):
    """No place for the call within SLOT_WAIT_S (answered 429)."""


def _error(status: int, error: str, detail: str = "") -> JSONResponse:
    return JSONResponse({"error": error, **({"detail": detail} if detail else {})},
                        status_code=status)


def _forbidden_content(who: Who) -> JSONResponse:
    # (the details: in the page's language for the web UI, English for the REST API, as
    # its requests run)
    if who.rest:
        return _error(403, "forbidden", "the traffic itself (bytes, frames, a search in "
                      "them, a download that holds them) is for operators and admins and "
                      "tokens with the scope History: read")
    return _error(403, "forbidden", _(
        "the traffic itself (bytes, frames, a search in them, a download that holds them) "
        "is for operators and admins"))


# ---------------------------------------------------------------------------- query values
def _flag(request: Request, name: str, default: bool = False) -> bool:
    raw = request.query_params.get(name)
    if raw is None:
        return default
    value = _BOOL.get(raw.strip().lower())
    if value is None:
        raise ValueError(_("{0} is true or false, not {1}").format(name, repr(raw)))
    return value


def _int(request: Request, name: str, default: Optional[int] = None, lo: int = 0,
         hi: int = 1 << 62) -> Optional[int]:
    raw = request.query_params.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        raise ValueError(_("{0} is a whole number, not {1}").format(name, repr(raw))) from None
    if not lo <= value <= hi:
        raise ValueError(_("{0} is from {1} to {2}").format(name, lo, hi))
    return value


def _hex_int(raw: str, name: str) -> int:
    try:
        return int(raw.strip(), 16)
    except ValueError:
        raise ValueError(_("{0} is a hexadecimal number, not {1}").format(name, repr(raw))) \
            from None


def filters_of(request: Request, times: Optional[dict[str, int]] = None
               ) -> tuple[Optional[int], Optional[int], dict[str, Any]]:
    """(from, to, the reader's filters) of a request's query (from, to, session, dir, type,
    q, qhex, can_id, can_mask); `times`: from / to that name a mark or a record, as looked
    up already (HistoryCalls._times). Raises ValueError."""
    q, times = request.query_params, times or {}
    start, end = (times[k] if k in times else hx.parse_time(q.get(k)) for k in ("from", "to"))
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
        try:   # (said here, as the reader would take it)
            bytes.fromhex(re.sub(r"[\s:,-]", "", q["qhex"]))
        except ValueError:
            raise ValueError(_("qhex is bytes in hexadecimal (01 A2 ff), not {0}").format(
                repr(q["qhex"]))) from None
        flt["hex"] = q["qhex"]
    if q.get("can_id"):
        from ...can.frame import parse_id
        try:
            flt["can_id"] = parse_id(q["can_id"])
        except ValueError:
            raise ValueError(_("can_id is a CAN identifier in hexadecimal (7FF; a 29-bit one "
                               "ends in x, 1FFFFFFFx at most), not {0}").format(
                repr(q["can_id"]))) from None
    if q.get("can_mask"):
        flt["can_mask"] = _hex_int(q["can_mask"], "can_mask")
    return start, end, flt


def _searches_content(flt: dict[str, Any]) -> bool:
    return any(flt.get(k) not in (None, "") for k in ("text", "hex", "can_id"))


# ---------------------------------------------------------------------------- the work
class Work:
    """The history's own worker threads and what bounds them, one per AppState: the REST
    API and the web UI share it (calls_of). Reads (events and sessions pages, chain checks)
    and downloads each have HISTORY_THREADS threads of their own, never the default pool
    that opens serial ports and saves config.json. A user runs at most USER_READS reads and
    USER_DOWNLOADS downloads at a time, all users together ALL_READS and ALL_DOWNLOADS
    (DOWNLOADS_RESERVED of those only for operators and admins); a viewer's session-list
    downloads have places of their own ("list": USER_LISTS, ALL_LISTS), so viewers never
    hold the operators' places; so have the requests for other cluster nodes' history
    ("peer": USER_READS, PEER_READS). A download holds its place until it is sent, so one whose
    client reads slower than SLOW_RATE for SLOW_WINDOW_S is broken off (_Meter). A call
    waits SLOT_WAIT_S for a place, else it answers 429. A newer events page of a user
    on a line ends the older one still running (begin / end): that one answers with what
    it found so far and where to go on."""

    def __init__(self) -> None:
        self.pools = {kind: ThreadPoolExecutor(HISTORY_THREADS,
                                               thread_name_prefix=f"history-{kind}")
                      for kind in ("read", "download")}
        self.limits = {"read": (USER_READS, ALL_READS),
                       "download": (USER_DOWNLOADS, ALL_DOWNLOADS),
                       "list": (USER_LISTS, ALL_LISTS),
                       "peer": (USER_READS, PEER_READS)}
        self._lock = threading.Lock()
        self._held: dict[tuple[str, str], int] = {}
        self._total = dict.fromkeys(self.limits, 0)
        self._running: dict[tuple[str, ...], threading.Event] = {}
        self._flushed: dict[str, float] = {}
        self._heads: dict[str, tuple[float, Any]] = {}

    async def run(self, kind: str, fn: Callable[..., Any], *args: Any,
                  cpu: str = "", cancel: Optional[budget.Flag] = None) -> Any:
        """fn(*args) in the history's threads for `kind` ("read"; "download" and "list"
        share the download threads), holding a place of the CPU budget (history/budget.py)
        for `cpu` (default: "search" for a read, else "export"; cpu_kind())."""
        pool = self.pools["read" if kind == "read" else "download"]
        ctx = contextvars.copy_context()   # (the page's language for what it says)
        return await budget.run(pool, cpu or ("search" if kind == "read" else "export"),
                                functools.partial(ctx.run, fn, *args), cancel=cancel)

    def _take(self, kind: str, user: str, group: str = "", privileged: bool = False) -> bool:
        per_user, everybody = self.limits[kind]
        team = (kind, "\x00" + group)   # (a History: read token's calls together: acting())
        # (a token's calls: TOKEN_USERS times one user's, less than half of everybody's)
        team_max = max(1, min(per_user * TOKEN_USERS, everybody // 2))
        if kind == "download" and not privileged:   # (the place kept for operators)
            everybody -= DOWNLOADS_RESERVED
        with self._lock:
            if self._total[kind] >= everybody or self._held.get((kind, user), 0) >= per_user \
                    or (group and self._held.get(team, 0) >= team_max):
                return False
            self._held[(kind, user)] = self._held.get((kind, user), 0) + 1
            if group:
                self._held[team] = self._held.get(team, 0) + 1
            self._total[kind] += 1
            return True

    async def enter(self, kind: str, user: str, group: str = "", privileged: bool = False,
                    wait_s: float = SLOT_WAIT_S) -> bool:
        """A place for a call of `user` (False: none came free in wait_s); leave() gives
        it back. `group`: the History: read token whose call it is (acting()), all of
        whose calls together have TOKEN_USERS times one user's places at most;
        `privileged`: an operator's or admin's (a download may take the place kept for
        them)."""
        deadline = time.monotonic() + wait_s
        while not self._take(kind, user, group, privileged):
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    def leave(self, kind: str, user: str, group: str = "", privileged: bool = False) -> None:
        with self._lock:
            for k in ((kind, user), (kind, "\x00" + group)) if group else ((kind, user),):
                n = self._held.get(k, 0) - 1
                if n > 0:
                    self._held[k] = n
                else:
                    self._held.pop(k, None)
            self._total[kind] = max(0, self._total[kind] - 1)

    def held(self, kind: str, user: Optional[str] = None) -> int:
        """The places taken now (by `user`; None: by everybody)."""
        with self._lock:
            return self._total[kind] if user is None else self._held.get((kind, user), 0)

    def begin(self, what: tuple[str, ...]) -> threading.Event:
        """A cancel flag for a call (`what`: what it is, whose and of which line); the older
        call of the same `what` still running is told to end."""
        cancel = threading.Event()
        with self._lock:
            old = self._running.get(what)
            self._running[what] = cancel
        if old is not None:
            old.set()
        return cancel

    def end(self, what: tuple[str, ...], cancel: threading.Event) -> None:
        with self._lock:
            if self._running.get(what) is cancel:
                del self._running[what]

    def running(self, what: tuple[str, ...]) -> bool:
        with self._lock:
            return what in self._running

    def flush_due(self, key: str) -> bool:
        """May a download write what the line collected (the block not sealed yet) first?
        At most once in FLUSH_EVERY_S per line: a client that downloads again and again
        must not cut the line's blocks small (they take more room, the history then covers
        less time). The store seals a block every second anyway."""
        now = time.monotonic()
        with self._lock:
            last = self._flushed.get(key)
            if last is not None and now - last < FLUSH_EVERY_S:
                return False
            self._flushed[key] = now
            return True

    async def chain_head(self, key: str, st: Any,
                         before: Optional[Callable[[], Awaitable[None]]] = None) -> Any:
        """The store's chain head for a raw archive, taken (which seals the block) at most
        once in FLUSH_EVERY_S per line; a head a few seconds old is as good an anchor.
        `before`: awaited first when a new head is taken."""
        now = time.monotonic()
        with self._lock:
            kept = self._heads.get(key)
        if kept is not None and now - kept[0] < FLUSH_EVERY_S:
            return kept[1]
        if before is not None:
            await before()
        head = await asyncio.wrap_future(st.chain_head())
        with self._lock:
            self._heads[key] = (time.monotonic(), head)
            self._flushed[key] = time.monotonic()
        return head

    def close(self) -> None:
        for pool in self.pools.values():
            pool.shutdown(wait=False, cancel_futures=True)


RETRY_AFTER = {"Retry-After": "2"}   # (s; every 429 of these calls has it)


def busy_body() -> dict[str, str]:
    return {"error": "busy", "detail": _(
        "too many traffic history calls run now (yours or everybody's): try again in a "
        "moment")}


def _busy() -> JSONResponse:
    return JSONResponse(busy_body(), status_code=429, headers=RETRY_AFTER)


def _dumps(obj: Any) -> bytes:
    """JSON as JSONResponse writes it."""
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=None,
                      separators=(",", ":")).encode("utf-8")


class _Brief:
    """What a page keeps of an event its caller may not see the content of: the event as
    the answer has it (to_dict without content, no meta), not its payload."""

    __slots__ = ("no", "sid", "d")

    def __init__(self, ev: Any) -> None:
        self.no, self.sid = ev.no, ev.sid
        self.d = ev.to_dict(content=False)
        self.d.pop("meta", None)   # (a gateway's unit id, a point's name: not for a viewer)
        attrs = self.d.get("attrs")
        if isinstance(attrs, dict) and attrs.get("what") == "job-end" and "detail" in attrs:
            # (before 3.12.1 it could quote what the job typed or the device answered)
            self.d["attrs"] = {k: v for k, v in attrs.items() if k != "detail"}


def page_of(reader: Any, start: Optional[int], end: Optional[int], flt: dict[str, Any],
            cursor: Optional[str], limit: int, order: str, budget_s: float,
            cancel: Optional[threading.Event] = None,
            size_of: Optional[Callable[[Any], int]] = None,
            max_bytes: Optional[int] = None,
            keep: Optional[Callable[[Any], Any]] = None,
            skip: Optional[Callable[[Any], bool]] = None) -> dict[str, Any]:
    """reader.events() with a way to end it early (`cancel`, looked at every block and
    every event): blocking. With size_of, the page also ends once the events add up to
    max_bytes (what the page holds and answers, about). `keep`: what the page holds of an
    event (default the event). `skip`: whether to leave an event out."""
    scan = _Scan()
    out: list = []
    full = cancelled = False
    total = 0
    it = reader.iter_events(start, end, cursor=cursor, order=order, scan=scan,
                            deadline=time.monotonic() + budget_s, cancel=cancel, **flt)
    try:
        for ev in it:
            if skip is not None and skip(ev):
                if cancel is not None and cancel.is_set():
                    cancelled = True
                    break
                continue
            if size_of is not None:
                total += size_of(ev)
            out.append(ev if keep is None else keep(ev))
            if len(out) >= limit or (max_bytes is not None and total >= max_bytes):
                full = True
                break
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
    finally:
        it.close()
    if not full and cancel is not None and cancel.is_set():
        cancelled = True
    if full or (cancelled and out):
        nxt: Optional[str] = str(out[-1].no)
    elif (scan.stopped or cancelled) and scan.last is not None:
        nxt = str(scan.last)
    elif scan.stopped or cancelled:
        nxt = cursor
    else:
        nxt = None
    return {"events": out, "next": nxt, "complete": not (full or scan.stopped or cancelled),
            "last": scan.last, "cancelled": cancelled, "full": full}


class _Pull:
    """A blocking iterator pulled from the event loop piece by piece (in the history's
    download threads). stop() tells it to end (its cancel flag: the exporters look at it
    every block) and closes it in a worker thread, never on the event loop (closing a raw
    archive waits for its thread)."""

    def __init__(self, it: Iterator[bytes], cancel: Optional[threading.Event] = None,
                 pool: Optional[ThreadPoolExecutor] = None, cpu: str = "export",
                 raw: bool = False) -> None:
        self.it = it
        self.cpu = cpu   # (the CPU budget's kind its pieces are made as)
        self.raw = raw   # (raw archive: the producer thread holds the CPU budget place)
        self.cancel = cancel if cancel is not None else threading.Event()
        self.pool = pool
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
        if self.stopped:
            return
        self.stopped = True
        self.cancel.set()
        try:
            if self.pool is None:
                raise RuntimeError("no pool")
            self.pool.submit(self._close_later)
        except RuntimeError:   # (no pool, or it is shut down)
            threading.Thread(target=self._close_later, daemon=True).start()

    def _close_later(self) -> None:
        with self.lock:   # (once the piece being made, if any, is done)
            _close(self.it)


def _close(it: Any) -> None:
    close = getattr(it, "close", None)
    if close is not None:
        try:
            close()
        except Exception:  # (a download that ends either way)
            pass


class SlowClient(Exception):
    """A download's client read slower than SLOW_RATE for SLOW_WINDOW_S."""


class _Meter:
    """How fast a download's client takes it: each piece may wait on the client for what
    is left of an allowance of SLOW_WINDOW_S, which every byte taken refills by
    1 / SLOW_RATE s (at most back to SLOW_WINDOW_S). The time spent making pieces doesn't
    count, only the time spent waiting on the client (once its buffers are full)."""

    def __init__(self) -> None:
        self.allow = SLOW_WINDOW_S
        self.sent = 0

    async def send(self, send: Callable[[Any], Awaitable[None]], message: Any) -> None:
        if self.allow <= 0:
            raise SlowClient(f"the client took less than {SLOW_RATE} bytes/s for "
                             f"{SLOW_WINDOW_S:.0f} s")
        n = len(message.get("body") or b"")
        t0 = time.monotonic()
        try:
            await asyncio.wait_for(send(message), self.allow)
        except asyncio.TimeoutError:
            raise SlowClient(f"the client took less than {SLOW_RATE} bytes/s for "
                             f"{SLOW_WINDOW_S:.0f} s") from None
        self.sent += n
        self.allow = min(SLOW_WINDOW_S, self.allow - (time.monotonic() - t0) + n / SLOW_RATE)


class _Download(StreamingResponse):
    """A download made piece by piece in the history's download threads. However it ends
    (done, failed, the client gone, even before its first piece), the making is told to
    stop and its place is given back (on_end). `over` is asked before each piece: a Refused
    (an assistant token's download, whose token was paused or revoked meanwhile) breaks it off."""

    def __init__(self, pull: _Pull, work: Work, on_end: Callable[[], None],
                 over: Callable[[], Optional[Refused]] = lambda: None, **kw: Any) -> None:
        self._pull = pull
        self._work = work
        self._over = over
        self._on_end: Optional[Callable[[], None]] = on_end
        super().__init__(self._pieces(), **kw)

    async def _pieces(self) -> AsyncIterator[bytes]:
        try:
            while True:
                if self._pull.raw:   # (the archive producer thread holds the budget place)
                    budget.follow()
                    piece = await asyncio.get_running_loop().run_in_executor(
                        self._work.pools["download"], self._pull.next)
                else:
                    piece = await self._work.run("download", self._pull.next,
                                                 cpu=self._pull.cpu, cancel=self._pull.cancel)
                if piece is None:
                    break
                if (why := self._over()) is not None:
                    raise why
                yield piece
        finally:
            self._pull.stop()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        meter = _Meter()

        async def metered(message: Any) -> None:
            if message.get("type") == "http.response.body" and message.get("body"):
                await meter.send(send, message)
            else:
                await send(message)
        try:
            await super().__call__(scope, receive, metered)
        finally:
            self.finish()

    def finish(self) -> None:
        """Its end, once: the making told to stop, its place given back - when it was
        sent, or when another response passed its pieces on (routes/history_nodes.py: a
        download for another node, framed) and ended."""
        self._pull.stop()
        on_end, self._on_end = self._on_end, None
        if on_end is not None:
            on_end()


def _head_answer(media_type: str, headers: dict[str, str]) -> Response:
    """A HEAD of a download: its headers, no body made (and no length: a GET streams)."""
    resp = Response(media_type=media_type, headers=headers)
    if "content-length" in resp.headers:
        del resp.headers["content-length"]
    return resp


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
    """A session as an events page's sessions map has it: who (user, and how it acted: auth,
    via, assistant), from where, its kind and role, open."""
    return {k: s.get(k) for k in ("kind", "user", "auth", "via", "assistant", "peer", "role",
                                  "open")
            if k in s}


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
        self.work = Work()
        self._verify_locks: dict[str, asyncio.Lock] = {}
        self._verified: dict[str, tuple[float, dict[str, Any]]] = {}
        # what was last said of a line's broken chain (all.log, history_broken): said again
        # only when that changes, however often somebody checks
        self._noted: dict[str, Optional[tuple[Any, Any]]] = {}
        # (line, reference) -> the record number it had when it was looked up last
        self._mark_nos: collections.OrderedDict[tuple[str, str], int] = collections.OrderedDict()
        self._mark_times: dict[str, collections.deque[float]] = {}   # line -> when marks were set
        self._last_mark_ns = 0

    @property
    def history(self) -> Any:
        return self.state.history

    async def _line_or_404(self, request: Request, full: bool = False
                           ) -> tuple[str, Optional[dict[str, Any]]]:
        key = str(request.path_params.get("key", ""))
        line = await (find_line if full else quick_line)(self.state, key)
        return key, line

    async def _settle(self, key: str) -> None:
        """What the line's capture holds back still (its last fraction of a second) handed
        to the store (HistoryManager.settle, where the manager has it)."""
        settle = getattr(self.history, "settle", None)
        if settle is not None:
            done = settle(key)
            if inspect.isawaitable(done):
                await done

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
        except OSError as e:   # (the system's text, with its path: in the log only)
            self.state.log(f"history {key}: its files can't be deleted now: {e}")
            return _error(409, "conflict", _(
                "The files of this traffic history can't be deleted now: another program, or "
                "a download, may have one open. Nothing was deleted; try again in a moment "
                "(the log says what the system answered)."))
        return JSONResponse({"key": key, "done": done})

    # ------------------------------------------------------------ sessions, events
    def _unreadable(self, key: str, e: OSError) -> Response:
        """The answer while a line's folder can't be listed (the system's text, with its
        path: in the log only)."""
        self.state.log(f"history {key}: its files can't be read now: {e}")
        return _error(503, "unavailable", _(
            "The files of this traffic history can't be read now; try again in a moment (the "
            "log says what the system answered)."))

    # ------------------------------------------------------------ marks (3.13.0)
    def _remember(self, key: str, reference: str, no: int) -> None:
        nos = self._mark_nos
        nos[key, reference] = no
        nos.move_to_end((key, reference))
        while len(nos) > MARKS_REMEMBERED:
            nos.popitem(last=False)

    async def time_of(self, key: str, value: str, place: Place) -> int:
        """The time (ns) of the mark or record `value` names (history/marks.py) in the line,
        looked up in the history's own threads. Raises ValueError, marks.NoMark, OSError,
        Busy."""
        value = value.strip()
        reader = self.history.reader(key)
        if not await self.work.enter("read", *place):
            raise Busy
        try:
            ev = await self.work.run("read", marks.find, reader, value,
                                     self._mark_nos.get((key, value)))
        finally:
            self.work.leave("read", *place)
        self._remember(key, value, ev.no)
        return int(ev.ts)

    async def _times(self, request: Request, who: Who, key: str) -> dict[str, int] | Response:
        """{"from" / "to": ns} for those of the query that name a mark or a record, or the
        answer that says why one can't be used."""
        out: dict[str, int] = {}
        for name in ("from", "to"):
            value = request.query_params.get(name)
            if value is None or not marks.is_reference(value):
                continue
            try:
                out[name] = await self.time_of(key, value, acting(request, who))
            except Busy:
                return _busy()
            except marks.NoMark as e:
                return _error(404, "no_mark", str(e))
            except ValueError as e:
                return _error(400, "validation", str(e))
            except OSError as e:
                return self._unreadable(key, e)
        return out

    async def mark_add(self, request: Request, who: Who) -> Response:
        """POST /{key}/marks {"text", "id"}: a mark at this moment; answered once it is
        written, with its record number."""
        if who.rank < ROLE_RANK["operator"]:   # (whatever a token's scope reads)
            return _error(403, "forbidden", "an operator or admin token is needed")
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        body = await self._body(request)
        if not isinstance(body, dict) or not set(body) <= {"text", "id"}:
            return _error(400, "invalid_request", "body {\"text\": \"...\", \"id\": \"...\"}")
        try:
            text, mark = marks.check(body.get("text"), body.get("id"))
        except ValueError as e:
            return _error(400, "validation", str(e))
        store = None   # (a line just made: opened now)
        if not line["deleted"] and self.history.limit(key) is not None:
            store = await self.history.ensure(key)
        if store is None or not store.recording:
            return _error(409, "off", _("This line's traffic history is not recording now, so "
                                        "no mark was set."))
        now, recent = time.monotonic(), self._mark_times.setdefault(key, collections.deque())
        while recent and now - recent[0] >= 60:
            recent.popleft()
        if len(recent) >= MARKS_PER_MIN:
            return _error(429, "limit", _("At most {0} marks a minute can be set on a "
                                          "line.").format(MARKS_PER_MIN))
        recent.append(now)
        # its own time: no other mark's (what finds its record again), and later than what
        # came before it, also where the clock moves in steps (Windows: up to 16 ms); a clock
        # that was set back is followed at once
        clock = time.time_ns()
        last = self._last_mark_ns if self._last_mark_ns - clock < CLOCK_BACK_NS else 0
        self._last_mark_ns = ts = max(clock, last) + 1
        details: dict[str, Any] = {"ts": ts, "text": text, **({"mark": mark} if mark else {})}
        record_event(self.state, key, marks.WHAT, acting_user(request), **details)

        def written() -> Any:
            return next((ev for ev in self.history.reader(key).iter_events(
                ts, ts, types=[R.LINE_EVENT]) if marks.is_mark(ev)), None)
        ev = None
        with contextlib.suppress(asyncio.TimeoutError, OSError):
            await asyncwait.wait_for(asyncio.wrap_future(store.flush()), MARK_WAIT_S)
            ev = await self.work.run("read", written)
        for _tick in range(20):   # (what comes after the answer is later than the mark)
            if time.time_ns() > ts:
                break
            await asyncio.sleep(0.002)
        if ev is None:   # (a full disk, a write error, a clock that jumped: the log says it)
            return _error(503, "unavailable", _("The mark could not be written to the "
                                                "history: see the log."))
        if mark:
            self._remember(key, f"mark:{mark}", ev.no)
        return JSONResponse(marks.view(ev), status_code=201)

    async def marks_list(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        times = await self._times(request, who, key)
        if isinstance(times, Response):
            return times
        try:
            start, end, _flt = filters_of(request, times)
            limit = _int(request, "limit", SESSIONS_DEFAULT, 1, 1000) or SESSIONS_DEFAULT
            cursor = request.query_params.get("cursor") or None
            if cursor is not None:
                int(cursor)
        except ValueError as e:
            return _error(400, "validation", str(e))
        reader = self.history.reader(key)
        if not await self.work.enter("read", *acting(request, who)):
            return _busy()
        try:
            page = await self.work.run("read", marks.page, reader, start, end, cursor, limit,
                                       cpu=cpu_kind("read", request, who))
        except OSError as e:
            return self._unreadable(key, e)
        finally:
            self.work.leave("read", *acting(request, who))
        return JSONResponse(page)

    async def sessions(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        times = await self._times(request, who, key)
        if isinstance(times, Response):
            return times
        try:
            start, end, _flt = filters_of(request, times)
            limit = _int(request, "limit", SESSIONS_DEFAULT, 1, PAGE_MAX) or SESSIONS_DEFAULT
            cursor = request.query_params.get("cursor") or None
            if cursor is not None:
                int(cursor)
        except ValueError as e:
            return _error(400, "validation", str(e))
        reader = self.history.reader(key)

        def answer() -> bytes:
            page = reader.sessions(start, end, cursor, limit)
            return _dumps({"sessions": [session_view(s) for s in page["sessions"]],
                           "next": page["next"], "complete": page.get("complete", True)})

        if not await self.work.enter("read", *acting(request, who)):
            return _busy()
        try:
            body = await self.work.run("read", answer, cpu=cpu_kind("read", request, who))
        except OSError as e:
            return self._unreadable(key, e)
        finally:
            self.work.leave("read", *acting(request, who))
        return Response(body, media_type="application/json")

    async def events(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        times = await self._times(request, who, key)
        if isinstance(times, Response):
            return times
        try:
            start, end, flt = filters_of(request, times)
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
        if _searches_content(flt) and not who.content:
            return _forbidden_content(who)
        reader = self.history.reader(key)
        encoding = str(line.get("encoding") or "utf-8")
        # (no flush: the newest page shows the blocks written, a second old at most; a
        # client that polls must not cut the line's blocks small)
        what = ("events", acting(request, who)[0], key)
        cancel = self.work.begin(what)   # (this user's older page of the line ends)
        try:
            if not await self.work.enter("read", *acting(request, who)):
                return _busy()
            try:
                job = asyncio.ensure_future(self.work.run(
                    "read", events_answer, reader, flt, start, end, cursor, limit, order,
                    who.content, text, modbus, encoding, cancel,
                    cpu=cpu_kind("read", request, who), cancel=cancel))
                while not job.done():
                    await asyncio.wait({job}, timeout=0.25)
                    if not job.done() and await request.is_disconnected():
                        cancel.set()   # (the client went away: the page ends)
                body = job.result()
            finally:
                self.work.leave("read", *acting(request, who))
        except ValueError as e:   # (a filter that is no filter)
            return _error(400, "validation", str(e))
        except OSError as e:
            return self._unreadable(key, e)
        finally:
            self.work.end(what, cancel)
            cancel.set()   # (a page still being made when the call ends early stops)
        return Response(body, media_type="application/json")

    # ------------------------------------------------------------ downloads, verify
    async def _format(self, fmt: str, kind: str) -> hx.ExportFormat:
        """hx.check(); of a format that needs a package in a worker thread: the first look
        imports it (python-can: a tenth of a second and more, which the event loop - the
        bridges, every request - would wait for)."""
        if fmt in hx.FORMATS and hx.FORMATS[fmt].needs:
            return await self.work.run("read", hx.check, fmt, kind)
        return hx.check(fmt, kind)

    async def export(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        fmt = request.query_params.get("format") or "text"
        times = await self._times(request, who, key)
        if isinstance(times, Response):
            return times
        try:
            info = await self._format(fmt, line["kind"])
            start, end, flt = filters_of(request, times)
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
        from ...config import node_label
        cancel = threading.Event()
        opts: dict[str, Any] = dict(
            key=key, label=line["label"], encoding=line.get("encoding", "utf-8"),
            modbus=modbus, content=content, utc=utc, node=node_label(self.state.config.admin_ui),
            cancel=cancel, tmp_dir=self.state.data_dir)
        media = hx.media_type(fmt, gzip)
        headers = {"Content-Disposition": _disposition(hx.filename(line["label"], fmt, start,
                                                                   end, gzip)),
                   "X-Content-Type-Options": "nosniff"}

        def made(head: Any = None) -> Iterator[bytes]:
            # (checks the format, the filters and the range: nothing is read yet)
            extra = {"budget_kind": cpu} if fmt == "raw" else {}
            return hx.iter_export(reader, fmt, start, end, flt, gzip, head=head,
                                  **opts, **extra)

        head_only = request.method == "HEAD"
        # (a viewer's session list a place of the viewers' own; the place kept for operators
        # and admins only theirs; a HEAD the place its GET needs, given back at once: the
        # History tab asks it before it leaves for the download, to say a refusal itself)
        kind = "download" if who.content else "list"
        slot = acting(request, who)
        cpu = cpu_kind(kind, request, who)
        if not await self.work.enter(kind, *slot):
            return _busy()
        handed = False
        try:
            if head_only:   # (what a GET would answer, but nothing made and no audit)
                await self.work.run(kind, made, cpu=cpu)
                return _head_answer(media, headers)
            head = None
            st = self.history.store(key)
            if st is not None and info.content:   # (a session list: what was written)
                if fmt == "raw":
                    head = await self.work.chain_head(key, st, lambda: self._settle(key))
                elif self.work.flush_due(key):   # (what was collected in the last second)
                    await self._settle(key)
                    await asyncio.wrap_future(st.flush())
            pieces = await self.work.run(kind, made, head, cpu=cpu)
            span = (f"{hx.iso_utc(start) or '…'} .. {hx.iso_utc(end) or '…'}")
            shown = ", ".join(f"{k}={v}" for k, v in sorted(flt.items()))
            claimed = json.dumps(claimed_actor(request, who), ensure_ascii=False)[1:-1]
            self._audit(who, "history_export",   # (the claim quoted: \" and \\ escaped)
                        f"{key} ({line['label']}): {fmt}{' gz' if gzip else ''} {span}"
                        + (f" [{shown}]" if shown else "")
                        + (f' (claimed by the calling node: "{claimed}")' if claimed else ""))
            pull = _Pull(pieces, cancel, self.work.pools["download"], cpu, raw=fmt == "raw")
            over = device.over(request, self.state)
            handed = True
            return _Download(pull, self.work, lambda: self.work.leave(kind, *slot), over,
                             media_type=media, headers=headers)
        except hx.FormatUnavailable as e:
            return _error(501, "unavailable", str(e))
        except ValueError as e:
            return _error(400, "validation", str(e))
        except OSError as e:   # (storage.LowSpace: no room for a BLF file being made)
            return _error(507, "insufficient_storage", str(e))
        finally:
            if not handed:
                self.work.leave(kind, *slot)

    async def verify(self, request: Request, who: Who) -> Response:
        key, line = await self._line_or_404(request)
        if line is None:
            return _error(404, "not_found")
        if not await self.work.enter("read", *acting(request, who)):
            return _busy()
        try:
            lock = self._verify_locks.setdefault(key, asyncio.Lock())
            async with lock:   # (one check of a line at a time, for everybody)
                last = self._verified.get(key)
                if last is not None and time.monotonic() - last[0] < VERIFY_FRESH_S:
                    result = last[1]
                else:
                    result = await self.history.verify(
                        key, executor=self.work.pools["read"],
                        cpu=cpu_kind("read", request, who))
                    self._verified[key] = (time.monotonic(), result)
                    said = ((result.get("broken_at"), result.get("problem"))
                            if result.get("status") == "broken" else None)
                    if said is not None and self._noted.get(key) != said:
                        note_broken(self.state, key, line.get("label", key), result)
                    self._noted[key] = said
        finally:
            self.work.leave("read", *acting(request, who))
        return JSONResponse(result)


def events_answer(reader: Any, flt: dict[str, Any], start: Optional[int], end: Optional[int],
                  cursor: Optional[str], limit: int, order: str, content: bool, text: bool,
                  modbus: bool, encoding: str, cancel: threading.Event) -> bytes:
    """A page of events as the answer's JSON (blocking: in a worker thread, with all of
    its decoding, text and JSON, never on the event loop). The page ends at `limit`
    events, after SCAN_BUDGET_S of reading, when `cancel` is set, or once what it holds and
    answers comes to about PAGE_BYTES ("next" says where to go on); a page without the
    content (a viewer's) keeps no payload, only what it answers. Records longer than a few Modbus
    ADUs are not decoded (ModbusDecoder.MAX_EVENT). Raises ValueError for a filter that
    is no filter."""
    reader._filter(flt.get("session"), flt.get("direction"), flt.get("types"),
                   flt.get("text"), flt.get("hex"), flt.get("can_id"), flt.get("can_mask"))

    def size_of(ev: Any) -> int:
        # (what an event adds to the page, held and answered, about: with the content its
        # payload as hex (and text); without it the event is kept as _Brief, no payload)
        if not ev.is_data:
            return 120 + 2 * len(ev.payload)
        return 120 + (len(ev.payload) * (5 if text else 2) if content else 0)

    page = page_of(reader, start, end, flt, cursor, limit, order, SCAN_BUDGET_S, cancel,
                   size_of, PAGE_BYTES, None if content else _Brief)
    evs = page["events"]
    decoded: dict[int, list[dict[str, Any]]] = {}
    if modbus and content and evs:
        dec = ModbusDecoder(tcp=True)
        for ev in sorted(evs, key=lambda e: e.no):
            dec.feed(ev)
        decoded = dec.decoded
    known = reader.session_info({ev.sid for ev in evs if ev.sid})
    parts: list[bytes] = []
    size = 0
    nxt, complete, full = page["next"], page["complete"], page["full"]
    for n, ev in enumerate(evs):
        if not content:
            parts.append(_dumps(ev.d))
            size += len(parts[-1])
            continue
        d = ev.to_dict(content=True)
        if text and ev.type in R.DATA_TYPES and ev.type not in R.CAN_TYPES:
            d["text"] = hx.text_of(ev.data, encoding)
        if ev.no in decoded:
            d["modbus"] = decoded[ev.no]
        part = _dumps(d)   # (one event at a time: no long hold of the GIL)
        if parts and size + len(part) > PAGE_BYTES:   # (the estimate fell short: cut here)
            nxt, complete, full = str(evs[n - 1].no), False, True
            evs = evs[:n]
            break
        parts.append(part)
        size += len(part)
    sessions = {str(sid): _session_brief(known[sid])
                for sid in sorted({ev.sid for ev in evs if ev.sid in known})}
    # (cut here: a client that goes on from "last" must not skip what was read but not given)
    last = evs[-1].no if len(evs) < len(page["events"]) else page["last"]
    tail = _dumps({"next": nxt, "complete": complete, "last": last,
                   "cancelled": page["cancelled"], "full": full, "content": content,
                   "sessions": sessions})
    return b'{"events":[' + b",".join(parts) + b"]," + tail[1:]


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
    ("GET", "/{key}/marks", "viewer", "marks_list"),
    ("POST", "/{key}/marks", "operator", "mark_add"),
    ("PUT", "/{key}/settings", ADMIN_SESSION, "put_line_settings"),
)
Handler = Callable[["Request", Who], Coroutine[Any, Any, Response]]


def _api_endpoint(state: AppState, handler: Handler, role: str) -> Callable[..., Any]:
    async def endpoint(request: Request) -> Response:
        who = who_of_token(request)
        if role == ADMIN_SESSION:
            return _error(403, "forbidden", "the traffic history's sizes and deletions are "
                          "changed by an admin in the web UI (Settings → Traffic history, a "
                          "line's History tab): no API token changes them")
        if who.rank < ROLE_RANK[role] and not who.scope:
            return _error(403, "forbidden", f"an {role} or admin token is needed")
        try:
            if handler.__name__ == "export":   # (its answer lasts: _Download asks for itself)
                return await handler(request, who)
            return await device.reading(request, state, handler(request, who))
        except Refused as e:
            return device.refused(e)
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


_CALLS_LOCK = threading.Lock()


def calls_of(state: AppState) -> HistoryCalls:
    """The one HistoryCalls of `state` (kept on it): the REST API and the web UI share its
    threads, its limits, its running pages and its chain checks."""
    with _CALLS_LOCK:
        calls = getattr(state, "_history_calls", None)
        if calls is None:
            calls = HistoryCalls(state)
            state._history_calls = calls  # type: ignore[attr-defined]
            try:
                weakref.finalize(state, calls.work.close)   # (its threads end with the state)
            except TypeError:   # (a stand-in state that takes no weak reference: tests)
                pass
        return calls


def api_routes(state: AppState) -> list[Route]:
    """The REST API's history calls (build_api_routes takes them in)."""
    calls = calls_of(state)
    return [Route(API_BASE + path, _api_endpoint(state, getattr(calls, name), role),
                  methods=[method]) for method, path, role, name in CALLS]


# ---------------------------------------------------------------------------- the pages
def format_title(name: str) -> str:
    """An export format's title in the page's language (FORMATS keeps the English one for
    the REST API and the command line; a product's own name stays as it is)."""
    titles = {"text": _("Text (trace format)"), "candump": _("candump log (can-utils)"),
              "raw": _("Raw archive (.zip)"), "sessions-csv": _("Sessions (CSV)"),
              "sessions-json": _("Sessions (JSON)")}
    return titles.get(name) or hx.FORMATS[name].title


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
            "formats": [{"name": f.name, "title": format_title(f.name)}
                        for f in hx.formats_for(kind, content)],
            "default_mb": state.config.history.default_mb, "max_mb": HISTORY_MB_MAX,
            "page": EVENTS_DEFAULT}


def ui_routes(ctx: Ctx) -> list[BaseRoute]:
    """The web UI's history calls (/api/history/...) and the History pages."""
    state = ctx.state
    calls = calls_of(state)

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
        """GET /api/mappings/<mid>/history: the History panel of a mapping, for the
        dashboard: its traffic history, its log and (operators: traces hold what is sent
        to the device) its trace files, as tabs."""
        if deny := ctx.require_role(request, "viewer"):
            return deny
        m = state.config.get_mapping(str(request.path_params["mid"]))
        if m is None:
            return HTMLResponse(_("Mapping not found"), status_code=404)
        key = mapping_key(m.id)
        return await ctx.arender(request, "_history_panel.html", mapping_name=m.name, mid=m.id,
                                 traces=has_role(current_user(request), "operator"),
                                 modbus=m.kind == "net" and m.network.protocol == "modbus",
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
    {"lines", "reserved" (bytes the limits add up to), "reserved_text", "fit" (None, or
    when the histories don't fit the disk the texts of Settings' warning: planned, room,
    free, floor, short)}; None once an admin read it (data/history/notice.json) or while
    there is no line."""
    if await asyncio.to_thread(os.path.exists, _notice_path(state)):
        return None
    hs = state.config.history
    keys = [mapping_key(m.id) for m in state.config.mappings] + \
        [bus_key(b.id) for b in state.config.can_buses]
    limits = [mb for k in keys if (mb := hs.limit_mb(k)) is not None]
    if not limits:
        return None
    reserved = sum(limits) * 1024 * 1024
    fit = None
    t = await state.history.totals()
    if t["free"] is not None and not t["fits"]:   # (the numbers Settings' warning gives)
        fit = {k: storage.size_text(v) for k, v in (
            ("planned", t["planned"]), ("room", max(t["free"] + t["used"] - t["floor"], 0)),
            ("free", t["free"]), ("floor", t["floor"]), ("short", t["short"]))}
    return {"lines": len(limits), "reserved": reserved,
            "reserved_text": storage.size_text(reserved), "fit": fit}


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
                   "description": "its newest chain head in data/history/anchors.log"},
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
    mark = {"type": "object", "properties": {
        "no": {"type": "integer", "description": "its record number (no:<number>)"},
        "time": {"type": "integer", "description": "epoch ns"},
        "text": {"type": "string"}, "id": {"type": "string", "description": "\"\": none"},
        "user": {"type": "string"}}}
    return {
        "HistoryMark": mark,
        "HistoryMarks": {"type": "object", "properties": {
            "marks": {"type": "array", "items": mark},
            "next": {"type": "string", "nullable": True},
            "complete": {"type": "boolean"}}},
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
                                                                        "next page"},
            "complete": {"type": "boolean", "description": "false: the page was cut short "
                                                           "(limit or the time budget): go "
                                                           "on with next"}}},
        "HistoryEvents": {"type": "object", "properties": {
            "events": {"type": "array", "items": {"$ref": "#/components/schemas/"
                                                          "HistoryEvent"}},
            "next": {"type": "string", "nullable": True,
                     "description": "the cursor that goes on in the same order"},
            "complete": {"type": "boolean", "description": "false: the page was cut short "
                                                           "(limit, about 8 MB, the scan's "
                                                           "time budget, a newer page of the "
                                                           "same user and line): go on with "
                                                           "next"},
            "last": {"type": "integer", "nullable": True,
                     "description": "the record number the scan got to (a tail goes on "
                                    "after it with order=asc)"},
            "cancelled": {"type": "boolean", "description": "true: ended by a newer page "
                                                            "of the same user and line, or "
                                                            "the client went away"},
            "full": {"type": "boolean", "description": "true: the page ended at its limit "
                                                       "or at about 8 MB of answer"},
            "content": {"type": "boolean"},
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


def _q(name: str, description: str, kind: str = "string") -> dict[str, Any]:
    return {"name": name, "in": "query", "required": False, "schema": {"type": kind},
            "description": description}


def query_parameters(call: str) -> list[dict[str, Any]]:
    """The OpenAPI query parameters of a line's `call` (sessions, events, export): this
    node's lines' and, passed on as they are, another node's (history_nodes)."""
    q = _q
    times = [q("from", "records from this time: RFC 3339, epoch ns, mark:<id> (the newest "
                       "mark with that id) or no:<record number>; 404 no_mark"),
             q("to", "records up to this time (the same forms)")]
    if call == "marks":
        return [*times, q("cursor", "a next of the page before"),
                q("limit", "1..1000 (100)", "integer")]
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
    if call == "sessions":
        return [*times, q("cursor", "a next of the page before"),
                q("limit", "1..10000 (100)", "integer")]
    if call == "events":
        return [*times, *filters, q("cursor", "a next (or last) of a page before"),
                q("limit", "1..5000 (500)", "integer"),
                q("order", "asc (oldest first) or desc"),
                q("text", "1: a mapping's bytes as text too (its console encoding)",
                  "boolean"),
                q("modbus", "1: Modbus decoded (a Modbus gateway: on unless 0)", "boolean")]
    if call == "export":
        return [q("format", "text, csv, jsonl, pcapng, candump, asc, trc, blf (CAN buses), "
                            "raw (the segments as a .zip), sessions-csv, sessions-json"),
                *times, *filters,
                q("gzip", "1: gzip-compressed", "boolean"),
                q("utc", "1: times in UTC (text)", "boolean"),
                q("content", "text: hex, text or both"),
                q("modbus", "1: Modbus decoded (text, csv, jsonl)", "boolean")]
    raise ValueError(call)


def openapi_paths(op: Callable[..., dict]) -> dict[str, Any]:
    key = {"name": "key", "in": "path", "required": True, "schema": {"type": "string"},
           "description": "m-<mapping id> or c-<CAN bus id>"}
    never = (" No API token changes it (403 for every token): an admin's session in the "
             "web UI (Settings → Traffic history, a line's History tab) does, audited.")
    roles = (" A viewer token gets no traffic (no hex, text, modbus, can_id; a search in "
             "the traffic is 403); operator and admin tokens and the scope History: read "
             "(a token that reaches the history calls only) do.")
    busy = {"$ref": "#/components/responses/HistoryBusy"}

    def limited(o: dict[str, Any]) -> dict[str, Any]:
        o["responses"]["429"] = busy
        return o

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
            "get": limited(op("The sessions of a line (who, from where, when, how much)",
                              ("200", "HistorySessions", "newest first"), "BadRequest",
                              "NotFound",
                              parameters=[key, *query_parameters("sessions")],
                              description="503 unavailable: the line's files can't be read "
                                          "now (try again)."))},
        "/history/{key}/events": {
            "get": limited(op("The events of a line, filtered, a page at a time",
                      ("200", "HistoryEvents", "a page"), "BadRequest", "NotFound",
                      operator=True,
                      parameters=[key, *query_parameters("events")],
                      description="A page reads for at most 3 s and answers about 8 MB at "
                                  "most: complete false and next say where to go on. A "
                                  "user's newer page of the same line ends the older one "
                                  "(cancelled true). The newest page shows what was written, "
                                  "a second old at most. 503 unavailable: the line's files "
                                  "can't be read now (try again)." + roles))},
        "/history/{key}/marks": {
            "get": limited(op("The marks of a line, newest first",
                              ("200", "HistoryMarks", "the marks"), "BadRequest", "NotFound",
                              parameters=[key, *query_parameters("marks")],
                              description="API feature `history-marks`.")),
            "post": limited(op("Set a mark in a line's history at this moment",
                               ("201", "HistoryMark", "set: its record number and time"),
                               "BadRequest", "NotFound", "Conflict", write=True,
                               parameters=[key], body={"required": True, "content": {
                                   "application/json": {"schema": {
                                       "type": "object", "required": ["text"], "properties": {
                                           "text": {"type": "string", "maxLength": 200},
                                           "id": {"type": "string",
                                                  "pattern": "^[A-Za-z0-9._-]{1,64}$"}}}}}},
                               description="from= and to= of this line's calls then take "
                                           "mark:<id>. A mark is a record of the hash chain: "
                                           "it can't be changed or removed. 409 off: the "
                                           "line's history doesn't record; 429: more than 60 "
                                           "a minute on the line; 503: it could not be "
                                           "written. API feature `history-marks`."))},
        "/history/{key}/export": {
            "get": {**op("Download a line's history (filtered range, streamed)",
                         ("200", "HistoryLines", "the file"), "BadRequest", "NotFound",
                         operator=True,
                         parameters=[key, *query_parameters("export")],
                         description="Audited (api_history_export; HEAD answers the "
                                     "headers, makes nothing and is not audited). The "
                                     "session lists are for every token; the others hold "
                                     "the traffic." + roles + " A download that can't be "
                                     "made whole breaks off (the connection ends without "
                                     "the end of the body). BLF is made whole before its "
                                     "first byte: at most 500000 records (400 for more); "
                                     "501 unavailable: BLF without python-can; 507: no room "
                                     "on the data disk for it."),
                    "responses": {"200": {"description": "the file", "content": {
                        "application/octet-stream": {"schema": {"type": "string",
                                                                "format": "binary"}}}},
                        "400": {"$ref": "#/components/responses/BadRequest"},
                        "401": {"$ref": "#/components/responses/Unauthorized"},
                        "403": {"$ref": "#/components/responses/Forbidden"},
                        "404": {"$ref": "#/components/responses/NotFound"},
                        "429": busy,
                        "501": {"$ref": "#/components/responses/Unavailable"},
                        "507": {"$ref": "#/components/responses/InsufficientStorage"},
                        "503": {"$ref": "#/components/responses/SetupIncomplete"}}}},
        "/history/{key}/verify": {
            "get": limited(op("Check a line's hash chain", ("200", "HistoryVerify",
                                                            "the result"),
                              "NotFound", parameters=[key],
                      description="Recomputes the chain from the manifest's anchor through "
                                  "every segment and checks the newest chain head in "
                                  "data/history/anchors.log (a hash chain whose end the audit "
                                  "log names; anchors_log: changed / unconfirmed when it "
                                  "doesn't hold): edits and removals, also of the newest "
                                  "segments, and a line whose files are all gone are found "
                                  "(broken). It is no protection against root."))},
    }


__all__ = ["API_BASE", "UI_BASE", "CALLS", "HistoryCalls", "Who", "api_routes",
           "dismiss_notice", "format_title", "history_context", "query_parameters", "line_view", "note_broken", "routes",
           "settings_view", "upgrade_notice"]
