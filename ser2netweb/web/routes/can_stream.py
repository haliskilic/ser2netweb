"""The native CAN stream: a WebSocket at /api/v1/can/buses/{bid}/stream (subprotocol
ser2netweb.can.v1, the messages of ser2netweb/can/stream.py) for the web UI's pages and for
clients (the ser2netweb-can package, the python-can interface).

Who may open one: a browser with its session cookie (an open-access visitor too), by the
console's rules — a page of another site is refused (auth.cross_site) — or a client with
`Authorization: Bearer <token>` (no browser sends one), checked as the REST API checks it
(auth.check_api_token: setup done, a token configured, not expired, the account of a
personal token still there; refusals noted in the audit log, the token's last use kept). A
viewer (session or token) only reads: what it sends is refused, and so is every CONTROL
op that changes something. A refused upgrade gets the REST API's JSON error (401, 403;
404 for a bus that doesn't exist, 409 for one that is not running).

What the server sends, in this order: the hello EVENT ({"event": "hello", "protocol": 1,
"bus": <the bus's status>, "server_time": ns, "session": <this connection's session id>,
"user", "role", "may_tx"}); then nothing but EVENTs until the client's first subscribe:
frames come only after it. A subscribe with after_seq answers its reply first, then the
frames of the ring buffer after that sequence number that match the new filters (oldest
first; at most REPLAY_MAX), then the live frames after them: none twice, none left out
(the reply's `missed` counts those the ring no longer had). An after_seq past the bus's
last frame is a number from before the bus started anew (it counts from 1 again): the
ring's frames come all the same, and the reply says `reset: true` and `missed: null` (not
known). Frames go out in FRAMES batches, what arrives within FLUSH_S of a frame with it
(at most stream.MAX_BATCH a message); EVENTs (tx results, lost, state, lock, settings,
closed) in their place between them; a PONG for each PING.

CONTROL ops ({"op": ..., "req": n} — the reply EVENT {"event": "reply", "op", "req", "ok",
"error", "detail", ...} echoes `req`): subscribe {filters: [[can_id, mask], ...], errors,
own, after_seq, client}, periodic_add {frame: {id, data, fd, brs, rtr, len}, period_ms, count}
(-> job), periodic_update {job, frame} (another frame from the next beat on: the job's
timing and count go on), periodic_remove {job}, lock {kinds, minutes | seconds, note,
force} (-> lock), unlock {kinds, force}, settings {settings: {BusSettings fields}} (->
settings), flush, busrestart, status (-> bus). A periodic frame of the stream ends with
it.

`client` (any text the client made up for itself, the same at each of its connections): the
stream before with it, of the same account or token on this bus, is closed first, with its
periodic and waiting frames; the server may still have taken that connection for alive.

A client is not read while more than ANSWERS_WAITING answers to its frames wait to be taken.
One that takes nothing for STALL_S meanwhile or while its frames are being dropped is closed
(CLOSE_SLOW); the server holds at most `buffer` frames for it (?buffer=N, BUFFER_MIN to
BUFFER_MAX; LoopSink drops the oldest and says how many with a `lost` event). Limits as
the console's: STREAMS_PER_USER per user and bus, STREAMS_PER_BUS, STREAMS_TOTAL
(CLOSE_BUSY). Close codes: CLOSE_STOPPED the bus stopped or restarted (connect again),
CLOSE_ACCESS signed out, session ended, token revoked or role changed (do not connect
again), CLOSE_SLOW, CLOSE_GONE the bus was deleted, CLOSE_BUSY, 1003 a client message that
is not binary or not the protocol's."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import time
from typing import TYPE_CHECKING, Any, Optional

from starlette.responses import JSONResponse
from starlette.routing import WebSocketRoute

from ... import live
from ...can import stream
from ...can.config import PERIODIC_MAX
from ...can.frame import CAN_ERR_FLAG, CAN_RTR_FLAG, Frame, TxRequest
from ...config import ROLE_RANK, valid_mapping_id
from ...engine import netguard
from ...history.manager import bus_key
from .. import auth, proxy
from .can import (STREAM_PATH, Caller, caller_of_session, caller_of_token, tx_request)
from .common import Ctx, client_ip, tell_desk

if TYPE_CHECKING:
    from starlette.websockets import WebSocket

    from ...state import AppState

    from ...can.hub import CanHub, LoopSink, Session

FLUSH_S = 0.016           # what comes this soon after a frame goes in its message
STALL_S = 30.0            # a client that takes nothing this long while frames are dropped
ACCESS_RECHECK_S = 2.0    # how often an open stream checks its session or token again
CLOSE_WAIT_S = 5.0        # a close the client takes nothing of is given up after this long
REPLAY_MAX = 50000        # ring frames one subscribe sends at most
FILTERS_MAX = 64
BUFFER_DEFAULT, BUFFER_MIN, BUFFER_MAX = 20000, 1000, 200000
STREAMS_PER_USER = 4      # per user (an open-access visitor: per address) and bus
STREAMS_PER_BUS = 16
STREAMS_TOTAL = 64
ANSWERS_WAITING = 8192    # a stream with more answers waiting is not read meanwhile
HOLD_BACK_S = 0.02
CLIENT_ID_MAX = 64        # characters of a client's name for itself (subscribe's `client`)
CLOSE_BUSY = 1013
CLOSE_UNSUPPORTED = 1003
CLOSE_STOPPED = 4001
CLOSE_ACCESS = 4002
CLOSE_SLOW = 4003
CLOSE_GONE = 4004
# the CONTROL ops that change something: not for a viewer (the hub refuses them too)
_ROLE_OF_OP = {"periodic_add": "operator", "periodic_update": "operator",
               "periodic_remove": "operator",
               "lock": "operator", "unlock": "operator", "settings": "operator",
               "flush": "operator", "busrestart": "operator"}
# what a person does with it, for the desk (as can.ON_THE_BUS)
_ACTS_OF_OP = {"periodic_add": "asked to send periodic frames",
               "periodic_update": "asked to send periodic frames",
               "periodic_remove": "stopped periodic frames", "lock": "locked the bus",
               "settings": "changed the bus settings", "flush": "flushed the transmit path",
               "busrestart": "restarted the adapter after bus-off"}


class _Streams:
    """The streams open, counted per user and bus, per bus and in all (the limits)."""

    def __init__(self) -> None:
        self._open: collections.Counter = collections.Counter()

    @staticmethod
    def _keys(user: str, bid: str) -> tuple:
        return ("all",), ("bus", bid), ("user", user, bid)

    def admit(self, user: str, bid: str) -> str:
        total, bus, mine = (self._open[k] for k in self._keys(user, bid))
        if total >= STREAMS_TOTAL:
            return f"too many CAN streams open ({STREAMS_TOTAL} in all)"
        if bus >= STREAMS_PER_BUS:
            return f"too many streams of this CAN bus open ({STREAMS_PER_BUS})"
        if mine >= STREAMS_PER_USER:
            return f"too many streams of this CAN bus open for one user ({STREAMS_PER_USER})"
        self._open.update(self._keys(user, bid))
        return ""

    def leave(self, user: str, bid: str) -> None:
        for k in self._keys(user, bid):
            self._open[k] -= 1
            if self._open[k] <= 0:
                del self._open[k]


# the live pcapng streams over HTTP (routes/can.CanCalls.pcap), with the same limits
PCAP_STREAMS = _Streams()


def access_holds(state: AppState, c: Caller, check: tuple[str, Any], headers: Any) -> bool:
    """Whether what let a stream in still does (checked every ACCESS_RECHECK_S): `check`
    ("token", the raw token) or ("session", the session cookie); the role the same."""
    cfg = state.config
    if check[0] == "token":
        token = auth.find_api_token(cfg, check[1])
        if token is None or token.expired():
            return False
        acting = auth.acting_token(cfg, token, state)
        return acting is not None and acting.role == c.role
    now = auth.request_user(cfg, check[1], headers, state.revoked_sessions)
    return now is not None and now.role == c.role


def _wants(s: Session, f: Frame) -> bool:
    """Does the session's subscription take this frame (as the hub's fan-out decides)?"""
    if f.can_id & CAN_ERR_FLAG:
        return s.want_errors
    if f.origin == s.id and not s.want_own:
        return False
    return not s.filters or any((f.can_id & mask) == (fid & mask) for fid, mask in s.filters)


def _filters(raw: Any) -> tuple[tuple[int, int], ...]:
    """[[can_id, mask], ...] (numbers with the linux/can.h flag bits) as the hub takes
    them. Raises ValueError."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > FILTERS_MAX:
        raise ValueError(f"filters: a list of at most {FILTERS_MAX} [can_id, mask] pairs")
    out = []
    for item in raw:
        if (not isinstance(item, (list, tuple)) or len(item) != 2
                or not all(isinstance(v, int) and not isinstance(v, bool)
                           and 0 <= v <= 0xFFFFFFFF for v in item)):
            raise ValueError("filters: each one is [can_id, mask], numbers of 32 bits")
        out.append((int(item[0]), int(item[1])))
    return tuple(out)


# no frame matches this (no data frame has the error flag) and error frames are off: what a
# session gets until its first subscribe
_NOTHING = ((CAN_ERR_FLAG, CAN_ERR_FLAG),)


class _Conn:
    """One stream past its handshake."""

    def __init__(self, ws: WebSocket, hub: CanHub, c: Caller, sink: LoopSink,
                 session: Session, bus_id: str) -> None:
        self.ws, self.hub, self.c, self.sink, self.session = ws, hub, c, sink, session
        self.bus_id = bus_id
        self.lock = asyncio.Lock()       # one message at a time, in order
        self.subscribed = False
        self.skip_through = 0            # frames up to this seq went (or go) with a replay
        self.last_sent = 0
        self.sending_since: Optional[float] = None
        self.lost_then = 0
        self.held_back = False           # its messages wait: it doesn't take the answers
        self.stalled = asyncio.Event()
        self.closed_reason = ""
        self.client: Optional[tuple[str, str, str]] = None

    async def send(self, message: bytes) -> None:
        """One message, under the lock (the caller holds it)."""
        self.sending_since, self.lost_then = time.monotonic(), self.sink.lost
        try:
            await self.ws.send_bytes(message)
        finally:
            self.sending_since = None

    async def send_frames(self, frames: list[Frame]) -> None:
        frames = [f for f in frames if f.seq > self.skip_through]
        if not frames:
            return
        for message in stream.encode_frames(frames):
            await self.send(message)
        self.last_sent = max(self.last_sent, frames[-1].seq)

    async def event(self, kind: str, data: dict[str, Any]) -> None:
        async with self.lock:
            await self.send(stream.encode_event(kind, **data))

    async def raw(self, message: bytes) -> None:
        async with self.lock:
            await self.send(message)


def stream_route(ctx: Ctx) -> WebSocketRoute:
    state = ctx.state
    streams = _Streams()
    # (bus, user, subscribe's `client`) -> its stream
    clients: dict[tuple[str, str, str], _Conn] = {}
    # refused streams (another site's page, past a limit): logged at most once a minute
    cross_site_note = netguard.LogEvery(lambda msg: state.log(msg))
    busy_note = netguard.LogEvery(lambda msg: state.log(msg))

    async def deny(ws: WebSocket, status: int, body: dict[str, Any]) -> None:
        """Refuse the upgrade with an HTTP answer (the REST API's JSON error), or a plain
        403 where the server can't send one."""
        try:
            await ws.send_denial_response(JSONResponse(body, status_code=status))
        except RuntimeError:
            await ws.close(code=1008)

    async def authorize(ws: WebSocket) -> Optional[tuple[Caller, Any]]:
        """(the Caller, what to check again later: ("token", raw) or ("session", cookie)),
        or None once refused."""
        cfg = state.config
        ip = client_ip(ws)
        path = ws.url.path
        # a client with a token (also an empty one). Any other scheme is not for this server:
        # a browser sends `Basic ...` along for a reverse proxy that asks for it, and is let
        # in by its session as without it
        if ws.headers.get("authorization", "")[:7].strip().lower() == "bearer":
            refusal, token = auth.check_api_token(ws, cfg, state, f"WS {path}", write=False)
            if refusal is not None:
                by = f" by {token.audit_label}" if token is not None else ""
                state.log_refused((ip, "can-stream"), f"WebSocket {path} from {ip} refused"
                                  f"{by}: {refusal.body.get('detail') or refusal.body['error']}")
                await deny(ws, refusal.status, refusal.body)
                return None
            return caller_of_token(token, ip, "native"), ("token", auth.bearer_token(ws))
        if why := auth.cross_site(ws.headers, also=proxy.published_origins(cfg.admin_ui)):
            cross_site_note(f"refused WebSocket {path} from {ip}: opened by a page of another "
                            f"site ({why}); {auth.PROXY_HINT}")
            await deny(ws, 403, {"error": "forbidden",
                                 "detail": "opened by a page of another site"})
            return None
        cookie = auth.cookie(ws, auth.SESSION_COOKIE)
        user = auth.request_user(cfg, cookie, ws.headers, state.revoked_sessions)
        if user is None:
            state.log_refused((ip, "websocket"), f"WebSocket {path} from {ip} refused: "
                              "no valid session")
            await deny(ws, 401, {"error": "unauthorized",
                                 "detail": "sign in, or send an API token"})
            return None
        ws.state.user = user
        c = caller_of_session(ws, "web")
        assert c is not None  # noqa: S101 - (the user was just set)
        return c, ("session", cookie)

    def still_allowed(c: Caller, check: tuple[str, Any], ws: WebSocket) -> bool:
        return access_holds(state, c, check, ws.headers)

    async def endpoint(ws: WebSocket) -> None:
        who = await authorize(ws)
        if who is None:
            return
        c, check = who
        offered = ws.scope.get("subprotocols") or []
        if offered and stream.SUBPROTOCOL not in offered:
            await deny(ws, 400, {"error": "invalid_parameter", "detail":
                                 f"this server speaks the {stream.SUBPROTOCOL} protocol"})
            return
        bid = ws.path_params["bid"]
        bus = state.config.get_can_bus(bid) if valid_mapping_id(bid) else None
        if bus is None:
            await deny(ws, 404, {"error": "not_found", "detail": "no CAN bus has this id"})
            return
        hub = state.can.hub(bid)
        if hub is None:
            await deny(ws, 409, {"error": "conflict", "reason": "stopped",
                                 "detail": "the CAN bus is not running"})
            return
        try:
            size = int(ws.query_params.get("buffer", BUFFER_DEFAULT))
        except ValueError:
            size = BUFFER_DEFAULT
        size = min(BUFFER_MAX, max(BUFFER_MIN, size))
        await ws.accept(subprotocol=stream.SUBPROTOCOL if offered else None)
        if why := streams.admit(c.user, bid):
            busy_note(f"[{bus.label()}] CAN stream of {c.label} ({c.ip}) refused: {why}")
            await _close(ws, CLOSE_BUSY, why)
            return
        from ...can.hub import LoopSink
        sink = LoopSink(asyncio.get_running_loop(), maxlen=size, max_batch=stream.MAX_BATCH)
        session = hub.open_session(c.kind, c.user, c.role, c.ip,
                                   c.rank >= ROLE_RANK["operator"], sink,
                                   want_errors=False, filters=_NOTHING)
        conn = _Conn(ws, hub, c, sink, session, bid)
        code, reason = 1000, ""
        state.log(f"[{bus.label()}] CAN stream opened by {c.label} ({c.ip}, session "
                  f"{session.id}, {c.role})")
        try:
            async with conn.lock:
                await conn.send(stream.encode_event(
                    "hello", protocol=stream.PROTOCOL, bus=hub.snapshot(),
                    server_time=time.time_ns(), session=session.id, user=c.user,
                    role=c.role, may_tx=session.may_tx, buffer=size))
            code, reason = await _serve(conn, lambda: still_allowed(c, check, ws))
        except Exception as e:  # (a send to a connection that went away)
            code, reason = 1011, f"{type(e).__name__}"
        finally:
            hub.close_session(session)
            if conn.client is not None and clients.get(conn.client) is conn:
                del clients[conn.client]
            streams.leave(c.user, bid)
            await _close(ws, code, reason)
            state.log(f"[{bus.label()}] CAN stream closed ({c.label}, {c.ip}, session "
                      f"{session.id}; {session.rx_frames} frames, {sink.lost} lost, "
                      f"{session.tx_ok} sent)" + (f": {reason}" if reason else ""))

    async def _serve(conn: _Conn, allowed: Any) -> tuple[int, str]:
        async def sender() -> tuple[int, str]:
            while True:
                item = await conn.sink.get()
                if item[0] == "frames":
                    batch = list(item[1])
                    if len(batch) < stream.MAX_BATCH:
                        await asyncio.sleep(FLUSH_S)
                    after: Optional[tuple[Any, ...]] = None
                    while len(batch) < stream.MAX_BATCH:
                        more = conn.sink.get_nowait()
                        if more is None:
                            break
                        if more[0] != "frames":
                            after = more
                            break
                        batch += more[1]
                    async with conn.lock:
                        await conn.send_frames(batch)
                    if after is None:
                        continue
                    item = after
                end = await forward(conn, item[1], item[2])
                if end is not None:
                    return end

        async def receiver() -> tuple[int, str]:
            while True:
                msg = await conn.ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    return 1000, ""
                data = msg.get("bytes")
                if data is None:
                    return CLOSE_UNSUPPORTED, "the stream takes binary messages only"
                try:
                    kind = stream.message_type(data)
                    if kind == stream.SEND:
                        on_send(conn, stream.decode_send(data))
                        # (each frame is answered: a client that sends faster than it takes
                        # the answers is read again once it took some; the others get their
                        # turn of the event loop between two messages)
                        await asyncio.sleep(0)
                        while conn.sink.pending_events() > ANSWERS_WAITING:
                            conn.held_back = True
                            await asyncio.sleep(HOLD_BACK_S)
                        conn.held_back = False
                    elif kind == stream.CONTROL:
                        await on_control(conn, stream.decode_json(data, stream.CONTROL))
                    elif kind == stream.PING:
                        await conn.raw(stream.encode_pong(stream.decode_ping(data),
                                                          time.time_ns()))
                    else:
                        raise stream.ProtocolError(f"unknown message type 0x{kind:02x}")
                except stream.ProtocolError as e:
                    return CLOSE_UNSUPPORTED, str(e)

        async def access_watch() -> tuple[int, str]:
            while True:
                await asyncio.sleep(ACCESS_RECHECK_S)
                if not allowed():
                    return CLOSE_ACCESS, "access changed"
                if state.config.get_can_bus(conn.bus_id) is None:
                    return CLOSE_GONE, "the CAN bus was deleted"

        async def stall_watch() -> tuple[int, str]:
            while True:
                await asyncio.sleep(1.0)
                since = conn.sending_since
                if since is not None and time.monotonic() - since > STALL_S \
                        and (conn.sink.lost > conn.lost_then or conn.held_back):
                    return CLOSE_SLOW, f"took nothing for {STALL_S:g} s"

        tasks = [asyncio.create_task(t()) for t in (sender, receiver, access_watch,
                                                     stall_watch)]
        try:
            done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(BaseException):
                    await t
        for t in done:
            if not t.cancelled() and t.exception() is None:
                return t.result()
        for t in done:
            if not t.cancelled() and t.exception() is not None:
                raise t.exception()  # type: ignore[misc]
        return 1000, ""

    async def forward(conn: _Conn, kind: str, data: dict[str, Any]) -> Optional[tuple[int, str]]:
        """A hub event to the client, in the shape the client keeps its snapshot by; the
        close that follows `closed`."""
        if kind == "tx":
            out = dict(data)
            if out.get("error"):
                out["detail"] = out["error"]
            await conn.event("tx", out)
        elif kind == "state":
            snap = conn.hub.snapshot()
            await conn.event("state", {**{k: snap[k] for k in (
                "state", "error", "link", "tx", "rates", "totals") if k in snap},
                "warning": data.get("warning", "")})
        elif kind == "settings":
            await conn.event("settings", {
                "settings": {k: data.get(k) for k in ("wanted", "actual", "differs")},
                "ok": data.get("ok", True), "warning": data.get("warning", ""),
                "user": data.get("user", "")})
        elif kind == "lock":
            await conn.event("lock", {**data, "locks": [x.describe()
                                                        for x in conn.hub.locks()]})
        elif kind == "closed":
            await conn.event("closed", data)
            return CLOSE_STOPPED, str(data.get("reason") or "closed")
        else:   # lost, and what a later hub sends
            await conn.event(kind, data)
        return None

    def acts(conn: _Conn, how: str) -> None:
        """A person at the page acts on the bus: an assistant loses it (desk.py)."""
        if not conn.c.rest:
            tell_desk(state, bus_key(conn.bus_id), conn.c.label, how, conn.c.ip)

    def on_send(conn: _Conn, requests: list[stream.WireRequest]) -> None:
        """SEND: each request to the hub; its result comes as a tx EVENT (a refusal at
        once: a viewer's, transmission off, ...)."""
        # (a remote request's payload is `length` zero bytes on the wire: it carries none)
        reqs = [TxRequest(r.ref, r.can_id, r.flags, r.length,
                          b"" if r.can_id & CAN_RTR_FLAG else r.data, r.gap_us * 1000,
                          r.max_age_ms * 1_000_000) for r in requests]
        if reqs:
            if conn.c.rank >= ROLE_RANK["operator"]:   # (the hub refuses a viewer's)
                acts(conn, "asked to send frames")   # (what became of them: the tx events)
            conn.hub.submit(conn.session, reqs)

    async def reply(conn: _Conn, d: dict[str, Any], ok: bool, error: str = "",
                    detail: str = "", **data: Any) -> None:
        out: dict[str, Any] = {"op": d.get("op"), "ok": ok}
        if "req" in d:
            out["req"] = d["req"]
        if not ok:
            out["error"], out["detail"] = error or "refused", detail
        out.update(data)
        await conn.event("reply", out)

    async def on_control(conn: _Conn, d: dict[str, Any]) -> None:
        from ...can.hub import HubError
        op = d.get("op")
        need = _ROLE_OF_OP.get(op) if isinstance(op, str) else None
        if need is not None and conn.c.rank < ROLE_RANK[need]:
            await reply(conn, d, False, "not-allowed", f"{op} needs the {need} role")
            return
        if isinstance(op, str) and op in _ACTS_OF_OP:
            acts(conn, _ACTS_OF_OP[op])
        try:
            if op == "subscribe":
                await subscribe(conn, d)
            elif op == "periodic_add":
                frame = d.get("frame")
                req, _ref = tx_request(frame, 0)
                period = d.get("period_ms")
                count = d.get("count", 0) or 0
                if (isinstance(period, bool) or not isinstance(period, (int, float))
                        or isinstance(count, bool) or not isinstance(count, int) or count < 0):
                    raise ValueError("period_ms: a number; count: 0 or more")
                if not 0 < period <= 1e12:    # (nor NaN; the hub says what it takes)
                    raise HubError("bad-request", "The period must be between 0.1 ms and one "
                                                  "hour.")
                if len(conn.hub.periodic_list(conn.session)) >= PERIODIC_MAX:
                    await reply(conn, d, False, "too-many", f"at most {PERIODIC_MAX} periodic "
                                "frames of one stream: update or remove one")
                    return
                job = conn.hub.periodic_add(conn.session, req, int(period * 1e6), count)
                await reply(conn, d, True, job=job)
            elif op == "periodic_update":
                job_id = d.get("job")
                req, _ref = tx_request(d.get("frame"), 0)
                if not isinstance(job_id, str) or not conn.hub.periodic_update(
                        conn.session, job_id, req):
                    await reply(conn, d, False, "not_found", "no such periodic frame")
                else:
                    await reply(conn, d, True, job=job_id)
            elif op == "periodic_remove":
                job_id = d.get("job")
                if not isinstance(job_id, str) or not conn.hub.periodic_remove(conn.session,
                                                                               job_id):
                    await reply(conn, d, False, "not_found", "no such periodic frame")
                else:
                    await reply(conn, d, True)
            elif op == "lock":
                kinds = d.get("kinds", ["tx", "config"])
                seconds = _lock_seconds(d)
                note = d.get("note", "")
                lock = conn.hub.lock_take(conn.c.user, kinds, seconds,
                                          note if isinstance(note, str) else "",
                                          role=conn.c.role, peer=conn.c.ip,
                                          force=d.get("force") is True)
                await reply(conn, d, True, lock=lock.describe())
            elif op == "unlock":
                kinds = d.get("kinds") or ["tx", "config"]
                released = conn.hub.lock_release(conn.c.user, kinds, role=conn.c.role,
                                                 peer=conn.c.ip, force=d.get("force") is True)
                await reply(conn, d, True, released=released)
            elif op == "settings":
                from .can import _read_settings, unused_settings_off
                wanted = d.get("settings")
                if not isinstance(wanted, dict):
                    raise ValueError("settings: an object of bus settings")
                base = conn.hub.snapshot()["settings"]["wanted"] or {}
                merged = {**base, **wanted}
                unused_settings_off(wanted, merged, base)   # (as PUT .../settings)
                settings = _read_settings(merged)
                result = await asyncio.to_thread(conn.hub.settings_set, conn.session, settings)
                # (a live change of the bus, as PUT .../settings makes it)
                await live.can_settings_live(state, conn.bus_id, conn.hub, result.get("wanted"))
                parts = {k: result.get(k) for k in ("wanted", "actual", "differs")}
                if result.get("ok"):
                    await reply(conn, d, True, settings=parts)
                else:
                    await reply(conn, d, False, "not-applied", result.get("warning", ""),
                                settings=parts)
            elif op == "flush":
                result = await asyncio.to_thread(conn.hub.flush, conn.session)
                await reply(conn, d, bool(result.get("ok")), "not-permitted",
                            result.get("error", ""), flushed=result.get("flushed", 0))
            elif op == "busrestart":
                await asyncio.to_thread(conn.hub.bus_restart, conn.session)
                await reply(conn, d, True)
            elif op == "status":
                await reply(conn, d, True, bus=conn.hub.snapshot())
            else:
                await reply(conn, d, False, "unknown_op", f"no op {op!r}")
        except HubError as e:
            await reply(conn, d, False, e.code, e.detail)
        except (ValueError, TypeError, OverflowError) as e:
            await reply(conn, d, False, "bad-request", str(e))

    async def subscribe(conn: _Conn, d: dict[str, Any]) -> None:
        """subscribe: the new filters at once; with after_seq the ring's frames after it
        (and after what went already) first, then the live ones after them."""
        filters = _filters(d.get("filters"))
        client = d.get("client")
        if client is not None and not (isinstance(client, str)
                                       and 0 < len(client) <= CLIENT_ID_MAX):
            raise ValueError(f"client: a text of at most {CLIENT_ID_MAX} characters")
        errors, own, after = d.get("errors", True), d.get("own", False), d.get("after_seq")
        if not isinstance(errors, bool) or not isinstance(own, bool) or not (
                after is None or (isinstance(after, int) and not isinstance(after, bool)
                                  and after >= 0)):
            raise ValueError("errors and own: true or false; after_seq: a sequence number "
                             "or null")
        hub, s = conn.hub, conn.session
        if client is not None:
            # the client connected anew, maybe before the server noticed that the connection
            # before is gone: its periodic and waiting frames go first
            key = (conn.bus_id, conn.c.label, client)
            before, clients[key] = clients.get(key), conn
            conn.client = key
            if before is not None and before is not conn:
                before.hub.close_session(before.session, "replaced")
        async with conn.lock:
            hub.subscribe(s, filters=filters, want_errors=errors, want_own=own)
            conn.subscribed = True
            if after is None:
                await conn.send(stream.encode_event(
                    "reply", **_req(d), op="subscribe", ok=True, replayed=0, missed=0))
                return
            mine = max(conn.last_sent, conn.skip_through)   # (in this hub's numbers)

            def read() -> tuple[list[Frame], int, Optional[int], int, bool]:
                ring = hub.snapshot()["ring"]
                first, last = ring["first_seq"], ring["last_seq"]
                # a number past the bus's last frame is of a count before it started anew
                # (it numbers from 1 again): every frame it has is after that one, and how
                # many came between is not known
                reset = after > last
                start = mine if reset else max(after, mine)
                begin = max(start, last - REPLAY_MAX)
                got = hub.recent(begin, REPLAY_MAX)
                cut = got[-1].seq if got else max(last, start)
                lowest = got[0].seq if got else cut + 1
                missed = None if reset else max(0, lowest - start - 1) if first else 0
                return [f for f in got if _wants(s, f)], cut, missed, first, reset

            frames, cut, missed, first, reset = await asyncio.to_thread(read)
            await conn.send(stream.encode_event(
                "reply", **_req(d), op="subscribe", ok=True, replayed=len(frames),
                missed=missed, first_seq=first, last_seq=cut, reset=reset))
            await conn.send_frames(frames)
            conn.skip_through = max(conn.skip_through, cut)

    return WebSocketRoute(STREAM_PATH, endpoint)


def _req(d: dict[str, Any]) -> dict[str, Any]:
    return {"req": d["req"]} if "req" in d else {}


def _lock_seconds(d: dict[str, Any]) -> float:
    """How long a lock asks for: minutes or seconds (default 10 minutes)."""
    for key, scale in (("minutes", 60.0), ("seconds", 1.0)):
        value = d.get(key)
        if value is not None:
            # (at most a day: the hub cuts it to locks.max_minutes; no float holds 10 ** 400)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
                raise ValueError(f"{key}: a number above 0")
            return float(min(value, 1e9)) * scale
    return 600.0


async def _close(ws: WebSocket, code: int = 1000, reason: str = "") -> None:
    """Close a WebSocket, giving up after CLOSE_WAIT_S (a client that takes nothing)."""
    with contextlib.suppress(Exception):
        await asyncio.wait_for(ws.close(code=code, reason=reason[:120]), CLOSE_WAIT_S)
