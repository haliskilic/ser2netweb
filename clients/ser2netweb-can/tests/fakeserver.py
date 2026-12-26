"""A stand-in for the CAN API of a ser2netweb server, for the tests of this package only:
the REST calls the package makes (/api/v1/can/...) and the native stream (protocol v1)
over WebSocket, on 127.0.0.1 and a free port, in a thread of its own. It keeps one bus
with a ring buffer, sessions with filters, transmissions answered by echo frames, periodic
jobs, locks and settings, so the client can be checked end to end; test hooks inject
frames, losses, broken connections and a new start of the bus. A subscribe with after_seq
answers as the server does (missed, first_seq, last_seq; at most replay_max frames); with
pace, frames go out as the server's scheduler sends them (gap_us after the previous one,
expired past max_age_ms, `tx_ms` each), else at once.

    with FakeServer() as srv:
        srv.url, srv.TOKEN
        srv.inject(0x123, b"\\x01")            # a frame from the bus
        srv.sent                               # [(session id, user, WireRequest)]
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from ser2netweb_can import stream
from ser2netweb_can.frames import (CAN_ERR_FLAG, CAN_RTR_FLAG, F_FD, F_RAW_DLC,
                                   F_RAW_DLC_SHIFT, F_TX, Frame, matches, parse_id)

OPERATOR, VIEWER, ADMIN = "tok-operator", "tok-viewer", "tok-admin"
TOKENS = {OPERATOR: ("alice", "operator"), VIEWER: ("victor", "viewer"),
          ADMIN: ("root", "admin")}
RANK = {"viewer": 0, "operator": 1, "admin": 2}


class Session:
    def __init__(self, sid: int, user: str, role: str, writer: asyncio.StreamWriter,
                 proto: Any) -> None:
        self.id = sid
        self.user = user
        self.role = role
        self.writer = writer
        self.proto = proto
        self.subscribed = False
        self.filters: list[tuple[int, int]] = []
        self.errors = True
        self.own = False
        self.jobs: dict[str, Any] = {}       # id -> _Job
        self.passed = 0        # the last frame this connection was sent, or that a replay
        #                        went through (the server's last_sent and skip_through)

    def wants(self, f: Frame) -> bool:
        if not self.subscribed:
            return False
        if f.can_id & CAN_ERR_FLAG:
            return self.errors
        if f.flags & F_TX and f.origin == self.id and not self.own:
            return False
        return matches(self.filters, f.can_id)


class FakeServer:
    TOKEN = OPERATOR

    def __init__(self, *, name: str = "lab-can", bus_id: str = "b0c4a9e1f2d3",
                 prefix: str = "", tls: Optional[tuple[str, str]] = None,
                 clock_skew_ns: int = 0, ring_max: int = 1000, echo_req: bool = True,
                 send_session: bool = True, fd: bool = False, replay_max: int = 50000,
                 pace: bool = False, tx_ms: float = 1.0) -> None:
        self.name, self.bus_id, self.prefix = name, bus_id, prefix
        self.tls = tls
        self.clock_skew_ns = clock_skew_ns
        self.ring: collections.deque[Frame] = collections.deque(maxlen=ring_max)
        self.echo_req = echo_req
        self.send_session = send_session
        self.replay_max = replay_max
        self.pace = pace
        self.tx_ms = tx_ms
        self.max_age_ms = 2000         # the bus's tx.max_age_ms
        self.session_queue = 1000      # the bus's tx.session_queue (with pace)
        self.waiting: collections.Counter[int] = collections.Counter()   # session -> frames
        self.since = 1764420000.25     # when this run of the bus started
        self._done_at: dict[int, float] = {}   # session -> when its last frame went out
        self.seq = 0
        self.settings: dict[str, Any] = {"bitrate": 500000, "sample_point": 0.0, "sjw": 0,
                                         "fd": fd, "data_bitrate": 2000000,
                                         "data_sample_point": 0.0, "data_sjw": 0,
                                         "listen_only": False, "one_shot": False,
                                         "restart_ms": 100, "berr_reporting": True,
                                         "fd_non_iso": False, "cc_len8_dlc": False,
                                         "loopback": False, "presume_ack": False,
                                         "triple_sampling": False, "tdc_mode": "",
                                         "tdcv": 0, "tdco": 0, "tdcf": 0}
        self.tx_enabled = True
        self.tx_result = ""            # a refusal code every SEND gets ("" = send)
        self.deaf_to = 0               # nothing of the sessions up to this one arrives
        self.tx_silent = False         # no tx events at all (the client must time out)
        self.state = "running"         # else no frame and no periodic job is taken
        self.settings_known = True     # False: an adapter that is not open yet (actual: null)
        self.differs = False
        self.http_answer: Optional[tuple[int, bytes]] = None   # to everything (a proxy's)
        self.reply_delay: dict[str, float] = {}    # an op -> s its replies come late
        self.operators_may_configure = True
        self.unsupported: dict[str, str] = {}   # a bus setting -> the adapter's refusal of it
        self.link_state = "error-active"
        self.locks: list[dict[str, Any]] = []
        # what happened, for the tests
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        self.ws_headers: list[dict[str, str]] = []
        self.controls: list[tuple[int, str, dict[str, Any]]] = []
        self.sent: list[tuple[int, str, stream.WireRequest]] = []
        self.sessions: dict[int, Session] = {}
        self.closed_sessions = 0
        self._next_session = 0
        self._next_job = 0
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True,
                                        name="fake-ser2netweb")
        self._server: Optional[asyncio.base_events.Server] = None
        self.port = 0

    # ------------------------------------------------------------------ life cycle
    def __enter__(self) -> FakeServer:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def start(self) -> None:
        self._thread.start()
        self.call(self._start())

    async def _start(self) -> None:
        ctx = None
        if self.tls:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(*self.tls)
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=ctx)
        self.port = self._server.sockets[0].getsockname()[1]

    def stop(self) -> None:
        with contextlib.suppress(Exception):
            self.call(self._stop(), 10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        if not self._thread.is_alive():
            self._loop.close()

    async def _stop(self) -> None:
        for s in list(self.sessions.values()):
            s.writer.close()
        if self._server is not None:
            self._server.close()

    def call(self, coro: Any, timeout: float = 10) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(timeout)

    @property
    def url(self) -> str:
        return f"{'https' if self.tls else 'http'}://127.0.0.1:{self.port}{self.prefix}"

    # ------------------------------------------------------------------ test hooks
    def inject(self, can_id: int, data: bytes = b"", flags: int = 0, origin: int = 0,
               length: Optional[int] = None) -> Frame:
        """A frame from the bus (or, with F_TX and origin, from another client)."""
        return self.call(self._inject(can_id, data, flags, origin, length))

    async def _inject(self, can_id: int, data: bytes, flags: int, origin: int,
                      length: Optional[int]) -> Frame:
        f = self._frame(can_id, data, flags, origin, length)
        self._broadcast([f])
        return f

    def inject_quietly(self, count: int) -> None:
        """Frames into the ring that no session is sent (they happen while a client is
        away)."""
        async def go() -> None:
            for i in range(count):
                self._frame(0x300, bytes([i & 0xFF]), 0, 0, None)
        self.call(go())

    def lose(self, count: int) -> None:
        """Every session is told that `count` frames were lost for it."""
        async def go() -> None:
            for s in self.sessions.values():
                self._send(s, stream.encode_event("lost", count=count))
        self.call(go())

    def event(self, kind: str, **data: Any) -> None:
        async def go() -> None:
            for s in self.sessions.values():
                self._send(s, stream.encode_event(kind, **data))
        self.call(go())

    def restart(self, close: bool = True, first_session: int = 0) -> None:
        """The bus starts anew: its numbers from 1 again, an empty ring, a new `since`;
        close: its stream clients are told (closed, 4001) as the server does.
        first_session: the new run's session ids start after it."""
        async def go() -> None:
            for s in list(self.sessions.values()):
                for handle in s.jobs.values():
                    handle.cancel()
                s.jobs.clear()
                if close:
                    self._send(s, stream.encode_event("closed", reason="stopped"))
                    s.proto.send_close(4001, "stopped")
                    self._flush(s)
            self.seq = 0
            self.ring.clear()
            self._done_at.clear()
            self.since += 1.5
            self._next_session = first_session
        self.call(go())

    def kick(self, abort: bool = False, code: int = 1011) -> None:
        """Ends every stream connection (abort: the TCP connection just breaks)."""
        async def go() -> None:
            for s in list(self.sessions.values()):
                if abort:
                    transport = s.writer.transport
                    transport.abort()
                else:
                    s.proto.send_close(code, "test")
                    self._flush(s)
        self.call(go())

    def wait_for(self, predicate: Any, timeout: float = 15.0, what: str = "") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.02)
        raise AssertionError(f"timed out waiting for {what or predicate}")

    def snapshot(self) -> dict[str, Any]:
        first = self.ring[0].seq if self.ring else self.seq + 1
        return {"id": self.bus_id, "name": self.name, "state": self.state, "error": "",
                "adapter": {"name": "sim0", "hardware": "simulated", "caps": ["fd"]},
                "link": {"state": self.link_state, "up": True, "tec": 0, "rec": 0},
                "settings": {"wanted": dict(self.settings),
                             "actual": dict(self.settings) if self.settings_known else None,
                             "differs": self.differs},
                "rates": {"rx_fps": 0, "tx_fps": 0, "err_fps": 0, "load_percent": 0.0},
                "totals": {"rx": self.seq, "tx": 0, "errors": 0, "dropped": 0},
                "tx": {"enabled": self.tx_enabled, "queued": 0, "in_flight": 0,
                       "stuck": False, "window": 4},
                "sessions": [{"id": s.id, "kind": "native", "user": s.user, "role": s.role}
                             for s in self.sessions.values()],
                "locks": list(self.locks), "periodic": [],
                "ring": {"frames": len(self.ring), "first_seq": first, "last_seq": self.seq},
                "since": self.since}

    # ------------------------------------------------------------------ the bus
    def _frame(self, can_id: int, data: bytes, flags: int, origin: int,
               length: Optional[int]) -> Frame:
        self.seq += 1
        n = len(data) if length is None else length
        f = Frame(self.seq, time.time_ns() + self.clock_skew_ns, 0, can_id, flags, n,
                  b"" if can_id & CAN_RTR_FLAG else data, origin)
        self.ring.append(f)
        return f

    def _broadcast(self, frames: list[Frame]) -> None:
        for s in list(self.sessions.values()):
            mine = [f for f in frames if s.wants(f)]
            if mine:
                s.passed = max(s.passed, mine[-1].seq)
            for message in stream.encode_frames(mine):
                self._send(s, message)

    def _send(self, s: Session, message: bytes) -> None:
        with contextlib.suppress(Exception):
            s.proto.send_binary(message)
            self._flush(s)

    def _flush(self, s: Session) -> None:
        for chunk in s.proto.data_to_send():
            if chunk:
                s.writer.write(chunk)
            else:
                with contextlib.suppress(Exception):
                    s.writer.write_eof()

    # ------------------------------------------------------------------ HTTP
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            writer.close()
            return
        lines = head.decode("latin-1").split("\r\n")
        method, target, _version = lines[0].split(" ", 2)
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        body: Any = None
        n = int(headers.get("content-length", "0") or 0)
        if n:
            raw = await reader.readexactly(n)
            body = json.loads(raw.decode("utf-8"))
        url = urllib.parse.urlsplit(target)
        path = url.path
        query = dict(urllib.parse.parse_qsl(url.query))
        self.requests.append((method, path, headers, body))
        if self.http_answer is not None:
            status, raw = self.http_answer
            writer.write(f"HTTP/1.1 {status} X\r\nContent-Type: text/plain\r\n"
                         f"Content-Length: {len(raw)}\r\nConnection: close\r\n\r\n".encode()
                         + raw)
            return writer.close()
        if self.prefix:
            if not path.startswith(self.prefix + "/"):
                return self._reply(writer, 404, {"error": "not_found", "detail": "no page"})
            path = path[len(self.prefix):]
        auth = headers.get("authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if token not in TOKENS:
            return self._reply(writer, 401, {"error": "unauthorized",
                                             "detail": "API token missing or not valid"})
        user, role = TOKENS[token]
        api = "/api/v1/can/buses"
        if path == api and method == "GET":
            return self._reply(writer, 200, {"buses": [self._bus_entry()]})
        if not path.startswith(api + "/"):
            return self._reply(writer, 404, {"error": "not_found", "detail": "no such route"})
        rest = path[len(api) + 1:].split("/")
        if rest[0] != self.bus_id:
            return self._reply(writer, 404, {"error": "not_found",
                                             "detail": f"no CAN bus {rest[0]}"})
        action = "/".join(rest[1:])
        if action == "" and method == "GET":
            return self._reply(writer, 200, self._bus_entry())
        if action == "status" and method == "GET":
            return self._reply(writer, 200, self.snapshot())
        if action == "stream" and method == "GET":
            self.ws_headers.append(headers)
            return await self._stream(reader, writer, head, user, role)
        if action == "settings" and method == "PUT":
            if not self._may_configure(role):
                return self._reply(writer, 403, {"error": "forbidden",
                                                 "detail": "changing the bus needs admin"})
            # (as the server answers: {"settings": {ok, warning, wanted, actual, differs}};
            # a mode of `unsupported` switched on is refused and the bus keeps its settings)
            refused = [why for key, why in self.unsupported.items() if (body or {}).get(key)]
            if not refused:
                self._apply_settings(body)
            return self._reply(writer, 200, {"settings": {
                **self.snapshot()["settings"], "ok": not refused,
                "warning": refused[0] if refused else ""}})
        if action == "lock" and method == "POST":
            if RANK[role] < 1:
                return self._reply(writer, 403, {"error": "forbidden", "detail": "operator"})
            lock = self._lock(user, body or {})   # (the server's answer: id, lock, locks)
            return self._reply(writer, 200, {"id": self.bus_id, "lock": lock,
                                             "locks": self.locks})
        if action == "lock" and method == "DELETE":
            kinds = query.get("kinds", "").split(",") if query.get("kinds") else None
            released = self._unlock(user, kinds)
            return self._reply(writer, 200, {"id": self.bus_id, "released": released,
                                             "locks": self.locks})
        return self._reply(writer, 404, {"error": "unknown_action", "detail": action})

    def _bus_entry(self) -> dict[str, Any]:
        return {"id": self.bus_id, "name": self.name, "enabled": True,
                "bus": dict(self.settings),
                "tx": {"enabled": self.tx_enabled, "max_age_ms": self.max_age_ms,
                       "session_queue": self.session_queue},
                "status": self.snapshot()}

    def _reply(self, writer: asyncio.StreamWriter, status: int, data: Any) -> None:
        body = json.dumps(data).encode("utf-8")
        reason = {200: "OK", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found"}.get(
            status, "Error")
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
                     f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                     + body)
        writer.close()

    def _may_configure(self, role: str) -> bool:
        return role == "admin" or (role == "operator" and self.operators_may_configure)

    def _apply_settings(self, body: Any) -> None:
        for k, v in (body or {}).items():
            if k in self.settings:
                self.settings[k] = v
        for s in self.sessions.values():
            self._send(s, stream.encode_event("settings", settings=self.snapshot()["settings"]))

    def _lock(self, user: str, body: dict[str, Any]) -> dict[str, Any]:
        lock = {"kinds": body.get("kinds", ["tx", "config"]), "user": user,
                "until": time.time() + 60 * float(body.get("minutes", 1)),
                "note": body.get("note", "")}
        self.locks = [lk for lk in self.locks if lk["user"] != user] + [lock]
        for s in self.sessions.values():
            self._send(s, stream.encode_event("lock", locks=self.locks))
        return lock

    def _unlock(self, user: str, kinds: Optional[list[str]]) -> list[str]:
        released = [k for k in ("tx", "config") for lk in self.locks
                    if lk["user"] == user and k in lk["kinds"]]
        self.locks = [lk for lk in self.locks if lk["user"] != user]
        for s in self.sessions.values():
            self._send(s, stream.encode_event("lock", locks=self.locks))
        return released

    # ------------------------------------------------------------------ WebSocket
    async def _stream(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                      head: bytes, user: str, role: str) -> None:
        from websockets.frames import Opcode
        from websockets.server import ServerProtocol
        proto = ServerProtocol(subprotocols=[stream.SUBPROTOCOL], max_size=stream.MAX_MESSAGE)
        proto.receive_data(head)
        request = proto.events_received()[0]
        response = proto.accept(request)
        proto.send_response(response)
        for chunk in proto.data_to_send():
            writer.write(chunk)
        if response.status_code != 101:
            writer.close()
            return
        self._next_session += 1
        s = Session(self._next_session, user, role, writer, proto)
        self.sessions[s.id] = s
        hello: dict[str, Any] = {"protocol": stream.PROTOCOL, "bus": self.snapshot(),
                                 "server_time": time.time_ns() + self.clock_skew_ns}
        if self.send_session:
            hello["session"] = s.id
        self._send(s, stream.encode_event("hello", **hello))
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    proto.receive_eof()
                else:
                    proto.receive_data(data)
                for ev in proto.events_received():
                    if ev.opcode == Opcode.BINARY:
                        self._message(s, bytes(ev.data))
                self._flush(s)
                if not data or proto.close_expected():
                    break
        except (ConnectionError, OSError):
            pass
        finally:
            for handle in s.jobs.values():
                handle.cancel()
            self.sessions.pop(s.id, None)
            self.closed_sessions += 1
            writer.close()

    def _message(self, s: Session, message: bytes) -> None:
        if s.id <= self.deaf_to:
            return
        kind = stream.message_type(message)
        if kind == stream.SEND:
            self._on_send(s, stream.decode_send(message))
        elif kind == stream.CONTROL:
            self._on_control(s, stream.decode_json(message, stream.CONTROL))
        elif kind == stream.PING:
            self._send(s, stream.encode_pong(stream.decode_ping(message),
                                             time.time_ns() + self.clock_skew_ns))

    def _refusal(self, s: Session, r: stream.WireRequest) -> str:
        if self.tx_result:
            return self.tx_result
        if self.state != "running":
            return "stopped"
        if not self.tx_enabled:
            return "tx-disabled"
        if RANK[s.role] < 1:
            return "not-allowed"
        if any("tx" in lk["kinds"] and lk["user"] != s.user for lk in self.locks):
            return "locked"
        if r.flags & F_FD and not self.settings["fd"]:
            return "fd-on-classic-bus"
        if r.flags & F_RAW_DLC and not self.settings["cc_len8_dlc"]:
            return "raw-dlc-off"
        return ""

    def _on_send(self, s: Session, requests: list[stream.WireRequest]) -> None:
        if self.pace:
            return self._paced(s, requests)
        echoes, results = [], []
        for r in requests:
            self.sent.append((s.id, s.user, r))
            refusal = self._refusal(s, r)
            if refusal:
                results.append({"ref": r.ref, "result": refusal})
                continue
            f = self._frame(r.can_id, r.data, (r.flags & (0x03 | F_RAW_DLC)) | F_TX, s.id,
                            r.length)
            echoes.append(f)
            results.append({"ref": r.ref, "result": "sent", "seq": f.seq, "ts": str(f.ts),
                            "hw": "0"})
        self._broadcast(echoes)
        if self.tx_silent:
            return
        for res in results:
            self._send(s, stream.encode_event("tx", **res))

    def _paced(self, s: Session, requests: list[stream.WireRequest]) -> None:
        """The scheduler's way: each frame gap_us after the previous one of the session
        went out (taking tx_ms), expired when that is past its max age."""
        now = self._loop.time()
        for r in requests:
            self.sent.append((s.id, s.user, r))
            refusal = self._refusal(s, r)
            if refusal:
                self._send(s, stream.encode_event("tx", ref=r.ref, result=refusal))
                continue
            if self.waiting[s.id] >= self.session_queue:
                self._send(s, stream.encode_event("tx", ref=r.ref, result="queue-full"))
                continue
            self.waiting[s.id] += 1
            age = (r.max_age_ms or self.max_age_ms) / 1000.0
            start = max(now, self._done_at.get(s.id, 0.0) + r.gap_us / 1e6)
            if start > now + age:
                self._loop.call_later(age, self._expired, s, r)
                continue
            done = start + self.tx_ms / 1000.0
            self._done_at[s.id] = done
            self._loop.call_at(done, self._went_out, s, r)

    def _expired(self, s: Session, r: stream.WireRequest) -> None:
        self.waiting[s.id] -= 1
        self._send(s, stream.encode_event("tx", ref=r.ref, result="expired"))

    def _went_out(self, s: Session, r: stream.WireRequest) -> None:
        self.waiting[s.id] -= 1
        f = self._frame(r.can_id, r.data, (r.flags & (0x03 | F_RAW_DLC)) | F_TX, s.id,
                        r.length)
        self._broadcast([f])
        self._send(s, stream.encode_event("tx", ref=r.ref, result="sent", seq=f.seq,
                                          ts=str(f.ts), hw="0"))

    def _reply_to(self, s: Session, d: dict[str, Any], ok: bool = True, **data: Any) -> None:
        if self.echo_req and "req" in d:
            data["req"] = d["req"]
        message = stream.encode_event("reply", op=d.get("op"), ok=ok, **data)
        delay = self.reply_delay.get(str(d.get("op")), 0.0)
        if delay:
            self._loop.call_later(delay, self._send, s, message)
        else:
            self._send(s, message)

    def _on_control(self, s: Session, d: dict[str, Any]) -> None:
        op = d.get("op", "")
        self.controls.append((s.id, op, d))
        if op == "subscribe":
            if len(d.get("filters") or []) > 64:
                return self._reply_to(s, d, False, error="bad-request",
                                      detail="filters: a list of at most 64 [id, mask] pairs")
            s.filters = [(int(a), int(b)) for a, b in d.get("filters") or []]
            s.errors = bool(d.get("errors", True))
            s.own = bool(d.get("own", False))
            s.subscribed = True
            after = d.get("after_seq")
            if after is None:
                return self._reply_to(s, d, replayed=0, missed=0)
            # (as routes/can_stream.py: at most replay_max frames, `missed` those not sent)
            first = self.ring[0].seq if self.ring else 0
            last = self.ring[-1].seq if self.ring else 0
            # (nothing that went already on this connection; a number past the last frame is
            # one of an earlier run of the bus: everything is after it)
            reset = after > self.seq
            start = s.passed if reset else max(after, s.passed)
            begin = max(start, last - self.replay_max)
            got = [f for f in self.ring if f.seq > begin][:self.replay_max]
            cut = got[-1].seq if got else max(last, start)
            lowest = got[0].seq if got else cut + 1
            replay = [f for f in got if s.wants(f)]
            self._reply_to(s, d, replayed=len(replay),
                           missed=None if reset else
                           max(0, lowest - start - 1) if first else 0,
                           first_seq=first, last_seq=cut, reset=reset)
            s.passed = max(s.passed, cut)
            for message in stream.encode_frames(replay):
                self._send(s, message)
        elif op == "periodic_add":
            refusal = self._refusal(s, stream.WireRequest(0, 0, 0, 0, 0, 0, b""))
            if refusal:
                return self._reply_to(s, d, False, error=refusal)
            self._next_job += 1
            job = f"j{self._next_job}"
            self._start_job(s, job, d["frame"], float(d["period_ms"]) / 1000.0,
                            int(d.get("count") or 0))
            self._reply_to(s, d, job=job)
        elif op == "periodic_update":
            job = s.jobs.get(d.get("job"))
            if job is None:
                return self._reply_to(s, d, False, error="not_found")
            job.frame = d["frame"]          # (its timer goes on)
            self._reply_to(s, d, job=d["job"])
        elif op == "periodic_remove":
            job = s.jobs.pop(d.get("job"), None)
            if job is None:
                return self._reply_to(s, d, False, error="not_found")
            job.cancel()
            self._reply_to(s, d)
        elif op == "lock":
            if RANK[s.role] < 1:
                return self._reply_to(s, d, False, error="forbidden")
            self._reply_to(s, d, lock=self._lock(s.user, d))
        elif op == "unlock":
            self._unlock(s.user, d.get("kinds"))
            self._reply_to(s, d)
        elif op == "settings":
            if not self._may_configure(s.role):
                return self._reply_to(s, d, False, error="forbidden",
                                      detail="changing the bus needs admin")
            self._apply_settings(d.get("settings"))
            self._reply_to(s, d, settings=self.snapshot()["settings"])
        elif op == "status":
            self._reply_to(s, d, bus=self.snapshot())
        elif op in ("flush", "busrestart"):
            if RANK[s.role] < 1:
                return self._reply_to(s, d, False, error="forbidden")
            self._reply_to(s, d)
        else:
            self._reply_to(s, d, False, error="unknown_op")

    def _start_job(self, s: Session, job: str, frame: dict[str, Any], period: float,
                   count: int) -> None:
        s.jobs[job] = _Job(self, s, job, frame, period, count)


class _Job:
    """A periodic frame of a session: beats at start + n * period from n = 0 (no drift),
    count times (0: until removed); `frame` may change in between (periodic_update)."""

    def __init__(self, srv: FakeServer, s: Session, job: str, frame: dict[str, Any],
                 period: float, count: int) -> None:
        self.srv, self.s, self.id, self.frame = srv, s, job, frame
        self.period, self.left, self.count = period, count, count
        self.beats = 0
        self.start = srv._loop.time()
        self.handle = srv._loop.call_at(self.start, self.beat)

    def beat(self) -> None:
        srv, frame = self.srv, self.frame
        can_id = parse_id(frame["id"]) | (CAN_RTR_FLAG if frame.get("rtr") else 0)
        data = bytes.fromhex(frame.get("data", ""))
        flags = (F_FD if frame.get("fd") else 0) | (0x02 if frame.get("brs") else 0)
        if int(frame.get("dlc") or 0) > 8:
            flags |= int(frame["dlc"]) << F_RAW_DLC_SHIFT
        f = srv._frame(can_id, data, flags | F_TX, self.s.id, int(frame.get("len", len(data))))
        srv._broadcast([f])
        self.beats += 1
        if self.count and self.beats >= self.count:
            self.s.jobs.pop(self.id, None)
            return
        self.handle = srv._loop.call_at(self.start + self.beats * self.period, self.beat)

    def cancel(self) -> None:
        self.handle.cancel()


def make_cert(folder: str) -> Optional[tuple[str, str]]:
    """A self-signed certificate for 127.0.0.1 (cert, key paths): with cryptography, else
    the openssl command; None with neither."""
    cert, key = os.path.join(folder, "cert.pem"), os.path.join(folder, "key.pem")
    try:
        import datetime
        import ipaddress

        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
    except ImportError:
        try:
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt",
                            "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
                            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                            "-keyout", key, "-out", cert], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return cert, key
        except (OSError, subprocess.CalledProcessError):
            return None
    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
         .public_key(k.public_key()).serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(minutes=5))
         .not_valid_after(now + datetime.timedelta(days=2))
         .add_extension(x509.SubjectAlternativeName(
             [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
         .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
         .sign(k, hashes.SHA256()))
    with open(cert, "wb") as fh:
        fh.write(c.public_bytes(serialization.Encoding.PEM))
    with open(key, "wb") as fh:
        fh.write(k.private_bytes(serialization.Encoding.PEM,
                                 serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption()))
    return cert, key
